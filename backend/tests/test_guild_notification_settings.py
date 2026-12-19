from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from redis.asyncio import Redis
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession

from app import tasks
from app.api import channels, guilds, users
from app.api import push as push_api
from app.api.dependencies import AuthenticatedUser
from app.api.guilds import (
    get_guild_notification_settings,
    get_guild_privacy_settings,
    put_guild_notification_settings,
    put_guild_privacy_settings,
)
from app.auth.schemas import SettingsPatch
from app.chat.message_flags import MESSAGE_FLAG_SUPPRESS_NOTIFICATIONS
from app.chat.notification_policy import (
    compute_direct_mention_user_refs_for_message,
    is_effective_guild_mention,
)
from app.chat.payloads import message_payload
from app.chat.privacy import can_direct_message
from app.chat.schemas import GuildNotificationSettingsUpdate, GuildPrivacySettingsUpdate
from app.core.permissions import Permission
from app.core.settings import Settings
from app.core.types import EntityReference
from app.db.models import (
    Channel,
    Guild,
    GuildMember,
    GuildNotificationSetting,
    GuildPrivacySetting,
    Message,
    MessageProjection,
    ReadState,
    Relationship,
    ThreadMember,
    User,
    UserSettings,
)
from app.push.schemas import PushNotificationRedeem
from app.push.sync import PushSyncEvent, issue_push_sync

DOMAIN = "alpha.localhost"


def auth() -> AuthenticatedUser:
    return cast(
        AuthenticatedUser,
        SimpleNamespace(user=SimpleNamespace(id=7, origin_domain=DOMAIN)),
    )


def app_settings() -> Settings:
    return cast(Settings, SimpleNamespace(domain=DOMAIN))


def membership(guild_id: int = 10) -> GuildMember:
    return GuildMember(
        guild_id=guild_id,
        guild_domain=DOMAIN,
        user_id=7,
        user_domain=DOMAIN,
        joined_at=datetime.now(UTC),
    )


def test_guild_notification_level_is_closed_to_known_values() -> None:
    assert GuildNotificationSettingsUpdate(level="all").level == "all"
    assert GuildNotificationSettingsUpdate(level="mentions").level == "mentions"
    assert GuildNotificationSettingsUpdate(level="none").level == "none"
    assert GuildNotificationSettingsUpdate(muted=True).muted is True
    with pytest.raises(ValidationError):
        GuildNotificationSettingsUpdate(level="important")
    with pytest.raises(ValidationError):
        GuildNotificationSettingsUpdate()
    with pytest.raises(ValidationError):
        GuildNotificationSettingsUpdate.model_validate({"level": None})


@pytest.mark.asyncio
async def test_missing_preference_defaults_to_mentions_for_a_member() -> None:
    get = AsyncMock(side_effect=[membership(), None])
    session = cast(AsyncSession, SimpleNamespace(get=get))

    result = await get_guild_notification_settings(
        EntityReference(10), auth(), session, app_settings()
    )

    assert result == {
        "guild_id": "10",
        "guild_domain": DOMAIN,
        "level": "mentions",
        "muted": False,
        "mute_expires_at": None,
        "suppress_everyone": False,
        "suppress_roles": False,
        "mobile_push": True,
    }


@pytest.mark.asyncio
async def test_expired_timed_mute_serializes_as_unmuted() -> None:
    expired = GuildNotificationSetting(
        user_id=7,
        user_domain=DOMAIN,
        user_is_local=True,
        guild_id=10,
        guild_domain=DOMAIN,
        level="all",
        muted=True,
        mute_expires_at=datetime.now(UTC) - timedelta(minutes=5),
        suppress_everyone=True,
        suppress_roles=False,
        mobile_push=False,
    )
    session = cast(
        AsyncSession,
        SimpleNamespace(get=AsyncMock(side_effect=[membership(), expired])),
    )

    result = await get_guild_notification_settings(
        EntityReference(10), auth(), session, app_settings()
    )

    assert result["muted"] is False
    assert result["mute_expires_at"] is None
    assert result["level"] == "all"
    assert result["suppress_everyone"] is True
    assert result["mobile_push"] is False


@pytest.mark.asyncio
async def test_nonmember_cannot_read_guild_notification_settings() -> None:
    session = cast(AsyncSession, SimpleNamespace(get=AsyncMock(return_value=None)))

    with pytest.raises(HTTPException) as error:
        await get_guild_notification_settings(EntityReference(10), auth(), session, app_settings())

    assert error.value.status_code == 404
    assert error.value.detail == {"code": "GUILD_NOT_FOUND"}


