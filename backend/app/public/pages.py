"""Discover, community, forum and topic pages."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any
from urllib.parse import urlencode
from xml.sax.saxutils import escape as xml_escape

from fastapi import APIRouter, Request
from fastapi.responses import PlainTextResponse, RedirectResponse, Response
from markupsafe import Markup
from sqlalchemy import text
from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio import AsyncSession

from app.public import text as words
from app.public.http import (
    CSRF_COOKIE,
    CSS,
    CSS_PATH,
    FONT,
    FONT_PATH,
    SECURITY_HEADERS,
    SHOPPING_COOKIE,
    Page,
    PublicError,
    database,
    document,
    form_nonce,
    open_site,
    read_form,
    set_cookie,
)
from app.public.markup import blocks, plain_link, summary
from app.public.media import artwork_path, media_items
from app.public.models import PublicSite
from app.public.search import MAX_PAGES, PAGE_SIZE, matching_posts
from app.public.service import usable_invite
from app.public.shopping import is_amazon, public_rules, shopping_destination
from app.public.visibility import (
    DISCOVER_MINIMUM_TOPICS,
    FALLBACK_NAME,
    cursor_time,
    decode_cursor,
    discover_available,
    encode_cursor,
    forum_path,
    guild_path,
    row,
    rows,
    topic_path,
)
from app.search.meili import SearchUnavailable
from app.vendor import LinkRule

Row = RowMapping | Mapping[str, Any]
router = APIRouter(include_in_schema=False)
REPLIES = 50
PINNED = 1 << 1
SITEMAP_LIMIT = 50_000


class Links:
    """Outbound links for one page, with paid ones marked and counted."""

    def __init__(self, page: Page, rules: Sequence[LinkRule]) -> None:
        self.page, self.rules = page, rules
        self.paid = self.amazon = False

    @classmethod
    async def load(cls, page: Page, session: AsyncSession, site: PublicSite) -> Links:
        if not site.shopping_enabled or page.shopping_mode == "disabled":
            return cls(page, [])
        return cls(page, await public_rules(session, page.settings.domain, page.settings.domain))

    def link(self, url: str, label: Markup) -> Markup:
        mode: Any = self.page.shopping_mode
        destination = shopping_destination(url, self.rules, mode)
        if destination == url:
            return plain_link(url, label)
        self.paid = True
        paid = Markup(' <span class="paid">({})</span>').format(self.page.t("paid"))
        if is_amazon(destination):
            # Amazon must see which site sent the visitor. "origin" shares only the
            # address of the site, never the page.
            self.amazon = True
            return (
                Markup(
                    '<a href="{}" rel="sponsored ugc nofollow noopener" '
                    'referrerpolicy="origin">{}</a>'
                ).format(destination, label)
                + paid
            )
        return (
            Markup(
                '<a href="{}" rel="sponsored ugc nofollow noopener noreferrer" '
                'referrerpolicy="no-referrer">{}</a>'
            ).format(destination, label)
            + paid
        )

    def render(self, source: str | None, allowed: bool) -> Markup:
        return blocks(source or "", self.link if allowed and self.rules else plain_link)

    def disclosure(self) -> Markup:
        if not self.paid:
            return Markup("")
        parts = [self.page.t("disclosure", host=self.page.host)]
        if self.amazon:
            parts.append(self.page.t("amazon"))
        return Markup('<p class="notice">{} <a href="/discover/preferences">{}</a></p>').format(
            " ".join(parts), self.page.t("shopping")
        )


def all_indexable(items: Sequence[Row]) -> bool:
    """A page listing several authors' topics may be indexed only if they all agreed."""
    return all(item["can_index"] for item in items)


def date(page: Page, value: Any) -> Markup:
    return Markup('<time datetime="{}">{}</time>').format(
        value.isoformat(), words.show_date(value, page.language)
    )


def crumbs(items: Sequence[tuple[str, str]]) -> Markup:
    return Markup('<nav class="crumbs" aria-label="Breadcrumb">{}</nav>').format(
        Markup(' <span aria-hidden="true">/</span> ').join(
            Markup('<a href="{}">{}</a>').format(href, label) for href, label in items
        )
    )


def tabs(label: str, items: Sequence[tuple[str, str, bool]]) -> Markup:
    return Markup('<nav class="tabs" aria-label="{}">{}</nav>').format(
        label,
        Markup("").join(
            Markup('<a href="{}"{}>{}</a>').format(
                href, Markup(' aria-current="page"') if current else "", name
            )
            for href, name, current in items
        ),
    )


def address(path: str, **query: Any) -> str:
    kept = {name: value for name, value in query.items() if value}
    return f"{path}?{urlencode(kept)}" if kept else path


