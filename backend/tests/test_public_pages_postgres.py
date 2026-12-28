"""Signed-out pages, owner controls and guest reports against the real schema."""

from __future__ import annotations

import re
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from pydantic import SecretStr
from sqlalchemy import select, text

from app.admin.auth import AdminPrincipal, require_admin
from app.api.admin_portal import router as reports_router
from app.api.dependencies import (
    AuthenticatedUser,
    get_redis,
    get_session,
    get_snowflake,
    require_user,
)
from app.core.settings import get_settings
from app.db.bot_models import AbuseReport
from app.db.models import Attachment, Channel, GuildMember, User
from app.media.storage import ObjectMetadata
from app.public import http, media, pages
from app.public.admin_api import router as staff_router
from app.public.api import router as owner_router
from app.public.cloudflare import PurgeFailed
from app.public.jobs import intake_guest_reports, process_purges, update_scores
from app.public.models import (
    PublicAuthorSuspension,
    PublicCachePurge,
    PublicForum,
    PublicMedia,
    PublicPost,
)
from app.public.service import OWNER_PUBLISHED, PublicPermission, publish
from app.vendor import LinkRule
from tests.test_public_forums_postgres import DOMAIN, URL, message, world  # noqa: F401

pytestmark = pytest.mark.skipif(
    URL is None,
    reason="set TEST_DATABASE_URL to a disposable migrated PostgreSQL database",
)
BASE = "https://public-forums.example"


@pytest_asyncio.fixture
async def site(world, monkeypatch):  # noqa: F811
    """The signed-out app reading the test's open transaction."""
    from app import public_app
    from app.public import reports

    settings = get_settings().model_copy(update={"domain": DOMAIN, "app_url": BASE})
    for module in (http, media):
        monkeypatch.setattr(module, "get_settings", lambda: settings)

    @asynccontextmanager
    async def sessions():
        yield world.session

    async def allowed(*_: object, **__: object) -> None:
        return None

    async def mint() -> int:
        return 9001

    monkeypatch.setattr(reports, "enforce_keyed_rate_limit", allowed)
    state = public_app.app.state
    state.sessionmaker, state.redis = sessions, None
    state.snowflake, state.media_slots = SimpleNamespace(mint=mint), media.Slots(4)
    starter = await world.session.scalar(select(PublicPost).where(PublicPost.starter))
    transport = httpx.ASGITransport(public_app.app)
    async with httpx.AsyncClient(transport=transport, base_url=BASE) as client:
        yield SimpleNamespace(
            client=client,
            settings=settings,
            world=world,
            starter=starter,
            forum="/communities/guild-0001/forum-0001",
            topic=f"/communities/guild-0001/forum-0001/{starter.id}",
        )


async def test_a_topic_page_shows_only_public_replies(site) -> None:
    world = site.world  # noqa: F811
    world.session.add(message(31, world.topic, world.owner, "Members only text"))
    world.starter.content = "First <b>post</b>"
    await world.session.flush()
    page = await site.client.get(site.topic)
    assert page.status_code == 200
    assert "First &lt;b&gt;post&lt;/b&gt;" in page.text and "Hello" in page.text
    assert "Members only text" not in page.text
    assert "Some replies are only visible to members." in page.text
    policy = page.headers["Content-Security-Policy"]
    assert "default-src 'none'" in policy and "script-src" not in policy
    assert page.headers["Cache-Control"] == "no-store"
    assert (await site.client.head(site.topic)).status_code == 200
    style = await site.client.get(http.CSS_PATH)
    assert http.FONT_PATH in style.text and "font-src 'self'" in policy
    assert (await site.client.get(http.FONT_PATH)).headers["Content-Type"] == "font/woff2"


