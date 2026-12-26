"""Signed-out pages, owner controls and guest reports against the real schema."""

from __future__ import annotations

import re
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from sqlalchemy import select, text

from app.api.dependencies import AuthenticatedUser, get_redis, get_session, require_user
from app.core.settings import get_settings
from app.db.bot_models import AbuseReport
from app.db.models import Attachment, GuildMember
from app.media.storage import ObjectMetadata
from app.public import http, media, pages
from app.public.api import router as owner_router
from app.public.jobs import intake_guest_reports, update_scores
from app.public.models import PublicForum, PublicMedia, PublicPost
from app.public.service import PublicPermission, publish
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


async def test_search_engines_need_every_choice(site) -> None:
    async def indexed() -> tuple[bool, bool]:
        await site.world.session.flush()
        page = await site.client.get(site.topic)
        listed = await site.client.get("/sitemap.xml")
        return "X-Robots-Tag" not in page.headers, site.topic in listed.text

    posts = list(await site.world.session.scalars(select(PublicPost)))
    site.world.community.indexable = site.world.period.indexable = True
    posts[0].indexable = True
    # One reply whose author did not agree keeps the whole page out.
    assert await indexed() == (False, False)
    posts[1].indexable = True
    assert await indexed() == (True, True)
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


async def test_authors_can_only_withdraw_their_own_posts(controls) -> None:
    controls.acting.user = controls.world.owner
    starter = controls.site.starter.id
    assert code(await controls.client.delete(f"/users/@me/public-posts/{starter}"))[0] == 404
    controls.acting.user = controls.world.author
    listed = (await controls.client.get("/users/@me/public-posts")).json()["items"]
    assert [item["id"] for item in listed] == [starter]
    assert (await controls.client.delete(f"/users/@me/public-posts/{starter}")).status_code == 204
    assert (await controls.site.client.get(controls.site.topic)).status_code == 410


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
