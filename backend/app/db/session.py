from __future__ import annotations

from collections.abc import AsyncIterator

from sqlalchemy import event
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.core.transport import configure_postgres_socket


def create_engine_and_sessionmaker(
    database_url: str,
    *,
    pool_size: int = 5,
    max_overflow: int = 10,
) -> tuple[AsyncEngine, async_sessionmaker[AsyncSession]]:
    # In-memory SQLite uses StaticPool and does not accept queue options.
    if database_url.startswith("postgresql+asyncpg:"):
        engine = create_async_engine(
            database_url, pool_pre_ping=True, pool_size=pool_size, max_overflow=max_overflow
        )
    else:
        engine = create_async_engine(database_url, pool_pre_ping=True)
    if engine.dialect.driver == "asyncpg":
        event.listen(engine.sync_engine, "connect", configure_postgres_socket)
    return engine, async_sessionmaker(engine, expire_on_commit=False)


async def session_dependency(
    sessionmaker: async_sessionmaker[AsyncSession],
) -> AsyncIterator[AsyncSession]:
    async with sessionmaker() as session:
        yield session
