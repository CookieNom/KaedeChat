from __future__ import annotations

from sqlalchemy import Select, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.chat.events import guild_topic
from app.chat.guild_revision import queue_guild_mutation
from app.chat.payloads import message_payload
from app.chat.permissions import calculate_permissions
from app.chat.postcommit import queue_postcommit_dispatch
from app.core.permissions import Permission
from app.core.settings import Settings
from app.core.snowflake import SnowflakeGenerator
from app.db.models import Channel, Guild, Message, MessageProjection, User
from app.federation.replication import profile_from_user

JOIN_MESSAGE_TYPE = 7


def welcome_channels(guild: Guild) -> Select[tuple[Channel]]:
    return select(Channel).where(
        Channel.guild_id == guild.id,
        Channel.guild_domain == guild.origin_domain,
        Channel.origin_domain == guild.origin_domain,
        Channel.type == 0,
        Channel.unavailable.is_(False),
        Channel.encryption_mode == "plaintext",
    )


async def welcome_member(
    session: AsyncSession,
    settings: Settings,
    snowflake: SnowflakeGenerator,
    guild: Guild,
    user: User,
) -> None:
    if not guild.welcome_enabled or user.account_type != "human":
        return
    query = welcome_channels(guild)
    if guild.system_channel_id is not None:
        query = query.where(Channel.id == guild.system_channel_id)
    else:
        query = query.where(Channel.nsfw.is_(False)).order_by(Channel.position, Channel.id)
    for channel in await session.scalars(query):
        permissions, _ = await calculate_permissions(session, guild, user, channel=channel)
        if permissions & Permission.VIEW_CHANNEL:
            await persist_guild_notice(
                session,
                settings,
                snowflake,
                guild=guild,
                channel=channel,
                author=user,
                message_type=JOIN_MESSAGE_TYPE,
                content="just slid into the server.",
            )
            return


async def persist_guild_notice(
    session: AsyncSession,
    settings: Settings,
    snowflake: SnowflakeGenerator,
    *,
    guild: Guild,
    channel: Channel,
    author: User,
    message_type: int,
    content: str,
    message_id: int | None = None,
) -> dict[str, object]:
    message = Message(
        id=message_id if message_id is not None else await snowflake.mint(),
        origin_domain=settings.domain,
        channel_id=channel.id,
        channel_domain=channel.origin_domain,
        author_id=author.id,
        author_domain=author.origin_domain,
        content=content,
        encryption_policy_generation=channel.encryption_policy_generation,
        encryption_epoch=channel.encryption_epoch,
        message_type=message_type,
        flags=0,
        mention_user_refs=[],
    )
    session.add(message)
    await session.flush()
    channel.last_message_id = message.id
    channel.last_message_domain = message.origin_domain
    session.add(
        MessageProjection(
            message_id=message.id,
            message_domain=message.origin_domain,
            channel_id=channel.id,
            channel_domain=channel.origin_domain,
            mention_user_refs=[],
        )
    )
    rendered = message_payload(message, author, [])
    await queue_guild_mutation(
        session,
        settings,
        guild,
        author,
        "guild.message.create",
        {"message": rendered, "author": profile_from_user(author)},
        channel=channel,
    )
    queue_postcommit_dispatch(
        session,
        guild_topic(guild.origin_domain, guild.id),
        "MESSAGE_CREATE",
        rendered,
    )
    return rendered
