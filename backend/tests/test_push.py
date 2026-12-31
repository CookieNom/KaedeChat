from __future__ import annotations

import json
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from fastapi import HTTPException, Request
from pydantic import ValidationError

from app.api import push as push_api
from app.api.push import (
    _push_relay_rate_limit,
    relay_enrollment_key,
    rotated_token_fields,
)
from app.chat.payloads import public_user_display_name
from app.db.models import User
from app.federation.network import FederationNetworkError
from app.federation.security import FederationPrincipal
from app.push import client as push_client
from app.push.presentation import notification_previews_enabled, push_presentation
from app.push.relay import stable_wake_identifier, wake_mac
from app.push.schemas import (
    PushDeviceCreate,
    PushNotificationRedeem,
    PushNotificationResponse,
    PushNotificationWakeRedeem,
    PushRelaySubscriptionCreate,
    PushRelayWakeCreate,
)
from app.push.service import apns_voip_payload, fcm_relay_payload, fcm_sync_payload
from app.push.sync import (
    PushSyncEvent,
    claim_push_sync,
    issue_push_sync,
    load_push_sync,
    push_sync_key,
)


class MemoryRedis:
    def __init__(self) -> None:
        self.values: dict[str, str] = {}
        self.counters: dict[str, int] = {}
        self.expiries: dict[str, int] = {}

    async def set(self, key: str, value: str, **_: object) -> bool:
        if key in self.values:
            return False
        self.values[key] = value
        return True

    async def get(self, key: str) -> str | None:
        return self.values.get(key)

    async def getdel(self, key: str) -> str | None:
        return self.values.pop(key, None)

    async def delete(self, key: str) -> int:
        return int(self.values.pop(key, None) is not None)

    async def incr(self, key: str) -> int:
        self.counters[key] = self.counters.get(key, 0) + 1
        return self.counters[key]

    async def expire(self, key: str, seconds: int) -> bool:
        self.expiries[key] = seconds
        return True


def test_public_user_display_name_hides_unresolved_history_handle() -> None:
    unresolved = User(
        id=42,
        origin_domain="remote.example",
        username="history_deadbeef",
        is_local=False,
        profile_resolved=False,
    )
    resolved = User(
        id=43,
        origin_domain="remote.example",
        username="maple",
        display_name="Maple",
        is_local=False,
        profile_resolved=True,
    )

    label = public_user_display_name(unresolved)
    assert label.strip()
    assert unresolved.username not in label
    assert "deadbeef" not in label
    assert public_user_display_name(resolved) == "Maple"


def test_push_registration_accepts_native_platforms() -> None:
    android = PushDeviceCreate(
        installation_id=uuid4(), platform="android", token="a" * 64, device_name="Pixel"
    )
    ios = PushDeviceCreate(installation_id=uuid4(), platform="ios", token="b" * 64)
    assert android.platform == "android"
    assert android.device_name == "Pixel"
    assert ios.platform == "ios"


@pytest.mark.parametrize(
    "token",
    [
        "short",
        " " + "a" * 24,
        "a" * 20 + "\n",
        "a" * 10 + " " + "b" * 10,
    ],
)
def test_push_registration_rejects_malformed_tokens(token: str) -> None:
    with pytest.raises(ValidationError):
        PushDeviceCreate(installation_id=uuid4(), platform="android", token=token)


def test_push_registration_rejects_unknown_platforms() -> None:
    with pytest.raises(ValidationError):
        PushDeviceCreate(  # type: ignore[arg-type]
            installation_id=uuid4(), platform="windows", token="a" * 64
        )


def test_push_registration_requires_valid_installation_id() -> None:
    with pytest.raises(ValidationError):
        PushDeviceCreate(
            installation_id="not-a-uuid",  # type: ignore[arg-type]
            platform="android",
            token="a" * 64,
        )


def test_provider_token_rotation_updates_digest_and_ciphertext_together() -> None:
    now = datetime.now(UTC)
    body = PushDeviceCreate(
        installation_id=uuid4(),
        platform="ios",
        token="a" * 64,
        device_name="iPhone",
    )
    fields = rotated_token_fields(
        body,
        digest=b"d" * 32,
        encrypted=b"ciphertext",
        now=now,
    )

    assert fields["token_hash"] == b"d" * 32
    assert fields["token_encrypted"] == b"ciphertext"
    assert fields["platform"] == "ios"
    assert fields["last_seen_at"] is now


def test_push_presentation_hides_message_content_by_default() -> None:
    for is_dm, is_mention in ((True, False), (False, True)):
        title, body = push_presentation(
            show_preview=False,
            is_dm=is_dm,
            is_mention=is_mention,
            title="Alice in Staff",
            body="private message text",
        )
        assert title.strip() and body.strip()
        for private in ("Alice", "Staff", "private message text"):
            assert private not in title
            assert private not in body


def test_push_presentation_allows_opted_in_previews() -> None:
    assert push_presentation(
        show_preview=True,
        is_dm=False,
        is_mention=False,
        title="Alice in Lounge",
        body="Hello",
    ) == ("Alice in Lounge", "Hello")


