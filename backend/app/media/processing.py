from __future__ import annotations

import asyncio
import hashlib
import io
import re
import tempfile
from collections.abc import AsyncIterable, AsyncIterator
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import blurhash  # type: ignore[import-untyped]
import imagehash
import numpy as np
import pyvips  # type: ignore[import-untyped]
from PIL import Image, ImageFile, UnidentifiedImageError

from app.core.settings import Settings

Image.MAX_IMAGE_PIXELS = 100_000_000
ImageFile.LOAD_TRUNCATED_IMAGES = False

SAFE_FILENAME_RE = re.compile(r"[^A-Za-z0-9._ -]+")
ALLOWED_CONTENT_TYPES = {
    "application/json",
    "application/octet-stream",
    "application/pdf",
    "application/zip",
    "audio/mpeg",
    "audio/mp4",
    "audio/ogg",
    "audio/wav",
    "audio/webm",
    "image/gif",
    "image/jpeg",
    "image/png",
    "image/webp",
    "text/csv",
    "text/plain",
    "video/mp4",
    "video/webm",
}
IMAGE_TYPES = {"image/gif", "image/jpeg", "image/png", "image/webp"}
VIDEO_TYPES = {"video/mp4", "video/webm"}
IMAGE_PIPELINE_VERSION = 4


class MediaValidationError(ValueError):
    pass


@dataclass(frozen=True)
class Derivative:
    name: str
    content: bytes
    content_type: str
    width: int
    height: int
    animated: bool = False
    duration_ms: int | None = None


def sanitize_filename(value: str) -> str:
    name = value.replace("\\", "/").rsplit("/", 1)[-1].replace("\x00", "")
    name = SAFE_FILENAME_RE.sub("_", name).strip(" .")
    if not name:
        name = "upload"
    return name[:255]


def normalize_declared_type(value: str) -> str:
    rendered = value.split(";", 1)[0].strip().lower()
    if rendered not in ALLOWED_CONTENT_TYPES:
        raise MediaValidationError("unsupported attachment content type")
    return rendered


def sniff_content_type(data: bytes) -> str:
    prefix = data[:512]
    stripped = prefix.lstrip().lower()
    if prefix.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if prefix.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if prefix.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if prefix.startswith(b"RIFF") and prefix[8:12] == b"WEBP":
        return "image/webp"
    if prefix.startswith(b"RIFF") and prefix[8:12] == b"WAVE":
        return "audio/wav"
    if prefix.startswith(b"%PDF-"):
        return "application/pdf"
    if prefix.startswith(b"PK\x03\x04"):
        return "application/zip"
    if prefix.startswith(b"OggS"):
        return "audio/ogg"
    if prefix.startswith(b"ID3") or (
        len(prefix) >= 2 and prefix[0] == 0xFF and prefix[1] & 0xE0 == 0xE0
    ):
        return "audio/mpeg"
    if len(prefix) >= 12 and prefix[4:8] == b"ftyp":
        return "video/mp4"
    if prefix.startswith(b"\x1aE\xdf\xa3") and b"webm" in prefix.lower():
        return "video/webm"
    if prefix.startswith((b"MZ", b"\x7fELF", b"\xca\xfe\xba\xbe")):
        return "application/x-executable"
    if stripped.startswith((b"<!doctype html", b"<html", b"<script", b"<?xml", b"<svg")):
        return "text/html"
    if prefix and b"\x00" not in prefix:
        try:
            prefix.decode("utf-8")
        except UnicodeDecodeError:
            pass
        else:
            return "text/plain"
    return "application/octet-stream"


def validate_detected_type(declared: str, detected: str) -> None:
    if detected not in ALLOWED_CONTENT_TYPES:
        raise MediaValidationError("attachment contains a prohibited file type")
    if declared == "application/octet-stream":
        return
    aliases = {
        ("text/csv", "text/plain"),
        ("application/json", "text/plain"),
    }
    if declared != detected and (declared, detected) not in aliases:
        raise MediaValidationError("declared content type does not match the file")


