from __future__ import annotations

from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.chat.e2ee import channel_encryption_policy_payload
from app.chat.e2ee_membership import (
    GUILD_E2EE_ACCESS_MUTATION_EVENTS,
    GUILD_E2EE_OPTIONAL_REKEY_EVENTS,
    pause_guild_e2ee_for_membership_change,
)
from app.chat.payloads import materialize_channel_created_at
from app.core.federation import (
    guild_crosspost_authority_event_ref,
    guild_message_authority_event_refs,
)
from app.core.settings import Settings
from app.core.task_wake import enqueue_best_effort
from app.db.materialization import materialize_updated_at
from app.db.models import Channel, Guild, GuildMember, Instance, User
from app.federation.events import build_envelope, queue_event
from app.federation.guilds import (
    SNAPSHOT_NEUTRAL_GUILD_EVENTS,
    assign_guild_sequence,
    lock_current_guild,
    remote_destinations_with_channel_access,
    store_guild_event,
)


def remember_guild_delivery_wakes(guild: Guild, destinations: Iterable[str]) -> None:
    pending = set(getattr(guild, "_federation_delivery_wakes", set()))
    pending.update(destinations)
    guild._federation_delivery_wakes = pending  # type: ignore[attr-defined]


async def wake_queued_guild_federation(guild: Guild) -> None:
    """Wake committed outbox destinations; the minute sweep remains a fallback."""

    destinations = set(getattr(guild, "_federation_delivery_wakes", set()))
    guild._federation_delivery_wakes = set()  # type: ignore[attr-defined]
    if not destinations:
        return
    from app.tasks import federation_deliver

    for destination in sorted(destinations):
        await enqueue_best_effort(federation_deliver, destination)


_departing_member: ContextVar[tuple[Guild, int, str] | None] = ContextVar(
    "departing_guild_member", default=None
)


@contextmanager
def removing_guild_member(guild: Guild, user_id: int, user_domain: str) -> Iterator[None]:
    """Exclude a departing member from fan-out while cleanup still needs its FK."""
    token = _departing_member.set((guild, user_id, user_domain))
    try:
        yield
    finally:
        _departing_member.reset(token)


async def remote_guild_destinations(
    session: AsyncSession, settings: Settings, guild: Guild
) -> set[str]:
    peers = select(GuildMember.user_domain).where(
        GuildMember.guild_id == guild.id,
        GuildMember.guild_domain == guild.origin_domain,
        GuildMember.user_domain != settings.domain,
    )
    departing = _departing_member.get()
    if departing is not None and departing[0] is guild:
        peers = peers.where(
            (GuildMember.user_id != departing[1]) | (GuildMember.user_domain != departing[2])
        )
    return set(await session.scalars(peers.distinct()))


def federation_channel_state(channel: Channel) -> dict[str, object]:
    """Render the complete authoritative channel state used by guild events."""

    return {
        "id": str(channel.id),
        "origin_domain": channel.origin_domain,
        "guild_id": str(channel.guild_id) if channel.guild_id is not None else None,
        "guild_domain": channel.guild_domain,
        "type": channel.type,
        "nsfw": bool(getattr(channel, "nsfw", False)),
        "name": channel.name,
        "topic": channel.topic,
        "position": channel.position,
        "parent_id": str(channel.parent_id) if channel.parent_id is not None else None,
        "parent_domain": channel.parent_domain,
        "permissions_synced": bool(channel.permissions_synced),
        "rate_limit_per_user": channel.rate_limit_per_user,
        "bitrate": channel.bitrate,
        "user_limit": channel.user_limit,
        "rtc_region": channel.rtc_region,
        "video_quality_mode": channel.video_quality_mode,
        # SQLAlchemy applies these defaults during INSERT. Guild mutations are
        # rendered before queue_guild_mutation flushes a newly-created channel,
        # so materialize the wire defaults here instead of emitting null.
        "flags": str(channel.flags or 0),
        "owner_id": str(channel.owner_id) if channel.owner_id is not None else None,
        "owner_domain": channel.owner_domain,
        "archived": channel.archived,
        "locked": channel.locked,
        "invitable": channel.invitable,
        "auto_archive_duration": channel.auto_archive_duration,
        "archive_timestamp": (
            channel.archive_timestamp.isoformat() if channel.archive_timestamp is not None else None
        ),
        "last_activity_at": (
            channel.last_activity_at.isoformat() if channel.last_activity_at is not None else None
        ),
        "message_count": channel.message_count,
        "total_message_sent": channel.total_message_sent,
        "member_count": channel.member_count,
        "starter_message_id": (
            str(channel.starter_message_id) if channel.starter_message_id is not None else None
        ),
        "starter_message_domain": channel.starter_message_domain,
        "last_thread_id": (
            str(channel.last_thread_id) if channel.last_thread_id is not None else None
        ),
        "last_thread_domain": channel.last_thread_domain,
        "default_auto_archive_duration": channel.default_auto_archive_duration,
        "default_thread_rate_limit_per_user": channel.default_thread_rate_limit_per_user,
        "available_tags": channel.available_tags or [],
        "applied_tag_ids": channel.applied_tag_ids or [],
        "default_reaction_emoji": channel.default_reaction_emoji,
        "default_sort_order": channel.default_sort_order,
        "default_forum_layout": channel.default_forum_layout,
        "e2ee_required": bool(channel.e2ee_required),
        "created_at": materialize_channel_created_at(channel).isoformat(),
        # Server defaults are populated during flush, but channel-create events
        # are rendered before queue_guild_mutation performs that flush.
        "federated_history_policy": channel.federated_history_policy or "inherit",
        "encryption_policy": channel_encryption_policy_payload(channel),
        "created_floor_id": str(channel.created_floor_id),
    }


