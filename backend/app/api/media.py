from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import tempfile
from collections.abc import AsyncIterator, Awaitable, Mapping
from contextlib import asynccontextmanager, suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path as FilePath
from typing import Annotated, cast

import anyio
import structlog
from anyio import CapacityLimiter, WouldBlock
from fastapi import APIRouter, Body, Depends, Header, HTTPException, Path, Query, Response, status
from fastapi.responses import RedirectResponse
from pydantic import Field
from redis.asyncio import Redis
from sqlalchemy import and_, delete, exists, func, select, text, tuple_
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.api.dependencies import (
    AuthenticatedUser,
    get_redis,
    get_session,
    get_snowflake,
    require_user,
)
from app.api.dependencies import (
    proxy_authenticated_guild_management as _proxy_guild_management,
)
from app.api.guilds import local_guild
from app.chat.audit import add_audit_entry, normalize_audit_reason
from app.chat.channel_access import ChannelAccess, load_channel_access
from app.chat.custom_emojis import (
    add_emoji_role_rules,
    emoji_role_entitled_clause,
    validate_emoji_roles,
)
from app.chat.events import guild_topic, publish_dispatch, user_topic
from app.chat.expression_events import (
    publish_guild_emojis_update,
    publish_guild_stickers_update,
)
from app.chat.guild_revision import queue_guild_mutation, wake_queued_guild_federation
from app.chat.hierarchy import guild_role, require_can_manage_role, role_rank
from app.chat.payloads import (
    emoji_payload,
    guild_payload,
    role_payload,
    sticker_payload,
    user_payload,
)
from app.chat.permissions import require_can_manage_expression, require_permissions
from app.core.capacity import cache_pressure, scratch_paused
from app.core.metrics import increment_metric
from app.core.permission_contract import required_permissions
from app.core.rate_limits import CLIENT_RATE_LIMITS, enforce_client_rate_limit
from app.core.settings import Settings, get_settings
from app.core.snowflake import SnowflakeGenerator
from app.core.task_wake import enqueue_best_effort
from app.core.types import EntityRef, EntityReference, Snowflake
from app.db.bot_models import (
    AbuseReport,
    ApplicationEmoji,
    BotInstallation,
    BotInteraction,
    BotInteractionResponse,
)
from app.db.models import (
    Attachment,
    Channel,
    DMConversation,
    DMParticipant,
    Emoji,
    Guild,
    GuildMember,
    MediaTombstoneSource,
    Message,
    RemoteMediaCache,
    RemoteMediaOrphan,
    RemoteMediaTombstone,
    Role,
    Sticker,
    TerminalRoomDeletion,
    User,
)
from app.federation.cache_policy import effective_limits
from app.federation.client import signed_request, signed_stream_request
from app.federation.dm_history import history_media_capability_status, history_media_path
from app.federation.network import (
    FederationNetworkError,
    normalize_domain,
)
from app.federation.relationships import queue_profile_updates
from app.federation.video import SIZE_HEADER, accept_playback, video_attachment
from app.media.digest_revocation import (
    DIGEST_REVOCATION_STATUSES,
    lock_asset_digest,
    valid_content_digest,
)
from app.media.photodna import (
    PhotoDNAInputRejected,
    PhotoDNARateLimited,
    photodna_report_values,
    scan_image,
)
from app.media.processing import (
    IMAGE_TYPES,
    VIDEO_TYPES,
    MediaValidationError,
    clamav_scan_file,
    normalize_declared_type,
    profile_emoji_thumbnail,
    sniff_content_type,
    validate_detected_type,
)
from app.media.schemas import (
    AssetCommitRequest,
    AssetKind,
    AttachmentSpoilerUpdate,
    EmojiCommitRequest,
    EmojiTicketRequest,
    GuildAssetKind,
    StickerCommitRequest,
    StickerTicketRequest,
    UploadTicketRequest,
)
from app.media.service import (
    attachment_payload,
    attachment_variant_is_animated,
    bind_asset,
    create_upload_ticket,
    defer_attachment_processing,
    finalize_attachment,
    media_redirect_response,
    require_image_type,
    require_sticker_asset,
    require_sticker_type,
    ticket_payload,
)
from app.media.storage import S3Storage, StorageError
from app.media.video_queue import queue_video
from app.tasks import federation_deliver, media_cache_gc, media_local_purge

router = APIRouter(tags=["media"])
REMOTE_MEDIA_UPLOAD_RESERVATION_SECONDS = 5 * 60
REMOTE_MEDIA_FETCH_CONCURRENCY = 8
REMOTE_MEDIA_FETCH_DEADLINE_SECONDS = 60
PRIVATE_MEDIA_CAPABILITY_SECONDS = 60
PUBLIC_MEDIA_CAPABILITY_SECONDS = 5 * 60
PUBLIC_MEDIA_REDIRECT_CACHE_SECONDS = 60
remote_media_fetch_limiter = CapacityLimiter(REMOTE_MEDIA_FETCH_CONCURRENCY)
_profile_emoji_limiter = CapacityLimiter(2)


def _federated_authority_auth(auth: object, settings: Settings) -> bool:
    if not isinstance(auth, AuthenticatedUser):
        return False
    return (
        not auth.access_token
        and auth.grant is None
        and auth.user.origin_domain != settings.domain
        and not auth.user.is_local
    )


REMOTE_MEDIA_RESERVATION_TTL_MS = 300_000
REMOTE_MEDIA_RESERVE_LUA = """
local function cleanup(zset_key, hash_key, total_key, now)
  local total = tonumber(redis.call('GET', total_key) or '0')
  local expired = redis.call('ZRANGEBYSCORE', zset_key, '-inf', now)
  for _, token in ipairs(expired) do
    local weight = tonumber(redis.call('HGET', hash_key, token) or '0')
    total = math.max(0, total - weight)
    redis.call('HDEL', hash_key, token)
    redis.call('ZREM', zset_key, token)
  end
  if total == 0 then redis.call('DEL', total_key) else redis.call('SET', total_key, total) end
  return total
end
local now = tonumber(ARGV[3])
local global_total = cleanup(KEYS[1], KEYS[2], KEYS[3], now)
local origin_total = cleanup(KEYS[4], KEYS[5], KEYS[6], now)
local weight = tonumber(ARGV[2])
if global_total + weight > tonumber(ARGV[5]) or origin_total + weight > tonumber(ARGV[4]) then
  return {0, global_total, origin_total}
end
local expires = tonumber(ARGV[3]) + tonumber(ARGV[6])
redis.call('HSET', KEYS[2], ARGV[1], weight)
redis.call('ZADD', KEYS[1], expires, ARGV[1])
redis.call('SET', KEYS[3], global_total + weight, 'PX', tonumber(ARGV[6]) * 2)
redis.call('HSET', KEYS[5], ARGV[1], weight)
redis.call('ZADD', KEYS[4], expires, ARGV[1])
redis.call('SET', KEYS[6], origin_total + weight, 'PX', tonumber(ARGV[6]) * 2)
redis.call('PEXPIRE', KEYS[1], tonumber(ARGV[6]) * 2)
redis.call('PEXPIRE', KEYS[2], tonumber(ARGV[6]) * 2)
redis.call('PEXPIRE', KEYS[4], tonumber(ARGV[6]) * 2)
redis.call('PEXPIRE', KEYS[5], tonumber(ARGV[6]) * 2)
return {1, global_total + weight, origin_total + weight}
"""
REMOTE_MEDIA_RELEASE_LUA = """
local function release(zset_key, hash_key, total_key, token)
  local weight = tonumber(redis.call('HGET', hash_key, token) or '0')
  if weight == 0 then return end
  local total = math.max(0, tonumber(redis.call('GET', total_key) or '0') - weight)
  redis.call('HDEL', hash_key, token)
  redis.call('ZREM', zset_key, token)
  if total == 0 then
    redis.call('DEL', total_key)
  else
    redis.call('SET', total_key, total, 'PX', ARGV[2])
  end
end
release(KEYS[1], KEYS[2], KEYS[3], ARGV[1])
release(KEYS[4], KEYS[5], KEYS[6], ARGV[1])
return 1
"""
REMOTE_MEDIA_CACHE_LOCK_SECONDS = 300
REMOTE_MEDIA_CACHE_UNLOCK_LUA = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
  return redis.call('DEL', KEYS[1])
end
return 0
"""


@asynccontextmanager
async def remote_media_fetch_admission(
    redis: Redis,
    response: Response,
    *,
    user_id: int,
    user_domain: str,
    origin_domain: str,
    settings: Settings,
) -> AsyncIterator[None]:
    """Bound distinct remote cache misses without penalizing cache hits."""

    await enforce_client_rate_limit(
        redis,
        response,
        CLIENT_RATE_LIMITS["remote_media_fetch"],
        user_id=user_id,
        user_domain=user_domain,
    )
    try:
        remote_media_fetch_limiter.acquire_nowait()
    except WouldBlock:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={"code": "REMOTE_MEDIA_BUSY", "retry_after_ms": 1_000},
            headers={"Retry-After": "1"},
        ) from None
    token = secrets.token_urlsafe(18)
    global_prefix = "federation:remote-media:inflight"
    origin_prefix = f"{global_prefix}:{origin_domain}"
    keys = (
        f"{global_prefix}:leases",
        f"{global_prefix}:weights",
        f"{global_prefix}:bytes",
        f"{origin_prefix}:leases",
        f"{origin_prefix}:weights",
        f"{origin_prefix}:bytes",
    )
    reserved = False
    try:
        now_ms = int(datetime.now(UTC).timestamp() * 1000)
        result = await cast(
            Awaitable[object],
            redis.eval(
                REMOTE_MEDIA_RESERVE_LUA,
                len(keys),
                *keys,
                token,
                str(settings.media_max_attachment_bytes),
                str(now_ms),
                str(settings.federation_remote_media_inflight_bytes_per_origin),
                str(settings.federation_remote_media_inflight_bytes_total),
                str(REMOTE_MEDIA_RESERVATION_TTL_MS),
            ),
        )
        if not isinstance(result, (list, tuple)) or not result or int(result[0]) != 1:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail={"code": "REMOTE_MEDIA_BUSY", "retry_after_ms": 1_000},
                headers={"Retry-After": "1"},
            )
        reserved = True
        yield
    finally:
        if reserved:
            with suppress(Exception):
                await cast(
                    Awaitable[object],
                    redis.eval(
                        REMOTE_MEDIA_RELEASE_LUA,
                        len(keys),
                        *keys,
                        token,
                        str(REMOTE_MEDIA_RESERVATION_TTL_MS * 2),
                    ),
                )
        remote_media_fetch_limiter.release()


@asynccontextmanager
async def remote_media_cache_key_lock(
    redis: Redis,
    origin_domain: str,
    attachment_id: int,
    variant: str,
) -> AsyncIterator[None]:
    """Serialize one cache identity across workers with a crash-safe lease."""

    key = f"federation:remote-media:cache-lock:{origin_domain}:{attachment_id}:{variant}"
    token = secrets.token_urlsafe(18)
    accepted = await redis.set(
        key,
        token,
        ex=REMOTE_MEDIA_CACHE_LOCK_SECONDS,
        nx=True,
    )
    if not accepted:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={"code": "REMOTE_MEDIA_BUSY", "retry_after_ms": 1_000},
            headers={"Retry-After": "1"},
        )
    try:
        yield
    finally:
        with suppress(Exception):
            await cast(
                Awaitable[object],
                redis.eval(REMOTE_MEDIA_CACHE_UNLOCK_LUA, 1, key, token),
            )


def copy_rate_limit_headers(source: Response, destination: Response) -> None:
    for name, value in source.headers.items():
        if name.lower().startswith("x-ratelimit-"):
            destination.headers[name] = value


async def require_channel_attachment_access(
    session: AsyncSession,
    redis: Redis,
    settings: Settings,
    user: User,
    channel_ref: EntityRef,
    payload: UploadTicketRequest,
) -> ChannelAccess:
    """Authorize a channel upload at the channel's current authority."""

    access = await load_channel_access(session, settings, user, channel_ref)
    if getattr(access.channel, "federation_delivery", None) == "proxy":
        raise HTTPException(409, detail={"code": "GUILD_PROXY_TEXT_ONLY"})
    if access.guild is not None:
        await require_permissions(
            session,
            redis,
            access.guild,
            user,
            required_permissions("attachment.create"),
            channel=access.channel,
        )
    expected_mode = "e2ee" if access.channel.encryption_mode == "e2ee" else "plaintext"
    if expected_mode == "e2ee" and access.channel.encryption_state != "active":
        raise HTTPException(status_code=409, detail={"code": "E2EE_REKEY_REQUIRED"})
    if payload.encryption_mode != expected_mode:
        raise HTTPException(
            status_code=409,
            detail={
                "code": (
                    "E2EE_ATTACHMENT_REQUIRED" if expected_mode == "e2ee" else "E2EE_NOT_ENABLED"
                )
            },
        )
    return access


async def issue_channel_attachment_ticket(
    session: AsyncSession,
    settings: Settings,
    snowflake: SnowflakeGenerator,
    user: User,
    access: ChannelAccess,
    payload: UploadTicketRequest,
) -> dict[str, object]:
    """Create a ticket with immutable channel provenance for later binding."""

    attachment, upload_url = await create_upload_ticket(
        session,
        settings,
        snowflake,
        user,
        filename=payload.filename,
        content_type=payload.content_type,
        size=payload.size,
        encryption_mode=payload.encryption_mode,
        encryption_protocol=payload.encryption_protocol,
        duration_secs=payload.duration_secs,
        waveform=payload.waveform,
    )
    attachment.upload_channel_id = access.channel.id
    attachment.upload_channel_domain = access.channel.origin_domain
    await session.commit()
    return ticket_payload(attachment, upload_url)


@router.post(
    "/api/v1/channels/{channel_id}/attachments",
    status_code=status.HTTP_201_CREATED,
)
async def create_channel_attachment_ticket(
    channel_id: EntityRef,
    payload: UploadTicketRequest,
    response: Response,
    auth: AuthenticatedUser = Depends(require_user),
    session: AsyncSession = Depends(get_session),
    redis: Redis = Depends(get_redis),
    snowflake: SnowflakeGenerator = Depends(get_snowflake),
    settings: Settings = Depends(get_settings),
) -> dict[str, object]:
    await enforce_client_rate_limit(
        redis,
        response,
        CLIENT_RATE_LIMITS["upload_ticket"],
        user_id=auth.user.id,
        user_domain=auth.user.origin_domain,
    )
    access = await require_channel_attachment_access(
        session,
        redis,
        settings,
        auth.user,
        channel_id,
        payload,
    )
    # Message attachments are owned and finalized at the sender's home before
    # their immutable metadata is replicated to a remote guild or DM
    # authority.  Minting this ticket at the channel authority would return an
    # ID that the home cannot finalize and would bypass its storage ledger.
    # Keep the remote channel reference on the local row as a capability fence.
    return await issue_channel_attachment_ticket(
        session,
        settings,
        snowflake,
        auth.user,
        access,
        payload,
    )


async def issue_image_asset_ticket(
    session: AsyncSession,
    redis: Redis,
    snowflake: SnowflakeGenerator,
    settings: Settings,
    user: User,
    payload: UploadTicketRequest,
    response: Response,
    *,
    purpose: str,
    bot_installation: BotInstallation | None = None,
    federated_guild_upload: bool = False,
    max_bytes: int | None = None,
    too_large_code: str = "ATTACHMENT_TOO_LARGE",
) -> dict[str, object]:
    require_image_type(payload.content_type)
    if payload.encryption_mode != "plaintext":
        raise HTTPException(status_code=409, detail={"code": "E2EE_NOT_ENABLED"})
    if max_bytes is not None and payload.size > max_bytes:
        raise HTTPException(
            status_code=413,
            detail={"code": too_large_code, "max_bytes": max_bytes},
        )
    await enforce_client_rate_limit(
        redis,
        response,
        CLIENT_RATE_LIMITS["upload_ticket"],
        user_id=user.id,
        user_domain=user.origin_domain,
    )
    attachment, upload_url = await create_upload_ticket(
        session,
        settings,
        snowflake,
        user,
        filename=payload.filename,
        content_type=payload.content_type,
        size=payload.size,
        purpose=purpose,
        bot_installation=bot_installation,
        federated_guild_upload=federated_guild_upload,
    )
    await session.commit()
    return ticket_payload(attachment, upload_url)