def tag_names(item: Row) -> list[tuple[str, str]]:
    names = {str(tag.get("id")): str(tag.get("name", "")) for tag in item["available_tags"] or []}
    return [(tag, names[tag]) for tag in item["applied_tag_ids"] or [] if names.get(tag)]


def initial(name: str, kind: str = "icon") -> Markup:
    """A letter standing in for a picture."""
    letter = next((char for char in name if char.isalnum()), "#").upper()
    return Markup('<span class="{} letter" aria-hidden="true">{}</span>').format(kind, letter)


def icon_image(path: str | None, name: str) -> Markup:
    if path is None:
        return initial(name)
    return Markup('<img class="icon" src="{}" alt="" width="96" height="96">').format(path)


def topic_list(page: Page, items: Sequence[Row], *, guild: bool, forum: bool) -> Markup:
    """Rows for several topics, naming only the places the page doesn't already show."""
    if not items:
        return Markup("")
    return Markup('<div class="rows">{}</div>').format(
        Markup("").join(topic_row(page, item, guild=guild, forum=forum) for item in items)
    )


def topic_row(page: Page, item: Row, *, guild: bool, forum: bool) -> Markup:
    path = topic_path(item["guild_slug"], item["forum_slug"], item["id"])
    facts = [
        Markup("<span>{}</span>").format(value)
        for value, shown in (
            (item["byline"], item["byline"] != FALLBACK_NAME),
            (date(page, item["published_at"]), True),
            (item["guild_name"], guild),
            (item["forum_name"], forum),
        )
        if shown
    ]
    return Markup(
        '<article class="row link"><h3><a href="{}">{}</a></h3><p>{}</p>'
        '<div class="meta">{}{}</div></article>'
    ).format(
        path,
        item["title"],
        summary(item["content"]),
        Markup("").join(facts),
        Markup("").join(
            Markup('<span class="tag">{}</span>').format(name) for _, name in tag_names(item)
        ),
    )


async def listed_topics(
    session: AsyncSession,
    where: str,
    parameters: Mapping[str, Any],
    *,
    sort: str,
    cursor: str | None,
    limit: int = PAGE_SIZE,
) -> tuple[list[RowMapping], str | None]:
    after = decode_cursor(cursor)
    column = "score" if sort == "popular" else "published_at"
    values: dict[str, Any] = {**parameters, "limit": limit + 1}
    if after:
        where += f" AND (t.{column}, t.id) < (:position, :after)"
        values["position"] = float(after[0]) if sort == "popular" else cursor_time(after[0])
        values["after"] = after[1]
    found = await rows(
        session,
        f"SELECT t.* FROM live_topics t WHERE {where} "  # noqa: S608 - fixed fragments only
        f"ORDER BY t.{column} DESC, t.id DESC LIMIT :limit",
        values,
    )
    page = found[:limit]
    more = encode_cursor(page[-1][column], page[-1]["id"]) if len(found) > limit else None
    return page, more


def pager(page: Page, following: str | None, first: str | None) -> Markup:
    links = []
    if first:
        links.append(
            Markup('<a class="button quiet" href="{}">{}</a>').format(first, page.t("newer"))
        )
    if following:
        links.append(
            Markup('<a class="button" rel="next" href="{}">{}</a>').format(
                following, page.t("next")
            )
        )
    return (
        Markup('<nav class="actions">{}</nav>').format(Markup("").join(links))
        if links
        else (Markup(""))
    )


# Only communities with enough to read appear in Discover, together with their topics.
IN_DISCOVER = (
    "t.discover_enabled AND t.listed AND (SELECT count(*) FROM live_topics n "
    "WHERE n.listed AND n.guild_id = t.guild_id AND n.guild_domain = t.guild_domain) >= :minimum"
)


@router.get(CSS_PATH)
async def stylesheet() -> Response:
    return Response(
        CSS,
        media_type="text/css",
        headers={**SECURITY_HEADERS, "Cache-Control": "public, max-age=31536000, immutable"},
    )


@router.get(FONT_PATH)
async def font() -> Response:
    return Response(
        FONT,
        media_type="font/woff2",
        headers={**SECURITY_HEADERS, "Cache-Control": "public, max-age=31536000, immutable"},
    )


@router.get("/communities")
@router.get("/communities/")
@router.get("/discover/")
async def discover_redirect() -> Response:
    return RedirectResponse("/discover", 308, headers={"Cache-Control": "no-store"})


