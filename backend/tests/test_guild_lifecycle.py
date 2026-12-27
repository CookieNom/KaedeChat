from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock, Mock

import pytest
from fastapi import HTTPException

from app.api import federation, guild_lifecycle, guilds, management
from app.chat import system_messages
from app.chat.schemas import GuildOwnershipTransfer, GuildUpdate
from app.core.permissions import Permission
from app.core.types import EntityRef
from app.db.bot_models import BotInstallation
from app.db.models import Channel, Guild, GuildMember, User
from app.federation.schemas import GuildLeaveRequest


def make_guild() -> Guild:
    return Guild(
        id=10,
        origin_domain="chat.example",
        name="Test guild",
        owner_id=1,
        owner_domain="chat.example",
        permission_generation=1,
        history_policy_generation=1,
        unavailable=False,
        updated_at=datetime.now(UTC),
    )


def make_user(identifier: int, domain: str = "chat.example") -> User:
    return User(
        id=identifier,
        origin_domain=domain,
        username=f"user-{identifier}",
        is_local=domain == "chat.example",
        account_type="human",
        profile_resolved=True,
    )


def auth(user: User) -> SimpleNamespace:
    return SimpleNamespace(user=user)


def test_owner_checks_use_the_full_federated_identity() -> None:
    guild = make_guild()

    assert guild_lifecycle._is_owner(guild, make_user(1))
    assert not guild_lifecycle._is_owner(guild, make_user(1, "remote.example"))


def test_guild_response_only_includes_visible_welcome_channel() -> None:
    guild = make_guild()
    guild.system_channel_id = 12
    channels = [{"id": "11", "origin_domain": guild.origin_domain}]
    assert guilds._guild_with_channels(guild, channels)["system_channel_id"] is None
    channels.append({"id": "12", "origin_domain": guild.origin_domain})
    assert guilds._guild_with_channels(guild, channels)["system_channel_id"] == "12"


@pytest.mark.asyncio
async def test_welcome_settings_save_disable_and_reset(monkeypatch) -> None:
    guild = make_guild()
    owner = make_user(1)
    session = AsyncMock()
    session.scalar.return_value = Channel(
        id=12, origin_domain=guild.origin_domain, unavailable=False
    )
    session.get.return_value = session.scalar.return_value
    permissions = AsyncMock(return_value=Permission.VIEW_CHANNEL)
    monkeypatch.setattr(management, "get_permissions", permissions)
    monkeypatch.setattr(management, "local_guild", AsyncMock(return_value=guild))
    monkeypatch.setattr(management, "proxy_remote_guild_management", AsyncMock(return_value=None))
    for name in (
        "require_permissions",
        "materialize_updated_at",
        "queue_guild_mutation",
        "add_audit_entry",
        "publish_dispatch",
    ):
        monkeypatch.setattr(management, name, AsyncMock())

    async def save(**data):
        return await management.update_guild(
            EntityRef("10"),
            GuildUpdate.model_validate(data),
            auth(owner),
            session,
            Mock(),
            Mock(),
            SimpleNamespace(domain=guild.origin_domain),
            guild.updated_at.isoformat(),
        )

    configured = await save(system_channel_id="12")
    assert configured["welcome_enabled"] is True
    assert guild.system_channel_domain == guild.origin_domain
    assert configured["system_channel_id"] == "12"
    mutation = management.queue_guild_mutation.await_args
    assert mutation.kwargs["snapshot_required"]
    assert "system_channel_id" not in mutation.args[-1]["guild"]
    assert "system_channel_id" not in management.publish_dispatch.await_args.args[-1]
    disabled = await save(welcome_enabled=False)
    assert disabled["welcome_enabled"] is False
    assert disabled["system_channel_id"] == "12"
    permissions.return_value = 0
    hidden = await save(description="Updated")
    assert hidden["system_channel_id"] is None
    assert guild.system_channel_id == 12
    reset = await save(welcome_enabled=True, system_channel_id=None)
    assert reset["system_channel_id"] is None
    assert guild.system_channel_domain is None
    session.scalar.return_value = None
    with pytest.raises(HTTPException) as error:
        await save(system_channel_id="99")
    assert error.value.detail["code"] == "WELCOME_INVALID_CHANNEL"
    assert guild.system_channel_id is None