@router.post("/api/v1/users/@me/assets/{kind}", status_code=status.HTTP_201_CREATED)
async def create_user_asset_ticket(
    kind: AssetKind,
    payload: UploadTicketRequest,
    response: Response,
    auth: AuthenticatedUser = Depends(require_user),
    session: AsyncSession = Depends(get_session),
    redis: Redis = Depends(get_redis),
    snowflake: SnowflakeGenerator = Depends(get_snowflake),
    settings: Settings = Depends(get_settings),
) -> dict[str, object]:
    return await issue_image_asset_ticket(
        session,
        redis,
        snowflake,
        settings,
        auth.user,
        payload,
        response,
        purpose=kind,
    )


async def _lock_user_for_asset_update(session: AsyncSession, user: User) -> User:
    # FOR NO KEY UPDATE serializes profile edits while allowing the media
    # worker to recheck the uploader FK on the attachment we're waiting for.
    locked = await session.scalar(
        select(User)
        .where(User.id == user.id, User.origin_domain == user.origin_domain)
        .with_for_update(key_share=True)
        .execution_options(populate_existing=True)
    )
    if locked is None:
        raise HTTPException(status_code=401, detail={"code": "AUTHENTICATION_REQUIRED"})
    return locked


@router.put("/api/v1/users/@me/assets/{kind}")
async def commit_user_asset(
    kind: AssetKind,
    payload: AssetCommitRequest,
    response: Response,
    auth: AuthenticatedUser = Depends(require_user),
    session: AsyncSession = Depends(get_session),
    redis: Redis = Depends(get_redis),
    settings: Settings = Depends(get_settings),
) -> dict[str, object]:
    user = await _lock_user_for_asset_update(session, auth.user)
    attachment = await finalize_attachment(
        session, settings, user, int(payload.attachment_id), required_purpose=kind
    )
    if await defer_attachment_processing(session, attachment, response, enqueue_best_effort):
        return attachment_payload(attachment)
    if attachment.content_sha256 is None:
        raise RuntimeError("clean media is missing its content digest")
    require_image_type(attachment.detected_content_type)
    previous = await bind_asset(
        session,
        attachment,
        f"user:{settings.domain}:{user.id}:{kind}",
    )
    field = "avatar_hash" if kind == "avatar" else "banner_hash"
    setattr(user, field, attachment.content_sha256)
    user.profile_version += 1
    destinations = await queue_profile_updates(session, settings, user)
    await session.commit()
    rendered = attachment_payload(attachment)
    await publish_dispatch(
        redis,
        user_topic(settings.domain, user.id),
        "USER_UPDATE",
        user_payload(user),
    )
    for destination in destinations:
        await enqueue_best_effort(federation_deliver, destination)
    if previous is not None:
        await enqueue_best_effort(media_local_purge, previous.id, previous.origin_domain)
    return rendered


@router.delete("/api/v1/users/@me/assets/{kind}")
async def delete_user_asset(
    kind: AssetKind,
    auth: AuthenticatedUser = Depends(require_user),
    session: AsyncSession = Depends(get_session),
    redis: Redis = Depends(get_redis),
    settings: Settings = Depends(get_settings),
) -> dict[str, object]:
    user = await _lock_user_for_asset_update(session, auth.user)
    binding = f"user:{settings.domain}:{user.id}:{kind}"
    attachment = await session.scalar(
        select(Attachment).where(Attachment.asset_binding == binding).with_for_update()
    )
    field = "avatar_hash" if kind == "avatar" else "banner_hash"
    if getattr(user, field) is None and attachment is None:
        return user_payload(user)
    setattr(user, field, None)
    if attachment is not None:
        attachment.asset_binding = None
    user.profile_version += 1
    destinations = await queue_profile_updates(session, settings, user)
    await session.commit()
    rendered = user_payload(user)
    await publish_dispatch(
        redis,
        user_topic(settings.domain, user.id),
        "USER_UPDATE",
        rendered,
    )
    for destination in destinations:
        await enqueue_best_effort(federation_deliver, destination)
    if attachment is not None:
        await enqueue_best_effort(media_local_purge, attachment.id, attachment.origin_domain)
    return rendered


@router.post("/api/v1/guilds/{guild_id}/assets/{kind}", status_code=201)
async def create_guild_asset_ticket(
    guild_id: EntityRef,
    kind: GuildAssetKind,
    payload: UploadTicketRequest,
    response: Response,
    auth: AuthenticatedUser = Depends(require_user),
    session: AsyncSession = Depends(get_session),
    redis: Redis = Depends(get_redis),
    snowflake: SnowflakeGenerator = Depends(get_snowflake),
    settings: Settings = Depends(get_settings),
) -> dict[str, object]:
    proxied, result = await _proxy_guild_management(
        session,
        settings,
        guild_id,
        auth,
        "guild_asset.ticket",
        {
            "kind": kind,
            "data": payload.model_dump(mode="json", exclude_unset=True),
        },
    )
    if proxied:
        return cast(dict[str, object], result.body if result is not None else None)
    guild = await local_guild(session, settings, guild_id)
    await require_permissions(
        session, redis, guild, auth.user, required_permissions("guild.asset.manage")
    )
    purpose = "guild_icon" if kind == "icon" else "guild_banner"
    return await issue_image_asset_ticket(
        session,
        redis,
        snowflake,
        settings,
        auth.user,
        payload,
        response,
        purpose=purpose,
        federated_guild_upload=_federated_authority_auth(auth, settings),
    )


@router.put("/api/v1/guilds/{guild_id}/assets/{kind}")
async def commit_guild_asset(
    guild_id: EntityRef,
    kind: GuildAssetKind,
    payload: AssetCommitRequest,
    response: Response,
    auth: AuthenticatedUser = Depends(require_user),
    session: AsyncSession = Depends(get_session),
    redis: Redis = Depends(get_redis),
    settings: Settings = Depends(get_settings),
) -> dict[str, object]:
    proxied, result = await _proxy_guild_management(
        session,
        settings,
        guild_id,
        auth,
        "guild_asset.commit",
        {
            "kind": kind,
            "data": payload.model_dump(mode="json", exclude_unset=True),
        },
    )
    if proxied:
        if result is None:
            raise RuntimeError("missing federated guild asset response")
        response.status_code = result.status_code
        return cast(dict[str, object], result.body)
    guild = await local_guild(session, settings, guild_id, for_update=True)
    await require_permissions(
        session, redis, guild, auth.user, required_permissions("guild.asset.manage")
    )
    purpose = "guild_icon" if kind == "icon" else "guild_banner"
    attachment = await finalize_attachment(
        session,
        settings,
        auth.user,
        int(payload.attachment_id),
        required_purpose=purpose,
        federated_guild_upload=_federated_authority_auth(auth, settings),
    )
    if await defer_attachment_processing(session, attachment, response, enqueue_best_effort):
        return attachment_payload(attachment)
    if attachment.content_sha256 is None:
        raise RuntimeError("clean media is missing its content digest")
    require_image_type(attachment.detected_content_type)
    previous = await bind_asset(
        session,
        attachment,
        f"guild:{guild.origin_domain}:{guild.id}:{kind}",
    )
    field = "icon_hash" if kind == "icon" else "banner_hash"
    setattr(guild, field, attachment.content_sha256)
    # PostgreSQL's on-update expression expires ``updated_at`` during the
    # flush.  Refresh before the synchronous payload serializer reads that
    # resource version; otherwise AsyncSession attempts an implicit lazy load
    # and raises MissingGreenlet after an otherwise successful upload/scan.
    await session.flush()
    await session.refresh(guild)
    rendered_guild = guild_payload(guild)
    await queue_guild_mutation(
        session,
        settings,
        guild,
        auth.user,
        "guild.update",
        {"guild": rendered_guild},
    )
    await session.commit()
    await session.refresh(guild)
    await wake_queued_guild_federation(guild)
    await publish_dispatch(
        redis,
        guild_topic(guild.origin_domain, guild.id),
        "GUILD_UPDATE",
        guild_payload(guild),
    )
    if previous is not None:
        await enqueue_best_effort(media_local_purge, previous.id, previous.origin_domain)
    return attachment_payload(attachment)


@router.delete("/api/v1/guilds/{guild_id}/assets/{kind}")
async def delete_guild_asset(
    guild_id: EntityRef,
    kind: GuildAssetKind,
    auth: AuthenticatedUser = Depends(require_user),
    session: AsyncSession = Depends(get_session),
    redis: Redis = Depends(get_redis),
    settings: Settings = Depends(get_settings),
) -> dict[str, object]:
    proxied, result = await _proxy_guild_management(
        session,
        settings,
        guild_id,
        auth,
        "guild_asset.delete",
        {"kind": kind},
    )
    if proxied:
        return cast(dict[str, object], result.body if result is not None else None)
    guild = await local_guild(session, settings, guild_id, for_update=True)
    await require_permissions(
        session, redis, guild, auth.user, required_permissions("guild.asset.manage")
    )
    binding = f"guild:{guild.origin_domain}:{guild.id}:{kind}"
    attachment = await session.scalar(
        select(Attachment).where(Attachment.asset_binding == binding).with_for_update()
    )
    field = "icon_hash" if kind == "icon" else "banner_hash"
    if getattr(guild, field) is None and attachment is None:
        return guild_payload(guild)
    setattr(guild, field, None)
    if attachment is not None:
        attachment.asset_binding = None
    await session.flush()
    await session.refresh(guild)
    rendered = guild_payload(guild)
    await queue_guild_mutation(
        session,
        settings,
        guild,
        auth.user,
        "guild.update",
        {"guild": rendered},
    )
    await session.commit()
    await wake_queued_guild_federation(guild)
    await publish_dispatch(
        redis,
        guild_topic(guild.origin_domain, guild.id),
        "GUILD_UPDATE",
        rendered,
    )
    if attachment is not None:
        await enqueue_best_effort(media_local_purge, attachment.id, attachment.origin_domain)
    return rendered


async def local_manageable_role(
    session: AsyncSession,
    settings: Settings,
    guild: Guild,
    actor: User,
    role_id: EntityRef,
) -> Role:
    role_number, role_domain = role_id.resolve(settings.domain)
    if role_domain != guild.origin_domain:
        raise HTTPException(status_code=404, detail={"code": "ROLE_NOT_FOUND"})
    role = await guild_role(session, guild, role_number)
    if role.id == guild.id:
        raise HTTPException(status_code=400, detail={"code": "EVERYONE_ROLE_IMMUTABLE"})
    await require_can_manage_role(session, guild, actor, role)
    return role


@router.post("/api/v1/guilds/{guild_id}/roles/{role_id}/icon", status_code=201)
async def create_role_icon_ticket(
    guild_id: EntityRef,
    role_id: EntityRef,
    payload: UploadTicketRequest,
    response: Response,
    auth: AuthenticatedUser = Depends(require_user),
    session: AsyncSession = Depends(get_session),
    redis: Redis = Depends(get_redis),
    snowflake: SnowflakeGenerator = Depends(get_snowflake),
    settings: Settings = Depends(get_settings),
) -> dict[str, object]:
    proxied, result = await _proxy_guild_management(
        session,
        settings,
        guild_id,
        auth,
        "role_icon.ticket",
        {
            "resource_ref": str(role_id),
            "data": payload.model_dump(mode="json", exclude_unset=True),
        },
    )
    if proxied:
        return cast(dict[str, object], result.body if result is not None else None)
    guild = await local_guild(session, settings, guild_id)
    await require_permissions(session, redis, guild, auth.user, required_permissions("role.update"))
    await local_manageable_role(session, settings, guild, auth.user, role_id)
    return await issue_image_asset_ticket(
        session,
        redis,
        snowflake,
        settings,
        auth.user,
        payload,
        response,
        purpose="role_icon",
        federated_guild_upload=_federated_authority_auth(auth, settings),
        max_bytes=settings.media_max_emoji_bytes,
        too_large_code="ROLE_ICON_TOO_LARGE",
    )


@router.put("/api/v1/guilds/{guild_id}/roles/{role_id}/icon")
async def commit_role_icon(
    guild_id: EntityRef,
    role_id: EntityRef,
    payload: AssetCommitRequest,
    response: Response,
    auth: AuthenticatedUser = Depends(require_user),
    session: AsyncSession = Depends(get_session),
    redis: Redis = Depends(get_redis),
    settings: Settings = Depends(get_settings),
) -> dict[str, object]:
    proxied, result = await _proxy_guild_management(
        session,
        settings,
        guild_id,
        auth,
        "role_icon.commit",
        {
            "resource_ref": str(role_id),
            "data": payload.model_dump(mode="json", exclude_unset=True),
        },
    )
    if proxied:
        if result is None:
            raise RuntimeError("missing federated role icon response")
        response.status_code = result.status_code
        return cast(dict[str, object], result.body)
    guild = await local_guild(session, settings, guild_id, for_update=True)
    await require_permissions(session, redis, guild, auth.user, required_permissions("role.update"))
    role = await local_manageable_role(session, settings, guild, auth.user, role_id)
    attachment = await finalize_attachment(
        session,
        settings,
        auth.user,
        int(payload.attachment_id),
        required_purpose="role_icon",
        federated_guild_upload=_federated_authority_auth(auth, settings),
    )
    if await defer_attachment_processing(session, attachment, response, enqueue_best_effort):
        return attachment_payload(attachment)
    if attachment.content_sha256 is None:
        raise RuntimeError("clean media is missing its content digest")
    require_image_type(attachment.detected_content_type)
    previous = await bind_asset(
        session,
        attachment,
        f"role:{role.origin_domain}:{role.id}:icon",
    )
    role.icon_hash = attachment.content_sha256
    await session.flush()
    await session.refresh(role)
    rendered = role_payload(role)
    await queue_guild_mutation(
        session,
        settings,
        guild,
        auth.user,
        "guild.role.update",
        {"role": rendered},
        snapshot_required=True,
        pause_e2ee=False,
    )
    await session.commit()
    await wake_queued_guild_federation(guild)
    await publish_dispatch(
        redis,
        guild_topic(guild.origin_domain, guild.id),
        "GUILD_ROLE_UPDATE",
        rendered,
    )
    if previous is not None:
        await enqueue_best_effort(media_local_purge, previous.id, previous.origin_domain)
    return rendered


@router.delete("/api/v1/guilds/{guild_id}/roles/{role_id}/icon")
async def delete_role_icon(
    guild_id: EntityRef,
    role_id: EntityRef,
    auth: AuthenticatedUser = Depends(require_user),
    session: AsyncSession = Depends(get_session),
    redis: Redis = Depends(get_redis),
    settings: Settings = Depends(get_settings),
) -> dict[str, object]:
    proxied, result = await _proxy_guild_management(
        session,
        settings,
        guild_id,
        auth,
        "role_icon.delete",
        {"resource_ref": str(role_id)},
    )
    if proxied:
        return cast(dict[str, object], result.body if result is not None else None)
    guild = await local_guild(session, settings, guild_id, for_update=True)
    await require_permissions(session, redis, guild, auth.user, required_permissions("role.update"))
    role = await local_manageable_role(session, settings, guild, auth.user, role_id)
    attachment = await session.scalar(
        select(Attachment)
        .where(Attachment.asset_binding == f"role:{role.origin_domain}:{role.id}:icon")
        .with_for_update()
    )
    if role.icon_hash is None and attachment is None:
        return role_payload(role)
    role.icon_hash = None
    if attachment is not None:
        attachment.asset_binding = None
    await session.flush()
    await session.refresh(role)
    rendered = role_payload(role)
    await queue_guild_mutation(
        session,
        settings,
        guild,
        auth.user,
        "guild.role.update",
        {"role": rendered},
        snapshot_required=True,
        pause_e2ee=False,
    )
    await session.commit()
    await wake_queued_guild_federation(guild)
    await publish_dispatch(
        redis,
        guild_topic(guild.origin_domain, guild.id),
        "GUILD_ROLE_UPDATE",
        rendered,
    )
    if attachment is not None:
        await enqueue_best_effort(media_local_purge, attachment.id, attachment.origin_domain)
    return rendered


