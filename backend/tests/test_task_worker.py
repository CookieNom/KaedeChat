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