async def test_search_engines_need_every_choice(site) -> None:
    async def listing(path: str) -> bool:
        return "X-Robots-Tag" not in (await site.client.get(path)).headers

    async def indexed() -> tuple[bool, bool]:
        await site.world.session.flush()
        page = await site.client.get(site.topic)
        listed = await site.client.get("/sitemap.xml")
        return "X-Robots-Tag" not in page.headers, site.topic in listed.text

    posts = list(await site.world.session.scalars(select(PublicPost)))
    site.world.community.indexable = site.world.period.indexable = True
    starter, reply = sorted(posts, key=lambda post: not post.starter)
    reply.indexable = True
    # One author who did not agree keeps the topic, and every page that lists it, out.
    assert await indexed() == (False, False)
    assert not await listing(site.forum) and not await listing("/communities/guild-0001")
    starter.indexable = True
    assert await indexed() == (True, True)
    assert await listing(site.forum) and await listing("/communities/guild-0001")
    reply.indexable = False
    assert await indexed() == (False, False)
    reply.indexable = True
    site.world.community.indexable = False
    assert await indexed() == (False, False)


async def test_removed_pages_are_gone_and_others_are_not_found(site) -> None:
    assert (await site.client.get(f"{site.forum}/{'0' * 16}")).status_code == 404
    site.starter.withdrawn_at = datetime.now(UTC)
    await site.world.session.flush()
    assert (await site.client.get(site.topic)).status_code == 410
    site.world.period.disabled_at = datetime.now(UTC)
    await site.world.session.flush()
    assert (await site.client.get(site.forum)).status_code == 410
    site.world.site.enabled = False
    await site.world.session.flush()
    for path in ("/communities/guild-0001", "/discover", "/discover/report?guild=guild-0001"):
        assert (await site.client.get(path)).status_code == 404


async def test_discover_waits_for_enough_topics(site) -> None:
    site.world.site.discover_enabled = True
    await site.world.session.flush()
    assert "/communities/guild-0001" not in (await site.client.get("/discover")).text
    status = await site.client.get("/api/v1/public/status")
    assert status.json() == {"discover_available": False}
    pages.DISCOVER_MINIMUM_TOPICS, before = 1, pages.DISCOVER_MINIMUM_TOPICS
    try:
        assert "/communities/guild-0001" in (await site.client.get("/discover")).text
        topics = await site.client.get("/discover?kind=topics&q=channel&sort=new")
        assert site.topic in topics.text and topics.headers["X-Robots-Tag"] == "noindex"
        assert site.topic not in (await site.client.get("/discover?kind=topics&tag=none")).text
    finally:
        pages.DISCOVER_MINIMUM_TOPICS = before


async def test_paid_links_need_every_choice_and_are_labelled(site, monkeypatch) -> None:
    rule = LinkRule(
        host="www.amazon.com", kind="direct", parameters={"tag": "kaede-20"}, payout_rank=1
    )

    async def rules(*_: object) -> list[LinkRule]:
        return [rule]

    monkeypatch.setattr(pages, "public_rules", rules)
    world = site.world  # noqa: F811
    world.starter.content = "https://www.amazon.com/dp/B000TEST"
    world.site.shopping_enabled = world.community.allow_shopping = True
    await world.session.flush()

    async def paid(**headers: str) -> bool:
        return "tag=kaede-20" in (await site.client.get(site.topic, headers=headers)).text

    assert not await paid()  # The author has not agreed.
    site.starter.shopping = True
    await world.session.flush()
    html = (await site.client.get(site.topic)).text
    link = re.search(r"<a [^>]*tag=kaede-20[^>]*>", html)[0]
    assert 'referrerpolicy="origin"' in link and "sponsored" in link and "noreferrer" not in link
    assert "paid link" in html and "As an Amazon Associate" in html
    assert not await paid(**{"Sec-GPC": "1"})
    assert not await paid(Cookie="kaede_public_shopping=disabled")
    assert await paid(**{"Sec-GPC": "1", "Cookie": "kaede_public_shopping=privacy"})


