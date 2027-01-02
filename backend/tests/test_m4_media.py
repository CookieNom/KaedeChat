import asyncio
import io
import struct
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from fastapi import HTTPException, Response
from PIL import Image
from sqlalchemy import update

from app.api import channels, webhooks
from app.api import media as media_api
from app.api.channels import require_attachment_upload_channel
from app.api.media import select_variant
from app.api.webhooks import new_webhook_token, token_digest
from app.chat.payloads import guild_payload
from app.chat.schemas import MessageCreate
from app.core.settings import Settings
from app.core.types import EntityRef
from app.db.models import (
    Attachment,
    Channel,
    DMConversation,
    DMParticipant,
    Guild,
    Message,
    Role,
    User,
    Webhook,
)
from app.media.jobs import image_derivatives_are_current
from app.media.photodna import PhotoDNAInputRejected, inspect_image_for_photodna
from app.media.processing import (
    IMAGE_PIPELINE_VERSION,
    MediaValidationError,
    clamav_scan,
    detect_audio_container,
    image_derivative_sizes,
    image_derivatives,
    normalize_declared_type,
    sanitize_filename,
    sniff_content_type,
    validate_detected_type,
)
from app.media.service import clean_object_key, media_redirect_response, original_object_key
from app.media.storage import (
    S3Storage,
    StorageError,
    media_url_origin,
    validate_media_url_origin,
)
from app.media.tombstones import lock_media_tombstone_ref


def settings(**overrides: object) -> Settings:
    values: dict[str, object] = {
        "domain": "alpha.localhost",
        "environment": "test",
        "secret_key": "AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxwdHh8=",
        "database_url": "postgresql+asyncpg://kaede:kaede@postgres/kaede",
        "dragonfly_url": "redis://dragonfly:6379/0",
        "media_public_base_url": "https://media.alpha.localhost",
        "media_s3_access_key": "GK00000000000000000000000000000000",
        "media_s3_secret_key": "0" * 64,
    }
    values.update(overrides)
    return Settings(**values)  # type: ignore[arg-type]


async def test_clamav_requires_an_unambiguous_stream_verdict(monkeypatch) -> None:
    reader = AsyncMock()
    writer = Mock(drain=AsyncMock())
    monkeypatch.setattr(asyncio, "open_connection", AsyncMock(return_value=(reader, writer)))
    config = settings(media_scan_enabled=True)
    reader.readuntil.return_value = b"stream: OK\0"
    assert await clamav_scan(b"data", config) == "clean"
    reader.readuntil.return_value = b"stream: Test.Signature FOUND\0"
    assert await clamav_scan(b"data", config) == "infected"
    for reply in (b"stream: NOT OK\0", b"other: OK\0", b"stream: ERROR\nstream: OK\0"):
        reader.readuntil.return_value = reply
        with pytest.raises(RuntimeError, match="indeterminate"):
            await clamav_scan(b"data", config)


def test_presigned_upload_is_deterministic_and_narrowly_scoped() -> None:
    url = S3Storage(settings()).presign(
        "PUT",
        "kaede-attachments",
        "alpha.localhost/123/original",
        expires=900,
        now=datetime(2026, 7, 19, 12, 0, tzinfo=UTC),
        content_length=123,
    )
    parsed = urlsplit(url)
    query = parse_qs(parsed.query)
    assert parsed.scheme == "https"
    assert parsed.hostname == "media.alpha.localhost"
    assert parsed.path == "/kaede-attachments/alpha.localhost/123/original"
    assert query["X-Amz-Expires"] == ["900"]
    assert query["X-Amz-SignedHeaders"] == ["content-length;host"]
    assert query["X-Amz-Signature"] == [
        "7b07f2e07d78caf84f0b97231ba955888419cfb4e658ff2ec8679d04b4da703d"
    ]


def test_client_staging_and_server_clean_keys_cannot_alias() -> None:
    staging = original_object_key("alpha.localhost", 123)
    final = clean_object_key("alpha.localhost", 123, "a" * 64)
    assert staging == "alpha.localhost/123/staging/original"
    assert final == f"alpha.localhost/123/clean/{'a' * 64}/original"


def test_external_s3_presigning_uses_configured_region_and_session_token() -> None:
    configured = settings(
        media_storage_backend="s3",
        media_public_base_url="https://s3.us-west-004.backblazeb2.com",
        media_s3_endpoint="https://s3.us-west-004.backblazeb2.com",
        media_s3_region="us-west-004",
        media_s3_session_token="0" * 64,
    )
    url = S3Storage(configured).presign(
        "GET",
        "kaede-attachments",
        "alpha.localhost/123/original",
        expires=900,
        now=datetime(2026, 7, 19, 12, 0, tzinfo=UTC),
    )
    parsed = urlsplit(url)
    query = parse_qs(parsed.query)
    assert parsed.hostname == "s3.us-west-004.backblazeb2.com"
    assert parsed.path == "/kaede-attachments/alpha.localhost/123/original"
    assert "/us-west-004/s3/aws4_request" in query["X-Amz-Credential"][0]
    assert query["X-Amz-Security-Token"] == ["0" * 64]


def test_virtual_hosted_s3_presigning_places_bucket_in_host() -> None:
    configured = settings(
        media_public_base_url="https://s3.example.com",
        media_s3_addressing_style="virtual",
    )
    url = S3Storage(configured).presign(
        "GET",
        "kaede-attachments",
        "alpha.localhost/123/original",
        expires=60,
        now=datetime(2026, 7, 19, 12, 0, tzinfo=UTC),
    )
    parsed = urlsplit(url)
    assert parsed.hostname == "kaede-attachments.s3.example.com"
    assert parsed.path == "/alpha.localhost/123/original"
    assert media_url_origin(url) == "https://kaede-attachments.s3.example.com"


