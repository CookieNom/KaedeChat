from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import create_engine
from starlette.requests import Request

from app.admin import report_enforcement
from app.admin.auth import ROLE_CAPABILITIES, AdminPrincipal, require_manageable_account
from app.api import admin_portal
from app.api.admin_portal import ReportActionCreate, ReportPatch, report_subject_ref
from app.api.dependencies import suspension_blocks_request
from app.auth.account_status import (
    account_is_banned,
    account_is_suspended,
    account_is_temporarily_suspended,
)
from app.db.bot_models import AbuseReport, InstanceAdminGrant
from app.db.models import Attachment, InstanceUserRestriction, Message, User
from app.federation.terminal_rooms import lock_terminal_room


@pytest.mark.asyncio
async def test_prior_reports_count_only_earlier_visible_cases_for_the_same_account() -> None:
    with create_engine("sqlite://").connect() as connection:
        connection.exec_driver_sql("CREATE TABLE child_safety_reports (report_id INTEGER)")
        connection.exec_driver_sql("INSERT INTO child_safety_reports VALUES (4)")
        connection.exec_driver_sql("""
            CREATE TABLE abuse_reports (
              id INTEGER, target_type TEXT, target_ref TEXT, evidence TEXT, status TEXT,
              created_at INTEGER DEFAULT 1, source TEXT DEFAULT 'user', category TEXT DEFAULT 'spam'
            )
        """)
        connection.exec_driver_sql("""
            INSERT INTO abuse_reports (id, target_type, target_ref, evidence, status) VALUES
            (1, 'message', '91', '{"author_ref":"7@home.test"}', 'action_taken'),
            (2, 'attachment', '92', '{"uploader_ref":"7@home.test"}', 'false_report'),
            (3, 'user', '7@remote.test', '{}', 'action_taken'),
            (4, 'user', '7', '{}', 'action_taken'),
            (5, 'user', '7', '{}', 'in_review'),
            (6, 'user', '7@home.test', '{}', 'duplicate'),
            (7, 'user', '7@home.test', '{}', 'submitted')
        """)
        session = AsyncMock()
        session.execute.side_effect = connection.execute
        page = [
            AbuseReport(id=5, target_type="user", target_ref="7"),
            AbuseReport(id=7, target_type="user", target_ref="7@home.test"),
        ]
        counts = await admin_portal.prior_report_counts(session, page, "home.test")
    assert counts[5] == {
        "action_taken": 1,
        "false_report": 1,
        "open": 0,
        "duplicate": 0,
        "closed_no_action": 0,
    }
    assert counts[7] == {**counts[5], "open": 1, "duplicate": 1}


def test_report_enforcement_requires_an_action_and_meaningful_reason() -> None:
    with pytest.raises(ValidationError):
        ReportActionCreate(reason="reviewed")
    with pytest.raises(ValidationError):
        ReportActionCreate(account_action="suspend_24h", reason="   ")

    action = ReportActionCreate(
        account_action="suspend_7d",
        message_action="delete_24h",
        reason="  repeated harassment  ",
    )

    assert action.reason == "repeated harassment"


@pytest.mark.parametrize(
    "status",
    [
        "submitted",
        "triaged",
        "in_review",
        "awaiting_remote",
        "needs_information",
        "action_taken",
        "closed_no_action",
        "false_report",
        "duplicate",
        "reopened",
    ],
)
def test_report_patch_accepts_every_persisted_queue_status(status: str) -> None:
    patch = ReportPatch.model_validate({"status": status})

    assert patch.status == status


@pytest.mark.parametrize(
    ("target_type", "target_ref", "evidence", "expected"),
    [
        ("user", "7@local.test", {}, "7@local.test"),
        ("message", "99@local.test", {"author_ref": "7@local.test"}, "7@local.test"),
        (
            "attachment",
            "88@local.test",
            {"uploader_ref": "7@local.test"},
            "7@local.test",
        ),
        ("guild", "1@local.test", {}, None),
    ],
)
def test_report_subject_ref_finds_the_account_that_can_be_actioned(
    target_type: str,
    target_ref: str,
    evidence: dict[str, object],
    expected: str | None,
) -> None:
    report = cast(
        AbuseReport,
        SimpleNamespace(target_type=target_type, target_ref=target_ref, evidence=evidence),
    )

    assert report_subject_ref(report) == expected


