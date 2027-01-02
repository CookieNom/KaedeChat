import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy.dialects import postgresql

from app.chat.guild_revision import federation_channel_state
from app.chat.schemas import ChannelUpdate, GuildUpdate
from app.core.permissions import Permission
from app.core.snowflake import EPOCH_MS, SEQUENCE_BITS, WORKER_BITS
from app.db.models import Channel, Guild
from app.federation import history as history_module
from app.federation.history import (
    HISTORY_CAPACITY_CODE,
    HISTORY_LIMIT_REACHED_CODE,
    HISTORY_TEMPORARILY_UNAVAILABLE_CODE,
    FederatedHistoryLimitExceeded,
    HistoryDeltaAdvanced,
    _ensure_history_identity,
    _merge_history_import_batch,
    _reconcile_history_delta,
    _validate_history_message,
    _validate_manifest,
    cleanup_history_transfers,
    effective_history_policy,
    ensure_history_export_capacity,
    history_channel_allowed,
    history_response_error,
    lock_history_export_capacity,
    unresolved_history_username,
)


def snowflake_at(value: datetime, sequence: int = 0) -> int:
    timestamp = int(value.timestamp() * 1000) - EPOCH_MS
    return (timestamp << (WORKER_BITS + SEQUENCE_BITS)) | sequence


def history_message_with_reaction(emoji: str) -> tuple[dict[str, object], int]:
    created_at = datetime.now(UTC)
    message_id = snowflake_at(created_at, 10)
    return (
        {
            "id": str(message_id),
            "origin_domain": "home.example",
            "channel_id": "30",
            "channel_domain": "home.example",
            "author_id": "20",
            "author_domain": "home.example",
            "content": "retained reaction",
            "message_type": 0,
            "flags": 0,
            "mention_user_refs": [],
            "attachments": [],
            "reactions": [
                {
                    "user_id": "20",
                    "user_domain": "home.example",
                    "emoji": emoji,
                    "created_at": created_at.isoformat(),
                }
            ],
            "pin": None,
            "created_at": created_at.isoformat(),
            "edited_at": None,
            "deleted_at": None,
            "history_author": {
                "id": "20",
                "origin_domain": "home.example",
                "username": "member",
                "display_name": None,
                "avatar_hash": None,
                "banner_hash": None,
                "bio": None,
                "custom_status": None,
                "profile_version": 1,
            },
        },
        message_id,
    )