def test_notification_previews_default_on_and_preserve_explicit_opt_out() -> None:
    assert notification_previews_enabled({}) is True
    assert notification_previews_enabled({"show_notification_previews": True}) is True
    assert notification_previews_enabled({"show_notification_previews": False}) is False


@pytest.mark.parametrize("platform", ["android", "ios"])
def test_fcm_payload_is_an_opaque_content_free_wake(platform: str) -> None:
    payload = fcm_sync_payload("provider-token", "x" * 43, platform)
    message = payload["message"]

    assert message["data"] == {"sync_version": "1", "event_token": "x" * 43}
    assert "notification" not in message
    rendered = str(payload)
    for private_value in (
        "private message text",
        "Alice",
        "channel_ref",
        "message_ref",
        "direct_message",
        "guild_message",
        "mention",
    ):
        assert private_value not in rendered


def test_fcm_payload_rejects_unknown_platform() -> None:
    with pytest.raises(ValueError, match="unsupported push platform"):
        fcm_sync_payload("provider-token", "x" * 43, "windows")


def test_content_free_relay_payload_and_mac_inclusion() -> None:
    secret = "A" * 43
    fields = {
        "route_id": "r" * 43,
        "event_token": "e" * 43,
        "delivery_id": "d" * 43,
        "expires_at": 2_000_000_000,
    }
    mac = wake_mac(secret, **fields)
    payload = fcm_relay_payload(
        "provider-token",
        **fields,
        wake_mac=mac,
        platform="android",
    )
    assert payload["message"]["data"] == {
        "sync_version": "2",
        "route_id": fields["route_id"],
        "event_token": fields["event_token"],
        "delivery_id": fields["delivery_id"],
        "expires_at": str(fields["expires_at"]),
        "wake_mac": mac,
    }
    rendered = str(payload)
    for private_value in ("user_id", "message_ref", "channel_ref", "sender", "content"):
        assert private_value not in rendered


def test_relay_payload_uses_ios_service_extension_fallback() -> None:
    payload = fcm_relay_payload(
        "provider-token",
        route_id="r" * 43,
        event_token="e" * 43,
        delivery_id="d" * 43,
        expires_at=2_000_000_000,
        wake_mac="m" * 43,
        platform="ios",
    )
    message = payload["message"]
    assert message["apns"]["headers"] == {
        "apns-push-type": "alert",
        "apns-priority": "10",
    }
    assert message["apns"]["payload"]["aps"]["mutable-content"] == 1
    assert "user_id" not in str(payload)


def test_apns_voip_payload_is_content_free_and_wake_schema_is_strict() -> None:
    fields = {
        "route_id": "r" * 43,
        "event_token": "e" * 43,
        "delivery_id": "d" * 43,
        "expires_at": 2_000_000_000,
        "wake_mac": "m" * 43,
    }
    payload = apns_voip_payload(**fields)
    assert payload == {
        "sync_version": "2",
        **fields,
        "expires_at": "2000000000",
        "aps": {"content-available": 1},
    }
    assert "call" not in str(payload)
    PushNotificationWakeRedeem(
        installation_id=uuid4(),
        version=2,
        **fields,
    )
    with pytest.raises(ValidationError):
        PushNotificationWakeRedeem(
            installation_id=uuid4(),
            version=2,
            **{**fields, "wake_mac": "short"},
        )


def test_relay_wake_schema_and_idempotency_identifiers_are_strict() -> None:
    settings = SimpleNamespace(secret_key_bytes=b"s" * 32)
    request_id = stable_wake_identifier(
        settings,  # type: ignore[arg-type]
        purpose="request",
        device_id="8a73864e-f353-4880-991e-fcbf1c916dbf",
        message_id=42,
        message_domain="remote.example",
        kind="mention",
    )
    assert len(request_id) == 43
    assert request_id == stable_wake_identifier(
        settings,  # type: ignore[arg-type]
        purpose="request",
        device_id="8a73864e-f353-4880-991e-fcbf1c916dbf",
        message_id=42,
        message_domain="remote.example",
        kind="mention",
    )
    wake = PushRelayWakeCreate(
        version=2,
        request_id=request_id,
        subscription_id="kps_" + "s" * 40,
        route_id="r" * 43,
        event_token="e" * 43,
        delivery_id="d" * 43,
        expires_at=2_000_000_000,
        wake_mac="m" * 43,
    )
    assert wake.version == 2
    with pytest.raises(ValidationError):
        PushRelayWakeCreate(**{**wake.model_dump(), "request_id": "not opaque"})
    with pytest.raises(ValidationError):
        PushRelayWakeCreate.model_validate({**wake.model_dump(), "version": True})
    with pytest.raises(ValidationError):
        PushRelayWakeCreate.model_validate({**wake.model_dump(), "expires_at": "2000000000"})


def test_relay_subscription_rejects_malformed_device_secrets() -> None:
    baseline = {
        "grant": {"origin": "home.example"},
        "provider_token": "p" * 32,
        "management_secret": "m" * 43,
    }
    assert PushRelaySubscriptionCreate.model_validate(baseline).management_secret == "m" * 43
    with pytest.raises(ValidationError) as denied:
        PushRelaySubscriptionCreate.model_validate({**baseline, "management_secret": "short"})
    assert [error["loc"] for error in denied.value.errors()] == [("management_secret",)]


