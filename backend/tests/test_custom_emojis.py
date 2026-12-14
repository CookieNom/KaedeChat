from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast

import pytest
from fastapi import HTTPException

from app.api import expressions
from app.api.expressions import EmojiUpdate, StickerUpdate
from app.chat.custom_emojis import (
    canonical_reaction_emoji,
    custom_emoji_refs,
    emoji_roles_allow_member,
    resolve_rich_custom_emojis,
    validate_custom_emoji_use,
    validate_emoji_roles,
)
from app.chat.rich_content import ActionRow, Button, PollCreate
from app.chat.schemas import ReactionCreate
from app.core.permissions import Permission
from app.core.types import EntityRef


def test_custom_emoji_refs_parse_and_deduplicate_federated_tokens() -> None:
    refs = custom_emoji_refs(
        "hello <:party:75512661369970688@alpha.example> "
        "<a:dance:75512661369970689@beta.example> "
        "<:party:75512661369970688@alpha.example>"
    )

    assert [(ref.id, ref.origin_domain, ref.name, ref.animated) for ref in refs] == [
        (75512661369970688, "alpha.example", "party", False),
        (75512661369970689, "beta.example", "dance", True),
    ]
    assert refs[1].token == "<a:dance:75512661369970689@beta.example>"


def test_custom_emoji_refs_ignore_noncanonical_tokens() -> None:
    assert (
        custom_emoji_refs(
            "<:x:0@bad> <:valid:123@example.invalid/path> "
            "<:huge:9999999999999999999@example.invalid>"
        )
        == ()
    )


def test_reaction_emoji_is_one_canonical_unicode_or_qualified_custom_token() -> None:
    assert canonical_reaction_emoji("❤️") == "❤"
    assert canonical_reaction_emoji("👨‍👩‍👧‍👦") == "👨‍👩‍👧‍👦"
    assert canonical_reaction_emoji("1️⃣") == "1⃣"
    assert canonical_reaction_emoji("🇺🇸") == "🇺🇸"
    assert (
        ReactionCreate(emoji="<a:dance:75512661369970689@BETA.EXAMPLE.>").emoji
        == "<a:dance:75512661369970689@beta.example>"
    )
    for invalid in (
        "hello",
        "😀 trailing",
        "😀😀",
        "<:party:123@alpha.example>junk",
        "<party:123@alpha.example>",
        "<:x:123@alpha.example>",
    ):
        with pytest.raises(ValueError, match="reaction"):
            ReactionCreate(emoji=invalid)


class EmojiSession:
    def __init__(self, emoji: object | None, membership: int | None = 1) -> None:
        self.emoji = emoji
        self.membership = membership

    async def get(self, _model: object, _identity: object) -> object | None:
        return self.emoji

    async def scalar(self, _query: object) -> int | None:
        return self.membership


@pytest.mark.asyncio
async def test_external_custom_emoji_requires_destination_permission() -> None:
    emoji = SimpleNamespace(
        id=123,
        origin_domain="alpha.example",
        guild_id=10,
        guild_domain="alpha.example",
        name="party",
        animated=False,
    )
    actor = SimpleNamespace(id=20, origin_domain="alpha.example")
    destination = SimpleNamespace(id=30, origin_domain="beta.example")

    with pytest.raises(HTTPException) as raised:
        await validate_custom_emoji_use(
            cast(Any, EmojiSession(emoji)),
            cast(Any, actor),
            "<:party:123@alpha.example>",
            target_guild=cast(Any, destination),
            target_permissions=Permission.SEND_MESSAGES,
        )
    assert raised.value.detail == {"code": "USE_EXTERNAL_EMOJIS_REQUIRED"}


@pytest.mark.asyncio
async def test_external_custom_emoji_requires_source_membership() -> None:
    emoji = SimpleNamespace(
        id=123,
        origin_domain="alpha.example",
        guild_id=10,
        guild_domain="alpha.example",
        name="party",
        animated=False,
    )
    actor = SimpleNamespace(id=20, origin_domain="alpha.example")
    destination = SimpleNamespace(id=30, origin_domain="beta.example")

    with pytest.raises(HTTPException) as raised:
        await validate_custom_emoji_use(
            cast(Any, EmojiSession(emoji, membership=None)),
            cast(Any, actor),
            "<:party:123@alpha.example>",
            target_guild=cast(Any, destination),
            target_permissions=Permission.SEND_MESSAGES | Permission.USE_EXTERNAL_EMOJIS,
        )
    assert raised.value.detail == {
        "code": "CUSTOM_EMOJI_SOURCE_ACCESS_REQUIRED",
        "message": "You must be a member of the emoji's guild to use it.",
    }


