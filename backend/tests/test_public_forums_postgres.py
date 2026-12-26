"""Public forum visibility, publishing and withdrawal against the real schema."""

from __future__ import annotations

import os
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
import pytest_asyncio
from fastapi import HTTPException
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.db.models import (
    Attachment,
    Channel,
    ChannelOverwrite,
    Guild,
    Instance,
    Message,
    Role,
    User,
)
from app.public.models import (
    PublicAuthorSuspension,
    PublicCachePurge,
    PublicConsent,
    PublicForum,
    PublicGuild,
    PublicMedia,
    PublicPost,
    PublicSearchOutbox,
    PublicSite,
)
from app.public.service import (
    POLICY_VERSION,
    PublicPermission,
    disable_forums,
    public_permission,
    publish,
    withdraw_author,
)
from app.public.visibility import READ, rows

DOMAIN = "public-forums.example"
URL = os.environ.get("TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(
    URL is None, reason="set TEST_DATABASE_URL to a disposable migrated PostgreSQL database"
)


def message(identifier: int, topic: Channel, author: User, content: str = "Hello") -> Message:
    return Message(
        id=identifier,
        origin_domain=DOMAIN,
        channel_id=topic.id,
        channel_domain=DOMAIN,
        author_id=author.id,
        author_domain=author.origin_domain,
        content=content,
        encryption_policy_generation=0,
        mention_user_refs=[],
        created_at=datetime.now(UTC),
    )


@pytest_asyncio.fixture
async def world():
    """One public forum with a topic and a reply, rolled back after each test."""
    engine = create_async_engine(URL)
    async with engine.connect() as connection:
        transaction = await connection.begin()
        async with AsyncSession(
            bind=connection, expire_on_commit=False, join_transaction_mode="create_savepoint"
        ) as session:
            session.add(
                Instance(
                    domain=DOMAIN,
                    is_self=True,
                    current_key_id="k",
                    encrypted_private_key=b"k",
                    private_key_nonce=b"n",
                )
            )
            await session.flush()
            owner, author = (
                User(
                    id=number,
                    origin_domain=DOMAIN,
                    is_local=True,
                    account_type="human",
                    username=name,
                    display_name=name.title(),
                    email=f"{name}@{DOMAIN}",
                    password_hash="unused",
                    password_kdf_version=2,
                    password_auth_salt=bytes(16),
                    e2ee_vault_salt=bytes(16),
                )
                for number, name in ((1, "owner"), (2, "author"))
            )
            session.add_all([owner, author])
            await session.flush()
            guild = Guild(
                id=10, origin_domain=DOMAIN, name="Guild", owner_id=1, owner_domain=DOMAIN
            )
            session.add(guild)
            await session.flush()
            everyone = Role(
                id=10,
                origin_domain=DOMAIN,
                guild_id=10,
                guild_domain=DOMAIN,
                name="@everyone",
                permissions=READ,
                position=0,
            )
            staff = Role(
                id=11,
                origin_domain=DOMAIN,
                guild_id=10,
                guild_domain=DOMAIN,
                name="Staff",
                permissions=0,
                position=1,
            )

            def channel(identifier: int, kind: int, **values: object) -> Channel:
                return Channel(
                    id=identifier,
                    origin_domain=DOMAIN,
                    guild_id=10,
                    guild_domain=DOMAIN,
                    type=kind,
                    name=f"channel-{identifier}",
                    created_floor_id=identifier,
                    **values,
                )

            session.add_all([everyone, staff, channel(20, 4)])
            await session.flush()
            forum = channel(
                21,
                15,
                parent_id=20,
                parent_domain=DOMAIN,
                default_auto_archive_duration=1440,
                default_thread_rate_limit_per_user=0,
                default_forum_layout=0,
            )
            session.add(forum)
            await session.flush()
            now = datetime.now(UTC)
            topic = channel(
                22,
                11,
                parent_id=21,
                parent_domain=DOMAIN,
                owner_id=2,
                owner_domain=DOMAIN,
                archived=False,
                locked=False,
                auto_archive_duration=1440,
                archive_timestamp=now,
                last_activity_at=now,
                message_count=0,
                total_message_sent=0,
                member_count=1,
            )
            session.add(topic)
            site = await session.get(PublicSite, 1)
            assert site is not None
            site.enabled = True
            community = PublicGuild(
                guild_id=10,
                guild_domain=DOMAIN,
                slug="guild-0001",
                published=True,
                owner_id=1,
                owner_domain=DOMAIN,
                name="Guild",
                listed=True,
            )
            session.add(community)
            await session.flush()
            period = PublicForum(
                id="forum",
                channel_id=21,
                channel_domain=DOMAIN,
                guild_id=10,
                guild_domain=DOMAIN,
                slug="forum-0001",
            )
            session.add(period)
            await session.flush()
            permission = PublicPermission("forum", None, False, False)
            starter, reply = message(22, topic, author), message(30, topic, owner)
            session.add_all([starter, reply])
            await session.flush()
            await publish(session, permission, starter, [], starter=True)
            await publish(session, permission, reply, [], starter=False)
            yield SimpleNamespace(
                session=session,
                owner=owner,
                author=author,
                guild=guild,
                forum=forum,
                topic=topic,
                community=community,
                period=period,
                starter=starter,
                reply=reply,
                site=site,
            )
        await transaction.rollback()
    await engine.dispose()