def test_relay_pending_enrollment_keys_do_not_expose_device_routes() -> None:
    route = "r" * 43
    key = relay_enrollment_key(route)
    assert route not in key
    assert key == relay_enrollment_key(route)


def relay_request(method: str, path: str) -> Request:
    return Request(
        {
            "type": "http",
            "http_version": "1.1",
            "method": method,
            "scheme": "https",
            "path": path,
            "raw_path": path.encode(),
            "query_string": b"",
            "headers": [(b"host", b"relay.example")],
            "client": ("127.0.0.1", 1234),
            "server": ("relay.example", 443),
        }
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("available", "key", "accepted"),
    [(True, None, True), (False, None, False), (False, "worker-key", True)],
)
async def test_voip_enrollment_checks_worker_capability_without_api_secret(
    monkeypatch: pytest.MonkeyPatch, available: bool, key: str | None, accepted: bool
) -> None:
    verify = AsyncMock(side_effect=ValueError("stop after capability check"))
    monkeypatch.setattr(push_api, "_relay_registration_rate_limit", AsyncMock())
    monkeypatch.setattr(push_api, "matching_block", AsyncMock(return_value=None))
    monkeypatch.setattr(push_api, "verify_push_document", verify)
    with pytest.raises(HTTPException) as caught:
        await push_api.create_relay_subscription(
            PushRelaySubscriptionCreate(
                grant={"origin": "home.example"},
                provider="apns_voip",
                provider_token="p" * 32,
                management_secret="m" * 43,
            ),
            relay_request("POST", "/push/v1/subscriptions"),
            SimpleNamespace(),  # type: ignore[arg-type]
            SimpleNamespace(),  # type: ignore[arg-type]
            SimpleNamespace(
                push_relay_service_enabled=True,
                push_relay_url="https://relay.example",
                push_relay_voip_available=available,
                push_relay_apns_key_b64=key,
            ),  # type: ignore[arg-type]
        )
    assert caught.value.detail["code"] == (
        "PUSH_RELAY_GRANT_INVALID" if accepted else "PUSH_RELAY_VOIP_UNAVAILABLE"
    )
    assert bool(verify.await_count) is accepted


@pytest.mark.asyncio
@pytest.mark.parametrize(("level", "verifies_grant"), [("silence", True), ("suspend", False)])
async def test_push_relay_enrollment_ignores_guild_silence_but_honors_suspension(
    monkeypatch: pytest.MonkeyPatch,
    level: str,
    verifies_grant: bool,
) -> None:
    verify = AsyncMock(side_effect=ValueError("stop after the policy check"))
    monkeypatch.setattr(push_api, "_relay_registration_rate_limit", AsyncMock())
    monkeypatch.setattr(
        push_api,
        "matching_block",
        AsyncMock(return_value=SimpleNamespace(level=level)),
    )
    monkeypatch.setattr(push_api, "verify_push_document", verify)
    body = PushRelaySubscriptionCreate(
        grant={"origin": "home.example"},
        provider_token="p" * 32,
        management_secret="m" * 43,
    )

    with pytest.raises(HTTPException) as caught:
        await push_api.create_relay_subscription(
            body,
            relay_request("POST", "/push/v1/subscriptions"),
            SimpleNamespace(),  # type: ignore[arg-type]
            SimpleNamespace(),  # type: ignore[arg-type]
            SimpleNamespace(
                push_relay_service_enabled=True,
                push_relay_url="https://relay.example",
            ),  # type: ignore[arg-type]
        )

    assert caught.value.detail["code"] == "PUSH_RELAY_GRANT_INVALID"
    assert bool(verify.await_count) is verifies_grant


@pytest.mark.asyncio
@pytest.mark.parametrize(("level", "blocked"), [("silence", False), ("suspend", True)])
async def test_outbound_push_relay_ignores_silence_but_honors_suspension(
    monkeypatch: pytest.MonkeyPatch,
    level: str,
    blocked: bool,
) -> None:
    lock = AsyncMock()
    monkeypatch.setattr(push_client, "lock_block_policy_shared", lock)
    monkeypatch.setattr(
        push_client,
        "matching_block",
        AsyncMock(return_value=SimpleNamespace(level=level)),
    )

    if blocked:
        with pytest.raises(FederationNetworkError):
            await push_client._require_relay_exchange_allowed(
                SimpleNamespace(),  # type: ignore[arg-type]
                "relay.example",
            )
    else:
        await push_client._require_relay_exchange_allowed(
            SimpleNamespace(),  # type: ignore[arg-type]
            "relay.example",
        )

    lock.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(("cohosted", "relay_status"), [(True, 202), (False, 401), (False, 410)])