@pytest.mark.asyncio
async def test_welcome_uses_first_visible_channel_and_preserves_other_flags(monkeypatch) -> None:
    guild = make_guild()
    guild.system_channel_flags = 8
    user = make_user(2, "remote.example")
    hidden, visible = Channel(id=11), Channel(id=12)
    session = AsyncMock()
    session.scalars.return_value = [hidden, visible]
    permissions = AsyncMock(side_effect=[(0, None), (Permission.VIEW_CHANNEL, None)])
    monkeypatch.setattr(system_messages, "calculate_permissions", permissions)
    persist = AsyncMock()
    monkeypatch.setattr(system_messages, "persist_guild_notice", persist)

    await system_messages.welcome_member(session, Mock(), Mock(), guild, user)
    persist.assert_awaited_once()
    assert persist.await_args.kwargs["channel"] is visible
    assert persist.await_args.kwargs["author"] is user
    assert persist.await_args.kwargs["message_type"] == 7

    guild.welcome_enabled = False
    await system_messages.welcome_member(session, Mock(), Mock(), guild, user)
    persist.assert_awaited_once()
    guild.welcome_enabled = True
    assert guild.system_channel_flags == 8


@pytest.mark.asyncio
async def test_welcome_skips_private_destination_and_bot_joins(monkeypatch) -> None:
    guild = make_guild()
    guild.system_channel_id = 11
    guild.system_channel_domain = guild.origin_domain
    user = make_user(2)
    session = AsyncMock()
    session.scalars.return_value = [Channel(id=11)]
    monkeypatch.setattr(system_messages, "calculate_permissions", AsyncMock(return_value=(0, None)))
    persist = AsyncMock()
    monkeypatch.setattr(system_messages, "persist_guild_notice", persist)
    await system_messages.welcome_member(session, Mock(), Mock(), guild, user)
    user.account_type = "bot"
    await system_messages.welcome_member(session, Mock(), Mock(), guild, user)
    session.scalars.assert_awaited_once()
    persist.assert_not_awaited()


@pytest.mark.asyncio
async def test_temporary_membership_expiry_helper_behavior(monkeypatch) -> None:
    guild = make_guild()
    user = make_user(2)
    member = GuildMember(
        guild_id=guild.id,
        guild_domain=guild.origin_domain,
        user_id=user.id,
        user_domain=user.origin_domain,
        joined_at=datetime.now(UTC),
        temporary=True,
    )
    discovery = AsyncMock()
    discovery.execute.return_value = SimpleNamespace(all=lambda: [(guild.id, guild.origin_domain)])
    removal = AsyncMock()
    removal.get.side_effect = [member, user]
    removal.scalar.return_value = None
    sessions = iter((discovery, removal))

    class Context:
        def __init__(self, session: AsyncMock) -> None:
            self.session = session

        async def __aenter__(self) -> AsyncMock:
            return self.session

        async def __aexit__(self, *_args: object) -> None:
            return None

    def sessionmaker() -> Context:
        return Context(next(sessions))

    remove = AsyncMock()
    redis = AsyncMock()
    configured = SimpleNamespace(domain="chat.example")
    monkeypatch.setattr(guild_lifecycle, "_locked_guild", AsyncMock(return_value=guild))
    monkeypatch.setattr(guild_lifecycle, "_remove_guild_membership", remove)

    await guild_lifecycle.expire_temporary_memberships(
        redis,
        sessionmaker,  # type: ignore[arg-type]
        configured,  # type: ignore[arg-type]
        user_id=user.id,
        user_domain=user.origin_domain,
    )

    remove.assert_awaited_once_with(
        removal,
        redis,
        configured,
        guild,
        user,
        member,
    )


