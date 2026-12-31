import json
import os
from dataclasses import asdict, replace
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from app.core import capacity, cnpg_capacity
from app.federation.history import FederatedHistorySyncError, check_import_capacity
from app.federation.replica_storage import FederationReplicaQuotaExceeded, admit_replica_storage
from app.media.storage import S3Storage, StorageError

from .test_settings import settings


def test_pressure_recovery_requires_contiguous_headroom(tmp_path, monkeypatch):
    used = SimpleNamespace(f_blocks=10_000, f_frsize=1 << 20, f_bavail=400)
    monkeypatch.setattr(capacity.os, "statvfs", lambda _: used)
    row = capacity.measure(tmp_path, 100)
    assert row.state == "critical"
    used.f_bavail = 2000
    for t in range(110, 180, 10):
        row = capacity.measure(tmp_path, t, row)
    assert row.state == "low"
    used.f_bavail = 900
    row = capacity.measure(tmp_path, 180, row)
    used.f_bavail = 2000
    for t in range(190, 310, 10):
        row = capacity.measure(tmp_path, t, row)
        assert row.state == "low"
    row = capacity.measure(tmp_path, 310, row)
    assert row.state == "normal"
    assert capacity.measure(tmp_path, 400, row).state == "critical"


async def test_api_scratch_recovers_between_sparse_requests(monkeypatch, tmp_path):
    import asyncio

    now = 100
    used = SimpleNamespace(f_blocks=10_000, f_frsize=1 << 20, f_bavail=900)
    conf = settings(capacity_protection_enabled=True)
    monkeypatch.setattr(capacity, "_scratch", None)
    monkeypatch.setattr(capacity, "tempfile", SimpleNamespace(gettempdir=lambda: tmp_path))
    monkeypatch.setattr(capacity, "time", SimpleNamespace(time=lambda: now))
    monkeypatch.setattr(capacity.os, "statvfs", lambda _: used)
    requests = []

    async def advance(seconds):
        nonlocal now
        end = now + seconds
        used.f_bavail = 5000
        for request in (145, 190, 235):
            if now < request <= end:
                now = request
                requests.append(capacity.scratch_paused(conf))
        now = end
        if now >= 235:
            raise asyncio.CancelledError

    monkeypatch.setattr(capacity, "asyncio", SimpleNamespace(sleep=advance))
    with pytest.raises(asyncio.CancelledError):
        await capacity.watch_scratch()
    assert requests == [True, True, False]


async def test_sidecar_liveness_tracks_loop_during_broker_outage(tmp_path, monkeypatch):
    import asyncio

    heartbeat = tmp_path / "heartbeat"
    monkeypatch.setenv("CAPACITY_NODE", "node")
    monkeypatch.setenv("KAEDE_DRAGONFLY_URL_FILE", "unused")
    monkeypatch.setattr(capacity, "read_credential", lambda *_: "redis://localhost")
    monkeypatch.setattr(capacity, "HEARTBEAT", heartbeat)
    monkeypatch.setattr(capacity, "sample", AsyncMock(side_effect=OSError))
    monkeypatch.setattr(
        capacity, "asyncio", SimpleNamespace(sleep=AsyncMock(side_effect=asyncio.CancelledError))
    )
    with pytest.raises(asyncio.CancelledError):
        await capacity.watch({})
    with pytest.raises(SystemExit) as result:
        await capacity.watch({}, check=True)
    assert result.value.code == 0
    os.utime(heartbeat, (1, 1))
    with pytest.raises(SystemExit) as result:
        await capacity.watch({}, check=True)
    assert result.value.code == 1


