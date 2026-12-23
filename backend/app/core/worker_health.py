"""Ephemeral consumer readiness and read-only queue inspection for rollouts."""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import AsyncIterator
from typing import Any

from redis.asyncio import Redis

from app.core.worker_roles import ROLES, WorkerRouting

HEARTBEAT_SECONDS = 10


async def ready_workers(client: Redis, prefix: str = "taskiq") -> AsyncIterator[dict[str, Any]]:
    async for key in client.scan_iter(match=f"{prefix}:ready:*", count=256):
        value = await client.get(key)
        if value:
            yield json.loads(value)


async def worker_status(
    client: Redis, routing: WorkerRouting, prefix: str = "taskiq"
) -> dict[str, object]:
    """Use a client with decoded responses. Never fetch a job body."""
    counts: Counter[str] = Counter()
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
    queues = {}
    stranded = []
    for name in [prefix, *(f"{prefix}:role:{role}" for role in sorted(ROLES - {"video"}))]:
        if not await client.exists(name):
            continue
        groups = await client.xinfo_groups(name)
        length = await client.xlen(name)
        pending = sum(row["pending"] for row in groups)
        exclusive = len(groups) == 1 and groups[0]["name"] == "taskiq"
        consumers = legacy_consumers if name == prefix else counts[name.rsplit(":", 1)[1]]
        queues[name] = {"entries": length, "pending": pending, "ready_consumers": consumers}
        if not exclusive or ((length or pending) and not consumers):
            stranded.append(name)
    legacy = queues.get(prefix, {})
    missing = sorted(routing.enabled - counts.keys()) if routing.publish_roles else []
    scheduler = await client.get(f"{prefix}:last-scheduler-route")
    return {
        "ready": not stranded and not missing and (routing.publish_roles or legacy_consumers > 0),
        "role_consumers": dict(counts),
        "missing_roles": missing,
        "unsafe_streams": stranded,
        "streams": queues,
        "worker_scratch": scratch,
        "legacy_consumers": legacy_consumers,
        "scheduler_route": scheduler,
        "legacy_drained": routing.publish_roles
        and scheduler == "roles"
        and not legacy_publishers
        and not legacy.get("entries")
        and not legacy.get("pending"),
    }