SOUNDBOARD_DECIMAL_VOLUME_CAPABILITY = "guild-soundboard-decimal-volume/1"


def guild_event_uses_decimal_volume(event_type: str, content: dict[str, Any]) -> bool:
    if not event_type.startswith("guild.soundboard."):
        return False
    sounds = (
        content.get("soundboard_sounds", [])
        if event_type == "guild.soundboard.sounds.update"
        else [content.get("sound")]
    )
    return isinstance(sounds, list) and any(
        isinstance(sound, dict) and isinstance(sound.get("volume"), str) for sound in sounds
    )


async def queue_guild_mutation(
    session: AsyncSession,
    settings: Settings,
    guild: Guild,
    actor: User,
    event_type: str,
    content: dict[str, Any],
    *,
    channel: Channel | None = None,
    snapshot_required: bool = False,
    extra_destinations: Iterable[str] = (),
    e2ee_policy_channels: list[Channel] | None = None,
    pause_e2ee: bool = True,
    permission_source_changed: bool = False,
) -> int:
    """Sequence, retain, and durably fan out one authoritative guild mutation.

    The full envelope is retained at the home for permission-filtered gap fill.
    Live destinations that cannot currently inspect a channel receive a signed
    sequence-only redaction. Permission-sensitive mutations carry a snapshot
    fence; the receiver fetches a permission-filtered snapshot before accepting
    the retried event.
    """

    if guild.origin_domain != settings.domain:
        raise RuntimeError("only a guild home may emit guild mutations")
    guild = await lock_current_guild(session, guild)
    signer = await guild_mutation_signer(session, settings, guild, actor)
    if permission_source_changed or (
        pause_e2ee and event_type in GUILD_E2EE_ACCESS_MUTATION_EVENTS
    ):
        if channel is not None and (
            permission_source_changed or event_type.startswith("guild.overwrite.")
        ):
            paused = await pause_guild_e2ee_for_membership_change(session, guild, channel)
        else:
            paused = await pause_guild_e2ee_for_membership_change(session, guild)
        if e2ee_policy_channels is not None:
            known = {(item.id, item.origin_domain) for item in e2ee_policy_channels}
            e2ee_policy_channels.extend(
                item for item in paused if (item.id, item.origin_domain) not in known
            )
    snapshot_changed = event_type not in SNAPSHOT_NEUTRAL_GUILD_EVENTS
    if snapshot_changed:
        guild.snapshot_generation = int(getattr(guild, "snapshot_generation", 1) or 1) + 1
    seq = await assign_guild_sequence(session, guild)
    if event_type in {"guild.channel.create", "guild.channel.update"}:
        raw_channel = content.get("channel")
        if channel is None or not isinstance(raw_channel, dict):
            raise RuntimeError("channel mutations require their authoritative channel state")
        if (str(raw_channel.get("id")), raw_channel.get("origin_domain")) != (
            str(channel.id),
            channel.origin_domain,
        ):
            raise RuntimeError("channel mutation content does not match its authoritative row")
        # Channel state is commonly rendered before a newly-created row has
        # been flushed. Materialize the database-managed timestamp here, once,
        # so every producer signs the same version exposed by authority REST.
        await materialize_updated_at(session, channel)
        content = {
            **content,
            "channel": {
                **raw_channel,
                "version": channel.updated_at.isoformat(),
                "encryption_policy": channel_encryption_policy_payload(channel),
            },
        }
    context: dict[str, Any] = {
        "guild_id": str(guild.id),
        "guild_domain": guild.origin_domain,
        "seq": str(seq),
    }
    if permission_source_changed:
        context["permission_source_changed"] = True
    if not pause_e2ee and event_type in GUILD_E2EE_OPTIONAL_REKEY_EVENTS:
        context["access_unchanged"] = True
    if snapshot_changed:
        context["snapshot_generation"] = str(guild.snapshot_generation)
    if channel is not None:
        context.update(
            {
                "channel_id": str(channel.id),
                "channel_domain": channel.origin_domain,
            }
        )
    if snapshot_required:
        context["snapshot_required"] = True
        # Permission-sensitive receivers normally refresh from a snapshot.
        # Carry the durable generation as well so direct replay and older
        # peers cannot retain a permission cache under the previous fence.
        context["permission_generation"] = str(guild.permission_generation)
    envelope = await build_guild_authority_envelope(
        session,
        settings,
        guild,
        event_type,
        signer,
        content,
        context=context,
    )
    store_guild_event(session, guild, seq, str(envelope["event_id"]), envelope)

    destinations = await remote_guild_destinations(session, settings, guild)
    destinations.update(
        destination for destination in extra_destinations if destination != settings.domain
    )
    visible_destinations = (
        await remote_destinations_with_channel_access(session, settings, guild, channel)
        if channel is not None and not channel.unavailable
        else destinations
    )
    if visible_destinations and guild_event_uses_decimal_volume(event_type, content):
        # Legacy guild feeds require a JSON number. Only the upgraded peers
        # receive fractional sound updates; every peer advances the same seq.
        visible_destinations = set(
            await session.scalars(
                select(Instance.domain).where(
                    Instance.domain.in_(visible_destinations),
                    Instance.capabilities.contains([SOUNDBOARD_DECIMAL_VOLUME_CAPABILITY]),
                )
            )
        )
    hidden_destinations = destinations - visible_destinations
    for destination in sorted(visible_destinations & destinations):
        await queue_event(
            session,
            settings,
            destination,
            envelope,
            discover_destination=False,
        )
    if hidden_destinations:
        owner = await guild_authority_owner(session, settings, guild)
        redacted_context = dict(context)
        redacted = await build_guild_authority_envelope(
            session,
            settings,
            guild,
            "guild.event.redacted",
            owner,
            {"original_type": event_type},
            context=redacted_context,
        )
        for destination in sorted(hidden_destinations):
            await queue_event(
                session,
                settings,
                destination,
                redacted,
                discover_destination=False,
            )
    remember_guild_delivery_wakes(guild, destinations)
    return seq


