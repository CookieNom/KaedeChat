"""Bounded, file-only H.264 playback rendition for scanned video."""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
from contextlib import aclosing, suppress
from pathlib import Path

import anyio

from app.media.processing import VIDEO_DEMUXERS
from app.media.storage import S3Storage, StorageError

MIB = 1024 * 1024
MAX_INPUT = 256 * MIB
MAX_OUTPUT = 100 * MIB
MAX_PIXELS = 4096 * 2304


class InvalidVideo(ValueError):
    """Permanent input or resource-limit failure. Keep the clean source."""


async def _run(*args: str, limit: int, seconds: int, output: Path | None = None) -> None:
    # Limit the child, never the shared Taskiq process. RLIMIT_FSIZE makes
    # oversized outputs fail instead of publishing a successful truncated MP4.
    async with await anyio.open_file(output or Path("/dev/null"), "wb") as stdout:
        child = await asyncio.create_subprocess_exec(
            "nice",
            "-n",
            "10",
            "prlimit",
            "--as=1610612736",
            f"--fsize={limit}",
            f"--cpu={seconds}",
            "--",
            *args,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=stdout.wrapped.fileno(),
            stderr=asyncio.subprocess.DEVNULL,
            env={
                "PATH": "/usr/local/bin:/usr/bin:/bin",
                "OPENBLAS_NUM_THREADS": "1",
                "MALLOC_ARENA_MAX": "2",
            },
        )
        try:
            if await asyncio.wait_for(child.wait(), seconds):
                raise InvalidVideo("Video processing failed")
        finally:
            if child.returncode is None:
                with suppress(ProcessLookupError):
                    child.kill()
                await child.wait()


async def _probe(source: Path, demuxer: str) -> dict[str, str]:
    result = source.with_suffix(".json")
    await _run(
        "ffprobe",
        "-v",
        "error",
        "-protocol_whitelist",
        "file",
        "-f",
        demuxer,
        "-threads",
        "1",
        "-max_pixels",
        str(MAX_PIXELS),
        "-select_streams",
        "V:0",
        "-show_entries",
        "stream=width,height,color_transfer,codec_name:format=duration",
        "-of",
        "json",
        str(source),
        output=result,
        limit=65536,
        seconds=12,
    )
    try:
        data = json.loads(await anyio.Path(result).read_bytes())
        stream: dict[str, str] = data["streams"][0]
        duration = float(data["format"].get("duration", 0))
        width, height = int(stream["width"]), int(stream["height"])
    except (KeyError, IndexError, TypeError, ValueError) as error:
        raise InvalidVideo("No readable video stream") from error
    if (
        not math.isfinite(duration)
        or duration > 1200
        or min(width, height) < 2
        or max(width, height) > 8192
        or width * height > MAX_PIXELS
    ):
        raise InvalidVideo("Video exceeds playback encode limits")
    return stream


async def encode_video(source: Path, target: Path, content_type: str) -> dict[str, str | int]:
    demuxer = VIDEO_DEMUXERS[content_type]
    if content_type == "video/mpeg":
        async with await anyio.open_file(source, "rb") as file:
            if await file.read(4) == b"\0\0\1\xb3":
                demuxer = "mpegvideo"
    stream = await _probe(source, demuxer)
    # FFmpeg applies the phone's display matrix before filtering. Fit both
    # portrait and landscape without upscaling or changing the source cadence.
    filters = (
        "scale=w='min(iw,if(gte(iw,ih),1920,1080))':"
        "h='min(ih,if(gte(iw,ih),1080,1920))':"
        "force_original_aspect_ratio=decrease:force_divisible_by=2"
    )
    if stream.get("color_transfer") in ("arib-std-b67", "smpte2084"):
        # FFmpeg 7.1 desaturation can lift even neutral linear RGB highlights
        # above SDR white. Let Hable compress them without mixing in luma.
        filters += (
            ",zscale=t=linear:npl=100,format=gbrpf32le,zscale=p=bt709,"
            "tonemap=tonemap=hable:desat=0,zscale=t=bt709:m=bt709:r=tv"
        )
    limit = min(MAX_OUTPUT, max(8 * MIB, (await anyio.Path(source).stat()).st_size * 3))
    await _run(
        "ffmpeg",
        "-nostdin",
        "-v",
        "error",
        "-xerror",
        "-protocol_whitelist",
        "file",
        "-filter_threads",
        "1",
        "-threads",
        "2",
        "-max_pixels",
        str(MAX_PIXELS),
        "-f",
        demuxer,
        "-i",
        str(source),
        "-map",
        "0:V:0",
        "-map",
        "0:a:0?",
        "-map_metadata",
        "-1",
        "-map_chapters",
        "-1",
        "-vf",
        filters + ",format=yuv420p",
        "-fps_mode",
        "passthrough",
        "-c:v",
        "libx264",
        "-threads:v",
        "2",
        "-preset",
        "fast",
        "-rc-lookahead",
        "12",
        "-crf",
        "23",
        "-maxrate",
        "6M",
        "-bufsize",
        "12M",
        "-c:a",
        "aac",
        "-threads:a",
        "1",
        "-b:a",
        "128k",
        "-ac",
        "2",
        "-movflags",
        "+faststart",
        "-f",
        "mp4",
        str(target),
        limit=limit,
        seconds=300,
    )
    info = await _probe(target, "mov")
    size = (await anyio.Path(target).stat()).st_size
    if info.get("codec_name") != "h264" or not 0 < size < limit:
        raise InvalidVideo("Incomplete H.264 output")
    return {
        "size": size,
        "width": int(info["width"]),
        "height": int(info["height"]),
        "content_type": "video/mp4",
    }


async def fetch_source(
    storage: S3Storage, bucket: str, key: str, source: Path, size: int, digest: str
) -> None:
    check = hashlib.sha256()
    async with await anyio.open_file(source, "wb") as destination:
        stream = await storage.open_get(bucket, key, max_bytes=size)
        async with aclosing(stream.chunks()) as chunks:
            async for chunk in chunks:
                check.update(chunk)
                await destination.write(chunk)
    if (await anyio.Path(source).stat()).st_size != size or check.hexdigest() != digest:
        raise StorageError("Source differs from scanned attachment")