@pytest.mark.asyncio
async def test_owner_must_transfer_or_delete_instead_of_leaving(monkeypatch) -> None:
    guild = make_guild()
    owner = make_user(1)
    session = AsyncMock()
    session.get.return_value = GuildMember(
        guild_id=10,
        guild_domain="chat.example",
        user_id=1,
        user_domain="chat.example",
    )
    monkeypatch.setattr(guild_lifecycle, "_locked_guild", AsyncMock(return_value=guild))

    with pytest.raises(HTTPException) as caught:
        await guild_lifecycle.leave_guild(
            EntityRef("10"),
            auth(owner),  # type: ignore[arg-type]
            session,
            AsyncMock(),
            SimpleNamespace(domain="chat.example"),  # type: ignore[arg-type]
            snowflake=Mock(mint=AsyncMock(return_value=9001)),
        )

    assert caught.value.status_code == 409
    assert caught.value.detail == {"code": "OWNER_MUST_TRANSFER_OR_DELETE_GUILD"}
    session.delete.assert_not_awaited()
    session.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_ownership_transfer_accepts_an_active_remote_human_member(monkeypatch) -> None:
    guild = make_guild()
    owner = make_user(1)
    target = make_user(2, "remote.example")
    member = GuildMember(
        guild_id=guild.id,
        guild_domain=guild.origin_domain,
        user_id=target.id,
        user_domain=target.origin_domain,
        joined_at=datetime.now(UTC),
    )
    session = AsyncMock()
    session.get.side_effect = [target, member]
    queued = AsyncMock()
    audited = AsyncMock()
    published = AsyncMock()
    monkeypatch.setattr(guild_lifecycle, "_locked_guild", AsyncMock(return_value=guild))
    monkeypatch.setattr(guild_lifecycle, "queue_guild_mutation", queued)
    monkeypatch.setattr(guild_lifecycle, "add_audit_entry", audited)
    monkeypatch.setattr(guild_lifecycle, "wake_queued_guild_federation", AsyncMock())
    monkeypatch.setattr(guild_lifecycle, "publish_dispatch", published)
    payload = GuildOwnershipTransfer(owner_id="2@remote.example")

    rendered = await guild_lifecycle.transfer_guild_ownership(
        EntityRef("10"),
        payload,
        auth(owner),  # type: ignore[arg-type]
        session,
        AsyncMock(),
        AsyncMock(),
        SimpleNamespace(domain="chat.example"),  # type: ignore[arg-type]
        guild.updated_at.isoformat(),
        "planned handoff",
    )

    assert (guild.owner_id, guild.owner_domain) == (2, "remote.example")
    assert rendered["owner_id"] == "2"
    assert rendered["owner_domain"] == "remote.example"
    queued.assert_awaited_once()
    audited.assert_awaited_once()
    assert audited.await_args.kwargs["reason"] == "planned handoff"
    session.commit.assert_awaited_once()
    published.assert_awaited_once()

    assert queued.await_args.args[2:5] == (guild, owner, "guild.update")
    assert queued.await_args.args[5]["guild"]["owner_id"] == "2"
    assert queued.await_args.args[5]["guild"]["owner_domain"] == "remote.example"
    assert audited.await_args.args[2:5] == (guild, owner, 27)
    assert audited.await_args.kwargs["target_ref"] == {"id": "2", "origin_domain": "remote.example"}
    assert audited.await_args.kwargs["changes"] == [
        {
            "key": "owner",
            "old_value": {"id": "1", "origin_domain": "chat.example"},
            "new_value": {"id": "2", "origin_domain": "remote.example"},
        }
    ]
    assert published.await_args.args[1:] == ("guild:chat.example:10", "GUILD_UPDATE", rendered)


@pytest.mark.asyncio
async def test_ownership_transfer_rejects_an_unresolved_remote_identity(monkeypatch) -> None:
    guild = make_guild()
    owner = make_user(1)
    target = make_user(2, "remote.example")
    target.profile_resolved = False
    member = GuildMember(
        guild_id=guild.id,
        guild_domain=guild.origin_domain,
        user_id=target.id,
        user_domain=target.origin_domain,
        joined_at=datetime.now(UTC),
    )
    session = AsyncMock()
    session.get.side_effect = [target, member]
    queued = AsyncMock()
    monkeypatch.setattr(guild_lifecycle, "_locked_guild", AsyncMock(return_value=guild))
    monkeypatch.setattr(guild_lifecycle, "queue_guild_mutation", queued)

    with pytest.raises(HTTPException) as rejected:
        await guild_lifecycle.transfer_guild_ownership(
            EntityRef("10"),
            GuildOwnershipTransfer(owner_id="2@remote.example"),
            auth(owner),  # type: ignore[arg-type]
            session,
            AsyncMock(),
            AsyncMock(),
            SimpleNamespace(domain="chat.example"),  # type: ignore[arg-type]
            guild.updated_at.isoformat(),
        )

    assert rejected.value.status_code == 404
    assert rejected.value.detail == {"code": "GUILD_MEMBER_NOT_FOUND"}
    queued.assert_not_awaited()


