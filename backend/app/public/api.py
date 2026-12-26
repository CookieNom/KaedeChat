"""Signed-in controls for guild owners and authors."""

from __future__ import annotations

import re
import unicodedata
from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import Field, StrictBool, field_validator
from redis.asyncio import Redis
from sqlalchemy import select, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies import AuthenticatedUser, get_redis, get_session, require_user
from app.chat.channel_access import load_channel_access
from app.chat.permissions import require_permissions
from app.chat.schemas import RequestModel
from app.core.permissions import Permission
from app.core.settings import Settings, get_settings
from app.core.types import EntityRef
from app.db.models import Channel, Guild, GuildMember
from app.federation.terminal_rooms import lock_terminal_room
from app.public.models import (
    PublicConsent,
    PublicForum,
    PublicGuild,
    PublicPost,
    PublicSite,
)
from app.public.service import (
    POLICY_VERSION,
    PublicPermission,
    author_eligible,
    consent_covers,
    count_older_posts,
    disable_forums,
    live_forum,
    live_topic_id,
    older_scope,
    public_id,
    public_slug,
    publish_older_posts,
    refresh_search,
    usable_invite,
    withdraw_author,
)
from app.public.shopping import public_shopping_capability
from app.public.visibility import (
    CHANNEL_JOINS,
    DISCOVER_MINIMUM_TOPICS,
    FALLBACK_NAME,
    INELIGIBLE_REASON,
    cursor_time,
    decode_cursor,
    encode_cursor,
    forum_path,
    guild_path,
    rows,
    topic_path,
)

router = APIRouter(prefix="/api/v1", tags=["public-pages"])
Session = Annotated[AsyncSession, Depends(get_session)]
RedisClient = Annotated[Redis, Depends(get_redis)]
Config = Annotated[Settings, Depends(get_settings)]
Auth = Annotated[AuthenticatedUser, Depends(require_user)]

Category = Literal[
    "art",
    "books",
    "education",
    "entertainment",
    "food",
    "gaming",
    "hobbies",
    "local",
    "music",
    "science",
    "sports",
    "support",
    "technology",
    "other",
]
CATEGORIES: tuple[str, ...] = Category.__args__  # type: ignore[attr-defined]


def clean_line(value: str) -> str:
    """Drop control and direction-changing characters that can disguise a name."""
    kept = "".join(char for char in value if unicodedata.category(char) not in {"Cc", "Cf", "Cs"})
    return " ".join(kept.split())


class ProfilePut(RequestModel):
    version: int = Field(ge=0)
    published: StrictBool
    name: str = Field(min_length=1, max_length=100)
    description: str = Field(default="", max_length=500)
    rules: str = Field(default="", max_length=4000)
    category: Category = "other"
    language: str = Field(default="en", max_length=35, pattern=r"^[a-z]{2,3}(-[A-Za-z0-9]{2,8})*$")
    tags: list[Annotated[str, Field(min_length=1, max_length=30)]] = Field(
        default_factory=list, max_length=10
    )
    show_artwork: StrictBool = False
    listed: StrictBool = False
    indexable: StrictBool = False
    allow_shopping_links: StrictBool = False
    join_invite_code: str | None = Field(default=None, max_length=8, pattern=r"^[A-Za-z0-9]*$")

    @field_validator("name")
    @classmethod
    def visible_name(cls, value: str) -> str:
        if not (value := clean_line(value)):
            raise ValueError("must contain visible text")
        return value

    @field_validator("tags")
    @classmethod
    def distinct_tags(cls, value: list[str]) -> list[str]:
        tags = [clean_line(item).lower().lstrip("#") for item in value]
        return list(dict.fromkeys(item for item in tags if item))


class ForumPut(RequestModel):
    version: int = Field(ge=0)
    public: StrictBool
    listed: StrictBool = True
    indexable: StrictBool = False
    # Also publish what members wrote before the forum was public.
    include_older: StrictBool = False


class ConfirmationPut(RequestModel):
    forum_id: str = Field(max_length=16)
    indexable: StrictBool
    shopping: StrictBool
    alias: str | None = Field(default=None, max_length=50)

    @field_validator("alias")
    @classmethod
    def visible_alias(cls, value: str | None) -> str | None:
        return clean_line(value) or None if value is not None else None