@router.get("/discover")
async def discover(request: Request) -> Response:
    page = Page(request)
    query = request.query_params
    kind = "topics" if query.get("kind") == "topics" else "communities"
    sort = "new" if query.get("sort") == "new" else "popular"
    search = " ".join(query.get("q", "").split())[:100]
    filters = {
        "category": query.get("category", "")[:32],
        "language": query.get("language", "")[:35],
        "tags": query.get("tag", "").strip().lower().lstrip("#")[:30],
    }
    number = query.get("page", "0")
    offset_page = min(int(number), MAX_PAGES - 1) if re.fullmatch("[0-9]{1,3}", number) else 0
    active = bool(search or any(filters.values()))
    shared = {
        "q": search,
        "category": filters["category"],
        "language": filters["language"],
        "tag": filters["tags"],
    }
    where, values = IN_DISCOVER, {"minimum": DISCOVER_MINIMUM_TOPICS}
    for name in ("category", "language"):
        if filters[name]:
            where += f" AND t.{name} = :{name}"
            values[name] = filters[name]  # type: ignore[assignment]
    if filters["tags"]:
        where += " AND t.tags ? :tag"
        values["tag"] = filters["tags"]  # type: ignore[assignment]
    following = None
    async with database(request) as session:
        site = await open_site(session)
        if not site.discover_enabled:
            raise PublicError(404)
        links = await Links.load(page, session, site)
        if kind == "communities":
            cards, more, indexable = await community_cards(
                session, page, where, values, search, sort, offset_page
            )
            if more:
                following = address("/discover", sort=sort, page=offset_page + 1, **shared)
        else:
            topics, position = await find_topics(
                session,
                page,
                where,
                values,
                search,
                filters,
                sort,
                query.get("cursor"),
                offset_page,
            )
            cards = [topic_row(page, item, guild=True, forum=True) for item in topics]
            indexable = all_indexable(topics)
            if position:
                step = {"page" if search else "cursor": position}
                following = address("/discover", kind=kind, sort=sort, **shared, **step)
        languages = [
            item["language"]
            for item in await rows(
                session,
                f"SELECT DISTINCT t.language FROM live_topics t WHERE {IN_DISCOVER} "  # noqa: S608
                "ORDER BY t.language LIMIT 50",
                {"minimum": DISCOVER_MINIMUM_TOPICS},
            )
        ]

    def option(value: str, label: str, chosen: str) -> Markup:
        return Markup('<option value="{}"{}>{}</option>').format(
            value, Markup(" selected") if value == chosen else "", label
        )

    def choice(name: str, label: str, options: Markup) -> Markup:
        return Markup(
            '<div><label for="{0}">{1}</label><select id="{0}" name="{0}">{2}</select></div>'
        ).format(name, label, options)

    form = Markup(
        '<form action="/discover" method="get" role="search" class="card filters">'
        '<div class="full"><label for="q">{label}</label>'
        '<input type="search" id="q" name="q" value="{q}" maxlength="100"></div>'
        '{kind}{category}{language}<div><label for="tag">{tag}</label>'
        '<input type="text" id="tag" name="tag" value="{tag_value}" maxlength="30"></div>'
        '{sort}<button class="button">{search}</button></form>'
    ).format(
        label=page.t("search_label"),
        q=search,
        kind=choice(
            "kind",
            page.t("show"),
            option("communities", page.t("communities"), kind)
            + option("topics", page.t("topics"), kind),
        ),
        category=choice(
            "category",
            page.t("category"),
            option("", page.t("any"), filters["category"])
            + Markup("").join(
                option(name, words.category_name(name, page.language), filters["category"])
                for name in words.CATEGORY_JA
            ),
        ),
        language=choice(
            "language",
            page.t("language"),
            option("", page.t("any"), filters["language"])
            + Markup("").join(
                option(code, words.LANGUAGES.get(code, code), filters["language"])
                for code in languages
            ),
        ),
        tag=page.t("tag"),
        tag_value=filters["tags"],
        sort=choice(
            "sort",
            page.t("sort"),
            option("popular", page.t("popular"), sort) + option("new", page.t("new"), sort),
        ),
        search=page.t("search"),
    )
    results = (
        Markup('<div class="{}">{}</div>').format(
            "grid" if kind == "communities" else "rows", Markup("").join(cards)
        )
        if cards
        else Markup('<p class="card">{}</p>').format(page.t(f"none_{kind}"))
    )
    clear = Markup('<p><a href="/discover">{}</a></p>').format(page.t("clear")) if active else ""
    paged = bool(offset_page or query.get("cursor"))
    body = Markup("<h1>{}</h1><p>{}</p>{}{}{}<h2>{}</h2>{}{}").format(
        page.t("discover"),
        page.t("discover_intro"),
        links.disclosure(),
        form,
        clear,
        page.t(kind),
        results,
        pager(
            page,
            following,
            address("/discover", kind=kind, sort=sort, **shared) if paged else None,
        ),
    )
    plain = not request.url.query
    return document(
        page,
        page.t("discover"),
        body,
        path="/discover",
        description=page.t("discover_intro"),
        index=plain and bool(cards) and indexable,
        wide=True,
    )


