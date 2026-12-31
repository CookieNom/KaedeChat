from __future__ import annotations

from copy import copy, deepcopy
from datetime import UTC, datetime

from sqlalchemy import false, func, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from app.chat.e2ee import channel_encryption_policy_payload
from app.chat.forwarding import federation_forward_snapshot
from app.chat.message_flags import MESSAGE_FLAG_IS_CROSSPOST
from app.chat.notification_policy import compute_direct_mention_user_refs_for_message
from app.core.snowflake import EPOCH_MS, SEQUENCE_BITS, WORKER_BITS
from app.db.models import (
    Attachment,
    AuditLogEntry,
    Ban,
    Channel,
    Emoji,
    Guild,
    GuildInstanceBan,
    GuildMember,
    MemberRole,
    Message,
    MessageView,
    Poll,
    PollAnswer,
    PollVote,
    Relationship,
    Role,
    SoundboardSound,
    Sticker,
    ThreadMember,
    User,
)
from app.federation.numbers import read_wire_number, write_wire_number
from app.media.payloads import attachment_payload as media_attachment_payload
from app.media.payloads import federation_attachment_payload


def resource_version(value: object) -> str | None:
    updated_at = getattr(value, "updated_at", None)
    return updated_at.isoformat() if updated_at is not None else None


def materialize_channel_created_at(channel: Channel) -> datetime:
    """Give pre-flush channels the same immutable time on every instance.

    ``created_at`` is database-defaulted, but channel payloads and federation
    mutations are deliberately rendered before the flush that allocates that
    default. Channel IDs already carry the authoritative millisecond, so use it
    once and persist the value on the model instead of publishing a receipt-time
    timestamp that could make forum Date Posted ordering diverge.
    """

    created_at = channel.created_at
    if created_at is None:
        timestamp_ms = EPOCH_MS + (channel.id >> (WORKER_BITS + SEQUENCE_BITS))
        created_at = datetime.fromtimestamp(timestamp_ms / 1000, UTC)
        channel.created_at = created_at
    return created_at


def public_user_display_name(user: User) -> str:
    """Return a user-facing label without exposing internal placeholders."""

    if not user.profile_resolved:
        return f"Remote user · {user.origin_domain}"
    return user.display_name or user.username


def status_payload(user: User) -> dict[str, object]:
    expiry = getattr(user, "custom_status_expires_at", None)
    if expiry is not None and expiry <= datetime.now(UTC):
        return {"custom_status": None, "custom_status_expires_at": None}
    return {
        "custom_status": user.custom_status,
        "custom_status_expires_at": expiry.isoformat() if expiry else None,
    }


def user_payload(user: User) -> dict[str, object]:
    return {
        "id": str(user.id),
        "origin_domain": user.origin_domain,
        "username": user.username,
        "display_name": user.display_name,
        "avatar_hash": user.avatar_hash,
        "banner_hash": user.banner_hash,
        "bio": user.bio,
        **status_payload(user),
        "profile_version": str(getattr(user, "profile_version", None) or 1),
        "e2ee_device_generation": str(getattr(user, "e2ee_device_generation", None) or 0),
        "profile_resolved": user.profile_resolved,
        "handle": f"{user.username}@{user.origin_domain}",
        "account_type": (
            user.account_type if user.account_type != "system" or user.is_local else "human"
        ),
        "bot": user.account_type == "bot",
    }


def welcome_settings(guild: Guild, *, channel_visible: bool = False) -> dict[str, object]:
    return {
        "welcome_enabled": guild.welcome_enabled,
        "system_channel_id": str(guild.system_channel_id)
        if channel_visible and guild.system_channel_id is not None
        else None,
    }


def guild_payload(guild: Guild) -> dict[str, object]:
    return {
        "id": str(guild.id),
        "origin_domain": guild.origin_domain,
        "name": guild.name,
        "description": guild.description,
        "icon_hash": guild.icon_hash,
        "banner_hash": guild.banner_hash,
        "owner_id": str(guild.owner_id),
        "owner_domain": guild.owner_domain,
        "permission_generation": str(guild.permission_generation),
        "federated_history_policy": guild.federated_history_policy,
        "onboarding": getattr(guild, "onboarding", None) or {},
        "history_policy_generation": str(guild.history_policy_generation),
        "unavailable": guild.unavailable,
        # Replica health is safe client state. Expose the stable code only;
        # ``sync_error`` can contain operator-facing diagnostics and must stay
        # server-side.
        "sync_status": guild.sync_status,
        "sync_error_code": guild.sync_error_code,
        "version": resource_version(guild),
    }