def error(status: int, code: str) -> HTTPException:
    return HTTPException(status, detail={"code": code})


async def owned_guild(
    session: AsyncSession,
    settings: Settings,
    ref: EntityRef,
    auth: AuthenticatedUser,
    *,
    lock: bool,
) -> Guild:
    guild_id, domain = ref.resolve(settings.domain)
    if (
        await session.get(GuildMember, (guild_id, domain, auth.user.id, auth.user.origin_domain))
        is None
    ):
        raise error(404, "GUILD_NOT_FOUND")
    if lock:
        # Same order as every other guild change, so posting cannot race a switch.
        await lock_terminal_room(session, "guild", guild_id, domain)
    guild = await session.get(
        Guild, (guild_id, domain), with_for_update=lock or None, populate_existing=True
    )
    if guild is None or guild.unavailable:
        raise error(404, "GUILD_NOT_FOUND")
    if (guild.owner_id, guild.owner_domain) != (auth.user.id, auth.user.origin_domain):
        raise error(403, "PUBLIC_PAGES_OWNER_REQUIRED")
    return guild


async def active_forums(session: AsyncSession, guild: Guild) -> list[PublicForum]:
    return list(
        await session.scalars(
            select(PublicForum).where(
                PublicForum.guild_id == guild.id,
                PublicForum.guild_domain == guild.origin_domain,
                PublicForum.disabled_at.is_(None),
            )
        )
    )


async def pages_payload(session: AsyncSession, settings: Settings, guild: Guild) -> dict[str, Any]:
    site = await session.get(PublicSite, 1)
    profile = await session.get(PublicGuild, (guild.id, guild.origin_domain))
    local = guild.origin_domain == settings.domain
    enabled = local and site is not None and site.enabled
    parameters = {"id": guild.id, "domain": guild.origin_domain}
    channels = (
        await session.execute(
            text(
                f"SELECT c.id, c.origin_domain, c.name, {INELIGIBLE_REASON} AS reason "  # noqa: S608
                f"FROM channels c {CHANNEL_JOINS} WHERE c.guild_id = :id "
                "AND c.guild_domain = :domain AND c.type = 15 AND NOT c.unavailable "
                "ORDER BY c.position, c.id"
            ),
            parameters,
        )
    ).mappings()
    latest: dict[tuple[int, str], PublicForum] = {}
    for period in await session.scalars(
        select(PublicForum)
        .where(PublicForum.guild_id == guild.id, PublicForum.guild_domain == guild.origin_domain)
        .order_by(PublicForum.enabled_at)
    ):
        latest[(period.channel_id, period.channel_domain)] = period
    live = await rows(
        session,
        "SELECT f.id, (SELECT count(*) FROM live_topics t WHERE t.forum_id = f.id) AS topics, "
        "f.listed FROM live_forums f WHERE f.guild_id = :id AND f.guild_domain = :domain",
        parameters,
    )
    live_ids = {item["id"] for item in live}
    older = (
        await count_older_posts(session, older_scope((guild.id, guild.origin_domain)))
        if live_ids
        else {}
    )
    shopping = (
        local and (await public_shopping_capability(session, settings.domain, settings.domain))[0]
    )
    mismatch = profile is not None and (profile.owner_id, profile.owner_domain) != (
        guild.owner_id,
        guild.owner_domain,
    )
    forums = []
    for channel in channels:
        forum = latest.get((channel["id"], channel["origin_domain"]))
        public = forum is not None and forum.disabled_at is None
        suspended = forum is not None and forum.suspended_at is not None
        reason = channel["reason"] if local else "unavailable"
        forums.append(
            {
                "channel_ref": f"{channel['id']}@{channel['origin_domain']}",
                "name": channel["name"],
                "eligible": reason is None,
                "ineligible_reason": reason,
                "public": public,
                "listed": forum.listed if forum and public else True,
                "indexable": forum.indexable if forum and public else False,
                "version": forum.version if forum and public else 0,
                "url": (
                    settings.app_url.rstrip("/") + forum_path(profile.slug, forum.slug)
                    if profile and forum and forum.id in live_ids
                    else None
                ),
                "suspended": suspended,
                "suspend_reason": forum.suspend_reason if forum and suspended else None,
                "enabled_at": forum.enabled_at.isoformat() if forum and public else None,
                "older_posts": older.get(forum.id, 0) if forum else 0,
            }
        )
    shown = (
        profile is not None
        and enabled
        and profile.published
        and profile.suspended_at is None
        and not mismatch
    )
    return {
        "available": enabled,
        "unavailable_reason": None if enabled else "disabled" if local else "unavailable",
        "published": profile is not None and profile.published,
        "needs_owner_confirmation": mismatch,
        "version": profile.version if profile else 0,
        "name": profile.name if profile else guild.name,
        "description": profile.description if profile else guild.description or "",
        "rules": profile.rules if profile else "",
        "category": profile.category if profile else "other",
        "language": profile.language if profile else guild.preferred_locale.split("-")[0].lower(),
        "tags": profile.tags if profile else [],
        "show_artwork": bool(profile and profile.show_artwork),
        "listed": bool(profile and profile.listed),
        "indexable": bool(profile and profile.indexable),
        "allow_shopping_links": bool(profile and profile.allow_shopping),
        "shopping_available": bool(shopping),
        "join_invite_code": profile.join_invite_code if profile else None,
        "public_url": (
            settings.app_url.rstrip("/") + guild_path(profile.slug) if profile and shown else None
        ),
        "suspended": profile is not None and profile.suspended_at is not None,
        "suspend_reason": profile.suspend_reason if profile else None,
        "live_topics": sum(item["topics"] for item in live if item["listed"]),
        "discover_minimum": DISCOVER_MINIMUM_TOPICS,
        "categories": list(CATEGORIES),
        "forums": forums,
    }