async def community_cards(
    session: AsyncSession,
    page: Page,
    where: str,
    values: Mapping[str, Any],
    search: str,
    sort: str,
    number: int,
) -> tuple[list[Markup], bool, bool]:
    order = "max(t.score)" if sort == "popular" else "max(first.enabled_at)"
    matched = ""
    parameters = {**values, "limit": PAGE_SIZE + 1, "offset": number * PAGE_SIZE}
    if search:
        matched = (
            " WHERE (pg.name ILIKE :pattern OR pg.description ILIKE :pattern "
            "OR pg.tags::text ILIKE :pattern)"
        )
        parameters["pattern"] = "%" + re.sub(r"([\\%_])", r"\\\1", search) + "%"
    found = await rows(
        session,
        "SELECT pg.* FROM live_guilds pg JOIN ("  # noqa: S608 - fixed fragments only
        f"SELECT t.guild_id, t.guild_domain, {order} AS rank FROM live_topics t "
        "JOIN public_forums first ON first.id = t.forum_id "
        f"WHERE {where} GROUP BY t.guild_id, t.guild_domain) ranked "
        "ON ranked.guild_id = pg.guild_id AND ranked.guild_domain = pg.guild_domain"
        f"{matched} ORDER BY ranked.rank DESC, pg.slug LIMIT :limit OFFSET :offset",
        parameters,
    )
    cards = []
    for item in found[:PAGE_SIZE]:
        icon = (
            await artwork_path(session, page.settings, item["guild_id"], item["slug"], "icon")
            if item["show_artwork"]
            else None
        )
        cards.append(
            Markup(
                '<article class="card link"><div class="title">{}<h3><a href="{}">{}</a></h3></div>'
                '<p>{}</p><div class="meta"><span class="tag main">{}</span>{}</div></article>'
            ).format(
                icon_image(icon, item["name"]),
                guild_path(item["slug"]),
                item["name"],
                summary(item["description"]),
                words.category_name(item["category"], page.language),
                Markup("").join(
                    Markup('<a class="tag" rel="nofollow" href="{}">#{}</a>').format(
                        address("/discover", tag=tag), tag
                    )
                    for tag in item["tags"][:5]
                ),
            )
        )
    return (
        cards,
        len(found) > PAGE_SIZE and number + 1 < MAX_PAGES,
        all(item["indexable"] for item in found[:PAGE_SIZE]),
    )


async def find_topics(
    session: AsyncSession,
    page: Page,
    where: str,
    values: Mapping[str, Any],
    search: str,
    filters: dict[str, str],
    sort: str,
    cursor: str | None,
    number: int,
) -> tuple[Sequence[Row], str | int | None]:
    if not search:
        return await listed_topics(session, where, values, sort=sort, cursor=cursor)
    if page.settings.search_enabled:
        # Release the connection while the search service answers.
        await session.commit()
        try:
            hits = await matching_posts(page.settings, search, filters, number)
        except SearchUnavailable:
            hits = []
        await session.execute(text("SET LOCAL statement_timeout = '5s'"))
        found = {
            item["hit"]: item
            for item in await rows(
                session,
                "SELECT t.*, p.id AS hit, p.content AS found FROM live_posts p "  # noqa: S608
                "JOIN live_topics t ON t.topic_id = p.topic_id "
                f"AND t.topic_domain = p.topic_domain WHERE p.id = ANY(:hits) AND {where}",
                {**values, "hits": hits},
            )
        }
        topics: dict[str, dict[str, Any]] = {}
        for hit in hits[:PAGE_SIZE]:
            if item := found.get(hit):
                topics.setdefault(item["id"], {**item, "content": item["found"]})
        more = len(hits) > PAGE_SIZE and number + 1 < MAX_PAGES
        return list(topics.values()), number + 1 if more else None
    pattern = "%" + re.sub(r"([\\%_])", r"\\\1", search) + "%"
    matched, _ = await listed_topics(
        session,
        f"{where} AND t.title ILIKE :pattern",
        {**values, "pattern": pattern},
        sort=sort,
        cursor=None,
        limit=PAGE_SIZE,
    )
    return matched, None


async def open_guild(session: AsyncSession, slug: str) -> RowMapping:
    profile = await row(session, "SELECT * FROM live_guilds WHERE slug = :slug", {"slug": slug})
    if profile is None:
        raise PublicError(404)
    return profile


