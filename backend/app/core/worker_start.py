"""Run one Taskiq consumer per pod so worker death reaches Kubernetes."""

import asyncio
import logging
import os
from pathlib import Path

from asyncpg.exceptions import (  # type: ignore[import-untyped]
    CannotConnectNowError,
    TooManyConnectionsError,
)
from redis.asyncio import Redis
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import TimeoutError as RedisTimeoutError
from sqlalchemy.exc import OperationalError
from taskiq.cli.worker.args import WorkerArgs
from taskiq.cli.worker.run import start_listen

from app.db.schema_compatibility import assert_schema_compatible
from app.db.session import create_engine_and_sessionmaker

READY = Path("/tmp/kaede-worker-ready")  # noqa: S108 - private pod emptyDir


async def validate() -> None:
    engine, _ = create_engine_and_sessionmaker(os.environ["KAEDE_DATABASE_URL"])
    try:
        await assert_schema_compatible(engine)
    finally:
        await engine.dispose()
    async with Redis.from_url(os.environ["KAEDE_DRAGONFLY_URL"]) as redis:
        await redis.ping()


async def prerequisites() -> None:
    for attempt in range(4):
        try:
            await asyncio.wait_for(validate(), timeout=12)
            return
        except (
            OSError,
            CannotConnectNowError,
            TooManyConnectionsError,
            OperationalError,
            RedisConnectionError,
            RedisTimeoutError,
        ) as exc:
            logging.warning("Worker dependency unavailable (%s)", type(exc).__name__)
            if attempt == 3:
                raise
            await asyncio.sleep(2**attempt)


def main() -> None:
    READY.unlink(missing_ok=True)
    asyncio.run(prerequisites())
    os.environ["KAEDE_WORKER_START_READY"] = "1"
    # Use the same listener as the Taskiq CLI without its respawning parent.
    start_listen(
        WorkerArgs(
            broker="app.tasks:broker", modules=[], workers=1, max_async_tasks=8, max_prefetch=2
        )
    )


if __name__ == "__main__":
    main()