@router.post("/api/v1/guilds/{guild_id}/emojis/tickets", status_code=201)
async def create_emoji_ticket(
    guild_id: EntityRef,
    payload: EmojiTicketRequest,
    response: Response,
    auth: AuthenticatedUser = Depends(require_user),
    session: AsyncSession = Depends(get_session),
    redis: Redis = Depends(get_redis),
    snowflake: SnowflakeGenerator = Depends(get_snowflake),
    settings: Settings = Depends(get_settings),
) -> dict[str, object]:
    proxied, result = await _proxy_guild_management(
        session,
        settings,
        guild_id,
        auth,
        "emoji.ticket",
        {"data": payload.model_dump(mode="json", exclude_unset=True)},
    )
    if proxied:
        return cast(dict[str, object], result.body if result is not None else None)
    require_image_type(payload.content_type)
    if payload.size > settings.media_max_emoji_bytes:
        raise HTTPException(
            status_code=413,
            detail={
                "code": "EMOJI_TOO_LARGE",
                "max_bytes": settings.media_max_emoji_bytes,
            },
        )
    await enforce_client_rate_limit(
        redis,
        response,
        CLIENT_RATE_LIMITS["upload_ticket"],
        user_id=auth.user.id,
        user_domain=auth.user.origin_domain,
    )
    guild = await local_guild(session, settings, guild_id)
    await require_permissions(
        session, redis, guild, auth.user, required_permissions("guild.expression.create")
    )
    attachment, upload_url = await create_upload_ticket(
        session,
        settings,
        snowflake,
        auth.user,
        filename=payload.filename,
        content_type=payload.content_type,
        size=payload.size,
        purpose="emoji",
        media_transform={"crop": payload.crop.model_dump()} if payload.crop else None,
        federated_guild_upload=_federated_authority_auth(auth, settings),
    )
    await session.commit()
    return ticket_payload(attachment, upload_url)


@router.post("/api/v1/guilds/{guild_id}/emojis", status_code=201)
async def create_emoji(
    guild_id: EntityRef,
    payload: EmojiCommitRequest,
    response: Response,
    auth: AuthenticatedUser = Depends(require_user),
    session: AsyncSession = Depends(get_session),
    redis: Redis = Depends(get_redis),
    snowflake: SnowflakeGenerator = Depends(get_snowflake),
    settings: Settings = Depends(get_settings),
    reason: str | None = Header(default=None, alias="X-Audit-Log-Reason"),
) -> dict[str, object]:
    proxied, result = await _proxy_guild_management(
        session,
        settings,
        guild_id,
        auth,
        "emoji.create",
        {
            "data": payload.model_dump(mode="json", exclude_unset=True),
            "reason": normalize_audit_reason(reason),
        },
    )
    if proxied:
        if result is not None:
            response.status_code = result.status_code
            return cast(dict[str, object], result.body)
        raise RuntimeError("missing federated emoji response")
    reason = normalize_audit_reason(reason)
    guild = await local_guild(session, settings, guild_id, for_update=True)
    await require_permissions(
        session, redis, guild, auth.user, required_permissions("guild.expression.create")
    )
    attachment = await finalize_attachment(
        session,
        settings,
        auth.user,
        int(payload.attachment_id),
        required_purpose="emoji",
        federated_guild_upload=_federated_authority_auth(auth, settings),
    )
    if await defer_attachment_processing(session, attachment, response, enqueue_best_effort):
        return attachment_payload(attachment)
    require_image_type(attachment.detected_content_type)
    # The bounded query avoids a table-wide count on a hostile repeated request.
    existing = list(
        await session.scalars(
            select(Emoji)
            .where(Emoji.guild_id == guild.id, Emoji.guild_domain == guild.origin_domain)
            .limit(settings.media_emoji_limit)
        )
    )
    if len(existing) >= settings.media_emoji_limit:
        raise HTTPException(status_code=409, detail={"code": "EMOJI_LIMIT_REACHED"})
    if any(item.name.casefold() == payload.name.casefold() for item in existing):
        raise HTTPException(status_code=409, detail={"code": "EMOJI_NAME_TAKEN"})
    restriction_roles, denied_roles = await validate_emoji_roles(
        session, settings.domain, guild, payload.role_ids, payload.denied_role_ids
    )
    if restriction_roles or denied_roles:
        highest = max(restriction_roles + denied_roles, key=role_rank)
        await require_can_manage_role(session, guild, auth.user, highest)
    variant = attachment.variants.get("thumbnail_128")
    object_key = variant.get("object_key") if isinstance(variant, dict) else None
    if not isinstance(object_key, str):
        raise RuntimeError("clean emoji media is missing its object key")
    emoji = Emoji(
        id=await snowflake.mint(),
        origin_domain=settings.domain,
        guild_id=guild.id,
        guild_domain=guild.origin_domain,
        name=payload.name,
        object_key=object_key,
        media_hash=attachment.content_sha256,
        animated=attachment_variant_is_animated(attachment, "thumbnail_128"),
        creator_id=auth.user.id,
        creator_domain=auth.user.origin_domain,
    )
    await bind_asset(
        session,
        attachment,
        f"emoji:{guild.origin_domain}:{emoji.id}",
    )
    session.add(emoji)
    await session.flush()
    add_emoji_role_rules(
        session,
        emoji,
        {
            **{(role.id, role.origin_domain): True for role in restriction_roles},
            **{(role.id, role.origin_domain): False for role in denied_roles},
        },
    )
    allowed_refs = [f"{role.id}@{role.origin_domain}" for role in restriction_roles]
    denied_refs = [f"{role.id}@{role.origin_domain}" for role in denied_roles]
    rendered = emoji_payload(emoji, allowed_refs, denied_refs)
    await queue_guild_mutation(
        session,
        settings,
        guild,
        auth.user,
        "guild.emoji.create",
        {"emoji": rendered},
    )
    audit_changes: list[dict[str, object]] = [
        {"key": "name", "new_value": emoji.name},
        {"key": "roles", "new_value": allowed_refs},
    ]
    if denied_refs:
        audit_changes.append({"key": "denied_roles", "new_value": denied_refs})
    await add_audit_entry(
        session,
        snowflake,
        guild,
        auth.user,
        60,
        target_type="emoji",
        target_ref={
            "id": str(emoji.id),
            "origin_domain": emoji.origin_domain,
            "name": emoji.name,
        },
        reason=reason,
        changes=audit_changes,
    )
    await session.commit()
    await wake_queued_guild_federation(guild)
    await publish_dispatch(
        redis,
        guild_topic(guild.origin_domain, guild.id),
        "GUILD_EMOJI_CREATE",
        rendered,
    )
    await publish_guild_emojis_update(session, redis, guild)
    return rendered


@router.delete("/api/v1/guilds/{guild_id}/emojis/{emoji_id}", status_code=204)
async def delete_emoji(
    guild_id: EntityRef,
    emoji_id: Snowflake,
    auth: AuthenticatedUser = Depends(require_user),
    session: AsyncSession = Depends(get_session),
    redis: Redis = Depends(get_redis),
    snowflake: SnowflakeGenerator = Depends(get_snowflake),
    settings: Settings = Depends(get_settings),
    reason: str | None = Header(default=None, alias="X-Audit-Log-Reason"),
) -> Response:
    proxied, _ = await _proxy_guild_management(
        session,
        settings,
        guild_id,
        auth,
        "emoji.delete",
        {"resource_id": int(emoji_id), "reason": normalize_audit_reason(reason)},
    )
    if proxied:
        return Response(status_code=204)
    reason = normalize_audit_reason(reason)
    guild = await local_guild(session, settings, guild_id, for_update=True)
    emoji = await session.get(Emoji, (int(emoji_id), settings.domain))
    if emoji is None or (emoji.guild_id, emoji.guild_domain) != (
        guild.id,
        guild.origin_domain,
    ):
        raise HTTPException(status_code=404, detail={"code": "EMOJI_NOT_FOUND"})
    await require_can_manage_expression(
        session,
        redis,
        guild,
        auth.user,
        creator_id=emoji.creator_id,
        creator_domain=emoji.creator_domain,
    )
    attachment = await session.scalar(
        select(Attachment)
        .where(Attachment.asset_binding == f"emoji:{emoji.origin_domain}:{emoji.id}")
        .with_for_update()
    )
    rendered = emoji_payload(emoji)
    await queue_guild_mutation(
        session,
        settings,
        guild,
        auth.user,
        "guild.emoji.delete",
        {"emoji": rendered},
    )
    await add_audit_entry(
        session,
        snowflake,
        guild,
        auth.user,
        62,
        target_type="emoji",
        target_ref={
            "id": str(emoji.id),
            "origin_domain": emoji.origin_domain,
            "name": emoji.name,
        },
        reason=reason,
        changes=[{"key": "name", "old_value": emoji.name}],
    )
    await session.delete(emoji)
    if attachment is not None:
        attachment.asset_binding = None
    await session.commit()
    await wake_queued_guild_federation(guild)
    await publish_dispatch(
        redis,
        guild_topic(guild.origin_domain, guild.id),
        "GUILD_EMOJI_DELETE",
        rendered,
    )
    await publish_guild_emojis_update(session, redis, guild)
    if attachment is not None:
        await enqueue_best_effort(media_local_purge, attachment.id, attachment.origin_domain)
    return Response(status_code=204)


@router.get("/api/v1/users/@me/emojis")
async def available_emojis(
    auth: AuthenticatedUser = Depends(require_user),
    session: AsyncSession = Depends(get_session),
) -> list[dict[str, object]]:
    rows = (
        await session.execute(
            select(Emoji, Guild.name, Guild.icon_hash)
            .join(
                Guild,
                (Guild.id == Emoji.guild_id) & (Guild.origin_domain == Emoji.guild_domain),
            )
            .join(
                GuildMember,
                (GuildMember.guild_id == Emoji.guild_id)
                & (GuildMember.guild_domain == Emoji.guild_domain),
            )
            .where(
                GuildMember.user_id == auth.user.id,
                GuildMember.user_domain == auth.user.origin_domain,
                Guild.unavailable.is_(False),
                Emoji.media_hash.is_not(None),
                Emoji.available.is_(True),
                emoji_role_entitled_clause(
                    Emoji.id,
                    Emoji.origin_domain,
                    Emoji.guild_id,
                    Emoji.guild_domain,
                    user_id=auth.user.id,
                    user_domain=auth.user.origin_domain,
                ),
            )
            .order_by(Guild.name, Emoji.name, Emoji.id)
            .limit(5000)
        )
    ).tuples()
    return [
        {**emoji_payload(emoji), "guild_name": guild_name, "guild_icon_hash": icon_hash}
        for emoji, guild_name, icon_hash in rows
    ]


@router.post("/api/v1/guilds/{guild_id}/stickers/tickets", status_code=201)
async def create_sticker_ticket(
    guild_id: EntityRef,
    payload: StickerTicketRequest,
    response: Response,
    auth: AuthenticatedUser = Depends(require_user),
    session: AsyncSession = Depends(get_session),
    redis: Redis = Depends(get_redis),
    snowflake: SnowflakeGenerator = Depends(get_snowflake),
    settings: Settings = Depends(get_settings),
) -> dict[str, object]:
    proxied, result = await _proxy_guild_management(
        session,
        settings,
        guild_id,
        auth,
        "sticker.ticket",
        {"data": payload.model_dump(mode="json", exclude_unset=True)},
    )
    if proxied:
        return cast(dict[str, object], result.body if result is not None else None)
    require_sticker_type(payload.content_type)
    if payload.size > settings.media_max_sticker_bytes:
        raise HTTPException(
            status_code=413,
            detail={"code": "STICKER_TOO_LARGE", "max_bytes": settings.media_max_sticker_bytes},
        )
    if payload.remove_background and not settings.media_sticker_background_removal_enabled:
        raise HTTPException(
            status_code=409, detail={"code": "STICKER_BACKGROUND_REMOVAL_UNAVAILABLE"}
        )
    await enforce_client_rate_limit(
        redis,
        response,
        CLIENT_RATE_LIMITS["upload_ticket"],
        user_id=auth.user.id,
        user_domain=auth.user.origin_domain,
    )
    guild = await local_guild(session, settings, guild_id)
    await require_permissions(
        session, redis, guild, auth.user, required_permissions("guild.expression.create")
    )
    transform: dict[str, object] = {
        "sticker": True,
        "remove_background": payload.remove_background,
    }
    if payload.crop is not None:
        transform["crop"] = payload.crop.model_dump()
    attachment, upload_url = await create_upload_ticket(
        session,
        settings,
        snowflake,
        auth.user,
        filename=payload.filename,
        content_type=payload.content_type,
        size=payload.size,
        purpose="sticker",
        media_transform=transform,
        federated_guild_upload=_federated_authority_auth(auth, settings),
    )
    await session.commit()
    return ticket_payload(attachment, upload_url)


@router.post("/api/v1/guilds/{guild_id}/stickers", status_code=201)
async def create_sticker(
    guild_id: EntityRef,
    payload: StickerCommitRequest,
    response: Response,
    auth: AuthenticatedUser = Depends(require_user),
    session: AsyncSession = Depends(get_session),
    redis: Redis = Depends(get_redis),
    snowflake: SnowflakeGenerator = Depends(get_snowflake),
    settings: Settings = Depends(get_settings),
    reason: str | None = Header(default=None, alias="X-Audit-Log-Reason"),
) -> dict[str, object]:
    proxied, result = await _proxy_guild_management(
        session,
        settings,
        guild_id,
        auth,
        "sticker.create",
        {
            "data": payload.model_dump(mode="json", exclude_unset=True),
            "reason": normalize_audit_reason(reason),
        },
    )
    if proxied:
        if result is not None:
            response.status_code = result.status_code
            return cast(dict[str, object], result.body)
        raise RuntimeError("missing federated sticker response")
    reason = normalize_audit_reason(reason)
    guild = await local_guild(session, settings, guild_id, for_update=True)
    await require_permissions(
        session, redis, guild, auth.user, required_permissions("guild.expression.create")
    )
    attachment = await finalize_attachment(
        session,
        settings,
        auth.user,
        int(payload.attachment_id),
        required_purpose="sticker",
        federated_guild_upload=_federated_authority_auth(auth, settings),
    )
    if await defer_attachment_processing(session, attachment, response, enqueue_best_effort):
        return attachment_payload(attachment)
    require_sticker_asset(attachment)
    existing = list(
        await session.scalars(
            select(Sticker)
            .where(Sticker.guild_id == guild.id, Sticker.guild_domain == guild.origin_domain)
            .limit(settings.media_sticker_limit)
        )
    )
    if len(existing) >= settings.media_sticker_limit:
        raise HTTPException(status_code=409, detail={"code": "STICKER_LIMIT_REACHED"})
    if any(item.name.casefold() == payload.name.casefold() for item in existing):
        raise HTTPException(status_code=409, detail={"code": "STICKER_NAME_TAKEN"})
    variant = attachment.variants.get("thumbnail_512")
    if not isinstance(variant, dict) or not isinstance(variant.get("object_key"), str):
        raise RuntimeError("clean sticker media is missing its object key")
    sticker = Sticker(
        id=await snowflake.mint(),
        origin_domain=settings.domain,
        guild_id=guild.id,
        guild_domain=guild.origin_domain,
        name=payload.name,
        description=payload.description.strip() if payload.description else None,
        media_hash=attachment.content_sha256,
        animated=attachment_variant_is_animated(attachment, "thumbnail_512"),
        tags=payload.tags or [payload.name.casefold()],
        creator_id=auth.user.id,
        creator_domain=auth.user.origin_domain,
    )
    await bind_asset(session, attachment, f"sticker:{guild.origin_domain}:{sticker.id}")
    session.add(sticker)
    await session.flush()
    rendered = sticker_payload(sticker)
    await queue_guild_mutation(
        session,
        settings,
        guild,
        auth.user,
        "guild.sticker.create",
        {"sticker": rendered},
    )
    await add_audit_entry(
        session,
        snowflake,
        guild,
        auth.user,
        90,
        target_type="sticker",
        target_ref={
            "id": str(sticker.id),
            "origin_domain": sticker.origin_domain,
            "name": sticker.name,
        },
        reason=reason,
        changes=[
            {"key": "name", "new_value": sticker.name},
            {"key": "description", "new_value": sticker.description},
            {"key": "tags", "new_value": sticker.tags},
        ],
    )
    await session.commit()
    await wake_queued_guild_federation(guild)
    await publish_dispatch(
        redis, guild_topic(guild.origin_domain, guild.id), "GUILD_STICKER_CREATE", rendered
    )
    await publish_guild_stickers_update(session, redis, guild)
    return rendered


