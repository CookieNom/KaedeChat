from __future__ import annotations

import os
from unittest.mock import AsyncMock

import pytest
from taskiq import NoResultError, TaskiqMessage, TaskiqResult

from app.core import task_worker


async def test_ack_only_removes_completed_stream_entry(redis_scope, monkeypatch) -> None:
    from app import tasks
    from app.core.snowflake import SnowflakeGenerator, WorkerLease

    redis, stream = redis_scope
    broker = task_worker.WorkerBroker(
        os.environ["TEST_REDIS_URL"], queue_name=stream, xread_count=2
    )
    store = AsyncMock()
    store.eval.return_value = 1
    generator = SnowflakeGenerator(WorkerLease(store, worker_id=0, owner="consumer"))
    monkeypatch.setattr(tasks, "_worker_snowflake", generator)
    broker.ready_check = tasks.worker_ready
    await broker.startup()
    messages = broker.listen()
    try:
        for value in ["completed", "pending", "unread"]:
            await redis.xadd(stream, {"data": value})
        first = await anext(messages)
        await first.ack()
        assert [entry["data"] for _, entry in await redis.xrange(stream)] == ["pending", "unread"]
        assert (await redis.xpending(stream, "taskiq"))["pending"] == 1
        # Simulate a cold broker between deliveries in one XREADGROUP batch.
        assert generator.available
        store.eval.return_value = 0
        with pytest.raises(RuntimeError, match="worker lease"):
            await anext(messages)
        assert not generator.available
        with pytest.raises(RuntimeError, match="worker lease"):
            await anext(broker.listen())
        assert (await redis.xpending(stream, "taskiq"))["pending"] == 1
        assert await redis.xlen(stream) == 2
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


async def test_concurrent_retries_retire_only_their_own_claims(redis_scope, monkeypatch):
    import asyncio

    from taskiq.receiver import Receiver

    redis, prefix = redis_scope
    broker = task_worker.WorkerBroker(
        os.environ["TEST_REDIS_URL"], queue_name=prefix, xread_count=2
    ).with_middlewares(task_worker.WorkerMiddleware())
    monkeypatch.setattr(task_worker, "retry_delay", lambda _: 0)
    barrier = asyncio.Barrier(2)

    @broker.task(task_name="presence.schedule_sweep", retry_on_error=True, max_retries=2)
    async def fail(value: int) -> None:
        await barrier.wait()
        raise RuntimeError("retry")

    await broker.startup()
    listener = broker.listen()
    try:
        async with asyncio.timeout(10):
            ids = {(await fail.kiq(value)).task_id: value for value in (1, 2)}
            claims = [await anext(listener) for _ in ids]
            # Simulate a crash after on_error but before the normal ack.
            for claim in claims:
                claim.ack = AsyncMock(side_effect=RuntimeError("ack interrupted"))
            receiver = Receiver(broker)
            results = await asyncio.gather(
                *(receiver.callback(claim) for claim in claims), return_exceptions=True
            )
            assert [str(result) for result in results] == ["ack interrupted"] * 2
            assert (await redis.xpending(prefix, "taskiq"))["pending"] == 0
            retries = await redis.xrange(prefix)
            assert len(retries) == 2
            for _, fields in retries:
                retry = broker.formatter.loads(fields["data"].encode())
                assert retry.args == [ids.pop(retry.task_id)]
                assert int(retry.labels["_retries"]) == 1
    finally:
        await listener.aclose()
        await broker.shutdown()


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
    destination = make()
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
            report = await worker_status(redis, combined.routing, prefix)
            assert report["ready"] and not report["legacy_drained"]
            assert "chat" in report["missing_destinations"]
            destination.is_worker_process = True
            await destination.startup()
            assert (await worker_status(redis, combined.routing, prefix))["legacy_drained"]
            assert await redis.xlen(prefix) == await redis.xlen(prefix + ":role:email") == 0
            # A partial broker restore can leave live worker leases without
            # their stream. The combined worker must not retire on that basis.
            stream = prefix + ":role:chat"
            assert await redis.delete(stream) == 1
            report = await worker_status(redis, combined.routing, prefix)
            assert not report["ready"] and not report["legacy_drained"]
            assert report["unsafe_streams"] == [stream]
            assert not await redis.exists(stream)
            await redis.xadd(stream, {"data": "after-restore"})
            assert not (await worker_status(redis, combined.routing, prefix))["ready"]
            await destination.shutdown()
            await destination.startup()
            assert (await worker_status(redis, combined.routing, prefix))["legacy_drained"]
            restarted = destination.listen()
            recovered = await anext(restarted)
            assert recovered.data == b"after-restore"
            await recovered.ack()
            await restarted.aclose()
    finally:
        for broker in (combined, split, replacement, destination):
            await broker.shutdown()
    assert not (await worker_status(redis, combined.routing, prefix))["ready"]


