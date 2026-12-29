from __future__ import annotations

from datetime import UTC, datetime, timedelta

import structlog
from fastapi import APIRouter, Depends, HTTPException, Query, Response
from redis.asyncio import Redis
from sqlalchemy import and_, delete, exists, func, or_, select, tuple_
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.account_deletion import router as account_deletion_router
from app.api.dependencies import (
    AuthenticatedUser,
    get_redis,
    get_session,
    get_snowflake,
    require_user,
)
from app.auth.account_status import account_is_banned
from app.auth.schemas import (
    GuildNavigationGuildItem,
    GuildNavigationUpdate,
    SettingsPatch,
)
from app.automod.service import evaluate_member_profile
from app.chat.events import guild_topic, publish_dispatch, user_topic
from app.chat.notification_policy import is_effective_guild_mention, is_guild_muted
from app.chat.payloads import status_payload, user_payload
from app.chat.permissions import get_permissions
from app.chat.presence_control import (
    apply_presence_control_patch,
    parse_presence_control,
    publish_committed_presence,
    resolve_effective_presence,
)
from app.chat.privacy import lock_dm_privacy
from app.chat.schemas import ProfilePatch, ReadStateUpdate
from app.core.guild_navigation import normalize_guild_navigation, parse_stored_guild_navigation
from app.core.permissions import Permission
from app.core.settings import Settings, get_settings
from app.core.snowflake import SnowflakeGenerator
from app.core.task_wake import enqueue_best_effort
from app.core.types import EntityRef, EntityReference, validate_entity_reference
from app.db.models import (
    Channel,
    DMConversation,
    DMParticipant,
    Guild,
    GuildMember,
    GuildNotificationSetting,
    GuildPrivacySetting,
    InboxDismissal,
    MemberRole,
    Message,
    MessageBookmark,
    MessageProjection,
    ReadState,
    Relationship,
    User,
    UserSettings,
)
from app.federation.relationships import queue_profile_updates
from app.federation.users import resolve_handle
from app.tasks import federation_deliver

router = APIRouter(prefix="/api/v1/users", tags=["users"])
router.include_router(account_deletion_router)
log = structlog.get_logger()


@router.get("/lookup")
async def lookup_user(
    handle: str,
    auth: AuthenticatedUser = Depends(require_user),
    session: AsyncSession = Depends(get_session),
    redis: Redis = Depends(get_redis),
    settings: Settings = Depends(get_settings),
) -> dict[str, object]:
    requester_key = f"{auth.user.origin_domain}:{auth.user.id}"
    return user_payload(await resolve_handle(session, settings, redis, requester_key, handle))


@router.get("/@me")
async def get_me(auth: AuthenticatedUser = Depends(require_user)) -> dict[str, object]:
    user = auth.user
    return {
        "id": str(user.id),
        "origin_domain": user.origin_domain,
        "username": user.username,
        "handle": f"{user.username}@{user.origin_domain}",
        "display_name": user.display_name,
        "avatar_hash": user.avatar_hash,
        "banner_hash": user.banner_hash,
        "bio": user.bio,
        **status_payload(user),
        "profile_version": str(user.profile_version),
        "email": user.email,
        "email_verified": user.email_verified_at is not None,
        "mfa_enabled": user.totp_secret_encrypted is not None,
        "age_assurance_state": getattr(user, "age_assurance_state", "unknown"),
    }


async def local_status_peer_ids(session: AsyncSession, user: User) -> list[int]:
    """Local direct-message peers who can receive this user's status."""
    domain = user.origin_domain
    conversations = (
        select(DMConversation.id, DMConversation.origin_domain)
        .join(
            DMParticipant,
            (DMParticipant.conversation_id == DMConversation.id)
            & (DMParticipant.conversation_domain == DMConversation.origin_domain),
        )
        .where(
            DMConversation.type == "direct",
            DMParticipant.user_id == user.id,
            DMParticipant.user_domain == domain,
        )
    )
    peer = DMParticipant.user_id
    blocked = exists().where(
        Relationship.type == "blocked",
        Relationship.user_domain == domain,
        Relationship.target_domain == domain,
        or_(
            (Relationship.user_id == user.id) & (Relationship.target_id == peer),
            (Relationship.user_id == peer) & (Relationship.target_id == user.id),
        ),
    )
    peers = (
        select(peer)
        .distinct()
        .where(
            DMParticipant.user_domain == domain,
            peer != user.id,
            tuple_(DMParticipant.conversation_id, DMParticipant.conversation_domain).in_(
                conversations
            ),
            ~blocked,
        )
    )
    return list(await session.scalars(peers))


