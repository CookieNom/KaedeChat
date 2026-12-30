"""Negotiated delivery for one remote guild and subscriber instance."""

from __future__ import annotations

import base64
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from fastapi import HTTPException
from sqlalchemy import exists, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.chat.message_flags import MESSAGE_FLAG_SUPPRESS_NOTIFICATIONS
from app.core.federation import GUILD_MUTATION_EVENT_TYPES
from app.core.settings import DOMAIN_RE, Settings
from app.db.models import (
    Channel,
    Guild,
    GuildMember,
    GuildSubscription,
    Message,
    MessageProjection,
    ReplicaCachePolicy,
)
from app.federation.cache_policy import Limits
from app.federation.network import normalize_domain, peer_advertises
from app.federation.replication import advance_channel_cursor, database_snowflake

if TYPE_CHECKING:
    from app.federation.schemas import EventEnvelope

CAPABILITY = "guild-subscriptions/1"
CREATES = {"guild.message.create", "guild.message.committed"}
BODY_EVENTS = CREATES | {"guild.message.update", "guild.automod.execution", "guild.poll.finalize"}
WARM_SECONDS = 300
CHECKPOINT_FIELDS = frozenset(
    {
        "id",
        "channel_id",
        "author_id",
        "author_domain",
        "created_at",
        "mention_user_refs",
        "direct_mention_user_refs",
        "mention_role_refs",
        "mention_everyone",
        "flags",
    }
)


def minimal_proxy_metadata(envelope: EventEnvelope) -> bool:
    """Proxy inboxes retain the full signed event, including extension fields."""
    if envelope.model_extra or envelope.actor.model_extra:
        return False
    # Only one valid origin signature is needed for authentication. Other
    # entries also survive in the inbox and must have the wire format.
    for signatures in envelope.signatures.values():
        for signature in signatures.values():
            try:
                if len(base64.b64decode(signature, validate=True)) != 64:
                    return False
            except ValueError:
                return False
    context = envelope.context
    if context.get("guild_domain") != envelope.origin:
        return False
    for field, value in context.items():
        if field in {
            "guild_id",
            "seq",
            "snapshot_generation",
            "permission_generation",
            "channel_id",
        }:
            try:
                database_snowflake(value, field)
            except ValueError:
                return False
        elif field in {"guild_domain", "channel_domain"}:
            if value != envelope.origin:
                return False
        elif field in {"snapshot_required", "permission_source_changed", "access_unchanged"}:
            if not isinstance(value, bool):
                return False
        elif field == "guild_version":
            try:
                if datetime.fromisoformat(value).tzinfo is None:
                    return False
            except (TypeError, ValueError):
                return False
        else:
            return False
    return "guild_id" in context and "seq" in context


def minimal_redaction(content: dict[str, Any]) -> bool:
    """Only envelope shapes emitted by the authority may enter durable storage."""
    if "checkpoint" in content:
        return minimal_checkpoint(content)
    kind = content.get("original_type")
    if "invalidate_id" in content:
        if kind != "guild.message.update" or set(content) != {"original_type", "invalidate_id"}:
            return False
        try:
            database_snowflake(content["invalidate_id"], "message")
        except ValueError:
            return False
        return True
    return (
        set(content) == {"original_type"}
        and isinstance(kind, str)
        and kind in GUILD_MUTATION_EVENT_TYPES | CREATES | {"guild.member.add"}
    )


def minimal_checkpoint(content: dict[str, Any]) -> bool:
    """Reject body-shaped data before creating a durable inbox envelope."""
    raw = content.get("checkpoint")
    if (
        not isinstance(raw, dict)
        or not set(raw) <= CHECKPOINT_FIELDS
        or set(content) != {"original_type", "checkpoint"}
    ):
        return False
    if content.get("original_type") not in ("guild.message.create", "guild.message.committed"):
        return False
    for key in ("mention_user_refs", "direct_mention_user_refs", "mention_role_refs"):
        refs = raw.get(key, [])
        if not isinstance(refs, list) or any(
            not isinstance(item, dict)
            or set(item) != {"id", "origin_domain"}
            or not isinstance(item["origin_domain"], str)
            or not isinstance(item["id"], str)
            for item in refs
        ):
            return False
        for item in refs:
            if not DOMAIN_RE.fullmatch(item["origin_domain"]):
                return False
            try:
                database_snowflake(item["id"], "mention")
            except ValueError:
                return False
    try:
        for key in ("id", "channel_id", "author_id"):
            database_snowflake(raw.get(key), key)
        if datetime.fromisoformat(raw.get("created_at", "")).tzinfo is None:
            return False
    except (TypeError, ValueError):
        return False
    return (
        isinstance(raw.get("author_domain"), str)
        and DOMAIN_RE.fullmatch(raw["author_domain"]) is not None
        and isinstance(raw.get("mention_everyone", False), bool)
        and type(raw.get("flags", 0)) is int
        and raw.get("flags", 0) in {0, MESSAGE_FLAG_SUPPRESS_NOTIFICATIONS}
    )