@router.delete("/api/v1/guilds/{guild_id}/stickers/{sticker_id}", status_code=204)
async def delete_sticker(
    guild_id: EntityRef,
    sticker_id: Snowflake,
    auth: AuthenticatedUser = Depends(require_user),
    session: AsyncSession = Depends(get_session),
    redis: Redis = Depends(get_redis),
    snowflake: SnowflakeGenerator = Depends(get_snowflake),
    settings: Settings = Depends(get_settings),
    reason: str | None = Header(default=None, alias="X-Audit-Log-Reason"),
) -> Response:
    proxied, _ = await _proxy_guild_management(
        session,
        settings,
        guild_id,
        auth,
        "sticker.delete",
        {"resource_id": int(sticker_id), "reason": normalize_audit_reason(reason)},
    )
    if proxied:
        return Response(status_code=204)
    reason = normalize_audit_reason(reason)
    guild = await local_guild(session, settings, guild_id, for_update=True)
    sticker = await session.get(Sticker, (int(sticker_id), settings.domain))
    if sticker is None or (sticker.guild_id, sticker.guild_domain) != (
        guild.id,
        guild.origin_domain,
    ):
        raise HTTPException(status_code=404, detail={"code": "STICKER_NOT_FOUND"})
    await require_can_manage_expression(
        session,
        redis,
        guild,
        auth.user,
        creator_id=sticker.creator_id,
        creator_domain=sticker.creator_domain,
    )
    attachment = await session.scalar(
        select(Attachment)
        .where(Attachment.asset_binding == f"sticker:{sticker.origin_domain}:{sticker.id}")
        .with_for_update()
    )
    rendered = sticker_payload(sticker)
    await queue_guild_mutation(
        session,
        settings,
        guild,
        auth.user,
        "guild.sticker.delete",
        {"sticker": rendered},
    )
    await add_audit_entry(
        session,
        snowflake,
        guild,
        auth.user,
        92,
        target_type="sticker",
        target_ref={
            "id": str(sticker.id),
            "origin_domain": sticker.origin_domain,
            "name": sticker.name,
        },
        reason=reason,
        changes=[{"key": "name", "old_value": sticker.name}],
    )
    await session.delete(sticker)
    if attachment is not None:
        attachment.asset_binding = None
    await session.commit()
    await wake_queued_guild_federation(guild)
    await publish_dispatch(
        redis, guild_topic(guild.origin_domain, guild.id), "GUILD_STICKER_DELETE", rendered
    )
    await publish_guild_stickers_update(session, redis, guild)
    if attachment is not None:
        await enqueue_best_effort(media_local_purge, attachment.id, attachment.origin_domain)
    return Response(status_code=204)


@router.get("/api/v1/users/@me/stickers")
async def available_stickers(
    auth: AuthenticatedUser = Depends(require_user),
    session: AsyncSession = Depends(get_session),
) -> list[dict[str, object]]:
    rows = (
        await session.execute(
            select(Sticker, Guild.name)
            .join(
                Guild,
                (Guild.id == Sticker.guild_id) & (Guild.origin_domain == Sticker.guild_domain),
            )
            .join(
                GuildMember,
                (GuildMember.guild_id == Sticker.guild_id)
                & (GuildMember.guild_domain == Sticker.guild_domain),
            )
            .where(
                GuildMember.user_id == auth.user.id,
                GuildMember.user_domain == auth.user.origin_domain,
                Guild.unavailable.is_(False),
                Sticker.media_hash.is_not(None),
            )
            .order_by(Guild.name, Sticker.name, Sticker.id)
            .limit(5000)
        )
    ).tuples()
    return [{**sticker_payload(item), "guild_name": guild_name} for item, guild_name in rows]


@router.get("/api/v1/attachments/{attachment_id}")
async def get_attachment_status(
    attachment_id: Snowflake,
    auth: AuthenticatedUser = Depends(require_user),
    session: AsyncSession = Depends(get_session),
    settings: Settings = Depends(get_settings),
) -> dict[str, object]:
    attachment = await session.get(Attachment, (int(attachment_id), settings.domain))
    if attachment is None or (attachment.uploader_id, attachment.uploader_domain) != (
        auth.user.id,
        auth.user.origin_domain,
    ):
        raise HTTPException(status_code=404, detail={"code": "ATTACHMENT_NOT_FOUND"})
    return attachment_payload(attachment)


@router.patch("/api/v1/attachments/{attachment_id}/spoiler")
async def update_attachment_spoiler(
    attachment_id: Snowflake,
    payload: AttachmentSpoilerUpdate,
    auth: AuthenticatedUser = Depends(require_user),
    session: AsyncSession = Depends(get_session),
    settings: Settings = Depends(get_settings),
) -> dict[str, object]:
    # Serialize against finalization: sent/federated attachment metadata is
    # immutable. Encrypted filenames belong only in the private manifest.
    attachment = await session.scalar(
        select(Attachment)
        .where(
            Attachment.id == int(attachment_id),
            Attachment.origin_domain == settings.domain,
        )
        .with_for_update()
    )
    if (
        attachment is None
        or attachment.deleted_at is not None
        or (attachment.uploader_id, attachment.uploader_domain)
        != (auth.user.id, auth.user.origin_domain)
    ):
        raise HTTPException(status_code=404, detail={"code": "ATTACHMENT_NOT_FOUND"})
    if (
        attachment.purpose != "attachment"
        or attachment.encryption_mode != "plaintext"
        or attachment.finalized_at is not None
        or attachment.message_id is not None
        or attachment.interaction_response_id is not None
    ):
        raise HTTPException(status_code=409, detail={"code": "ATTACHMENT_IMMUTABLE"})
    name = attachment.filename
    while name.startswith("SPOILER_"):
        name = name[8:]
    name = name or "file"
    if payload.spoiler:
        suffix = FilePath(name).suffix
        if len(suffix) > 16:
            suffix = ""
        name = "SPOILER_" + (name[: 247 - len(suffix)] + suffix if len(name) > 247 else name)
    attachment.filename = name
    await session.commit()
    return {"filename": name}


def select_variant(
    settings: Settings, attachment: Attachment, variant: str
) -> tuple[str, str, str]:
    if attachment.scan_status not in {"clean", "encrypted"} or attachment.deleted_at is not None:
        raise HTTPException(status_code=404, detail={"code": "MEDIA_NOT_AVAILABLE"})
    if attachment.encryption_mode == "e2ee" and variant != "original":
        raise HTTPException(status_code=404, detail={"code": "MEDIA_VARIANT_NOT_FOUND"})
    if variant == "original":
        return settings.media_attachments_bucket, attachment.object_key, attachment.filename
    raw = attachment.variants.get(variant)
    if variant == "h264":
        if (
            attachment.origin_domain != settings.domain
            or attachment.scan_status != "clean"
            or attachment.encryption_mode != "plaintext"
            or attachment.detected_content_type not in VIDEO_TYPES
            or not isinstance(raw, dict)
            or raw.get("content_type") != "video/mp4"
            or not isinstance(raw.get("object_key"), str)
        ):
            raise HTTPException(status_code=404, detail={"code": "MEDIA_VARIANT_NOT_FOUND"})
        return (
            settings.media_derived_bucket,
            raw["object_key"],
            attachment.filename.rsplit(".", 1)[0] + ".mp4",
        )
    if not isinstance(raw, dict) or not isinstance(raw.get("object_key"), str):
        # Older scanned images can predate generated derivatives. Falling back
        # to the bounded, clean original preserves compatibility without
        # trusting an unscanned or non-image payload as a preview.
        if (attachment.detected_content_type or attachment.content_type) in IMAGE_TYPES:
            return settings.media_attachments_bucket, attachment.object_key, attachment.filename
        raise HTTPException(status_code=404, detail={"code": "MEDIA_VARIANT_NOT_FOUND"})
    return settings.media_derived_bucket, raw["object_key"], attachment.filename


def redirect_to_object(
    settings: Settings, attachment: Attachment, variant: str, *, public: bool
) -> RedirectResponse:
    bucket, key, filename = select_variant(settings, attachment, variant)
    try:
        url = S3Storage(settings).presign(
            "GET",
            bucket,
            key,
            expires=(
                PUBLIC_MEDIA_CAPABILITY_SECONDS if public else PRIVATE_MEDIA_CAPABILITY_SECONDS
            ),
            download_name=(
                filename
                if not public and attachment.purpose == "attachment" and variant == "original"
                else None
            ),
        )
    except StorageError as exc:
        raise HTTPException(status_code=503, detail={"code": "MEDIA_STORAGE_UNAVAILABLE"}) from exc
    response = media_redirect_response(url)
    response.headers["Cache-Control"] = (
        f"public, max-age={PUBLIC_MEDIA_REDIRECT_CACHE_SECONDS}, must-revalidate"
        if public
        else "private, no-store"
    )
    if not public:
        response.headers["Vary"] = "Authorization, Cookie"
    return response


@router.get("/media/assets/{content_hash}/{variant}")
async def public_asset(
    content_hash: str = Path(pattern=r"^[0-9a-f]{64}$"),
    variant: str = Path(pattern=r"^(original|thumbnail_128|thumbnail_512|thumbnail_1024|poster)$"),
    session: AsyncSession = Depends(get_session),
    settings: Settings = Depends(get_settings),
) -> RedirectResponse:
    # Public capabilities are authorized by digest, so serialize the entire
    # check-and-presign window with terminal verdicts, asset binding, and
    # proof cleanup for that digest. This endpoint owns no Attachment yet and
    # can therefore take the blocking fence in the global digest -> row order.
    await lock_asset_digest(session, content_hash)
    terminal_duplicate = aliased(Attachment)
    attachment = await session.scalar(
        select(Attachment)
        .where(
            Attachment.origin_domain == settings.domain,
            Attachment.content_sha256 == content_hash,
            Attachment.purpose != "attachment",
            Attachment.asset_binding.is_not(None),
            Attachment.scan_status == "clean",
            Attachment.deleted_at.is_(None),
            ~exists(
                select(terminal_duplicate.id).where(
                    terminal_duplicate.origin_domain == settings.domain,
                    terminal_duplicate.content_sha256 == content_hash,
                    terminal_duplicate.scan_status.in_(DIGEST_REVOCATION_STATUSES),
                )
            ),
        )
        .with_for_update(read=True)
    )
    if attachment is None:
        raise HTTPException(status_code=404, detail={"code": "MEDIA_NOT_FOUND"})
    if (
        await session.get(
            MediaTombstoneSource,
            (attachment.id, attachment.origin_domain),
        )
        is not None
    ):
        raise HTTPException(status_code=404, detail={"code": "MEDIA_NOT_FOUND"})
    response = redirect_to_object(settings, attachment, variant, public=True)
    # Keep the shared Attachment lock through capability construction. A
    # reprocessing worker that discovers a terminal PhotoDNA verdict either
    # commits before this read (and is observed above), or waits until the
    # already-authorized capability has been minted.
    await session.commit()
    return response


@router.get("/media/emojis/{emoji_id}/{variant}")
async def public_emoji(
    emoji_id: Snowflake,
    variant: str = Path(pattern=r"^(original|thumbnail_128|thumbnail_512)$"),
    session: AsyncSession = Depends(get_session),
    settings: Settings = Depends(get_settings),
) -> RedirectResponse:
    attachment = await public_emoji_attachment(emoji_id, session, settings)
    response = redirect_to_object(settings, attachment, variant, public=True)
    await session.commit()
    return response


async def public_emoji_attachment(
    emoji_id: int, session: AsyncSession, settings: Settings
) -> Attachment:
    emoji = await session.get(Emoji, (int(emoji_id), settings.domain))
    application_emoji = (
        await session.scalar(
            select(ApplicationEmoji).where(
                ApplicationEmoji.id == int(emoji_id),
                ApplicationEmoji.application_domain == settings.domain,
            )
        )
        if emoji is None
        else None
    )
    if emoji is not None:
        digest = emoji.media_hash
    elif application_emoji is not None:
        digest = application_emoji.media_hash
    else:
        raise HTTPException(status_code=404, detail={"code": "EMOJI_NOT_FOUND"})
    if not valid_content_digest(digest):
        raise HTTPException(status_code=404, detail={"code": "EMOJI_NOT_FOUND"})
    # Emoji IDs do not expose the digest in the URL. Read the immutable hash,
    # take its fence before any Attachment lock, then revalidate the Emoji and
    # exact binding under the fence before minting a capability.
    await lock_asset_digest(session, digest)
    if emoji is not None:
        emoji = await session.scalar(
            select(Emoji)
            .where(
                Emoji.id == int(emoji_id),
                Emoji.origin_domain == settings.domain,
                Emoji.media_hash == digest,
                Emoji.available.is_(True),
            )
            .execution_options(populate_existing=True)
        )
        if emoji is None:
            raise HTTPException(status_code=404, detail={"code": "EMOJI_NOT_FOUND"})
        asset_binding = f"emoji:{emoji.origin_domain}:{emoji.id}"
    else:
        application_emoji = await session.scalar(
            select(ApplicationEmoji)
            .where(
                ApplicationEmoji.id == int(emoji_id),
                ApplicationEmoji.application_domain == settings.domain,
                ApplicationEmoji.media_hash == digest,
                ApplicationEmoji.available.is_(True),
            )
            .execution_options(populate_existing=True)
        )
        if application_emoji is None:
            raise HTTPException(status_code=404, detail={"code": "EMOJI_NOT_FOUND"})
        asset_binding = (
            f"application:{application_emoji.application_domain}:"
            f"{application_emoji.application_id}:emoji:{application_emoji.id}"
        )
    terminal_duplicate = aliased(Attachment)
    attachment = await session.scalar(
        select(Attachment)
        .where(
            Attachment.asset_binding == asset_binding,
            Attachment.origin_domain == settings.domain,
            Attachment.content_sha256 == digest,
            Attachment.scan_status == "clean",
            Attachment.deleted_at.is_(None),
            ~exists(
                select(terminal_duplicate.id).where(
                    terminal_duplicate.origin_domain == settings.domain,
                    terminal_duplicate.content_sha256 == Attachment.content_sha256,
                    terminal_duplicate.scan_status.in_(DIGEST_REVOCATION_STATUSES),
                )
            ),
        )
        .with_for_update(read=True)
    )
    if attachment is None:
        raise HTTPException(status_code=404, detail={"code": "EMOJI_NOT_FOUND"})
    if (
        await session.get(
            MediaTombstoneSource,
            (attachment.id, attachment.origin_domain),
        )
        is not None
    ):
        raise HTTPException(status_code=404, detail={"code": "EMOJI_NOT_FOUND"})
    return attachment


@router.get("/media/profile-emojis/{emoji_ref}")
async def profile_emoji(
    emoji_ref: EntityRef,
    session: AsyncSession = Depends(get_session),
    settings: Settings = Depends(get_settings),
    expected_hash: Annotated[str | None, Query(pattern="^[a-f0-9]{64}$")] = None,
) -> Response:
    """Serve public emoji bytes without sending a profile viewer to another host."""
    data = await read_emoji_image(emoji_ref, session, settings, release_lock=True)
    if expected_hash and hashlib.sha256(data).hexdigest() != expected_hash:
        raise HTTPException(status_code=404, detail={"code": "EMOJI_NOT_FOUND"})
    data, mime = await display_emoji_image(data, qualified=emoji_ref.domain is not None)
    return Response(
        data,
        media_type=mime,
        headers={
            "Cache-Control": f"public, max-age={PUBLIC_MEDIA_REDIRECT_CACHE_SECONDS}",
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "default-src 'none'; sandbox",
        },
    )