@router.patch("/@me")
async def patch_me(
    payload: ProfilePatch,
    auth: AuthenticatedUser = Depends(require_user),
    session: AsyncSession = Depends(get_session),
    redis: Redis = Depends(get_redis),
    snowflake: SnowflakeGenerator = Depends(get_snowflake),
    settings: Settings = Depends(get_settings),
) -> dict[str, object]:
    user = await session.scalar(
        select(User)
        .where(
            User.id == auth.user.id,
            User.origin_domain == auth.user.origin_domain,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if user is None or account_is_banned(user):
        raise HTTPException(status_code=401, detail={"code": "AUTHENTICATION_REQUIRED"})
    values = payload.model_dump(exclude_unset=True)
    if "custom_status" in values and (
        "custom_status_duration_minutes" in values
        or not values["custom_status"]
        or (user.custom_status_expires_at and user.custom_status_expires_at <= datetime.now(UTC))
    ):
        minutes = values.pop("custom_status_duration_minutes", None)
        values["custom_status_expires_at"] = (
            datetime.now(UTC) + timedelta(minutes=minutes)
            if minutes and values["custom_status"]
            else None
        )
    if any(getattr(user, field) != value for field, value in values.items()):
        profile_rule_guild_refs: list[tuple[int, str]] = []
        if "display_name" in values:
            profile_rule_guild_refs = list(
                (
                    await session.execute(
                        select(Guild.id, Guild.origin_domain)
                        .join(
                            GuildMember,
                            (GuildMember.guild_id == Guild.id)
                            & (GuildMember.guild_domain == Guild.origin_domain),
                        )
                        .where(
                            Guild.origin_domain == settings.domain,
                            GuildMember.user_id == user.id,
                            GuildMember.user_domain == user.origin_domain,
                        )
                        .order_by(Guild.id)
                    )
                ).tuples()
            )
        status_changed = any(
            field in values and getattr(user, field) != values[field]
            for field in ("custom_status", "custom_status_expires_at")
        )
        peer_ids = await local_status_peer_ids(session, user) if status_changed else []
        for field, value in values.items():
            setattr(user, field, value)
        user.profile_version += 1
        destinations = await queue_profile_updates(session, settings, user)
        await session.commit()
        profile = user_payload(user)
        for viewer_id in (user.id, *peer_ids):
            await publish_dispatch(
                redis, user_topic(user.origin_domain, viewer_id), "USER_UPDATE", profile
            )
        for destination in destinations:
            await enqueue_best_effort(federation_deliver, destination)
        # Evaluate each authoritative guild in its own short guild-locked
        # transaction. Holding every guild row while changing a global profile
        # would create a large lock fan-out for well-connected accounts.
        for guild_id, guild_domain in profile_rule_guild_refs:
            guild = await session.scalar(
                select(Guild)
                .where(Guild.id == guild_id, Guild.origin_domain == guild_domain)
                .with_for_update()
            )
            if guild is None:
                await session.rollback()
                continue
            current_user = await session.get(
                User,
                (user.id, user.origin_domain),
                populate_existing=True,
            )
            if current_user is None:
                await session.rollback()
                continue
            automod_post_commit = await evaluate_member_profile(
                session,
                settings,
                snowflake,
                guild,
                current_user,
            )
            await session.commit()
            await automod_post_commit.publish(redis)
    return await get_me(auth)


async def load_settings(session: AsyncSession, auth: AuthenticatedUser) -> UserSettings:
    settings = await session.scalar(
        select(UserSettings).where(
            UserSettings.user_id == auth.user.id,
            UserSettings.user_domain == auth.user.origin_domain,
        )
    )
    if settings is None:
        raise HTTPException(status_code=500, detail={"code": "SETTINGS_MISSING"})
    return settings


def settings_payload(settings: UserSettings) -> dict[str, object]:
    effective_presence = resolve_effective_presence(settings.notification_settings)
    notification_settings = {
        key: value
        for key, value in settings.notification_settings.items()
        if key not in {"presence_preference", "presence_control"}
    }
    return {
        "locale": settings.locale,
        "theme": settings.theme,
        "dm_privacy": settings.dm_privacy,
        "default_guild_dms": bool(getattr(settings, "default_guild_dms", True)),
        "share_locale_with_bots": settings.share_locale_with_bots,
        "age_restricted_dm_commands_enabled": bool(
            getattr(settings, "age_restricted_dm_commands_enabled", False)
        ),
        "presence_preference": effective_presence.effective_status,
        "presence_state": effective_presence.to_payload(),
        "notification_settings": notification_settings,
    }


async def accessible_guild_navigation_refs(
    session: AsyncSession, auth: AuthenticatedUser
) -> list[tuple[int, str]]:
    rows = (
        await session.execute(
            select(Guild.id, Guild.origin_domain)
            .join(
                GuildMember,
                (GuildMember.guild_id == Guild.id)
                & (GuildMember.guild_domain == Guild.origin_domain),
            )
            .where(
                GuildMember.user_id == auth.user.id,
                GuildMember.user_domain == auth.user.origin_domain,
            )
            .order_by(func.lower(Guild.name), Guild.id, Guild.origin_domain)
        )
    ).all()
    return [(guild_id, guild_domain) for guild_id, guild_domain in rows]


@router.get("/@me/guild-navigation")
async def get_guild_navigation(
    auth: AuthenticatedUser = Depends(require_user),
    session: AsyncSession = Depends(get_session),
    settings: Settings = Depends(get_settings),
) -> dict[str, object]:
    account_settings = await load_settings(session, auth)
    accessible = await accessible_guild_navigation_refs(session, auth)
    return normalize_guild_navigation(
        parse_stored_guild_navigation(account_settings.guild_navigation),
        accessible,
        settings.domain,
    )


@router.put("/@me/guild-navigation")
async def put_guild_navigation(
    payload: GuildNavigationUpdate,
    auth: AuthenticatedUser = Depends(require_user),
    session: AsyncSession = Depends(get_session),
    redis: Redis = Depends(get_redis),
    settings: Settings = Depends(get_settings),
) -> dict[str, object]:
    account_settings = await session.scalar(
        select(UserSettings)
        .where(
            UserSettings.user_id == auth.user.id,
            UserSettings.user_domain == auth.user.origin_domain,
        )
        .with_for_update()
    )
    if account_settings is None:
        raise HTTPException(status_code=500, detail={"code": "SETTINGS_MISSING"})
    accessible = await accessible_guild_navigation_refs(session, auth)
    accessible_set = {f"{guild_id}@{domain}" for guild_id, domain in accessible}
    requested: list[str] = []
    for item in payload.items:
        refs = (item.guild,) if isinstance(item, GuildNavigationGuildItem) else item.guilds
        for raw in refs:
            guild_id, domain = raw.resolve(settings.domain)
            requested.append(f"{guild_id}@{domain}")
    if len(requested) != len(set(requested)):
        raise HTTPException(status_code=422, detail={"code": "GUILD_NAVIGATION_DUPLICATE_GUILD"})
    if not set(requested).issubset(accessible_set):
        raise HTTPException(status_code=409, detail={"code": "GUILD_NAVIGATION_GUILD_UNAVAILABLE"})
    rendered = normalize_guild_navigation(payload, accessible, settings.domain)
    account_settings.guild_navigation = rendered
    await session.commit()
    try:
        await publish_dispatch(
            redis,
            user_topic(auth.user.origin_domain, auth.user.id),
            "GUILD_NAVIGATION_UPDATE",
            rendered,
        )
    except Exception:
        # The durable account layout is already committed. Other clients can
        # recover it on their next navigation refresh even if realtime fanout
        # is temporarily unavailable.
        log.exception(
            "guild_navigation_dispatch_failed",
            user_id=str(auth.user.id),
            user_domain=auth.user.origin_domain,
        )
    return rendered


@router.get("/@me/settings")
async def get_user_settings(
    auth: AuthenticatedUser = Depends(require_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, object]:
    return settings_payload(await load_settings(session, auth))


@router.patch("/@me/settings")
async def patch_user_settings(
    payload: SettingsPatch,
    auth: AuthenticatedUser = Depends(require_user),
    session: AsyncSession = Depends(get_session),
    redis: Redis = Depends(get_redis),
) -> dict[str, object]:
    settings = await session.scalar(
        select(UserSettings)
        .where(
            UserSettings.user_id == auth.user.id,
            UserSettings.user_domain == auth.user.origin_domain,
        )
        .with_for_update()
    )
    if settings is None:
        raise HTTPException(status_code=500, detail={"code": "SETTINGS_MISSING"})
    if payload.model_fields_set & {
        "dm_privacy",
        "default_guild_dms",
        "apply_default_guild_dms_to_existing",
    }:
        await lock_dm_privacy(session, auth.user)
    previous_default_guild_dms = bool(getattr(settings, "default_guild_dms", True))
    changes = payload.model_dump(exclude_unset=True, exclude={"expected_presence_schedules"})
    apply_default_guild_dms = changes.pop("apply_default_guild_dms_to_existing", None)
    presence_preference = changes.pop("presence_preference", None)
    presence_duration_provided = "presence_duration_minutes" in changes
    presence_duration_minutes = changes.pop("presence_duration_minutes", None)
    presence_reset_override = bool(changes.pop("presence_reset_override", False))
    presence_skip_active_schedule = changes.pop("presence_skip_active_schedule", False)
    presence_timezone = changes.pop("presence_timezone", None)
    presence_schedules = changes.pop("presence_schedules", None)
    expected_schedules = payload.expected_presence_schedules
    if expected_schedules is not None and [rule.model_dump() for rule in expected_schedules] != [
        rule.to_dict() for rule in parse_presence_control(settings.notification_settings).schedules
    ]:
        raise HTTPException(status_code=409, detail={"code": "PRESENCE_SCHEDULES_CHANGED"})
    presence_changed = any(
        (
            presence_preference is not None,
            presence_duration_provided,
            presence_reset_override,
            presence_skip_active_schedule,
            presence_timezone is not None,
            presence_schedules is not None,
        )
    )
    notification_settings = changes.pop("notification_settings", None)
    for field, value in changes.items():
        setattr(settings, field, value)
    guild_privacy_dispatches: list[dict[str, object]] = []
    if apply_default_guild_dms is True:
        overridden_rows = (
            await session.execute(
                select(
                    GuildPrivacySetting.guild_id,
                    GuildPrivacySetting.guild_domain,
                )
                .where(
                    GuildPrivacySetting.user_id == auth.user.id,
                    GuildPrivacySetting.user_domain == auth.user.origin_domain,
                )
                .order_by(
                    GuildPrivacySetting.guild_domain,
                    GuildPrivacySetting.guild_id,
                )
            )
        ).all()
        if overridden_rows:
            await session.execute(
                delete(GuildPrivacySetting).where(
                    GuildPrivacySetting.user_id == auth.user.id,
                    GuildPrivacySetting.user_domain == auth.user.origin_domain,
                )
            )
            effective_default = bool(getattr(settings, "default_guild_dms", True))
            guild_privacy_dispatches = [
                {
                    "guild_id": str(guild_id),
                    "guild_domain": guild_domain,
                    "allow_direct_messages": effective_default,
                }
                for guild_id, guild_domain in overridden_rows
            ]
    elif (
        apply_default_guild_dms is False
        and bool(getattr(settings, "default_guild_dms", True)) != previous_default_guild_dms
    ):
        existing_overrides = {
            (guild_id, guild_domain)
            for guild_id, guild_domain in (
                await session.execute(
                    select(
                        GuildPrivacySetting.guild_id,
                        GuildPrivacySetting.guild_domain,
                    ).where(
                        GuildPrivacySetting.user_id == auth.user.id,
                        GuildPrivacySetting.user_domain == auth.user.origin_domain,
                    )
                )
            ).all()
        }
        member_guilds = (
            await session.execute(
                select(GuildMember.guild_id, GuildMember.guild_domain)
                .where(
                    GuildMember.user_id == auth.user.id,
                    GuildMember.user_domain == auth.user.origin_domain,
                )
                .order_by(GuildMember.guild_domain, GuildMember.guild_id)
                .with_for_update()
            )
        ).all()
        for guild_id, guild_domain in member_guilds:
            if (guild_id, guild_domain) in existing_overrides:
                continue
            session.add(
                GuildPrivacySetting(
                    user_id=auth.user.id,
                    user_domain=auth.user.origin_domain,
                    user_is_local=True,
                    guild_id=guild_id,
                    guild_domain=guild_domain,
                    allow_direct_messages=previous_default_guild_dms,
                )
            )
            guild_privacy_dispatches.append(
                {
                    "guild_id": str(guild_id),
                    "guild_domain": guild_domain,
                    "allow_direct_messages": previous_default_guild_dms,
                }
            )
    if notification_settings is not None:
        # Presence is an account-level preference. Generic notification updates
        # must not erase a concurrent presence selection or schedule made by another client.
        merged_notification_settings = dict(notification_settings)
        merged_notification_settings.pop("presence_preference", None)
        merged_notification_settings.pop("presence_control", None)
        for reserved_key in ("presence_preference", "presence_control"):
            existing_value = settings.notification_settings.get(reserved_key)
            if existing_value is not None:
                merged_notification_settings[reserved_key] = existing_value
        settings.notification_settings = merged_notification_settings
    presence_topics: list[str] = []
    if presence_changed:
        updated_notification_settings, _ = apply_presence_control_patch(
            settings.notification_settings,
            presence_preference=presence_preference,
            presence_duration_minutes=presence_duration_minutes,
            presence_duration_provided=presence_duration_provided,
            presence_reset_override=presence_reset_override,
            presence_skip_active_schedule=presence_skip_active_schedule,
            presence_timezone=presence_timezone,
            presence_schedules=presence_schedules,
        )
        settings.notification_settings = updated_notification_settings
        guild_refs = (
            await session.execute(
                select(GuildMember.guild_id, GuildMember.guild_domain).where(
                    GuildMember.user_id == auth.user.id,
                    GuildMember.user_domain == auth.user.origin_domain,
                )
            )
        ).all()
        presence_topics = [
            user_topic(auth.user.origin_domain, auth.user.id),
            *(guild_topic(domain, guild_id) for guild_id, domain in guild_refs),
        ]
    await session.commit()
    if presence_changed:
        await publish_committed_presence(redis, session, auth.user, presence_topics)
    if guild_privacy_dispatches:
        topic = user_topic(auth.user.origin_domain, auth.user.id)
        for dispatch_payload in guild_privacy_dispatches:
            await publish_dispatch(
                redis,
                topic,
                "GUILD_PRIVACY_SETTINGS_UPDATE",
                dispatch_payload,
            )
    return settings_payload(settings)


@router.get("/@me/read-states")
async def list_read_states(
    auth: AuthenticatedUser = Depends(require_user),
    session: AsyncSession = Depends(get_session),
    redis: Redis = Depends(get_redis),
) -> list[dict[str, object]]:
    guild_access = exists().where(
        GuildMember.guild_id == Channel.guild_id,
        GuildMember.guild_domain == Channel.guild_domain,
        GuildMember.user_id == auth.user.id,
        GuildMember.user_domain == auth.user.origin_domain,
    )
    dm_access = exists().where(
        DMParticipant.conversation_id == Channel.id,
        DMParticipant.conversation_domain == Channel.origin_domain,
        DMParticipant.user_id == auth.user.id,
        DMParticipant.user_domain == auth.user.origin_domain,
    )
    channels = list(
        await session.scalars(
            select(Channel)
            .where(
                Channel.unavailable.is_(False),
                Channel.dm_successor_id.is_(None),
                or_(guild_access, dm_access),
            )
            .order_by(Channel.id)
        )
    )
    guild_refs = {
        (channel.guild_id, channel.guild_domain)
        for channel in channels
        if channel.guild_id is not None and channel.guild_domain is not None
    }
    guilds = (
        list(
            await session.scalars(
                select(Guild).where(tuple_(Guild.id, Guild.origin_domain).in_(guild_refs))
            )
        )
        if guild_refs
        else []
    )
    guild_by_ref = {(guild.id, guild.origin_domain): guild for guild in guilds}
    history_access: dict[tuple[int, str], bool] = {}
    visible_channels: list[Channel] = []
    for channel in channels:
        if channel.guild_id is None or channel.guild_domain is None:
            visible_channels.append(channel)
            history_access[(channel.id, channel.origin_domain)] = True
            continue
        guild = guild_by_ref.get((channel.guild_id, channel.guild_domain))
        if guild is None:
            continue
        permissions = await get_permissions(session, redis, guild, auth.user, channel=channel)
        if permissions & Permission.VIEW_CHANNEL:
            visible_channels.append(channel)
            history_access[(channel.id, channel.origin_domain)] = bool(
                permissions & Permission.READ_MESSAGE_HISTORY
            )
    channels = visible_channels
    now = datetime.now(UTC)
    muted_guilds = {
        (row.guild_id, row.guild_domain)
        for row in await session.scalars(
            select(GuildNotificationSetting).where(
                GuildNotificationSetting.user_id == auth.user.id,
                GuildNotificationSetting.user_domain == auth.user.origin_domain,
                GuildNotificationSetting.muted.is_(True),
                or_(
                    GuildNotificationSetting.mute_expires_at.is_(None),
                    GuildNotificationSetting.mute_expires_at > now,
                ),
            )
        )
        if is_guild_muted(
            bool(getattr(row, "muted", False)),
            getattr(row, "mute_expires_at", None),
            now=now,
        )
    }
    states = list(
        await session.scalars(
            select(ReadState).where(
                ReadState.user_id == auth.user.id,
                ReadState.user_domain == auth.user.origin_domain,
            )
        )
    )
    by_channel = {(state.channel_id, state.channel_domain): state for state in states}
    channel_refs = [(channel.id, channel.origin_domain) for channel in channels]
    unread_counts = (
        {
            (channel_id, channel_domain): int(count)
            for channel_id, channel_domain, count in (
                await session.execute(
                    select(
                        Message.channel_id,
                        Message.channel_domain,
                        func.count(Message.id),
                    )
                    .outerjoin(
                        ReadState,
                        and_(
                            ReadState.user_id == auth.user.id,
                            ReadState.user_domain == auth.user.origin_domain,
                            ReadState.channel_id == Message.channel_id,
                            ReadState.channel_domain == Message.channel_domain,
                        ),
                    )
                    .where(
                        tuple_(Message.channel_id, Message.channel_domain).in_(channel_refs),
                        or_(
                            ReadState.last_message_id.is_(None),
                            tuple_(Message.id, Message.origin_domain)
                            > tuple_(ReadState.last_message_id, ReadState.last_message_domain),
                        ),
                    )
                    .group_by(Message.channel_id, Message.channel_domain)
                )
            ).tuples()
        }
        if channel_refs
        else {}
    )
    first_unread = {}
    if channel_refs:
        rows = await session.execute(
            select(
                Message.channel_id,
                Message.channel_domain,
                Message.id,
                Message.origin_domain,
                Message.created_at,
            )
            .outerjoin(
                ReadState,
                and_(
                    ReadState.user_id == auth.user.id,
                    ReadState.user_domain == auth.user.origin_domain,
                    ReadState.channel_id == Message.channel_id,
                    ReadState.channel_domain == Message.channel_domain,
                ),
            )
            .where(
                tuple_(Message.channel_id, Message.channel_domain).in_(channel_refs),
                or_(
                    ReadState.last_message_id.is_(None),
                    tuple_(Message.id, Message.origin_domain)
                    > tuple_(ReadState.last_message_id, ReadState.last_message_domain),
                ),
            )
            .distinct(Message.channel_id, Message.channel_domain)
            .order_by(Message.channel_id, Message.channel_domain, Message.id, Message.origin_domain)
        )
        first_unread = {(row[0], row[1]): (str(row[2]), row[3], row[4].isoformat()) for row in rows}
    keys = [f"channel:last_message:{channel.origin_domain}:{channel.id}" for channel in channels]
    cached = await redis.mget(keys) if keys else []
    result: list[dict[str, object]] = []
    for channel, cached_last in zip(channels, cached, strict=True):
        state = by_channel.get((channel.id, channel.origin_domain))
        unread_count = unread_counts.get((channel.id, channel.origin_domain), 0)
        latest: EntityReference | None = None
        if cached_last is not None:
            try:
                parsed = validate_entity_reference(cached_last)
                latest = EntityReference(parsed.id, parsed.domain or channel.origin_domain)
            except ValueError:
                await redis.delete(f"channel:last_message:{channel.origin_domain}:{channel.id}")
        if latest is None and channel.last_message_id is not None:
            latest = EntityReference(channel.last_message_id, channel.last_message_domain)
        read = (
            EntityReference(state.last_message_id, state.last_message_domain)
            if state is not None and state.last_message_id is not None
            else None
        )
        result.append(
            {
                "channel_id": str(channel.id),
                "channel_domain": channel.origin_domain,
                "channel_name": channel.name,
                "can_read_history": history_access.get((channel.id, channel.origin_domain), False),
                "muted": (channel.guild_id, channel.guild_domain) in muted_guilds,
                "guild_id": str(channel.guild_id) if channel.guild_id is not None else None,
                "guild_domain": channel.guild_domain,
                "last_message_id": str(latest.id) if latest is not None else None,
                "last_message_domain": latest.domain if latest is not None else None,
                "first_unread_message_id": first_unread.get(
                    (channel.id, channel.origin_domain), (None, None)
                )[0],
                "first_unread_message_domain": first_unread.get(
                    (channel.id, channel.origin_domain), (None, None)
                )[1],
                "first_unread_at": first_unread.get(
                    (channel.id, channel.origin_domain), (None, None, None)
                )[2],
                "read_message_id": str(read.id) if read is not None else None,
                "read_message_domain": read.domain if read is not None else None,
                "read_version": state.read_version if state is not None else 0,
                "mention_count": state.mention_count if state is not None else 0,
                "unread_count": unread_count,
                "unread": unread_count > 0,
            }
        )
    return result


@router.get("/@me/inbox/mentions")
async def inbox_mentions(
    before: EntityRef | None = None,
    guild: EntityRef | None = None,
    include_everyone: bool = True,
    include_roles: bool = True,
    limit: int = Query(default=50, ge=1, le=100),
    auth: AuthenticatedUser = Depends(require_user),
    session: AsyncSession = Depends(get_session),
    redis: Redis = Depends(get_redis),
    settings: Settings = Depends(get_settings),
) -> list[dict[str, object]]:
    states = await list_read_states(auth, session, redis)
    visible = {}
    for state in states:
        if guild is not None and (state["guild_id"], state["guild_domain"]) != (
            str(guild.id),
            guild.domain,
        ):
            continue
        if not state.get("can_read_history"):
            continue
        reference = EntityReference(int(str(state["channel_id"])), str(state["channel_domain"]))
        visible[(reference.id, reference.domain)] = state
    if not visible:
        return []
    dismissed = exists().where(
        InboxDismissal.user_id == auth.user.id,
        InboxDismissal.user_domain == auth.user.origin_domain,
        InboxDismissal.message_id == Message.id,
        InboxDismissal.message_domain == Message.origin_domain,
    )
    statement = (
        select(Message)
        .join(
            MessageProjection,
            and_(
                MessageProjection.message_id == Message.id,
                MessageProjection.message_domain == Message.origin_domain,
            ),
        )
        .where(
            tuple_(Message.channel_id, Message.channel_domain).in_(visible),
            MessageProjection.mention_user_refs.contains(
                [{"id": str(auth.user.id), "origin_domain": auth.user.origin_domain}]
            ),
            Message.created_at >= datetime.now(UTC) - timedelta(days=7),
            Message.deleted_at.is_(None),
            tuple_(Message.author_id, Message.author_domain)
            != (auth.user.id, auth.user.origin_domain),
            ~dismissed,
        )
    )
    if before is not None:
        statement = statement.where(
            tuple_(Message.id, Message.origin_domain) < (before.id, before.domain)
        )
    if not include_everyone:
        statement = statement.where(Message.mention_everyone.is_(False))
    if not include_roles:
        statement = statement.where(Message.mention_role_refs == [])
    messages = list(
        await session.scalars(
            statement.order_by(Message.id.desc(), Message.origin_domain.desc()).limit(limit)
        )
    )
    if messages and hasattr(session, "execute"):
        visible_guild_refs = {
            (int(str(state["guild_id"])), str(state["guild_domain"]))
            for state in visible.values()
            if state.get("guild_id") is not None and state.get("guild_domain") is not None
        }
        suppressed_prefs: dict[tuple[int, str], GuildNotificationSetting] = {}
        if visible_guild_refs:
            pref_rows = (
                await session.execute(
                    select(GuildNotificationSetting).where(
                        GuildNotificationSetting.user_id == auth.user.id,
                        GuildNotificationSetting.user_domain == auth.user.origin_domain,
                        tuple_(
                            GuildNotificationSetting.guild_id,
                            GuildNotificationSetting.guild_domain,
                        ).in_(visible_guild_refs),
                        or_(
                            GuildNotificationSetting.suppress_everyone.is_(True),
                            GuildNotificationSetting.suppress_roles.is_(True),
                        ),
                    )
                )
            ).all()
            suppressed_prefs = {(row[0].guild_id, row[0].guild_domain): row[0] for row in pref_rows}
        if suppressed_prefs:
            msg_refs = [(msg.id, msg.origin_domain) for msg in messages]
            direct_refs_by_msg = {
                (mid, mdom): direct_refs
                for mid, mdom, direct_refs in (
                    await session.execute(
                        select(
                            MessageProjection.message_id,
                            MessageProjection.message_domain,
                            MessageProjection.direct_mention_user_refs,
                        ).where(
                            tuple_(
                                MessageProjection.message_id,
                                MessageProjection.message_domain,
                            ).in_(msg_refs)
                        )
                    )
                ).all()
            }
            role_suppressed_guilds = {
                gref for gref, pref in suppressed_prefs.items() if bool(pref.suppress_roles)
            }
            roles_by_guild: dict[tuple[int, str], set[tuple[int, str]]] = {}
            if role_suppressed_guilds:
                for gid, gdom, rid, rdom in (
                    await session.execute(
                        select(
                            MemberRole.guild_id,
                            MemberRole.guild_domain,
                            MemberRole.role_id,
                            MemberRole.role_domain,
                        ).where(
                            MemberRole.user_id == auth.user.id,
                            MemberRole.user_domain == auth.user.origin_domain,
                            tuple_(MemberRole.guild_id, MemberRole.guild_domain).in_(
                                role_suppressed_guilds
                            ),
                        )
                    )
                ).all():
                    roles_by_guild.setdefault((gid, gdom), set()).add((rid, rdom))
            filtered_messages: list[Message] = []
            for message in messages:
                state = visible[(message.channel_id, message.channel_domain)]
                raw_gid = state.get("guild_id")
                raw_gdom = state.get("guild_domain")
                if raw_gid is None or raw_gdom is None:
                    filtered_messages.append(message)
                    continue
                gref = (int(str(raw_gid)), str(raw_gdom))
                pref = suppressed_prefs.get(gref)
                if pref is None:
                    filtered_messages.append(message)
                    continue
                direct_refs = direct_refs_by_msg.get((message.id, message.origin_domain))
                ref_author: tuple[int, str] | None = None
                if (
                    direct_refs is None
                    and getattr(message, "referenced_message_id", None) is not None
                    and getattr(message, "referenced_message_domain", None) is not None
                ):
                    ref_row = (
                        await session.execute(
                            select(Message.author_id, Message.author_domain).where(
                                Message.id == message.referenced_message_id,
                                Message.origin_domain == message.referenced_message_domain,
                            )
                        )
                    ).first()
                    if ref_row is not None:
                        ref_author = (int(ref_row[0]), str(ref_row[1]))
                if is_effective_guild_mention(
                    message,
                    user_id=auth.user.id,
                    user_domain=auth.user.origin_domain,
                    suppress_everyone=bool(pref.suppress_everyone),
                    suppress_roles=bool(pref.suppress_roles),
                    direct_mention_user_refs=direct_refs,
                    referenced_author_ref=ref_author,
                    user_role_refs=roles_by_guild.get(gref, set()),
                ):
                    filtered_messages.append(message)
            messages = filtered_messages
    return [
        {
            **visible[(message.channel_id, message.channel_domain)],
            "message_id": str(message.id),
            "message_domain": message.origin_domain,
            "created_at": message.created_at.isoformat(),
        }
        for message in messages
    ]


@router.post("/@me/inbox/dismiss", status_code=204)
async def dismiss_inbox_mention(
    payload: ReadStateUpdate,
    auth: AuthenticatedUser = Depends(require_user),
    session: AsyncSession = Depends(get_session),
    redis: Redis = Depends(get_redis),
    settings: Settings = Depends(get_settings),
) -> Response:
    # Only a message that actually mentions this account can create a dismissal.
    message = await session.scalar(
        select(MessageProjection).where(
            MessageProjection.message_id == payload.message_id.id,
            MessageProjection.message_domain == payload.message_id.domain,
            MessageProjection.mention_user_refs.contains(
                [{"id": str(auth.user.id), "origin_domain": auth.user.origin_domain}]
            ),
        )
    )
    if message is None:
        raise HTTPException(status_code=404, detail="Mention not found")
    from app.chat.channel_access import load_channel_access

    access = await load_channel_access(
        session, settings, auth.user, EntityReference(message.channel_id, message.channel_domain)
    )
    if access.guild is not None:
        permissions = await get_permissions(
            session, redis, access.guild, auth.user, channel=access.channel
        )
        required = Permission.VIEW_CHANNEL | Permission.READ_MESSAGE_HISTORY
        if permissions & required != required:
            raise HTTPException(status_code=404, detail="Mention not found")
    await session.execute(
        pg_insert(InboxDismissal)
        .values(
            user_id=auth.user.id,
            user_domain=auth.user.origin_domain,
            user_is_local=True,
            message_id=message.message_id,
            message_domain=message.message_domain,
        )
        .on_conflict_do_nothing()
    )
    await session.commit()
    await publish_dispatch(
        redis,
        user_topic(auth.user.origin_domain, auth.user.id),
        "INBOX_MENTION_DISMISS",
        {"message_id": str(message.message_id), "message_domain": message.message_domain},
    )
    return Response(status_code=204)


@router.get("/@me/inbox/bookmarks")
async def inbox_bookmarks(
    before: EntityRef | None = None,
    limit: int = Query(default=50, ge=1, le=100),
    auth: AuthenticatedUser = Depends(require_user),
    session: AsyncSession = Depends(get_session),
    redis: Redis = Depends(get_redis),
) -> list[dict[str, object]]:
    states = await list_read_states(auth, session, redis)
    visible = {
        (int(str(state["channel_id"])), str(state["channel_domain"])): state
        for state in states
        if state.get("can_read_history")
    }
    if not visible:
        return []
    statement = (
        select(Message)
        .join(
            MessageBookmark,
            and_(
                MessageBookmark.message_id == Message.id,
                MessageBookmark.message_domain == Message.origin_domain,
            ),
        )
        .join(
            Channel,
            and_(Channel.id == Message.channel_id, Channel.origin_domain == Message.channel_domain),
        )
        .where(
            Message.id >= Channel.created_floor_id,
            MessageBookmark.user_id == auth.user.id,
            MessageBookmark.user_domain == auth.user.origin_domain,
            Message.deleted_at.is_(None),
            tuple_(Message.channel_id, Message.channel_domain).in_(visible),
        )
    )
    if before is not None:
        cursor = await session.get(
            MessageBookmark, (auth.user.id, auth.user.origin_domain, before.id, before.domain)
        )
        if cursor is None:
            raise HTTPException(
                status_code=400, detail="Bookmark cursor expired. Refresh the inbox."
            )
        statement = statement.where(
            tuple_(MessageBookmark.saved_at, Message.id, Message.origin_domain)
            < (cursor.saved_at, before.id, before.domain)
        )
    messages = await session.scalars(
        statement.order_by(
            MessageBookmark.saved_at.desc(), Message.id.desc(), Message.origin_domain.desc()
        ).limit(limit)
    )
    return [
        {
            **visible[(message.channel_id, message.channel_domain)],
            "message_id": str(message.id),
            "message_domain": message.origin_domain,
            "created_at": message.created_at.isoformat(),
        }
        for message in messages
    ]


@router.get("/@me/inbox/bookmarks/{message_ref}")
async def bookmark_status(
    message_ref: EntityRef,
    auth: AuthenticatedUser = Depends(require_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, bool]:
    bookmark = await session.get(
        MessageBookmark, (auth.user.id, auth.user.origin_domain, message_ref.id, message_ref.domain)
    )
    return {"bookmarked": bookmark is not None}


@router.put("/@me/inbox/bookmarks/{message_ref}", status_code=204)
async def save_bookmark(
    message_ref: EntityRef,
    auth: AuthenticatedUser = Depends(require_user),
    session: AsyncSession = Depends(get_session),
    redis: Redis = Depends(get_redis),
    settings: Settings = Depends(get_settings),
) -> Response:
    from app.chat.channel_access import load_channel_access

    message = await session.get(Message, (message_ref.id, message_ref.domain))
    if message is None or message.deleted_at is not None:
        raise HTTPException(status_code=404, detail="Message not found")
    access = await load_channel_access(
        session, settings, auth.user, EntityReference(message.channel_id, message.channel_domain)
    )
    if message.id < access.channel.created_floor_id:
        raise HTTPException(status_code=404, detail="Message not found")
    if access.guild is not None:
        permissions = await get_permissions(
            session, redis, access.guild, auth.user, channel=access.channel
        )
        required = Permission.VIEW_CHANNEL | Permission.READ_MESSAGE_HISTORY
        if permissions & required != required:
            raise HTTPException(status_code=404, detail="Message not found")
    await session.execute(
        pg_insert(MessageBookmark)
        .values(
            user_id=auth.user.id,
            user_domain=auth.user.origin_domain,
            user_is_local=True,
            message_id=message.id,
            message_domain=message.origin_domain,
        )
        .on_conflict_do_nothing()
    )
    await session.commit()
    return Response(status_code=204)


@router.delete("/@me/inbox/bookmarks/{message_ref}", status_code=204)
async def remove_bookmark(
    message_ref: EntityRef,
    auth: AuthenticatedUser = Depends(require_user),
    session: AsyncSession = Depends(get_session),
) -> Response:
    await session.execute(
        delete(MessageBookmark).where(
            MessageBookmark.user_id == auth.user.id,
            MessageBookmark.user_domain == auth.user.origin_domain,
            MessageBookmark.message_id == message_ref.id,
            MessageBookmark.message_domain == message_ref.domain,
        )
    )
    await session.commit()
    return Response(status_code=204)
