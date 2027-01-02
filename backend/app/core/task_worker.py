"""Taskiq routing and recovery for one consumer group per role stream."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import resource
import time
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import suppress
from contextvars import ContextVar
from dataclasses import asdict
from typing import Any, NamedTuple, cast

from redis.asyncio import Redis
from redis.exceptions import RedisError, ResponseError
from taskiq import AckableMessage, NoResultError, SimpleRetryMiddleware, TaskiqMessage, TaskiqResult
from taskiq.formatters.proxy_formatter import ProxyFormatter
from taskiq.message import BrokerMessage
from taskiq_redis import RedisStreamBroker

from app.core.capacity import scratch_reading
from app.core.retry import retry_delay
from app.core.transport import BROKER_TCP
from app.core.worker_probe import HEARTBEAT_SECONDS, WorkerProbe
from app.core.worker_roles import TASK_ROLES, WorkerRouting

logger = logging.getLogger(__name__)

# A proxy may keep acknowledging TCP while a blocked XREADGROUP never
# returns. Let the supervisor replace that worker and reclaim pending work.
STREAM_REPLY_GRACE = 10

# taskiq-redis 1.1.2 only XACKs. A MAXLEN cap can discard undelivered or
# pending work. Remove exactly the entry acknowledged by our sole group.
_ACK_AND_DELETE = """
local pending = redis.call('XPENDING', KEYS[1], ARGV[1], ARGV[2], ARGV[2], 1)
if #pending == 0 or pending[1][2] ~= ARGV[3] then return 0 end
if #KEYS == 3 then
    redis.call('SET', KEYS[3], '1', 'EX', 100)
    redis.call('XADD', KEYS[2], '*', 'data', ARGV[4])
end
if redis.call('XACK', KEYS[1], ARGV[1], ARGV[2]) == 1 then
    return redis.call('XDEL', KEYS[1], ARGV[2])
