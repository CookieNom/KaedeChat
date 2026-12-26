"""Stream published images and videos from private storage.

Nothing is written to disk and no storage URL is ever handed out. Every request checks
that the post is still public before it reads a byte.
"""

from __future__ import annotations

import asyncio
import hashlib
import re
from collections import Counter
from collections.abc import Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from typing import Any

import structlog
from fastapi import APIRouter, Request
from fastapi.responses import PlainTextResponse, Response
from markupsafe import Markup
from sqlalchemy import select, text
from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.types import Receive, Scope, Send

from app.core.proxy import connection_client_ip
from app.core.settings import Settings, get_settings
from app.db.models import Attachment
from app.media.storage import S3Storage, StorageError
from app.public.http import SECURITY_HEADERS, Page, PublicError, database
from app.public.models import PublicSite
from app.public.visibility import row
from app.safety.media_access import object_readable, public_object

router = APIRouter(include_in_schema=False)
log = structlog.get_logger()

SEND_TIMEOUT = 30
TOTAL_TIMEOUT = 300
SLOT_WAIT = 5
STREAMS_PER_CLIENT = 12
MAX_IMAGE = 32 * 1024 * 1024
BROWSER_ONLY = {"Cache-Control": "private, no-cache"}
EDGE = {
    "Cache-Control": "public, max-age=0, must-revalidate",
    "Cloudflare-CDN-Cache-Control": "public, max-age=300, must-revalidate",
}
# The same file may be attached elsewhere. One bad verdict stops every copy.
SHOWABLE = """a.deleted_at IS NULL AND a.scan_status = 'clean'
    AND a.encryption_mode = 'plaintext' AND NOT EXISTS (
        SELECT FROM media_tombstone_sources s
        WHERE s.attachment_id = a.id AND s.attachment_domain = a.origin_domain)
    AND (a.content_sha256 IS NULL OR NOT EXISTS (
        SELECT FROM attachments bad WHERE bad.content_sha256 = a.content_sha256
        AND bad.scan_status IN ('infected', 'quarantined')))"""


@dataclass(frozen=True, slots=True)
class MediaItem:
    html: Markup
    image: str | None


def rendition(variants: Mapping[str, Any]) -> tuple[str, dict[str, Any]] | None:
    """The largest converted image up to 1024 px, or the largest there is."""
    sizes = {
        int(match[1]): (f"{name}.webp", meta)
        for name, meta in variants.items()
        if (match := re.fullmatch(r"thumbnail_([0-9]{1,5})", name))
        and isinstance(meta, dict)
        and meta.get("object_key")
    }
    if not sizes:
        return None
    return sizes[max([size for size in sizes if size <= 1024] or [max(sizes)])]


def size_attributes(meta: Mapping[str, Any]) -> Markup:
    width, height = meta.get("width"), meta.get("height")
    if type(width) is int and type(height) is int and width > 0 and height > 0:
        return Markup(' width="{}" height="{}"').format(width, height)
    return Markup("")


async def media_items(
    session: AsyncSession, page: Page, post_ids: Sequence[str]
) -> dict[str, tuple[list[MediaItem], bool]]:
    """Files to show for each post, and whether any cannot be shown."""
    result: dict[str, tuple[list[MediaItem], bool]] = {}
    found = await session.execute(
        text(
            "SELECT b.post_id, b.id, a.variants, "  # noqa: S608 - fixed fragment
            "COALESCE(a.detected_content_type, a.content_type) AS kind, "
            f"({SHOWABLE} AND a.purpose = 'attachment') AS showable "
            "FROM public_media b JOIN attachments a ON a.id = b.attachment_id "
            "AND a.origin_domain = b.attachment_domain "
            "WHERE b.post_id = ANY(:ids) AND b.removed_at IS NULL "
            "ORDER BY b.post_id, a.id, a.origin_domain"
        ),
        {"ids": list(post_ids)},
    )
    for item in found.mappings():
        files, missing = result.get(item["post_id"], ([], False))
        made = media_item(page, item) if item["showable"] else None
        if made is not None:
            files.append(made)
        result[item["post_id"]] = files, missing or made is None
    return result


