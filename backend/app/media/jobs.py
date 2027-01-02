from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import anyio
import structlog
from redis.asyncio import Redis
from sqlalchemy import and_, exists, func, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.capacity import cache_pressure, scratch_paused
from app.core.settings import Settings
from app.core.snowflake import SnowflakeGenerator
from app.db.bot_models import AbuseReport
from app.db.models import (
    Attachment,
    RemoteMediaCache,
    RemoteMediaOrphan,
    RemoteMediaTombstone,
)
from app.media import blobs
from app.media.digest_revocation import (
    has_terminal_evidence,
    try_lock_asset_digest,
    valid_content_digest,
)
from app.media.photodna import (
    PhotoDNAAnimationDeferred,
    PhotoDNAFinding,
    PhotoDNAInputRejected,
    PhotoDNARateLimited,
    photodna_report,
    photodna_report_values,
    scan_image,
)
from app.media.processing import (
    IMAGE_PIPELINE_VERSION,
    IMAGE_TYPES,
    VIDEO_TYPES,
    Derivative,
    MediaValidationError,
    clamav_scan,
    content_digest,
    detect_audio_container,
    image_derivative_sizes,
    image_derivatives,
    sniff_content_type,
    validate_detected_type,
    video_poster,
)
from app.media.service import (
    clean_object_key,
    derived_object_key,
    discard_attachment,
    expired_pending_attachments,
    original_object_key,
)
from app.media.storage import S3Storage, StorageError
from app.media.video_queue import queue_video

log = structlog.get_logger()
_IMAGE_RENDER_LIMITER = anyio.CapacityLimiter(1)

# Official clients bound one upload attempt to at most 15 minutes (web), five
# minutes (desktop), or three minutes (mobile). Wait strictly longer than the
# largest bound so a PUT accepted just before presign expiry cannot complete
# after the staging marker is cleared at the timeout boundary.
STAGING_UPLOAD_COMPLETION_GRACE_SECONDS = 16 * 60


class TerminalCommitPreparationError(Exception):
    """Prevent a failed terminal outbox write from becoming a media retry state."""


async def delete_private_object(storage: S3Storage, bucket: str, key: str) -> None:
    # Only the registry sweep may reclaim shared objects during ordinary cleanup.
    if not blobs.shared(key):
        await storage.delete(bucket, key)


async def delete_terminal_attachment_objects(
    storage: S3Storage, settings: Settings, attachment: Attachment
) -> bool:
    """Best-effort deletion used immediately and by the durable staging sweep.

    The terminal decision blocks new download links. Existing direct S3 links
    may still work until deletion succeeds or their authorization expires. Keeping
    ``staging_object_key`` populated makes a failed deletion retryable.
    """

    objects: set[tuple[str, str]] = {(settings.media_attachments_bucket, attachment.object_key)}
    if attachment.staging_object_key is not None:
        objects.add((settings.media_attachments_bucket, attachment.staging_object_key))
    for raw in attachment.variants.values():
        if isinstance(raw, dict) and isinstance(raw.get("object_key"), str):
            objects.add((settings.media_derived_bucket, raw["object_key"]))

    complete = True
    for bucket, key in objects:
        try:
            await delete_private_object(storage, bucket, key)
        except StorageError:
            complete = False
            log.exception(
                "media_terminal_object_delete_failed",
                attachment_id=str(attachment.id),
                scan_status=attachment.scan_status,
                bucket=bucket,
                object_key=key,
            )
    return complete


def attachment_photodna_report(attachment: Attachment, finding: PhotoDNAFinding) -> AbuseReport:
    """Create a retry-stable metadata-only report for a local upload."""

    if attachment.detected_content_type is None or attachment.content_sha256 is None:
        raise RuntimeError("PhotoDNA report requires finalized media metadata")
    # Attachment IDs are minted by the same instance-wide snowflake lease as
    # user-created report IDs. Reusing one is retry-stable and collision-free.
    return photodna_report(
        report_id=attachment.id,
        attachment_ref=f"{attachment.id}@{attachment.origin_domain}",
        finding=finding,
        uploader_ref=f"{attachment.uploader_id}@{attachment.uploader_domain}",
        message_ref=(
            f"{attachment.message_id}@{attachment.message_domain}"
            if attachment.message_id is not None and attachment.message_domain is not None
            else None
        ),
        purpose=attachment.purpose,
        detected_content_type=attachment.detected_content_type,
        content_sha256=attachment.content_sha256,
    )