async def read_emoji_image(
    emoji_ref: EntityRef, session: AsyncSession, settings: Settings, *, release_lock: bool = False
) -> bytes:
    emoji_id, domain = emoji_ref.resolve(settings.domain)
    missing = HTTPException(status_code=404, detail={"code": "EMOJI_NOT_FOUND"})
    limit = settings.media_max_emoji_bytes
    if domain == settings.domain:
        attachment = await public_emoji_attachment(emoji_id, session, settings)
        digest = attachment.content_sha256
        bucket, key, _ = select_variant(settings, attachment, "original")
        if release_lock:
            await session.commit()
        try:
            data = await S3Storage(settings).get(bucket, key, max_bytes=limit)
        except StorageError as exc:
            raise HTTPException(
                status_code=503, detail={"code": "MEDIA_STORAGE_UNAVAILABLE"}
            ) from exc
    else:
        # Only replicated records authorize a fetch. A token in free text
        # must never be enough to cause discovery of an arbitrary peer.
        emoji: Emoji | ApplicationEmoji | None = await session.get(Emoji, (emoji_id, domain))
        if emoji is None:
            emoji = await session.get(ApplicationEmoji, (emoji_id, domain))
        if emoji is None or not emoji.available or not valid_content_digest(emoji.media_hash):
            raise missing
        digest = emoji.media_hash
        if (
            await session.scalar(
                select(Attachment.id)
                .where(
                    Attachment.content_sha256 == digest,
                    Attachment.scan_status.in_(DIGEST_REVOCATION_STATUSES),
                )
                .limit(1)
            )
            is not None
        ):
            raise missing
        try:
            # An unqualified ID always terminates at the peer. Never forward
            # viewer headers or follow a peer's storage redirect.
            result = await signed_request(
                session,
                settings,
                "GET",
                domain,
                f"/media/profile-emojis/{emoji_id}",
                max_response_bytes=limit,
                guild_context=True,
            )
        except FederationNetworkError as exc:
            raise HTTPException(
                status_code=503, detail={"code": "REMOTE_MEDIA_UNAVAILABLE"}
            ) from exc
        if result.status_code != 200:
            raise missing
        data = result.content
    mime = sniff_content_type(data)
    if mime not in IMAGE_TYPES or hashlib.sha256(data).hexdigest() != digest:
        raise missing
    return data


async def display_emoji_image(data: bytes, *, qualified: bool = True) -> tuple[bytes, str]:
    mime = sniff_content_type(data)
    # Bare IDs are also the federation source. Keep those bytes identical to
    # the published digest. Only render the viewer-facing qualified reference.
    if qualified and mime in {"image/heic", "image/heif", "image/tiff"}:
        try:
            data = await anyio.to_thread.run_sync(
                profile_emoji_thumbnail, data, mime, limiter=_profile_emoji_limiter
            )
        except MediaValidationError as exc:
            raise HTTPException(status_code=404, detail={"code": "EMOJI_NOT_FOUND"}) from exc
        mime = "image/webp"
    return data, mime


@router.get("/media/stickers/{sticker_id}/{variant}")
async def public_sticker(
    sticker_id: Snowflake,
    variant: str = Path(pattern=r"^(thumbnail_128|thumbnail_512)$"),
    session: AsyncSession = Depends(get_session),
    settings: Settings = Depends(get_settings),
) -> RedirectResponse:
    sticker = await session.get(Sticker, (int(sticker_id), settings.domain))
    if sticker is None:
        raise HTTPException(status_code=404, detail={"code": "STICKER_NOT_FOUND"})
    digest = sticker.media_hash
    if not valid_content_digest(digest):
        raise HTTPException(status_code=404, detail={"code": "STICKER_NOT_FOUND"})
    await lock_asset_digest(session, digest)
    sticker = await session.scalar(
        select(Sticker)
        .where(
            Sticker.id == int(sticker_id),
            Sticker.origin_domain == settings.domain,
            Sticker.media_hash == digest,
        )
        .execution_options(populate_existing=True)
    )
    if sticker is None:
        raise HTTPException(status_code=404, detail={"code": "STICKER_NOT_FOUND"})
    terminal_duplicate = aliased(Attachment)
    attachment = await session.scalar(
        select(Attachment)
        .where(
            Attachment.asset_binding == f"sticker:{sticker.origin_domain}:{sticker.id}",
            Attachment.origin_domain == settings.domain,
            Attachment.content_sha256 == digest,
            Attachment.scan_status == "clean",
            Attachment.deleted_at.is_(None),
            ~exists(
                select(terminal_duplicate.id).where(
                    terminal_duplicate.origin_domain == settings.domain,
                    terminal_duplicate.content_sha256 == Attachment.content_sha256,
                    terminal_duplicate.scan_status.in_(DIGEST_REVOCATION_STATUSES),
                )
            ),
        )
        .with_for_update(read=True)
    )
    if (
        attachment is None
        or await session.get(MediaTombstoneSource, (attachment.id, attachment.origin_domain))
        is not None
    ):
        raise HTTPException(status_code=404, detail={"code": "STICKER_NOT_FOUND"})
    response = redirect_to_object(settings, attachment, variant, public=True)
    await session.commit()
    return response


def remote_media_federation_query(
    dm_history_scope: tuple[tuple[int, str], tuple[int, str]] | None,
    requester: tuple[int, str] | None,
) -> dict[str, str] | None:
    """Bind remote DM media fetches to the exact requesting local user.

    Group-DM origins require this identity even for the ordinary live media
    path.  History scope is an additional binding, not the condition that
    decides whether the requester is sent.
    """

    query: dict[str, str] = {}
    if dm_history_scope is not None:
        query.update(
            {
                "conversation_id": str(dm_history_scope[0][0]),
                "conversation_domain": dm_history_scope[0][1],
                "message_id": str(dm_history_scope[1][0]),
                "message_domain": dm_history_scope[1][1],
            }
        )
    if requester is not None:
        query.update(
            {
                "requester_id": str(requester[0]),
                "requester_domain": requester[1],
            }
        )
    return query or None


async def known_photodna_match(
    session: AsyncSession,
    origin_domain: str,
    attachment_id: int,
) -> bool:
    """Return the durable attachment-wide decision, never a variant decision."""

    from app.safety.models import ChildSafetyCase, ChildSafetyReport

    dismissed = (
        select(ChildSafetyReport.report_id)
        .join(ChildSafetyCase)
        .where(ChildSafetyCase.status == "dismissed")
    )
    return (
        await session.scalar(
            select(AbuseReport.id)
            .where(
                AbuseReport.source == "photodna",
                ~AbuseReport.id.in_(dismissed),
                AbuseReport.target_type == "attachment",
                AbuseReport.target_ref == f"{attachment_id}@{origin_domain}",
            )
            .limit(1)
        )
        is not None
    )


async def acquire_remote_photodna_lock(
    session: AsyncSession,
    origin_domain: str,
    attachment_id: int,
) -> None:
    """Serialize a positive decision with final cache admission."""

    await session.scalar(
        select(
            func.pg_advisory_xact_lock(
                func.hashtextextended(
                    f"kaede-remote-media-photodna:{origin_domain}:{attachment_id}", 0
                )
            )
        )
    )


async def final_remote_cache_for_capability(
    session: AsyncSession,
    *,
    origin_domain: str,
    attachment_id: int,
    variant: str,
    local_domain: str,
    message_ref: tuple[int, str] | None = None,
    conversation_ref: tuple[int, str] | None = None,
    guild_history: bool = False,
) -> RemoteMediaCache:
    """Order capability minting against authoritative delete and PhotoDNA.

    The remote-media budget lock is also the deletion/cache-row serialization
    fence. Reloading both the tombstone and cache row only after acquiring it
    prevents a stale identity-map value from minting a capability after a
    concurrently committed ``media.delete``. Keep the lock through the caller's
    presign and commit; that makes delete-before-capability ordering explicit.
    """

    await session.scalar(
        select(
            func.pg_advisory_xact_lock(func.hashtextextended("kaede-remote-media-cache-budget", 0))
        )
    )
    if (
        await session.get(
            RemoteMediaTombstone,
            (origin_domain, attachment_id),
            populate_existing=True,
        )
        is not None
    ):
        raise HTTPException(status_code=404, detail={"code": "MEDIA_NOT_FOUND"})
    await require_remote_media_binding_live(
        session,
        origin_domain=origin_domain,
        attachment_id=attachment_id,
        message_ref=message_ref,
        conversation_ref=conversation_ref,
        guild_history=guild_history,
        local_domain=local_domain,
    )
    if (
        await session.get(
            MediaTombstoneSource,
            (attachment_id, origin_domain),
            populate_existing=True,
        )
        is not None
    ):
        raise HTTPException(status_code=404, detail={"code": "MEDIA_NOT_FOUND"})
    await acquire_remote_photodna_lock(session, origin_domain, attachment_id)
    await reject_known_photodna_match(
        session,
        origin_domain=origin_domain,
        attachment_id=attachment_id,
    )
    cached = await session.get(
        RemoteMediaCache,
        (origin_domain, attachment_id, variant),
        populate_existing=True,
        with_for_update=True,
    )
    checked_at = datetime.now(UTC)
    if cached is None or cached.expires_at <= checked_at or cached.scan_status != "clean":
        raise HTTPException(status_code=404, detail={"code": "MEDIA_NOT_FOUND"})
    return cached


async def require_remote_media_binding_live(
    session: AsyncSession,
    *,
    origin_domain: str,
    attachment_id: int,
    message_ref: tuple[int, str] | None,
    conversation_ref: tuple[int, str] | None,
    local_domain: str,
    guild_history: bool = False,
) -> None:
    """Revalidate the carrier after the remote-cache deletion fence."""

    attachment = await session.get(
        Attachment,
        (attachment_id, origin_domain),
        populate_existing=True,
    )
    if attachment is not None:
        if (
            attachment.deleted_at is not None
            or attachment.message_id is None
            or attachment.message_domain is None
            or (
                message_ref is not None
                and (attachment.message_id, attachment.message_domain) != message_ref
            )
        ):
            raise HTTPException(status_code=404, detail={"code": "MEDIA_NOT_FOUND"})
        message = await session.get(
            Message,
            (attachment.message_id, attachment.message_domain),
            populate_existing=True,
        )
        if message is None or message.deleted_at is not None or message.safety_state:
            raise HTTPException(status_code=404, detail={"code": "MEDIA_NOT_FOUND"})
        channel = await session.get(
            Channel,
            (message.channel_id, message.channel_domain),
            populate_existing=True,
        )
        if channel is None or channel.unavailable:
            raise HTTPException(status_code=404, detail={"code": "MEDIA_NOT_FOUND"})
        room_ref = (
            ("guild", channel.guild_id, channel.guild_domain)
            if channel.guild_id is not None and channel.guild_domain is not None
            else None
        )
        conversation_ref = conversation_ref or (
            (channel.id, channel.origin_domain) if channel.guild_id is None else None
        )
    else:
        room_ref = None
        # Attachment-less access requires an authenticated, revalidated
        # history capability. Live media still requires a local carrier.
        if conversation_ref is None or message_ref is None:
            raise HTTPException(status_code=404, detail={"code": "MEDIA_NOT_FOUND"})

    if guild_history:
        if conversation_ref is None or message_ref is None or conversation_ref[1] != message_ref[1]:
            raise HTTPException(status_code=404, detail={"code": "MEDIA_NOT_FOUND"})
        current = await session.get(Channel, conversation_ref, populate_existing=True)
        if (
            current is None
            or current.guild_id is None
            or current.guild_domain is None
            or current.unavailable
        ):
            raise HTTPException(status_code=404, detail={"code": "MEDIA_NOT_FOUND"})
        room_ref = ("guild", current.guild_id, current.guild_domain)
        retained = await session.get(Message, message_ref, populate_existing=True)
        if retained is not None and (
            retained.deleted_at is not None
            or retained.safety_state
            or (retained.channel_id, retained.channel_domain) != conversation_ref
        ):
            raise HTTPException(status_code=404, detail={"code": "MEDIA_NOT_FOUND"})
    elif conversation_ref is not None:
        conversation = await session.get(
            DMConversation,
            conversation_ref,
            populate_existing=True,
        )
        conversation_channel = await session.get(
            Channel,
            conversation_ref,
            populate_existing=True,
        )
        if conversation is None or conversation_channel is None or conversation_channel.unavailable:
            raise HTTPException(status_code=404, detail={"code": "MEDIA_NOT_FOUND"})
        if conversation.type == "group":
            room_ref = ("group_dm", conversation.id, conversation.origin_domain)

    if room_ref is not None:
        terminal = await session.get(
            TerminalRoomDeletion,
            (room_ref[0], room_ref[1], room_ref[2], local_domain),
        )
        if terminal is not None:
            raise HTTPException(status_code=404, detail={"code": "MEDIA_NOT_FOUND"})


async def retire_remote_media_variants(
    session: AsyncSession,
    *,
    origin_domain: str,
    attachment_id: int,
) -> None:
    """Make every previously cached representation unreachable and GC-able."""

    rows = list(
        await session.scalars(
            select(RemoteMediaCache)
            .where(
                RemoteMediaCache.origin_domain == origin_domain,
                RemoteMediaCache.attachment_id == attachment_id,
            )
            .with_for_update()
        )
    )
    for item in rows:
        await session.execute(
            pg_insert(RemoteMediaOrphan)
            .values(object_key=item.object_key, size=item.size)
            .on_conflict_do_nothing(index_elements=["object_key"])
        )
        await session.delete(item)
    if rows:
        await session.commit()
        await enqueue_best_effort(media_cache_gc)


async def reject_known_photodna_match(
    session: AsyncSession,
    *,
    origin_domain: str,
    attachment_id: int,
) -> None:
    """Block and retire every cached representation after one positive match."""

    if not await known_photodna_match(session, origin_domain, attachment_id):
        return
    await retire_remote_media_variants(
        session,
        origin_domain=origin_domain,
        attachment_id=attachment_id,
    )
    raise HTTPException(status_code=422, detail={"code": "REMOTE_MEDIA_REJECTED"})