@router.get("/communities/{guild_slug}")
async def community(request: Request, guild_slug: str) -> Response:
    page = Page(request)
    async with database(request) as session:
        site = await open_site(session)
        profile = await open_guild(session, guild_slug)
        links = await Links.load(page, session, site)
        parameters = {"id": profile["guild_id"], "domain": profile["guild_domain"]}
        forums = await rows(
            session,
            "SELECT * FROM live_forums WHERE guild_id = :id AND guild_domain = :domain "
            "AND listed ORDER BY position, id",
            parameters,
        )
        scope = "t.guild_id = :id AND t.guild_domain = :domain AND t.listed"
        featured, _ = await listed_topics(
            session,
            f"{scope} AND t.topic_flags & {PINNED} <> 0",
            parameters,
            sort="new",
            cursor=None,
            limit=5,
        )
        recent, _ = await listed_topics(
            session,
            f"{scope} AND t.topic_flags & {PINNED} = 0",
            parameters,
            sort="new",
            cursor=None,
            limit=10,
        )
        joinable = profile["join_invite_code"] is not None and await usable_invite(
            session, profile["guild_id"], profile["guild_domain"], profile["join_invite_code"]
        )
        images = (
            {
                kind: await artwork_path(
                    session, page.settings, profile["guild_id"], profile["slug"], kind
                )
                for kind in ("icon", "banner")
            }
            if profile["show_artwork"]
            else {}
        )
    description = links.render(profile["description"], profile["allow_shopping"])
    rules = links.render(profile["rules"], profile["allow_shopping"])
    path = guild_path(profile["slug"])
    join = (
        Markup(
            '<div class="join"><a class="button" rel="nofollow" href="{}/join" title="{}">{}</a>'
            "</div>"
        ).format(path, page.t("join_note"), page.t("join"))
        if joinable
        else ""
    )

    def section(title: str, content: Markup, kind: str = "") -> Markup:
        if not content:
            return Markup("")
        return Markup("<section{}><h2>{}</h2>{}</section>").format(
            Markup(' class="{}"').format(kind) if kind else "", title, content
        )

    forum_cards = Markup("").join(
        Markup('<article class="row link"><h3><a href="{}">{}</a></h3><p>{}</p></article>').format(
            forum_path(profile["slug"], item["slug"]), item["name"], summary(item["description"])
        )
        for item in forums
    )
    body = Markup(
        '<header class="hero">{banner}<div class="about">{icon}<div class="names"><h1>{name}</h1>'
        '</div>{join}<div class="body">{description}</div>'
        '<div class="meta"><span class="tag main">{category}</span>{tags}</div></div></header>'
        '{notice}<div class="columns">{forums}<div class="topics">{featured}{recent}</div>{rules}'
        "</div>"
    ).format(
        banner=Markup('<img class="cover" src="{}" alt="">').format(images["banner"])
        if images.get("banner")
        else Markup('<div class="cover"></div>'),
        icon=icon_image(images.get("icon"), profile["name"]),
        name=profile["name"],
        category=words.category_name(profile["category"], page.language),
        tags=Markup("").join(
            Markup('<span class="tag">#{}</span>').format(tag) for tag in profile["tags"]
        ),
        notice=links.disclosure(),
        description=description,
        join=join,
        featured=section(
            page.t("featured"), topic_list(page, featured, guild=False, forum=len(forums) > 1)
        ),
        forums=section(
            page.t("forums"),
            Markup('<div class="rows">{}</div>').format(forum_cards)
            if forums
            else Markup('<p class="card">{}</p>').format(page.t("none_yet")),
            "side",
        ),
        recent=section(
            page.t("recent"),
            topic_list(page, recent, guild=False, forum=len(forums) > 1)
            or (
                Markup('<p class="card">{}</p>').format(page.t("none_yet"))
                if forums and not featured
                else Markup("")
            ),
        ),
        rules=section(
            page.t("rules"),
            Markup('<div class="card body">{}</div>').format(rules) if rules else Markup(""),
            "side",
        ),
    )
    return document(
        page,
        profile["name"],
        body,
        path=path,
        description=summary(profile["description"]),
        image=images.get("banner") or images.get("icon"),
        index=(
            profile["listed"]
            and profile["indexable"]
            and all_indexable([*featured, *recent])
            and not request.url.query
        ),
        report=address("/discover/report", guild=profile["slug"]),
        wide=True,
    )


@router.get("/communities/{guild_slug}/join")
async def join(request: Request, guild_slug: str) -> Response:
    async with database(request) as session:
        await open_site(session)
        profile = await open_guild(session, guild_slug)
        code = profile["join_invite_code"]
        if code is None or not await usable_invite(
            session, profile["guild_id"], profile["guild_domain"], code
        ):
            raise PublicError(404)
    return RedirectResponse(f"/invite/{code}", 303, headers={"Cache-Control": "no-store"})