async def test_relay_wake_commits_cohosted_discovery_and_retries_auth_failure(
    monkeypatch: pytest.MonkeyPatch, cohosted: bool, relay_status: int
) -> None:
    transitions: list[str] = []

    async def check_policy(*_args: object) -> None:
        transitions.append("policy")

    async def discover(*_args: object) -> None:
        transitions.append("discovery")

    async def commit() -> None:
        transitions.append("commit")

    def receive(_request: httpx.Request) -> httpx.Response:
        expected = ["policy", "discovery"]
        if cohosted:
            expected.extend(["commit", "policy"])
        assert transitions == expected
        return httpx.Response(relay_status)

    client = httpx.AsyncClient(transport=httpx.MockTransport(receive))
    monkeypatch.setattr(push_client.httpx, "AsyncClient", lambda **_kwargs: client)
    monkeypatch.setattr(push_client, "_require_relay_exchange_allowed", check_policy)
    monkeypatch.setattr(push_client, "ensure_peer", discover)
    monkeypatch.setattr(push_client, "federation_signing_headers", AsyncMock(return_value={}))
    wake = push_client.send_relay_wake(
        SimpleNamespace(commit=commit),  # type: ignore[arg-type]
        SimpleNamespace(
            domain="home.example",
            push_relay_origin="home.example" if cohosted else "relay.example",
            push_relay_url="https://push.example",
        ),  # type: ignore[arg-type]
        {},
    )
    if relay_status == 401:
        with pytest.raises(FederationNetworkError, match="HTTP 401"):
            await wake
    else:
        assert (await wake).status_code == relay_status


@pytest.mark.parametrize("revoke", [False, True])
@pytest.mark.asyncio
async def test_federated_push_wake_rate_limit_precedes_subscription_lookup(
    monkeypatch: pytest.MonkeyPatch,
    revoke: bool,
) -> None:
    rejected = HTTPException(status_code=429, detail={"code": "RATE_LIMITED"})
    rate_limit = AsyncMock(side_effect=rejected)
    session = SimpleNamespace(get=AsyncMock())
    redis = SimpleNamespace()
    monkeypatch.setattr(push_api, "enforce_federation_route_rate_limit", rate_limit)
    body = PushRelayWakeCreate(
        version=2,
        request_id="q" * 43,
        subscription_id="kps_" + "s" * 40,
        route_id="r" * 43,
        event_token="e" * 43,
        delivery_id="d" * 43,
        expires_at=2_000_000_000,
        wake_mac="m" * 43,
    )

    with pytest.raises(HTTPException) as caught:
        await (push_api.revoke_relay_subscription if revoke else push_api.accept_relay_wake)(
            "kps_" + "s" * 40 if revoke else body,
            relay_request("DELETE", "/_kaede/push/v1/subscriptions/kps_test")
            if revoke
            else relay_request("POST", "/_kaede/push/v1/wakes"),
            FederationPrincipal("home.example", "ed25519:test", silenced=True),
            session,  # type: ignore[arg-type]
            redis,  # type: ignore[arg-type]
            SimpleNamespace(
                push_relay_service_enabled=True,
                push_relay_url="https://relay.example",
            ),  # type: ignore[arg-type]
        )

    assert caught.value is rejected
    rate_limit.assert_awaited_once_with(
        redis,
        "home.example",
        "push-relay-revoke" if revoke else "push-relay-wake",
        capacity=120 if revoke else 600,
        refill_per_minute=120 if revoke else 600,
    )
    session.get.assert_not_awaited()


@pytest.mark.asyncio
async def test_push_relay_rate_limit_is_scoped_hashed_and_retryable() -> None:
    redis = MemoryRedis()
    scope = "registration-origin:private-home.example"

    await _push_relay_rate_limit(redis, scope, limit=2)  # type: ignore[arg-type]
    await _push_relay_rate_limit(redis, scope, limit=2)  # type: ignore[arg-type]

    with pytest.raises(HTTPException) as raised:
        await _push_relay_rate_limit(redis, scope, limit=2)  # type: ignore[arg-type]

    error = raised.value
    assert getattr(error, "status_code", None) == 429
    assert getattr(error, "headers", None) == {"Retry-After": "60"}
    assert len(redis.counters) == 1
    key = next(iter(redis.counters))
    assert scope not in key
    assert redis.expiries[key] == 60


@pytest.mark.parametrize(
    "event_token",
    ["short", "a" * 42, "a" * 44, "a" * 42 + "/", "42@chat.example"],
)
def test_fcm_payload_rejects_non_opaque_event_tokens(event_token: str) -> None:
    with pytest.raises(ValueError, match="invalid push sync token"):
        fcm_sync_payload("provider-token", event_token, "android")


def test_push_redemption_requires_a_fixed_urlsafe_token() -> None:
    valid = PushNotificationRedeem(installation_id=uuid4(), event_token="a" * 43)
    assert valid.event_token == "a" * 43
    for token in ("short", "a" * 42, "a" * 44, "a" * 42 + "/"):
        with pytest.raises(ValidationError):
            PushNotificationRedeem(installation_id=uuid4(), event_token=token)


def test_redeemed_notification_supports_private_sender_presentation() -> None:
    response = PushNotificationResponse(
        kind="direct_message",
        title="Turtle",
        body="Hello",
        channel_ref="42@chat.example",
        message_ref="73@remote.example",
        sender_name="Turtle",
        sender_ref="9@remote.example",
        sender_avatar_hash="a" * 64,
        sent_at="2026-08-11T11:42:00+00:00",
    )

    assert response.sender_name == "Turtle"
    assert response.sender_avatar_hash == "a" * 64
    with pytest.raises(ValidationError):
        PushNotificationResponse(
            kind="direct_message",
            title="Turtle",
            body="Hello",
            channel_ref="42@chat.example",
            message_ref="73@remote.example",
            sender_name="Turtle",
            sender_ref="9@remote.example",
            sender_avatar_hash="../avatar.png",
            sent_at="2026-08-11T11:42:00+00:00",
        )