async def visible(world: SimpleNamespace) -> set[int]:
    await world.session.flush()
    return {item["message_id"] for item in await rows(world.session, "SELECT * FROM live_posts")}


async def posting(world: SimpleNamespace, author: User, **values: object):
    await world.session.flush()
    options = {"topic": None, "acknowledged": True} | values
    return await public_permission(
        world.session, author, forum_id=21, forum_domain=DOMAIN, **options
    )


async def test_public_byline_is_the_display_name_or_alias_never_the_username(world) -> None:
    world.author.display_name = None
    post = await world.session.scalar(select(PublicPost).where(PublicPost.message_id == 30))
    post.alias = "Moderator"
    await world.session.flush()
    names = {
        item["message_id"]: item["byline"]
        for item in await rows(world.session, "SELECT * FROM live_posts")
    }
    assert names == {22: "Community member", 30: "Moderator"}


@pytest.mark.parametrize(
    ("target", "change"),
    [
        ("site", {"enabled": False}),
        ("community", {"published": False}),
        ("community", {"suspended_at": datetime.now(UTC)}),
        ("period", {"suspended_at": datetime.now(UTC)}),
        ("period", {"disabled_at": datetime.now(UTC)}),
        ("guild", {"unavailable": True}),
        ("forum", {"unavailable": True}),
        ("forum", {"nsfw": True}),
        ("forum", {"e2ee_required": True}),
        ("topic", {"unavailable": True}),
        ("starter", {"deleted_at": datetime.now(UTC), "content": None}),
        ("starter", {"safety_state": "pending_review"}),
        ("author", {"disabled_at": datetime.now(UTC)}),
    ],
)
async def test_any_closed_gate_hides_the_whole_topic(world, target: str, change: dict) -> None:
    assert await visible(world) == {22, 30}
    for name, value in change.items():
        setattr(getattr(world, target), name, value)
    assert await visible(world) == set()


async def test_only_forums_every_member_can_read_are_public(world) -> None:
    def overwrite(channel: int, target: int, kind: str = "role", **bits: int) -> ChannelOverwrite:
        return ChannelOverwrite(
            channel_id=channel,
            channel_domain=DOMAIN,
            guild_id=10,
            guild_domain=DOMAIN,
            target_id=target,
            target_domain=DOMAIN,
            target_type=kind,
            **bits,
        )

    # The category matters only while the forum is synced to it.
    hidden = overwrite(20, 10, deny=READ)
    world.session.add(hidden)
    assert await visible(world) == {22, 30}
    world.forum.permissions_synced = True
    assert await visible(world) == set()
    await world.session.delete(hidden)
    assert await visible(world) == {22, 30}
    # Denying any role makes the forum role restricted.
    world.session.add(overwrite(20, 11, deny=READ))
    assert await visible(world) == set()


async def test_ownership_transfer_hides_pages_and_reversal_does_not_restore_them(world) -> None:
    world.guild.owner_id = 2
    assert await visible(world) == set()
    world.guild.owner_id = 1
    assert await visible(world) == set()
    await world.session.refresh(world.community)
    assert world.community.published is False


