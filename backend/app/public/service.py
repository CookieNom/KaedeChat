"""Publishing rules shared by posting, settings, withdrawal and staff controls."""

from __future__ import annotations

import re
import secrets
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime

from fastapi import HTTPException
from sqlalchemy import delete, or_, select, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Attachment, Channel, Invite, Message, User
from app.public.models import (
    PublicAuthorSuspension,
    PublicConsent,
    PublicForum,
    PublicMedia,
    PublicPost,
    PublicSearchOutbox,
)
from app.public.visibility import row

# Raise this when what authors agree to changes. Everyone then confirms again.
POLICY_VERSION = 1


def public_id() -> str:
    return secrets.token_hex(8)


def public_slug(name: str, fallback: str) -> str:
    plain = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode().lower()
    words = re.sub(r"[^a-z0-9]+", "-", plain).strip("-")[:48].strip("-")
    return f"{words or fallback}-{secrets.token_hex(4)}"


@dataclass(frozen=True, slots=True)
class PublicPermission:
    """An author's confirmed permission for the post being written."""

    forum_id: str
    alias: str | None
    indexable: bool
    shopping: bool


@dataclass(frozen=True, slots=True)
class LiveForum:
    id: str
    indexable: bool
    shopping: bool
    slug: str
    guild_slug: str


async def live_forum(session: AsyncSession, channel_id: int, domain: str) -> LiveForum | None:
    # Skip the full check for the many forums that were never made public.
    if (
        await session.scalar(
            select(PublicForum.id).where(
                PublicForum.channel_id == channel_id,
                PublicForum.channel_domain == domain,
                PublicForum.disabled_at.is_(None),
            )
        )
        is None
    ):
        return None
    found = await row(
        session,
        "SELECT id, indexable, shopping, slug, guild_slug FROM live_forums "
        "WHERE channel_id = :id AND channel_domain = :domain",
        {"id": channel_id, "domain": domain},
    )
    return LiveForum(**found) if found is not None else None


async def live_topic_id(session: AsyncSession, topic_id: int, domain: str) -> str | None:
    found = await row(
        session,
        "SELECT id FROM live_topics WHERE topic_id = :id AND topic_domain = :domain",
        {"id": topic_id, "domain": domain},
    )
    return found["id"] if found is not None else None


async def author_eligible(session: AsyncSession, author: User) -> bool:
    return (
        author.is_local
        and author.account_type == "human"
        and await session.get(PublicAuthorSuspension, (author.id, author.origin_domain)) is None
    )


def consent_covers(consent: PublicConsent | None, forum: LiveForum) -> bool:
    return (
        consent is not None
        and consent.policy_version == POLICY_VERSION
        and (consent.indexable or not forum.indexable)
        and (consent.shopping or not forum.shopping)
    )


async def public_permission(
    session: AsyncSession,
    author: User,
    *,
    forum_id: int | None,
    forum_domain: str | None,
    topic: Channel | None,
    acknowledged: bool | None,
) -> PublicPermission | None:
    """Return permission to publish, or None when the post stays members only.

    Callers hold the guild mutation lock, so visibility cannot change before the insert.
    ``topic`` is None for a new topic's first post.
    """
    if forum_id is None or forum_domain is None:
        return None
    forum = await live_forum(session, forum_id, forum_domain)
    if forum is None or not await author_eligible(session, author):
        return None
    if topic is not None and await live_topic_id(session, topic.id, topic.origin_domain) is None:
        return None
    if acknowledged is not True:
        raise HTTPException(409, detail={"code": "PUBLIC_FORUM_APP_UPDATE_REQUIRED"})
    consent = await session.get(PublicConsent, (forum.id, author.id, author.origin_domain))
    if consent is None or not consent_covers(consent, forum):
        raise HTTPException(409, detail={"code": "PUBLIC_FORUM_CONFIRMATION_REQUIRED"})
    return PublicPermission(forum.id, consent.alias, forum.indexable, forum.shopping)


async def publish(
    session: AsyncSession,
    permission: PublicPermission,
    message: Message,
    attachments: Sequence[Attachment],
    *,
    starter: bool,
) -> None:
    post = PublicPost(
        id=public_id(),
        forum_id=permission.forum_id,
        topic_id=message.channel_id,
        topic_domain=message.channel_domain,
        starter=starter,
        message_id=message.id,
        message_domain=message.origin_domain,
        author_id=message.author_id,
        author_domain=message.author_domain,
        alias=permission.alias,
        indexable=permission.indexable,
        shopping=permission.shopping,
        policy_version=POLICY_VERSION,
    )
    session.add(post)
    await session.flush()
    await bind_media(session, post.id, attachments)
    await session.execute(
        insert(PublicSearchOutbox).values(post_id=post.id).on_conflict_do_nothing()
    )


