"""Check clamd connectivity separately from signature freshness."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from datetime import UTC, datetime

DEFAULT_MAX_AGE_HOURS = 48


async def _command(host: str, port: int, command: bytes) -> str:
    async with asyncio.timeout(5):
        reader, writer = await asyncio.open_connection(host, port, limit=1024)
        try:
            writer.write(b"z" + command + b"\0")
            await writer.drain()
            return (await reader.readuntil(b"\0"))[:-1].decode("ascii")
        finally:
            writer.close()
            with suppress(OSError):
                await writer.wait_closed()


async def scanner_status(host: str, port: int, max_age_hours: int) -> dict[str, object]:
    # Bundled clamd runs in UTC. Don't infer freshness from PONG or uptime.
    report: dict[str, object] = {"ready": False, "signatures": "unknown", "age_seconds": None}
    try:
        if await _command(host, port, b"PING") != "PONG":
            return report
        report["ready"] = True
        version, revision, timestamp = (await _command(host, port, b"VERSION")).split("/", 2)
        if not version.startswith("ClamAV ") or not revision.isdecimal():
            return report
        updated = datetime.strptime(timestamp.strip(), "%a %b %d %H:%M:%S %Y").replace(tzinfo=UTC)
        age = int((datetime.now(UTC) - updated).total_seconds())
        if age >= 0:
            report.update(
                database_revision=int(revision),
                age_seconds=age,
                signatures="fresh" if age <= max_age_hours * 3600 else "stale",
            )
    except (OSError, ValueError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
        pass
    return report
