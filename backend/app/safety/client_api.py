from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import Field
from redis.asyncio import Redis
from sqlalchemy import Text, and_, any_, cast, exists, literal, or_, select, tuple_, union_all
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only

from app.api.dependencies import AuthenticatedUser, get_redis, get_session, require_user
from app.chat.cache_access import history_floors
from app.chat.channel_access import load_channel_access
from app.chat.permissions import calculate_permissions
from app.core.model_validation import UnambiguousInputModel
from app.core.permissions import Permission
from app.core.rate_limits import CLIENT_RATE_LIMITS, enforce_client_rate_limit
from app.core.settings import Settings, get_settings
from app.core.types import EntityRef
from app.db.models import Attachment, MediaTombstoneSource, Message, RemoteMediaTombstone
from app.media.digest_revocation import DIGEST_REVOCATION_STATUSES
from app.safety.models import ChildSafetyCase, ChildSafetyEvidence, SafetyClientEvent

router = APIRouter(prefix="/api/v1/safety", tags=["child safety"])


class CachedContent(UnambiguousInputModel):
    message_refs: list[EntityRef] = Field(default_factory=list, max_length=200)
    attachment_refs: list[EntityRef] = Field(default_factory=list, max_length=200)


async def readable_message(
    session: AsyncSession,
    settings: Settings,
    auth: AuthenticatedUser,
    message: Message,
    *,
    include_deleted: bool = False,
) -> bool:
    try:
        access = await load_channel_access(
            session,
            settings,
            auth.user,
            EntityRef(f"{message.channel_id}@{message.channel_domain}"),
        )
        if access.guild is not None:
            permissions, _ = await calculate_permissions(
                session, access.guild, auth.user, channel=access.channel
            )
            required = Permission.VIEW_CHANNEL | Permission.READ_MESSAGE_HISTORY
            if permissions & required != required:
                return False
        return message.id >= access.channel.created_floor_id and (
            include_deleted or message.deleted_at is None
        )
    except HTTPException:
        return False


async def readable_public_asset(
    session: AsyncSession, settings: Settings, attachment: Attachment
) -> bool:
    if (
        attachment.origin_domain != settings.domain
        or attachment.purpose == "attachment"
        or not attachment.asset_binding
        or attachment.scan_status != "clean"
        or attachment.deleted_at is not None
        or not attachment.content_sha256
    ):
        return False
    if (
        await session.get(MediaTombstoneSource, (attachment.id, attachment.origin_domain))
        is not None
    ):
        return False
    return (
        await session.scalar(
            select(Attachment.id)
            .where(
                Attachment.origin_domain == settings.domain,
                Attachment.content_sha256 == attachment.content_sha256,
                Attachment.scan_status.in_(DIGEST_REVOCATION_STATUSES),
            )
            .limit(1)
        )
        is None
    )


async def global_content_state(session: AsyncSession, kind: str, reference: str) -> str | None:
    verdict = await session.scalar(
        select(ChildSafetyCase.status)
        .outerjoin(ChildSafetyEvidence, ChildSafetyEvidence.case_id == ChildSafetyCase.id)
        .where(
            ChildSafetyCase.message_ref == reference
            if kind == "message"
            else or_(
                ChildSafetyCase.attachment_ref == reference,
                ChildSafetyEvidence.attachment_ref == reference,
            ),
            or_(
                ChildSafetyCase.status == "confirmed",
                and_(ChildSafetyCase.status == "pending", ChildSafetyCase.source == "photodna"),
            ),
        )
        .order_by((ChildSafetyCase.status == "confirmed").desc(), ChildSafetyCase.id.desc())
        .limit(1)
    )
    return (
        "removed" if verdict == "confirmed" else "pending_review" if verdict == "pending" else None
    )


