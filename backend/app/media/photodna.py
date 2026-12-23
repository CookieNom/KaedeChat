from __future__ import annotations

import asyncio
import base64
import binascii
import fcntl
import io
import json
import os
import sys
import uuid
from collections.abc import AsyncIterator, Awaitable
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, cast

import anyio
import httpx
from PIL import Image
from redis.asyncio import Redis

from app.core.settings import PhotoDNASettings
from app.db.bot_models import AbuseReport
from app.media.image_formats import (
    ANIMATED_DURATION_FORMATS,
    IMAGE_DATA_ERRORS,
    check_image_layout,
    frame_duration_ms,
    load_frame_timing,
)
from app.media.photodna_dimensions import (
    ANIMATION_FRAME_SLICE_SIZE,
    FAST_LANE_MAX_FRAMES,
    INVALID_IMAGE_EXIT_CODE,
    MAX_ANIMATION_DURATION_MS,
    MAX_ANIMATION_FRAME_PIXELS,
    MAX_ANIMATION_FRAMES,
    MAX_PHOTODNA_HASH_PIXELS,
    MAX_STATIC_SOURCE_PIXELS,
    MIN_NATIVE_IMAGE_DIMENSION,
    normalized_photodna_animation_dimensions,
    normalized_photodna_dimensions,
)
from app.media.processing import MediaValidationError

