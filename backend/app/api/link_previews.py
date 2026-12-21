from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import hmac
import json
import re
import zlib
from collections.abc import Callable, Coroutine
from dataclasses import dataclass
from html.parser import HTMLParser
from typing import Any, cast
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit, urlunsplit

import anyio
import httpx
from fastapi import APIRouter, Depends, HTTPException, Path, Response
from pydantic import Field
from redis.asyncio import Redis

from app.api.dependencies import AuthenticatedUser, get_redis, require_user
from app.core.json_limits import strict_json_loads
from app.core.model_validation import UnambiguousInputModel
from app.core.rate_limits import CLIENT_RATE_LIMITS, enforce_client_rate_limit
from app.core.settings import Settings, get_settings
from app.federation.network import (
    FederationNetworkError,
    PinnedNetworkBackend,
    public_addresses,
)

router = APIRouter(prefix="/api/v1/link-previews", tags=["link previews"])

MAX_URL_LENGTH = 2048
MAX_HTML_BYTES = 1024 * 1024
MAX_OEMBED_BYTES = 64 * 1024
MAX_MEDIA_BYTES = 15 * 1024 * 1024
MAX_CACHED_MEDIA_BYTES = 1024 * 1024
MAX_REDIRECTS = 6
PREVIEW_CACHE_SECONDS = 60 * 60
NEGATIVE_PREVIEW_CACHE_SECONDS = 5 * 60
MEDIA_CACHE_SECONDS = 30 * 60
MEDIA_CAPABILITY_SECONDS = 24 * 60 * 60
MEDIA_PATH_PATTERN = r"^[a-f0-9]{48}$"

_CHALLENGE_TITLES = frozenset(
    {
        "access denied",
        "attention required!",
        "attention required! | cloudflare",
        "bot check",
        "ddos-guard",
        "just a moment...",
        "pardon our interruption",
        "robot check",
        "security check",
    }
)
_EARLY_HEAD_MEDIA_MARKERS = (
    b"og:image",
    b"twitter:image",
    b"og:video",
    b"json+oembed",
    b"image_src",
)

_inflight_tasks: dict[tuple[int, str], asyncio.Task[Any]] = {}


class PreviewRequest(UnambiguousInputModel):
    url: str = Field(min_length=1, max_length=MAX_URL_LENGTH)


@dataclass(slots=True)
class ParsedHtmlPreview:
    metadata: dict[str, str | None]
    oembed_url: str | None
    is_challenge: bool


@dataclass(slots=True)
class FetchedPreviewTarget:
    final_url: str
    content_type: str
    encoding: str
    content: bytes


class MetadataParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.in_title = False
        self.title_captured = False
        self.svg_depth = 0
        self.title_parts: list[str] = []
        self.metadata: dict[str, str] = {}
        self.oembed_url: str | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        lower = tag.lower()
        if lower == "svg":
            self.svg_depth += 1
            return
        if lower == "title":
            if self.svg_depth == 0 and not self.title_captured:
                self.in_title = True
            return
        values = {name.lower(): value for name, value in attrs if value is not None}
        if lower == "meta":
            key = (
                (values.get("property") or values.get("name") or values.get("itemprop") or "")
                .strip()
                .lower()
            )
            content = values.get("content", "").strip()
            if key and content and key not in self.metadata:
                self.metadata[key] = content
            return
        if lower == "link":
            rels = {part.lower() for part in values.get("rel", "").split()}
            href = values.get("href", "").strip()
            if not href:
                return
            if "image_src" in rels and "link:image_src" not in self.metadata:
                self.metadata["link:image_src"] = href
            link_type = values.get("type", "").split(";", 1)[0].strip().lower()
            if (
                "alternate" in rels
                and link_type in {"application/json+oembed", "text/json+oembed"}
                and self.oembed_url is None
            ):
                self.oembed_url = href
            return
        if lower == "img" and values.get("id", "").strip() == "landingImage":
            hero = (values.get("data-old-hires") or values.get("src") or "").strip()
            if hero and "hero:image" not in self.metadata:
                self.metadata["hero:image"] = hero

    def handle_endtag(self, tag: str) -> None:
        lower = tag.lower()
        if lower == "svg" and self.svg_depth > 0:
            self.svg_depth -= 1
            return
        if lower == "title" and self.in_title:
            self.in_title = False
            if "".join(self.title_parts).strip():
                self.title_captured = True

    def handle_data(self, data: str) -> None:
        if self.in_title and len("".join(self.title_parts)) < 512:
            self.title_parts.append(data)