@pytest.mark.asyncio
async def test_preference_write_locks_membership_updates_mute_and_dispatches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    trace: list[str] = []
    scalar = AsyncMock(side_effect=lambda *_args: (trace.append("lock"), membership())[1])
    get = AsyncMock(return_value=None)
    add = Mock(side_effect=lambda *_args: trace.append("insert"))
    commit = AsyncMock()
    publish = AsyncMock()
    monkeypatch.setattr(guilds, "publish_dispatch", publish)
    session = cast(
        AsyncSession,
        SimpleNamespace(scalar=scalar, get=get, add=add, commit=commit),
    )
    future = datetime.now(UTC) + timedelta(hours=1)
    redis = cast(Redis, Mock())

    result = await put_guild_notification_settings(
        EntityReference(10),
        GuildNotificationSettingsUpdate(
            level="all",
            muted=True,
            mute_expires_at=future,
            suppress_everyone=True,
            suppress_roles=True,
            mobile_push=False,
        ),
        auth(),
        session,
        app_settings(),
        redis,
    )

    statement = scalar.await_args.args[0]
    assert "FOR UPDATE" in str(statement.compile(dialect=postgresql.dialect()))
    inserted = cast(GuildNotificationSetting, add.call_args.args[0])
    assert inserted.user_is_local is True
    assert inserted.level == "all"
    assert inserted.muted is True
    assert inserted.mute_expires_at == future
    assert inserted.suppress_everyone is True
    assert inserted.suppress_roles is True
    assert inserted.mobile_push is False
    commit.assert_awaited_once()
    assert result["muted"] is True
    assert result["mute_expires_at"] == future.isoformat()
    assert trace == ["lock", "insert"]
    publish.assert_awaited_once_with(
        redis,
        f"user:{DOMAIN}:7",
        "GUILD_NOTIFICATION_SETTINGS_UPDATE",
        result,
    )

    # Unmuting clears mute_expires_at while preserving level and suppressions.
    session_unmute = cast(
        AsyncSession,
        SimpleNamespace(
            scalar=AsyncMock(return_value=membership()),
            get=AsyncMock(return_value=inserted),
            commit=AsyncMock(),
        ),
    )
    unmuted = await put_guild_notification_settings(
        EntityReference(10),
        GuildNotificationSettingsUpdate(muted=False),
        auth(),
        session_unmute,
        app_settings(),
        redis,
    )
    assert unmuted["muted"] is False
    assert unmuted["mute_expires_at"] is None
    assert unmuted["level"] == "all"
    assert unmuted["suppress_everyone"] is True


@pytest.mark.asyncio
async def test_guild_privacy_settings_inherit_default_and_upsert_with_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user_settings = SimpleNamespace(default_guild_dms=False)
    read_session = cast(
        AsyncSession,
        SimpleNamespace(get=AsyncMock(side_effect=[membership(), None, user_settings])),
    )
    inherited = await get_guild_privacy_settings(
        EntityReference(10), auth(), read_session, app_settings()
    )
    assert inherited == {
        "guild_id": "10",
        "guild_domain": DOMAIN,
        "allow_direct_messages": False,
    }

    lock = AsyncMock()
    publish = AsyncMock()
    monkeypatch.setattr(guilds, "lock_dm_privacy", lock)
    monkeypatch.setattr(guilds, "publish_dispatch", publish)
    added: list[GuildPrivacySetting] = []
    write_session = cast(
        AsyncSession,
        SimpleNamespace(
            scalar=AsyncMock(return_value=membership()),
            get=AsyncMock(return_value=None),
            add=Mock(side_effect=added.append),
            commit=AsyncMock(),
        ),
    )
    redis = cast(Redis, Mock())

    updated = await put_guild_privacy_settings(
        EntityReference(10),
        GuildPrivacySettingsUpdate(allow_direct_messages=True),
        auth(),
        write_session,
        app_settings(),
        redis,
    )
    lock.assert_awaited_once()
    assert len(added) == 1
    assert added[0].allow_direct_messages is True
    assert updated == {
        "guild_id": "10",
        "guild_domain": DOMAIN,
        "allow_direct_messages": True,
    }
    publish.assert_awaited_once_with(
        redis,
        f"user:{DOMAIN}:7",
        "GUILD_PRIVACY_SETTINGS_UPDATE",
        updated,
    )