def emoji_payload(
    emoji: Emoji,
    role_ids: list[str] | None = None,
    denied_role_ids: list[str] | None = None,
) -> dict[str, object]:
    return {
        "id": str(emoji.id),
        "origin_domain": emoji.origin_domain,
        "guild_id": str(emoji.guild_id),
        "guild_domain": emoji.guild_domain,
        "name": emoji.name,
        "animated": emoji.animated,
        "available": True if emoji.available is None else emoji.available,
        "roles": role_ids or [],
        "denied_roles": denied_role_ids or [],
        "media_hash": emoji.media_hash,
        "creator_id": str(emoji.creator_id),
        "creator_domain": emoji.creator_domain,
        "version": resource_version(emoji),
    }


def sticker_payload(sticker: Sticker) -> dict[str, object]:
    return {
        "id": str(sticker.id),
        "origin_domain": sticker.origin_domain,
        "guild_id": str(sticker.guild_id),
        "guild_domain": sticker.guild_domain,
        "name": sticker.name,
        "description": sticker.description,
        "animated": sticker.animated,
        "available": True if sticker.available is None else sticker.available,
        "tags": sticker.tags or [],
        "media_hash": sticker.media_hash,
        "creator_id": str(sticker.creator_id),
        "creator_domain": sticker.creator_domain,
        "version": resource_version(sticker),
    }


def federation_sound_payload(rendered: dict[str, object]) -> dict[str, object]:
    return {**rendered, "volume": write_wire_number(read_wire_number(rendered["volume"]))}


def soundboard_sound_payload(sound: SoundboardSound) -> dict[str, object]:
    return {
        "id": str(sound.id),
        "origin_domain": sound.origin_domain,
        "guild_id": str(sound.guild_id),
        "guild_domain": sound.guild_domain,
        "name": sound.name,
        "media_hash": sound.media_hash,
        "content_type": sound.content_type,
        "volume": sound.volume,
        "emoji_id": str(sound.emoji_id) if sound.emoji_id is not None else None,
        "emoji_domain": sound.emoji_domain,
        "emoji_name": sound.emoji_name,
        "available": sound.available,
        "duration_ms": sound.duration_ms,
        "created_by_id": str(sound.created_by_id),
        "created_by_domain": sound.created_by_domain,
        "version": str(sound.version),
    }


def channel_payload(channel: Channel) -> dict[str, object]:
    payload: dict[str, object] = {
        **(
            {"federation_delivery": channel.federation_delivery}
            if getattr(channel, "federation_delivery", None)
            else {}
        ),
        "id": str(channel.id),
        "origin_domain": channel.origin_domain,
        "guild_id": str(channel.guild_id) if channel.guild_id is not None else None,
        "guild_domain": channel.guild_domain,
        "type": channel.type,
        "nsfw": bool(getattr(channel, "nsfw", False)),
        "created_at": materialize_channel_created_at(channel).isoformat(),
        "name": channel.name,
        "topic": channel.topic,
        "position": channel.position,
        "parent_id": str(channel.parent_id) if channel.parent_id is not None else None,
        "parent_domain": channel.parent_domain,
        "permissions_synced": channel.permissions_synced,
        "rate_limit_per_user": channel.rate_limit_per_user,
        "bitrate": channel.bitrate,
        "user_limit": channel.user_limit,
        "rtc_region": channel.rtc_region,
        "video_quality_mode": channel.video_quality_mode,
        "flags": channel.flags,
        "owner_id": str(channel.owner_id) if channel.owner_id is not None else None,
        "owner_domain": channel.owner_domain,
        "archived": channel.archived,
        "locked": channel.locked,
        "invitable": channel.invitable,
        "auto_archive_duration": channel.auto_archive_duration,
        "archive_timestamp": (
            channel.archive_timestamp.isoformat() if channel.archive_timestamp is not None else None
        ),
        "message_count": channel.message_count,
        "total_message_sent": channel.total_message_sent,
        "member_count": (
            min(50, channel.member_count) if channel.member_count is not None else None
        ),
        "starter_message_id": (
            str(channel.starter_message_id) if channel.starter_message_id is not None else None
        ),
        "starter_message_domain": channel.starter_message_domain,
        "default_auto_archive_duration": channel.default_auto_archive_duration,
        "default_thread_rate_limit_per_user": channel.default_thread_rate_limit_per_user,
        "available_tags": channel.available_tags,
        "applied_tag_ids": channel.applied_tag_ids,
        # Keep the Discord alias independent. Signed message updates embed
        # this thread payload and federation JSON rejects shared containers.
        "applied_tags": copy(channel.applied_tag_ids),
        "default_reaction_emoji": channel.default_reaction_emoji,
        "default_sort_order": channel.default_sort_order,
        "default_forum_layout": channel.default_forum_layout,
        "e2ee_required": channel.e2ee_required,
        "federated_history_policy": channel.federated_history_policy,
        "encryption_mode": channel.encryption_mode,
        "encryption_state": channel.encryption_state,
        "encryption_policy_generation": str(channel.encryption_policy_generation),
        "encryption_protocol": channel.encryption_protocol,
        "encryption_suite": channel.encryption_suite,
        "encryption_group_id": channel.encryption_group_id,
        "encryption_epoch": (
            str(channel.encryption_epoch) if channel.encryption_epoch is not None else None
        ),
        "encryption_activated_at": (
            channel.encryption_activated_at.isoformat()
            if channel.encryption_activated_at is not None
            else None
        ),
        "encryption_policy": channel_encryption_policy_payload(channel),
        "search_available": channel.encryption_mode == "plaintext",
        "last_message_id": (
            str(channel.last_thread_id)
            if channel.type == 15 and channel.last_thread_id is not None
            else str(channel.last_message_id)
            if channel.last_message_id is not None
            else str(channel.starter_message_id)
            if channel.type in {10, 11, 12}
            and channel.starter_message_id == channel.id
            and channel.starter_message_domain == channel.origin_domain
            else None
        ),
        "last_message_domain": (
            channel.last_thread_domain
            if channel.type == 15
            else channel.last_message_domain
            if channel.last_message_id is not None
            else channel.starter_message_domain
            if channel.type in {10, 11, 12}
            and channel.starter_message_id == channel.id
            and channel.starter_message_domain == channel.origin_domain
            else None
        ),
        "version": resource_version(channel),
    }
    if channel.type in {10, 11, 12}:
        payload["thread_metadata"] = {
            "archived": bool(channel.archived),
            "auto_archive_duration": channel.auto_archive_duration,
            "archive_timestamp": (
                channel.archive_timestamp.isoformat()
                if channel.archive_timestamp is not None
                else None
            ),
            "locked": bool(channel.locked),
            "invitable": channel.invitable,
            "create_timestamp": channel.created_at.isoformat(),
        }
    return payload