def test_history_manifest_is_exact_and_channel_ordered() -> None:
    guild = SimpleNamespace(id=10, origin_domain="guild.example")
    user = SimpleNamespace(id=20, origin_domain="member.example")
    manifest: dict[str, object] = {
        "available": True,
        "export_id": "30",
        "guild_id": "10",
        "guild_domain": "guild.example",
        "requester_user": {"id": "20", "domain": "member.example"},
        "baseline_seq": "40",
        "requester_member_version": "2",
        "permission_generation": "3",
        "history_policy_generation": "4",
        "expires_at": (datetime.now(UTC) + timedelta(minutes=5)).isoformat(),
        "channels": [
            {"id": "50", "origin_domain": "guild.example", "upper_bound_id": "500"},
            {"id": "60", "origin_domain": "guild.example", "upper_bound_id": "600"},
        ],
    }

    assert _validate_manifest(manifest, guild, user)[-1] == [(50, 500), (60, 600)]
    with pytest.raises(ValueError):
        _validate_manifest(manifest | {"private": True}, guild, user)
    with pytest.raises(ValueError):
        _validate_manifest(
            manifest | {"channels": list(reversed(manifest["channels"]))},  # type: ignore[arg-type]
            guild,
            user,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("account_type", ["human", "bot"])
async def test_history_export_author_uses_strict_federation_profile_wire_shape(
    monkeypatch: pytest.MonkeyPatch,
    account_type: str,
) -> None:
    created_at = datetime.now(UTC)
    message_id = snowflake_at(created_at, 7)
    export = SimpleNamespace(id=40)
    parent = SimpleNamespace(id=10, origin_domain="home.example")
    requester = SimpleNamespace(id=20, origin_domain="member.example")
    grant = SimpleNamespace(upper_bound_id=message_id)
    child = SimpleNamespace(id=30, origin_domain="home.example", type=0)
    author = SimpleNamespace(
        id=21,
        origin_domain="home.example",
        account_type=account_type,
        username=f"{account_type}_author",
        display_name=None,
        avatar_hash=None,
        banner_hash=None,
        bio=None,
        custom_status=None,
        profile_version=3,
        e2ee_device_generation=4,
        profile_resolved=True,
    )
    message = SimpleNamespace(
        id=message_id,
        origin_domain="home.example",
        channel_id=30,
        channel_domain="home.example",
        author_id=21,
        author_domain="home.example",
        content="retained message",
        e2ee=None,
        embeds=[],
        components=[],
        sticker_items=[],
        application_id=None,
        application_domain=None,
        interaction_metadata=None,
        view_version=0,
        forwarded_message_id=None,
        forwarded_message_domain=None,
        forwarded_channel_id=None,
        forwarded_channel_domain=None,
        forward_snapshot=None,
        poll_result=None,
        encryption_policy_generation=0,
        encryption_epoch=None,
        message_type=0,
        tts=False,
        flags=0,
        client_nonce="history-author-wire",
        referenced_message_id=None,
        referenced_message_domain=None,
        message_reference=None,
        mention_user_refs=[],
        mention_role_refs=[],
        mention_everyone=False,
        webhook_id=None,
        webhook_domain=None,
        webhook_name=None,
        webhook_avatar_hash=None,
        webhook_avatar_url=None,
        published_at=None,
        edited_at=None,
        deleted_at=None,
        created_at=created_at,
    )
    session = AsyncMock()
    session.get.side_effect = [grant, child]
    session.scalars.side_effect = [[message], [author], [], [], [], []]
    monkeypatch.setattr(
        history_module,
        "_active_export",
        AsyncMock(return_value=(export, parent, requester)),
    )
    monkeypatch.setattr(
        history_module,
        "history_channel_allowed",
        AsyncMock(return_value=True),
    )
    monkeypatch.setattr(history_module, "poll_payloads_for_messages", AsyncMock(return_value={}))

    page = await history_module.history_export_page(
        session,
        SimpleNamespace(
            federation_history_page_messages=100,
            federation_history_page_bytes=512 * 1024,
        ),
        export.id,
        "member.example",
        child.id,
    )

    raw = page["messages"][0]
    profile = raw["history_author"]
    assert raw["author"] == profile
    assert profile["account_type"] == account_type
    assert profile["profile_version"] == 3
    assert profile["e2ee_device_generation"] == 4
    _validate_history_message(
        raw,
        guild_origin="home.example",
        guild_id=parent.id,
        channel_id=child.id,
        channel_type=child.type,
        after=0,
        upper_bound=message_id,
    )


def history_settings(**overrides: object) -> SimpleNamespace:
    values: dict[str, object] = {
        "domain": "replica.example",
        "federation_clock_skew_seconds": 300,
        "federation_history_page_bytes": 512 * 1024,
        "federation_history_max_pages": 100,
        "federation_history_max_messages": 1_000,
        "federation_history_max_bytes": 8 * 1024 * 1024,
        "federation_history_max_reactions": 1_000,
        "federation_history_merge_chunk_size": 100,
        "federation_history_max_active_exports_per_origin": 1_000,
        "federation_history_max_active_exports_total": 10_000,
        "federation_history_max_active_channel_grants_per_origin": 100_000,
        "federation_history_max_active_channel_grants_total": 1_000_000,
        "media_max_attachment_bytes": 15 * 1024 * 1024,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


@pytest.mark.asyncio
async def test_cleanup_rowcount_accounting_without_commit() -> None:
    session = AsyncMock()
    session.execute.side_effect = [
        SimpleNamespace(rowcount=3),
        SimpleNamespace(rowcount=4),
        SimpleNamespace(rowcount=2),
    ]

    assert await cleanup_history_transfers(
        session,
        now=datetime(2026, 8, 5, tzinfo=UTC),
    ) == {
        "history_exports": 3,
        "history_imports": 2,
        "history_staged_messages": 4,
    }
    assert session.execute.await_count == 3
    session.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_history_export_capacity_uses_global_then_origin_locks() -> None:
    session = AsyncMock()
    session.scalar.side_effect = [None, None]

    await lock_history_export_capacity(session, "remote.example")

    statements = [
        str(
            call.args[0].compile(
                dialect=postgresql.dialect(),
                compile_kwargs={"literal_binds": True},
            )
        )
        for call in session.scalar.await_args_list
    ]
    assert "kaede-history-export-global" in statements[0]
    assert "kaede-history-export-origin:remote.example" in statements[1]


@pytest.mark.asyncio
async def test_history_export_capacity_bounds_per_origin_channel_multiplication() -> None:
    session = AsyncMock()
    # total exports, origin exports, total channel grants, origin channel grants
    session.scalar.side_effect = [10, 2, 150, 95]
    configured = history_settings(
        federation_history_max_active_exports_per_origin=10,
        federation_history_max_active_exports_total=100,
        federation_history_max_active_channel_grants_per_origin=100,
        federation_history_max_active_channel_grants_total=1_000,
    )

    with pytest.raises(HTTPException) as raised:
        await ensure_history_export_capacity(
            session,
            configured,  # type: ignore[arg-type]
            "remote.example",
            6,
            datetime.now(UTC),
        )

    assert raised.value.status_code == 429
    assert raised.value.detail == {
        "code": "KAED_FED_HISTORY_CAPACITY",
        "retry_after_ms": 60_000,
    }


def guild(policy: str = "disabled") -> Guild:
    return Guild(
        id=10,
        origin_domain="home.example",
        name="History guild",
        owner_id=20,
        owner_domain="home.example",
        federated_history_policy=policy,
        history_policy_generation=1,
    )


def channel(policy: str = "inherit") -> Channel:
    return Channel(
        id=30,
        origin_domain="home.example",
        guild_id=10,
        guild_domain="home.example",
        type=0,
        name="general",
        created_floor_id=30,
        federated_history_policy=policy,
    )


def test_historical_follow_notice_survives_source_channel_rename() -> None:
    source = Channel(
        id=7,
        origin_domain="source.example",
        guild_id=3,
        guild_domain="source.example",
        type=5,
        name="renamed-after-follow",
    )

    history_module._validate_historical_channel_follow_source(
        source,
        source_channel_ref=(7, "source.example"),
        source_guild_ref=(3, "source.example"),
    )

    source.type = 0
    with pytest.raises(ValueError, match="does not match"):
        history_module._validate_historical_channel_follow_source(
            source,
            source_channel_ref=(7, "source.example"),
            source_guild_ref=(3, "source.example"),
        )


def test_history_policy_defaults_to_disabled_and_supports_channel_overrides() -> None:
    parent = guild()
    child = channel()
    assert effective_history_policy(parent, child) == "disabled"

    parent.federated_history_policy = "full_retained"
    child.federated_history_policy = "inherit"
    assert effective_history_policy(parent, child) == "full_retained"
    child.federated_history_policy = "disabled"
    assert effective_history_policy(parent, child) == "disabled"


@pytest.mark.asyncio
@pytest.mark.parametrize("channel_type", [0, 2, 5, 10, 11, 12, 13])
async def test_history_accepts_every_message_capable_guild_channel(
    monkeypatch: pytest.MonkeyPatch,
    channel_type: int,
) -> None:
    parent = guild("full_retained")
    child = channel()
    child.type = channel_type
    monkeypatch.setattr(
        history_module,
        "calculate_permissions",
        AsyncMock(
            return_value=(
                int(Permission.VIEW_CHANNEL | Permission.READ_MESSAGE_HISTORY),
                object(),
            )
        ),
    )

    assert await history_channel_allowed(AsyncMock(), parent, object(), child) is True


@pytest.mark.asyncio
@pytest.mark.parametrize("channel_type", [1, 3, 4, 15, 17])
async def test_history_rejects_non_message_guild_channels(
    channel_type: int,
) -> None:
    parent = guild("full_retained")
    child = channel()
    child.type = channel_type

    assert await history_channel_allowed(AsyncMock(), parent, object(), child) is False


def test_new_channel_federation_state_materializes_pre_flush_defaults() -> None:
    new_channel = Channel(
        id=31,
        origin_domain="home.example",
        guild_id=10,
        guild_domain="home.example",
        type=0,
        name="new-channel",
        position=1,
        rate_limit_per_user=0,
        created_floor_id=31,
    )

    state = federation_channel_state(new_channel)

    assert state["federated_history_policy"] == "inherit"
    assert state["flags"] == "0"
    assert state["available_tags"] == []
    assert state["applied_tag_ids"] == []
    assert state["e2ee_required"] is False


def test_history_policy_schemas_reject_unknown_and_explicit_null_values() -> None:
    assert GuildUpdate(federated_history_policy="full_retained").federated_history_policy == (
        "full_retained"
    )
    assert ChannelUpdate(federated_history_policy="inherit").federated_history_policy == "inherit"
    with pytest.raises(ValidationError):
        GuildUpdate(federated_history_policy=None)
    with pytest.raises(ValidationError):
        ChannelUpdate(federated_history_policy="public")  # type: ignore[arg-type]


def test_history_placeholder_handles_use_entropy_without_identity_inputs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    entropy = iter(["a" * 24, "b" * 24, "a" * 24])
    monkeypatch.setattr("app.federation.replication.secrets.token_hex", lambda _size: next(entropy))
    first = unresolved_history_username(1234, "remote.example")
    second = unresolved_history_username(1234, "remote.example")
    same_entropy_other_identity = unresolved_history_username(5678, "other.example")
    assert first != second
    assert first == same_entropy_other_identity
    assert "1234" not in first
    assert first.startswith("history_")
    assert 0 < len(first) <= 32
    assert first.removeprefix("history_").isalnum()


def test_history_message_validation_binds_author_channel_and_range() -> None:
    created_at = datetime.now(UTC)
    message_snowflake = snowflake_at(created_at, 10)
    raw = {
        "id": str(message_snowflake),
        "origin_domain": "home.example",
        "channel_id": "30",
        "channel_domain": "home.example",
        "author_id": "20",
        "author_domain": "home.example",
        "content": "retained message",
        "message_type": 0,
        "flags": 0,
        "mention_user_refs": [],
        "attachments": [],
        "reactions": [],
        "pin": None,
        "created_at": created_at.isoformat(),
        "edited_at": None,
        "deleted_at": None,
        "history_author": {
            "id": "20",
            "origin_domain": "home.example",
            "username": "member",
            "display_name": None,
            "avatar_hash": None,
            "banner_hash": None,
            "bio": None,
            "custom_status": None,
            "profile_version": 1,
        },
    }
    message_id, validated = _validate_history_message(
        raw,
        guild_origin="home.example",
        channel_id=30,
        after=0,
        upper_bound=message_snowflake,
    )
    assert message_id == message_snowflake
    assert validated["content"] == "retained message"

    with pytest.raises(ValueError, match="outside its granted range"):
        _validate_history_message(
            {**raw, "id": str(message_snowflake + 1)},
            guild_origin="home.example",
            channel_id=30,
            after=0,
            upper_bound=message_snowflake,
        )
    with pytest.raises(ValueError, match="profile does not match"):
        _validate_history_message(
            {**raw, "author_id": "21"},
            guild_origin="home.example",
            channel_id=30,
            after=0,
            upper_bound=message_snowflake,
        )

    with pytest.raises(ValueError, match="snowflake timestamp does not match"):
        _validate_history_message(
            {**raw, "created_at": datetime(2026, 1, 1, tzinfo=UTC).isoformat()},
            guild_origin="home.example",
            channel_id=30,
            after=0,
            upper_bound=message_snowflake,
        )

    for change in ({"channel_id": "31"}, {"channel_domain": "other.example"}):
        with pytest.raises(ValueError, match="wrong channel"):
            _validate_history_message(
                {**raw, **change},
                guild_origin="home.example",
                channel_id=30,
                after=0,
                upper_bound=message_snowflake,
            )


@pytest.mark.parametrize(
    "emoji",
    [
        "lantern",
        "🏮🔥",
        "\ufe0f",
    ],
)
def test_history_message_rejects_invalid_reaction_emoji(emoji: str) -> None:
    raw, message_id = history_message_with_reaction(emoji)

    with pytest.raises(ValueError, match="historical reaction emoji is invalid"):
        _validate_history_message(
            raw,
            guild_origin="home.example",
            channel_id=30,
            after=0,
            upper_bound=message_id,
        )


@pytest.mark.parametrize(
    ("emoji", "canonical"),
    [
        ("🏮", "🏮"),
        ("❤️", "❤"),
        (
            "<:lantern:75512661369970689@HOME.EXAMPLE.>",
            "<:lantern:75512661369970689@home.example>",
        ),
    ],
)
def test_history_message_canonicalizes_reaction_emoji(
    emoji: str,
    canonical: str,
) -> None:
    raw, message_id = history_message_with_reaction(emoji)

    _, validated = _validate_history_message(
        raw,
        guild_origin="home.example",
        channel_id=30,
        after=0,
        upper_bound=message_id,
    )

    assert validated["reactions"][0]["emoji"] == canonical
    assert raw["reactions"][0]["emoji"] == emoji


def test_history_message_merges_canonical_reaction_alias_collisions() -> None:
    raw, message_id = history_message_with_reaction("❤️")
    first = raw["reactions"][0]
    later = datetime.fromisoformat(str(first["created_at"])) + timedelta(milliseconds=1)
    raw["reactions"].append(
        {
            **first,
            "emoji": "❤",
            "created_at": later.isoformat(),
        }
    )

    _, validated = _validate_history_message(
        raw,
        guild_origin="home.example",
        channel_id=30,
        after=0,
        upper_bound=message_id,
        timestamp_upper_bound_ms=int(later.timestamp() * 1000),
    )

    assert validated["reactions"] == [{**first, "emoji": "❤"}]


@pytest.mark.asyncio
async def test_history_delta_checks_continuity_before_filtering(monkeypatch):
    parent = guild()
    parent.next_event_seq = 14
    export = SimpleNamespace(id=40, baseline_seq=10)
    monkeypatch.setattr(
        history_module, "_active_export", AsyncMock(return_value=(export, parent, object()))
    )

    async def delta(*sequences: int):
        # Structural events advance the export cursor without disclosing messages.
        rows = [SimpleNamespace(seq=seq, envelope={"type": "guild.update"}) for seq in sequences]
        session = AsyncMock()
        session.scalars.side_effect = [[], rows]
        return await history_module.history_export_delta(session, 40, "peer.example", 10)

    assert await delta(11, 12, 13) == {
        "events": [],
        "cursor_seq": "13",
        "latest_seq": "13",
        "complete": True,
    }
    for missing in ((), (12, 13), (11, 13), (11, 12)):
        with pytest.raises(HTTPException) as exc:
            await delta(*missing)
        assert exc.value.status_code == 410


@pytest.mark.asyncio
async def test_history_delta_rejects_invalid_reaction_before_noop() -> None:
    staged = SimpleNamespace(payload={"reactions": []})
    session = AsyncMock()
    session.get.return_value = staged

    with pytest.raises(ValueError, match="historical reaction emoji is invalid"):
        await history_module._apply_history_delta_event(
            session,
            history_settings(),  # type: ignore[arg-type]
            SimpleNamespace(export_id=7, export_domain="home.example"),  # type: ignore[arg-type]
            {
                "type": "guild.reaction.remove",
                "ts": int(datetime.now(UTC).timestamp() * 1000),
                "content": {
                    "message": {"id": "30", "origin_domain": "home.example"},
                    "user": {"id": "20", "origin_domain": "home.example"},
                    "emoji": "🏮🔥",
                },
            },
        )

    assert staged.payload == {"reactions": []}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("emoji", "canonical"),
    [
        ("❤️", "❤"),
        (
            "<:lantern:75512661369970689@HOME.EXAMPLE.>",
            "<:lantern:75512661369970689@home.example>",
        ),
    ],
)
async def test_history_delta_canonicalizes_reaction_before_staging(
    monkeypatch: pytest.MonkeyPatch,
    emoji: str,
    canonical: str,
) -> None:
    staged = SimpleNamespace(payload={"reactions": []})
    session = AsyncMock()
    session.get.return_value = staged
    revalidate = AsyncMock(return_value=staged.payload)
    monkeypatch.setattr(history_module, "_revalidate_staged_history_message", revalidate)

    await history_module._apply_history_delta_event(
        session,
        history_settings(),  # type: ignore[arg-type]
        SimpleNamespace(export_id=7, export_domain="home.example"),  # type: ignore[arg-type]
        {
            "type": "guild.reaction.add",
            "ts": int(datetime.now(UTC).timestamp() * 1000),
            "content": {
                "message": {"id": "30", "origin_domain": "home.example"},
                "user": {"id": "20", "origin_domain": "home.example"},
                "emoji": emoji,
            },
        },
    )

    assert staged.payload["reactions"][0]["emoji"] == canonical
    revalidate.assert_awaited_once()


@pytest.mark.asyncio
async def test_history_delta_removes_a_legacy_alias_from_staged_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    staged = SimpleNamespace(
        payload={
            "reactions": [
                {
                    "user_id": "20",
                    "user_domain": "home.example",
                    "emoji": "❤️",
                    "created_at": datetime.now(UTC).isoformat(),
                }
            ]
        }
    )
    session = AsyncMock()
    session.get.return_value = staged
    revalidate = AsyncMock(return_value=staged.payload)
    monkeypatch.setattr(history_module, "_revalidate_staged_history_message", revalidate)

    await history_module._apply_history_delta_event(
        session,
        history_settings(),  # type: ignore[arg-type]
        SimpleNamespace(export_id=7, export_domain="home.example"),  # type: ignore[arg-type]
        {
            "type": "guild.reaction.remove",
            "ts": int(datetime.now(UTC).timestamp() * 1000),
            "content": {
                "message": {"id": "30", "origin_domain": "home.example"},
                "user": {"id": "20", "origin_domain": "home.example"},
                "emoji": "❤",
            },
        },
    )

    assert staged.payload["reactions"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("emoji", "remaining"),
    [
        (None, []),
        (
            "❤",
            [
                {
                    "user_id": "21",
                    "user_domain": "home.example",
                    "emoji": "🔥",
                }
            ],
        ),
    ],
)
async def test_history_delta_applies_aggregate_reaction_clear(
    monkeypatch: pytest.MonkeyPatch,
    emoji: str | None,
    remaining: list[dict[str, str]],
) -> None:
    staged = SimpleNamespace(
        payload={
            "reactions": [
                {
                    "user_id": "20",
                    "user_domain": "home.example",
                    "emoji": "❤️",
                },
                {
                    "user_id": "21",
                    "user_domain": "home.example",
                    "emoji": "🔥",
                },
            ]
        }
    )
    session = AsyncMock()
    session.get.return_value = staged
    revalidate = AsyncMock(return_value=staged.payload)
    monkeypatch.setattr(history_module, "_revalidate_staged_history_message", revalidate)
    content: dict[str, object] = {
        "message": {"id": "30", "origin_domain": "home.example"},
    }
    if emoji is not None:
        content["emoji"] = emoji

    await history_module._apply_history_delta_event(
        session,
        history_settings(),  # type: ignore[arg-type]
        SimpleNamespace(export_id=7, export_domain="home.example"),  # type: ignore[arg-type]
        {
            "type": "guild.reaction.clear",
            "ts": int(datetime.now(UTC).timestamp() * 1000),
            "content": content,
        },
    )

    assert staged.payload["reactions"] == remaining
    revalidate.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mutation",
    [
        "message.update",
        "message.delete",
        "message.bulk_delete",
        "message.purge",
        "poll.vote.add",
        "poll.vote.remove",
        "poll.finalize",
        "pin.add",
        "pin.remove",
    ],
)
async def test_history_delta_applies_message_poll_and_pin_mutations(
    monkeypatch: pytest.MonkeyPatch, mutation: str
) -> None:
    timestamp = datetime(2026, 8, 1, tzinfo=UTC)
    stamp = timestamp.isoformat()
    vote = {"answer_id": 1, "user_id": "20", "user_domain": "home.example", "created_at": stamp}
    first = SimpleNamespace(
        payload={
            "content": "original",
            "author_id": "20",
            "author_domain": "home.example",
            "created_at": stamp,
            "poll_votes": [] if mutation == "poll.vote.add" else [vote],
            "poll": {"results": {"is_finalized": False}},
            "pin": {"pinned_by_id": "old"},
        }
    )
    second = SimpleNamespace(
        payload={"author_id": "21", "author_domain": "home.example", "created_at": stamp}
    )
    session = AsyncMock()
    session.get.side_effect = [first, second]
    session.scalars.return_value = [first, second]

    async def revalidate(_session, _settings, _import, staged, **_kwargs):
        return staged.payload

    monkeypatch.setattr(
        history_module, "_revalidate_staged_history_message", AsyncMock(side_effect=revalidate)
    )
    content = {
        "message": {"id": "30", "origin_domain": "home.example"},
        "messages": [
            {"id": "30", "origin_domain": "home.example"},
            {"id": "31", "origin_domain": "member.example"},
        ],
        "user": {"id": "20", "origin_domain": "home.example"},
        "answer_id": 1,
        "author": {"id": "20", "origin_domain": "home.example"},
        "created_after": stamp,
        "deleted_at": stamp,
        "finalized_at": stamp,
    }
    if mutation == "message.update":
        content["message"]["content"] = "edited"
    await history_module._apply_history_delta_event(
        session,
        history_settings(),
        SimpleNamespace(export_id=7, export_domain="home.example"),
        {
            "type": "guild." + mutation,
            "ts": int(timestamp.timestamp() * 1000),
            "content": content,
            "actor": {"id": "20", "origin_domain": "home.example"},
        },
    )
    if mutation in {"message.delete", "message.purge", "message.bulk_delete"}:
        assert [call.args[0] for call in session.delete.await_args_list] == (
            [first, second] if mutation == "message.bulk_delete" else [first]
        )
    else:
        session.delete.assert_not_awaited()
        if mutation == "message.update":
            assert first.payload["content"] == "edited"
        elif mutation.startswith("poll.vote."):
            assert first.payload["poll_votes"] == ([vote] if mutation == "poll.vote.add" else [])
        elif mutation == "poll.finalize":
            assert first.payload["poll"] == {
                "results": {"is_finalized": True},
                "finalized_at": stamp,
            }
        else:
            assert first.payload["pin"] == (
                {"pinned_by_id": "20", "pinned_by_domain": "home.example", "pinned_at": stamp}
                if mutation == "pin.add"
                else None
            )