@pytest.mark.asyncio
async def test_patch_user_settings_default_guild_dms_apply_existing_and_new_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lock = AsyncMock()
    publish = AsyncMock()
    monkeypatch.setattr(users, "lock_dm_privacy", lock)
    monkeypatch.setattr(users, "publish_dispatch", publish)
    account_settings = UserSettings(
        user_id=7,
        user_domain=DOMAIN,
        locale="en-US",
        theme="dark",
        dm_privacy="shared_guild",
        default_guild_dms=True,
        share_locale_with_bots=True,
        age_restricted_dm_commands_enabled=False,
        notification_settings={},
        guild_navigation={"items": []},
    )
    execute = AsyncMock(
        side_effect=[
            SimpleNamespace(all=Mock(return_value=[(10, DOMAIN), (20, "remote.test")])),
            None,
        ]
    )
    session = cast(
        AsyncSession,
        SimpleNamespace(
            scalar=AsyncMock(return_value=account_settings),
            execute=execute,
            commit=AsyncMock(),
        ),
    )
    redis = cast(Redis, Mock())

    rendered = await users.patch_user_settings(
        SettingsPatch(default_guild_dms=False, apply_default_guild_dms_to_existing=True),
        auth(),
        session,
        redis,
    )
    lock.assert_awaited_once()
    assert rendered["default_guild_dms"] is False
    assert publish.await_count == 2
    assert publish.await_args_list[0].args == (
        redis,
        f"user:{DOMAIN}:7",
        "GUILD_PRIVACY_SETTINGS_UPDATE",
        {"guild_id": "10", "guild_domain": DOMAIN, "allow_direct_messages": False},
    )

    # "Only New Servers" (apply_default_guild_dms_to_existing=False) pins un-overridden guilds.
    publish.reset_mock()
    pinned: list[GuildPrivacySetting] = []
    session_new_only = cast(
        AsyncSession,
        SimpleNamespace(
            scalar=AsyncMock(return_value=account_settings),
            execute=AsyncMock(
                side_effect=[
                    SimpleNamespace(all=Mock(return_value=[(10, DOMAIN)])),
                    SimpleNamespace(all=Mock(return_value=[(10, DOMAIN), (30, DOMAIN)])),
                ]
            ),
            add=Mock(side_effect=pinned.append),
            commit=AsyncMock(),
        ),
    )
    rendered_new_only = await users.patch_user_settings(
        SettingsPatch(default_guild_dms=True, apply_default_guild_dms_to_existing=False),
        auth(),
        session_new_only,
        redis,
    )
    assert rendered_new_only["default_guild_dms"] is True
    assert len(pinned) == 1
    assert pinned[0].guild_id == 30
    assert pinned[0].allow_direct_messages is False
    publish.assert_awaited_once_with(
        redis,
        f"user:{DOMAIN}:7",
        "GUILD_PRIVACY_SETTINGS_UPDATE",
        {"guild_id": "30", "guild_domain": DOMAIN, "allow_direct_messages": False},
    )


@pytest.mark.asyncio
async def test_dm_privacy_most_permissive_shared_guild_wins_and_friends_bypass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sender = User(id=1, origin_domain=DOMAIN, is_local=True, username="sender")
    recipient = User(id=2, origin_domain=DOMAIN, is_local=True, username="recipient")
    guild_closed = SimpleNamespace(
        id=10, origin_domain=DOMAIN, onboarding=None, dms_disabled_until=None
    )
    guild_open = SimpleNamespace(
        id=20, origin_domain=DOMAIN, onboarding=None, dms_disabled_until=None
    )
    guild_paused = SimpleNamespace(
        id=30,
        origin_domain=DOMAIN,
        onboarding=None,
        dms_disabled_until=datetime.now(UTC) + timedelta(hours=1),
    )
    member = SimpleNamespace(onboarding_state={})
    deny_override = SimpleNamespace(allow_direct_messages=False)
    allow_override = SimpleNamespace(allow_direct_messages=True)

    monkeypatch.setattr("app.chat.privacy.blocked_between", AsyncMock(return_value=False))
    monkeypatch.setattr("app.chat.privacy.share_guild", AsyncMock(return_value=True))
    monkeypatch.setattr("app.chat.privacy.relationship", AsyncMock(return_value=None))

    # Guild 10 closed, Guild 20 open -> most permissive shared guild wins (ALLOW).
    session_allow = cast(
        AsyncSession,
        SimpleNamespace(
            scalar=AsyncMock(
                return_value=SimpleNamespace(dm_privacy="shared_guild", default_guild_dms=False)
            ),
            execute=AsyncMock(
                return_value=Mock(
                    all=Mock(
                        return_value=[
                            (guild_closed, member, deny_override),
                            (guild_open, member, allow_override),
                        ]
                    )
                )
            ),
        ),
    )
    assert await can_direct_message(session_allow, sender, recipient) is True

    # Only closed or dms_disabled_until guilds -> DENY.
    session_deny = cast(
        AsyncSession,
        SimpleNamespace(
            scalar=AsyncMock(
                return_value=SimpleNamespace(dm_privacy="shared_guild", default_guild_dms=False)
            ),
            execute=AsyncMock(
                return_value=Mock(
                    all=Mock(
                        return_value=[
                            (guild_closed, member, deny_override),
                            (guild_paused, member, allow_override),
                        ]
                    )
                )
            ),
        ),
    )
    assert await can_direct_message(session_deny, sender, recipient) is False

    # Accepted friends ALWAYS bypass per-guild allow_direct_messages=False!
    monkeypatch.setattr(
        "app.chat.privacy.relationship",
        AsyncMock(return_value=Relationship(type="friend")),
    )
    assert await can_direct_message(session_deny, sender, recipient) is True

    # Blocks ALWAYS deny even for friends or open guilds.
    monkeypatch.setattr("app.chat.privacy.blocked_between", AsyncMock(return_value=True))
    assert await can_direct_message(session_allow, sender, recipient) is False