def thread_member_payload(member: ThreadMember) -> dict[str, object]:
    return {
        "id": str(member.thread_id),
        "thread_domain": member.thread_domain,
        "guild_id": str(member.guild_id),
        "guild_domain": member.guild_domain,
        "user_id": str(member.user_id),
        "user_domain": member.user_domain,
        "join_timestamp": member.joined_at.isoformat(),
        "flags": member.flags,
        "notification_level": member.notification_level,
    }


async def rich_thread_member_payload(
    session: AsyncSession,
    member: ThreadMember,
) -> dict[str, object]:
    """Render a thread member with Discord's optional guild member envelope."""

    rendered = thread_member_payload(member)
    guild_member = await session.get(
        GuildMember,
        (member.guild_id, member.guild_domain, member.user_id, member.user_domain),
    )
    user = await session.get(User, (member.user_id, member.user_domain))
    if guild_member is not None and user is not None:
        role_ids = list(
            await session.scalars(
                select(MemberRole.role_id).where(
                    MemberRole.guild_id == member.guild_id,
                    MemberRole.guild_domain == member.guild_domain,
                    MemberRole.user_id == member.user_id,
                    MemberRole.user_domain == member.user_domain,
                )
            )
        )
        rendered["member"] = member_payload(guild_member, user, role_ids)
    else:
        rendered["member"] = None
    # Presence is nullable even for GUILD_MEMBERS deliveries and Kaede does not
    # synthesize presence from durable membership state.
    rendered["presence"] = None
    return rendered


def thread_source_starter_payload(
    thread: Channel,
    source: dict[str, object],
) -> dict[str, object]:
    """Project a parent source message as Discord's type-21 child starter."""

    # Type 21 is a system wrapper, not a second copy of the source body. Keep
    # stable identity/attribution/time fields on top and resolve the actual
    # source only through referenced_message when history policy permits it.
    return {
        "id": str(source["id"]),
        "origin_domain": source["origin_domain"],
        "channel_id": str(thread.id),
        "channel_domain": thread.origin_domain,
        "author_id": source.get("author_id"),
        "author_domain": source.get("author_domain"),
        "author": source.get("author"),
        "content": None,
        "e2ee": None,
        "encryption_policy_generation": str(thread.encryption_policy_generation),
        "encryption_epoch": None,
        "message_type": 21,
        "flags": 0,
        "client_nonce": None,
        "referenced_message_id": None,
        "referenced_message_domain": None,
        "message_reference": {
            "type": 0,
            "message_id": str(source["id"]),
            "message_domain": source["origin_domain"],
            "channel_id": source["channel_id"],
            "channel_domain": source["channel_domain"],
            "guild_id": str(thread.guild_id),
            "guild_domain": thread.guild_domain,
        },
        "referenced_message": None if source.get("deleted_at") is not None else source,
        "mention_user_refs": [],
        "mention_role_refs": [],
        "mention_everyone": False,
        "attachments": [],
        "embeds": [],
        "components": [],
        "reaction_counts": {},
        "reacted_emoji": [],
        "webhook_id": None,
        "webhook": None,
        "edited_at": None,
        "deleted_at": None,
        "created_at": source.get("created_at") or thread.created_at.isoformat(),
    }