@router.post("/content-status")
async def content_status(
    payload: CachedContent,
    auth: Annotated[AuthenticatedUser, Depends(require_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> dict[str, Any]:
    """Return metadata-only cache revocations even after membership ends.

    Unknown references and current access loss require purging old caches, but
    are reversible after a fresh authenticated fetch. Remote authority history
    intentionally need not have a local Message or Attachment replica.
    """
    items = []
    for kind, refs in (("message", payload.message_refs), ("attachment", payload.attachment_refs)):
        for ref in dict.fromkeys(refs):
            resolved = ref.resolve(settings.domain)
            canonical = f"{resolved[0]}@{resolved[1]}"
            state = None
            reason = "This content is no longer available."
            row: Message | Attachment | None
            message: Message | None
            attachment: Attachment | None = None
            if kind == "message":
                message = await session.get(Message, resolved)
                row = message
            else:
                attachment = await session.get(Attachment, resolved)
                row = attachment
                message = (
                    await session.get(Message, (attachment.message_id, attachment.message_domain))
                    if attachment is not None and attachment.message_id is not None
                    else None
                )
            # Positive safety verdicts outlive replicas and memberships. An old
            # member must still revoke a cached copy after losing room access.
            state = await global_content_state(session, kind, canonical)
            if message is not None and message.safety_state:
                if state != "removed":
                    state = message.safety_state
                if state == message.safety_state and await readable_message(
                    session, settings, auth, message
                ):
                    reason = message.safety_reason or reason
            if state is None:
                if row is None or row.deleted_at is not None:
                    state = "unavailable"
                elif message is not None:
                    if not await readable_message(session, settings, auth, message):
                        state = "unavailable"
                elif attachment is not None:
                    owned = (attachment.uploader_id, attachment.uploader_domain) == (
                        auth.user.id,
                        auth.user.origin_domain,
                    )
                    public = await readable_public_asset(session, settings, attachment)
                    if (not owned and not public) or attachment.scan_status not in {
                        "clean",
                        "encrypted",
                    }:
                        state = "unavailable"
            # A report hides content only for its reporter, across their devices.
            recorded = await session.scalar(
                select(SafetyClientEvent.state)
                .where(
                    SafetyClientEvent.user_id == auth.user.id,
                    SafetyClientEvent.user_domain == auth.user.origin_domain,
                    SafetyClientEvent.state.in_(["hidden", "removed"]),
                    (
                        SafetyClientEvent.message_refs
                        if kind == "message"
                        else SafetyClientEvent.attachment_refs
                    ).contains([canonical]),
                )
                .order_by(SafetyClientEvent.state.desc())
                .limit(1)
            )
            if recorded == "removed":
                state = "removed"
            elif recorded == "hidden" and state != "removed":
                state, reason = "hidden", "You reported this content for a child-safety review."
            # A complete reconciliation must clear stale temporary holds after a
            # device missed the live release. Clients keep removed/hidden marks.
            if state is None:
                state, reason = "released", "This content is available."
            metadata: dict[str, Any] = {}
            if kind == "message" and message is not None:
                if state == "released":
                    edited = getattr(message, "edited_at", None)
                    metadata["edited_at"] = edited.isoformat() if edited else None
                elif (
                    state == "unavailable"
                    and message.deleted_at is not None
                    and await readable_message(
                        session, settings, auth, message, include_deleted=True
                    )
                ):
                    # A confirmed tombstone can purge sealed history. Missing
                    # replicas and lost permissions are reversible.
                    metadata["deleted"] = True
            if state:
                items.append(
                    {
                        **metadata,
                        "message_refs": [canonical] if kind == "message" else [],
                        "attachment_refs": [canonical] if kind == "attachment" else [],
                        "state": state,
                        "reason": reason,
                    }
                )
    return {"items": items}


class CacheSync(UnambiguousInputModel):
    after: str | None = Field(default=None, pattern=r"^[0-9]{1,19}$")
    message_refs: list[EntityRef] = Field(default_factory=list, max_length=1024)
    attachment_refs: list[EntityRef] = Field(default_factory=list, max_length=1024)


async def batch_status(
    payload: CacheSync,
    auth: AuthenticatedUser,
    session: AsyncSession,
    settings: Settings,
) -> list[dict[str, Any]]:
    """Read only metadata. Query count is independent of channels and reference count."""
    mids = dict.fromkeys(ref.resolve(settings.domain) for ref in payload.message_refs)
    aids = dict.fromkeys(ref.resolve(settings.domain) for ref in payload.attachment_refs)
    a, m = Attachment, Message
    assets = {}
    parents = set(mids)
    if aids:
        for asset in await session.scalars(
            select(a)
            .options(
                load_only(
                    a.id,
                    a.origin_domain,
                    a.message_id,
                    a.message_domain,
                    a.scan_status,
                    a.deleted_at,
                    a.purpose,
                    a.asset_binding,
                    a.content_sha256,
                    a.uploader_id,
                    a.uploader_domain,
                    a.interaction_id,
                    a.interaction_response_id,
                )
            )
            .where(
                tuple_(a.id, a.origin_domain).in_(aids.keys()),
                ~exists().where(
                    MediaTombstoneSource.attachment_id == a.id,
                    MediaTombstoneSource.attachment_domain == a.origin_domain,
                ),
                ~exists().where(
                    RemoteMediaTombstone.attachment_id == a.id,
                    RemoteMediaTombstone.origin_domain == a.origin_domain,
                ),
            )
        ):
            assets[asset.id, asset.origin_domain] = asset
            if asset.message_id is not None and asset.message_domain is not None:
                parents.add((asset.message_id, asset.message_domain))
    messages = {}
    if parents:
        for msg in await session.scalars(
            select(m)
            .options(
                load_only(
                    m.id,
                    m.origin_domain,
                    m.channel_id,
                    m.channel_domain,
                    m.deleted_at,
                    m.edited_at,
                    m.safety_state,
                    m.safety_reason,
                )
            )
            .where(tuple_(m.id, m.origin_domain).in_(parents))
        ):
            messages[msg.id, msg.origin_domain] = msg
    floors = await history_floors(
        session,
        auth.user,
        {(row.channel_id, row.channel_domain) for row in messages.values()},
        settings.domain,
    )
    digests = {
        asset.content_sha256
        for asset in assets.values()
        if asset.message_id is None
        and asset.content_sha256
        and asset.origin_domain == settings.domain
    }
    revoked = (
        set(
            await session.scalars(
                select(a.content_sha256).where(
                    a.origin_domain == settings.domain,
                    a.content_sha256.in_(digests),
                    a.scan_status.in_(DIGEST_REVOCATION_STATUSES),
                )
            )
        )
        if digests
        else set()
    )
    refs = {f"{i}@{d}" for i, d in (*mids, *aids)}
    c, e = ChildSafetyCase, ChildSafetyEvidence
    verdicts: dict[tuple[str, str], str] = {}
    # Keep each lookup on its own indexed column. A disjunction spanning
    # cases and evidence forces PostgreSQL to scan the entire joined history.
    eligible = or_(c.status == "confirmed", and_(c.status == "pending", c.source == "photodna"))
    wanted = any_(cast(list(refs), ARRAY(Text)))
    matches = union_all(
        select(c.status, literal("message"), c.message_ref).where(
            eligible, c.message_ref == wanted
        ),
        select(c.status, literal("attachment"), c.attachment_ref).where(
            eligible, c.attachment_ref == wanted
        ),
        select(c.status, literal("attachment"), e.attachment_ref)
        .join(e, e.case_id == c.id)
        .where(eligible, e.attachment_ref == wanted),
    )
    for status, kind, ref in await session.execute(matches):
        if ref and verdicts.get((kind, ref)) != "removed":
            verdicts[kind, ref] = "removed" if status == "confirmed" else "pending_review"
    event = SafetyClientEvent
    personal: dict[tuple[str, str], str] = {}
    for status, msgs, files in await session.execute(
        select(event.state, event.message_refs, event.attachment_refs).where(
            event.user_id == auth.user.id,
            event.user_domain == auth.user.origin_domain,
            event.state.in_(("hidden", "removed")),
            or_(
                event.message_refs.has_any(cast(list(refs), ARRAY(Text))),
                event.attachment_refs.has_any(cast(list(refs), ARRAY(Text))),
            ),
        )
    ):
        for kind, values in (("message", msgs), ("attachment", files)):
            for ref in values:
                if ref in refs and personal.get((kind, ref)) != "removed":
                    personal[kind, ref] = status
    items = []
    for kind, keys in (("message", mids), ("attachment", aids)):
        for key in keys:
            canonical = f"{key[0]}@{key[1]}"
            file = assets.get(key) if kind == "attachment" else None
            message = (
                messages.get(key)
                if kind == "message"
                else messages.get((file.message_id, file.message_domain))
                if file and file.message_id is not None and file.message_domain
                else None
            )
            readable = message is not None and message.id >= floors.get(
                (message.channel_id, message.channel_domain), 2**64
            )
            state = verdicts.get((kind, canonical))
            reason = "This content is no longer available."
            if message and message.safety_state and state != "removed":
                state = message.safety_state
                if readable and message.deleted_at is None:
                    reason = message.safety_reason or reason
            recorded = personal.get((kind, canonical))
            if recorded == "removed":
                state = "removed"
            elif recorded == "hidden" and state != "removed":
                state, reason = "hidden", "You reported this content for a child-safety review."
            metadata: dict[str, Any] = {}
            if not state:
                allowed = bool(readable and message and message.deleted_at is None)
                if kind == "attachment":
                    if (
                        file is None
                        or file.deleted_at is not None
                        or file.scan_status not in {"clean", "encrypted"}
                        or file.interaction_id is not None
                        or file.interaction_response_id is not None
                    ):
                        allowed = False
                    elif file.message_id is None:
                        allowed = (file.uploader_id, file.uploader_domain) == (
                            auth.user.id,
                            auth.user.origin_domain,
                        ) or bool(
                            file.origin_domain == settings.domain
                            and file.asset_binding
                            and file.purpose != "attachment"
                            and file.scan_status == "clean"
                            and file.content_sha256
                            and file.content_sha256 not in revoked
                        )
                    elif allowed:
                        metadata["parent"] = f"{file.message_id}@{file.message_domain}"
                elif message and readable:
                    if message.deleted_at is not None:
                        metadata["deleted"] = True
                    else:
                        metadata["edited_at"] = (
                            message.edited_at.isoformat() if message.edited_at else None
                        )
                state = "released" if allowed else "unavailable"
                if allowed:
                    reason = "This content is available."
            items.append(
                dict(
                    metadata,
                    message_refs=[canonical] if kind == "message" else [],
                    attachment_refs=[canonical] if kind == "attachment" else [],
                    state=state,
                    reason=reason,
                )
            )
    return items


@router.post("/cache-sync")
async def cache_sync(
    payload: CacheSync,
    auth: Annotated[AuthenticatedUser, Depends(require_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
    settings: Annotated[Settings, Depends(get_settings)],
    redis: Annotated[Redis, Depends(get_redis)],
    response: Response,
) -> dict[str, Any]:
    from app.safety.api import client_state

    await enforce_client_rate_limit(
        redis,
        response,
        CLIENT_RATE_LIMITS["cache_sync"],
        user_id=auth.user.id,
        user_domain=auth.user.origin_domain,
    )
    response.headers["Cache-Control"] = "private, no-store"
    if payload.after and int(payload.after) > 2**63 - 1:
        raise HTTPException(422, "Invalid cursor")
    page = (
        await client_state(auth, session, response, int(payload.after), 200)
        if payload.after
        else {}
    )
    rows = (
        await batch_status(payload, auth, session, settings)
        if payload.message_refs or payload.attachment_refs
        else []
    )
    changes: dict[tuple[str, str, bool], dict[str, Any]] = {}
    edits = {}
    bindings = {}
    for row in rows:
        if row["state"] == "released":
            if row.get("edited_at"):
                edits[row["message_refs"][0]] = row["edited_at"]
            if row.get("parent"):
                bindings[row["attachment_refs"][0]] = row["parent"]
            continue
        key = (row["state"], row["reason"], row.get("deleted", False))
        group = changes.setdefault(key, {**row, "message_refs": [], "attachment_refs": []})
        for field in ("message_refs", "attachment_refs"):
            group[field].extend(row[field])
    return {
        **page,
        "checked": len(rows),
        "changes": list(changes.values()),
        "edits": edits,
        "bindings": bindings,
    }