def test_mention_classification_truth_matrix_and_message_payload() -> None:
    everyone_msg = SimpleNamespace(
        id=100,
        origin_domain=DOMAIN,
        channel_id=50,
        channel_domain=DOMAIN,
        author_id=1,
        author_domain=DOMAIN,
        author=None,
        content="Hello @everyone",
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
        client_nonce=None,
        referenced_message_id=None,
        referenced_message_domain=None,
        mention_user_refs=[{"id": "7", "origin_domain": DOMAIN}],
        mention_role_refs=[],
        mention_everyone=True,
        webhook_id=None,
        webhook_domain=None,
        webhook_name=None,
        webhook_avatar_hash=None,
        webhook_avatar_url=None,
        published_at=None,
        edited_at=None,
        deleted_at=None,
        created_at=datetime.now(UTC),
    )
    assert compute_direct_mention_user_refs_for_message(everyone_msg) == []
    rendered = message_payload(cast(Message, everyone_msg))
    assert rendered["direct_mention_user_refs"] == []

    assert is_effective_guild_mention(
        everyone_msg, user_id=7, user_domain=DOMAIN, suppress_everyone=False
    )
    assert not is_effective_guild_mention(
        everyone_msg, user_id=7, user_domain=DOMAIN, suppress_everyone=True
    )

    # Role mention vs suppress_roles
    role_msg = SimpleNamespace(
        **{
            **everyone_msg.__dict__,
            "content": f"<@&99@{DOMAIN}>",
            "mention_everyone": False,
            "mention_role_refs": [{"id": "99", "origin_domain": DOMAIN}],
        }
    )
    assert is_effective_guild_mention(
        role_msg,
        user_id=7,
        user_domain=DOMAIN,
        suppress_roles=False,
        user_role_refs={(99, DOMAIN)},
    )
    assert not is_effective_guild_mention(
        role_msg,
        user_id=7,
        user_domain=DOMAIN,
        suppress_roles=True,
        user_role_refs={(99, DOMAIN)},
    )

    # Direct @user mention overrides BOTH suppress_everyone and suppress_roles
    direct_and_mass = SimpleNamespace(
        **{
            **everyone_msg.__dict__,
            "content": f"Hey <@7@{DOMAIN}> and @everyone",
        }
    )
    assert compute_direct_mention_user_refs_for_message(direct_and_mass) == [
        {"id": "7", "origin_domain": DOMAIN}
    ]
    assert is_effective_guild_mention(
        direct_and_mass,
        user_id=7,
        user_domain=DOMAIN,
        suppress_everyone=True,
        suppress_roles=True,
    )


