"""Durable, bounded H.264 jobs. No FFmpeg work on the request or scan path."""

from __future__ import annotations

import asyncio
import hashlib
import tempfile
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

import structlog
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.settings import Settings
from app.db.models import Attachment, Message, VideoEncode
from app.media.blobs import store_blob
from app.media.digest_revocation import (
    has_terminal_evidence,
    try_lock_asset_digest,
    valid_content_digest,
)
from app.media.processing import VIDEO_TYPES
from app.media.storage import S3Storage
from app.media.transcode import MAX_INPUT, InvalidVideo, encode_video, fetch_source

log = structlog.get_logger()
MAX_ATTEMPTS = 3
# Claims outlive the wall timeout, including object-store I/O. Each claim
# increments attempts, which also fences stale workers after a restart.
JOB_TIMEOUT = 420
SessionFactory = async_sessionmaker[AsyncSession]
Notify = Callable[[AsyncSession, Attachment], Awaitable[None]]


def eligible(asset: Attachment, settings: Settings) -> bool:
    return (
        asset.origin_domain == settings.domain
        and asset.purpose == "attachment"
        and asset.scan_status == "clean"
        and asset.deleted_at is None
        and asset.encryption_mode == "plaintext"
        and asset.report_id is None
        and asset.interaction_id is None
        and asset.interaction_response_id is None
        and asset.source_attachment_id is None
        and asset.detected_content_type in VIDEO_TYPES
        and 0 < asset.size <= MAX_INPUT
        and valid_content_digest(asset.content_sha256)
    )


async def queue_video(session: AsyncSession, settings: Settings, *assets: Attachment) -> bool:
    if not assets or not settings.media_video_encode_slots:
        return False
    # Cache authorizations can request overlapping batches in different orders.
    rows = [
        {"attachment_id": asset.id, "origin_domain": asset.origin_domain}
        for asset in sorted(assets, key=lambda item: item.id)
        if eligible(asset, settings) and "h264" not in asset.variants
    ]
    if not rows:
        return False
    await session.execute(insert(VideoEncode).values(rows).on_conflict_do_nothing())
    return True


async def claim(session: AsyncSession, settings: Settings) -> VideoEncode | None:
    # Serialize only admission across Taskiq processes. No DB connection is
    # needed while fetching or encoding. Backoff also occupies a slot briefly.
    if not settings.media_video_encode_slots or not await session.scalar(
        select(func.pg_try_advisory_xact_lock(0x4B414544, 0x48323634))
    ):
        return None
    now = datetime.now(UTC)
    local = VideoEncode.origin_domain == settings.domain
    active = await session.scalar(
        select(func.count()).select_from(VideoEncode).where(local, VideoEncode.run_at > now)
    )
    if (active or 0) >= settings.media_video_encode_slots:
        return None
    job = await session.scalar(
        select(VideoEncode)
        .join(Attachment)
        .where(local, VideoEncode.run_at <= now, Attachment.message_id.is_not(None))
        .order_by(VideoEncode.run_at, VideoEncode.attachment_id)
        .limit(1)
        .with_for_update(of=VideoEncode, skip_locked=True)
    )
    if job is None:
        return None
    if job.attempts >= MAX_ATTEMPTS:
        job.run_at = None
        return None
    job.attempts += 1
    job.run_at = now + timedelta(seconds=JOB_TIMEOUT + 60)
    return job


async def live_asset(
    session: AsyncSession, job: VideoEncode, settings: Settings, *, lock: bool = False
) -> Attachment | None:
    query = (
        select(Attachment)
        .join(
            Message,
            (Attachment.message_id == Message.id)
            & (Attachment.message_domain == Message.origin_domain),
        )
        .where(
            Attachment.id == job.attachment_id,
            Attachment.origin_domain == job.origin_domain,
            Message.deleted_at.is_(None),
            Message.safety_state.is_(None),
        )
    )
    if lock:
        query = query.with_for_update(of=Attachment)
    asset = await session.scalar(query)
    if not asset or not eligible(asset, settings) or asset.content_sha256 is None:
        return None
    # Never wait for a verdict holding the digest lock while we own the row.
    # Contention is retryable. A confirmed match prevents upload and dispatch.
    if lock and not await try_lock_asset_digest(session, asset.content_sha256):
        raise RuntimeError("video digest fence is busy")
    if await has_terminal_evidence(session, settings.domain, asset.content_sha256):
        return None
    return asset


async def own_job(session: AsyncSession, job: VideoEncode) -> VideoEncode | None:
    current = await session.get(
        VideoEncode, (job.attachment_id, job.origin_domain), with_for_update=True
    )
    return current if current and current.attempts == job.attempts else None


def file_hash(path: Path) -> str:
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


async def process(
    factory: SessionFactory, settings: Settings, job: VideoEncode, notify: Notify
) -> None:
    async with factory() as session:
        asset = await live_asset(session, job, settings)
        if not asset:
            raise InvalidVideo("Attachment unavailable")
        session.expunge(asset)
    if "h264" not in asset.variants:
        storage = S3Storage(settings)
        with tempfile.TemporaryDirectory(prefix="kaede-video-") as directory:
            source = Path(directory) / "source"
            output = Path(directory) / "playback.mp4"
            await fetch_source(
                storage,
                settings.media_attachments_bucket,
                asset.object_key,
                source,
                asset.size,
                str(asset.content_sha256),
            )
            metadata = await encode_video(source, output, str(asset.detected_content_type))
            digest = await asyncio.to_thread(file_hash, output)
            async with factory.begin() as session:
                # Fence purge, replacement and moderation before publishing.
                current = await live_asset(session, job, settings, lock=True)
                if (
                    not current
                    or current.object_key != asset.object_key
                    or current.content_sha256 != asset.content_sha256
                ):
                    raise InvalidVideo("Attachment changed during encode")
                if not await own_job(session, job):
                    return
                if "h264" not in current.variants:
                    async with asyncio.timeout(45):
                        key = await store_blob(
                            session,
                            settings,
                            storage,
                            current,
                            "h264",
                            output,
                            "video/mp4",
                            digest,
                            int(metadata["size"]),
                        )
                    current.variants = {**current.variants, "h264": {**metadata, "object_key": key}}
    # The client must be able to authorize the MP4 before the event arrives.
    # Retain the job until dispatch succeeds. Retries skip an existing encode.
    async with factory.begin() as session:
        published = await live_asset(session, job, settings, lock=True)
        if published and "h264" in published.variants:
            await notify(session, published)
        owned = await own_job(session, job)
        if owned:
            await session.delete(owned)


async def work_one(factory: SessionFactory, settings: Settings, notify: Notify) -> bool:
    async with factory.begin() as session:
        job = await claim(session, settings)
    if not job:
        return False
    try:
        async with asyncio.timeout(JOB_TIMEOUT):
            await process(factory, settings, job, notify)
    except Exception as exc:
        retry = not isinstance(exc, InvalidVideo) and job.attempts < MAX_ATTEMPTS
        log.warning(
            "video_encode_failed",
            attachment_id=str(job.attachment_id),
            error=type(exc).__name__,
            retry=retry,
        )
        async with factory.begin() as session:
            owned = await own_job(session, job)
            if owned:
                owned.run_at = (
                    datetime.now(UTC) + timedelta(seconds=10 * job.attempts) if retry else None
                )
    return True