@pytest.mark.asyncio
async def test_push_sync_tokens_are_hashed_bound_and_single_use() -> None:
    redis = MemoryRedis()
    event = PushSyncEvent(
        session_id="current-session",
        device_id=str(uuid4()),
        user_id=123,
        user_domain="kaede.chat",
        message_id=456,
        message_domain="remote.example",
        kind="mention",
    )
    token = await issue_push_sync(redis, event)  # type: ignore[arg-type]

    assert len(token) == 43
    assert token not in push_sync_key(token)
    loaded = await load_push_sync(redis, token)  # type: ignore[arg-type]
    assert loaded is not None
    encoded, restored = loaded
    assert restored == event
    assert await claim_push_sync(redis, token, encoded)  # type: ignore[arg-type]
    assert await load_push_sync(redis, token) is None  # type: ignore[arg-type]
    assert not await claim_push_sync(redis, token, encoded)  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_apns_http2_client_can_start_without_network() -> None:
    # APNs uses HTTP/2. Construct the real client so a missing optional h2
    # dependency fails here rather than dropping every background iOS call.
    async with httpx.AsyncClient(http2=True) as client:
        assert not client.is_closed


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("preferences", "expected_body"),
    [
        ({}, "A friend request arrived."),
        ({"show_notification_previews": False}, "Open Friends to view this update."),
        ({"relationships": False}, None),
        ({"presence_preference": "dnd"}, None),
    ],
)
async def test_relationship_delivery_honors_recipient_settings(preferences, expected_body) -> None:
    redis = MemoryRedis()
    device_id = uuid4()
    recipient = SimpleNamespace(id=123, origin_domain="home.example")
    session = SimpleNamespace(
        scalar=AsyncMock(return_value=SimpleNamespace(enabled=True)),
        get=AsyncMock(return_value=SimpleNamespace(notification_settings=preferences)),
    )
    token = await issue_push_sync(
        redis,
        PushSyncEvent(
            session_id="current-session",
            device_id=str(device_id),
            user_id=recipient.id,
            user_domain=recipient.origin_domain,
            message_id=789,
            message_domain=recipient.origin_domain,
            kind="relationship",
            title="New friend request",
            body="A friend request arrived.",
            event_ref="relationship:456@remote.example:pending_in",
        ),
    )
    response = await push_api.redeem_push_notification(
        PushNotificationRedeem(installation_id=device_id, event_token=token),
        SimpleNamespace(user=recipient),
        session,
        redis,
    )
    if expected_body is None:
        assert response.status_code == 204
    else:
        assert response.body == expected_body
    assert await load_push_sync(redis, token) is None


@pytest.mark.asyncio
async def test_redeem_suppresses_message_blocked_after_enqueue(monkeypatch) -> None:
    from app.db.models import Channel, Message, ReadState, UserSettings

    redis = MemoryRedis()
    device_id = uuid4()
    recipient = SimpleNamespace(id=123, origin_domain="home.example")
    author = SimpleNamespace(id=456, origin_domain="remote.example")
    message = SimpleNamespace(
        id=789,
        origin_domain="remote.example",
        author_id=456,
        author_domain="remote.example",
        channel_id=10,
        channel_domain="home.example",
        deleted_at=None,
    )
    channel = SimpleNamespace(id=10, origin_domain="home.example", type=1)
    rows = {Message: message, Channel: channel, User: author, UserSettings: None, ReadState: None}
    session = SimpleNamespace(
        scalar=AsyncMock(side_effect=[SimpleNamespace(enabled=True), recipient.id]),
        get=AsyncMock(side_effect=lambda model, _key: rows[model]),
    )
    blocked = AsyncMock(return_value=True)
    monkeypatch.setattr(push_api, "blocked_between", blocked)
    token = await issue_push_sync(
        redis,
        PushSyncEvent(
            session_id="current-session",
            device_id=str(device_id),
            user_id=recipient.id,
            user_domain=recipient.origin_domain,
            message_id=message.id,
            message_domain=message.origin_domain,
            kind="direct_message",
        ),
    )
    response = await push_api.redeem_push_notification(
        PushNotificationRedeem(installation_id=device_id, event_token=token),
        SimpleNamespace(user=recipient),
        session,
        redis,
    )
    assert response.status_code == 204
    blocked.assert_awaited_once_with(session, recipient, author)
    assert await load_push_sync(redis, token) is None


