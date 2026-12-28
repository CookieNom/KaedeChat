from __future__ import annotations

import asyncio
import hashlib
import json
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import HTTPException, Response
from pydantic import ValidationError
from sqlalchemy import create_engine

from app.admin import report_emojis
from app.admin.auth import AdminPrincipal
from app.api import admin_portal
from app.api.admin_portal import (
    ReportAttachmentEvidenceCommit,
    ReportAttachmentEvidenceTicketCreate,
    ReportCreate,
    report_attachment_evidence,
    report_message_evidence,
    report_payload,
)
from app.core.types import EntityRef
from app.db.bot_models import AbuseReport, ReportEmojiImage
from app.db.models import Attachment, MediaTombstoneSource, Message, User
from app.federation.security import FederationPrincipal
from app.media.jobs import update_report_evidence_status
from app.media.photodna import PhotoDNAFinding, PhotoDNAMatchFlag


def report_message(*, e2ee: dict[str, object] | None, content: str | None) -> Message:
    return cast(
        Message,
        SimpleNamespace(
            author_id=7,
            author_domain="alpha.localhost",
            channel_id=11,
            channel_domain="beta.localhost",
            created_at=datetime(2026, 8, 17, 12, 30, tzinfo=UTC),
            content=content,
            e2ee=e2ee,
        ),
    )


@pytest.mark.parametrize(
    "version,content,acknowledged",
    [(1, None, False), (2, None, True), (2, "", False)],
    ids=["no-consent", "unavailable-decryption", "empty-without-consent"],
)
def test_e2ee_report_requires_explicit_decrypted_disclosure(
    version: int, content: str | None, acknowledged: bool
) -> None:
    message = report_message(e2ee={"version": version, "ciphertext": "opaque"}, content=None)

    with pytest.raises(HTTPException) as raised:
        report_message_evidence(
            message,
            disclosed_content=content,
            disclosure_acknowledged=acknowledged,
        )

    assert raised.value.status_code == 422
    assert cast(dict[str, Any], raised.value.detail)["code"] == "E2EE_REPORT_DISCLOSURE_REQUIRED"