def test_expired_temporary_suspension_restores_account_access() -> None:
    now = datetime(2026, 8, 25, tzinfo=UTC)
    active = SimpleNamespace(disabled_at=None, suspended_until=now - timedelta(seconds=1))
    temporary = SimpleNamespace(disabled_at=None, suspended_until=now + timedelta(hours=1))
    permanent = SimpleNamespace(disabled_at=now, suspended_until=None)

    assert account_is_suspended(active, now=now) is False
    assert account_is_suspended(temporary, now=now) is True
    assert account_is_suspended(permanent, now=now) is True
    assert account_is_temporarily_suspended(temporary, now=now) is True
    assert account_is_banned(temporary) is False
    assert account_is_banned(permanent) is True


@pytest.mark.parametrize(
    ("method", "path", "blocked"),
    [
        ("GET", "/api/v1/channels/1/messages", False),
        ("POST", "/api/v1/channels/1/messages", True),
        ("POST", "/api/v1/channels/1/messages/2/reactions", True),
        ("POST", "/api/v1/auth/logout", False),
        ("POST", "/api/v1/reports", False),
        ("PUT", "/api/v1/reports/1/attachment-evidence", False),
    ],
)
def test_suspended_account_request_policy(method: str, path: str, blocked: bool) -> None:
    request = Request({"type": "http", "method": method, "path": path, "headers": []})

    assert suspension_blocks_request(request) is blocked


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "target_type, protected, code",
    [
        ("bot", False, "ADMIN_CAPABILITY_REQUIRED"),
        ("human", True, "ADMIN_TARGET_PROTECTED"),
        ("human", False, None),
    ],
)
async def test_trust_safety_enforcement_respects_operator_and_bot_grants(
    target_type, protected, code
):
    principal = AdminPrincipal(
        cast(User, None), frozenset({"trust_safety"}), ROLE_CAPABILITIES["trust_safety"]
    )
    target = User(id=7, origin_domain="local.test", is_local=True, account_type=target_type)
    session = SimpleNamespace(scalar=AsyncMock(return_value=1 if protected else None))
    if code is None:
        await require_manageable_account(session, principal, target)
    else:
        with pytest.raises(HTTPException) as error:
            await require_manageable_account(session, principal, target)
        assert error.value.detail["code"] == code


@pytest.mark.asyncio
@pytest.mark.parametrize("expired", [True, False])
async def test_owner_restores_prior_operator_grant_in_place(expired, monkeypatch):
    now = datetime.now(UTC)
    target = User(id=7, origin_domain="local.test", is_local=True, account_type="human")
    grant = InstanceAdminGrant(
        id=9,
        role="auditor",
        generation=3,
        created_at=now,
        expires_at=now if expired else None,
        revoked_at=None if expired else now,
    )
    session = SimpleNamespace(
        get=AsyncMock(return_value=target), scalar=AsyncMock(return_value=grant), commit=AsyncMock()
    )
    principal = AdminPrincipal(
        User(id=1, origin_domain="local.test"), frozenset({"owner"}), frozenset({"*"})
    )
    monkeypatch.setattr(admin_portal, "audit", AsyncMock())
    result = await admin_portal.add_operator(
        admin_portal.AdminGrantCreate(user_ref="7@local.test", role="auditor"),
        principal,
        session,
        FakeSnowflake(),
        SimpleNamespace(domain="local.test"),
    )
    assert result["id"] == "9" and result["generation"] == "4"
    assert grant.revoked_at is grant.expires_at is None
    assert grant.granted_by_id == 1


class FakeSnowflake:
    async def mint(self) -> int:
        return 123