end
return 0
"""


# Cron schedules in Kaede have one firing per named task per UTC minute.
# A lease alone cannot fence a delayed sender after the lease changes hands.
# Check leadership, enqueue and record the firing in one broker operation.
_SCHEDULE_ONCE = """
redis.call('SET', KEYS[5], '1', 'EX', 100)
local current = redis.call('GET', KEYS[2])
if current and current ~= ARGV[1] then return 0 end
redis.call('SET', KEYS[2], ARGV[1], 'EX', 15)
redis.call('SET', KEYS[4], ARGV[3], 'EX', 100)
local minute = math.floor(tonumber(redis.call('TIME')[1]) / 60)
if tonumber(redis.call('GET', KEYS[3])) == minute then return 0 end
redis.call('XADD', KEYS[1], '*', 'data', ARGV[2])
redis.call('SET', KEYS[3], minute, 'EX', 120)
return 1
"""


class _Delivery(bytes):
    """The receipt stays local and cannot be chosen by a producer."""

    stream: str
    identifier: str


class _Receipt(NamedTuple):
    consumer: str
    task_id: str
    attempt: int
    stream: str
    identifier: str


_receipt: ContextVar[_Receipt | None] = ContextVar("taskiq_receipt", default=None)


class _WorkerFormatter(ProxyFormatter):
    def __init__(self, broker: WorkerBroker) -> None:
        super().__init__(broker)
        self.consumer = broker.consumer_name

    def loads(self, message: bytes) -> TaskiqMessage:
        decoded = super().loads(message)
        # The listener can prefetch many jobs. Bind the receipt only when
        # Taskiq decodes this delivery in its own execution coroutine.
        if isinstance(message, _Delivery):
            _receipt.set(
                _Receipt(
                    self.consumer,
                    decoded.task_id,
                    int(decoded.labels.get("_retries", 0)),
                    message.stream,
                    message.identifier,
                )
            )
        else:
            _receipt.set(None)
        return decoded


class WorkerBroker(RedisStreamBroker):
    def __init__(
        self,
        url: str,
        *,
        routing: WorkerRouting | None = None,
        queue_name: str = "taskiq",
        xread_block: int = 2000,
        **kwargs: Any,
    ) -> None:
        self.routing = routing or WorkerRouting.resolve()
        self._health_task: asyncio.Task[None] | None = None
        self._live_task: asyncio.Task[None] | None = None
        self._probe = WorkerProbe() if os.getenv("KAEDE_WORKER_PROBE") == "1" else None
        self.ready_check: Callable[[], Awaitable[bool]] | None = None
        self.prefix = queue_name
        self.streams = self.routing.streams(queue_name)
        kwargs.setdefault("socket_timeout", xread_block / 1000 + STREAM_REPLY_GRACE)
        super().__init__(
            url=url,
            xread_block=xread_block,
            queue_name=self.streams[0] if self.streams else queue_name,
            consumer_id="0",
            additional_streams=dict.fromkeys(self.streams[1:], ">"),
            **(BROKER_TCP | kwargs),
        )

        self.formatter = _WorkerFormatter(self)

    @property
    def readiness_key(self) -> str:
        return f"{self.prefix}:ready:{self.consumer_name}"

    async def _refresh_readiness(self) -> None:
        scratch = scratch_reading()
        payload = json.dumps(
            {
                "scratch": asdict(scratch) if scratch else {"state": "unknown"},
                "roles": sorted(self.routing.roles),
                "legacy": self.routing.consume_legacy,
                "publish_roles": self.routing.publish_roles,
                "consume_roles": self.routing.consume_roles,
            }
        )
        async with Redis(connection_pool=self.connection_pool) as client:
            if self.ready_check is None or await self.ready_check():
                await client.set(self.readiness_key, payload, ex=3 * HEARTBEAT_SECONDS)
                if self._probe:
                    self._probe.update(True)
            else:
                if self._probe:
                    self._probe.update(False)
                await client.delete(self.readiness_key)

    async def _heartbeat(self) -> None:
        while True:
            await asyncio.sleep(HEARTBEAT_SECONDS)
            try:
                await self._refresh_readiness()
            except (RedisError, OSError):
                logger.warning("worker readiness lease unavailable")

    async def _liveness(self) -> None:
        # Keep ticking independently of broker I/O and Snowflake ownership.
        pulse = WorkerProbe(live=True)
        try:
            while True:
                with suppress(OSError):
                    pulse.update(True)
                await asyncio.sleep(HEARTBEAT_SECONDS)
        finally:
            with suppress(OSError):
                pulse.update(False)

    async def startup(self) -> None:
        await super().startup()
        if self.is_worker_process and self._health_task is None:
            await self._refresh_readiness()
            self._health_task = asyncio.create_task(self._heartbeat())
        if (
            self._probe
            and (self.is_worker_process or self.is_scheduler_process)
            and self._live_task is None
        ):
            self._live_task = asyncio.create_task(self._liveness())

    async def shutdown(self) -> None:
        if self._live_task is not None:
            self._live_task.cancel()
            await asyncio.gather(self._live_task, return_exceptions=True)
            self._live_task = None
        if self._health_task is not None:
            self._health_task.cancel()
            await asyncio.gather(self._health_task, return_exceptions=True)
            self._health_task = None
            if self._probe:
                with suppress(OSError):
                    self._probe.update(False)
            with suppress(RedisError, TimeoutError):
                async with (
                    asyncio.timeout(2),
                    Redis(connection_pool=self.connection_pool) as client,
                ):
                    await client.delete(self.readiness_key)
        await super().shutdown()

    async def _declare_consumer_group(self) -> None:
        # Producers can run before consumers. Start at the beginning, never at
        # '$', and fail startup if a second group could lose work to our XDEL.
        async with Redis(connection_pool=self.connection_pool) as client:
            for stream in self.streams:
                try:
                    await client.xgroup_create(
                        stream, self.consumer_group_name, id="0", mkstream=True
                    )
                except ResponseError as exc:
                    if "BUSYGROUP" not in str(exc):
                        raise
                groups = await client.xinfo_groups(stream)
                if len(groups) != 1:
                    raise RuntimeError(f"unexpected consumer groups for {stream}")

    async def kick(self, message: BrokerMessage) -> None:
        role = TASK_ROLES[message.task_name]
        scheduled = "schedule_id" in message.labels and not int(message.labels.get("_retries", 0))
        if self.routing.publish_roles and role not in self.routing.enabled:
            if scheduled:
                return
            raise ValueError(f"cannot send {message.task_name} to disabled role {role}")
        stream = f"{self.prefix}:role:{role}" if self.routing.publish_roles else self.prefix
        route = "roles" if self.routing.publish_roles else "legacy"
        activity = f"{self.prefix}:recent-{route}"
        async with Redis(connection_pool=self.connection_pool) as client:
            receipt = _receipt.get()
            if (
                receipt is not None
                and receipt.consumer == self.consumer_name
                and receipt.task_id == message.task_id
                and receipt.attempt + 1 == int(message.labels.get("_retries", 0))
            ):
                # Publish and retire the original under the same ownership
                # check. A crash before Taskiq's later ack cannot fork retries.
                await cast(
                    Awaitable[int],
                    client.eval(
                        _ACK_AND_DELETE,
                        3,
                        receipt.stream,
                        stream,
                        activity,
                        self.consumer_group_name,
                        receipt.identifier,
                        self.consumer_name,
                        cast(Any, message.message),
                    ),
                )
            elif scheduled:
                await cast(
                    Awaitable[int],
                    client.eval(
                        _SCHEDULE_ONCE,
                        5,
                        stream,
                        f"{self.prefix}:scheduler",
                        f"{self.prefix}:scheduled:{message.task_name}",
                        f"{self.prefix}:last-scheduler-route",
                        activity,
                        self.consumer_name,
                        cast(Any, message.message),
                        route,
                    ),
                )
            else:
                # In either direction a retiring publisher can still be
                # active even when its queue empties between two checks.
                async with client.pipeline(transaction=True) as pipe:
                    pipe.set(activity, "1", ex=100)
                    pipe.xadd(stream, {b"data": message.message})
                    await pipe.execute()

    async def _require_consumer(self) -> None:
        # A lost Snowflake lease never becomes valid again. Let the worker
        # supervisor restart acquisition. Pending entries remain reclaimable.
        if self.ready_check is not None and not await self.ready_check():
            raise RuntimeError("worker lease or video poller unavailable")

    def _delivery(self, data: bytes, identifier: str, stream: str) -> AckableMessage:
        payload = _Delivery(data)
        payload.stream = stream
        payload.identifier = identifier
        return AckableMessage(data=payload, ack=self._ack_generator(identifier, stream))

    async def _listen_streams(self) -> AsyncGenerator[AckableMessage, None]:
        if not self.streams:
            # Video-only processes own the PostgreSQL poll loop.
            while True:
                await self._require_consumer()
                await asyncio.sleep(HEARTBEAT_SECONDS)
        # Redis XAUTOCLAIM already claims atomically. An unbounded distributed
        # listener lock can survive a killed worker and prevent all recovery.
        next_claim = 0.0
        cursors = dict.fromkeys(self.streams, b"0-0")
        async with Redis(connection_pool=self.connection_pool) as client:
            while True:
                if time.monotonic() >= next_claim:
                    # Avoid multiplying every delivery by the number of roles.
                    # Walk another page promptly when an idle scan was truncated.
                    next_claim = time.monotonic() + min(15.0, self.idle_timeout / 1000)
                    for stream in self.streams:
                        await self._require_consumer()
                        pending = await client.xautoclaim(
                            stream,
                            self.consumer_group_name,
                            self.consumer_name,
                            self.idle_timeout,
                            start_id=cursors[stream],
                            count=self.unacknowledged_batch_size,
                        )
                        cursors[stream] = pending[0]
                        for identifier, values in pending[1]:
                            await self._require_consumer()
                            yield self._delivery(values[b"data"], identifier, stream)
                        if pending[0] != b"0-0":
                            next_claim = 0.0
                await self._require_consumer()
                batches = await client.xreadgroup(
                    self.consumer_group_name,
                    self.consumer_name,
                    dict.fromkeys(self.streams, ">"),
                    block=self.block,
                    count=self.count,
                )
                for stream, entries in batches:
                    for identifier, values in entries:
                        await self._require_consumer()
                        yield self._delivery(values[b"data"], identifier, stream)

    async def listen(self) -> AsyncGenerator[AckableMessage, None]:
        # The receiver calls listen only after broker startup, including schema
        # checks, Snowflake acquisition and consumer-group initialization.
        if not self.is_worker_process or os.getenv("KAEDE_WORKER_START_READY") != "1":
            async for message in self._listen_streams():
                yield message
            return

        from app.core.worker_start import READY

        async def heartbeat() -> None:
            while True:
                if self.ready_check is not None and not await self.ready_check():
                    READY.unlink(missing_ok=True)
                else:
                    READY.touch()
                await asyncio.sleep(3)

        pulse = asyncio.create_task(heartbeat())
        try:
            async for message in self._listen_streams():
                yield message
        finally:
            pulse.cancel()
            await asyncio.gather(pulse, return_exceptions=True)
            READY.unlink(missing_ok=True)

    def _ack_generator(self, id: str, queue_name: str) -> Callable[[], Awaitable[None]]:
        async def acknowledge() -> None:
            async with Redis(connection_pool=self.connection_pool) as client:
                await cast(
                    Awaitable[int],
                    client.eval(
                        _ACK_AND_DELETE,
                        1,
                        queue_name,
                        self.consumer_group_name,
                        id,
                        self.consumer_name,
                    ),
                )

        return acknowledge


class WorkerMiddleware(SimpleRetryMiddleware):
    async def on_error(
        self, message: TaskiqMessage, result: TaskiqResult[Any], exception: BaseException
    ) -> None:
        if isinstance(exception, asyncio.CancelledError):
            # Do not let Taskiq acknowledge interrupted work on shutdown.
            raise exception
        if isinstance(exception, NoResultError):
            return
        attempt = int(message.labels.get("_retries", 0))
        limit = int(message.labels.get("max_retries", self.default_retry_count))
        enabled = str(message.labels.get("retry_on_error", False)).lower() == "true"
        if enabled and attempt + 1 < limit:
            delay = retry_delay(attempt)
            logger.warning(
                "task_retry task=%s id=%s attempt=%d delay_s=%.3f error=%s",
                message.task_name,
                message.task_id,
                attempt + 2,
                delay,
                type(exception).__name__,
            )
            # Keep the original pending until the retry has been published.
            await asyncio.sleep(delay)
        await super().on_error(message, result, exception)

    def post_execute(self, message: TaskiqMessage, result: TaskiqResult[Any]) -> None:
        usage = resource.getrusage(resource.RUSAGE_SELF)
        logger.info(
            "task_finished task=%s id=%s failed=%s duration_s=%.3f pid=%d "
            "process_cpu_s=%.3f process_peak_rss_kib=%d",
            message.task_name,
            message.task_id,
            result.is_err,
            result.execution_time,
            os.getpid(),
            usage.ru_utime + usage.ru_stime,
            usage.ru_maxrss,
        )
