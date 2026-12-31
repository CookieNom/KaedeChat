from __future__ import annotations

import asyncio
import hashlib
import io
import os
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
from PIL import Image, ImageFile, ImageOps, UnidentifiedImageError

from app.core.settings import Settings
from app.media.image_formats import IMAGE_DATA_ERRORS, check_image_layout, frame_duration_ms
from app.media.photodna_dimensions import MAX_ANIMATION_FRAMES, MAX_STATIC_SOURCE_PIXELS

# isort: split
# Load pillow_heif via image_formats first. The libvips HEIF plugin can otherwise
# expose incompatible system libheif symbols to Pillow and abort the process.
import pyvips  # type: ignore[import-untyped]

Image.MAX_IMAGE_PIXELS = MAX_STATIC_SOURCE_PIXELS
ImageFile.LOAD_TRUNCATED_IMAGES = False

CLAMAV_SEND_TIMEOUT = 60
SAFE_FILENAME_RE = re.compile(r"[^A-Za-z0-9._ -]+")
IMAGE_TYPES = {
    "image/gif",
    "image/jpeg",
    "image/png",
    "image/webp",
    "image/heic",
    "image/heif",
    "image/avif",
    "image/bmp",
    "image/tiff",
}
VIDEO_DEMUXERS = {
    "video/mp4": "mov",
    "video/quicktime": "mov",
    "video/3gpp": "mov",
    "video/webm": "matroska",
    "video/x-matroska": "matroska",
    "video/x-msvideo": "avi",
    "video/x-ms-wmv": "asf",
    "video/mp2t": "mpegts",
    "video/mpeg": "mpeg",
    "video/x-flv": "flv",
}
VIDEO_TYPES = frozenset(VIDEO_DEMUXERS)
CONTENT_TYPE_ALIASES = {
    "image/apng": "image/png",
    "image/jpg": "image/jpeg",
    "image/x-ms-bmp": "image/bmp",
    "image/tif": "image/tiff",
    "video/x-m4v": "video/mp4",
    "video/m4v": "video/mp4",
    "video/mov": "video/quicktime",
    "video/avi": "video/x-msvideo",
    "video/msvideo": "video/x-msvideo",
    "video/3gp": "video/3gpp",
    "video/matroska": "video/x-matroska",
    "video/x-ms-asf": "video/x-ms-wmv",
}
ALLOWED_CONTENT_TYPES = {
    *IMAGE_TYPES,
    *VIDEO_TYPES,
    "application/json",
    "application/octet-stream",
    "application/pdf",
    "application/zip",
    "audio/mpeg",
    "audio/mp4",
    "audio/ogg",
    "audio/wav",
    "audio/webm",
    "text/csv",
    "text/plain",
}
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
    rendered = CONTENT_TYPE_ALIASES.get(rendered, rendered)
    if rendered not in ALLOWED_CONTENT_TYPES:
        raise MediaValidationError("unsupported attachment content type")
    return rendered


def _iso_content_type(prefix: bytes) -> str:
    # HEIF and MP4 share the same ftyp box. Never treat an unknown brand
    # (e.g. a camera RAW file) as an MP4 solely because this box is present.
    major = prefix[8:12]
    end = min(len(prefix), int.from_bytes(prefix[:4], "big"))
    brands = {major, *(prefix[i : i + 4] for i in range(16, end - 3, 4))}
    if brands & {b"avif", b"avis"}:
        return "image/avif"
    if brands & {b"heic", b"heix", b"heim", b"heis"}:
        return "image/heic"
    if major in {b"mif1", b"msf1", b"hevc", b"hevx", b"hevm", b"hevs"}:
        return "image/heif"
    if major == b"qt  ":
        return "video/quicktime"
    if major.startswith((b"3gp", b"3ge", b"3gg", b"3g2")):
        return "video/3gpp"
    if major.startswith((b"iso", b"mp4", b"M4")) or major in {
        b"avc1",
        b"av01",
        b"hvc1",
        b"hev1",
        b"dash",
        b"MSNV",
        b"F4V ",
        b"XAVC",
    }:
        return "video/mp4"
    return "application/octet-stream"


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
    if prefix.startswith(b"RIFF") and prefix[8:12] == b"AVI ":
        return "video/x-msvideo"
    if prefix.startswith((b"II*\0", b"MM\0*")):
        return "image/tiff"
    if prefix.startswith(b"BM") and int.from_bytes(prefix[14:18], "little") in {
        12,
        40,
        52,
        56,
        64,
        108,
        124,
    }:
        return "image/bmp"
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
    if prefix.startswith((b"MZ", b"\x7fELF", b"\xca\xfe\xba\xbe")):
        return "application/x-executable"
    if stripped.startswith((b"<!doctype html", b"<html", b"<script", b"<?xml", b"<svg")):
        return "text/html"
    if len(prefix) >= 12 and prefix[4:8] == b"ftyp":
        return _iso_content_type(prefix)
    if prefix.startswith(b"\x1aE\xdf\xa3"):
        if b"matroska" in prefix.lower():
            return "video/x-matroska"
        if b"webm" in prefix.lower():
            return "video/webm"
    if prefix.startswith(b"FLV\x01"):
        return "video/x-flv"
    if prefix.startswith(bytes.fromhex("3026b2758e66cf11a6d900aa0062ce6c")):
        return "video/x-ms-wmv"
    if prefix.startswith((b"\0\0\x01\xba", b"\0\0\x01\xb3")):
        return "video/mpeg"
    # Three MPEG-TS sync bytes (0x47) in either 188-byte TS or 192-byte M2TS packets.
    if prefix[:377:188] == b"GGG" or prefix[4:389:192] == b"GGG":
        return "video/mp2t"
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
    if declared in IMAGE_TYPES and detected in IMAGE_TYPES:
        # Mobile pickers can supply a stale name or MIME after converting a photo.
        # The detected type selects both the image scan and the served MIME.
        return
    if declared in VIDEO_TYPES and VIDEO_DEMUXERS[declared] == VIDEO_DEMUXERS.get(detected):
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
            "-threads",
            "1",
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
    try:
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(settings.media_clamav_host, settings.media_clamav_port),
            timeout=5,
        )
        try:
            async with asyncio.timeout(CLAMAV_SEND_TIMEOUT):
                writer.write(b"zINSTREAM\0")
                async for chunk in chunks:
                    writer.write(len(chunk).to_bytes(4, "big") + chunk)
                    await writer.drain()
                writer.write(b"\0\0\0\0")
                await writer.drain()
            result = await asyncio.wait_for(reader.readuntil(b"\0"), timeout=60)
        except BaseException:
            # A stalled scanner may never drain queued bytes on graceful close.
            writer.transport.abort()
            raise
        else:
            writer.close()
    except (OSError, TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError) as exc:
        raise RuntimeError("malware scanner is unavailable") from exc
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


