"""Check the shipped decoder's packet framing, delayed output and scaled I420 planes."""

from base64 import b64decode
from struct import pack, unpack_from
from subprocess import run
from sys import argv

# Single solid-red HEVC frame generated with FFmpeg's color=red:size=640x1440
# source and libx265 (info=0). MP4 decoder configuration and access unit.
config = b64decode(
    "AQFgAAAAkAAAAAAAXfAA/P34+AAADwOgAAEAGEABDAH//wFgAAADAJAAAAMAAAMAXZWYCaEAAQAr"
    "QgEBAWAAAAMAkAAAAwAAAwBdoAUCAFoWWVmkkyvAWgIAAAMAAgAAAwAyEKIAAQAHRAHBcrRiQA=="
)
sample = b64decode(
    "AAABFygBrx0Ll21jFrUlKUpSlKUpSlKY98+A//HMH8peFzOVrr6zWG148ECGSYwAAAMD4qgXlgNMThqA"
    "AAADAARUkwuTQAAAAwAAAwAJiIcAAAMAAAMAAAMAHvAAAAMAAAMAAAMACGgAAAMAAAMAAAMAaMAAAAMA"
    "AAMAAAMB3wAAAwAAAwAABdwAAAMAAAMAAAr4AAADAAADAAAQsAAAAwAAAwAAFZAAAAMAAAMAAB2QAAAD"
    "AAADAAAoYAAAAwAAAwAAMWAAAAMAAAMAADqgAAADAAADAABBQAAAAwAAAwAAVEAAAAMAAAMAAGFAAAAD"
    "AAADAABwQAAAAwAAAwAAfsAAAAMAAAMAAI6AAAADAAADAACegAAAAwDAgA=="
)


def packet(data: bytes) -> bytes:
    return pack("<I", len(data)) + data


# 128x128 solid red H.266 Main 10 Annex B access unit generated with libvvenc.
vvc = b64decode(
    "AAAAAQChiAAAAAEAeQCrAhCAAACAQICBGoAc3/6whNlYwQIJwAygxYQhgxEIGSINSHo9WpLySakskRai"
    "LxEmoiRSREmSIk1GWSELUIXhC9WpLyXqGUGLEAxYgIEIEBAqECAgaQgQECxAgIEQQECyCAgSEBBkCBEI"
    "ECyECBIgQaCBJBBwgyBFoQSQhxDQlyOVDMEZxQAAAwABAAADABkYgAAAAAEAgQAAIEBAiJB9BAAAAQA5"
    "xADA6l7ykf//5zPs+v/9S/9f/nQZdKEiu/64"
)


def decode(header: bytes, data: bytes, expected_backend: str = "") -> bytes:
    stream = (
        packet(header)
        + packet(pack("<q", 12345) + data)
        + packet(b"") * 2
        + packet(pack("<q", 12345) + data)
        + packet(b"\x00")
        + packet(b"") * 2
    )
    result = run(
        [argv[1]], input=stream, capture_output=True, check=True, timeout=10
    )
    reply = result.stdout
    if expected_backend:
        marker = f"Decoded frame: {expected_backend}".encode()
        assert marker in result.stderr.splitlines(), result.stderr.decode(errors="replace")
    frames = []
    while reply:
        (size,) = unpack_from("<I", reply)
        if size:
            frames.append(reply[4 : 4 + size])
        reply = reply[4 + size :]
    frame, replay = frames
    assert frame == replay
    return frame


def main() -> None:
    red = decode(pack("<4BII", 25, 1, 1, 1, 128, 128), vvc)
    assert unpack_from("<IIq", red) == (128, 128, 12345)
    assert len(red) == 16 + 128 * 128 * 3 // 2
    assert red[16 + 128 * 128 * 5 // 4] > 220

    header = pack("<4BII", 0, 1, 1, 1, 640, 1440) + config
    frame = decode(header, sample, argv[2] if len(argv) > 2 else "")
    cpu = decode(b"\x80" + header[1:], sample, "software")
    assert cpu[:16] == frame[:16]
    width, height, pts = unpack_from("<IIq", frame)
    assert (width, height, pts) == (568, 1280, 12345)
    area = width * height
    assert len(frame) == 16 + area * 3 // 2
    for offset, stride, expected in [
        (0, width, 63),
        (area, width // 2, 102),
        (area * 5 // 4, width // 2, 240),
    ]:
        for row in range(50, 100):
            assert abs(frame[16 + offset + row * stride + 10] - expected) < 4


if __name__ == "__main__":
    main()