async def cache_remote_media(
    session: AsyncSession,
    settings: Settings,
    *,
    redis: Redis | None = None,
    origin_domain: str,
    attachment_id: int,
    variant: str,
    dm_history_scope: tuple[tuple[int, str], tuple[int, str]] | None = None,
    requester: tuple[int, str] | None = None,
    encrypted_transport: bool = False,
    snowflake: SnowflakeGenerator | None = None,
    message_ref: tuple[int, str] | None = None,
    uploader_ref: tuple[int, str] | None = None,
    guild_context: bool = False,
) -> RemoteMediaCache:
    if (
        await session.get(RemoteMediaTombstone, (origin_domain, attachment_id)) is not None
        or await session.get(MediaTombstoneSource, (attachment_id, origin_domain)) is not None
    ):
        raise HTTPException(status_code=404, detail={"code": "MEDIA_NOT_FOUND"})
    # A prior positive decision applies to every representation of the same
    # authoritative attachment, even if an origin later changes its declared
    # encryption mode. Retire variants cached before the match as well as
    # refusing another download.
    await reject_known_photodna_match(
        session,
        origin_domain=origin_domain,
        attachment_id=attachment_id,
    )
    if scratch_paused(settings) or await cache_pressure(settings):
        raise HTTPException(status_code=503, detail={"code": "MEDIA_STORAGE_UNAVAILABLE"})
    with tempfile.NamedTemporaryFile(
        prefix="kaede-remote-media-", suffix=".spool", delete=False
    ) as temporary:
        temporary_path = FilePath(temporary.name)
    declared_type = "application/octet-stream"
    declared_size: int | None = None
    received = 0
    digest_builder = hashlib.sha256()
    prefix = bytearray()
    federation_query = remote_media_federation_query(dm_history_scope, requester)
    if guild_context and dm_history_scope is not None and federation_query is not None:
        federation_query["guild_history"] = "true"

    try:
        try:
            async with signed_stream_request(
                session,
                settings,
                "GET",
                origin_domain,
                f"/_kaede/v1/media/{attachment_id}/{variant}",
                query=federation_query,
                request_timeout=REMOTE_MEDIA_FETCH_DEADLINE_SECONDS,
                max_response_bytes=settings.media_max_attachment_bytes,
                guild_context=guild_context,
            ) as remote:
                if remote.status_code == 404 and variant == "h264":
                    # An older or rolled-back origin may no longer serve a previously
                    # advertised MP4. Let the player fall back without capacity retries.
                    raise HTTPException(status_code=404, detail={"code": "MEDIA_VARIANT_NOT_FOUND"})
                if remote.status_code == 404:
                    # A federated message can arrive before its origin finishes
                    # scanning the newly finalized attachment.  The local replica
                    # already proved that this live message references the media,
                    # so let clients retry the short publication race instead of
                    # presenting a permanent deletion error.
                    raise HTTPException(
                        status_code=503,
                        detail={"code": "REMOTE_MEDIA_BUSY", "retry_after_ms": 1_000},
                        headers={"Retry-After": "1"},
                    )
                if remote.status_code != 200:
                    raise HTTPException(
                        status_code=503,
                        detail={"code": "REMOTE_MEDIA_UNAVAILABLE"},
                    )
                playback_size = remote.headers.get(SIZE_HEADER, "")
                raw_length = remote.headers.get("Content-Length")
                if raw_length is not None:
                    declared_size = int(raw_length)
                declared_type = normalize_declared_type(
                    remote.headers.get("Content-Type", "application/octet-stream")
                )
                with anyio.fail_after(REMOTE_MEDIA_FETCH_DEADLINE_SECONDS):
                    async with await anyio.open_file(temporary_path, "wb") as destination:
                        async for chunk in remote.aiter_raw():
                            received += len(chunk)
                            if received > settings.media_max_attachment_bytes:
                                raise MediaValidationError(
                                    "remote media exceeded the configured size limit"
                                )
                            digest_builder.update(chunk)
                            if len(prefix) < 512:
                                prefix.extend(chunk[: 512 - len(prefix)])
                            await destination.write(chunk)
        except HTTPException:
            raise
        except (FederationNetworkError, RuntimeError, TimeoutError) as exc:
            raise HTTPException(
                status_code=503,
                detail={"code": "REMOTE_MEDIA_UNAVAILABLE"},
            ) from exc
        except MediaValidationError as exc:
            raise HTTPException(
                status_code=422,
                detail={"code": "REMOTE_MEDIA_REJECTED"},
            ) from exc

        if declared_size is not None and declared_size != received:
            raise HTTPException(
                status_code=503,
                detail={"code": "REMOTE_MEDIA_UNAVAILABLE"},
            )
        if encrypted_transport:
            if variant != "original" or declared_type != "application/octet-stream":
                raise HTTPException(status_code=422, detail={"code": "REMOTE_MEDIA_REJECTED"})
            detected_type = "application/octet-stream"
        else:
            try:
                scan_status = await clamav_scan_file(temporary_path, settings)
            except RuntimeError as exc:
                raise HTTPException(
                    status_code=503,
                    detail={"code": "REMOTE_MEDIA_UNAVAILABLE"},
                ) from exc
            if scan_status != "clean":
                raise HTTPException(status_code=422, detail={"code": "REMOTE_MEDIA_REJECTED"})

            detected_type = sniff_content_type(bytes(prefix))
            if variant == "h264" and (declared_type != "video/mp4" or detected_type != "video/mp4"):
                raise HTTPException(status_code=422, detail={"code": "REMOTE_MEDIA_REJECTED"})
            try:
                validate_detected_type(declared_type, detected_type)
            except MediaValidationError as exc:
                raise HTTPException(
                    status_code=422,
                    detail={"code": "REMOTE_MEDIA_REJECTED"},
                ) from exc

            if detected_type in IMAGE_TYPES:
                try:
                    image_bytes = await anyio.Path(temporary_path).read_bytes()
                    scan_user_key = (
                        f"{requester[1]}:{requester[0]}"
                        if requester is not None
                        else (
                            f"{uploader_ref[1]}:{uploader_ref[0]}"
                            if uploader_ref is not None
                            else None
                        )
                    )
                    finding = (
                        await scan_image(
                            image_bytes,
                            settings,
                            redis=redis,
                            user_key=scan_user_key,
                        )
                        if redis is not None
                        else await scan_image(image_bytes, settings)
                    )
                except PhotoDNARateLimited as exc:
                    raise HTTPException(
                        status_code=429,
                        detail={
                            "code": "REMOTE_MEDIA_BUSY",
                            "retry_after_ms": exc.retry_after_seconds * 1000,
                        },
                        headers={"Retry-After": str(exc.retry_after_seconds)},
                    ) from exc
                except PhotoDNAInputRejected as exc:
                    raise HTTPException(
                        status_code=422,
                        detail={"code": "REMOTE_MEDIA_REJECTED"},
                    ) from exc
                except RuntimeError as exc:
                    # Matching is fail-closed: bytes do not enter the local
                    # cache when the licensed generator or Microsoft service
                    # cannot return a trustworthy terminal decision.
                    raise HTTPException(
                        status_code=503,
                        detail={"code": "REMOTE_MEDIA_UNAVAILABLE"},
                    ) from exc
                from app.safety.enforcement import dismissed_digest

                if finding is not None and not await dismissed_digest(
                    session, f"{attachment_id}@{origin_domain}", digest_builder.hexdigest()
                ):
                    if snowflake is None:
                        raise RuntimeError(
                            "PhotoDNA remote scanning requires a snowflake generator"
                        )
                    attachment_ref = f"{attachment_id}@{origin_domain}"
                    report_values = photodna_report_values(
                        report_id=await snowflake.mint(),
                        attachment_ref=attachment_ref,
                        finding=finding,
                        uploader_ref=(
                            f"{uploader_ref[0]}@{uploader_ref[1]}"
                            if uploader_ref is not None
                            else None
                        ),
                        message_ref=(
                            f"{message_ref[0]}@{message_ref[1]}"
                            if message_ref is not None
                            else None
                        ),
                        detected_content_type=detected_type,
                        content_sha256=digest_builder.hexdigest(),
                        remote_variant=variant,
                    )
                    report_values["evidence"].update(
                        {
                            "origin_domain": origin_domain,
                            "source_url": (
                                f"https://{origin_domain}/_kaede/v1/media/{attachment_id}/{variant}"
                            ),
                            "observed_at": datetime.now(UTC).isoformat(),
                            "size_bytes": received,
                            "identity_source": "federated_origin_assertion",
                            "conversation_ref": (
                                f"{dm_history_scope[0][0]}@{dm_history_scope[0][1]}"
                                if dm_history_scope
                                else None
                            ),
                        }
                    )
                    # A clean representation may be finishing in another API
                    # worker. Sharing this transaction lock with final cache
                    # admission ensures it either lands before this report and
                    # is retired, or sees the report and remains an orphan.
                    await acquire_remote_photodna_lock(
                        session,
                        origin_domain,
                        attachment_id,
                    )
                    await session.execute(
                        pg_insert(AbuseReport)
                        .values(**report_values)
                        .on_conflict_do_nothing(
                            index_elements=["source", "target_type", "target_ref"],
                            index_where=text("source = 'photodna'"),
                        )
                    )
                    from app.safety.enforcement import protect_message
                    from app.safety.service import capture_finding

                    report = await session.scalar(
                        select(AbuseReport)
                        .where(
                            AbuseReport.source == "photodna",
                            AbuseReport.target_ref == attachment_ref,
                            AbuseReport.target_type == "attachment",
                        )
                        .with_for_update()
                    )
                    if report is None:
                        raise RuntimeError("missing remote safety report")
                    observed = Attachment(
                        id=attachment_id,
                        origin_domain=origin_domain,
                        report_id=None,
                        filename=f"remote-{attachment_id}-{variant}",
                        content_type=detected_type,
                        detected_content_type=detected_type,
                    )
                    message = (
                        await session.get(Message, message_ref, with_for_update=True)
                        if message_ref
                        else None
                    )
                    case = await capture_finding(
                        session,
                        settings,
                        report,
                        observed,
                        image_bytes,
                        finding,
                        provenance="federated_origin",
                        message=message,
                        snowflake=snowflake,
                    )
                    if message is not None:
                        await protect_message(
                            session, settings, case, message, state="pending_review"
                        )
                    await session.commit()
                    if redis is not None:
                        from app.chat.postcommit import publish_committed_dispatches

                        await publish_committed_dispatches(session, redis)
                    await increment_metric(redis, "media_photodna_matches")
                    await retire_remote_media_variants(
                        session,
                        origin_domain=origin_domain,
                        attachment_id=attachment_id,
                    )
                    raise HTTPException(
                        status_code=422,
                        detail={"code": "REMOTE_MEDIA_REJECTED"},
                    )

        # Another upload can exhaust the provider quota during download or
        # scanning. Recheck before reserving bytes, outside the shared SQL lock.
        if await cache_pressure(settings):
            raise HTTPException(status_code=503, detail={"code": "MEDIA_STORAGE_UNAVAILABLE"})
        digest = digest_builder.hexdigest()
        key_prefix = f"{origin_domain}/{attachment_id}/{variant}/{digest}"
        storage = S3Storage(settings)
        # Serialize reservations and eviction. Orphans remain charged until
        # their physical DELETE succeeds, so the ceiling reflects object-store
        # bytes rather than only currently referenced cache rows.
        await session.scalar(
            select(
                func.pg_advisory_xact_lock(
                    func.hashtextextended("kaede-remote-media-cache-budget", 0)
                )
            )
        )
        # Re-read the cache row only after taking the physical-budget lock.
        # A GC worker may have deleted a row (and scheduled its object for
        # deletion) while this fetch was downloading or waiting for the lock.
        # Using an identity-map value observed before the lock could otherwise
        # skip the PUT and recreate a row that points at the deleted object.
        existing = await session.get(
            RemoteMediaCache,
            (origin_domain, attachment_id, variant),
            populate_existing=True,
            with_for_update=True,
        )
        existing_key = existing.object_key if existing is not None else None
        existing_size = existing.size if existing is not None else None
        referenced_bytes = int(
            await session.scalar(select(func.coalesce(func.sum(RemoteMediaCache.size), 0))) or 0
        )
        orphan_bytes = int(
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
        # Reuse only a still-referenced generation. A timed-out DELETE of an
        # orphan can finish after a retry has uploaded the same digest again.
        if existing_key == key_prefix or (
            existing_key is not None and existing_key.startswith(key_prefix + ".")
        ):
            cache_key = existing_key
        else:
            cache_key = f"{key_prefix}.{secrets.token_hex(16)}"
        needs_new_object = cache_key != existing_key
        reservation_bytes = received if needs_new_object else 0
        if referenced_bytes + orphan_bytes + reservation_bytes > settings.media_remote_cache_bytes:
            await increment_metric(redis, "federation_remote_media_cache_quota_rejections")
            if reservation_bytes <= settings.media_remote_cache_bytes:
                await enqueue_best_effort(media_cache_gc, required_bytes=reservation_bytes)
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail={"code": "REMOTE_MEDIA_CACHE_FULL", "retry_after_ms": 1_000},
                headers={"Retry-After": "1"},
            )
        if needs_new_object:
            reservation_deadline = datetime.now(UTC) + timedelta(
                seconds=REMOTE_MEDIA_UPLOAD_RESERVATION_SECONDS
            )
            session.add(
                RemoteMediaOrphan(
                    object_key=cache_key,
                    size=received,
                    next_retry_at=reservation_deadline,
                )
            )
            # Commit the reservation before bytes are written. If this worker
            # dies during/after PUT, the deletion sweep still knows the exact
            # key and keeps its bytes inside the hard physical budget.
            await session.commit()
        try:
            if needs_new_object:
                await storage.put_file(
                    settings.media_remote_cache_bucket,
                    cache_key,
                    temporary_path,
                    size=received,
                    sha256=digest,
                    content_type=detected_type,
                )
            await session.scalar(
                select(
                    func.pg_advisory_xact_lock(
                        func.hashtextextended("kaede-remote-media-cache-budget", 0)
                    )
                )
            )
            if (
                await session.get(
                    RemoteMediaTombstone,
                    (origin_domain, attachment_id),
                    populate_existing=True,
                )
                is not None
            ):
                raise HTTPException(status_code=404, detail={"code": "MEDIA_NOT_FOUND"})
            if (
                await session.get(
                    MediaTombstoneSource,
                    (attachment_id, origin_domain),
                    populate_existing=True,
                )
                is not None
            ):
                raise HTTPException(status_code=404, detail={"code": "MEDIA_NOT_FOUND"})
            await require_remote_media_binding_live(
                session,
                origin_domain=origin_domain,
                attachment_id=attachment_id,
                message_ref=message_ref,
                conversation_ref=(dm_history_scope[0] if dm_history_scope is not None else None),
                guild_history=guild_context and dm_history_scope is not None,
                local_domain=settings.domain,
            )
            await acquire_remote_photodna_lock(session, origin_domain, attachment_id)
            await reject_known_photodna_match(
                session,
                origin_domain=origin_domain,
                attachment_id=attachment_id,
            )
            if needs_new_object:
                # The upload released the budget lock. Never publish after GC
                # claimed the lease or another fetch replaced our starting row.
                current = await session.get(
                    RemoteMediaCache,
                    (origin_domain, attachment_id, variant),
                    populate_existing=True,
                    with_for_update=True,
                )
                if (current.object_key if current else None) != existing_key:
                    raise StorageError("remote cache changed during upload")
                claimed = await session.scalar(
                    delete(RemoteMediaOrphan)
                    .where(
                        RemoteMediaOrphan.object_key == cache_key,
                        RemoteMediaOrphan.next_retry_at > datetime.now(UTC),
                        RemoteMediaOrphan.attempts == 0,
                    )
                    .returning(RemoteMediaOrphan.object_key)
                )
                if claimed is None:
                    raise StorageError("remote cache reservation expired")
            stored_at = datetime.now(UTC)
            expires_at = stored_at + timedelta(days=settings.media_remote_cache_ttl_days)
            if existing_key is not None and existing_key != cache_key:
                if existing_size is None:
                    raise RuntimeError("remote media cache entry changed during refresh")
                await session.execute(
                    pg_insert(RemoteMediaOrphan)
                    .values(object_key=existing_key, size=existing_size)
                    .on_conflict_do_nothing(index_elements=["object_key"])
                )
            await session.execute(
                pg_insert(RemoteMediaCache)
                .values(
                    origin_domain=origin_domain,
                    attachment_id=attachment_id,
                    variant=variant,
                    object_key=cache_key,
                    size=received,
                    content_type=detected_type,
                    content_sha256=digest,
                    scan_status="clean",
                    last_accessed_at=stored_at,
                    expires_at=expires_at,
                )
                .on_conflict_do_update(
                    index_elements=["origin_domain", "attachment_id", "variant"],
                    set_={
                        "object_key": cache_key,
                        "size": received,
                        "content_type": detected_type,
                        "content_sha256": digest,
                        "scan_status": "clean",
                        "last_accessed_at": stored_at,
                        "expires_at": expires_at,
                    },
                )
            )
            await session.commit()
        except StorageError as exc:
            await session.rollback()
            await enqueue_best_effort(media_cache_gc)
            raise HTTPException(
                status_code=503,
                detail={"code": "MEDIA_STORAGE_UNAVAILABLE"},
            ) from exc
        except BaseException:
            await session.rollback()
            await enqueue_best_effort(media_cache_gc)
            raise

        if existing_key is not None and existing_key != cache_key:
            try:
                await storage.delete(settings.media_remote_cache_bucket, existing_key)
            except StorageError:
                pass
            else:
                await session.execute(
                    delete(RemoteMediaOrphan).where(RemoteMediaOrphan.object_key == existing_key)
                )
                await session.commit()
        await enqueue_best_effort(media_cache_gc)
        # Recover if publication beat message replication or the peer upgraded later.
        if (
            variant == "original"
            and detected_type in VIDEO_TYPES
            and dm_history_scope is None
            and redis is not None
            and re.fullmatch(r"[0-9]{1,10}", playback_size)
        ):
            try:
                await accept_playback(
                    session, redis, settings, origin_domain, attachment_id, int(playback_size)
                )
            except Exception:
                await session.rollback()
                structlog.get_logger().warning(
                    "remote_playback_hint_failed", attachment_id=attachment_id
                )
        cached = await session.get(
            RemoteMediaCache,
            (origin_domain, attachment_id, variant),
            populate_existing=True,
        )
        if cached is None:
            raise RuntimeError("remote media cache write did not converge")
        return cached
    finally:
        with suppress(OSError):
            await anyio.Path(temporary_path).unlink()


