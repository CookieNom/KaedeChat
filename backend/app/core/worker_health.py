"""Ephemeral consumer readiness and read-only queue inspection for rollouts."""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import AsyncIterator
from typing import Any

from redis.asyncio import Redis

from app.core.worker_roles import ROLES, WorkerRouting, parse_roles


async def ready_workers(client: Redis, prefix: str = "taskiq") -> AsyncIterator[dict[str, Any]]:
    seen: set[str] = set()
    async for key in client.scan_iter(match=f"{prefix}:ready:*", count=256):
        if key in seen:
            continue
        seen.add(key)
        value = await client.get(key)
        if value:
            yield json.loads(value)


async def worker_status(
    client: Redis,
    routing: WorkerRouting,
    prefix: str = "taskiq",
    *,
    required_pools: tuple[str, ...] = (),
) -> dict[str, object]:
    """Use a client with decoded responses. Never fetch a job body."""
    counts: Counter[str] = Counter()
    destinations: set[str] = set()
    pools: Counter[str] = Counter()
    expected = Counter(",".join(sorted(parse_roles(pool))) for pool in required_pools)
    scratch = []
    legacy_consumers = 0
    legacy_publishers = 0
    async for worker in ready_workers(client, prefix):
        scratch.append(worker.get("scratch", {"state": "unknown"}))
        if worker["legacy"]:
            legacy_consumers += 1
        if not worker["publish_roles"]:
            legacy_publishers += 1
        if worker["consume_roles"]:
            counts.update(worker["roles"])
            # A dual consumer can make every role look ready even when its
            # retirement would leave the new streams entirely unattended.
            if worker["publish_roles"] and not worker["legacy"]:
                destinations.update(worker["roles"])
                pools[",".join(sorted(worker["roles"]))] += 1
    queues = {}
    stranded = []
    for name in [prefix, *(f"{prefix}:role:{role}" for role in sorted(ROLES - {"video"}))]:
        consumers = legacy_consumers if name == prefix else counts[name.rsplit(":", 1)[1]]
        if not await client.exists(name):
            # Startup creates even empty streams before advertising readiness.
            # A lease can outlive its stream after a partial broker restore.
            if consumers:
                stranded.append(name)
            continue
        groups = await client.xinfo_groups(name)
        length = await client.xlen(name)
        pending = sum(row["pending"] for row in groups)
        exclusive = len(groups) == 1 and groups[0]["name"] == "taskiq"
        queues[name] = {"entries": length, "pending": pending, "ready_consumers": consumers}
        if not exclusive or ((length or pending) and not consumers):
            stranded.append(name)
    legacy = queues.get(prefix, {})
    missing = sorted(routing.enabled - counts.keys()) if routing.publish_roles else []
    scheduler = await client.get(f"{prefix}:last-scheduler-route")
    missing_destinations = sorted(routing.enabled - destinations)
    missing_pools = expected - pools
    recent_legacy = bool(await client.exists(f"{prefix}:recent-legacy"))
    ready = not stranded and not missing and (routing.publish_roles or legacy_consumers > 0)
    return {
        "ready": ready and not missing_pools,
        "destination_pools": dict(pools),
        "missing_pools": dict(missing_pools),
        "missing_destinations": missing_destinations,
        "recent_legacy_activity": recent_legacy,
        "recent_role_activity": bool(await client.exists(f"{prefix}:recent-roles")),
        "legacy_publishers": legacy_publishers,
        "role_consumers": dict(counts),
        "missing_roles": missing,
        "unsafe_streams": stranded,
        "streams": queues,
        "worker_scratch": scratch,
        "legacy_consumers": legacy_consumers,
        "scheduler_route": scheduler,
        "legacy_drained": ready
        and not missing_pools
        and not missing_destinations
        and not recent_legacy
        and routing.publish_roles
        and scheduler == "roles"
        and not legacy_publishers
        and not legacy.get("entries")
        and not legacy.get("pending"),
    }