@pytest.mark.asyncio
async def test_bot_can_use_its_application_emoji_without_guild_entitlement() -> None:
    application_emoji = SimpleNamespace(
        id=123,
        application_id=30,
        application_domain="apps.example",
        name="party",
        animated=False,
        available=True,
    )
    actor = SimpleNamespace(
        id=20,
        origin_domain="apps.example",
        account_type="bot",
    )

    class Session:
        async def scalar(self, query: Any) -> object:
            assert query.compile().params == {
                "id_1": 123,
                "application_domain_1": "apps.example",
                "bot_user_id_1": 20,
                "bot_user_domain_1": "apps.example",
            }
            return application_emoji

        async def get(self, _model: object, _identity: object) -> object:
            raise AssertionError("application emoji use must not require guild emoji lookup")

    await validate_custom_emoji_use(
        cast(Any, Session()),
        cast(Any, actor),
        "<:party:123@apps.example>",
        target_guild=cast(Any, SimpleNamespace(id=40, origin_domain="guild.example")),
        target_permissions=Permission.SEND_MESSAGES,
    )


@pytest.mark.asyncio
async def test_rich_custom_emoji_is_authorized_and_canonicalized() -> None:
    emoji = SimpleNamespace(
        id=123,
        origin_domain="alpha.example",
        guild_id=10,
        guild_domain="alpha.example",
        name="party",
        animated=True,
        available=True,
    )
    actor = SimpleNamespace(id=20, origin_domain="alpha.example")
    destination = SimpleNamespace(id=10, origin_domain="alpha.example")
    button = Button(custom_id="party", emoji={"id": "123@alpha.example"})
    poll = PollCreate.model_validate(
        {
            "question": {"text": "Choose"},
            "answers": [
                {"poll_media": {"text": "One"}},
                {"poll_media": {"emoji": {"id": "123@alpha.example"}}},
            ],
            "duration": 1,
        }
    )

    await resolve_rich_custom_emojis(
        cast(Any, EmojiSession(emoji)),
        cast(Any, actor),
        components=[ActionRow(components=[button])],
        poll=poll,
        default_domain="alpha.example",
        target_guild=cast(Any, destination),
        target_permissions=Permission.SEND_MESSAGES,
    )

    assert button.emoji is not None
    assert button.emoji.model_dump(mode="json", exclude_none=True) == {
        "id": "123@alpha.example",
        "name": "party",
        "animated": True,
    }
    assert poll.answers[1].poll_media.emoji is not None
    assert poll.answers[1].poll_media.emoji.name == "party"
    assert poll.answers[1].poll_media.emoji.animated is True


@pytest.mark.asyncio
async def test_federated_rich_emoji_attestation_is_limited_to_actor_home() -> None:
    actor = SimpleNamespace(id=20, origin_domain="actor.example")
    destination = SimpleNamespace(id=30, origin_domain="guild.example")
    third_instance = Button(
        custom_id="spoof",
        emoji={"id": "123@third.example", "name": "party", "animated": False},
    )

    with pytest.raises(HTTPException) as raised:
        await resolve_rich_custom_emojis(
            cast(Any, EmojiSession(None)),
            cast(Any, actor),
            components=[ActionRow(components=[third_instance])],
            poll=None,
            default_domain="actor.example",
            target_guild=cast(Any, destination),
            target_permissions=Permission.SEND_MESSAGES | Permission.USE_EXTERNAL_EMOJIS,
            trusted_external_domain="actor.example",
        )

    assert raised.value.detail == {"code": "CUSTOM_EMOJI_NOT_FOUND"}