def media_item(page: Page, item: RowMapping) -> MediaItem | None:
    base = f"/media/public/{item['post_id']}/{item['id']}"
    variants = item["variants"] or {}
    if item["kind"].startswith("video/"):
        video, poster = variants.get("h264"), variants.get("poster")
        poster_url = f"{base}/poster.webp" if isinstance(poster, dict) else None
        if page.settings.public_video_enabled and isinstance(video, dict):
            return MediaItem(
                Markup(
                    '<video controls playsinline preload="none" aria-label="{}"{}{}>'
                    '<source src="{}/h264.mp4" type="video/mp4"></video>'
                ).format(
                    page.t("video"),
                    Markup(' poster="{}"').format(poster_url) if poster_url else "",
                    size_attributes(video),
                    base,
                ),
                poster_url,
            )
        return None
    if not item["kind"].startswith("image/") or (image := rendition(variants)) is None:
        return None
    url = f"{base}/{image[0]}"
    return MediaItem(
        Markup('<img src="{}" alt="{}" loading="lazy" decoding="async"{}>').format(
            url, page.t("image"), size_attributes(image[1])
        ),
        url,
    )


async def artwork(
    session: AsyncSession, settings: Settings, guild_id: int, kind: str
) -> Attachment | None:
    found: Attachment | None = await session.scalar(
        select(Attachment).where(
            Attachment.asset_binding == f"guild:{settings.domain}:{guild_id}:{kind}",
            Attachment.origin_domain == settings.domain,
            Attachment.deleted_at.is_(None),
            Attachment.scan_status == "clean",
            Attachment.encryption_mode == "plaintext",
        )
    )
    return found


async def artwork_path(
    session: AsyncSession, settings: Settings, guild_id: int, slug: str, kind: str
) -> str | None:
    item = await artwork(session, settings, guild_id, kind)
    if item is None or not item.content_sha256 or rendition(item.variants or {}) is None:
        return None
    # The hash makes a new picture a new URL, so an old one is never shown for it.
    return f"/media/public/guild-{slug}/{item.content_sha256[:16]}/{kind}.webp"


def parse_range(header: str | None, size: int) -> tuple[int, int] | None:
    """One byte range, or None to send everything. Raises ValueError when impossible."""
    match = re.fullmatch(r"bytes=([0-9]{0,18})-([0-9]{0,18})", (header or "").strip())
    if match is None or not (match[1] or match[2]):
        # Several ranges at once are optional in HTTP. Send the whole file instead.
        return None
    if not match[1]:
        length = min(int(match[2]), size)
        if length == 0:
            raise ValueError("empty range")
        return size - length, size - 1
    first = int(match[1])
    last = min(int(match[2]), size - 1) if match[2] else size - 1
    if first >= size:
        raise ValueError("range starts after the end")
    return None if match[2] and int(match[2]) < first else (first, last)


def matches(header: str | None, etag: str) -> bool:
    values = [value.strip().removeprefix("W/") for value in (header or "").split(",")]
    return etag in values or "*" in values