@pytest.mark.asyncio
async def test_push_registration_requires_live_matching_login(postgres_schema):
    from sqlalchemy import select, text

    from app.db.models import PushDevice
    from app.push.service import active_push_session

    # Exercise the real SQL predicate with the minimal rows it reads.
    for ddl in (
        "CREATE TABLE users (id bigint, origin_domain text, "
        "disabled_at timestamptz, deleted_at timestamptz)",
        "CREATE TABLE sessions (id text, user_id bigint, user_domain text, "
        "revoked_at timestamptz, expires_at timestamptz)",
        "CREATE TABLE push_devices (id text, session_id text, user_id bigint, user_domain text)",
        "INSERT INTO users VALUES (1, 'home.test', NULL, NULL)",
        "INSERT INTO sessions VALUES ('live', 1, 'home.test', NULL, now() + interval '1 hour')",
        "INSERT INTO sessions VALUES ('expired', 1, 'home.test', NULL, now() - interval '1 hour')",
        "INSERT INTO sessions VALUES ('revoked', 1, 'home.test', now(), now() + interval '1 hour')",
        "INSERT INTO push_devices VALUES ('valid', 'live', 1, 'home.test'), "
        "('legacy', NULL, 1, 'home.test'), "
        "('expired', 'expired', 1, 'home.test'), ('revoked', 'revoked', 1, 'home.test'), "
        "('rebound', 'live', 9, 'home.test')",
    ):
        await postgres_schema.execute(text(ddl))
    stmt = select(PushDevice.id).where(active_push_session())
    assert list(await postgres_schema.scalars(stmt)) == ["valid"]
    await postgres_schema.execute(text("UPDATE users SET disabled_at=now()"))
    assert not list(await postgres_schema.scalars(stmt))


@pytest.mark.asyncio
async def test_primary_reenrollment_preserves_voip_only_for_the_same_login(
    postgres_schema, monkeypatch
):
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import AsyncSession

    from app.core.settings import get_settings
    from app.db.models import PushDevice
    from app.push.schemas import PushRelayEnrollmentComplete

    await postgres_schema.execute(
        text("CREATE TABLE push_devices (LIKE public.push_devices INCLUDING ALL)")
    )
    settings = get_settings().model_copy(update={"push_relay_enabled": True})
    monkeypatch.setattr(push_api, "verify_push_document", AsyncMock())
    installation = uuid4()
    redis = MemoryRedis()

    async with AsyncSession(
        bind=postgres_schema, expire_on_commit=False, join_transaction_mode="create_savepoint"
    ) as session:

        async def enroll(login, provider, mark):
            route = mark * 43
            receipt = {
                "subscription_id": "kps_" + mark * 32,
                "home_origin": settings.domain,
                "route_id": route,
                "app_id": settings.push_relay_app_id,
                "platform": "ios",
                "provider": provider,
            }
            pending = {
                "user_id": "11",
                "user_domain": settings.domain,
                "installation_id": str(installation),
                "session_id": login,
                "platform": "ios",
                "app_id": settings.push_relay_app_id,
                "provider": provider,
            }
            await redis.set(relay_enrollment_key(route), json.dumps(pending))
            auth = SimpleNamespace(
                user=SimpleNamespace(id=11, origin_domain=settings.domain),
                grant=SimpleNamespace(session_id=login),
            )
            await push_api.complete_relay_enrollment(
                PushRelayEnrollmentComplete(
                    installation_id=installation,
                    platform="ios",
                    provider=provider,
                    route_id=route,
                    wake_secret="A" * 43,
                    receipt=receipt,
                ),
                auth,
                session,
                redis,
                settings,
            )
            return await session.get(PushDevice, str(installation), populate_existing=True)

        await enroll("first", "fcm", "a")
        original = await enroll("first", "apns_voip", "b")
        secret = original.relay_voip_wake_secret_encrypted
        updated = await enroll("first", "fcm", "c")
        assert updated.relay_voip_route_id == "b" * 43
        assert updated.relay_voip_wake_secret_encrypted == secret
        rebound = await enroll("second", "fcm", "d")
        assert rebound.relay_voip_subscription_id is None
        assert rebound.relay_voip_route_id is None
        assert rebound.relay_voip_wake_secret_encrypted is None


