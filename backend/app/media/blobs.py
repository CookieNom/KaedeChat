"""Instance-local immutable bytes. Attachment rows remain the reference ledger."""

from __future__ import annotations

import asyncio
import hashlib
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from time import monotonic
from uuid import uuid4

import structlog
from redis.asyncio import Redis
from sqlalchemy import delete, exists, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.settings import Settings
from app.db.models import Attachment, MediaBlob, VideoEncode
from app.media.digest_revocation import valid_content_digest
from app.media.storage import S3Storage, StorageError

log = structlog.get_logger()

# Longer than public and private download capabilities.
GRACE = timedelta(minutes=15)
BLOB_PATH = re.compile(
    r"[^/]+/blobs/[0-9a-f]{32}/(original|thumbnail_[0-9]+\.webp|poster\.webp|h264\.mp4)"
)


def shared(key: str) -> bool:
    return BLOB_PATH.fullmatch(key) is not None


def eligible(asset: Attachment, settings: Settings) -> bool:
    # Called after successful scanning, just before the clean transition.
    return (
        asset.origin_domain == settings.domain
        and asset.purpose == "attachment"
        and asset.encryption_mode == "plaintext"
        and asset.report_id is None
        and asset.deleted_at is None
        and valid_content_digest(asset.content_sha256)
    )


async def store_blob(
    session: AsyncSession,
    settings: Settings,
    storage: S3Storage,
    asset: Attachment,
    variant: str,
    data: bytes | Path,
    content_type: str,
    digest: str,
    size: int,
) -> str:
    # Never share a derivative across unrelated originals. Safety removal
    # revokes all copies of an original, including every rendition of it.
    identity = (
        settings.domain,
        str(asset.content_sha256),
        variant,
        content_type,
        digest,
        str(size),
    )
    fingerprint = hashlib.sha256("\0".join(identity).encode()).hexdigest()
    name = {"original": "original", "h264": "h264.mp4"}.get(variant, f"{variant}.webp")
    key = f"{settings.domain}/blobs/{uuid4().hex}/{name}"
    if not shared(key) or not eligible(asset, settings):
        raise ValueError("Invalid shared media")
    check_at = datetime.now(UTC) + GRACE
    # Serialize publication of one fingerprint through the pointer commit.
    # The row lock also fences the collector, which skips busy rows.
    await session.scalar(
        select(
            func.pg_advisory_xact_lock(func.hashtextextended(f"kaede-media-blob:{fingerprint}", 0))
        )
    )
    actual = await session.scalar(
        select(MediaBlob.object_key).where(MediaBlob.fingerprint == fingerprint).with_for_update()
    )
    if actual is not None:
        return actual

    # Commit a cleanup receipt independently before PUT. A failed PUT, worker
    # crash or rollback leaves only a retired key that GC can safely reclaim.
    async with AsyncSession(session.bind, join_transaction_mode="create_savepoint") as receipts:
        receipts.add(MediaBlob(object_key=key, variant=variant, size=size, check_at=check_at))
        await receipts.commit()
    reservation = await session.scalar(
        select(MediaBlob)
        .where(MediaBlob.object_key == key, MediaBlob.check_at == check_at)
        .with_for_update()
    )
    if reservation is None:
        raise StorageError("Media reservation expired")
    bucket = (
        settings.media_attachments_bucket
        if variant == "original"
        else settings.media_derived_bucket
    )
    if isinstance(data, Path):
        await storage.put_file(
            bucket, key, data, size=size, sha256=digest, content_type=content_type
        )
    else:
        await storage.put(bucket, key, data, content_type)
    reservation.fingerprint = fingerprint
    return key


