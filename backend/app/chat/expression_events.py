from __future__ import annotations

from collections.abc import Sequence

from redis.asyncio import Redis
from sqlalchemy import select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from app.chat.events import guild_topic, publish_dispatch
from app.chat.payloads import emoji_payload, soundboard_sound_payload, sticker_payload
from app.db.models import Emoji, EmojiRoleRestriction, Guild, SoundboardSound, Sticker

EmojiRoles = dict[tuple[int, str], tuple[list[str], list[str]]]


async def load_emoji_roles(session: AsyncSession, emojis: Sequence[Emoji]) -> EmojiRoles:
    """Read both restriction lists together for the requested emoji collection."""
    roles: EmojiRoles = {(item.id, item.origin_domain): ([], []) for item in emojis}
    if not roles:
        return roles
    rule = EmojiRoleRestriction
    rows = await session.execute(
        select(rule.emoji_id, rule.emoji_domain, rule.role_id, rule.role_domain, rule.allowed)
        .where(tuple_(rule.emoji_id, rule.emoji_domain).in_(list(roles)))
        .order_by(rule.emoji_domain, rule.emoji_id, rule.role_domain, rule.role_id)
    )
    for emoji_id, emoji_domain, role_id, role_domain, allowed in rows.tuples():
        allow, deny = roles[(emoji_id, emoji_domain)]
        (allow if allowed else deny).append(f"{role_id}@{role_domain}")
    return roles


async def guild_emoji_payloads(
    session: AsyncSession, emojis: Sequence[Emoji]
) -> list[dict[str, object]]:
    rules = await load_emoji_roles(session, emojis)
    return [emoji_payload(item, *rules[(item.id, item.origin_domain)]) for item in emojis]


async def publish_guild_emojis_update(
    session: AsyncSession,
    redis: Redis,
    guild: Guild,
) -> None:
    """Publish Discord's complete emoji collection after a committed mutation."""

    emojis = list(
        await session.scalars(
            select(Emoji)
            .where(
                Emoji.guild_id == guild.id,
                Emoji.guild_domain == guild.origin_domain,
            )
            .order_by(Emoji.origin_domain, Emoji.id)
        )
    )
    await publish_dispatch(
        redis,
        guild_topic(guild.origin_domain, guild.id),
        "GUILD_EMOJIS_UPDATE",
        {
            "guild_id": str(guild.id),
            "guild_domain": guild.origin_domain,
            "emojis": await guild_emoji_payloads(session, emojis),
        },
    )


async def publish_guild_stickers_update(
    session: AsyncSession,
    redis: Redis,
    guild: Guild,
) -> None:
    """Publish Discord's complete sticker collection after a committed mutation."""

    stickers = list(
        await session.scalars(
            select(Sticker)
            .where(
                Sticker.guild_id == guild.id,
                Sticker.guild_domain == guild.origin_domain,
            )
            .order_by(Sticker.origin_domain, Sticker.id)
        )
    )
    await publish_dispatch(
        redis,
        guild_topic(guild.origin_domain, guild.id),
        "GUILD_STICKERS_UPDATE",
        {
            "guild_id": str(guild.id),
            "guild_domain": guild.origin_domain,
            "stickers": [sticker_payload(item) for item in stickers],
        },
    )


async def publish_guild_soundboard_sounds_update(
    session: AsyncSession,
    redis: Redis,
    guild: Guild,
) -> None:
    """Publish Discord's complete soundboard collection after a committed mutation."""

    sounds = list(
        await session.scalars(
            select(SoundboardSound)
            .where(
                SoundboardSound.guild_id == guild.id,
                SoundboardSound.guild_domain == guild.origin_domain,
            )
            .order_by(SoundboardSound.origin_domain, SoundboardSound.id)
        )
    )
    await publish_dispatch(
        redis,
        guild_topic(guild.origin_domain, guild.id),
        "GUILD_SOUNDBOARD_SOUNDS_UPDATE",
        {
            "guild_id": str(guild.id),
            "guild_domain": guild.origin_domain,
            "soundboard_sounds": [soundboard_sound_payload(item) for item in sounds],
        },
    )