@pytest.mark.parametrize("roles", [None, []])
@pytest.mark.asyncio
async def test_removing_emoji_role_restrictions_records_the_change(
    monkeypatch: pytest.MonkeyPatch,
    roles: list[str] | None,
) -> None:
    emoji = SimpleNamespace(
        id=123,
        origin_domain="chat.example",
        guild_id=10,
        guild_domain="chat.example",
        name="party",
        animated=False,
        available=True,
        media_hash="a" * 64,
        creator_id=20,
        creator_domain="chat.example",
        updated_at=None,
    )
    guild = SimpleNamespace(
        id=10, origin_domain="chat.example", owner_id=20, owner_domain="chat.example"
    )
    actor = SimpleNamespace(id=20, origin_domain="chat.example")
    audits: list[tuple[tuple[object, ...], dict[str, object]]] = []
    role_reads = iter([["30@chat.example"], []])

    class Session:
        async def execute(self, _query: object) -> None:
            return None

        async def flush(self) -> None:
            return None

        async def refresh(
            self,
            value: object,
            *,
            attribute_names: tuple[str, ...],
        ) -> None:
            assert value is emoji
            assert attribute_names == ("updated_at",)
            emoji.updated_at = datetime.now(UTC)

        async def commit(self) -> None:
            return None

    async def get_emoji(*_args: object, **_kwargs: object) -> object:
        return emoji

    async def emoji_roles(*_args: object, **_kwargs: object) -> tuple[list[str], list[str]]:
        return next(role_reads), []

    async def no_op(*_args: object, **_kwargs: object) -> None:
        return None

    async def capture_audit(*args: object, **kwargs: object) -> None:
        audits.append((args, kwargs))

    monkeypatch.setattr(expressions, "_get_emoji", get_emoji)
    monkeypatch.setattr(expressions, "_emoji_roles", emoji_roles)
    monkeypatch.setattr(expressions, "add_audit_entry", capture_audit)
    monkeypatch.setattr(expressions, "queue_guild_mutation", no_op)
    monkeypatch.setattr(expressions, "wake_queued_guild_federation", no_op)

    await expressions._patch_emoji(
        cast(Any, Session()),
        cast(Any, SimpleNamespace()),
        cast(Any, SimpleNamespace(domain="chat.example")),
        cast(Any, guild),
        cast(Any, actor),
        emoji.id,
        EmojiUpdate(role_ids=roles),
        reason=None,
    )

    assert len(audits) == 1
    assert audits[0][0][4] == 61
    assert audits[0][1]["changes"] == [
        {
            "key": "roles",
            "old_value": ["30@chat.example"],
            "new_value": [],
        }
    ]


@pytest.mark.asyncio
async def test_emoji_role_restrictions_reject_canonical_alias_duplicates() -> None:
    with pytest.raises(HTTPException) as raised:
        await validate_emoji_roles(
            cast(Any, object()),
            "chat.example",
            cast(Any, SimpleNamespace(id=10, origin_domain="chat.example")),
            [EntityRef("30"), EntityRef("30@chat.example")],
            [],
        )
    assert raised.value.detail == {
        "code": "EMOJI_ROLE_DUPLICATE",
        "message": "Choose each emoji restriction role only once.",
    }


def test_expression_updates_reject_null_non_nullable_fields() -> None:
    with pytest.raises(ValueError, match="emoji name cannot be null"):
        EmojiUpdate.model_validate({"name": None})
    with pytest.raises(ValueError, match="sticker name cannot be null"):
        StickerUpdate.model_validate({"name": None})
    with pytest.raises(ValueError, match="sticker tags cannot be null"):
        StickerUpdate.model_validate({"tags": None})