async def update_report_evidence_status(
    session: AsyncSession,
    attachment: Attachment,
    scan_status: str,
    *,
    finding: PhotoDNAFinding | None = None,
) -> None:
    """Project a disclosed plaintext copy's scan result onto its existing report."""

    report_id = getattr(attachment, "report_id", None)
    if report_id is None:
        return
    report = await session.get(AbuseReport, report_id)
    if report is None:
        return
    evidence = dict(report.evidence)
    evidence["disclosed_attachment_scan_status"] = scan_status
    if attachment.detected_content_type is not None:
        evidence["disclosed_detected_content_type"] = attachment.detected_content_type
    if finding is not None:
        if attachment.content_sha256 is None or attachment.detected_content_type is None:
            raise RuntimeError("PhotoDNA report evidence requires finalized media metadata")
        values = photodna_report_values(
            report_id=report.id,
            attachment_ref=f"{attachment.id}@{attachment.origin_domain}",
            finding=finding,
            uploader_ref=f"{attachment.uploader_id}@{attachment.uploader_domain}",
            message_ref=report.message_ref,
            purpose="report_evidence",
            detected_content_type=attachment.detected_content_type,
            content_sha256=attachment.content_sha256,
        )
        evidence["photodna"] = values["evidence"]
        report.category = "illegal_content"
    report.evidence = evidence


def image_derivatives_are_current(attachment: Attachment) -> bool:
    if attachment.detected_content_type not in IMAGE_TYPES:
        return True
    for size in image_derivative_sizes(attachment.purpose):
        name = f"thumbnail_{size}"
        raw = attachment.variants.get(name)
        if not isinstance(raw, dict) or raw.get("processing_version") != IMAGE_PIPELINE_VERSION:
            return False
    return True


def staging_upload_grace_elapsed(
    upload_expires_at: datetime | None,
    *,
    now: datetime,
) -> bool:
    if upload_expires_at is None:
        return True
    return upload_expires_at + timedelta(seconds=STAGING_UPLOAD_COMPLETION_GRACE_SECONDS) < now


@dataclass(frozen=True, slots=True)
class RenderInput:
    key: str
    digest: str
    background: bool

    def matches(self, attachment: Attachment) -> bool:
        if (
            not valid_content_digest(self.digest)
            or self.digest != attachment.content_sha256
            or self.key != attachment.object_key
            or self.key == attachment.staging_object_key
            or attachment.encryption_mode != "plaintext"
            or attachment.detected_content_type not in IMAGE_TYPES
            or self.background != needs_background_removal(attachment)
        ):
            return False
        if attachment.scan_status == "clean":
            return blobs.shared(self.key) or self.key == clean_object_key(
                attachment.origin_domain, attachment.id, self.digest
            )
        return self.key == f"scanned/{attachment.origin_domain}/{attachment.id}/{self.digest}"


def needs_background_removal(attachment: Attachment) -> bool:
    return attachment.purpose in {"sticker", "emoji"} and bool(
        (attachment.media_transform or {}).get("remove_background")
    )