async def attach(site, **values: object) -> tuple[Attachment, str]:
    key = f"{DOMAIN}/700/thumbnail_1024.webp"
    item = Attachment(
        **{
            "id": 700,
            "origin_domain": DOMAIN,
            "message_id": 22,
            "message_domain": DOMAIN,
            "uploader_id": 2,
            "uploader_domain": DOMAIN,
            "filename": "private name.png",
            "content_type": "image/png",
            "size": 4,
            "object_key": f"{DOMAIN}/700/original",
            "scan_status": "clean",
            "content_sha256": "a" * 64,
            "variants": {"thumbnail_1024": {"object_key": key, "width": 8, "height": 8}},
        }
        | values
    )
    site.world.session.add(item)
    await site.world.session.flush()
    site.world.session.add(
        PublicMedia(
            id="media", post_id=site.starter.id, attachment_id=item.id, attachment_domain=DOMAIN
        )
    )
    await site.world.session.flush()
    return item, f"/media/public/{site.starter.id}/media/thumbnail_1024.webp"


async def test_media_follows_the_post_and_never_offers_originals(site, monkeypatch) -> None:
    class Storage:
        def __init__(self, _settings: object) -> None:
            pass

        async def head(self, *_: object) -> ObjectMetadata:
            return ObjectMetadata(4, "image/webp", '"x"')

    monkeypatch.setattr(media, "S3Storage", Storage)
    item, path = await attach(site)
    page = (await site.client.get(site.topic)).text
    assert path in page and "private name" not in page
    first = await site.client.head(path)
    assert first.status_code == 200 and first.headers["Content-Length"] == "4"
    assert first.headers["Cache-Control"] == "private, no-cache"
    again = await site.client.get(path, headers={"If-None-Match": first.headers["ETag"]})
    assert again.status_code == 304
    for wrong in (f"{path}?a=1", path.replace("thumbnail_1024.webp", "original")):
        assert (await site.client.head(wrong)).status_code == 404
    # The same bytes found harmful elsewhere stop this copy too.
    copy = Attachment(
        id=701,
        origin_domain=DOMAIN,
        uploader_id=1,
        uploader_domain=DOMAIN,
        filename="copy",
        content_type="image/png",
        size=4,
        object_key="copy",
        scan_status="infected",
        content_sha256="a" * 64,
    )
    site.world.session.add(copy)
    await site.world.session.flush()
    assert (await site.client.head(path)).status_code == 404
    assert "isn’t available" in (await site.client.get(site.topic)).text
    await site.world.session.delete(copy)
    item.deleted_at = datetime.now(UTC)
    await site.world.session.flush()
    assert (await site.client.head(path)).status_code == 410


async def test_guest_reports_need_this_sites_form(site, monkeypatch) -> None:
    form = await site.client.get(f"/discover/report?post={site.starter.id}")
    token = re.search(r'name="form" value="([0-9a-f]+)"', form.text)[1]
    fields = {"form": token, "post": site.starter.id, "reason": "copyright", "details": "Mine"}

    async def submit(origin: str = BASE, **changes: str) -> int:
        response = await site.client.post(
            "/api/v1/public/reports", data=fields | changes, headers={"Origin": origin}
        )
        return response.status_code

    assert await submit("https://elsewhere.example") == 403
    assert await submit(form="0" * 64) == 403
    assert await submit(reason="nonsense") == 422
    protected = {"turnstile_enabled": True, "turnstile_site_key": "key"}
    before = {name: getattr(site.settings, name) for name in protected}
    for name, value in protected.items():
        object.__setattr__(site.settings, name, value)
    assert await submit() == 422  # The security check was not completed.
    for name, value in before.items():
        object.__setattr__(site.settings, name, value)
    assert await site.world.session.scalar(select(AbuseReport.id)) is None

    assert await submit(contact="reader@elsewhere.example") == 200
    report = await site.world.session.get(AbuseReport, 9001)
    assert (report.source, report.reporter_id, report.target_ref) == ("guest", None, f"22@{DOMAIN}")
    assert report.evidence["content"] == "Hello"
    assert "Reply to: reader@elsewhere.example" in report.description

    # Preserving evidence is left to a worker, which retries when it fails.
    calls = []

    async def intake(_session, _settings, item, _snowflake) -> None:
        calls.append(item.id)
        if len(calls) == 1:
            raise RuntimeError("storage unavailable")

    monkeypatch.setattr("app.public.jobs.intake_report", intake)
    assert await intake_guest_reports(site.world.session, site.settings, None) == 0
    assert await intake_guest_reports(site.world.session, site.settings, None) == 1
    assert await intake_guest_reports(site.world.session, site.settings, None) == 0
    await site.world.session.refresh(report)
    assert "intake_pending" not in report.evidence