def role_payload(role: Role) -> dict[str, object]:
    return {
        "id": str(role.id),
        "origin_domain": role.origin_domain,
        "guild_id": str(role.guild_id),
        "guild_domain": role.guild_domain,
        "name": role.name,
        "icon_hash": role.icon_hash,
        "color": role.color,
        "permissions": str(role.permissions),
        "position": role.position,
        "hoist": role.hoist,
        "managed": bool(role.managed),
        "mentionable": role.mentionable,
        "version": resource_version(role),
    }


def member_payload(
    member: GuildMember,
    user: User,
    role_ids: list[int] | None = None,
    *,
    include_private_authority_state: bool = False,
) -> dict[str, object]:
    return {
        "guild_id": str(member.guild_id),
        "guild_domain": member.guild_domain,
        "user": user_payload(user),
        "nickname": member.nickname,
        "joined_at": member.joined_at.isoformat(),
        "temporary": member.temporary,
        "timeout_until": member.timeout_until.isoformat() if member.timeout_until else None,
        "timeout_indefinite": member.timeout_indefinite,
        # Legacy replicas may still contain authority-only voice flags. Never
        # expose them from a remote guild; zero retains old-client shape.
        "voice_flags": member.voice_flags if include_private_authority_state else 0,
        "member_version": str(member.member_version),
        "rules_accepted_revision": (getattr(member, "onboarding_state", None) or {}).get(
            "rules_revision"
        ),
        "role_ids": [str(role_id) for role_id in (role_ids or [])],
    }


def ban_payload(ban: Ban, user: User) -> dict[str, object]:
    return {
        "guild_id": str(ban.guild_id),
        "guild_domain": ban.guild_domain,
        "user": user_payload(user),
        "reason": ban.reason,
        "actor_id": str(ban.actor_id),
        "created_at": ban.created_at.isoformat(),
        "expires_at": ban.expires_at.isoformat() if ban.expires_at else None,
    }


def instance_ban_payload(ban: GuildInstanceBan) -> dict[str, object]:
    return {
        "guild_id": str(ban.guild_id),
        "guild_domain": ban.guild_domain,
        "instance_domain": ban.instance_domain,
        "reason": ban.reason,
        "actor_id": str(ban.actor_id),
        "actor_domain": ban.actor_domain,
        "created_at": ban.created_at.isoformat(),
        "expires_at": ban.expires_at.isoformat() if ban.expires_at else None,
    }


def audit_payload(entry: AuditLogEntry) -> dict[str, object]:
    return {
        "id": str(entry.id),
        "guild_id": str(entry.guild_id),
        "guild_domain": entry.guild_domain,
        "actor_id": str(entry.actor_id),
        "actor_domain": entry.actor_domain,
        "action_type": entry.action_type,
        "target_type": entry.target_type,
        "target_ref": entry.target_ref,
        "reason": entry.reason,
        "changes": entry.changes,
        "created_at": entry.created_at.isoformat(),
    }


async def relationship_snapshot(session: AsyncSession, user: User) -> list[dict[str, object]]:
    rows = (
        await session.execute(
            select(Relationship, User)
            .join(
                User,
                (User.id == Relationship.target_id)
                & (User.origin_domain == Relationship.target_domain),
            )
            .where(
                Relationship.user_id == user.id,
                Relationship.user_domain == user.origin_domain,
            )
            .order_by(Relationship.type, func.lower(User.username))
        )
    ).all()
    return [relationship_payload(item, target) for item, target in rows]


def relationship_payload(relationship: Relationship, target: User) -> dict[str, object]:
    return {
        "type": relationship.type,
        "user": user_payload(target),
        "created_at": relationship.created_at.isoformat(),
        "updated_at": relationship.updated_at.isoformat(),
    }


