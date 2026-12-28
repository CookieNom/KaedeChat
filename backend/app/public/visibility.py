"""The one check that decides what signed-out visitors may see.

Pages, media, search, sitemaps, reports and posting all build on these queries, so a
change to permissions, encryption or ownership hides content everywhere at once.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import TextClause, text
from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.permissions import Permission

DISCOVER_MINIMUM_TOPICS = 3
# Shown when an author has no display name. Usernames are never public.
FALLBACK_NAME = "Community member"
READ = int(Permission.VIEW_CHANNEL | Permission.READ_MESSAGE_HISTORY)
ADMIN = int(Permission.ADMINISTRATOR)

# A forum inherits its category's overwrites while the two are synced.
CHANNEL_JOINS = """
LEFT JOIN channels cat ON c.permissions_synced AND cat.id = c.parent_id
    AND cat.origin_domain = c.parent_domain AND cat.type = 4
LEFT JOIN roles everyone ON everyone.id = c.guild_id
    AND everyone.origin_domain = c.guild_domain AND everyone.guild_id = c.guild_id
LEFT JOIN channel_overwrites eo ON eo.channel_id = COALESCE(cat.id, c.id)
    AND eo.channel_domain = COALESCE(cat.origin_domain, c.origin_domain)
    AND eo.target_type = 'role' AND eo.target_id = everyone.id
    AND eo.target_domain = everyone.origin_domain
"""
EVERYONE_CAN_READ = f"""(
    everyone.id IS NOT NULL
    AND (c.parent_id IS NULL OR NOT c.permissions_synced OR cat.id IS NOT NULL)
    AND (
        everyone.permissions & {ADMIN} <> 0
        OR (
            ((everyone.permissions & ~COALESCE(eo.deny, 0)) | COALESCE(eo.allow, 0))
                & {READ} = {READ}
            AND NOT EXISTS (
                SELECT FROM channel_overwrites ro
                WHERE ro.channel_id = COALESCE(cat.id, c.id)
                  AND ro.channel_domain = COALESCE(cat.origin_domain, c.origin_domain)
                  AND ro.target_type = 'role' AND ro.deny & {READ} <> 0
                  AND (ro.target_id, ro.target_domain)
                      IS DISTINCT FROM (everyone.id, everyone.origin_domain)
            )
        )
    )
)"""  # noqa: S608
# Why the server refuses to make a forum public, in the order shown to owners.
INELIGIBLE_REASON = f"""CASE
    WHEN c.type <> 15 OR c.unavailable THEN 'unavailable'
    WHEN c.e2ee_required OR c.encryption_mode <> 'plaintext'
        OR c.encryption_state <> 'plaintext' THEN 'encrypted'
    WHEN c.nsfw THEN 'age_restricted'
    WHEN NOT {EVERYONE_CAN_READ} THEN 'restricted'
