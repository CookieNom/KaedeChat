"""Physical disk pressure, independent of optional telemetry and SQL quota accounting."""

import argparse
import asyncio
import json
import logging
import os
import signal
import sys
import tempfile
import time
from dataclasses import asdict, dataclass, replace
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.core.credential_file import read_credential

if TYPE_CHECKING:
    from app.core.settings import Settings

HEARTBEAT = "/dev/shm/kaede-capacity"  # noqa: S108 - pod-local tmpfs, opened without following links
INTERVAL = 10
STALE = 4 * INTERVAL
RECOVERY = 120
PREFIX = "kaede:capacity:v1:"
DATABASE = ("postgres", "wal")
GARAGE = ("garage", "garage_meta")
PROVIDER = "provider"
log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Reading:
    device: str
    sampled_at: int
    free_bytes: int
    total_bytes: int
    state: str
    recovering_since: int = 0
    measured_at: int | None = None

    def fresh(self, now: int) -> bool:
        return 0 <= now - self.sampled_at <= STALE and (
            self.measured_at is None or 0 <= now - self.measured_at <= 120
        )

    @property
    def free_percent(self) -> float:
        return round(self.free_bytes * 100 / self.total_bytes, 2)


def measure(path: str, now: int, previous: Reading | None = None) -> Reading:
    # statvfs.f_bavail excludes space reserved for the superuser.
    usage = os.statvfs(path)
    device = f"{os.getenv('CAPACITY_NODE', 'local')}:{os.stat(path).st_dev}"
    free = usage.f_bavail * usage.f_frsize
    total = usage.f_blocks * usage.f_frsize
    return classify(device, now, free, total, previous)