@router.get("/media/{origin_domain}/{attachment_id}/{variant}")
async def authorized_attachment(
    origin_domain: str,
    attachment_id: Snowflake,
    response_status: Response,
    variant: str = Path(
        pattern=r"^(original|thumbnail_128|thumbnail_512|thumbnail_1024|poster|h264)$"
    ),
    auth: AuthenticatedUser = Depends(require_user),
    session: AsyncSession = Depends(get_session),
    redis: Redis = Depends(get_redis),
    settings: Settings = Depends(get_settings),
    snowflake: SnowflakeGenerator = Depends(get_snowflake),
) -> RedirectResponse:
    try:
        origin_domain = normalize_domain(origin_domain)
    except FederationNetworkError:
        raise HTTPException(status_code=404, detail={"code": "MEDIA_NOT_FOUND"}) from None
    attachment = await session.get(Attachment, (int(attachment_id), origin_domain))
    if attachment is None or attachment.deleted_at is not None:
        raise HTTPException(status_code=404, detail={"code": "MEDIA_NOT_FOUND"})
    if attachment.interaction_id is not None:
        if origin_domain != settings.domain:
            raise HTTPException(status_code=404, detail={"code": "MEDIA_NOT_FOUND"})
        private_interaction = await session.scalar(
            select(BotInteraction)
            .where(
                BotInteraction.id == attachment.interaction_id,
                BotInteraction.user_id == auth.user.id,
                BotInteraction.user_domain == auth.user.origin_domain,
                BotInteraction.expires_at > datetime.now(UTC),
            )
            .with_for_update(read=True)
        )
        if private_interaction is None:
            raise HTTPException(status_code=404, detail={"code": "MEDIA_NOT_FOUND"})
        locked_attachment = await session.scalar(
            select(Attachment)
            .where(
                Attachment.id == int(attachment_id),
                Attachment.origin_domain == settings.domain,
                Attachment.interaction_id == private_interaction.id,
                Attachment.deleted_at.is_(None),
            )
            .with_for_update(key_share=True)
            .execution_options(populate_existing=True)
        )
        if locked_attachment is None:
            raise HTTPException(status_code=404, detail={"code": "MEDIA_NOT_FOUND"})
        locked_attachment.updated_at = datetime.now(UTC)
        private_redirect = redirect_to_object(settings, locked_attachment, variant, public=False)
        await session.commit()
        return private_redirect
    if attachment.interaction_response_id is not None:
        if origin_domain != settings.domain:
            raise HTTPException(status_code=404, detail={"code": "MEDIA_NOT_FOUND"})
        private_response = (
            await session.execute(
                select(BotInteraction, BotInteractionResponse)
                .join(
                    BotInteractionResponse,
                    BotInteraction.id == BotInteractionResponse.interaction_id,
                )
                .where(
                    BotInteractionResponse.id == attachment.interaction_response_id,
                    BotInteractionResponse.ephemeral.is_(True),
                    BotInteractionResponse.deleted_at.is_(None),
                    BotInteraction.user_id == auth.user.id,
                    BotInteraction.user_domain == auth.user.origin_domain,
                    BotInteraction.expires_at > datetime.now(UTC),
                )
                .with_for_update(read=True, of=(BotInteraction, BotInteractionResponse))
            )
        ).one_or_none()
        if private_response is None:
            raise HTTPException(status_code=404, detail={"code": "MEDIA_NOT_FOUND"})
        locked_attachment = await session.scalar(
            select(Attachment)
            .where(
                Attachment.id == int(attachment_id),
                Attachment.origin_domain == settings.domain,
                Attachment.interaction_response_id == attachment.interaction_response_id,
                Attachment.deleted_at.is_(None),
            )
            .with_for_update(key_share=True)
            .execution_options(populate_existing=True)
        )
        if locked_attachment is None:
            raise HTTPException(status_code=404, detail={"code": "MEDIA_NOT_FOUND"})
        locked_attachment.updated_at = datetime.now(UTC)
        private_redirect = redirect_to_object(settings, locked_attachment, variant, public=False)
        await session.commit()
        return private_redirect
    if attachment.message_id is None or attachment.message_domain is None:
        raise HTTPException(status_code=404, detail={"code": "MEDIA_NOT_FOUND"})
    message = await session.get(Message, (attachment.message_id, attachment.message_domain))
    if message is None or message.deleted_at is not None or message.safety_state:
        raise HTTPException(status_code=404, detail={"code": "MEDIA_NOT_FOUND"})
    access = await load_channel_access(
        session,
        settings,
        auth.user,
        EntityReference(message.channel_id, message.channel_domain),
    )
    if access.guild is not None:
        await require_permissions(
            session,
            redis,
            access.guild,
            auth.user,
            required_permissions("message.list"),
            channel=access.channel,
        )
    if origin_domain == settings.domain:
        # Reprocessing holds Attachment FOR UPDATE while changing a formerly
        # clean image to a terminal PhotoDNA decision. Message deletion also
        # conflicts with the shared parent lock. Reload under both locks and
        # repeat authorization before minting so stale ORM state cannot race a
        # verdict or deletion commit.
        locked_attachment = await session.scalar(
            select(Attachment)
            .where(
                Attachment.id == int(attachment_id),
                Attachment.origin_domain == settings.domain,
            )
            .with_for_update(key_share=True)
            .execution_options(populate_existing=True)
        )
        if (
            locked_attachment is None
            or locked_attachment.deleted_at is not None
            or locked_attachment.message_id is None
            or locked_attachment.message_domain is None
        ):
            raise HTTPException(status_code=404, detail={"code": "MEDIA_NOT_FOUND"})
        if (
            await session.get(
                MediaTombstoneSource,
                (int(attachment_id), settings.domain),
                populate_existing=True,
            )
            is not None
        ):
            raise HTTPException(status_code=404, detail={"code": "MEDIA_NOT_FOUND"})
        locked_message = await session.scalar(
            select(Message)
            .where(
                Message.id == locked_attachment.message_id,
                Message.origin_domain == locked_attachment.message_domain,
            )
            .with_for_update(read=True)
            .execution_options(populate_existing=True)
        )
        if (
            locked_message is None
            or locked_message.deleted_at is not None
            or locked_message.safety_state
        ):
            raise HTTPException(status_code=404, detail={"code": "MEDIA_NOT_FOUND"})
        locked_access = await load_channel_access(
            session,
            settings,
            auth.user,
            EntityReference(locked_message.channel_id, locked_message.channel_domain),
        )
        if locked_access.guild is not None:
            await require_permissions(
                session,
                redis,
                locked_access.guild,
                auth.user,
                required_permissions("message.list"),
                channel=locked_access.channel,
            )
        locked_attachment.updated_at = datetime.now(UTC)
        response = redirect_to_object(settings, locked_attachment, variant, public=False)
        if variant == "original" and locked_attachment.detected_content_type in VIDEO_TYPES:
            # Lazily upgrade older videos after authorized access, never from
            # untrusted filenames, remote attachments or anonymous probes.
            await queue_video(session, settings, locked_attachment)
        await session.commit()
        return response

    attachment.updated_at = datetime.now(UTC)
    if variant == "h264" and (
        not video_attachment(attachment) or "h264" not in attachment.variants
    ):
        raise HTTPException(status_code=404, detail={"code": "MEDIA_VARIANT_NOT_FOUND"})
    remote_attachment_id = int(attachment_id)
    if (
        await session.get(RemoteMediaTombstone, (origin_domain, remote_attachment_id)) is not None
        or await session.get(
            MediaTombstoneSource,
            (remote_attachment_id, origin_domain),
        )
        is not None
    ):
        raise HTTPException(status_code=404, detail={"code": "MEDIA_NOT_FOUND"})
    if (
        await session.get(
            RemoteMediaTombstone,
            (origin_domain, remote_attachment_id),
            populate_existing=True,
        )
        is not None
    ):
        raise HTTPException(status_code=404, detail={"code": "MEDIA_NOT_FOUND"})
    await reject_known_photodna_match(
        session,
        origin_domain=origin_domain,
        attachment_id=remote_attachment_id,
    )
    cached = await session.get(RemoteMediaCache, (origin_domain, remote_attachment_id, variant))
    checked_at = datetime.now(UTC)
    if cached is not None and (cached.expires_at <= checked_at or cached.scan_status != "clean"):
        cached = None
    if cached is None:
        if (
            access.guild is not None
            and access.guild.origin_domain != settings.domain
            and not (await effective_limits(session, access.guild)).media
        ):
            raise HTTPException(403, detail={"code": "REMOTE_MEDIA_CACHE_DISABLED"})
        async with remote_media_cache_key_lock(
            redis,
            origin_domain,
            remote_attachment_id,
            variant,
        ):
            # The database transaction lock above is deliberately try-only;
            # the Redis lease persists across the durable object reservation
            # commit performed by cache_remote_media. Recheck after acquiring
            # the lease in case a prior worker filled the same cache key.
            cached = await session.get(
                RemoteMediaCache,
                (origin_domain, remote_attachment_id, variant),
                populate_existing=True,
            )
            checked_at = datetime.now(UTC)
            if cached is not None and (
                cached.expires_at <= checked_at or cached.scan_status != "clean"
            ):
                cached = None
            if cached is None:
                async with remote_media_fetch_admission(
                    redis,
                    response_status,
                    user_id=auth.user.id,
                    user_domain=auth.user.origin_domain,
                    origin_domain=origin_domain,
                    settings=settings,
                ):
                    cached = await cache_remote_media(
                        session,
                        settings,
                        redis=redis,
                        origin_domain=origin_domain,
                        attachment_id=remote_attachment_id,
                        variant=variant,
                        requester=(auth.user.id, auth.user.origin_domain),
                        encrypted_transport=attachment.encryption_mode == "e2ee",
                        snowflake=snowflake,
                        message_ref=(attachment.message_id, attachment.message_domain),
                        uploader_ref=(attachment.uploader_id, attachment.uploader_domain),
                        guild_context=access.guild is not None,
                    )
    if cached is None:
        raise RuntimeError("remote media cache write did not converge")
    # Recheck immediately before minting a capability so a match discovered
    # while this request was fetching another representation retires this row.
    # Holding the same transaction lock as the positive-decision writer makes
    # the order explicit: this capability either predates that decision, or
    # waits and observes it. It can never race past an in-flight report commit.
    cached = await final_remote_cache_for_capability(
        session,
        origin_domain=origin_domain,
        attachment_id=remote_attachment_id,
        variant=variant,
        local_domain=settings.domain,
        message_ref=(attachment.message_id, attachment.message_domain),
    )
    cached.last_accessed_at = datetime.now(UTC)
    try:
        url = S3Storage(settings).presign(
            "GET",
            settings.media_remote_cache_bucket,
            cached.object_key,
            expires=PRIVATE_MEDIA_CAPABILITY_SECONDS,
        )
    except StorageError as exc:
        raise HTTPException(status_code=503, detail={"code": "MEDIA_STORAGE_UNAVAILABLE"}) from exc
    await session.commit()
    response = media_redirect_response(url)
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["Vary"] = "Authorization, Cookie"
    copy_rate_limit_headers(response_status, response)
    return response


@router.post("/api/v1/media/cache-access")
async def cached_attachment_access(
    paths: Annotated[
        list[
            Annotated[
                str,
                Field(
                    pattern=r"^/media/[a-z0-9.-]{1,253}/[1-9][0-9]{0,18}/(original|thumbnail_128|thumbnail_512|thumbnail_1024|poster|h264)$"
                ),
            ]
        ],
        Body(min_length=1, max_length=32),
    ],
    response: Response,
    auth: AuthenticatedUser = Depends(require_user),
    session: AsyncSession = Depends(get_session),
    redis: Redis = Depends(get_redis),
    settings: Settings = Depends(get_settings),
) -> dict[str, list[str] | dict[str, str]]:
    """Authorize immutable message attachments without presigning or filling a cache."""
    from app.chat.cache_access import history_floors
    from app.safety.models import ChildSafetyCase, ChildSafetyReport

    await enforce_client_rate_limit(
        redis,
        response,
        CLIENT_RATE_LIMITS["cache_media"],
        user_id=auth.user.id,
        user_domain=auth.user.origin_domain,
    )
    response.headers["Cache-Control"] = "private, no-store"
    requested = {}
    for path in paths:
        _, _, domain, identifier, variant = path.split("/")
        if int(identifier) < 2**63:
            requested[int(identifier), domain, variant] = path
    a, m = Attachment, Message
    keys = {(i, d) for i, d, v in requested}
    carriers = (
        select(a, m.id, m.channel_id, m.channel_domain)
        .join(m, and_(a.message_id == m.id, a.message_domain == m.origin_domain))
        .where(
            tuple_(a.id, a.origin_domain).in_(keys),
            a.deleted_at.is_(None),
            a.interaction_id.is_(None),
            a.interaction_response_id.is_(None),
            m.safety_state.is_(None),
            m.deleted_at.is_(None),
        )
    )
    # Preflight only identifiers. Re-read live bindings and room permissions
    # after the media fence, including terminal room deletions.
    allowed = set(
        (await session.execute(carriers.with_only_columns(a.id, a.origin_domain))).tuples()
    )
    if not allowed:
        return {"available": [], "identities": {}}
    remote = sorted((i, d) for i, d in allowed if d != settings.domain)
    # Shared locks allow concurrent probes while ordering them against the
    # exclusive deletion and verdict fences used by downloads.
    if remote:
        await session.scalar(
            select(
                func.pg_advisory_xact_lock_shared(
                    func.hashtextextended("kaede-remote-media-cache-budget", 0)
                )
            )
        )
        await session.execute(
            text(
                "SELECT pg_advisory_xact_lock_shared(hashtextextended(k, 0)) "
                "FROM unnest(CAST(:keys AS text[])) AS locks(k) ORDER BY k"
            ),
            {"keys": [f"kaede-remote-media-photodna:{d}:{i}" for i, d in remote]},
        )
    locked = (
        carriers.where(
            tuple_(a.id, a.origin_domain).in_(allowed),
            ~exists().where(
                MediaTombstoneSource.attachment_id == a.id,
                MediaTombstoneSource.attachment_domain == a.origin_domain,
            ),
            ~exists().where(
                RemoteMediaTombstone.attachment_id == a.id,
                RemoteMediaTombstone.origin_domain == a.origin_domain,
            ),
        )
        .order_by(a.origin_domain, a.id)
        .with_for_update(read=True, of=(a, m))
        .execution_options(populate_existing=True)
    )
    rows = list(await session.execute(locked))
    floors = await history_floors(
        session, auth.user, {(cid, cd) for _, _, cid, cd in rows}, settings.domain
    )
    live = {
        (asset.id, asset.origin_domain): asset
        for asset, mid, cid, cd in rows
        if mid >= floors.get((cid, cd), 2**64)
    }
    cached = set()
    if remote:
        dismissed = (
            select(ChildSafetyReport.report_id)
            .join(ChildSafetyCase)
            .where(ChildSafetyCase.status == "dismissed")
        )
        blocked = set(
            await session.scalars(
                select(AbuseReport.target_ref).where(
                    AbuseReport.source == "photodna",
                    ~AbuseReport.id.in_(dismissed),
                    AbuseReport.target_type == "attachment",
                    AbuseReport.target_ref.in_([f"{i}@{d}" for i, d in remote]),
                )
            )
        )
        r = RemoteMediaCache
        cached = {
            (i, d, v)
            for i, d, v in await session.execute(
                select(r.attachment_id, r.origin_domain, r.variant)
                .where(
                    tuple_(r.attachment_id, r.origin_domain).in_(remote),
                    r.expires_at > datetime.now(UTC),
                    r.scan_status == "clean",
                )
                .with_for_update(read=True)
            )
            if f"{i}@{d}" not in blocked
        }
    available = []
    identities = {}
    cached_videos = []
    for (i, d, v), path in requested.items():
        asset = live.get((i, d))
        if asset is None:
            continue
        if d == settings.domain:
            try:
                select_variant(settings, asset, v)
            except HTTPException:
                continue
            if (
                v == "original"
                and asset.scan_status == "clean"
                and asset.encryption_mode == "plaintext"
                and valid_content_digest(asset.content_sha256)
            ):
                if asset.detected_content_type in VIDEO_TYPES:
                    cached_videos.append(asset)
                # This is only an account-local deduplication hint. Reauthorize
                # every path independently, even for identical underlying bytes.
                scope = (
                    f"kaede.media-cache.v1\0{settings.domain}\0"
                    f"{auth.user.id}@{auth.user.origin_domain}\0{asset.content_sha256}"
                )
                identities[path] = hmac.digest(
                    settings.secret_key_bytes, scope.encode(), "sha256"
                ).hex()
        elif (i, d, v) not in cached or (
            v == "h264" and (not video_attachment(asset) or "h264" not in asset.variants)
        ):
            continue
        available.append(path)
    # A cached original may never hit the download endpoint.
    if await queue_video(session, settings, *cached_videos):
        await session.commit()
    return {"available": available, "identities": identities}