async def test_interrupted_pool_cutover_retries_and_rollback(redis_scope, monkeypatch):
    import asyncio

    from app.core.worker_health import worker_status
    from app.core.worker_roles import ROLES, WorkerRouting

    redis, prefix = redis_scope
    remaining = ",".join(sorted(ROLES - {"chat"}))

    def make(routing):
        broker = task_worker.WorkerBroker(
            os.environ["TEST_REDIS_URL"],
            queue_name=prefix,
            routing=routing,
            idle_timeout=0,
            xread_block=100,
        )
        broker.is_worker_process = True
        return broker

    old = make(WorkerRouting.resolve())
    bridge = make(WorkerRouting.resolve("roles", drain_legacy=True))
    chat = make(WorkerRouting.resolve("roles", assigned="chat"))
    other = make(WorkerRouting.resolve("roles", assigned=remaining))
    merged = make(WorkerRouting.resolve("roles"))
    middleware = task_worker.WorkerMiddleware()
    bridge.with_middlewares(middleware)
    monkeypatch.setattr(task_worker, "retry_delay", lambda attempt: 0)
    original = TaskiqMessage(
        task_name="presence.schedule_sweep",
        task_id="stable",
        args=[],
        kwargs={},
        labels={"retry_on_error": True, "schedule_id": "once"},
    )

    async def status(*pools):
        return await worker_status(redis, bridge.routing, prefix, required_pools=pools)

    try:
        async with asyncio.timeout(10):
            await bridge.startup()
            await old.kick(old.formatter.dumps(original))
            draining = bridge.listen()
            claim = await anext(draining)
            assert (await redis.xpending(prefix, "taskiq"))["pending"] == 1
            error = RuntimeError()
            result = TaskiqResult(is_err=True, return_value=None, execution_time=1, error=error)
            await middleware.on_error(bridge.formatter.loads(claim.data), result, error)
            assert isinstance(result.error, NoResultError)
            # The worker can die before Taskiq calls ack. A published retry
            # must already have retired its source, even across streams.
            await draining.aclose()
            assert await redis.xlen(prefix) == 0
            assert await redis.xlen(prefix + ":role:chat") == 1
            await chat.startup()
            assert not (await status("chat", remaining))["ready"]
            await other.startup()
            report = await status("chat", remaining)
            assert report["ready"] and report["recent_legacy_activity"]
            assert report["recent_role_activity"]  # The bridge published a retry.
            await redis.delete(prefix + ":recent-roles")
            assert not report["legacy_drained"]
            # Hand over the scheduler while the previous firing's retry is
            # still pending. Use another cron task to avoid minute-boundary races.
            await redis.delete(prefix + ":scheduler")
            scheduled = original.model_copy(update={"task_name": "email.outbox_sweep"})
            await chat.kick(chat.formatter.dumps(scheduled))
            assert (await status())["scheduler_route"] == "roles"
            assert (await status())["recent_role_activity"]
            assert not (await status())["legacy_drained"]
            await redis.delete(prefix + ":recent-legacy")
            assert (await status("chat", remaining))["legacy_drained"]
            email = other.listen()
            claim = await anext(email)
            assert other.formatter.loads(claim.data).task_name == "email.outbox_sweep"
            await claim.ack()
            await email.aclose()
            # Even a brief legacy API write that drains immediately must veto retirement.
            api_task = original.model_copy(update={"labels": {}})
            await old.kick(old.formatter.dumps(api_task))
            draining = old.listen()
            claim = await anext(draining)
            await claim.ack()
            await draining.aclose()
            assert await redis.xlen(prefix) == 0
            assert not (await status())["legacy_drained"]
            await redis.delete(prefix + ":recent-legacy")
            assert (await status())["legacy_drained"]
            await bridge.shutdown()
            interrupted = chat.listen()
            pending = await anext(interrupted)
            await interrupted.aclose()
            await chat.shutdown()
            assert not (await status("chat", remaining))["ready"]
            # Roll back to a merged consumer on the same role streams.
            await merged.startup()
            assert (await status())["ready"]
            assert not (await status("chat", remaining))["ready"]
            resumed = merged.listen()
            retry = await anext(resumed)
            decoded = merged.formatter.loads(retry.data)
            assert decoded.task_id == original.task_id and int(decoded.labels["_retries"]) == 1
            # A slow handler that lost its claim cannot enqueue another retry.
            stale = task_worker.WorkerMiddleware(default_retry_count=5)
            chat.with_middlewares(stale)
            await stale.on_error(chat.formatter.loads(pending.data), result, error)
            assert await redis.xlen(prefix + ":role:chat") == 1
            await pending.ack()
            assert (await redis.xpending(prefix + ":role:chat", "taskiq"))["pending"] == 1
            await retry.ack()
            await resumed.aclose()
            assert await redis.xlen(prefix + ":role:chat") == 0
            # Rollback has switched producers back to the shared queue.
            # A late role write must remain visible after its immediate ack.
            await redis.delete(prefix + ":recent-roles", prefix + ":scheduler")
            await old.startup()
            await old.kick(old.formatter.dumps(scheduled))
            report = await worker_status(redis, old.routing, prefix)
            assert report["scheduler_route"] == "legacy" and not report["recent_role_activity"]
            await merged.kick(merged.formatter.dumps(api_task))
            retiring = merged.listen()
            late = await anext(retiring)
            await late.ack()
            await retiring.aclose()
            assert await redis.xlen(prefix + ":role:chat") == 0
            assert (await worker_status(redis, old.routing, prefix))["recent_role_activity"]
            assert 0 < await redis.ttl(prefix + ":recent-roles") <= 100
    finally:
        for broker in (old, bridge, chat, other, merged):
            await broker.shutdown()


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


