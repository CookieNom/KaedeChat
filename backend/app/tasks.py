from __future__ import annotations

import asyncio
import hashlib
import json
import os
from collections.abc import Awaitable
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import httpx
import structlog
from redis.asyncio import Redis
from sqlalchemy import and_, case, delete, exists, func, or_, select, text, true, tuple_, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased
from sqlalchemy.sql.dml import Delete
from taskiq import TaskiqEvents, TaskiqState

from app.bots.interaction_dispatch import drain_interaction_create_dispatch_outbox
from app.bots.interaction_events import (
    drain_interaction_dispatch_outbox,
    publish_interaction_response_event,
    purge_expired_interaction_response_streams,
    queue_interaction_response_event,
    wake_interaction_dispatch_outbox,
)
from app.bots.target_discovery import (
    expire_foreign_user_installation_leases,
    recover_incomplete_application_runtime_targets,
    wake_application_target_deliveries,
)
from app.chat.e2ee_membership import publish_e2ee_policy_updates
from app.chat.events import guild_topic, publish_dispatch, user_topic
from app.chat.expression_events import (
    publish_guild_emojis_update,
    publish_guild_soundboard_sounds_update,
    publish_guild_stickers_update,
)
from app.chat.guild_revision import (
    federation_channel_state,
    guild_authority_owner,
    queue_guild_mutation,
    wake_queued_guild_federation,
)
from app.chat.message_flags import MESSAGE_FLAG_SUPPRESS_NOTIFICATIONS
from app.chat.notification_policy import is_effective_guild_mention, is_guild_muted
from app.chat.payloads import (
    channel_payload,
    dm_channel_payload,
    guild_payload,
    render_message_payload,
    user_payload,
)
from app.chat.permissions import get_permissions
from app.chat.postcommit import publish_committed_dispatches
from app.chat.presence import decode_presence_state, publish_cached_presence
from app.chat.presence_control import (
    PRESENCE_TRANSITIONS_SEEDED_KEY,
    notifications_suppressed_by_presence,
    process_due_presence_transitions,
    seed_presence_transitions,
)
from app.core.cache_warmup import warm_identify_cache
from app.core.capacity import imports_paused, scratch_paused, search_paused
from app.core.credential_file import read_credential
from app.core.logging import configure_logging
from app.core.metrics import observed_job
from app.core.permissions import Permission
from app.core.settings import Settings, get_settings
from app.core.snowflake import SnowflakeGenerator, WorkerLease
from app.core.task_wake import enqueue_best_effort
from app.core.task_worker import WorkerBroker, WorkerMiddleware
from app.core.transport import broker_client
from app.core.types import EntityRef
from app.core.worker_roles import WorkerRouting
from app.db.bot_models import (
    BotInteraction,
    BotInteractionPoll,
    BotInteractionResponse,
    FederatedInteractionAdmissionGrant,
    FederatedInteractionAttachmentGrant,
    FederatedInteractionResponseLocator,
    InteractionCreateDispatchOutbox,
    InteractionDispatchOutbox,
)
from app.db.models import (
    Attachment,
    AuditLogEntry,
    AuthEvent,
    Ban,
    Channel,
    DMConversation,
    DMParticipant,
    FederatedHistoryMessage,
    FederationEvent,
    Guild,
    GuildEvent,
    GuildHistoryImport,
    GuildInstanceBan,
    GuildMember,
    GuildNotificationSetting,
    Instance,
    MediaTombstoneSource,
    MemberRole,
    Message,
    MessageProjection,
    OneTimeToken,
    Poll,
    PushDevice,
    PushRelayDelivery,
    PushRelaySubscription,
    PushWakeOutbox,
    ReadState,
    Relationship,
    RemoteMediaTombstone,
    Session,
    ThreadMember,
    User,
    UserSettings,
)
from app.db.partitions import ensure_message_partitions
from app.db.schema_compatibility import assert_schema_compatible
from app.db.session import create_engine_and_sessionmaker
from app.email.outbox import cleanup_email_outbox, drain_email_outbox
from app.federation.delivery import (
    cleanup_federation_retention,
    drain_destination,
    due_destinations,
    expire_stale_outbox,
    rearm_failed_media_delete_outbox,
)
from app.federation.dm_storage import (
    dm_authority_history_available,
    dm_history_metadata,
    sweep_federated_dm_replica_cache,
)
from app.federation.guild_media_deletions import (
    repair_guild_media_delete_request_acks,
    rotate_guild_media_delete_requests,
)
from app.federation.guilds import (
    purge_orphaned_replicated_guilds,
    purge_stale_remote_guild_membership_intents,
    replicated_guild_sync_candidates,
    synchronize_guild,
)
from app.federation.history import (
    cleanup_history_transfers,
    purge_ineligible_federated_history,
    request_and_import_history,
    user_facing_history_error,
)
from app.federation.network import FederationNetworkError, ensure_peer, normalize_domain
from app.federation.presence import fanout_presence
from app.federation.replica_storage import (
    purge_orphaned_remote_instances,
    purge_orphaned_remote_users,
)
from app.federation.terminal_rooms import (
    repair_terminal_room_delivery_acks,
    rotate_terminal_room_deletions,
)
from app.federation.users import (
    discover_profile_by_ref_capability,
    refresh_remote_user,
    refresh_remote_user_by_ref,
    unresolved_profile_peer_candidates,
    unresolved_profile_refresh_candidates,
)
from app.media.asset_invalidation import (
    TerminalAssetInvalidation,
    invalidate_terminal_asset_binding,
    invalidate_terminal_digest_binding_batch,
)
from app.media.digest_revocation import (
    TERMINAL_ATTACHMENT_STATUSES,
    try_lock_asset_digest,
    valid_content_digest,
)
from app.media.jobs import (
    RenderInput,
    enforce_remote_cache_limit,
    process_attachment_record,
    purge_local_attachment,
    purge_remote_attachment_cache,
    retention_sweep,
    sweep_orphan_uploads,
    sweep_staging_objects,
)
from app.media.payloads import attachment_payload, attachment_update_payload
from app.media.processing import IMAGE_PIPELINE_VERSION
from app.media.service import discard_attachment
from app.media.tombstones import (
    lock_media_tombstone_ref,
    queue_media_delete_tombstone,
    queue_terminal_attachment_tombstone,
    terminal_attachment_refs_for_messages,
)
from app.media.video_queue import work_one
from app.push.client import send_relay_wake
from app.push.presentation import relationship_alerts_enabled
from app.push.relay import (
    PUSH_WAKE_TTL_SECONDS,
    decrypt_provider_token,
    decrypt_wake_secret,
    stable_wake_identifier,
    wake_mac,
)
from app.push.service import (
    active_push_session,
    decrypt_device_token,
    fcm_client,
    relay_apns_client,
    relay_fcm_client,
)
from app.push.sync import PushSyncEvent, discard_push_sync, issue_push_sync, load_push_sync
from app.scheduled_events.service import advance_scheduled_event_lifecycle
from app.search.meili import (
    SearchUnavailable,
    process_search_outbox,
    purge_index_for_encryption_transition,
    reconcile_search_index_state,
    seed_search_backfill,
)
from app.tracker.outbox import drain_tracker_dispatch_outbox
from app.voice.background import replicate_room
from app.voice.cleanup import cleanup_orphaned_dm_rooms
from app.voice.rooms import parse_room_name
from app.voice.stage_lifecycle import advance_stage_instance_lifecycle
from app.voice.state import call_recipient_is_ringing

configure_logging(os.environ.get("KAEDE_LOG_LEVEL", "INFO"))
log = structlog.get_logger()
broker_url = os.environ.get("KAEDE_DRAGONFLY_URL")
if "KAEDE_DRAGONFLY_URL_FILE" in os.environ:
    if broker_url is not None:
        raise RuntimeError("conflicting Taskiq Dragonfly URL sources")
    broker_url = read_credential("KAEDE_DRAGONFLY_URL_FILE", os.environ["KAEDE_DRAGONFLY_URL_FILE"])
if not broker_url:
    raise RuntimeError("KAEDE_DRAGONFLY_URL is required for Taskiq")
_drain = os.environ.get("KAEDE_WORKER_DRAIN_LEGACY", "false").lower()
if _drain not in {"true", "false"}:
    raise RuntimeError("KAEDE_WORKER_DRAIN_LEGACY must be true or false")
_routing = WorkerRouting.resolve(
    os.environ.get("KAEDE_TASK_ROUTES", "legacy"),
    os.getenv("KAEDE_TASK_ENABLED_ROLES"),
    os.getenv("KAEDE_WORKER_ROLES"),
    _drain == "true",
)
broker = WorkerBroker(
    url=broker_url, routing=_routing, xread_count=8, unacknowledged_batch_size=8
).with_middlewares(WorkerMiddleware(default_retry_count=5))

_worker_snowflake_redis: Redis | None = None
_worker_snowflake: SnowflakeGenerator | None = None
_video_loop: asyncio.Task[None] | None = None


async def worker_ready() -> bool:
    if _worker_snowflake is None or (_video_loop is not None and _video_loop.done()):
        return False
    try:
        await _worker_snowflake.assert_ready()
    except RuntimeError:
        return False
    return True


broker.ready_check = worker_ready


@broker.on_event(TaskiqEvents.WORKER_STARTUP)
async def acquire_worker_snowflake(_state: TaskiqState) -> None:
    """Lease one collision-safe Snowflake worker for this Taskiq process."""

    global _worker_snowflake, _worker_snowflake_redis, _video_loop
    settings = get_settings()
    engine, _ = create_engine_and_sessionmaker(settings.database_url.get_secret_value())
    try:
        await assert_schema_compatible(engine)
    finally:
        await engine.dispose()
    redis = broker_client(settings.dragonfly_url.get_secret_value(), decode_responses=True)
    try:
        lease = await WorkerLease.acquire_with_retry(redis)
    except BaseException:
        await redis.aclose()
        raise
    _worker_snowflake_redis = redis
    _worker_snowflake = SnowflakeGenerator(lease)
    _worker_snowflake.start_heartbeat()
    if settings.media_video_encode_slots and "video" in _routing.roles:
        _video_loop = asyncio.create_task(_video_worker(settings))


@broker.on_event(TaskiqEvents.WORKER_SHUTDOWN)
async def release_worker_snowflake(_state: TaskiqState) -> None:
    global _worker_snowflake, _worker_snowflake_redis, _video_loop
    if _video_loop is not None:
        _video_loop.cancel()
        await asyncio.gather(_video_loop, return_exceptions=True)
        _video_loop = None
    snowflake, redis = _worker_snowflake, _worker_snowflake_redis
    _worker_snowflake = None
    _worker_snowflake_redis = None
    if snowflake is not None:
        await snowflake.close()
    if redis is not None:
        await redis.aclose()


THREAD_TYPES = frozenset({10, 11, 12})
THREAD_FLAG_PINNED = 1 << 1

SET_LATEST_MESSAGE_SCRIPT = """
local current = redis.call('GET', KEYS[1])
if current then
    local separator = string.find(current, '@', 1, true)
    if separator then
        local current_id = string.sub(current, 1, separator - 1)
        local current_domain = string.sub(current, separator + 1)
        local incoming_id = ARGV[1]
        local newer = string.len(incoming_id) > string.len(current_id)
            or (string.len(incoming_id) == string.len(current_id) and incoming_id > current_id)
            or (incoming_id == current_id and ARGV[2] > current_domain)
        if not newer then return current end
    end
end
local rendered = ARGV[1] .. '@' .. ARGV[2]
redis.call('SET', KEYS[1], rendered)
return rendered
"""

HISTORY_RETRY_KEY = "federation:history:retry"
HISTORY_STATUS_KEY_PREFIX = "federation:history:status"
# A terminal safety-policy result must not create a hot retry loop. Rechecking
# after a long interval lets an operator's later configuration change recover
# even if no new guild event happens to wake this member-specific import.
HISTORY_TERMINAL_RECHECK_MS = 30 * 24 * 60 * 60 * 1_000
HISTORY_STATUS_TTL_SECONDS = 35 * 24 * 60 * 60
HISTORY_ENQUEUED_RETRY_MS = 5 * 60 * 1_000


def history_status_key(user_domain: str, user_id: int) -> str:
    return f"{HISTORY_STATUS_KEY_PREFIX}:{user_domain}:{user_id}"


@broker.task(task_name="profile.expire_statuses", schedule=[{"cron": "* * * * *"}])
@observed_job("profile.expire_statuses")
async def expire_custom_statuses() -> int:
    from app.federation.relationships import queue_profile_updates

    settings = get_settings()
    engine, sessionmaker = create_engine_and_sessionmaker(settings.database_url.get_secret_value())
    redis = broker_client(settings.dragonfly_url.get_secret_value(), decode_responses=True)
    try:
        async with sessionmaker() as session:
            users = list(
                await session.scalars(
                    select(User)
                    .where(User.is_local, User.custom_status_expires_at <= datetime.now(UTC))
                    .order_by(User.custom_status_expires_at)
                    .limit(100)
                    .with_for_update(skip_locked=True)
                )
            )
            destinations: set[str] = set()
            for user in users:
                user.custom_status = None
                user.custom_status_expires_at = None
                user.profile_version += 1
                destinations.update(await queue_profile_updates(session, settings, user))
            await session.commit()
            for user in users:
                await publish_dispatch(
                    redis,
                    user_topic(user.origin_domain, user.id),
                    "USER_UPDATE",
                    user_payload(user),
                )
            for destination in destinations:
                await enqueue_best_effort(federation_deliver, destination)
            return len(users)
    finally:
        await redis.aclose()
        await engine.dispose()


@broker.task(task_name="presence.schedule_sweep", schedule=[{"cron": "* * * * *"}])
@observed_job("presence.schedule_sweep")
async def presence_schedule_sweep() -> int:
    """Advance due timed statuses and recurring presence schedules."""

    settings = get_settings()
    engine, sessionmaker = create_engine_and_sessionmaker(settings.database_url.get_secret_value())
    redis = broker_client(settings.dragonfly_url.get_secret_value(), decode_responses=True)
    try:
        if not await redis.exists(PRESENCE_TRANSITIONS_SEEDED_KEY):
            await seed_presence_transitions(redis, sessionmaker)
        return await process_due_presence_transitions(redis, sessionmaker)
    finally:
        await redis.aclose()
        await engine.dispose()


@broker.task(task_name="voice.call_room_gc", schedule=[{"cron": "*/5 * * * *"}])
@observed_job("voice.call_room_gc")
async def voice_call_room_gc() -> int:
    settings = get_settings()
    if not settings.voice_enabled:
        return 0
    redis = broker_client(settings.dragonfly_url.get_secret_value(), decode_responses=True)
    try:
        return await cleanup_orphaned_dm_rooms(redis, settings)
    finally:
        await redis.aclose()


@broker.task(task_name="voice.replicate_room", retry_on_error=True, max_retries=3)
@observed_job("voice.replicate_room")
async def voice_replicate_room(room: str) -> int:
    """Immediately copy an authoritative guild or DM room snapshot to homes."""

    settings = get_settings()
    kind, _, _ = parse_room_name(room)
    if not settings.voice_enabled or kind not in {"g", "d"}:
        return 0
    engine, sessionmaker = create_engine_and_sessionmaker(settings.database_url.get_secret_value())
    redis = broker_client(settings.dragonfly_url.get_secret_value(), decode_responses=True)
    try:
        return await replicate_room(redis, sessionmaker, settings, room)
    finally:
        await redis.aclose()
        await engine.dispose()


@broker.task(task_name="federation.presence_fanout", retry_on_error=True, max_retries=2)
@observed_job("federation.presence_fanout")
async def federation_presence_fanout(
    user_id: int,
    user_domain: str,
    status: str,
    generation: int,
) -> int:
    """Sign ephemeral presence inside the worker's federation trust boundary."""

    settings = get_settings()
    user_domain = normalize_domain(user_domain)
    if (
        user_domain != settings.domain
        or status not in {"online", "idle", "dnd", "offline"}
        or not 0 <= user_id <= (1 << 63) - 1
        or generation <= 0
    ):
        return 0
    engine, sessionmaker = create_engine_and_sessionmaker(settings.database_url.get_secret_value())
    redis = broker_client(settings.dragonfly_url.get_secret_value(), decode_responses=True)
    try:
        current_generation = await redis.get(f"presence:generation:{user_domain}:{user_id}")
        if current_generation is None or int(current_generation) != generation:
            return 0
        raw_state = await redis.get(f"presence:{user_domain}:{user_id}")
        projection = presence_fanout_projection(raw_state, status, generation)
        if projection is None:
            return 0
        async with sessionmaker() as session:
            user = await session.get(User, (user_id, user_domain))
            if user is None or not user.is_local:
                return 0
            local_friends = list(
                await session.scalars(
                    select(Relationship.user_id).where(
                        Relationship.user_domain == settings.domain,
                        Relationship.target_id == user.id,
                        Relationship.target_domain == user.origin_domain,
                        Relationship.type == "friend",
                    )
                )
            )
        await publish_cached_presence(
            redis, user, [user_topic(settings.domain, friend_id) for friend_id in local_friends]
        )
        activities, since, afk = projection
        await fanout_presence(
            sessionmaker,
            settings,
            user,
            status,
            activities=activities,
            since=since,
            afk=afk,
        )
        return 1
    finally:
        await redis.aclose()
        await engine.dispose()


def presence_fanout_state_is_current(
    raw_state: str | bytes | None,
    status: str,
    generation: int,
) -> bool:
    return presence_fanout_projection(raw_state, status, generation) is not None


def presence_fanout_projection(
    raw_state: str | bytes | None,
    status: str,
    generation: int,
) -> tuple[list[dict[str, object]], int | None, bool] | None:
    if raw_state is None:
        return ([], None, False) if status == "offline" else None
    decoded = decode_presence_state(raw_state)
    if decoded is None:
        return None
    stored_status, stored_generation, activities, since, afk = decoded
    visible_status = "offline" if stored_status == "invisible" else stored_status
    if stored_generation != generation or visible_status != status:
        return None
    if visible_status == "offline":
        return [], None, False
    return activities, since, afk