def test_media_capability_origin_is_exact_and_exposed_on_redirects() -> None:
    location = "https://objects.example:8443/object?signature=opaque"
    origin = "https://objects.example:8443"
    validate_media_url_origin(location, origin)
    with pytest.raises(ValueError, match="escaped"):
        validate_media_url_origin(location, "https://objects.example")

    response = media_redirect_response(location)
    assert response.headers["location"] == location
    assert response.headers["X-Kaede-Media-Origin"] == origin


async def test_storage_retries_before_exposing_a_range(monkeypatch: pytest.MonkeyPatch) -> None:
    unavailable = httpx.Response(503, stream=httpx.ByteStream(b"unavailable"))
    partial = httpx.Response(
        206,
        headers={"Content-Range": "bytes 2-4/8", "Content-Length": "3"},
        stream=httpx.ByteStream(b"cde"),
    )
    send = AsyncMock(side_effect=[httpx.ReadTimeout("timeout"), unavailable, partial])
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())

    stream = await S3Storage(settings()).open_get("bucket", "key", max_bytes=3, byte_range=(2, 4))
    assert unavailable.is_closed
    assert [chunk async for chunk in stream.chunks()] == [b"cde"]
    assert partial.is_closed
    assert [call.args[0].headers["Range"] for call in send.await_args_list] == ["bytes=2-4"] * 3


async def test_storage_bounds_retries_and_respects_denials(monkeypatch: pytest.MonkeyPatch) -> None:
    send = AsyncMock(
        side_effect=[httpx.Response(502) for _ in range(3)]
        + [httpx.Response(403), httpx.Response(503, headers={"Retry-After": "60"})]
    )
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    storage = S3Storage(settings())
    with pytest.raises(StorageError, match="502") as error:
        await storage.head("bucket", "key")
    assert error.value.retryable
    with pytest.raises(StorageError, match="403") as error:
        await storage.get("bucket", "key", max_bytes=3)
    assert not error.value.retryable
    with pytest.raises(StorageError, match="503"):
        await storage.head("bucket", "key")
    assert send.await_count == 5


async def test_storage_does_not_replay_a_broken_stream(monkeypatch: pytest.MonkeyPatch) -> None:
    class BrokenStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"a"
            raise httpx.ReadError("connection dropped")

    response = httpx.Response(200, stream=BrokenStream())
    send = AsyncMock(return_value=response)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)
    stream = await S3Storage(settings()).open_get("bucket", "key", max_bytes=3)
    chunks = stream.chunks()
    assert await anext(chunks) == b"a"
    with pytest.raises(httpx.ReadError):
        await anext(chunks)
    assert response.is_closed
    send.assert_awaited_once()


async def test_external_bucket_verification_never_creates_when_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(404, request=request)

    original_client = httpx.AsyncClient
    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kwargs: original_client(transport=transport, **kwargs),
    )
    storage = S3Storage(settings(media_storage_backend="s3", media_s3_region="us-east-1"))
    with pytest.raises(StorageError, match="does not exist"):
        await storage.ensure_bucket("kaede-attachments", create_if_missing=False)
    assert [request.method for request in requests] == ["HEAD"]


async def test_external_bucket_creation_uses_region_and_temporary_credentials(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    requests: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.method == "HEAD":
            return httpx.Response(404, request=request)
        from xml.etree import ElementTree

        document = ElementTree.fromstring(await request.aread())  # noqa: S314 -- locally generated request
        namespace = "{http://s3.amazonaws.com/doc/2006-03-01/}"
        assert document.tag == namespace + "CreateBucketConfiguration"
        assert document.findtext(namespace + "LocationConstraint") == "us-west-004"
        return httpx.Response(200, request=request)

    original_client = httpx.AsyncClient
    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kwargs: original_client(transport=transport, **kwargs),
    )
    storage = S3Storage(
        settings(
            media_storage_backend="s3",
            media_s3_region="us-west-004",
            media_s3_session_token="temporary-session-token-1234567890",
        )
    )
    await storage.ensure_bucket("kaede-attachments", create_if_missing=True)
    assert [request.method for request in requests] == ["HEAD", "PUT"]
    assert all(
        request.headers["X-Amz-Security-Token"] == "temporary-session-token-1234567890"
        for request in requests
    )


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        (b"\x89PNG\r\n\x1a\nrest", "image/png"),
        (b"\xff\xd8\xffrest", "image/jpeg"),
        (b"GIF89arest", "image/gif"),
        (b"\0\0\0\x18ftypqt  ", "video/quicktime"),
        (b"\0\0\0\x18ftypM4V ", "video/mp4"),
        (b"\0\0\0\x18ftyp3gp5", "video/3gpp"),
        (b"\0\0\0\x14ftypmif1\0\0\0\0heic", "image/heic"),
        (b"\0\0\0\x14ftypmif1\0\0\0\0avif", "image/avif"),
        (b"\0\0\0\x10ftypmp42\0\0\0\0avif", "video/mp4"),
        (b"\0\0\0\x18ftypcrx ", "application/octet-stream"),
        (b"\x1aE\xdf\xa3\x42\x82\x88matroska", "video/x-matroska"),
        (b"RIFF\0\0\0\0AVI ", "video/x-msvideo"),
        (b"FLV\x01", "video/x-flv"),
        (b"\x47" + b"\0" * 187, "application/octet-stream"),
        ((b"\x47" + b"\0" * 187) * 3, "video/mp2t"),
        (b"%PDF-1.7", "application/pdf"),
        (b"plain text", "text/plain"),
        (b"MZ" + b"\0" * 30, "application/x-executable"),
        (b"<svg onload='x'>", "text/html"),
    ],
)
def test_magic_byte_sniffing(body: bytes, expected: str) -> None:
    assert sniff_content_type(body) == expected


