"""Shared image handling for previews and the isolated PhotoDNA worker."""

import math
import struct

from PIL import AvifImagePlugin, Image, TiffImagePlugin
from pillow_heif import register_heif_opener

AvifImagePlugin.DEFAULT_MAX_THREADS = 2

# The scanner must always see the full primary image even when it calls draft().
register_heif_opener(thumbnails=False, depth_images=False, aux_images=False, decode_threads=2)

# Pillow plugins expose different exceptions for malformed containers and EXIF.
IMAGE_DATA_ERRORS = (
    OSError,
    ValueError,
    TypeError,
    SyntaxError,
    EOFError,
    OverflowError,
    struct.error,
)
ANIMATED_DURATION_FORMATS = frozenset({"GIF", "WEBP", "PNG", "AVIF"})


def check_image_layout(image: Image.Image) -> None:
    # Multipage documents and HEIF collections can change dimensions between
    # pages. They aren't animations, and a single-frame budget is unsafe.
    if getattr(image, "format", None) in {"HEIF", "TIFF"} and getattr(image, "n_frames", 1) != 1:
        raise ValueError("unsupported image collection")
    if isinstance(image, TiffImagePlugin.TiffImageFile) and (
        50706 in image.tag_v2 or 33422 in image.tag_v2 or image.tag_v2.get(262) in {32803, 34892}
    ):
        raise ValueError("unsupported camera RAW image")


def load_frame_timing(image: Image.Image) -> None:
    # Pillow publishes these formats' timestamps only after decoding the frame.
    if getattr(image, "format", None) in {"AVIF", "WEBP"}:
        image.load()


def frame_duration_ms(image: Image.Image) -> int:
    raw = image.info.get("duration")
    if raw is None:
        return 100
    if (
        isinstance(raw, bool)
        or not isinstance(raw, (int, float))
        or not math.isfinite(raw)
        or raw < 0
    ):
        raise ValueError("invalid image frame duration")
    return max(1, round(raw)) if raw else 100