@pytest.mark.asyncio
async def test_provider_sweep_skips_recovered_wakes_and_late_results(postgres_schema, monkeypatch):
    from datetime import timedelta

    from sqlalchemy import select, update
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from app import tasks
    from app.core import metrics
    from app.core.settings import get_settings
    from app.db.models import PushRelayDelivery, PushRelaySubscription
    from app.push.relay import encrypt_provider_token
    from app.push.service import FcmResult

    for table in (PushRelaySubscription.__table__, PushRelayDelivery.__table__):
        await postgres_schema.run_sync(table.create)
    sessions = async_sessionmaker(postgres_schema, expire_on_commit=False)
    settings = get_settings().model_copy(update={"push_relay_service_enabled": True})
    now = datetime.now(UTC)
    async with sessions.begin() as db:
        db.add(
            PushRelaySubscription(
                id="sub",
                grant_id="grant",
                home_origin="home.example",
                app_id="app",
                platform="android",
                route_id="route",
                provider_token_hash=bytes(32),
                management_secret_hash=bytes(32),
                provider_token_encrypted=encrypt_provider_token("test", settings),
                expires_at=now + timedelta(hours=1),
            )
        )
        await db.flush()
        for i in range(3):
            db.add(
                PushRelayDelivery(
                    home_origin="home.example",
                    request_id=str(i),
                    subscription_id="sub",
                    route_id="route",
                    delivery_id=str(i),
                    event_token="event",
                    wake_mac="mac",
                    expires_at=now + timedelta(minutes=5),
                    next_attempt_at=now - timedelta(seconds=3 - i),
                )
            )

    sent = []

    async def send(token, **kwargs):
        sent.append(kwargs["delivery_id"])
        if kwargs["delivery_id"] == "0":
            # A delayed reply arrives after another sweep completed both
            # this wake and the next one. Its obsolete failure must be ignored.
            async with sessions.begin() as recovery:
                await recovery.execute(
                    update(PushRelayDelivery)
                    .where(PushRelayDelivery.request_id.in_(["0", "1"]))
                    .values(state="delivered", attempts=PushRelayDelivery.attempts + 1)
                )
            return FcmResult(delivered=False, token_invalid=True)
        return FcmResult(delivered=True)

    monkeypatch.setattr(tasks, "get_settings", lambda: settings)
    monkeypatch.setattr(
        tasks, "create_engine_and_sessionmaker", lambda url: (AsyncMock(), sessions)
    )
    monkeypatch.setattr(tasks, "relay_fcm_client", lambda cfg: SimpleNamespace(send_relay=send))
    monkeypatch.setattr(metrics, "observe_job", AsyncMock())
    assert await tasks.push_relay_provider_sweep() == 1
    assert sent == ["0", "2"]
    async with sessions() as db:
        assert await db.scalar(select(PushRelaySubscription.enabled))
        assert list(await db.scalars(select(PushRelayDelivery.state))) == ["delivered"] * 3


@pytest.mark.asyncio
async def test_late_gone_reply_does_not_disable_reenrolled_device(postgres_schema, monkeypatch):
    from datetime import timedelta

    from sqlalchemy import select, text, update
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from app import tasks
    from app.core import metrics
    from app.core.settings import get_settings
    from app.db.models import PushDevice, PushWakeOutbox
    from app.push.relay import encrypt_wake_secret

    await postgres_schema.execute(
        text("CREATE TABLE push_devices (LIKE public.push_devices INCLUDING ALL)")
    )
    await postgres_schema.execute(
        text("CREATE TABLE user_settings (LIKE public.user_settings INCLUDING ALL)")
    )
    await postgres_schema.run_sync(PushWakeOutbox.__table__.create)
    sessions = async_sessionmaker(postgres_schema, expire_on_commit=False)
    settings = get_settings().model_copy(
        update={"push_relay_enabled": True, "push_relay_origin": "relay.example"}
    )
    event = SimpleNamespace(
        user_id=1, user_domain=settings.domain, session_id="login", kind="mention"
    )
    async with sessions.begin() as db:
        db.add(
            PushDevice(
                id="device",
                user_id=1,
                user_domain=settings.domain,
                session_id="login",
                platform="android",
                relay_origin=settings.push_relay_origin,
                relay_subscription_id="old",
                relay_route_id="route",
                relay_wake_secret_encrypted=encrypt_wake_secret("A" * 43, settings),
            )
        )
        await db.flush()
        db.add(
            PushWakeOutbox(
                request_id="request",
                device_id="device",
                message_id=1,
                message_domain=settings.domain,
                kind="mention",
                event_token="event",
                delivery_id="delivery",
                expires_at=datetime.now(UTC) + timedelta(minutes=5),
            )
        )

    async def send(session, cfg, payload):
        assert payload["subscription_id"] == "old"
        async with sessions.begin() as enrollment:
            await enrollment.execute(update(PushDevice).values(relay_subscription_id="new"))
        return httpx.Response(410)

    monkeypatch.setattr(tasks, "get_settings", lambda: settings)
    monkeypatch.setattr(
        tasks, "create_engine_and_sessionmaker", lambda url: (AsyncMock(), sessions)
    )
    monkeypatch.setattr(tasks, "active_push_session", lambda: True)
    monkeypatch.setattr(tasks, "broker_client", lambda *args, **kw: AsyncMock())
    monkeypatch.setattr(tasks, "load_push_sync", AsyncMock(return_value=(None, event)))
    monkeypatch.setattr(tasks, "send_relay_wake", send)
    discard = AsyncMock()
    monkeypatch.setattr(tasks, "discard_push_sync", discard)
    monkeypatch.setattr(metrics, "observe_job", AsyncMock())
    assert await tasks.push_relay_outbox_sweep() == 0
    discard.assert_awaited_once()
    async with sessions() as db:
        assert await db.scalar(select(PushDevice.enabled))
        assert await db.get(PushWakeOutbox, "request") is None