async def process_attachment_record(
    session: AsyncSession,
    settings: Settings,
    attachment_id: int,
    origin_domain: str,
    *,
    before_terminal_commit: Callable[[Attachment], Awaitable[None]] | None = None,
    redis: Redis | None = None,
    allow_slow_animation: bool = True,
    render_input: RenderInput | None = None,
    defer_render: Callable[[RenderInput], Awaitable[None]] | None = None,
    snowflake: SnowflakeGenerator | None = None,
) -> str:
    async def prepare_terminal_commit(attachment: Attachment) -> None:
        # Serialize the terminal transition with bind-time evidence checks and
        # digest-proof cleanup. This is needed even when a caller has no
        # projection callback: the terminal row itself is digest revocation
        # evidence observed by future asset binds.
        if valid_content_digest(attachment.content_sha256) and not await try_lock_asset_digest(
            session,
            attachment.content_sha256,
        ):
            # This path already owns the Attachment row. Never wait on a bind
            # that owns digest and may be waiting to replace this same row.
            raise TerminalCommitPreparationError("terminal digest fence is busy")
        if before_terminal_commit is None:
            return
        try:
            await before_terminal_commit(attachment)
        except Exception as exc:
            # The caller's outbox work belongs to the verdict transaction. Do
            # not let the ordinary media RuntimeError handler commit a partial
            # deleted/failed row when that preparation aborts.
            raise TerminalCommitPreparationError from exc

    async def reject_retained_terminal_digest(
        attachment: Attachment,
        storage: S3Storage,
    ) -> bool:
        """Fence a bind-capable clean transition against retained evidence."""

        digest = attachment.content_sha256
        if not valid_content_digest(digest):
            raise TerminalCommitPreparationError("clean public asset has no valid digest")
        # This lifecycle path already owns the Attachment row. A capability or
        # repair owns digest before taking Attachment, so waiting would form
        # the inverse cycle; rollback and let the media task retry instead.
        if not await try_lock_asset_digest(session, digest):
            raise TerminalCommitPreparationError("clean asset digest fence is busy")
        if not await has_terminal_evidence(session, settings.domain, digest):
            return False
        # The bytes passed their independent scan, so do not copy or disclose
        # the original moderation category. A neutral terminal state is the
        # durable propagation marker for the same local digest.
        attachment.scan_status = "rejected"
        if attachment.staging_object_key is None:
            attachment.staging_object_key = attachment.object_key
        await discard_attachment(session, settings, attachment)
        await prepare_terminal_commit(attachment)
        await session.commit()
        await delete_terminal_attachment_objects(storage, settings, attachment)
        return True

    # All media lifecycle paths use the advisory ref fence before taking an
    # Attachment row lock.  Metadata disclosure takes the same fence before
    # its recipient writes, so a verdict can never deadlock as row -> media
    # while disclosure is waiting media -> FK KEY SHARE.
    from app.media.tombstones import lock_media_tombstone_ref

    await lock_media_tombstone_ref(session, attachment_id, origin_domain)
    attachment = await session.scalar(
        select(Attachment)
        .where(Attachment.id == attachment_id, Attachment.origin_domain == origin_domain)
        .with_for_update()
    )
    if attachment is None:
        return "missing"
    if attachment.deleted_at is not None:
        if (
            attachment.scan_status in {"infected", "quarantined", "rejected"}
            and before_terminal_commit is not None
        ):
            await prepare_terminal_commit(attachment)
            await session.commit()
            return attachment.scan_status
        return "missing"
    if attachment.finalized_at is None:
        return "pending_upload"
    from app.safety.enforcement import case_for_attachment

    pending_case = await case_for_attachment(session, attachment)
    if pending_case is not None and pending_case.status == "pending":
        await delete_terminal_attachment_objects(S3Storage(settings), settings, attachment)
        return "pending_review"
    if render_input is not None and not render_input.matches(attachment):
        return "stale"
    if attachment.encryption_mode == "e2ee":
        if attachment.scan_status == "encrypted":
            return "encrypted"
        storage = S3Storage(settings)
        staging_key = attachment.object_key
        try:
            data = await storage.get(
                settings.media_attachments_bucket,
                staging_key,
                max_bytes=settings.media_max_attachment_bytes,
            )
            if len(data) != attachment.size:
                raise MediaValidationError("stored ciphertext size changed after finalization")
            digest = content_digest(data)
            final_key = clean_object_key(origin_domain, attachment_id, digest)
            await storage.put(
                settings.media_attachments_bucket,
                final_key,
                data,
                "application/octet-stream",
            )
            attachment.content_sha256 = digest
            attachment.object_key = final_key
            attachment.staging_object_key = staging_key
            attachment.scan_status = "encrypted"
            await session.commit()
            try:
                await delete_private_object(storage, settings.media_attachments_bucket, staging_key)
            except StorageError:
                log.exception(
                    "encrypted_media_staging_delete_failed",
                    attachment_id=str(attachment_id),
                    staging_key=staging_key,
                )
            return "encrypted"
        except (MediaValidationError, StorageError, RuntimeError):
            attachment.scan_status = "failed"
            await session.commit()
            log.exception("encrypted_media_processing_failed", attachment_id=str(attachment_id))
            raise
    reprocessing = attachment.scan_status == "clean"
    if reprocessing and image_derivatives_are_current(attachment):
        return "clean"
    if attachment.scan_status in {"infected", "quarantined", "rejected"}:
        if before_terminal_commit is not None:
            await prepare_terminal_commit(attachment)
            await session.commit()
        return attachment.scan_status
    storage = S3Storage(settings)
    try:
        staging_key = attachment.object_key
        data = await storage.get(
            settings.media_attachments_bucket,
            staging_key,
            max_bytes=settings.media_max_attachment_bytes,
        )
        if len(data) != attachment.size:
            raise MediaValidationError("stored object size changed after finalization")
        detected = sniff_content_type(data)
        # The audio container probe and poster extraction both use scratch.
        # Leave the finalized upload pending for the processing sweep.
        if detected in VIDEO_TYPES and scratch_paused(settings):
            return "deferred_scratch"
        detected = await detect_audio_container(data, attachment.content_type, detected)
        validate_detected_type(attachment.content_type, detected)
        digest = content_digest(data)
        if render_input is not None and (
            render_input.digest != digest or detected not in IMAGE_TYPES
        ):
            raise MediaValidationError("scanned image changed before rendering")
        if reprocessing and attachment.content_sha256 != digest:
            raise MediaValidationError("clean media content digest changed")
        attachment.detected_content_type = detected
        attachment.content_sha256 = digest
        if await reject_retained_terminal_digest(attachment, storage):
            return "rejected"
        scan = (
            "clean"
            if reprocessing or render_input is not None
            else await clamav_scan(data, settings)
        )
        if scan == "infected":
            attachment.scan_status = "infected"
            await update_report_evidence_status(session, attachment, "infected")
            if attachment.staging_object_key is None:
                attachment.staging_object_key = attachment.object_key
            await discard_attachment(session, settings, attachment)
            await prepare_terminal_commit(attachment)
            await session.commit()
            await delete_terminal_attachment_objects(storage, settings, attachment)
            return "infected"
        if detected in IMAGE_TYPES and render_input is None:
            if (
                settings.photodna_enabled
                and not reprocessing
                and not attachment.object_key.startswith(("scanning/", "reviewed/", "scanned/"))
            ):
                # Freeze the exact input before consulting PhotoDNA. A retry after
                # preservation/DB failure must not read a rewritten presigned PUT.
                immutable_key = f"scanning/{origin_domain}/{attachment_id}/{digest}"
                await storage.put(settings.media_attachments_bucket, immutable_key, data, detected)
                attachment.staging_object_key = (
                    attachment.staging_object_key or attachment.object_key
                )
                attachment.object_key = immutable_key
                await session.commit()
                await lock_media_tombstone_ref(session, attachment_id, origin_domain)
                await session.refresh(attachment, with_for_update=True)
                if attachment.deleted_at is not None:
                    return "missing"
                staging_key = immutable_key
            try:
                finding = await scan_image(
                    data,
                    settings,
                    redis=redis,
                    user_key=f"{attachment.uploader_domain}:{attachment.uploader_id}",
                    allow_slow_animation=allow_slow_animation,
                )
            except PhotoDNAAnimationDeferred:
                return "deferred_animation"
            except PhotoDNARateLimited as exc:
                log.info(
                    "media_photodna_rate_limited",
                    attachment_id=str(attachment.id),
                    uploader_id=str(attachment.uploader_id),
                    retry_after_seconds=exc.retry_after_seconds,
                )
                return "rate_limited"
            except PhotoDNAInputRejected as exc:
                # The configured PhotoDNA decoder cannot safely inspect this
                # image. This is a terminal, fail-closed policy decision, not a
                # malware verdict, a positive PhotoDNA match, or an outage to
                # retry. The durable marker also prevents legacy reprocessing
                # from selecting the same deterministic failure forever.
                log.info(
                    "media_photodna_input_rejected",
                    attachment_id=str(attachment.id),
                    reason=str(exc),
                )
                attachment.scan_status = "rejected"
                await update_report_evidence_status(session, attachment, "rejected")
                if attachment.staging_object_key is None:
                    attachment.staging_object_key = attachment.object_key
                await discard_attachment(session, settings, attachment)
                await prepare_terminal_commit(attachment)
                await session.commit()
                await delete_terminal_attachment_objects(storage, settings, attachment)
                return "rejected"
            if finding is not None:
                from app.db.models import Message, User
                from app.safety.enforcement import dismissed_digest, protect_message
                from app.safety.service import capture_finding

                if not await dismissed_digest(
                    session,
                    f"{attachment.id}@{attachment.origin_domain}",
                    attachment.content_sha256,
                ):
                    report = await session.get(AbuseReport, attachment.report_id or attachment.id)
                    if report is None:
                        report = attachment_photodna_report(attachment, finding)
                        session.add(report)
                    bound_message = (
                        await session.get(
                            Message, (attachment.message_id, attachment.message_domain)
                        )
                        if attachment.message_id
                        else None
                    )
                    subject = await session.get(
                        User, (attachment.uploader_id, attachment.uploader_domain)
                    )
                    try:
                        case = await capture_finding(
                            session,
                            settings,
                            report,
                            attachment,
                            data,
                            finding,
                            subject=subject if attachment.report_id is None else None,
                            message=bound_message,
                            snowflake=snowflake,
                        )
                    except Exception as exc:
                        await session.rollback()
                        # Never let the generic scan retry handler commit a
                        # partial case that has not preserved the matched bytes.
                        raise TerminalCommitPreparationError from exc
                    # Keep the existing public 'pending' enum. Review is reversible;
                    # permanent tombstones and digest revocation start on confirmation.
                    attachment.scan_status = "pending"
                    attachment.staging_object_key = (
                        attachment.staging_object_key or attachment.object_key
                    )
                    if bound_message is not None:
                        await protect_message(
                            session, settings, case, bound_message, state="pending_review"
                        )
                    await session.commit()
                    await delete_terminal_attachment_objects(storage, settings, attachment)
                    return "pending_review"
        # A bind-capable clean publication must be ordered against terminal
        # proof cleanup before any derivative/final-object work. When no proof
        # exists, retain the transaction-scoped digest fence through the clean
        # commit so cleanup cannot remove the last proof between check/commit.
        if await reject_retained_terminal_digest(attachment, storage):
            return "rejected"
        if detected in IMAGE_TYPES and defer_render is not None and render_input is None:
            # This server-only pointer records a successful scan. The regular
            # processing sweep recovers a crash between commit and publication.
            key = attachment.object_key
            if not reprocessing:
                key = f"scanned/{origin_domain}/{attachment_id}/{digest}"
                if key != staging_key:
                    await storage.put(settings.media_attachments_bucket, key, data, detected)
                attachment.staging_object_key = attachment.staging_object_key or staging_key
                attachment.object_key = key
                attachment.scan_status = "pending"
            stage = RenderInput(key, digest, needs_background_removal(attachment))
            if not stage.matches(attachment):
                raise RuntimeError("unsafe image input for detached rendering")
            await session.commit()
            await defer_render(stage)
            if (
                not reprocessing
                and key != staging_key
                and staging_key.startswith(("scanning/", "reviewed/"))
            ):
                try:
                    await delete_private_object(
                        storage, settings.media_attachments_bucket, staging_key
                    )
                except StorageError:
                    log.exception("media_scan_cleanup_failed", attachment_id=str(attachment_id))
            return "deferred_image"
        derivatives: list[Derivative] = []
        if detected in IMAGE_TYPES:
            # Check after terminal digest and safety decisions so an exhausted
            # render worker can still enforce revocation on a scanned object.
            if scratch_paused(settings):
                return "deferred_scratch"
            sizes = image_derivative_sizes(attachment.purpose)
            transform = (
                attachment.media_transform if attachment.purpose in {"emoji", "sticker"} else None
            )
            (
                derivatives,
                attachment.blurhash,
                attachment.perceptual_hash,
                width,
                height,
            ) = await anyio.to_thread.run_sync(
                lambda: image_derivatives(data, sizes=sizes, transform=transform),
                limiter=_IMAGE_RENDER_LIMITER,
            )
            attachment.width = width
            attachment.height = height
        elif detected in VIDEO_TYPES:
            derivatives = [await video_poster(data, detected)]
        rendered_variants: dict[str, object] = {}
        for derivative in derivatives:
            if blobs.eligible(attachment, settings):
                key = await blobs.store_blob(
                    session,
                    settings,
                    storage,
                    attachment,
                    derivative.name,
                    derivative.content,
                    derivative.content_type,
                    content_digest(derivative.content),
                    len(derivative.content),
                )
            else:
                key = derived_object_key(origin_domain, attachment_id, derivative.name)
                await storage.put(
                    settings.media_derived_bucket, key, derivative.content, derivative.content_type
                )
            rendered_variants[derivative.name] = {
                "object_key": key,
                "content_type": derivative.content_type,
                "size": len(derivative.content),
                "width": derivative.width,
                "height": derivative.height,
                "animated": derivative.animated,
                "duration_ms": derivative.duration_ms,
                "processing_version": IMAGE_PIPELINE_VERSION,
            }
        if reprocessing:
            attachment.variants = rendered_variants
            attachment.scan_status = "clean"
            await session.commit()
            return "clean"
        # A presigned staging PUT cannot be revoked portably across Garage, S3,
        # and other compatible providers. Copy the exact in-memory bytes that
        # passed validation to a key the client never received, then atomically
        # point the database at that immutable object.
        if blobs.eligible(attachment, settings):
            final_key = await blobs.store_blob(
                session,
                settings,
                storage,
                attachment,
                "original",
                data,
                detected,
                digest,
                len(data),
            )
        else:
            final_key = clean_object_key(origin_domain, attachment_id, digest)
            await storage.put(settings.media_attachments_bucket, final_key, data, detected)
        attachment.variants = rendered_variants
        attachment.object_key = final_key
        attachment.scan_status = "clean"
        if detected in VIDEO_TYPES:
            await queue_video(session, settings, attachment)
        await update_report_evidence_status(session, attachment, "clean")
        if attachment.report_id is not None:
            from app.safety.models import ChildSafetyCase, ChildSafetyReport
            from app.safety.service import preserve_evidence

            link = await session.get(ChildSafetyReport, attachment.report_id)
            disclosure_case = await session.get(ChildSafetyCase, link.case_id) if link else None
            if disclosure_case is not None:
                await preserve_evidence(
                    session,
                    settings,
                    disclosure_case,
                    f"{attachment.id}@{attachment.origin_domain}",
                    data,
                    filename=attachment.filename,
                    content_type=detected,
                    provenance="reporter_disclosed",
                )
                # Disclosed copies are private case evidence, never ordinary media.
                await discard_attachment(session, settings, attachment)
                attachment.staging_object_key = (
                    attachment.staging_object_key or attachment.object_key
                )
        await session.commit()
        if attachment.deleted_at is not None:
            await delete_terminal_attachment_objects(storage, settings, attachment)
        try:
            await delete_private_object(storage, settings.media_attachments_bucket, staging_key)
        except StorageError:
            # The staging credential expires independently. A leaked staging
            # object is never served and the retention sweep can remove it.
            log.exception(
                "media_staging_delete_failed",
                attachment_id=str(attachment_id),
                staging_key=staging_key,
            )
        return "clean"
    except MediaValidationError:
        # Size, type, decoder, and digest validation failures are not malware
        # detections. Fail closed with the same neutral terminal policy used
        # for unscannable PhotoDNA input; reserve ``infected`` exclusively for
        # an affirmative ClamAV result.
        attachment.scan_status = "rejected"
        await update_report_evidence_status(session, attachment, "rejected")
        if attachment.staging_object_key is None:
            attachment.staging_object_key = attachment.object_key
        await discard_attachment(session, settings, attachment)
        await prepare_terminal_commit(attachment)
        await session.commit()
        await delete_terminal_attachment_objects(storage, settings, attachment)
        return "rejected"
    except (StorageError, RuntimeError):
        if reprocessing:
            await session.rollback()
            log.exception("media_reprocessing_failed", attachment_id=str(attachment_id))
            raise
        attachment.scan_status = "failed"
        await update_report_evidence_status(session, attachment, "failed")
        await session.commit()
        log.exception("media_processing_failed", attachment_id=str(attachment_id))
        raise


