from __future__ import annotations

import asyncio
import json
import re
import time
from collections.abc import Awaitable, Callable
from contextlib import suppress
from functools import wraps
from typing import ParamSpec, TypeVar

from redis.asyncio import Redis
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.core.capacity import STALE, decode, monitored_readings, provider_state
from app.core.settings import get_settings
from app.core.worker_health import ready_workers
from app.core.worker_roles import WorkerRouting
from app.db.models import (
    Attachment,
    FederationOutbox,
    FederationReplicaUsage,
    Guild,
    Instance,
    PushRelayDelivery,
    PushWakeOutbox,
    SearchIndexOutbox,
    VideoEncode,
)
from app.federation.storage_report import remote_cache_usage
from app.media.clamav_health import DEFAULT_MAX_AGE_HOURS, scanner_status

P = ParamSpec("P")
R = TypeVar("R")
METRIC_LABEL_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")


async def increment_metric(redis: Redis | None, name: str, amount: int = 1) -> None:
    if redis is None or not METRIC_LABEL_RE.fullmatch(name):
        return
    with suppress(Exception):
        await redis.incr(f"metrics:counter:{name}", amount)


async def observe_job(redis: Redis, name: str, elapsed_seconds: float, failed: bool) -> None:
    if not METRIC_LABEL_RE.fullmatch(name):
        raise ValueError("invalid job metric name")
    elapsed_microseconds = max(0, round(elapsed_seconds * 1_000_000))
    pipeline = redis.pipeline(transaction=True)
    key = "metrics:jobs"
    pipeline.hincrby(key, f"{name}:count", 1)
    pipeline.hincrby(key, f"{name}:duration_us", elapsed_microseconds)
    pipeline.hset(key, f"{name}:last_duration_us", str(elapsed_microseconds))
    if failed:
        pipeline.hincrby(key, f"{name}:failures", 1)
    await pipeline.execute()


def observed_job(name: str) -> Callable[[Callable[P, Awaitable[R]]], Callable[P, Awaitable[R]]]:
    if not METRIC_LABEL_RE.fullmatch(name):
        raise ValueError("invalid job metric name")

    def decorate(function: Callable[P, Awaitable[R]]) -> Callable[P, Awaitable[R]]:
        @wraps(function)
        async def wrapped(*args: P.args, **kwargs: P.kwargs) -> R:
            started = time.monotonic()
            failed = False
            try:
                return await function(*args, **kwargs)
            except BaseException:
                failed = True
                raise
            finally:
                settings = get_settings()
                redis = Redis.from_url(settings.dragonfly_url.get_secret_value())
                with suppress(Exception):
                    await observe_job(redis, name, time.monotonic() - started, failed)
                await redis.aclose()

        return wrapped

    return decorate


def _sample(name: str, value: int | float, *, labels: dict[str, str] | None = None) -> str:
    rendered_labels = ""
    if labels:
        pairs = []
        for key, raw in sorted(labels.items()):
            safe = raw.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")
            pairs.append(f'{key}="{safe}"')
        rendered_labels = "{" + ",".join(pairs) + "}"
    return f"{name}{rendered_labels} {value}"