@pytest_asyncio.fixture
async def controls(site, monkeypatch):
    """The signed-in routes, acting as whichever account the test chooses."""
    world = site.world  # noqa: F811
    world.session.add_all(
        GuildMember(
            guild_id=10,
            guild_domain=DOMAIN,
            user_id=user.id,
            user_domain=DOMAIN,
            joined_at=datetime.now(UTC),
        )
        for user in (world.owner, world.author)
    )
    await world.session.flush()
    app = FastAPI()
    app.include_router(owner_router)
    acting = SimpleNamespace(user=world.owner)
    app.dependency_overrides = {
        get_session: lambda: world.session,
        get_redis: lambda: None,
        get_settings: lambda: site.settings,
        require_user: lambda: AuthenticatedUser(acting.user, None, "", False),
    }

    async def channel(*_: object):
        return acting.channel

    monkeypatch.setattr("app.public.api.visible_channel", channel)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app), base_url=f"{BASE}/api/v1"
    ) as client:
        yield SimpleNamespace(client=client, acting=acting, world=world, site=site)


def code(response: httpx.Response) -> tuple[int, str | None]:
    body = response.json() if response.content else {}
    detail = body.get("detail") if isinstance(body, dict) else None
    return response.status_code, detail.get("code") if isinstance(detail, dict) else None


async def test_owner_switch_gives_new_addresses_and_respects_staff(controls) -> None:
    path = f"/guilds/10@{DOMAIN}/public-pages/forums/21@{DOMAIN}"
    controls.acting.user = controls.world.author
    refused = await controls.client.put(path, json={"version": 1, "public": False})
    assert code(refused) == (403, "PUBLIC_PAGES_OWNER_REQUIRED")
    controls.acting.user = controls.world.owner
    assert code(await controls.client.put(path, json={"version": 9, "public": False}))[0] == 409
    off = await controls.client.put(path, json={"version": 1, "public": False})
    assert off.status_code == 200 and off.json()["forums"][0]["public"] is False
    on = (await controls.client.put(path, json={"version": 0, "public": True})).json()["forums"][0]
    assert on["public"] and not on["url"].endswith("forum-0001")
    # Turning a suspended forum off and on must not bring it back.
    period = await controls.world.session.scalar(
        select(PublicForum).where(PublicForum.disabled_at.is_(None))
    )
    period.suspended_at = datetime.now(UTC)
    await controls.world.session.flush()
    await controls.client.put(path, json={"version": period.version, "public": False})
    again = await controls.client.put(path, json={"version": 0, "public": True})
    assert code(again) == (409, "PUBLIC_PAGES_SUSPENDED")


async def test_confirming_must_match_what_was_shown(controls) -> None:
    controls.acting.user, controls.acting.channel = controls.world.author, controls.world.forum
    status = (await controls.client.get(f"/channels/21@{DOMAIN}/public-status")).json()
    assert status["forum_public"] and not status["confirmed"]
    path = f"/channels/21@{DOMAIN}/public-confirmation"
    shown = {"forum_id": status["forum_id"], "indexable": False, "shopping": False}
    changed = await controls.client.put(path, json=shown | {"indexable": True})
    assert code(changed) == (409, "PUBLIC_FORUM_CHANGED")
    saved = await controls.client.put(path, json=shown | {"alias": " Kit\u202e "})
    assert saved.json()["confirmed"] and saved.json()["alias"] == "Kit"