def test_declared_mime_cannot_smuggle_active_content() -> None:
    assert normalize_declared_type("image/png; charset=binary") == "image/png"
    with pytest.raises(MediaValidationError):
        validate_detected_type("image/png", "text/html")
    with pytest.raises(MediaValidationError):
        normalize_declared_type("image/svg+xml")
    with pytest.raises(MediaValidationError):
        validate_detected_type("video/mp4", "image/heic")
    validate_detected_type(normalize_declared_type("video/x-m4v"), "video/quicktime")
    validate_detected_type(normalize_declared_type("image/apng"), "image/png")
    validate_detected_type("image/heic", "image/jpeg")


@pytest.mark.parametrize("container", ["mp4", "webm"])
@pytest.mark.parametrize("streams", [b"audio\n", b"video\naudio\n", b"", b"video\n"])
async def test_voice_audio_containers_preserve_audio_type(
    monkeypatch: pytest.MonkeyPatch, container: str, streams: bytes
) -> None:
    declared = normalize_declared_type(f"audio/{container}; codecs=opus")
    body = b"\0\0\0\x18ftypM4A " if container == "mp4" else b"\x1aE\xdf\xa3webm"
    detected = sniff_content_type(body)
    process = SimpleNamespace(returncode=0, communicate=AsyncMock(return_value=(streams, b"")))
    monkeypatch.setattr("asyncio.create_subprocess_exec", AsyncMock(return_value=process))
    if streams == b"audio\n":
        resolved = await detect_audio_container(body, declared, detected)
        assert resolved == declared
        validate_detected_type(declared, resolved)
    else:
        with pytest.raises(MediaValidationError):
            await detect_audio_container(body, declared, detected)


async def test_audio_container_cannot_disguise_other_file_types() -> None:
    detected = await detect_audio_container(b"<html>", "audio/mp4", "text/html")
    with pytest.raises(MediaValidationError):
        validate_detected_type("audio/mp4", detected)


def test_filename_is_reduced_to_a_safe_display_name() -> None:
    assert sanitize_filename("../../paper<script>.png") == "paper_script_.png"
    assert sanitize_filename("... ") == "upload"


def test_message_can_be_attachment_only_but_not_empty() -> None:
    assert MessageCreate(content=None, attachment_ids=["1"]).content is None
    with pytest.raises(ValueError):
        MessageCreate(content=None)