async def requested_mode(session: AsyncSession, guild_id: int, origin: str) -> str | None:
    rule = await session.get(ReplicaCachePolicy, f"{guild_id}@{origin}")
    return Limits.model_validate(rule.limits).delivery if rule else None


async def supports_delivery(session: AsyncSession, origin: str) -> bool:
    return await peer_advertises(session, origin, CAPABILITY) and await peer_advertises(
        session, origin, "guild-history-page/1"
    )


async def require_support(session: AsyncSession, origin: str) -> None:
    if not await supports_delivery(session, origin):
        raise HTTPException(409, detail={"code": "GUILD_DELIVERY_UNSUPPORTED"})


async def negotiate(session: AsyncSession, guild: Guild, subscriber: str, mode: str | None) -> None:
    """Called under the authority guild lock, before admitting a new member."""
    key = guild.id, guild.origin_domain, subscriber
    agreement = await session.get(GuildSubscription, key)
    if mode is not None:
        await require_support(session, subscriber)
        if mode == "proxy" and await session.scalar(
            select(
                exists().where(
                    Channel.guild_id == guild.id,
                    Channel.guild_domain == guild.origin_domain,
                    Channel.unavailable.is_(False),
                    Channel.encryption_mode != "plaintext",
                )
            )
        ):
            raise HTTPException(409, detail={"code": "GUILD_DELIVERY_UNSUPPORTED"})
    if (agreement.mode if agreement else None) == mode:
        return
    if await session.scalar(
        select(
            exists().where(
                GuildMember.guild_id == guild.id,
                GuildMember.guild_domain == guild.origin_domain,
                GuildMember.user_domain == subscriber,
            )
        )
    ):
        raise HTTPException(409, detail={"code": "GUILD_DELIVERY_CONFLICT"})
    if mode is None:
        if agreement is not None:
            await session.delete(agreement)
    elif agreement is None:
        session.add(
            GuildSubscription(
                guild_id=guild.id,
                guild_domain=guild.origin_domain,
                subscriber=subscriber,
                mode=mode,
            )
        )
    else:
        agreement.mode = mode
        agreement.warm = {}
    await session.flush()


async def warm_after_read(
    session: AsyncSession, guild_id: int, origin: str, subscriber: str, channel_id: int
) -> None:
    """A fresh authorized interactive page is the catch-up barrier."""
    agreement = await session.get(
        GuildSubscription,
        (guild_id, origin, subscriber),
        with_for_update=True,
        populate_existing=True,
    )
    if agreement is None or agreement.mode != "selective":
        return
    now = int(datetime.now(UTC).timestamp())
    active = {key: end for key, end in agreement.warm.items() if end > now}
    active[str(channel_id)] = now + WARM_SECONDS
    agreement.warm = active