@pytest.mark.asyncio
async def test_redeem_wake_allows_small_clock_skew_and_rejects_expired_or_far_future(
    monkeypatch,
) -> None:
    import time

    from app.push.relay import (
        PUSH_WAKE_CLOCK_SKEW_SECONDS,
        PUSH_WAKE_TTL_SECONDS,
        encrypt_wake_secret,
    )

    fixed_now = 1_800_000_000
    monkeypatch.setattr(time, "time", lambda: fixed_now)
    monkeypatch.setattr(push_api, "federation_client_ip", lambda _req, _settings: "127.0.0.1")
    monkeypatch.setattr(push_api, "_push_relay_rate_limit", AsyncMock())

    settings = SimpleNamespace(secret_key_bytes=b"s" * 32)
    wake_secret = "A" * 43
    route_id = "r" * 43
    delivery_id = "d" * 43
    device_id = uuid4()
    recipient = SimpleNamespace(id=123, origin_domain="home.example")
    redis = MemoryRedis()

    def make_body(token: str, expires_at: int) -> PushNotificationWakeRedeem:
        return PushNotificationWakeRedeem(
            installation_id=device_id,
            version=2,
            route_id=route_id,
            event_token=token,
            delivery_id=delivery_id,
            expires_at=expires_at,
            wake_mac=wake_mac(
                wake_secret,
                route_id=route_id,
                event_token=token,
                delivery_id=delivery_id,
                expires_at=expires_at,
            ),
        )

    device = SimpleNamespace(
        id=str(device_id),
        session_id="current-session",
        enabled=True,
        relay_route_id=route_id,
        relay_wake_secret_encrypted=encrypt_wake_secret(wake_secret, settings),  # type: ignore[arg-type]
        relay_voip_route_id=None,
        relay_voip_wake_secret_encrypted=None,
    )
    session = SimpleNamespace(
        scalar=AsyncMock(return_value=device),
        get=AsyncMock(
            side_effect=lambda model, _key: (
                recipient if model is User else SimpleNamespace(notification_settings={})
            )
        ),
    )

    # Within clock-skew grace window: succeeds.
    grace_token = await issue_push_sync(
        redis,  # type: ignore[arg-type]
        PushSyncEvent(
            session_id="current-session",
            device_id=str(device_id),
            user_id=recipient.id,
            user_domain=recipient.origin_domain,
            message_id=789,
            message_domain=recipient.origin_domain,
            kind="moderation",
            title="Account notice",
            body="Check your account.",
            event_ref="mod:789",
        ),
    )
    response = await push_api.redeem_push_notification_with_wake(
        make_body(grace_token, fixed_now + PUSH_WAKE_TTL_SECONDS + 30),
        SimpleNamespace(),  # type: ignore[arg-type]
        session,  # type: ignore[arg-type]
        redis,  # type: ignore[arg-type]
        settings,  # type: ignore[arg-type]
    )
    assert response.title == "Account notice"
    assert response.body == "Check your account."

    # Authenticated retry after single-use event token claim returns cached preview.
    retried = await push_api.redeem_push_notification_with_wake(
        make_body(grace_token, fixed_now + PUSH_WAKE_TTL_SECONDS + 30),
        SimpleNamespace(),  # type: ignore[arg-type]
        session,  # type: ignore[arg-type]
        redis,  # type: ignore[arg-type]
        settings,  # type: ignore[arg-type]
    )
    assert retried == response

    # Retry with wrong MAC fails with 404 without returning cached receipt.
    wrong_mac_body = make_body(grace_token, fixed_now + PUSH_WAKE_TTL_SECONDS + 30).model_copy(
        update={"wake_mac": "B" * 43}
    )
    with pytest.raises(HTTPException) as bad_mac_exc:
        await push_api.redeem_push_notification_with_wake(
            wrong_mac_body,
            SimpleNamespace(),  # type: ignore[arg-type]
            session,  # type: ignore[arg-type]
            redis,  # type: ignore[arg-type]
            settings,  # type: ignore[arg-type]
        )
    assert bad_mac_exc.value.status_code == 404

    # Retry with wrong device fails with 404 without returning cached receipt.
    wrong_device_session = SimpleNamespace(scalar=AsyncMock(return_value=None))
    with pytest.raises(HTTPException) as bad_device_exc:
        await push_api.redeem_push_notification_with_wake(
            make_body(grace_token, fixed_now + PUSH_WAKE_TTL_SECONDS + 30),
            SimpleNamespace(),  # type: ignore[arg-type]
            wrong_device_session,  # type: ignore[arg-type]
            redis,  # type: ignore[arg-type]
            settings,  # type: ignore[arg-type]
        )
    assert bad_device_exc.value.status_code == 404

    # Expired wake: rejected with 404.
    with pytest.raises(HTTPException) as expired_exc:
        await push_api.redeem_push_notification_with_wake(
            make_body("x" * 43, fixed_now - 1),
            SimpleNamespace(),  # type: ignore[arg-type]
            session,  # type: ignore[arg-type]
            redis,  # type: ignore[arg-type]
            settings,  # type: ignore[arg-type]
        )
    assert expired_exc.value.status_code == 404

    # Beyond grace window: rejected with 404.
    with pytest.raises(HTTPException) as future_exc:
        await push_api.redeem_push_notification_with_wake(
            make_body(
                "y" * 43,
                fixed_now + PUSH_WAKE_TTL_SECONDS + PUSH_WAKE_CLOCK_SKEW_SECONDS + 1,
            ),
            SimpleNamespace(),  # type: ignore[arg-type]
            session,  # type: ignore[arg-type]
            redis,  # type: ignore[arg-type]
            settings,  # type: ignore[arg-type]
        )
    assert future_exc.value.status_code == 404