async def test_purge_allows_inflight_media_publish_without_deleting_unlocked_messages(
    media_channel_sessions, wait_for_postgres_lock, monkeypatch
) -> None:
    sessions, domain = media_channel_sessions
    monkeypatch.setattr(admin_portal, "audit", AsyncMock())
    monkeypatch.setattr(admin_portal, "publish_message_purge", AsyncMock())
    monkeypatch.setattr(report_enforcement, "queue_guild_mutation", AsyncMock())

    def message(identifier: int) -> Message:
        return Message(
            id=identifier,
            origin_domain=domain,
            channel_id=31,
            channel_domain=domain,
            author_id=20,
            author_domain=domain,
            content="message",
        )

    async with sessions.begin() as seed:
        seed.add(
            AbuseReport(
                id=44,
                reporter_id=20,
                reporter_domain=domain,
                reporter_is_local=True,
                target_type="user",
                target_ref=f"20@{domain}",
                category="spam",
            )
        )
        seed.add(message(40))

    async with sessions() as publisher, sessions() as api:
        actor = await api.get(User, (20, domain))
        await lock_terminal_room(publisher, "guild", 30, domain)
        async with asyncio.TaskGroup() as group:
            purge = group.create_task(
                admin_portal.enforce_report(
                    44,
                    ReportActionCreate(message_action="delete_all", reason="spam"),
                    AdminPrincipal(actor, frozenset({"owner"}), frozenset({"*"})),
                    api,
                    AsyncMock(),
                    FakeSnowflake(),
                    SimpleNamespace(domain=domain, access_token_ttl_seconds=60),
                )
            )
            await wait_for_postgres_lock(api.bind, purge)
            # Publishing must still be able to validate the author and uploader
            # foreign keys while the purge is waiting for the room.
            publisher.add(message(41))
            await publisher.flush()
            publisher.add(
                Attachment(
                    id=81,
                    origin_domain=domain,
                    uploader_id=20,
                    uploader_domain=domain,
                    message_id=41,
                    message_domain=domain,
                    filename="media.png",
                    content_type="image/png",
                    object_key="media-upload",
                    size=128,
                )
            )
            await publisher.commit()
        assert purge.result()["enforcement"]["messages_deleted"] == 1
        assert (await publisher.get(Message, (40, domain))).deleted_at is not None
        assert (await publisher.get(Message, (41, domain))).deleted_at is None


class FakeTokenStore:
    revoked: list[str] = []

    def __init__(self, _redis: object, _ttl: int) -> None:
        self.revoked = []
        FakeTokenStore.revoked = self.revoked

    async def revoke_session(self, session_id: str) -> None:
        self.revoked.append(session_id)


class FakeSession:
    def __init__(self, report: AbuseReport, target: User) -> None:
        self.report = report
        self.target = target
        self.added: list[object] = []
        self.committed = False
        self.refreshed = False

    async def get(self, model: type[object], key: object, **_kwargs: object) -> object | None:
        if model is AbuseReport:
            return self.report
        if model is User:
            return self.target
        return None

    async def scalar(self, _statement: object) -> None:
        return None

    async def scalars(self, _statement: object) -> list[str]:
        return ["session-one", "session-two"]

    def add(self, value: object) -> None:
        self.added.append(value)

    async def commit(self) -> None:
        self.committed = True
        # Model SQLAlchemy expiring the database-generated ON UPDATE value.
        self.report.updated_at = None

    async def refresh(self, value: object) -> None:
        assert value is self.report
        self.report.updated_at = datetime(2026, 8, 25, 12, 0, 1, tzinfo=UTC)
        self.refreshed = True


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["closed_no_action", "false_report"])
async def test_closing_report_refreshes_database_managed_timestamp(
    monkeypatch: pytest.MonkeyPatch,
    outcome: str,
) -> None:
    now = datetime(2026, 8, 25, 12, tzinfo=UTC)
    report = cast(
        AbuseReport,
        SimpleNamespace(
            id=43,
            target_type="message",
            target_ref="99@local.test",
            evidence={"author_ref": "7@local.test"},
            message_ref="99@local.test",
            source="user",
            reporter_id=9,
            reporter_domain="local.test",
            category="harassment",
            description="abuse",
            encryption_mode="plaintext",
            status="in_review",
            assigned_admin_id=None,
            assigned_admin_domain=None,
            resolution=None,
            created_at=now,
            updated_at=now,
            resolved_at=None,
        ),
    )
    target = cast(User, SimpleNamespace(id=7, origin_domain="local.test"))
    session = FakeSession(report, target)
    actor = cast(User, SimpleNamespace(id=1, origin_domain="local.test"))
    principal = AdminPrincipal(actor, frozenset({"trust_safety"}), frozenset({"*"}))
    monkeypatch.setattr(admin_portal, "audit", AsyncMock())

    result = await admin_portal.patch_report(
        43,
        ReportPatch.model_validate({"status": outcome, "resolution": "reviewed"}),
        principal,
        cast(Any, session),
        cast(Any, FakeSnowflake()),
    )

    assert result["status"] == outcome
    assert result["updated_at"] == "2026-08-25T12:00:01+00:00"
    assert report.resolved_at is not None
    assert session.refreshed is True

    closed_at = report.resolved_at
    for status in (outcome, "reopened"):
        await admin_portal.patch_report(
            43,
            ReportPatch.model_validate({"status": status, "resolution": "updated note"}),
            principal,
            cast(Any, session),
            cast(Any, FakeSnowflake()),
        )
        assert report.resolved_at == (closed_at if status == outcome else None)