@pytest.mark.asyncio
async def test_read_states_muted_reflects_active_mute_not_level_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch_level_none = SimpleNamespace(
        id=101,
        origin_domain=DOMAIN,
        guild_id=10,
        guild_domain=DOMAIN,
        name="general",
        last_message_id=None,
        last_message_domain=None,
    )
    ch_muted = SimpleNamespace(
        id=102,
        origin_domain=DOMAIN,
        guild_id=20,
        guild_domain=DOMAIN,
        name="announcements",
        last_message_id=None,
        last_message_domain=None,
    )
    guild_10 = SimpleNamespace(id=10, origin_domain=DOMAIN)
    guild_20 = SimpleNamespace(id=20, origin_domain=DOMAIN)
    monkeypatch.setattr(users, "get_permissions", AsyncMock(return_value=Permission.VIEW_CHANNEL))

    active_mute_row = GuildNotificationSetting(
        user_id=7,
        user_domain=DOMAIN,
        guild_id=20,
        guild_domain=DOMAIN,
        level="all",
        muted=True,
        mute_expires_at=None,
    )
    expired_mute_row = GuildNotificationSetting(
        user_id=7,
        user_domain=DOMAIN,
        guild_id=10,
        guild_domain=DOMAIN,
        level="none",
        muted=True,
        mute_expires_at=datetime.now(UTC) - timedelta(minutes=1),
    )
    session = cast(
        AsyncSession,
        SimpleNamespace(
            scalars=AsyncMock(
                side_effect=[
                    [ch_level_none, ch_muted],
                    [guild_10, guild_20],
                    [active_mute_row, expired_mute_row],
                    [],
                ]
            ),
            execute=AsyncMock(
                side_effect=[
                    Mock(tuples=Mock(return_value=[])),
                    [],
                ]
            ),
        ),
    )
    redis = cast(Redis, SimpleNamespace(mget=AsyncMock(return_value=[None, None])))
    states = await users.list_read_states(auth(), session, redis)
    by_channel = {item["channel_id"]: item for item in states}
    assert by_channel["101"]["muted"] is False
    assert by_channel["102"]["muted"] is True