async def open_forum(session: AsyncSession, guild_slug: str, forum_slug: str) -> RowMapping:
    forum = await row(
        session,
        "SELECT * FROM live_forums WHERE slug = :forum AND guild_slug = :guild",
        {"forum": forum_slug, "guild": guild_slug},
    )
    if forum is not None:
        return forum
    retired = await session.scalar(
        text(
            "SELECT f.disabled_at IS NOT NULL FROM public_forums f JOIN public_guilds g "
            "ON g.guild_id = f.guild_id AND g.guild_domain = f.guild_domain "
            "WHERE f.slug = :forum AND g.slug = :guild"
        ),
        {"forum": forum_slug, "guild": guild_slug},
    )
    raise PublicError(410 if retired else 404)


@router.get("/communities/{guild_slug}/{forum_slug}")
async def forum_page(request: Request, guild_slug: str, forum_slug: str) -> Response:
    page = Page(request)
    query = request.query_params
    sort = "popular" if query.get("sort") == "popular" else "new"
    async with database(request) as session:
        site = await open_site(session)
        forum = await open_forum(session, guild_slug, forum_slug)
        links = await Links.load(page, session, site)
        available = {
            str(tag.get("id")): tag.get("name", "") for tag in forum["available_tags"] or []
        }
        tag = query.get("tag") if query.get("tag") in available else None
        topics, more = await listed_topics(
            session,
            "t.forum_id = :forum" + (" AND t.applied_tag_ids ? :tag" if tag else ""),
            {"forum": forum["id"]} | ({"tag": tag} if tag else {}),
            sort=sort,
            cursor=query.get("cursor"),
        )
    path = forum_path(guild_slug, forum_slug)
    description = links.render(forum["description"], forum["shopping"])
    body = Markup('{}<h1>{}</h1>{}<div class="body">{}</div>{}{}{}{}').format(
        crumbs(
            [("/discover", page.t("discover_short")), (guild_path(guild_slug), forum["guild_name"])]
        ),
        forum["name"],
        links.disclosure(),
        description,
        tabs(
            page.t("sort"),
            [
                (address(path, tag=tag), page.t("new"), sort == "new"),
                (address(path, sort="popular", tag=tag), page.t("popular"), sort == "popular"),
            ],
        ),
        tabs(
            page.t("tag"),
            [(address(path, sort=query.get("sort")), page.t("all_tags"), tag is None)]
            + [
                (address(path, sort=query.get("sort"), tag=key), name, key == tag)
                for key, name in available.items()
            ],
        )
        if available
        else "",
        topic_list(page, topics, guild=False, forum=False)
        or Markup('<p class="card">{}</p>').format(page.t("none_yet")),
        pager(
            page,
            address(path, sort=query.get("sort"), tag=tag, cursor=more) if more else None,
            address(path, sort=query.get("sort"), tag=tag) if query.get("cursor") else None,
        ),
    )
    return document(
        page,
        f"{forum['name']} · {forum['guild_name']}",
        body,
        path=path,
        description=summary(forum["description"]),
        index=(
            forum["indexable"]
            and forum["listed"]
            and all_indexable(topics)
            and not request.url.query
        ),
        report=address("/discover/report", forum=forum_slug),
    )