@pytest.mark.asyncio
async def test_remote_owner_can_delete_authority_guild_after_transfer(monkeypatch) -> None:
    guild = make_guild()
    original_owner = make_user(1)
    remote_owner = make_user(2, "remote.example")
    remote_membership = GuildMember(
        guild_id=guild.id,
        guild_domain=guild.origin_domain,
        user_id=remote_owner.id,
        user_domain=remote_owner.origin_domain,
        joined_at=datetime.now(UTC),
    )
    session = AsyncMock()
    session.scalar.return_value = None
    session.get.side_effect = [remote_owner, remote_membership]
    session.scalars.return_value = [remote_owner]
    channel_result = Mock()
    channel_result.tuples.return_value = []
    session.execute.return_value = channel_result
    monkeypatch.setattr(guild_lifecycle, "_locked_guild", AsyncMock(return_value=guild))
    monkeypatch.setattr(guild_lifecycle, "queue_guild_mutation", AsyncMock())
    monkeypatch.setattr(guild_lifecycle, "add_audit_entry", AsyncMock())
    monkeypatch.setattr(
        guild_lifecycle,
        "announcement_dependencies_exist",
        AsyncMock(return_value=False),
    )
    monkeypatch.setattr(guild_lifecycle, "wake_queued_guild_federation", AsyncMock())
    monkeypatch.setattr(guild_lifecycle, "publish_dispatch", AsyncMock())
    monkeypatch.setattr(
        guild_lifecycle,
        "_prepare_guild_content_deletion",
        AsyncMock(return_value=([], set(), set())),
    )
    terminal = AsyncMock(return_value=set())
    monkeypatch.setattr(guild_lifecycle, "queue_terminal_room_deletion", terminal)
    configured = SimpleNamespace(domain="chat.example")

    await guild_lifecycle.transfer_guild_ownership(
        EntityRef("10"),
        GuildOwnershipTransfer(owner_id="2@remote.example"),
        auth(original_owner),  # type: ignore[arg-type]
        session,
        AsyncMock(),
        AsyncMock(),
        configured,  # type: ignore[arg-type]
        guild.updated_at.isoformat(),
    )
    response = await guild_lifecycle.delete_guild(
        EntityRef("10"),
        auth(remote_owner),  # type: ignore[arg-type]
        session,
        AsyncMock(),
        configured,  # type: ignore[arg-type]
        guild.updated_at.isoformat(),
    )

    assert response.status_code == 204
    assert (guild.owner_id, guild.owner_domain) == (2, "remote.example")
    assert terminal.await_args.kwargs["actor"] is remote_owner
    session.delete.assert_awaited_once_with(guild)


@pytest.mark.asyncio
async def test_guild_delete_rejects_live_announcement_dependencies(monkeypatch) -> None:
    guild = make_guild()
    owner = make_user(1)
    session = AsyncMock()
    session.scalar.return_value = None
    channel_result = Mock()
    channel_result.tuples.return_value = [(30, "chat.example")]
    session.execute.return_value = channel_result
    monkeypatch.setattr(guild_lifecycle, "_locked_guild", AsyncMock(return_value=guild))
    dependencies = AsyncMock(return_value=True)
    monkeypatch.setattr(guild_lifecycle, "announcement_dependencies_exist", dependencies)

    with pytest.raises(HTTPException) as caught:
        await guild_lifecycle.delete_guild(
            EntityRef("10"),
            auth(owner),  # type: ignore[arg-type]
            session,
            AsyncMock(),
            SimpleNamespace(domain="chat.example"),  # type: ignore[arg-type]
            guild.updated_at.isoformat(),
        )

    assert caught.value.status_code == 409
    assert caught.value.detail == {"code": "GUILD_HAS_ANNOUNCEMENT_DEPENDENCIES"}
    dependencies.assert_awaited_once_with(session, {(30, "chat.example")})
    session.delete.assert_not_awaited()