class Slots:
    """A hard cap on open downloads, with a smaller share for each address."""

    def __init__(self, limit: int) -> None:
        self.total = asyncio.Semaphore(limit)
        self.clients: Counter[str] = Counter()
        self.changed = asyncio.Condition()
        self.each = max(1, min(STREAMS_PER_CLIENT, limit // 2))

    async def acquire(self, client: str) -> bool:
        try:
            async with asyncio.timeout(SLOT_WAIT):
                async with self.changed:
                    await self.changed.wait_for(lambda: self.clients[client] < self.each)
                    self.clients[client] += 1
                try:
                    await self.total.acquire()
                except BaseException:
                    self.forget(client)
                    raise
        except TimeoutError:
            if not self.clients[client]:
                del self.clients[client]
            return False
        return True

    def forget(self, client: str) -> None:
        self.clients[client] -= 1
        if self.clients[client] <= 0:
            del self.clients[client]

    async def release(self, client: str) -> None:
        self.total.release()
        self.forget(client)
        async with self.changed:
            self.changed.notify_all()


class ObjectResponse(Response):
    """Copy one object to the visitor in small pieces, within time limits."""

    def __init__(
        self,
        slots: Slots,
        client: str,
        storage: S3Storage,
        target: tuple[str, str],
        part: tuple[int, int],
        partial: bool,
        headers: Mapping[str, str],
        media_type: str,
    ) -> None:
        super().__init__(status_code=206 if partial else 200, media_type=media_type)
        self.slots, self.client, self.storage = slots, client, storage
        self.target, self.part, self.partial = target, part, partial
        length = part[1] - part[0] + 1
        self.headers.update({**headers, "Content-Length": str(length)})

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if not await self.slots.acquire(self.client):
            await busy()(scope, receive, send)
            return
        try:
            await self.copy(scope, receive, send)
        finally:
            await asyncio.shield(self.slots.release(self.client))

    async def copy(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            stream = await self.storage.open_get(
                *self.target,
                max_bytes=self.part[1] - self.part[0] + 1,
                byte_range=self.part if self.partial else None,
            )
        except Exception as exc:
            log.warning("public_media_unavailable", error_type=type(exc).__name__)
            await busy()(scope, receive, send)
            return

        async def body() -> None:
            await send(
                {
                    "type": "http.response.start",
                    "status": self.status_code,
                    "headers": self.raw_headers,
                }
            )
            async for chunk in chunks:
                async with asyncio.timeout(SEND_TIMEOUT):
                    await send({"type": "http.response.body", "body": chunk, "more_body": True})
            await send({"type": "http.response.body", "body": b"", "more_body": False})

        async def closed() -> None:
            while (await receive())["type"] != "http.disconnect":
                pass

        chunks = stream.chunks()
        copying, leaving = asyncio.create_task(body()), asyncio.create_task(closed())
        try:
            await asyncio.wait(
                {copying, leaving}, timeout=TOTAL_TIMEOUT, return_when=asyncio.FIRST_COMPLETED
            )
            finished = copying.done()
        finally:
            for task in (copying, leaving):
                task.cancel()
            results = await asyncio.gather(copying, leaving, return_exceptions=True)
            await chunks.aclose()
            # Closing an unstarted generator skips its cleanup, so close these as well.
            with suppress(Exception):
                await stream.response.aclose()
            await stream.client.aclose()
        if not finished or isinstance(results[0], BaseException):
            # Ending normally would let a cut-off file pass as complete. Raising makes the
            # server drop the connection, which browsers and caches treat as a failure.
            raise ConnectionAbortedError("public media download ended early")


def busy() -> Response:
    return PlainTextResponse(
        "Try again in a moment.\n",
        503,
        headers={**SECURITY_HEADERS, "Cache-Control": "no-store", "Retry-After": "5"},
    )


async def serve(
    request: Request,
    settings: Settings,
    target: tuple[str, str],
    media_type: str,
    *,
    edge: bool,
) -> Response:
    try:
        storage = S3Storage(settings)
        stored = await storage.head(*target)
    except StorageError:
        return busy()
    if stored.size < 1 or (media_type == "image/webp" and stored.size > MAX_IMAGE):
        raise PublicError(404)
    digest = hashlib.sha256(f"{target}:{stored.size}:{stored.etag}".encode()).hexdigest()
    etag = f'"{digest[:32]}"'
    headers = {
        **SECURITY_HEADERS,
        **BROWSER_ONLY,
        "ETag": etag,
        "Accept-Ranges": "bytes",
        "Content-Disposition": "inline",
        "Content-Security-Policy": "default-src 'none'; sandbox",
        "Cross-Origin-Resource-Policy": "same-origin",
        "X-Robots-Tag": "noindex",
    }
    if matches(request.headers.get("If-None-Match"), etag):
        return Response(status_code=304, headers=headers)
    condition = request.headers.get("If-Range")
    wanted = request.headers.get("Range") if condition in {None, etag} else None
    try:
        part = parse_range(wanted, stored.size) if request.method == "GET" else None
    except ValueError:
        headers["Content-Range"] = f"bytes */{stored.size}"
        return Response(status_code=416, headers=headers)
    whole = part or (0, stored.size - 1)
    if part:
        headers["Content-Range"] = f"bytes {part[0]}-{part[1]}/{stored.size}"
    elif edge:
        headers.update(EDGE)
    if request.method == "HEAD":
        headers["Content-Length"] = str(stored.size)
        return Response(headers=headers, media_type=media_type)
    slots: Slots = request.app.state.media_slots
    client = connection_client_ip(request, settings)
    return ObjectResponse(
        slots, client, storage, target, whole, part is not None, headers, media_type
    )


async def checked(
    session: AsyncSession, settings: Settings, bucket: str, key: object
) -> tuple[str, str] | None:
    if not isinstance(key, str):
        return None
    try:
        target = public_object(f"/{bucket}/{key}", settings)
    except ValueError:
        return None
    return target[:2] if await object_readable(session, settings, target) else None


async def edge_allowed(session: AsyncSession, settings: Settings) -> bool:
    """Only let Cloudflare keep files while removals are known to reach it."""
    if not settings.public_media_cdn_enabled:
        return False
    site = await session.get(PublicSite, 1)
    if site is None or site.cdn_verified_at is None:
        return False
    return not await session.scalar(
        text("SELECT EXISTS (SELECT FROM public_cache_purges WHERE attempts >= 3)")
    )


@router.api_route("/media/public/{post_id}/{asset_id}/{name}", methods=["GET", "HEAD"])
async def public_media(request: Request, post_id: str, asset_id: str, name: str) -> Response:
    # A query string would create endless separate copies in a shared cache.
    if request.url.query:
        raise PublicError(404)
    settings = get_settings()
    if post_id.startswith("guild-"):
        return await guild_media(request, settings, post_id.removeprefix("guild-"), asset_id, name)
    match = re.fullmatch(r"(thumbnail_[0-9]{1,5}|poster)\.webp|(h264)\.mp4", name)
    if match is None or (match[2] and not settings.public_video_enabled):
        raise PublicError(404)
    async with database(request) as session:
        item = await row(
            session,
            "SELECT a.variants FROM live_posts p "  # noqa: S608 - fixed fragment
            "JOIN public_media b ON b.post_id = p.id AND b.removed_at IS NULL "
            "JOIN attachments a ON a.id = b.attachment_id "
            "AND a.origin_domain = b.attachment_domain "
            "AND a.message_id = p.message_id AND a.message_domain = p.message_domain "
            f"WHERE p.id = :post AND b.id = :asset AND a.purpose = 'attachment' AND {SHOWABLE}",
            {"post": post_id, "asset": asset_id},
        )
        if item is None:
            removed = await session.scalar(
                text(
                    "SELECT b.removed_at IS NOT NULL OR p.withdrawn_at IS NOT NULL "
                    "OR f.disabled_at IS NOT NULL FROM public_media b "
                    "JOIN public_posts p ON p.id = b.post_id "
                    "JOIN public_forums f ON f.id = p.forum_id "
                    "WHERE b.id = :asset AND b.post_id = :post"
                ),
                {"post": post_id, "asset": asset_id},
            )
            raise PublicError(410 if removed else 404)
        meta = (item["variants"] or {}).get(match[1] or match[2])
        target = await checked(
            session,
            settings,
            settings.media_derived_bucket,
            meta.get("object_key") if isinstance(meta, dict) else None,
        )
        edge = await edge_allowed(session, settings)
    # The database connection is back in the pool before the download starts.
    if target is None:
        raise PublicError(404)
    return await serve(
        request, settings, target, "video/mp4" if match[2] else "image/webp", edge=edge
    )


async def guild_media(
    request: Request, settings: Settings, slug: str, digest: str, name: str
) -> Response:
    kind = name.removesuffix(".webp")
    if kind not in {"icon", "banner"} or name == kind:
        raise PublicError(404)
    async with database(request) as session:
        guild = await row(
            session,
            "SELECT guild_id FROM live_guilds WHERE slug = :slug AND show_artwork",
            {"slug": slug},
        )
        item = await artwork(session, settings, guild["guild_id"], kind) if guild else None
        image = rendition(item.variants or {}) if item else None
        if item is None or image is None or (item.content_sha256 or "")[:16] != digest:
            raise PublicError(404)
        target = await checked(
            session, settings, settings.media_derived_bucket, image[1]["object_key"]
        )
    if target is None:
        raise PublicError(404)
    return await serve(request, settings, target, "image/webp", edge=False)
