from __future__ import annotations

import asyncio
import gzip
import zlib
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import HTTPException, Response
from pydantic import ValidationError

from app.api import link_previews
from app.api.link_previews import (
    PreviewRequest,
    create_link_preview,
    link_preview_media,
    normalize_preview_url,
    parse_html_preview,
    preview_metadata,
)
from app.federation.network import FederationNetworkError, PinnedNetworkBackend


class FakeRedis:
    def __init__(self) -> None:
        self.store: dict[str, str] = {}
        self.ttls: dict[str, int | None] = {}

    async def get(self, key: str) -> str | None:
        return self.store.get(key)

    async def set(self, key: str, value: str, ex: int | None = None) -> bool:
        self.store[key] = value
        self.ttls[key] = ex
        return True

    async def delete(self, key: str) -> int:
        self.ttls.pop(key, None)
        return 1 if self.store.pop(key, None) is not None else 0

    async def eval(self, *_args: object, **_kwargs: object) -> list[int]:
        return [1, 29, 0, 2000]


class ChunkedByteStream(httpx.AsyncByteStream):
    def __init__(self, chunks: list[bytes]) -> None:
        self.chunks = chunks
        self.chunks_yielded = 0

    async def __aiter__(self):
        for chunk in self.chunks:
            self.chunks_yielded += 1
            yield chunk


@pytest.mark.parametrize(
    "value",
    [
        "file:///etc/passwd",
        "javascript:alert(1)",
        "https://user:password@example.com/",
        "https://example.com:8443/",
        "//example.com/no-scheme",
    ],
)
def test_preview_url_rejects_unsafe_shapes(value: str) -> None:
    with pytest.raises(ValueError):
        normalize_preview_url(value)


def test_preview_url_is_canonical_and_drops_fragments() -> None:
    assert normalize_preview_url("HTTPS://Example.COM/post?q=1#section") == (
        "https://example.com/post?q=1"
    )


def test_preview_request_rejects_nul_text_before_url_processing() -> None:
    with pytest.raises(ValidationError):
        PreviewRequest.model_validate({"url": "https://example.com/\x00preview"})


def test_opengraph_extraction_and_normalization() -> None:
    result = preview_metadata(
        """
        <html><head>
          <title>Fallback title</title>
          <meta property="og:title" content="A useful page">
          <meta property="og:description" content="  A   compact description.  ">
          <meta property="og:site_name" content="Example">
          <meta property="og:image" content="/preview.png">
        </head></html>
        """,
        "https://example.com/articles/one",
    )
    assert result == {
        "title": "A useful page",
        "description": "A compact description.",
        "site_name": "Example",
        "media_source": "https://example.com/preview.png",
        "media_type": "image",
    }


def test_preview_metadata_supports_twitter_hero_image_and_ignores_svg_titles() -> None:
    result = preview_metadata(
        """
        <html><head>
          <title>Sunco LED Ceiling Light</title>
          <meta name="twitter:description" content="Selectable color temperature.">
          <meta name="application-name" content="Shop">
        </head><body>
          <svg><title>Cart Icon</title></svg>
          <img id="landingImage" data-old-hires="https://cdn.example.com/light.jpg" src="/low.jpg">
        </body></html>
        """,
        "https://www.example.com/dp/B0BXYYRQBX",
    )
    assert result == {
        "title": "Sunco LED Ceiling Light",
        "description": "Selectable color temperature.",
        "site_name": "Shop",
        "media_source": "https://cdn.example.com/light.jpg",
        "media_type": "image",
    }


def test_preview_metadata_flags_challenge_placeholders_without_structured_meta() -> None:
    parsed = parse_html_preview(
        "<html><head><title>Just a moment...</title></head><body></body></html>",
        "https://example.com/item",
    )
    assert parsed.is_challenge is True


def test_preview_metadata_never_returns_unsafe_media_schemes() -> None:
    result = preview_metadata(
        '<meta property="og:image" content="file:///etc/passwd">',
        "https://example.com/",
    )
    assert result["media_source"] is None
    assert result["media_type"] is None