@pytest.mark.asyncio
async def test_non_owner_cannot_delete_a_guild(monkeypatch) -> None:
    guild = make_guild()
    monkeypatch.setattr(guild_lifecycle, "_locked_guild", AsyncMock(return_value=guild))
    session = AsyncMock()

    with pytest.raises(HTTPException) as caught:
        await guild_lifecycle.delete_guild(
            EntityRef("10"),
            auth(make_user(2)),  # type: ignore[arg-type]
            session,
            AsyncMock(),
            SimpleNamespace(domain="chat.example"),  # type: ignore[arg-type]
            guild.updated_at.isoformat(),
        )

    assert caught.value.status_code == 403
    assert caught.value.detail == {"code": "GUILD_OWNER_REQUIRED"}
    session.delete.assert_not_awaited()
    session.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_remote_leave_revokes_locally_and_queues_without_peer_network(
    monkeypatch,
) -> None:
    guild = make_guild()
    guild.origin_domain = "remote.example"
    actor = make_user(2)
    member = GuildMember(
        guild_id=guild.id,
        guild_domain=guild.origin_domain,
        user_id=actor.id,
        user_domain=actor.origin_domain,
    )
    session = AsyncMock()
    session.get.return_value = member
    queued = AsyncMock()
    revoked = AsyncMock(return_value=True)
    marked_departed = AsyncMock()
    delivered = AsyncMock()
    published = AsyncMock()
    monkeypatch.setattr(guild_lifecycle, "_locked_guild", AsyncMock(return_value=guild))
    monkeypatch.setattr(
        guild_lifecycle,
        "build_envelope",
        AsyncMock(return_value={"event_id": "kcfe_leave", "type": "guild.leave.request"}),
    )
    monkeypatch.setattr(guild_lifecycle, "queue_event", queued)
    monkeypatch.setattr(guild_lifecycle, "mark_remote_guild_departed", marked_departed)
    monkeypatch.setattr(guild_lifecycle, "apply_guild_access_revocation", revoked)
    monkeypatch.setattr(guild_lifecycle, "enqueue_best_effort", delivered)
    monkeypatch.setattr(guild_lifecycle, "_publish_guild_removed", published)

    response = await guild_lifecycle.leave_guild(
        EntityRef("10@remote.example"),
        auth(actor),  # type: ignore[arg-type]
        session,
        AsyncMock(),
        SimpleNamespace(domain="chat.example"),  # type: ignore[arg-type]
        snowflake=Mock(mint=AsyncMock(return_value=9001)),
    )

    assert response.status_code == 204
    queued.assert_awaited_once()
    assert queued.await_args.args[2] == "remote.example"
    marked_departed.assert_awaited_once_with(
        session,
        SimpleNamespace(domain="chat.example"),  # type: ignore[arg-type]
        guild_id=10,
        guild_domain="remote.example",
        user_id=2,
        user_domain="chat.example",
    )
    revoked.assert_awaited_once_with(
        session,
        SimpleNamespace(domain="chat.example"),  # type: ignore[arg-type]
        guild,
        user_id=2,
        user_domain="chat.example",
    )
    session.commit.assert_awaited_once()
    delivered.assert_awaited_once()
    published.assert_awaited_once()