async def project_message_record(
    session: AsyncSession,
    redis: Redis,
    settings: Settings,
    message_id: int,
    message_domain: str,
) -> int:
    from app.api.channels import lock_message_delete_access
    from app.chat.channel_access import ChannelAccess

    channel: Channel | None = None
    guild: Guild | None = None
    message = await session.get(Message, (message_id, message_domain))
    if message is not None:
        channel = await session.get(Channel, (message.channel_id, message.channel_domain))
        if channel is not None:
            guild = (
                await session.get(Guild, (channel.guild_id, channel.guild_domain))
                if channel.guild_id is not None and channel.guild_domain is not None
                else None
            )
            await lock_message_delete_access(
                session, settings, ChannelAccess(channel=channel, guild=guild, participants=[])
            )
        # Match deletion's message-before-projection order.
        # ponytail: one message per transaction bounds sweep throughput; restore
        # batching only with ordered message-before-projection row locks.
        message = await session.get(
            Message, (message_id, message_domain), with_for_update=True, populate_existing=True
        )
    projection = await session.scalar(
        select(MessageProjection)
        .where(
            MessageProjection.message_id == message_id,
            MessageProjection.message_domain == message_domain,
        )
        .with_for_update()
    )
    if projection is None or projection.processed_at is not None:
        await session.rollback()
        return 0
    projections = [projection]
    messages: list[tuple[MessageProjection, Message]] = []
    if message is not None and message.deleted_at is None:
        messages.append((projection, message))
    now = datetime.now(UTC)
    if not messages:
        for pending in projections:
            pending.processed_at = now
        await session.commit()
        return 0
    latest = max(messages, key=lambda item: (item[1].id, item[1].origin_domain))[1]
    await session.execute(
        update(Channel)
        .where(
            Channel.id == projection.channel_id,
            Channel.origin_domain == projection.channel_domain,
            Channel.last_message_id.is_(None)
            | (
                tuple_(Channel.last_message_id, Channel.last_message_domain)
                < (latest.id, latest.origin_domain)
            ),
        )
        .values(
            last_message_id=latest.id,
            last_message_domain=latest.origin_domain,
            updated_at=func.now(),
        )
    )
    mention_states: list[tuple[int, int | None, str | None, int, int]] = []
    for pending, message in messages:
        seen: set[int] = set()
        candidate_user_ids: list[int] = []
        for reference in pending.mention_user_refs[:5_000]:
            try:
                user_id = int(reference["id"])
                domain = str(reference["origin_domain"])
            except (KeyError, TypeError, ValueError):
                continue
            if (
                domain != settings.domain
                or user_id in seen
                or (user_id, domain) == (message.author_id, message.author_domain)
            ):
                continue
            seen.add(user_id)
            candidate_user_ids.append(user_id)

        if guild is not None and candidate_user_ids:
            guild_prefs = {
                pref.user_id: pref
                for pref in await session.scalars(
                    select(GuildNotificationSetting).where(
                        GuildNotificationSetting.user_id.in_(candidate_user_ids),
                        GuildNotificationSetting.user_domain == settings.domain,
                        GuildNotificationSetting.guild_id == guild.id,
                        GuildNotificationSetting.guild_domain == guild.origin_domain,
                    )
                )
            }
            if any(
                bool(pref.suppress_everyone) or bool(pref.suppress_roles)
                for pref in guild_prefs.values()
            ):
                direct_refs = getattr(pending, "direct_mention_user_refs", None)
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
                roles_by_user: dict[int, set[tuple[int, str]]] = {}
                if any(bool(pref.suppress_roles) for pref in guild_prefs.values()) and getattr(
                    message, "mention_role_refs", None
                ):
                    for uid, rid, rdom in (
                        await session.execute(
                            select(
                                MemberRole.user_id,
                                MemberRole.role_id,
                                MemberRole.role_domain,
                            ).where(
                                MemberRole.guild_id == guild.id,
                                MemberRole.guild_domain == guild.origin_domain,
                                MemberRole.user_domain == settings.domain,
                                MemberRole.user_id.in_(candidate_user_ids),
                            )
                        )
                    ).all():
                        roles_by_user.setdefault(int(uid), set()).add((int(rid), str(rdom)))
                filtered_user_ids: list[int] = []
                for user_id in candidate_user_ids:
                    pref = guild_prefs.get(user_id)
                    if pref is None or (
                        not bool(pref.suppress_everyone) and not bool(pref.suppress_roles)
                    ):
                        filtered_user_ids.append(user_id)
                        continue
                    if is_effective_guild_mention(
                        message,
                        user_id=user_id,
                        user_domain=settings.domain,
                        suppress_everyone=bool(pref.suppress_everyone),
                        suppress_roles=bool(pref.suppress_roles),
                        direct_mention_user_refs=direct_refs,
                        mention_user_refs=pending.mention_user_refs,
                        referenced_author_ref=ref_author,
                        user_role_refs=roles_by_user.get(user_id, set()),
                    ):
                        filtered_user_ids.append(user_id)
                candidate_user_ids = filtered_user_ids

        for user_id in candidate_user_ids:
            statement = pg_insert(ReadState).values(
                user_id=user_id,
                user_domain=settings.domain,
                user_is_local=True,
                channel_id=pending.channel_id,
                channel_domain=pending.channel_domain,
                last_message_id=None,
                last_message_domain=None,
                mention_count=1,
            )
            unread = ReadState.last_message_id.is_(None) | (
                tuple_(ReadState.last_message_id, ReadState.last_message_domain)
                < (message.id, message.origin_domain)
            )
            row = (
                await session.execute(
                    statement.on_conflict_do_update(
                        index_elements=[
                            "user_id",
                            "user_domain",
                            "channel_id",
                            "channel_domain",
                        ],
                        set_={
                            "mention_count": case(
                                (unread, ReadState.mention_count + 1),
                                else_=ReadState.mention_count,
                            ),
                            "updated_at": func.now(),
                        },
                    ).returning(
                        ReadState.user_id,
                        ReadState.last_message_id,
                        ReadState.last_message_domain,
                        ReadState.mention_count,
                        ReadState.read_version,
                    )
                )
            ).one()
            mention_states.append((row[0], row[1], row[2], row[3], row[4]))
    for pending in projections:
        pending.processed_at = now
    await session.commit()
    await cast(
        Awaitable[object],
        redis.eval(
            SET_LATEST_MESSAGE_SCRIPT,
            1,
            f"channel:last_message:{projection.channel_domain}:{projection.channel_id}",
            str(latest.id),
            latest.origin_domain,
        ),
    )
    for (
        user_id,
        last_message_id,
        last_message_domain,
        mention_count,
        read_version,
    ) in mention_states:
        await publish_dispatch(
            redis,
            user_topic(settings.domain, user_id),
            "READ_STATE_UPDATE",
            {
                "channel_id": str(projection.channel_id),
                "channel_domain": projection.channel_domain,
                "last_message_id": (str(last_message_id) if last_message_id is not None else None),
                "last_message_domain": last_message_domain,
                "mention_count": mention_count,
                "read_version": read_version,
                "unread": last_message_id is None
                or (last_message_id, last_message_domain or "") < (latest.id, latest.origin_domain),
            },
        )
    if settings.push_enabled or settings.push_relay_enabled:
        for _, message in messages:
            await enqueue_best_effort(
                mobile_push_message,
                message.id,
                message.origin_domain,
                0,
            )
    return len(mention_states)