@pytest.mark.asyncio
async def test_permanent_report_suspension_closes_case_and_revokes_sessions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime(2026, 8, 25, 12, tzinfo=UTC)
    report = cast(
        AbuseReport,
        SimpleNamespace(
            id=44,
            target_type="user",
            target_ref="7@local.test",
            evidence={},
            message_ref=None,
            source="user",
            reporter_id=9,
            reporter_domain="local.test",
            category="harassment",
            description="abuse",
            encryption_mode="plaintext",
            status="submitted",
            assigned_admin_id=None,
            assigned_admin_domain=None,
            resolution=None,
            created_at=now,
            updated_at=now,
            resolved_at=None,
        ),
    )
    target = cast(
        User,
        SimpleNamespace(
            id=7,
            origin_domain="local.test",
            is_local=True,
            account_type="human",
            disabled_at=None,
            suspended_until=None,
        ),
    )
    actor = cast(User, SimpleNamespace(id=1, origin_domain="local.test"))
    principal = AdminPrincipal(actor, frozenset({"trust_safety"}), frozenset({"*"}))
    session = FakeSession(report, target)
    monkeypatch.setattr(admin_portal, "AccessTokenStore", FakeTokenStore)

    result = await admin_portal.enforce_report(
        44,
        ReportActionCreate(account_action="suspend_permanent", reason="confirmed abuse"),
        principal,
        cast(Any, session),
        cast(Any, object()),
        cast(Any, FakeSnowflake()),
        cast(Any, SimpleNamespace(domain="local.test", access_token_ttl_seconds=900)),
    )

    assert target.disabled_at is not None
    assert target.suspended_until is None
    assert report.status == "action_taken"
    assert report.resolution == "confirmed abuse"
    assert session.committed is True
    assert FakeTokenStore.revoked == ["session-one", "session-two"]
    assert cast(dict[str, object], result["enforcement"])["permanently_suspended"] is True


@pytest.mark.asyncio
async def test_remote_report_ban_is_owned_locally_and_removes_local_memberships(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime(2026, 8, 25, 12, tzinfo=UTC)
    report = cast(
        AbuseReport,
        SimpleNamespace(
            id=45,
            target_type="user",
            target_ref="8@remote.test",
            evidence={},
            message_ref=None,
            source="user",
            reporter_id=9,
            reporter_domain="local.test",
            category="harassment",
            description="abuse",
            encryption_mode="plaintext",
            status="submitted",
            assigned_admin_id=None,
            assigned_admin_domain=None,
            resolution=None,
            created_at=now,
            updated_at=now,
            resolved_at=None,
        ),
    )
    target = cast(
        User,
        SimpleNamespace(
            id=8,
            origin_domain="remote.test",
            is_local=False,
            account_type="human",
            disabled_at=None,
            suspended_until=None,
        ),
    )
    actor = cast(User, SimpleNamespace(id=1, origin_domain="local.test"))
    principal = AdminPrincipal(actor, frozenset({"trust_safety"}), frozenset({"*"}))
    session = FakeSession(report, target)
    removals = [SimpleNamespace()]
    redis = object()
    settings = SimpleNamespace(domain="local.test", access_token_ttl_seconds=900)
    remove_memberships = AsyncMock(return_value=removals)
    publish_removals = AsyncMock()
    monkeypatch.setattr(admin_portal, "remove_remote_user_from_local_guilds", remove_memberships)
    monkeypatch.setattr(admin_portal, "publish_remote_user_guild_removals", publish_removals)

    result = await admin_portal.enforce_report(
        45,
        ReportActionCreate(account_action="ban_permanent", reason="confirmed abuse"),
        principal,
        cast(Any, session),
        cast(Any, redis),
        cast(Any, FakeSnowflake()),
        cast(Any, settings),
    )

    restriction = next(item for item in session.added if isinstance(item, InstanceUserRestriction))
    assert restriction.restriction_type == "banned"
    assert restriction.expires_at is None
    assert (restriction.user_id, restriction.user_domain) == (8, "remote.test")
    assert (restriction.actor_id, restriction.actor_domain) == (1, "local.test")
    assert restriction.reason == "confirmed abuse"
    remove_memberships.assert_awaited_once_with(session, settings, actor, target)
    publish_removals.assert_awaited_once_with(session, redis, settings, removals, target)
    enforcement = cast(dict[str, object], result["enforcement"])
    assert enforcement["banned"] is True
    assert enforcement["guild_memberships_removed"] == 1