async def test_remote_channel_ticket_stays_on_the_uploader_home(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user = User(
        id=20,
        origin_domain="alpha.localhost",
        is_local=True,
        username="owner",
        password_hash="unused",
    )
    channel = Channel(
        id=30,
        origin_domain="guild.example",
        guild_id=40,
        guild_domain="guild.example",
        type=0,
        name="general",
        created_floor_id=1,
    )
    access = SimpleNamespace(channel=channel, guild=SimpleNamespace())
    issue = AsyncMock(return_value={"id": "50", "origin_domain": "alpha.localhost"})
    monkeypatch.setattr(media_api, "enforce_client_rate_limit", AsyncMock())
    monkeypatch.setattr(
        media_api,
        "require_channel_attachment_access",
        AsyncMock(return_value=access),
    )
    monkeypatch.setattr(media_api, "issue_channel_attachment_ticket", issue)
    signed = AsyncMock(side_effect=AssertionError("channel tickets must not move authorities"))
    monkeypatch.setattr(media_api, "signed_request", signed)

    rendered = await media_api.create_channel_attachment_ticket(
        EntityRef("30@guild.example"),
        media_api.UploadTicketRequest(
            filename="photo.png",
            content_type="image/png",
            size=128,
        ),
        Response(),
        SimpleNamespace(user=user),
        SimpleNamespace(),
        SimpleNamespace(),
        SimpleNamespace(),
        SimpleNamespace(domain="alpha.localhost"),
    )

    assert rendered == {"id": "50", "origin_domain": "alpha.localhost"}
    issue.assert_awaited_once()
    assert issue.await_args.args[3] is user
    assert issue.await_args.args[4] is access
    signed.assert_not_awaited()


def test_channel_ticket_provenance_cannot_be_rebound() -> None:
    channel = Channel(
        id=30,
        origin_domain="guild.example",
        guild_id=40,
        guild_domain="guild.example",
        type=0,
        name="general",
        created_floor_id=1,
    )
    attachment = Attachment(
        id=50,
        origin_domain="alpha.localhost",
        uploader_id=20,
        uploader_domain="alpha.localhost",
        filename="photo.png",
        content_type="image/png",
        size=128,
        object_key="alpha.localhost/50/staging/original",
        purpose="attachment",
        upload_channel_id=31,
        upload_channel_domain="guild.example",
    )

    with pytest.raises(HTTPException) as caught:
        require_attachment_upload_channel(attachment, channel)

    assert caught.value.status_code == 404
    assert caught.value.detail == {"code": "ATTACHMENT_NOT_FOUND"}

    attachment.upload_channel_id = channel.id
    require_attachment_upload_channel(attachment, channel)

    thread = Channel(
        id=32,
        origin_domain="guild.example",
        guild_id=40,
        guild_domain="guild.example",
        type=11,
        name="forum post",
        parent_id=channel.id,
        parent_domain=channel.origin_domain,
        created_floor_id=1,
    )
    require_attachment_upload_channel(attachment, thread, allow_parent=True)
    with pytest.raises(HTTPException):
        require_attachment_upload_channel(attachment, thread)

    with pytest.raises(ValueError):
        MessageCreate(content="hello", attachment_ids=["1", "1"])


def test_guild_payload_includes_both_public_image_hashes() -> None:
    guild = Guild(
        id=10,
        origin_domain="alpha.localhost",
        name="Paper Lantern",
        icon_hash="icon-digest",
        banner_hash="banner-digest",
        owner_id=20,
        owner_domain="alpha.localhost",
        permission_generation=1,
        unavailable=False,
    )

    payload = guild_payload(guild)

    assert payload["icon_hash"] == "icon-digest"
    assert payload["banner_hash"] == "banner-digest"


def test_guild_payload_exposes_safe_replica_health_without_internal_detail() -> None:
    guild = Guild(
        id=10,
        origin_domain="remote.example",
        name="Remote guild",
        owner_id=20,
        owner_domain="remote.example",
        permission_generation=1,
        unavailable=False,
        sync_status="quota_paused",
        sync_error_code="KAED_FED_REPLICA_QUOTA_EXCEEDED",
        sync_error="internal database sizing detail",
    )

    payload = guild_payload(guild)

    assert payload["sync_status"] == "quota_paused"
    assert payload["sync_error_code"] == "KAED_FED_REPLICA_QUOTA_EXCEEDED"
    assert "sync_error" not in payload

    guild.sync_error_code = "FEDERATION_IDENTITY_STORAGE_QUOTA_EXCEEDED"
    payload = guild_payload(guild)
    assert payload["sync_error_code"] == "FEDERATION_IDENTITY_STORAGE_QUOTA_EXCEEDED"
    assert "sync_error" not in payload
    assert "internal database sizing detail" not in str(payload)


@pytest.mark.parametrize(
    ("kind", "purpose", "field"),
    (("icon", "guild_icon", "icon_hash"), ("banner", "guild_banner", "banner_hash")),
)
async def test_guild_asset_commit_refreshes_server_version_before_render(
    monkeypatch: pytest.MonkeyPatch, kind: str, purpose: str, field: str
) -> None:
    digest = "a" * 64
    user = User(
        id=20,
        origin_domain="alpha.localhost",
        is_local=True,
        username="owner",
        password_hash="unused",
        profile_version=1,
        profile_resolved=True,
    )
    guild = Guild(
        id=10,
        origin_domain="alpha.localhost",
        name="Paper Lantern",
        owner_id=user.id,
        owner_domain=user.origin_domain,
        permission_generation=1,
        history_policy_generation=1,
        federated_history_policy="disabled",
        next_event_seq=1,
        last_event_seq=0,
        sync_status="ready",
        unavailable=False,
    )
    attachment = Attachment(
        id=30,
        origin_domain="alpha.localhost",
        uploader_id=user.id,
        uploader_domain=user.origin_domain,
        filename="icon.png",
        content_type="image/png",
        detected_content_type="image/png",
        size=128,
        object_key="alpha.localhost/30/clean/original",
        content_sha256=digest,
        variants={},
        scan_status="clean",
        purpose=purpose,
    )
    calls: list[str] = []

    class Session:
        async def flush(self) -> None:
            calls.append("flush")

        async def refresh(self, value: object) -> None:
            assert value is guild
            calls.append("refresh")
            guild.updated_at = datetime(2026, 8, 11, tzinfo=UTC)

        async def commit(self) -> None:
            calls.append("commit")

    async def no_op(*args: object, **kwargs: object) -> None:
        return None

    async def local_guild(*args: object, **kwargs: object) -> Guild:
        return guild

    async def finalize_attachment(*args: object, **kwargs: object) -> Attachment:
        return attachment

    async def bind_asset(*args: object, **kwargs: object) -> None:
        return None

    original_guild_payload = media_api.guild_payload

    def render_guild(value: Guild) -> dict[str, object]:
        # A synchronous serializer must never be the operation that triggers
        # an async lazy load for PostgreSQL's expired ``updated_at`` value.
        assert value is guild
        assert value.updated_at == datetime(2026, 8, 11, tzinfo=UTC)
        assert "refresh" in calls
        calls.append("render")
        return original_guild_payload(value)

    monkeypatch.setattr(media_api, "local_guild", local_guild)
    monkeypatch.setattr(media_api, "require_permissions", no_op)
    monkeypatch.setattr(media_api, "finalize_attachment", finalize_attachment)
    monkeypatch.setattr(media_api, "bind_asset", bind_asset)
    monkeypatch.setattr(media_api, "queue_guild_mutation", no_op)
    monkeypatch.setattr(media_api, "wake_queued_guild_federation", no_op)
    monkeypatch.setattr(media_api, "publish_dispatch", no_op)
    monkeypatch.setattr(media_api, "guild_payload", render_guild)

    rendered = await media_api.commit_guild_asset(
        guild_id=media_api.EntityRef(f"{guild.id}@{guild.origin_domain}"),
        kind=kind,  # type: ignore[arg-type]
        payload=media_api.AssetCommitRequest(attachment_id=str(attachment.id)),
        response=Response(),
        auth=SimpleNamespace(user=user),  # type: ignore[arg-type]
        session=Session(),  # type: ignore[arg-type]
        redis=object(),  # type: ignore[arg-type]
        settings=settings(),
    )

    assert getattr(guild, field) == digest
    assert rendered["id"] == str(attachment.id)
    assert calls[:3] == ["flush", "refresh", "render"]


async def test_role_icon_mutation_queueing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    digest = "c" * 64
    user = User(
        id=20,
        origin_domain="alpha.localhost",
        is_local=True,
        username="owner",
        password_hash="unused",
        profile_version=1,
        profile_resolved=True,
    )
    guild = Guild(
        id=10,
        origin_domain="alpha.localhost",
        name="Paper Lantern",
        owner_id=user.id,
        owner_domain=user.origin_domain,
        permission_generation=1,
        history_policy_generation=1,
        federated_history_policy="disabled",
        next_event_seq=1,
        last_event_seq=0,
        sync_status="ready",
        unavailable=False,
    )
    role = Role(
        id=11,
        origin_domain=guild.origin_domain,
        guild_id=guild.id,
        guild_domain=guild.origin_domain,
        name="Grand Guard",
        permissions=0,
        color=0,
        position=1,
        hoist=False,
        mentionable=False,
    )
    attachment = Attachment(
        id=30,
        origin_domain=guild.origin_domain,
        uploader_id=user.id,
        uploader_domain=user.origin_domain,
        filename="guard.png",
        content_type="image/png",
        detected_content_type="image/png",
        size=128,
        object_key="alpha.localhost/30/clean/original",
        content_sha256=digest,
        variants={},
        scan_status="clean",
        purpose="role_icon",
    )
    mutations: list[tuple[str, dict[str, object]]] = []

    class Session:
        async def flush(self) -> None:
            return None

        async def refresh(self, value: object) -> None:
            return None

        async def commit(self) -> None:
            return None

    async def no_op(*args: object, **kwargs: object) -> None:
        return None

    async def local_guild(*args: object, **kwargs: object) -> Guild:
        return guild

    async def manageable_role(*args: object, **kwargs: object) -> Role:
        return role

    async def finalize_attachment(*args: object, **kwargs: object) -> Attachment:
        return attachment

    async def bind_asset(*args: object, **kwargs: object) -> None:
        assert args[2] == f"role:{role.origin_domain}:{role.id}:icon"
        return None

    async def queue_mutation(*args: object, **kwargs: object) -> None:
        mutations.append((str(args[4]), args[5]))  # type: ignore[arg-type]

    monkeypatch.setattr(media_api, "local_guild", local_guild)
    monkeypatch.setattr(media_api, "require_permissions", no_op)
    monkeypatch.setattr(media_api, "local_manageable_role", manageable_role)
    monkeypatch.setattr(media_api, "finalize_attachment", finalize_attachment)
    monkeypatch.setattr(media_api, "bind_asset", bind_asset)
    monkeypatch.setattr(media_api, "queue_guild_mutation", queue_mutation)
    monkeypatch.setattr(media_api, "wake_queued_guild_federation", no_op)
    monkeypatch.setattr(media_api, "publish_dispatch", no_op)

    rendered = await media_api.commit_role_icon(
        guild_id=media_api.EntityRef(f"{guild.id}@{guild.origin_domain}"),
        role_id=media_api.EntityRef(f"{role.id}@{role.origin_domain}"),
        payload=media_api.AssetCommitRequest(attachment_id=str(attachment.id)),
        response=Response(),
        auth=SimpleNamespace(user=user),  # type: ignore[arg-type]
        session=Session(),  # type: ignore[arg-type]
        redis=object(),  # type: ignore[arg-type]
        settings=settings(),
    )

    assert role.icon_hash == digest
    assert rendered["icon_hash"] == digest
    assert mutations == [("guild.role.update", {"role": rendered})]


@pytest.mark.parametrize(("kind", "field"), (("avatar", "avatar_hash"), ("banner", "banner_hash")))
async def test_user_asset_commit_updates_each_profile_image_kind(
    monkeypatch: pytest.MonkeyPatch, kind: str, field: str
) -> None:
    digest = "b" * 64
    user = User(
        id=20,
        origin_domain="alpha.localhost",
        is_local=True,
        username="owner",
        password_hash="unused",
        profile_version=1,
        profile_resolved=True,
    )
    attachment = Attachment(
        id=31,
        origin_domain=user.origin_domain,
        uploader_id=user.id,
        uploader_domain=user.origin_domain,
        filename=f"{kind}.png",
        content_type="image/png",
        detected_content_type="image/png",
        size=128,
        object_key=f"{user.origin_domain}/31/clean/original",
        content_sha256=digest,
        variants={},
        scan_status="clean",
        purpose=kind,
    )

    class Session:
        async def scalar(self, statement: object) -> User:
            return user

        async def commit(self) -> None:
            return None

    async def finalize_attachment(*args: object, **kwargs: object) -> Attachment:
        return attachment

    bind_asset = AsyncMock(return_value=None)

    async def friend_updates(*args: object, **kwargs: object) -> set[str]:
        return set()

    async def no_op(*args: object, **kwargs: object) -> None:
        return None

    monkeypatch.setattr(media_api, "finalize_attachment", finalize_attachment)
    monkeypatch.setattr(media_api, "bind_asset", bind_asset)
    monkeypatch.setattr(media_api, "queue_profile_updates", friend_updates)
    monkeypatch.setattr(media_api, "publish_dispatch", no_op)

    session = Session()
    rendered = await media_api.commit_user_asset(
        kind=kind,  # type: ignore[arg-type]
        payload=media_api.AssetCommitRequest(attachment_id=str(attachment.id)),
        response=Response(),
        auth=SimpleNamespace(user=user),  # type: ignore[arg-type]
        session=session,  # type: ignore[arg-type]
        redis=object(),  # type: ignore[arg-type]
        settings=settings(),
    )

    assert getattr(user, field) == digest
    assert user.profile_version == 2
    assert rendered["id"] == str(attachment.id)

    bind_asset.assert_awaited_once_with(
        session, attachment, f"user:alpha.localhost:{user.id}:{kind}"
    )


async def test_banner_commit_during_media_processing(
    media_sessions, wait_for_postgres_lock, monkeypatch
) -> None:
    sessions, domain = media_sessions
    digest = "b" * 64
    monkeypatch.setattr(media_api, "publish_dispatch", AsyncMock())
    async with sessions.begin() as seed:
        seed.add(
            Attachment(
                id=31,
                origin_domain=domain,
                uploader_id=20,
                uploader_domain=domain,
                purpose="banner",
                filename="banner.png",
                content_type="image/png",
                size=128,
                object_key=original_object_key(domain, 31),
                finalized_at=datetime.now(UTC),
            )
        )

    async with sessions() as api, sessions() as worker:
        user = await api.get(User, (20, domain))
        # Another profile edit lands after authentication.
        await worker.execute(
            update(User).where(User.origin_domain == domain).values(profile_version=2)
        )
        await worker.commit()
        asset = await worker.get(Attachment, (31, domain), with_for_update=True)
        asset.detected_content_type = "image/png"
        asset.content_sha256 = digest
        await worker.flush()
        async with asyncio.TaskGroup() as group:
            commit = group.create_task(
                media_api.commit_user_asset(
                    "banner",
                    media_api.AssetCommitRequest(attachment_id="31"),
                    Response(),
                    SimpleNamespace(user=user),
                    api,
                    AsyncMock(),
                    settings(domain=domain),
                )
            )
            await wait_for_postgres_lock(api.bind, commit)
            # A second write in this transaction rechecks the uploader FK.
            asset.object_key = clean_object_key(domain, 31, digest)
            asset.scan_status = "clean"
            await worker.commit()
        assert commit.result()["scan_status"] == "clean"
        await worker.refresh(asset)
        assert asset.asset_binding == f"user:{domain}:20:banner"
        assert user.banner_hash == digest
        assert user.profile_version == 3


def _photo_message(domain: str, *, webhook: bool = False) -> Message:
    return Message(
        id=40,
        origin_domain=domain,
        channel_id=31,
        channel_domain=domain,
        author_id=20,
        author_domain=domain,
        content="photo",
        webhook_id=32 if webhook else None,
        webhook_domain=domain if webhook else None,
    )


def _photo_attachment(domain: str) -> Attachment:
    return Attachment(
        id=41,
        origin_domain=domain,
        message_id=40,
        message_domain=domain,
        uploader_id=20,
        uploader_domain=domain,
        filename="photo.png",
        content_type="image/png",
        size=128,
        object_key=original_object_key(domain, 41),
        finalized_at=datetime.now(UTC),
        scan_status="clean",
    )


@pytest.mark.parametrize("webhook", [False, True], ids=["download", "webhook-scan"])
async def test_edit_waits_for_media_before_locking_message(
    media_channel_sessions, wait_for_postgres_lock, monkeypatch, webhook
) -> None:
    sessions, domain = media_channel_sessions
    configured = settings(domain=domain)
    token = new_webhook_token()
    async with sessions.begin() as seed:
        if webhook:
            seed.add(
                Webhook(
                    id=32,
                    guild_id=30,
                    guild_domain=domain,
                    channel_id=31,
                    channel_domain=domain,
                    name="incoming",
                    creator_id=20,
                    creator_domain=domain,
                    token_hash=token_digest(token),
                )
            )
            await seed.flush()
        seed.add(_photo_message(domain, webhook=webhook))
        await seed.flush()
        seed.add(_photo_attachment(domain))
    async with sessions() as api, sessions() as media:
        if webhook:
            monkeypatch.setattr(webhooks, "publish_dispatch", AsyncMock())
            await lock_media_tombstone_ref(media, 41, domain)
            asset = await media.get(Attachment, (41, domain), with_for_update=True)
            asset.content_sha256 = "c" * 64
            await media.flush()
            request = webhooks.edit_webhook_message(
                32,
                token,
                EntityRef("40"),
                webhooks.WebhookMessageEdit(attachment_ids=["41"]),
                with_components=False,
                e2ee_device_id=None,
                session=api,
                settings=configured,
                redis=AsyncMock(),
            )
        else:
            monkeypatch.setattr(channels, "queue_guild_mutation", AsyncMock())
            monkeypatch.setattr(channels, "wake_queued_guild_federation", AsyncMock())
            monkeypatch.setattr(channels, "publish_channel_dispatch", AsyncMock())
            await media.get(Attachment, (41, domain), with_for_update={"read": True})
            redis = AsyncMock()
            redis.get.return_value = str(
                int(channels.Permission.VIEW_CHANNEL | channels.Permission.ATTACH_FILES)
            )
            request = channels.edit_message(
                EntityRef("31"),
                EntityRef("40"),
                channels.MessageEdit(attachment_ids=["41"]),
                SimpleNamespace(user=await api.get(User, (20, domain))),
                api,
                redis,
                configured,
            )
        async with asyncio.TaskGroup() as group:
            edit = group.create_task(request)
            await wait_for_postgres_lock(api.bind, edit)
            if webhook:
                # Processing rechecks the message FK on its second write.
                asset.object_key = clean_object_key(domain, 41, asset.content_sha256)
            else:
                # A download must recheck the message before minting a URL.
                await media.get(
                    Message, (40, domain), with_for_update={"read": True, "nowait": True}
                )
            await media.commit()
        assert [item["id"] for item in edit.result()["attachments"]] == ["41"]


async def test_dm_edit_removes_file_bound_by_concurrent_edit(
    media_sessions, wait_for_postgres_lock, monkeypatch
) -> None:
    sessions, domain = media_sessions
    configured = settings(domain=domain)
    monkeypatch.setattr(channels, "queue_dm_authority_mutation", AsyncMock(return_value=set()))
    monkeypatch.setattr(channels, "publish_dispatch", AsyncMock())
    monkeypatch.setattr(channels, "enqueue_best_effort", AsyncMock())
    async with sessions.begin() as seed:
        seed.add(Channel(id=31, origin_domain=domain, type=1, created_floor_id=31))
        seed.add(
            DMConversation(id=31, origin_domain=domain, authority_domain=domain, pair_key="c" * 64)
        )
        await seed.flush()
        seed.add(
            DMParticipant(
                conversation_id=31, conversation_domain=domain, user_id=20, user_domain=domain
            )
        )
        seed.add(_photo_message(domain))
    async with sessions() as first, sessions() as second:
        user = await second.get(User, (20, domain))
        access = await channels.load_channel_access(first, configured, user, EntityRef("31"))
        await channels.lock_message_delete_access(first, configured, access)
        await first.get(Message, (40, domain), with_for_update=True)
        async with asyncio.TaskGroup() as group:
            edit = group.create_task(
                channels.edit_message(
                    EntityRef("31"),
                    EntityRef("40"),
                    channels.MessageEdit(attachment_ids=[]),
                    SimpleNamespace(user=user),
                    second,
                    AsyncMock(),
                    configured,
                )
            )
            await wait_for_postgres_lock(second.bind, edit)
            first.add(_photo_attachment(domain))
            await first.commit()
        assert edit.result()["attachments"] == []
        assert (await first.get(Attachment, (41, domain))).deleted_at is not None


def test_missing_image_derivative_falls_back_to_scanned_original() -> None:
    attachment = Attachment(
        id=30,
        origin_domain="alpha.localhost",
        uploader_id=20,
        uploader_domain="alpha.localhost",
        filename="legacy.gif",
        content_type="image/gif",
        detected_content_type="image/gif",
        size=128,
        object_key="alpha.localhost/30/clean/original",
        variants={},
        scan_status="clean",
        purpose="attachment",
    )

    bucket, key, filename = select_variant(settings(), attachment, "thumbnail_512")

    assert bucket == "kaede-attachments"
    assert key == "alpha.localhost/30/clean/original"
    assert filename == "legacy.gif"


def test_legacy_animated_image_derivatives_are_marked_for_repair() -> None:
    attachment = Attachment(
        id=31,
        origin_domain="alpha.localhost",
        uploader_id=20,
        uploader_domain="alpha.localhost",
        filename="legacy.gif",
        content_type="image/gif",
        detected_content_type="image/gif",
        size=128,
        object_key="alpha.localhost/31/clean/original",
        variants={
            name: {"object_key": f"alpha.localhost/31/{name}.webp"}
            for name in ("thumbnail_128", "thumbnail_512", "thumbnail_1024")
        },
        scan_status="clean",
        purpose="avatar",
    )

    assert not image_derivatives_are_current(attachment)
    for variant in attachment.variants.values():
        variant["processing_version"] = IMAGE_PIPELINE_VERSION
    assert image_derivatives_are_current(attachment)


@pytest.mark.parametrize("purpose", ["avatar", "role_icon"])
def test_compact_profile_assets_require_only_their_display_variant(purpose: str) -> None:
    attachment = Attachment(
        id=32,
        origin_domain="alpha.localhost",
        uploader_id=20,
        uploader_domain="alpha.localhost",
        filename="avatar.gif",
        content_type="image/gif",
        detected_content_type="image/gif",
        size=128,
        object_key="alpha.localhost/32/clean/original",
        variants={
            "thumbnail_128": {
                "object_key": "alpha.localhost/32/thumbnail_128.webp",
                "processing_version": IMAGE_PIPELINE_VERSION,
            }
        },
        scan_status="clean",
        purpose=purpose,
    )

    assert image_derivative_sizes(purpose) == (128,)
    assert image_derivatives_are_current(attachment)


def test_webhook_token_generation_returns_distinct_tokens_and_hashes() -> None:
    first = new_webhook_token()
    second = new_webhook_token()
    assert first.startswith("kwh_")
    assert first != second
    assert len(token_digest(first)) == 32
    assert token_digest(first) != token_digest(second)


@pytest.mark.parametrize(
    ("image_format", "mime"),
    [("HEIF", "image/heic"), ("TIFF", "image/tiff"), ("BMP", "image/bmp")],
)
def test_still_image_scan_and_preview(image_format: str, mime: str) -> None:
    if image_format == "HEIF":
        # A 160x120 image with orientation 6, pre-encoded for decoder-only builds.
        data = (Path(__file__).parent / "fixtures/rotated.heic").read_bytes()
    else:
        source = io.BytesIO()
        exif = Image.Exif()
        exif[271] = "private camera"
        exif[274] = 6
        Image.new("RGB", (160, 120), "red").save(source, format=image_format, exif=exif.tobytes())
        data = source.getvalue()
    assert sniff_content_type(data) == mime
    assert inspect_image_for_photodna(data).frames == 1
    derivatives, _, _, width, height = image_derivatives(data, sizes=(160,))
    assert (width, height) == ((160, 120) if image_format == "BMP" else (120, 160))
    with Image.open(io.BytesIO(derivatives[0].content)) as rendered:
        assert not rendered.getexif()
        assert rendered.size == (width, height)


def test_multipage_tiff_is_rejected_before_scanning_or_previewing() -> None:
    source = io.BytesIO()
    page = Image.new("RGB", (160, 120), "red")
    page.save(source, format="TIFF", save_all=True, append_images=[page.copy()])
    with pytest.raises(PhotoDNAInputRejected):
        inspect_image_for_photodna(source.getvalue())
    with pytest.raises(MediaValidationError):
        image_derivatives(source.getvalue())


@pytest.mark.parametrize("image_format", ["GIF", "PNG", "AVIF", "WEBP"])
def test_image_pipeline_emits_safe_metadata_and_preserves_animation(image_format: str) -> None:
    source = io.BytesIO()
    frames = [Image.new("RGBA", (320, 180), color) for color in ("red", "blue", "green")]
    if image_format != "GIF":
        frames[0].putalpha(128)
    frames[0].save(
        source,
        format=image_format,
        save_all=True,
        append_images=frames[1:],
        duration=[100, 200, 300],
        loop=0,
    )
    inspection = inspect_image_for_photodna(source.getvalue())
    assert (inspection.frames, inspection.duration_ms) == (3, 600)
    derivatives, blurhash, perceptual_hash, width, height = image_derivatives(source.getvalue())
    assert all(item.animated and item.duration_ms == 600 for item in derivatives)
    assert [item.name for item in derivatives] == [
        "thumbnail_128",
        "thumbnail_512",
        "thumbnail_1024",
    ]
    assert (width, height) == (320, 180)
    assert blurhash
    assert len(perceptual_hash) == 16
    expected_sizes = [(128, 72), (320, 180), (320, 180)]
    for derivative, expected_size in zip(derivatives, expected_sizes, strict=True):
        assert (derivative.width, derivative.height) == expected_size
        with Image.open(io.BytesIO(derivative.content)) as rendered:
            assert rendered.format == "WEBP"
            assert rendered.size == expected_size
            assert rendered.n_frames == 3
            rendered.seek(0)
            if image_format != "GIF":
                assert rendered.convert("RGBA").getpixel((1, 1))[3] == 128
            first_frame = rendered.convert("RGB").getpixel((0, 0))
            rendered.seek(1)
            second_frame = rendered.convert("RGB").getpixel((0, 0))
            assert first_frame != second_frame
    # Equal-sized variants preserve equivalent encoded content.
    assert derivatives[1].content == derivatives[2].content


def test_sticker_missing_model_fails_offline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("REMBG_HOME", str(tmp_path))
    monkeypatch.delenv("U2NET_HOME", raising=False)
    source = io.BytesIO()
    Image.new("RGB", (64, 64), "red").save(source, format="PNG")
    with pytest.raises(MediaValidationError, match="background removal model is unavailable"):
        image_derivatives(source.getvalue(), transform={"sticker": True, "remove_background": True})
    assert not list(tmp_path.iterdir())


def test_sticker_crop_preserves_animation_timing() -> None:
    import pyvips  # type: ignore[import-untyped]

    source = io.BytesIO()
    frames = [Image.new("RGBA", (120, 80), color) for color in ("red", "blue")]
    frames[0].save(
        source,
        format="GIF",
        save_all=True,
        append_images=frames[1:],
        duration=[120, 280],
        loop=0,
    )
    derivatives, _, _, width, height = image_derivatives(
        source.getvalue(),
        transform={"crop": {"x": 0.25, "y": 0, "width": 0.5, "height": 1}},
    )
    assert (width, height) == (60, 80)
    with Image.open(io.BytesIO(derivatives[0].content)) as rendered:
        assert rendered.size == (60, 80)
        assert rendered.n_frames == 2
    rendered_vips = pyvips.Image.new_from_buffer(derivatives[0].content, "", n=-1)
    assert rendered_vips.get("delay") == [120, 280]


def test_sticker_pipeline_enforces_dimensions_duration_and_derivative_metadata() -> None:
    source = io.BytesIO()
    frames = [Image.new("RGBA", (320, 320), color) for color in ("red", "blue")]
    frames[0].save(
        source,
        format="GIF",
        save_all=True,
        append_images=frames[1:],
        duration=[120, 280],
        loop=0,
    )
    derivatives, _, _, width, height = image_derivatives(
        source.getvalue(),
        transform={"sticker": True},
    )
    assert (width, height) == (320, 320)
    assert all(item.animated and item.duration_ms == 400 for item in derivatives)

    non_square = io.BytesIO()
    Image.new("RGBA", (400, 200), "red").save(non_square, format="PNG")
    resized_derivatives, _, _, resized_w, resized_h = image_derivatives(
        non_square.getvalue(),
        transform={"sticker": True},
    )
    assert (resized_w, resized_h) == (320, 320)
    assert [(item.width, item.height) for item in resized_derivatives] == [
        (128, 128),
        (320, 320),
        (320, 320),
    ]

    too_long = io.BytesIO()
    frames[0].save(
        too_long,
        format="GIF",
        save_all=True,
        append_images=frames[1:],
        duration=[16_000, 16_000],
        loop=0,
    )
    with pytest.raises(MediaValidationError, match="30 seconds"):
        image_derivatives(too_long.getvalue(), transform={"sticker": True})
    with pytest.raises(MediaValidationError, match="30 seconds"):
        image_derivatives(too_long.getvalue())


@pytest.mark.parametrize("error", [struct.error("invalid EXIF"), TypeError("invalid EXIF")])
def test_invalid_orientation_metadata_becomes_terminal_input_error(monkeypatch, error):
    source = io.BytesIO()
    exif = Image.Exif()
    exif[274] = 6
    Image.new("RGB", (70, 80)).save(source, format="TIFF", exif=exif.tobytes())

    def invalid(_image):
        raise error

    monkeypatch.setattr("app.media.processing.ImageOps.exif_transpose", invalid)
    with pytest.raises(MediaValidationError):
        image_derivatives(source.getvalue())