def _is_apng(data: bytes) -> bool:
    # acTL must precede the first image-data chunk. Skip ancillary chunks by
    # length, so a string in a comment or compressed payload cannot match.
    offset = 8
    while offset + 12 <= len(data):
        kind = data[offset + 4 : offset + 8]
        if kind == b"acTL":
            return True
        if kind in {b"IDAT", b"IEND"}:
            return False
        offset += 12 + int.from_bytes(data[offset : offset + 4], "big")
    return False


def _load_pillow_image(
    data: bytes,
    image_format: str,
    *,
    max_pixels: int = MAX_STATIC_SOURCE_PIXELS,
) -> pyvips.Image:
    """Feed composited frames to the existing WebP renderer without an intermediate file."""
    with Image.open(io.BytesIO(data), formats=[image_format]) as image:
        check_image_layout(image)
        count = int(getattr(image, "n_frames", 1))
        if not 1 <= count <= MAX_ANIMATION_FRAMES or (
            image.width * image.height * count > max_pixels
        ):
            raise MediaValidationError("image dimensions exceed the processing limit")
        # APNG's optional separate default image is not part of the loop.
        start = 1 if count > 1 and image.info.get("default_image") else 0
        loop = image.info.get("loop", 0)
        if isinstance(loop, bool) or not isinstance(loop, int) or loop < 0:
            raise MediaValidationError("invalid image loop count")
        # APNG allows a 32-bit play count, WebP only supports 16 bits.
        loop = min(loop, 65_535)
        profile = image.info.get("icc_profile")
        frames = []
        delays = []
        for index in range(start, count):
            image.seek(index)
            image.load()
            if image.width * image.height * count > max_pixels:
                raise MediaValidationError("image dimensions exceed the processing limit")
            delay = frame_duration_ms(image) if count > 1 else 100
            if delay > MAX_ANIMATION_DURATION_MS:
                raise MediaValidationError("animated images cannot exceed 30 seconds")
            delays.append(delay)
            mode = "RGBA" if "A" in image.getbands() or "transparency" in image.info else "RGB"
            converted = image if image.mode == mode else image.convert(mode)
            if image.getexif().get(274, 1) != 1:
                converted = ImageOps.exif_transpose(converted)
            frame = pyvips.Image.new_from_memory(
                converted.tobytes(), converted.width, converted.height, len(mode), "uchar"
            ).copy(interpretation="srgb")
            frames.append(frame)
        result = frames[0]
        if len(frames) > 1:
            result = pyvips.Image.arrayjoin(frames, across=1)
            result.set_type(pyvips.GValue.gint_type, "page-height", frames[0].height)
            result.set_type(pyvips.GValue.array_int_type, "delay", delays)
            result.set_type(pyvips.GValue.gint_type, "loop", loop)
        if isinstance(profile, bytes) and profile:
            result.set_type(pyvips.GValue.blob_type, "icc-profile-data", profile)
        return result