async def test_real_measurements_and_independent_pressure(redis_scope, tmp_path, monkeypatch):
    redis, key = redis_scope
    monkeypatch.setattr(capacity, "PREFIX", key + ":")
    conf = settings(capacity_protection_enabled=True, dragonfly_url=os.environ["TEST_REDIS_URL"])
    assert await capacity.replica_writes_paused(conf)
    assert await capacity.cache_pressure(conf)
    assert not await capacity.cache_pressure(conf, eviction=True)
    await capacity.sample(
        redis,
        {
            "postgres": str(tmp_path),
            "wal": str(tmp_path),
            "garage": str(tmp_path),
            "garage_meta": str(tmp_path),
        },
    )
    report = await capacity.capacity_report(conf)
    assert await capacity.check_samples(redis, {"postgres": str(tmp_path), "wal": str(tmp_path)})
    assert len(report["free_bytes_by_device"]) == 1
    assert report["resources"]["wal"]["total_bytes"] > 0
    assert report["resources"]["postgres"]["free_percent"] >= 0
    if os.stat("/dev").st_dev != tmp_path.stat().st_dev:
        await capacity.sample(redis, {"garage": "/dev", "garage_meta": "/dev"})
        assert len((await capacity.capacity_report(conf))["free_bytes_by_device"]) == 2
    now, _ = await redis.time()

    async def put(resource, state, free, age=0):
        row = capacity.Reading(
            "pg" if resource in capacity.DATABASE else "objects",
            now - age,
            free << 20,
            10_000 << 20,
            state,
        )
        await redis.set(capacity.PREFIX + resource, json.dumps(asdict(row)))

    for resource in (*capacity.DATABASE, *capacity.GARAGE):
        await put(resource, "normal", 5000)
    monkeypatch.setattr(
        capacity, "scratch_reading", lambda: capacity.classify("tmp", now, 4 << 30, 10 << 30)
    )
    report = await capacity.capacity_report(conf)
    assert len(report["free_bytes_by_device"]) == 2
    assert not await capacity.replica_writes_paused(conf)
    await put("wal", "low", 600)
    assert not await capacity.replica_writes_paused(conf)
    with pytest.raises(FederatedHistorySyncError) as exc:
        await check_import_capacity(conf)
    assert exc.value.retryable
    assert not await capacity.cache_pressure(conf)
    await put("wal", "critical", 400)
    session = AsyncMock()
    with pytest.raises(FederationReplicaQuotaExceeded):
        await admit_replica_storage(
            session, conf, SimpleNamespace(origin_domain="remote.example"), growing=True
        )
    session.flush.assert_not_awaited()
    await put("garage", "low", 700)
    assert await capacity.cache_pressure(conf, eviction=True)
    await put("garage", "normal", 4000, capacity.STALE + 1)
    assert await capacity.cache_pressure(conf)
    assert not await capacity.cache_pressure(conf, eviction=True)
    assert not await capacity.check_samples(redis, {"garage": str(tmp_path)})
    assert (await capacity.capacity_report(conf))["resources"]["garage"]["state"] == "stale"
    await redis.set(capacity.PREFIX + "postgres", "bad data")
    assert await capacity.replica_writes_paused(conf)


async def test_provider_quota_does_not_infer_host_space(redis_scope, monkeypatch):
    redis, key = redis_scope
    monkeypatch.setattr(capacity, "PREFIX", key + ":")
    conf = settings(
        capacity_protection_enabled=True,
        dragonfly_url=os.environ["TEST_REDIS_URL"],
        media_storage_backend="s3",
        media_s3_endpoint="https://objects.example.com",
        media_public_base_url="https://objects.example.com",
    )
    storage = S3Storage(conf)
    report = await capacity.capacity_report(conf)
    assert "garage" not in report["resources"]
    assert report["provider_capacity"] == "unknown"

    async def denied(bucket, error):
        with pytest.raises(StorageError):
            await storage._check_put(bucket, httpx.Response(403, content=error))

    cache = conf.media_remote_cache_bucket
    garage = b"<Error><Code>AccessDenied</Code><Message>Forbidden: %s</Message></Error>"
    objects = garage % b"Object quota is reached, maximum objects for this bucket: 1"
    size = (
        garage % b"Bucket size quota is reached, maximum total size of objects for this bucket: 8"
    )
    await denied(cache, garage % b"Permission denied")
    await denied(conf.media_attachments_bucket, objects)
    assert not await capacity.cache_pressure(conf)
    marker = capacity.PREFIX + capacity.PROVIDER
    for error in (objects, size, b"<Error><Code>QuotaExceeded</Code></Error>"):
        await denied(cache, error)
        assert await capacity.cache_pressure(conf)
        assert await capacity.cache_pressure(conf, eviction=True)
        assert 0 < await redis.ttl(marker) <= 300
        assert (await capacity.capacity_report(conf))["provider_capacity"] == "quota_exceeded"
        await redis.delete(marker)
        assert not await capacity.cache_pressure(conf)