def dm_channel_payload(
    channel: Channel,
    recipients: list[User],
    *,
    conversation: object | None = None,
    history: dict[str, object] | None = None,
) -> dict[str, object]:
    payload: dict[str, object] = {
        **channel_payload(channel),
        "recipients": [user_payload(user) for user in recipients],
    }
    for field in ("dm_previous_id", "dm_successor_id"):
        if value := getattr(channel, field, None):
            payload[field] = str(value)
    if conversation is not None:
        proposal = getattr(conversation, "plaintext_continuation_request", None) or {}
        if (
            proposal.get("status") in {"pending", "approved"}
            and proposal["context"]["state_version"]
            == str(getattr(conversation, "state_version", None))
            and proposal["context"]["generation"] == str(channel.encryption_policy_generation)
            and datetime.fromisoformat(proposal["expires_at"]) > datetime.now(UTC)
        ):
            payload["continuation_requester"] = proposal.get(
                "requester_name", proposal["requester"]
            )
        owner_id = getattr(conversation, "owner_id", None)
        conversation_type = str(getattr(conversation, "type", "direct"))
        payload.update(
            {
                # Persist both DM shapes as type 1 internally, but expose the
                # Discord-compatible GROUP_DM channel type on the wire.
                "type": 3 if conversation_type == "group" else 1,
                "conversation_type": conversation_type,
                "owner_id": str(owner_id) if owner_id is not None else None,
                "owner_domain": getattr(conversation, "owner_domain", None),
            }
        )
    if history is not None:
        payload.update(history)
    return payload


def attachment_payload(attachment: Attachment) -> dict[str, object]:
    return media_attachment_payload(attachment, include_lifecycle=False)