@router.get("/guilds/{guild_ref}/public-pages")
async def read_public_pages(
    guild_ref: EntityRef, auth: Auth, session: Session, settings: Config
) -> dict[str, Any]:
    guild = await owned_guild(session, settings, guild_ref, auth, lock=False)
    return await pages_payload(session, settings, guild)


@router.put("/guilds/{guild_ref}/public-pages")
async def save_public_pages(
    guild_ref: EntityRef, payload: ProfilePut, auth: Auth, session: Session, settings: Config
) -> dict[str, Any]:
    guild = await owned_guild(session, settings, guild_ref, auth, lock=True)
    profile = await session.get(PublicGuild, (guild.id, guild.origin_domain))
    if (profile.version if profile else 0) != payload.version:
        raise error(409, "PUBLIC_PAGES_STALE")
    site = await session.get(PublicSite, 1)
    available = guild.origin_domain == settings.domain and site is not None and site.enabled
    if payload.published and not available:
        raise error(409, "PUBLIC_PAGES_UNAVAILABLE")
    invite = payload.join_invite_code or None
    if (
        invite is not None
        and (profile is None or invite != profile.join_invite_code)
        and not await usable_invite(session, guild.id, guild.origin_domain, invite)
    ):
        raise error(409, "PUBLIC_INVITE_INVALID")
    if profile is None:
        profile = PublicGuild(
            guild_id=guild.id,
            guild_domain=guild.origin_domain,
            slug=public_slug(payload.name, "community"),
            version=0,
        )
        session.add(profile)
    for name in (
        "published",
        "name",
        "description",
        "rules",
        "category",
        "language",
        "tags",
        "show_artwork",
        "listed",
        "indexable",
    ):
        setattr(profile, name, getattr(payload, name))
    profile.allow_shopping = payload.allow_shopping_links
    profile.join_invite_code = invite
    profile.owner_id, profile.owner_domain = guild.owner_id, guild.owner_domain
    profile.version = payload.version + 1
    await session.flush()
    forums = await active_forums(session, guild)
    if payload.published:
        await refresh_search(session, [forum.id for forum in forums])
    else:
        await disable_forums(session, forums)
    await session.commit()
    return await pages_payload(session, settings, guild)