async def sweep_blobs(
    session: AsyncSession, settings: Settings, storage: S3Storage, *, limit: int = 500
) -> int:
    now = datetime.now(UTC)
    rows = list(
        await session.scalars(
            select(MediaBlob)
            .where(MediaBlob.check_at <= now)
            .order_by(MediaBlob.check_at)
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
    )
    if not rows:
        await session.commit()
        return 0
    # Take a fresh snapshot *after* locking the generations. A publisher may
    # have committed a new reference while the initial query was running.
    referenced = set(
        await session.scalars(
            text("""
        SELECT b.object_key FROM media_blobs b
        WHERE b.object_key = ANY(CAST(:keys AS varchar[])) AND
        CASE WHEN b.variant = 'original' THEN EXISTS (
            SELECT FROM attachments a WHERE a.origin_domain = :domain
              AND a.deleted_at IS NULL AND a.object_key = b.object_key
        ) ELSE EXISTS (
            SELECT FROM attachments a WHERE a.origin_domain = :domain
              AND a.deleted_at IS NULL AND a.variants @>
                jsonb_build_object(b.variant, jsonb_build_object('object_key', b.object_key))
        ) END
    """),
            {"keys": [row.object_key for row in rows], "domain": settings.domain},
        )
    )
    pending = []
    for blob in rows:
        key = blob.object_key
        blob.check_at = now + GRACE
        if key in referenced:
            continue
        if blob.fingerprint is not None:
            # Retire in a separate committed transaction. A delayed or retried
            # DELETE can never hit a new upload, even after a worker crash.
            blob.fingerprint = None
            continue
        bucket = (
            settings.media_attachments_bucket
            if blob.variant == "original"
            else settings.media_derived_bucket
        )
        pending.append((bucket, key))
    # Release publisher locks before doing network I/O. Retired keys are never
    # reused. check_at is also a retry lease if this worker dies mid-delete.
    await session.commit()
    removed = []
    for bucket, key in pending:
        try:
            await storage.delete(bucket, key)
        except StorageError:
            continue
        removed.append(key)
    if removed:
        await session.execute(delete(MediaBlob).where(MediaBlob.object_key.in_(removed)))
        await session.commit()
    return len(removed)


async def _migrate_attachment(
    session: AsyncSession, settings: Settings, storage: S3Storage, asset: Attachment, digest: str
) -> None:
    from app.media.service import clean_object_key, derived_object_key

    old = clean_object_key(settings.domain, asset.id, digest)
    body = await storage.get(
        settings.media_attachments_bucket, old, max_bytes=settings.media_max_attachment_bytes
    )
    if len(body) != asset.size or hashlib.sha256(body).hexdigest() != digest:
        raise StorageError(f"Legacy attachment {asset.id} failed integrity verification")
    retired = [("original", old, asset.size)]
    variants = dict(asset.variants)
    for name, meta in variants.items():
        if not isinstance(meta, dict) or not isinstance(meta.get("object_key"), str):
            continue
        prior = meta["object_key"]
        expected = (
            f"{settings.domain}/{asset.id}/h264.mp4"
            if name == "h264"
            else derived_object_key(settings.domain, asset.id, name)
        )
        if prior != expected or not re.fullmatch(r"thumbnail_[0-9]+|poster|h264", name):
            continue
        content = await storage.get(
            settings.media_derived_bucket, prior, max_bytes=settings.media_max_attachment_bytes
        )
        if len(content) != meta.get("size") or not isinstance(meta.get("content_type"), str):
            raise StorageError(f"Legacy attachment {asset.id} has inconsistent rendition metadata")
        key = await store_blob(
            session,
            settings,
            storage,
            asset,
            name,
            content,
            meta["content_type"],
            hashlib.sha256(content).hexdigest(),
            len(content),
        )
        variants[name] = {**meta, "object_key": key}
        retired.append((name, prior, len(content)))
    asset.object_key = await store_blob(
        session,
        settings,
        storage,
        asset,
        "original",
        body,
        str(asset.detected_content_type),
        digest,
        asset.size,
    )
    asset.variants = variants
    for variant, key, size in retired:
        session.add(
            MediaBlob(
                object_key=key, variant=variant, size=size, check_at=datetime.now(UTC) + GRACE
            )
        )


async def backfill(
    session: AsyncSession,
    settings: Settings,
    storage: S3Storage,
    *,
    limit: int,
    redis: Redis | None = None,
) -> int:
    """Commit each migration separately. Scheduled runs resume a bounded scan."""
    from sqlalchemy.orm import aliased

    from app.media.digest_revocation import DIGEST_REVOCATION_STATUSES, try_lock_asset_digest
    from app.safety.enforcement import pending_attachment_review

    other = aliased(Attachment)
    candidate = select(Attachment).where(
        Attachment.origin_domain == settings.domain,
        Attachment.scan_status == "clean",
        Attachment.deleted_at.is_(None),
        Attachment.report_id.is_(None),
        Attachment.source_attachment_id.is_(None),
        Attachment.purpose == "attachment",
        Attachment.encryption_mode == "plaintext",
        Attachment.detected_content_type.is_not(None),
        Attachment.object_key
        == func.concat(
            settings.domain, "/", Attachment.id, "/clean/", Attachment.content_sha256, "/original"
        ),
        ~pending_attachment_review(),
        # The video worker fences publication against the original key it read.
        ~exists().where(
            VideoEncode.origin_domain == Attachment.origin_domain,
            VideoEncode.attachment_id == Attachment.id,
            VideoEncode.run_at.is_not(None),
        ),
        exists().where(
            other.origin_domain == settings.domain,
            other.content_sha256 == Attachment.content_sha256,
            other.id != Attachment.id,
            other.source_attachment_id.is_(None),
            other.scan_status == "clean",
            other.encryption_mode == "plaintext",
            other.purpose == "attachment",
            other.report_id.is_(None),
            other.deleted_at.is_(None),
        ),
        ~exists().where(
            other.origin_domain == settings.domain,
            other.content_sha256 == Attachment.content_sha256,
            other.scan_status.in_(DIGEST_REVOCATION_STATUSES),
        ),
    )
    after = 0
    through = None
    if redis is not None:
        cursor = f"media:blob-backfill:{settings.domain}"
        # Suppress duplicate scheduler deliveries. Expiration also recovers
        # from worker crashes. The manual CLI still uses the same row locks.
        if not await redis.set(f"{cursor}:lease", "1", nx=True, ex=240):
            return 0
        saved = await redis.get(cursor)
        if saved == "done":
            return 0
        after = int(saved or 0)
        # Bound database work even on instances with very few duplicates.
        through = await session.scalar(
            select(Attachment.id)
            .where(Attachment.origin_domain == settings.domain, Attachment.id > after)
            .order_by(Attachment.id)
            .offset(1999)
            .limit(1)
        )
        if through is not None:
            candidate = candidate.where(Attachment.id <= through)
    count = 0
    deadline = monotonic() + 120
    for _ in range(limit):
        if redis is not None and monotonic() >= deadline:
            break
        asset = await session.scalar(
            candidate.where(Attachment.id > after)
            .order_by(Attachment.id)
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        if asset is None:
            if redis is not None:
                if through is None:
                    await redis.set(cursor, "done", ex=6 * 3600)
                else:
                    await redis.set(cursor, str(through))
            return count
        after = asset.id
        digest = asset.content_sha256
        if not valid_content_digest(digest) or not await try_lock_asset_digest(session, digest):
            await session.rollback()
            continue
        try:
            async with asyncio.timeout(90 if redis is not None else None):
                await _migrate_attachment(session, settings, storage, asset, digest)
        except (StorageError, TimeoutError):
            await session.rollback()
            if redis is None:
                raise
            log.warning("media_backfill_deferred", attachment_id=after, exc_info=True)
            continue
        await session.commit()
        count += 1
    if redis is not None:
        await redis.set(cursor, str(after))
    return count


async def storage_stats(session: AsyncSession, domain: str) -> dict[str, int]:
    """Aggregate live managed references, excluding announcement mirrors."""
    row = (
        await session.execute(
            text("""
        WITH active AS (
            SELECT object_key, variants FROM attachments
            WHERE origin_domain = :domain AND deleted_at IS NULL AND scan_status = 'clean'
              AND purpose = 'attachment' AND encryption_mode = 'plaintext'
              AND report_id IS NULL AND source_attachment_id IS NULL
        ), refs AS (
            SELECT object_key FROM active
            UNION ALL
            SELECT value->>'object_key' FROM active, jsonb_each(variants)
        ), usage AS (
            SELECT object_key, count(*) AS copies FROM refs GROUP BY object_key
        )
        SELECT sum(size * copies), sum(size), sum(copies - 1)
        FROM usage JOIN media_blobs USING (object_key) WHERE fingerprint IS NOT NULL
    """),
            {"domain": domain},
        )
    ).one()
    return {
        "media_logical_bytes": int(row[0] or 0),
        "media_stored_bytes": int(row[1] or 0),
        "media_duplicate_count": int(row[2] or 0),
    }
