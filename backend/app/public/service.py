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
from app.public.visibility import live, row, rows

# Raise this when what authors agree to changes. Everyone then confirms again.
POLICY_VERSION = 1
# Marks an older post that the guild owner made public without asking its author.
OWNER_PUBLISHED = 0

# Messages written before their topic was public. A reply counts only when its topic is
# public or would become public too. Anything published before never comes back.
OLDER_POSTS = """, withdrew AS (
    -- An owner cannot publish for someone who took a post down in this guild.
    SELECT DISTINCT p.author_id AS user_id, p.author_domain AS user_domain
    FROM public_posts p
    JOIN public_forums f ON f.id = p.forum_id
        AND f.guild_id = :guild AND f.guild_domain = :guild_domain
    JOIN messages m ON m.id = p.message_id AND m.origin_domain = p.message_domain
        AND m.deleted_at IS NULL AND m.e2ee IS NULL
    WHERE p.withdrawn_at IS NOT NULL
), candidates AS (
    SELECT m.id, m.origin_domain, m.author_id, m.author_domain, m.created_at,
        t.id AS topic_id, t.origin_domain AS topic_domain, lf.id AS forum_id,
        (m.id, m.origin_domain) IS NOT DISTINCT FROM
            (t.starter_message_id, t.starter_message_domain) AS starter
    FROM live_forums lf
    JOIN channels t ON t.parent_id = lf.channel_id AND t.parent_domain = lf.channel_domain
        AND t.type = 11 AND NOT t.unavailable AND t.encryption_mode = 'plaintext'
    JOIN messages m ON m.channel_id = t.id AND m.channel_domain = t.origin_domain
        AND m.deleted_at IS NULL AND m.safety_state IS NULL AND m.e2ee IS NULL
        AND m.forwarded_message_id IS NULL AND m.webhook_id IS NULL
        AND m.application_id IS NULL AND m.message_type IN (0, 19)
    JOIN users u ON u.id = m.author_id AND u.origin_domain = m.author_domain
        AND u.is_local AND u.account_type = 'human'
        AND u.deleted_at IS NULL AND u.disabled_at IS NULL
    WHERE lf.guild_id = :guild AND lf.guild_domain = :guild_domain
      AND (CAST(:forum AS varchar) IS NULL OR lf.id = :forum)
      AND (CAST(:topic AS bigint) IS NULL
           OR (t.id = :topic AND t.origin_domain = :topic_domain))
      AND NOT EXISTS (
          SELECT FROM public_posts p
          WHERE p.message_id = m.id AND p.message_domain = m.origin_domain
      )
      AND NOT EXISTS (
          SELECT FROM public_author_suspensions s
          WHERE s.user_id = m.author_id AND s.user_domain = m.author_domain
      )
      AND (CAST(:author AS bigint) IS NULL
           OR (m.author_id = :author AND m.author_domain = :author_domain))
      AND (CAST(:author AS bigint) IS NOT NULL
           OR (m.author_id, m.author_domain) NOT IN (SELECT user_id, user_domain FROM withdrew))
), older AS (
    SELECT c.* FROM candidates c
    WHERE c.starter OR (c.topic_id, c.topic_domain) IN (
        SELECT topic_id, topic_domain FROM candidates WHERE starter
        UNION ALL
        SELECT topic_id, topic_domain FROM live_topics
        WHERE guild_id = :guild AND guild_domain = :guild_domain
    )
)"""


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


def older_scope(
    guild: tuple[int, str],
    *,
    forum_id: str | None = None,
    topic: Channel | None = None,
    author: User | None = None,
) -> dict[str, object]:
    return {
        "guild": guild[0],
        "guild_domain": guild[1],
        "forum": forum_id,
        "topic": topic.id if topic else None,
        "topic_domain": topic.origin_domain if topic else None,
        "author": author.id if author else None,
        "author_domain": author.origin_domain if author else None,
    }


async def count_older_posts(session: AsyncSession, scope: dict[str, object]) -> dict[str, int]:
    """Older posts that could be made public, by public forum ID."""
    found = await rows(
        session,
        f"{OLDER_POSTS} SELECT forum_id, count(*) AS total FROM older GROUP BY forum_id",  # noqa: S608
        scope,
    )
    return {item["forum_id"]: item["total"] for item in found}


async def publish_older_posts(
    session: AsyncSession, scope: dict[str, object], permission: PublicPermission | None
) -> int:
    """Publish matching older posts, dated when they were written.

    ``permission`` is the author's own. Without it the guild owner is deciding for other
    people, so a public name they chose still applies but search engines and shopping links
    stay off. Callers hold the guild mutation lock.
    """
    await session.flush()
    published = await session.execute(
        live(
            f"""{OLDER_POSTS}, added AS (
    INSERT INTO public_posts (id, forum_id, topic_id, topic_domain, starter, message_id,
        message_domain, author_id, author_domain, alias, indexable, shopping,
        policy_version, published_at)
    SELECT substr(md5(gen_random_uuid()::text), 1, 16), o.forum_id, o.topic_id,
        o.topic_domain, o.starter, o.id, o.origin_domain, o.author_id, o.author_domain,
        consent.alias, :indexable, :shopping, :policy, o.created_at
    FROM older o
    LEFT JOIN public_consents consent ON consent.forum_id = o.forum_id
        AND consent.user_id = o.author_id AND consent.user_domain = o.author_domain
    ON CONFLICT (message_id, message_domain) DO NOTHING
    RETURNING id, message_id, message_domain
), media AS (
    INSERT INTO public_media (id, post_id, attachment_id, attachment_domain)
    SELECT substr(md5(gen_random_uuid()::text), 1, 16), added.id, a.id, a.origin_domain
    FROM added
    JOIN attachments a ON a.message_id = added.message_id
        AND a.message_domain = added.message_domain AND a.deleted_at IS NULL
    ON CONFLICT DO NOTHING
), queued AS (
    INSERT INTO public_search_outbox (post_id) SELECT id FROM added
    ON CONFLICT (post_id) DO NOTHING
)
SELECT count(*) FROM added"""  # noqa: S608
        ),
        {
            **scope,
            "indexable": permission is not None and permission.indexable,
            "shopping": permission is not None and permission.shopping,
            "policy": OWNER_PUBLISHED if permission is None else POLICY_VERSION,
        },
    )
    return int(published.scalar_one())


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
