"""Check the media libraries and executables shipped in the backend runtime."""

import asyncio
import io
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import onnxruntime
import rembg
from PIL import Image

from app.media.processing import detect_audio_container, image_derivatives, video_poster
from app.media.transcode import encode_video

assert os.environ["KAEDE_SOFTWARE_VERSION"] == sys.argv[1]
for codec in ("JPEG", "PNG", "GIF", "WEBP"):
    source = io.BytesIO()
    Image.new("RGB", (64, 32), "red").save(source, format=codec)
    previews, *_ = image_derivatives(source.getvalue(), sizes=(32,))
    with Image.open(io.BytesIO(previews[0].content)) as preview:
        preview.load()
        assert preview.format == "WEBP" and preview.size == (32, 16)
assert "CPUExecutionProvider" in onnxruntime.get_available_providers()
assert callable(rembg.remove)


async def check_video(directory):
    source = directory / "source.mov"
    audio = directory / "audio.m4a"
    playback = directory / "playback.mp4"
    # A short HLG clip exercises the HDR conversion filters as well as AAC.
    subprocess.run(
        [
            "ffmpeg", "-v", "error", "-f", "lavfi", "-i",
            "testsrc2=s=96x64:d=0.4,format=yuv420p10le,"
            "setparams=range=tv:color_primaries=bt2020:colorspace=bt2020nc:color_trc=arib-std-b67",
            "-f", "lavfi", "-i", "anullsrc=d=0.4", "-c:v", "libx264", "-threads", "1",
            "-c:a", "aac", source, "-vn", "-c:a", "aac", audio,
        ],
        check=True,
    )
    detected = await detect_audio_container(audio.read_bytes(), "audio/mp4", "video/mp4")
    assert detected == "audio/mp4"
    poster = await video_poster(source.read_bytes(), "video/quicktime")
    with Image.open(io.BytesIO(poster.content)) as preview:
        preview.load()
        assert preview.format == "WEBP" and preview.size == (96, 64)
    await encode_video(source, playback, "video/quicktime")
    streams = subprocess.check_output(
        ["ffprobe", "-v", "error", "-show_entries", "stream=codec_name", "-of", "json", playback]
    )
    assert [s["codec_name"] for s in json.loads(streams)["streams"]] == ["h264", "aac"]


with tempfile.TemporaryDirectory() as work:
    asyncio.run(check_video(Path(work)))
