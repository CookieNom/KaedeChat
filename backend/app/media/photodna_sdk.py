from __future__ import annotations

import argparse
import ctypes
import hashlib
import io
import json
import os
import sys
from pathlib import Path
from typing import Any, NoReturn

import numpy as np
from PIL import Image

from app.media.photodna_dimensions import (
    MAX_ANIMATION_DURATION_MS,
    MAX_ANIMATION_FRAME_PIXELS,
    MAX_ANIMATION_FRAMES,
    MAX_PHOTODNA_HASH_PIXELS,
    MAX_STATIC_SOURCE_PIXELS,
    MIN_NATIVE_IMAGE_DIMENSION,
    normalized_photodna_animation_dimensions,
    normalized_photodna_dimensions,
)

Image.MAX_IMAGE_PIXELS = MAX_STATIC_SOURCE_PIXELS
MAX_ANIMATION_TOTAL_PIXELS = MAX_PHOTODNA_HASH_PIXELS
ANIMATED_DURATION_FORMATS = frozenset({"GIF", "WEBP", "PNG"})


def _fail(message: str) -> NoReturn:
    print(message, file=sys.stderr)
    raise SystemExit(1)


class PhotoDNASDKError(RuntimeError):
    pass


def _sdk(root_path: str | None = None) -> tuple[Any, Any]:
    raw_root = root_path or os.environ.get("PHOTODNA_EDGEHASHGENERATOR")
    if not raw_root:
        raise PhotoDNASDKError("PhotoDNA SDK root is not configured")
    root = Path(raw_root)
    python_client = root / "clientlibrary" / "python"
    if not root.is_dir() or not python_client.is_dir():
        raise PhotoDNASDKError("PhotoDNA SDK root is incomplete")
    sys.path.insert(0, str(python_client))
    try:
        from PhotoDna import EdgeHashGenerator  # type: ignore[import-not-found]
    except (ImportError, OSError):
        raise PhotoDNASDKError("PhotoDNA Python client could not be loaded") from None
    try:
        generator = EdgeHashGenerator.PhotoDnaEdgeHashGenerator(
            str(root / "clientlibrary"), 1, False
        )
    except Exception:
        raise PhotoDNASDKError("PhotoDNA native generator could not be initialized") from None
    try:
        error = generator.GetErrorNumber()
    except Exception:
        raise PhotoDNASDKError("PhotoDNA native generator could not be queried") from None
    if error != 0:
        raise PhotoDNASDKError("PhotoDNA native generator reported an initialization error")
    return EdgeHashGenerator, generator


def validate_sdk_installation(root_path: str) -> None:
    """Load the confidential operator SDK and require a compatible 1.05+ ABI."""

    _, generator = _sdk(root_path)
    try:
        major = generator.LibraryVersionMajor()
        minor = generator.LibraryVersionMinor()
    except Exception:
        raise PhotoDNASDKError("PhotoDNA native generator version could not be read") from None
    if major != 1 or minor < 5:
        raise PhotoDNASDKError("PhotoDNA Edge Hash SDK 1.05 or newer is required")


def _frame_duration_ms(image: Image.Image) -> int:
    raw = image.info.get("duration")
    if isinstance(raw, (int, float)) and not isinstance(raw, bool) and raw > 0:
        return int(round(raw))
    return 100