@pytest.mark.asyncio
async def test_internationalized_preview_pins_the_wire_hostname(monkeypatch) -> None:
    url = normalize_preview_url("https://bücher.example/article")
    assert url == "https://xn--bcher-kva.example/article"
    resolve = AsyncMock(return_value={"93.184.216.34"})
    monkeypatch.setattr(link_previews, "public_addresses", resolve)
    async with await link_previews.pinned_client(url) as client:
        backend = client._transport._pool._network_backend
        assert isinstance(backend, PinnedNetworkBackend)
        connect = AsyncMock()
        backend.backend.connect_tcp = connect
        await backend.connect_tcp("xn--bcher-kva.example", 443)
        assert connect.await_args.args[0] == "93.184.216.34"
        with pytest.raises(FederationNetworkError, match="unexpected hostname"):
            await backend.connect_tcp("internal.example", 443)
        assert connect.await_count == 1
    resolve.assert_awaited_once_with("xn--bcher-kva.example")


@pytest.mark.asyncio
async def test_pinned_network_backend_prefers_ipv4_and_falls_back_on_unreachable() -> None:
    backend = PinnedNetworkBackend(
        "shop.example",
        {"2600:9000:21f3::1", "54.239.28.85", "3.160.10.20"},
    )
    assert backend.addresses[:2] == ("3.160.10.20", "54.239.28.85")
    assert backend.addresses[2] == "2600:9000:21f3::1"

    attempts: list[str] = []

    async def fake_connect(host: str, *_args: object, **_kwargs: object) -> str:
        attempts.append(host)
        if host == "3.160.10.20":
            raise OSError("first address timed out")
        return "connected-stream"

    backend.backend.connect_tcp = fake_connect  # type: ignore[method-assign]
    stream = await backend.connect_tcp("shop.example", 443)
    assert stream == "connected-stream"
    assert attempts == ["3.160.10.20", "54.239.28.85"]


@pytest.mark.asyncio
async def test_large_gzipped_html_streams_head_prefix_and_caches_preview(monkeypatch) -> None:
    head = (
        b"<html><head>".ljust(768 * 1024) + b"<title>Heavy Product Page</title>"
        b'<meta property="og:description" content="2 MiB body still previews cleanly.">'
        b'<meta property="og:image" content="https://cdn.example.com/product.jpg">'
        b"</head><body>"
    )
    compressor = zlib.compressobj(level=6, wbits=16 + zlib.MAX_WBITS)
    first_chunk = compressor.compress(head) + compressor.flush(zlib.Z_SYNC_FLUSH)
    tail_chunks = [compressor.compress(b"<div>product details</div>" * 16_000) for _ in range(4)]
    tail_chunks.append(compressor.flush())
    stream = ChunkedByteStream([first_chunk, *tail_chunks])
    requests_made = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal requests_made
        requests_made += 1
        return httpx.Response(
            200,
            headers={
                "Content-Type": "text/html; charset=utf-8",
                "Content-Encoding": "gzip",
                "Content-Length": "2400000",
            },
            stream=stream,
            request=request,
        )

    async def fake_pinned_client(_url: str) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(handler))

    monkeypatch.setattr(link_previews, "pinned_client", fake_pinned_client)
    redis = FakeRedis()
    auth = SimpleNamespace(user=SimpleNamespace(id=7, origin_domain="chat.example"))
    settings = SimpleNamespace(secret_key=SimpleNamespace(get_secret_value=lambda: "test-secret"))

    first = await create_link_preview(
        PreviewRequest(url="https://shop.example/dp/B0BXYYRQBX"),
        Response(),
        auth=auth,
        redis=redis,  # type: ignore[arg-type]
        settings=settings,  # type: ignore[arg-type]
    )
    assert first["title"] == "Heavy Product Page"
    assert first["description"] == "2 MiB body still previews cleanly."
    assert isinstance(first["media_url"], str)
    assert first["media_url"].startswith("/api/v1/link-previews/media/")
    assert stream.chunks_yielded == 1
    assert requests_made == 1

    # Second call serves directly from Redis without hitting the remote host.
    second = await create_link_preview(
        PreviewRequest(url="https://shop.example/dp/B0BXYYRQBX"),
        Response(),
        auth=auth,
        redis=redis,  # type: ignore[arg-type]
        settings=settings,  # type: ignore[arg-type]
    )
    assert second == first
    assert requests_made == 1