@pytest.mark.skipif(not os.path.exists("/proc/self/stat"), reason="Linux container probe")
def test_local_readiness_rejects_stale_leases_and_reused_pids(tmp_path, monkeypatch):
    from app.core import worker_probe

    monkeypatch.setattr(worker_probe.tempfile, "tempdir", str(tmp_path))
    probe = worker_probe.WorkerProbe()
    pulse = worker_probe.WorkerProbe(live=True)
    pulse.update(True)
    assert worker_probe.ready_processes(live=True) == 1
    assert worker_probe.ready_processes() == 0
    probe.update(True)
    assert probe.marker and worker_probe.ready_processes() == 1
    # Old files may survive a container restart in the same pod.
    (tmp_path / f"kaede-worker-ready-{os.getpid()}-wrong-start-old").touch()
    (tmp_path / "kaede-worker-ready-99999999-42-dead").touch()
    os.utime(probe.marker, (1, 1))
    assert worker_probe.ready_processes() == 0
    probe.update(True)
    assert worker_probe.ready_processes() == 1
    probe.marker.unlink()
    probe.update(True)
    assert worker_probe.ready_processes() == 1
    probe.update(False)
    assert worker_probe.ready_processes() == 0
    assert worker_probe.ready_processes(live=True) == 1
    assert pulse.marker
    os.utime(pulse.marker, (1, 1))
    assert worker_probe.ready_processes(live=True) == 0


@pytest.mark.parametrize(
    ("failure", "attempts"),
    [(RuntimeError("incompatible schema"), 1), (ConnectionRefusedError(), 4)],
)
def test_worker_startup_failure_exits_before_listening(monkeypatch, tmp_path, failure, attempts):
    from unittest.mock import Mock

    from app.core import worker_start

    check = AsyncMock(side_effect=failure)
    listener = Mock()
    ready = tmp_path / "ready"
    ready.touch()
    monkeypatch.setattr(worker_start, "READY", ready)
    monkeypatch.setattr(worker_start, "validate", check)
    monkeypatch.setattr(worker_start.asyncio, "sleep", AsyncMock())
    monkeypatch.setattr(worker_start, "start_listen", listener)
    with pytest.raises(type(failure)):
        worker_start.main()
    assert not ready.exists()
    assert check.await_count == attempts
    listener.assert_not_called()