async def delivery_envelope(
    session: AsyncSession, settings: Settings, destination: str, envelope: dict[str, Any]
) -> dict[str, Any]:
    """Use the same signed, sequence-preserving projection for outbox and gap fill."""
    kind = envelope.get("type")
    context = envelope.get("context")
    if (
        kind not in BODY_EVENTS
        or not isinstance(context, dict)
        or context.get("guild_domain") != settings.domain
    ):
        return envelope
    guild_id = database_snowflake(context.get("guild_id"), "guild")
    agreement = await session.get(GuildSubscription, (guild_id, settings.domain, destination))
    # A selective subscriber can receive full events after a downgrade.
    # A proxy agreement must never fall back to sending message bodies.
    if agreement is None or (
        agreement.mode == "selective" and not await supports_delivery(session, destination)
    ):
        return envelope
    from app.chat.guild_revision import build_guild_authority_envelope, guild_authority_owner

    content = envelope["content"]
    raw = content.get("message", {})
    notice: dict[str, Any] = {"original_type": kind}
    if kind in CREATES:
        channel_id = database_snowflake(raw.get("channel_id"), "channel")
        if agreement.mode == "selective":
            # Required MLS events and encrypted notification routing never thin out.
            if (
                raw.get("e2ee")
                or content.get("e2ee_control")
                or raw.get("author_domain") == destination
                or raw.get("message_type")
                or content.get("thread_starter")
                or raw.get("webhook")
                or raw.get("poll")
                or raw.get("flags")
            ):
                return envelope
            channel = await session.get(Channel, (channel_id, settings.domain))
            if (
                channel is None
                or not channel.remote_history_reads
                or channel.encryption_mode != "plaintext"
                or agreement.warm.get(str(channel_id), 0) > datetime.now(UTC).timestamp()
            ):
                return envelope
        # Webhook execution can outlive its creator's membership. Subscribers
        # require a member author for a checkpoint. Keep a plain redaction
        # when that binding is no longer available.
        member_author = True
        if raw.get("webhook"):
            membership = await session.get(
                GuildMember,
                (
                    guild_id,
                    settings.domain,
                    database_snowflake(raw.get("author_id"), "author"),
                    raw.get("author_domain"),
                ),
            )
            # Gap fill can run after a later join. Current membership alone
            # cannot prove the subscriber had a member at this sequence.
            try:
                created = datetime.fromisoformat(raw.get("created_at", ""))
                member_author = membership is not None and membership.joined_at < created
            except (TypeError, ValueError):
                member_author = False
        if not raw.get("e2ee") and not content.get("e2ee_control") and member_author:
            notice["checkpoint"] = {key: raw[key] for key in CHECKPOINT_FIELDS if key in raw}
            notice["checkpoint"]["flags"] = (
                int(raw.get("flags", 0)) & MESSAGE_FLAG_SUPPRESS_NOTIFICATIONS
            )
            if not minimal_checkpoint(notice):
                raise ValueError("invalid authority checkpoint")
    elif agreement.mode != "proxy":
        return envelope
    elif kind in {"guild.message.update", "guild.poll.finalize"}:
        # Proxy readers have no local poll to finalize. Use the existing
        # subscriptions/1 message invalidation so they refresh the open poll.
        notice["original_type"] = "guild.message.update"
        notice["invalidate_id"] = raw["id"]
    guild = await session.get(Guild, (guild_id, settings.domain))
    if guild is None:
        raise ValueError("subscription guild disappeared")
    owner = await guild_authority_owner(session, settings, guild)
    return await build_guild_authority_envelope(
        session,
        settings,
        guild,
        "guild.event.redacted",
        owner,
        notice,
        context={
            key: context[key]
            for key in (
                "guild_id",
                "guild_domain",
                "seq",
                "snapshot_generation",
                "snapshot_required",
            )
            if key in context
        },
    )


async def checkpoint_message(session: AsyncSession, guild: Guild, raw: dict[str, Any]) -> Message:
    from app.federation.guilds import _event_datetime, _validated_guild_message_mentions

    identifier = database_snowflake(raw.get("id"), "message")
    channel_id = database_snowflake(raw.get("channel_id"), "channel")
    author_id = database_snowflake(raw.get("author_id"), "author")
    author_domain = normalize_domain(str(raw.get("author_domain", "")))
    origin = guild.origin_domain
    channel = await session.get(Channel, (channel_id, origin))
    if (
        channel is None
        or channel.unavailable
        or not channel.federation_delivery
        or (channel.guild_id, channel.guild_domain) != (guild.id, origin)
        or channel.encryption_mode != "plaintext"
        or identifier < channel.created_floor_id
    ):
        raise ValueError("invalid checkpoint channel")
    if not await session.get(GuildMember, (guild.id, origin, author_id, author_domain)):
        raise ValueError("invalid checkpoint author")
    _, users, roles, everyone = _validated_guild_message_mentions(raw, guild)
    _, direct, _, _ = _validated_guild_message_mentions(
        {"mention_user_refs": raw.get("direct_mention_user_refs", [])}, guild
    )
    if any(ref not in users for ref in direct):
        raise ValueError("invalid checkpoint direct mentions")
    message = Message(
        id=identifier,
        origin_domain=origin,
        channel_id=channel_id,
        channel_domain=origin,
        author_id=author_id,
        author_domain=author_domain,
        history_checkpoint=True,
        flags=raw.get("flags", 0),
        created_at=_event_datetime(raw.get("created_at"), "created"),
        mention_user_refs=users,
        mention_role_refs=roles,
        mention_everyone=everyone,
        encryption_policy_generation=channel.encryption_policy_generation,
    )
    session.add(message)
    await session.flush()
    session.add(
        MessageProjection(
            message_id=identifier,
            message_domain=origin,
            channel_id=channel_id,
            channel_domain=origin,
            mention_user_refs=users,
            direct_mention_user_refs=direct,
        )
    )
    await advance_channel_cursor(session, channel, identifier, origin)
    return message