def test_emoji_role_allow_deny_entitlement_rules() -> None:
    everyone = (10, "chat.example")
    member = (20, "chat.example")
    vip = (30, "chat.example")
    muted = (40, "chat.example")

    # Unrestricted: everyone (including roleless members) can use the emoji.
    assert emoji_roles_allow_member(
        guild_id=10,
        guild_domain="chat.example",
        member_role_refs=set(),
        allowed_role_refs=set(),
        denied_role_refs=set(),
    )

    # @everyone allowed, one role disabled: blocks members with that role, allows roleless & others.
    assert emoji_roles_allow_member(
        guild_id=10,
        guild_domain="chat.example",
        member_role_refs=set(),
        allowed_role_refs=set(),
        denied_role_refs={muted},
    )
    assert not emoji_roles_allow_member(
        guild_id=10,
        guild_domain="chat.example",
        member_role_refs={member, muted},
        allowed_role_refs=set(),
        denied_role_refs={muted},
    )

    # @everyone disabled, VIP allowed: allows VIP (even with Member), blocks roleless & Member-only.
    assert emoji_roles_allow_member(
        guild_id=10,
        guild_domain="chat.example",
        member_role_refs={member, vip},
        allowed_role_refs={vip},
        denied_role_refs={everyone},
    )
    assert not emoji_roles_allow_member(
        guild_id=10,
        guild_domain="chat.example",
        member_role_refs={member},
        allowed_role_refs={vip},
        denied_role_refs={everyone},
    )
    assert not emoji_roles_allow_member(
        guild_id=10,
        guild_domain="chat.example",
        member_role_refs={vip},
        allowed_role_refs=set(),
        denied_role_refs={everyone},
    )


@pytest.mark.asyncio
async def test_picker_and_message_authorization_agree_for_role_restrictions(
    postgres_schema,
) -> None:
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import AsyncSession

    from app.api.media import available_emojis

    for table in ("emojis", "guilds", "guild_members", "member_roles", "emoji_role_restrictions"):
        await postgres_schema.execute(
            text(f"CREATE TABLE {table} AS TABLE public.{table} WITH NO DATA")
        )
    await postgres_schema.execute(
        text("""
        INSERT INTO guilds (id, origin_domain, name, unavailable)
        VALUES (10, 'chat.example', 'Server', false)
    """)
    )
    await postgres_schema.execute(
        text("""
        INSERT INTO guild_members (guild_id, guild_domain, user_id, user_domain)
        VALUES (10, 'chat.example', 7, 'home.example'), (10, 'chat.example', 8, 'home.example')
    """)
    )
    await postgres_schema.execute(
        text("""
        INSERT INTO member_roles
            (guild_id, guild_domain, user_id, user_domain, role_id, role_domain)
        VALUES (10, 'chat.example', 7, 'home.example', 30, 'chat.example'),
               (10, 'chat.example', 8, 'elsewhere.example', 30, 'chat.example')
    """)
    )
    await postgres_schema.execute(
        text("""
        INSERT INTO emojis (id, origin_domain, guild_id, guild_domain, name, animated, available,
                            media_hash, creator_id, creator_domain)
        SELECT id, 'chat.example', 10, 'chat.example', 'party' || id, false, true,
               repeat('a',64), 7, 'home.example'
        FROM generate_series(21,24) AS id
    """)
    )
    await postgres_schema.execute(
        text("""
        INSERT INTO emoji_role_restrictions (emoji_id, emoji_domain, guild_id, guild_domain,
                                              role_id, role_domain, allowed)
        VALUES (21, 'chat.example', 10, 'chat.example', 30, 'chat.example', true),
               (22, 'chat.example', 10, 'chat.example', 30, 'chat.example', false),
               (23, 'chat.example', 10, 'chat.example', 10, 'chat.example', false)
    """)
    )
    async with AsyncSession(bind=postgres_schema) as session:
        for user_id, allowed in ((7, {21, 24}), (8, {22, 24})):
            actor = SimpleNamespace(id=user_id, origin_domain="home.example")
            visible = await available_emojis(SimpleNamespace(user=actor), session)
            assert {int(item["id"]) for item in visible} == allowed
            for emoji_id in range(21, 25):
                check = validate_custom_emoji_use(
                    session,
                    actor,
                    f"<:party{emoji_id}:{emoji_id}@chat.example>",
                    target_guild=None,
                    target_permissions=Permission.USE_EXTERNAL_EMOJIS,
                )
                if emoji_id in allowed:
                    await check
                else:
                    with pytest.raises(HTTPException) as denied:
                        await check
                    assert denied.value.detail["code"] == "CUSTOM_EMOJI_ROLE_REQUIRED"