def test_encrypted_history_operation_matches_the_message_projection() -> None:
    created_at = datetime.now(UTC)
    message_id = snowflake_at(created_at, 12)
    raw = {
        "id": str(message_id),
        "origin_domain": "home.example",
        "channel_id": "30",
        "channel_domain": "home.example",
        "author_id": "20",
        "author_domain": "home.example",
        "content": None,
        "e2ee": {
            "version": 2,
            "protocol": "mls10",
            "suite": "MLS_128_DHKEMX25519_AES128GCM_SHA256_Ed25519",
            "group_id": "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA",
            "policy_generation": "1",
            "epoch": "1",
            "sender_device_id": "ked_AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA",
            "operation": "create",
            "ciphertext": "AQ",
        },
        "message_type": 0,
        "flags": 0,
        "mention_user_refs": [],
        "attachments": [],
        "reactions": [],
        "pin": None,
        "created_at": created_at.isoformat(),
        "edited_at": None,
        "deleted_at": None,
        "history_author": {
            "id": "20",
            "origin_domain": "home.example",
            "username": "member",
            "display_name": None,
            "avatar_hash": None,
            "banner_hash": None,
            "bio": None,
            "custom_status": None,
            "profile_version": 1,
        },
    }
    _validate_history_message(
        raw,
        guild_origin="home.example",
        channel_id=30,
        after=0,
        upper_bound=message_id,
    )

    message_ref = f"{message_id}@home.example"
    edited = {
        **raw,
        "edited_at": (created_at + timedelta(microseconds=1)).isoformat(),
        "e2ee": {**raw["e2ee"], "operation": "edit", "target_message": message_ref},
    }
    _validate_history_message(
        edited,
        guild_origin="home.example",
        channel_id=30,
        after=0,
        upper_bound=message_id,
    )

    invalid = [
        {**raw, "e2ee": {**raw["e2ee"], "target_message": None}},
        {**raw, "e2ee": {**raw["e2ee"], "operation": "welcome"}},
        {**edited, "e2ee": raw["e2ee"]},
        {
            **edited,
            "e2ee": {
                **edited["e2ee"],
                "target_message": f"{message_id + 1}@home.example",
            },
        },
    ]
    for candidate in invalid:
        with pytest.raises(ValueError, match="MLS (create|edit)"):
            _validate_history_message(
                candidate,
                guild_origin="home.example",
                channel_id=30,
                after=0,
                upper_bound=message_id,
            )