@router.put("/guilds/{guild_ref}/public-pages/forums/{channel_ref}")
async def save_public_forum(
    guild_ref: EntityRef,
    channel_ref: EntityRef,
    payload: ForumPut,
    auth: Auth,
    session: Session,
    settings: Config,
) -> dict[str, Any]:
    guild = await owned_guild(session, settings, guild_ref, auth, lock=True)
    channel_id, channel_domain = channel_ref.resolve(settings.domain)
    channel = await session.get(Channel, (channel_id, channel_domain), populate_existing=True)
    if (
        channel is None
        or channel.type != 15
        or (channel.guild_id, channel.guild_domain) != (guild.id, guild.origin_domain)
    ):
        raise error(404, "CHANNEL_NOT_FOUND")
    periods = list(
        await session.scalars(
            select(PublicForum)
            .where(
                PublicForum.channel_id == channel.id,
                PublicForum.channel_domain == channel.origin_domain,
            )
            .order_by(PublicForum.enabled_at.desc())
        )
    )
    current = next((item for item in periods if item.disabled_at is None), None)
    if (current.version if current else 0) != payload.version:
        raise error(409, "PUBLIC_PAGES_STALE")
    if not payload.public:
        await disable_forums(session, [current] if current else [])
    elif current is not None:
        current.listed, current.indexable = payload.listed, payload.indexable
        current.version += 1
        await session.flush()
        await refresh_search(session, [current.id])
    else:
        if any(item.suspended_at is not None for item in periods):
            # Turning a forum off and on must not undo a staff decision.
            raise error(409, "PUBLIC_PAGES_SUSPENDED")
        await require_publishable(session, settings, guild, channel)
        current = PublicForum(
            id=public_id(),
            channel_id=channel.id,
            channel_domain=channel.origin_domain,
            guild_id=guild.id,
            guild_domain=guild.origin_domain,
            slug=public_slug(channel.name or "", "forum"),
            listed=payload.listed,
            indexable=payload.indexable,
        )
        session.add(current)
    if payload.public and payload.include_older and current is not None:
        await session.flush()
        if await live_forum(session, channel.id, channel.origin_domain) is None:
            raise error(409, "PUBLIC_FORUM_UNAVAILABLE")
        await publish_older_posts(
            session,
            older_scope((guild.id, guild.origin_domain), forum_id=current.id),
            None,
        )
    await session.commit()
    return await pages_payload(session, settings, guild)


async def require_publishable(
    session: AsyncSession, settings: Settings, guild: Guild, channel: Channel
) -> None:
    site = await session.get(PublicSite, 1)
    if guild.origin_domain != settings.domain or site is None or not site.enabled:
        raise error(409, "PUBLIC_PAGES_UNAVAILABLE")
    profile = await session.get(PublicGuild, (guild.id, guild.origin_domain))
    if (
        profile is None
        or not profile.published
        or (profile.owner_id, profile.owner_domain) != (guild.owner_id, guild.owner_domain)
    ):
        raise error(409, "PUBLIC_PAGES_NOT_PUBLISHED")
    if profile.suspended_at is not None:
        raise error(409, "PUBLIC_PAGES_SUSPENDED")
    reason = await session.scalar(
        text(
            f"SELECT {INELIGIBLE_REASON} FROM channels c {CHANNEL_JOINS} "  # noqa: S608
            "WHERE c.id = :id AND c.origin_domain = :domain"
        ),
        {"id": channel.id, "domain": channel.origin_domain},
    )
    if reason is not None:
        raise error(409, "PUBLIC_FORUM_NOT_ELIGIBLE")


async def visible_channel(
    session: AsyncSession, redis: Redis, settings: Settings, auth: AuthenticatedUser, ref: EntityRef
) -> Channel:
    access = await load_channel_access(session, settings, auth.user, ref)
    if access.guild is not None:
        await require_permissions(
            session, redis, access.guild, auth.user, Permission.VIEW_CHANNEL, channel=access.channel
        )
    return access.channel


def own_older_scope(channel: Channel, auth: AuthenticatedUser, forum_id: str) -> dict[str, object]:
    assert channel.guild_id is not None and channel.guild_domain is not None  # noqa: S101
    return older_scope(
        (channel.guild_id, channel.guild_domain),
        forum_id=forum_id,
        topic=channel,
        author=auth.user,
    )