@pytest.mark.asyncio
async def test_local_bot_leave_cleans_installation_role_and_publishes_after_commit(
    monkeypatch,
) -> None:
    guild = make_guild()
    bot = make_user(2)
    bot.account_type = "bot"
    member = GuildMember(
        guild_id=guild.id,
        guild_domain=guild.origin_domain,
        user_id=bot.id,
        user_domain=bot.origin_domain,
        joined_at=datetime.now(UTC),
        member_version=3,
    )
    installation = BotInstallation(
        id=50,
        application_id=20,
        application_domain=guild.origin_domain,
        guild_id=guild.id,
        guild_domain=guild.origin_domain,
        bot_user_id=bot.id,
        bot_user_domain=bot.origin_domain,
        installer_id=guild.owner_id,
        installer_domain=guild.owner_domain,
        granted_scopes=[],
        granted_intents=[],
        granted_permissions=0,
        channel_restrictions=[],
        e2ee_mode="disabled",
        grant_revision=1,
        status="suspended",
        role_id=90,
        role_domain=guild.origin_domain,
    )
    order: list[str] = []

    async def commit() -> None:
        order.append("commit")

    async def publish_roles(*_args) -> None:
        order.append("roles")

    async def wake_tracker(_guild: Guild) -> None:
        order.append("tracker-wake")

    async def publish_member(*_args, **_kwargs) -> None:
        order.append("member")

    session = AsyncMock()
    session.add = Mock()
    session.get.return_value = member
    session.commit.side_effect = commit
    revoke = AsyncMock(return_value=[installation])
    cleanup = AsyncMock(return_value=[(90, guild.origin_domain)])
    monkeypatch.setattr(guild_lifecycle, "_locked_guild", AsyncMock(return_value=guild))
    monkeypatch.setattr(guild_lifecycle, "revoke_installations_for_guild_member", revoke)
    monkeypatch.setattr(guild_lifecycle, "cleanup_installation_roles", cleanup)
    monkeypatch.setattr(
        guild_lifecycle,
        "cleanup_guild_member_threads",
        AsyncMock(return_value=[]),
    )
    clear_assignees = AsyncMock(return_value=[])
    monkeypatch.setattr(guild_lifecycle, "clear_tracker_assignees", clear_assignees)
    monkeypatch.setattr(guild_lifecycle, "queue_guild_mutation", AsyncMock())
    monkeypatch.setattr(guild_lifecycle, "wake_queued_guild_federation", AsyncMock())
    monkeypatch.setattr(
        guild_lifecycle,
        "wake_tracker_membership_cleanup",
        AsyncMock(side_effect=wake_tracker),
    )
    monkeypatch.setattr(guild_lifecycle, "publish_e2ee_policy_updates", AsyncMock())
    monkeypatch.setattr(guild_lifecycle, "publish_guild_thread_member_cleanup", AsyncMock())
    monkeypatch.setattr(
        guild_lifecycle,
        "publish_deleted_installation_roles",
        AsyncMock(side_effect=publish_roles),
    )
    monkeypatch.setattr(
        guild_lifecycle,
        "_publish_guild_removed",
        AsyncMock(side_effect=publish_member),
    )

    response = await guild_lifecycle.leave_guild(
        EntityRef("10"),
        auth(bot),  # type: ignore[arg-type]
        session,
        AsyncMock(),
        SimpleNamespace(domain="chat.example", voice_enabled=False),  # type: ignore[arg-type]
        snowflake=Mock(mint=AsyncMock(return_value=9001)),
    )

    assert response.status_code == 204
    revoke.assert_awaited_once_with(
        session,
        guild_id=guild.id,
        guild_domain=guild.origin_domain,
        user_id=bot.id,
        user_domain=bot.origin_domain,
    )
    cleanup.assert_awaited_once_with(
        session,
        SimpleNamespace(domain="chat.example", voice_enabled=False),  # type: ignore[arg-type]
        guild,
        bot,
        [installation],
    )
    clear_assignees.assert_awaited_once_with(
        session,
        SimpleNamespace(domain="chat.example", voice_enabled=False),  # type: ignore[arg-type]
        guild,
        bot,
        [(bot.id, bot.origin_domain)],
    )
    session.delete.assert_awaited_once_with(member)
    assert order[0] == "commit"
    assert sorted(order) == ["commit", "member", "roles", "tracker-wake"]