def message_payload(
    message: Message,
    author: User | None = None,
    attachments: list[Attachment] | None = None,
    *,
    poll: dict[str, object] | None = None,
    view: MessageView | None = None,
    include_forward_source: bool = False,
    direct_mention_user_refs: list[dict[str, str]] | None = None,
) -> dict[str, object]:
    webhook = (
        {
            "id": str(message.webhook_id) if message.webhook_id is not None else None,
            "origin_domain": message.webhook_domain,
            "ref": (
                f"{message.webhook_id}@{message.webhook_domain}"
                if message.webhook_id is not None and message.webhook_domain is not None
                else None
            ),
            "name": message.webhook_name,
            "avatar_hash": message.webhook_avatar_hash,
            "avatar_url": message.webhook_avatar_url,
        }
        if message.webhook_id is not None
        else None
    )
    deleted = message.deleted_at is not None
    state = getattr(message, "safety_state", None)
    forward_snapshot = (
        dict(message.forward_snapshot)
        if not deleted and not state and isinstance(message.forward_snapshot, dict)
        else None
    )
    if include_forward_source and forward_snapshot is not None:
        forward_snapshot = federation_forward_snapshot(forward_snapshot)
    is_crosspost = bool(int(message.flags or 0) & MESSAGE_FLAG_IS_CROSSPOST)
    encrypted_forward = bool(
        not deleted
        and isinstance(message.e2ee, dict)
        and message.e2ee.get("forward_snapshot_digest") is not None
    )
    expose_live_forward = forward_snapshot is None
    expose_forward_channel = include_forward_source or is_crosspost
    stored_message_reference = getattr(message, "message_reference", None)
    message_reference: dict[str, object] | None = (
        dict(stored_message_reference) if isinstance(stored_message_reference, dict) else None
    )
    if message_reference is None and (forward_snapshot is not None or encrypted_forward):
        message_reference = {"type": 1}
    elif message_reference is None and (
        message.referenced_message_id is not None and message.referenced_message_domain is not None
    ):
        message_reference = {
            "type": 0,
            "message_id": str(message.referenced_message_id),
            "message_domain": message.referenced_message_domain,
            "channel_id": str(message.channel_id),
            "channel_domain": message.channel_domain,
        }
    elif message_reference is None and (
        is_crosspost
        and message.forwarded_message_id is not None
        and message.forwarded_message_domain is not None
        and message.forwarded_channel_id is not None
        and message.forwarded_channel_domain is not None
    ):
        message_reference = {
            "type": 0,
            "message_id": str(message.forwarded_message_id),
            "message_domain": message.forwarded_message_domain,
            "channel_id": str(message.forwarded_channel_id),
            "channel_domain": message.forwarded_channel_domain,
        }
    payload: dict[str, object] = {
        **({"history_checkpoint": True} if getattr(message, "history_checkpoint", False) else {}),
        "id": str(message.id),
        "origin_domain": message.origin_domain,
        "channel_id": str(message.channel_id),
        "channel_domain": message.channel_domain,
        "author_id": str(message.author_id),
        "author_domain": message.author_domain,
        "author": user_payload(author) if author is not None and webhook is None else None,
        "content": None if deleted else message.content,
        "e2ee": None if deleted else message.e2ee,
        "embeds": [] if deleted else list(message.embeds or []),
        "components": [] if deleted else list(message.components or []),
        "sticker_items": [] if deleted else list(message.sticker_items or []),
        "application_id": (
            str(message.application_id)
            if not deleted and message.application_id is not None
            else None
        ),
        "application_domain": message.application_domain if not deleted else None,
        "interaction_metadata": (
            dict(message.interaction_metadata)
            if not deleted and isinstance(message.interaction_metadata, dict)
            else None
        ),
        "view_version": int(message.view_version or 0) if not deleted else 0,
        "view_persistent": bool(view.persistent) if view is not None and not deleted else False,
        "view_expires_at": (
            view.expires_at.isoformat()
            if view is not None and view.expires_at is not None and not deleted
            else None
        ),
        "interaction_integration_type": (
            view.integration_type if view is not None and not deleted else None
        ),
        "interaction_installation_ref": (
            f"{view.installation_id}@{view.installation_domain}"
            if view is not None and not deleted
            else None
        ),
        "interaction_installation_revision": (
            str(view.installation_revision) if view is not None and not deleted else None
        ),
        "forwarded_message_id": (
            str(message.forwarded_message_id)
            if not deleted
            and message.forwarded_message_id is not None
            and (expose_live_forward or include_forward_source)
            else None
        ),
        "forwarded_message_domain": (
            message.forwarded_message_domain
            if not deleted and (expose_live_forward or include_forward_source)
            else None
        ),
        "forwarded_message_ref": (
            f"{message.forwarded_message_id}@{message.forwarded_message_domain}"
            if not deleted
            and message.forwarded_message_id is not None
            and message.forwarded_message_domain is not None
            and expose_live_forward
            else None
        ),
        "forwarded_channel_id": (
            str(message.forwarded_channel_id)
            if expose_forward_channel and message.forwarded_channel_id is not None
            else None
        ),
        "forwarded_channel_domain": (
            message.forwarded_channel_domain if expose_forward_channel else None
        ),
        "forward_snapshot": forward_snapshot if include_forward_source else None,
        "message_snapshots": (
            [
                {
                    "message": deepcopy(forward_snapshot)
                    if include_forward_source
                    else forward_snapshot
                }
            ]
            if forward_snapshot is not None
            else []
        ),
        "message_reference": message_reference,
        "poll": None if deleted else poll,
        "poll_result": None if deleted else message.poll_result,
        "encryption_policy_generation": str(message.encryption_policy_generation),
        "encryption_epoch": (
            str(message.encryption_epoch) if message.encryption_epoch is not None else None
        ),
        "message_type": message.message_type,
        "tts": bool(message.tts),
        "flags": message.flags,
        "client_nonce": message.client_nonce,
        "referenced_message_id": (
            str(message.referenced_message_id)
            if message.referenced_message_id is not None
            else None
        ),
        "referenced_message_domain": message.referenced_message_domain,
        "mention_user_refs": message.mention_user_refs,
        "direct_mention_user_refs": (
            []
            if deleted
            else list(direct_mention_user_refs)
            if direct_mention_user_refs is not None
            else compute_direct_mention_user_refs_for_message(message)
        ),
        "mention_role_refs": [] if deleted else list(message.mention_role_refs or []),
        "mention_everyone": bool(message.mention_everyone) if not deleted else False,
        "attachments": [
            federation_attachment_payload(item, include_lifecycle=False)
            if include_forward_source and forward_snapshot is not None
            else attachment_payload(item)
            for item in (attachments or [])
        ],
        "webhook_id": str(message.webhook_id) if message.webhook_id is not None else None,
        "webhook": webhook,
        "published_at": message.published_at.isoformat() if message.published_at else None,
        "edited_at": message.edited_at.isoformat() if message.edited_at else None,
        "deleted_at": message.deleted_at.isoformat() if message.deleted_at else None,
        "created_at": message.created_at.isoformat(),
    }

    safety_updated_at = getattr(message, "safety_updated_at", None)
    payload.update(
        safety_state=state,
        safety_reason=getattr(message, "safety_reason", None),
        safety_updated_at=safety_updated_at.isoformat() if safety_updated_at else None,
        safety_locked=bool(state),
    )
    if state:
        payload.update(
            content=message.safety_reason,
            e2ee=None,
            attachments=[],
            embeds=[],
            components=[],
            sticker_items=[],
            message_snapshots=[],
            forward_snapshot=None,
            forwarded_message_id=None,
            forwarded_message_domain=None,
            forwarded_message_ref=None,
            forwarded_channel_id=None,
            forwarded_channel_domain=None,
            referenced_message_id=None,
            referenced_message_domain=None,
            message_reference=None,
            application_id=None,
            application_domain=None,
            interaction_metadata=None,
            view_version=0,
            view_persistent=False,
            view_expires_at=None,
            tts=False,
            flags=0,
            message_type=0,
            poll=None,
            poll_result=None,
            mention_user_refs=[],
            direct_mention_user_refs=[],
            mention_role_refs=[],
            mention_everyone=False,
        )
    return payload


