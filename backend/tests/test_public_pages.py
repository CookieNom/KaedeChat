"""Public page rendering and media delivery that needs no database."""

from __future__ import annotations

import asyncio
from contextlib import suppress

import pytest

from app.media.storage import StorageError
from app.public.markup import blocks, summary
from app.public.media import ObjectResponse, Slots, parse_range


@pytest.mark.parametrize(
    "source",
    [
        "<script>alert(1)</script>",
        '<img src=x onerror="alert(1)">',
        "[x](javascript:alert(1))",
        '[x](https://a.example/"onmouseover="alert(1))',
        "https://a.example/<b>\"'",
        "```\n</code><script>alert(1)</script>\n```",
        "||<script>||",
        "<https://user:pass@a.example/>",
    ],
)
def test_posts_cannot_add_markup(source: str) -> None:
    html = str(blocks(source))
    assert "<script" not in html and "<img" not in html
    assert 'href="javascript' not in html and "user:pass@a.example/</a>" not in html
    assert ' onmouseover="' not in html and ' onerror="' not in html


def test_posts_render_the_supported_formatting() -> None:
    html = str(blocks("# Title\n\n**bold** [shop](https://a.example/x)\n- one\n- two <@123>"))
    assert "<h3>Title</h3>" in html and "<strong>bold</strong>" in html
    # A renamed link shows where it goes, and a mention never names the account.
    assert ">shop (a.example)</a>" in html and "123" not in html
    assert "<li>one</li>" in html


def test_previews_hide_spoilers_and_formatting() -> None:
    assert summary("> **Hi** ||the ending|| there") == "Hi … there"


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        (None, None),
        ("bytes=0-", (0, 99)),
        ("bytes=10-19", (10, 19)),
        ("bytes=90-500", (90, 99)),
        ("bytes=-10", (90, 99)),
        ("bytes=0-1,5-6", None),
        ("bytes=9-3", None),
        ("bytes=-", None),
    ],
)
def test_byte_ranges(header: str | None, expected: tuple[int, int] | None) -> None:
    assert parse_range(header, 100) == expected


@pytest.mark.parametrize("header", ["bytes=100-", "bytes=-0"])
def test_impossible_byte_ranges(header: str) -> None:
    with pytest.raises(ValueError):
        parse_range(header, 100)


class FakeClosing:
    closed = False

    async def aclose(self) -> None:
        self.closed = True


class FakeStorage:
    """An object store whose download can stall or fail partway."""

    def __init__(self, *chunks: bytes | None | Exception) -> None:
        self.parts, self.opened = chunks, 0
        self.response, self.client = FakeClosing(), FakeClosing()

    async def open_get(self, *_: object, **__: object) -> FakeStorage:
        self.opened += 1
        return self

    async def chunks(self):
        for part in self.parts:
            if part is None:
                await asyncio.Event().wait()
            if isinstance(part, Exception):
                raise part
            yield part


async def download(slots: Slots, storage: FakeStorage, *, leave: bool = False, client: str = "a"):
    sent: list[dict] = []

    async def receive() -> dict:
        if not leave:
            await asyncio.Event().wait()
        return {"type": "http.disconnect"}

    async def send(message: dict) -> None:
        sent.append(message)

    response = ObjectResponse(
        slots, client, storage, ("bucket", "key"), (0, 3), False, {}, "video/mp4"
    )
    try:
        await response({"type": "http"}, receive, send)
    except ConnectionAbortedError:
        return sent, True
    return sent, False


async def test_media_downloads_stream_whole_and_release_everything() -> None:
    slots, storage = Slots(2), FakeStorage(b"ab", b"cd")
    sent, aborted = await download(slots, storage)
    assert not aborted and sent[0]["status"] == 200
    assert b"".join(item.get("body", b"") for item in sent) == b"abcd"
    assert storage.client.closed and not slots.clients
    assert slots.total._value == 2


async def test_a_cut_off_download_never_looks_complete(monkeypatch) -> None:
    monkeypatch.setattr("app.public.media.TOTAL_TIMEOUT", 0.05)
    slots = Slots(2)
    for storage, leave in (
        (FakeStorage(b"ab", StorageError("gone")), False),
        (FakeStorage(b"ab", None), False),
        (FakeStorage(b"ab", None), True),
    ):
        sent, aborted = await download(slots, storage, leave=leave)
        assert aborted
        assert all(item.get("more_body", True) for item in sent)
        assert storage.client.closed and storage.response.closed
    assert slots.total._value == 2 and not slots.clients


async def test_open_downloads_have_a_hard_cap(monkeypatch) -> None:
    monkeypatch.setattr("app.public.media.SLOT_WAIT", 0.05)
    slots = Slots(4)
    stalled = [FakeStorage(b"ab", None) for _ in range(2)]
    running = [asyncio.create_task(download(slots, item)) for item in stalled]
    await asyncio.sleep(0.01)
    # One address may hold half the slots, and others can still use the rest.
    refused, waiting = FakeStorage(b"abcd"), FakeStorage(b"abcd")
    sent, _ = await download(slots, refused)
    assert sent[0]["status"] == 503 and refused.opened == 0
    sent, _ = await download(slots, waiting, client="b")
    assert sent[0]["status"] == 200
    for task in running:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
    assert slots.total._value == 4 and not slots.clients