@pytest.mark.asyncio
async def test_authority_leave_skips_mutations_when_member_is_already_missing(monkeypatch) -> None:
    guild = make_guild()
    remote = make_user(2, "remote.example")
    owner = make_user(1)
    member = GuildMember(
        guild_id=guild.id,
        guild_domain=guild.origin_domain,
        user_id=remote.id,
        user_domain=remote.origin_domain,
    )
    session = AsyncMock()
    session.add = Mock()

    async def get_model(model: object, key: object) -> object | None:
        if model is GuildMember and key == (
            guild.id,
            guild.origin_domain,
            remote.id,
            remote.origin_domain,
        ):
            return member
        if model is User and key == (guild.owner_id, guild.owner_domain):
            return owner
        if model is User and key == (remote.id, remote.origin_domain):
            return remote
        return None

    session.get.side_effect = get_model
    session.scalar.side_effect = [None, guild, owner]
    queue_revocation = AsyncMock()
    queue_mutation = AsyncMock()
    installation = BotInstallation(
        id=50,
        application_id=20,
        application_domain="remote.example",
        guild_id=guild.id,
        guild_domain=guild.origin_domain,
        bot_user_id=remote.id,
        bot_user_domain=remote.origin_domain,
        installer_id=owner.id,
        installer_domain=owner.origin_domain,
        granted_scopes=[],
        granted_intents=[],
        granted_permissions=0,
        channel_restrictions=[],
        e2ee_mode="disabled",
        grant_revision=1,
        status="suspended",
        role_id=90,
        role_domain=guild.origin_domain,
    )
    revoke = AsyncMock(return_value=[installation])
    cleanup = AsyncMock(return_value=[(90, guild.origin_domain)])
    order = Mock()
    order.attach_mock(queue_revocation, "revocation")
    order.attach_mock(cleanup, "cleanup")
    monkeypatch.setattr(federation, "queue_guild_access_revocation", queue_revocation)
    monkeypatch.setattr(federation, "queue_guild_mutation", queue_mutation)
    monkeypatch.setattr(federation, "revoke_installations_for_guild_member", revoke)
    monkeypatch.setattr(federation, "cleanup_installation_roles", cleanup)
    monkeypatch.setattr(
        federation,
        "cleanup_guild_member_threads",
        AsyncMock(return_value=[]),
    )
    clear_assignees = AsyncMock(return_value=[])
    monkeypatch.setattr(federation, "clear_tracker_assignees", clear_assignees)

    assert await federation._apply_authoritative_guild_leave(
        session,
        SimpleNamespace(domain="chat.example"),  # type: ignore[arg-type]
        guild,
        user_id=remote.id,
        user_domain=remote.origin_domain,
        missing_ok=False,
        snowflake=Mock(mint=AsyncMock(return_value=9001)),
    ) == (True, [(90, guild.origin_domain)], [])
    audit = session.add.call_args.args[0]
    assert audit.action_type == 1001
    assert (audit.actor_id, audit.actor_domain) == (remote.id, remote.origin_domain)
    assert audit.target_ref["username"] == remote.username
    session.delete.assert_awaited_once_with(member)
    revoke.assert_awaited_once()
    cleanup.assert_awaited_once_with(
        session,
        SimpleNamespace(domain="chat.example"),  # type: ignore[arg-type]
        guild,
        owner,
        [installation],
    )
    assert [call[0] for call in order.mock_calls] == ["revocation", "cleanup"]
    queue_revocation.assert_awaited_once()
    queue_mutation.assert_awaited_once()
    clear_assignees.assert_awaited_once_with(
        session,
        SimpleNamespace(domain="chat.example"),  # type: ignore[arg-type]
        guild,
        owner,
        [(remote.id, remote.origin_domain)],
    )

    session.reset_mock()
    session.get.side_effect = lambda _model, _key: None
    assert await federation._apply_authoritative_guild_leave(
        session,
        SimpleNamespace(domain="chat.example"),  # type: ignore[arg-type]
        guild,
        user_id=remote.id,
        user_domain=remote.origin_domain,
        missing_ok=True,
        snowflake=Mock(mint=AsyncMock(return_value=9001)),
    ) == (False, [], [])
    session.add.assert_not_called()
    session.delete.assert_not_awaited()

    revoke.assert_awaited_once()
    cleanup.assert_awaited_once()
    queue_revocation.assert_awaited_once()
    queue_mutation.assert_awaited_once()
    clear_assignees.assert_awaited_once()


@pytest.mark.asyncio
async def test_direct_authoritative_leave_publishes_role_cleanup_only_after_commit(
    monkeypatch,
) -> None:
    guild = make_guild()
    order: list[str] = []

    async def commit() -> None:
        order.append("commit")

    async def wake(_guild: Guild) -> None:
        order.append("wake")

    async def publish_roles(*_args) -> None:
        order.append("roles")

    async def publish_member(*_args) -> None:
        order.append("member")

    session = SimpleNamespace(
        scalar=AsyncMock(return_value=guild),
        commit=AsyncMock(side_effect=commit),
    )
    applied = AsyncMock(return_value=(True, [(90, guild.origin_domain)], []))
    monkeypatch.setattr(federation, "require_guild_federation_access", Mock())
    monkeypatch.setattr(federation, "enforce_federation_route_rate_limit", AsyncMock())
    monkeypatch.setattr(federation, "_apply_authoritative_guild_leave", applied)
    monkeypatch.setattr(
        federation,
        "wake_tracker_membership_cleanup",
        AsyncMock(side_effect=wake),
    )
    monkeypatch.setattr(
        federation,
        "publish_deleted_installation_roles",
        AsyncMock(side_effect=publish_roles),
    )
    monkeypatch.setattr(
        federation,
        "publish_dispatch",
        AsyncMock(side_effect=publish_member),
    )
    monkeypatch.setattr(federation, "publish_e2ee_policy_updates", AsyncMock())
    monkeypatch.setattr(federation, "publish_guild_thread_member_cleanup", AsyncMock())

    response = await federation.federation_guild_leave(
        guild.id,
        GuildLeaveRequest(user={"id": "2", "domain": "remote.example"}),
        SimpleNamespace(origin="remote.example", silenced=False),  # type: ignore[arg-type]
        session,  # type: ignore[arg-type]
        AsyncMock(),
        SimpleNamespace(domain="chat.example"),  # type: ignore[arg-type]
        snowflake=Mock(mint=AsyncMock(return_value=9001)),
    )

    assert response.status_code == 204
    assert order[0] == "commit"
    assert sorted(order) == ["commit", "member", "roles", "wake"]
    applied.assert_awaited_once_with(
        session,
        SimpleNamespace(domain="chat.example"),  # type: ignore[arg-type]
        guild,
        user_id=2,
        user_domain="remote.example",
        missing_ok=False,
        snowflake=ANY,
        e2ee_policy_channels=[],
    )