def _clean_text(value: str | None, limit: int) -> str | None:
    if value is None:
        return None
    collapsed = " ".join(value.split())
    return collapsed[:limit] or None


def normalize_preview_url(value: str) -> str:
    value = value.strip()
    if len(value) > MAX_URL_LENGTH:
        raise ValueError("URL is too long")
    parsed = urlsplit(value)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
        raise ValueError("Only HTTP and HTTPS links can be previewed")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("Credential-bearing links cannot be previewed")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("Link port is invalid") from exc
    if port not in {None, 80, 443}:
        raise ValueError("Only standard web ports can be previewed")
    hostname = parsed.hostname.rstrip(".").lower()
    if not hostname:
        raise ValueError("Link hostname is invalid")
    try:
        hostname = (
            httpx.URL(urlunsplit((parsed.scheme.lower(), parsed.netloc, "/", "", "")))
            .raw_host.decode("ascii")
            .rstrip(".")
        )
    except httpx.InvalidURL as exc:
        raise ValueError("Link hostname is invalid") from exc
    netloc = hostname
    if ":" in hostname and not hostname.startswith("["):
        netloc = f"[{hostname}]"
    default_port = 80 if parsed.scheme.lower() == "http" else 443
    if port is not None and port != default_port:
        netloc = f"{netloc}:{port}"
    return urlunsplit((parsed.scheme.lower(), netloc, parsed.path or "/", parsed.query, ""))


def _safe_joined_url(base_url: str, candidate: str | None) -> str | None:
    if not candidate:
        return None
    try:
        return normalize_preview_url(urljoin(base_url, candidate))
    except ValueError:
        return None


def parse_html_preview(html: str, final_url: str) -> ParsedHtmlPreview:
    parser = MetadataParser()
    parser.feed(html)
    meta = parser.metadata

    image = (
        meta.get("og:image")
        or meta.get("og:image:secure_url")
        or meta.get("og:image:url")
        or meta.get("twitter:image")
        or meta.get("twitter:image:src")
        or meta.get("image")
        or meta.get("link:image_src")
        or meta.get("hero:image")
    )
    video = meta.get("og:video") or meta.get("og:video:secure_url") or meta.get("og:video:url")
    media_url: str | None = None
    media_type: str | None = None
    for candidate, candidate_type in ((image, "image"), (video, "video")):
        resolved = _safe_joined_url(final_url, candidate)
        if resolved is not None:
            media_url = resolved
            media_type = candidate_type
            break

    title = _clean_text(
        meta.get("og:title")
        or meta.get("twitter:title")
        or "".join(parser.title_parts)
        or meta.get("title")
        or meta.get("name"),
        240,
    )
    description = _clean_text(
        meta.get("og:description") or meta.get("twitter:description") or meta.get("description"),
        500,
    )
    site_name = _clean_text(
        meta.get("og:site_name") or meta.get("application-name") or meta.get("twitter:site"),
        100,
    )
    has_structured_meta = (
        any(
            meta.get(key)
            for key in (
                "og:title",
                "twitter:title",
                "og:description",
                "twitter:description",
                "description",
            )
        )
        or media_url is not None
    )
    is_challenge = not has_structured_meta and (title or "").strip().lower() in _CHALLENGE_TITLES
    return ParsedHtmlPreview(
        metadata={
            "title": title,
            "description": description,
            "site_name": site_name,
            "media_source": media_url,
            "media_type": media_type,
        },
        oembed_url=_safe_joined_url(final_url, parser.oembed_url),
        is_challenge=is_challenge,
    )


def preview_metadata(html: str, final_url: str) -> dict[str, str | None]:
    return parse_html_preview(html, final_url).metadata