@broker.task(task_name="mobile.push_message", retry_on_error=True, max_retries=4)
@observed_job("mobile.push_message")
async def mobile_push_message(
    message_id: int,
    message_domain: str,
    after_user_id: int = 0,
) -> int:
    """Deliver one bounded page of native push notifications.

    The task is deliberately paged so enabling all-message notifications in a
    large guild never turns one message projection into an unbounded worker
    transaction. Each continuation advances a local-user snowflake cursor.
    """

    settings = get_settings()
    if not (settings.push_enabled or settings.push_relay_enabled):
        return 0
    message_domain = normalize_domain(message_domain)
    if not 0 <= message_id <= (1 << 63) - 1 or not 0 <= after_user_id <= (1 << 63) - 1:
        raise ValueError("invalid push message identity")

    engine, sessionmaker = create_engine_and_sessionmaker(settings.database_url.get_secret_value())
    redis = broker_client(settings.dragonfly_url.get_secret_value(), decode_responses=True)
    delivered = 0
    next_cursor: int | None = None
    invalid_device_ids: list[str] = []
    try:
        async with sessionmaker() as session:
            message = await session.get(Message, (message_id, message_domain))
            if (
                message is None
                or message.deleted_at is not None
                or (int(getattr(message, "flags", 0) or 0) & MESSAGE_FLAG_SUPPRESS_NOTIFICATIONS)
            ):
                return 0
            channel = await session.get(Channel, (message.channel_id, message.channel_domain))
            author = await session.get(User, (message.author_id, message.author_domain))
            if channel is None or author is None:
                return 0

            if channel.type == 1:
                candidate_statement = (
                    select(User.id)
                    .join(
                        DMParticipant,
                        (DMParticipant.user_id == User.id)
                        & (DMParticipant.user_domain == User.origin_domain),
                    )
                    .join(
                        PushDevice,
                        (PushDevice.user_id == User.id)
                        & (PushDevice.user_domain == User.origin_domain),
                    )
                    .where(
                        DMParticipant.conversation_id == channel.id,
                        DMParticipant.conversation_domain == channel.origin_domain,
                        User.origin_domain == settings.domain,
                        User.id > after_user_id,
                        PushDevice.enabled.is_(True),
                        active_push_session(),
                    )
                )
                if message.author_domain == settings.domain:
                    candidate_statement = candidate_statement.where(User.id != message.author_id)
                guild = None
            elif channel.guild_id is not None and channel.guild_domain is not None:
                guild = await session.get(Guild, (channel.guild_id, channel.guild_domain))
                if guild is None or guild.unavailable:
                    return 0
                candidate_statement = (
                    select(User.id)
                    .join(
                        GuildMember,
                        (GuildMember.user_id == User.id)
                        & (GuildMember.user_domain == User.origin_domain),
                    )
                    .join(
                        PushDevice,
                        (PushDevice.user_id == User.id)
                        & (PushDevice.user_domain == User.origin_domain),
                    )
                    .where(
                        GuildMember.guild_id == guild.id,
                        GuildMember.guild_domain == guild.origin_domain,
                        User.origin_domain == settings.domain,
                        User.id > after_user_id,
                        PushDevice.enabled.is_(True),
                        active_push_session(),
                    )
                )
                if message.author_domain == settings.domain:
                    candidate_statement = candidate_statement.where(User.id != message.author_id)
            else:
                return 0

            candidate_ids = list(
                await session.scalars(candidate_statement.distinct().order_by(User.id).limit(251))
            )
            if len(candidate_ids) > 250:
                next_cursor = candidate_ids[249]
                candidate_ids = candidate_ids[:250]
            if not candidate_ids:
                return 0

            mentioned = {
                int(item["id"])
                for item in message.mention_user_refs
                if item.get("origin_domain") == settings.domain
                and str(item.get("id", "")).isdigit()
            }
            devices_to_notify: list[tuple[PushDevice, str, int]] = []

            users = {
                user.id: user
                for user in await session.scalars(
                    select(User).where(
                        User.id.in_(candidate_ids),
                        User.origin_domain == settings.domain,
                    )
                )
            }
            user_preferences = {
                item.user_id: item
                for item in await session.scalars(
                    select(UserSettings).where(
                        UserSettings.user_id.in_(candidate_ids),
                        UserSettings.user_domain == settings.domain,
                    )
                )
            }
            devices_by_user: dict[int, list[PushDevice]] = {}
            for device in await session.scalars(
                select(PushDevice).where(
                    PushDevice.user_id.in_(candidate_ids),
                    PushDevice.user_domain == settings.domain,
                    PushDevice.enabled.is_(True),
                    active_push_session(),
                )
            ):
                devices_by_user.setdefault(device.user_id, []).append(device)
            guild_preferences: dict[int, GuildNotificationSetting] = {}
            thread_preferences: dict[int, ThreadMember] = {}
            direct_mention_refs: list[dict[str, Any]] | None = None
            referenced_author_ref: tuple[int, str] | None = None
            member_roles_by_user: dict[int, set[tuple[int, str]]] = {}
            if guild is not None:
                guild_preferences = {
                    item.user_id: item
                    for item in await session.scalars(
                        select(GuildNotificationSetting).where(
                            GuildNotificationSetting.user_id.in_(candidate_ids),
                            GuildNotificationSetting.user_domain == settings.domain,
                            GuildNotificationSetting.guild_id == guild.id,
                            GuildNotificationSetting.guild_domain == guild.origin_domain,
                        )
                    )
                }
                if channel.type in {10, 11, 12}:
                    thread_preferences = {
                        item.user_id: item
                        for item in await session.scalars(
                            select(ThreadMember).where(
                                ThreadMember.thread_id == channel.id,
                                ThreadMember.thread_domain == channel.origin_domain,
                                ThreadMember.user_id.in_(candidate_ids),
                                ThreadMember.user_domain == settings.domain,
                            )
                        )
                    }
                if mentioned:
                    projection = await session.get(
                        MessageProjection, (message.id, message.origin_domain)
                    )
                    if projection is not None:
                        direct_mention_refs = projection.direct_mention_user_refs
                    if (
                        direct_mention_refs is None
                        and message.referenced_message_id is not None
                        and message.referenced_message_domain is not None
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
                            referenced_author_ref = (int(ref_row[0]), str(ref_row[1]))
                    if message.mention_role_refs:
                        mentioned_candidates = [uid for uid in candidate_ids if uid in mentioned]
                        if mentioned_candidates:
                            for uid, rid, rdom in (
                                await session.execute(
                                    select(
                                        MemberRole.user_id,
                                        MemberRole.role_id,
                                        MemberRole.role_domain,
                                    ).where(
                                        MemberRole.guild_id == guild.id,
                                        MemberRole.guild_domain == guild.origin_domain,
                                        MemberRole.user_domain == settings.domain,
                                        MemberRole.user_id.in_(mentioned_candidates),
                                    )
                                )
                            ).all():
                                member_roles_by_user.setdefault(int(uid), set()).add(
                                    (int(rid), str(rdom))
                                )

            now = datetime.now(UTC)
            for user_id in candidate_ids:
                user = users.get(user_id)
                if user is None:
                    continue
                user_settings = user_preferences.get(user_id)
                notification_settings = (
                    user_settings.notification_settings if user_settings is not None else {}
                )
                if notifications_suppressed_by_presence(notification_settings):
                    continue

                if guild is None:
                    if not bool(notification_settings.get("direct_messages", True)):
                        continue
                    android_channel = "kaede_dms"
                else:
                    preference = guild_preferences.get(user_id)
                    if preference is not None:
                        if is_guild_muted(
                            bool(preference.muted), preference.mute_expires_at, now=now
                        ):
                            continue
                        if not bool(preference.mobile_push):
                            continue
                    permissions = await get_permissions(
                        session,
                        redis,
                        guild,
                        user,
                        channel=channel,
                    )
                    if not permissions & Permission.VIEW_CHANNEL:
                        continue
                    is_mention = user_id in mentioned and is_effective_guild_mention(
                        message,
                        user_id=user_id,
                        user_domain=settings.domain,
                        suppress_everyone=(
                            bool(preference.suppress_everyone) if preference is not None else False
                        ),
                        suppress_roles=(
                            bool(preference.suppress_roles) if preference is not None else False
                        ),
                        direct_mention_user_refs=direct_mention_refs,
                        referenced_author_ref=referenced_author_ref,
                        user_role_refs=member_roles_by_user.get(user_id, set()),
                    )
                    level = preference.level if preference is not None else "mentions"
                    thread_preference = thread_preferences.get(user_id)
                    if (
                        channel.type in {10, 11, 12}
                        and thread_preference is None
                        and not is_mention
                    ):
                        # Guild-wide "all" applies to channels, while thread
                        # reply pushes are subscription/member scoped. A direct
                        # mention may still notify a visible non-member.
                        continue
                    if (
                        thread_preference is not None
                        and thread_preference.notification_level != "inherit"
                    ):
                        level = thread_preference.notification_level
                    if level == "none" or (level == "mentions" and not is_mention):
                        continue
                    if is_mention and not bool(notification_settings.get("mentions", True)):
                        continue
                    android_channel = "kaede_mentions" if is_mention else "kaede_guilds"

                for device in devices_by_user.get(user_id, []):
                    devices_to_notify.append(
                        (
                            device,
                            {
                                "kaede_dms": "direct_message",
                                "kaede_mentions": "mention",
                                "kaede_guilds": "guild_message",
                            }[android_channel],
                            user_id,
                        )
                    )

            # Relay wakes enter a durable home outbox before any external
            # request. Provider tokens never enter this instance.
            event_message_id = message.id
            event_message_domain = message.origin_domain
            direct_notifications: list[tuple[PushDevice, str, int]] = []
            for device, notification_kind, user_id in devices_to_notify:
                if device.transport != "relay":
                    # A home can switch from its legacy/custom FCM transport to
                    # the relay without immediately deleting old registrations.
                    # Ignore those registrations unless direct delivery remains
                    # configured; otherwise a missing Firebase credential would
                    # turn an ordinary message projection into a failed job.
                    if settings.push_enabled:
                        direct_notifications.append((device, notification_kind, user_id))
                    continue
                event_token = await issue_push_sync(
                    redis,
                    PushSyncEvent(
                        session_id=cast(str, device.session_id),
                        device_id=device.id,
                        user_id=user_id,
                        user_domain=settings.domain,
                        message_id=event_message_id,
                        message_domain=event_message_domain,
                        kind=notification_kind,
                    ),
                )
                inserted = await session.scalar(
                    pg_insert(PushWakeOutbox)
                    .values(
                        request_id=stable_wake_identifier(
                            settings,
                            purpose="request",
                            device_id=device.id,
                            message_id=event_message_id,
                            message_domain=event_message_domain,
                            kind=notification_kind,
                        ),
                        device_id=device.id,
                        message_id=event_message_id,
                        message_domain=event_message_domain,
                        kind=notification_kind,
                        event_token=event_token,
                        delivery_id=stable_wake_identifier(
                            settings,
                            purpose="delivery",
                            device_id=device.id,
                            message_id=event_message_id,
                            message_domain=event_message_domain,
                            kind=notification_kind,
                        ),
                        expires_at=datetime.now(UTC) + timedelta(seconds=PUSH_WAKE_TTL_SECONDS),
                    )
                    .on_conflict_do_nothing(
                        index_elements=[
                            PushWakeOutbox.device_id,
                            PushWakeOutbox.message_id,
                            PushWakeOutbox.message_domain,
                            PushWakeOutbox.kind,
                        ]
                    )
                    .returning(PushWakeOutbox.request_id)
                )
                if inserted is None:
                    await discard_push_sync(redis, event_token)
            await session.commit()
            if any(device.transport == "relay" for device, _, _ in devices_to_notify):
                await enqueue_best_effort(push_relay_outbox_sweep)

            # Direct/custom-FCM delivery is retained for separately signed
            # community clients. It is intentionally not the official path.
            if direct_notifications:
                client = fcm_client(settings)
            for device, notification_kind, user_id in direct_notifications:
                event_token = await issue_push_sync(
                    redis,
                    PushSyncEvent(
                        session_id=cast(str, device.session_id),
                        device_id=device.id,
                        user_id=user_id,
                        user_domain=settings.domain,
                        message_id=event_message_id,
                        message_domain=event_message_domain,
                        kind=notification_kind,
                    ),
                )
                try:
                    result = await client.send_sync(
                        decrypt_device_token(device, settings),
                        event_token=event_token,
                        platform=device.platform,
                    )
                except httpx.HTTPError:
                    await discard_push_sync(redis, event_token)
                    continue
                if result.delivered:
                    delivered += 1
                else:
                    await discard_push_sync(redis, event_token)
                    if result.token_invalid:
                        invalid_device_ids.append(device.id)

            if invalid_device_ids:
                await session.execute(
                    update(PushDevice)
                    .where(PushDevice.id.in_(invalid_device_ids))
                    .values(enabled=False, updated_at=func.now())
                )
                await session.commit()
    finally:
        await redis.aclose()
        await engine.dispose()

    if next_cursor is not None:
        await enqueue_best_effort(
            mobile_push_message,
            message_id,
            message_domain,
            next_cursor,
        )
    return delivered


@broker.task(task_name="mobile.push_activity")
@observed_job("mobile.push_activity")
async def mobile_push_activity(
    user_id: int,
    user_domain: str,
    event_id: int,
    event_domain: str,
    kind: str,
    title: str,
    body: str,
    event_ref: str,
    channel_ref: str | None = None,
) -> int:
    """Deliver one server-authored, content-free wake for non-message activity."""

    settings = get_settings()
    if not (settings.push_enabled or settings.push_relay_enabled):
        return 0
    if kind not in {"call", "moderation", "relationship"}:
        raise ValueError("unsupported activity push kind")
    user_domain = normalize_domain(user_domain)
    event_domain = normalize_domain(event_domain)
    if user_domain != settings.domain or not 0 <= user_id <= (1 << 63) - 1:
        return 0
    if not 0 <= event_id <= (1 << 63) - 1:
        raise ValueError("invalid activity event identity")

    engine, sessionmaker = create_engine_and_sessionmaker(settings.database_url.get_secret_value())
    redis = broker_client(settings.dragonfly_url.get_secret_value(), decode_responses=True)
    delivered = 0
    invalid_device_ids: list[str] = []
    try:
        async with sessionmaker() as session:
            user_settings = await session.get(UserSettings, (user_id, user_domain))
            preferences = user_settings.notification_settings if user_settings else {}
            if notifications_suppressed_by_presence(preferences) or (
                kind == "relationship" and not relationship_alerts_enabled(preferences)
            ):
                return 0
            if kind == "call" and not await call_recipient_is_ringing(
                redis, event_id, event_domain, channel_ref, f"{user_id}@{user_domain}"
            ):
                return 0
            devices = list(
                await session.scalars(
                    select(PushDevice).where(
                        PushDevice.user_id == user_id,
                        PushDevice.user_domain == user_domain,
                        PushDevice.enabled.is_(True),
                        active_push_session(),
                    )
                )
            )
            now = datetime.now(UTC)
            direct: list[PushDevice] = []
            for device in devices:
                if device.transport != "relay":
                    if settings.push_enabled:
                        direct.append(device)
                    continue
                token = await issue_push_sync(
                    redis,
                    PushSyncEvent(
                        session_id=cast(str, device.session_id),
                        device_id=device.id,
                        user_id=user_id,
                        user_domain=user_domain,
                        message_id=event_id,
                        message_domain=event_domain,
                        kind=kind,
                        title=title[:160],
                        body=body[:500],
                        channel_ref=channel_ref,
                        event_ref=event_ref[:286],
                        sent_at=now.isoformat(),
                    ),
                )
                inserted = await session.scalar(
                    pg_insert(PushWakeOutbox)
                    .values(
                        request_id=stable_wake_identifier(
                            settings,
                            purpose="request",
                            device_id=device.id,
                            message_id=event_id,
                            message_domain=event_domain,
                            kind=kind,
                        ),
                        device_id=device.id,
                        message_id=event_id,
                        message_domain=event_domain,
                        kind=kind,
                        event_token=token,
                        delivery_id=stable_wake_identifier(
                            settings,
                            purpose="delivery",
                            device_id=device.id,
                            message_id=event_id,
                            message_domain=event_domain,
                            kind=kind,
                        ),
                        expires_at=now + timedelta(seconds=PUSH_WAKE_TTL_SECONDS),
                    )
                    .on_conflict_do_nothing(
                        index_elements=[
                            PushWakeOutbox.device_id,
                            PushWakeOutbox.message_id,
                            PushWakeOutbox.message_domain,
                            PushWakeOutbox.kind,
                        ]
                    )
                    .returning(PushWakeOutbox.request_id)
                )
                if inserted is None:
                    await discard_push_sync(redis, token)
            await session.commit()
            if any(device.transport == "relay" for device in devices):
                await enqueue_best_effort(push_relay_outbox_sweep)

            if direct:
                client = fcm_client(settings)
            for device in direct:
                token = await issue_push_sync(
                    redis,
                    PushSyncEvent(
                        session_id=cast(str, device.session_id),
                        device_id=device.id,
                        user_id=user_id,
                        user_domain=user_domain,
                        message_id=event_id,
                        message_domain=event_domain,
                        kind=kind,
                        title=title[:160],
                        body=body[:500],
                        channel_ref=channel_ref,
                        event_ref=event_ref[:286],
                        sent_at=now.isoformat(),
                    ),
                )
                try:
                    result = await client.send_sync(
                        decrypt_device_token(device, settings),
                        event_token=token,
                        platform=device.platform,
                    )
                except httpx.HTTPError:
                    await discard_push_sync(redis, token)
                    continue
                if result.delivered:
                    delivered += 1
                else:
                    await discard_push_sync(redis, token)
                    if result.token_invalid:
                        invalid_device_ids.append(device.id)
            if invalid_device_ids:
                await session.execute(
                    update(PushDevice)
                    .where(PushDevice.id.in_(invalid_device_ids))
                    .values(enabled=False, updated_at=func.now())
                )
                await session.commit()
    finally:
        await redis.aclose()
        await engine.dispose()
    return delivered


@broker.task(task_name="mobile.push_relay_outbox", schedule=[{"cron": "* * * * *"}])
@observed_job("mobile.push_relay_outbox")
async def push_relay_outbox_sweep() -> int:
    """Drain content-free home wakes without keeping a DB lock over HTTP."""

    settings = get_settings()
    if not settings.push_relay_enabled:
        return 0
    engine, sessionmaker = create_engine_and_sessionmaker(settings.database_url.get_secret_value())
    redis = broker_client(settings.dragonfly_url.get_secret_value(), decode_responses=True)
    accepted = 0
    try:
        async with sessionmaker() as session:
            cutoff = datetime.now(UTC)
            for _ in range(250):
                row = await session.scalar(
                    select(PushWakeOutbox)
                    .where(PushWakeOutbox.next_attempt_at <= cutoff)
                    .order_by(PushWakeOutbox.next_attempt_at, PushWakeOutbox.created_at)
                    .limit(1)
                    .with_for_update(skip_locked=True)
                    .execution_options(populate_existing=True)
                )
                if row is None:
                    break
                now = datetime.now(UTC)
                sync = await load_push_sync(redis, row.event_token) if row.event_token else None
                device = (
                    await session.scalar(
                        select(PushDevice)
                        .execution_options(populate_existing=True)
                        .where(
                            PushDevice.id == row.device_id,
                            PushDevice.session_id == sync[1].session_id,
                            PushDevice.enabled.is_(True),
                            active_push_session(),
                        )
                    )
                    if sync is not None
                    else None
                )
                suppressed = False
                if sync is not None and device is not None and row.expires_at > now:
                    event = sync[1]
                    preferences_row = await session.get(
                        UserSettings, (event.user_id, event.user_domain), populate_existing=True
                    )
                    suppressed = notifications_suppressed_by_presence(
                        preferences_row.notification_settings if preferences_row else {}
                    )
                    if event.kind == "call" and not suppressed:
                        suppressed = not await call_recipient_is_ringing(
                            redis,
                            event.message_id,
                            event.message_domain,
                            event.channel_ref,
                            f"{event.user_id}@{event.user_domain}",
                        )
                if row.expires_at <= now or device is None or suppressed:
                    if row.event_token is not None:
                        await discard_push_sync(redis, row.event_token)
                    await session.delete(row)
                    await session.commit()
                    continue
                use_voip = row.kind == "call" and device.relay_voip_subscription_id is not None
                subscription_id = (
                    device.relay_voip_subscription_id if use_voip else device.relay_subscription_id
                )
                route_id = device.relay_voip_route_id if use_voip else device.relay_route_id
                encrypted_wake_secret = (
                    device.relay_voip_wake_secret_encrypted
                    if use_voip
                    else device.relay_wake_secret_encrypted
                )
                if (
                    device.transport != "relay"
                    or subscription_id is None
                    or route_id is None
                    or encrypted_wake_secret is None
                    or device.relay_origin != settings.push_relay_origin
                    or row.event_token is None
                ):
                    if row.event_token is not None:
                        await discard_push_sync(redis, row.event_token)
                    await session.delete(row)
                    await session.commit()
                    continue
                expires = int(row.expires_at.timestamp())
                payload = {
                    "version": 2,
                    "request_id": row.request_id,
                    "subscription_id": subscription_id,
                    "route_id": route_id,
                    "event_token": row.event_token,
                    "delivery_id": row.delivery_id,
                    "expires_at": expires,
                    "priority": "urgent" if row.kind == "call" else "normal",
                    "wake_mac": wake_mac(
                        decrypt_wake_secret(encrypted_wake_secret, settings),
                        route_id=route_id,
                        event_token=row.event_token,
                        delivery_id=row.delivery_id,
                        expires_at=expires,
                    ),
                }
                row.attempts += 1
                attempt = row.attempts
                request_id = row.request_id
                row.next_attempt_at = datetime.now(UTC) + timedelta(seconds=60)
                await session.commit()
                try:
                    async with asyncio.timeout(50):
                        response = await send_relay_wake(session, settings, payload)
                except (FederationNetworkError, TimeoutError) as exc:
                    await session.rollback()
                    response = None
                    error = str(exc)[:200] or "relay timeout"
                current = await session.get(
                    PushWakeOutbox, request_id, populate_existing=True, with_for_update=True
                )
                if current is None or current.attempts != attempt:
                    await session.commit()
                    continue
                if response is None:
                    current.last_error = error
                elif response.status_code in {200, 202}:
                    await session.delete(current)
                    accepted += 1
                elif response.status_code == 410:
                    device = await session.get(
                        PushDevice, current.device_id, populate_existing=True, with_for_update=True
                    )
                    if device is not None:
                        if use_voip and device.relay_voip_subscription_id == subscription_id:
                            device.relay_voip_subscription_id = None
                            device.relay_voip_route_id = None
                            device.relay_voip_wake_secret_encrypted = None
                        elif not use_voip and device.relay_subscription_id == subscription_id:
                            device.enabled = False
                    if current.event_token is not None:
                        await discard_push_sync(redis, current.event_token)
                    await session.delete(current)
                elif response.status_code == 429:
                    try:
                        delay = max(1, min(600, int(response.headers.get("Retry-After", "30"))))
                    except ValueError:
                        delay = 30
                    current.next_attempt_at = datetime.now(UTC) + timedelta(seconds=delay)
                    current.last_error = "relay rate limited"
                elif response.status_code < 500:
                    if current.event_token is not None:
                        await discard_push_sync(redis, current.event_token)
                    await session.delete(current)
                else:
                    current.last_error = f"relay HTTP {response.status_code}"
                await session.commit()
    finally:
        await redis.aclose()
        await engine.dispose()
    return accepted


@broker.task(task_name="mobile.push_relay_provider", schedule=[{"cron": "* * * * *"}])
@observed_job("mobile.push_relay_provider")
async def push_relay_provider_sweep() -> int:
    """Relay-side provider sender; only this worker needs Firebase credentials."""

    settings = get_settings()
    if not settings.push_relay_service_enabled:
        return 0
    engine, sessionmaker = create_engine_and_sessionmaker(settings.database_url.get_secret_value())
    delivered = 0
    try:
        async with sessionmaker() as session:
            cutoff = datetime.now(UTC)
            # Claim just before sending. A slow provider can consume the entire
            # lease of later rows if we reserve a batch up front.
            for _ in range(500):
                delivery = await session.scalar(
                    select(PushRelayDelivery)
                    .where(
                        PushRelayDelivery.state == "pending",
                        PushRelayDelivery.next_attempt_at <= cutoff,
                    )
                    .order_by(PushRelayDelivery.next_attempt_at)
                    .limit(1)
                    .with_for_update(skip_locked=True)
                    .execution_options(populate_existing=True)
                )
                if delivery is None:
                    break
                if delivery.expires_at <= datetime.now(UTC):
                    delivery.state = "expired"
                    await session.commit()
                    continue
                subscription = await session.get(
                    PushRelaySubscription, delivery.subscription_id, populate_existing=True
                )
                if (
                    subscription is None
                    or not subscription.enabled
                    or subscription.expires_at <= datetime.now(UTC)
                ):
                    delivery.state = "invalid"
                    await session.commit()
                    continue
                delivery.attempts += 1
                attempt = delivery.attempts
                identity = (delivery.home_origin, delivery.request_id)
                delivery.next_attempt_at = datetime.now(UTC) + timedelta(seconds=60)
                await session.commit()
                error = "provider rejected wake"
                try:
                    async with asyncio.timeout(50):
                        provider_token = decrypt_provider_token(
                            subscription.provider_token_encrypted, settings
                        )
                        if subscription.provider == "apns_voip":
                            result = await relay_apns_client(settings).send_voip(
                                provider_token,
                                route_id=delivery.route_id,
                                event_token=delivery.event_token,
                                delivery_id=delivery.delivery_id,
                                expires_at=int(delivery.expires_at.timestamp()),
                                wake_mac=delivery.wake_mac,
                            )
                        else:
                            result = await relay_fcm_client(settings).send_relay(
                                provider_token,
                                route_id=delivery.route_id,
                                event_token=delivery.event_token,
                                delivery_id=delivery.delivery_id,
                                expires_at=int(delivery.expires_at.timestamp()),
                                wake_mac=delivery.wake_mac,
                                platform=subscription.platform,
                                priority=delivery.priority,
                            )
                except (httpx.HTTPError, RuntimeError, ValueError, TimeoutError) as exc:
                    result = None
                    error = str(exc)[:200] or "provider timeout"
                # A late result must never overwrite a newer attempt.
                current = await session.get(
                    PushRelayDelivery, identity, populate_existing=True, with_for_update=True
                )
                if current is None or current.state != "pending" or current.attempts != attempt:
                    await session.commit()
                    continue
                if result is not None and result.delivered:
                    current.state = "delivered"
                    delivered += 1
                elif result is not None and result.token_invalid:
                    current.state = "invalid"
                    await session.execute(
                        update(PushRelaySubscription)
                        .where(
                            PushRelaySubscription.id == subscription.id,
                            PushRelaySubscription.provider_token_hash
                            == subscription.provider_token_hash,
                        )
                        .values(enabled=False)
                    )
                else:
                    current.last_error = error
                    current.next_attempt_at = datetime.now(UTC) + timedelta(
                        seconds=min(120, 2 ** min(attempt, 6))
                    )
                await session.commit()
            await session.execute(
                delete(PushRelayDelivery).where(
                    PushRelayDelivery.state.in_(["delivered", "expired", "invalid"]),
                    PushRelayDelivery.created_at < datetime.now(UTC) - timedelta(days=1),
                )
            )
            await session.execute(
                delete(PushRelaySubscription).where(
                    (PushRelaySubscription.expires_at <= datetime.now(UTC))
                    | (
                        PushRelaySubscription.enabled.is_(False)
                        & (
                            PushRelaySubscription.last_seen_at
                            < datetime.now(UTC) - timedelta(days=1)
                        )
                    )
                )
            )
            await session.commit()
    finally:
        await engine.dispose()
    return delivered


@broker.task(task_name="mentions.fanout", retry_on_error=True, max_retries=5)
@observed_job("mentions.fanout")
async def mentions_fanout(message_id: int, message_domain: str) -> int:
    settings = get_settings()
    message_domain = normalize_domain(message_domain)
    if not 0 <= message_id <= (1 << 63) - 1:
        raise ValueError("invalid message identity")
    engine, sessionmaker = create_engine_and_sessionmaker(settings.database_url.get_secret_value())
    redis = broker_client(settings.dragonfly_url.get_secret_value(), decode_responses=True)
    try:
        async with sessionmaker() as session:
            return await project_message_record(
                session, redis, settings, message_id, message_domain
            )
    finally:
        await redis.aclose()
        await engine.dispose()


@broker.task(task_name="polls.expiry_sweep", schedule=[{"cron": "* * * * *"}])
@observed_job("polls.expiry_sweep")
async def poll_expiry_sweep() -> int:
    """Finalize due authoritative polls and materialize type-46 results."""

    from app.api.channels import (
        ensure_poll_result_message,
        load_poll_result_channel_access,
        lock_message_delete_access,
        queue_dm_poll_mutation,
    )
    from app.chat.channel_access import publish_channel_dispatch

    settings = get_settings()
    snowflake = _worker_snowflake
    if snowflake is None:
        raise RuntimeError("poll expiry sweep requires the worker Snowflake lease")
    engine, sessionmaker = create_engine_and_sessionmaker(settings.database_url.get_secret_value())
    redis = broker_client(settings.dragonfly_url.get_secret_value(), decode_responses=True)
    finalized = 0
    try:
        for _ in range(100):
            async with sessionmaker() as session:
                row = await session.execute(
                    select(Poll, Message, Channel)
                    .join(
                        Message,
                        (Message.id == Poll.message_id)
                        & (Message.origin_domain == Poll.message_domain),
                    )
                    .join(
                        Channel,
                        (Channel.id == Message.channel_id)
                        & (Channel.origin_domain == Message.channel_domain),
                    )
                    .where(
                        Poll.finalized_at.is_(None),
                        Poll.expires_at <= datetime.now(UTC),
                        Message.deleted_at.is_(None),
                        Channel.origin_domain == settings.domain,
                        Channel.unavailable.is_(False),
                    )
                    .order_by(Poll.expires_at, Poll.message_id, Poll.message_domain)
                    .limit(1)
                )
                candidate = row.one_or_none()
                if candidate is None:
                    break
                poll, message, channel = candidate
                access = await load_poll_result_channel_access(
                    session, settings, EntityRef(f"{channel.id}@{channel.origin_domain}")
                )
                access = await lock_message_delete_access(session, settings, access)
                # Match foreground finalization: Guild, then Message, then Poll.
                message = await session.get(
                    Message,
                    (message.id, message.origin_domain),
                    with_for_update=True,
                    populate_existing=True,
                )
                if message is None or message.deleted_at is not None:
                    continue
                poll = await session.get(
                    Poll,
                    (poll.message_id, poll.message_domain),
                    with_for_update=True,
                    populate_existing=True,
                )
                if (
                    poll is None
                    or poll.finalized_at is not None
                    or poll.expires_at > datetime.now(UTC)
                ):
                    continue
                poll.finalized_at = datetime.now(UTC)
                author = await session.get(User, (message.author_id, message.author_domain))
                if author is None:
                    raise RuntimeError("poll author disappeared before scheduled finalization")
                guild = access.guild
                channel = access.channel
                if guild is not None:
                    await queue_guild_mutation(
                        session,
                        settings,
                        guild,
                        author,
                        "guild.poll.finalize",
                        {
                            "message": {
                                "id": str(message.id),
                                "origin_domain": message.origin_domain,
                            },
                            "finalized_at": poll.finalized_at.isoformat(),
                        },
                        channel=channel,
                    )
                else:
                    await queue_dm_poll_mutation(
                        session,
                        settings,
                        access,
                        author,
                        "dm.poll.finalize",
                        message,
                        finalized_at=poll.finalized_at,
                    )
                result_message, result_created = await ensure_poll_result_message(
                    session,
                    redis,
                    settings,
                    snowflake,
                    message,
                    poll,
                )
                await publish_channel_dispatch(
                    redis,
                    access,
                    "MESSAGE_UPDATE",
                    await render_message_payload(session, message, viewer=author),
                )
                if result_created and result_message is not None:
                    await publish_channel_dispatch(
                        redis,
                        access,
                        "MESSAGE_CREATE",
                        result_message,
                    )
                finalized += 1
        return finalized
    finally:
        await redis.aclose()
        await engine.dispose()


@broker.task(task_name="messages.projection_sweep", schedule=[{"cron": "* * * * *"}])
@observed_job("messages.projection_sweep")
async def message_projection_sweep() -> int:
    settings = get_settings()
    engine, sessionmaker = create_engine_and_sessionmaker(settings.database_url.get_secret_value())
    redis = broker_client(settings.dragonfly_url.get_secret_value(), decode_responses=True)
    projected = 0
    try:
        async with sessionmaker() as session:
            await sweep_staging_objects(session, settings)
            refs = (
                await session.execute(
                    select(MessageProjection.message_id, MessageProjection.message_domain)
                    .where(MessageProjection.processed_at.is_(None))
                    .order_by(MessageProjection.created_at)
                    .limit(500)
                )
            ).all()
            for message_id, message_domain in refs:
                await project_message_record(session, redis, settings, message_id, message_domain)
                projected += 1
        return projected
    finally:
        await redis.aclose()
        await engine.dispose()


async def thread_auto_archive_sweep_in_session(
    session: AsyncSession,
    redis: Redis,
    settings: Settings,
    *,
    now: datetime | None = None,
    limit: int = 100,
) -> int:
    """Archive one bounded page using the global Guild -> Channel lock order."""

    current = now or datetime.now(UTC)
    candidate_rows = list(
        (
            await session.execute(
                select(
                    Channel.id,
                    Channel.origin_domain,
                    Channel.guild_id,
                    Channel.guild_domain,
                )
                .join(
                    Guild,
                    (Guild.id == Channel.guild_id) & (Guild.origin_domain == Channel.guild_domain),
                )
                .where(
                    Guild.origin_domain == settings.domain,
                    Guild.unavailable.is_(False),
                    Channel.type.in_(THREAD_TYPES),
                    Channel.unavailable.is_(False),
                    Channel.archived.is_(False),
                    Channel.flags.op("&")(THREAD_FLAG_PINNED) == 0,
                    Channel.last_activity_at
                    + Channel.auto_archive_duration * text("INTERVAL '1 minute'")
                    <= current,
                )
                .order_by(Channel.last_activity_at, Channel.origin_domain, Channel.id)
                .limit(limit)
            )
        ).all()
    )
    if not candidate_rows:
        return 0

    candidates_by_guild: dict[tuple[int, str], list[tuple[int, str]]] = {}
    for thread_id, thread_domain, guild_id, guild_domain in candidate_rows:
        if guild_id is None or guild_domain is None:
            continue
        candidates_by_guild.setdefault((int(guild_id), str(guild_domain)), []).append(
            (int(thread_id), str(thread_domain))
        )

    guilds: dict[tuple[int, str], Guild] = {}
    archived: list[Channel] = []
    for guild_ref in sorted(candidates_by_guild, key=lambda item: (item[1], item[0])):
        # Every ordinary guild mutation locks this same row before its channel.
        # Selecting candidates lock-free and revalidating after the guild lock
        # avoids the sweep's former Channel -> Guild inversion.
        guild = await session.scalar(
            select(Guild)
            .where(
                Guild.id == guild_ref[0],
                Guild.origin_domain == guild_ref[1],
                Guild.unavailable.is_(False),
            )
            .with_for_update()
        )
        if guild is None or guild.origin_domain != settings.domain:
            continue
        actor = await guild_authority_owner(session, settings, guild)
        refs = candidates_by_guild[guild_ref]
        due = list(
            await session.scalars(
                select(Channel)
                .where(
                    tuple_(Channel.id, Channel.origin_domain).in_(refs),
                    Channel.guild_id == guild.id,
                    Channel.guild_domain == guild.origin_domain,
                    Channel.type.in_(THREAD_TYPES),
                    Channel.unavailable.is_(False),
                    Channel.archived.is_(False),
                    Channel.flags.op("&")(THREAD_FLAG_PINNED) == 0,
                    Channel.last_activity_at
                    + Channel.auto_archive_duration * text("INTERVAL '1 minute'")
                    <= current,
                )
                .order_by(Channel.last_activity_at, Channel.origin_domain, Channel.id)
                .with_for_update()
            )
        )
        guilds[guild_ref] = guild
        for thread in due:
            thread.archived = True
            thread.archive_timestamp = current
            await queue_guild_mutation(
                session,
                settings,
                guild,
                actor,
                "guild.channel.update",
                {"channel": federation_channel_state(thread)},
                channel=thread,
            )
            archived.append(thread)

    if not archived:
        await session.rollback()
        return 0

    await session.flush()
    archived_dispatches: list[tuple[tuple[int, str], dict[str, object]]] = []
    for thread in archived:
        # Channel.updated_at is a SQL-expression onupdate and is expired by the
        # flush.  Resolve the authoritative timestamp while I/O is still
        # explicit, then retain only primitive routing state across commit.
        await session.refresh(thread)
        if thread.guild_id is None or thread.guild_domain is None:
            continue
        archived_dispatches.append(
            (
                (int(thread.guild_id), str(thread.guild_domain)),
                channel_payload(thread),
            )
        )
    await session.commit()
    for guild in guilds.values():
        await wake_queued_guild_federation(guild)
    for guild_ref, payload in archived_dispatches:
        await publish_dispatch(
            redis,
            guild_topic(guild_ref[1], guild_ref[0]),
            "THREAD_UPDATE",
            payload,
        )
    return len(archived)


@broker.task(task_name="threads.auto_archive_sweep", schedule=[{"cron": "* * * * *"}])
@observed_job("threads.auto_archive_sweep")
async def thread_auto_archive_sweep() -> int:
    settings = get_settings()
    engine, sessionmaker = create_engine_and_sessionmaker(settings.database_url.get_secret_value())
    redis = broker_client(settings.dragonfly_url.get_secret_value(), decode_responses=True)
    try:
        async with sessionmaker() as session:
            return await thread_auto_archive_sweep_in_session(session, redis, settings)
    finally:
        await redis.aclose()
        await engine.dispose()


@broker.task(task_name="scheduled_events.lifecycle_sweep", schedule=[{"cron": "* * * * *"}])
@observed_job("scheduled_events.lifecycle_sweep")
async def scheduled_event_lifecycle_sweep() -> int:
    settings = get_settings()
    snowflake = _worker_snowflake
    if snowflake is None or not snowflake.available:
        raise RuntimeError("Taskiq Snowflake worker lease is unavailable")
    engine, sessionmaker = create_engine_and_sessionmaker(settings.database_url.get_secret_value())
    redis = broker_client(settings.dragonfly_url.get_secret_value(), decode_responses=True)
    try:
        async with sessionmaker() as session:
            return await advance_scheduled_event_lifecycle(
                session,
                redis,
                settings,
                snowflake,
            )
    finally:
        await redis.aclose()
        await engine.dispose()


@broker.task(task_name="voice.stage_lifecycle_sweep", schedule=[{"cron": "* * * * *"}])
@observed_job("voice.stage_lifecycle_sweep")
async def stage_lifecycle_sweep() -> int:
    settings = get_settings()
    snowflake = _worker_snowflake
    if snowflake is None or not snowflake.available:
        # Never synthesize IDs or reuse a resource ID when the worker lease is
        # unavailable. Taskiq retries on the next scheduled sweep.
        raise RuntimeError("Taskiq Snowflake worker lease is unavailable")
    engine, sessionmaker = create_engine_and_sessionmaker(settings.database_url.get_secret_value())
    redis = broker_client(settings.dragonfly_url.get_secret_value(), decode_responses=True)
    try:
        async with sessionmaker() as session:
            return await advance_stage_instance_lifecycle(
                session,
                redis,
                settings,
                snowflake,
            )
    finally:
        await redis.aclose()
        await engine.dispose()


@broker.task(task_name="search.index_sweep", schedule=[{"cron": "* * * * *"}])
@observed_job("search.index_sweep")
async def search_index_sweep() -> int:
    """Drain the durable SQL desired-state queue into private Meilisearch."""

    settings = get_settings()
    engine, sessionmaker = create_engine_and_sessionmaker(settings.database_url.get_secret_value())
    try:
        async with sessionmaker() as session:
            if not await reconcile_search_index_state(session, settings):
                return 0
            try:
                await purge_index_for_encryption_transition(session, settings)
                if await search_paused(settings):
                    return 0
                await seed_search_backfill(session, settings)
                return await process_search_outbox(session, settings)
            except SearchUnavailable:
                # The durable queue owns retry state. A routine search outage
                # must not make Taskiq create a parallel retry storm.
                return 0
    finally:
        await engine.dispose()


@broker.task(
    task_name="tracker.dispatch_outbox_drain",
    schedule=[{"cron": "* * * * *"}],
)
@observed_job("tracker.dispatch_outbox_drain")
async def tracker_dispatch_outbox_drain() -> int:
    """Project durable tracker mutations into resumable gateway streams."""

    settings = get_settings()
    engine, sessionmaker = create_engine_and_sessionmaker(settings.database_url.get_secret_value())
    redis = broker_client(settings.dragonfly_url.get_secret_value(), decode_responses=True)
    try:
        async with sessionmaker() as session:
            return await drain_tracker_dispatch_outbox(session, redis)
    finally:
        await redis.aclose()
        await engine.dispose()


@broker.task(
    task_name="bots.interaction_dispatch_outbox_drain",
    schedule=[{"cron": "* * * * *"}],
)
@observed_job("bots.interaction_dispatch_outbox_drain")
async def interaction_dispatch_outbox_drain() -> int:
    """Project committed private interaction events into resumable streams."""

    settings = get_settings()
    engine, sessionmaker = create_engine_and_sessionmaker(settings.database_url.get_secret_value())
    redis = broker_client(settings.dragonfly_url.get_secret_value(), decode_responses=True)
    try:
        async with sessionmaker() as session:
            return await drain_interaction_dispatch_outbox(session, redis)
    finally:
        await redis.aclose()
        await engine.dispose()


@broker.task(
    task_name="bots.interaction_create_dispatch_outbox_drain",
    schedule=[{"cron": "* * * * *"}],
)
@observed_job("bots.interaction_create_dispatch_outbox_drain")
async def interaction_create_dispatch_outbox_drain() -> int:
    """Recover committed bot invocations whose Redis publish was interrupted."""

    settings = get_settings()
    engine, sessionmaker = create_engine_and_sessionmaker(settings.database_url.get_secret_value())
    redis = broker_client(settings.dragonfly_url.get_secret_value(), decode_responses=True)
    try:
        async with sessionmaker() as session:
            delivered = 0
            # The cron remains a cold-start fallback, but a post-commit wake
            # must retry within Discord's three-second acknowledgement window
            # when Redis briefly disappears. Gateway SQL polling independently
            # covers a task-worker crash during the same interval.
            for attempt in range(4):
                delivered += await drain_interaction_create_dispatch_outbox(
                    session,
                    redis,
                    settings,
                )
                outstanding = await session.scalar(
                    select(func.count(InteractionCreateDispatchOutbox.interaction_id)).where(
                        InteractionCreateDispatchOutbox.dispatched_at.is_(None),
                        InteractionCreateDispatchOutbox.expires_at > datetime.now(UTC),
                    )
                )
                if not outstanding or attempt == 3:
                    break
                await asyncio.sleep(0.5)
            return delivered
    finally:
        await redis.aclose()
        await engine.dispose()


@broker.task(task_name="federation.guild_cache_sweep", schedule=[{"cron": "*/5 * * * *"}])
@observed_job("federation.guild_cache_sweep")
async def federation_guild_cache_sweep() -> int:
    """Trim opted-in remote guild history after a live read proves recovery."""
    from app.federation.rolling_cache import sweep

    settings = get_settings()
    engine, sessionmaker = create_engine_and_sessionmaker(settings.database_url.get_secret_value())
    try:
        async with sessionmaker() as session:
            return await sweep(session, settings)
    finally:
        await engine.dispose()


@broker.task(task_name="federation.dm_cache_sweep", schedule=[{"cron": "*/5 * * * *"}])
@observed_job("federation.dm_cache_sweep")
async def federation_dm_cache_sweep() -> int:
    """Converge reduced rolling-cache targets and notify connected clients."""

    settings = get_settings()
    engine, sessionmaker = create_engine_and_sessionmaker(settings.database_url.get_secret_value())
    redis = broker_client(settings.dragonfly_url.get_secret_value(), decode_responses=True)
    try:
        dispatches: list[tuple[int, dict[str, object]]] = []
        async with sessionmaker() as session:
            changed = await sweep_federated_dm_replica_cache(session, settings)
            for conversation_id, conversation_domain in changed:
                conversation = await session.get(
                    DMConversation, (conversation_id, conversation_domain)
                )
                channel = await session.get(Channel, (conversation_id, conversation_domain))
                if conversation is None or channel is None:
                    continue
                users = list(
                    await session.scalars(
                        select(User)
                        .join(
                            DMParticipant,
                            (DMParticipant.user_id == User.id)
                            & (DMParticipant.user_domain == User.origin_domain),
                        )
                        .where(
                            DMParticipant.conversation_id == conversation_id,
                            DMParticipant.conversation_domain == conversation_domain,
                        )
                    )
                )
                history = dm_history_metadata(
                    conversation,
                    local_domain=settings.domain,
                    remote_available=await dm_authority_history_available(
                        session, conversation, local_domain=settings.domain
                    ),
                )
                for local_user in users:
                    if local_user.origin_domain != settings.domain or not local_user.is_local:
                        continue
                    dispatches.append(
                        (
                            local_user.id,
                            dm_channel_payload(
                                channel,
                                [
                                    user
                                    for user in users
                                    if (user.id, user.origin_domain)
                                    != (local_user.id, local_user.origin_domain)
                                ],
                                conversation=conversation,
                                history=history,
                            ),
                        )
                    )
            await session.commit()
        for user_id, payload in dispatches:
            await publish_dispatch(
                redis,
                user_topic(settings.domain, user_id),
                "CHANNEL_UPDATE",
                payload,
            )
        return len(changed)
    finally:
        await redis.aclose()
        await engine.dispose()


@broker.task(task_name="federation.history_sync", retry_on_error=True, max_retries=5)
@observed_job("federation.history_sync")
async def federation_history_sync(guild_id: int, guild_domain: str, user_id: int) -> int:
    settings = get_settings()
    guild_domain = normalize_domain(guild_domain)
    if guild_domain == settings.domain:
        return 0
    engine, sessionmaker = create_engine_and_sessionmaker(settings.database_url.get_secret_value())
    redis = broker_client(settings.dragonfly_url.get_secret_value(), decode_responses=True)
    try:
        async with sessionmaker() as session:
            guild = await session.get(Guild, (guild_id, guild_domain))
            user = await session.get(User, (user_id, settings.domain))
            membership = await session.get(
                GuildMember,
                (guild_id, guild_domain, user_id, settings.domain),
            )
            if guild is None or user is None or membership is None or guild.unavailable:
                # A delayed task may outlive the membership that created it.
                # Remove both projections so departed guilds cannot retain
                # retry/status entries indefinitely.
                await redis.zrem(
                    HISTORY_RETRY_KEY,
                    f"{guild_id}@{guild_domain}:{user_id}",
                )
                await redis.hdel(
                    history_status_key(settings.domain, user_id),
                    f"{guild_id}@{guild_domain}",
                )
                return 0
            previous_sync_state = (guild.sync_status, guild.sync_error_code)
            await publish_dispatch(
                redis,
                user_topic(settings.domain, user_id),
                "GUILD_HISTORY_SYNC_UPDATE",
                {
                    "guild_id": str(guild.id),
                    "guild_domain": guild.origin_domain,
                    "status": "syncing",
                },
            )
            history_tombstone_wakes: set[str] = set()
            try:
                imported = await request_and_import_history(
                    session,
                    settings,
                    guild,
                    user,
                    tombstone_delivery_wakes=history_tombstone_wakes,
                )
            except Exception as caught:
                log.exception(
                    "guild_history_sync_failed",
                    guild_id=guild_id,
                    guild_domain=guild_domain,
                    user_id=user_id,
                )
                for destination in sorted(history_tombstone_wakes):
                    await enqueue_best_effort(federation_deliver, destination)
                exc = user_facing_history_error(caught)
                await session.refresh(guild)
                if (guild.sync_status, guild.sync_error_code) != previous_sync_state:
                    await publish_dispatch(
                        redis,
                        guild_topic(guild.origin_domain, guild.id),
                        "GUILD_UPDATE",
                        guild_payload(guild),
                    )
                status = "retrying" if exc.retryable else "failed"
                payload = {
                    "guild_id": str(guild.id),
                    "guild_domain": guild.origin_domain,
                    "status": status,
                    **exc.dispatch_payload(),
                }
                await publish_dispatch(
                    redis,
                    user_topic(settings.domain, user_id),
                    "GUILD_HISTORY_SYNC_UPDATE",
                    payload,
                )
                retry_member = f"{guild.id}@{guild.origin_domain}:{user_id}"
                await redis.hset(
                    history_status_key(settings.domain, user_id),
                    f"{guild.id}@{guild.origin_domain}",
                    json.dumps(payload, separators=(",", ":"), sort_keys=True),
                )
                await redis.expire(
                    history_status_key(settings.domain, user_id),
                    HISTORY_STATUS_TTL_SECONDS,
                )
                if exc.retryable:
                    retry_after_ms = max(1_000, int(exc.retry_after_ms or 2_000))
                    retry_at_ms = int(datetime.now(UTC).timestamp() * 1_000) + retry_after_ms
                    await redis.zadd(HISTORY_RETRY_KEY, {retry_member: retry_at_ms})
                else:
                    await redis.zadd(
                        HISTORY_RETRY_KEY,
                        {
                            retry_member: int(datetime.now(UTC).timestamp() * 1_000)
                            + HISTORY_TERMINAL_RECHECK_MS
                        },
                    )
                return 0
            for destination in sorted(history_tombstone_wakes):
                await enqueue_best_effort(federation_deliver, destination)
            await session.refresh(guild)
            if (guild.sync_status, guild.sync_error_code) != previous_sync_state:
                # Replica admission may clear a previous quota pause. Publish
                # that recovery immediately so already-online clients remove
                # their persistent cache-capacity banner without reconnecting.
                await publish_dispatch(
                    redis,
                    guild_topic(guild.origin_domain, guild.id),
                    "GUILD_UPDATE",
                    guild_payload(guild),
                )
            await redis.zrem(
                HISTORY_RETRY_KEY,
                f"{guild.id}@{guild.origin_domain}:{user_id}",
            )
            await redis.hdel(
                history_status_key(settings.domain, user_id),
                f"{guild.id}@{guild.origin_domain}",
            )
            await publish_dispatch(
                redis,
                user_topic(settings.domain, user_id),
                "GUILD_HISTORY_SYNC_UPDATE",
                {
                    "guild_id": str(guild.id),
                    "guild_domain": guild.origin_domain,
                    "status": "ready",
                },
            )
            if imported:
                await publish_dispatch(
                    redis,
                    guild_topic(guild.origin_domain, guild.id),
                    "GUILD_HISTORY_SYNC_COMPLETE",
                    {
                        "guild_id": str(guild.id),
                        "guild_domain": guild.origin_domain,
                        "imported_messages": imported,
                    },
                )
            return imported
    finally:
        await redis.aclose()
        await engine.dispose()


@broker.task(task_name="federation.history_sync_guild", retry_on_error=True, max_retries=5)
@observed_job("federation.history_sync_guild")
async def federation_history_sync_guild(
    guild_id: int,
    guild_domain: str,
    after_user_id: int = 0,
) -> int:
    """Fan out history eligibility checks without an unbounded request task."""

    settings = get_settings()
    guild_domain = normalize_domain(guild_domain)
    if guild_domain == settings.domain or not 0 <= after_user_id <= (1 << 63) - 1:
        return 0
    engine, sessionmaker = create_engine_and_sessionmaker(settings.database_url.get_secret_value())
    try:
        async with sessionmaker() as session:
            user_ids = list(
                await session.scalars(
                    select(GuildMember.user_id)
                    .where(
                        GuildMember.guild_id == guild_id,
                        GuildMember.guild_domain == guild_domain,
                        GuildMember.user_domain == settings.domain,
                        GuildMember.user_id > after_user_id,
                    )
                    .order_by(GuildMember.user_id)
                    .limit(251)
                )
            )
        page = user_ids[:250]
        for user_id in page:
            await enqueue_best_effort(
                federation_history_sync,
                guild_id,
                guild_domain,
                user_id,
            )
        if len(user_ids) > len(page):
            await enqueue_best_effort(
                federation_history_sync_guild,
                guild_id,
                guild_domain,
                page[-1],
            )
        return len(page)
    finally:
        await engine.dispose()


@broker.task(task_name="federation.history_sweep", schedule=[{"cron": "* * * * *"}])
@observed_job("federation.history_sweep")
async def federation_history_sweep() -> int:
    settings = get_settings()
    if not settings.federation_history_import_enabled or await imports_paused(settings):
        return 0
    engine, sessionmaker = create_engine_and_sessionmaker(settings.database_url.get_secret_value())
    redis = broker_client(settings.dragonfly_url.get_secret_value(), decode_responses=True)
    try:
        async with sessionmaker() as session:
            candidates = (
                await session.execute(
                    select(Guild.id, Guild.origin_domain, GuildMember.user_id)
                    .join(
                        GuildMember,
                        (GuildMember.guild_id == Guild.id)
                        & (GuildMember.guild_domain == Guild.origin_domain),
                    )
                    .where(
                        Guild.origin_domain != settings.domain,
                        Guild.unavailable.is_(False),
                        GuildMember.user_domain == settings.domain,
                        ~exists(
                            select(GuildHistoryImport.export_id).where(
                                GuildHistoryImport.guild_id == Guild.id,
                                GuildHistoryImport.guild_domain == Guild.origin_domain,
                                GuildHistoryImport.requester_user_id == GuildMember.user_id,
                                or_(
                                    GuildHistoryImport.status.in_(
                                        ("pending", "downloading", "reconciling")
                                    ),
                                    and_(
                                        GuildHistoryImport.status == "completed",
                                        GuildHistoryImport.requester_member_version
                                        == GuildMember.member_version,
                                        GuildHistoryImport.permission_generation
                                        == Guild.permission_generation,
                                        GuildHistoryImport.history_policy_generation
                                        == Guild.history_policy_generation,
                                    ),
                                ),
                            )
                        ),
                    )
                    .order_by(Guild.updated_at, Guild.id, GuildMember.user_id)
                    .limit(100)
                )
            ).all()
        now_ms = int(datetime.now(UTC).timestamp() * 1_000)
        for guild_id, guild_domain, user_id in candidates:
            retry_member = f"{guild_id}@{guild_domain}:{user_id}"
            retry_at = await redis.zscore(HISTORY_RETRY_KEY, retry_member)
            if retry_at is not None and retry_at > now_ms:
                continue
            enqueued = await enqueue_best_effort(
                federation_history_sync,
                guild_id,
                guild_domain,
                user_id,
            )
            if enqueued:
                # Hold a short claim while the worker starts. The worker
                # replaces this with the authority's Retry-After on failure or
                # removes it on success, preventing duplicate minute-sweep
                # jobs when an import takes longer than one sweep interval.
                await redis.zadd(
                    HISTORY_RETRY_KEY,
                    {retry_member: now_ms + HISTORY_ENQUEUED_RETRY_MS},
                )
        return len(candidates)
    finally:
        await redis.aclose()
        await engine.dispose()


@broker.task(task_name="federation.history_revocation_sweep", schedule=[{"cron": "*/5 * * * *"}])
@observed_job("federation.history_revocation_sweep")
async def federation_history_revocation_sweep() -> int:
    """Converge best-effort purges even if a live policy event was missed."""

    settings = get_settings()
    engine, sessionmaker = create_engine_and_sessionmaker(settings.database_url.get_secret_value())
    redis = broker_client(settings.dragonfly_url.get_secret_value())
    removed = 0
    try:
        async with sessionmaker() as session:
            refs = (
                await session.execute(
                    select(Guild.id, Guild.origin_domain)
                    .join(
                        GuildHistoryImport,
                        (GuildHistoryImport.guild_id == Guild.id)
                        & (GuildHistoryImport.guild_domain == Guild.origin_domain),
                    )
                    .join(
                        FederatedHistoryMessage,
                        (FederatedHistoryMessage.export_id == GuildHistoryImport.export_id)
                        & (
                            FederatedHistoryMessage.export_domain
                            == GuildHistoryImport.export_domain
                        ),
                    )
                    .where(Guild.origin_domain != settings.domain)
                    .distinct()
                    .limit(100)
                )
            ).all()
            for guild_id, guild_domain in refs:
                guild = await session.scalar(
                    select(Guild)
                    .where(Guild.id == guild_id, Guild.origin_domain == guild_domain)
                    .with_for_update(skip_locked=True)
                )
                if guild is None:
                    continue
                guild_removed = await purge_ineligible_federated_history(
                    session,
                    settings,
                    guild,
                )
                removed += guild_removed
                await session.commit()
                if guild_removed:
                    channel_ids = list(
                        await session.scalars(
                            select(Channel.id).where(
                                Channel.guild_id == guild.id,
                                Channel.guild_domain == guild.origin_domain,
                            )
                        )
                    )
                    if channel_ids:
                        await redis.delete(
                            *(
                                f"channel:last_message:{guild.origin_domain}:{channel_id}"
                                for channel_id in channel_ids
                            )
                        )
        return removed
    finally:
        await redis.aclose()
        await engine.dispose()


async def _publish_terminal_asset_invalidation(
    session: AsyncSession,
    redis: Redis,
    invalidation: TerminalAssetInvalidation,
) -> None:
    """Publish and wake one asset projection only after its verdict commits."""

    # Terminal media workers do not use the request-session dependency that
    # normally drains transaction-bound guild profile projections.
    await publish_committed_dispatches(session, redis)

    if invalidation.user is not None:
        user = invalidation.user
        await session.refresh(user)
        await publish_dispatch(
            redis,
            user_topic(user.origin_domain, user.id),
            "USER_UPDATE",
            user_payload(user),
        )
        for destination in sorted(invalidation.profile_destinations):
            await enqueue_best_effort(federation_deliver, destination)
    if invalidation.guild is not None:
        guild = invalidation.guild
        await session.refresh(guild)
        await wake_queued_guild_federation(guild)
        if invalidation.dispatch_type is None:
            raise RuntimeError("guild asset invalidation has no dispatch type")
        dispatch_payload = (
            guild_payload(guild)
            if invalidation.dispatch_payload is None
            else invalidation.dispatch_payload
        )
        await publish_dispatch(
            redis,
            guild_topic(guild.origin_domain, guild.id),
            invalidation.dispatch_type,
            dispatch_payload,
        )
        if invalidation.dispatch_type == "GUILD_EMOJI_DELETE":
            await publish_guild_emojis_update(session, redis, guild)
        elif invalidation.dispatch_type == "GUILD_STICKER_DELETE":
            await publish_guild_stickers_update(session, redis, guild)
        elif invalidation.dispatch_type == "GUILD_SOUNDBOARD_SOUND_DELETE":
            await publish_guild_soundboard_sounds_update(session, redis, guild)


@broker.task(
    task_name="media.terminal_asset_duplicate_purge",
    retry_on_error=True,
    max_retries=5,
)
@observed_job("media.terminal_asset_duplicate_purge")
async def media_terminal_asset_duplicate_purge(
    attachment_id: int,
    origin_domain: str,
    digest: str,
) -> str:
    """Durably stage one clean same-digest public upload for local purge.

    The bounded projection worker cannot safely create a media tombstone while
    it owns digest -> Attachment. This task starts a fresh transaction in the
    canonical media-ref -> Attachment -> try-digest order, revalidates the
    retained terminal evidence, and commits the signed deletion source before
    either federation delivery or physical object purge is woken.
    """

    settings = get_settings()
    if (
        origin_domain != settings.domain
        or not 0 <= attachment_id <= (1 << 63) - 1
        or not valid_content_digest(digest)
    ):
        raise ValueError("invalid terminal duplicate attachment")
    engine, sessionmaker = create_engine_and_sessionmaker(settings.database_url.get_secret_value())
    delivery_wakes: set[str] = set()
    try:
        async with sessionmaker() as session:
            await lock_media_tombstone_ref(session, attachment_id, origin_domain)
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
            if (
                attachment.content_sha256 != digest
                or attachment.purpose == "attachment"
                or attachment.scan_status not in TERMINAL_ATTACHMENT_STATUSES
                or attachment.deleted_at is not None
            ):
                return "ineligible"
            if attachment.asset_binding is not None:
                # The bounded projection repair must clear the public metadata
                # and binding first. Its durable hourly discovery will retry.
                return "bound"
            if not await try_lock_asset_digest(session, digest):
                # This transaction already owns the media ref and Attachment;
                # waiting behind a digest owner that may need either can
                # deadlock. Taskiq rolls the transaction back and retries.
                raise RuntimeError("terminal duplicate digest fence is busy")
            terminal_evidence = await session.scalar(
                select(Attachment.id)
                .where(
                    Attachment.origin_domain == settings.domain,
                    Attachment.content_sha256 == digest,
                    Attachment.scan_status.in_(TERMINAL_ATTACHMENT_STATUSES),
                )
                .limit(1)
            )
            if terminal_evidence is None:
                return "no_terminal_evidence"
            delivery_wakes.update(
                await queue_terminal_attachment_tombstone(
                    session,
                    settings,
                    attachment,
                    force_authoritative=True,
                )
            )
            await session.commit()
        for destination in sorted(delivery_wakes):
            await enqueue_best_effort(federation_deliver, destination)
        await enqueue_best_effort(media_local_purge, attachment_id, origin_domain)
        return "queued"
    finally:
        await engine.dispose()


@broker.task(
    task_name="media.terminal_asset_digest_repair",
    retry_on_error=True,
    max_retries=5,
)
@observed_job("media.terminal_asset_digest_repair")
async def media_terminal_asset_digest_repair(digest: str) -> int:
    """Boundedly remove projections that share a retained terminal digest."""

    if not valid_content_digest(digest):
        raise ValueError("invalid terminal asset digest")
    settings = get_settings()
    engine, sessionmaker = create_engine_and_sessionmaker(settings.database_url.get_secret_value())
    redis: Redis | None = None
    try:
        async with sessionmaker() as session:
            (
                invalidations,
                duplicate_purge_refs,
                processed,
                more,
            ) = await invalidate_terminal_digest_binding_batch(
                session,
                settings,
                digest,
            )
            await session.commit()
            for attachment_id, origin_domain in duplicate_purge_refs:
                await enqueue_best_effort(
                    media_terminal_asset_duplicate_purge,
                    attachment_id,
                    origin_domain,
                    digest,
                )
            if more and processed:
                await enqueue_best_effort(media_terminal_asset_digest_repair, digest)
            if invalidations:
                redis = broker_client(settings.dragonfly_url.get_secret_value())
                for invalidation in invalidations:
                    await _publish_terminal_asset_invalidation(
                        session,
                        redis,
                        invalidation,
                    )
        # Each transaction processes at most 25 bindings. The retained
        # terminal row makes an omitted/lost wake discoverable by the hourly
        # tombstone sweep, so a fully locked page must not busy-loop here.
        return processed
    finally:
        if redis is not None:
            await redis.aclose()
        await engine.dispose()


async def _publish_attachment_update(
    session: AsyncSession, redis: Redis, settings: Settings, attachment: Attachment
) -> None:
    message = (
        await session.get(
            Message,
            (attachment.message_id, attachment.message_domain),
        )
        if attachment.message_id is not None and attachment.message_domain is not None
        else None
    )
    channel = (
        await session.get(Channel, (message.channel_id, message.channel_domain))
        if message is not None
        else None
    )
    if message is not None and channel is not None:
        payload = attachment_update_payload(
            attachment,
            message_id=message.id,
            message_domain=message.origin_domain,
            channel_id=channel.id,
            channel_domain=channel.origin_domain,
        )
        if channel.guild_id is not None and channel.guild_domain is not None:
            await publish_dispatch(
                redis,
                guild_topic(channel.guild_domain, channel.guild_id),
                "ATTACHMENT_UPDATE",
                payload,
            )
        else:
            participants = await session.execute(
                select(DMParticipant.user_id, DMParticipant.user_domain).where(
                    DMParticipant.conversation_id == channel.id,
                    DMParticipant.conversation_domain == channel.origin_domain,
                    DMParticipant.user_domain == settings.domain,
                )
            )
            for user_id, user_domain in participants:
                await publish_dispatch(
                    redis,
                    user_topic(user_domain, user_id),
                    "ATTACHMENT_UPDATE",
                    payload,
                )


@broker.task(task_name="federation.video_ready")
@observed_job("federation.video_ready")
async def federation_video_ready(identifier: int, after: str = "") -> None:
    """Bound each batch independently of encode slots and normal message delivery."""
    from app.federation.video import announce_playback, recipients

    settings = get_settings()
    engine, factory = create_engine_and_sessionmaker(settings.database_url.get_secret_value())
    try:
        async with factory() as session:
            peers = await recipients(session, settings.domain, identifier, after)
        for peer in peers:
            try:
                async with factory() as session:
                    await announce_playback(session, settings, identifier, peer)
            except Exception:
                # Original GETs also carry the hint for missed or reordered notifications.
                log.warning("video_hint_failed", attachment_id=identifier, destination=peer)
        if len(peers) == 16:
            await enqueue_best_effort(federation_video_ready, identifier, peers[-1])
    finally:
        await engine.dispose()


async def _video_worker(settings: Settings) -> None:
    engine, factory = create_engine_and_sessionmaker(settings.database_url.get_secret_value())
    redis = broker_client(settings.dragonfly_url.get_secret_value())

    async def notify(session: AsyncSession, attachment: Attachment) -> None:
        await _publish_attachment_update(session, redis, settings, attachment)
        await enqueue_best_effort(federation_video_ready, attachment.id)

    try:
        while await worker_ready():
            try:
                if scratch_paused(settings) or not await work_one(factory, settings, notify):
                    await asyncio.sleep(2)
            except Exception:
                log.exception("video_queue_poll_failed")
                await asyncio.sleep(10)
    finally:
        await redis.aclose()
        await engine.dispose()


# Bound full-resolution buffers before opening a DB session or fetching an
# attachment. Both queues share the budget, independently of federation I/O.
_media_slot = asyncio.Semaphore(1)


async def _run_media_process(
    attachment_id: int,
    origin_domain: str,
    *,
    allow_slow_animation: bool,
    render_input: RenderInput | None = None,
) -> str:
    settings = get_settings()
    if origin_domain != settings.domain or not 0 <= attachment_id <= (1 << 63) - 1:
        raise ValueError("invalid local attachment identity")
    engine, sessionmaker = create_engine_and_sessionmaker(settings.database_url.get_secret_value())
    redis = broker_client(settings.dragonfly_url.get_secret_value())
    try:
        async with sessionmaker() as session:
            tombstone_destinations: set[str] = set()
            asset_invalidations: list[TerminalAssetInvalidation] = []

            async def queue_tombstone_before_terminal_commit(
                attachment: Attachment,
            ) -> None:
                # Projection invalidation and its signed federation outbox
                # belong to the same transaction as the terminal verdict.
                # Do this before tombstone signer lookup: asset mutations lock
                # User/Guild before Attachment, and the invalidation helper's
                # NOWAIT lock turns an inverse-order collision into a task
                # retry instead of a deadlock.
                asset_invalidation = await invalidate_terminal_asset_binding(
                    session,
                    settings,
                    attachment,
                )
                if asset_invalidation is not None:
                    asset_invalidations.append(asset_invalidation)
                tombstone_destinations.update(
                    await queue_terminal_attachment_tombstone(
                        session,
                        settings,
                        attachment,
                    )
                )

            async def enqueue_render(stage: RenderInput) -> None:
                await enqueue_best_effort(
                    media_remove_background if stage.background else media_render_image,
                    attachment_id,
                    origin_domain,
                    stage.key,
                    stage.digest,
                )

            result = await process_attachment_record(
                session,
                settings,
                attachment_id,
                origin_domain,
                before_terminal_commit=queue_tombstone_before_terminal_commit,
                snowflake=_worker_snowflake,
                redis=redis,
                allow_slow_animation=allow_slow_animation,
                render_input=render_input,
                defer_render=enqueue_render if _routing.publish_roles else None,
            )
            if result in {"deferred_image", "deferred_scratch", "stale"}:
                return result
            if result == "deferred_animation":
                await session.commit()
                await enqueue_best_effort(media_process_animation, attachment_id, origin_domain)
                return result
            if result == "rate_limited":
                # Keep attachment pending so media.processing_sweep picks it up
                # once the user's rolling animation frame budget refills.
                await session.commit()
                return result
            # Some idempotent lifecycle results do not need their own write.
            # End their row-lock transaction before projecting the result into
            # a private interaction response, whose edit path locks in the
            # opposite (response -> attachment) order.
            await session.commit()
            from app.chat.postcommit import publish_committed_dispatches

            await publish_committed_dispatches(session, redis)
            attachment = await session.get(Attachment, (attachment_id, origin_domain))
            # Terminal verdict state, public projection invalidation, and all
            # signed outbox rows were committed atomically by
            # process_attachment_record before these external notifications.
            for destination in sorted(tombstone_destinations):
                await enqueue_best_effort(federation_deliver, destination)
            if (
                result in TERMINAL_ATTACHMENT_STATUSES
                and attachment is not None
                and valid_content_digest(attachment.content_sha256)
            ):
                await enqueue_best_effort(
                    media_terminal_asset_digest_repair,
                    attachment.content_sha256,
                )
            for asset_invalidation in asset_invalidations:
                await _publish_terminal_asset_invalidation(
                    session,
                    redis,
                    asset_invalidation,
                )
            private_response: BotInteractionResponse | None = None
            private_interaction: BotInteraction | None = None
            interaction_response_id = (
                getattr(attachment, "interaction_response_id", None)
                if attachment is not None
                else None
            )
            if attachment is not None and interaction_response_id is not None:
                private_row = (
                    await session.execute(
                        select(BotInteractionResponse, BotInteraction)
                        .select_from(BotInteraction)
                        .join(
                            BotInteractionResponse,
                            BotInteraction.id == BotInteractionResponse.interaction_id,
                        )
                        .where(
                            BotInteractionResponse.id == interaction_response_id,
                            BotInteractionResponse.ephemeral.is_(True),
                            BotInteractionResponse.deleted_at.is_(None),
                            BotInteraction.expires_at > datetime.now(UTC),
                        )
                        .with_for_update(
                            of=(BotInteraction, BotInteractionResponse), key_share=True
                        )
                    )
                ).one_or_none()
                if private_row is not None:
                    candidate_response, candidate_interaction = private_row
                    projections = candidate_response.payload.get("attachments", [])
                    if isinstance(projections, list):
                        attachment_ref = str(attachment.id)
                        refreshed: list[object] = []
                        changed = False
                        for projection in projections:
                            if (
                                isinstance(projection, dict)
                                and str(projection.get("id")) == attachment_ref
                            ):
                                refreshed.append(
                                    attachment_payload(attachment, include_lifecycle=False)
                                )
                                changed = True
                            else:
                                refreshed.append(projection)
                        if changed:
                            response_payload = dict(candidate_response.payload)
                            response_payload["attachments"] = refreshed
                            candidate_response.payload = response_payload
                            private_response = candidate_response
                            private_interaction = candidate_interaction
                            await session.commit()
            if attachment is not None:
                await _publish_attachment_update(session, redis, settings, attachment)
            if private_response is not None and private_interaction is not None:
                await publish_interaction_response_event(
                    redis,
                    private_interaction,
                    private_response,
                    "UPDATE",
                )
            return result
    finally:
        await redis.aclose()
        await engine.dispose()


@broker.task(task_name="media.process", retry_on_error=True, max_retries=3)
@observed_job("media.process")
async def media_process(attachment_id: int, origin_domain: str) -> str:
    async with _media_slot:
        return await _run_media_process(
            attachment_id,
            origin_domain,
            allow_slow_animation=False,
        )


@broker.task(task_name="media.process_animation", retry_on_error=True, max_retries=5)
@observed_job("media.process_animation")
async def media_process_animation(attachment_id: int, origin_domain: str) -> str:
    async with _media_slot:
        return await _run_media_process(
            attachment_id,
            origin_domain,
            allow_slow_animation=True,
        )


@broker.task(task_name="media.render_image", retry_on_error=True, max_retries=3)
@observed_job("media.render_image")
async def media_render_image(attachment_id: int, origin_domain: str, key: str, digest: str) -> str:
    async with _media_slot:
        return await _run_media_process(
            attachment_id,
            origin_domain,
            allow_slow_animation=False,
            render_input=RenderInput(key, digest, False),
        )


@broker.task(task_name="media.remove_background", retry_on_error=True, max_retries=3)
@observed_job("media.remove_background")
async def media_remove_background(
    attachment_id: int, origin_domain: str, key: str, digest: str
) -> str:
    async with _media_slot:
        return await _run_media_process(
            attachment_id,
            origin_domain,
            allow_slow_animation=False,
            render_input=RenderInput(key, digest, True),
        )


async def expire_interaction_attachments(
    session: AsyncSession,
    settings: Settings,
    *,
    interaction_ids: set[int],
    response_ids: set[int],
    now: datetime,
    limit: int = 300,
) -> list[Attachment]:
    """Release expired media grants, remote projections and local interaction files."""

    candidates = list(
        (
            await session.execute(
                select(
                    FederatedInteractionAttachmentGrant.grant_id,
                    FederatedInteractionAttachmentGrant.attachment_id,
                    FederatedInteractionAttachmentGrant.attachment_domain,
                )
                .where(FederatedInteractionAttachmentGrant.expires_at <= now)
                .order_by(
                    FederatedInteractionAttachmentGrant.attachment_domain,
                    FederatedInteractionAttachmentGrant.attachment_id,
                    FederatedInteractionAttachmentGrant.grant_id,
                )
                .limit(limit)
            )
        ).tuples()
    )
    local_files = (
        Attachment.origin_domain == settings.domain,
        Attachment.deleted_at.is_(None),
        or_(
            Attachment.interaction_id.in_(interaction_ids),
            Attachment.interaction_response_id.in_(response_ids),
        ),
    )
    attachment_ids = (
        set(await session.scalars(select(Attachment.id).where(*local_files)))
        if interaction_ids
        else set()
    )
    # A worker can reject any upload and release its quota. Take all media
    # references before the first quota lock, including files from grants.
    refs = {(domain, item_id) for _, item_id, domain in candidates}
    refs.update((settings.domain, item_id) for item_id in attachment_ids)
    for domain, item_id in sorted(refs):
        await lock_media_tombstone_ref(session, item_id, domain)

    local_purges: dict[int, Attachment] = {}
    for grant_id, attachment_id, attachment_domain in candidates:
        grant = await session.scalar(
            select(FederatedInteractionAttachmentGrant)
            .where(
                FederatedInteractionAttachmentGrant.grant_id == grant_id,
                FederatedInteractionAttachmentGrant.expires_at <= now,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if grant is None:
            continue
        attachment = await session.scalar(
            select(Attachment)
            .where(
                Attachment.id == attachment_id,
                Attachment.origin_domain == attachment_domain,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if attachment is not None and attachment_domain == settings.domain:
            if (
                attachment.deleted_at is None
                and attachment.message_id is None
                and attachment.interaction_id is None
                and attachment.interaction_response_id is None
                and attachment.asset_binding is None
            ):
                local_purges[attachment.id] = attachment
        elif attachment is not None and grant.destination_domain == settings.domain:
            event_id = hashlib.sha256(
                f"interaction-attachment-expiry:{grant.grant_id}".encode()
            ).hexdigest()
            await session.execute(
                pg_insert(RemoteMediaTombstone)
                .values(
                    origin_domain=attachment_domain,
                    attachment_id=attachment_id,
                    event_id=event_id,
                    deleted_at=now,
                    expires_at=now + timedelta(days=30),
                )
                .on_conflict_do_update(
                    index_elements=[
                        RemoteMediaTombstone.origin_domain,
                        RemoteMediaTombstone.attachment_id,
                    ],
                    set_={
                        "event_id": event_id,
                        "deleted_at": now,
                        "expires_at": now + timedelta(days=30),
                    },
                )
            )
            await session.delete(attachment)
        await session.delete(grant)
    if attachment_ids:
        rows = await session.scalars(
            select(Attachment)
            .where(*local_files, Attachment.id.in_(attachment_ids))
            .order_by(Attachment.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        local_purges.update((row.id, row) for row in rows)
    # Concurrent SKIP LOCKED batches can contain the same quota owners.
    purges = sorted(
        local_purges.values(),
        key=lambda item: (
            item.bot_installation_id or 0,
            item.bot_user_installation_id or 0,
            item.bot_dm_capability_id or 0,
            item.uploader_domain,
            item.uploader_id,
        ),
    )
    for attachment in purges:
        await discard_attachment(session, settings, attachment)
    return purges


async def expire_bot_interactions_batch(
    session: AsyncSession,
    settings: Settings,
    *,
    now: datetime,
    limit: int = 100,
) -> tuple[
    list[tuple[BotInteraction, BotInteractionResponse]],
    list[Attachment],
    int,
    set[str],
    set[str],
]:
    """Expire interaction tokens and remove their isolated response data."""

    # Federated input downloads lock admission before the media reference.
    await session.execute(
        delete(FederatedInteractionAdmissionGrant).where(
            FederatedInteractionAdmissionGrant.expires_at <= now
        )
    )
    expired_topics = {
        user_topic(str(user_domain), int(user_id))
        for user_id, user_domain in (
            await session.execute(
                select(
                    FederatedInteractionResponseLocator.user_id,
                    FederatedInteractionResponseLocator.user_domain,
                )
                .where(FederatedInteractionResponseLocator.expires_at <= now)
                .distinct()
            )
        ).all()
    }
    # Private signed envelopes and both local/received dispatch references are
    # secret-bearing projections. Their protocol deadline is authoritative;
    # generic federation retention must never extend it.
    await session.execute(
        delete(FederationEvent).where(
            FederationEvent.event_type == "bot.interaction.response",
            FederationEvent.expires_at <= now,
        )
    )
    await session.execute(
        delete(InteractionDispatchOutbox).where(InteractionDispatchOutbox.expires_at <= now)
    )
    await session.execute(
        delete(InteractionCreateDispatchOutbox).where(
            InteractionCreateDispatchOutbox.expires_at <= now
        )
    )

    # Both parent rows need writer serialization, but media workers holding
    # attachment locks must still be able to check their foreign keys.
    interactions = list(
        await session.scalars(
            select(BotInteraction)
            .where(
                BotInteraction.expires_at <= now,
                BotInteraction.status.in_(("pending", "deferred", "responded")),
            )
            .order_by(BotInteraction.expires_at, BotInteraction.id)
            .limit(limit)
            .with_for_update(skip_locked=True, key_share=True)
        )
    )
    interaction_by_id = {item.id: item for item in interactions}
    responses = list(
        await session.scalars(
            select(BotInteractionResponse)
            .where(
                BotInteractionResponse.interaction_id.in_(interaction_by_id),
                BotInteractionResponse.message_id.is_(None),
                BotInteractionResponse.message_domain.is_(None),
            )
            .order_by(
                BotInteractionResponse.interaction_id,
                BotInteractionResponse.sequence,
            )
            .with_for_update(key_share=True)
        )
    )
    response_ids = {item.id for item in responses}
    attachments = await expire_interaction_attachments(
        session,
        settings,
        interaction_ids=set(interaction_by_id),
        response_ids=response_ids,
        now=now,
    )

    if response_ids:
        # Private poll votes contain user identities and follow the same hard
        # 15-minute retention boundary as the isolated response payload.
        await session.execute(
            delete(BotInteractionPoll).where(BotInteractionPoll.response_id.in_(response_ids))
        )

    expired_events: list[tuple[BotInteraction, BotInteractionResponse]] = []
    relay_destinations: set[str] = set()
    for response in responses:
        response.payload = {}
        response.deleted_at = response.deleted_at or now
        interaction = interaction_by_id[response.interaction_id]
        destination = await queue_interaction_response_event(
            session,
            settings,
            interaction,
            response,
            "DELETE",
        )
        if destination is not None:
            relay_destinations.add(destination)
        expired_events.append((interaction, response))
    for interaction in interactions:
        expired_topics.add(user_topic(interaction.user_domain, interaction.user_id))
        interaction.status = "expired"
        interaction.token_hash = None
        interaction.dispatch_fingerprint = None
        interaction.response_grant_id = None
        interaction.payload = {}
        interaction.encrypted_payload = None
    await session.execute(
        delete(FederatedInteractionResponseLocator).where(
            FederatedInteractionResponseLocator.expires_at <= now - timedelta(days=1)
        )
    )
    await session.commit()
    return (
        expired_events,
        attachments,
        len(interactions),
        relay_destinations,
        expired_topics,
    )


@broker.task(task_name="bots.interaction_expiry_sweep", schedule=[{"cron": "* * * * *"}])
@observed_job("bots.interaction_expiry_sweep")
async def bot_interaction_expiry_sweep() -> int:
    """Enforce the interaction-token deadline and ephemeral-data retention."""

    settings = get_settings()
    engine, sessionmaker = create_engine_and_sessionmaker(settings.database_url.get_secret_value())
    redis = broker_client(settings.dragonfly_url.get_secret_value())
    try:
        async with sessionmaker() as session:
            (
                events,
                attachments,
                expired_count,
                relay_destinations,
                expired_topics,
            ) = await expire_bot_interactions_batch(
                session,
                settings,
                now=datetime.now(UTC),
            )
        for interaction, response in events:
            await publish_interaction_response_event(redis, interaction, response, "DELETE")
        for destination in relay_destinations:
            await enqueue_best_effort(federation_deliver, destination)
        await wake_interaction_dispatch_outbox()
        await purge_expired_interaction_response_streams(
            redis,
            expired_topics,
            now=datetime.now(UTC),
        )
        for attachment in attachments:
            await enqueue_best_effort(
                media_local_purge,
                attachment.id,
                attachment.origin_domain,
            )
        if expired_count == 100:
            await enqueue_best_effort(bot_interaction_expiry_sweep)
        return expired_count
    finally:
        await redis.aclose()
        await engine.dispose()


@broker.task(task_name="media.processing_sweep", schedule=[{"cron": "* * * * *"}])
@observed_job("media.processing_sweep")
async def media_processing_sweep() -> int:
    """Recover finalized uploads whose best-effort processing wake was lost."""

    from app.safety.enforcement import pending_attachment_review

    settings = get_settings()
    engine, sessionmaker = create_engine_and_sessionmaker(settings.database_url.get_secret_value())
    redis = broker_client(settings.dragonfly_url.get_secret_value())
    cursor = f"media:processing-sweep:{settings.domain}"
    limit = 100
    try:
        # Walk toward older IDs so new uploads cannot extend a pass. The
        # cursor is disposable: losing it only restarts the scan.
        before = await redis.get(cursor)
        async with sessionmaker() as session:
            refs = (
                await session.execute(
                    select(Attachment.id, Attachment.origin_domain)
                    .where(
                        Attachment.origin_domain == settings.domain,
                        Attachment.id < int(before) if before is not None else true(),
                        Attachment.finalized_at.is_not(None),
                        Attachment.deleted_at.is_(None),
                        ~pending_attachment_review(),
                        or_(
                            Attachment.scan_status.in_(("pending", "failed")),
                            and_(
                                Attachment.scan_status == "clean",
                                Attachment.detected_content_type.in_(("image/gif", "image/webp")),
                                Attachment.variants["thumbnail_128"]["processing_version"]
                                .as_integer()
                                .is_distinct_from(IMAGE_PIPELINE_VERSION),
                            ),
                        ),
                    )
                    .order_by(Attachment.id.desc())
                    .limit(limit + 1)
                )
            ).all()
        batch = refs[:limit]
        for attachment_id, origin_domain in batch:
            await enqueue_best_effort(media_process, attachment_id, origin_domain)
        if len(refs) > limit:
            await redis.set(cursor, str(batch[-1].id), ex=3600)
        else:
            await redis.delete(cursor)
        return len(batch)
    finally:
        await redis.aclose()
        await engine.dispose()


@broker.task(
    task_name="media.terminal_tombstone_sweep",
    schedule=[{"cron": "23 * * * *"}],
    retry_on_error=True,
    max_retries=3,
)
@observed_job("media.terminal_tombstone_sweep")
async def media_terminal_tombstone_sweep(after_attachment_id: int = 0) -> int:
    """Repair durable media invalidation state missed by an interrupted worker.

    The normal verdict path queues the signed tombstone in the verdict
    transaction. This bounded traversal also covers rows created before that
    invariant, ordinary message deletions awaiting object purge, attachments
    whose message binding appeared later, and proxy uploads disclosed before a
    binding ever returned. Persistent source events make repeated hourly passes
    idempotent while allowing newly discovered replica destinations and fresh
    signing-key generations to be added.
    """

    if not 0 <= after_attachment_id <= (1 << 63) - 1:
        raise ValueError("invalid terminal attachment repair cursor")
    settings = get_settings()
    engine, sessionmaker = create_engine_and_sessionmaker(settings.database_url.get_secret_value())
    processed = 0
    cursor = after_attachment_id
    redis: Redis | None = None
    try:
        async with sessionmaker() as session:
            current_key_id = await session.scalar(
                select(Instance.current_key_id).where(Instance.is_self.is_(True))
            )
        if not isinstance(current_key_id, str) or not current_key_id:
            raise RuntimeError("local federation signing identity is unavailable")
        # First repair authoritative deletions whose transaction predates (or
        # was interrupted before) creation of the independent source row. A
        # terminal public asset may already have a source row backfilled by
        # the f8 migration, so independently select every still-bound terminal
        # asset and repair its public projection in the same transaction.
        missing_source = ~exists(
            select(MediaTombstoneSource.attachment_id).where(
                MediaTombstoneSource.attachment_id == Attachment.id,
                MediaTombstoneSource.attachment_domain == Attachment.origin_domain,
            )
        )
        authoritative_deletion = or_(
            Attachment.deleted_at.is_not(None),
            exists(
                select(Message.id).where(
                    Message.id == Attachment.message_id,
                    Message.origin_domain == Attachment.message_domain,
                    Message.deleted_at.is_not(None),
                )
            ),
        )
        bound_duplicate = aliased(Attachment)
        duplicate_missing_source = ~exists(
            select(MediaTombstoneSource.attachment_id).where(
                MediaTombstoneSource.attachment_id == bound_duplicate.id,
                MediaTombstoneSource.attachment_domain == bound_duplicate.origin_domain,
            )
        )
        terminal_digest_binding = and_(
            Attachment.content_sha256.is_not(None),
            Attachment.scan_status.in_(TERMINAL_ATTACHMENT_STATUSES),
            exists(
                select(bound_duplicate.id).where(
                    bound_duplicate.origin_domain == settings.domain,
                    bound_duplicate.content_sha256 == Attachment.content_sha256,
                    or_(
                        bound_duplicate.asset_binding.is_not(None),
                        and_(
                            bound_duplicate.purpose != "attachment",
                            bound_duplicate.scan_status == "clean",
                            bound_duplicate.deleted_at.is_(None),
                            duplicate_missing_source,
                        ),
                    ),
                )
            ),
        )
        repair_candidate = or_(
            and_(missing_source, authoritative_deletion),
            and_(
                missing_source,
                Attachment.purpose != "attachment",
                Attachment.scan_status.in_(TERMINAL_ATTACHMENT_STATUSES),
            ),
            terminal_digest_binding,
        )
        while True:
            async with sessionmaker() as session:
                candidates = list(
                    await session.scalars(
                        select(Attachment)
                        .where(
                            Attachment.origin_domain == settings.domain,
                            Attachment.id > cursor,
                            repair_candidate,
                        )
                        .order_by(Attachment.id)
                        .limit(100)
                    )
                )
                if not candidates:
                    break
                delivery_wakes: set[str] = set()
                asset_invalidations: list[TerminalAssetInvalidation] = []
                digest_repair_wakes: set[str] = set()
                repaired = 0
                for candidate in candidates:
                    # Match the normal media lifecycle ordering: advisory ref
                    # fence first, then the Attachment row. Re-evaluate the
                    # candidate under FOR UPDATE so an asset replaced while
                    # this page was being scanned is never cleared by stale
                    # rollout-repair state.
                    await lock_media_tombstone_ref(
                        session,
                        candidate.id,
                        candidate.origin_domain,
                    )
                    attachment = await session.scalar(
                        select(Attachment)
                        .where(
                            Attachment.id == candidate.id,
                            Attachment.origin_domain == candidate.origin_domain,
                            Attachment.origin_domain == settings.domain,
                            repair_candidate,
                        )
                        .with_for_update()
                        .execution_options(populate_existing=True)
                    )
                    if attachment is None:
                        continue
                    if (
                        attachment.scan_status in TERMINAL_ATTACHMENT_STATUSES
                        and valid_content_digest(attachment.content_sha256)
                    ):
                        # This traversal already owns Attachment, so it must
                        # never wait behind a bind that may be replacing this
                        # same row under the digest fence.
                        if not await try_lock_asset_digest(
                            session,
                            attachment.content_sha256,
                        ):
                            continue
                        digest_repair_wakes.add(attachment.content_sha256)
                        if attachment.asset_binding is not None:
                            invalidation = await invalidate_terminal_asset_binding(
                                session,
                                settings,
                                attachment,
                            )
                            if invalidation is not None:
                                asset_invalidations.append(invalidation)
                    delivery_wakes.update(
                        await queue_terminal_attachment_tombstone(
                            session,
                            settings,
                            attachment,
                            force_authoritative=(
                                attachment.scan_status in TERMINAL_ATTACHMENT_STATUSES
                            ),
                        )
                    )
                    repaired += 1
                await session.commit()
                for destination in sorted(delivery_wakes):
                    await enqueue_best_effort(federation_deliver, destination)
                for digest in sorted(digest_repair_wakes):
                    await enqueue_best_effort(media_terminal_asset_digest_repair, digest)
                if asset_invalidations:
                    if redis is None:
                        redis = broker_client(settings.dragonfly_url.get_secret_value())
                    for invalidation in asset_invalidations:
                        await _publish_terminal_asset_invalidation(
                            session,
                            redis,
                            invalidation,
                        )
            processed += repaired
            cursor = candidates[-1].id
            if len(candidates) < 100:
                break

        # Key rollover is driven by the bounded source table, not Attachment.
        # It therefore survives hard message/channel/guild cascades and queues
        # exactly one fresh generation to every durable destination.
        cursor = after_attachment_id
        while True:
            async with sessionmaker() as session:
                sources = list(
                    await session.scalars(
                        select(MediaTombstoneSource)
                        .where(
                            MediaTombstoneSource.attachment_domain == settings.domain,
                            MediaTombstoneSource.attachment_id > cursor,
                            or_(
                                MediaTombstoneSource.generation == 0,
                                MediaTombstoneSource.key_id != current_key_id,
                                ~exists(
                                    select(FederationEvent.event_id).where(
                                        FederationEvent.origin_domain
                                        == MediaTombstoneSource.attachment_domain,
                                        FederationEvent.event_id == MediaTombstoneSource.event_id,
                                    )
                                ),
                            ),
                        )
                        .order_by(MediaTombstoneSource.attachment_id)
                        .limit(100)
                    )
                )
                if not sources:
                    break
                rotation_wakes: set[str] = set()
                for source in sources:
                    rotation_wakes.update(
                        await queue_media_delete_tombstone(
                            session,
                            settings,
                            attachment_id=source.attachment_id,
                            attachment_domain=source.attachment_domain,
                            destinations=set(),
                        )
                    )
                await session.commit()
            for destination in sorted(rotation_wakes):
                await enqueue_best_effort(federation_deliver, destination)
            processed += len(sources)
            cursor = sources[-1].attachment_id
            if len(sources) < 100:
                break

        # The source row is also a durable local-object deletion intent. This
        # repairs a lost best-effort purge wake after ordinary message or hard
        # guild deletion without rescanning already terminal Attachment rows.
        cursor = after_attachment_id
        while True:
            async with sessionmaker() as session:
                purge_refs = (
                    await session.execute(
                        select(Attachment.id, Attachment.origin_domain)
                        .join(
                            MediaTombstoneSource,
                            (MediaTombstoneSource.attachment_id == Attachment.id)
                            & (MediaTombstoneSource.attachment_domain == Attachment.origin_domain),
                        )
                        .where(
                            Attachment.origin_domain == settings.domain,
                            Attachment.id > cursor,
                            Attachment.deleted_at.is_(None),
                        )
                        .order_by(Attachment.id)
                        .limit(100)
                    )
                ).all()
            if not purge_refs:
                break
            for attachment_id, origin_domain in purge_refs:
                await enqueue_best_effort(media_local_purge, attachment_id, origin_domain)
            processed += len(purge_refs)
            cursor = purge_refs[-1][0]
            if len(purge_refs) < 100:
                break
        return processed
    finally:
        if redis is not None:
            await redis.aclose()
        await engine.dispose()


@broker.task(task_name="media.blob_backfill", schedule=[{"cron": "*/5 * * * *"}])
@observed_job("media.blob_backfill")
async def media_blob_backfill() -> int:
    from app.media.blobs import backfill
    from app.media.storage import S3Storage

    settings = get_settings()
    engine, factory = create_engine_and_sessionmaker(settings.database_url.get_secret_value())
    redis = broker_client(settings.dragonfly_url.get_secret_value(), decode_responses=True)
    try:
        async with factory() as session:
            return await backfill(session, settings, S3Storage(settings), limit=20, redis=redis)
    finally:
        await redis.aclose()
        await engine.dispose()


@broker.task(task_name="media.blob_gc", schedule=[{"cron": "* * * * *"}])
@observed_job("media.blob_gc")
async def media_blob_gc() -> int:
    from app.media.blobs import sweep_blobs
    from app.media.storage import S3Storage

    settings = get_settings()
    engine, sessionmaker = create_engine_and_sessionmaker(settings.database_url.get_secret_value())
    try:
        async with sessionmaker() as session:
            return await sweep_blobs(session, settings, S3Storage(settings))
    finally:
        await engine.dispose()


@broker.task(task_name="media.orphan_gc", schedule=[{"cron": "*/15 * * * *"}])
@observed_job("media.orphan_gc")
async def media_orphan_gc() -> int:
    settings = get_settings()
    engine, sessionmaker = create_engine_and_sessionmaker(settings.database_url.get_secret_value())
    try:
        async with sessionmaker() as session:
            return await sweep_orphan_uploads(session, settings)
    finally:
        await engine.dispose()


@broker.task(task_name="media.cache_gc", schedule=[{"cron": "*/5 * * * *"}])
@observed_job("media.cache_gc")
async def media_cache_gc() -> int:
    settings = get_settings()
    engine, sessionmaker = create_engine_and_sessionmaker(settings.database_url.get_secret_value())
    try:
        async with sessionmaker() as session:
            return await enforce_remote_cache_limit(session, settings)
    finally:
        await engine.dispose()


async def moderation_expiry_sweep_in_session(
    session: AsyncSession,
    redis: Redis,
    settings: Settings,
    *,
    now: datetime | None = None,
) -> dict[str, int]:
    """Expire sanctions without making authorization depend on this scheduler."""

    current = now or datetime.now(UTC)
    expired_bans = int(
        getattr(
            await session.execute(delete(Ban).where(Ban.expires_at <= current)),
            "rowcount",
            0,
        )
        or 0
    )
    expired_instance_bans = int(
        getattr(
            await session.execute(
                delete(GuildInstanceBan).where(GuildInstanceBan.expires_at <= current)
            ),
            "rowcount",
            0,
        )
        or 0
    )
    members = list(
        await session.scalars(
            select(GuildMember)
            .join(
                Guild,
                (Guild.id == GuildMember.guild_id)
                & (Guild.origin_domain == GuildMember.guild_domain),
            )
            .where(
                Guild.origin_domain == settings.domain,
                GuildMember.timeout_indefinite.is_(False),
                GuildMember.timeout_until <= current,
            )
            .order_by(GuildMember.timeout_until)
            .limit(500)
            .with_for_update(skip_locked=True)
        )
    )
    touched: list[tuple[Guild, GuildMember]] = []
    for member in members:
        guild = await session.scalar(
            select(Guild)
            .where(
                Guild.id == member.guild_id,
                Guild.origin_domain == member.guild_domain,
            )
            .with_for_update()
        )
        if guild is None:
            continue
        owner = await guild_authority_owner(session, settings, guild)
        member.timeout_until = None
        member.timeout_indefinite = False
        member.timeout_reason = None
        member.member_version += 1
        await queue_guild_mutation(
            session,
            settings,
            guild,
            owner,
            "guild.member.update",
            {
                "member": {
                    "user": {
                        "id": str(member.user_id),
                        "origin_domain": member.user_domain,
                    },
                    "nickname": member.nickname,
                    "timeout_until": None,
                    "timeout_indefinite": False,
                    "member_version": str(member.member_version),
                }
            },
            snapshot_required=True,
        )
        touched.append((guild, member))
    purged_replica_private_state = await purge_remote_member_private_state(session, settings)
    await session.commit()
    for guild, member in touched:
        await wake_queued_guild_federation(guild)
        await publish_dispatch(
            redis,
            guild_topic(guild.origin_domain, guild.id),
            "GUILD_MEMBER_UPDATE",
            {
                "guild_id": str(guild.id),
                "guild_domain": guild.origin_domain,
                "user_id": str(member.user_id),
                "user_domain": member.user_domain,
                "timeout_until": None,
                "timeout_indefinite": False,
                "timeout_reason": None,
            },
        )
    return {
        "bans": expired_bans,
        "instance_bans": expired_instance_bans,
        "timeouts": len(touched),
        "replica_private_state": purged_replica_private_state,
    }


async def purge_remote_member_private_state(
    session: AsyncSession,
    settings: Settings,
    *,
    limit: int = 500,
) -> int:
    """Boundedly erase private authority state retained by older replicas."""

    members = list(
        await session.scalars(
            select(GuildMember)
            .join(
                Guild,
                (Guild.id == GuildMember.guild_id)
                & (Guild.origin_domain == GuildMember.guild_domain),
            )
            .where(
                Guild.origin_domain != settings.domain,
                or_(GuildMember.timeout_reason.is_not(None), GuildMember.voice_flags != 0),
            )
            .order_by(GuildMember.guild_domain, GuildMember.guild_id, GuildMember.user_id)
            .limit(max(1, min(limit, 500)))
            .with_for_update(skip_locked=True)
        )
    )
    for member in members:
        member.timeout_reason = None
        member.voice_flags = 0
    if members:
        await session.flush()
    return len(members)


@broker.task(task_name="moderation.expiry_sweep", schedule=[{"cron": "* * * * *"}])
@observed_job("moderation.expiry_sweep")
async def moderation_expiry_sweep() -> dict[str, int]:
    settings = get_settings()
    engine, sessionmaker = create_engine_and_sessionmaker(settings.database_url.get_secret_value())
    redis = broker_client(settings.dragonfly_url.get_secret_value(), decode_responses=True)
    try:
        async with sessionmaker() as session:
            return await moderation_expiry_sweep_in_session(session, redis, settings)
    finally:
        await redis.aclose()
        await engine.dispose()


@broker.task(task_name="media.remote_purge", retry_on_error=True, max_retries=5)
@observed_job("media.remote_purge")
async def media_remote_purge(origin_domain: str, attachment_id: int) -> int:
    settings = get_settings()
    origin_domain = normalize_domain(origin_domain)
    if origin_domain == settings.domain or not 0 <= attachment_id <= (1 << 63) - 1:
        raise ValueError("invalid remote attachment identity")
    engine, sessionmaker = create_engine_and_sessionmaker(settings.database_url.get_secret_value())
    try:
        async with sessionmaker() as session:
            return await purge_remote_attachment_cache(
                session, settings, origin_domain, attachment_id
            )
    finally:
        await engine.dispose()


@broker.task(task_name="media.local_purge", retry_on_error=True, max_retries=5)
@observed_job("media.local_purge")
async def media_local_purge(attachment_id: int, origin_domain: str) -> str:
    settings = get_settings()
    if origin_domain != settings.domain or not 0 <= attachment_id <= (1 << 63) - 1:
        raise ValueError("invalid local attachment identity")
    engine, sessionmaker = create_engine_and_sessionmaker(settings.database_url.get_secret_value())
    try:
        async with sessionmaker() as session:
            return await purge_local_attachment(session, settings, attachment_id, origin_domain)
    finally:
        await engine.dispose()


@broker.task(task_name="media.retention", schedule=[{"cron": "31 4 * * *"}])
@observed_job("media.retention")
async def media_retention() -> int:
    settings = get_settings()
    engine, sessionmaker = create_engine_and_sessionmaker(settings.database_url.get_secret_value())
    try:
        async with sessionmaker() as session:
            return await retention_sweep(session, settings)
    finally:
        await engine.dispose()


@broker.task(task_name="safety.evidence_retry", schedule=[{"cron": "* * * * *"}])
@observed_job("safety.evidence_retry")
async def safety_evidence_retry() -> int:
    from app.safety.service import drain_buffered_evidence, import_legacy_reports

    settings = get_settings()
    if settings.safety_evidence_key is None:
        return 0
    engine, sessionmaker = create_engine_and_sessionmaker(settings.database_url.get_secret_value())
    try:
        async with sessionmaker() as session:
            await import_legacy_reports(session, settings)
            copied = await drain_buffered_evidence(session, settings)
            await session.commit()
            return copied
    finally:
        await engine.dispose()


@broker.task(task_name="safety.media_removal", schedule=[{"cron": "* * * * *"}])
@observed_job("safety.media_removal")
async def safety_media_removal() -> int:
    from app.safety.removal import retry_case_removals

    settings = get_settings()
    engine, sessionmaker = create_engine_and_sessionmaker(settings.database_url.get_secret_value())
    try:
        async with sessionmaker() as session:
            attempted = await retry_case_removals(session, settings)
            await session.commit()
            return attempted
    finally:
        await engine.dispose()


@broker.task(task_name="safety.retention", schedule=[{"cron": "47 4 * * *"}])
@observed_job("safety.retention")
async def safety_retention() -> int:
    from app.db.bot_models import InstanceAuditEvent
    from app.safety.models import ChildSafetyCase
    from app.safety.service import can_dispose, dispose_evidence

    settings = get_settings()
    if settings.safety_evidence_key is None:
        return 0
    snowflake = _worker_snowflake
    if snowflake is None:
        raise RuntimeError("safety retention requires the worker Snowflake lease")
    engine, sessionmaker = create_engine_and_sessionmaker(settings.database_url.get_secret_value())
    disposed = 0
    try:
        async with sessionmaker() as session:
            cases = list(
                await session.scalars(
                    select(ChildSafetyCase)
                    .where(
                        ChildSafetyCase.closed_at.is_not(None),
                        ChildSafetyCase.disposed_at.is_(None),
                        ChildSafetyCase.status.in_(["confirmed", "dismissed"]),
                        or_(
                            ChildSafetyCase.status == "dismissed",
                            ChildSafetyCase.removal_completed_at.is_not(None),
                        ),
                        or_(
                            ChildSafetyCase.status == "dismissed",
                            ChildSafetyCase.completed_submission_at.is_not(None),
                        ),
                        text(
                            "NOT jsonb_path_exists(child_safety_cases.holds, "
                            "'$[*] ? (!exists(@.released_at) || @.released_at == null)')"
                        ),
                        or_(
                            ChildSafetyCase.retain_until.is_(None),
                            ChildSafetyCase.retain_until <= datetime.now(UTC),
                        ),
                    )
                    .order_by(ChildSafetyCase.id)
                    .with_for_update(skip_locked=True)
                    .limit(100)
                )
            )
            for case in cases:
                if not can_dispose(case):
                    continue
                await dispose_evidence(session, settings, case)
                session.add(
                    InstanceAuditEvent(
                        id=await snowflake.mint(),
                        actor_kind="system",
                        action="admin.safety.evidence.expired",
                        target_type="child_safety_case",
                        target_ref=str(case.id),
                        detail={},
                    )
                )
                disposed += 1
            await session.commit()
        return disposed
    finally:
        await engine.dispose()


@broker.task(task_name="cache.warmup")
@observed_job("cache.warmup")
async def cache_warmup() -> None:
    settings = get_settings()
    engine, sessionmaker = create_engine_and_sessionmaker(settings.database_url.get_secret_value())
    redis = broker_client(settings.dragonfly_url.get_secret_value(), decode_responses=True)
    try:
        await warm_identify_cache(redis, sessionmaker, settings)
    finally:
        await redis.aclose()
        await engine.dispose()


@broker.task(task_name="federation.deliver")
@observed_job("federation.deliver")
async def federation_deliver(destination: str, *, check_recovery: bool = False) -> int:
    settings = get_settings()
    engine, sessionmaker = create_engine_and_sessionmaker(settings.database_url.get_secret_value())
    redis = broker_client(settings.dragonfly_url.get_secret_value())
    try:
        return await drain_destination(
            sessionmaker,
            settings,
            destination,
            redis,
            check_recovery=check_recovery,
            wake_next=lambda: enqueue_best_effort(
                federation_deliver, destination, check_recovery=check_recovery
            ),
        )
    finally:
        await redis.aclose()
        await engine.dispose()


@broker.task(task_name="announcements.crosspost_deliver")
@observed_job("announcements.crosspost_deliver")
async def announcement_crosspost_deliver(
    source_message_id: int,
    source_message_domain: str,
    follow_id: int,
    follow_authority_domain: str | None = None,
) -> int:
    """Deliver one persisted follower job; its own ledger owns all retries.

    The optional authority is a rolling-upgrade bridge for tasks queued before
    follow identities became domain-qualified.  Such a task is safe only while
    its old three-part identity still resolves to exactly one source receipt.
    """

    from app.api.channels import deliver_federated_announcement_crosspost_job
    from app.db.models import FederatedMessageCrosspost

    settings = get_settings()
    source_message_domain = normalize_domain(source_message_domain)
    if follow_authority_domain is not None:
        follow_authority_domain = normalize_domain(follow_authority_domain)
    engine, sessionmaker = create_engine_and_sessionmaker(settings.database_url.get_secret_value())
    try:
        async with sessionmaker() as session:
            if follow_authority_domain is None:
                legacy_authorities = list(
                    await session.scalars(
                        select(FederatedMessageCrosspost.follow_authority_domain)
                        .where(
                            FederatedMessageCrosspost.source_message_id == source_message_id,
                            FederatedMessageCrosspost.source_message_domain
                            == source_message_domain,
                            FederatedMessageCrosspost.follow_id == follow_id,
                            FederatedMessageCrosspost.local_role == "source",
                        )
                        .distinct()
                        .limit(2)
                    )
                )
                if len(legacy_authorities) != 1:
                    return 0
                follow_authority_domain = normalize_domain(legacy_authorities[0])
            status, delivery_wake = await deliver_federated_announcement_crosspost_job(
                session,
                settings,
                source_message_id=source_message_id,
                source_message_domain=source_message_domain,
                follow_id=follow_id,
                follow_authority_domain=follow_authority_domain,
            )
        if delivery_wake is not None:
            await enqueue_best_effort(federation_deliver, delivery_wake)
        return int(status == "delivered")
    finally:
        await engine.dispose()


@broker.task(
    task_name="announcements.crosspost_delivery_sweep",
    schedule=[{"cron": "* * * * *"}],
)
@observed_job("announcements.crosspost_delivery_sweep")
async def announcement_crosspost_delivery_sweep() -> int:
    """Recover pending jobs when a post-commit task wake was lost."""

    from app.db.models import FederatedMessageCrosspost

    settings = get_settings()
    engine, sessionmaker = create_engine_and_sessionmaker(settings.database_url.get_secret_value())
    try:
        async with sessionmaker() as session:
            jobs = list(
                (
                    await session.execute(
                        select(
                            FederatedMessageCrosspost.source_message_id,
                            FederatedMessageCrosspost.source_message_domain,
                            FederatedMessageCrosspost.follow_id,
                            FederatedMessageCrosspost.follow_authority_domain,
                        )
                        .where(
                            FederatedMessageCrosspost.local_role == "source",
                            FederatedMessageCrosspost.delivery_status.in_({"pending", "retry"}),
                            FederatedMessageCrosspost.next_retry_at <= datetime.now(UTC),
                        )
                        .order_by(FederatedMessageCrosspost.next_retry_at)
                        .limit(500)
                    )
                ).tuples()
            )
        for source_id, source_domain, follow_id, follow_authority_domain in jobs:
            await enqueue_best_effort(
                announcement_crosspost_deliver,
                source_id,
                source_domain,
                follow_id,
                follow_authority_domain,
            )
        return len(jobs)
    finally:
        await engine.dispose()


@broker.task(
    task_name="announcements.follow_reconcile",
    schedule=[{"cron": "* * * * *"}],
)
@observed_job("announcements.follow_reconcile")
async def announcement_follow_reconcile() -> int:
    """Reject prepares that never completed their durable authority hand-off."""

    from app.api.channels import reconcile_expired_announcement_follow_prepares

    settings = get_settings()
    engine, sessionmaker = create_engine_and_sessionmaker(settings.database_url.get_secret_value())
    try:
        async with sessionmaker() as session:
            destinations = await reconcile_expired_announcement_follow_prepares(
                session,
                settings,
            )
        for destination in sorted(destinations):
            await enqueue_best_effort(federation_deliver, destination)
        return len(destinations)
    finally:
        await engine.dispose()


@broker.task(task_name="federation.guild_sync", retry_on_error=True, max_retries=5)
@observed_job("federation.guild_sync")
async def federation_guild_sync(origin: str, guild_id: int) -> int:
    """Recover a replica outside the latency-sensitive federation API pool."""

    settings = get_settings()
    origin = normalize_domain(origin)
    if origin == settings.domain or not 0 <= guild_id <= (1 << 63) - 1:
        raise ValueError("invalid replicated guild identity")
    engine, sessionmaker = create_engine_and_sessionmaker(settings.database_url.get_secret_value())
    redis = broker_client(settings.dragonfly_url.get_secret_value())
    try:
        async with sessionmaker() as session:
            # Coalesce duplicate sender retries for the same replica and bound a
            # malicious/slow home across all history and snapshot pages.
            admitted = await session.scalar(
                select(
                    func.pg_try_advisory_xact_lock(
                        func.hashtextextended(f"kaede-guild-sync:{origin}:{guild_id}", 0)
                    )
                )
            )
            if admitted is not True:
                # Duplicate gap/sweep wakeups coalesce without pinning a DB
                # connection behind a slow peer. The active sync or next sweep
                # retains responsibility for convergence.
                return 0
            guild = await session.get(Guild, (guild_id, origin))
            if guild is None:
                return 0
            revoked_user_ids: list[int] = []
            async with asyncio.timeout(30):
                messages = await synchronize_guild(
                    session, settings, guild, revoked_user_ids=revoked_user_ids
                )
            tombstone_destinations: set[str] = set()
            terminal_attachment_refs = await terminal_attachment_refs_for_messages(
                session,
                settings,
                {(message.id, message.origin_domain) for message in messages},
            )
            for attachment_ref in terminal_attachment_refs:
                terminal_attachment = await session.get(Attachment, attachment_ref)
                if terminal_attachment is not None:
                    tombstone_destinations.update(
                        await queue_terminal_attachment_tombstone(
                            session,
                            settings,
                            terminal_attachment,
                        )
                    )
            # ``updated_at`` is populated by a SQL expression on UPDATE.  A
            # flush therefore expires it even though worker sessions use
            # ``expire_on_commit=False``.  Materialize every ORM-derived
            # dispatch before the commit; publishing still happens afterwards,
            # so clients can never observe state that failed to commit.
            await session.flush()
            await session.refresh(guild)
            guild_dispatch = guild_payload(guild)
            message_dispatches: list[tuple[tuple[int, str], dict[str, object]]] = []
            for message in messages:
                await session.refresh(message)
                message_dispatches.append(
                    (
                        (message.id, message.origin_domain),
                        await render_message_payload(session, message),
                    )
                )
            await session.commit()
            for destination in sorted(tombstone_destinations):
                await enqueue_best_effort(federation_deliver, destination)
            channel_ids = list(
                await session.scalars(
                    select(Channel.id).where(
                        Channel.guild_id == guild_id,
                        Channel.guild_domain == origin,
                    )
                )
            )
            if channel_ids:
                await redis.delete(
                    *(f"channel:last_message:{origin}:{channel_id}" for channel_id in channel_ids)
                )
            if revoked_user_ids:
                for user_id in revoked_user_ids:
                    await publish_dispatch(
                        redis,
                        user_topic(settings.domain, user_id),
                        "GUILD_DELETE",
                        {"id": str(guild_id), "origin_domain": origin},
                    )
                return 0
            await publish_dispatch(
                redis,
                guild_topic(origin, guild_id),
                "GUILD_UPDATE",
                guild_dispatch,
            )
            for message_ref, message_dispatch in message_dispatches:
                await publish_dispatch(
                    redis,
                    guild_topic(origin, guild_id),
                    "MESSAGE_CREATE",
                    message_dispatch,
                )
                await enqueue_best_effort(mentions_fanout, *message_ref)
            await enqueue_best_effort(federation_history_sync_guild, guild_id, origin)
            return len(message_dispatches)
    finally:
        await redis.aclose()
        await engine.dispose()


@broker.task(task_name="federation.outbox_sweep", schedule=[{"cron": "* * * * *"}])
@observed_job("federation.outbox_sweep")
async def federation_outbox_sweep() -> int:
    settings = get_settings()
    engine, sessionmaker = create_engine_and_sessionmaker(settings.database_url.get_secret_value())
    redis = broker_client(settings.dragonfly_url.get_secret_value())
    try:
        async with sessionmaker() as session:
            await repair_terminal_room_delivery_acks(session)
            await repair_guild_media_delete_request_acks(session)
            terminal_room_wakes = await rotate_terminal_room_deletions(
                session,
                settings,
            )
            guild_media_delete_wakes = await rotate_guild_media_delete_requests(
                session,
                settings,
            )
            await expire_stale_outbox(session, settings, redis)
            rearmed = await rearm_failed_media_delete_outbox(session)
            await session.commit()
            destinations = sorted(
                terminal_room_wakes
                | guild_media_delete_wakes
                | rearmed
                | set(await due_destinations(session))
            )
        for destination in destinations:
            await enqueue_best_effort(federation_deliver, destination, check_recovery=True)
        return len(destinations)
    finally:
        await redis.aclose()
        await engine.dispose()


@broker.task(task_name="bots.runtime_target_recovery_sweep", schedule=[{"cron": "* * * * *"}])
@observed_job("bots.runtime_target_recovery_sweep")
async def bot_runtime_target_recovery_sweep() -> int:
    """Recover upgraded federated installs that lack signed runtime state."""

    settings = get_settings()
    engine, sessionmaker = create_engine_and_sessionmaker(settings.database_url.get_secret_value())
    try:
        async with sessionmaker() as session:
            recovered, destinations = await recover_incomplete_application_runtime_targets(
                session,
                settings,
            )
            await session.commit()
        for destination in sorted(destinations):
            await enqueue_best_effort(federation_deliver, destination)
        return recovered
    finally:
        await engine.dispose()


@broker.task(task_name="bots.user_installation_lease_sweep", schedule=[{"cron": "* * * * *"}])
@observed_job("bots.user_installation_lease_sweep")
async def bot_user_installation_lease_sweep() -> int:
    """Converge expired foreign user-install mirrors and derived access."""

    settings = get_settings()
    engine, sessionmaker = create_engine_and_sessionmaker(settings.database_url.get_secret_value())
    redis = broker_client(settings.dragonfly_url.get_secret_value())
    try:
        async with sessionmaker() as session:
            expired, destinations, paused_channels = await expire_foreign_user_installation_leases(
                session,
                redis,
                settings,
            )
            await session.commit()
            await publish_e2ee_policy_updates(session, redis, settings, paused_channels)
        await wake_application_target_deliveries(destinations)
        return expired
    finally:
        await redis.aclose()
        await engine.dispose()


@broker.task(task_name="federation.guild_sync_sweep", schedule=[{"cron": "* * * * *"}])
@observed_job("federation.guild_sync_sweep")
async def federation_guild_sync_sweep() -> int:
    """Retry durable replica reconciliation when a direct task wake was lost."""

    settings = get_settings()
    engine, sessionmaker = create_engine_and_sessionmaker(settings.database_url.get_secret_value())
    try:
        async with sessionmaker() as session:
            replicas = (
                (await session.execute(replicated_guild_sync_candidates(settings.domain)))
                .tuples()
                .all()
            )
            paused = await session.execute(
                replicated_guild_sync_candidates(settings.domain, limit=4, paused=True)
            )
            targets = dict.fromkeys([*replicas, *paused.tuples().all()])
        for origin, guild_id in targets:
            await enqueue_best_effort(federation_guild_sync, origin, guild_id)
        return len(targets)
    finally:
        await engine.dispose()


@broker.task(task_name="federation.user_refresh", retry_on_error=True, max_retries=3)
@observed_job("federation.user_refresh")
async def federation_user_refresh(username: str, domain: str) -> bool:
    """Refresh stale remote identity data without delaying a user lookup."""

    settings = get_settings()
    domain = normalize_domain(domain)
    if domain == settings.domain or not username:
        raise ValueError("invalid remote profile refresh target")
    engine, sessionmaker = create_engine_and_sessionmaker(settings.database_url.get_secret_value())
    redis = broker_client(settings.dragonfly_url.get_secret_value())
    refresh_key = f"federation:user-lookup:refresh:{domain}:{username}"
    try:
        async with sessionmaker() as session:
            return await refresh_remote_user(session, settings, redis, username, domain) is not None
    finally:
        await redis.delete(refresh_key)
        await redis.aclose()
        await engine.dispose()


@broker.task(task_name="federation.user_ref_refresh")
@observed_job("federation.user_ref_refresh")
async def federation_user_ref_refresh(user_id: int, domain: str) -> bool:
    """Resolve an opaque history identity directly from its authoritative home."""

    settings = get_settings()
    domain = normalize_domain(domain)
    if domain == settings.domain or not 0 <= user_id < 1 << 63:
        raise ValueError("invalid remote profile reference refresh target")
    engine, sessionmaker = create_engine_and_sessionmaker(settings.database_url.get_secret_value())
    redis = broker_client(settings.dragonfly_url.get_secret_value(), decode_responses=True)
    refresh_key = f"federation:user-ref-refresh:{domain}:{user_id}"
    try:
        async with sessionmaker() as session:
            return (
                await refresh_remote_user_by_ref(session, settings, redis, user_id, domain)
                is not None
            )
    finally:
        await redis.delete(refresh_key)
        await redis.aclose()
        await engine.dispose()


@broker.task(task_name="federation.user_ref_refresh_sweep", schedule=[{"cron": "* * * * *"}])
@observed_job("federation.user_ref_refresh_sweep")
async def federation_user_ref_refresh_sweep() -> int:
    """Queue a bounded, deduplicated batch of unresolved profile proofs."""

    settings = get_settings()
    engine, sessionmaker = create_engine_and_sessionmaker(settings.database_url.get_secret_value())
    redis = broker_client(settings.dragonfly_url.get_secret_value(), decode_responses=True)
    queued = 0
    try:
        async with sessionmaker() as session:
            candidates = await unresolved_profile_refresh_candidates(session, settings)
            peer_candidates = await unresolved_profile_peer_candidates(session, settings)
        for user_id, domain in candidates:
            key = f"federation:user-ref-refresh:{domain}:{user_id}"
            if not await redis.set(key, "1", ex=15 * 60, nx=True):
                continue
            if await enqueue_best_effort(federation_user_ref_refresh, user_id, domain):
                queued += 1
            else:
                await redis.delete(key)
        for domain in peer_candidates:
            key = f"federation:profile-capability-refresh:{domain}"
            if not await redis.set(key, "1", ex=60 * 60, nx=True):
                continue
            if not await enqueue_best_effort(federation_profile_capability_refresh, domain):
                await redis.delete(key)
        return queued
    finally:
        await redis.aclose()
        await engine.dispose()


@broker.task(task_name="federation.profile_capability_refresh")
@observed_job("federation.profile_capability_refresh")
async def federation_profile_capability_refresh(domain: str) -> bool:
    """Slowly rediscover legacy peers that may have upgraded profile lookup."""

    settings = get_settings()
    domain = normalize_domain(domain)
    if domain == settings.domain:
        raise ValueError("invalid remote profile capability refresh target")
    engine, sessionmaker = create_engine_and_sessionmaker(settings.database_url.get_secret_value())
    try:
        async with sessionmaker() as session:
            supported = await discover_profile_by_ref_capability(session, settings, domain)
            await session.commit()
            return supported
    finally:
        await engine.dispose()


@broker.task(task_name="federation.self_moderation_capability_refresh")
@observed_job("federation.self_moderation_capability_refresh")
async def federation_self_moderation_capability_refresh(domain: str) -> bool:
    """Rediscover one active-timeout peer after a rolling upgrade.

    The queued argument is only the peer domain. It deliberately carries no
    affected user, guild, timeout, or reason metadata.
    """

    settings = get_settings()
    domain = normalize_domain(domain)
    if domain == settings.domain:
        raise ValueError("invalid remote self-moderation capability refresh target")
    engine, sessionmaker = create_engine_and_sessionmaker(settings.database_url.get_secret_value())
    try:
        async with sessionmaker() as session:
            try:
                peer = await ensure_peer(session, settings, domain, force=True)
                supported = "member-self-moderation/1" in (peer.capabilities or [])
            except (FederationNetworkError, RuntimeError):
                supported = False
            await session.commit()
            return supported
    finally:
        await engine.dispose()


async def cleanup_federation_retention_cycle(
    session: AsyncSession,
    settings: Settings,
) -> int:
    """Clean protocol records and inaccessible replica data in one job cycle."""

    cleaned = await cleanup_federation_retention(session, settings)
    cleaned += await purge_orphaned_replicated_guilds(session, settings)
    cleaned += await purge_orphaned_remote_users(session, settings)
    # User deletes autoflush before the namespace anti-reference query, so a
    # third-party Instance whose final identity disappeared this cycle can be
    # collected without waiting another day.
    cleaned += await purge_orphaned_remote_instances(session, settings)
    cleaned += await purge_stale_remote_guild_membership_intents(session)
    await session.commit()
    return cleaned


@broker.task(task_name="federation.retention", schedule=[{"cron": "17 3 * * *"}])
@observed_job("federation.retention")
async def federation_retention() -> int:
    settings = get_settings()
    engine, sessionmaker = create_engine_and_sessionmaker(settings.database_url.get_secret_value())
    try:
        async with sessionmaker() as session:
            return await cleanup_federation_retention_cycle(session, settings)
    finally:
        await engine.dispose()


async def _run_email_outbox_cycle(*, cleanup: bool) -> dict[str, int]:
    settings = get_settings()
    engine, sessionmaker = create_engine_and_sessionmaker(settings.database_url.get_secret_value())
    try:
        result = await drain_email_outbox(sessionmaker, settings)
        if cleanup:
            async with sessionmaker() as session:
                result["cleaned"] = await cleanup_email_outbox(session)
        return result
    finally:
        await engine.dispose()


@broker.task(task_name="email.outbox_drain", retry_on_error=True, max_retries=5)
@observed_job("email.outbox_drain")
async def email_outbox_drain() -> dict[str, int]:
    return await _run_email_outbox_cycle(cleanup=False)


@broker.task(
    task_name="email.outbox_sweep",
    retry_on_error=True,
    max_retries=5,
    schedule=[{"cron": "* * * * *"}],
)
@observed_job("email.outbox_sweep")
async def email_outbox_sweep() -> dict[str, int]:
    """Recover missed Redis wakes and prune old terminal delivery metadata."""

    return await _run_email_outbox_cycle(cleanup=True)


@broker.task(task_name="partitions.ensure", schedule=[{"cron": "17 3 * * *"}])
@observed_job("partitions.ensure")
async def partitions_ensure() -> None:
    settings = get_settings()
    engine, _ = create_engine_and_sessionmaker(settings.database_url.get_secret_value())
    try:
        async with engine.begin() as connection:
            await ensure_message_partitions(connection)
    finally:
        await engine.dispose()


@broker.task(task_name="accounts.purge_unverified", schedule=[{"cron": "43 3 * * *"}])
@observed_job("accounts.purge_unverified")
async def purge_unverified_accounts() -> int:
    settings = get_settings()
    engine, sessionmaker = create_engine_and_sessionmaker(settings.database_url.get_secret_value())
    try:
        async with sessionmaker() as session:
            return await purge_unverified_accounts_in_session(session, settings)
    finally:
        await engine.dispose()


async def purge_unverified_accounts_in_session(
    session: AsyncSession,
    settings: Settings,
    *,
    now: datetime | None = None,
) -> int:
    """Delete expired registrations without invalidating a freshly resent link."""

    if settings.email_backend == "disabled":
        await session.commit()
        return 0
    current_time = now or datetime.now(UTC)
    cutoff = current_time - timedelta(hours=settings.verification_ttl_hours)
    active_verification = exists(
        select(OneTimeToken.id).where(
            OneTimeToken.user_id == User.id,
            OneTimeToken.user_domain == User.origin_domain,
            OneTimeToken.purpose == "email_verify",
            OneTimeToken.consumed_at.is_(None),
            OneTimeToken.expires_at > current_time,
        )
    )
    # Token issuance takes this same User lock before replacing a credential.
    # Locking candidate accounts first means a concurrent resend either commits
    # its fresh token before this predicate is evaluated or causes this sweep to
    # skip the account; a set-based DELETE alone can miss that serialization.
    candidate_refs = list(
        (
            await session.execute(
                select(User.id, User.origin_domain)
                .where(
                    User.is_local.is_(True),
                    User.email.is_not(None),
                    User.email_verified_at.is_(None),
                    User.deleted_at.is_(None),
                    User.created_at < cutoff,
                    ~active_verification,
                )
                .with_for_update(skip_locked=True)
            )
        ).tuples()
    )
    if not candidate_refs:
        await session.commit()
        return 0
    result = await session.execute(
        delete(User)
        .where(
            tuple_(User.id, User.origin_domain).in_(candidate_refs),
            # DELETE is a fresh READ COMMITTED statement after the User locks
            # were acquired, so it observes any token issuer that committed
            # while the candidate query waited.
            ~active_verification,
        )
        .returning(User.id)
    )
    await session.commit()
    return len(result.scalars().all())


def prunable_guild_events_statement(cutoff: datetime) -> Delete:
    """Delete expired history except message-owned proxy replay receipts."""

    retained_proxy_receipt = exists(
        select(Message.id)
        .select_from(Message)
        .join(
            Channel,
            and_(
                Message.channel_id == Channel.id,
                Message.channel_domain == Channel.origin_domain,
            ),
        )
        .where(
            Message.proxy_commit_seq == GuildEvent.seq,
            Message.origin_domain == GuildEvent.guild_domain,
            Channel.guild_id == GuildEvent.guild_id,
            Channel.guild_domain == GuildEvent.guild_domain,
        )
        .correlate(GuildEvent)
    )
    return delete(GuildEvent).where(
        GuildEvent.created_at < cutoff,
        ~retained_proxy_receipt,
    )


@broker.task(task_name="retention.prune", schedule=[{"cron": "31 4 * * *"}])
@observed_job("retention.prune")
async def retention_prune() -> dict[str, int]:
    settings = get_settings()
    engine, sessionmaker = create_engine_and_sessionmaker(settings.database_url.get_secret_value())
    now = datetime.now(UTC)
    audit_cutoff = now - timedelta(days=settings.audit_retention_days)
    federation_cutoff = now - timedelta(days=settings.federation_event_retention_days)
    revoked_session_cutoff = now - timedelta(days=7)
    projection_cutoff = now - timedelta(days=7)
    try:
        async with sessionmaker() as session:
            results = {
                "one_time_tokens": await session.execute(
                    delete(OneTimeToken).where(OneTimeToken.expires_at < now)
                ),
                "sessions": await session.execute(
                    delete(Session).where(
                        or_(
                            Session.absolute_expires_at < now,
                            Session.revoked_at < revoked_session_cutoff,
                        )
                    )
                ),
                "audit_log_entries": await session.execute(
                    delete(AuditLogEntry).where(AuditLogEntry.created_at < audit_cutoff)
                ),
                "auth_events": await session.execute(
                    delete(AuthEvent).where(AuthEvent.created_at < audit_cutoff)
                ),
                "guild_events": await session.execute(
                    prunable_guild_events_statement(federation_cutoff)
                ),
                "message_projections": await session.execute(
                    delete(MessageProjection).where(
                        MessageProjection.processed_at.is_not(None),
                        MessageProjection.processed_at < projection_cutoff,
                    )
                ),
            }
            history_cleanup = await cleanup_history_transfers(session, now=now)
            await session.commit()
            cleaned = {
                name: cast(CursorResult[Any], result).rowcount or 0
                for name, result in results.items()
            }
            cleaned.update(history_cleanup)
            return cleaned
    finally:
        await engine.dispose()


@broker.task(task_name="accounts.delete_content", schedule=[{"cron": "* * * * *"}])
@observed_job("accounts.delete_content")
async def delete_account_content() -> int:
    from app.auth.deletion import erase_content_batch, log

    settings = get_settings()
    engine, sessionmaker = create_engine_and_sessionmaker(settings.database_url.get_secret_value())
    redis = broker_client(settings.dragonfly_url.get_secret_value(), decode_responses=True)
    processed = 0
    try:
        async with sessionmaker() as session:
            refs = list(
                (
                    await session.execute(
                        select(User.id, User.origin_domain)
                        .where(
                            User.is_local.is_(True),
                            or_(
                                User.content_deletion["status"].astext == "pending",
                                and_(
                                    User.deleted_at.is_not(None),
                                    exists().where(
                                        Message.author_id == User.id,
                                        Message.author_domain == User.origin_domain,
                                        Message.deleted_at.is_(None),
                                        Message.safety_state.is_(None),
                                    ),
                                ),
                            ),
                        )
                        .order_by(User.id)
                        .limit(100)
                    )
                ).tuples()
            )
        for user_id, domain in refs:
            # A pinned connection holds the account fence across the existing
            # per-message commits. Worker crashes release this lock automatically.
            async with engine.connect() as connection:
                lock_key = f"account-content-deletion:{domain}:{user_id}"
                locked = await connection.scalar(
                    select(func.pg_try_advisory_lock(func.hashtextextended(lock_key, 0)))
                )
                await connection.commit()
                if not locked:
                    continue
                try:
                    async with AsyncSession(bind=connection, expire_on_commit=False) as session:
                        user = await session.get(User, (user_id, domain))
                        if user is not None and (
                            (user.content_deletion or {}).get("status") == "pending"
                            or user.deleted_at is not None
                        ):
                            await erase_content_batch(session, redis, settings, user)
                            processed += 1
                except Exception:
                    log.exception("account_content_deletion_failed", user_id=user_id, domain=domain)
                finally:
                    await connection.rollback()
                    await connection.execute(
                        select(func.pg_advisory_unlock(func.hashtextextended(lock_key, 0)))
                    )
                    await connection.commit()
        if processed:
            await enqueue_best_effort(delete_account_content)
        return processed
    finally:
        await redis.aclose()
        await engine.dispose()


@broker.task(task_name="public_pages.sync", schedule=[{"cron": "* * * * *"}])
@observed_job("public_pages.sync")
async def public_pages_sync() -> dict[str, int]:
    """Clear caches and update search soon after public posts change."""
    from app.public.jobs import intake_guest_reports, process_purges, refresh_visibility
    from app.public.search import process_outbox

    settings = get_settings()
    engine, sessionmaker = create_engine_and_sessionmaker(settings.database_url.get_secret_value())
    try:
        async with sessionmaker() as session:
            changed = await refresh_visibility(session)
            purged = await process_purges(session, settings)
            reports = (
                await intake_guest_reports(session, settings, _worker_snowflake)
                if _worker_snowflake is not None
                else 0
            )
            indexed = await process_outbox(session, settings)
        return {"changed": changed, "purged": purged, "reports": reports, "indexed": indexed}
    finally:
        await engine.dispose()


@broker.task(task_name="public_pages.reconcile", schedule=[{"cron": "*/5 * * * *"}])
@observed_job("public_pages.reconcile")
async def public_pages_reconcile() -> int:
    """Withdraw anything the database triggers missed and update Popular."""
    from app.public.jobs import reconcile_removals, update_scores

    engine, sessionmaker = create_engine_and_sessionmaker(
        get_settings().database_url.get_secret_value()
    )
    try:
        async with sessionmaker() as session:
            missed = await reconcile_removals(session)
            await update_scores(session)
        return missed
    finally:
        await engine.dispose()