@pytest.mark.asyncio
async def test_project_message_record_suppresses_mass_badge_but_keeps_muted_direct_badge(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(channels, "lock_message_delete_access", AsyncMock())
    publish = AsyncMock()
    monkeypatch.setattr(tasks, "publish_dispatch", publish)

    message = SimpleNamespace(
        id=500,
        origin_domain=DOMAIN,
        channel_id=100,
        channel_domain=DOMAIN,
        author_id=1,
        author_domain=DOMAIN,
        content="@everyone",
        components=[],
        e2ee=None,
        mention_user_refs=[
            {"id": "7", "origin_domain": DOMAIN},
            {"id": "8", "origin_domain": DOMAIN},
        ],
        mention_role_refs=[],
        mention_everyone=True,
        referenced_message_id=None,
        referenced_message_domain=None,
        deleted_at=None,
    )
    channel = SimpleNamespace(id=100, origin_domain=DOMAIN, guild_id=10, guild_domain=DOMAIN)
    guild = SimpleNamespace(id=10, origin_domain=DOMAIN)
    projection = SimpleNamespace(
        message_id=500,
        message_domain=DOMAIN,
        channel_id=100,
        channel_domain=DOMAIN,
        mention_user_refs=message.mention_user_refs,
        direct_mention_user_refs=[{"id": "8", "origin_domain": DOMAIN}],
        processed_at=None,
    )
    # User 7 suppressed @everyone (no direct mention -> NO red badge).
    # User 8 is muted + level='none' + suppressed @everyone, with direct @user -> GETS red badge.
    pref_7 = GuildNotificationSetting(
        user_id=7,
        user_domain=DOMAIN,
        guild_id=10,
        guild_domain=DOMAIN,
        level="all",
        muted=False,
        suppress_everyone=True,
    )
    pref_8 = GuildNotificationSetting(
        user_id=8,
        user_domain=DOMAIN,
        guild_id=10,
        guild_domain=DOMAIN,
        level="none",
        muted=True,
        suppress_everyone=True,
    )

    session = AsyncMock()
    session.get.side_effect = lambda model, _key, **_kwargs: (
        message
        if model is Message
        else channel
        if model is Channel
        else guild
        if model is Guild
        else None
    )
    session.scalar.return_value = projection
    session.scalars.return_value = [pref_7, pref_8]
    update_result = Mock()
    insert_result = Mock(one=Mock(return_value=(8, None, None, 1, 0)))
    session.execute.side_effect = [update_result, insert_result]
    redis = AsyncMock()

    count = await tasks.project_message_record(
        session,
        redis,
        cast(
            Settings,
            SimpleNamespace(domain=DOMAIN, push_enabled=False, push_relay_enabled=False),
        ),
        500,
        DOMAIN,
    )
    assert count == 1
    publish.assert_awaited_once()
    assert publish.await_args.args[1] == f"user:{DOMAIN}:8"
    assert publish.await_args.args[3]["mention_count"] == 1


class _MemoryRedis:
    def __init__(self) -> None:
        self.values: dict[str, str] = {}

    async def set(
        self,
        key: str,
        value: str,
        ex: int | None = None,
        nx: bool = False,
    ) -> bool:
        del ex
        if nx and key in self.values:
            return False
        self.values[key] = value
        return True

    async def get(self, key: str) -> str | None:
        return self.values.get(key)

    async def getdel(self, key: str) -> str | None:
        return self.values.pop(key, None)

    async def eval(self, _script: str, _numkeys: int, key: str, expected: str) -> int:
        if self.values.get(key) == expected:
            del self.values[key]
            return 1
        return 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "muted,mobile_push,suppress_everyone,flags,should_suppress",
    [
        (True, True, False, 0, True),
        (False, False, False, 0, True),
        (False, True, True, 0, True),
        (False, True, False, MESSAGE_FLAG_SUPPRESS_NOTIFICATIONS, True),
        (False, True, False, 0, False),
    ],
)
async def test_redeem_push_enforces_mute_mobile_push_suppressions_and_silent_flag(
    monkeypatch: pytest.MonkeyPatch,
    muted: bool,
    mobile_push: bool,
    suppress_everyone: bool,
    flags: int,
    should_suppress: bool,
) -> None:
    redis = _MemoryRedis()
    device_id = uuid4()
    recipient = SimpleNamespace(id=7, origin_domain=DOMAIN)
    author = SimpleNamespace(
        id=2,
        origin_domain=DOMAIN,
        username="alice",
        display_name="Alice",
        profile_resolved=True,
        avatar_hash=None,
    )
    guild = SimpleNamespace(id=10, origin_domain=DOMAIN, name="Kaede HQ", unavailable=False)
    channel = SimpleNamespace(
        id=100, origin_domain=DOMAIN, type=0, guild_id=10, guild_domain=DOMAIN, name="general"
    )
    message = SimpleNamespace(
        id=789,
        origin_domain=DOMAIN,
        author_id=2,
        author_domain=DOMAIN,
        channel_id=100,
        channel_domain=DOMAIN,
        content="Hello @everyone",
        components=[],
        e2ee=None,
        flags=flags,
        mention_user_refs=[{"id": "7", "origin_domain": DOMAIN}],
        mention_role_refs=[],
        mention_everyone=True,
        referenced_message_id=None,
        referenced_message_domain=None,
        webhook_id=None,
        webhook_name=None,
        deleted_at=None,
        created_at=datetime.now(UTC),
    )
    projection = SimpleNamespace(direct_mention_user_refs=[])
    pref = GuildNotificationSetting(
        user_id=7,
        user_domain=DOMAIN,
        guild_id=10,
        guild_domain=DOMAIN,
        level="mentions",
        muted=muted,
        mute_expires_at=None,
        suppress_everyone=suppress_everyone,
        suppress_roles=False,
        mobile_push=mobile_push,
    )
    rows: dict[object, object] = {
        Message: message,
        Channel: channel,
        Guild: guild,
        GuildNotificationSetting: pref,
        MessageProjection: projection,
        User: author,
        UserSettings: SimpleNamespace(locale="en-US", notification_settings={}),
        ReadState: None,
        ThreadMember: None,
    }
    session = cast(
        AsyncSession,
        SimpleNamespace(
            scalar=AsyncMock(side_effect=[SimpleNamespace(enabled=True), False]),
            get=AsyncMock(side_effect=lambda model, _key: rows.get(model)),
        ),
    )
    monkeypatch.setattr(
        push_api, "get_permissions", AsyncMock(return_value=Permission.VIEW_CHANNEL)
    )
    monkeypatch.setattr(push_api, "blocked_between", AsyncMock(return_value=False))

    token = await issue_push_sync(
        cast(Redis, redis),
        PushSyncEvent(
            session_id="current-session",
            device_id=str(device_id),
            user_id=7,
            user_domain=DOMAIN,
            message_id=789,
            message_domain=DOMAIN,
            kind="mention",
        ),
    )
    result = await push_api.redeem_push_notification(
        PushNotificationRedeem(installation_id=device_id, event_token=token),
        cast(AuthenticatedUser, SimpleNamespace(user=recipient, session_id="current-session")),
        session,
        cast(Redis, redis),
    )
    if should_suppress:
        assert getattr(result, "status_code", None) == 204
    else:
        assert getattr(result, "kind", None) == "mention"