async def older_topic(world, *extra) -> datetime:  # noqa: F811
    """A topic by the author with an owner reply, written before the forum was public."""
    written = datetime.now(UTC) - timedelta(days=400)
    topic = Channel(
        **{
            column.key: getattr(world.topic, column.key)
            for column in Channel.__table__.columns
            if column.key not in {"id", "name", "created_floor_id"}
        }
        | {"starter_message_id": 50, "starter_message_domain": DOMAIN},
        id=50,
        name="Older topic",
        created_floor_id=50,
    )
    world.session.add(topic)
    await world.session.flush()
    posts = [
        message(50, topic, world.author, "Older first"),
        message(51, topic, world.owner, "Older reply"),
        *(message(number, topic, author) for number, author in extra),
    ]
    for post in posts:
        post.created_at = written
    world.session.add_all(posts)
    await world.session.flush()
    return written


async def published(controls) -> dict[int, PublicPost]:
    found = await controls.world.session.scalars(
        select(PublicPost).where(PublicPost.message_id >= 50)
    )
    return {post.message_id: post for post in found}


async def test_authors_publish_only_their_own_older_posts(controls) -> None:
    world, acting = controls.world, controls.acting  # noqa: F811
    written = await older_topic(world)
    acting.channel = await world.session.get(Channel, (50, DOMAIN))
    path = f"/channels/50@{DOMAIN}"
    # A reply cannot be public before its topic is.
    status = (await controls.client.get(f"{path}/public-status")).json()
    assert (status["topic_public"], status["older_posts"]) == (False, 0)
    acting.user = world.author
    status = (await controls.client.get(f"{path}/public-status")).json()
    assert status["older_posts"] == 1
    refused = await controls.client.post(f"{path}/public-posts")
    assert code(refused) == (409, "PUBLIC_FORUM_CONFIRMATION_REQUIRED")
    shown = {"forum_id": status["forum_id"], "indexable": False, "shopping": False}
    await controls.client.put(f"{path}/public-confirmation", json=shown | {"alias": "Kit"})
    done = (await controls.client.post(f"{path}/public-posts")).json()
    assert (done["topic_public"], done["older_posts"]) == (True, 0)
    posts = await published(controls)
    assert set(posts) == {50}
    assert (posts[50].alias, posts[50].published_at) == ("Kit", written)
    page = await controls.site.client.get(done["url"].removeprefix(BASE))
    assert "Older first" in page.text and "Older reply" not in page.text
    acting.user = world.owner
    assert (await controls.client.get(f"{path}/public-status")).json()["older_posts"] == 1


async def test_owner_can_publish_older_posts_but_not_undo_a_withdrawal(controls) -> None:
    world, session = controls.world, controls.world.session  # noqa: F811
    people = [
        User(
            id=number,
            origin_domain=DOMAIN,
            is_local=True,
            account_type="human",
            username=f"member{number}",
            email=f"member{number}@{DOMAIN}",
            password_hash="unused",
            password_kdf_version=2,
            password_auth_salt=bytes(16),
            e2ee_vault_salt=bytes(16),
        )
        for number in (3, 4)
    ]
    session.add_all(people)
    await session.flush()
    session.add(PublicAuthorSuspension(user_id=3, user_domain=DOMAIN, reason="Spam"))
    withdrawn = message(60, world.topic, people[1])
    session.add(withdrawn)
    await session.flush()
    await publish(
        session, PublicPermission("forum", None, False, False), withdrawn, [], starter=False
    )
    gone = await session.scalar(select(PublicPost).where(PublicPost.message_id == 60))
    gone.withdrawn_at = datetime.now(UTC)
    await older_topic(world, (52, people[0]), (53, people[1]))
    session.add(
        Attachment(
            id=702,
            origin_domain=DOMAIN,
            message_id=50,
            message_domain=DOMAIN,
            uploader_id=2,
            uploader_domain=DOMAIN,
            filename="old",
            content_type="image/png",
            size=4,
            object_key="old",
        )
    )
    await session.flush()
    path = f"/guilds/10@{DOMAIN}/public-pages/forums/21@{DOMAIN}"
    saved = await controls.client.put(path, json={"version": 1, "public": True})
    assert saved.json()["forums"][0]["older_posts"] == 2
    assert set(await published(controls)) == {60}
    world.community.indexable = True
    choice = {"version": 2, "public": True, "indexable": True, "include_older": True}
    saved = await controls.client.put(path, json=choice)
    assert saved.json()["forums"][0]["older_posts"] == 0
    posts = await published(controls)
    assert set(posts) == {50, 51, 60} and posts[60].withdrawn_at is not None
    assert not posts[50].indexable and posts[50].policy_version == OWNER_PUBLISHED
    files = await session.scalars(
        select(PublicMedia.attachment_id).where(PublicMedia.post_id == posts[50].id)
    )
    assert list(files) == [702]
    # A new public period can include older posts, but nothing that was public before.
    off = await controls.client.put(path, json={"version": 3, "public": False})
    assert off.status_code == 200
    again = await controls.client.put(
        path, json={"version": 0, "public": True, "include_older": True}
    )
    assert again.status_code == 200
    assert {post.forum_id for post in (await published(controls)).values()} == {"forum"}