MAX_BATCH_SIZE = 5
MAX_CONCURRENT_MATCH_BATCHES = 4
MAX_HASH_LENGTH = 16_384
MAX_RESPONSE_BYTES = 256 * 1024
MAX_MATCH_FLAGS = 32
EDGE_V2_DECODED_BYTES = 924
MAX_ANIMATION_TOTAL_PIXELS = MAX_PHOTODNA_HASH_PIXELS
# One child handles the full animation. Allow a quoted base64 Edge V2 hash
# and separator per frame, plus the fixed JSON envelope.
MAX_GENERATOR_RESPONSE_BYTES = MAX_ANIMATION_FRAMES * (EDGE_V2_DECODED_BYTES // 3 * 4 + 4) + 128
_INSPECTION_LIMITER = anyio.CapacityLimiter(2)
HASH_GENERATION_LIMITER = asyncio.Semaphore(1)
HASH_LOCK_POLL_SECONDS = 0.05

ScanLane = Literal["fast", "animation"]
_LOCAL_LANE_LIMITERS: dict[tuple[ScanLane, int], asyncio.Semaphore] = {}

_ACQUIRE_SLOT_LUA = """
local now_parts = redis.call('TIME')
local now_ms = tonumber(now_parts[1]) * 1000 + math.floor(tonumber(now_parts[2]) / 1000)
local capacity = tonumber(ARGV[1])
local ttl_ms = tonumber(ARGV[2])
local token = ARGV[3]
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', now_ms)
if redis.call('ZCARD', KEYS[1]) < capacity then
    redis.call('ZADD', KEYS[1], now_ms + ttl_ms, token)
    redis.call('PEXPIRE', KEYS[1], math.max(5000, ttl_ms * 2))
    return 1
end
return 0
"""

_RELEASE_SLOT_LUA = """
return redis.call('ZREM', KEYS[1], ARGV[1])
"""

_CONSUME_FRAME_BUDGET_LUA = """
local now_parts = redis.call('TIME')
local now_ms = tonumber(now_parts[1]) * 1000 + math.floor(tonumber(now_parts[2]) / 1000)
local capacity = tonumber(ARGV[1]) * 1000
local period_ms = tonumber(ARGV[2])
local cost = tonumber(ARGV[3]) * 1000
local tokens = tonumber(redis.call('HGET', KEYS[1], 'tokens') or capacity)
local updated_ms = tonumber(redis.call('HGET', KEYS[1], 'updated_ms') or now_ms)
local elapsed = math.max(0, now_ms - updated_ms)
local refill = math.floor(elapsed * capacity / period_ms)
tokens = math.min(capacity, tokens + refill)
if tokens >= cost then
    tokens = tokens - cost
    redis.call('HSET', KEYS[1], 'tokens', tokens, 'updated_ms', now_ms)
    redis.call('PEXPIRE', KEYS[1], math.max(1000, period_ms * 2))
    return {1, 0}
end
local missing = math.max(0, cost - tokens)
local retry_ms = math.ceil(missing * period_ms / capacity)
redis.call('HSET', KEYS[1], 'tokens', tokens, 'updated_ms', now_ms)
redis.call('PEXPIRE', KEYS[1], math.max(1000, period_ms * 2))
return {0, retry_ms}
"""

_RELEASE_USER_LOCK_LUA = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
    return redis.call('DEL', KEYS[1])
end
return 0
"""


class PhotoDNAError(RuntimeError):
    """PhotoDNA could not produce a trustworthy terminal result."""


class PhotoDNAConfigurationError(PhotoDNAError):
    pass


class PhotoDNAUnavailable(PhotoDNAError):
    pass


class PhotoDNARateLimited(PhotoDNAUnavailable):
    """Raised when a user exceeds their rolling animation scan frame budget."""

    def __init__(self, message: str, *, retry_after_seconds: int = 30) -> None:
        super().__init__(message)
        self.retry_after_seconds = max(1, retry_after_seconds)


class PhotoDNAAnimationDeferred(Exception):
    """Move a slow upload to the animation queue before decoding any frames."""


class PhotoDNAInputRejected(MediaValidationError):
    """The image cannot be completely scanned within defensive decode bounds."""


@dataclass(frozen=True, slots=True)
class ImageScanInspection:
    width: int
    height: int
    frames: int
    duration_ms: int
    ineligibility_reason: str | None = None

    @property
    def lane(self) -> ScanLane:
        return "animation" if self.frames > FAST_LANE_MAX_FRAMES else "fast"


@dataclass(frozen=True, slots=True)
class PhotoDNAHash:
    representation: Literal["Hash", "PreHashV2"]
    value: str

    def __post_init__(self) -> None:
        if self.representation not in {"Hash", "PreHashV2"}:
            raise PhotoDNAError("PhotoDNA generator returned an unknown representation")
        if not 1 <= len(self.value) <= MAX_HASH_LENGTH or not self.value.isascii():
            raise PhotoDNAError("PhotoDNA generator returned an invalid hash")
        try:
            decoded = base64.b64decode(self.value, validate=True)
        except (ValueError, binascii.Error) as exc:
            raise PhotoDNAError("PhotoDNA generator returned a non-base64 hash") from exc
        if not decoded:
            raise PhotoDNAError("PhotoDNA generator returned an empty hash")
        if self.representation == "PreHashV2" and len(decoded) != EDGE_V2_DECODED_BYTES:
            raise PhotoDNAError("PhotoDNA generator returned an invalid Edge Hash V2 length")


@dataclass(frozen=True, slots=True)
class PhotoDNAMatchFlag:
    source: str
    violations: tuple[str, ...]
    match_distance: int
    match_id: str | None


@dataclass(frozen=True, slots=True)
class PhotoDNAFinding:
    tracking_id: str
    flags: tuple[PhotoDNAMatchFlag, ...]


def _bounded_string(value: object, *, name: str, maximum: int) -> str:
    if not isinstance(value, str) or not value or len(value) > maximum:
        raise PhotoDNAError(f"PhotoDNA returned an invalid {name}")
    return value


def _match_id(advanced: object) -> str | None:
    if advanced is None:
        return None
    if not isinstance(advanced, list) or len(advanced) > 32:
        raise PhotoDNAError("PhotoDNA returned invalid advanced match metadata")
    for item in advanced:
        if not isinstance(item, dict):
            raise PhotoDNAError("PhotoDNA returned invalid advanced match metadata")
        key = item.get("Key")
        value = item.get("Value")
        if key == "MatchId":
            return _bounded_string(value, name="match identifier", maximum=256)
    return None


def _parse_flags(value: object) -> tuple[PhotoDNAMatchFlag, ...]:
    if not isinstance(value, dict):
        raise PhotoDNAError("PhotoDNA omitted match details")
    raw_flags = value.get("MatchFlags")
    if not isinstance(raw_flags, list) or not 1 <= len(raw_flags) <= MAX_MATCH_FLAGS:
        raise PhotoDNAError("PhotoDNA returned invalid match flags")
    flags: list[PhotoDNAMatchFlag] = []
    for raw in raw_flags:
        if not isinstance(raw, dict):
            raise PhotoDNAError("PhotoDNA returned an invalid match flag")
        source = _bounded_string(raw.get("Source"), name="match source", maximum=128)
        violations_raw = raw.get("Violations")
        if not isinstance(violations_raw, list) or len(violations_raw) > 32:
            raise PhotoDNAError("PhotoDNA returned invalid violation codes")
        violations = tuple(
            _bounded_string(item, name="violation code", maximum=32) for item in violations_raw
        )
        distance = raw.get("MatchDistance")
        if isinstance(distance, bool) or not isinstance(distance, int) or distance < 0:
            raise PhotoDNAError("PhotoDNA returned an invalid match distance")
        flags.append(
            PhotoDNAMatchFlag(
                source=source,
                violations=violations,
                match_distance=distance,
                match_id=_match_id(raw.get("AdvancedInfo")),
            )
        )
    return tuple(flags)


def parse_match_response(payload: object, expected_results: int) -> list[PhotoDNAFinding | None]:
    if not isinstance(payload, dict):
        raise PhotoDNAError("PhotoDNA returned a non-object response")
    tracking_id = _bounded_string(payload.get("TrackingId"), name="tracking ID", maximum=256)
    raw_results = payload.get("MatchResults")
    if not isinstance(raw_results, list) or len(raw_results) != expected_results:
        raise PhotoDNAError("PhotoDNA returned the wrong number of match results")
    findings: list[PhotoDNAFinding | None] = []
    input_rejected = False
    for raw in raw_results:
        if not isinstance(raw, dict):
            raise PhotoDNAError("PhotoDNA returned an invalid match result")
        status = raw.get("Status")
        if not isinstance(status, dict):
            raise PhotoDNAError("PhotoDNA omitted a result status")
        code = status.get("Code")
        if isinstance(code, bool) or not isinstance(code, int):
            raise PhotoDNAError("PhotoDNA returned an invalid status code")
        if code in {3206, 3208}:
            # Microsoft documents this as a deterministic input result rather
            # than a transient provider failure. A multi-frame image may still
            # contain a positive match in another result, however, so retain
            # the rejection until every result in this batch has been checked.
            input_rejected = True
            findings.append(None)
            continue
        if code != 3000:
            raise PhotoDNAError(f"PhotoDNA could not verify the hash (status {code})")
        is_match = raw.get("IsMatch")
        if not isinstance(is_match, bool):
            raise PhotoDNAError("PhotoDNA returned an invalid match decision")
        result_tracking = raw.get("TrackingId")
        if result_tracking is not None:
            result_tracking = _bounded_string(
                result_tracking, name="result tracking ID", maximum=256
            )
        findings.append(
            PhotoDNAFinding(
                tracking_id=result_tracking or tracking_id,
                flags=_parse_flags(raw.get("MatchDetails")),
            )
            if is_match
            else None
        )
    if input_rejected and not any(finding is not None for finding in findings):
        raise PhotoDNAInputRejected("PhotoDNA could not verify the submitted file as an image")
    return findings


def photodna_report_values(
    *,
    report_id: int,
    attachment_ref: str,
    finding: PhotoDNAFinding,
    detected_content_type: str,
    content_sha256: str,
    uploader_ref: str | None = None,
    message_ref: str | None = None,
    purpose: str | None = None,
    remote_variant: str | None = None,
) -> dict[str, Any]:
    """Build a metadata-only automated report; matched bytes and hashes are excluded."""

    evidence: dict[str, Any] = {
        "provider": "microsoft_photodna",
        "provider_tracking_id": finding.tracking_id,
        "attachment_ref": attachment_ref,
        "detected_content_type": detected_content_type,
        # A normal content digest identifies the quarantined upload for incident
        # response without retaining either the image or Microsoft's sensitive
        # perceptual hash.
        "content_sha256": content_sha256,
        "match_flags": [
            {
                "source": flag.source,
                "violations": list(flag.violations),
                "match_distance": flag.match_distance,
                "match_id": flag.match_id,
            }
            for flag in finding.flags
        ],
        "bytes_retained": False,
        "photodna_hash_retained": False,
    }
    if uploader_ref is not None:
        evidence["uploader_ref"] = uploader_ref
    if purpose is not None:
        evidence["purpose"] = purpose
    if remote_variant is not None:
        evidence["remote_variant"] = remote_variant
    return {
        "id": report_id,
        "source": "photodna",
        "reporter_id": None,
        "reporter_domain": None,
        "reporter_is_local": None,
        "target_type": "attachment",
        "target_ref": attachment_ref,
        "category": "illegal_content",
        "description": (
            "Microsoft PhotoDNA returned a positive match for this image. "
            "Kaede blocked it before local publication or cache admission."
        ),
        "message_ref": message_ref,
        "evidence": evidence,
        "encryption_mode": "plaintext",
        "status": "submitted",
    }


def photodna_report(**values: Any) -> AbuseReport:
    return AbuseReport(**photodna_report_values(**values))


@asynccontextmanager
async def sdk_hash_generation_lock(sdk_root: str) -> AsyncIterator[None]:
    """Serialize native decodes across every process mounting this SDK root.

    The production API uses multiple Uvicorn workers and the media worker is a
    separate container.  A process-local semaphore therefore cannot bound the
    aggregate decoded-image memory peak.  Linux ``flock`` on the shared,
    read-only SDK directory coordinates all of those processes without placing
    a mutable lock file beside the licensed SDK.
    """

    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        descriptor = os.open(Path(sdk_root), flags)
    except OSError as exc:
        raise PhotoDNAUnavailable("PhotoDNA SDK admission is unavailable") from exc
    locked = False
    try:
        while True:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
                break
            except BlockingIOError:
                await asyncio.sleep(HASH_LOCK_POLL_SECONDS)
            except OSError as exc:
                raise PhotoDNAUnavailable("PhotoDNA SDK admission is unavailable") from exc
        yield
    finally:
        if locked:
            with suppress(OSError):
                fcntl.flock(descriptor, fcntl.LOCK_UN)
        os.close(descriptor)


async def terminate_hash_process(process: asyncio.subprocess.Process) -> None:
    """Do not let timeouts or disconnected requests strand a decoder child."""

    if process.returncode is None:
        with suppress(ProcessLookupError):
            process.kill()
    with suppress(ProcessLookupError):
        await process.wait()


def _local_lane_limiter(lane: ScanLane, capacity: int) -> asyncio.Semaphore:
    key = (lane, capacity)
    limiter = _LOCAL_LANE_LIMITERS.get(key)
    if limiter is None:
        limiter = asyncio.Semaphore(capacity)
        _LOCAL_LANE_LIMITERS[key] = limiter
    return limiter


@asynccontextmanager
async def photodna_lane_slot(
    settings: PhotoDNASettings,
    *,
    lane: ScanLane = "fast",
    redis: Redis | None = None,
) -> AsyncIterator[None]:
    """Bound native PhotoDNA decoding per lane without blocking still images on GIFs.

    When Dragonfly/Redis is available, slot leases coordinate across every API
    and media worker pod with automatic expiry so crashed processes never wedge
    admission. Without Redis (e.g. unit tests), per-lane process semaphores keep
    fast still-image scans isolated from slow multi-frame animations.
    """

    capacity = (
        settings.photodna_fast_concurrency
        if lane == "fast"
        else settings.photodna_animation_concurrency
    )
    local_limiter = _local_lane_limiter(lane, capacity)
    async with local_limiter:
        if redis is None:
            yield
            return
        slot_key = f"photodna:slots:{lane}"
        token = uuid.uuid4().hex
        ttl_ms = (settings.photodna_hash_timeout_seconds + 15) * 1000
        acquired = False
        try:
            while True:
                granted = await cast(
                    Awaitable[object],
                    redis.eval(
                        _ACQUIRE_SLOT_LUA,
                        1,
                        slot_key,
                        str(capacity),
                        str(ttl_ms),
                        token,
                    ),
                )
                if int(cast(int, granted)) == 1:
                    acquired = True
                    break
                await asyncio.sleep(HASH_LOCK_POLL_SECONDS)
            yield
        finally:
            if acquired:
                with suppress(Exception):
                    await cast(
                        Awaitable[object],
                        redis.eval(_RELEASE_SLOT_LUA, 1, slot_key, token),
                    )


async def consume_animation_frame_budget(
    redis: Redis,
    *,
    user_key: str,
    frames: int,
    settings: PhotoDNASettings,
) -> None:
    """Enforce a per-user rolling animation frame budget to prevent scan DoS."""

    limit = max(frames, settings.photodna_animation_frame_limit)
    period_ms = settings.photodna_animation_frame_window_seconds * 1000
    raw = await cast(
        Awaitable[object],
        redis.eval(
            _CONSUME_FRAME_BUDGET_LUA,
            1,
            f"photodna:anim-frames:{user_key}",
            str(limit),
            str(period_ms),
            str(frames),
        ),
    )
    if not isinstance(raw, (list, tuple)) or len(raw) < 2:
        raise PhotoDNAUnavailable("PhotoDNA animation rate limit is unavailable")
    allowed, retry_ms = int(raw[0]), int(raw[1])
    if not allowed:
        retry_seconds = max(1, (retry_ms + 999) // 1000)
        raise PhotoDNARateLimited(
            "You have uploaded too many long animated images recently. "
            "Wait a moment and try again.",
            retry_after_seconds=retry_seconds,
        )


@asynccontextmanager
async def user_animation_scan_lock(
    redis: Redis,
    *,
    user_key: str,
    ttl_seconds: int,
) -> AsyncIterator[None]:
    """Serialize long animation scans per user so one user cannot flood the slow lane."""

    lock_key = f"photodna:user-anim:{user_key}"
    token = uuid.uuid4().hex
    ttl_ms = max(5_000, ttl_seconds * 1000)
    acquired = False
    try:
        while True:
            if await redis.set(lock_key, token, nx=True, px=ttl_ms):
                acquired = True
                break
            await asyncio.sleep(HASH_LOCK_POLL_SECONDS)
        yield
    finally:
        if acquired:
            with suppress(Exception):
                await cast(
                    Awaitable[object],
                    redis.eval(_RELEASE_USER_LOCK_LUA, 1, lock_key, token),
                )


async def generate_edge_hashes(
    data: bytes,
    settings: PhotoDNASettings,
    *,
    lane: ScanLane = "fast",
    redis: Redis | None = None,
) -> list[PhotoDNAHash]:
    if settings.photodna_sdk_root is None:
        raise PhotoDNAConfigurationError("the licensed PhotoDNA SDK root is not configured")
    environment = {
        "PATH": os.environ.get("PATH", ""),
        "PYTHONNOUSERSITE": "1",
        "PHOTODNA_EDGEHASHGENERATOR": settings.photodna_sdk_root,
        # The adapter does not need a BLAS thread pool. These also defend
        # against future NumPy/runtime changes multiplying CPU and memory use.
        "OPENBLAS_NUM_THREADS": "1",
        "OMP_NUM_THREADS": "1",
        "MKL_NUM_THREADS": "1",
    }
    command = [sys.executable, "-m", "app.media.photodna_sdk"]
    try:
        async with (
            asyncio.timeout(settings.photodna_hash_timeout_seconds),
            photodna_lane_slot(settings, lane=lane, redis=redis),
        ):
            try:
                process = await asyncio.create_subprocess_exec(
                    *command,
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL,
                    env=environment,
                )
            except OSError as exc:
                raise PhotoDNAUnavailable("PhotoDNA hash generation is unavailable") from exc
            try:
                stdout, _ = await process.communicate(data)
            except BaseException:
                await terminate_hash_process(process)
                raise
    except TimeoutError:
        raise PhotoDNAUnavailable("PhotoDNA hash generation timed out") from None
    if process.returncode == INVALID_IMAGE_EXIT_CODE:
        raise PhotoDNAInputRejected("PhotoDNA could not decode the submitted image")
    if process.returncode != 0 or len(stdout) > MAX_GENERATOR_RESPONSE_BYTES:
        raise PhotoDNAUnavailable("PhotoDNA hash generation failed")
    return parse_generated_hashes(stdout)


def parse_generated_hashes(stdout: bytes) -> list[PhotoDNAHash]:
    if len(stdout) > MAX_GENERATOR_RESPONSE_BYTES:
        raise PhotoDNAError("PhotoDNA generator returned an oversized result")
    try:
        payload: Any = json.loads(stdout)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise PhotoDNAError("PhotoDNA generator returned invalid JSON") from exc
    if not isinstance(payload, dict) or set(payload) != {"DataRepresentation", "Values"}:
        raise PhotoDNAError("PhotoDNA generator returned an invalid result")
    representation = payload["DataRepresentation"]
    if representation not in {"Hash", "PreHashV2"}:
        raise PhotoDNAError("PhotoDNA generator returned an unknown representation")
    values = payload["Values"]
    if (
        not isinstance(values, list)
        or not 1 <= len(values) <= MAX_ANIMATION_FRAMES
        or any(not isinstance(value, str) for value in values)
    ):
        raise PhotoDNAError("PhotoDNA generator returned an invalid hash collection")
    typed_representation = cast(Literal["Hash", "PreHashV2"], representation)
    return [PhotoDNAHash(typed_representation, cast(str, value)) for value in values]


async def generate_edge_hash(data: bytes, settings: PhotoDNASettings) -> PhotoDNAHash:
    """Compatibility helper for callers that explicitly require a still image."""

    hashes = await generate_edge_hashes(data, settings)
    if len(hashes) != 1:
        raise PhotoDNAError("PhotoDNA still-image hashing received an animation")
    return hashes[0]


async def match_hashes(
    hashes: list[PhotoDNAHash],
    settings: PhotoDNASettings,
    *,
    client: httpx.AsyncClient | None = None,
) -> list[PhotoDNAFinding | None]:
    if not 1 <= len(hashes) <= MAX_BATCH_SIZE:
        raise ValueError("PhotoDNA MatchHash batches must contain between one and five hashes")
    if settings.photodna_subscription_key is None:
        raise PhotoDNAConfigurationError("the PhotoDNA subscription key is not configured")
    request = [{"DataRepresentation": item.representation, "Value": item.value} for item in hashes]
    if client is None:
        timeout = httpx.Timeout(settings.photodna_match_timeout_seconds, connect=5)
        async with httpx.AsyncClient(
            timeout=timeout,
            follow_redirects=False,
            trust_env=False,
        ) as owned_client:
            return await match_hashes(hashes, settings, client=owned_client)
    try:
        async with client.stream(
            "POST",
            settings.photodna_match_url,
            params={"enhance": "false"},
            headers={
                "Content-Type": "application/json",
                "Cache-Control": "no-cache",
                "Ocp-Apim-Subscription-Key": settings.photodna_subscription_key.get_secret_value(),
            },
            json=request,
        ) as response:
            if response.status_code != 200:
                raise PhotoDNAUnavailable(
                    f"PhotoDNA MatchHash returned HTTP {response.status_code}"
                )
            content_type = response.headers.get("Content-Type", "").split(";", 1)[0]
            if content_type.lower() != "application/json":
                raise PhotoDNAError("PhotoDNA returned a non-JSON content type")
            body = bytearray()
            async for chunk in response.aiter_bytes():
                body.extend(chunk)
                if len(body) > MAX_RESPONSE_BYTES:
                    raise PhotoDNAError("PhotoDNA returned an oversized response")
    except httpx.HTTPError as exc:
        raise PhotoDNAUnavailable("PhotoDNA MatchHash is unavailable") from exc
    try:
        payload = json.loads(body)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise PhotoDNAError("PhotoDNA returned invalid JSON") from exc
    return parse_match_response(payload, len(hashes))


def _animation_duration_ms(image: Image.Image, frames: int) -> int:
    if frames <= 1:
        return 0
    if getattr(
        image, "format", None
    ) not in ANIMATED_DURATION_FORMATS and "duration" not in getattr(image, "info", {}):
        return 0
    total_ms = 0
    for frame_index in range(frames):
        image.seek(frame_index)
        load_frame_timing(image)
        total_ms += frame_duration_ms(image)
        if total_ms > MAX_ANIMATION_DURATION_MS:
            return total_ms
    return total_ms


def inspect_image_for_photodna(data: bytes, *, check_duration: bool = True) -> ImageScanInspection:
    """Validate bounds and classify an image into the fast or animation scan lane."""

    try:
        with Image.open(io.BytesIO(data)) as image:
            try:
                check_image_layout(image)
            except ValueError as exc:
                raise PhotoDNAInputRejected("unsupported image layout") from exc
            width, height = image.size
            frames = int(getattr(image, "n_frames", 1))
            if frames < 1 or frames > MAX_ANIMATION_FRAMES:
                raise PhotoDNAInputRejected(
                    f"animated image exceeds the {MAX_ANIMATION_FRAMES}-frame limit"
                )
            source_pixels = width * height
            if frames == 1 and source_pixels > MAX_STATIC_SOURCE_PIXELS:
                raise PhotoDNAInputRejected("image is too large to scan safely")
            if frames > 1 and source_pixels > MAX_ANIMATION_FRAME_PIXELS:
                raise PhotoDNAInputRejected("animated image is too large to scan safely")
            duration_ms = _animation_duration_ms(image, frames) if check_duration else 0
    except PhotoDNAInputRejected:
        raise
    except Image.DecompressionBombError as exc:
        raise PhotoDNAInputRejected("image is too large to scan safely") from exc
    except IMAGE_DATA_ERRORS as exc:
        raise PhotoDNAInputRejected("PhotoDNA could not read the image dimensions") from exc
    if frames > 1 and duration_ms > MAX_ANIMATION_DURATION_MS:
        raise PhotoDNAInputRejected("animated image exceeds the 30-second limit")
    if width < MIN_NATIVE_IMAGE_DIMENSION or height < MIN_NATIVE_IMAGE_DIMENSION:
        return ImageScanInspection(
            width=width,
            height=height,
            frames=frames,
            duration_ms=duration_ms,
            ineligibility_reason="dimension_below_50_pixels",
        )
    try:
        if frames > 1:
            normalized_photodna_animation_dimensions(width, height)
        else:
            normalized_photodna_dimensions(width, height)
    except ValueError as exc:
        raise PhotoDNAInputRejected("PhotoDNA cannot verify this image size") from exc
    return ImageScanInspection(
        width=width,
        height=height,
        frames=frames,
        duration_ms=duration_ms,
    )


async def inspect_scan_header(data: bytes) -> ImageScanInspection:
    # Pillow may traverse a container to determine n_frames. Limit even this
    # work, and leave pixel decoding and duration enforcement to the admitted
    # SDK process so rejected or deferred uploads never decode every frame.
    return await anyio.to_thread.run_sync(
        lambda: inspect_image_for_photodna(data, check_duration=False),
        limiter=_INSPECTION_LIMITER,
    )


def image_ineligibility_reason(data: bytes) -> str | None:
    """Apply the cloud contract before invoking the confidential native SDK."""

    return inspect_image_for_photodna(data).ineligibility_reason


async def _match_hash_list(
    hashes: list[PhotoDNAHash],
    settings: PhotoDNASettings,
    *,
    client: httpx.AsyncClient,
) -> PhotoDNAFinding | None:
    if not hashes:
        return None
    limiter = asyncio.Semaphore(MAX_CONCURRENT_MATCH_BATCHES)

    async def check_batch(
        batch: list[PhotoDNAHash],
    ) -> list[PhotoDNAFinding | None] | PhotoDNAInputRejected:
        async with limiter:
            try:
                return await match_hashes(batch, settings, client=client)
            except PhotoDNAInputRejected as exc:
                return exc

    batch_results = await asyncio.gather(
        *(
            check_batch(hashes[offset : offset + MAX_BATCH_SIZE])
            for offset in range(0, len(hashes), MAX_BATCH_SIZE)
        ),
        return_exceptions=True,
    )
    # Positive results take precedence even if another animation batch was
    # rejected or encountered a provider error.
    for result in batch_results:
        if isinstance(result, list):
            finding = next((item for item in result if item is not None), None)
            if finding is not None:
                return finding
    input_rejected = False
    for result in batch_results:
        if isinstance(result, PhotoDNAInputRejected):
            input_rejected = True
        elif isinstance(result, BaseException):
            raise result
    if input_rejected:
        raise PhotoDNAInputRejected("PhotoDNA could not verify the submitted file as an image")
    return None


async def scan_image(
    data: bytes,
    settings: PhotoDNASettings,
    *,
    redis: Redis | None = None,
    user_key: str | None = None,
    allow_slow_animation: bool = True,
) -> PhotoDNAFinding | None:
    if not settings.photodna_enabled:
        return None
    if settings.photodna_scanner_url:
        from app.media.scanner_client import remote_scan

        return await remote_scan(
            data, settings, user_key=user_key, allow_slow_animation=allow_slow_animation
        )
    inspection = await inspect_scan_header(data)
    if not allow_slow_animation and inspection.lane == "animation":
        raise PhotoDNAAnimationDeferred
    if inspection.ineligibility_reason is not None:
        # The native SDK cannot safely inspect images below its own input
        # floor. Publishing one as clean would turn that boundary into a
        # moderation bypass, so use the same neutral terminal rejection as
        # provider statuses 3206/3208.
        raise PhotoDNAInputRejected("PhotoDNA cannot verify this image size")
    timeout = httpx.Timeout(settings.photodna_match_timeout_seconds, connect=5)
    if inspection.lane == "fast":
        generated = (
            await generate_edge_hashes(data, settings, lane="fast", redis=redis)
            if redis is not None
            else await generate_edge_hashes(data, settings)
        )
        # Repeated animation frames produce the same immutable Edge Hash. Checking
        # one copy retains complete distinct-frame coverage while avoiding redundant
        # provider requests.
        generated = list(dict.fromkeys(generated))
        async with httpx.AsyncClient(
            timeout=timeout,
            follow_redirects=False,
            trust_env=False,
        ) as client:
            return await _match_hash_list(generated, settings, client=client)

    if redis is not None and user_key is not None:
        await consume_animation_frame_budget(
            redis,
            user_key=user_key,
            frames=inspection.frames,
            settings=settings,
        )

    async def scan_animation() -> PhotoDNAFinding | None:
        # The isolated decoder walks the animation once, retaining only bounded
        # hashes. Release its slot before any network requests.
        hashes = await generate_edge_hashes(data, settings, lane="animation", redis=redis)
        distinct = list(dict.fromkeys(hashes))
        async with httpx.AsyncClient(
            timeout=timeout,
            follow_redirects=False,
            trust_env=False,
        ) as client:
            for offset in range(0, len(distinct), ANIMATION_FRAME_SLICE_SIZE):
                batch = distinct[offset : offset + ANIMATION_FRAME_SLICE_SIZE]
                finding = await _match_hash_list(batch, settings, client=client)
                if finding is not None:
                    return finding
        return None

    if redis is not None and user_key is not None:
        slice_count = (
            inspection.frames + ANIMATION_FRAME_SLICE_SIZE - 1
        ) // ANIMATION_FRAME_SLICE_SIZE
        lock_ttl = min(
            300,
            max(
                settings.photodna_hash_timeout_seconds + 15,
                slice_count * (settings.photodna_hash_timeout_seconds + 5),
            ),
        )
        async with user_animation_scan_lock(
            redis,
            user_key=user_key,
            ttl_seconds=lock_ttl,
        ):
            return await scan_animation()
    return await scan_animation()