def classify(
    device: str, now: int, free: int, total: int, previous: Reading | None = None
) -> Reading:
    if total <= 0 or not 0 <= free <= total:
        raise OSError("invalid volume capacity")
    critical = max(128 << 20, total // 20)
    reserve = max(256 << 20, total // 10)
    state = "critical" if free <= critical else "low" if free <= reserve else "normal"
    current = Reading(device, now, free, total, state)
    if previous is None or state == "critical":
        return current
    contiguous = previous.device == device and previous.fresh(now)
    if contiguous and (previous.state == "normal" or (previous.state == "low" and state == "low")):
        return current
    # A dip, a missed window, or a remount restarts the observation period.
    since = (previous.recovering_since if contiguous else 0) or now
    if (previous.state == "critical" or not contiguous) and now - since < RECOVERY // 2:
        return replace(current, state="critical", recovering_since=since)
    if state == "normal" and previous.free_bytes <= reserve:
        since = now
    if state == "normal" and now - since < RECOVERY:
        return replace(current, state="low", recovering_since=since)
    return current


def decode(raw: str | None) -> Reading | None:
    if raw:
        try:
            row = Reading(**json.loads(raw))
            if (
                isinstance(row.device, str)
                and row.device
                and row.state in ("normal", "low", "critical")
                and all(
                    type(n) is int
                    for n in (row.sampled_at, row.free_bytes, row.total_bytes, row.recovering_since)
                )
                and 0 <= row.free_bytes <= row.total_bytes
                and (row.measured_at is None or type(row.measured_at) is int)
                and row.total_bytes > 0
                and 0 <= row.recovering_since <= row.sampled_at
            ):
                return row
        except (ValueError, TypeError):
            pass
    return None


def connect(url: str) -> Redis:
    client: Redis = Redis.from_url(
        url, decode_responses=True, socket_timeout=1, socket_connect_timeout=1
    )
    return client


async def sample(redis: Redis, paths: dict[str, str]) -> None:
    now, _ = await redis.time()
    previous = await redis.mget([PREFIX + name for name in paths])
    for (name, path), raw in zip(paths.items(), previous, strict=True):
        try:
            row = measure(path, now, decode(raw))
        except OSError:
            # Retain last timestamp for diagnosis. The freshness check will
            # stop admissions even if the reporter itself is unavailable.
            log.warning("volume measurement unavailable for %s", name)
            continue
        await redis.set(PREFIX + name, json.dumps(asdict(row)))


async def check_samples(redis: Redis, paths: dict[str, str]) -> bool:
    # Verify freshness and mount identity only. A full disk must never
    # prevent PostgreSQL or the recovery tools from starting.
    values = await redis.mget([PREFIX + name for name in paths])
    now, _ = await redis.time()
    for path, raw in zip(paths.values(), values, strict=True):
        row = decode(raw)
        if not row or not row.fresh(now):
            return False
        if row.device != measure(path, now).device:
            return False
    return True


async def watch(paths: dict[str, str], *, check: bool = False) -> None:
    # Kubernetes removes the whole data pod from service during sidecar
    # restart backoff. Probe loop progress locally, even before Dragonfly
    # starts during restore. Compose still checks published measurements.
    sidecar = bool(os.getenv("CAPACITY_NODE"))
    if sidecar and check:
        try:
            healthy = 0 <= time.time() - os.lstat(HEARTBEAT).st_mtime <= STALE
        except OSError:
            healthy = False
        raise SystemExit(0 if healthy else 1)
    url = read_credential("KAEDE_DRAGONFLY_URL_FILE", os.environ["KAEDE_DRAGONFLY_URL_FILE"])
    async with connect(url) as redis:
        if check:
            try:
                healthy = await check_samples(redis, paths)
            except (RedisError, OSError):
                healthy = False
            raise SystemExit(0 if healthy else 1)
        while True:
            try:
                await sample(redis, paths)
            except (RedisError, OSError):
                log.warning("capacity broker unavailable")
            if sidecar:
                fd = os.open(
                    HEARTBEAT, os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600
                )
                try:
                    os.utime(fd)
                finally:
                    os.close(fd)
            await asyncio.sleep(INTERVAL)


async def readings(settings: "Settings", resources: tuple[str, ...]) -> dict[str, Reading | None]:
    if not getattr(settings, "capacity_protection_enabled", False):
        return {}
    try:
        async with connect(settings.dragonfly_url.get_secret_value()) as redis:
            raw = await redis.mget([PREFIX + name for name in resources])
            now, _ = await redis.time()
    except (RedisError, OSError):
        return dict.fromkeys(resources)
    result = {}
    for name, value in zip(resources, raw, strict=True):
        row = decode(value)
        if row and not row.fresh(now):
            row = replace(row, state="stale")
        result[name] = row
    return result


def paused(rows: dict[str, Reading | None], *, imports: bool = True) -> bool:
    allowed = ("normal",) if imports else ("normal", "low")
    return any(not row or row.state not in allowed for row in rows.values())


async def replica_writes_paused(settings: "Settings") -> bool:
    return paused(await readings(settings, DATABASE), imports=False)


_scratch: Reading | None = None


def scratch_reading() -> Reading | None:
    global _scratch
    try:
        previous = _scratch if _scratch and _scratch.state != "normal" else None
        _scratch = measure(tempfile.gettempdir(), int(time.time()), previous)
        return _scratch
    except OSError:
        return None


async def watch_scratch() -> None:
    """Keep the recovery window moving even when requests are infrequent."""
    while True:
        scratch_reading()
        await asyncio.sleep(INTERVAL)


def scratch_paused(settings: "Settings") -> bool:
    if not getattr(settings, "capacity_protection_enabled", False):
        return False
    row = scratch_reading()
    return not row or row.state != "normal"


async def imports_paused(settings: "Settings") -> bool:
    return scratch_paused(settings) or paused(await readings(settings, DATABASE))


def bundled_search(settings: "Settings") -> bool:
    return settings.search_enabled and urlsplit(settings.search_url).hostname == "meilisearch"


async def search_paused(settings: "Settings") -> bool:
    return bundled_search(settings) and paused(await readings(settings, ("search",)))


async def provider_full(settings: "Settings") -> None:
    # A quota failure stops speculative cache PUTs. After the cooldown the next
    # attempted PUT checks the provider again. Never invent an S3 disk reading.
    if settings.capacity_protection_enabled:
        try:
            async with connect(settings.dragonfly_url.get_secret_value()) as redis:
                await redis.set(PREFIX + PROVIDER, "quota_exceeded", ex=300)
        except (RedisError, OSError):
            log.warning("could not record provider quota error")


async def provider_state(settings: "Settings") -> str:
    if not getattr(settings, "capacity_protection_enabled", False):
        return "unknown"
    try:
        async with connect(settings.dragonfly_url.get_secret_value()) as redis:
            return "quota_exceeded" if await redis.exists(PREFIX + PROVIDER) else "unknown"
    except (RedisError, OSError):
        return "unavailable"


async def cache_pressure(settings: "Settings", *, eviction: bool = False) -> bool:
    if not getattr(settings, "capacity_protection_enabled", False):
        return False
    if settings.media_storage_backend == "garage":
        rows = await readings(settings, GARAGE)
        # A lost probe must never cause mass eviction.
        if eviction and any(
            row
            and row.state in ("critical", "low")
            and row.free_bytes <= max(256 << 20, row.total_bytes // 10)
            for row in rows.values()
        ):
            return True
        if not eviction and paused(rows):
            return True
    state = await provider_state(settings)
    return state == "quota_exceeded" or (not eviction and state == "unavailable")


async def monitored_readings(settings: "Settings") -> dict[str, Reading | None]:
    resources: tuple[str, ...] = DATABASE
    if settings.media_storage_backend == "garage":
        resources += GARAGE
    if bundled_search(settings):
        resources += ("search",)
    return await readings(settings, resources) or dict.fromkeys(resources)


async def capacity_report(settings: "Settings") -> dict[str, object]:
    rows = await monitored_readings(settings)
    volumes: dict[str, int] = {}
    details = {}
    for name, row in rows.items():
        details[name] = (
            dict(asdict(row), free_percent=row.free_percent) if row else {"state": "unknown"}
        )
        if row and row.state != "stale":
            volumes[row.device] = min(volumes.get(row.device, row.free_bytes), row.free_bytes)
    return {
        "enabled": settings.capacity_protection_enabled,
        "resources": details,
        "free_bytes_by_device": volumes,
        "provider_capacity": await provider_state(settings),
        "resume": (
            "Restore probes and keep free space above 10% and 256 MiB for two minutes. "
            "Provider quota errors retry after five minutes."
        ),
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("paths", metavar="resource=/mount", nargs="+")
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    # Python is PID 1 in the reporter image.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    asyncio.run(watch(dict(p.split("=", 1) for p in args.paths), check=args.check))
