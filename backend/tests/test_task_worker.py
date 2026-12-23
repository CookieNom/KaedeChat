from __future__ import annotations

import os
from unittest.mock import AsyncMock

import pytest
from taskiq import NoResultError, TaskiqMessage, TaskiqResult

from app.core import task_worker


async def test_ack_only_removes_completed_stream_entry(redis_scope) -> None:
    redis, stream = redis_scope
    broker = task_worker.WorkerBroker(
        os.environ["TEST_REDIS_URL"], queue_name=stream, xread_count=2
    )
    await broker.startup()
    messages = broker.listen()
    try:
        for value in ["completed", "pending", "unread"]:
            await redis.xadd(stream, {"data": value})
        first = await anext(messages)
        await first.ack()
        assert [entry["data"] for _, entry in await redis.xrange(stream)] == ["pending", "unread"]
        assert (await redis.xpending(stream, "taskiq"))["pending"] == 1
    finally:
        await messages.aclose()
        await broker.shutdown()


@pytest.mark.parametrize(
    ("enabled", "attempt", "retry"),
    [(True, 0, True), (True, 1, True), (True, 2, False), (False, 0, False)],
)
async def test_retry_preserves_task_identity_and_budget(monkeypatch, enabled, attempt, retry):
    middleware = task_worker.WorkerMiddleware()
    broker = task_worker.WorkerBroker("redis://localhost").with_middlewares(middleware)
    kick = AsyncMock()
    monkeypatch.setattr(broker, "kick", kick)
    sleep = AsyncMock()
    monkeypatch.setattr(task_worker.asyncio, "sleep", sleep)
    message = TaskiqMessage(
        task_name="federation.guild_sync",
        task_id="abc",
        labels={"retry_on_error": enabled, "max_retries": 3, "_retries": attempt},
        args=["peer.example", 12],
        kwargs={},
    )
    error = RuntimeError()
    result = TaskiqResult(is_err=True, return_value=None, execution_time=1, error=error)
    await middleware.on_error(message, result, error)
    if retry:
        sleep.assert_awaited_once()
        assert 2**attempt <= sleep.await_args.args[0] < 2 ** (attempt + 1)
        kick.assert_awaited_once()
        queued = broker.formatter.loads(kick.await_args.args[0].message)
        assert queued.task_id == "abc"
        assert queued.args == message.args
        assert int(queued.labels["_retries"]) == attempt + 1
        assert isinstance(result.error, NoResultError)
    else:
        sleep.assert_not_awaited()
        kick.assert_not_awaited()
        assert result.error is error


async def test_worker_waits_for_dragonfly_loading_before_starting_lease(monkeypatch):
    from unittest.mock import Mock

    from redis.exceptions import BusyLoadingError, ConnectionError, OutOfMemoryError
    from taskiq import TaskiqState

    from app import tasks
    from app.core import snowflake

    settings = Mock(media_video_encode_slots=0)
    client = AsyncMock()
    lease = Mock(close=AsyncMock())
    acquire = AsyncMock(
        side_effect=[ConnectionError(), OutOfMemoryError(), BusyLoadingError(), lease]
    )
    sleep = AsyncMock()
    monkeypatch.setattr(tasks, "get_settings", lambda: settings)
    monkeypatch.setattr(tasks, "create_engine_and_sessionmaker", lambda _: (AsyncMock(), None))
    monkeypatch.setattr(tasks, "assert_schema_compatible", AsyncMock())
    monkeypatch.setattr(tasks.Redis, "from_url", Mock(return_value=client))
    monkeypatch.setattr(tasks.WorkerLease, "acquire", acquire)
    monkeypatch.setattr(snowflake.asyncio, "sleep", sleep)
    state = TaskiqState()
    try:
        await tasks.acquire_worker_snowflake(state)
        assert sleep.await_count == 3
        assert tasks._worker_snowflake is not None
    finally:
        await tasks.release_worker_snowflake(state)
    lease.close.assert_awaited_once()
    client.aclose.assert_awaited_once()


async def test_static_and_animated_media_share_capacity(monkeypatch):
    import asyncio
    from inspect import unwrap

    from app import tasks

    monkeypatch.setattr(tasks, "_media_slot", asyncio.Semaphore(1))
    active = 0

    async def process(identifier, domain, *, allow_slow_animation):
        nonlocal active
        active += 1
        await asyncio.sleep(0)
        assert active == 1
        active -= 1
        return allow_slow_animation

    monkeypatch.setattr(tasks, "_run_media_process", process)
    assert await asyncio.gather(
        unwrap(tasks.media_process.original_func)(1, "test.example"),
        unwrap(tasks.media_process_animation.original_func)(2, "test.example"),
    ) == [False, True]


def test_role_catalog_covers_every_task():
    from app import tasks
    from app.core.worker_roles import TASK_ROLES

    assert set(tasks.broker.get_all_tasks()) == TASK_ROLES.keys()