@router.get("/communities/{guild_slug}/{forum_slug}/{post_id}")
async def topic_page(request: Request, guild_slug: str, forum_slug: str, post_id: str) -> Response:
    page = Page(request)
    after = request.query_params.get("after", "")
    async with database(request) as session:
        site = await open_site(session)
        topic = await row(
            session,
            "SELECT * FROM live_topics WHERE id = :id AND forum_slug = :forum "
            "AND guild_slug = :guild",
            {"id": post_id, "forum": forum_slug, "guild": guild_slug},
        )
        if topic is None:
            raise PublicError(410 if await retired_topic(session, post_id) else 404)
        links = await Links.load(page, session, site)
        parameters = {"topic": topic["topic_id"], "domain": topic["topic_domain"]}
        found = await rows(
            session,
            "SELECT r.*, q.id AS quoted, q.byline AS quoted_byline FROM live_posts r "
            "LEFT JOIN live_posts q ON q.message_id = r.referenced_message_id "
            "AND q.message_domain = r.referenced_message_domain AND q.topic_id = r.topic_id "
            "WHERE r.topic_id = :topic AND r.topic_domain = :domain AND NOT r.starter "
            "AND (r.message_id, r.message_domain) > COALESCE((SELECT (a.message_id, "
            "a.message_domain) FROM public_posts a WHERE a.id = :after AND a.topic_id = :topic "
            "AND a.topic_domain = :domain), (0::bigint, ''::varchar)) "
            "ORDER BY r.message_id, r.message_domain LIMIT :limit",
            {**parameters, "after": after[:16], "limit": REPLIES + 1},
        )
        replies = found[:REPLIES]
        hidden = await session.scalar(
            text(
                "SELECT EXISTS (SELECT FROM messages m WHERE m.channel_id = :topic "
                "AND m.channel_domain = :domain AND m.deleted_at IS NULL "
                "AND m.message_type IN (0, 19) AND NOT EXISTS (SELECT FROM public_posts p "
                "WHERE p.message_id = m.id AND p.message_domain = m.origin_domain "
                "AND p.withdrawn_at IS NULL AND p.suspended_at IS NULL))"
            ),
            parameters,
        )
        # Every visible author has to have agreed to search engines, not only the first.
        mixed = await row(
            session,
            "SELECT 1 AS found FROM live_posts WHERE topic_id = :topic "
            "AND topic_domain = :domain AND NOT can_index LIMIT 1",
            parameters,
        )
        media = await media_items(session, page, [topic["id"], *(item["id"] for item in replies)])
        extras = await members_only_content(session, [topic, *replies])
    path = topic_path(guild_slug, forum_slug, post_id)

    def content(item: RowMapping) -> Markup:
        files, missing = media.get(item["id"], ([], False))
        return Markup('<div class="body">{}</div>{}{}{}').format(
            links.render(item["content"], item["can_shop"]),
            Markup('<div class="media">{}</div>').format(
                Markup("").join(file.html for file in files)
            )
            if files
            else "",
            Markup('<p class="soft">{}</p>').format(page.t("media_pending")) if missing else "",
            Markup('<p class="soft">{}</p>').format(page.t("extra"))
            if item["id"] in extras
            else "",
        )

    def byline(item: RowMapping) -> Markup:
        return Markup(
            '<div class="author">{}<div class="meta"><strong>{}</strong>{}{}{}</div></div>'
        ).format(
            initial(item["byline"], "face"),
            item["byline"],
            date(page, item["published_at"]),
            Markup("<span>{}</span>").format(page.t("edited")) if item["edited_at"] else "",
            Markup('<a rel="nofollow" href="{}">{}</a>').format(
                address("/discover/report", post=item["id"]), page.t("report")
            ),
        )

    first = content(topic)
    reply_cards = Markup("").join(
        Markup('<article class="card post" id="{}">{}{}{}</article>').format(
            item["id"],
            byline(item),
            Markup('<p class="soft"><a href="#{}">{}</a></p>').format(
                item["quoted"], page.t("in_reply", name=item["quoted_byline"])
            )
            if item["quoted"]
            else "",
            content(item),
        )
        for item in replies
    )
    share = page.base + path
    body = Markup(
        "{crumbs}<h1>{title}</h1>{tags}{notice}"
        '<article class="card post first" id="{id}">{byline}{first}</article>'
        '<div class="share field"><label for="share">{share_label}</label>'
        '<input type="text" id="share" readonly value="{share}"></div>'
        "<h2>{replies_label}</h2>{members}{replies}{pager}"
    ).format(
        crumbs=crumbs(
            [
                ("/discover", page.t("discover_short")),
                (guild_path(guild_slug), topic["guild_name"]),
                (forum_path(guild_slug, forum_slug), topic["forum_name"]),
            ]
        ),
        title=topic["title"],
        tags=Markup('<div class="meta">{}</div>').format(
            Markup("").join(
                Markup('<a class="tag" rel="nofollow" href="{}">{}</a>').format(
                    address(forum_path(guild_slug, forum_slug), tag=key), name
                )
                for key, name in tag_names(topic)
            )
        ),
        notice=links.disclosure(),
        id=topic["id"],
        byline=byline(topic),
        first=first,
        share_label=page.t("share"),
        share=share,
        replies_label=page.t("replies"),
        members=Markup('<p class="notice">{}</p>').format(page.t("members_only")) if hidden else "",
        replies=reply_cards or Markup('<p class="soft">{}</p>').format(page.t("no_replies")),
        pager=pager(
            page,
            address(path, after=replies[-1]["id"]) if len(found) > REPLIES else None,
            path if after else None,
        ),
    )
    images = [file.image for file in media.get(topic["id"], ([], False))[0] if file.image]
    return document(
        page,
        topic["title"],
        body,
        path=path,
        description=summary(topic["content"]),
        image=images[0] if images else None,
        index=mixed is None and not request.url.query,
        report=address("/discover/report", post=post_id),
        article=True,
    )


async def retired_topic(session: AsyncSession, post_id: str) -> bool:
    return bool(
        await session.scalar(
            text(
                "SELECT p.withdrawn_at IS NOT NULL OR f.disabled_at IS NOT NULL "
                "FROM public_posts p JOIN public_forums f ON f.id = p.forum_id "
                "WHERE p.id = :id AND p.starter"
            ),
            {"id": post_id},
        )
    )


async def members_only_content(session: AsyncSession, items: Sequence[RowMapping]) -> set[str]:
    """Posts with a poll or sticker, which signed-out visitors are told about."""
    polls = set(
        await session.scalars(
            text(
                "SELECT p.id FROM public_posts p JOIN polls q ON q.message_id = p.message_id "
                "AND q.message_domain = p.message_domain WHERE p.id = ANY(:ids)"
            ),
            {"ids": [item["id"] for item in items]},
        )
    )
    return polls | {item["id"] for item in items if item["sticker_items"]}


