"""Taskiq worker policies for the dedicated, single-consumer-group stream."""

from __future__ import annotations

import asyncio
import logging
import os
import resource
import secrets
from collections.abc import Awaitable, Callable
from typing import Any, cast

from redis.asyncio import Redis
from taskiq import NoResultError, SimpleRetryMiddleware, TaskiqMessage, TaskiqResult
from taskiq_redis import RedisStreamBroker

logger = logging.getLogger(__name__)

# taskiq-redis 1.1.2 only XACKs. A MAXLEN cap can discard undelivered or
# pending work. Remove exactly the entry acknowledged by our sole group.
_ACK_AND_DELETE = """
if redis.call('XACK', KEYS[1], ARGV[1], ARGV[2]) == 1 then
    return redis.call('XDEL', KEYS[1], ARGV[2])
end
return 0
"""


class WorkerBroker(RedisStreamBroker):
    def _ack_generator(self, id: str, queue_name: str) -> Callable[[], Awaitable[None]]:
        async def acknowledge() -> None:
            async with Redis(connection_pool=self.connection_pool) as client:
                await cast(
                    Awaitable[int],
                    client.eval(_ACK_AND_DELETE, 1, queue_name, self.consumer_group_name, id),
                )

        return acknowledge


def retry_delay(attempt: int) -> float:
    # Equal jitter keeps recovering workers from reconnecting in lockstep.
    base = 1 << min(attempt, 3)
    return base * (1 + secrets.randbelow(1000) / 1000)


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