@pytest.mark.asyncio
async def test_unavailable_preview_is_negatively_cached_and_media_bytes_are_cached(
    monkeypatch,
) -> None:
    calls: dict[str, int] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        key = str(request.url)
        calls[key] = calls.get(key, 0) + 1
        if request.url.path == "/empty":
            return httpx.Response(
                200,
                headers={"Content-Type": "text/html"},
                content=b"<html><head></head><body>No metadata</body></html>",
                request=request,
            )
        if request.url.path == "/thumb.png":
            raw_png = b"\x89PNG\r\n\x1a\nfake-image-bytes"
            return httpx.Response(
                200,
                headers={"Content-Type": "image/png", "Content-Encoding": "gzip"},
                stream=ChunkedByteStream([gzip.compress(raw_png)]),
                request=request,
            )
        return httpx.Response(404, request=request)

    async def fake_pinned_client(_url: str) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(handler))

    monkeypatch.setattr(link_previews, "pinned_client", fake_pinned_client)
    redis = FakeRedis()
    auth = SimpleNamespace(user=SimpleNamespace(id=7, origin_domain="chat.example"))
    settings = SimpleNamespace(secret_key=SimpleNamespace(get_secret_value=lambda: "test-secret"))

    for _ in range(2):
        with pytest.raises(HTTPException) as exc_info:
            await create_link_preview(
                PreviewRequest(url="https://example.com/empty"),
                Response(),
                auth=auth,
                redis=redis,  # type: ignore[arg-type]
                settings=settings,  # type: ignore[arg-type]
            )
        assert exc_info.value.status_code == 422
    assert calls["https://example.com/empty"] == 1

    token = link_previews.media_token(settings, "https://cdn.example.com/thumb.png")  # type: ignore[arg-type]
    await link_previews.register_media(redis, settings, "https://cdn.example.com/thumb.png")  # type: ignore[arg-type]

    first_resp, second_resp = await asyncio.gather(
        link_preview_media(Response(), token=token, auth=auth, redis=redis),  # type: ignore[arg-type]
        link_preview_media(Response(), token=token, auth=auth, redis=redis),  # type: ignore[arg-type]
    )
    third_resp = await link_preview_media(Response(), token=token, auth=auth, redis=redis)  # type: ignore[arg-type]
    assert first_resp.body == b"\x89PNG\r\n\x1a\nfake-image-bytes"
    assert second_resp.body == first_resp.body
    assert third_resp.body == first_resp.body
    assert calls["https://cdn.example.com/thumb.png"] == 1


@pytest.mark.parametrize(
    "url",
    [
        "https://www.youtube.com/watch?t=45&v=AbC-dEf_123",
        "https://youtu.be/AbC-dEf_123?si=share",
        "https://m.youtube.com/shorts/AbC-dEf_123",
        "https://youtube.com/live/AbC-dEf_123",
        "https://www.youtube.com/embed/AbC-dEf_123",
    ],
)
@pytest.mark.asyncio
async def test_youtube_preview_uses_oembed_and_preserves_shared_link(monkeypatch, url) -> None:
    thumbnail = "https://i.ytimg.com/vi/AbC-dEf_123/hqdefault.jpg"
    fetch = AsyncMock(
        return_value=(
            httpx.Response(
                200,
                json={
                    "title": "Video title",
                    "author_name": "Creator",
                    "thumbnail_url": thumbnail,
                    "provider_name": "YouTube",
                },
            ),
            "",
        )
    )
    monkeypatch.setattr(link_previews, "fetch_bounded", fetch)
    redis = FakeRedis()
    result = await link_previews._resolve_and_cache_preview(redis, url)
    fetch.assert_awaited_once()
    endpoint = httpx.URL(fetch.await_args.args[0])
    assert endpoint.host == "www.youtube.com" and endpoint.path == "/oembed"
    assert endpoint.params["url"] == "https://www.youtube.com/watch?v=AbC-dEf_123"
    assert result == {
        "url": url,
        "title": "Video title",
        "description": "Creator",
        "site_name": "YouTube",
        "media_source": thumbnail,
        "media_type": "image",
    }
    assert redis.ttls[link_previews._preview_cache_key(url)] == link_previews.PREVIEW_CACHE_SECONDS


@pytest.mark.asyncio
async def test_youtube_oembed_failure_falls_back_to_page_metadata(monkeypatch) -> None:
    url = "https://youtu.be/AbC-dEf_123"
    fetch = AsyncMock(side_effect=FederationNetworkError("unavailable"))
    monkeypatch.setattr(link_previews, "fetch_bounded", fetch)
    page = link_previews.FetchedPreviewTarget(url, "text/html", "utf-8", b"<title>Fallback</title>")
    monkeypatch.setattr(link_previews, "fetch_preview_target", AsyncMock(return_value=page))
    result = await link_previews._resolve_and_cache_preview(FakeRedis(), url)
    fetch.assert_awaited_once()
    assert result and result["title"] == "Fallback"
