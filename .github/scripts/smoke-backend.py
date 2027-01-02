"""Check the media libraries and executables shipped in the backend runtime."""

import asyncio
import base64
import io
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import onnxruntime
from PIL import Image

from app.media.processing import detect_audio_container, image_derivatives, video_poster
from app.media.transcode import encode_video

assert os.environ["KAEDE_SOFTWARE_VERSION"] == sys.argv[1]
for tool in ("ffmpeg", "ffprobe"):
    listing = subprocess.check_output([tool, "-hide_banner", "-protocols"], text=True)
    protocols = {line.strip() for line in listing.splitlines() if line.startswith("  ")}
    assert protocols == {"file", "pipe"}, (tool, protocols)

# Keep the optional FFmpeg components excluded by the image security review out of the runtime.
listing = subprocess.check_output(["ffmpeg", "-hide_banner", "-filters"], text=True)
filters = {line.split()[1] for line in listing.splitlines() if "->" in line}
excluded = {
    "zmq", "azmq", "drawgraph", "adrawgraph", "v360", "stereo3d",
    "showfreqs", "showvolume", "waveform", "headphone", "dctdnoiz",
}
assert {"scale", "tonemap", "zscale"} <= filters
assert not filters & excluded, filters & excluded
assert "v4l2m2m" not in subprocess.check_output(["ffmpeg", "-hide_banner", "-codecs"], text=True)

for codec in ("JPEG", "PNG", "GIF", "WEBP"):
    source = io.BytesIO()
    Image.new("RGB", (64, 32), "red").save(source, format=codec)
    previews, *_ = image_derivatives(source.getvalue(), sizes=(32,))
    with Image.open(io.BytesIO(previews[0].content)) as preview:
        preview.load()
        assert preview.format == "WEBP" and preview.size == (32, 16)


def check_sticker(directory):
    assert "CPUExecutionProvider" in onnxruntime.get_available_providers()
    # ONNX Identity, opset 13, float32 [1, 3, 1024, 1024]. The rembg session
    # reads channel zero as the mask, so only the red half should survive.
    # This exercises offline inference without distributing model weights.
    os.environ["U2NET_HOME"] = str(directory)
    model = base64.b64decode(
        "CAg6VgoQCgF4EgF5IghJZGVudGl0eRIEbWFza1odCgF4EhgKFggBEhIKAggBCgII"
        "AwoDCIAICgMIgAhiHQoBeRIYChYIARISCgIIAQoCCAMKAwiACAoDCIAIQgIQDQ=="
    )
    (directory / "bria-rmbg.onnx").write_bytes(model)
    image = Image.new("RGB", (64, 64), "blue")
    image.paste("red", (0, 0, 32, 64))
    source = io.BytesIO()
    image.save(source, format="PNG")
    previews, *_ = image_derivatives(
        source.getvalue(), sizes=(64,), transform={"sticker": True, "remove_background": True}
    )
    with Image.open(io.BytesIO(previews[0].content)) as sticker:
        alpha = sticker.getchannel("A")
        assert alpha.getpixel((16, 32)) > 250 and alpha.getpixel((48, 32)) < 5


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
    check_sticker(Path(work))
    asyncio.run(check_video(Path(work)))