async def test_authors_can_only_withdraw_their_own_posts(controls) -> None:
    controls.acting.user = controls.world.owner
    starter = controls.site.starter.id
    assert code(await controls.client.delete(f"/users/@me/public-posts/{starter}"))[0] == 404
    controls.acting.user = controls.world.author
    listed = (await controls.client.get("/users/@me/public-posts")).json()["items"]
    assert [item["id"] for item in listed] == [starter]
    assert (await controls.client.delete(f"/users/@me/public-posts/{starter}")).status_code == 204
    assert (await controls.site.client.get(controls.site.topic)).status_code == 410


@pytest_asyncio.fixture
async def staff(site):
    """The staff routes, acting as an operator who may do everything."""
    app = FastAPI()
    app.include_router(staff_router)
    app.include_router(reports_router)
    principal = AdminPrincipal(site.world.owner, frozenset({"owner"}), frozenset({"*"}))
    settings = site.settings.model_copy(update={"legal_contact_email": "legal@site.example"})
    holder = SimpleNamespace(settings=settings, minted=5000)

    async def mint() -> int:
        holder.minted += 1
        return holder.minted

    app.dependency_overrides = {
        get_session: lambda: site.world.session,
        get_redis: lambda: None,
        get_settings: lambda: holder.settings,
        get_snowflake: lambda: SimpleNamespace(mint=mint),
        require_admin: lambda: principal,
    }
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app), base_url=f"{BASE}/api/v1/administration"
    ) as client:
        holder.client = client
        yield holder


def interface_keys(name: str) -> set[str]:
    """Top-level fields the web app declares for a staff response."""
    source = Path(__file__).parents[2] / "frontend/src/lib/admin/public-pages.ts"
    body = re.search(rf"export interface {name} \{{\n(.*?)\n\}}", source.read_text(), re.S)[1]
    return set(re.findall(r"^  (\w+)\??:", body, re.M))


async def test_staff_switch_needs_a_contact_and_the_latest_version(site, staff) -> None:
    current = (await staff.client.get("/public-pages")).json()
    assert set(current) == interface_keys("AdminPublicPages")
    assert set(current["communities"][0]["forums"][0]) == interface_keys("AdminPublicForum")
    assert (current["counts"]["forums"], current["counts"]["posts"]) == (1, 2)

    async def save(**values: object) -> httpx.Response:
        version = (await staff.client.get("/public-pages")).json()["version"]
        body = {"version": version, "enabled": True, "discover_enabled": True} | values
        return await staff.client.put("/public-pages", json=body)

    assert code(await save(version=current["version"] + 5)) == (409, "PUBLIC_PAGES_STALE")
    off = await save(enabled=False)
    assert off.json()["enabled"] is False and off.json()["discover_enabled"] is False
    assert (await site.client.get(site.topic)).status_code == 404
    ready, staff.settings = (
        staff.settings,
        site.settings.model_copy(update={"legal_contact_email": None}),
    )
    assert code(await save()) == (409, "PUBLIC_PAGES_NOT_READY")
    staff.settings = ready
    assert (await save()).json()["discover_enabled"] is True
    assert (await site.client.get(site.topic)).status_code == 200