@router.get("/discover/preferences")
async def preferences(request: Request) -> Response:
    page = Page(request)
    async with database(request) as session:
        await open_site(session)
    nonce, field = form_nonce(page)
    chosen = page.shopping_mode
    saved = request.query_params.get("saved") == "1"
    explicit = request.cookies.get(SHOPPING_COOKIE) is not None
    choices = Markup("").join(
        Markup(
            '<label class="choice"><input type="radio" name="mode" value="{}"{}>'
            "<span>{}<small>{}</small></span></label>"
        ).format(
            value,
            Markup(" checked") if value == chosen else "",
            page.t(f"shopping_{name}"),
            page.t(f"shopping_{name}_note"),
        )
        for value, name in (("disabled", "off"), ("privacy", "direct"), ("extended", "all"))
    )
    body = Markup(
        '<h1>{}</h1><p>{}</p>{}{}<form method="post" action="/api/v1/public/preferences">{}'
        '<fieldset><legend>{}</legend>{}</fieldset><button class="button">{}</button></form>'
    ).format(
        page.t("shopping"),
        page.t("shopping_intro", host=page.host),
        Markup('<p class="notice" role="status">{}</p>').format(page.t("shopping_saved"))
        if saved
        else "",
        Markup('<p class="notice">{}</p>').format(page.t("shopping_signal"))
        if page.signal and not explicit
        else "",
        field,
        page.t("shopping"),
        choices,
        page.t("shopping_save"),
    )
    response = document(page, page.t("shopping"), body)
    set_cookie(page, response, CSRF_COOKIE, nonce, 86_400)
    return response


@router.post("/api/v1/public/preferences")
async def save_preferences(request: Request) -> Response:
    page = Page(request)
    fields = await read_form(page)
    mode = (fields or {}).get("mode")
    target = "/discover/preferences"
    if mode not in {"disabled", "privacy", "extended"}:
        return RedirectResponse(target, 303, headers={"Cache-Control": "no-store"})
    response = RedirectResponse(f"{target}?saved=1", 303, headers={"Cache-Control": "no-store"})
    set_cookie(page, response, SHOPPING_COOKIE, str(mode), 31_536_000)
    return response


@router.get("/api/v1/public/status")
async def status(request: Request) -> dict[str, bool]:
    async with database(request) as session:
        return {"discover_available": await discover_available(session)}


@router.get("/robots.txt")
async def robots(request: Request) -> Response:
    page = Page(request)
    async with database(request) as session:
        site = await session.get(PublicSite, 1)
    lines = ["User-agent: *", "Disallow: /api/", "Disallow: /discover/report"]
    if site is not None and site.enabled:
        # Crawlers must be able to fetch noindex pages to see that they are noindex.
        lines += ["Allow: /discover", "Allow: /communities/", "Allow: /media/public/"]
        lines.append(f"Sitemap: {page.base}/sitemap.xml")
    return PlainTextResponse(
        "\n".join(lines) + "\n", headers={**SECURITY_HEADERS, "Cache-Control": "no-cache"}
    )


@router.get("/sitemap.xml")
async def sitemap(request: Request) -> Response:
    page = Page(request)
    async with database(request) as session:
        site = await open_site(session)
        paths = ["/discover"] if site.discover_enabled and await discover_available(session) else []
        forums = await rows(
            session, "SELECT guild_slug, slug FROM live_forums WHERE listed AND indexable"
        )
        guilds = await rows(
            session,
            "SELECT slug FROM live_guilds WHERE listed AND indexable ORDER BY slug LIMIT 10000",
        )
        paths += [guild_path(item["slug"]) for item in guilds]
        paths += [forum_path(item["guild_slug"], item["slug"]) for item in forums]
        topics = await rows(
            session,
            "SELECT t.id, t.guild_slug, t.forum_slug FROM live_topics t WHERE t.can_index "
            "AND NOT EXISTS (SELECT FROM live_posts r WHERE r.topic_id = t.topic_id "
            "AND r.topic_domain = t.topic_domain AND NOT r.can_index) "
            "ORDER BY t.published_at DESC LIMIT :limit",
            {"limit": max(0, SITEMAP_LIMIT - len(paths))},
        )
        paths += [topic_path(item["guild_slug"], item["forum_slug"], item["id"]) for item in topics]
    urls = "".join(f"<url><loc>{xml_escape(page.base + path)}</loc></url>" for path in paths)
    return Response(
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{urls}</urlset>',
        media_type="application/xml",
        headers={**SECURITY_HEADERS, "Cache-Control": "no-store"},
    )