async def thread_last_messages_by_thread(
    session: AsyncSession,
    threads: list[Channel],
) -> dict[tuple[int, str], dict[str, object]]:
    """Batch-load non-deleted, non-restricted latest reply summaries for threads."""

    candidates = [
        thread
        for thread in threads
        if thread.last_message_id is not None and thread.last_message_domain is not None
    ]
    if not candidates:
        return {}
    message_refs = {
        (thread.last_message_id, thread.last_message_domain)
        for thread in candidates
        if thread.last_message_id is not None and thread.last_message_domain is not None
    }
    messages = list(
        await session.scalars(
            select(Message).where(tuple_(Message.id, Message.origin_domain).in_(message_refs))
        )
    )
    messages_by_ref = {
        (message.id, message.origin_domain): message
        for message in messages
        if message.deleted_at is None and not getattr(message, "safety_state", None)
    }
    if not messages_by_ref:
        return {}
    author_refs = {
        (message.author_id, message.author_domain) for message in messages_by_ref.values()
    }
    authors: dict[tuple[int, str], User] = {}
    if author_refs:
        users = await session.scalars(
            select(User).where(tuple_(User.id, User.origin_domain).in_(author_refs))
        )
        authors = {(user.id, user.origin_domain): user for user in users}
    attachments_by_message: dict[tuple[int, str], list[Attachment]] = {}
    plaintext_refs = {ref for ref, message in messages_by_ref.items() if message.e2ee is None}
    if plaintext_refs:
        attachment_rows = list(
            await session.scalars(
                select(Attachment)
                .where(
                    tuple_(Attachment.message_id, Attachment.message_domain).in_(plaintext_refs),
                    Attachment.deleted_at.is_(None),
                )
                .order_by(Attachment.id)
            )
        )
        for attachment in attachment_rows:
            if attachment.message_id is not None and attachment.message_domain is not None:
                attachments_by_message.setdefault(
                    (attachment.message_id, attachment.message_domain), []
                ).append(attachment)
    summaries: dict[tuple[int, str], dict[str, object]] = {}
    for thread in candidates:
        ref = (thread.last_message_id, thread.last_message_domain)
        message = messages_by_ref.get(ref)  # type: ignore[arg-type]
        if message is None or (message.channel_id, message.channel_domain) != (
            thread.id,
            thread.origin_domain,
        ):
            continue
        summaries[(thread.id, thread.origin_domain)] = message_payload(
            message,
            authors.get((message.author_id, message.author_domain)),
            attachments_by_message.get((message.id, message.origin_domain), []),
        )
    return summaries


async def thread_last_message_payload(
    session: AsyncSession,
    thread: Channel,
) -> dict[str, object] | None:
    """Return the latest visible reply summary for one thread, or None."""

    summaries = await thread_last_messages_by_thread(session, [thread])
    return summaries.get((thread.id, thread.origin_domain))


async def render_message_payload(
    session: AsyncSession,
    message: Message,
    author: User | None = None,
    *,
    viewer: User | None = None,
    include_forward_source: bool = False,
) -> dict[str, object]:
    """Render a stored message with its complete, ordered attachment set."""

    if author is None:
        author = await session.get(User, (message.author_id, message.author_domain))
    attachments = list(
        await session.scalars(
            select(Attachment)
            .where(
                Attachment.message_id == message.id,
                Attachment.message_domain == message.origin_domain,
                Attachment.deleted_at.is_(None),
            )
            .order_by(Attachment.id)
        )
    )
    rendered = message_payload(
        message,
        author,
        attachments,
        poll=(
            await render_poll_payload(session, message, viewer=viewer or author)
            if message.deleted_at is None
            else None
        ),
        view=await session.get(MessageView, (message.id, message.origin_domain)),
        include_forward_source=include_forward_source,
    )
    if getattr(message, "safety_state", None):
        return rendered
    flags = int(message.flags or 0)
    message_type = int(message.message_type or 0)
    if flags & (1 << 5) or message_type == 18:
        thread = await session.get(Channel, (message.id, message.origin_domain))
        if thread is not None and thread.type in {10, 11, 12} and not thread.unavailable:
            rendered["thread"] = channel_payload(thread)
            if message_type == 18 and rendered.get("message_reference") is None:
                rendered["message_reference"] = {
                    "type": 0,
                    "channel_id": str(thread.id),
                    "channel_domain": thread.origin_domain,
                    "guild_id": str(thread.guild_id),
                    "guild_domain": thread.guild_domain,
                }
    return rendered