@pytest.mark.asyncio
async def test_patch_emoji_disables_specific_role_and_enforces_changed_role_hierarchy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    emoji = SimpleNamespace(
        id=123,
        origin_domain="chat.example",
        guild_id=10,
        guild_domain="chat.example",
        name="kae",
        animated=False,
        available=True,
        media_hash="a" * 64,
        creator_id=20,
        creator_domain="chat.example",
        updated_at=None,
    )
    guild = SimpleNamespace(
        id=10,
        origin_domain="chat.example",
        owner_id=1,
        owner_domain="chat.example",
    )
    actor = SimpleNamespace(id=20, origin_domain="chat.example")
    added: list[Any] = []
    checked_hierarchy_roles: list[int] = []
    denied_reads = iter([[], ["40@chat.example"]])

    roles_by_id = {
        10: SimpleNamespace(id=10, origin_domain="chat.example", position=0),
        30: SimpleNamespace(id=30, origin_domain="chat.example", position=10),
        40: SimpleNamespace(id=40, origin_domain="chat.example", position=1),
    }

    class Session:
        async def execute(self, _query: object) -> None:
            return None

        async def scalars(self, _query: object) -> list[object]:
            return list(roles_by_id.values())

        def add(self, item: object) -> None:
            added.append(item)

        async def flush(self) -> None:
            return None

        async def refresh(
            self,
            value: object,
            *,
            attribute_names: tuple[str, ...],
        ) -> None:
            assert value is emoji
            assert attribute_names == ("updated_at",)
            emoji.updated_at = datetime.now(UTC)

        async def commit(self) -> None:
            return None

    async def get_emoji(*_args: object, **_kwargs: object) -> object:
        return emoji

    async def emoji_roles(*_args: object, **_kwargs: object) -> tuple[list[str], list[str]]:
        return [], next(denied_reads)

    async def check_manage_role(
        _session: object,
        _guild: object,
        _actor: object,
        role: Any,
    ) -> None:
        checked_hierarchy_roles.append(role.id)
        if role.id == 30:
            raise HTTPException(status_code=403, detail={"code": "ROLE_HIERARCHY"})

    async def no_op(*_args: object, **_kwargs: object) -> None:
        return None

    monkeypatch.setattr(expressions, "_get_emoji", get_emoji)
    monkeypatch.setattr(expressions, "_emoji_roles", emoji_roles)
    monkeypatch.setattr(expressions, "require_can_manage_role", check_manage_role)
    monkeypatch.setattr(expressions, "add_audit_entry", no_op)
    monkeypatch.setattr(expressions, "queue_guild_mutation", no_op)
    monkeypatch.setattr(expressions, "wake_queued_guild_federation", no_op)

    rendered = await expressions._patch_emoji(
        cast(Any, Session()),
        cast(Any, SimpleNamespace()),
        cast(Any, SimpleNamespace(domain="chat.example")),
        cast(Any, guild),
        cast(Any, actor),
        emoji.id,
        EmojiUpdate(role_ids=[], denied_role_ids=[EntityRef("40@chat.example")]),
        reason=None,
    )

    # Higher role 30 remained allowed before and after, so only changed role 40 was checked.
    assert checked_hierarchy_roles == [40]
    assert rendered["roles"] == []
    assert rendered["denied_roles"] == ["40@chat.example"]
    assert len(added) == 1
    assert added[0].allowed is False
    assert added[0].role_id == 40

    # An older client sending just its empty allow list must preserve existing denies.
    denied_reads = iter([["40@chat.example"], ["40@chat.example"]])
    await expressions._patch_emoji(
        cast(Any, Session()),
        cast(Any, SimpleNamespace()),
        cast(Any, SimpleNamespace(domain="chat.example")),
        cast(Any, guild),
        cast(Any, actor),
        emoji.id,
        EmojiUpdate(role_ids=[]),
        reason=None,
    )
    assert checked_hierarchy_roles == [40]

    # Attempting to disable higher role 30 fails hierarchy check.
    denied_reads = iter([["40@chat.example"]])
    with pytest.raises(HTTPException) as raised:
        await expressions._patch_emoji(
            cast(Any, Session()),
            cast(Any, SimpleNamespace()),
            cast(Any, SimpleNamespace(domain="chat.example")),
            cast(Any, guild),
            cast(Any, actor),
            emoji.id,
            EmojiUpdate(
                role_ids=[],
                denied_role_ids=[EntityRef("30@chat.example"), EntityRef("40@chat.example")],
            ),
            reason=None,
        )
    assert raised.value.status_code == 403