async def sweep_orphan_uploads(
    session: AsyncSession, settings: Settings, *, limit: int = 100
) -> int:
    rows = await expired_pending_attachments(session, limit=limit)
    if not rows:
        return 0
    storage = S3Storage(settings)
    for attachment in rows:
        if attachment.staging_object_key is None:
            attachment.staging_object_key = original_object_key(
                attachment.origin_domain,
                attachment.id,
            )
        try:
            await delete_private_object(
                storage, settings.media_attachments_bucket, attachment.object_key
            )
        except StorageError:
            log.exception("media_orphan_delete_failed", attachment_id=str(attachment.id))
            # Commit expired/deleted state and quota release even when storage
            # is unavailable. The deterministic marker moves physical retry to
            # the fair staging sweep instead of pinning the pending prefix.
        await discard_attachment(session, settings, attachment)
    await session.commit()
    return len(rows)


async def sweep_staging_objects(
    session: AsyncSession, settings: Settings, *, limit: int = 100
) -> int:
    """Delete client-writable objects after expiry plus completion grace."""

    from app.safety.enforcement import pending_attachment_review

    rows = list(
        await session.scalars(
            select(Attachment)
            .where(
                Attachment.staging_object_key.is_not(None),
                or_(
                    Attachment.upload_expires_at.is_(None),
                    Attachment.upload_expires_at
                    < func.now() - timedelta(seconds=STAGING_UPLOAD_COMPLETION_GRACE_SECONDS),
                ),
                Attachment.scan_status.in_(("clean", "encrypted"))
                | Attachment.deleted_at.is_not(None)
                | pending_attachment_review(),
            )
            .order_by(Attachment.updated_at, Attachment.id)
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
    )
    if not rows:
        return 0
    storage = S3Storage(settings)
    swept_at = datetime.now(UTC)
    removed = 0
    for attachment in rows:
        # Recheck the strict boundary after the row lock; a test fake or a
        # concurrently repaired timestamp must not clear the marker at grace
        # equality.
        if not staging_upload_grace_elapsed(attachment.upload_expires_at, now=swept_at):
            continue
        review_pending = await session.scalar(
            select(pending_attachment_review())
            .select_from(Attachment)
            .where(
                Attachment.id == attachment.id, Attachment.origin_domain == attachment.origin_domain
            )
        )
        if (
            review_pending
            or attachment.deleted_at is not None
            or attachment.scan_status
            in {
                "infected",
                "quarantined",
                "rejected",
            }
        ):
            if not await delete_terminal_attachment_objects(storage, settings, attachment):
                attachment.updated_at = swept_at
                continue
            attachment.variants = {}
            if attachment.finalized_at is None and attachment.deleted_at is not None:
                await session.delete(attachment)
            else:
                attachment.staging_object_key = None
            removed += 1
            continue
        staging_key = attachment.staging_object_key
        if staging_key is None:
            continue
        try:
            await delete_private_object(storage, settings.media_attachments_bucket, staging_key)
        except StorageError:
            attachment.updated_at = swept_at
            log.exception(
                "media_staging_gc_failed",
                attachment_id=str(attachment.id),
                staging_key=staging_key,
            )
            continue
        if attachment.finalized_at is None and attachment.deleted_at is not None:
            # Expired tickets have no durable message/source lifecycle. Once
            # their sole staging object is gone, remove the quota-released row
            # instead of retaining an unreachable database tombstone forever.
            await session.delete(attachment)
        else:
            attachment.staging_object_key = None
        removed += 1
    await session.commit()
    return removed


async def enforce_remote_cache_limit(
    session: AsyncSession, settings: Settings, *, required_bytes: int = 0
) -> int:
    storage = S3Storage(settings)
    await drain_remote_media_orphans(session, settings, storage=storage)
    await session.scalar(
        select(
            func.pg_advisory_xact_lock(func.hashtextextended("kaede-remote-media-cache-budget", 0))
        )
    )
    now = datetime.now(UTC)
    rows = list(
        await session.scalars(
            select(RemoteMediaCache)
            .where(
                or_(
                    RemoteMediaCache.expires_at <= now,
                    exists().where(
                        RemoteMediaTombstone.origin_domain == RemoteMediaCache.origin_domain,
                        RemoteMediaTombstone.attachment_id == RemoteMediaCache.attachment_id,
                    ),
                )
            )
            .order_by(RemoteMediaCache.last_accessed_at)
            .limit(500)
            .with_for_update(skip_locked=True)
        )
    )
    total = int(
        await session.scalar(select(func.coalesce(func.sum(RemoteMediaCache.size), 0))) or 0
    )
    orphan_total = int(
        await session.scalar(
            select(func.coalesce(func.sum(RemoteMediaOrphan.size), 0)).where(
                ~exists(
                    select(RemoteMediaCache.object_key).where(
                        RemoteMediaCache.object_key == RemoteMediaOrphan.object_key
                    )
                )
            )
        )
        or 0
    )
    total_after_expiry = total + orphan_total - sum(item.size for item in rows)
    # A rejected download may need more than the routine 10% headroom.
    # Only make extra room if it can fit alongside outstanding reservations.
    budget = settings.media_remote_cache_bytes
    if not 0 < required_bytes <= budget - orphan_total:
        required_bytes = 0
    admission_limit = budget - required_bytes
    pressure = await cache_pressure(settings, eviction=True)
    low_water_bytes = 0 if pressure else min(budget * 9 // 10, admission_limit)
    if total_after_expiry > low_water_bytes:
        overflow = list(
            await session.scalars(
                select(RemoteMediaCache)
                .where(
                    RemoteMediaCache.expires_at > now,
                    ~exists().where(
                        RemoteMediaTombstone.origin_domain == RemoteMediaCache.origin_domain,
                        RemoteMediaTombstone.attachment_id == RemoteMediaCache.attachment_id,
                    ),
                )
                .order_by(RemoteMediaCache.last_accessed_at)
                .limit(500)
                .with_for_update(skip_locked=True)
            )
        )
        for item in overflow:
            if total_after_expiry <= low_water_bytes:
                break
            # A successful fill queues a routine sweep too. Keep a lone large
            # object usable until another download or storage pressure needs space.
            if not pressure and total_after_expiry == item.size <= admission_limit:
                break
            rows.append(item)
            total_after_expiry -= item.size
    unique = {(item.origin_domain, item.attachment_id, item.variant): item for item in rows}
    for item in unique.values():
        await session.execute(
            pg_insert(RemoteMediaOrphan)
            .values(object_key=item.object_key, size=item.size)
            .on_conflict_do_nothing(index_elements=["object_key"])
        )
        await session.delete(item)
    await session.commit()
    await drain_remote_media_orphans(session, settings, storage=storage)
    return len(unique)


async def drain_remote_media_orphans(
    session: AsyncSession,
    settings: Settings,
    *,
    storage: S3Storage | None = None,
    limit: int = 500,
) -> int:
    """Retry physical deletions recorded before cache references are removed."""

    if not 1 <= limit <= 5_000:
        raise ValueError("remote media orphan batch must be between 1 and 5000")
    object_storage = storage or S3Storage(settings)
    now = datetime.now(UTC)
    rows = list(
        await session.scalars(
            select(RemoteMediaOrphan)
            .where(RemoteMediaOrphan.next_retry_at <= now)
            .order_by(RemoteMediaOrphan.next_retry_at, RemoteMediaOrphan.created_at)
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
    )
    removed = 0
    for item in rows:
        referenced = bool(
            await session.scalar(
                select(exists().where(RemoteMediaCache.object_key == item.object_key))
            )
        )
        if referenced:
            await session.delete(item)
            continue
        try:
            await object_storage.delete(settings.media_remote_cache_bucket, item.object_key)
        except StorageError:
            item.attempts += 1
            item.last_error = "object deletion failed; Kaede will retry"
            item.next_retry_at = now + timedelta(
                seconds=min(3600, 5 * (2 ** min(item.attempts, 9)))
            )
            log.exception("remote_media_orphan_delete_failed", object_key=item.object_key)
            continue
        await session.delete(item)
        removed += 1
    await session.commit()
    return removed


async def purge_remote_attachment_cache(
    session: AsyncSession,
    settings: Settings,
    origin_domain: str,
    attachment_id: int,
) -> int:
    """Delete every cached variant after an authenticated origin tombstone."""

    rows = list(
        await session.scalars(
            select(RemoteMediaCache)
            .where(
                RemoteMediaCache.origin_domain == origin_domain,
                RemoteMediaCache.attachment_id == attachment_id,
            )
            .with_for_update(skip_locked=True)
        )
    )
    storage = S3Storage(settings)
    for item in rows:
        await session.execute(
            pg_insert(RemoteMediaOrphan)
            .values(object_key=item.object_key, size=item.size)
            .on_conflict_do_nothing(index_elements=["object_key"])
        )
        await session.delete(item)
    await session.commit()
    await drain_remote_media_orphans(session, settings, storage=storage)
    return len(rows)


async def purge_local_attachment(
    session: AsyncSession,
    settings: Settings,
    attachment_id: int,
    origin_domain: str,
) -> str:
    attachment = await session.scalar(
        select(Attachment)
        .where(
            Attachment.id == attachment_id,
            Attachment.origin_domain == origin_domain,
        )
        .with_for_update()
    )
    if attachment is None:
        return "missing"
    already_deleted = attachment.deleted_at is not None
    storage = S3Storage(settings)
    now = datetime.now(UTC)
    source_ref = (
        (attachment.source_attachment_id, attachment.source_attachment_domain)
        if attachment.source_attachment_id is not None
        and attachment.source_attachment_domain is not None
        else (attachment.id, attachment.origin_domain)
    )
    retained_by_announcement = bool(
        await session.scalar(
            select(
                exists().where(
                    Attachment.deleted_at.is_(None),
                    or_(
                        and_(
                            Attachment.id == source_ref[0],
                            Attachment.origin_domain == source_ref[1],
                        ),
                        and_(
                            Attachment.source_attachment_id == source_ref[0],
                            Attachment.source_attachment_domain == source_ref[1],
                        ),
                    ),
                    ~and_(
                        Attachment.id == attachment.id,
                        Attachment.origin_domain == attachment.origin_domain,
                    ),
                )
            )
        )
    )
    if attachment.staging_object_key is None and attachment.upload_expires_at is not None:
        # Recover the deterministic key even for rows processed by an older
        # release that cleared it after one deletion.
        attachment.staging_object_key = original_object_key(origin_domain, attachment_id)
    objects: set[tuple[str, str]] = {(settings.media_attachments_bucket, attachment.object_key)}
    if attachment.staging_object_key is not None:
        objects.add((settings.media_attachments_bucket, attachment.staging_object_key))
    for raw in attachment.variants.values():
        if isinstance(raw, dict) and isinstance(raw.get("object_key"), str):
            objects.add((settings.media_derived_bucket, raw["object_key"]))
    if not retained_by_announcement:
        for bucket, key in sorted(objects):
            await delete_private_object(storage, bucket, key)
    if not already_deleted:
        await discard_attachment(session, settings, attachment)
    # Clear only strictly after the fixed post-expiry completion grace. At the
    # equality boundary an official client's maximum-duration request can
    # still be completing, so the scheduled staging sweep must retry later.
    if staging_upload_grace_elapsed(attachment.upload_expires_at, now=now):
        attachment.staging_object_key = None
    await session.commit()
    return "deleted"


async def retention_sweep(session: AsyncSession, settings: Settings) -> int:
    if settings.media_retention_days is None:
        return 0
    from app.tracker.media import task_references_attachment

    cutoff = datetime.now(UTC) - timedelta(days=settings.media_retention_days)
    from app.safety.enforcement import pending_attachment_review

    rows = list(
        await session.scalars(
            select(Attachment)
            .where(
                Attachment.finalized_at < cutoff,
                Attachment.message_id.is_(None),
                Attachment.report_id.is_(None),
                or_(
                    Attachment.purpose == "attachment",
                    (Attachment.purpose == "tracker_attachment")
                    & ~task_references_attachment(Attachment),
                ),
                Attachment.deleted_at.is_(None),
                ~pending_attachment_review(),
            )
            .limit(100)
            .with_for_update(skip_locked=True)
        )
    )
    storage = S3Storage(settings)
    removed = 0
    for attachment in rows:
        try:
            await delete_private_object(
                storage, settings.media_attachments_bucket, attachment.object_key
            )
            for raw in attachment.variants.values():
                if isinstance(raw, dict) and isinstance(raw.get("object_key"), str):
                    await delete_private_object(
                        storage, settings.media_derived_bucket, raw["object_key"]
                    )
        except StorageError:
            continue
        await discard_attachment(session, settings, attachment)
        removed += 1
    await session.commit()
    return removed


async def process_attachment_with_sessionmaker(
    sessionmaker: async_sessionmaker[AsyncSession],
    settings: Settings,
    attachment_id: int,
    origin_domain: str,
) -> str:
    async with sessionmaker() as session:
        return await process_attachment_record(session, settings, attachment_id, origin_domain)