def test_history_attachment_metadata_uses_bounded_remote_media_shape() -> None:
    created_at = datetime.now(UTC)
    message_id = snowflake_at(created_at, 10)
    attachment_id = snowflake_at(created_at, 11)
    attachment = {
        "id": str(attachment_id),
        "origin_domain": "home.example",
        "filename": "image.png",
        "content_type": "image/png",
        "size": 1024,
        "width": 20,
        "height": 10,
        "blurhash": "LEHV6nWB2yk8pyo0adR*.7kCMdnj",
        "variants": {
            "thumbnail_128": {
                "content_type": "image/webp",
                "size": 512,
                "width": 20,
                "height": 10,
            },
            "unregistered": {"arbitrary": "metadata"},
        },
    }
    raw = {
        "id": str(message_id),
        "origin_domain": "home.example",
        "channel_id": "30",
        "channel_domain": "home.example",
        "author_id": "20",
        "author_domain": "home.example",
        "content": "image",
        "message_type": 0,
        "flags": 0,
        "mention_user_refs": [],
        "attachments": [attachment],
        "reactions": [],
        "pin": None,
        "created_at": created_at.isoformat(),
        "edited_at": None,
        "deleted_at": None,
        "history_author": {
            "id": "20",
            "origin_domain": "home.example",
            "username": "member",
            "display_name": None,
            "avatar_hash": None,
            "banner_hash": None,
            "bio": None,
            "custom_status": None,
            "profile_version": 1,
        },
    }

    _parsed, validated = _validate_history_message(
        raw,
        guild_origin="home.example",
        channel_id=30,
        after=0,
        upper_bound=message_id,
    )
    assert set(validated["attachments"][0]["variants"]) == {"thumbnail_128"}

    with pytest.raises(ValueError, match="dimensions"):
        _validate_history_message(
            {**raw, "attachments": [{**attachment, "width": True}]},
            guild_origin="home.example",
            channel_id=30,
            after=0,
            upper_bound=message_id,
        )
    with pytest.raises(ValueError, match="dimensions"):
        _validate_history_message(
            {**raw, "attachments": [{**attachment, "width": 100_000, "height": 100_000}]},
            guild_origin="home.example",
            channel_id=30,
            after=0,
            upper_bound=message_id,
        )
    with pytest.raises(ValueError, match="blurhash"):
        _validate_history_message(
            {**raw, "attachments": [{**attachment, "blurhash": "x" * 129}]},
            guild_origin="home.example",
            channel_id=30,
            after=0,
            upper_bound=message_id,
        )


def test_recent_first_history_validation_requires_strict_descending_pages() -> None:
    created_at = datetime.now(UTC)
    newest_id = snowflake_at(created_at, 100)
    older_id = snowflake_at(created_at, 50)
    upper_bound = snowflake_at(created_at, 200)
    raw = {
        "id": str(newest_id),
        "origin_domain": "home.example",
        "channel_id": "30",
        "channel_domain": "home.example",
        "author_id": "20",
        "author_domain": "home.example",
        "content": "newest retained message",
        "e2ee": None,
        "message_type": 0,
        "flags": 0,
        "mention_user_refs": [],
        "attachments": [],
        "reactions": [],
        "pin": None,
        "created_at": created_at.isoformat(),
        "edited_at": None,
        "deleted_at": None,
        "history_author": {
            "id": "20",
            "origin_domain": "home.example",
            "username": "member",
            "display_name": None,
            "avatar_hash": None,
            "banner_hash": None,
            "bio": None,
            "custom_status": None,
            "profile_version": 1,
        },
    }
    message_id, _validated = _validate_history_message(
        raw,
        guild_origin="home.example",
        channel_id=30,
        after=0,
        upper_bound=upper_bound,
        before=upper_bound,
    )
    assert message_id == newest_id
    next_id, _validated = _validate_history_message(
        {**raw, "id": str(older_id)},
        guild_origin="home.example",
        channel_id=30,
        after=0,
        upper_bound=upper_bound,
        before=upper_bound,
        previous_id=newest_id,
    )
    assert next_id == older_id
    with pytest.raises(ValueError, match="outside its granted range"):
        _validate_history_message(
            {**raw, "id": str(newest_id + 1)},
            guild_origin="home.example",
            channel_id=30,
            after=0,
            upper_bound=upper_bound,
            before=upper_bound,
            previous_id=newest_id,
        )


@pytest.mark.asyncio
async def test_history_identity_never_materializes_an_unknown_third_party() -> None:
    session = AsyncMock()
    session.get.return_value = None

    with pytest.raises(ValueError, match="unresolved third-party identity"):
        await _ensure_history_identity(
            session,
            history_settings(),  # type: ignore[arg-type]
            42,
            "third.example",
            authority_origin="guild-home.example",
        )

    session.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_history_identity_does_not_fallback_after_profile_resolution_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = AsyncMock()
    session.get.return_value = None
    resolver = AsyncMock(side_effect=ValueError("profile is not authoritative"))
    monkeypatch.setattr(history_module, "resolve_delegated_profile", resolver)
    profile = history_module.RemoteUserProfile.model_validate(
        {
            "id": "42",
            "origin_domain": "third.example",
            "username": "member",
            "profile_version": 1,
        }
    )

    with pytest.raises(ValueError, match="not authoritative"):
        await _ensure_history_identity(
            session,
            history_settings(),  # type: ignore[arg-type]
            42,
            "third.example",
            profile=profile,
            authority_origin="guild-home.example",
        )

    session.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_history_delta_rejects_an_expired_deadline_before_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    request = AsyncMock()
    monkeypatch.setattr(history_module, "signed_request", request)
    history_import = SimpleNamespace(
        export_id=7,
        remote_export_id=None,
        export_domain="home.example",
        pages_downloaded=0,
        messages_downloaded=0,
        bytes_downloaded=0,
        reactions_downloaded=0,
    )

    session = AsyncMock()
    session.scalar.return_value = 0
    with pytest.raises(FederatedHistoryLimitExceeded) as raised:
        await _reconcile_history_delta(
            session,
            history_settings(),  # type: ignore[arg-type]
            SimpleNamespace(id=1, origin_domain="home.example"),  # type: ignore[arg-type]
            history_import,  # type: ignore[arg-type]
            10,
            deadline=time.monotonic() - 1,
        )
    assert raised.value.code == HISTORY_LIMIT_REACHED_CODE
    assert raised.value.resource == "duration"
    assert not raised.value.retryable

    request.assert_not_awaited()


