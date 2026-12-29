"""Run inside the backend image against the disposable CNPG writer Service."""

import asyncio
import os
from itertools import count
from pathlib import Path

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from app.db.session import create_engine_and_sessionmaker


async def main() -> None:
    # The drill creates a random hexadecimal password for this cluster.
    engine, sessions = create_engine_and_sessionmaker(
        f"postgresql+asyncpg://kaede:{os.environ['PGPASSWORD']}@kaede-pg-rw/kaede"
    )
    ids = count(1)
    insert = text("INSERT INTO drill VALUES (:id) RETURNING host(inet_server_addr())")
    finish = Path("/tmp/finish")

    async def write() -> None:
        while not finish.exists():
            # Never replay an ambiguous commit. Only report after COMMIT returns.
            key = next(ids)
            try:
                async with sessions.begin() as session:
                    address = await session.scalar(insert, {"id": key})
            except (DBAPIError, OSError, TimeoutError):
                pass
            else:
                print(key, address, flush=True)
            await asyncio.sleep(0.2)

    try:
        await asyncio.gather(*(write() for _ in range(5)))
    finally:
        await engine.dispose()


asyncio.run(main())