async def status_payload(
    session: AsyncSession, settings: Settings, auth: AuthenticatedUser, channel: Channel
) -> dict[str, Any]:
    topic = channel.type == 11
    forum = None
    if topic and channel.parent_id is not None and channel.parent_domain is not None:
        forum = await live_forum(session, channel.parent_id, channel.parent_domain)
    elif channel.type == 15:
        forum = await live_forum(session, channel.id, channel.origin_domain)
    consent = (
        await session.get(PublicConsent, (forum.id, auth.user.id, auth.user.origin_domain))
        if forum
        else None
    )
    post_id = (
        await live_topic_id(session, channel.id, channel.origin_domain) if forum and topic else None
    )
    eligible = await author_eligible(session, auth.user)
    older = (
        await count_older_posts(session, own_older_scope(channel, auth, forum.id))
        if forum and topic and eligible
        else {}
    )
    path = None
    if forum and topic:
        path = topic_path(forum.guild_slug, forum.slug, post_id) if post_id else None
    elif forum:
        path = forum_path(forum.guild_slug, forum.slug)
    return {
        "forum_public": forum is not None,
        "topic_public": post_id is not None if forum and topic else None,
        "author_eligible": eligible,
        "older_posts": sum(older.values()),
        "confirmed": forum is not None and consent_covers(consent, forum),
        "forum_id": forum.id if forum else None,
        "indexable": bool(forum and forum.indexable),
        "shopping": bool(forum and forum.shopping),
        "alias": consent.alias if consent else None,
        "display_name": (auth.user.display_name or "").strip() or FALLBACK_NAME,
        "url": settings.app_url.rstrip("/") + path if path else None,
    }


@router.get("/channels/{channel_ref}/public-status")
async def public_status(
    channel_ref: EntityRef, auth: Auth, session: Session, redis: RedisClient, settings: Config
) -> dict[str, Any]:
    channel = await visible_channel(session, redis, settings, auth, channel_ref)
    return await status_payload(session, settings, auth, channel)


@router.put("/channels/{channel_ref}/public-confirmation")
async def confirm_public_forum(
    channel_ref: EntityRef,
    payload: ConfirmationPut,
    auth: Auth,
    session: Session,
    redis: RedisClient,
    settings: Config,
) -> dict[str, Any]:
    channel = await visible_channel(session, redis, settings, auth, channel_ref)
    current = await status_payload(session, settings, auth, channel)
    if not current["forum_public"] or not current["author_eligible"]:
        raise error(409, "PUBLIC_FORUM_UNAVAILABLE")
    if (payload.forum_id, payload.indexable, payload.shopping) != (
        current["forum_id"],
        current["indexable"],
        current["shopping"],
    ):
        raise error(409, "PUBLIC_FORUM_CHANGED")
    values = {
        "alias": payload.alias,
        "indexable": payload.indexable,
        "shopping": payload.shopping,
        "policy_version": POLICY_VERSION,
        "confirmed_at": datetime.now(UTC),
    }
    await session.execute(
        insert(PublicConsent)
        .values(
            forum_id=payload.forum_id,
            user_id=auth.user.id,
            user_domain=auth.user.origin_domain,
            **values,
        )
        .on_conflict_do_update(index_elements=["forum_id", "user_id", "user_domain"], set_=values)
    )
    await session.commit()
    return await status_payload(session, settings, auth, channel)


@router.post("/channels/{channel_ref}/public-posts")
async def publish_own_older_posts(
    channel_ref: EntityRef, auth: Auth, session: Session, redis: RedisClient, settings: Config
) -> dict[str, Any]:
    """Make public what this author wrote in a topic before it was public."""
    channel = await visible_channel(session, redis, settings, auth, channel_ref)
    if (
        channel.type != 11
        or channel.parent_id is None
        or channel.parent_domain is None
        or channel.guild_id is None
        or channel.guild_domain is None
    ):
        raise error(409, "PUBLIC_FORUM_UNAVAILABLE")
    await lock_terminal_room(session, "guild", channel.guild_id, channel.guild_domain)
    forum = await live_forum(session, channel.parent_id, channel.parent_domain)
    if forum is None or not await author_eligible(session, auth.user):
        raise error(409, "PUBLIC_FORUM_UNAVAILABLE")
    consent = await session.get(
        PublicConsent,
        (forum.id, auth.user.id, auth.user.origin_domain),
        populate_existing=True,
    )
    if consent is None or not consent_covers(consent, forum):
        raise error(409, "PUBLIC_FORUM_CONFIRMATION_REQUIRED")
    await publish_older_posts(
        session,
        own_older_scope(channel, auth, forum.id),
        PublicPermission(forum.id, consent.alias, forum.indexable, forum.shopping),
    )
    await session.commit()
    return await status_payload(session, settings, auth, channel)