async def detect_audio_container(data: bytes, declared: str, detected: str) -> str:
    """MP4/WebM magic identifies the container, not whether it contains video."""
    if (declared, detected) not in {
        ("audio/mp4", "video/mp4"),
        ("audio/webm", "video/webm"),
    }:
        return detected
    with tempfile.TemporaryDirectory(prefix="kaede-audio-") as directory:
        path = Path(directory) / "input"
        path.write_bytes(data)
        process = await asyncio.create_subprocess_exec(
            "ffprobe",
            "-v",
            "error",
            "-protocol_whitelist",
            "file,crypto",
            "-show_entries",
            "stream=codec_type",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            str(path),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, _ = await asyncio.wait_for(process.communicate(), timeout=8)
        except TimeoutError:
            process.kill()
            await process.wait()
            raise MediaValidationError("audio inspection timed out") from None
    if process.returncode != 0 or set(stdout.split()) != {b"audio"}:
        raise MediaValidationError("attachment must contain audio without video")
    return declared


async def _clamav_scan_chunks(chunks: AsyncIterable[bytes], settings: Settings) -> str:
    if not settings.media_scan_enabled:
        if settings.environment == "production":
            raise RuntimeError("malware scanning cannot be disabled in production")
        return "clean"
    writer: asyncio.StreamWriter | None = None
    try:
        reader, connected_writer = await asyncio.wait_for(
            asyncio.open_connection(settings.media_clamav_host, settings.media_clamav_port),
            timeout=5,
        )
        writer = connected_writer
        connected_writer.write(b"zINSTREAM\0")
        async for chunk in chunks:
            connected_writer.write(len(chunk).to_bytes(4, "big") + chunk)
            await connected_writer.drain()
        connected_writer.write(b"\0\0\0\0")
        await connected_writer.drain()
        result = await asyncio.wait_for(reader.readuntil(b"\0"), timeout=60)
    except (OSError, TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError) as exc:
        raise RuntimeError("malware scanner is unavailable") from exc
    finally:
        if writer is not None:
            writer.close()
            with suppress(OSError):
                await writer.wait_closed()
    rendered = result.rstrip(b"\0").decode("utf-8", "replace")
    if rendered.endswith(" OK"):
        return "clean"
    if rendered.endswith(" FOUND"):
        return "infected"
    raise RuntimeError("malware scanner returned an indeterminate result")


async def clamav_scan(data: bytes, settings: Settings) -> str:
    async def chunks() -> AsyncIterator[bytes]:
        for offset in range(0, len(data), 64 * 1024):
            yield data[offset : offset + 64 * 1024]

    return await _clamav_scan_chunks(chunks(), settings)


async def clamav_scan_file(path: Path, settings: Settings) -> str:
    """Scan a spool file without retaining the complete attachment in memory."""

    async def chunks() -> AsyncIterator[bytes]:
        import anyio

        async with await anyio.open_file(path, "rb") as source:
            while chunk := await source.read(64 * 1024):
                yield chunk

    return await _clamav_scan_chunks(chunks(), settings)


def _flatten_alpha(image: pyvips.Image) -> pyvips.Image:
    if image.hasalpha():
        return image.flatten(background=[255, 255, 255])
    return image


IMAGE_DERIVATIVE_SIZES = (128, 512, 1024)
COMPACT_IMAGE_PURPOSES = frozenset({"avatar", "guild_icon", "webhook_avatar", "role_icon"})


def image_derivative_sizes(purpose: str) -> tuple[int, ...]:
    """Return the variants needed by each media presentation surface."""

    return (128,) if purpose in COMPACT_IMAGE_PURPOSES else IMAGE_DERIVATIVE_SIZES


def _load_vips_image(data: bytes, *, fail_on: str) -> pyvips.Image:
    try:
        return pyvips.Image.new_from_buffer(data, "", access="random", fail_on=fail_on, n=-1)
    except pyvips.Error as exc:
        if "does not support optional argument n" not in str(exc):
            raise
        return pyvips.Image.new_from_buffer(data, "", access="random", fail_on=fail_on)


def _pillow_validates_gif(data: bytes) -> bool:
    if not data.startswith((b"GIF87a", b"GIF89a")):
        return False
    try:
        with Image.open(io.BytesIO(data)) as image:
            if image.format != "GIF":
                return False
            image.load()
            return True
    except (UnidentifiedImageError, OSError, ValueError):
        return False


MAX_ANIMATION_DURATION_MS = 30_000
STICKER_TARGET_DIMENSION = 320


def _fit_frame_to_square(
    frame: pyvips.Image, target: int = STICKER_TARGET_DIMENSION
) -> pyvips.Image:
    scale = min(target / frame.width, target / frame.height)
    resized = frame.resize(scale) if abs(scale - 1.0) > 1e-6 else frame
    if resized.width > target or resized.height > target:
        resized = resized.crop(
            0, 0, min(target, int(resized.width)), min(target, int(resized.height))
        )
    if int(resized.width) == target and int(resized.height) == target:
        return resized
    if not resized.hasalpha():
        resized = resized.addalpha()
    left = max(0, (target - int(resized.width)) // 2)
    top = max(0, (target - int(resized.height)) // 2)
    background = [0] * int(resized.bands)
    return resized.embed(left, top, target, target, extend="background", background=background)


def _render_image_derivatives(
    image: pyvips.Image,
    *,
    sizes: tuple[int, ...],
    transform: dict[str, Any] | None,
) -> tuple[list[Derivative], str, str, int, int]:
    width = int(image.width)
    page_height = int(image.get("page-height")) if image.get_typeof("page-height") else image.height
    height = int(page_height)
    pages = max(1, image.height // page_height)
    raw_delays = image.get("delay") if image.get_typeof("delay") else None
    frame_delays = [int(delay) for delay in raw_delays] if isinstance(raw_delays, list) else None
    loop = int(image.get("loop")) if image.get_typeof("loop") else None
    animation_duration_ms = sum(frame_delays) if pages > 1 and frame_delays else None
    if width <= 0 or height <= 0 or width * height * pages > 100_000_000:
        raise MediaValidationError("image dimensions exceed the processing limit")
    if pages == 1:
        image = image.autorot()
        width = int(image.width)
        height = int(image.height)
        page_height = height
    if transform:
        raw_crop = transform.get("crop")
        if raw_crop is not None:
            if not isinstance(raw_crop, dict):
                raise MediaValidationError("sticker crop is invalid")
            try:
                crop_x = float(raw_crop["x"])
                crop_y = float(raw_crop["y"])
                crop_width = float(raw_crop["width"])
                crop_height = float(raw_crop["height"])
            except (KeyError, TypeError, ValueError):
                raise MediaValidationError("sticker crop is invalid") from None
            if (
                crop_x < 0
                or crop_y < 0
                or crop_width <= 0
                or crop_height <= 0
                or crop_x + crop_width > 1.000001
                or crop_y + crop_height > 1.000001
            ):
                raise MediaValidationError("sticker crop is outside the image")
            left = min(width - 1, round(crop_x * width))
            top = min(height - 1, round(crop_y * height))
            crop_pixel_width = max(1, min(width - left, round(crop_width * width)))
            crop_pixel_height = max(1, min(height - top, round(crop_height * height)))
            frames = [
                image.crop(left, (frame * page_height) + top, crop_pixel_width, crop_pixel_height)
                for frame in range(pages)
            ]
            image = frames[0] if pages == 1 else pyvips.Image.arrayjoin(frames, across=1)
            if pages > 1:
                image.set_type(pyvips.GValue.gint_type, "page-height", crop_pixel_height)
                if frame_delays is not None:
                    image.set_type(pyvips.GValue.array_int_type, "delay", frame_delays)
                if loop is not None:
                    image.set_type(pyvips.GValue.gint_type, "loop", loop)
            width = crop_pixel_width
            height = crop_pixel_height
            page_height = crop_pixel_height
        if transform.get("remove_background"):
            if pages > 1:
                raise MediaValidationError(
                    "background removal is currently available for static stickers only"
                )
            try:
                from rembg import remove
            except ImportError as exc:
                raise MediaValidationError("background removal is unavailable") from exc
            try:
                source = image.write_to_buffer(".png", strip=True)
                removed = remove(source)
                if not isinstance(removed, bytes):
                    raise TypeError("background remover returned a non-byte result")
                image = pyvips.Image.new_from_buffer(removed, "", access="random", fail_on="error")
                width = int(image.width)
                height = int(image.height)
                page_height = height
            except (TypeError, ValueError, pyvips.Error) as exc:
                raise MediaValidationError("background removal failed") from exc
    if (
        pages > 1
        and animation_duration_ms is not None
        and animation_duration_ms > MAX_ANIMATION_DURATION_MS
    ):
        raise MediaValidationError("animated images cannot exceed 30 seconds")
    if transform and transform.get("sticker"):
        if pages > 1 and (
            animation_duration_ms is None or animation_duration_ms > MAX_ANIMATION_DURATION_MS
        ):
            raise MediaValidationError("animated stickers cannot exceed 30 seconds")
        if (width, height) != (STICKER_TARGET_DIMENSION, STICKER_TARGET_DIMENSION):
            if pages == 1:
                image = _fit_frame_to_square(image, STICKER_TARGET_DIMENSION)
            else:
                fitted_frames = [
                    _fit_frame_to_square(
                        image.crop(0, frame * page_height, width, page_height),
                        STICKER_TARGET_DIMENSION,
                    )
                    for frame in range(pages)
                ]
                image = pyvips.Image.arrayjoin(fitted_frames, across=1)
                image.set_type(pyvips.GValue.gint_type, "page-height", STICKER_TARGET_DIMENSION)
                if frame_delays is not None:
                    image.set_type(pyvips.GValue.array_int_type, "delay", frame_delays)
                if loop is not None:
                    image.set_type(pyvips.GValue.gint_type, "loop", loop)
            width = STICKER_TARGET_DIMENSION
            height = STICKER_TARGET_DIMENSION
            page_height = STICKER_TARGET_DIMENSION
    derivatives: list[Derivative] = []
    encoded_outputs: dict[tuple[int, int], bytes] = {}
    for size in sizes:
        scale = min(1.0, size / max(width, height))
        if pages > 1 and scale < 1:
            # Resize each animation frame individually so libvips never bleeds
            # pixels across frame boundaries or produces a stacked height that
            # is not an exact multiple of page-height.
            resized_frames = [
                image.crop(0, frame * page_height, width, page_height).resize(scale)
                for frame in range(pages)
            ]
            resized_page_height = int(resized_frames[0].height)
            resized = pyvips.Image.arrayjoin(resized_frames, across=1)
            resized.set_type(pyvips.GValue.gint_type, "page-height", resized_page_height)
            if frame_delays is not None:
                resized.set_type(pyvips.GValue.array_int_type, "delay", frame_delays)
            if loop is not None:
                resized.set_type(pyvips.GValue.gint_type, "loop", loop)
        else:
            resized = image.resize(scale) if scale < 1 else image
            resized_page_height = int(resized.height) if pages == 1 else page_height
        output_dimensions = (int(resized.width), resized_page_height)
        output = encoded_outputs.get(output_dimensions)
        if output is None:
            # Animated WebP effort 4 spends substantial CPU for a modest size
            # improvement while users wait on the scan gate. Keep visual
            # quality constant and use the faster encoder path for animations.
            output = resized.write_to_buffer(
                ".webp", Q=82, keep="none", effort=2 if pages > 1 else 4
            )
            encoded_outputs[output_dimensions] = output
        derivatives.append(
            Derivative(
                name=f"thumbnail_{size}",
                content=output,
                content_type="image/webp",
                width=output_dimensions[0],
                height=resized_page_height,
                animated=pages > 1,
                duration_ms=animation_duration_ms,
            )
        )
    # Hash what people initially see, not libvips' stacked animation sheet.
    preview = _flatten_alpha(image.crop(0, 0, image.width, page_height))
    preview = preview.thumbnail_image(32, height=32, size="down").colourspace("srgb")
    preview = preview.cast("uchar")
    pixels = np.frombuffer(preview.write_to_memory(), dtype=np.uint8).reshape(
        preview.height, preview.width, preview.bands
    )[:, :, :3]
    encoded_blurhash = blurhash.encode(pixels, components_x=4, components_y=3)
    try:
        with Image.open(io.BytesIO(derivatives[0].content)) as pillow_image:
            perceptual_hash = str(imagehash.phash(pillow_image.convert("RGB")))
    except (UnidentifiedImageError, OSError) as exc:
        raise MediaValidationError("generated image derivative was invalid") from exc
    return derivatives, encoded_blurhash, perceptual_hash, width, height


def image_derivatives(
    data: bytes,
    *,
    sizes: tuple[int, ...] = IMAGE_DERIVATIVE_SIZES,
    transform: dict[str, Any] | None = None,
) -> tuple[list[Derivative], str, str, int, int]:
    try:
        image = _load_vips_image(data, fail_on="error")
        return _render_image_derivatives(image, sizes=sizes, transform=transform)
    except pyvips.Error as exc:
        if _pillow_validates_gif(data):
            try:
                image = _load_vips_image(data, fail_on="none")
                return _render_image_derivatives(image, sizes=sizes, transform=transform)
            except pyvips.Error as fallback_exc:
                raise MediaValidationError("image decoder rejected the upload") from fallback_exc
        raise MediaValidationError("image decoder rejected the upload") from exc


async def video_poster(data: bytes, content_type: str) -> Derivative:
    suffix = ".mp4" if content_type == "video/mp4" else ".webm"
    with tempfile.TemporaryDirectory(prefix="kaede-media-") as directory:
        input_path = Path(directory) / f"input{suffix}"
        output_path = Path(directory) / "poster.webp"
        input_path.write_bytes(data)
        process = await asyncio.create_subprocess_exec(
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-protocol_whitelist",
            "file,pipe,crypto",
            "-i",
            str(input_path),
            "-frames:v",
            "1",
            "-vf",
            "scale='min(1024,iw)':-2",
            "-c:v",
            "libwebp",
            "-quality",
            "82",
            "-y",
            str(output_path),
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            _, stderr = await asyncio.wait_for(process.communicate(), timeout=30)
        except TimeoutError:
            process.kill()
            await process.wait()
            raise MediaValidationError("video poster generation timed out") from None
        if process.returncode != 0 or not output_path.exists():
            raise MediaValidationError(
                f"video decoder rejected the upload: {stderr[:120].decode('utf-8', 'replace')}"
            )
        poster = output_path.read_bytes()
    with Image.open(io.BytesIO(poster)) as image:
        width, height = image.size
    return Derivative("poster", poster, "image/webp", width, height)


def content_digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()