END"""

LIVE_CTES = f"""
live_guilds AS NOT MATERIALIZED (
    SELECT pg.*, site.discover_enabled, site.shopping_enabled FROM public_guilds pg
    JOIN public_site site ON site.id = 1 AND site.enabled
    JOIN guilds g ON g.id = pg.guild_id AND g.origin_domain = pg.guild_domain
    WHERE pg.published AND pg.suspended_at IS NULL AND NOT g.unavailable
      AND pg.owner_id = g.owner_id AND pg.owner_domain = g.owner_domain
),
live_forums AS NOT MATERIALIZED (
    SELECT f.id, f.slug, f.channel_id, f.channel_domain, f.guild_id, f.guild_domain,
        f.enabled_at, c.name, c.topic AS description, c.available_tags, c.position,
        pg.slug AS guild_slug, pg.name AS guild_name, pg.category, pg.language, pg.tags,
        pg.listed AS guild_listed, pg.listed AND f.listed AS listed,
        pg.indexable AND f.indexable AS indexable, pg.allow_shopping AS shopping,
        pg.discover_enabled
    FROM public_forums f
    JOIN live_guilds pg ON pg.guild_id = f.guild_id AND pg.guild_domain = f.guild_domain
    JOIN channels c ON c.id = f.channel_id AND c.origin_domain = f.channel_domain
        AND c.guild_id = f.guild_id AND c.guild_domain = f.guild_domain
    {CHANNEL_JOINS}
    WHERE f.disabled_at IS NULL AND f.suspended_at IS NULL
      AND ({INELIGIBLE_REASON}) IS NULL
),
live_messages AS NOT MATERIALIZED (
    SELECT p.*, t.name AS title, t.applied_tag_ids, t.flags AS topic_flags,
        m.content, m.edited_at, m.sticker_items, m.referenced_message_id,
        m.referenced_message_domain,
        COALESCE(p.alias, NULLIF(btrim(u.display_name), ''), '{FALLBACK_NAME}') AS byline,
        lf.slug AS forum_slug, lf.name AS forum_name, lf.guild_slug, lf.guild_name,
        lf.guild_id, lf.guild_domain, lf.category, lf.language, lf.tags, lf.available_tags,
        lf.guild_listed, lf.listed, lf.discover_enabled,
        lf.indexable AND lf.listed AND p.indexable AS can_index,
        lf.shopping AND p.shopping AS can_shop
    FROM public_posts p
    JOIN live_forums lf ON lf.id = p.forum_id
    JOIN channels t ON t.id = p.topic_id AND t.origin_domain = p.topic_domain
        AND t.type = 11 AND NOT t.unavailable AND t.encryption_mode = 'plaintext'
        AND t.parent_id = lf.channel_id AND t.parent_domain = lf.channel_domain
    JOIN messages m ON m.id = p.message_id AND m.origin_domain = p.message_domain
        AND m.channel_id = t.id AND m.channel_domain = t.origin_domain
        AND m.deleted_at IS NULL AND m.safety_state IS NULL AND m.e2ee IS NULL
        AND m.forwarded_message_id IS NULL AND m.webhook_id IS NULL
    JOIN users u ON u.id = p.author_id AND u.origin_domain = p.author_domain
        AND u.deleted_at IS NULL AND u.disabled_at IS NULL
    WHERE p.withdrawn_at IS NULL AND p.suspended_at IS NULL
      AND NOT EXISTS (
          SELECT FROM public_author_suspensions s
          WHERE s.user_id = p.author_id AND s.user_domain = p.author_domain
      )
),
live_topics AS NOT MATERIALIZED (SELECT * FROM live_messages WHERE starter),
live_posts AS NOT MATERIALIZED (
    -- A reply is public only while its topic's first post is.
    SELECT r.* FROM live_messages r
    WHERE r.starter OR EXISTS (
        SELECT FROM live_messages s
        WHERE s.starter AND s.topic_id = r.topic_id AND s.topic_domain = r.topic_domain
    )
)
"""  # noqa: S608


def live(query: str) -> TextClause:
    """Prefix a query with the live_forums, live_topics and live_posts relations."""
    return text(f"WITH {LIVE_CTES} {query}")


async def rows(
    session: AsyncSession, query: str, parameters: Mapping[str, Any] | None = None
) -> list[RowMapping]:
    return list((await session.execute(live(query), dict(parameters or {}))).mappings())


async def row(
    session: AsyncSession, query: str, parameters: Mapping[str, Any] | None = None
) -> RowMapping | None:
    return (await session.execute(live(query), dict(parameters or {}))).mappings().first()


def guild_path(guild_slug: str) -> str:
    return f"/communities/{guild_slug}"


def forum_path(guild_slug: str, forum_slug: str) -> str:
    return f"/communities/{guild_slug}/{forum_slug}"


def topic_path(guild_slug: str, forum_slug: str, post_id: str) -> str:
    # Never put the title in the URL: an edit must not leave the old one behind.
    return f"/communities/{guild_slug}/{forum_slug}/{post_id}"


async def discover_available(session: AsyncSession) -> bool:
    return bool(
        await session.scalar(
            live(
                "SELECT EXISTS (SELECT FROM live_topics WHERE discover_enabled AND listed "
                "GROUP BY guild_id, guild_domain HAVING count(*) >= :minimum)"
            ),
            {"minimum": DISCOVER_MINIMUM_TOPICS},
        )
    )


EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
CURSOR = re.compile(r"(-?[0-9]{1,18}(?:\.[0-9]{1,18})?)_([0-9a-f]{16})")


def encode_cursor(value: datetime | float, identifier: str) -> str:
    if isinstance(value, datetime):
        return f"{(value - EPOCH) // timedelta(microseconds=1)}_{identifier}"
    return f"{value!r}_{identifier}"


def decode_cursor(cursor: str | None) -> tuple[str, str] | None:
    """Return the position as text, or None for a missing or malformed cursor."""
    match = CURSOR.fullmatch(cursor or "")
    return (match[1], match[2]) if match else None


def cursor_time(position: str) -> datetime:
    try:
        return EPOCH + timedelta(microseconds=int(position))
    except (OverflowError, ValueError):
        return EPOCH