@router.get("/users/@me/public-posts")
async def my_public_posts(
    auth: Auth,
    session: Session,
    settings: Config,
    cursor: Annotated[str | None, Query(max_length=64)] = None,
    limit: Annotated[int, Query(ge=1, le=50)] = 25,
) -> dict[str, Any]:
    after = decode_cursor(cursor)
    found = list(
        (
            await session.execute(
                text(
                    "SELECT p.id, p.starter, p.published_at, t.name AS title, m.content, "
                    "c.name AS forum_name, pg.name AS guild_name, pg.slug AS guild_slug, "
                    "f.slug AS forum_slug, starter.id AS topic_post "
                    "FROM public_posts p JOIN public_forums f ON f.id = p.forum_id "
                    "JOIN public_guilds pg ON pg.guild_id = f.guild_id "
                    "AND pg.guild_domain = f.guild_domain "
                    "LEFT JOIN channels c ON c.id = f.channel_id "
                    "AND c.origin_domain = f.channel_domain "
                    "LEFT JOIN channels t ON t.id = p.topic_id "
                    "AND t.origin_domain = p.topic_domain "
                    "LEFT JOIN messages m ON m.id = p.message_id "
                    "AND m.origin_domain = p.message_domain "
                    "LEFT JOIN public_posts starter ON starter.topic_id = p.topic_id "
                    "AND starter.topic_domain = p.topic_domain AND starter.starter "
                    "WHERE p.author_id = :user AND p.author_domain = :domain "
                    "AND p.withdrawn_at IS NULL AND f.disabled_at IS NULL "
                    "AND (NOT :paged OR (p.published_at, p.id) < (:time, :id)) "
                    "ORDER BY p.published_at DESC, p.id DESC LIMIT :limit"
                ),
                {
                    "user": auth.user.id,
                    "domain": auth.user.origin_domain,
                    "paged": after is not None,
                    "time": cursor_time(after[0]) if after else datetime.now(UTC),
                    "id": after[1] if after else "",
                    "limit": limit + 1,
                },
            )
        ).mappings()
    )
    page = found[:limit]
    live = {
        item["id"]
        for item in await rows(
            session,
            "SELECT id FROM live_posts WHERE id = ANY(:ids)",
            {"ids": [item["id"] for item in page]},
        )
    }
    base = settings.app_url.rstrip("/")
    return {
        "items": [
            {
                "id": item["id"],
                "kind": "topic" if item["starter"] else "reply",
                "title": item["title"] or "",
                "excerpt": re.sub(r"\s+", " ", item["content"] or "").strip()[:200],
                "forum_name": item["forum_name"] or "",
                "guild_name": item["guild_name"],
                "url": (
                    base
                    + topic_path(item["guild_slug"], item["forum_slug"], item["topic_post"])
                    + ("" if item["starter"] else f"#{item['id']}")
                    if item["id"] in live
                    else None
                ),
                "published_at": item["published_at"].isoformat(),
                "state": "live" if item["id"] in live else "hidden",
            }
            for item in page
        ],
        "next_cursor": (
            encode_cursor(page[-1]["published_at"], page[-1]["id"]) if len(found) > limit else None
        ),
    }


@router.delete("/users/@me/public-posts", status_code=204)
async def withdraw_all_posts(auth: Auth, session: Session) -> Response:
    await withdraw_author(session, auth.user)
    await session.commit()
    return Response(status_code=204)


@router.delete("/users/@me/public-posts/{post_id}", status_code=204)
async def withdraw_post(post_id: str, auth: Auth, session: Session) -> Response:
    post = await session.scalar(
        select(PublicPost.id).where(
            PublicPost.id == post_id,
            PublicPost.author_id == auth.user.id,
            PublicPost.author_domain == auth.user.origin_domain,
        )
    )
    if post is None:
        raise error(404, "PUBLIC_POST_NOT_FOUND")
    await session.execute(
        update(PublicPost)
        .where(PublicPost.id == post, PublicPost.withdrawn_at.is_(None))
        .values(withdrawn_at=datetime.now(UTC))
    )
    await session.commit()
    return Response(status_code=204)