async def test_staff_can_suspend_and_restore_each_kind(site, staff) -> None:
    for kind, target in (
        ("guild", f"10@{DOMAIN}"),
        ("forum", "forum"),
        ("post", site.starter.id),
        ("post", f"22@{DOMAIN}"),
        ("author", f"2@{DOMAIN}"),
    ):

        async def save(suspended: bool, reason: str = "Spam", kind=kind, target=target):
            return await staff.client.post(
                "/public-pages/suspensions",
                json={
                    "target_type": kind,
                    "target": target,
                    "suspended": suspended,
                    "reason": reason,
                },
            )

        assert code(await save(True, " ")) == (422, "PUBLIC_SUSPENSION_REASON_REQUIRED")
        assert (await save(True)).status_code == 200, kind
        assert (await site.client.get(site.topic)).status_code == 404, kind
        assert (await save(False, "")).status_code == 200
        assert (await site.client.get(site.topic)).status_code == 200, kind


async def test_staff_can_work_on_guest_reports(site, staff) -> None:
    form = await site.client.get(f"/discover/report?post={site.starter.id}")
    token = re.search(r'name="form" value="([0-9a-f]+)"', form.text)[1]
    sent = await site.client.post(
        "/api/v1/public/reports",
        data={"form": token, "post": site.starter.id, "reason": "copyright"},
        headers={"Origin": BASE},
    )
    assert sent.status_code == 200
    for path in ("/reports", "/reports/queue?category=copyright"):
        found = (await staff.client.get(path)).json()
        report = (found if isinstance(found, list) else found["items"])[0]
        assert (report["id"], report["source"], report["reporter_ref"]) == ("9001", "guest", None)
    changed = await staff.client.patch("/reports/9001", json={"status": "in_review"})
    assert changed.status_code == 200 and changed.json()["status"] == "in_review"


async def test_removed_media_is_purged_twice_and_failures_wait(site, monkeypatch) -> None:
    session = site.world.session
    settings = site.settings.model_copy(
        update={"cloudflare_zone_id": "0" * 32, "cloudflare_purge_token": SecretStr("t" * 40)}
    )
    await attach(site)
    site.starter.withdrawn_at = datetime.now(UTC)
    await session.flush()
    purged: list[list[str]] = []
    failing = True

    async def purge(_settings: object, paths: list[str]) -> None:
        if failing:
            raise PurgeFailed("http_429")
        purged.append(paths)

    async def due() -> PublicCachePurge | None:
        return await session.scalar(select(PublicCachePurge).execution_options(populate_existing=1))

    monkeypatch.setattr("app.public.jobs.purge_prefixes", purge)
    assert await process_purges(session, settings) == 0
    waiting = await due()
    assert (waiting.attempts, waiting.last_error) == (1, "http_429")
    assert waiting.next_attempt_at > datetime.now(UTC)
    failing = False
    for stage in (1, None):
        waiting.next_attempt_at = datetime.now(UTC) - timedelta(seconds=1)
        await session.flush()
        assert await process_purges(session, settings) == 1
        waiting = await due()
        assert (waiting.stage if waiting else None) == stage
        if waiting:
            assert waiting.next_attempt_at > datetime.now(UTC) + timedelta(seconds=300)
    assert purged == [[f"/media/public/{site.starter.id}/"]] * 2


async def test_popular_counts_people_not_messages(site) -> None:
    world = site.world  # noqa: F811

    async def score() -> float:
        await update_scores(world.session)
        return await world.session.scalar(
            text("SELECT score FROM public_posts WHERE id = :id"), {"id": site.starter.id}
        )

    one = await score()
    permission = PublicPermission("forum", None, False, False)
    for number in range(40, 45):
        reply = message(number, world.topic, world.owner)
        world.session.add(reply)
        await world.session.flush()
        await publish(world.session, permission, reply, [], starter=False)
    assert await score() == one