@pytest.mark.asyncio
async def test_history_delta_rejects_nonadvancing_cursor_and_budget_overflow(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    request = AsyncMock(
        return_value=httpx.Response(
            200,
            json={
                "events": [],
                "cursor_seq": "10",
                "latest_seq": "11",
                "complete": False,
            },
        )
    )
    monkeypatch.setattr(history_module, "signed_request", request)
    monkeypatch.setattr(
        history_module,
        "_lock_live_history_import",
        AsyncMock(side_effect=lambda _session, _settings, guild, item: (guild, item)),
    )
    session = AsyncMock()
    session.scalar.return_value = 0
    history_import = SimpleNamespace(
        export_id=7,
        remote_export_id=None,
        export_domain="home.example",
        pages_downloaded=0,
        messages_downloaded=0,
        bytes_downloaded=0,
        reactions_downloaded=0,
    )
    with pytest.raises(ValueError, match="did not advance"):
        await _reconcile_history_delta(
            session,
            history_settings(),  # type: ignore[arg-type]
            SimpleNamespace(id=1, origin_domain="home.example"),  # type: ignore[arg-type]
            history_import,  # type: ignore[arg-type]
            10,
            deadline=time.monotonic() + 30,
        )

    request.return_value = httpx.Response(
        200,
        json={
            "events": [{"type": "guild.message.update"}],
            "cursor_seq": "11",
            "latest_seq": "11",
            "complete": True,
        },
    )
    history_import.messages_downloaded = 1
    with pytest.raises(FederatedHistoryLimitExceeded) as raised:
        await _reconcile_history_delta(
            session,
            history_settings(federation_history_max_messages=1),  # type: ignore[arg-type]
            SimpleNamespace(id=1, origin_domain="home.example"),  # type: ignore[arg-type]
            history_import,  # type: ignore[arg-type]
            10,
            deadline=time.monotonic() + 30,
        )
    assert raised.value.resource == "messages"


@pytest.mark.asyncio
async def test_history_delta_request_cap_is_persistent_across_resume(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    request = AsyncMock()
    monkeypatch.setattr(history_module, "signed_request", request)
    session = AsyncMock()
    # No channel-page work means all persisted pages were delta requests.
    session.scalar.return_value = 0
    history_import = SimpleNamespace(
        export_id=7,
        remote_export_id=None,
        export_domain="home.example",
        pages_downloaded=history_module.HISTORY_DELTA_MAX_REQUESTS,
        messages_downloaded=0,
        bytes_downloaded=0,
        reactions_downloaded=0,
    )

    with pytest.raises(FederatedHistoryLimitExceeded) as raised:
        await _reconcile_history_delta(
            session,
            history_settings(
                federation_history_max_pages=history_module.HISTORY_DELTA_MAX_REQUESTS + 100
            ),  # type: ignore[arg-type]
            SimpleNamespace(id=1, origin_domain="home.example"),  # type: ignore[arg-type]
            history_import,  # type: ignore[arg-type]
            10,
            deadline=time.monotonic() + 30,
        )
    assert raised.value.resource == "delta_requests"

    request.assert_not_awaited()


def test_history_response_error_preserves_safe_capacity_retry_after() -> None:
    response = httpx.Response(
        429,
        headers={"Retry-After": "60"},
        json={
            "detail": {
                "code": "KAED_FED_HISTORY_CAPACITY",
                "retry_after_ms": 75_000,
                "message": "untrusted authority diagnostic",
            }
        },
    )

    error = history_response_error(response)

    assert error.code == HISTORY_CAPACITY_CODE
    assert error.retryable
    assert error.retry_after_ms == 75_000
    assert error.dispatch_payload() == {
        "code": HISTORY_CAPACITY_CODE,
        "retryable": True,
        "retry_after_ms": 75_000,
    }
    assert "untrusted" not in str(error)


def test_history_response_error_classifies_transient_and_terminal_responses() -> None:
    transient = history_response_error(
        httpx.Response(503, headers={"Retry-After": "2"}, content=b"busy")
    )
    terminal = history_response_error(httpx.Response(403, content=b"private details"))

    assert transient.code == HISTORY_TEMPORARILY_UNAVAILABLE_CODE
    assert transient.retryable
    assert transient.retry_after_ms == 2_000
    assert not terminal.retryable
    assert "private details" not in str(terminal)


@pytest.mark.asyncio
async def test_history_merge_batch_fences_live_events_after_delta(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = AsyncMock()
    session.scalar.return_value = SimpleNamespace(last_event_seq=12)
    monkeypatch.setattr(
        history_module,
        "_lock_live_history_import",
        AsyncMock(side_effect=lambda _session, _settings, guild, item: (guild, item)),
    )

    with pytest.raises(HistoryDeltaAdvanced) as raised:
        await _merge_history_import_batch(
            session,
            history_settings(),  # type: ignore[arg-type]
            SimpleNamespace(id=1, origin_domain="home.example"),  # type: ignore[arg-type]
            SimpleNamespace(export_id=7, export_domain="home.example"),  # type: ignore[arg-type]
            reconciled_seq=11,
            tombstone_delivery_wakes=set(),
        )

    assert raised.value.required_seq == 12


@pytest.mark.asyncio
@pytest.mark.parametrize("recent_first", [False, True])
async def test_history_page_cursor_survives_staged_cache_eviction(monkeypatch, recent_first):
    import time

    from app.db.models import Channel

    guild = SimpleNamespace(id=1, origin_domain="home.example", replica_evicted_through_id=95)
    history_import = SimpleNamespace(
        export_id=7,
        remote_export_id=None,
        export_domain="home.example",
        pages_downloaded=0,
        messages_downloaded=0,
        bytes_downloaded=0,
        reactions_downloaded=0,
    )
    state = SimpleNamespace(
        upper_bound_id=200,
        next_before_id=200,
        next_after_id=0,
        complete=False,
        pages_downloaded=0,
        messages_downloaded=0,
        bytes_downloaded=0,
    )
    channel = SimpleNamespace(unavailable=False, type=0)
    session = AsyncMock()
    session.get.side_effect = lambda model, *a, **kw: channel if model is Channel else state
    monkeypatch.setattr(
        history_module,
        "_lock_live_history_import",
        AsyncMock(side_effect=lambda *a: (guild, history_import)),
    )
    queries = []

    async def request(*args, **kwargs):
        assert 0 < kwargs["request_timeout"] <= 10
        assert kwargs["max_response_bytes"] == 512 * 1024 - history_import.bytes_downloaded
        queries.append(kwargs["query"])
        complete = len(queries) > 1
        payload = {
            "export_id": "7",
            "channel_id": "10",
            "channel_domain": "home.example",
            "upper_bound_id": "200",
            "messages": [{"id": 101 if complete else 100}],
            "page_bytes": 10,
            "order": "recent_first" if recent_first else "oldest_first",
            "complete": complete,
            "next_before": "99" if recent_first and not complete else None,
            "next_after": "100" if not recent_first and not complete else None,
        }
        return SimpleNamespace(status_code=200, content=b"page", payload=payload)

    async def admit(*args):
        # The current page no longer exists in staging after quota admission.
        guild.replica_evicted_through_id = 100

    monkeypatch.setattr(history_module, "signed_request", request)
    monkeypatch.setattr(
        history_module, "decode_federation_response_json", lambda response: response.payload
    )
    monkeypatch.setattr(
        history_module, "_validate_history_message", lambda raw, **kw: (raw["id"], raw)
    )
    monkeypatch.setattr(history_module, "admit_replica_storage", admit)
    await history_module._stage_history_pages(
        session,
        history_settings(
            federation_history_page_messages=100,
            federation_history_max_bytes=512 * 1024,
            media_max_attachment_bytes=1024,
        ),
        guild,
        history_import,
        [(10, 200)],
        recent_first=recent_first,
        deadline=time.monotonic() + 10,
    )
    assert state.complete
    assert queries == ([{"before": "200"}] if recent_first else [{"after": "95"}, {"after": "100"}])
    assert state.next_after_id == (0 if recent_first else 101)


@pytest.mark.parametrize("direction,delta", [("before", 1), ("after", -1), ("around", 0)])
def test_interactive_page_binds_request_range_and_encryption(direction, delta):
    from dataclasses import replace

    from app.federation.guild_pages import Page, validate_page

    from .test_settings import settings

    raw, mid = history_message_with_reaction("🔥")
    page = Page(42, 30, "home.example", 7, "reader.example", direction, mid + delta, 2, "n" * 32)
    channel = Channel(
        type=0, created_floor_id=1, encryption_mode="plaintext", encryption_policy_generation=0
    )
    response = {"request": page.binding(), "messages": [raw]}
    raw["attachments"] = [
        {
            "id": "40",
            "origin_domain": "home.example",
            "filename": "pixel.png",
            "content_type": "image/png",
            "size": 68,
            "width": 1,
            "height": 1,
            "scan_status": "clean",
            "encryption_mode": "plaintext",
            "history_media_url": "https://untrusted.example/object",
        }
    ]
    result = validate_page(response, page, channel, settings())
    assert [item["id"] for item in result] == [str(mid)]
    assert "history_author" not in result[0]
    assert result[0]["history_transient"] is True
    path = result[0]["attachments"][0]["history_media_url"]
    assert path.startswith(
        f"/api/v1/channels/30@home.example/history-media/{mid}@home.example/40@home.example/original?"
    )

    for change in ({"actor_id": 8}, {"nonce": "m" * 32}, {"channel_id": 31}, {"cursor": mid + 2}):
        with pytest.raises(ValueError):
            validate_page(response, replace(page, **change), channel, settings())
    for messages in (
        [raw, raw],
        [raw | {"channel_id": "31"}],
        [raw | {"deleted_at": raw["created_at"]}],
    ):
        with pytest.raises(ValueError):
            validate_page(response | {"messages": messages}, page, channel, settings())
    channel.encryption_mode = "e2ee"
    with pytest.raises(ValueError):
        validate_page(response, page, channel, settings())


@pytest.mark.asyncio
async def test_interactive_history_old_peer_preserves_local_rows(monkeypatch):
    from app.core.types import EntityRef
    from app.federation import guild_pages

    from .test_settings import settings

    request = AsyncMock()
    monkeypatch.setattr(guild_pages, "signed_request", request)
    monkeypatch.setattr(guild_pages, "peer_advertises", AsyncMock(return_value=False))
    session = AsyncMock()
    guild = Guild(id=42, origin_domain="home.example", replica_evicted_through_id=100)
    channel = Channel(id=30, replica_snapshot_through_id=0)
    args = (
        session,
        settings(),
        guild,
        channel,
        SimpleNamespace(id=7, origin_domain="reader.example"),
    )
    local = [{"id": "95", "origin_domain": "home.example"}]
    anchor = EntityRef("96@home.example")
    result = await guild_pages.read_gap(*args, local, anchor, None, None, 10)
    assert result[0]["history_page_error_code"] == guild_pages.UNAVAILABLE
    with pytest.raises(HTTPException) as exc:
        await guild_pages.read_gap(*args, [], anchor, None, None, 10)
    assert exc.value.status_code == 503
    # A short live tail above the eviction floor is still missing older history.
    guild.sync_status = "ready"
    tail = [{"id": "105", "origin_domain": "home.example"}]
    result = await guild_pages.read_gap(*args, tail, None, None, None, 10)
    assert result[0]["id"] == "105"
    assert result[0]["history_page_error_code"] == guild_pages.UNAVAILABLE
    guild.replica_evicted_through_id = None
    complete = [{"id": "105", "origin_domain": "home.example"}]
    result = await guild_pages.read_gap(*args, complete, None, None, None, 10)
    assert result[0]["history_page_complete"] is True
    assert "history_page_error_code" not in result[0]
    # Selective reads only renew a subscription on the latest page. Older
    # pages with an explicit empty snapshot and no checkpoints are complete.
    channel.federation_delivery = "selective"
    current = EntityRef("105@home.example")
    assert await guild_pages.read_gap(*args, [], current, None, None, 10) == []
    for before, around in ((current, None), (None, anchor)):
        cached = [{"id": "96", "origin_domain": "home.example"}]
        result = await guild_pages.read_gap(*args, cached, before, None, around, 10)
        assert result[0]["history_page_complete"] is True
        assert "history_page_error_code" not in result[0]
        checkpoint = [{"id": "96", "history_checkpoint": True}]
        with pytest.raises(HTTPException) as missing:
            await guild_pages.read_gap(*args, checkpoint, before, None, around, 10)
        assert missing.value.status_code == 503
    channel.replica_snapshot_through_id = 90
    tail = [{"id": "105"}, {"id": "96"}]
    # The live end can be short even when the entire older half is present.
    assert await guild_pages.read_gap(*args, tail, None, None, current, 3) == tail
    assert "history_page_error_code" not in tail[-1]
    partial = await guild_pages.read_gap(*args, tail, None, None, current, 4)
    assert partial[-1]["history_page_error_code"] == guild_pages.UNAVAILABLE
    request.assert_not_awaited()
    assert not session.mock_calls


@pytest.mark.asyncio
async def test_interactive_history_live_end_is_not_a_gap(monkeypatch):
    from app.core.types import EntityRef
    from app.federation import guild_pages

    from .test_settings import settings

    capability = AsyncMock(return_value=False)
    monkeypatch.setattr(guild_pages, "peer_advertises", capability)
    session = AsyncMock()
    session.scalar.return_value = True
    guild = Guild(id=42, origin_domain="home.example", replica_evicted_through_id=90)
    channel = Channel(id=30, last_message_id=102, last_message_domain="home.example")
    args = (
        session,
        settings(),
        guild,
        channel,
        SimpleNamespace(id=7, origin_domain="reader.example"),
    )
    guild.sync_status = "ready"
    latest = EntityRef("102@home.example")
    previous = EntityRef("97@home.example")
    tail = [{"id": "102", "origin_domain": "home.example"}]
    assert await guild_pages.read_gap(*args, [], None, latest, None, 1) == []
    capability.assert_not_awaited()
    channel.federation_delivery = "selective"
    assert await guild_pages.read_gap(*args, [], None, latest, None, 1) == []
    capability.assert_not_awaited()
    checkpoint = tail[0] | {"history_checkpoint": True}
    with pytest.raises(HTTPException) as gap:
        await guild_pages.read_gap(*args, [checkpoint], None, previous, None, 1)
    assert gap.value.status_code == 503
    channel.federation_delivery = None
    page = await guild_pages.read_gap(*args, list(tail), None, previous, None, 50)
    assert page[-1]["history_page_error_code"] == guild_pages.UNAVAILABLE
    around = [*tail, {"id": "97", "origin_domain": "home.example"}]
    page = await guild_pages.read_gap(*args, around, None, None, latest, 3)
    assert page[-1]["history_page_error_code"] == guild_pages.UNAVAILABLE
    channel.replica_snapshot_through_id = 96
    clean = [{"id": "102", "origin_domain": "home.example"}]
    assert await guild_pages.read_gap(*args, clean, None, previous, None, 50) == clean
    assert "history_page_error_code" not in clean[-1]
    channel.replica_snapshot_through_id = 101
    # A single retained row is a full limit=1 page. The snapshot still
    # skipped part of the range after the anchor.
    page = await guild_pages.read_gap(*args, clean, None, previous, None, 1)
    assert page[-1]["history_page_error_code"] == guild_pages.UNAVAILABLE
    assert await guild_pages.read_gap(*args, [], None, latest, None, 1) == []
    channel.replica_snapshot_through_id = 108
    with pytest.raises(HTTPException):
        await guild_pages.read_gap(*args, [], None, latest, None, 1)
    channel.replica_snapshot_through_id = 0
    guild.replica_evicted_through_id = None
    assert await guild_pages.read_gap(*args, [], previous, None, None, 50) == []
    channel.replica_snapshot_through_id = None
    guild.sync_status = "stale"
    with pytest.raises(HTTPException):
        await guild_pages.read_gap(*args, [], None, latest, None, 1)
    guild.sync_status = "ready"
    session.scalar.return_value = False
    with pytest.raises(HTTPException) as exc:
        await guild_pages.read_gap(*args, [], None, latest, None, 1)
    assert exc.value.status_code == 503
    session.scalar.return_value = True
    guild.replica_evicted_through_id = 101
    page = await guild_pages.read_gap(*args, tail, None, previous, None, 50)
    assert page[-1]["history_page_error_code"] == guild_pages.UNAVAILABLE


async def seed_interactive_history(postgres_schema, migrate_to):
    from sqlalchemy import text

    await migrate_to("head")
    created = datetime.fromtimestamp((EPOCH_MS + 1) / 1000, UTC)
    mid = snowflake_at(created)
    for statement in (
        "INSERT INTO instances (domain,is_self,current_key_id,encrypted_private_key,"
        "private_key_nonce) VALUES "
        "('home.example',true,'main',decode(repeat('ab',32),'hex'),decode(repeat('cd"
        "',12),'hex')),('reader.example',false,NULL,NULL,NULL)",
        "INSERT INTO users (id,origin_domain,username,is_local,federation_introduced"
        "_by_domain) VALUES (99,'reader.example','reader',false,'reader.example')",
        "INSERT INTO guilds (id,origin_domain,name,owner_id,owner_domain) VALUES (42"
        ",'home.example','Room',99,'reader.example')",
        "INSERT INTO guild_members (guild_id,guild_domain,user_id,user_domain,joined"
        "_at) VALUES (42,'home.example',99,'reader.example',now())",
        "INSERT INTO channels (id,origin_domain,guild_id,guild_domain,type,name,crea"
        "ted_floor_id) VALUES (10,'home.example',42,'home.example',0,'general',1)",
        "INSERT INTO messages (id,origin_domain,channel_id,channel_domain,author_id,"
        "author_domain,content,created_at) "
        "SELECT CAST(:mid AS bigint) + i,'home.example',10,'home.example',99,'reader"
        ".example','message',:created FROM generate_series(0,2) AS i",
    ):
        await postgres_schema.execute(text(statement), {"mid": mid, "created": created})
    return mid


@pytest.mark.asyncio
async def test_interactive_history_batches_polls_and_scopes_votes(postgres_schema, migrate_to):
    from sqlalchemy import event, text
    from sqlalchemy.ext.asyncio import AsyncSession

    from app.chat.payloads import poll_payloads_for_messages
    from app.db.models import User
    from app.federation.guild_pages import Page, serve_page

    from .test_settings import settings

    mid = await seed_interactive_history(postgres_schema, migrate_to)
    configured = settings(domain="home.example")
    page = Page(42, 10, "home.example", 99, "reader.example", "latest", None, 50, "n" * 32)
    queries = []

    def count_polls(conn, cursor, statement, parameters, context, executemany):
        if "FROM poll" in statement:
            queries.append(statement)

    async with AsyncSession(bind=postgres_schema, expire_on_commit=False) as session:
        channel = await session.get(Channel, (10, "home.example"))
        channel.remote_history_reads = True
        await session.flush()
        event.listen(postgres_schema.sync_connection, "before_cursor_execute", count_polls)
        plain = await serve_page(session, configured, page)
        assert len(plain["messages"]) == 3
        assert len(queries) == 1
        for statement in (
            """INSERT INTO polls (message_id,message_domain,question,expires_at)
               SELECT id,origin_domain,'{"text":"Choose"}',now()+interval '1 day'
               FROM messages WHERE id IN (:first,:second)""",
            """INSERT INTO poll_answers (message_id,message_domain,answer_id,text)
               SELECT message_id,message_domain,i,'choice' FROM polls, generate_series(1,2) i""",
            """INSERT INTO poll_votes (message_id,message_domain,answer_id,user_id,user_domain)
               VALUES (:first,'home.example',1,99,'reader.example'),
                      (:second,'home.example',2,99,'reader.example')""",
        ):
            await session.execute(text(statement), {"first": mid, "second": mid + 1})
        queries.clear()
        mixed = await serve_page(session, configured, page)
        assert len(queries) == 3
        newest, second, first = mixed["messages"]
        assert newest.get("poll") is None
        for row, choice in [(first, 1), (second, 2)]:
            assert row["poll"]["results"]["answer_counts"] == [
                {"id": i, "count": int(i == choice), "me_voted": i == choice} for i in (1, 2)
            ]

        ref = (mid, "home.example")
        other = User(id=99, origin_domain="other.example")
        polls = await poll_payloads_for_messages(session, {ref}, viewer=other)
        assert polls[ref]["results"]["answer_counts"][0] == {"id": 1, "count": 1, "me_voted": False}


@pytest.mark.asyncio
async def test_selective_history_requires_live_page_before_warming(postgres_schema, migrate_to):
    from dataclasses import replace

    from sqlalchemy.ext.asyncio import AsyncSession

    from app.db.models import GuildSubscription
    from app.federation.guild_pages import Page, serve_page

    from .test_settings import settings

    mid = await seed_interactive_history(postgres_schema, migrate_to)
    configured = settings(domain="home.example")
    anchor = Page(42, 10, "home.example", 99, "reader.example", "around", mid, 1, "n" * 32)
    async with AsyncSession(bind=postgres_schema, expire_on_commit=False) as session:
        channel = await session.get(Channel, (10, "home.example"))
        channel.remote_history_reads = True
        lease = GuildSubscription(
            guild_id=42, guild_domain="home.example", subscriber="reader.example", mode="selective"
        )
        session.add(lease)
        await session.flush()
        older = await serve_page(session, configured, anchor)
        assert older["messages"][0]["id"] == str(mid)
        assert lease.warm == {}
        latest = replace(anchor, direction="latest", cursor=None)
        live = await serve_page(session, configured, latest)
        assert live["messages"][0]["id"] == str(mid + 2)
        assert lease.warm["10"] > time.time()


@pytest.mark.asyncio
async def test_interactive_history_authority_opt_in_and_revocation(
    postgres_schema, migrate_to, monkeypatch
):
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import AsyncSession

    from app.chat.forwarding import build_forward_snapshot
    from app.core.types import EntityRef
    from app.db.models import Message, User
    from app.federation import guild_pages
    from app.federation.guild_pages import Page, serve_page, validate_page

    from .test_settings import settings

    mid = await seed_interactive_history(postgres_schema, migrate_to)
    configured = settings(domain="home.example")
    page = Page(42, 10, "home.example", 99, "reader.example", "around", mid + 1, 3, "n" * 32)
    async with AsyncSession(bind=postgres_schema, expire_on_commit=False) as session:
        with pytest.raises(HTTPException) as exc:
            await serve_page(session, configured, page)
        assert exc.value.status_code == 409
        channel = await session.get(Channel, (10, "home.example"))
        channel.remote_history_reads = True
        source = await session.get(Message, (mid, "home.example"))
        snapshot = build_forward_snapshot(source, [])
        for offset, comment in ((1, None), (2, "optional note")):
            forward = await session.get(Message, (mid + offset, "home.example"))
            forward.content = comment
            forward.forwarded_message_id = mid
            forward.forwarded_message_domain = "home.example"
            forward.forwarded_channel_id = 10
            forward.forwarded_channel_domain = "home.example"
            forward.forward_snapshot = snapshot
        await session.flush()
        payload = await serve_page(session, configured, page)
        assert payload["messages"][1]["forwarded_message_id"] == str(mid)
        for item in validate_page(payload, page, channel, configured)[:2]:
            assert item["message_snapshots"] == [{"message": snapshot}]
            assert item["message_reference"] == {"type": 1}
            assert "forward_snapshot" not in item
            assert not any(v for k, v in item.items() if k.startswith("forwarded_"))
        assert [item["id"] for item in validate_page(payload, page, channel, configured)] == [
            str(mid + 2),
            str(mid + 1),
            str(mid),
        ]
        assert await session.scalar(text("SELECT count(*) FROM guild_history_exports")) == 0
        # Keep the authority result, then simulate a sparse local replica.
        await session.execute(text("DELETE FROM messages WHERE id=:id"), {"id": mid + 1})
        guild = await session.get(Guild, (42, "home.example"))
        actor = await session.get(User, (99, "reader.example"))
        guild.replica_evicted_through_id = mid + 1
        await session.flush()
        reader = settings(domain="reader.example")
        monkeypatch.setattr(guild_pages, "peer_advertises", AsyncMock(return_value=True))

        async def reply(*args, **kwargs):
            assert kwargs["required_capability"] == guild_pages.CAPABILITY
            if kwargs["query"]["direction"] != "around":
                selected = payload["messages"][: 2 if kwargs["query"]["limit"] == "2" else 1]
                return httpx.Response(
                    200,
                    json={
                        "request": {
                            k: v for k, v in page.binding().items() if k not in page.query()
                        }
                        | kwargs["query"],
                        "messages": selected,
                    },
                )
            return httpx.Response(
                200,
                json=payload | {"request": page.binding() | {"nonce": kwargs["query"]["nonce"]}},
            )

        monkeypatch.setattr(guild_pages, "signed_request", reply)
        for _ in range(2):
            result = await guild_pages.read_gap(
                session,
                reader,
                guild,
                channel,
                actor,
                [
                    {
                        "id": str(mid + 2),
                        "origin_domain": "home.example",
                        "author_id": "99",
                        "author_domain": "reader.example",
                        "reaction_counts": {"🔥": 1},
                    }
                ],
                None,
                None,
                EntityRef(f"{mid + 1}@home.example"),
                3,
            )
            assert [str(item["id"]) for item in result] == [str(mid + 2), str(mid + 1), str(mid)]
            assert result[0]["reaction_counts"] == {"🔥": 1}
            assert result[1]["history_transient"] is True
            assert guild.replica_evicted_through_id == mid + 1
            assert await session.scalar(text("SELECT count(*) FROM messages")) == 2
            assert await session.scalar(text("SELECT count(*) FROM guild_history_imports")) == 0
        with monkeypatch.context() as patch:
            request = AsyncMock(return_value=httpx.Response(404, json={"code": "HTTP_404"}))
            patch.setattr(guild_pages, "signed_request", request)
            anchor = EntityRef(f"{mid + 1}@home.example")
            local = [{"id": str(mid), "origin_domain": "home.example"}]
            partial = await guild_pages.read_gap(
                session, reader, guild, channel, actor, local, anchor, None, None, 3
            )
            assert partial[0]["history_page_error_code"] == guild_pages.UNAVAILABLE
            for failure, delay, reason in (
                (guild_pages.FederationRequestBusy(), 1000, "local_busy"),
                (guild_pages.FederationNetworkError(), 2000, None),
            ):
                request.side_effect = failure
                with pytest.raises(HTTPException) as unavailable:
                    await guild_pages.read_gap(
                        session, reader, guild, channel, actor, [], anchor, None, None, 3
                    )
                assert unavailable.value.status_code == 503
                assert unavailable.value.detail["retry_after_ms"] == delay
                assert unavailable.value.detail.get("reason") == reason

            async def advance_replica(*args, **kwargs):
                await session.execute(
                    text(
                        "UPDATE guilds SET last_event_seq=last_event_seq+1, "
                        "next_event_seq=next_event_seq+1 WHERE id=42"
                    )
                )
                return await reply(*args, **kwargs)

            request.side_effect = advance_replica
            with pytest.raises(HTTPException) as raced:
                await guild_pages.read_gap(
                    session, reader, guild, channel, actor, [], None, None, None, 3
                )
            assert raced.value.status_code == 503
            assert raced.value.detail == {
                "code": guild_pages.UNAVAILABLE,
                "reason": "local_busy",
                "retry_after_ms": 500,
            }
            request.side_effect = None
            channel.federation_delivery = "selective"
            await session.flush()
            request.return_value = httpx.Response(
                409, json={"code": "KAED_FED_INTERACTIVE_HISTORY_DISABLED"}
            )
            tail = {"id": str(mid + 2), "origin_domain": "home.example"}
            args = (session, reader, guild, channel, actor)
            for advertised in (True, False):
                patch.setattr(guild_pages, "peer_advertises", AsyncMock(return_value=advertised))
                full = await guild_pages.read_gap(*args, [tail.copy()], None, None, None, 1)
                assert full == [tail]
                short = await guild_pages.read_gap(*args, [tail.copy()], None, None, None, 3)
                assert short[0]["history_page_error_code"] == guild_pages.UNAVAILABLE
            patch.setattr(guild_pages, "peer_advertises", AsyncMock(return_value=True))
            for failure in (
                guild_pages.FederationNetworkError(),
                guild_pages.FederationRequestBusy(),
                httpx.Response(429),
                httpx.Response(503),
                httpx.Response(404, json={"code": "HTTP_404"}),
            ):
                request.side_effect = [failure, failure]
                full = await guild_pages.read_gap(*args, [tail.copy()], None, None, None, 1)
                assert full == [tail]
                short = await guild_pages.read_gap(*args, [tail.copy()], None, None, None, 3)
                assert short[0]["history_page_error_code"] == guild_pages.UNAVAILABLE
            request.side_effect = None
            request.return_value = httpx.Response(403)
            with pytest.raises(HTTPException) as denied:
                await guild_pages.read_gap(*args, [tail.copy()], None, None, None, 1)
            assert denied.value.status_code == 404
            request.return_value = httpx.Response(503)
            guild.replica_evicted_through_id = None
            channel.replica_snapshot_through_id = None
            await session.flush()
            short = await guild_pages.read_gap(*args, [tail.copy()], None, None, None, 3)
            assert short[0]["history_page_error_code"] == guild_pages.UNAVAILABLE
            channel.replica_snapshot_through_id = 0
            await session.flush()
            assert await guild_pages.read_gap(*args, [tail.copy()], None, None, None, 3) == [tail]
            channel.federation_delivery = "proxy"
            await session.flush()
            with pytest.raises(HTTPException) as offline:
                await guild_pages.read_gap(*args, [tail.copy()], None, None, None, 1)
            assert offline.value.status_code == 503
            channel.federation_delivery = None
            channel.replica_snapshot_through_id = None
            guild.replica_evicted_through_id = mid + 1
            await session.flush()
            for body in (b'{"code":"CHANNEL_NOT_FOUND"}', b"not json"):
                request.return_value = httpx.Response(404, content=body)
                with pytest.raises(HTTPException) as denied:
                    await guild_pages.read_gap(
                        session, reader, guild, channel, actor, local, anchor, None, None, 3
                    )
                assert denied.value.status_code == 404
        guild.replica_evicted_through_id = None
        await session.flush()
        for direction in ("latest", "after"):
            anchor = EntityRef(f"{mid + 1}@home.example") if direction == "after" else None
            response = await guild_pages.read_gap(
                session, reader, guild, channel, actor, [], None, anchor, None, 3
            )
            assert response
        await session.execute(
            text(
                "UPDATE messages SET deleted_at=now(),content=NULL,forward_snapshot=NULL,"
                "forwarded_message_id=NULL,forwarded_message_domain=NULL,"
                "forwarded_channel_id=NULL,forwarded_channel_domain=NULL WHERE id=:id"
            ),
            {"id": mid + 2},
        )
        filtered = await guild_pages.read_gap(
            session, reader, guild, channel, actor, [], None, None, None, 2
        )
        assert [item["id"] for item in filtered] == [str(mid + 1)]
        assert filtered[-1]["history_page_complete"] is False
        await session.execute(text("DELETE FROM guild_members WHERE guild_id=42"))
        with pytest.raises(HTTPException) as revoked:
            await serve_page(session, configured, page)
        assert revoked.value.status_code == 404


@pytest.mark.asyncio
async def test_interactive_private_thread_rechecks_membership(postgres_schema, migrate_to):
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import AsyncSession

    from app.federation.guild_pages import Page, serve_page

    from .test_settings import settings

    await seed_interactive_history(postgres_schema, migrate_to)
    for statement in (
        "INSERT INTO users (id,origin_domain,username,is_local,federation_introduced_by_domain) "
        "VALUES (100,'reader.example','guest',false,'reader.example')",
        "INSERT INTO guild_members (guild_id,guild_domain,user_id,user_domain,joined_at) "
        "VALUES (42,'home.example',100,'reader.example',now())",
        "INSERT INTO roles (id,origin_domain,guild_id,guild_domain,name,position,permissions) "
        "VALUES (42,'home.example',42,'home.example','everyone',0,:permission)",
        "INSERT INTO channels (id,origin_domain,guild_id,guild_domain,type,name,created_floor_id,"
        "parent_id,parent_domain,owner_id,owner_domain,archived,locked,auto_archive_duration,"
        "archive_timestamp,last_activity_at,message_count,total_message_sent,member_count,"
        "invitable,remote_history_reads) VALUES (11,'home.example',42,'home.example',12,'private',"
        "1,10,'home.example',99,'reader.example',false,false,60,now(),now(),0,0,1,false,true)",
    ):
        await postgres_schema.execute(
            text(statement),
            {"permission": int(Permission.VIEW_CHANNEL | Permission.READ_MESSAGE_HISTORY)},
        )
    configured = settings(domain="home.example")
    page = Page(42, 11, "home.example", 100, "reader.example", "latest", None, 5, "n" * 32)
    async with AsyncSession(bind=postgres_schema) as session:
        with pytest.raises(HTTPException) as denied:
            await serve_page(session, configured, page)
        assert denied.value.status_code == 403
        await session.execute(
            text(
                "INSERT INTO thread_members (thread_id,thread_domain,guild_id,guild_domain,"
                "user_id,user_domain) "
                "VALUES (11,'home.example',42,'home.example',100,'reader.example')"
            )
        )
        assert (await serve_page(session, configured, page))["messages"] == []
        await session.execute(text("DELETE FROM thread_members WHERE user_id=100"))
        with pytest.raises(HTTPException) as revoked:
            await serve_page(session, configured, page)
        assert revoked.value.status_code == 403


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["events", "snapshot"])
async def test_guild_catchup_fences_room_before_locking_guild(
    postgres_schema, migrate_to, monkeypatch, route
):
    from sqlalchemy import event
    from sqlalchemy.ext.asyncio import AsyncSession

    from app.api import federation
    from app.federation.security import FederationPrincipal

    from .test_settings import settings

    await seed_interactive_history(postgres_schema, migrate_to)
    monkeypatch.setattr(federation, "enforce_federation_route_rate_limit", AsyncMock())
    locks = []

    def observe(conn, cursor, statement, parameters, context, executemany):
        if (
            "pg_advisory_xact_lock(" in statement
            and "kaede-terminal-room:guild:home.example:42" in parameters
        ):
            locks.append("room")
        if "FROM guilds" in statement and "FOR SHARE" in statement:
            locks.append("guild")

    event.listen(postgres_schema.sync_connection, "before_cursor_execute", observe)
    async with AsyncSession(
        bind=postgres_schema, expire_on_commit=False, join_transaction_mode="create_savepoint"
    ) as session:
        args = (
            FederationPrincipal("reader.example", "test"),
            session,
            AsyncMock(),
            settings(domain="home.example"),
        )
        if route == "events":
            await federation.federation_guild_events(42, 0, *args)
        else:
            await federation.federation_guild_snapshot(42, None, None, None, None, None, *args)
    assert locks[:2] == ["room", "guild"]


@pytest.mark.asyncio
async def test_interactive_history_snapshot_tracks_a_skipped_tail(
    postgres_schema, migrate_to, monkeypatch
):
    from sqlalchemy.ext.asyncio import AsyncSession

    from app.api import federation
    from app.federation.security import FederationPrincipal

    from .test_settings import settings

    mid = await seed_interactive_history(postgres_schema, migrate_to)
    monkeypatch.setattr(federation, "enforce_federation_route_rate_limit", AsyncMock())
    async with AsyncSession(
        bind=postgres_schema, expire_on_commit=False, join_transaction_mode="create_savepoint"
    ) as session:
        channel = await session.get(Channel, (10, "home.example"))
        channel.last_message_id = mid + 2
        channel.last_message_domain = "home.example"
        await session.flush()
        snapshot = await federation.federation_guild_snapshot(
            42,
            None,
            None,
            None,
            None,
            None,
            FederationPrincipal("reader.example", "test"),
            session,
            AsyncMock(),
            settings(domain="home.example"),
        )
        assert snapshot["history_heads"] == {"10": str(mid + 2)}
