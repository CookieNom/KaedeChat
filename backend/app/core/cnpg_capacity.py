"""Read actual CNPG PVC usage from authenticated kubelet summary endpoints."""

import asyncio
import json
import logging
import os
import re
import ssl
import sys
from dataclasses import asdict, replace
from datetime import datetime
from ipaddress import ip_address
from pathlib import Path
from typing import Any

import httpx
from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.core import capacity
from app.core.credential_file import read_credential

ACCOUNT = Path("/etc/kaede/api")
KUBELET_CA = Path("/etc/kaede/kubelet/ca.crt")
log = logging.getLogger(__name__)


def volume_reading(summary: dict[str, Any], pod: dict[str, Any], now: int) -> capacity.Reading:
    meta = pod["metadata"]
    name, namespace = meta["name"], meta["namespace"]
    if (
        not re.fullmatch(r"kaede-pg-[1-9][0-9]*", name)
        or summary["node"]["nodeName"] != pod["spec"]["nodeName"]
    ):
        raise ValueError("unexpected CNPG instance or node")
    claims = {
        v["name"]: v["persistentVolumeClaim"]["claimName"]
        for v in pod["spec"]["volumes"]
        if "persistentVolumeClaim" in v
    }
    # This topology deliberately keeps WAL on PGDATA. Never claim that an
    # additional WAL or tablespace volume was measured via the data claim.
    if claims != {"pgdata": name}:
        raise ValueError("unexpected CNPG storage layout")
    ref = {"name": name, "namespace": namespace, "uid": meta["uid"]}
    (stats,) = (p for p in summary["pods"] if p["podRef"] == ref)
    (volume,) = (
        v for v in stats["volume"] if v.get("pvcRef") == {"name": name, "namespace": namespace}
    )
    sampled = datetime.fromisoformat(volume["time"])
    if sampled.tzinfo is None or volume.get("volumeHealthStats", {}).get("abnormal", False):
        raise ValueError("unhealthy PVC")
    free, total = volume["availableBytes"], volume["capacityBytes"]
    if type(free) is not int or type(total) is not int:
        raise ValueError("missing PVC measurements")
    row = replace(capacity.classify(name, now, free, total), measured_at=int(sampled.timestamp()))
    if not row.fresh(now):
        raise ValueError("stale kubelet measurements")
    return row


async def collect(
    api: httpx.AsyncClient, nodes: httpx.AsyncClient, namespace: str, instances: int, now: int
) -> list[capacity.Reading]:
    response = await api.get(
        f"/api/v1/namespaces/{namespace}/pods", params={"labelSelector": "cnpg.io/cluster=kaede-pg"}
    )
    pods = [
        p
        for p in response.raise_for_status().json()["items"]
        if p["metadata"].get("labels", {}).get("cnpg.io/instanceName") == p["metadata"]["name"]
    ]
    if len(pods) != instances or len({p["metadata"]["name"] for p in pods}) != instances:
        raise ValueError("incomplete CNPG instance set")

    async def read(pod: dict[str, Any]) -> capacity.Reading:
        if (
            pod["metadata"]["namespace"] != namespace
            or pod["metadata"].get("deletionTimestamp")
            or pod["status"]["phase"] != "Running"
        ):
            raise ValueError("instance unavailable")
        address = ip_address(pod["status"]["hostIP"])
        host = str(address) if address.version == 4 else f"[{address}]"
        result = await nodes.get(f"https://{host}:10250/stats/summary")
        return volume_reading(result.raise_for_status().json(), pod, now)

    return list(await asyncio.gather(*(read(p) for p in pods)))


async def publish(redis: Redis, rows: list[capacity.Reading]) -> None:
    # Track recovery independently. A change in which replica is tightest
    # must neither reset hysteresis nor hide pressure on another replica.
    now, _ = await redis.time()
    keys = [capacity.PREFIX + "cnpg:" + row.device for row in rows]
    previous = await redis.mget(keys)
    current = []
    for row, raw in zip(rows, previous, strict=True):
        if not row.fresh(now):
            raise ValueError("expired sample")
        updated = capacity.classify(
            row.device, now, row.free_bytes, row.total_bytes, capacity.decode(raw)
        )
        current.append(replace(updated, measured_at=row.measured_at))
    worst = min(
        current,
        key=lambda row: (
            ("critical", "low", "normal").index(row.state),
            row.free_percent,
            row.free_bytes,
        ),
    )
    # The summary expires with the oldest source, including a healthier peer.
    worst = replace(worst, measured_at=min(r.measured_at or 0 for r in current))
    async with redis.pipeline(transaction=True) as pipe:
        for key, row in zip(keys, current, strict=True):
            pipe.set(key, json.dumps(asdict(row)), ex=86400)
        for resource in capacity.DATABASE:
            pipe.set(capacity.PREFIX + resource, json.dumps(asdict(worst)))
        await pipe.execute()


async def check(redis: Redis) -> bool:
    data, wal = await redis.mget([capacity.PREFIX + key for key in capacity.DATABASE])
    row = capacity.decode(data)
    now, _ = await redis.time()
    return data == wal and row is not None and row.measured_at is not None and row.fresh(now)


def node_context() -> ssl.SSLContext:
    return ssl.create_default_context(
        cafile=str(KUBELET_CA if KUBELET_CA.exists() else ACCOUNT / "ca.crt")
    )


async def watch() -> None:
    url = read_credential("KAEDE_DRAGONFLY_URL_FILE", os.environ["KAEDE_DRAGONFLY_URL_FILE"])
    if "--check" in sys.argv:
        async with capacity.connect(url) as redis:
            raise SystemExit(0 if await check(redis) else 1)
    namespace = (ACCOUNT / "namespace").read_text().strip()
    instances = int(os.environ["CNPG_INSTANCES"])
    api_ca = ssl.create_default_context(cafile=str(ACCOUNT / "ca.crt"))
    node_ca = node_context()
    async with (
        capacity.connect(url) as redis,
        httpx.AsyncClient(
            base_url="https://kubernetes.default.svc", verify=api_ca, trust_env=False
        ) as api,
        httpx.AsyncClient(verify=node_ca, trust_env=False) as nodes,
    ):
        while True:
            try:
                token = (ACCOUNT / "token").read_text().strip()
                api.headers["Authorization"] = nodes.headers["Authorization"] = f"Bearer {token}"
                async with asyncio.timeout(capacity.INTERVAL):
                    now, _ = await redis.time()
                    rows = await collect(api, nodes, namespace, instances, now)
                    await publish(redis, rows)
            except (httpx.HTTPError, RedisError, OSError, ValueError, TypeError, KeyError) as exc:
                log.warning("CNPG volume measurements unavailable (%s)", type(exc).__name__)
            await asyncio.sleep(capacity.INTERVAL)


if __name__ == "__main__":
    asyncio.run(watch())