def _hashes(
    data: bytes,
    *,
    start_frame: int = 0,
    end_frame: int | None = None,
) -> list[str]:
    edge_hash, generator = _sdk()
    values: list[str] = []
    seen_frame_digests: set[bytes] = set()
    try:
        with Image.open(io.BytesIO(data)) as image:
            frames = int(getattr(image, "n_frames", 1))
            if frames < 1 or frames > MAX_ANIMATION_FRAMES:
                raise PhotoDNASDKError("PhotoDNA animation frame limit exceeded")
            if start_frame < 0 or start_frame >= frames:
                raise PhotoDNASDKError("PhotoDNA animation slice bounds are invalid")
            slice_end = frames if end_frame is None else min(frames, end_frame)
            if slice_end <= start_frame:
                raise PhotoDNASDKError("PhotoDNA animation slice bounds are invalid")
            source_pixels = image.width * image.height
            if frames == 1 and source_pixels > MAX_STATIC_SOURCE_PIXELS:
                raise PhotoDNASDKError("PhotoDNA image pixel limit exceeded")
            if frames > 1 and source_pixels > MAX_ANIMATION_FRAME_PIXELS:
                raise PhotoDNASDKError("PhotoDNA animation pixel limit exceeded")
            if (
                image.width < MIN_NATIVE_IMAGE_DIMENSION
                or image.height < MIN_NATIVE_IMAGE_DIMENSION
            ):
                raise PhotoDNASDKError(
                    "PhotoDNA requires both image dimensions to be at least 50 pixels"
                )
            try:
                if frames > 1:
                    normalized_width, normalized_height = normalized_photodna_animation_dimensions(
                        image.width, image.height
                    )
                else:
                    normalized_width, normalized_height = normalized_photodna_dimensions(
                        image.width, image.height
                    )
            except ValueError:
                raise PhotoDNASDKError("PhotoDNA normalized image pixel limit exceeded") from None
            source_width, source_height = image.width, image.height
            downscaling = normalized_width < source_width or normalized_height < source_height
            if downscaling and frames == 1:
                # JPEG can select a lower-resolution decoder output before
                # Pillow materializes pixels. This is only a resource
                # optimization: resize still produces the exact bounded,
                # uncropped full-frame dimensions below.
                image.draft(image.mode, (normalized_width, normalized_height))
            check_duration = frames > 1 and (
                getattr(image, "format", None) in ANIMATED_DURATION_FORMATS
                or "duration" in getattr(image, "info", {})
            )
            elapsed_ms = 0
            resample = Image.Resampling.BILINEAR if frames > 1 else Image.Resampling.LANCZOS
            for frame_index in range(slice_end):
                image.seek(frame_index)
                if check_duration:
                    elapsed_ms += _frame_duration_ms(image)
                    if elapsed_ms > MAX_ANIMATION_DURATION_MS:
                        raise PhotoDNASDKError("PhotoDNA animation duration limit exceeded")
                if frame_index < start_frame:
                    continue
                if downscaling:
                    resize_kwargs: dict[str, Any] = {"reducing_gap": 3.0} if frames == 1 else {}
                    source = image.resize(
                        (normalized_width, normalized_height),
                        resample,
                        **resize_kwargs,
                    )
                else:
                    source = image
                # Pillow's seek state composites GIF/WebP disposal frames. A
                # concrete converted image keeps the complete displayed frame
                # alive while the native SDK reads its contiguous pixels.
                if source.mode == "RGB":
                    rendered = source.convert("RGB")
                    input_format = edge_hash.PhotoDnaOptions.Rgb
                elif source.mode == "RGBA":
                    rendered = source.convert("RGBA")
                    input_format = edge_hash.PhotoDnaOptions.Rgba
                elif source.mode == "CMYK":
                    rendered = source.convert("CMYK")
                    input_format = edge_hash.PhotoDnaOptions.Cmyk
                elif source.mode in {"LA", "PA", "RGBa"} or "transparency" in getattr(
                    image, "info", {}
                ):
                    rendered = source.convert("RGBA")
                    input_format = edge_hash.PhotoDnaOptions.Rgba
                else:
                    rendered = source.convert("RGB")
                    input_format = edge_hash.PhotoDnaOptions.Rgb
                if (rendered.width, rendered.height) != (
                    normalized_width,
                    normalized_height,
                ):
                    # This remaining branch is the small-image upscale. Large
                    # images were reduced before conversion so their temporary
                    # contiguous buffer also stays inside the hash budget.
                    rendered = rendered.resize((normalized_width, normalized_height), resample)
                pixels = np.ascontiguousarray(np.asarray(rendered))
                if frames > 1 and hasattr(pixels, "tobytes"):
                    frame_digest = hashlib.blake2b(pixels.tobytes(), digest_size=16).digest()
                    if frame_digest in seen_frame_digests:
                        continue
                    seen_frame_digests.add(frame_digest)
                options = input_format | edge_hash.PhotoDnaOptions.HashFormatEdgeV2Base64
                output = ctypes.create_string_buffer(
                    b"", size=edge_hash.HashSize.EdgeV2Base64.value
                )
                try:
                    result = generator.PhotoDnaEdgeHash(
                        pixels,
                        output,
                        pixels.shape[1],
                        pixels.shape[0],
                        0,
                        options,
                    )
                except Exception:
                    raise PhotoDNASDKError(
                        "PhotoDNA native generator could not hash the image"
                    ) from None
                if result != 0:
                    raise PhotoDNASDKError("PhotoDNA native generator could not hash the image")
                try:
                    values.append(output.value.decode("ascii"))
                except UnicodeDecodeError:
                    raise PhotoDNASDKError(
                        "PhotoDNA native generator returned invalid output"
                    ) from None
    except PhotoDNASDKError:
        raise
    except Image.DecompressionBombError:
        raise PhotoDNASDKError("PhotoDNA image pixel limit exceeded") from None
    except (OSError, ValueError):
        raise PhotoDNASDKError("PhotoDNA input was not a supported image") from None
    if not values:
        raise PhotoDNASDKError("PhotoDNA input contained no image frames")
    return values


def _hash(data: bytes) -> str:
    values = _hashes(data)
    if len(values) != 1:
        raise PhotoDNASDKError("PhotoDNA still-image hashing received an animation")
    return values[0]


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--start-frame", type=int, default=0)
    parser.add_argument("--end-frame", type=int, default=None)
    args = parser.parse_args(argv)
    try:
        values = _hashes(
            sys.stdin.buffer.read(),
            start_frame=args.start_frame,
            end_frame=args.end_frame,
        )
    except PhotoDNASDKError as exc:
        _fail(str(exc))
    json.dump({"DataRepresentation": "PreHashV2", "Values": values}, sys.stdout)


if __name__ == "__main__":
    main()