async def test_managed_volume_identity_and_freshness():
    now = 1_800_000_000
    claim = {"name": "kaede-pg-4", "namespace": "test"}
    ref = dict(claim, uid="new")
    pod = {
        "metadata": dict(ref, labels={"cnpg.io/instanceName": claim["name"]}),
        "spec": {
            "nodeName": "n1",
            "volumes": [{"name": "pgdata", "persistentVolumeClaim": {"claimName": claim["name"]}}],
        },
        "status": {"hostIP": "2001:db8::1", "phase": "Running"},
    }
    volume = {
        "pvcRef": claim,
        "time": datetime.fromtimestamp(now - 60, UTC).isoformat(),
        "availableBytes": 4 << 30,
        "capacityBytes": 10 << 30,
    }
    summary = {"node": {"nodeName": "n1"}, "pods": [{"podRef": ref, "volume": [volume]}]}

    def serve(request):
        if request.url.host == "api":
            return httpx.Response(200, json={"items": [pod]})
        assert str(request.url) == "https://[2001:db8::1]:10250/stats/summary"
        return httpx.Response(200, json=summary)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(serve), base_url="https://api"
    ) as client:
        (row,) = await cnpg_capacity.collect(client, client, "test", 1, now)
        assert row.free_percent == 40 and row.fresh(now)
        with pytest.raises(ValueError, match="incomplete"):
            await cnpg_capacity.collect(client, client, "test", 3, now)
        with pytest.raises(ValueError, match="stale"):
            await cnpg_capacity.collect(client, client, "test", 1, now + 61)
        pod["metadata"]["uid"] = "replaced"
        with pytest.raises(ValueError):
            await cnpg_capacity.collect(client, client, "test", 1, now)
        pod["spec"]["volumes"].append(
            {"name": "pg-wal", "persistentVolumeClaim": {"claimName": "other"}}
        )
        with pytest.raises(ValueError, match="layout"):
            await cnpg_capacity.collect(client, client, "test", 1, now)


async def test_managed_capacity_requires_every_replica(redis_scope, monkeypatch):
    redis, key = redis_scope
    monkeypatch.setattr(capacity, "PREFIX", key + ":")
    conf = settings(capacity_protection_enabled=True, dragonfly_url=os.environ["TEST_REDIS_URL"])
    now, _ = await redis.time()
    monkeypatch.setattr(
        capacity, "scratch_reading", lambda: capacity.classify("tmp", now, 4 << 30, 10 << 30)
    )
    rows = [
        capacity.Reading(f"kaede-pg-{n}", now, 4 << 30, 10 << 30, "normal", measured_at=now - 20)
        for n in (1, 2, 3)
    ]
    await cnpg_capacity.publish(redis, rows)
    assert await cnpg_capacity.check(redis)
    assert not await capacity.replica_writes_paused(conf)
    await check_import_capacity(conf)
    rows[1] = replace(rows[1], free_bytes=10 << 20)
    await cnpg_capacity.publish(redis, rows)
    with pytest.raises(FederatedHistorySyncError):
        await check_import_capacity(conf)
    report = await capacity.capacity_report(conf)
    assert report["free_bytes_by_device"] == {"kaede-pg-2": 10 << 20}
    assert await capacity.replica_writes_paused(conf)
    rows[1] = replace(rows[1], free_bytes=4 << 30)
    await cnpg_capacity.publish(redis, rows)
    assert await capacity.replica_writes_paused(conf)
    stale = replace(rows[0], measured_at=now - 121)
    with pytest.raises(ValueError):
        await cnpg_capacity.publish(redis, [*rows[:2], stale])
    for name in capacity.DATABASE:
        await redis.set(capacity.PREFIX + name, json.dumps(asdict(stale)))
    assert not await cnpg_capacity.check(redis)
    with pytest.raises(FederationReplicaQuotaExceeded):
        await admit_replica_storage(
            AsyncMock(), conf, SimpleNamespace(origin_domain="remote.example"), growing=True
        )