async def dependency_metrics(redis: Redis, engine: AsyncEngine) -> str:
    """Probe services independently even when normal metrics are unavailable."""

    async def database() -> bool:
        async with engine.connect() as connection:
            return bool(await connection.scalar(select(1)) == 1)

    async def probe(check: Callable[[], Awaitable[bool]]) -> int:
        try:
            async with asyncio.timeout(3):
                return int(await check())
        except Exception:
            # Avoid exporting connection strings, SQL or upstream error text.
            return 0

    async def broker() -> bool:
        return bool(await redis.ping())

    async def scanner() -> list[str]:
        settings = get_settings()
        if not settings.media_scan_enabled:
            return []
        try:
            async with asyncio.timeout(3):
                report = await scanner_status(
                    settings.media_clamav_host, settings.media_clamav_port, DEFAULT_MAX_AGE_HOURS
                )
        except Exception:
            report = {}
        ready = bool(report.get("ready"))
        samples = [_sample("kaede_dependency_up", int(ready), labels={"service": "clamav"})]
        if ready:
            samples.extend(
                [
                    "# HELP kaede_clamav_signatures_fresh Loaded signatures are current.",
                    "# TYPE kaede_clamav_signatures_fresh gauge",
                    _sample(
                        "kaede_clamav_signatures_fresh", int(report.get("signatures") == "fresh")
                    ),
                ]
            )
        return samples

    postgres, dragonfly, clamav = await asyncio.gather(probe(database), probe(broker), scanner())
    return "\n".join(
        [
            "# HELP kaede_dependency_up Whether this API process can use a required service.",
            "# TYPE kaede_dependency_up gauge",
            _sample("kaede_dependency_up", postgres, labels={"service": "postgres"}),
            _sample("kaede_dependency_up", dragonfly, labels={"service": "dragonfly"}),
            *clamav,
            "",
        ]
    )