def profile_emoji_thumbnail(data: bytes, mime: str) -> bytes:
    """Render a digest-verified non-web emoji without keeping the peer's metadata."""
    try:
        image = _load_pillow_image(
            data, "TIFF" if mime == "image/tiff" else "HEIF", max_pixels=4_000_000
        )
        derivatives, *_ = _render_image_derivatives(image, sizes=(128,), transform=None)
        return derivatives[0].content
    except (*IMAGE_DATA_ERRORS, Image.DecompressionBombError, RuntimeError, pyvips.Error) as exc:
        raise MediaValidationError("invalid profile emoji") from exc


def _load_preview_source(data: bytes) -> pyvips.Image:
    # Production libvips builds vary in HEIF support and can flatten APNG.
    mime = sniff_content_type(data)
    image_format = {
        "image/heic": "HEIF",
        "image/heif": "HEIF",
        "image/avif": "AVIF",
        "image/bmp": "BMP",
        "image/tiff": "TIFF",
    }.get(mime)
    if mime == "image/png" and _is_apng(data):
        image_format = "PNG"
    if image_format is None:
        return _load_vips_image(data, fail_on="error")
    try:
        return _load_pillow_image(data, image_format)
    except MediaValidationError:
        raise
    except (*IMAGE_DATA_ERRORS, Image.DecompressionBombError, RuntimeError) as exc:
        raise MediaValidationError("image decoder rejected the upload") from exc


def _pillow_validates_gif(data: bytes) -> bool:
    if not data.startswith((b"GIF87a", b"GIF89a")):
        return False
    try:
        with Image.open(io.BytesIO(data)) as image:
            if image.format != "GIF":
                return False
            image.load()
            return True
    except (*IMAGE_DATA_ERRORS, Image.DecompressionBombError):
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


def _remove_sticker_background(source: bytes) -> bytes:
    home = os.environ.get("U2NET_HOME") or os.environ.get("REMBG_HOME")
    if home:
        root = legacy = Path(home).expanduser()
    else:
        data = os.environ.get("XDG_DATA_HOME")
        root = Path(data) / "rembg" if data else Path.home() / ".rembg"
        legacy = Path(data or "~").expanduser() / ".u2net"
    candidates = (root / "models" / "bria-rmbg", root, legacy)
    model = next((p for folder in candidates if (p := folder / "bria-rmbg.onnx").is_file()), None)
    if model is None:
        raise MediaValidationError("background removal model is unavailable")
    try:
        import onnxruntime as ort  # type: ignore[import-untyped]
        from rembg import remove
        from rembg.sessions.bria_rmbg import BriaRmBgSession

        # rembg normally fetches missing weights. Even if the mount disappears
        # between the check and loading, never fall back to a network request.
        class LocalSession(BriaRmBgSession):  # type: ignore[misc]
            @classmethod
            def download_models(cls, *args: Any, **kwargs: Any) -> str:
                return str(model)

        options = ort.SessionOptions()
        options.inter_op_num_threads = options.intra_op_num_threads = 1
        session = LocalSession("bria-rmbg", options, providers=["CPUExecutionProvider"])
        result = remove(source, session=session)
    except Exception as exc:
        raise MediaValidationError("background removal failed") from exc
    if not isinstance(result, bytes):
        raise MediaValidationError("background removal returned an invalid image")
    return result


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
    if width <= 0 or height <= 0 or width * height * pages > MAX_STATIC_SOURCE_PIXELS:
        raise MediaValidationError("image dimensions exceed the processing limit")
    if image.get_typeof("icc-profile-data"):
        # Convert wide-gamut data before stripping the embedded profile.
        # Invalid profiles should not make otherwise valid images unusable.
        with suppress(pyvips.Error):
            image = image.icc_transform("srgb", embedded=True)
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
                source = image.write_to_buffer(".png", strip=True)
                removed = _remove_sticker_background(source)
                image = pyvips.Image.new_from_buffer(removed, "", access="random", fail_on="error")
                width = int(image.width)
                height = int(image.height)
                page_height = height
            except MediaValidationError:
                raise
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
        image = _load_preview_source(data)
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
    demuxer = VIDEO_DEMUXERS[content_type]
    if content_type == "video/mpeg" and data.startswith(b"\0\0\x01\xb3"):
        demuxer = "mpegvideo"
    with tempfile.TemporaryDirectory(prefix="kaede-media-") as directory:
        input_path = Path(directory) / "input"
        output_path = Path(directory) / "poster.webp"
        input_path.write_bytes(data)
        process = await asyncio.create_subprocess_exec(
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-protocol_whitelist",
            "file",
            "-f",
            demuxer,
            "-filter_threads",
            "1",
            "-threads",
            "2",
            "-i",
            str(input_path),
            "-map",
            "0:V:0",
            "-frames:v",
            "1",
            "-vf",
            "scale='min(1024,iw)':-2",
            "-c:v",
            "libwebp",
            "-threads:v",
            "1",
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