async def test_bulk_deletion_withdraws_and_queues_cleanup(world) -> None:
    session = world.session
    session.add(
        Attachment(
            id=40,
            origin_domain=DOMAIN,
            message_id=22,
            message_domain=DOMAIN,
            uploader_id=2,
            uploader_domain=DOMAIN,
            filename="a.webp",
            content_type="image/webp",
            size=1,
            object_key="x",
        )
    )
    await session.flush()
    post = await session.scalar(select(PublicPost).where(PublicPost.message_id == 22))
    session.add(
        PublicMedia(id="asset", post_id=post.id, attachment_id=40, attachment_domain=DOMAIN)
    )
    await session.flush()
    await session.execute(text("DELETE FROM public_search_outbox"))
    # Raw SQL, as a bulk path that knows nothing about public posts would do it.
    await session.execute(
        text(
            "UPDATE messages SET deleted_at = now(), content = NULL "
            "WHERE id = 22 AND origin_domain = :d"
        ),
        {"d": DOMAIN},
    )
    await session.refresh(post)
    assert post.withdrawn_at is not None
    assert await session.scalar(select(PublicCachePurge.path)) == f"/media/public/{post.id}/"
    assert len(list(await session.scalars(select(PublicSearchOutbox)))) == 2
    await session.execute(text("UPDATE attachments SET deleted_at = now() WHERE id = 40"))
    asset = await session.get(PublicMedia, "asset", populate_existing=True)
    assert asset is not None and asset.removed_at is not None


async def test_turning_a_forum_off_and_on_restores_nothing(world) -> None:
    await disable_forums(world.session, [world.period])
    world.session.add(
        PublicForum(
            id="second",
            channel_id=21,
            channel_domain=DOMAIN,
            guild_id=10,
            guild_domain=DOMAIN,
            slug="forum-0002",
        )
    )
    assert await visible(world) == set()
    # Replies to the older topic stay members only and need no confirmation.
    assert await posting(world, world.author, topic=world.topic, acknowledged=None) is None


async def test_posting_requires_a_current_app_and_matching_confirmation(world) -> None:
    async def rejection(**values: object) -> str:
        with pytest.raises(HTTPException) as caught:
            await posting(world, world.author, **values)
        return caught.value.detail["code"]

    assert await rejection(acknowledged=None) == "PUBLIC_FORUM_APP_UPDATE_REQUIRED"
    assert await rejection() == "PUBLIC_FORUM_CONFIRMATION_REQUIRED"
    consent = PublicConsent(
        forum_id="forum",
        user_id=2,
        user_domain=DOMAIN,
        alias="Kit",
        indexable=False,
        shopping=False,
        policy_version=POLICY_VERSION,
    )
    world.session.add(consent)
    assert await posting(world, world.author) == PublicPermission("forum", "Kit", False, False)
    # The owner widening what happens to posts needs a fresh confirmation.
    world.community.indexable = world.period.indexable = True
    assert await rejection() == "PUBLIC_FORUM_CONFIRMATION_REQUIRED"
    consent.indexable = True
    assert (await posting(world, world.author)).indexable is True
    world.community.allow_shopping = True
    assert await rejection() == "PUBLIC_FORUM_CONFIRMATION_REQUIRED"


@pytest.mark.parametrize("change", [{"account_type": "bot"}, {"is_local": False}])
async def test_ineligible_authors_post_for_members_only(world, change: dict) -> None:
    author = User(**{"id": 3, "origin_domain": DOMAIN, "is_local": True, "username": "x"} | change)
    assert await posting(world, author, acknowledged=None) is None


async def test_suspended_author_is_hidden_and_posts_for_members_only(world) -> None:
    world.session.add(PublicAuthorSuspension(user_id=1, user_domain=DOMAIN, reason="Spam"))
    assert await visible(world) == {22}
    assert await posting(world, world.owner, topic=world.topic, acknowledged=None) is None


async def test_account_erasure_withdraws_first_and_forgets_the_alias(world) -> None:
    post = await world.session.scalar(select(PublicPost).where(PublicPost.message_id == 30))
    post.alias = "Kit"
    await world.session.flush()
    await withdraw_author(world.session, world.owner, erase=True)
    assert await visible(world) == {22}
    await world.session.refresh(post)
    assert (post.alias, post.withdrawn_at is not None) == (None, True)