async def render_metrics(redis: Redis, sessionmaker: async_sessionmaker[AsyncSession]) -> str:
    settings = get_settings()
    connected = 0
    async for _key in redis.scan_iter(match="gateway:connection-owner:*", count=1000):
        connected += 1
    async with sessionmaker() as session:
        pending, failed = (
            await session.execute(
                select(
                    func.count(FederationOutbox.id).filter(
                        FederationOutbox.status.in_(("pending", "retry", "circuit"))
                    ),
                    func.count(FederationOutbox.id).filter(FederationOutbox.status == "failed"),
                )
            )
        ).one()
        retained_events, retained_bytes = (
            await session.execute(
                select(
                    func.coalesce(func.sum(Instance.federation_inbox_events), 0),
                    func.coalesce(func.sum(Instance.federation_inbox_event_bytes), 0),
                ).where(Instance.is_self.is_(False))
            )
        ).one()
        replica_rows, replica_bytes, quota_paused_guilds = (
            await session.execute(
                select(
                    func.coalesce(func.sum(FederationReplicaUsage.total_rows), 0),
                    func.coalesce(func.sum(FederationReplicaUsage.total_bytes), 0),
                    select(func.count(Guild.id))
                    .where(Guild.sync_status == "quota_paused")
                    .scalar_subquery(),
                )
            )
        ).one()
        search_pending, search_failed = (
            await session.execute(
                select(
                    func.count(SearchIndexOutbox.message_id),
                    func.count(SearchIndexOutbox.message_id).filter(SearchIndexOutbox.attempts > 0),
                )
            )
        ).one()
        push_home_pending, push_home_oldest = (
            await session.execute(
                select(func.count(PushWakeOutbox.request_id), func.min(PushWakeOutbox.created_at))
            )
        ).one()
        push_relay_pending, push_relay_oldest = (
            await session.execute(
                select(
                    func.count(PushRelayDelivery.request_id),
                    func.min(PushRelayDelivery.created_at),
                ).where(PushRelayDelivery.state == "pending")
            )
        ).one()
        cached, reserved = await remote_cache_usage(session)
        video_due, video_occupied, video_failed = (
            await session.execute(
                select(
                    func.count().filter(
                        VideoEncode.run_at <= func.now(), Attachment.message_id.is_not(None)
                    ),
                    func.count().filter(VideoEncode.run_at > func.now()),
                    func.count().filter(VideoEncode.run_at.is_(None)),
                )
                .select_from(VideoEncode)
                .join(Attachment)
                .where(VideoEncode.origin_domain == settings.domain)
            )
        ).one()
    now = time.time()
    push_home_oldest_age = (
        max(0.0, now - push_home_oldest.timestamp()) if push_home_oldest is not None else 0.0
    )
    push_relay_oldest_age = (
        max(0.0, now - push_relay_oldest.timestamp()) if push_relay_oldest is not None else 0.0
    )
    failure_total = int(await redis.get("metrics:counter:federation_delivery_failures") or 0)
    quota_rejections = int(
        await redis.get("metrics:counter:federation_inbox_quota_rejections") or 0
    )
    media_cache_quota_rejections = int(
        await redis.get("metrics:counter:federation_remote_media_cache_quota_rejections") or 0
    )
    raw_jobs = await redis.hgetall("metrics:jobs")  # type: ignore[misc]
    jobs: dict[str, dict[str, int]] = {}
    for raw_key, raw_value in raw_jobs.items():
        key = raw_key.decode() if isinstance(raw_key, bytes) else str(raw_key)
        name, separator, field = key.rpartition(":")
        if not separator or not METRIC_LABEL_RE.fullmatch(name):
            continue
        jobs.setdefault(name, {})[field] = int(raw_value)
    lines = [
        "# HELP kaede_up Whether the API process is running.",
        "# TYPE kaede_up gauge",
        _sample("kaede_up", 1, labels={"service": "api"}),
        "# HELP kaede_gateway_connected_sessions Current resumable gateway connections.",
        "# TYPE kaede_gateway_connected_sessions gauge",
        _sample("kaede_gateway_connected_sessions", connected),
        "# HELP kaede_federation_outbox_pending Events awaiting peer delivery.",
        "# TYPE kaede_federation_outbox_pending gauge",
        _sample("kaede_federation_outbox_pending", int(pending or 0)),
        "# HELP kaede_federation_outbox_failed Permanently failed outbox rows.",
        "# TYPE kaede_federation_outbox_failed gauge",
        _sample("kaede_federation_outbox_failed", int(failed or 0)),
        "# HELP kaede_federation_delivery_failures_total Failed federation delivery attempts.",
        "# TYPE kaede_federation_delivery_failures_total counter",
        _sample("kaede_federation_delivery_failures_total", failure_total),
        "# HELP kaede_federation_inbox_retained_events "
        "Retained remote federation idempotency rows.",
        "# TYPE kaede_federation_inbox_retained_events gauge",
        _sample("kaede_federation_inbox_retained_events", int(retained_events or 0)),
        "# HELP kaede_federation_inbox_retained_bytes Retained canonical remote event bytes.",
        "# TYPE kaede_federation_inbox_retained_bytes gauge",
        _sample("kaede_federation_inbox_retained_bytes", int(retained_bytes or 0)),
        "# HELP kaede_federation_inbox_capacity_events Configured instance-wide inbox row limit.",
        "# TYPE kaede_federation_inbox_capacity_events gauge",
        _sample(
            "kaede_federation_inbox_capacity_events",
            settings.federation_inbox_max_events_total,
        ),
        "# HELP kaede_federation_inbox_capacity_bytes Configured instance-wide inbox byte limit.",
        "# TYPE kaede_federation_inbox_capacity_bytes gauge",
        _sample(
            "kaede_federation_inbox_capacity_bytes",
            settings.federation_inbox_max_bytes_total,
        ),
        "# HELP kaede_federation_inbox_quota_rejections_total "
        "Events deferred by retained federation storage quotas.",
        "# TYPE kaede_federation_inbox_quota_rejections_total counter",
        _sample("kaede_federation_inbox_quota_rejections_total", quota_rejections),
        "# HELP kaede_federation_replica_retained_rows Trigger-accounted remote guild rows.",
        "# TYPE kaede_federation_replica_retained_rows gauge",
        _sample("kaede_federation_replica_retained_rows", int(replica_rows or 0)),
        "# HELP kaede_federation_replica_retained_bytes Estimated remote guild SQL bytes.",
        "# TYPE kaede_federation_replica_retained_bytes gauge",
        _sample("kaede_federation_replica_retained_bytes", int(replica_bytes or 0)),
        "# HELP kaede_federation_replica_quota_paused_guilds "
        "Remote guilds paused by storage limits.",
        "# TYPE kaede_federation_replica_quota_paused_guilds gauge",
        _sample(
            "kaede_federation_replica_quota_paused_guilds",
            int(quota_paused_guilds or 0),
        ),
        "# HELP kaede_video_encode_due Attached videos ready to encode.",
        "# TYPE kaede_video_encode_due gauge",
        _sample("kaede_video_encode_due", video_due),
        "# HELP kaede_video_encode_occupied Slots occupied by leases or retry backoff.",
        "# TYPE kaede_video_encode_occupied gauge",
        _sample("kaede_video_encode_occupied", video_occupied),
        "# HELP kaede_video_encode_failed Parked jobs after permanent failure.",
        "# TYPE kaede_video_encode_failed gauge",
        _sample("kaede_video_encode_failed", video_failed),
        "# HELP kaede_video_encode_slots Configured instance-wide encoder slots.",
        "# TYPE kaede_video_encode_slots gauge",
        _sample("kaede_video_encode_slots", settings.media_video_encode_slots),
        "# HELP kaede_federation_remote_media_cached_bytes Current remote-media objects.",
        "# TYPE kaede_federation_remote_media_cached_bytes gauge",
        _sample("kaede_federation_remote_media_cached_bytes", cached),
        "# HELP kaede_federation_remote_media_reserved_bytes Pending writes or deletion.",
        "# TYPE kaede_federation_remote_media_reserved_bytes gauge",
        _sample("kaede_federation_remote_media_reserved_bytes", reserved),
        "# HELP kaede_federation_remote_media_cache_capacity_bytes "
        "Configured retained remote-media LRU ceiling.",
        "# TYPE kaede_federation_remote_media_cache_capacity_bytes gauge",
        _sample(
            "kaede_federation_remote_media_cache_capacity_bytes",
            settings.media_remote_cache_bytes,
        ),
        "# HELP kaede_federation_remote_media_cache_quota_rejections_total "
        "Remote-media cache admissions deferred at the hard ceiling.",
        "# TYPE kaede_federation_remote_media_cache_quota_rejections_total counter",
        _sample(
            "kaede_federation_remote_media_cache_quota_rejections_total",
            media_cache_quota_rejections,
        ),
        "# HELP kaede_search_index_pending_messages Messages awaiting search projection.",
        "# TYPE kaede_search_index_pending_messages gauge",
        _sample("kaede_search_index_pending_messages", int(search_pending or 0)),
        "# HELP kaede_search_index_retrying_messages Search projections delayed by errors.",
        "# TYPE kaede_search_index_retrying_messages gauge",
        _sample("kaede_search_index_retrying_messages", int(search_failed or 0)),
        "# HELP kaede_push_home_outbox_pending Content-free wakes awaiting relay acceptance.",
        "# TYPE kaede_push_home_outbox_pending gauge",
        _sample("kaede_push_home_outbox_pending", int(push_home_pending or 0)),
        "# HELP kaede_push_home_outbox_oldest_age_seconds Age of the oldest home wake.",
        "# TYPE kaede_push_home_outbox_oldest_age_seconds gauge",
        _sample("kaede_push_home_outbox_oldest_age_seconds", push_home_oldest_age),
        "# HELP kaede_push_relay_queue_pending Wakes awaiting the platform provider.",
        "# TYPE kaede_push_relay_queue_pending gauge",
        _sample("kaede_push_relay_queue_pending", int(push_relay_pending or 0)),
        "# HELP kaede_push_relay_queue_oldest_age_seconds Age of the oldest relay wake.",
        "# TYPE kaede_push_relay_queue_oldest_age_seconds gauge",
        _sample("kaede_push_relay_queue_oldest_age_seconds", push_relay_oldest_age),
        "# HELP kaede_job_duration_seconds_total Cumulative observed task duration.",
        "# TYPE kaede_job_duration_seconds_total counter",
        "# HELP kaede_job_runs_total Observed task executions.",
        "# TYPE kaede_job_runs_total counter",
        "# HELP kaede_job_failures_total Observed failed task executions.",
        "# TYPE kaede_job_failures_total counter",
        "# HELP kaede_job_last_duration_seconds Most recent observed task duration.",
        "# TYPE kaede_job_last_duration_seconds gauge",
    ]
    for name, values in sorted(jobs.items()):
        labels = {"job": name}
        lines.extend(
            [
                _sample(
                    "kaede_job_duration_seconds_total",
                    values.get("duration_us", 0) / 1_000_000,
                    labels=labels,
                ),
                _sample("kaede_job_runs_total", values.get("count", 0), labels=labels),
                _sample("kaede_job_failures_total", values.get("failures", 0), labels=labels),
                _sample(
                    "kaede_job_last_duration_seconds",
                    values.get("last_duration_us", 0) / 1_000_000,
                    labels=labels,
                ),
            ]
        )
    for unit, limit in (
        ("bytes", settings.federation_replica_max_bytes_total),
        ("rows", settings.federation_replica_max_rows_total),
    ):
        if limit is not None:
            lines.append(_sample(f"kaede_federation_replica_capacity_{unit}", limit))
    routing = WorkerRouting.resolve(settings.task_routes, settings.task_enabled_roles)
    queues = dict.fromkeys(routing.streams("taskiq"), 0)
    route = await redis.get("taskiq:last-scheduler-route")
    publishing = route in (settings.task_routes, settings.task_routes.encode())
    lines.append(_sample("kaede_scheduler_publishing", int(publishing)))
    # Take minima, never a sum. Multiple consumers can share a scratch volume.
    scratch = []
    counts = dict.fromkeys(("normal", "low", "critical", "unknown"), 0)
    async for worker in ready_workers(redis):
        if worker.get("legacy") and "taskiq" in queues:
            queues["taskiq"] += 1
        if worker.get("consume_roles"):
            for role in worker["roles"]:
                queue = f"taskiq:role:{role}"
                if queue in queues:
                    queues[queue] += 1
        reading = decode(json.dumps(worker.get("scratch")))
        if reading and abs(now - reading.sampled_at) <= STALE:
            scratch.append(reading)
            counts[reading.state] += 1
        else:
            counts["unknown"] += 1
    for queue, count in queues.items():
        lines.append(_sample("kaede_queue_ready_consumers", count, labels={"queue": queue}))
    for state, count in counts.items():
        lines.append(_sample("kaede_worker_scratch_consumers", count, labels={"state": state}))
    if scratch:
        lines.append(
            _sample("kaede_worker_scratch_min_free_bytes", min(r.free_bytes for r in scratch))
        )
        lines.append(
            _sample("kaede_worker_scratch_min_free_percent", min(r.free_percent for r in scratch))
        )
    if getattr(settings, "capacity_protection_enabled", False):
        for resource, row in (await monitored_readings(settings)).items():
            labels = {"resource": resource}
            state = row.state if row else "unknown"
            lines.append(_sample("kaede_capacity_state", 1, labels={**labels, "state": state}))
            if row:
                lines.append(
                    _sample(
                        "kaede_capacity_sample_timestamp_seconds", row.sampled_at, labels=labels
                    )
                )
                if state != "stale":
                    lines.append(
                        _sample("kaede_capacity_free_bytes", row.free_bytes, labels=labels)
                    )
                    lines.append(
                        _sample("kaede_capacity_free_percent", row.free_percent, labels=labels)
                    )
        lines.append(
            _sample("kaede_capacity_provider", 1, labels={"state": await provider_state(settings)})
        )
    return "\n".join(lines) + "\n"