async def pinned_client(url: str) -> httpx.AsyncClient:
    hostname = httpx.URL(url).raw_host.decode("ascii")
    if not hostname:
        raise FederationNetworkError("preview link has no hostname")
    addresses = await public_addresses(hostname)
    transport = httpx.AsyncHTTPTransport(retries=0)
    pool = cast(Any, transport)._pool
    pool._network_backend = PinnedNetworkBackend(hostname, addresses)
    return httpx.AsyncClient(
        timeout=httpx.Timeout(6.0, connect=3.0),
        follow_redirects=False,
        trust_env=False,
        transport=transport,
        headers={
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/*,video/*;q=0.8",
            "Accept-Encoding": "gzip, deflate",
            "Accept-Language": "en-US,en;q=0.8",
            "User-Agent": "Mozilla/5.0 (compatible; Kaede-Link-Preview/1.0)",
        },
    )


class _IncrementalDecoder:
    """Decompresses gzip/deflate wire chunks with a hard output-byte cap."""

    def __init__(self, content_encoding: str, max_output_bytes: int, *, truncate: bool) -> None:
        self.encoding = content_encoding
        self.max_output_bytes = max_output_bytes
        self.truncate = truncate
        self.output_bytes = 0
        self.done = False
        self._decompressor: Any = None
        if content_encoding in {"gzip", "x-gzip"}:
            self._decompressor = zlib.decompressobj(16 + zlib.MAX_WBITS)
        elif content_encoding not in {"", "identity", "deflate"}:
            raise FederationNetworkError("preview destination used an unsupported content encoding")

    def feed(self, chunk: bytes) -> bytes:
        if not chunk or self.done:
            return b""
        remaining = self.max_output_bytes - self.output_bytes
        if self.encoding in {"", "identity"}:
            if len(chunk) > remaining:
                if not self.truncate:
                    raise FederationNetworkError("preview response exceeded the size limit")
                self.output_bytes = self.max_output_bytes
                self.done = True
                return chunk[:remaining]
            self.output_bytes += len(chunk)
            if self.output_bytes >= self.max_output_bytes and self.truncate:
                self.done = True
            return chunk

        limit = remaining if self.truncate else remaining + 1
        try:
            if self._decompressor is None:
                # RFC 1950 zlib-wrapped deflate vs raw RFC 1951 deflate.
                try:
                    trial = zlib.decompressobj(zlib.MAX_WBITS)
                    out = trial.decompress(chunk, max_length=max(1, limit))
                    self._decompressor = trial
                except zlib.error:
                    trial = zlib.decompressobj(-zlib.MAX_WBITS)
                    out = trial.decompress(chunk, max_length=max(1, limit))
                    self._decompressor = trial
            else:
                out = self._decompressor.decompress(chunk, max_length=max(1, limit))
        except zlib.error as exc:
            raise FederationNetworkError("preview response had invalid compression") from exc

        self.output_bytes += len(out)
        has_unconsumed = bool(self._decompressor.unconsumed_tail)
        if not self.truncate and (self.output_bytes > self.max_output_bytes or has_unconsumed):
            raise FederationNetworkError("preview response exceeded the size limit")
        if self.truncate and (self.output_bytes >= self.max_output_bytes or has_unconsumed):
            self.done = True
            if self.output_bytes > self.max_output_bytes:
                overflow = self.output_bytes - self.max_output_bytes
                self.output_bytes = self.max_output_bytes
                return out[:-overflow]
        return out

    def flush(self) -> bytes:
        if self.done or self._decompressor is None:
            return b""
        remaining = self.max_output_bytes - self.output_bytes
        limit = remaining if self.truncate else remaining + 1
        try:
            out: bytes = self._decompressor.flush(max(1, limit))
        except zlib.error as exc:
            if self.truncate and self.output_bytes > 0:
                return b""
            raise FederationNetworkError("preview response had truncated compression") from exc
        self.output_bytes += len(out)
        if not self.truncate and (
            self.output_bytes > self.max_output_bytes or bool(self._decompressor.unconsumed_tail)
        ):
            raise FederationNetworkError("preview response exceeded the size limit")
        if self.truncate and self.output_bytes > self.max_output_bytes:
            overflow = self.output_bytes - self.max_output_bytes
            self.output_bytes = self.max_output_bytes
            return out[:-overflow]
        return out


def _validate_declared_length(response: httpx.Response, max_bytes: int, *, truncate: bool) -> None:
    content_length = response.headers.get("Content-Length")
    if content_length is None:
        return
    if not content_length.isascii() or not content_length.isdecimal():
        raise FederationNetworkError("preview destination sent an invalid content length")
    declared = int(content_length)
    if not truncate and declared > max_bytes:
        raise FederationNetworkError("preview response exceeded the size limit")


def _can_stop_at_head_end(buffer: bytearray) -> bool:
    lower = bytes(buffer).lower()
    head_end = lower.find(b"</head>")
    if head_end == -1:
        return False
    head_slice = lower[:head_end]
    return any(marker in head_slice for marker in _EARLY_HEAD_MEDIA_MARKERS)


async def _read_bounded_body(
    response: httpx.Response,
    *,
    max_bytes: int,
    truncate: bool,
    stop_on_complete_head: bool = False,
) -> bytes:
    _validate_declared_length(response, max_bytes, truncate=truncate)
    if response.is_stream_consumed:
        data = response.content
        if len(data) > max_bytes:
            if not truncate:
                raise FederationNetworkError("preview response exceeded the size limit")
            return data[:max_bytes]
        return data

    raw_encoding = response.headers.get("Content-Encoding", "identity").strip().lower()
    decoder = _IncrementalDecoder(raw_encoding, max_bytes, truncate=truncate)
    max_wire_bytes = max_bytes + 64 * 1024
    wire_received = 0
    output = bytearray()
    async for raw_chunk in response.aiter_raw():
        wire_received += len(raw_chunk)
        if wire_received > max_wire_bytes and not truncate:
            raise FederationNetworkError("preview wire response exceeded the size limit")
        decoded = decoder.feed(raw_chunk)
        if decoded:
            output.extend(decoded)
            if stop_on_complete_head and _can_stop_at_head_end(output):
                return bytes(output)
        if decoder.done or wire_received >= max_wire_bytes:
            break
    if not decoder.done and wire_received < max_wire_bytes:
        output.extend(decoder.flush())
    return bytes(output[:max_bytes] if truncate else output)


def _is_previewable_media_type(content_type: str) -> bool:
    return (
        content_type.startswith("image/") and content_type != "image/svg+xml"
    ) or content_type.startswith("video/")


async def fetch_bounded(
    url: str,
    *,
    max_bytes: int,
    method: str = "GET",
    truncate: bool = False,
    accept: str | None = None,
) -> tuple[httpx.Response, str]:
    current = normalize_preview_url(url)
    request_method = method
    extra_headers = {"Accept": accept} if accept else None
    for redirect in range(MAX_REDIRECTS + 1):
        async with await pinned_client(current) as client:
            wall_timeout = float(client.timeout.read or 6.0)
            try:
                with anyio.fail_after(min(wall_timeout, 15.0)):
                    async with client.stream(
                        request_method,
                        current,
                        headers=extra_headers,
                    ) as response:
                        if response.status_code in {301, 302, 303, 307, 308}:
                            location = response.headers.get("Location")
                            if not location or redirect == MAX_REDIRECTS:
                                raise FederationNetworkError("preview redirect limit exceeded")
                            if response.status_code == 303 and request_method != "HEAD":
                                request_method = "GET"
                            current = normalize_preview_url(urljoin(current, location))
                            continue
                        if response.status_code < 200 or response.status_code >= 300:
                            raise FederationNetworkError("preview destination returned an error")
                        body = await _read_bounded_body(
                            response,
                            max_bytes=max_bytes,
                            truncate=truncate,
                        )
                        detached_headers = [
                            (name, value)
                            for name, value in response.headers.multi_items()
                            if name.lower()
                            not in {"content-encoding", "content-length", "transfer-encoding"}
                        ]
                        return (
                            httpx.Response(
                                response.status_code,
                                headers=detached_headers,
                                content=body,
                                request=response.request,
                                extensions=response.extensions,
                            ),
                            current,
                        )
            except TimeoutError as exc:
                raise FederationNetworkError("preview response exceeded its deadline") from exc
    raise FederationNetworkError("preview redirect limit exceeded")


async def fetch_preview_target(url: str) -> FetchedPreviewTarget:
    """Follow redirects with SSRF pinning and stream only the metadata prefix."""
    current = normalize_preview_url(url)
    for redirect in range(MAX_REDIRECTS + 1):
        async with await pinned_client(current) as client:
            wall_timeout = float(client.timeout.read or 6.0)
            try:
                with anyio.fail_after(min(wall_timeout, 15.0)):
                    async with client.stream("GET", current) as response:
                        if response.status_code in {301, 302, 303, 307, 308}:
                            location = response.headers.get("Location")
                            if not location or redirect == MAX_REDIRECTS:
                                raise FederationNetworkError("preview redirect limit exceeded")
                            current = normalize_preview_url(urljoin(current, location))
                            continue
                        if response.status_code < 200 or response.status_code >= 300:
                            raise FederationNetworkError("preview destination returned an error")
                        content_type = (
                            response.headers.get("Content-Type", "")
                            .split(";", 1)[0]
                            .strip()
                            .lower()
                        )
                        if _is_previewable_media_type(content_type):
                            _validate_declared_length(response, MAX_MEDIA_BYTES, truncate=False)
                            return FetchedPreviewTarget(
                                final_url=current,
                                content_type=content_type,
                                encoding="utf-8",
                                content=b"",
                            )
                        if content_type not in {"text/html", "application/xhtml+xml"}:
                            raise FederationNetworkError("preview content type is unsupported")
                        body = await _read_bounded_body(
                            response,
                            max_bytes=MAX_HTML_BYTES,
                            truncate=True,
                            stop_on_complete_head=True,
                        )
                        return FetchedPreviewTarget(
                            final_url=current,
                            content_type=content_type,
                            encoding=response.encoding or "utf-8",
                            content=body,
                        )
            except TimeoutError as exc:
                raise FederationNetworkError("preview response exceeded its deadline") from exc
    raise FederationNetworkError("preview redirect limit exceeded")


async def fetch_oembed_metadata(oembed_url: str, page_url: str) -> dict[str, str | None]:
    try:
        fetched, _ = await fetch_bounded(
            oembed_url,
            max_bytes=MAX_OEMBED_BYTES,
            accept="application/json, application/json+oembed;q=0.9",
        )
        payload = strict_json_loads(fetched.content, label="oembed preview", allow_floats=True)
    except (FederationNetworkError, httpx.HTTPError, ValueError):
        return {}
    if not isinstance(payload, dict):
        return {}
    raw_title = payload.get("title") if isinstance(payload.get("title"), str) else None
    raw_author = payload.get("author_name") if isinstance(payload.get("author_name"), str) else None
    raw_provider = (
        payload.get("provider_name") if isinstance(payload.get("provider_name"), str) else None
    )
    raw_thumb = (
        payload.get("thumbnail_url") if isinstance(payload.get("thumbnail_url"), str) else None
    )
    thumbnail = _safe_joined_url(page_url, raw_thumb)
    return {
        "title": _clean_text(raw_title, 240),
        "description": _clean_text(raw_author, 500),
        "site_name": _clean_text(raw_provider, 100),
        "media_source": thumbnail,
        "media_type": "image" if thumbnail else None,
    }


async def _singleflight[T](key: str, factory: Callable[[], Coroutine[Any, Any, T]]) -> T:
    loop = asyncio.get_running_loop()
    task_key = (id(loop), key)
    task = _inflight_tasks.get(task_key)
    if task is None:
        task = loop.create_task(factory())
        _inflight_tasks[task_key] = task

        def _cleanup(_done: asyncio.Task[Any]) -> None:
            if _inflight_tasks.get(task_key) is _done:
                _inflight_tasks.pop(task_key, None)

        task.add_done_callback(_cleanup)
    return cast(T, await asyncio.shield(task))


def _preview_cache_key(url: str) -> str:
    return f"link-preview:value:{hashlib.sha256(url.encode()).hexdigest()}"


def media_token(settings: Settings, url: str) -> str:
    return hmac.new(
        settings.secret_key.get_secret_value().encode(),
        url.encode(),
        hashlib.sha256,
    ).hexdigest()[:48]


async def register_media(redis: Redis, settings: Settings, url: str | None) -> str | None:
    if url is None:
        return None
    token = media_token(settings, url)
    await redis.set(f"link-preview:media:{token}", url, ex=MEDIA_CAPABILITY_SECONDS)
    return f"/api/v1/link-previews/media/{token}"


async def _format_preview_response(
    redis: Redis, settings: Settings, stored: dict[str, object]
) -> dict[str, object]:
    result = dict(stored)
    source = result.pop("media_source", None)
    result["media_url"] = await register_media(
        redis, settings, source if isinstance(source, str) else None
    )
    return result


def _youtube_oembed_url(url: str) -> str | None:
    parsed = urlsplit(url)
    path = parsed.path.removesuffix("/")
    if parsed.hostname == "youtu.be":
        video_id = path.removeprefix("/")
    elif parsed.hostname in {
        "youtube.com",
        "www.youtube.com",
        "m.youtube.com",
        "music.youtube.com",
    }:
        if path == "/watch":
            video_id = parse_qs(parsed.query).get("v", [""])[0]
        elif path.startswith(("/shorts/", "/live/", "/embed/")):
            video_id = path.split("/", 2)[2]
        else:
            return None
    else:
        return None
    if not re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id):
        return None
    watch_url = f"https://www.youtube.com/watch?v={video_id}"
    return "https://www.youtube.com/oembed?" + urlencode({"url": watch_url, "format": "json"})


async def _resolve_and_cache_preview(redis: Redis, url: str) -> dict[str, object] | None:
    cache_key = _preview_cache_key(url)
    # YouTube can put all preview tags beyond the bounded HTML prefix.
    if oembed_url := _youtube_oembed_url(url):
        youtube = await fetch_oembed_metadata(oembed_url, url)
        if youtube.get("title") or youtube.get("media_source"):
            preview: dict[str, object] = {"url": url, **youtube}
            await redis.set(cache_key, json.dumps(preview), ex=PREVIEW_CACHE_SECONDS)
            return preview

    try:
        fetched = await fetch_preview_target(url)
    except (FederationNetworkError, httpx.HTTPError, ValueError):
        await redis.set(
            cache_key, json.dumps({"unavailable": True}), ex=NEGATIVE_PREVIEW_CACHE_SECONDS
        )
        return None

    hostname = urlsplit(fetched.final_url).hostname or ""
    if _is_previewable_media_type(fetched.content_type):
        value: dict[str, object] = {
            "url": fetched.final_url,
            "title": None,
            "description": None,
            "site_name": hostname,
            "media_source": fetched.final_url,
            "media_type": "image" if fetched.content_type.startswith("image/") else "video",
        }
    else:
        decoded_html = fetched.content.decode(fetched.encoding, errors="replace")
        parsed = parse_html_preview(decoded_html, fetched.final_url)
        if parsed.is_challenge:
            await redis.set(
                cache_key, json.dumps({"unavailable": True}), ex=NEGATIVE_PREVIEW_CACHE_SECONDS
            )
            return None
        metadata = dict(parsed.metadata)
        if parsed.oembed_url and (not metadata.get("title") or not metadata.get("media_source")):
            oembed = await fetch_oembed_metadata(parsed.oembed_url, fetched.final_url)
            if not metadata.get("title") and oembed.get("title"):
                metadata["title"] = oembed["title"]
            if not metadata.get("description") and oembed.get("description"):
                metadata["description"] = oembed["description"]
            if not metadata.get("site_name") and oembed.get("site_name"):
                metadata["site_name"] = oembed["site_name"]
            if not metadata.get("media_source") and oembed.get("media_source"):
                metadata["media_source"] = oembed["media_source"]
                metadata["media_type"] = oembed["media_type"]
        value = {"url": fetched.final_url, **metadata}
        if not any(value.get(key) for key in ("title", "description", "media_source")):
            await redis.set(
                cache_key, json.dumps({"unavailable": True}), ex=NEGATIVE_PREVIEW_CACHE_SECONDS
            )
            return None
        value["site_name"] = value.get("site_name") or hostname

    encoded = json.dumps(value)
    await redis.set(cache_key, encoded, ex=PREVIEW_CACHE_SECONDS)
    if fetched.final_url != url:
        await redis.set(_preview_cache_key(fetched.final_url), encoded, ex=PREVIEW_CACHE_SECONDS)
    return value


@router.post("")
async def create_link_preview(
    payload: PreviewRequest,
    response_status: Response,
    auth: AuthenticatedUser = Depends(require_user),
    redis: Redis = Depends(get_redis),
    settings: Settings = Depends(get_settings),
) -> dict[str, object]:
    await enforce_client_rate_limit(
        redis,
        response_status,
        CLIENT_RATE_LIMITS["link_preview"],
        user_id=auth.user.id,
        user_domain=auth.user.origin_domain,
    )
    try:
        url = normalize_preview_url(payload.url)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail={"code": "LINK_PREVIEW_URL_INVALID"}) from exc

    cache_key = _preview_cache_key(url)
    cached = await redis.get(cache_key)
    if cached:
        try:
            decoded: object = json.loads(cast(str, cached))
        except ValueError:
            decoded = None
        if isinstance(decoded, dict):
            if decoded.get("unavailable") is True:
                raise HTTPException(status_code=422, detail={"code": "LINK_PREVIEW_UNAVAILABLE"})
            cached_value: dict[str, object] = {str(key): item for key, item in decoded.items()}
            return await _format_preview_response(redis, settings, cached_value)
        await redis.delete(cache_key)

    resolved = await _singleflight(
        f"preview:{url}",
        lambda: _resolve_and_cache_preview(redis, url),
    )
    if resolved is None:
        raise HTTPException(status_code=422, detail={"code": "LINK_PREVIEW_UNAVAILABLE"})
    return await _format_preview_response(redis, settings, resolved)


def _decode_cached_media(raw: str) -> tuple[str, bytes] | None:
    content_type, separator, encoded = raw.partition("\n")
    if not separator or not _is_previewable_media_type(content_type):
        return None
    try:
        return content_type, base64.b64decode(encoded, validate=True)
    except (ValueError, binascii.Error):
        return None


def _media_response(response_status: Response, content: bytes, content_type: str) -> Response:
    return Response(
        content=content,
        media_type=content_type,
        headers={
            **dict(response_status.headers),
            "Cache-Control": f"private, max-age={MEDIA_CACHE_SECONDS}",
            "Content-Disposition": "inline",
            "X-Content-Type-Options": "nosniff",
            "Cross-Origin-Resource-Policy": "same-origin",
            "Content-Security-Policy": "sandbox; default-src 'none'",
        },
    )


async def _fetch_and_cache_media(redis: Redis, token: str, source: str) -> tuple[str, str, bytes]:
    cache_key = f"link-preview:media-blob:{token}"
    try:
        fetched, _ = await fetch_bounded(
            source,
            max_bytes=MAX_MEDIA_BYTES,
            accept="image/*,video/*;q=0.9,*/*;q=0.1",
        )
    except (FederationNetworkError, httpx.HTTPError, ValueError):
        await redis.set(cache_key, "unavailable", ex=NEGATIVE_PREVIEW_CACHE_SECONDS)
        return ("unavailable", "", b"")
    content_type = fetched.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
    if not _is_previewable_media_type(content_type):
        await redis.set(cache_key, "unsupported", ex=NEGATIVE_PREVIEW_CACHE_SECONDS)
        return ("unsupported", "", b"")
    if len(fetched.content) <= MAX_CACHED_MEDIA_BYTES:
        encoded = base64.b64encode(fetched.content).decode("ascii")
        await redis.set(
            cache_key,
            f"{content_type}\n{encoded}",
            ex=MEDIA_CACHE_SECONDS,
        )
    return ("ok", content_type, fetched.content)


@router.get("/media/{token}")
async def link_preview_media(
    response_status: Response,
    token: str = Path(pattern=MEDIA_PATH_PATTERN),
    auth: AuthenticatedUser = Depends(require_user),
    redis: Redis = Depends(get_redis),
) -> Response:
    await enforce_client_rate_limit(
        redis,
        response_status,
        CLIENT_RATE_LIMITS["link_preview_media"],
        user_id=auth.user.id,
        user_domain=auth.user.origin_domain,
    )
    source = await redis.get(f"link-preview:media:{token}")
    if not source:
        raise HTTPException(status_code=404, detail={"code": "LINK_PREVIEW_MEDIA_EXPIRED"})

    media_cache_key = f"link-preview:media-blob:{token}"
    cached_blob = await redis.get(media_cache_key)
    if isinstance(cached_blob, str):
        if cached_blob == "unavailable":
            raise HTTPException(status_code=502, detail={"code": "LINK_PREVIEW_MEDIA_UNAVAILABLE"})
        if cached_blob == "unsupported":
            raise HTTPException(status_code=415, detail={"code": "LINK_PREVIEW_MEDIA_UNSUPPORTED"})
        decoded_media = _decode_cached_media(cached_blob)
        if decoded_media is not None:
            return _media_response(response_status, decoded_media[1], decoded_media[0])
        await redis.delete(media_cache_key)

    status, content_type, content = await _singleflight(
        f"media:{token}",
        lambda: _fetch_and_cache_media(redis, token, cast(str, source)),
    )
    if status == "unavailable":
        raise HTTPException(status_code=502, detail={"code": "LINK_PREVIEW_MEDIA_UNAVAILABLE"})
    if status == "unsupported":
        raise HTTPException(status_code=415, detail={"code": "LINK_PREVIEW_MEDIA_UNSUPPORTED"})
    return _media_response(response_status, content, content_type)