def remote_history_uploader(
    headers: Mapping[str, str], origin_domain: str
) -> tuple[int, str] | None:
    """Read an optional, origin-asserted identity from history authorization."""
    # Older peers may omit identity. Never invent an uploader from the media origin.
    history_uploader = None
    if raw_uploader := headers.get("X-Kaede-Media-Uploader"):
        try:
            identity = EntityRef(raw_uploader)
            if identity.domain is None:
                raise ValueError("uploader must include its home domain")
            history_uploader = identity.resolve(origin_domain)
        except ValueError as exc:
            raise HTTPException(
                status_code=503, detail={"code": "REMOTE_MEDIA_UNAVAILABLE"}
            ) from exc
    return history_uploader


@router.get("/api/v1/dms/{conversation_ref}/history-media/{message_ref}/{attachment_ref}/{variant}")
async def authorized_dm_history_media(
    conversation_ref: EntityRef,
    message_ref: EntityRef,
    attachment_ref: EntityRef,
    response_status: Response,
    expires: int = Query(ge=0),
    token: str = Query(min_length=40, max_length=48),
    variant: str = Path(
        pattern=r"^(original|thumbnail_128|thumbnail_512|thumbnail_1024|poster|h264)$"
    ),
    auth: AuthenticatedUser = Depends(require_user),
    session: AsyncSession = Depends(get_session),
    redis: Redis = Depends(get_redis),
    settings: Settings = Depends(get_settings),
    snowflake: SnowflakeGenerator = Depends(get_snowflake),
) -> Response:
    return await _authorized_history_media(
        conversation_ref,
        message_ref,
        attachment_ref,
        response_status,
        expires,
        token,
        variant,
        auth,
        session,
        redis,
        settings,
        snowflake,
        guild_history=False,
    )


@router.get(
    "/api/v1/channels/{conversation_ref}/history-media/{message_ref}/{attachment_ref}/{variant}"
)
async def authorized_guild_history_media(
    conversation_ref: EntityRef,
    message_ref: EntityRef,
    attachment_ref: EntityRef,
    response_status: Response,
    expires: int = Query(ge=0),
    token: str = Query(min_length=40, max_length=48),
    variant: str = Path(
        pattern=r"^(original|thumbnail_128|thumbnail_512|thumbnail_1024|poster|h264)$"
    ),
    auth: AuthenticatedUser = Depends(require_user),
    session: AsyncSession = Depends(get_session),
    redis: Redis = Depends(get_redis),
    settings: Settings = Depends(get_settings),
    snowflake: SnowflakeGenerator = Depends(get_snowflake),
) -> Response:
    return await _authorized_history_media(
        conversation_ref,
        message_ref,
        attachment_ref,
        response_status,
        expires,
        token,
        variant,
        auth,
        session,
        redis,
        settings,
        snowflake,
        guild_history=True,
    )


async def proxy_history_bytes(
    session: AsyncSession,
    settings: Settings,
    origin_domain: str,
    attachment_id: int,
    variant: str,
    query: dict[str, str],
) -> Response:
    """Keep a bounded download in memory through antivirus and MIME validation."""
    from app.media.processing import clamav_scan

    maximum = min(settings.media_max_attachment_bytes, 8 * 1024 * 1024)
    data = bytearray()
    try:
        with anyio.fail_after(REMOTE_MEDIA_FETCH_DEADLINE_SECONDS):
            async with signed_stream_request(
                session,
                settings,
                "GET",
                origin_domain,
                f"/_kaede/v1/media/{attachment_id}/{variant}",
                query=query,
                request_timeout=REMOTE_MEDIA_FETCH_DEADLINE_SECONDS,
                max_response_bytes=maximum,
                guild_context=True,
            ) as remote:
                if remote.status_code != 200:
                    raise HTTPException(503, detail={"code": "REMOTE_MEDIA_UNAVAILABLE"})
                declared = normalize_declared_type(
                    remote.headers.get("Content-Type", "application/octet-stream")
                )
                length = remote.headers.get("Content-Length")
                async for chunk in remote.aiter_raw():
                    if len(data) + len(chunk) > maximum:
                        raise HTTPException(413, detail={"code": "REMOTE_MEDIA_REJECTED"})
                    data.extend(chunk)
                if length is not None and length != str(len(data)):
                    raise HTTPException(503, detail={"code": "REMOTE_MEDIA_UNAVAILABLE"})
        body = bytes(data)
        detected = sniff_content_type(body[:512])
        validate_detected_type(declared, detected)
        # PhotoDNA matches require durable evidence. Do not accept an image
        # into this mode when the evidence workflow must run.
        if (
            (detected in IMAGE_TYPES and settings.photodna_enabled)
            or (variant == "h264" and detected != "video/mp4")
            or await clamav_scan(body, settings) != "clean"
        ):
            raise HTTPException(422, detail={"code": "REMOTE_MEDIA_REJECTED"})
    except MediaValidationError as exc:
        raise HTTPException(422, detail={"code": "REMOTE_MEDIA_REJECTED"}) from exc
    except (FederationNetworkError, TimeoutError, RuntimeError) as exc:
        raise HTTPException(503, detail={"code": "REMOTE_MEDIA_UNAVAILABLE"}) from exc
    return Response(
        body,
        media_type=detected,
        headers={
            "Cache-Control": "private, no-store",
            "Vary": "Authorization, Cookie",
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "default-src 'none'; sandbox",
            "Content-Disposition": "inline"
            if detected in IMAGE_TYPES | VIDEO_TYPES
            else "attachment",
        },
    )


async def _authorized_history_media(
    conversation_ref: EntityRef,
    message_ref: EntityRef,
    attachment_ref: EntityRef,
    response_status: Response,
    expires: int,
    token: str,
    variant: str,
    auth: AuthenticatedUser,
    session: AsyncSession,
    redis: Redis,
    settings: Settings,
    snowflake: SnowflakeGenerator,
    *,
    guild_history: bool,
) -> Response:
    """Stream old authority-page media through the user's authenticated home."""

    conversation_key = conversation_ref.resolve(settings.domain)
    message_key = message_ref.resolve(settings.domain)
    attachment_key = attachment_ref.resolve(settings.domain)
    capability_status = history_media_capability_status(
        settings,
        conversation_ref=conversation_key,
        message_ref=message_key,
        attachment_ref=attachment_key,
        variant=variant,
        expires=expires,
        token=token,
    )
    if capability_status == "invalid" or attachment_key[1] == settings.domain:
        raise HTTPException(status_code=404, detail={"code": "MEDIA_NOT_FOUND"})

    async def authorize_guild_attachment() -> tuple[Guild, bool]:
        from app.federation.guild_pages import read_gap

        access = await load_channel_access(session, settings, auth.user, conversation_ref)
        if (
            access.guild is None
            or access.guild.origin_domain == settings.domain
            or message_key[1] != access.guild.origin_domain
        ):
            raise HTTPException(status_code=404, detail={"code": "MEDIA_NOT_FOUND"})
        rows = await read_gap(
            session,
            settings,
            access.guild,
            access.channel,
            auth.user,
            [],
            None,
            None,
            message_ref,
            1,
        )
        if not rows or str(rows[0]["id"]) != str(message_key[0]):
            raise HTTPException(status_code=404, detail={"code": "MEDIA_NOT_FOUND"})
        files = rows[0].get("attachments")
        if not isinstance(files, list) or not any(
            isinstance(item, dict)
            and (str(item.get("id")), item.get("origin_domain"))
            == (str(attachment_key[0]), attachment_key[1])
            for item in files
        ):
            raise HTTPException(status_code=404, detail={"code": "MEDIA_NOT_FOUND"})

        return access.guild, getattr(access.channel, "federation_delivery", None) == "proxy"

    if guild_history:
        history_guild, proxy_only = await authorize_guild_attachment()
        # Release the room fence before fetching or scanning remote bytes.
        await session.commit()
    else:
        conversation = await session.get(DMConversation, conversation_key)
        if (
            conversation is None
            or conversation.authority_domain == settings.domain
            or message_key[1] != attachment_key[1]
        ):
            raise HTTPException(status_code=404, detail={"code": "MEDIA_NOT_FOUND"})
        participant = await session.get(
            DMParticipant,
            (conversation.id, conversation.origin_domain, auth.user.id, auth.user.origin_domain),
        )
        if participant is None:
            raise HTTPException(status_code=404, detail={"code": "MEDIA_NOT_FOUND"})

    origin_domain = attachment_key[1]
    attachment_id = attachment_key[0]
    if await session.get(MediaTombstoneSource, (attachment_id, origin_domain)) is not None:
        raise HTTPException(status_code=404, detail={"code": "MEDIA_NOT_FOUND"})
    await reject_known_photodna_match(
        session,
        origin_domain=origin_domain,
        attachment_id=attachment_id,
    )
    try:
        authorization = await signed_request(
            session,
            settings,
            "GET",
            origin_domain,
            f"/_kaede/v1/media/{attachment_id}/{variant}/authorize",
            guild_context=guild_history,
            query={
                **({"guild_history": "true"} if guild_history else {}),
                "conversation_id": str(conversation_key[0]),
                "conversation_domain": conversation_key[1],
                "message_id": str(message_key[0]),
                "message_domain": message_key[1],
                "requester_id": str(auth.user.id),
                "requester_domain": auth.user.origin_domain,
            },
            request_timeout=10,
            max_response_bytes=4_096,
        )
    except FederationNetworkError as exc:
        raise HTTPException(
            status_code=503,
            detail={"code": "REMOTE_MEDIA_UNAVAILABLE"},
        ) from exc
    if authorization.status_code == 404:
        raise HTTPException(status_code=404, detail={"code": "MEDIA_NOT_FOUND"})
    if authorization.status_code != 204:
        raise HTTPException(status_code=503, detail={"code": "REMOTE_MEDIA_UNAVAILABLE"})
    history_uploader = remote_history_uploader(authorization.headers, origin_domain)
    if await session.get(RemoteMediaTombstone, (origin_domain, attachment_id)) is not None:
        raise HTTPException(status_code=404, detail={"code": "MEDIA_NOT_FOUND"})
    if guild_history and proxy_only:
        if authorization.headers.get("X-Kaede-Media-Encryption") == "e2ee":
            raise HTTPException(422, detail={"code": "REMOTE_MEDIA_REJECTED"})
        query = remote_media_federation_query(
            (conversation_key, message_key), (auth.user.id, auth.user.origin_domain)
        )
        if query is None:
            raise HTTPException(404, detail={"code": "MEDIA_NOT_FOUND"})
        query["guild_history"] = "true"
        async with remote_media_fetch_admission(
            redis,
            response_status,
            user_id=auth.user.id,
            user_domain=auth.user.origin_domain,
            origin_domain=origin_domain,
            settings=settings,
        ):
            result = await proxy_history_bytes(
                session, settings, origin_domain, attachment_id, variant, query
            )
        await authorize_guild_attachment()
        await session.scalar(
            select(
                func.pg_advisory_xact_lock(
                    func.hashtextextended("kaede-remote-media-cache-budget", 0)
                )
            )
        )
        await require_remote_media_binding_live(
            session,
            origin_domain=origin_domain,
            attachment_id=attachment_id,
            message_ref=message_key,
            conversation_ref=conversation_key,
            guild_history=True,
            local_domain=settings.domain,
        )
        if (
            await session.get(
                RemoteMediaTombstone, (origin_domain, attachment_id), populate_existing=True
            )
            is not None
            or await session.get(MediaTombstoneSource, attachment_key, populate_existing=True)
            is not None
        ):
            raise HTTPException(404, detail={"code": "MEDIA_NOT_FOUND"})
        await acquire_remote_photodna_lock(session, origin_domain, attachment_id)
        await reject_known_photodna_match(
            session, origin_domain=origin_domain, attachment_id=attachment_id
        )
        await session.commit()
        copy_rate_limit_headers(response_status, result)
        return result
    cached = await session.get(RemoteMediaCache, (origin_domain, attachment_id, variant))
    checked_at = datetime.now(UTC)
    if cached is not None and (cached.expires_at <= checked_at or cached.scan_status != "clean"):
        cached = None
    if cached is None:
        if guild_history and not (await effective_limits(session, history_guild)).media:
            raise HTTPException(403, detail={"code": "REMOTE_MEDIA_CACHE_DISABLED"})
        async with remote_media_cache_key_lock(redis, origin_domain, attachment_id, variant):
            cached = await session.get(
                RemoteMediaCache,
                (origin_domain, attachment_id, variant),
                populate_existing=True,
            )
            checked_at = datetime.now(UTC)
            if cached is not None and (
                cached.expires_at <= checked_at or cached.scan_status != "clean"
            ):
                cached = None
            if cached is None:
                async with remote_media_fetch_admission(
                    redis,
                    response_status,
                    user_id=auth.user.id,
                    user_domain=auth.user.origin_domain,
                    origin_domain=origin_domain,
                    settings=settings,
                ):
                    cached = await cache_remote_media(
                        session,
                        settings,
                        redis=redis,
                        origin_domain=origin_domain,
                        attachment_id=attachment_id,
                        variant=variant,
                        dm_history_scope=(conversation_key, message_key),
                        guild_context=guild_history,
                        requester=(auth.user.id, auth.user.origin_domain),
                        encrypted_transport=(
                            authorization.headers.get("X-Kaede-Media-Encryption") == "e2ee"
                        ),
                        snowflake=snowflake,
                        message_ref=message_key,
                        uploader_ref=history_uploader,
                    )
    if cached is None:
        raise RuntimeError("remote history media cache write did not converge")
    if guild_history:
        await authorize_guild_attachment()
    cached = await final_remote_cache_for_capability(
        session,
        guild_history=guild_history,
        origin_domain=origin_domain,
        attachment_id=attachment_id,
        variant=variant,
        local_domain=settings.domain,
        message_ref=message_key,
        conversation_ref=conversation_key,
    )
    cached.last_accessed_at = datetime.now(UTC)
    try:
        url = S3Storage(settings).presign(
            "GET",
            settings.media_remote_cache_bucket,
            cached.object_key,
            expires=PRIVATE_MEDIA_CAPABILITY_SECONDS,
        )
    except StorageError as exc:
        raise HTTPException(status_code=503, detail={"code": "MEDIA_STORAGE_UNAVAILABLE"}) from exc
    await session.commit()
    response = media_redirect_response(url)
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["Vary"] = "Authorization, Cookie"
    if capability_status == "renewable":
        # The caller may keep using the stale rendered URL: it is authenticated
        # and fully re-authorized above on every request. Content-Location also
        # exposes a newly short-lived, identically scoped path to clients that
        # choose to retain the renewal without adding another redirect hop.
        response.headers["Content-Location"] = history_media_path(
            settings,
            conversation_ref=conversation_key,
            guild_channel=guild_history,
            message_ref=message_key,
            attachment_ref=attachment_key,
            variant=variant,
        )
    copy_rate_limit_headers(response_status, response)
    return response