async def render_poll_payload(
    session: AsyncSession,
    message: Message,
    *,
    viewer: User | None = None,
) -> dict[str, object] | None:
    """Render the complete poll and aggregate result projection for a message."""

    poll = await session.get(Poll, (message.id, message.origin_domain))
    if poll is None:
        return None
    ref = (message.id, message.origin_domain)
    return (await _render_polls(session, {ref: poll}, viewer))[ref]


async def poll_payloads_for_messages(
    session: AsyncSession,
    refs: set[tuple[int, str]],
    *,
    viewer: User | None,
) -> dict[tuple[int, str], dict[str, object]]:
    """Fetch polls once per page, including on pages without polls."""
    if not refs:
        return {}
    polls = await session.scalars(
        select(Poll).where(tuple_(Poll.message_id, Poll.message_domain).in_(refs))
    )
    return await _render_polls(
        session, {(p.message_id, p.message_domain): p for p in polls}, viewer
    )


async def _render_polls(
    session: AsyncSession, polls: dict[tuple[int, str], Poll], viewer: User | None
) -> dict[tuple[int, str], dict[str, object]]:
    if not polls:
        return {}
    refs = list(polls)
    answers: dict[tuple[int, str], list[PollAnswer]] = {ref: [] for ref in refs}
    for answer in await session.scalars(
        select(PollAnswer)
        .where(tuple_(PollAnswer.message_id, PollAnswer.message_domain).in_(refs))
        .order_by(PollAnswer.answer_id)
    ):
        answers[(answer.message_id, answer.message_domain)].append(answer)

    mine = (
        (PollVote.user_id == viewer.id) & (PollVote.user_domain == viewer.origin_domain)
        if viewer is not None
        else false()
    )
    keys = (PollVote.message_id, PollVote.message_domain, PollVote.answer_id)
    rows = await session.execute(
        select(*keys, func.count(), func.count().filter(mine))
        .where(tuple_(PollVote.message_id, PollVote.message_domain).in_(refs))
        .group_by(*keys)
    )
    votes: dict[tuple[int, str], dict[int, tuple[int, bool]]] = {ref: {} for ref in refs}
    for mid, domain, answer_id, count, voted in rows.all():
        votes[(mid, domain)][answer_id] = (count, bool(voted))
    return {ref: _poll_payload(poll, answers[ref], votes[ref]) for ref, poll in polls.items()}


def _poll_payload(
    poll: Poll, answers: list[PollAnswer], votes: dict[int, tuple[int, bool]]
) -> dict[str, object]:
    results = {
        "is_finalized": poll.finalized_at is not None or poll.expires_at <= datetime.now(UTC),
        "answer_counts": [
            {
                "id": answer.answer_id,
                "count": votes.get(answer.answer_id, (0, False))[0],
                "me_voted": votes.get(answer.answer_id, (0, False))[1],
            }
            for answer in answers
        ],
    }
    if poll.question == {"encrypted": True, "version": 1}:
        return {
            "encrypted": True,
            "answer_ids": [answer.answer_id for answer in answers],
            "expiry": poll.expires_at.isoformat(),
            "allow_multiselect": poll.allow_multiselect,
            "layout_type": poll.layout_type,
            "finalized_at": (
                poll.finalized_at.isoformat() if poll.finalized_at is not None else None
            ),
            "results": results,
        }
    return {
        "question": dict(poll.question),
        "answers": [
            {
                "answer_id": answer.answer_id,
                "poll_media": {
                    **({"text": answer.text} if answer.text is not None else {}),
                    **({"emoji": answer.emoji} if answer.emoji is not None else {}),
                },
            }
            for answer in answers
        ],
        "expiry": poll.expires_at.isoformat(),
        "allow_multiselect": poll.allow_multiselect,
        "layout_type": poll.layout_type,
        "finalized_at": (poll.finalized_at.isoformat() if poll.finalized_at is not None else None),
        "results": results,
    }