def test_invalid_worker_layouts_fail_before_claiming():
    from app.core.worker_roles import WorkerRouting

    for roles in ("", "chat,typo", "chat,chat"):
        with pytest.raises(ValueError):
            WorkerRouting.resolve("roles", assigned=roles)
    with pytest.raises(ValueError, match="combined"):
        WorkerRouting.resolve("roles", assigned="chat", drain_legacy=True)
    with pytest.raises(ValueError, match="required"):
        WorkerRouting.resolve("roles", enabled="chat")
    assert WorkerRouting.resolve("roles", assigned="video").streams("test") == []


async def test_split_reclaim_and_merge_streams(redis_scope):
    import asyncio

    from taskiq.message import BrokerMessage

    from app.core.worker_health import worker_status
    from app.core.worker_roles import WorkerRouting

    redis, prefix = redis_scope

    def make(roles=None, *, drain=False):
        return task_worker.WorkerBroker(
            os.environ["TEST_REDIS_URL"],
            queue_name=prefix,
            routing=WorkerRouting.resolve("roles", assigned=roles, drain_legacy=drain),
            idle_timeout=0,
            xread_block=100,
        )

    combined = make(drain=True)
    split = make("chat")
    replacement = make("chat,maintenance")
    scheduled = BrokerMessage(
        task_id="scheduled",
        task_name="presence.schedule_sweep",
        message=b"one",
        labels={"schedule_id": "same", "queue_name": "untrusted"},
    )
    try:
        async with asyncio.timeout(5):
            # Enqueue before consumer startup, with two overlapping schedulers.
            await asyncio.gather(combined.kick(scheduled), split.kick(scheduled))
            await combined.kick(
                scheduled.model_copy(update={"task_name": "email.outbox_drain", "labels": {}})
            )
            await redis.xadd(prefix, {"data": "legacy"})
            await split.startup()
            listener = split.listen()
            pending = await anext(listener)
            assert pending.data == b"one"
            await listener.aclose()
            await replacement.startup()
            resumed = replacement.listen()
            claimed = await anext(resumed)
            assert claimed.data == pending.data
            await pending.ack()
            assert await redis.xlen(prefix + ":role:chat") == 1
            await claimed.ack()
            await resumed.aclose()
            assert await redis.xlen(prefix + ":role:chat") == 0
            assert await redis.xlen(prefix + ":role:email") == 1
            assert await redis.xlen(prefix) == 1
            combined.is_worker_process = True
            await combined.startup()
            report = await worker_status(redis, combined.routing, prefix)
            assert report["ready"] and report["scheduler_route"] == "roles"
            assert not report["legacy_drained"]
            merged = combined.listen()
            for _ in range(2):
                message = await anext(merged)
                await message.ack()
            await merged.aclose()
            assert (await worker_status(redis, combined.routing, prefix))["legacy_drained"]
            assert await redis.xlen(prefix) == await redis.xlen(prefix + ":role:email") == 0
    finally:
        for broker in (combined, split, replacement):
            await broker.shutdown()
    assert not (await worker_status(redis, combined.routing, prefix))["ready"]


def test_pool_preflight_uses_only_assigned_role_credentials():
    from .test_settings import production_settings

    common = dict(
        service_role="worker",
        task_routes="roles",
        media_s3_access_key=None,
        media_s3_secret_key=None,
        smtp_url=None,
        push_enabled=True,
        search_enabled=True,
        voice_enabled=True,
        photodna_enabled=True,
    )
    assert production_settings(worker_roles="chat", **common).domain == "chat.example.com"
    for role, failure in (
        ("media", "media S3 credentials"),
        ("email", "smtp_url"),
        ("push", "push_fcm_service_account"),
        ("voice", "voice_api_key"),
        ("search", "search_master_key"),
    ):
        with pytest.raises(ValueError, match=failure):
            production_settings(worker_roles="chat," + role, **common)


async def test_scanner_readiness_does_not_imply_fresh_signatures(monkeypatch):
    from datetime import UTC, datetime, timedelta

    from app.media import clamav_health

    today = datetime.now(UTC)
    recent = today - timedelta(hours=1)
    stale = today - timedelta(hours=50)
    version = "ClamAV 1.5.3/28000/"
    command = AsyncMock(
        side_effect=[
            "PONG",
            "COMMAND UNAVAILABLE",
            "PONG",
            version + recent.strftime("%a %b %d %H:%M:%S %Y"),
            "PONG",
            version + stale.strftime("%a %b %d %H:%M:%S %Y"),
            TimeoutError(),
        ]
    )
    monkeypatch.setattr(clamav_health, "_command", command)
    for expected in ("unknown", "fresh", "stale"):
        report = await clamav_health.scanner_status("clamav", 3310, 48)
        assert report["ready"] and report["signatures"] == expected
    report = await clamav_health.scanner_status("clamav", 3310, 48)
    assert not report["ready"] and report["signatures"] == "unknown"