async def guild_authority_owner(
    session: AsyncSession,
    settings: Settings,
    guild: Guild,
    *,
    for_update: bool = True,
) -> User:
    """Resolve the exact current owner used for guild-authority attestations."""

    if guild.origin_domain != settings.domain:
        raise RuntimeError("only a guild home may resolve its authority owner")
    if for_update:
        guild = await lock_current_guild(session, guild)
        owner = await session.scalar(
            select(User)
            .where(
                User.id == guild.owner_id,
                User.origin_domain == guild.owner_domain,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    else:
        owner = await session.get(User, (guild.owner_id, guild.owner_domain))
    if owner is None or owner.is_local != (owner.origin_domain == settings.domain):
        raise RuntimeError("guild authority owner identity is unavailable")
    return owner


async def build_guild_authority_envelope(
    session: AsyncSession,
    settings: Settings,
    guild: Guild,
    event_type: str,
    signer: User,
    content: dict[str, Any],
    *,
    context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a guild event with an exact current-owner authority attestation."""

    envelope_context = dict(context or {})
    authority_message_author: GuildMember | None = None
    message_refs = guild_message_authority_event_refs(
        event_type,
        content,
        envelope_context,
        expected_authority=settings.domain,
    )
    owner_signed_crosspost = guild_crosspost_authority_event_ref(
        event_type,
        content,
        envelope_context,
        expected_authority=settings.domain,
    ) == (guild.id, guild.origin_domain)
    raw_message = content.get("message")
    crosspost_flag = bool(
        isinstance(raw_message, dict)
        and isinstance(raw_message.get("flags"), int)
        and not isinstance(raw_message.get("flags"), bool)
        and raw_message["flags"] & (1 << 1)
    )
    if crosspost_flag and not owner_signed_crosspost:
        raise ValueError("announcement copy authority binding is invalid")
    if owner_signed_crosspost and (signer.id, signer.origin_domain) != (
        guild.owner_id,
        guild.owner_domain,
    ):
        raise ValueError("announcement copy must be signed by the current guild owner")
    if (
        message_refs is not None
        and (signer.id, signer.origin_domain) == (guild.owner_id, guild.owner_domain)
        and not owner_signed_crosspost
    ):
        if message_refs[:2] != (guild.id, guild.origin_domain):
            raise RuntimeError("guild message context does not match its authority")
        authority_message_author = await session.get(
            GuildMember,
            (
                guild.id,
                guild.origin_domain,
                message_refs[2],
                message_refs[3],
            ),
        )
        if authority_message_author is None:
            raise RuntimeError("guild message author is not an authority member")
    if "seq" in envelope_context:
        # Sequence/snapshot bookkeeping updates the Guild row for every event.
        # Sign the resulting authority timestamp so replica-local receipt time
        # can never become the public If-Match token.
        await materialize_updated_at(session, guild)
        envelope_context["guild_version"] = guild.updated_at.isoformat()
    return await build_envelope(
        session,
        settings,
        event_type,
        signer,
        content,
        context=envelope_context,
        authority_attested_guild=guild,
        authority_attested_guild_message_author=authority_message_author,
    )


async def guild_mutation_signer(
    session: AsyncSession,
    settings: Settings,
    guild: Guild,
    actor: User,
) -> User:
    """Return the signer for an authoritative guild mutation.

    Ordinary mutations are signed by their local actor. A signed federation
    proxy may act for a remote guild member; in that case the exact current
    guild owner is authority-attested while the service keeps the remote actor
    for permission checks and audit attribution.
    """

    if guild.origin_domain != settings.domain:
        raise RuntimeError("only a guild home may sign guild mutations")
    if actor.is_local and actor.origin_domain == settings.domain:
        return actor
    return await guild_authority_owner(session, settings, guild)


async def queue_guild_access_revocation(
    session: AsyncSession,
    settings: Settings,
    guild: Guild,
    *,
    user_id: int,
    user_domain: str,
    reason: str,
) -> set[str]:
    """Send a direct removal that remains usable after the last member leaves."""

    if user_domain == settings.domain:
        return set()
    owner = await guild_authority_owner(session, settings, guild)
    revoked = await build_guild_authority_envelope(
        session,
        settings,
        guild,
        "guild.access.revoked",
        owner,
        {
            "target": {"id": str(user_id), "domain": user_domain},
            "reason": reason,
        },
        context={
            "guild_id": str(guild.id),
            "guild_domain": guild.origin_domain,
        },
    )
    await queue_event(
        session,
        settings,
        user_domain,
        revoked,
        discover_destination=False,
    )
    remember_guild_delivery_wakes(guild, (user_domain,))
    return {user_domain}


async def queue_guild_instance_access_revocation(
    session: AsyncSession,
    settings: Settings,
    guild: Guild,
    *,
    instance_domain: str,
    reason: str,
) -> set[str]:
    """Revoke every cached membership held by one remote instance."""

    if instance_domain == settings.domain:
        raise ValueError("the local instance cannot be revoked from its own guild")
    owner = await guild_authority_owner(session, settings, guild)
    revoked = await build_guild_authority_envelope(
        session,
        settings,
        guild,
        "guild.instance_access.revoked",
        owner,
        {"target_domain": instance_domain, "reason": reason},
        context={"guild_id": str(guild.id), "guild_domain": guild.origin_domain},
    )
    await queue_event(
        session,
        settings,
        instance_domain,
        revoked,
        discover_destination=False,
    )
    remember_guild_delivery_wakes(guild, (instance_domain,))
    return {instance_domain}