@pytest.mark.parametrize(
    ("account_type", "disabled_at"),
    [("bot", None), ("human", datetime.now(UTC))],
)
@pytest.mark.asyncio
async def test_ownership_transfer_rejects_bot_or_disabled_target(
    monkeypatch,
    account_type: str,
    disabled_at: datetime | None,
) -> None:
    guild = make_guild()
    owner = make_user(1)
    target = make_user(2)
    target.account_type = account_type
    target.disabled_at = disabled_at
    member = GuildMember(
        guild_id=guild.id,
        guild_domain=guild.origin_domain,
        user_id=target.id,
        user_domain=target.origin_domain,
        joined_at=datetime.now(UTC),
    )
    session = AsyncMock()
    session.get.side_effect = [target, member]
    monkeypatch.setattr(guild_lifecycle, "_locked_guild", AsyncMock(return_value=guild))

    with pytest.raises(HTTPException) as caught:
        await guild_lifecycle.transfer_guild_ownership(
            EntityRef("10"),
            GuildOwnershipTransfer(owner_id="2"),
            auth(owner),  # type: ignore[arg-type]
            session,
            AsyncMock(),
            AsyncMock(),
            SimpleNamespace(domain="chat.example"),  # type: ignore[arg-type]
            guild.updated_at.isoformat(),
        )

    assert caught.value.status_code == 404
    assert caught.value.detail == {"code": "GUILD_MEMBER_NOT_FOUND"}
    session.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_guild_mutation_takes_terminal_fence_before_guild_row(monkeypatch):
    order = []
    guild = make_guild()

    async def terminal(*_args):
        order.append("terminal")

    async def row(_statement):
        order.append("guild")
        return guild

    monkeypatch.setattr(guild_lifecycle, "lock_terminal_room", terminal)
    assert (
        await guild_lifecycle._locked_guild(
            SimpleNamespace(scalar=row),
            SimpleNamespace(domain="chat.example"),
            EntityRef("10@chat.example"),
        )
        is guild
    )
    assert order == ["terminal", "guild"]


@pytest.mark.asyncio
async def test_guild_deletion_selects_only_its_own_expression_and_role_media(
    postgres_schema,
) -> None:
    from sqlalchemy import text

    guild = make_guild()
    for table in (
        "attachments",
        "channels",
        "messages",
        "emojis",
        "stickers",
        "roles",
        "media_tombstone_destinations",
    ):
        await postgres_schema.execute(
            text(f"CREATE TABLE {table} AS TABLE public.{table} WITH NO DATA")
        )
    for guild_id in (guild.id, guild.id + 1):
        for offset, (table, suffix) in enumerate(
            (("emojis", ""), ("stickers", ""), ("roles", ":icon"))
        ):
            resource = guild_id * 10 + offset
            await postgres_schema.execute(
                text(
                    f"INSERT INTO {table}(id,origin_domain,guild_id,guild_domain) "  # noqa: S608
                    "VALUES (:id,:domain,:guild,:domain)"
                ),
                {"id": resource, "domain": guild.origin_domain, "guild": guild_id},
            )
            await postgres_schema.execute(
                text(
                    "INSERT INTO attachments(id,origin_domain,asset_binding) "
                    "VALUES (:id,:domain,:binding)"
                ),
                {
                    "id": resource,
                    "domain": guild.origin_domain,
                    "binding": f"{table[:-1]}:{guild.origin_domain}:{resource}{suffix}",
                },
            )
    selected = await postgres_schema.execute(guild_lifecycle._guild_content_attachment_refs(guild))
    assert set(selected.tuples()) == {
        (guild.id * 10 + offset, guild.origin_domain) for offset in range(3)
    }