async def bind_media(
    session: AsyncSession, post_id: str, attachments: Sequence[Attachment]
) -> None:
    if attachments:
        await session.execute(
            insert(PublicMedia)
            .values(
                [
                    {
                        "id": public_id(),
                        "post_id": post_id,
                        "attachment_id": item.id,
                        "attachment_domain": item.origin_domain,
                    }
                    for item in attachments
                ]
            )
            .on_conflict_do_nothing()
        )


async def bind_edited_media(session: AsyncSession, message: Message) -> None:
    """Bind files added by an edit. A database trigger retires removed ones."""
    post_id = await session.scalar(
        select(PublicPost.id).where(
            PublicPost.message_id == message.id,
            PublicPost.message_domain == message.origin_domain,
            PublicPost.withdrawn_at.is_(None),
        )
    )
    if post_id is None:
        return
    await session.flush()
    attachments = await session.scalars(
        select(Attachment).where(
            Attachment.message_id == message.id,
            Attachment.message_domain == message.origin_domain,
            Attachment.deleted_at.is_(None),
        )
    )
    await bind_media(session, post_id, list(attachments))


async def queue_removal(session: AsyncSession, forum_ids: Sequence[str]) -> None:
    """Clear cached media and search entries for whole forums."""
    if not forum_ids:
        return
    parameters = {"forums": list(forum_ids)}
    await session.execute(
        text(
            "INSERT INTO public_cache_purges (path) "
            "SELECT DISTINCT '/media/public/' || p.id || '/' FROM public_posts p "
            "JOIN public_media m ON m.post_id = p.id WHERE p.forum_id = ANY(:forums)"
        ),
        parameters,
    )
    await refresh_search(session, forum_ids)


async def refresh_search(session: AsyncSession, forum_ids: Sequence[str]) -> None:
    await session.execute(
        text(
            "INSERT INTO public_search_outbox (post_id) SELECT id FROM public_posts "
            "WHERE forum_id = ANY(:forums) ORDER BY id "
            "ON CONFLICT (post_id) DO UPDATE SET queued_at = clock_timestamp()"
        ),
        {"forums": list(forum_ids)},
    )


async def disable_forums(session: AsyncSession, forums: Sequence[PublicForum]) -> None:
    """End these public periods for good. Turning a forum on again starts a new one."""
    active = [forum for forum in forums if forum.disabled_at is None]
    for forum in active:
        forum.disabled_at = datetime.now(UTC)
        forum.was_live = False
        forum.version += 1
    await session.flush()
    await queue_removal(session, [forum.id for forum in active])


async def withdraw_author(session: AsyncSession, user: User, *, erase: bool = False) -> None:
    """Withdraw everything an author published, before any slower message cleanup."""
    mine = (PublicPost.author_id == user.id, PublicPost.author_domain == user.origin_domain)
    await session.execute(
        update(PublicPost)
        .where(*mine, PublicPost.withdrawn_at.is_(None))
        .values(withdrawn_at=text("now()"))
        .execution_options(synchronize_session=False)
    )
    if erase:
        await session.execute(
            update(PublicPost)
            .where(*mine, PublicPost.alias.is_not(None))
            .values(alias=None)
            .execution_options(synchronize_session=False)
        )
        await session.execute(
            delete(PublicConsent).where(
                PublicConsent.user_id == user.id, PublicConsent.user_domain == user.origin_domain
            )
        )


async def usable_invite(session: AsyncSession, guild_id: int, domain: str, code: str) -> bool:
    """A plain, unexpired invite. Never one that grants roles or targets people."""
    invite = await session.scalar(
        select(Invite).where(
            Invite.code == code,
            Invite.guild_id == guild_id,
            Invite.guild_domain == domain,
            Invite.revoked_at.is_(None),
            or_(Invite.expires_at.is_(None), Invite.expires_at > datetime.now(UTC)),
            or_(Invite.max_uses.is_(None), Invite.uses < Invite.max_uses),
        )
    )
    return (
        invite is not None
        and not invite.role_ids
        and not invite.target_user_ids
        and invite.target_user_id is None
    )