def test_e2ee_report_stores_reporter_supplied_text_and_ciphertext_fingerprint() -> None:
    envelope = {"ciphertext": "opaque", "version": 1}
    message = report_message(e2ee=envelope, content=None)

    evidence, mode = report_message_evidence(
        message,
        disclosed_content="decrypted on the reporting device",
        disclosure_acknowledged=True,
    )

    canonical = json.dumps(
        envelope,
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode()
    assert mode == "e2ee_user_disclosed"
    assert evidence == {
        "author_ref": "7@alpha.localhost",
        "channel_ref": "11@beta.localhost",
        "created_at": "2026-08-17T12:30:00+00:00",
        "content": "decrypted on the reporting device",
        "ciphertext_sha256": hashlib.sha256(canonical).hexdigest(),
        "disclosure": {
            "source": "reporter_client_decrypted",
            "reporter_acknowledged": True,
            "server_verified": False,
        },
    }


def test_e2ee_attachment_only_report_accepts_explicit_empty_decrypted_evidence() -> None:
    envelope = {"ciphertext": "opaque", "version": 2}
    message = report_message(e2ee=envelope, content=None)
    payload = ReportCreate(
        target_type="message",
        target_ref="1@alpha.localhost",
        message_ref="1@alpha.localhost",
        category="illegal_content",
        disclosed_content="",
        disclosure_acknowledged=True,
    )

    evidence, mode = report_message_evidence(
        message,
        disclosed_content=payload.disclosed_content,
        disclosure_acknowledged=payload.disclosure_acknowledged,
    )

    assert mode == "e2ee_user_disclosed"
    assert evidence["content"] == ""
    assert cast(dict[str, Any], evidence["disclosure"])["reporter_acknowledged"] is True


async def test_report_downgrade_refuses_to_lose_disclosure_mode(postgres_schema) -> None:
    import importlib

    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy import text

    migration = importlib.import_module("migrations.versions.b97ea46d35c1_report_encryption_mode")

    def check_rollback(connection):
        with Operations.context(MigrationContext.configure(connection)):
            connection.execute(text("CREATE TABLE abuse_reports (encryption_mode varchar(16))"))
            migration.upgrade()
            connection.execute(text("INSERT INTO abuse_reports VALUES ('e2ee_user_disclosed')"))
            with pytest.raises(RuntimeError, match="disclosed E2EE evidence"):
                migration.downgrade()
            mode = text("SELECT encryption_mode FROM abuse_reports")
            assert connection.scalar(mode) == "e2ee_user_disclosed"
            connection.execute(text("UPDATE abuse_reports SET encryption_mode = 'e2ee_metadata'"))
            migration.downgrade()
            assert connection.scalar(mode) == "e2ee_metadata"

    await postgres_schema.run_sync(check_rollback)


@pytest.mark.parametrize("content", ["replacement", ""], ids=["nonempty", "empty"])
def test_plaintext_report_rejects_unnecessary_disclosed_content(content: str) -> None:
    message = report_message(e2ee=None, content="server-readable")

    with pytest.raises(HTTPException) as raised:
        report_message_evidence(
            message,
            disclosed_content=content,
            disclosure_acknowledged=True,
        )

    assert cast(dict[str, Any], raised.value.detail)["code"] == "REPORT_DISCLOSURE_UNEXPECTED"


def test_message_report_bundles_all_attachments_and_highlights_context_attachment() -> None:
    timestamp = datetime(2026, 8, 25, 15, tzinfo=UTC)
    message = report_message(e2ee=None, content="message with media")
    attachments = [
        cast(
            Attachment,
            SimpleNamespace(
                id=9,
                origin_domain="alpha.localhost",
                uploader_id=7,
                uploader_domain="alpha.localhost",
                created_at=timestamp,
                filename="photo.png",
                content_type="image/png",
                detected_content_type="image/png",
                size=1234,
                encryption_mode="plaintext",
            ),
        ),
        cast(
            Attachment,
            SimpleNamespace(
                id=10,
                origin_domain="alpha.localhost",
                uploader_id=7,
                uploader_domain="alpha.localhost",
                created_at=timestamp,
                filename="clip.mp4",
                content_type="video/mp4",
                detected_content_type="video/mp4",
                size=5678,
                encryption_mode="plaintext",
            ),
        ),
    ]

    evidence, mode = report_message_evidence(
        message,
        disclosed_content=None,
        disclosure_acknowledged=False,
        attachments=attachments,
        focused_attachment=attachments[1],
    )

    assert mode == "plaintext"
    assert evidence["content"] == "message with media"
    assert [
        item["attachment_ref"] for item in cast(list[dict[str, Any]], evidence["attachments"])
    ] == [
        "9@alpha.localhost",
        "10@alpha.localhost",
    ]
    assert evidence["attachment_ref"] == "10@alpha.localhost"
    assert evidence["content_type"] == "video/mp4"


def test_focused_attachment_is_only_valid_for_message_reports() -> None:
    with pytest.raises(ValidationError):
        ReportCreate(
            target_type="attachment",
            target_ref="9@alpha.localhost",
            message_ref="1@alpha.localhost",
            focused_attachment_ref="9@alpha.localhost",
            category="spam",
        )


def test_report_schema_rejects_whitespace_only_disclosure() -> None:
    with pytest.raises(ValidationError):
        ReportCreate(
            target_type="message",
            target_ref="1@alpha.localhost",
            message_ref="1@alpha.localhost",
            category="spam",
            disclosed_content="   ",
            disclosure_acknowledged=True,
        )


def test_attachment_report_schema_carries_its_containing_message() -> None:
    payload = ReportCreate(
        target_type="attachment",
        target_ref="9@alpha.localhost",
        message_ref="1@alpha.localhost",
        category="illegal_content",
    )

    assert payload.target_type == "attachment"
    assert str(payload.message_ref) == "1@alpha.localhost"


@pytest.mark.parametrize(
    ("message_e2ee", "attachment_encryption", "expected_mode", "includes_content"),
    [
        (None, "plaintext", "plaintext", True),
        ({"ciphertext": "opaque"}, "e2ee", "e2ee_metadata", False),
    ],
)
def test_attachment_report_retains_only_server_verified_metadata(
    message_e2ee: dict[str, object] | None,
    attachment_encryption: str,
    expected_mode: str,
    includes_content: bool,
) -> None:
    timestamp = datetime(2026, 8, 25, 15, tzinfo=UTC)
    message = cast(
        Message,
        SimpleNamespace(
            id=1,
            origin_domain="alpha.localhost",
            author_id=7,
            author_domain="alpha.localhost",
            channel_id=2,
            channel_domain="alpha.localhost",
            content="message context" if message_e2ee is None else None,
            e2ee=message_e2ee,
            created_at=timestamp,
        ),
    )
    attachment = cast(
        Attachment,
        SimpleNamespace(
            id=9,
            origin_domain="alpha.localhost",
            uploader_id=7,
            uploader_domain="alpha.localhost",
            created_at=timestamp,
            filename="encrypted-file" if attachment_encryption == "e2ee" else "video.mp4",
            content_type=(
                "application/octet-stream" if attachment_encryption == "e2ee" else "video/mp4"
            ),
            detected_content_type=None,
            size=1234,
            encryption_mode=attachment_encryption,
        ),
    )

    evidence, mode = report_attachment_evidence(message, attachment)

    assert mode == expected_mode
    assert evidence["attachment_ref"] == "9@alpha.localhost"
    assert evidence["uploader_ref"] == "7@alpha.localhost"
    assert ("content" in evidence) is includes_content
    assert "content_sha256" not in evidence
    assert "object_key" not in evidence


class AttachmentReportSession:
    def __init__(self, message: Message, attachment: Attachment) -> None:
        self.message = message
        self.attachment = attachment
        self.added: AbuseReport | None = None

    async def get(self, model: type[object], key: object) -> object | None:
        if model is Message:
            return self.message
        if model is Attachment:
            return self.attachment
        return None

    def add(self, report: AbuseReport) -> None:
        self.added = report

    async def commit(self) -> None:
        assert self.added is not None
        timestamp = datetime(2026, 8, 25, 16, tzinfo=UTC)
        self.added.created_at = timestamp
        self.added.updated_at = timestamp


class ReportSnowflake:
    async def mint(self) -> int:
        return 123


class ReportAttachmentPreviewSession:
    def __init__(self, report: AbuseReport, attachment: Attachment | None) -> None:
        self.report = report
        self.attachment = attachment
        self.committed = False

    async def get(
        self,
        model: type[object],
        key: object,
        **_kwargs: object,
    ) -> object | None:
        if model is AbuseReport:
            return self.report
        if model is Attachment:
            return self.attachment
        if model is MediaTombstoneSource:
            return None
        return None

    async def commit(self) -> None:
        self.committed = True


@pytest.mark.asyncio
async def test_create_attachment_report_validates_message_binding_and_stores_metadata(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    timestamp = datetime(2026, 8, 25, 15, tzinfo=UTC)
    reporter = SimpleNamespace(
        id=4,
        origin_domain="alpha.localhost",
        is_local=True,
        account_type="human",
    )
    message = cast(
        Message,
        SimpleNamespace(
            id=1,
            origin_domain="alpha.localhost",
            channel_id=2,
            channel_domain="alpha.localhost",
            author_id=7,
            author_domain="alpha.localhost",
            content="look at this",
            e2ee=None,
            deleted_at=None,
            created_at=timestamp,
        ),
    )
    attachment = cast(
        Attachment,
        SimpleNamespace(
            id=9,
            origin_domain="alpha.localhost",
            message_id=1,
            message_domain="alpha.localhost",
            uploader_id=7,
            uploader_domain="alpha.localhost",
            filename="photo.jpg",
            content_type="image/jpeg",
            detected_content_type="image/jpeg",
            size=2048,
            encryption_mode="plaintext",
            purpose="attachment",
            deleted_at=None,
            created_at=timestamp,
        ),
    )
    session = AttachmentReportSession(message, attachment)
    monkeypatch.setattr(admin_portal, "enforce_keyed_rate_limit", AsyncMock())
    monkeypatch.setattr(admin_portal, "load_channel_access", AsyncMock(return_value=object()))
    monkeypatch.setattr(admin_portal, "require_channel_permissions", AsyncMock(return_value=0))

    result = await admin_portal.create_report(
        ReportCreate(
            target_type="attachment",
            target_ref="9@alpha.localhost",
            message_ref="1@alpha.localhost",
            category="illegal_content",
            description="This image should be reviewed",
        ),
        Response(),
        cast(Any, SimpleNamespace(user=reporter)),
        cast(Any, session),
        cast(Any, object()),
        cast(Any, ReportSnowflake()),
        cast(Any, SimpleNamespace(domain="alpha.localhost")),
    )

    assert result["target_type"] == "attachment"
    assert session.added is not None
    assert session.added.message_ref == "1@alpha.localhost"
    assert session.added.evidence["attachment_ref"] == "9@alpha.localhost"
    assert session.added.evidence["content_type"] == "image/jpeg"

    for field, wrong in (("message_id", 2), ("message_domain", "other.example")):
        original = getattr(attachment, field)
        setattr(attachment, field, wrong)
        session.added = None
        with pytest.raises(HTTPException) as denied:
            await admin_portal.create_report(
                ReportCreate(
                    target_type="attachment",
                    target_ref="9@alpha.localhost",
                    message_ref="1@alpha.localhost",
                    category="illegal_content",
                    description="This image should be reviewed",
                ),
                Response(),
                cast(Any, SimpleNamespace(user=reporter)),
                cast(Any, session),
                cast(Any, object()),
                cast(Any, ReportSnowflake()),
                cast(Any, SimpleNamespace(domain="alpha.localhost")),
            )
        assert denied.value.detail == {"code": "ATTACHMENT_NOT_FOUND"}
        assert session.added is None
        setattr(attachment, field, original)


@pytest.mark.asyncio
async def test_create_message_report_bundles_attachment_metadata(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    timestamp = datetime(2026, 8, 25, 15, tzinfo=UTC)
    reporter = cast(
        User,
        SimpleNamespace(
            id=4,
            origin_domain="alpha.localhost",
            is_local=True,
            account_type="human",
        ),
    )
    message = cast(
        Message,
        SimpleNamespace(
            id=1,
            origin_domain="alpha.localhost",
            author_id=7,
            author_domain="alpha.localhost",
            channel_id=2,
            channel_domain="alpha.localhost",
            content="👍 <a:wave:42@beta.localhost> <:wave:42@alpha.localhost>",
            e2ee=None,
            deleted_at=None,
            created_at=timestamp,
        ),
    )
    attachment = cast(
        Attachment,
        SimpleNamespace(
            id=9,
            origin_domain="alpha.localhost",
            message_id=1,
            message_domain="alpha.localhost",
            uploader_id=7,
            uploader_domain="alpha.localhost",
            filename="photo.png",
            content_type="image/png",
            detected_content_type="image/png",
            size=2048,
            encryption_mode="plaintext",
            purpose="attachment",
            deleted_at=None,
            created_at=timestamp,
        ),
    )

    image = b"GIF89a-original"
    digest = hashlib.sha256(image).hexdigest()

    async def read_image(ref: EntityRef, *_: object) -> bytes:
        return image if ref.domain == "beta.localhost" else b"replacement"

    read = AsyncMock(side_effect=read_image)
    monkeypatch.setattr(report_emojis, "read_emoji_image", read)

    class MessageReportSession:
        saved: ReportEmojiImage | None = None

        async def flush(self) -> None:
            pass

        def __init__(self) -> None:
            self.added: AbuseReport | None = None

        async def execute(self, statement: Any) -> list[tuple[object, ...]]:
            query = str(statement.compile(compile_kwargs={"literal_binds": True}))
            assert "42, 'beta.localhost'" in query
            assert "42, 'alpha.localhost'" in query
            if "application_emojis" in query:
                return [(42, "alpha.localhost", "wave", False, "a" * 64, 31, "Bot", True)]
            return [(42, "beta.localhost", "renamed", True, digest, 32, "Friends", True)]

        async def get(self, model: type[object], _key: object) -> object | None:
            if model is AbuseReport:
                return self.added
            if model is ReportEmojiImage:
                assert self.added and _key == (self.added.id, digest)
                return self.saved
            return message if model is Message else None

        async def scalar(self, _statement: object) -> None:
            return None

        async def scalars(self, _statement: object) -> list[Attachment]:
            return [attachment]

        def add(self, report: AbuseReport | ReportEmojiImage) -> None:
            if isinstance(report, ReportEmojiImage):
                self.saved = report
                return
            self.added = report

        async def commit(self) -> None:
            assert self.added is not None
            self.added.status = "submitted"
            self.added.created_at = timestamp
            self.added.updated_at = timestamp

    session = MessageReportSession()
    monkeypatch.setattr(admin_portal, "enforce_keyed_rate_limit", AsyncMock())
    monkeypatch.setattr(admin_portal, "load_channel_access", AsyncMock(return_value=object()))
    monkeypatch.setattr(admin_portal, "require_channel_permissions", AsyncMock(return_value=0))

    result = await admin_portal.create_report(
        ReportCreate(
            target_type="message",
            target_ref="1@alpha.localhost",
            message_ref="1@alpha.localhost",
            focused_attachment_ref="9@alpha.localhost",
            category="illegal_content",
        ),
        Response(),
        cast(Any, SimpleNamespace(user=reporter)),
        cast(Any, session),
        cast(Any, object()),
        cast(Any, ReportSnowflake()),
        cast(Any, SimpleNamespace(domain="alpha.localhost")),
    )

    assert result["target_type"] == "message"
    assert session.added is not None
    assert session.added.target_ref == "1@alpha.localhost"
    assert session.added.evidence["attachment_ref"] == "9@alpha.localhost"
    assert "custom_emojis" not in result
    assert session.added.evidence["content"] == message.content
    emojis = session.added.evidence["custom_emojis"]
    assert emojis["42@alpha.localhost"]["source_type"] == "application"
    assert emojis["42@beta.localhost"] == {
        "preserved": True,
        "name": "renamed",
        "animated": True,
        "media_hash": digest,
        "available": True,
        "source_type": "guild",
        "source_ref": "32@beta.localhost",
        "source_name": "Friends",
    }
    assert "preserved" not in emojis["42@alpha.localhost"]
    read.reset_mock()
    principal = AdminPrincipal(reporter, frozenset({"auditor"}), frozenset({"reports.read"}))
    response = Response()
    preview = await admin_portal.view_report_emoji(
        session.added.id, EntityRef("42@beta.localhost"), response, principal, cast(Any, session)
    )
    assert preview["url"] == "data:image/gif;base64,R0lGODlhLW9yaWdpbmFs"
    assert response.headers["Cache-Control"] == "private, no-store"
    read.assert_not_awaited()
    with pytest.raises(HTTPException) as missing:
        await admin_portal.view_report_emoji(
            session.added.id,
            EntityRef("42@alpha.localhost"),
            response,
            principal,
            cast(Any, session),
        )
    assert missing.value.status_code == 404
    bundled = cast(list[dict[str, Any]], session.added.evidence["attachments"])
    assert bundled[0]["content_type"] == "image/png"


@pytest.mark.asyncio
async def test_my_reports_shows_only_resolved_subject_handles() -> None:
    now = datetime.now(UTC)
    reports = [
        AbuseReport(
            id=index,
            target_type=kind,
            target_ref=target,
            evidence=evidence,
            created_at=now,
            updated_at=now,
        )
        for index, (kind, target, evidence) in enumerate(
            [
                ("user", "8", {}),
                ("message", "31@home.test", {"author_ref": "8@remote.test"}),
                ("attachment", "32@home.test", {"uploader_ref": "8@home.test"}),
                ("forum_post", "33@home.test", {"author_ref": "9@remote.test"}),
                ("task", "34@home.test", {"creator_ref": "8@home.test"}),
            ]
        )
    ]
    session = AsyncMock()
    session.scalars.side_effect = [
        reports,
        [
            User(id=8, origin_domain="home.test", username="alice", profile_resolved=True),
            User(id=8, origin_domain="remote.test", username="bob", profile_resolved=True),
            User(id=9, origin_domain="remote.test", username="history_9", profile_resolved=False),
        ],
    ]
    auth = cast(Any, SimpleNamespace(user=SimpleNamespace(id=7, origin_domain="home.test")))
    summaries = await admin_portal.my_reports(
        auth, session, cast(Any, SimpleNamespace(domain="home.test"))
    )
    assert [item.get("subject_handle") for item in summaries] == [
        "alice@home.test",
        "bob@remote.test",
        "alice@home.test",
        None,
        None,
    ]
    assert all("evidence" not in item for item in summaries)


@pytest.mark.asyncio
async def test_only_reporter_can_request_saved_message_text() -> None:
    report = AbuseReport(
        id=12,
        reporter_id=7,
        reporter_domain="home.test",
        target_type="message",
        message_ref="9@home.test",
        evidence={"content": "saved text", "context_messages": [{"content": "private"}]},
        created_at=datetime.now(UTC),
        updated_at=datetime.now(UTC),
    )
    session = AsyncMock()
    session.scalars.side_effect = [[report], ["9@home.test"], ["9@home.test"]]
    session.get.return_value = report
    user = SimpleNamespace(id=7, origin_domain="home.test")
    auth = cast(Any, SimpleNamespace(user=user))
    settings = cast(Any, SimpleNamespace(domain="home.test"))
    [summary] = await admin_portal.my_reports(auth, session, settings)
    assert summary["has_message"] is True
    assert "saved text" not in str(summary)
    assert await admin_portal.my_report_message(12, Response(), auth, session, settings) == {
        "content": "saved text",
        "images": [],
    }
    session.scalars.side_effect = [[report], [], []]
    assert (await admin_portal.my_reports(auth, session, settings))[0]["has_message"] is False
    with pytest.raises(HTTPException) as hidden:
        await admin_portal.my_report_message(12, Response(), auth, session, settings)
    assert hidden.value.status_code == 404
    for user.id, user.origin_domain in [(8, "home.test"), (7, "other.test")]:
        with pytest.raises(HTTPException) as raised:
            await admin_portal.my_report_message(12, Response(), auth, session, settings)
        assert raised.value.status_code == 404
    session.scalars.side_effect = [[report]]
    report.evidence["content"] = " "
    assert (await admin_portal.my_reports(auth, session, settings))[0]["has_message"] is False


@pytest.mark.asyncio
async def test_reporter_image_preview_is_opt_in_and_bound_to_the_report(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    report = AbuseReport(
        id=12,
        reporter_id=7,
        reporter_domain="home.test",
        target_type="message",
        category="violence",
        message_ref="9@home.test",
        evidence={"content": "", "attachments": [{"attachment_ref": "42@home.test"}]},
        created_at=datetime.now(UTC),
        updated_at=datetime.now(UTC),
    )
    image = Attachment(id=42, origin_domain="home.test", message_id=9, message_domain="home.test")
    session = AsyncMock()
    session.get.return_value = report
    session.scalars.side_effect = [[report], ["9@home.test"], [image], ["9@home.test"], [image]]
    auth = cast(Any, SimpleNamespace(user=SimpleNamespace(id=7, origin_domain="home.test")))
    settings = cast(Any, SimpleNamespace(domain="home.test"))

    def sign(settings: Any, attachment: Attachment, variant: str, *, public: bool) -> Response:
        assert attachment is image and not public and variant == "thumbnail_1024"
        return Response(headers={"location": "https://storage.test/private"})

    monkeypatch.setattr(admin_portal, "redirect_to_object", sign)
    [summary] = await admin_portal.my_reports(auth, session, settings)
    assert summary["has_message"] and "private" not in str(summary)
    response = Response()
    assert await admin_portal.my_report_message(12, response, auth, session, settings) == {
        "content": "",
        "images": ["https://storage.test/private"],
    }
    assert response.headers["cache-control"] == "no-store"
    report.evidence = {"attachment_ref": "42@home.test"}
    image.message_id = 10
    session.scalars.side_effect = [["9@home.test"], [image]]
    assert not await admin_portal.reporter_previews(session, [report], "home.test")
    report.encryption_mode = "e2ee_user_disclosed"
    report.evidence = {"disclosed_attachment_ref": "42@home.test"}
    image.message_id = None
    image.message_domain = None
    image.report_id = 13
    session.scalars.side_effect = [["9@home.test"], [image], ["9@home.test"], [image]]
    assert not await admin_portal.reporter_previews(session, [report], "home.test")
    image.report_id = report.id
    assert await admin_portal.reporter_previews(session, [report], "home.test") == {
        12: ("", [image])
    }
    report.category = "csam"
    with pytest.raises(HTTPException) as hidden:
        await admin_portal.my_report_message(12, Response(), auth, session, settings)
    assert hidden.value.status_code == 404


@pytest.mark.asyncio
async def test_saved_text_is_blocked_during_review_even_before_message_projection() -> None:
    reports = [
        AbuseReport(
            id=i,
            target_type="message",
            message_ref=f"{i}@home.test",
            evidence={"content": "snapshot"},
        )
        for i in range(1, 7)
    ]
    with create_engine("sqlite://").connect() as connection:
        connection.exec_driver_sql(
            "CREATE TABLE messages (id INTEGER, origin_domain TEXT, safety_state TEXT)"
        )
        connection.exec_driver_sql("""
            INSERT INTO messages VALUES
            (1, 'home.test', NULL), (2, 'home.test', 'pending_review'),
            (3, 'home.test', 'removed'), (4, 'home.test', NULL),
            (5, 'home.test', NULL), (6, 'other.test', NULL)
        """)
        connection.exec_driver_sql(
            "CREATE TABLE child_safety_cases (id INTEGER, message_ref TEXT, status TEXT)"
        )
        connection.exec_driver_sql("""
            INSERT INTO child_safety_cases VALUES
            (1, '1@home.test', 'dismissed'), (2, '4@home.test', 'pending'),
            (3, '5@home.test', 'confirmed')
        """)
        session = AsyncMock()
        session.scalars.side_effect = connection.scalars
        assert await admin_portal.reporter_previews(session, reports, "home.test") == {
            1: ("snapshot", [])
        }


@pytest.mark.asyncio
async def test_remote_guild_message_report_is_forwarded_to_channel_authority(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    timestamp = datetime(2026, 8, 25, 15, tzinfo=UTC)
    reporter = cast(
        User,
        SimpleNamespace(
            id=4,
            origin_domain="alpha.localhost",
            is_local=True,
            account_type="human",
        ),
    )
    message = cast(
        Message,
        SimpleNamespace(
            id=1,
            origin_domain="gamma.localhost",
            author_id=7,
            author_domain="gamma.localhost",
            channel_id=2,
            channel_domain="beta.localhost",
            content="report this remote-guild message",
            e2ee=None,
            deleted_at=None,
            created_at=timestamp,
        ),
    )

    class ForwardingSession:
        def __init__(self) -> None:
            self.added: AbuseReport | None = None

        async def get(self, model: type[object], _key: object) -> object | None:
            return message if model is Message else None

        async def scalars(self, _statement: object) -> list[Attachment]:
            return []

        def add(self, report: AbuseReport) -> None:
            self.added = report

        async def commit(self) -> None:
            assert self.added is not None
            self.added.created_at = timestamp
            self.added.updated_at = timestamp

    session = ForwardingSession()
    send = AsyncMock(return_value=SimpleNamespace(status_code=201))
    monkeypatch.setattr(admin_portal, "signed_request", send)
    monkeypatch.setattr(
        admin_portal,
        "decode_federation_response_json",
        lambda *_args, **_kwargs: {"id": "987"},
    )
    monkeypatch.setattr(admin_portal, "enforce_keyed_rate_limit", AsyncMock())
    monkeypatch.setattr(admin_portal, "load_channel_access", AsyncMock(return_value=object()))
    monkeypatch.setattr(admin_portal, "require_channel_permissions", AsyncMock(return_value=0))

    result = await admin_portal.create_report(
        ReportCreate(
            target_type="message",
            target_ref="1@gamma.localhost",
            message_ref="1@gamma.localhost",
            category="harassment",
        ),
        Response(),
        cast(Any, SimpleNamespace(user=reporter)),
        cast(Any, session),
        cast(Any, object()),
        cast(Any, ReportSnowflake()),
        cast(Any, SimpleNamespace(domain="alpha.localhost")),
    )

    assert result["status"] == "awaiting_remote"
    assert session.added is not None
    assert session.added.evidence["report_authority"] == "beta.localhost"
    assert session.added.evidence["forwarded_report_id"] == "987"
    assert send.await_args.args[3:5] == ("beta.localhost", "/_kaede/v1/reports")
    assert send.await_args.kwargs["payload"]["reporter_ref"] == "4@alpha.localhost"


@pytest.mark.asyncio
@pytest.mark.parametrize("target", ["task", "forum_post"])
@pytest.mark.parametrize("outcome", ["retry", "unsupported", "csam"])
async def test_remote_content_report_delivery(
    monkeypatch: pytest.MonkeyPatch, target: str, outcome: str
) -> None:
    evidence = {"guild_ref": "1@remote.test", "content": "Local snapshot"}
    if target == "forum_post":
        evidence["starter_ref"] = "6@author.test"
    monkeypatch.setattr(
        admin_portal, "content_report_evidence", AsyncMock(return_value=(evidence, "plaintext"))
    )
    monkeypatch.setattr(admin_portal, "enforce_keyed_rate_limit", AsyncMock())
    monkeypatch.setattr("app.safety.enforcement.intake_report", AsyncMock())
    send = AsyncMock(
        side_effect=[
            SimpleNamespace(status_code=422 if outcome == "unsupported" else 503),
            SimpleNamespace(status_code=201),
        ]
    )
    monkeypatch.setattr(admin_portal, "signed_request", send)
    monkeypatch.setattr(
        admin_portal, "decode_federation_response_json", lambda *_args, **_kwargs: {"id": "98"}
    )
    reporter = SimpleNamespace(id=4, origin_domain="home.test", is_local=True, account_type="human")
    session = AsyncMock()

    def stamp(report: AbuseReport) -> None:
        report.created_at = report.updated_at = datetime.now(UTC)

    session.add = Mock(side_effect=stamp)
    result = await admin_portal.create_report(
        ReportCreate(
            target_type=cast(Any, target),
            target_ref="3@remote.test",
            category="csam" if outcome == "csam" else "spam",
        ),
        Response(),
        cast(Any, SimpleNamespace(user=reporter)),
        session,
        AsyncMock(),
        cast(Any, ReportSnowflake()),
        cast(Any, SimpleNamespace(domain="home.test")),
    )
    report = session.add.call_args.args[0]
    if outcome == "csam":
        send.assert_not_awaited()
        assert report.message_ref == evidence.get("starter_ref")
    elif outcome == "unsupported":
        send.assert_awaited_once()
        assert result["delivery"] == "local_only"
        assert report.status == "submitted"
        assert "report_authority" not in report.evidence
    else:
        first, second = send.await_args_list
        assert first.args[3] == "remote.test"
        assert (
            first.kwargs["payload"]["source_report_ref"]
            == second.kwargs["payload"]["source_report_ref"]
        )
        assert "Local snapshot" not in str(first.kwargs["payload"])
        assert result["delivery"] == "forwarded"
        assert report.status == "awaiting_remote"


@pytest.mark.asyncio
@pytest.mark.parametrize("target", ["message", "task", "forum_post"])
async def test_channel_authority_stores_forwarded_report_from_remote_member(
    monkeypatch: pytest.MonkeyPatch,
    target: str,
) -> None:
    timestamp = datetime(2026, 8, 25, 15, tzinfo=UTC)
    reporter = cast(
        User,
        SimpleNamespace(
            id=4,
            origin_domain="alpha.localhost",
            is_local=False,
            account_type="human",
        ),
    )
    message = cast(
        Message,
        SimpleNamespace(
            id=1,
            origin_domain="gamma.localhost",
            author_id=7,
            author_domain="gamma.localhost",
            channel_id=2,
            channel_domain="beta.localhost",
            content="authority-visible evidence",
            e2ee=None,
            deleted_at=None,
            created_at=timestamp,
        ),
    )

    class AuthoritySession:
        def __init__(self) -> None:
            self.added: AbuseReport | None = None

        async def scalar(self, _statement: object) -> object | None:
            return None

        async def get(self, model: type[object], key: object, **_kwargs: object) -> object | None:
            if model is User and key == (4, "alpha.localhost"):
                return reporter
            if model is Message and key == (1, "gamma.localhost"):
                return message
            return None

        async def scalars(self, _statement: object) -> list[Attachment]:
            return []

        def add(self, report: AbuseReport) -> None:
            self.added = report

        async def commit(self) -> None:
            assert self.added is not None
            self.added.status = "submitted"
            self.added.created_at = timestamp
            self.added.updated_at = timestamp

    session = AuthoritySession()
    monkeypatch.setattr(
        admin_portal,
        "enforce_federation_route_rate_limit",
        AsyncMock(),
    )
    monkeypatch.setattr(admin_portal, "load_channel_access", AsyncMock(return_value=object()))
    monkeypatch.setattr(admin_portal, "require_channel_permissions", AsyncMock(return_value=0))

    content_evidence = AsyncMock(
        return_value=(
            {"content": "authority-visible evidence", "guild_ref": "1@beta.localhost"},
            "plaintext",
        )
    )
    monkeypatch.setattr(admin_portal, "content_report_evidence", content_evidence)
    request = admin_portal.FederatedReportCreate(
        target_type=cast(Any, target),
        target_ref="1@gamma.localhost",
        message_ref=EntityRef("1@gamma.localhost") if target == "message" else None,
        reporter_ref="4@alpha.localhost",
        source_report_ref="123@alpha.localhost",
        category="harassment",
    )
    args = (
        FederationPrincipal(origin="alpha.localhost", key_id="key"),
        cast(Any, session),
        cast(Any, object()),
        cast(Any, ReportSnowflake()),
        cast(Any, SimpleNamespace(domain="beta.localhost")),
    )
    result = await admin_portal.create_federated_report(request, *args)
    if target != "message":
        content_evidence.assert_awaited_once()
        content_evidence.return_value = ({"guild_ref": "9@unrelated.localhost"}, "plaintext")
        with pytest.raises(HTTPException) as denied:
            await admin_portal.create_federated_report(request, *args)
        assert denied.value.status_code == 404
    assert result["status"] == "submitted"
    assert session.added is not None
    assert session.added.reporter_is_local is False
    assert session.added.reporter_domain == "alpha.localhost"
    assert session.added.evidence["source_report_ref"] == "123@alpha.localhost"
    assert session.added.evidence["content"] == "authority-visible evidence"
    monkeypatch.setattr(session, "scalar", AsyncMock(side_effect=[None, session.added]))
    assert await admin_portal.create_federated_report(request, *args) == result


@pytest.mark.asyncio
async def test_admin_can_view_only_the_bound_plaintext_report_attachment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    report = cast(
        AbuseReport,
        SimpleNamespace(
            id=44,
            source="user",
            target_type="attachment",
            category="harassment",
            target_ref="9@alpha.localhost",
            message_ref="1@alpha.localhost",
            evidence={},
            encryption_mode="plaintext",
        ),
    )
    attachment = cast(
        Attachment,
        SimpleNamespace(
            id=9,
            origin_domain="alpha.localhost",
            message_id=1,
            message_domain="alpha.localhost",
            report_id=None,
            purpose="attachment",
            encryption_mode="plaintext",
            deleted_at=None,
        ),
    )
    actor = cast(User, SimpleNamespace(id=2, origin_domain="alpha.localhost"))
    principal = AdminPrincipal(actor, frozenset({"auditor"}), frozenset({"reports.read"}))
    session = ReportAttachmentPreviewSession(report, attachment)
    response = object()
    monkeypatch.setattr(
        admin_portal,
        "redirect_to_object",
        lambda *_args, **_kwargs: response,
    )
    audit = AsyncMock()
    monkeypatch.setattr(admin_portal, "audit", audit)

    result = await admin_portal.view_report_attachment(
        44,
        principal,
        cast(Any, session),
        cast(Any, ReportSnowflake()),
        cast(Any, SimpleNamespace(domain="alpha.localhost")),
        "thumbnail_512",
    )

    assert result is response
    assert session.committed is True
    audit.assert_awaited_once()
    audit_call = audit.await_args
    assert audit_call is not None
    assert audit_call.args[3:6] == (
        "admin.report.attachment_view",
        "report",
        "44",
    )


@pytest.mark.asyncio
async def test_admin_can_select_any_plaintext_attachment_from_a_message_report(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    report = cast(
        AbuseReport,
        SimpleNamespace(
            id=44,
            source="user",
            target_type="message",
            category="harassment",
            target_ref="1@alpha.localhost",
            message_ref="1@alpha.localhost",
            evidence={
                "attachments": [
                    {"attachment_ref": "9@alpha.localhost"},
                    {"attachment_ref": "10@alpha.localhost"},
                ]
            },
            encryption_mode="plaintext",
        ),
    )
    attachment = cast(
        Attachment,
        SimpleNamespace(
            id=10,
            origin_domain="alpha.localhost",
            message_id=1,
            message_domain="alpha.localhost",
            report_id=None,
            purpose="attachment",
            encryption_mode="plaintext",
            deleted_at=None,
        ),
    )
    actor = cast(User, SimpleNamespace(id=2, origin_domain="alpha.localhost"))
    principal = AdminPrincipal(actor, frozenset({"auditor"}), frozenset({"reports.read"}))
    session = ReportAttachmentPreviewSession(report, attachment)
    response = object()
    monkeypatch.setattr(admin_portal, "redirect_to_object", lambda *_args, **_kwargs: response)
    monkeypatch.setattr(admin_portal, "audit", AsyncMock())

    result = await admin_portal.view_report_attachment(
        44,
        principal,
        cast(Any, session),
        cast(Any, ReportSnowflake()),
        cast(Any, SimpleNamespace(domain="alpha.localhost")),
        "thumbnail_512",
        EntityRef("10@alpha.localhost"),
    )

    assert result is response
    assert session.committed is True


@pytest.mark.parametrize(
    ("target_ref", "message_ref", "encryption_mode", "expected_code"),
    [
        ("9@remote.example", "1@alpha.localhost", "plaintext", "REMOTE_REPORT_ATTACHMENT"),
        ("9@alpha.localhost", "2@alpha.localhost", "plaintext", "REPORT_ATTACHMENT_NOT_FOUND"),
        ("9@alpha.localhost", "1@alpha.localhost", "e2ee", "REPORT_ATTACHMENT_NOT_FOUND"),
    ],
)
@pytest.mark.asyncio
async def test_admin_report_attachment_preview_rejects_unsafe_media(
    target_ref: str,
    message_ref: str,
    encryption_mode: str,
    expected_code: str,
) -> None:
    report = cast(
        AbuseReport,
        SimpleNamespace(
            id=44,
            source="user",
            target_type="attachment",
            category="harassment",
            target_ref=target_ref,
            message_ref=message_ref,
            evidence={},
            encryption_mode="plaintext",
        ),
    )
    attachment = cast(
        Attachment,
        SimpleNamespace(
            id=9,
            origin_domain="alpha.localhost",
            message_id=1,
            message_domain="alpha.localhost",
            report_id=None,
            purpose="attachment",
            encryption_mode=encryption_mode,
            deleted_at=None,
        ),
    )
    actor = cast(User, SimpleNamespace(id=2, origin_domain="alpha.localhost"))
    principal = AdminPrincipal(actor, frozenset({"auditor"}), frozenset({"reports.read"}))

    with pytest.raises(HTTPException) as raised:
        await admin_portal.view_report_attachment(
            44,
            principal,
            cast(Any, ReportAttachmentPreviewSession(report, attachment)),
            cast(Any, ReportSnowflake()),
            cast(Any, SimpleNamespace(domain="alpha.localhost")),
            "original",
        )

    assert cast(dict[str, Any], raised.value.detail)["code"] == expected_code


@pytest.mark.asyncio
async def test_admin_previews_reporter_disclosed_copy_for_remote_e2ee_attachment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    report = cast(
        AbuseReport,
        SimpleNamespace(
            id=44,
            source="user",
            target_type="attachment",
            category="harassment",
            target_ref="9@remote.example",
            message_ref="1@remote.example",
            evidence={"disclosed_attachment_ref": "81@alpha.localhost"},
            encryption_mode="e2ee_user_disclosed",
        ),
    )
    evidence_attachment = cast(
        Attachment,
        SimpleNamespace(
            id=81,
            origin_domain="alpha.localhost",
            message_id=None,
            message_domain=None,
            report_id=44,
            purpose="attachment",
            encryption_mode="plaintext",
            deleted_at=None,
        ),
    )
    actor = cast(User, SimpleNamespace(id=2, origin_domain="alpha.localhost"))
    principal = AdminPrincipal(actor, frozenset({"auditor"}), frozenset({"reports.read"}))
    session = ReportAttachmentPreviewSession(report, evidence_attachment)
    response = object()
    monkeypatch.setattr(
        admin_portal,
        "redirect_to_object",
        lambda *_args, **_kwargs: response,
    )
    monkeypatch.setattr(admin_portal, "audit", AsyncMock())

    result = await admin_portal.view_report_attachment(
        44,
        principal,
        cast(Any, session),
        cast(Any, ReportSnowflake()),
        cast(Any, SimpleNamespace(domain="alpha.localhost")),
        "original",
    )

    assert result is response
    assert session.committed is True


class EvidenceUploadSession:
    def __init__(self, report: AbuseReport, existing: Attachment | None = None) -> None:
        self.report = report
        self.existing = existing
        self.committed = False

    async def get(
        self,
        model: type[object],
        _key: object,
        **_kwargs: object,
    ) -> object | None:
        if model is AbuseReport:
            return self.report
        return None

    async def scalar(self, _statement: object) -> object | None:
        return self.existing

    async def flush(self) -> None:
        return None

    async def refresh(
        self,
        _row: object,
        *,
        attribute_names: tuple[str, ...],
    ) -> None:
        assert attribute_names == ("updated_at",)

    async def commit(self) -> None:
        self.committed = True


def encrypted_attachment_report() -> AbuseReport:
    timestamp = datetime(2026, 8, 25, 18, tzinfo=UTC)
    return cast(
        AbuseReport,
        SimpleNamespace(
            id=44,
            source="user",
            reporter_id=4,
            reporter_domain="alpha.localhost",
            target_type="attachment",
            target_ref="9@remote.example",
            category="harassment",
            description="review this file",
            message_ref="1@remote.example",
            evidence={"attachment_encryption_mode": "e2ee"},
            encryption_mode="e2ee_metadata",
            status="submitted",
            created_at=timestamp,
            updated_at=timestamp,
        ),
    )


@pytest.mark.asyncio
async def test_reporter_can_create_plaintext_evidence_ticket_only_with_consent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    report = encrypted_attachment_report()
    session = EvidenceUploadSession(report)
    reporter = cast(
        User,
        SimpleNamespace(id=4, origin_domain="alpha.localhost", is_local=True),
    )
    evidence_attachment = cast(Attachment, SimpleNamespace(id=81))
    create_ticket = AsyncMock(return_value=(evidence_attachment, "https://upload.invalid"))
    monkeypatch.setattr(admin_portal, "create_upload_ticket", create_ticket)
    monkeypatch.setattr(admin_portal, "ticket_payload", lambda *_args: {"id": "81"})
    monkeypatch.setattr(admin_portal, "enforce_keyed_rate_limit", AsyncMock())

    result = await admin_portal.create_report_attachment_evidence_ticket(
        44,
        ReportAttachmentEvidenceTicketCreate(
            filename="evidence.jpg",
            content_type="image/jpeg",
            size=2048,
            disclosure_acknowledged=True,
        ),
        Response(),
        cast(Any, SimpleNamespace(user=reporter)),
        cast(Any, session),
        cast(Any, object()),
        cast(Any, ReportSnowflake()),
        cast(Any, SimpleNamespace(domain="alpha.localhost")),
    )

    assert result == {"id": "81"}
    assert session.committed is True
    ticket_call = create_ticket.await_args
    assert ticket_call is not None
    assert ticket_call.kwargs["report_id"] == 44
    assert ticket_call.kwargs["encryption_mode"] == "plaintext"

    with pytest.raises(HTTPException) as raised:
        await admin_portal.create_report_attachment_evidence_ticket(
            44,
            ReportAttachmentEvidenceTicketCreate(
                filename="evidence.jpg",
                content_type="image/jpeg",
                size=2048,
                disclosure_acknowledged=False,
            ),
            Response(),
            cast(Any, SimpleNamespace(user=reporter)),
            cast(Any, EvidenceUploadSession(report)),
            cast(Any, object()),
            cast(Any, ReportSnowflake()),
            cast(Any, SimpleNamespace(domain="alpha.localhost")),
        )
    assert cast(dict[str, Any], raised.value.detail)["code"] == (
        "E2EE_ATTACHMENT_DISCLOSURE_REQUIRED"
    )

    create_ticket.assert_awaited_once()


@pytest.mark.asyncio
async def test_remote_report_evidence_upload_is_prepared_by_channel_authority(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    report = encrypted_attachment_report()
    report.target_type = "message"
    report.reporter_is_local = True
    report.evidence.update(
        {
            "report_authority": "beta.localhost",
            "forwarded_report_id": "908",
        }
    )
    reporter = cast(
        User,
        SimpleNamespace(id=4, origin_domain="alpha.localhost", is_local=True),
    )
    send = AsyncMock(return_value=SimpleNamespace(status_code=201))
    create_ticket = AsyncMock()
    monkeypatch.setattr(admin_portal, "signed_request", send)
    monkeypatch.setattr(admin_portal, "create_upload_ticket", create_ticket)
    monkeypatch.setattr(admin_portal, "enforce_keyed_rate_limit", AsyncMock())
    monkeypatch.setattr(
        admin_portal,
        "decode_federation_response_json",
        lambda *_args, **_kwargs: {
            "id": "81",
            "upload_url": "https://authority-upload.invalid",
        },
    )

    result = await admin_portal.create_report_attachment_evidence_ticket(
        44,
        ReportAttachmentEvidenceTicketCreate(
            filename="evidence.jpg",
            content_type="image/jpeg",
            size=2048,
            disclosure_acknowledged=True,
        ),
        Response(),
        cast(Any, SimpleNamespace(user=reporter)),
        cast(Any, EvidenceUploadSession(report)),
        cast(Any, object()),
        cast(Any, ReportSnowflake()),
        cast(Any, SimpleNamespace(domain="alpha.localhost")),
    )

    assert result["id"] == "81"
    assert send.await_args.args[3:5] == (
        "beta.localhost",
        "/_kaede/v1/reports/908/attachment-evidence",
    )
    create_ticket.assert_not_awaited()


@pytest.mark.asyncio
async def test_committing_decrypted_evidence_marks_report_as_reporter_disclosed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    report = encrypted_attachment_report()
    session = EvidenceUploadSession(report)
    reporter = cast(User, SimpleNamespace(id=4, origin_domain="alpha.localhost"))
    evidence_attachment = cast(
        Attachment,
        SimpleNamespace(
            id=81,
            origin_domain="alpha.localhost",
            report_id=44,
            filename="evidence.jpg",
            content_type="image/jpeg",
            size=2048,
            scan_status="pending",
        ),
    )
    monkeypatch.setattr(
        admin_portal,
        "finalize_attachment",
        AsyncMock(return_value=evidence_attachment),
    )
    wake = AsyncMock()
    monkeypatch.setattr(admin_portal, "enqueue_best_effort", wake)

    evidence_attachment.report_id = 45
    with pytest.raises(HTTPException) as denied:
        await admin_portal.commit_report_attachment_evidence(
            44,
            ReportAttachmentEvidenceCommit(
                attachment_id="81",
                disclosure_acknowledged=True,
            ),
            cast(Any, SimpleNamespace(user=reporter)),
            cast(Any, session),
            cast(Any, SimpleNamespace(domain="alpha.localhost")),
        )
    assert denied.value.detail == {"code": "REPORT_EVIDENCE_NOT_FOUND"}
    assert report.encryption_mode != "e2ee_user_disclosed"
    assert session.committed is False
    wake.assert_not_awaited()
    admin_portal.finalize_attachment.assert_awaited_once_with(
        session,
        SimpleNamespace(domain="alpha.localhost"),
        reporter,
        81,
        required_purpose="attachment",
    )
    evidence_attachment.report_id = 44

    result = await admin_portal.commit_report_attachment_evidence(
        44,
        ReportAttachmentEvidenceCommit(
            attachment_id="81",
            disclosure_acknowledged=True,
        ),
        cast(Any, SimpleNamespace(user=reporter)),
        cast(Any, session),
        cast(Any, SimpleNamespace(domain="alpha.localhost")),
    )

    assert report.encryption_mode == "e2ee_user_disclosed"
    assert report.evidence["disclosed_attachment_ref"] == "81@alpha.localhost"
    assert (
        cast(dict[str, Any], report.evidence["attachment_disclosure"])["reporter_acknowledged"]
        is True
    )
    assert cast(dict[str, Any], result["evidence"])["scan_status"] == "pending"
    assert session.committed is True
    wake.assert_awaited_once()


async def test_evidence_retries_during_scan_preserve_the_verdict(
    media_sessions, wait_for_postgres_lock, monkeypatch
) -> None:
    sessions, domain = media_sessions
    settings = SimpleNamespace(domain=domain)
    monkeypatch.setattr(admin_portal, "enforce_keyed_rate_limit", AsyncMock())
    monkeypatch.setattr(admin_portal, "enqueue_best_effort", AsyncMock())
    async with sessions.begin() as seed:
        seed.add(
            AbuseReport(
                id=44,
                reporter_id=20,
                reporter_domain=domain,
                reporter_is_local=True,
                target_type="message",
                target_ref=f"9@{domain}",
                category="harassment",
                encryption_mode="e2ee_user_disclosed",
                evidence={"attachment_encryption_mode": "e2ee"},
            )
        )
        await seed.flush()
        seed.add(
            Attachment(
                id=81,
                origin_domain=domain,
                uploader_id=20,
                uploader_domain=domain,
                report_id=44,
                filename="evidence.png",
                content_type="image/png",
                size=128,
                object_key="evidence-upload",
                finalized_at=datetime.now(UTC),
            )
        )
    async with sessions() as worker, sessions() as api:
        auth = SimpleNamespace(user=await api.get(User, (20, domain)))
        attachment = await worker.get(Attachment, (81, domain), with_for_update=True)
        # A duplicate ticket must be rejected without waiting on the scanner.
        async with sessions() as duplicate, asyncio.timeout(5):
            with pytest.raises(HTTPException) as raised:
                await admin_portal.create_report_attachment_evidence_ticket(
                    44,
                    ReportAttachmentEvidenceTicketCreate(
                        filename="evidence.png",
                        content_type="image/png",
                        size=128,
                        disclosure_acknowledged=True,
                    ),
                    Response(),
                    auth,
                    duplicate,
                    AsyncMock(),
                    ReportSnowflake(),
                    settings,
                )
            assert raised.value.detail == {"code": "REPORT_EVIDENCE_ALREADY_CREATED"}

        async with asyncio.TaskGroup() as group:
            retry = group.create_task(
                admin_portal.commit_report_attachment_evidence(
                    44,
                    ReportAttachmentEvidenceCommit(
                        attachment_id="81", disclosure_acknowledged=True
                    ),
                    auth,
                    api,
                    settings,
                )
            )
            await wait_for_postgres_lock(api.bind, retry)
            attachment.scan_status = "clean"
            await update_report_evidence_status(worker, attachment, "clean")
            await worker.commit()
        assert retry.result()["evidence"]["scan_status"] == "clean"
        report = await worker.get(AbuseReport, 44, populate_existing=True)
        assert report.evidence["disclosed_attachment_scan_status"] == "clean"
        assert report.evidence["disclosed_attachment_ref"] == f"81@{domain}"


@pytest.mark.asyncio
async def test_federated_evidence_commit_rate_limit_precedes_report_lookup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rejected = HTTPException(status_code=429, detail={"code": "RATE_LIMITED"})
    rate_limit = AsyncMock(side_effect=rejected)
    session = SimpleNamespace(get=AsyncMock())
    redis = SimpleNamespace()
    monkeypatch.setattr(admin_portal, "enforce_federation_route_rate_limit", rate_limit)

    with pytest.raises(HTTPException) as caught:
        await admin_portal.commit_federated_report_attachment_evidence(
            44,
            ReportAttachmentEvidenceCommit(
                attachment_id="81",
                disclosure_acknowledged=True,
            ),
            FederationPrincipal("beta.localhost", "ed25519:test", silenced=True),
            cast(Any, session),
            cast(Any, redis),
            cast(Any, SimpleNamespace(domain="alpha.localhost")),
        )

    assert caught.value is rejected
    rate_limit.assert_awaited_once_with(
        redis,
        "beta.localhost",
        "abuse-report-evidence",
        capacity=20,
        refill_per_minute=2,
    )
    session.get.assert_not_awaited()


@pytest.mark.asyncio
async def test_disclosed_evidence_safety_match_updates_original_report() -> None:
    report = encrypted_attachment_report()
    report.encryption_mode = "e2ee_user_disclosed"
    session = EvidenceUploadSession(report)
    evidence_attachment = cast(
        Attachment,
        SimpleNamespace(
            id=81,
            origin_domain="alpha.localhost",
            report_id=44,
            uploader_id=4,
            uploader_domain="alpha.localhost",
            detected_content_type="image/jpeg",
            content_sha256="a" * 64,
        ),
    )
    finding = PhotoDNAFinding(
        tracking_id="tracking",
        flags=(
            PhotoDNAMatchFlag(
                source="test",
                violations=("sexual_abuse",),
                match_distance=0,
                match_id="match",
            ),
        ),
    )

    await update_report_evidence_status(
        cast(Any, session),
        evidence_attachment,
        "quarantined",
        finding=finding,
    )

    assert report.category == "illegal_content"
    assert report.evidence["disclosed_attachment_scan_status"] == "quarantined"
    assert report.evidence["photodna"]["provider_tracking_id"] == "tracking"
    assert report.evidence["photodna"]["match_flags"] == [
        {"source": "test", "violations": ["sexual_abuse"], "match_distance": 0, "match_id": "match"}
    ]
    assert report.evidence["photodna"]["attachment_ref"] == "81@alpha.localhost"
    assert report.evidence["photodna"]["content_sha256"] == "a" * 64


@pytest.mark.parametrize(
    ("source", "reporter_id", "reporter_domain", "expected_reporter"),
    [
        ("user", 42, "alpha.localhost", "42@alpha.localhost"),
        ("photodna", None, None, None),
    ],
)
def test_admin_report_payload_identifies_user_and_automated_sources(
    source: str,
    reporter_id: int | None,
    reporter_domain: str | None,
    expected_reporter: str | None,
) -> None:
    timestamp = datetime(2026, 8, 18, 12, 30, tzinfo=UTC)
    report = cast(
        AbuseReport,
        SimpleNamespace(
            id=99,
            source=source,
            reporter_id=reporter_id,
            reporter_domain=reporter_domain,
            target_type="attachment" if source == "photodna" else "message",
            target_ref="7@alpha.localhost",
            category="illegal_content" if source == "photodna" else "spam",
            description=None,
            message_ref=None,
            evidence={},
            encryption_mode="plaintext",
            status="submitted",
            assigned_admin_id=None,
            assigned_admin_domain=None,
            resolution=None,
            created_at=timestamp,
            updated_at=timestamp,
            resolved_at=None,
        ),
    )

    reporter_user = (
        cast(
            User,
            SimpleNamespace(
                id=42,
                origin_domain="alpha.localhost",
                username="reporter",
                display_name="Helpful Reporter",
                profile_resolved=True,
            ),
        )
        if source == "user"
        else None
    )
    subject_user = cast(
        User,
        SimpleNamespace(
            id=7,
            origin_domain="alpha.localhost",
            username="reported-user",
            display_name="Reported User",
            profile_resolved=True,
        ),
    )
    payload = report_payload(
        report,
        reporter_user=reporter_user,
        subject_user=subject_user,
    )

    assert payload["source"] == source
    assert payload["reporter_ref"] == expected_reporter
    assert payload["reporter_user"] == (
        {
            "ref": "42@alpha.localhost",
            "username": "reporter",
            "display_name": "Helpful Reporter",
            "handle": "reporter@alpha.localhost",
            "profile_resolved": True,
        }
        if source == "user"
        else None
    )
    assert cast(dict[str, object], payload["subject_user"])["display_name"] == "Reported User"


@pytest.mark.asyncio
async def test_report_context_is_optional() -> None:
    session = AsyncMock()
    assert await admin_portal.report_context_evidence(session, None, None, []) == []
    session.scalars.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", ["gap", "missing", "duplicate", "target", "consent", "none"])
async def test_report_context_requires_complete_range_and_disclosure(invalid: str) -> None:
    def row(identifier: int, encrypted: bool = False) -> Message:
        return cast(
            Message,
            SimpleNamespace(
                id=identifier,
                origin_domain="alpha.localhost",
                author_id=7,
                author_domain="alpha.localhost",
                channel_id=11,
                channel_domain="beta.localhost",
                created_at=datetime(2026, 8, 17, tzinfo=UTC),
                content="server text",
                e2ee={"ciphertext": "opaque"} if encrypted else None,
            ),
        )

    before, middle, target, after = row(1, True), row(2), row(3), row(4)
    context = [
        admin_portal.ReportContextMessage(
            message_ref=EntityRef("1@alpha.localhost"),
            disclosed_content="decrypted context",
            disclosure_acknowledged=invalid != "consent",
        ),
        admin_portal.ReportContextMessage(message_ref=EntityRef("2@alpha.localhost")),
        admin_portal.ReportContextMessage(message_ref=EntityRef("4@alpha.localhost")),
    ]
    if invalid == "duplicate":
        context.append(context[0])
    if invalid == "target":
        context.append(
            admin_portal.ReportContextMessage(message_ref=EntityRef("3@alpha.localhost"))
        )
    if invalid == "gap":
        context.pop(1)
    requested = [before, after] if invalid in {"missing", "gap"} else [before, middle, after]
    session = AsyncMock()
    session.scalars.side_effect = [requested, [before, middle, target, after], []]
    settings = SimpleNamespace(domain="alpha.localhost")
    if invalid != "none":
        with pytest.raises(HTTPException) as raised:
            await admin_portal.report_context_evidence(session, settings, target, context)
        assert raised.value.status_code == 422
    else:
        evidence = await admin_portal.report_context_evidence(session, settings, target, context)
        assert [item["message_ref"] for item in evidence] == [
            "1@alpha.localhost",
            "2@alpha.localhost",
            "4@alpha.localhost",
        ]
        assert evidence[0]["content"] == "decrypted context"
        assert evidence[0]["disclosure"]["server_verified"] is False
        assert evidence[1]["content"] == "server text"
        assert "e2ee" not in evidence[0]


def test_report_context_is_bounded_and_message_only() -> None:
    context = {"message_ref": "1@alpha.localhost"}
    for fields in [
        {"target_type": "user", "context_messages": [context]},
        {"target_type": "message", "context_messages": [context] * 21},
    ]:
        with pytest.raises(ValidationError):
            ReportCreate(target_ref="3@alpha.localhost", category="spam", **fields)


def test_report_requires_specific_sexual_content_reason() -> None:
    target = {"target_type": "message", "target_ref": "3@alpha.localhost"}
    for reason in ("revenge_porn", "unsolicited_sexual_content"):
        report = ReportCreate.model_validate({**target, "category": reason})
        assert report.category == reason
    with pytest.raises(ValidationError, match="category"):
        ReportCreate.model_validate({**target, "category": "sexual_content"})


@pytest.mark.asyncio
@pytest.mark.parametrize("encrypted", [False, True])
async def test_forum_report_keeps_title_without_disclosing_encrypted_body(
    monkeypatch: pytest.MonkeyPatch, encrypted: bool
) -> None:
    domain = "alpha.localhost"
    post = SimpleNamespace(
        id=3,
        origin_domain=domain,
        name="Post title",
        type=11,
        guild_id=1,
        guild_domain=domain,
        parent_id=2,
        parent_domain=domain,
        owner_id=7,
        owner_domain=domain,
        starter_message_id=4,
        starter_message_domain=domain,
    )
    starter = SimpleNamespace(
        id=4,
        origin_domain=domain,
        channel_id=3,
        channel_domain=domain,
        deleted_at=None,
        e2ee={"ciphertext": "opaque"} if encrypted else None,
        content=None if encrypted else "Opening text",
    )
    session = AsyncMock()
    session.get.side_effect = [SimpleNamespace(id=2, origin_domain=domain, type=15), starter]
    monkeypatch.setattr(
        admin_portal, "load_channel_access", AsyncMock(return_value=SimpleNamespace(channel=post))
    )
    monkeypatch.setattr(admin_portal, "require_channel_permissions", AsyncMock())
    evidence, mode = await admin_portal.content_report_evidence(
        session,
        AsyncMock(),
        cast(Any, SimpleNamespace(domain=domain)),
        AsyncMock(),
        ReportCreate(target_type="forum_post", target_ref=f"3@{domain}", category="spam"),
    )
    assert evidence["content"] == ("Post title" if encrypted else "Post title\nOpening text")
    assert evidence["author_ref"] == f"7@{domain}"
    assert mode == ("e2ee_metadata" if encrypted else "plaintext")
    assert "opaque" not in json.dumps(evidence)


@pytest.mark.asyncio
async def test_task_report_requires_board_access_and_omits_file_urls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    domain = "alpha.localhost"
    session = AsyncMock()
    task = SimpleNamespace(
        channel_id=2,
        channel_domain=domain,
        guild_id=1,
        guild_domain=domain,
        creator_id=7,
        creator_domain=domain,
        title="Saved task",
        number=42,
        position=1,
        priority="high",
        assignee_id=None,
        completed_at=None,
        due_at=None,
        activity={"events": [{"actor": "8@alpha.localhost", "changes": ["Changed title"]}]},
        description="Details",
        custom_values={
            "files": [{"name": "Proof", "type": "file", "url": "https://example.com/private"}],
            "status": ["Ready"],
            "approved": False,
            "discussion": [
                {
                    "actor": "8@alpha.localhost",
                    "at": "2026-12-19T08:00:00Z",
                    "text": "**Ready**",
                    "reactions": {"<:wave:1@alpha.localhost>": ["7@alpha.localhost"]},
                }
            ],
        },
    )
    fields = [
        {"id": "files", "name": "Evidence", "type": "attachments"},
        {"id": "status", "name": "Review", "type": "multiselect"},
        {"id": "approved", "name": "Approved", "type": "checkbox"},
        {"id": "discussion", "name": "Discussion", "type": "comments"},
    ]
    result = Mock()
    result.one_or_none.return_value = (task, fields, "OPS", "Planned")
    session.execute.return_value = result
    access = AsyncMock()
    permissions = AsyncMock(side_effect=HTTPException(status_code=403))
    monkeypatch.setattr(admin_portal, "load_channel_access", access)
    monkeypatch.setattr(admin_portal, "require_channel_permissions", permissions)
    args = (
        session,
        AsyncMock(),
        cast(Any, SimpleNamespace(domain=domain)),
        AsyncMock(),
        ReportCreate(target_type="task", target_ref=f"3@{domain}", category="spam"),
    )
    with pytest.raises(HTTPException) as denied:
        await admin_portal.content_report_evidence(*args)
    assert denied.value.status_code == 403
    assert access.await_args.args[-1] == f"2@{domain}"
    permissions.side_effect = None
    evidence, _ = await admin_portal.content_report_evidence(*args)
    task.title = "Edited"
    task.custom_values["discussion"][0]["text"] = "Revised"
    task.custom_values["discussion"][0]["reactions"].clear()
    assert evidence["task_comments"][0]["text"] == "**Ready**"
    assert evidence["task_comments"][0]["reactions"] == {
        "<:wave:1@alpha.localhost>": ["7@alpha.localhost"]
    }
    task.custom_values["status"].clear()
    task.custom_values["files"][0]["name"] = "Changed"
    task.activity["events"][0]["changes"].clear()
    fields[1]["name"] = "Renamed"
    snapshot = cast(dict[str, Any], evidence["task_snapshot"])
    assert snapshot["fields"][0]["value"] == [{"name": "Proof", "type": "file"}]
    assert snapshot["fields"][1]["name"] == "Review"
    assert snapshot["fields"][1]["value"] == ["Ready"]
    assert snapshot["fields"][2]["value"] is False
    assert evidence["content"] == "Saved task\nDetails"
    assert evidence["task_activity"][0]["changes"] == ["Changed title"]
    assert evidence["task_activity"][0]["actor"] == "8@alpha.localhost"
    assert "author_ref" not in evidence
    assert "private" not in json.dumps(evidence)
