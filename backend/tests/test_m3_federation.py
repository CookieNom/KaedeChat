import base64
import gzip
import hashlib
import json
import socket
import time
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, Mock, call

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import HTTPException
from pydantic import ValidationError
from starlette.requests import Request
from starlette.websockets import WebSocket

import app.api.federation as federation_api
import app.chat.guild_revision as guild_revision
import app.federation.delivery as federation_delivery
from app.api.federation import (
    _guild_snapshot_cursor_changed,
    federation_user_profile_by_ref,
    visible_guild_channels_for_origin,
    well_known,
)
from app.chat.e2ee import E2EE_PROTOCOL_MLS_10, E2EE_SUITE_MLS_128
from app.core.dm import group_dm_key
from app.core.federation import (
    DEVELOPER_TEAM_SNAPSHOT_EVENT,
    DURABLE_LATEST_STATE_EVENTS,
    SECURITY_CRITICAL_GUILD_EVENTS,
    SigningInput,
    block_covers_domain,
    content_sha256,
    federation_policy_holds_event,
    sign_envelope,
    sign_request,
    verify_envelope,
)
from app.core.gateway_ops import EVENT_NAMES
from app.core.permissions import PERMISSION_SCHEMA, PERMISSION_SCHEMA_CAPABILITY
from app.core.settings import Settings
from app.core.snowflake import EPOCH_MS, SEQUENCE_BITS, WORKER_BITS
from app.db.models import Channel, FederationEvent, FederationOutbox, Instance, PeerKey, User
from app.federation.client import (
    OUTBOUND_FEDERATION_LIMITER,
    OUTBOUND_FEDERATION_REQUEST_LIMITER,
    FederationRequestBusy,
    _prepare_signed_request,
    signed_request,
    silence_blocks_path,
)
from app.federation.delivery import (
    bound_delivered_projection_retention,
    drain_destination,
    due_ordered_prefix,
    expired_guild_context,
    group_state_rejection_is_upgrade_retryable,
    lock_outbox_destinations,
    publish_dm_delivery_update,
    rearm_failed_media_delete_outbox,
    retry_delay,
    retry_rejected_durable_event,
    without_event_id_collisions,
)
from app.federation.events import build_envelope, ensure_queue_destination
from app.federation.guilds import (
    GUILD_MUTATION_EVENT_TYPES,
    _event_ref,
    _snapshot_channels_parent_first,
    apply_guild_mutation_event,
    fetch_guild_snapshot,
    guild_event_channel_ref,
    guild_event_requires_snapshot,
    guild_history_requires_snapshot,
    guild_snapshot_payload,
    guild_snapshot_rate_scope,
    mark_guild_replica_stale,
    synchronize_guild,
    tombstone_omitted_replicated_channel,
    validate_guild_snapshot,
)
from app.federation.link import websocket_url
from app.federation.network import (
    PEER_DISCOVERY_LIMITER,
    FederationInstanceQuotaExceeded,
    FederationNetworkError,
    bounded_http_request,
    decode_federation_response_json,
    ensure_peer,
    ensure_remote_instance_record,
    normalize_domain,
    peer_base_url,
    peer_key_history_exceeds_limit,
    peer_key_needs_refresh,
    public_address,
    public_addresses,
    retire_omitted_peer_keys,
)
from app.federation.replication import (
    insert_unresolved_remote_user,
    remote_media_dimensions,
    resolve_delegated_profile,
    sanitized_remote_blurhash,
    sanitized_remote_variants,
    unresolved_remote_username,
    upsert_remote_user,
    validate_snowflake_timestamp,
)
from app.federation.schemas import DMOpenFederationRequest, EventEnvelope, RemoteUserProfile
from app.federation.security import (
    FederationPrincipal,
    admit_unknown_key_refresh,
    authenticate_federation,
    authenticate_federation_websocket,
    bounded_request_body,
    consume_request_nonce,
    enforce_federation_route_rate_limit,
    enforce_federation_source_rate_limit,
    enforce_origin_event_rate_limit,
    event_timestamp_allowed,
    federation_event_policy_code,
    federation_request_nonce,
    lock_block_policy_shared,
    refresh_event_signing_keys,
    require_guild_federation_access,
    require_permission_schema,
    require_pinned_request_nonce,
    validated_event_envelope,
)
from app.federation.users import refresh_remote_user, resolve_handle

VALID_KEY = base64.urlsafe_b64encode(bytes(range(32))).decode()


@pytest.mark.asyncio
async def test_search_capability_is_advertised_only_when_enabled() -> None:
    disabled = await well_known(settings())
    enabled = await well_known(settings(search_enabled=True, search_master_key="s" * 32))
    assert "message-search/1" not in disabled["capabilities"]
    assert "message-search/1" in enabled["capabilities"]
    assert enabled["permission_schema"] == PERMISSION_SCHEMA
    assert PERMISSION_SCHEMA_CAPABILITY in enabled["capabilities"]

    assert {"e2ee-mls/1", "e2ee-media/1", "dm-history-page/1"} <= set(disabled["capabilities"])
    assert {"e2ee-mls/1", "e2ee-media/1", "dm-history-page/1"} <= set(enabled["capabilities"])


def settings(**overrides: object) -> Settings:
    values: dict[str, object] = {
        "domain": "alpha.localhost",
        "environment": "test",
        "secret_key": VALID_KEY,
        "database_url": "postgresql+asyncpg://test:test@postgres/test",
        "dragonfly_url": "redis://dragonfly:6379/0",
        "media_s3_access_key": "GK00000000000000000000000000000000",
        "media_s3_secret_key": "0" * 64,
        "federation_peer_overrides": {
            "beta.localhost": "http://beta-api:8000",
        },
    }
    values.update(overrides)
    return Settings(**values)  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_envelope_builder_requires_an_explicit_remote_actor_contract(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    configured = settings()
    remote_actor = User(
        id=42,
        origin_domain="beta.localhost",
        username="remote",
        is_local=False,
    )
    monkeypatch.setattr(
        "app.federation.events.self_private_key",
        AsyncMock(return_value=("ed25519:test", object())),
    )
    monkeypatch.setattr("app.federation.events.sign_envelope", lambda *_args: "signature")
    group_content = {
        "conversation": {
            "id": "12",
            "origin_domain": "alpha.localhost",
            "pair_key": group_dm_key("alpha.localhost", 12),
            "type": "group",
            "authority_domain": "alpha.localhost",
            "owner": {"id": "42", "origin_domain": "beta.localhost"},
            "name": "Remote group",
            "state_version": "2",
            "deleted": False,
            "encryption_policy": {
                "mode": "plaintext",
                "state": "plaintext",
                "generation": "0",
                "protocol": None,
                "suite": None,
                "group_id": None,
                "epoch": None,
            },
        },
        "participants": [{"id": "42", "origin_domain": "beta.localhost"}],
    }

    with pytest.raises(ValueError, match="only sign events for its own users"):
        await build_envelope(
            cast(Any, SimpleNamespace()),
            configured,
            "dm.group.state",
            remote_actor,
            group_content,
        )
    with pytest.raises(ValueError, match="only sign events for its own users"):
        await build_envelope(
            cast(Any, SimpleNamespace()),
            configured,
            "guild.pin.add",
            remote_actor,
            {},
            authority_attested_actor=True,
        )

    envelope = await build_envelope(
        cast(Any, SimpleNamespace()),
        configured,
        "dm.group.state",
        remote_actor,
        group_content,
        authority_attested_actor=True,
    )

    assert envelope["origin"] == "alpha.localhost"
    assert envelope["actor"] == {"id": "42", "domain": "beta.localhost"}
    assert envelope["signatures"] == {"alpha.localhost": {"ed25519:test": "signature"}}


@pytest.mark.asyncio
async def test_envelope_builder_limits_retained_remote_actor_to_exact_media_delete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    configured = settings()
    remote_uploader = User(
        id=42,
        origin_domain="beta.localhost",
        username="remote",
        is_local=False,
    )
    monkeypatch.setattr(
        "app.federation.events.self_private_key",
        AsyncMock(return_value=("ed25519:test", object())),
    )
    monkeypatch.setattr("app.federation.events.sign_envelope", lambda *_args: "signature")
    content = {
        "attachment_id": "41",
        "origin_domain": configured.domain,
        "generation": "1",
    }

    envelope = await build_envelope(
        cast(Any, SimpleNamespace()),
        configured,
        "media.delete",
        remote_uploader,
        content,
        retained_authority_attested_actor=True,
    )

    assert envelope["actor"] == {"id": "42", "domain": "beta.localhost"}
    for forged in (
        {**content, "origin_domain": "beta.localhost"},
        {**content, "extra": True},
        {**content, "generation": "0"},
    ):
        with pytest.raises(ValueError, match="only sign events for its own users"):
            await build_envelope(
                cast(Any, SimpleNamespace()),
                configured,
                "media.delete",
                remote_uploader,
                forged,
                retained_authority_attested_actor=True,
            )


@pytest.mark.asyncio
async def test_envelope_builder_allows_only_exact_remote_owner_terminal_guild_control(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    configured = settings()
    remote_actor = User(
        id=42,
        origin_domain="beta.localhost",
        username="remote",
        is_local=False,
    )
    monkeypatch.setattr(
        "app.federation.events.self_private_key",
        AsyncMock(return_value=("ed25519:test", object())),
    )
    monkeypatch.setattr("app.federation.events.sign_envelope", lambda *_args: "signature")
    content = {
        "target_domain": "beta.localhost",
        "reason": "guild_deleted",
        "_terminal_generation": "1",
    }
    context = {"guild_id": "9", "guild_domain": configured.domain}

    envelope = await build_envelope(
        cast(Any, SimpleNamespace()),
        configured,
        "guild.instance_access.revoked",
        remote_actor,
        content,
        context=context,
        retained_authority_attested_actor=True,
    )

    assert envelope["actor"] == {"id": "42", "domain": "beta.localhost"}

    for forged_content in (
        {**content, "reason": "instance_banned"},
        {key: value for key, value in content.items() if key != "_terminal_generation"},
    ):
        with pytest.raises(ValueError, match="only sign events for its own users"):
            await build_envelope(
                cast(Any, SimpleNamespace()),
                configured,
                "guild.instance_access.revoked",
                remote_actor,
                forged_content,
                context=context,
                retained_authority_attested_actor=True,
            )


@pytest.mark.asyncio
@pytest.mark.parametrize(("operation", "apply"), [("welcome", True), ("commit", False)])
async def test_envelope_builder_allows_only_exact_remote_direct_dm_controls(
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
    apply: bool,
) -> None:
    configured = settings()
    remote_actor = User(
        id=42,
        origin_domain="beta.localhost",
        username="remote",
        is_local=False,
    )
    monkeypatch.setattr(
        "app.federation.events.self_private_key",
        AsyncMock(return_value=("ed25519:test", object())),
    )
    monkeypatch.setattr("app.federation.events.sign_envelope", lambda *_args: "signature")
    content: dict[str, Any] = {
        "message": {
            "origin_domain": "alpha.localhost",
            "channel_id": "11",
            "channel_domain": "alpha.localhost",
            "author_id": "42",
            "author_domain": "beta.localhost",
            "message_type": 7,
            "flags": 4,
            "e2ee": {
                "operation": operation,
                "ciphertext": "opaque",
                "protocol": E2EE_PROTOCOL_MLS_10,
                "suite": E2EE_SUITE_MLS_128,
                "group_id": "g" * 43,
                "policy_generation": "2",
                "epoch": "1",
            },
        },
        "author": {"id": "42", "origin_domain": "beta.localhost"},
        "encryption_policy": {
            "mode": "e2ee",
            "state": "active",
            "generation": "2",
            "protocol": E2EE_PROTOCOL_MLS_10,
            "suite": E2EE_SUITE_MLS_128,
            "group_id": "g" * 43,
            "epoch": "1",
        },
        "e2ee_control": {
            "operation_id": "keo_" + "o" * 43,
            "operation_domain": "alpha.localhost",
            "apply": apply,
        },
    }

    envelope = await build_envelope(
        cast(Any, SimpleNamespace()),
        configured,
        "dm.message.create",
        remote_actor,
        content,
        authority_attested_actor=True,
    )
    assert envelope["origin"] == "alpha.localhost"
    assert envelope["actor"] == {"id": "42", "domain": "beta.localhost"}

    forged = deepcopy(content)
    forged["message"]["message_type"] = 0
    with pytest.raises(ValueError, match="only sign events for its own users"):
        await build_envelope(
            cast(Any, SimpleNamespace()),
            configured,
            "dm.message.create",
            remote_actor,
            forged,
            authority_attested_actor=True,
        )


@pytest.mark.asyncio
async def test_envelope_builder_binds_remote_room_policy_actor_and_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    configured = settings()
    remote_actor = User(
        id=42,
        origin_domain="beta.localhost",
        username="remote",
        is_local=False,
    )
    monkeypatch.setattr(
        "app.federation.events.self_private_key",
        AsyncMock(return_value=("ed25519:test", object())),
    )
    monkeypatch.setattr("app.federation.events.sign_envelope", lambda *_args: "signature")
    content: dict[str, Any] = {
        "channel_id": "11",
        "channel_domain": "alpha.localhost",
        "encryption_policy": {
            "mode": "e2ee",
            "state": "rekeying",
            "generation": "2",
            "protocol": E2EE_PROTOCOL_MLS_10,
            "suite": E2EE_SUITE_MLS_128,
            "group_id": "g" * 43,
            "epoch": "1",
        },
    }
    context: dict[str, Any] = {
        "reason": "e2ee.device-list.changed",
        "actor": {"id": "42", "domain": "beta.localhost"},
        "channel": {"id": "11", "domain": "alpha.localhost"},
        "scope": {"type": "guild", "id": "13", "domain": "alpha.localhost"},
    }

    envelope = await build_envelope(
        cast(Any, SimpleNamespace()),
        configured,
        "e2ee.room-policy.changed",
        remote_actor,
        content,
        context=context,
        authority_attested_actor=True,
    )
    assert envelope["actor"] == {"id": "42", "domain": "beta.localhost"}
    assert envelope["context"] == context

    for section, field, value in (
        ("actor", "id", "43"),
        ("channel", "id", "12"),
        ("channel", "domain", "other.localhost"),
        ("scope", "domain", "other.localhost"),
        ("scope", "type", "dm"),
    ):
        forged = deepcopy(context)
        forged[section][field] = value
        with pytest.raises(ValueError, match="only sign events for its own users"):
            await build_envelope(
                cast(Any, SimpleNamespace()),
                configured,
                "e2ee.room-policy.changed",
                remote_actor,
                content,
                context=forged,
                authority_attested_actor=True,
            )


@pytest.mark.asyncio
async def test_rejected_peer_refresh_does_not_mutate_cached_trust(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime.now(UTC)
    old_material = bytes(range(32))
    new_material = bytes(reversed(range(32)))
    instance = Instance(
        domain="beta.localhost",
        is_self=False,
        display_name="Trusted beta",
        software_version="1.0",
        capabilities=[PERMISSION_SCHEMA_CAPABILITY, "request-nonce/1"],
        current_key_id="ed25519:old",
        last_seen_at=now,
    )
    old_key = PeerKey(
        domain="beta.localhost",
        key_id="ed25519:old",
        public_key=old_material,
        fetched_at=now - timedelta(days=2),
    )
    session = SimpleNamespace(
        get=AsyncMock(return_value=instance),
        scalar=AsyncMock(side_effect=[old_key, True, old_key, 1]),
        scalars=AsyncMock(return_value=[old_key]),
        add=Mock(),
        flush=AsyncMock(),
    )
    client = httpx.AsyncClient()
    monkeypatch.setattr(
        "app.federation.network.peer_http_client",
        AsyncMock(return_value=("http://beta-api:8000", client)),
    )
    responses = [
        httpx.Response(
            200,
            request=httpx.Request("GET", "http://beta-api:8000/.well-known/kaede/server"),
            json={
                "server": "beta.localhost",
                "versions": ["1"],
                "permission_schema": PERMISSION_SCHEMA,
                "capabilities": [PERMISSION_SCHEMA_CAPABILITY],
            },
        ),
        httpx.Response(
            200,
            request=httpx.Request("GET", "http://beta-api:8000/_kaede/v1/keys"),
            json={
                "server_name": "beta.localhost",
                "current_key_id": "ed25519:new",
                "verify_keys": {"ed25519:new": base64.b64encode(new_material).decode("ascii")},
                "old_verify_keys": {},
                "display_name": "Attacker controlled",
                "software_version": "9.9",
            },
        ),
    ]
    monkeypatch.setattr(
        "app.federation.network.bounded_http_request",
        AsyncMock(side_effect=responses),
    )

    with pytest.raises(FederationNetworkError, match="pinned security capability"):
        await ensure_peer(cast(Any, session), settings(), "beta.localhost", force=True)

    assert instance.display_name == "Trusted beta"
    assert instance.software_version == "1.0"
    assert instance.capabilities == [PERMISSION_SCHEMA_CAPABILITY, "request-nonce/1"]
    assert instance.current_key_id == "ed25519:old"
    assert old_key.public_key == old_material
    assert old_key.expired_at is None
    session.add.assert_not_called()
    session.flush.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "discovery_payload",
    [
        {
            "server": "beta.localhost",
            "versions": ["1"],
            "capabilities": [PERMISSION_SCHEMA_CAPABILITY],
        },
        {
            "server": "beta.localhost",
            "versions": ["1"],
            "permission_schema": "discord-api-v10",
            "capabilities": [PERMISSION_SCHEMA_CAPABILITY],
        },
        {
            "server": "beta.localhost",
            "versions": ["1"],
            "permission_schema": PERMISSION_SCHEMA,
            "capabilities": [],
        },
    ],
)
async def test_peer_refresh_rejects_missing_or_mismatched_permission_schema(
    monkeypatch: pytest.MonkeyPatch,
    discovery_payload: dict[str, object],
) -> None:
    now = datetime.now(UTC)
    instance = Instance(
        domain="beta.localhost",
        is_self=False,
        display_name="Beta",
        software_version="1.0",
        capabilities=[],
        current_key_id="ed25519:old",
        last_seen_at=now,
    )
    known_key = PeerKey(
        domain="beta.localhost",
        key_id="ed25519:old",
        public_key=bytes(range(32)),
        fetched_at=now,
    )
    session = SimpleNamespace(
        get=AsyncMock(return_value=instance),
        scalar=AsyncMock(side_effect=[known_key, True, known_key]),
    )
    client = httpx.AsyncClient()
    monkeypatch.setattr(
        "app.federation.network.peer_http_client",
        AsyncMock(return_value=("http://beta-api:8000", client)),
    )
    monkeypatch.setattr(
        "app.federation.network.bounded_http_request",
        AsyncMock(
            return_value=httpx.Response(
                200,
                request=httpx.Request("GET", "http://beta-api:8000/.well-known/kaede/server"),
                json=discovery_payload,
            )
        ),
    )

    with pytest.raises(FederationNetworkError, match="permission schema"):
        await ensure_peer(cast(Any, session), settings(), "beta.localhost", force=True)


def test_federation_import_requires_negotiated_permission_schema() -> None:
    require_permission_schema(
        cast(Any, SimpleNamespace(capabilities=[PERMISSION_SCHEMA_CAPABILITY]))
    )
    with pytest.raises(HTTPException) as missing:
        require_permission_schema(cast(Any, SimpleNamespace(capabilities=[])))
    assert missing.value.status_code == 426
    assert cast(dict[str, object], missing.value.detail)["code"] == (
        "KAED_FED_PERMISSION_SCHEMA_REQUIRED"
    )


@pytest.mark.asyncio
async def test_outbound_federation_capacity_fails_before_touching_database() -> None:
    borrowers = [object() for _ in range(OUTBOUND_FEDERATION_REQUEST_LIMITER.total_tokens)]
    for borrower in borrowers:
        OUTBOUND_FEDERATION_REQUEST_LIMITER.acquire_on_behalf_of_nowait(borrower)
    session = SimpleNamespace(get=AsyncMock(), scalar=AsyncMock())
    try:
        with pytest.raises(FederationRequestBusy, match="busy"):
            await signed_request(
                cast(Any, session),
                settings(),
                "GET",
                "beta.localhost",
                "/_kaede/v1/test",
            )
    finally:
        for borrower in borrowers:
            OUTBOUND_FEDERATION_REQUEST_LIMITER.release_on_behalf_of(borrower)

    session.get.assert_not_awaited()
    session.scalar.assert_not_awaited()


@pytest.mark.asyncio
async def test_slow_stream_capacity_does_not_block_interactive_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    borrowers = [object() for _ in range(OUTBOUND_FEDERATION_LIMITER.total_tokens)]
    for borrower in borrowers:
        OUTBOUND_FEDERATION_LIMITER.acquire_on_behalf_of_nowait(borrower)
    client = httpx.AsyncClient()
    monkeypatch.setattr(
        "app.federation.client._prepare_signed_request",
        AsyncMock(
            return_value=(
                "https://beta.localhost",
                client,
                "/_kaede/v1/test",
                b"",
                {},
            )
        ),
    )
    request = AsyncMock(return_value=httpx.Response(204))
    monkeypatch.setattr("app.federation.client.bounded_http_request", request)
    try:
        response = await signed_request(
            cast(Any, SimpleNamespace()),
            settings(),
            "POST",
            "beta.localhost",
            "/_kaede/v1/test",
        )
    finally:
        for borrower in borrowers:
            OUTBOUND_FEDERATION_LIMITER.release_on_behalf_of(borrower)

    assert response.status_code == 204
    request.assert_awaited_once()


@pytest.mark.asyncio
async def test_interactive_request_does_not_take_background_drain_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = SimpleNamespace(scalar=AsyncMock())
    monkeypatch.setattr("app.federation.client.lock_block_policy_shared", AsyncMock())
    monkeypatch.setattr("app.federation.client.matching_block", AsyncMock(return_value=None))
    discovered_peer = SimpleNamespace(capabilities=["dm-group-inviter-proof/1"])
    monkeypatch.setattr(
        "app.federation.client.ensure_peer", AsyncMock(return_value=discovered_peer)
    )
    monkeypatch.setattr(
        "app.federation.client.federation_signing_headers",
        AsyncMock(return_value={"Authorization": "test"}),
    )
    client = httpx.AsyncClient()
    monkeypatch.setattr(
        "app.federation.client.peer_http_client",
        AsyncMock(return_value=("https://beta.localhost", client)),
    )

    _, prepared_client, target, _, _ = await _prepare_signed_request(
        cast(Any, session),
        settings(),
        "POST",
        "beta.localhost",
        "/_kaede/v1/guilds/1/proxy-reaction",
        payload={"emoji": "🔥"},
        query=None,
        request_timeout=10,
        hop=1,
        required_capability="dm-group-inviter-proof/1",
    )

    assert target == "/_kaede/v1/guilds/1/proxy-reaction"
    session.scalar.assert_not_awaited()
    await prepared_client.aclose()
    discovered_peer.capabilities.clear()
    with pytest.raises(FederationNetworkError, match="dm-group-inviter-proof/1"):
        await _prepare_signed_request(
            cast(Any, session),
            settings(),
            "POST",
            "beta.localhost",
            "/_kaede/v1/dm/groups/authorize",
            payload={},
            query=None,
            request_timeout=10,
            hop=1,
            required_capability="dm-group-inviter-proof/1",
        )


@pytest.mark.asyncio
async def test_signed_request_maps_transport_failure_to_federation_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    request = httpx.Request("GET", "https://beta.localhost/_kaede/v1/test")
    client = httpx.AsyncClient()
    monkeypatch.setattr(
        "app.federation.client._prepare_signed_request",
        AsyncMock(
            return_value=(
                "https://beta.localhost",
                client,
                "/_kaede/v1/test",
                b"",
                {},
            )
        ),
    )
    monkeypatch.setattr(
        "app.federation.client.bounded_http_request",
        AsyncMock(side_effect=httpx.ReadError("peer reset the stream", request=request)),
    )

    with pytest.raises(FederationNetworkError, match="request failed"):
        await signed_request(
            cast(Any, SimpleNamespace()),
            settings(),
            "GET",
            "beta.localhost",
            "/_kaede/v1/test",
        )


@pytest.mark.asyncio
async def test_duplicate_destination_drain_returns_without_querying_rows() -> None:
    class FakeSession:
        def __init__(self) -> None:
            self.scalar_calls = 0
            self.scalars = AsyncMock()

        async def __aenter__(self) -> object:
            return self

        async def __aexit__(self, *_args: object) -> None:
            return None

        async def scalar(self, _statement: object) -> bool | None:
            self.scalar_calls += 1
            # Shared policy lock, then fail-fast destination drain lock.
            return None if self.scalar_calls == 1 else False

    session = FakeSession()

    assert (
        await drain_destination(
            lambda: session,  # type: ignore[arg-type]
            settings(),
            "beta.localhost",
        )
        == 0
    )
    assert session.scalar_calls == 2
    session.scalars.assert_not_awaited()


def test_delivery_batch_stops_at_cross_origin_event_id_collision() -> None:
    rows = [
        FederationOutbox(
            id=1,
            destination="delta.localhost",
            event_origin_domain="alpha.localhost",
            event_id="kcfe_same",
        ),
        FederationOutbox(
            id=2,
            destination="delta.localhost",
            event_origin_domain="beta.localhost",
            event_id="kcfe_same",
        ),
        FederationOutbox(
            id=3,
            destination="delta.localhost",
            event_origin_domain="gamma.localhost",
            event_id="kcfe_later",
        ),
    ]

    selected = without_event_id_collisions(rows)

    assert [(row.event_origin_domain, row.event_id) for row in selected] == [
        ("alpha.localhost", "kcfe_same")
    ]
    # The next ordered drain starts at B/x and can then carry C/y. No response
    # keyed only by x can be applied to both origins, and y never overtakes B/x.
    assert [
        (row.event_origin_domain, row.event_id) for row in without_event_id_collisions(rows[1:])
    ] == [
        ("beta.localhost", "kcfe_same"),
        ("gamma.localhost", "kcfe_later"),
    ]


def test_delivery_due_batch_stops_at_an_earlier_retry_barrier() -> None:
    now = datetime.now(UTC)
    rows = [
        FederationOutbox(
            id=1,
            destination="delta.localhost",
            event_origin_domain="alpha.localhost",
            event_id="kcfe_due",
            status="pending",
            next_retry_at=now,
        ),
        FederationOutbox(
            id=2,
            destination="delta.localhost",
            event_origin_domain="alpha.localhost",
            event_id="kcfe_retry_barrier",
            status="retry",
            next_retry_at=now + timedelta(minutes=1),
        ),
        FederationOutbox(
            id=3,
            destination="delta.localhost",
            event_origin_domain="alpha.localhost",
            event_id="kcfe_later_due",
            status="pending",
            next_retry_at=now,
        ),
    ]

    assert [row.id for row in due_ordered_prefix(rows, now)] == [1]
    assert due_ordered_prefix(rows[1:], now) == []
    rows[1].attempts = 8
    rows[1].last_error = "429 Too Many Requests"
    assert due_ordered_prefix(rows[1:], now, peer_active=True) == []


def test_inbox_acknowledgements_require_an_ordered_prefix() -> None:
    rows = [FederationOutbox(event_id=key) for key in ("first", "second")]
    first = {"event_id": "first", "status": "accepted"}
    second = {"event_id": "second", "status": "duplicate"}
    for results in (
        [second, first],
        [first, first],
        [first],
        [first, {**second, "status": []}],
        [first, {**second, "status": "retry", "code": "held by local federation block: suspend"}],
        [first, {**second, "status": "retry", "code": "peer discovery failed"}],
        [first, {**second, "status": "rejected", "code": "bad\x00code"}],
    ):
        with pytest.raises(ValueError, match="^peer returned an invalid inbox response$"):
            federation_delivery.ordered_inbox_results({"results": results}, rows)


@pytest.mark.asyncio
async def test_peer_return_and_guild_resync_release_ordered_dm(
    postgres_schema, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sqlalchemy import select
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from app.db.models import InstanceBlock

    for model in (Instance, InstanceBlock, FederationEvent, FederationOutbox):
        await postgres_schema.run_sync(model.__table__.create)
    maker = async_sessionmaker(bind=postgres_schema, expire_on_commit=False)
    peer = "beta.localhost"
    now = datetime.now(UTC)
    events = [
        {"type": "guild.message.create", "event_id": "guild"},
        {"type": "dm.message.create", "event_id": "dm"},
    ]
    async with maker() as session:
        remote = Instance(domain=peer, last_seen_at=now - timedelta(hours=1))
        session.add_all([remote, Instance(domain="alpha.localhost")])
        await session.flush()
        for index, event in enumerate(events, 1):
            session.add(
                FederationEvent(
                    origin_domain="alpha.localhost",
                    event_id=event["event_id"],
                    event_type=event["type"],
                    envelope=event,
                )
            )
            await session.flush()
            session.add(
                FederationOutbox(
                    id=index,
                    destination=peer,
                    event_origin_domain="alpha.localhost",
                    event_id=event["event_id"],
                    status="retry",
                    attempts=8,
                    last_error="peer discovery failed",
                    next_retry_at=now + timedelta(hours=1),
                )
            )
        await session.commit()
        assert await federation_delivery.due_destinations(session) == []
        remote.last_seen_at = now
        await session.commit()
        assert await federation_delivery.due_destinations(session) == [peer]

    send = AsyncMock(
        return_value={
            "results": [{"event_id": "guild", "status": "retry", "code": "KAED_FED_RESYNC_RETRY"}]
        }
    )
    monkeypatch.setattr(federation_delivery, "send_link_batch", send)
    wake_next = AsyncMock()
    assert await drain_destination(maker, settings(), peer) == 0
    send.assert_not_awaited()
    assert (
        await drain_destination(maker, settings(), peer, check_recovery=True, wake_next=wake_next)
        == 0
    )
    wake_next.assert_not_awaited()
    assert send.await_args.args[-1] == events
    async with maker() as session:
        guild, dm = await session.scalars(select(FederationOutbox).order_by(FederationOutbox.id))
        assert guild.next_retry_at == dm.next_retry_at
        assert guild.next_retry_at <= datetime.now(UTC) + timedelta(seconds=6)
        assert dm.last_error is None and dm.attempts == 8
        guild.next_retry_at = dm.next_retry_at = now
        await session.commit()

    # Neither transport processes a suffix after retry. A contradictory
    # acknowledgement must not release the DM or count it as delivered.
    send.return_value = {
        "results": [
            {"event_id": "guild", "status": "retry"},
            {"event_id": "dm", "status": "accepted"},
        ]
    }
    assert await drain_destination(maker, settings(), peer, wake_next=wake_next) == 0
    wake_next.assert_not_awaited()
    async with maker() as session:
        guild, dm = await session.scalars(select(FederationOutbox).order_by(FederationOutbox.id))
        assert guild.status == dm.status == "retry"
        assert guild.last_error == dm.last_error == "peer returned an invalid inbox response"
        guild.next_retry_at = dm.next_retry_at = now
        await session.commit()

    send.side_effect = [
        {"results": [{"event_id": "guild", "status": "duplicate"}]},
        {"results": [{"event_id": "dm", "status": "accepted"}]},
    ]
    monkeypatch.setattr(federation_delivery, "MAX_BATCH_EVENTS", 1)
    assert (
        await drain_destination(maker, settings(), peer, check_recovery=True, wake_next=wake_next)
        == 1
    )
    assert send.await_args.args[-1] == events[:1]
    wake_next.assert_awaited_once_with()
    assert await drain_destination(maker, settings(), peer, wake_next=wake_next) == 1
    assert send.await_args.args[-1] == events[1:]
    wake_next.assert_awaited_once_with()
    async with maker() as session:
        assert await federation_delivery.due_destinations(session) == []


def test_developer_projection_survives_the_ordinary_delivery_cutoff() -> None:
    predicate = federation_delivery._durable_outbox_event_exists()

    compiled_values = predicate.compile().params.values()
    assert any(
        set(value) == DURABLE_LATEST_STATE_EVENTS
        for value in compiled_values
        if isinstance(value, (list, tuple, set, frozenset))
    )


@pytest.mark.parametrize(
    "event_type", ["media.delete", DEVELOPER_TEAM_SNAPSHOT_EVENT, "e2ee.device-list.changed"]
)
@pytest.mark.parametrize(
    "code",
    ["KAED_FED_EVENT_REJECTED", "KAED_FED_INVALID_EVENT", "KAED_FED_EVENT_INVALID"],
)
def test_rejected_media_delete_remains_retryable_after_upgrade_window(
    event_type: str, code: str
) -> None:
    now = datetime.now(UTC)
    event = FederationEvent(
        event_id="kcfe_delete",
        origin_domain="alpha.localhost",
        event_type=event_type,
        envelope={},
    )
    row = FederationOutbox(
        destination="beta.localhost",
        event_origin_domain=event.origin_domain,
        event_id=event.event_id,
        status="pending",
        attempts=3,
        created_at=now - timedelta(days=30),
        next_retry_at=now,
    )

    assert retry_rejected_durable_event(
        event,
        row,
        code,
        now,
    )
    assert row.status == "circuit"
    assert row.attempts == 4
    assert row.next_retry_at == now + timedelta(hours=1)
    assert row.last_error == code


@pytest.mark.parametrize("event_type", [DEVELOPER_TEAM_SNAPSHOT_EVENT, "e2ee.device-list.changed"])
def test_acknowledged_developer_projection_returns_to_bounded_retention(event_type: str) -> None:
    now = datetime.now(UTC)
    event = FederationEvent(
        event_id="kcfe_developer_snapshot",
        origin_domain="alpha.localhost",
        event_type=event_type,
        envelope={},
        expires_at=None,
    )

    bound_delivered_projection_retention(
        event,
        cast(Any, SimpleNamespace(federation_event_retention_days=14)),
        now,
    )

    assert event.expires_at == now + timedelta(days=14)


@pytest.mark.asyncio
async def test_preexisting_failed_media_delete_is_rearmed_for_periodic_delivery() -> None:
    now = datetime.now(UTC)
    row = FederationOutbox(
        id=7,
        destination="beta.localhost",
        event_origin_domain="alpha.localhost",
        event_id="kcfe_delete",
        status="failed",
        attempts=9,
        next_retry_at=now,
        last_error="KAED_FED_EVENT_REJECTED",
    )
    session = SimpleNamespace(
        scalars=AsyncMock(side_effect=[[row.destination], [row]]),
        scalar=AsyncMock(return_value=None),
        commit=AsyncMock(),
    )

    destinations = await rearm_failed_media_delete_outbox(cast(Any, session))

    assert destinations == {"beta.localhost"}
    assert row.status == "pending"
    assert row.attempts == 0
    assert row.last_error is None
    session.commit.assert_awaited_once()


def test_group_state_generic_rejection_retries_only_during_upgrade_window() -> None:
    now = datetime.now(UTC)
    event = FederationEvent(
        event_id="kcfe_group",
        origin_domain="alpha.localhost",
        event_type="dm.group.state",
        envelope={},
    )
    row = FederationOutbox(
        destination="beta.localhost",
        event_origin_domain="alpha.localhost",
        event_id=event.event_id,
        created_at=now - timedelta(hours=1),
    )

    assert group_state_rejection_is_upgrade_retryable(event, row, "KAED_FED_EVENT_REJECTED", now)
    for event_type in (
        "dm.group.message.proposed",
        "dm.group.message.committed",
        "dm.group.call.create",
    ):
        event.event_type = event_type
        assert group_state_rejection_is_upgrade_retryable(
            event, row, "KAED_FED_EVENT_REJECTED", now
        )
    assert not group_state_rejection_is_upgrade_retryable(
        event, row, "KAED_FED_BAD_EVENT_SIGNATURE", now
    )
    row.created_at = now - timedelta(hours=25)
    assert not group_state_rejection_is_upgrade_retryable(
        event, row, "KAED_FED_EVENT_REJECTED", now
    )


@pytest.mark.asyncio
async def test_peer_discovery_capacity_fails_before_refresh_lock_or_http(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    borrowers = [object() for _ in range(int(PEER_DISCOVERY_LIMITER.total_tokens))]
    for borrower in borrowers:
        PEER_DISCOVERY_LIMITER.acquire_on_behalf_of_nowait(borrower)
    session = SimpleNamespace(
        get=AsyncMock(return_value=None),
        scalar=AsyncMock(return_value=None),
    )
    peer_client = AsyncMock()
    monkeypatch.setattr("app.federation.network.peer_http_client", peer_client)
    try:
        with pytest.raises(FederationNetworkError, match="discovery is busy"):
            await ensure_peer(cast(Any, session), settings(), "beta.localhost", force=True)
    finally:
        for borrower in borrowers:
            PEER_DISCOVERY_LIMITER.release_on_behalf_of(borrower)

    # One lock-free cache lookup is allowed; no advisory refresh lock or peer
    # request may be attempted while the global discovery budget is exhausted.
    assert session.scalar.await_count == 1
    peer_client.assert_not_awaited()


def test_federated_snowflake_timestamp_must_match_signed_creation_time() -> None:
    created_at = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
    timestamp = int(created_at.timestamp() * 1000) - EPOCH_MS
    identifier = timestamp << (WORKER_BITS + SEQUENCE_BITS)
    event_timestamp_ms = int(created_at.timestamp() * 1000)

    validate_snowflake_timestamp(
        identifier,
        created_at,
        "message",
        event_timestamp_ms=event_timestamp_ms,
    )
    with pytest.raises(ValueError, match="does not match"):
        validate_snowflake_timestamp(
            identifier,
            created_at + timedelta(minutes=2),
            "message",
            event_timestamp_ms=event_timestamp_ms,
        )
    with pytest.raises(ValueError, match="signed event timestamp"):
        validate_snowflake_timestamp(
            identifier,
            created_at,
            "message",
            event_timestamp_ms=event_timestamp_ms + 120_000,
        )
    with pytest.raises(ValueError, match="timezone"):
        validate_snowflake_timestamp(
            identifier,
            created_at.replace(tzinfo=None),
            "message",
            event_timestamp_ms=event_timestamp_ms,
        )


def test_peer_key_cache_refreshes_and_retires_omitted_keys() -> None:
    now = datetime(2026, 7, 18, tzinfo=UTC)
    current = cast(
        Any,
        SimpleNamespace(
            key_id="ed25519:current",
            fetched_at=now - timedelta(minutes=30),
            expired_at=None,
        ),
    )
    omitted = cast(
        Any,
        SimpleNamespace(
            key_id="ed25519:omitted",
            fetched_at=now - timedelta(minutes=30),
            expired_at=None,
        ),
    )
    stale = cast(
        Any,
        SimpleNamespace(
            key_id="ed25519:stale",
            fetched_at=now - timedelta(hours=2),
            expired_at=None,
        ),
    )

    assert not peer_key_needs_refresh(current, now)
    assert peer_key_needs_refresh(stale, now)
    retire_omitted_peer_keys([current, omitted], {current.key_id}, now)
    assert current.expired_at is None
    assert omitted.expired_at == now


def test_peer_key_history_cap_counts_only_new_immutable_ids() -> None:
    assert not peer_key_history_exceeds_limit(
        512,
        {"ed25519:known"},
        {"ed25519:known"},
        512,
    )
    assert peer_key_history_exceeds_limit(
        512,
        {"ed25519:known"},
        {"ed25519:known", "ed25519:new"},
        512,
    )


@pytest.mark.asyncio
async def test_remote_instance_admission_cap_is_global_and_bounded() -> None:
    session = cast(
        Any,
        SimpleNamespace(
            get=AsyncMock(side_effect=[None, None]),
            scalar=AsyncMock(side_effect=[None, 100]),
        ),
    )
    with pytest.raises(FederationInstanceQuotaExceeded, match="configured limit") as rejected:
        await ensure_remote_instance_record(
            session,
            settings(federation_max_remote_instances=100),
            "gamma.localhost",
        )
    assert rejected.value.detail() == {"code": "FEDERATION_INSTANCE_STORAGE_QUOTA_EXCEEDED"}
    assert rejected.value.detail(federation=True) == {
        "code": "KAED_FED_INSTANCE_STORAGE_QUOTA_EXCEEDED"
    }


@pytest.mark.asyncio
async def test_delegated_third_party_profile_becomes_an_opaque_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    placeholder = User(
        id=77,
        origin_domain="gamma.localhost",
        is_local=False,
        username=unresolved_remote_username(77, "gamma.localhost"),
        profile_resolved=False,
    )
    session = cast(
        Any,
        SimpleNamespace(
            get=AsyncMock(side_effect=[None, placeholder]),
            execute=AsyncMock(),
        ),
    )
    admit_identity = AsyncMock(return_value=(None, "beta.localhost"))
    monkeypatch.setattr(
        "app.federation.replication.admit_remote_user_identity",
        admit_identity,
    )
    claimed = RemoteUserProfile(
        id="77",
        origin_domain="gamma.localhost",
        username="spoofed_name",
        profile_version=99,
    )

    resolved = await resolve_delegated_profile(
        session,
        settings(),
        claimed,
        authority_origin="beta.localhost",
    )

    assert resolved is placeholder
    assert resolved.username.startswith("history_")
    assert resolved.username != claimed.username
    assert not resolved.profile_resolved
    admit_identity.assert_awaited_once_with(
        session,
        settings(),
        77,
        "gamma.localhost",
        introduced_by_domain="beta.localhost",
    )

    assert resolved.display_name is None
    assert resolved.avatar_hash is None
    assert [call.args for call in session.get.await_args_list] == [
        (User, (77, "gamma.localhost")),
        (User, (77, "gamma.localhost")),
    ]


@pytest.mark.asyncio
async def test_opaque_identity_retries_a_preexisting_predictable_alias(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user_id = 77
    origin = "gamma.localhost"
    legacy_alias = "history_" + hashlib.sha256(f"{user_id}@{origin}".encode()).hexdigest()[:20]
    aliases = iter([legacy_alias.removeprefix("history_"), "f" * 24])
    monkeypatch.setattr(
        "app.federation.replication.secrets.token_hex",
        lambda _length: next(aliases),
    )

    class FakeSession:
        def __init__(self) -> None:
            self.row: User | None = None
            self.statements: list[object] = []

        async def get(self, _model: object, identity: object) -> User | None:
            assert identity == (user_id, origin)
            return self.row

        async def execute(self, statement: object) -> object:
            self.statements.append(statement)
            params = cast(Any, statement).compile().params
            # A resolved authoritative user on another composite ID already
            # owns the alias generated by the legacy deterministic scheme.
            if params["username"] != legacy_alias:
                self.row = User(
                    id=user_id,
                    origin_domain=origin,
                    is_local=False,
                    username=params["username"],
                    profile_resolved=False,
                    federation_introduced_by_domain="beta.localhost",
                )
            return object()

    session = FakeSession()
    placeholder = await insert_unresolved_remote_user(
        cast(Any, session),
        user_id=user_id,
        origin_domain=origin,
        introduced_by_domain="beta.localhost",
    )

    assert placeholder.username == f"history_{'f' * 24}"
    assert len(placeholder.username) == 32
    assert len(session.statements) == 2
    for statement in session.statements:
        sql = str(cast(Any, statement).compile())
        assert "ON CONFLICT DO NOTHING" in sql
        assert "ON CONFLICT (id, origin_domain)" not in sql


@pytest.mark.asyncio
async def test_authoritative_profile_handle_conflict_keeps_placeholder_nonfatally(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    placeholder = User(
        id=77,
        origin_domain="gamma.localhost",
        is_local=False,
        username="history_deadbeef",
        profile_resolved=False,
        federation_introduced_by_domain="beta.localhost",
    )
    session = SimpleNamespace(scalar=AsyncMock(return_value=88))
    monkeypatch.setattr(
        "app.federation.replication.admit_remote_user_identity",
        AsyncMock(return_value=(placeholder, "gamma.localhost")),
    )

    result = await upsert_remote_user(
        cast(Any, session),
        settings(),
        RemoteUserProfile(
            id="77",
            origin_domain="gamma.localhost",
            username="already_owned",
            display_name="Untrusted collision",
            profile_version=2,
        ),
    )

    assert result is placeholder
    assert result.username == "history_deadbeef"
    assert result.display_name is None
    assert not result.profile_resolved
    conflict_query = session.scalar.await_args.args[0]
    assert "lower(users.username)" in str(conflict_query)


@pytest.mark.asyncio
async def test_new_authoritative_profile_handle_conflict_falls_back_to_placeholder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    placeholder = User(
        id=77,
        origin_domain="gamma.localhost",
        is_local=False,
        username="history_deadbeef",
        profile_resolved=False,
        federation_introduced_by_domain="gamma.localhost",
    )
    session = SimpleNamespace(
        execute=AsyncMock(),
        get=AsyncMock(return_value=None),
        scalar=AsyncMock(return_value=88),
    )
    monkeypatch.setattr(
        "app.federation.replication.admit_remote_user_identity",
        AsyncMock(return_value=(None, "gamma.localhost")),
    )
    insert_placeholder = AsyncMock(return_value=placeholder)
    monkeypatch.setattr(
        "app.federation.replication.insert_unresolved_remote_user",
        insert_placeholder,
    )

    result = await upsert_remote_user(
        cast(Any, session),
        settings(),
        RemoteUserProfile(
            id="77",
            origin_domain="gamma.localhost",
            username="already_owned",
            profile_version=2,
        ),
    )

    assert result is placeholder
    assert not result.profile_resolved
    insert_placeholder.assert_awaited_once_with(
        session,
        user_id=77,
        origin_domain="gamma.localhost",
        introduced_by_domain="gamma.localhost",
    )


@pytest.mark.asyncio
async def test_delegated_profile_cannot_spoof_a_resolved_third_party_user() -> None:
    resolved_user = User(
        id=77,
        origin_domain="gamma.localhost",
        is_local=False,
        username="real_name",
        profile_resolved=True,
    )
    session = cast(Any, SimpleNamespace(get=AsyncMock(return_value=resolved_user)))
    claimed = RemoteUserProfile(
        id="77",
        origin_domain="gamma.localhost",
        username="spoofed_name",
        profile_version=100,
    )

    with pytest.raises(ValueError, match="authoritative identity"):
        await resolve_delegated_profile(
            session,
            settings(),
            claimed,
            authority_origin="beta.localhost",
        )

    participant = await resolve_delegated_profile(
        session, settings(), claimed, authority_origin="beta.localhost", participant_reference=True
    )
    assert participant is resolved_user and participant.username == "real_name"


@pytest.mark.parametrize(
    "metadata",
    [
        {"width": True, "height": 10},
        {"width": -1, "height": 10},
        {"width": 2**31, "height": 1},
        {"width": 20_000, "height": 20_000},
        {"width": 10, "height": None},
    ],
)
def test_remote_attachment_dimensions_are_bounded(metadata: dict[str, object]) -> None:
    with pytest.raises(ValueError, match="dimensions"):
        remote_media_dimensions(cast(Any, metadata))


def test_remote_attachment_variants_are_fixed_and_sanitized() -> None:
    variants = sanitized_remote_variants(
        {
            "thumbnail_128": {
                "object_key": "must-not-cross-the-trust-boundary",
                "content_type": "image/webp",
                "size": 1234,
                "width": 128,
                "height": 64,
                "processing_version": 2,
                "animated": True,
                "duration_ms": 900,
            },
            "h264": {"content_type": "video/mp4", "size": 512, "object_key": "untrusted"},
            "future_unrecognized_variant": {"arbitrary": "data"},
        },
        max_bytes=2048,
    )
    assert set(variants) == {"thumbnail_128", "h264"}
    assert variants["h264"] == {"content_type": "video/mp4", "size": 512}
    for size in (False, -1, "20", 2049):
        assert (
            sanitized_remote_variants(
                {"h264": {"content_type": "video/mp4", "size": size}}, max_bytes=2048
            )
            == {}
        )
    assert "object_key" not in variants["thumbnail_128"]
    assert variants["thumbnail_128"]["animated"] is True
    assert variants["thumbnail_128"]["duration_ms"] == 900
    with pytest.raises(ValueError, match="variant size"):
        sanitized_remote_variants(
            {
                "poster": {
                    "content_type": "image/webp",
                    "size": 2049,
                    "width": 10,
                    "height": 10,
                }
            },
            max_bytes=2048,
        )


def test_remote_attachment_blurhash_is_bounded() -> None:
    assert sanitized_remote_blurhash("abcdef") == "abcdef"
    with pytest.raises(ValueError, match="blurhash"):
        sanitized_remote_blurhash("x" * 129)
    with pytest.raises(ValueError, match="blurhash"):
        sanitized_remote_blurhash("abc\ndef")


def test_omitted_replicated_channel_becomes_an_inaccessible_tombstone() -> None:
    channel = Channel(
        id=42,
        origin_domain="beta.localhost",
        guild_id=7,
        guild_domain="beta.localhost",
        type=0,
        name="private-room",
        topic="not retained after permission loss",
        position=3,
        parent_id=8,
        parent_domain="beta.localhost",
        rate_limit_per_user=10,
        created_floor_id=42,
    )

    tombstone_omitted_replicated_channel(channel)

    assert channel.unavailable
    assert (channel.guild_id, channel.guild_domain) == (7, "beta.localhost")
    assert channel.name is None
    assert channel.topic is None
    assert (channel.parent_id, channel.parent_domain) == (None, None)


def test_durable_event_timestamp_is_bounded_by_skew_and_retention() -> None:
    now_ms = 1_800_000_000_000
    assert event_timestamp_allowed(
        now_ms - 7 * 86_400_000,
        now_ms=now_ms,
        future_skew_seconds=300,
        retention_days=7,
    )
    assert not event_timestamp_allowed(
        now_ms - 7 * 86_400_000 - 1,
        now_ms=now_ms,
        future_skew_seconds=300,
        retention_days=7,
    )
    assert not event_timestamp_allowed(
        now_ms + 300_001,
        now_ms=now_ms,
        future_skew_seconds=300,
        retention_days=7,
    )


def test_only_local_guild_events_create_expiry_resync_markers() -> None:
    local_event = cast(
        Any,
        SimpleNamespace(
            event_type="guild.message.create",
            envelope={"context": {"guild_id": "42", "guild_domain": "alpha.localhost"}},
        ),
    )
    assert expired_guild_context(local_event, "alpha.localhost") == (42, "alpha.localhost")
    local_event.envelope["context"]["guild_domain"] = "beta.localhost"
    assert expired_guild_context(local_event, "alpha.localhost") is None
    local_event.envelope["context"]["guild_domain"] = "alpha.localhost"
    local_event.event_type = "dm.message.create"
    assert expired_guild_context(local_event, "alpha.localhost") is None


def test_complete_guild_mutation_registry_and_snapshot_fences() -> None:
    assert {
        "guild.update",
        "guild.channel.create",
        "guild.channel.update",
        "guild.channel.delete",
        "guild.forum.cursor.update",
        "guild.tracker.board.invalidate",
        "guild.thread.member.upsert",
        "guild.thread.member.delete",
        "guild.role.create",
        "guild.role.update",
        "guild.role.delete",
        "guild.emoji.create",
        "guild.emoji.update",
        "guild.emoji.delete",
        "guild.sticker.create",
        "guild.sticker.update",
        "guild.sticker.delete",
        "guild.stage.instance.create",
        "guild.stage.instance.update",
        "guild.stage.instance.delete",
        "guild.scheduled_event.create",
        "guild.scheduled_event.update",
        "guild.scheduled_event.delete",
        "guild.scheduled_event.user.add",
        "guild.scheduled_event.user.remove",
        "guild.soundboard.sound.create",
        "guild.soundboard.sound.update",
        "guild.soundboard.sound.delete",
        "guild.soundboard.sounds.update",
        "guild.voice_channel_status.update",
        "guild.voice_channel_start_time.update",
        "guild.automod.rule.create",
        "guild.automod.rule.update",
        "guild.automod.rule.delete",
        "guild.automod.execution",
        "guild.overwrite.upsert",
        "guild.overwrite.delete",
        "guild.member.update",
        "guild.member.profile.relay",
        "guild.member.remove",
        "guild.members.origin.remove",
        "guild.member.role.add",
        "guild.member.role.remove",
        "guild.ban.add",
        "guild.ban.remove",
        "guild.message.update",
        "guild.message.delete",
        "guild.message.bulk_delete",
        "guild.message.purge",
        "guild.reaction.add",
        "guild.reaction.remove",
        "guild.reaction.clear",
        "guild.poll.vote.add",
        "guild.poll.vote.remove",
        "guild.poll.finalize",
        "guild.pin.add",
        "guild.pin.remove",
    } == GUILD_MUTATION_EVENT_TYPES
    event = {
        "context": {
            "channel_id": "42",
            "channel_domain": "alpha.localhost",
            "snapshot_required": True,
        }
    }
    assert guild_event_requires_snapshot(event)
    assert guild_event_channel_ref(event) == (42, "alpha.localhost")


def granular_replica_guild() -> SimpleNamespace:
    return SimpleNamespace(
        id=42,
        origin_domain="alpha.localhost",
        last_event_seq=0,
        next_event_seq=1,
        sync_status="stale",
        permission_generation=0,
        snapshot_generation=1,
    )


def granular_guild_event(
    event_type: str,
    content: dict[str, object],
    *,
    channel_id: int = 80,
) -> dict[str, object]:
    return {
        "type": event_type,
        "context": {
            "guild_id": "42",
            "guild_domain": "alpha.localhost",
            "channel_id": str(channel_id),
            "channel_domain": "alpha.localhost",
            "seq": "1",
        },
        "actor": {"id": "7", "domain": "alpha.localhost"},
        "content": content,
    }


@pytest.mark.asyncio
async def test_bulk_delete_mutation_projects_one_discord_bulk_gateway_event() -> None:
    guild = granular_replica_guild()
    actor = SimpleNamespace(id=7, origin_domain="alpha.localhost")
    channel = SimpleNamespace(
        id=80,
        origin_domain="alpha.localhost",
        guild_id=42,
        guild_domain="alpha.localhost",
        type=0,
    )
    first = SimpleNamespace(
        id=81,
        origin_domain="alpha.localhost",
        channel_id=80,
        channel_domain="alpha.localhost",
        content="one",
        e2ee=None,
        deleted_at=None,
    )
    second = SimpleNamespace(
        id=82,
        origin_domain="member.example",
        channel_id=80,
        channel_domain="alpha.localhost",
        content="two",
        e2ee=None,
        deleted_at=None,
    )
    session = SimpleNamespace(
        scalar=AsyncMock(return_value=guild),
        scalars=AsyncMock(return_value=[first, second]),
        get=AsyncMock(side_effect=[actor, channel]),
    )
    deleted_at = datetime(2026, 8, 29, 12, 0, tzinfo=UTC)
    event = granular_guild_event(
        "guild.message.bulk_delete",
        {
            "messages": [
                {"id": "81", "origin_domain": "alpha.localhost"},
                {"id": "82", "origin_domain": "member.example"},
            ],
            "deleted_at": deleted_at.isoformat(),
        },
    )

    dispatch = await apply_guild_mutation_event(
        cast(Any, session),
        settings(domain="beta.localhost"),
        cast(Any, guild),
        event,
    )

    assert dispatch == (
        "MESSAGE_DELETE_BULK",
        {
            "ids": [
                {"id": "81", "origin_domain": "alpha.localhost"},
                {"id": "82", "origin_domain": "member.example"},
            ],
            "channel_id": "80",
            "channel_domain": "alpha.localhost",
            "guild_id": "42",
            "guild_domain": "alpha.localhost",
        },
    )
    assert first.content is None and first.deleted_at == deleted_at
    assert second.content is None and second.deleted_at == deleted_at


@pytest.mark.asyncio
async def test_message_purge_does_not_invent_a_singular_gateway_delete() -> None:
    guild = granular_replica_guild()
    actor = SimpleNamespace(id=7, origin_domain="alpha.localhost")
    session = SimpleNamespace(
        scalar=AsyncMock(return_value=guild),
        scalars=AsyncMock(side_effect=[[], []]),
        get=AsyncMock(return_value=actor),
        execute=AsyncMock(),
        flush=AsyncMock(),
    )
    event = granular_guild_event(
        "guild.message.purge",
        {
            "author": {"id": "9", "origin_domain": "member.example"},
            "created_after": "2026-08-22T12:00:00+00:00",
            "deleted_at": "2026-08-29T12:00:00+00:00",
        },
    )
    event["context"] = {
        "guild_id": "42",
        "guild_domain": "alpha.localhost",
        "seq": "1",
    }

    dispatch = await apply_guild_mutation_event(
        cast(Any, session),
        settings(domain="beta.localhost"),
        cast(Any, guild),
        event,
    )

    assert dispatch is None
    assert guild.last_event_seq == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "event_type",
    ["guild.poll.vote.add", "guild.poll.vote.remove", "guild.poll.finalize"],
)
async def test_poll_mutations_reject_a_context_channel_mismatch(event_type: str) -> None:
    guild = granular_replica_guild()
    actor = SimpleNamespace(id=7, origin_domain="alpha.localhost")
    voter = SimpleNamespace(id=9, origin_domain="member.example", account_type="human")
    message = SimpleNamespace(
        id=81,
        origin_domain="alpha.localhost",
        channel_id=80,
        channel_domain="alpha.localhost",
        deleted_at=None,
        created_at=datetime(2026, 8, 29, 11, 0, tzinfo=UTC),
    )
    wrong_context_channel = SimpleNamespace(
        id=80,
        origin_domain="alpha.localhost",
        guild_id=42,
        guild_domain="alpha.localhost",
    )
    poll = SimpleNamespace(finalized_at=None, allow_multiselect=True)
    content: dict[str, object] = {
        "message": {"id": "81", "origin_domain": "alpha.localhost"},
    }
    if event_type.startswith("guild.poll.vote"):
        content.update(
            {
                "user": {"id": "9", "origin_domain": "member.example"},
                "answer_id": 1,
            }
        )
        get_results = [
            actor,
            message,
            voter,
            wrong_context_channel,
            poll,
            SimpleNamespace(id=1),
            SimpleNamespace(),
        ]
    else:
        content["finalized_at"] = "2026-08-29T12:00:00+00:00"
        get_results = [actor, message, poll, wrong_context_channel]
    session = SimpleNamespace(
        scalar=AsyncMock(return_value=guild),
        get=AsyncMock(side_effect=get_results),
        execute=AsyncMock(),
    )
    event = granular_guild_event(event_type, content, channel_id=99)

    with pytest.raises(ValueError, match="wrong guild"):
        await apply_guild_mutation_event(
            cast(Any, session),
            settings(domain="beta.localhost"),
            cast(Any, guild),
            event,
        )

    assert guild.last_event_seq == 0


@pytest.mark.asyncio
async def test_poll_finalize_mutation_dispatches_the_full_authority_message_projection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    guild = granular_replica_guild()
    actor = SimpleNamespace(id=7, origin_domain="alpha.localhost")
    message = SimpleNamespace(
        id=81,
        origin_domain="alpha.localhost",
        channel_id=80,
        channel_domain="alpha.localhost",
        created_at=datetime(2026, 8, 29, 11, 0, tzinfo=UTC),
    )
    poll = SimpleNamespace(finalized_at=None)
    channel = SimpleNamespace(
        id=80,
        origin_domain="alpha.localhost",
        guild_id=42,
        guild_domain="alpha.localhost",
    )
    session = SimpleNamespace(
        scalar=AsyncMock(return_value=guild),
        get=AsyncMock(side_effect=[actor, message, poll, channel]),
    )
    finalized_at = datetime(2026, 8, 29, 12, 0, tzinfo=UTC)
    rendered = {
        "id": "81",
        "origin_domain": "alpha.localhost",
        "channel_id": "80",
        "channel_domain": "alpha.localhost",
        "content": "Choose one",
        "created_at": message.created_at.isoformat(),
        "attachments": [],
        "poll": {
            "question": {"text": "Ship it?"},
            "finalized_at": finalized_at.isoformat(),
            "results": {
                "is_finalized": True,
                "answer_counts": [{"id": 1, "count": 2, "me_voted": True}],
            },
        },
    }
    render = AsyncMock(return_value=rendered)
    monkeypatch.setattr("app.federation.guilds.render_message_payload", render)

    dispatch = await apply_guild_mutation_event(
        cast(Any, session),
        settings(domain="beta.localhost"),
        cast(Any, guild),
        granular_guild_event(
            "guild.poll.finalize",
            {
                "message": {"id": "81", "origin_domain": "alpha.localhost"},
                "finalized_at": finalized_at.isoformat(),
            },
        ),
    )

    assert dispatch == ("MESSAGE_UPDATE", rendered)
    assert poll.finalized_at == finalized_at
    render.assert_awaited_once_with(session, message, viewer=actor)
    assert "poll_finalized" not in rendered
    assert rendered["poll"]["results"]["is_finalized"] is True


@pytest.mark.asyncio
async def test_poll_finalize_without_retained_history_does_not_emit_a_sparse_update(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    guild = granular_replica_guild()
    actor = SimpleNamespace(id=7, origin_domain="alpha.localhost")
    session = SimpleNamespace(
        scalar=AsyncMock(return_value=guild),
        get=AsyncMock(side_effect=[actor, None, None]),
    )
    render = AsyncMock()
    monkeypatch.setattr("app.federation.guilds.render_message_payload", render)

    dispatch = await apply_guild_mutation_event(
        cast(Any, session),
        settings(domain="beta.localhost"),
        cast(Any, guild),
        granular_guild_event(
            "guild.poll.finalize",
            {
                "message": {"id": "81", "origin_domain": "alpha.localhost"},
                "finalized_at": "2026-08-29T12:00:00+00:00",
            },
        ),
    )

    assert dispatch is None
    assert guild.last_event_seq == 1
    render.assert_not_awaited()


@pytest.mark.asyncio
async def test_channel_mutation_materializes_authority_version_before_signing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    authority_version = datetime(2026, 8, 29, 12, 0, tzinfo=UTC)
    guild = SimpleNamespace(
        id=42,
        origin_domain="alpha.localhost",
        snapshot_generation=1,
        permission_generation=1,
        updated_at=authority_version - timedelta(days=1),
    )
    actor = SimpleNamespace(
        id=7,
        origin_domain="alpha.localhost",
        is_local=True,
    )
    channel = SimpleNamespace(
        id=80,
        origin_domain="alpha.localhost",
        unavailable=False,
        updated_at=authority_version - timedelta(days=1),
    )

    async def refresh(value: Any, **_kwargs: Any) -> None:
        value.updated_at = authority_version

    session = SimpleNamespace(flush=AsyncMock(), refresh=AsyncMock(side_effect=refresh))
    signed = AsyncMock(
        return_value={
            "event_id": "kcge_channel_version",
            "content": {},
        }
    )
    monkeypatch.setattr(guild_revision, "lock_current_guild", AsyncMock(return_value=guild))
    monkeypatch.setattr(guild_revision, "assign_guild_sequence", AsyncMock(return_value=1))
    monkeypatch.setattr(guild_revision, "build_envelope", signed)
    monkeypatch.setattr(guild_revision, "store_guild_event", lambda *args: None)
    monkeypatch.setattr(
        guild_revision,
        "remote_guild_destinations",
        AsyncMock(return_value=set()),
    )
    monkeypatch.setattr(
        guild_revision,
        "remote_destinations_with_channel_access",
        AsyncMock(return_value=set()),
    )

    await guild_revision.queue_guild_mutation(
        cast(Any, session),
        settings(domain="alpha.localhost"),
        cast(Any, guild),
        cast(Any, actor),
        "guild.channel.create",
        {"channel": {"id": "80", "origin_domain": "alpha.localhost"}},
        channel=cast(Any, channel),
    )

    signed_content = signed.await_args.args[4]
    assert signed_content["channel"]["version"] == authority_version.isoformat()
    assert signed.await_args.args[3] is actor
    assert signed.await_args.kwargs["context"]["guild_version"] == authority_version.isoformat()
    assert session.refresh.await_args_list == [
        call(channel, attribute_names=("updated_at",)),
        call(guild, attribute_names=("updated_at",)),
    ]


@pytest.mark.asyncio
async def test_authoritative_pin_event_preserves_the_remote_pinner() -> None:
    guild = SimpleNamespace(
        id=42,
        origin_domain="alpha.localhost",
        last_event_seq=0,
        next_event_seq=1,
        sync_status="stale",
        permission_generation=0,
        snapshot_generation=1,
    )
    owner = User(
        id=7,
        origin_domain="alpha.localhost",
        username="owner",
        is_local=False,
    )
    message = SimpleNamespace(
        id=81,
        origin_domain="alpha.localhost",
        channel_id=80,
        channel_domain="alpha.localhost",
        deleted_at=None,
        message_type=0,
    )
    channel = SimpleNamespace(
        id=80,
        origin_domain="alpha.localhost",
        guild_id=guild.id,
        guild_domain=guild.origin_domain,
    )
    session = SimpleNamespace(
        scalar=AsyncMock(side_effect=[guild, 0, None]),
        get=AsyncMock(side_effect=[owner, channel, message, None]),
        execute=AsyncMock(),
    )
    event = {
        "type": "guild.pin.add",
        "context": {
            "guild_id": str(guild.id),
            "guild_domain": guild.origin_domain,
            "seq": "1",
        },
        "actor": {"id": str(owner.id), "domain": owner.origin_domain},
        "content": {
            "message": {"id": str(message.id), "origin_domain": message.origin_domain},
            "channel": {"id": str(channel.id), "origin_domain": channel.origin_domain},
            "user": {"id": "66", "origin_domain": "member.example"},
        },
    }

    dispatch = await apply_guild_mutation_event(
        cast(Any, session),
        settings(domain="beta.localhost"),
        cast(Any, guild),
        event,
    )

    statement = session.execute.await_args.args[0]
    assert statement.compile().params["pinned_by_id"] == 66
    assert statement.compile().params["pinned_by_domain"] == "member.example"
    assert dispatch == (
        "CHANNEL_PINS_UPDATE",
        {
            "channel_id": str(channel.id),
            "channel_domain": channel.origin_domain,
            "guild_id": str(guild.id),
            "guild_domain": guild.origin_domain,
            "last_pin_timestamp": None,
            "message_id": str(message.id),
            "message_domain": message.origin_domain,
            "pinned": True,
        },
    )


@pytest.mark.asyncio
async def test_guild_profile_relay_requires_current_member_and_dispatches_full_projection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    guild = SimpleNamespace(
        id=42,
        origin_domain="alpha.localhost",
        owner_id=7,
        owner_domain="alpha.localhost",
        last_event_seq=0,
        next_event_seq=1,
        sync_status="stale",
        permission_generation=0,
        snapshot_generation=1,
    )
    owner = User(
        id=7,
        origin_domain="alpha.localhost",
        username="owner",
        is_local=False,
    )
    member = SimpleNamespace()
    profile_user = User(
        id=66,
        origin_domain="member.example",
        username="maple",
        is_local=False,
    )
    profile = RemoteUserProfile(
        id="66",
        origin_domain="member.example",
        username="maple",
        display_name="Maple",
        profile_version=4,
    )
    session = SimpleNamespace(
        scalar=AsyncMock(return_value=guild),
        get=AsyncMock(side_effect=[owner, member]),
    )
    validate_source = AsyncMock(return_value=profile)
    upsert = AsyncMock(return_value=profile_user)
    render = AsyncMock(return_value={"guild_id": "42", "user": {"id": "66"}})
    monkeypatch.setattr(
        "app.federation.guilds.validated_guild_profile_source",
        validate_source,
    )
    monkeypatch.setattr("app.federation.guilds.upsert_remote_user", upsert)
    monkeypatch.setattr("app.federation.guilds.guild_profile_member_payload", render)
    event = {
        "type": "guild.member.profile.relay",
        "context": {
            "guild_id": str(guild.id),
            "guild_domain": guild.origin_domain,
            "seq": "1",
            "snapshot_generation": "2",
        },
        "actor": {"id": str(owner.id), "domain": owner.origin_domain},
        "content": {"source": {"signed": "user-home-event"}},
    }
    apply_settings = settings(domain="beta.localhost")

    dispatch = await apply_guild_mutation_event(
        cast(Any, session),
        apply_settings,
        cast(Any, guild),
        event,
    )

    assert dispatch == ("GUILD_MEMBER_UPDATE", {"guild_id": "42", "user": {"id": "66"}})
    validate_source.assert_awaited_once_with(
        session,
        apply_settings,
        {"signed": "user-home-event"},
        guild_ref=(42, "alpha.localhost"),
    )
    upsert.assert_awaited_once_with(session, apply_settings, profile)
    assert guild.last_event_seq == 1
    assert guild.snapshot_generation == 2

    missing_member_session = SimpleNamespace(
        scalar=AsyncMock(return_value=guild),
        get=AsyncMock(side_effect=[owner, None]),
    )
    guild.last_event_seq = 0
    guild.next_event_seq = 1
    guild.snapshot_generation = 1
    with pytest.raises(ValueError, match="non-member"):
        await apply_guild_mutation_event(
            cast(Any, missing_member_session),
            apply_settings,
            cast(Any, guild),
            event,
        )


def test_legacy_guild_update_reference_inherits_only_a_missing_authoritative_domain() -> None:
    assert _event_ref(
        {"id": "42"},
        "guild",
        default_origin_domain="alpha.localhost",
    ) == (42, "alpha.localhost")
    assert _event_ref(
        {"id": "42", "origin_domain": "alpha.localhost"},
        "guild",
        default_origin_domain="alpha.localhost",
    ) == (42, "alpha.localhost")

    with pytest.raises(FederationNetworkError, match="invalid federation domain"):
        _event_ref(
            {"id": "42", "origin_domain": "bad/domain"},
            "guild",
            default_origin_domain="alpha.localhost",
        )
    with pytest.raises(FederationNetworkError, match="invalid federation domain"):
        _event_ref(
            {"id": "42", "origin_domain": None},
            "guild",
            default_origin_domain="alpha.localhost",
        )


@pytest.mark.asyncio
async def test_legacy_asset_update_applies_and_unblocks_the_guild_sequence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    authority_version = datetime(2026, 8, 29, 13, 0, tzinfo=UTC)
    purge_history = AsyncMock(return_value=0)
    monkeypatch.setattr(
        "app.federation.history.purge_ineligible_federated_history",
        purge_history,
    )
    guild = SimpleNamespace(
        id=42,
        origin_domain="alpha.localhost",
        last_event_seq=26,
        next_event_seq=27,
        sync_status="stale",
        permission_generation=0,
        name="Example guild",
        description=None,
        icon_hash=None,
        banner_hash=None,
        federated_history_policy="disabled",
        history_policy_generation=0,
        updated_at=datetime(2026, 8, 28, 13, 0, tzinfo=UTC),
    )
    actor = SimpleNamespace(id=7, origin_domain="alpha.localhost")
    session = SimpleNamespace(
        scalar=AsyncMock(return_value=guild),
        get=AsyncMock(return_value=actor),
    )
    event = {
        "type": "guild.update",
        "context": {
            "guild_id": "42",
            "guild_domain": "alpha.localhost",
            "seq": "27",
        },
        "actor": {"id": "7", "domain": "alpha.localhost"},
        "content": {
            "guild": {
                "id": "42",
                "icon_hash": "a" * 64,
                "version": authority_version.isoformat(),
            }
        },
    }

    dispatch = await apply_guild_mutation_event(
        cast(Any, session),
        settings(domain="beta.localhost"),
        cast(Any, guild),
        event,
    )

    assert dispatch == (
        "GUILD_UPDATE",
        {
            "guild_id": "42",
            "guild_domain": "alpha.localhost",
            "id": "42",
            "icon_hash": "a" * 64,
            "version": authority_version.isoformat(),
        },
    )
    assert guild.icon_hash == "a" * 64
    assert guild.updated_at == authority_version
    assert guild.last_event_seq == 27
    assert guild.next_event_seq == 28
    assert guild.snapshot_generation == 2
    assert guild.sync_status == "ready"
    purge_history.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("event_type", "resource_key", "resource", "raw"),
    [
        (
            "guild.role.update",
            "role",
            SimpleNamespace(
                id=90,
                origin_domain="alpha.localhost",
                guild_id=42,
                guild_domain="alpha.localhost",
            ),
            {
                "id": "90",
                "origin_domain": "alpha.localhost",
                "guild_id": "42",
                "guild_domain": "alpha.localhost",
                "name": "moderator",
                "icon_hash": None,
                "color": 0,
                "permissions": "0",
                "position": 1,
                "hoist": False,
                "mentionable": False,
            },
        ),
        (
            "guild.emoji.update",
            "emoji",
            SimpleNamespace(
                id=91,
                origin_domain="alpha.localhost",
                guild_id=42,
                guild_domain="alpha.localhost",
            ),
            {
                "id": "91",
                "origin_domain": "alpha.localhost",
                "guild_id": "42",
                "guild_domain": "alpha.localhost",
                "name": "lantern",
                "animated": False,
                "available": True,
                "media_hash": "a" * 64,
                "roles": [],
            },
        ),
        (
            "guild.sticker.update",
            "sticker",
            SimpleNamespace(
                id=92,
                origin_domain="alpha.localhost",
                guild_id=42,
                guild_domain="alpha.localhost",
            ),
            {
                "id": "92",
                "origin_domain": "alpha.localhost",
                "guild_id": "42",
                "guild_domain": "alpha.localhost",
                "name": "paper",
                "description": None,
                "animated": False,
                "available": True,
                "tags": ["paper"],
                "media_hash": "b" * 64,
            },
        ),
    ],
)
async def test_live_guild_resources_preserve_authority_versions(
    monkeypatch: pytest.MonkeyPatch,
    event_type: str,
    resource_key: str,
    resource: SimpleNamespace,
    raw: dict[str, object],
) -> None:
    authority_version = datetime(2026, 8, 29, 14, 0, tzinfo=UTC)
    raw = {**raw, "version": authority_version.isoformat()}
    guild = SimpleNamespace(
        id=42,
        origin_domain="alpha.localhost",
        last_event_seq=0,
        next_event_seq=1,
        sync_status="stale",
        permission_generation=0,
        snapshot_generation=1,
    )
    actor = SimpleNamespace(id=7, origin_domain="alpha.localhost")
    scalar_results = [guild, None] if resource_key in {"emoji", "sticker"} else [guild]
    session = SimpleNamespace(
        scalar=AsyncMock(side_effect=scalar_results),
        get=AsyncMock(side_effect=[actor, resource]),
        execute=AsyncMock(),
    )
    monkeypatch.setattr(
        "app.federation.history.purge_ineligible_federated_history",
        AsyncMock(return_value=0),
    )
    monkeypatch.setattr(
        "app.federation.guilds.pause_guild_e2ee_for_membership_change",
        AsyncMock(return_value=[]),
    )
    event = {
        "type": event_type,
        "context": {
            "guild_id": "42",
            "guild_domain": "alpha.localhost",
            "seq": "1",
            "snapshot_generation": "2",
        },
        "actor": {"id": "7", "domain": "alpha.localhost"},
        "content": {resource_key: raw},
    }

    dispatch = await apply_guild_mutation_event(
        cast(Any, session),
        settings(domain="beta.localhost"),
        cast(Any, guild),
        event,
    )

    assert resource.updated_at == authority_version
    assert dispatch is not None and dispatch[1]["version"] == authority_version.isoformat()


@pytest.mark.asyncio
async def test_live_channel_event_preserves_channel_and_guild_authority_versions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    authority_version = datetime(2026, 8, 29, 15, 0, tzinfo=UTC)
    guild = SimpleNamespace(
        id=42,
        origin_domain="alpha.localhost",
        last_event_seq=0,
        next_event_seq=1,
        sync_status="stale",
        permission_generation=0,
        snapshot_generation=1,
        updated_at=datetime(2026, 8, 28, 15, 0, tzinfo=UTC),
    )
    channel = SimpleNamespace(
        id=80,
        origin_domain="alpha.localhost",
        guild_id=42,
        guild_domain="alpha.localhost",
        type=0,
        encryption_mode="plaintext",
        encryption_state="plaintext",
        encryption_policy_generation=0,
        encryption_protocol=None,
        encryption_suite=None,
        encryption_group_id=None,
        encryption_epoch=None,
        created_at=datetime(2026, 8, 1, tzinfo=UTC),
        updated_at=datetime(2026, 8, 28, 15, 0, tzinfo=UTC),
    )
    actor = SimpleNamespace(id=7, origin_domain="alpha.localhost")
    session = SimpleNamespace(
        scalar=AsyncMock(return_value=guild),
        get=AsyncMock(side_effect=[actor, channel]),
    )
    monkeypatch.setattr(
        "app.federation.history.purge_ineligible_federated_history",
        AsyncMock(return_value=0),
    )
    raw_channel = {
        "id": "80",
        "origin_domain": "alpha.localhost",
        "guild_id": "42",
        "guild_domain": "alpha.localhost",
        "type": 15,
        "name": "forum",
        "topic": None,
        "position": 0,
        "parent_id": None,
        "parent_domain": None,
        "permissions_synced": False,
        "rate_limit_per_user": 0,
        "federated_history_policy": "inherit",
        "encryption_policy": {
            "mode": "plaintext",
            "state": "plaintext",
            "generation": "0",
            "protocol": None,
            "suite": None,
            "group_id": None,
            "epoch": None,
        },
        "created_floor_id": "80",
        "default_auto_archive_duration": 1440,
        "default_thread_rate_limit_per_user": 0,
        "default_reaction_emoji": {"emoji_id": None, "emoji_name": "❤️"},
        "default_forum_layout": 0,
        "version": authority_version.isoformat(),
    }
    event = {
        "type": "guild.channel.update",
        "context": {
            "guild_id": "42",
            "guild_domain": "alpha.localhost",
            "seq": "1",
            "snapshot_generation": "2",
            "guild_version": authority_version.isoformat(),
        },
        "actor": {"id": "7", "domain": "alpha.localhost"},
        "content": {"channel": raw_channel},
    }

    dispatch = await apply_guild_mutation_event(
        cast(Any, session),
        settings(domain="beta.localhost"),
        cast(Any, guild),
        event,
    )

    assert dispatch == (
        "CHANNEL_UPDATE",
        {
            **raw_channel,
            "default_reaction_emoji": {"emoji_id": None, "emoji_name": "❤"},
        },
    )
    assert channel.default_reaction_emoji == {"emoji_id": None, "emoji_name": "❤"}
    assert channel.updated_at == authority_version
    assert guild.updated_at == authority_version


@pytest.mark.asyncio
async def test_live_guild_version_rejects_naive_timestamp() -> None:
    guild = SimpleNamespace(
        id=42,
        origin_domain="alpha.localhost",
        last_event_seq=0,
        next_event_seq=1,
    )
    session = SimpleNamespace(scalar=AsyncMock(return_value=guild))
    event = {
        "type": "guild.channel.update",
        "context": {
            "guild_id": "42",
            "guild_domain": "alpha.localhost",
            "seq": "1",
            "guild_version": "2026-08-29T15:00:00",
        },
    }

    with pytest.raises(ValueError, match="guild version timestamp lacks a timezone"):
        await apply_guild_mutation_event(
            cast(Any, session),
            settings(domain="beta.localhost"),
            cast(Any, guild),
            event,
        )


@pytest.mark.asyncio
async def test_live_resource_version_rejects_naive_timestamp() -> None:
    guild = SimpleNamespace(
        id=42,
        origin_domain="alpha.localhost",
        last_event_seq=0,
        next_event_seq=1,
        sync_status="stale",
        permission_generation=0,
        snapshot_generation=1,
    )
    actor = SimpleNamespace(id=7, origin_domain="alpha.localhost")
    role = SimpleNamespace(
        id=90,
        origin_domain="alpha.localhost",
        guild_id=42,
        guild_domain="alpha.localhost",
    )
    session = SimpleNamespace(
        scalar=AsyncMock(return_value=guild),
        get=AsyncMock(side_effect=[actor, role]),
    )
    event = {
        "type": "guild.role.update",
        "context": {
            "guild_id": "42",
            "guild_domain": "alpha.localhost",
            "seq": "1",
        },
        "actor": {"id": "7", "domain": "alpha.localhost"},
        "content": {
            "role": {
                "id": "90",
                "origin_domain": "alpha.localhost",
                "guild_id": "42",
                "guild_domain": "alpha.localhost",
                "name": "moderator",
                "icon_hash": None,
                "color": 0,
                "permissions": "0",
                "position": 1,
                "hoist": False,
                "mentionable": False,
                "version": "2026-08-29T14:00:00",
            }
        },
    }

    with pytest.raises(ValueError, match="role version timestamp lacks a timezone"):
        await apply_guild_mutation_event(
            cast(Any, session),
            settings(domain="beta.localhost"),
            cast(Any, guild),
            event,
        )


def test_snapshot_rate_scope_is_bound_to_the_structural_revision() -> None:
    assert guild_snapshot_rate_scope(42, 7, paginated=False) == "guild-snapshot-start:42:7"
    assert guild_snapshot_rate_scope(42, 8, paginated=False) == "guild-snapshot-start:42:8"
    assert guild_snapshot_rate_scope(42, 8, paginated=True) == "guild-snapshot-page:42:8"


def test_snapshot_cursor_survives_only_message_sequence_advances() -> None:
    assert not _guild_snapshot_cursor_changed(
        current_seq=12,
        current_generation=4,
        requested_seq=9,
        requested_generation=4,
    )
    assert _guild_snapshot_cursor_changed(
        current_seq=12,
        current_generation=5,
        requested_seq=9,
        requested_generation=4,
    )
    assert _guild_snapshot_cursor_changed(
        current_seq=12,
        current_generation=4,
        requested_seq=9,
        requested_generation=None,
    )


@pytest.mark.asyncio
async def test_failed_resync_object_state_mutation() -> None:
    guild = SimpleNamespace(last_event_seq=6, sync_status="ready")
    session = SimpleNamespace(scalar=AsyncMock(return_value=guild))

    marked = await mark_guild_replica_stale(
        cast(Any, session),
        settings(domain="beta.localhost"),
        42,
        "alpha.localhost",
        7,
    )

    assert marked
    assert guild.sync_status == "stale"

    guild.sync_status = "ready"
    guild.last_event_seq = 7
    assert not await mark_guild_replica_stale(
        cast(Any, session),
        settings(domain="beta.localhost"),
        42,
        "alpha.localhost",
        7,
    )
    assert guild.sync_status == "ready"


def test_hot_link_url_preserves_authority_and_forces_websocket_scheme() -> None:
    assert websocket_url("https://beta.example", "/_kaede/v1/link") == (
        "wss://beta.example/_kaede/v1/link"
    )
    assert websocket_url("http://beta-api:8000", "/_kaede/v1/link") == (
        "ws://beta-api:8000/_kaede/v1/link"
    )


def test_missing_or_rolled_back_guild_history_requires_an_explicit_snapshot() -> None:
    from app.db.models import GuildEvent

    def requires(after: int, latest: int, *sequences: int) -> bool:
        return guild_history_requires_snapshot(
            after_seq=after,
            latest_seq=latest,
            events=[GuildEvent(seq=seq) for seq in sequences],
            limit=3,
        )

    assert requires(3, 8, 6, 7, 8)
    assert requires(3, 8, 4, 6, 7)
    assert requires(3, 8, 4, 5)
    assert requires(9, 8)
    assert not requires(3, 8, 4, 5, 6)
    assert not requires(6, 8, 7, 8)
    assert not requires(8, 8)


def test_event_envelope_signature_excludes_only_signatures() -> None:
    private = Ed25519PrivateKey.from_private_bytes(bytes(range(32)))
    envelope = {
        "event_id": "kcfe_0123456789abcdef",
        "origin": "alpha.localhost",
        "type": "dm.message.create",
        "ts": 42,
        "actor": {"id": "123", "domain": "alpha.localhost"},
        "context": {},
        "content": {"text": "lantern"},
    }
    signature = base64.b64decode(sign_envelope(envelope, private))
    envelope["signatures"] = {"alpha.localhost": {"ed25519:test": "ignored"}}
    assert verify_envelope(envelope, signature, private.public_key())
    for field, changed in (
        ("event_id", "kcfe_other_event_0123"),
        ("origin", "other.localhost"),
        ("type", "dm.message.update"),
        ("ts", 43),
        ("actor", {"id": "124", "domain": "alpha.localhost"}),
        ("actor", {"id": "123", "domain": "other.localhost"}),
        ("context", {"channel_id": "99"}),
        ("content", {"text": "tampered"}),
    ):
        assert not verify_envelope(envelope | {field: changed}, signature, private.public_key()), (
            field
        )


def _room_policy_envelope(
    *,
    generation: int,
    state: str = "active",
    group_id: str = "g" * 43,
) -> EventEnvelope:
    return EventEnvelope.model_validate(
        {
            "event_id": "kcfe_roompolicy0123456789",
            "origin": "alpha.localhost",
            "type": "e2ee.room-policy.changed",
            "ts": 42,
            "actor": {"id": "7", "domain": "beta.localhost"},
            "context": {
                "reason": "e2ee.device-list.changed",
                "actor": {"id": "7", "domain": "beta.localhost"},
                "channel": {"id": "11", "domain": "alpha.localhost"},
                "scope": {"type": "guild", "id": "13", "domain": "alpha.localhost"},
            },
            "content": {
                "channel_id": "11",
                "channel_domain": "alpha.localhost",
                "encryption_policy": {
                    "mode": "e2ee",
                    "state": state,
                    "generation": str(generation),
                    "protocol": "mls10",
                    "suite": "MLS_128_DHKEMX25519_AES128GCM_SHA256_Ed25519",
                    "group_id": group_id,
                    "epoch": "1",
                },
            },
            "signatures": {"alpha.localhost": {"ed25519:test": "signature"}},
        }
    )


def _projected_e2ee_channel(*, generation: int = 3) -> SimpleNamespace:
    return SimpleNamespace(
        id=11,
        origin_domain="alpha.localhost",
        unavailable=False,
        type=0,
        guild_id=13,
        guild_domain="alpha.localhost",
        encryption_mode="e2ee",
        encryption_state="active",
        encryption_policy_generation=generation,
        encryption_protocol="mls10",
        encryption_suite="MLS_128_DHKEMX25519_AES128GCM_SHA256_Ed25519",
        encryption_group_id="g" * 43,
        encryption_epoch=1,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("incoming_generation", [2, 3])
async def test_room_policy_stale_or_current_state_acks_after_actor_left(
    incoming_generation: int,
) -> None:
    channel = _projected_e2ee_channel()

    async def get_model(model: object, _key: object, **_kwargs: object) -> object | None:
        if model is Channel:
            return channel
        raise AssertionError("idempotent policy must not recheck mutable membership")

    session = SimpleNamespace(get=get_model)
    changed = await federation_api._apply_authoritative_e2ee_room_policy(
        cast(Any, session),
        settings(),
        _room_policy_envelope(generation=incoming_generation),
    )

    assert changed is None
    assert channel.encryption_policy_generation == 3


@pytest.mark.asyncio
async def test_room_policy_equal_generation_equivocation_still_rejects() -> None:
    channel = _projected_e2ee_channel()

    async def get_model(model: object, _key: object, **_kwargs: object) -> object | None:
        if model is Channel:
            return channel
        raise AssertionError("equivocation must fail before membership lookup")

    with pytest.raises(ValueError, match="equivocated"):
        await federation_api._apply_authoritative_e2ee_room_policy(
            cast(Any, SimpleNamespace(get=get_model)),
            settings(),
            _room_policy_envelope(generation=3, group_id="x" * 43),
        )


@pytest.mark.asyncio
async def test_room_policy_terminal_guild_receipt_acks_deleted_channel() -> None:
    lookups: list[str] = []

    async def get_model(model: object, key: object, **_kwargs: object) -> object | None:
        lookups.append(getattr(model, "__name__", ""))
        if model is Channel:
            return None
        assert key == ("guild", 13, "alpha.localhost", "gamma.localhost")
        return SimpleNamespace(event_type="guild.instance_access.revoked")

    changed = await federation_api._apply_authoritative_e2ee_room_policy(
        cast(Any, SimpleNamespace(get=get_model)),
        settings(domain="gamma.localhost"),
        _room_policy_envelope(generation=3),
    )

    assert changed is None
    assert lookups == ["Channel", "TerminalRoomDeletion"]


@pytest.mark.asyncio
async def test_room_policy_new_state_still_rechecks_current_membership() -> None:
    channel = _projected_e2ee_channel()

    async def get_model(model: object, _key: object, **_kwargs: object) -> object | None:
        if model is Channel:
            return channel
        return None

    with pytest.raises(ValueError, match="not a room participant"):
        await federation_api._apply_authoritative_e2ee_room_policy(
            cast(Any, SimpleNamespace(get=get_model)),
            settings(),
            _room_policy_envelope(generation=4),
        )


def test_event_validation_preserves_signed_extension_members() -> None:
    private = Ed25519PrivateKey.from_private_bytes(bytes(range(32)))
    raw: dict[str, Any] = {
        "event_id": "kcfe_0123456789abcdef",
        "origin": "alpha.localhost",
        "type": "dm.message.create",
        "ts": 42,
        "actor": {"id": "123", "domain": "alpha.localhost", "extension": "signed"},
        "context": {},
        "content": {"text": "lantern"},
        "extension": {"must": "remain signed"},
    }
    encoded = sign_envelope(raw, private)
    raw["signatures"] = {"alpha.localhost": {"ed25519:test": encoded}}
    parsed = EventEnvelope.model_validate(raw)
    rendered = parsed.model_dump(mode="json")
    assert rendered["extension"] == {"must": "remain signed"}
    assert rendered["actor"]["extension"] == "signed"
    assert verify_envelope(rendered, base64.b64decode(encoded), private.public_key())
    rendered["extension"] = {"must": "not be malleable"}
    assert not verify_envelope(rendered, base64.b64decode(encoded), private.public_key())


@pytest.mark.asyncio
async def test_gap_fill_event_verification_rejects_expired_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    private = Ed25519PrivateKey.from_private_bytes(bytes(range(32)))
    now_ms = int(datetime.now(UTC).timestamp() * 1000)
    raw: dict[str, Any] = {
        "event_id": "kcfe_0123456789abcdef",
        "origin": "beta.localhost",
        "type": "guild.message.create",
        "ts": now_ms,
        "actor": {"id": "123", "domain": "beta.localhost"},
        "context": {"guild_id": "456", "guild_domain": "beta.localhost", "seq": "1"},
        "content": {},
    }
    raw["signatures"] = {"beta.localhost": {"ed25519:test": sign_envelope(raw, private)}}

    class FakeSession:
        async def get(self, _model: object, _identity: object) -> object:
            return SimpleNamespace(
                public_key=private.public_key().public_bytes_raw(), expired_at=None
            )

    parsed = await validated_event_envelope(
        cast(Any, FakeSession()), settings(), "beta.localhost", raw
    )
    assert parsed.event_id == raw["event_id"]

    class ExpiredSession:
        async def get(self, _model: object, _identity: object) -> object:
            return SimpleNamespace(public_key=private.public_key().public_bytes_raw(), expired_at=1)

    refresh = AsyncMock()
    monkeypatch.setattr("app.federation.security.ensure_peer", refresh)
    with pytest.raises(ValueError, match="signature"):
        await validated_event_envelope(
            cast(Any, ExpiredSession()), settings(), "beta.localhost", raw
        )
    refresh.assert_awaited_once()

    raw["ts"] = now_ms + 301_000
    raw["signatures"] = {"beta.localhost": {"ed25519:test": sign_envelope(raw, private)}}
    with pytest.raises(ValueError, match="timestamp"):
        await validated_event_envelope(cast(Any, FakeSession()), settings(), "beta.localhost", raw)
    refresh.assert_awaited_once()


@pytest.mark.asyncio
async def test_outbound_envelope_verification_uses_the_local_key_without_peer_discovery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    private = Ed25519PrivateKey.from_private_bytes(bytes(range(32)))
    raw: dict[str, Any] = {
        "event_id": "kcfe_selfauthority0001",
        "origin": "alpha.localhost",
        "type": "bot.dm.installation-capability",
        "ts": int(datetime.now(UTC).timestamp() * 1000),
        "actor": {"id": "123", "domain": "alpha.localhost"},
        "context": {},
        "content": {},
    }
    raw["signatures"] = {"alpha.localhost": {"ed25519:self": sign_envelope(raw, private)}}

    self_key = AsyncMock(return_value=("ed25519:self", private))
    discover_peer = AsyncMock()
    monkeypatch.setattr("app.federation.security.self_private_key", self_key)
    monkeypatch.setattr("app.federation.security.ensure_peer", discover_peer)

    class NoPeerSession:
        async def get(self, _model: object, _identity: object) -> object:
            raise AssertionError("a current local signature must not query the peer-key cache")

    envelope = await validated_event_envelope(
        cast(Any, NoPeerSession()), settings(), "alpha.localhost", raw
    )

    assert envelope.event_id == raw["event_id"]
    self_key.assert_awaited_once()
    discover_peer.assert_not_awaited()


@pytest.mark.asyncio
async def test_outbound_envelope_verification_refreshes_once_for_a_rotated_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    private = Ed25519PrivateKey.from_private_bytes(bytes(range(32)))
    raw: dict[str, Any] = {
        "event_id": "kcfe_0123456789abcdef",
        "origin": "beta.localhost",
        "type": "guild.message.create",
        "ts": int(datetime.now(UTC).timestamp() * 1000),
        "actor": {"id": "123", "domain": "beta.localhost"},
        "context": {"guild_id": "456", "guild_domain": "beta.localhost", "seq": "1"},
        "content": {},
    }
    raw["signatures"] = {"beta.localhost": {"ed25519:rotated": sign_envelope(raw, private)}}

    class RotatingSession:
        refreshed = False

        async def get(self, _model: object, _identity: object) -> object | None:
            if not self.refreshed:
                return None
            return SimpleNamespace(
                public_key=private.public_key().public_bytes_raw(),
                expired_at=None,
            )

    session = RotatingSession()

    async def refresh_peer(
        _session: object, _settings: Settings, domain: str, *, force: bool = False
    ) -> object:
        assert domain == "beta.localhost"
        assert force
        session.refreshed = True
        return object()

    refresh = AsyncMock(side_effect=refresh_peer)
    monkeypatch.setattr("app.federation.security.ensure_peer", refresh)

    envelope = await validated_event_envelope(cast(Any, session), settings(), "beta.localhost", raw)

    assert envelope.event_id == raw["event_id"]
    refresh.assert_awaited_once()


def test_block_policy_holds_durable_traffic_and_protects_reconciliation() -> None:
    assert federation_policy_holds_event("suspend", "dm.message.create")
    assert federation_policy_holds_event("suspend", "guild.message.create")
    assert not federation_policy_holds_event("silence", "dm.message.create")
    assert federation_policy_holds_event("silence", "guild.message.create")
    assert federation_policy_holds_event(
        "silence",
        "e2ee.room-policy.changed",
        context={"scope": {"type": "guild", "id": "42", "domain": "alpha.localhost"}},
    )
    assert not federation_policy_holds_event(
        "silence",
        "e2ee.room-policy.changed",
        context={"scope": {"type": "group_dm", "id": "42", "domain": "alpha.localhost"}},
    )
    assert federation_policy_holds_event(
        "silence",
        "announcement.crosspost.sync",
        context={"guild_id": "42", "guild_domain": "alpha.localhost"},
    )
    assert {
        "guild.access.revoked",
        "guild.instance_access.revoked",
        "guild.leave.request",
        "guild.media.delete.request",
        "guild.resync.required",
        "relationship.remove",
        "e2ee.device-list.changed",
        "e2ee.room-policy.changed",
        "media.delete",
        "bot.application.runtime.changed",
        "bot.dm.installation-capability",
        "guild.announcement.follow.accepted",
        "guild.announcement.follow.finalized",
        "guild.announcement.follow.rejected",
        "guild.announcement.follow.revoked",
        "guild.announcement.follow.updated",
    } == SECURITY_CRITICAL_GUILD_EVENTS


def test_block_subdomain_coverage_has_a_label_boundary() -> None:
    assert block_covers_domain("example.com", True, "chat.example.com")
    assert block_covers_domain("example.com", False, "example.com")
    assert not block_covers_domain("example.com", False, "chat.example.com")
    assert not block_covers_domain("example.com", True, "notexample.com")


@pytest.mark.asyncio
async def test_expiration_takes_destination_advisories_in_global_order() -> None:
    statements: list[str] = []

    class FakeSession:
        async def scalar(self, statement: object) -> object:
            compiled = cast(Any, statement).compile(compile_kwargs={"literal_binds": True})
            statements.append(str(compiled))
            return None

    await lock_outbox_destinations(
        cast(Any, FakeSession()),
        ["zeta.localhost", "alpha.localhost", "zeta.localhost", "middle.localhost"],
    )

    assert len(statements) == 3
    assert "kaede-outbox:alpha.localhost" in statements[0]
    assert "kaede-outbox:middle.localhost" in statements[1]
    assert "kaede-outbox:zeta.localhost" in statements[2]


def test_silenced_principal_cannot_pull_or_proxy_guild_state() -> None:
    require_guild_federation_access(FederationPrincipal("beta.localhost", "ed25519:test"))
    with pytest.raises(HTTPException) as raised:
        require_guild_federation_access(
            FederationPrincipal("beta.localhost", "ed25519:test", silenced=True)
        )
    assert raised.value.status_code == 403
    assert raised.value.detail == {"code": "KAED_FED_INSTANCE_SILENCED"}


@pytest.mark.asyncio
async def test_federation_policy_fence_uses_the_shared_global_lock() -> None:
    statements: list[str] = []

    class FakeSession:
        async def scalar(self, statement: object) -> object:
            compiled = cast(Any, statement).compile(compile_kwargs={"literal_binds": True})
            statements.append(str(compiled))
            return None

    await lock_block_policy_shared(cast(Any, FakeSession()))

    assert len(statements) == 1
    assert "pg_advisory_xact_lock_shared" in statements[0]
    assert "kaede-instance-blocks" in statements[0]


def test_local_silence_blocks_only_guild_federation_surfaces() -> None:
    assert not silence_blocks_path("/_kaede/v1/users/lookup")
    assert not silence_blocks_path("/_kaede/v1/users/profile")
    assert not silence_blocks_path("/_kaede/v1/applications/123/manifest")
    assert not silence_blocks_path("/_kaede/v1/applications/123/runtime-manifest")
    assert not silence_blocks_path("/_kaede/v1/voice/dm-token")
    assert not silence_blocks_path("/_kaede/v1/channels/123/interactions")
    assert silence_blocks_path("/_kaede/v1/invites/resolve")
    assert silence_blocks_path("/_kaede/v1/guilds/123/snapshot")
    assert silence_blocks_path("/_kaede/v1/guilds/123/events")
    assert silence_blocks_path("/_kaede/v1/guilds/123/proxy")
    assert silence_blocks_path("/_kaede/v1/guilds/123/proxy-pin")
    assert silence_blocks_path("/_kaede/v1/guilds/123/proxy-reaction")
    assert silence_blocks_path("/_kaede/v1/guilds/123/proxy-thread")
    assert silence_blocks_path("/_kaede/v1/guilds/123/join")
    assert silence_blocks_path("/_kaede/v1/guilds/123/pins")
    assert silence_blocks_path("/_kaede/v1/guilds/123/bot-install")
    assert silence_blocks_path("/_kaede/v1/applications/7/guilds/123/commands")
    assert silence_blocks_path("/_kaede/v1/application-directory/search")
    assert silence_blocks_path("/_kaede/v1/voice/token")
    assert silence_blocks_path("/_kaede/v1/voice/state")
    assert silence_blocks_path("/_kaede/v1/channels/123/announcement-follow-create")
    assert not silence_blocks_path("/_kaede/v1/inbox")
    assert not silence_blocks_path("/_kaede/v1/dms/open")


@pytest.mark.asyncio
async def test_local_silence_blocks_contextual_guild_surface_before_discovery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ensure = AsyncMock()
    monkeypatch.setattr("app.federation.client.lock_block_policy_shared", AsyncMock())
    monkeypatch.setattr(
        "app.federation.client.matching_block",
        AsyncMock(return_value=SimpleNamespace(level="silence")),
    )
    monkeypatch.setattr("app.federation.client.ensure_peer", ensure)

    with pytest.raises(FederationNetworkError, match="silenced"):
        await _prepare_signed_request(
            cast(Any, SimpleNamespace()),
            settings(),
            "POST",
            "beta.localhost",
            "/_kaede/v1/typing/publish",
            payload={},
            query=None,
            request_timeout=3,
            hop=1,
            guild_context=True,
        )

    ensure.assert_not_awaited()


@pytest.mark.asyncio
async def test_mixed_inbox_rechecks_silence_for_each_event(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FakeSession:
        async def scalar(self, _statement: object) -> object:
            return None

    policies = AsyncMock(
        side_effect=[
            SimpleNamespace(level="silence"),
            SimpleNamespace(level="silence"),
            SimpleNamespace(level="suspend"),
        ]
    )
    monkeypatch.setattr("app.federation.security.matching_block", policies)
    session = cast(Any, FakeSession())

    assert (
        await federation_event_policy_code(session, "beta.localhost", "guild.message.create")
        == "KAED_FED_INSTANCE_SILENCED"
    )
    assert (
        await federation_event_policy_code(session, "beta.localhost", "dm.message.create") is None
    )
    assert (
        await federation_event_policy_code(session, "beta.localhost", "dm.message.create")
        == "KAED_FED_INSTANCE_SUSPENDED"
    )
    assert policies.await_count == 3


@pytest.mark.asyncio
async def test_inbox_silence_uses_shared_event_guild_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FakeSession:
        async def scalar(self, _statement: object) -> object:
            return None

    monkeypatch.setattr(
        "app.federation.security.matching_block",
        AsyncMock(return_value=SimpleNamespace(level="silence")),
    )
    session = cast(Any, FakeSession())

    assert (
        await federation_event_policy_code(
            session,
            "beta.localhost",
            "e2ee.room-policy.changed",
            event_context={"scope": {"type": "guild"}},
        )
        == "KAED_FED_INSTANCE_SILENCED"
    )
    assert (
        await federation_event_policy_code(
            session,
            "beta.localhost",
            "e2ee.room-policy.changed",
            event_context={"scope": {"type": "group_dm"}},
        )
        is None
    )


@pytest.mark.parametrize(
    "address",
    [
        "127.0.0.1",
        "10.0.0.1",
        "100.64.0.1",
        "100.127.255.254",
        "169.254.169.254",
        "::1",
        "fc00::1",
        "fec0::1",
        "fe80::1",
        "::ffff:127.0.0.1",
        "::ffff:10.0.0.1",
        "::ffff:100.64.0.1",
        "not-an-address",
    ],
)
def test_ssrf_guard_rejects_non_public_addresses(address: str) -> None:
    assert not public_address(address)


@pytest.mark.parametrize(
    "address",
    ["8.8.8.8", "2001:4860:4860::8888", "::ffff:8.8.8.8"],
)
def test_ssrf_guard_accepts_globally_routable_addresses(address: str) -> None:
    assert public_address(address)


@pytest.mark.asyncio
async def test_peer_dns_failure_is_normalized(monkeypatch: pytest.MonkeyPatch) -> None:
    loop = SimpleNamespace(getaddrinfo=AsyncMock(side_effect=socket.gaierror()))
    monkeypatch.setattr("app.federation.network.asyncio.get_running_loop", lambda: loop)

    with pytest.raises(FederationNetworkError, match="DNS resolution"):
        await public_addresses("missing.example")


@pytest.mark.asyncio
async def test_peer_response_is_bounded_while_streaming() -> None:
    chunks_read: list[int] = []

    class Body(httpx.AsyncByteStream):
        async def __aiter__(self):
            for index, chunk in enumerate((b"x" * 8, b"x" * 9, b"must not read")):
                chunks_read.append(index)
                yield chunk

    transport = httpx.MockTransport(lambda _request: httpx.Response(200, stream=Body()))
    async with httpx.AsyncClient(transport=transport) as client:
        with pytest.raises(FederationNetworkError, match="size limit"):
            await bounded_http_request(
                client,
                "GET",
                "https://beta.example/federation",
                max_response_bytes=16,
            )

    assert chunks_read == [0, 1]


@pytest.mark.asyncio
async def test_bounded_peer_response_rejects_compression_before_decoding() -> None:
    encoded = gzip.compress(b'{"snapshot":"ok"}')

    def compressed_response(request: httpx.Request) -> httpx.Response:
        assert request.headers["Accept-Encoding"] == "identity"
        return httpx.Response(200, headers={"Content-Encoding": "gzip"}, content=encoded)

    transport = httpx.MockTransport(compressed_response)
    async with httpx.AsyncClient(transport=transport) as client:
        with pytest.raises(FederationNetworkError, match="encoded response"):
            await bounded_http_request(
                client,
                "GET",
                "https://beta.example/snapshot",
                max_response_bytes=1024,
            )


def test_federation_response_json_uses_strict_protocol_decoding() -> None:
    response = httpx.Response(200, content=b'{"events":[],"cursor":"7"}')

    assert decode_federation_response_json(response) == {"events": [], "cursor": "7"}


@pytest.mark.parametrize(
    "content",
    [
        b'{"event_id":"1","event_id":"2"}',
        b'{"value":NaN}',
        b'{"value":1.5}',
        b'{"value":9007199254740992}',
    ],
)
def test_federation_response_json_rejects_ambiguous_peer_payloads(content: bytes) -> None:
    response = httpx.Response(200, content=content)

    with pytest.raises(FederationNetworkError, match="invalid federation JSON"):
        decode_federation_response_json(response)


def test_federation_response_json_enforces_its_byte_bound() -> None:
    response = httpx.Response(200, content=b"{}")

    with pytest.raises(FederationNetworkError, match="size limit"):
        decode_federation_response_json(response, max_response_bytes=1)


@pytest.mark.asyncio
async def test_cached_federation_request_body_still_enforces_size_limit() -> None:
    request = Request({"type": "http", "method": "POST", "path": "/", "headers": []})
    request._body = b"x" * (1024 * 1024 + 1)

    with pytest.raises(HTTPException) as raised:
        await bounded_request_body(request)
    assert raised.value.status_code == 413


@pytest.mark.asyncio
async def test_unknown_key_refresh_consumes_both_unauthenticated_quotas() -> None:
    source_key = "federation:key-refresh:source:192.0.2.10"
    origin_key = "federation:key-refresh:origin:beta.example"
    seen: list[str] = []
    denied_key: str | None = None

    async def evaluate(_script: str, count: int, key: str, *_args: object) -> list[int]:
        assert count == 1
        seen.append(key)
        return [0, 0] if key == denied_key else [1, 1]

    redis = SimpleNamespace(eval=AsyncMock(side_effect=evaluate))
    assert await admit_unknown_key_refresh(cast(Any, redis), "192.0.2.10", "beta.example")
    assert seen == [source_key, origin_key]
    for denied_key in (source_key, origin_key):
        seen.clear()
        with pytest.raises(HTTPException) as raised:
            await admit_unknown_key_refresh(cast(Any, redis), "192.0.2.10", "beta.example")
        assert raised.value.status_code == 429
        assert seen == ([source_key] if denied_key == source_key else [source_key, origin_key])


@pytest.mark.asyncio
async def test_v2_request_nonce_is_validated_pinned_and_single_use() -> None:
    nonce = "abcdefghijklmnopqrstuv"
    assert federation_request_nonce({"X-Kaede-Version": "2", "X-Kaede-Nonce": nonce}) == nonce
    with pytest.raises(HTTPException) as malformed:
        federation_request_nonce({"X-Kaede-Version": "2", "X-Kaede-Nonce": "short"})
    assert malformed.value.status_code == 400

    peer = cast(Any, SimpleNamespace(capabilities=["request-nonce/1"]))
    with pytest.raises(HTTPException) as downgraded:
        require_pinned_request_nonce(peer, None)
    assert cast(dict[str, object], downgraded.value.detail)["code"] == ("KAED_FED_NONCE_REQUIRED")

    class FakeRedis:
        keys: set[str] = set()

        async def set(self, key: str, value: str, **kwargs: object) -> bool:
            assert key == f"federation:request-nonce:beta.localhost:{nonce}"
            assert value == "1" and kwargs == {"ex": 660, "nx": True}
            if key in self.keys:
                return False
            self.keys.add(key)
            return True

    redis = FakeRedis()
    configured = settings(federation_clock_skew_seconds=300)
    await consume_request_nonce(cast(Any, redis), configured, "beta.localhost", nonce)
    with pytest.raises(HTTPException) as replayed:
        await consume_request_nonce(cast(Any, redis), configured, "beta.localhost", nonce)
    assert replayed.value.status_code == 409
    assert cast(dict[str, object], replayed.value.detail)["code"] == ("KAED_FED_REPLAYED_REQUEST")


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", ["http", "websocket"])
async def test_authenticated_origin_is_limited_before_nonce_allocation(
    monkeypatch: pytest.MonkeyPatch,
    transport: str,
) -> None:
    configured = settings()
    origin = "beta.localhost"
    key_id = "ed25519:transport"
    nonce = "abcdefghijklmnopqrstuv"
    timestamp = int(time.time())
    path = "/_kaede/v1/link" if transport == "websocket" else "/_kaede/v1/test"
    private_key = Ed25519PrivateKey.generate()
    signing_input = SigningInput(
        method="GET",
        request_target=path,
        origin=origin,
        destination=configured.domain,
        timestamp=timestamp,
        content_hash=content_sha256(b""),
        nonce=nonce,
    )
    signature = base64.b64encode(sign_request(signing_input, private_key)).decode("ascii")
    headers = {
        "Authorization": f'Kaede origin="{origin}",key="{key_id}",sig="{signature}"',
        "X-Kaede-Version": "2",
        "X-Kaede-Nonce": nonce,
        "X-Kaede-Timestamp": str(timestamp),
    }
    instance = SimpleNamespace(
        capabilities=[PERMISSION_SCHEMA_CAPABILITY, "request-nonce/1"],
        federation_mode="open",
        last_seen_at=None,
    )
    peer_key = SimpleNamespace(
        public_key=private_key.public_key().public_bytes(
            serialization.Encoding.Raw,
            serialization.PublicFormat.Raw,
        ),
        fetched_at=datetime.now(UTC),
        expired_at=None,
    )

    class FakeSession:
        async def get(self, model: object, _key: object, **_kwargs: object) -> object | None:
            if model is Instance:
                return instance
            if model is PeerKey:
                return peer_key
            return None

        async def commit(self) -> None:
            return None

    async def no_op(*_args: object, **_kwargs: object) -> None:
        return None

    async def no_block(*_args: object, **_kwargs: object) -> None:
        return None

    order: list[str] = []

    async def record_origin_limit(*_args: object, **_kwargs: object) -> None:
        order.append("origin-limit")

    async def record_nonce(*_args: object, **_kwargs: object) -> None:
        order.append("nonce")

    monkeypatch.setattr("app.federation.security.lock_block_policy_shared", no_op)
    monkeypatch.setattr("app.federation.security.matching_block", no_block)
    monkeypatch.setattr("app.federation.security.enforce_federation_source_rate_limit", no_op)
    monkeypatch.setattr("app.federation.security.enforce_origin_rate_limit", record_origin_limit)
    monkeypatch.setattr("app.federation.security.consume_request_nonce", record_nonce)
    monkeypatch.setattr("app.federation.security.federation_client_ip", lambda *_args: "192.0.2.1")
    monkeypatch.setattr(
        "app.federation.security.federation_websocket_client_ip",
        lambda *_args: "192.0.2.1",
    )

    raw_headers = [(name.lower().encode(), value.encode()) for name, value in headers.items()]
    session = cast(Any, FakeSession())
    redis = cast(Any, object())
    if transport == "http":
        request = Request(
            {
                "type": "http",
                "http_version": "1.1",
                "method": "GET",
                "scheme": "https",
                "path": path,
                "raw_path": path.encode(),
                "query_string": b"",
                "headers": raw_headers,
                "client": ("192.0.2.1", 443),
                "server": (configured.domain, 443),
            }
        )
        request._body = b""
        await authenticate_federation(request, session, redis, configured)
    else:

        async def receive() -> dict[str, object]:
            return {"type": "websocket.disconnect"}

        async def send(_message: dict[str, object]) -> None:
            return None

        websocket = WebSocket(
            {
                "type": "websocket",
                "http_version": "1.1",
                "scheme": "wss",
                "path": path,
                "raw_path": path.encode(),
                "query_string": b"",
                "headers": raw_headers,
                "client": ("192.0.2.1", 443),
                "server": (configured.domain, 443),
                "subprotocols": [],
            },
            receive,
            send,
        )
        await authenticate_federation_websocket(websocket, session, redis, configured)

    assert order == ["origin-limit", "nonce"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("raw", "event_limit"),
    [
        ('{"op":"ping"}', False),
        ("{" + '"padding":"x",' * 1000, False),
        ('{"op":"events","id":"1","events":[{}]}', True),
    ],
)
async def test_hot_link_frame_and_event_rate_limits_close_the_socket(
    monkeypatch: pytest.MonkeyPatch,
    raw: str,
    event_limit: bool,
) -> None:
    class FakeSession:
        async def __aenter__(self) -> object:
            return self

        async def __aexit__(self, *_args: object) -> None:
            return None

        async def rollback(self) -> None:
            return None

    class FakeRedis:
        async def eval(self, script: str, _keys: int, *_args: object) -> int:
            assert script == federation_api.LINK_ADMIT_LUA
            return 1

        async def zrem(self, *_args: object) -> None:
            return None

    class FakeWebSocket:
        def __init__(self) -> None:
            self.headers = {"Sec-WebSocket-Protocol": federation_api.FEDERATION_LINK_SUBPROTOCOL}
            self.app = SimpleNamespace(
                state=SimpleNamespace(
                    sessionmaker=lambda: FakeSession(),
                    redis=FakeRedis(),
                    snowflake=object(),
                )
            )
            self.closed: list[int] = []

        async def accept(self, **_kwargs: object) -> None:
            return None

        async def send_json(self, _payload: object) -> None:
            return None

        async def receive_text(self) -> str:
            return raw

        async def close(self, *, code: int) -> None:
            self.closed.append(code)

    parse = Mock(wraps=federation_api.strict_json_loads)
    monkeypatch.setattr(
        federation_api,
        "authenticate_federation_websocket",
        AsyncMock(return_value=FederationPrincipal("beta.localhost", "key")),
    )
    monkeypatch.setattr(federation_api, "get_settings", lambda: settings())
    monkeypatch.setattr(
        federation_api,
        "enforce_federation_link_frame_rate_limit",
        AsyncMock(side_effect=None if event_limit else HTTPException(status_code=429)),
    )
    monkeypatch.setattr(
        federation_api,
        "enforce_origin_event_rate_limit",
        AsyncMock(side_effect=HTTPException(status_code=429)),
    )
    monkeypatch.setattr(federation_api, "strict_json_loads", parse)
    monkeypatch.setattr(federation_api, "heartbeat_federation_link", AsyncMock())
    websocket = FakeWebSocket()

    await federation_api.federation_link(cast(Any, websocket))

    assert websocket.closed == [4429]
    if event_limit:
        parse.assert_called_once_with(raw)
    else:
        parse.assert_not_called()


@pytest.mark.asyncio
async def test_durable_event_key_refresh_is_bounded_and_releases_its_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "app.federation.security.secrets.token_urlsafe", lambda _size: "refresh-owner"
    )
    refreshed = AsyncMock()
    monkeypatch.setattr("app.federation.security.ensure_peer", refreshed)
    released: list[tuple[object, ...]] = []

    class FakeRedis:
        async def exists(self, _key: str) -> int:
            return 0

        async def set(self, _key: str, _value: str, **kwargs: object) -> bool:
            assert (_key, _value, kwargs) in (
                (
                    "federation:key-refresh:lock:beta.localhost",
                    "refresh-owner",
                    {"ex": 30, "nx": True},
                ),
                ("federation:key-refresh:miss:beta.localhost:ed25519:rotated", "1", {"ex": 300}),
            )
            return True

        async def eval(self, _script: str, _keys: int, *args: object) -> list[int]:
            if len(args) == 5:
                return [1, 1]
            released.append(args)
            return [1]

    principal = FederationPrincipal(
        "beta.localhost",
        "ed25519:transport",
        source_ip="192.0.2.10",
    )
    session = cast(Any, object())
    configured = settings()
    assert await refresh_event_signing_keys(
        session,
        cast(Any, FakeRedis()),
        configured,
        principal,
        "ed25519:rotated",
    )
    refreshed.assert_awaited_once_with(session, configured, "beta.localhost", force=True)
    assert released == [("federation:key-refresh:lock:beta.localhost", "refresh-owner")]
    refreshed.side_effect = FederationNetworkError("unavailable")
    assert not await refresh_event_signing_keys(
        session, cast(Any, FakeRedis()), configured, principal, "ed25519:rotated"
    )
    assert released == [("federation:key-refresh:lock:beta.localhost", "refresh-owner")] * 2


@pytest.mark.asyncio
async def test_durable_event_key_refresh_does_not_bypass_missing_source_identity() -> None:
    principal = FederationPrincipal("beta.localhost", "ed25519:transport")
    assert not await refresh_event_signing_keys(
        cast(Any, object()),
        cast(Any, object()),
        settings(),
        principal,
        "ed25519:rotated",
    )


@pytest.mark.asyncio
async def test_source_limit_helper_rejection() -> None:
    class LimitedRedis:
        async def eval(self, _script: str, _keys: int, *_args: object) -> list[int]:
            return [0, 0]

    with pytest.raises(HTTPException) as raised:
        await enforce_federation_source_rate_limit(cast(Any, LimitedRedis()), "192.0.2.10")
    assert raised.value.status_code == 429


@pytest.mark.asyncio
async def test_invite_and_join_routes_have_independent_admission_buckets() -> None:
    seen: list[str] = []

    class FakeRedis:
        async def eval(self, _script: str, _keys: int, key: str, *_args: object) -> list[int]:
            seen.append(key)
            return [1, 0]

    redis = cast(Any, FakeRedis())
    await enforce_federation_route_rate_limit(
        redis, "beta.localhost", "invite-resolve", capacity=30, refill_per_minute=30
    )
    await enforce_federation_route_rate_limit(
        redis, "beta.localhost", "guild-join", capacity=10, refill_per_minute=10
    )
    assert seen == [
        "federation:route:invite-resolve:beta.localhost",
        "federation:route:guild-join:beta.localhost",
    ]


@pytest.mark.asyncio
async def test_federation_event_budget_charges_the_entire_batch() -> None:
    seen: list[object] = []

    class FakeRedis:
        async def eval(self, _script: str, _keys: int, *args: object) -> list[int]:
            seen.extend(args)
            return [1, 175]

    await enforce_origin_event_rate_limit(cast(Any, FakeRedis()), "beta.localhost", 25)
    assert seen[0] == "federation:event-rate:beta.localhost"
    assert seen[-1] == "25"


@pytest.mark.asyncio
async def test_known_offline_destination_queues_without_key_refresh() -> None:
    known = SimpleNamespace(domain="beta.localhost")

    class FakeSession:
        async def get(self, _model: object, key: object) -> object:
            assert key == "beta.localhost"
            return known

    resolved = await ensure_queue_destination(
        cast(Any, FakeSession()),
        settings(),
        "beta.localhost",
        discover_destination=True,
    )
    assert resolved is known


@pytest.mark.asyncio
async def test_blocked_unknown_destination_uses_placeholder_without_discovery() -> None:
    placeholder = SimpleNamespace(domain="blocked.localhost", current_key_id=None, is_self=False)

    class FakeSession:
        lookups = 0

        async def get(self, _model: object, key: object, **_kwargs: object) -> object | None:
            assert key == "blocked.localhost"
            self.lookups += 1
            return None if self.lookups == 1 else placeholder

        async def execute(self, _statement: object) -> object:
            return object()

    resolved = await ensure_queue_destination(
        cast(Any, FakeSession()),
        settings(),
        "blocked.localhost",
        discover_destination=True,
        create_offline_placeholder=True,
    )

    assert resolved is placeholder


@pytest.mark.asyncio
async def test_remote_user_lookup_uses_fresh_cache_without_network() -> None:
    cached = SimpleNamespace(
        id=123,
        origin_domain="beta.localhost",
        username="bob",
        is_local=False,
        updated_at=datetime.now(UTC) - timedelta(seconds=30),
    )

    class FakeSession:
        async def scalar(self, _statement: object) -> object:
            return cached

    class NoRedis:
        async def exists(self, _key: str) -> int:
            raise AssertionError("fresh cached lookups must not touch Redis")

    resolved = await resolve_handle(
        cast(Any, FakeSession()),
        settings(),
        cast(Any, NoRedis()),
        "alpha.localhost:1",
        "bob@beta.localhost",
    )
    assert resolved is cached


@pytest.mark.asyncio
async def test_stale_remote_user_returns_immediately_and_coalesces_refresh(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cached = SimpleNamespace(
        id=123,
        origin_domain="beta.localhost",
        username="bob",
        is_local=False,
        updated_at=datetime.now(UTC) - timedelta(minutes=6),
    )
    queued = AsyncMock(return_value=True)
    monkeypatch.setattr("app.federation.users.enqueue_best_effort", queued)

    class FakeSession:
        async def scalar(self, _statement: object) -> object:
            return cached

    class FakeRedis:
        async def set(self, key: str, value: str, **kwargs: object) -> bool:
            assert key == "federation:user-lookup:refresh:beta.localhost:bob"
            assert value == "1"
            assert kwargs == {"ex": 30, "nx": True}
            return True

    resolved = await resolve_handle(
        cast(Any, FakeSession()),
        settings(),
        cast(Any, FakeRedis()),
        "alpha.localhost:1",
        "bob@beta.localhost",
    )

    assert resolved is cached
    queued.assert_awaited_once()


@pytest.mark.asyncio
async def test_background_profile_refresh_obeys_target_domain_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    request = AsyncMock(side_effect=AssertionError("rate-limited refresh reached the network"))
    monkeypatch.setattr("app.federation.users.signed_request", request)

    class LimitedRedis:
        async def eval(self, _script: str, keys: int, *args: object) -> int:
            assert keys == 1
            assert ":target:beta.localhost:" in str(args[0])
            return 121

    result = await refresh_remote_user(
        cast(Any, object()), settings(), cast(Any, LimitedRedis()), "bob", "beta.localhost"
    )
    assert result is None
    request.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("counts", ([31, 1], [1, 121]))
async def test_remote_user_lookup_has_independent_requester_and_target_limits(
    counts: list[int],
) -> None:
    seen: dict[str, object] = {}

    class FakeSession:
        async def scalar(self, _statement: object) -> None:
            return None

    class LimitedRedis:
        async def exists(self, _key: str) -> int:
            return 0

        async def eval(self, _script: str, keys: int, *args: object) -> list[int]:
            seen["keys"] = keys
            seen["args"] = args
            return counts

    with pytest.raises(HTTPException) as raised:
        await resolve_handle(
            cast(Any, FakeSession()),
            settings(),
            cast(Any, LimitedRedis()),
            "alpha.localhost:1",
            "bob@beta.localhost",
        )
    assert raised.value.status_code == 429
    assert seen["keys"] == 2
    rate_keys = cast(tuple[object, ...], seen["args"])
    assert ":requester:alpha.localhost:1:" in str(rate_keys[0])
    assert ":target:beta.localhost:" in str(rate_keys[1])


@pytest.mark.asyncio
async def test_guild_home_cannot_mutate_a_cached_third_party_profile() -> None:
    cached = SimpleNamespace(
        id=77,
        origin_domain="gamma.localhost",
        username="carol",
        display_name="Authoritative Carol",
        avatar_hash="authoritative-avatar",
        is_local=False,
        profile_resolved=True,
    )

    class FakeSession:
        async def get(self, _model: object, identity: object) -> object:
            assert identity == (77, "gamma.localhost")
            return cached

    delegated = RemoteUserProfile(
        id="77",
        origin_domain="gamma.localhost",
        username="carol",
        display_name="Poisoned by Beta",
        avatar_hash="poisoned-avatar",
    )
    resolved = await resolve_delegated_profile(
        cast(Any, FakeSession()),
        settings(),
        delegated,
        authority_origin="beta.localhost",
    )

    assert resolved is cached
    assert cached.display_name == "Authoritative Carol"
    assert cached.avatar_hash == "authoritative-avatar"


@pytest.mark.asyncio
async def test_guild_snapshot_pagination_uses_a_stable_membership_cursor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    watermark = "2026-07-18T12:00:00+00:00"
    structural = {
        "snapshot_seq": "9",
        "snapshot_generation": "4",
        "member_snapshot_at": watermark,
        "guild": {"id": "10", "origin_domain": "beta.localhost"},
        "roles": [],
        "channels": [],
        "overwrites": [],
    }
    pages = [
        {
            **structural,
            "members": [
                {
                    "user": {
                        "id": "11",
                        "origin_domain": "beta.localhost",
                        "username": "owner",
                    }
                }
            ],
            "member_roles": [],
            "next_member_cursor": {
                "user_domain": "beta.localhost",
                "user_id": "11",
            },
        },
        {
            **structural,
            "members": [
                {
                    "user": {
                        "id": "12",
                        "origin_domain": "gamma.localhost",
                        "username": "carol",
                    }
                }
            ],
            "member_roles": [],
            "next_member_cursor": None,
        },
    ]
    queries: list[dict[str, str]] = []

    async def fake_signed_request(
        _session: object,
        _settings: object,
        _method: str,
        _origin: str,
        _path: str,
        *,
        query: dict[str, str],
        **_kwargs: object,
    ) -> httpx.Response:
        queries.append(query)
        return httpx.Response(200, json=pages[len(queries) - 1])

    monkeypatch.setattr("app.federation.guilds.signed_request", fake_signed_request)
    snapshot = await fetch_guild_snapshot(cast(Any, object()), settings(), "beta.localhost", 10)

    assert [item["user"]["id"] for item in snapshot["members"]] == ["11", "12"]
    assert queries == [
        {},
        {
            "member_after_domain": "beta.localhost",
            "member_after_id": "11",
            "member_snapshot_at": watermark,
            "member_snapshot_seq": "9",
            "member_snapshot_generation": "4",
        },
    ]


@pytest.mark.asyncio
async def test_2001_member_pagination(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A message may advance event sequence without invalidating member paging."""

    watermark = "2026-07-18T12:00:00+00:00"
    profiles = [
        {
            "user": {
                "id": str(10_000 + index),
                "origin_domain": "beta.localhost",
                "username": f"member_{index}",
            }
        }
        for index in range(2_001)
    ]
    structural = {
        # The authority can now have later message events, but every page keeps
        # the original baseline sequence and structural generation.
        "snapshot_seq": "9",
        "snapshot_generation": "4",
        "member_snapshot_at": watermark,
        "guild": {"id": "10", "origin_domain": "beta.localhost"},
        "roles": [],
        "channels": [],
        "overwrites": [],
    }
    pages = []
    for start, stop in ((0, 1000), (1000, 2000), (2000, 2001)):
        page_members = profiles[start:stop]
        pages.append(
            {
                **structural,
                "members": page_members,
                "member_roles": [],
                "next_member_cursor": (
                    {
                        "user_domain": "beta.localhost",
                        "user_id": page_members[-1]["user"]["id"],
                    }
                    if stop < len(profiles)
                    else None
                ),
            }
        )
    queries: list[dict[str, str]] = []

    async def fake_signed_request(
        *_args: object,
        query: dict[str, str],
        **_kwargs: object,
    ) -> httpx.Response:
        queries.append(query)
        return httpx.Response(200, json=pages[len(queries) - 1])

    monkeypatch.setattr("app.federation.guilds.signed_request", fake_signed_request)
    snapshot = await fetch_guild_snapshot(cast(Any, object()), settings(), "beta.localhost", 10)

    assert len(snapshot["members"]) == 2_001
    assert len(queries) == 3
    assert queries[1]["member_snapshot_seq"] == "9"
    assert queries[1]["member_snapshot_generation"] == "4"
    assert queries[2]["member_snapshot_generation"] == "4"


@pytest.mark.asyncio
async def test_snapshot_pagination_rejects_structural_generation_change(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    watermark = "2026-07-18T12:00:00+00:00"
    structural = {
        "snapshot_seq": "9",
        "snapshot_generation": "4",
        "member_snapshot_at": watermark,
        "guild": {"id": "10", "origin_domain": "beta.localhost"},
        "roles": [],
        "channels": [],
        "overwrites": [],
    }
    pages = [
        {
            **structural,
            "members": [
                {
                    "user": {
                        "id": "11",
                        "origin_domain": "beta.localhost",
                        "username": "owner",
                    }
                }
            ],
            "member_roles": [],
            "next_member_cursor": {
                "user_domain": "beta.localhost",
                "user_id": "11",
            },
        },
        {
            **structural,
            "snapshot_generation": "5",
            "members": [],
            "member_roles": [],
            "next_member_cursor": None,
        },
    ]
    calls = 0

    async def fake_signed_request(*_args: object, **_kwargs: object) -> httpx.Response:
        nonlocal calls
        response = httpx.Response(200, json=pages[calls])
        calls += 1
        return response

    monkeypatch.setattr("app.federation.guilds.signed_request", fake_signed_request)
    with pytest.raises(RuntimeError, match="structural generation changed"):
        await fetch_guild_snapshot(cast(Any, object()), settings(), "beta.localhost", 10)


@pytest.mark.asyncio
async def test_snapshot_visibility_for_2001_members_has_bounded_query_count() -> None:
    guild = SimpleNamespace(
        id=10,
        origin_domain="alpha.localhost",
        owner_id=1,
        owner_domain="beta.localhost",
    )
    role = SimpleNamespace(
        id=10,
        origin_domain="alpha.localhost",
        permissions=int(1 << 10),  # VIEW_CHANNEL
    )
    channel = SimpleNamespace(
        id=20,
        origin_domain="alpha.localhost",
        type=0,
        parent_id=None,
        parent_domain=None,
        permissions_synced=False,
    )
    members = [
        SimpleNamespace(
            user_id=index + 1,
            user_domain="beta.localhost",
            timeout_indefinite=False,
            timeout_until=None,
        )
        for index in range(2_001)
    ]

    class BulkSession:
        def __init__(self) -> None:
            self.calls = 0

        async def execute(self, _statement: object) -> object:
            self.calls += 1
            return SimpleNamespace(all=lambda: [(member, "human", None) for member in members])

        async def scalars(self, _statement: object) -> list[object]:
            self.calls += 1
            return []

    session = BulkSession()
    visible = await visible_guild_channels_for_origin(
        cast(Any, session),
        cast(Any, guild),
        "beta.localhost",
        loaded_roles=[cast(Any, role)],
        loaded_channels=[cast(Any, channel)],
    )

    assert visible == [channel]
    assert 0 < session.calls <= 3


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("account_type", "member_of_private", "expected"),
    [
        ("human", False, {20}),
        ("human", True, {20, 21}),
        ("bot", True, set()),
    ],
)
async def test_snapshot_thread_visibility_uses_parent_membership_and_bot_grants(
    account_type, member_of_private, expected
):
    domain, peer = "alpha.localhost", "beta.localhost"
    guild = SimpleNamespace(id=10, origin_domain=domain, owner_id=99, owner_domain=domain)
    role = SimpleNamespace(id=10, origin_domain=domain, permissions=1 << 10)

    def channel(id, typ, parent=None):
        return SimpleNamespace(
            id=id,
            origin_domain=domain,
            type=typ,
            parent_id=parent,
            parent_domain=domain if parent else None,
            permissions_synced=False,
            guild_id=10,
            guild_domain=domain,
            unavailable=False,
        )

    channels = [channel(20, 0), channel(21, 12, 20), channel(22, 0), channel(23, 11, 22)]
    member = SimpleNamespace(
        user_id=1, user_domain=peer, timeout_indefinite=False, timeout_until=None
    )
    overwrite = SimpleNamespace(
        channel_id=22,
        channel_domain=domain,
        target_id=10,
        target_domain=domain,
        target_type="role",
        allow=0,
        deny=1 << 10,
    )
    rows = [[], [overwrite]]
    if account_type == "bot":
        rows.append([SimpleNamespace(bot_user_id=1, channel_restrictions=["999"])])
    rows.append([SimpleNamespace(thread_id=21, user_id=1)] if member_of_private else [])
    session = SimpleNamespace(
        execute=AsyncMock(return_value=SimpleNamespace(all=lambda: [(member, account_type, None)])),
        scalars=AsyncMock(side_effect=rows),
    )
    visible = await visible_guild_channels_for_origin(
        cast(Any, session),
        cast(Any, guild),
        peer,
        loaded_channels=cast(Any, channels),
        loaded_roles=cast(Any, [role]),
    )
    assert {item.id for item in visible} == expected


@pytest.mark.asyncio
async def test_successful_gap_fill_restores_a_policy_staled_replica(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    guild = SimpleNamespace(
        id=10,
        origin_domain="beta.localhost",
        last_event_seq=5,
        sync_status="stale",
        unavailable=True,
    )

    async def fake_signed_request(*_args: object, **_kwargs: object) -> httpx.Response:
        return httpx.Response(200, json={"events": [], "latest_seq": "5"})

    monkeypatch.setattr("app.federation.guilds.signed_request", fake_signed_request)
    monkeypatch.setattr(
        "app.federation.guilds.admit_replica_storage",
        AsyncMock(),
    )
    monkeypatch.setattr("app.federation.guilds.lock_terminal_room", AsyncMock())

    async def get_model(model: object, _key: object, **_kwargs: object) -> object | None:
        return None if getattr(model, "__name__", "") == "TerminalRoomDeletion" else guild

    session = SimpleNamespace(get=get_model, commit=AsyncMock())

    assert await synchronize_guild(cast(Any, session), settings(), cast(Any, guild)) == []
    assert guild.sync_status == "ready"
    assert not guild.unavailable


@pytest.mark.asyncio
async def test_oversized_gap_page_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    guild = SimpleNamespace(
        id=10,
        origin_domain="beta.localhost",
        last_event_seq=5,
        sync_status="stale",
        sync_error_code=None,
        sync_error=None,
        unavailable=False,
    )

    async def get_model(model: object, _key: object, **_kwargs: object) -> object | None:
        return None if getattr(model, "__name__", "") == "TerminalRoomDeletion" else guild

    session = SimpleNamespace(rollback=AsyncMock(), get=get_model, commit=AsyncMock())
    response = httpx.Response(
        200,
        json={"events": [{}] * 1_001, "latest_seq": "1006"},
    )
    fetch_snapshot = AsyncMock(return_value={"snapshot_seq": "1006"})
    apply_snapshot = AsyncMock()
    monkeypatch.setattr(
        "app.federation.guilds.signed_request",
        AsyncMock(return_value=response),
    )
    monkeypatch.setattr("app.federation.guilds.fetch_guild_snapshot", fetch_snapshot)
    monkeypatch.setattr("app.federation.guilds.apply_guild_snapshot", apply_snapshot)
    monkeypatch.setattr("app.federation.guilds.lock_terminal_room", AsyncMock())

    assert await synchronize_guild(cast(Any, session), settings(), cast(Any, guild)) == []

    session.rollback.assert_awaited_once()
    session.commit.assert_awaited_once()
    fetch_snapshot.assert_awaited_once()
    apply_snapshot.assert_awaited_once()
    assert guild.sync_status == "failed"
    assert guild.unavailable is True


@pytest.mark.asyncio
async def test_peer_override_is_development_only() -> None:
    assert await peer_base_url(settings(), "BETA.LOCALHOST.") == "http://beta-api:8000"
    with pytest.raises(ValidationError, match="peer_overrides"):
        settings(
            environment="production",
            domain="alpha.example",
            app_url="https://alpha.example",
            email_backend="smtp",
            smtp_url="smtps://mail.alpha.example",
            proxy_secret="x" * 32,
            federation_peer_overrides={"beta.example": "https://internal.invalid"},
        )


def test_outbox_backoff_uses_normative_steps(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("app.federation.delivery._JITTER.uniform", lambda _low, _high: 1.0)
    assert [retry_delay(index + 1).total_seconds() for index in range(8)] == [
        5,
        30,
        120,
        600,
        1800,
        3600,
        3600,
        3600,
    ]


@pytest.mark.asyncio
async def test_dm_delivery_update_uses_composite_message_identity() -> None:
    published: dict[str, Any] = {}

    class FakeRedis:
        async def eval(self, _script: str, _keys: int, *args: object) -> list[object]:
            event = json.loads(str(args[-1]))
            published.update(event)
            return [1, json.dumps(event)]

    event = SimpleNamespace(
        event_type="dm.message.create",
        envelope={
            "actor": {"id": "123", "domain": "alpha.localhost"},
            "content": {
                "message": {
                    "id": "456",
                    "origin_domain": "alpha.localhost",
                    "channel_id": "789",
                    "channel_domain": "alpha.localhost",
                }
            },
        },
    )
    await publish_dm_delivery_update(
        cast(Any, FakeRedis()),
        settings(),
        cast(Any, event),
        "beta.localhost",
        "delivered",
        None,
    )
    assert published["t"] == "MESSAGE_DELIVERY_UPDATE"
    assert published["d"]["message_id"] == "456"
    assert published["d"]["message_domain"] == "alpha.localhost"
    assert "MESSAGE_DELIVERY_UPDATE" in EVENT_NAMES
    assert "DM_OPEN_REJECTED" in EVENT_NAMES


def test_dm_open_requires_two_distinct_federated_identities() -> None:
    participant = {
        "id": "123",
        "origin_domain": normalize_domain("alpha.localhost"),
        "username": "alice",
    }
    with pytest.raises(ValidationError):
        DMOpenFederationRequest(participants=[participant, participant])


def test_federation_profiles_enforce_database_ids_and_domain_syntax() -> None:
    with pytest.raises(ValidationError):
        RemoteUserProfile(id=str(1 << 63), origin_domain="alpha.localhost", username="alice")
    with pytest.raises(ValidationError):
        RemoteUserProfile(id=1, origin_domain="alpha.localhost", username="alice")  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        RemoteUserProfile(id="01", origin_domain="alpha.localhost", username="alice")
    with pytest.raises((ValidationError, FederationNetworkError)):
        RemoteUserProfile(id="1", origin_domain="bad/.localhost", username="alice")
    with pytest.raises(FederationNetworkError):
        normalize_domain("bad/.localhost")


@pytest.mark.asyncio
async def test_exact_profile_endpoint_signs_the_requested_local_composite_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    configured = settings(domain="alpha.localhost")
    user = User(
        id=42,
        origin_domain="alpha.localhost",
        username="alice",
        is_local=True,
        profile_resolved=True,
    )
    session = SimpleNamespace(get=AsyncMock(return_value=user))
    redis = SimpleNamespace()
    rate_limit = AsyncMock()
    envelope = AsyncMock(return_value={"origin": "alpha.localhost", "type": "user.profile"})
    monkeypatch.setattr(federation_api, "enforce_federation_route_rate_limit", rate_limit)
    monkeypatch.setattr(federation_api, "build_envelope", envelope)

    result = await federation_user_profile_by_ref(
        user_id=42,
        user_domain="alpha.localhost",
        principal=FederationPrincipal("beta.localhost", "ed25519:test", silenced=True),
        session=cast(Any, session),
        redis=cast(Any, redis),
        settings=configured,
    )

    assert result["type"] == "user.profile"
    content = envelope.await_args.args[4]
    assert content["subject"] == {"id": "42", "origin_domain": "alpha.localhost"}
    assert content["profile"]["id"] == "42"
    assert content["profile"]["origin_domain"] == "alpha.localhost"
    rate_limit.assert_awaited_once()


@pytest.mark.asyncio
async def test_exact_profile_endpoint_does_not_answer_for_another_home() -> None:
    with pytest.raises(HTTPException) as error:
        await federation_user_profile_by_ref(
            user_id=42,
            user_domain="remote.example",
            principal=FederationPrincipal("beta.localhost", "ed25519:test"),
            session=cast(Any, SimpleNamespace()),
            redis=cast(Any, SimpleNamespace()),
            settings=settings(domain="alpha.localhost"),
        )
    assert error.value.status_code == 404


def test_guild_snapshot_rejects_cross_origin_entity_injection() -> None:
    snapshot: dict[str, Any] = {
        "snapshot_seq": "0",
        "guild": {
            "id": "10",
            "origin_domain": "beta.localhost",
            "name": "Paper Lantern",
            "owner_id": "11",
            "owner_domain": "beta.localhost",
            "permission_generation": "1",
            "version": "2026-07-17T00:00:00+00:00",
        },
        "roles": [
            {
                "id": "10",
                "origin_domain": "beta.localhost",
                "name": "@everyone",
                "color": 0,
                "permissions": "0",
                "position": 0,
                "hoist": False,
                "mentionable": False,
                "version": "2026-07-17T00:00:01+00:00",
            }
        ],
        "channels": [
            {
                "id": "12",
                "origin_domain": "beta.localhost",
                "type": 0,
                "name": "general",
                "topic": None,
                "position": 0,
                "parent_id": None,
                "parent_domain": None,
                "rate_limit_per_user": 0,
                "created_floor_id": "12",
                "version": "2026-07-17T00:00:02+00:00",
            }
        ],
        "members": [
            {
                "user": {
                    "id": "11",
                    "origin_domain": "beta.localhost",
                    "username": "owner",
                },
                "nickname": None,
                "joined_at": "2026-07-17T00:00:00+00:00",
                "timeout_until": None,
                "member_version": "1",
            }
        ],
        "member_roles": [],
        "overwrites": [],
        "emojis": [
            {
                "id": "13",
                "origin_domain": "beta.localhost",
                "guild_id": "10",
                "guild_domain": "beta.localhost",
                "name": "lantern",
                "animated": False,
                "media_hash": "a" * 64,
                "version": "2026-07-17T00:00:03+00:00",
            }
        ],
        "stickers": [
            {
                "id": "14",
                "origin_domain": "beta.localhost",
                "guild_id": "10",
                "guild_domain": "beta.localhost",
                "name": "paper",
                "description": None,
                "animated": False,
                "media_hash": "b" * 64,
                "version": "2026-07-17T00:00:04+00:00",
            }
        ],
    }
    validate_guild_snapshot(snapshot, expected_origin="beta.localhost", expected_guild_id=10)
    snapshot["emojis"][0]["denied_roles"] = ["10@beta.localhost"]
    validate_guild_snapshot(snapshot, expected_origin="beta.localhost", expected_guild_id=10)
    for invalid in ("10@evil.example", "99@beta.localhost"):
        malformed = deepcopy(snapshot)
        malformed["emojis"][0]["denied_roles"] = [invalid]
        with pytest.raises(ValueError, match="emoji role"):
            validate_guild_snapshot(
                malformed, expected_origin="beta.localhost", expected_guild_id=10
            )
    for collection, index in (
        ("guild", None),
        ("roles", 0),
        ("channels", 0),
        ("emojis", 0),
        ("stickers", 0),
    ):
        malformed = deepcopy(snapshot)
        resource = malformed[collection] if index is None else malformed[collection][index]
        resource["version"] = "2026-07-17T00:00:00"
        with pytest.raises(ValueError, match="version timestamp lacks a timezone"):
            validate_guild_snapshot(
                malformed,
                expected_origin="beta.localhost",
                expected_guild_id=10,
            )
    snapshot["roles"][0]["icon_hash"] = "b" * 64
    validate_guild_snapshot(snapshot, expected_origin="beta.localhost", expected_guild_id=10)
    snapshot["roles"][0]["icon_hash"] = "not-a-digest"
    with pytest.raises(ValueError, match="role icon hash"):
        validate_guild_snapshot(snapshot, expected_origin="beta.localhost", expected_guild_id=10)
    snapshot["roles"][0]["icon_hash"] = None
    with pytest.raises(ValueError, match="joining local member"):
        validate_guild_snapshot(
            snapshot,
            expected_origin="beta.localhost",
            expected_guild_id=10,
            required_member=(42, "alpha.localhost"),
        )
    snapshot["members"].append(
        {
            "user": {
                "id": "42",
                "origin_domain": "alpha.localhost",
                "username": "alice",
            },
            "nickname": None,
            "joined_at": "2026-07-17T00:00:00+00:00",
            "timeout_until": None,
            "voice_flags": 0,
            "member_version": "1",
        }
    )
    validate_guild_snapshot(
        snapshot,
        expected_origin="beta.localhost",
        expected_guild_id=10,
        required_member=(42, "alpha.localhost"),
    )
    snapshot["channels"][0]["origin_domain"] = "evil.example"
    with pytest.raises(ValueError, match="channel identity"):
        validate_guild_snapshot(snapshot, expected_origin="beta.localhost", expected_guild_id=10)


def test_snapshot_channels_are_applied_parent_first() -> None:
    channels = [
        {
            "id": "30",
            "origin_domain": "beta.localhost",
            "parent_id": "20",
            "parent_domain": "beta.localhost",
        },
        {
            "id": "20",
            "origin_domain": "beta.localhost",
            "parent_id": "10",
            "parent_domain": "beta.localhost",
        },
        {
            "id": "10",
            "origin_domain": "beta.localhost",
            "parent_id": None,
            "parent_domain": None,
        },
    ]

    ordered = _snapshot_channels_parent_first(channels)

    assert [channel["id"] for channel in ordered] == ["10", "20", "30"]


def test_guild_snapshot_rejects_invalid_custom_emoji_identity() -> None:
    snapshot: dict[str, Any] = {
        "snapshot_seq": "0",
        "guild": {
            "id": "10",
            "origin_domain": "beta.localhost",
            "name": "Paper Lantern",
            "owner_id": "11",
            "owner_domain": "beta.localhost",
            "permission_generation": "1",
        },
        "roles": [],
        "channels": [],
        "members": [
            {
                "user": {
                    "id": "11",
                    "origin_domain": "beta.localhost",
                    "username": "owner",
                },
                "nickname": None,
                "joined_at": "2026-07-17T00:00:00+00:00",
                "timeout_until": None,
                "voice_flags": 0,
                "member_version": "1",
            }
        ],
        "member_roles": [],
        "overwrites": [],
        "emojis": [
            {
                "id": "13",
                "origin_domain": "evil.example",
                "guild_id": "10",
                "guild_domain": "beta.localhost",
                "name": "lantern",
                "animated": False,
                "media_hash": "a" * 64,
            }
        ],
    }
    with pytest.raises(ValueError, match="emoji identity"):
        validate_guild_snapshot(snapshot, expected_origin="beta.localhost", expected_guild_id=10)


def test_guild_snapshot_flattens_child_of_hidden_category() -> None:
    resource_version = datetime(2026, 7, 18, 10, 30, tzinfo=UTC)
    guild = SimpleNamespace(
        onboarding={},
        id=10,
        origin_domain="beta.localhost",
        next_event_seq=2,
        welcome_enabled=False,
        system_channel_id=12,
        name="Paper Lantern",
        description=None,
        icon_hash=None,
        banner_hash=None,
        owner_id=11,
        owner_domain="beta.localhost",
        permission_generation=1,
        federated_history_policy="disabled",
        history_policy_generation=1,
        updated_at=resource_version,
    )
    visible_child = SimpleNamespace(
        id=12,
        origin_domain="beta.localhost",
        type=0,
        name="visible-child",
        topic=None,
        position=0,
        parent_id=13,
        parent_domain="beta.localhost",
        rate_limit_per_user=0,
        bitrate=None,
        user_limit=None,
        rtc_region=None,
        video_quality_mode=None,
        voice_status=None,
        federated_history_policy="inherit",
        created_floor_id=12,
        permissions_synced=False,
        flags=0,
        owner_id=None,
        owner_domain=None,
        archived=False,
        locked=False,
        invitable=True,
        auto_archive_duration=None,
        archive_timestamp=None,
        last_activity_at=None,
        message_count=0,
        total_message_sent=0,
        member_count=0,
        starter_message_id=None,
        starter_message_domain=None,
        last_thread_id=None,
        last_thread_domain=None,
        default_auto_archive_duration=None,
        default_thread_rate_limit_per_user=None,
        available_tags=[],
        applied_tag_ids=[],
        default_reaction_emoji=None,
        default_sort_order=None,
        default_forum_layout=None,
        e2ee_required=False,
        encryption_mode="plaintext",
        created_at=datetime(2026, 7, 18, 11, 0, tzinfo=UTC),
        updated_at=resource_version,
    )
    role = SimpleNamespace(
        id=10,
        origin_domain="beta.localhost",
        name="@everyone",
        icon_hash=None,
        color=0,
        permissions=0,
        position=0,
        hoist=False,
        mentionable=False,
        managed=False,
        updated_at=resource_version,
    )
    emoji = SimpleNamespace(
        id=14,
        origin_domain="beta.localhost",
        guild_id=10,
        guild_domain="beta.localhost",
        name="lantern",
        animated=False,
        available=True,
        media_hash="a" * 64,
        updated_at=resource_version,
    )
    sticker = SimpleNamespace(
        id=15,
        origin_domain="beta.localhost",
        guild_id=10,
        guild_domain="beta.localhost",
        name="paper",
        description=None,
        animated=False,
        media_hash="b" * 64,
        updated_at=resource_version,
    )

    snapshot_at = datetime(2026, 7, 18, 12, 0, tzinfo=UTC)
    payload = guild_snapshot_payload(
        cast(Any, guild),
        [cast(Any, role)],
        [cast(Any, visible_child)],
        [],
        [],
        [],
        emojis=[cast(Any, emoji)],
        emoji_roles={(emoji.id, emoji.origin_domain): ([], ["10@beta.localhost"])},
        stickers=[cast(Any, sticker)],
        member_snapshot_at=snapshot_at,
        next_member_cursor=("gamma.localhost", 77),
    )

    assert payload["guild"]["welcome_enabled"] is False
    assert payload["guild"]["system_channel_id"] == "12"
    assert payload["channels"][0]["parent_id"] is None
    assert payload["channels"][0]["parent_domain"] is None
    assert payload["member_snapshot_at"] == snapshot_at.isoformat()
    assert payload["guild"]["version"] == resource_version.isoformat()
    assert payload["roles"][0]["version"] == resource_version.isoformat()
    assert payload["roles"][0]["managed"] is False
    assert payload["channels"][0]["version"] == resource_version.isoformat()
    assert payload["emojis"][0]["version"] == resource_version.isoformat()
    assert payload["emojis"][0]["denied_roles"] == ["10@beta.localhost"]
    assert payload["stickers"][0]["version"] == resource_version.isoformat()
    assert payload["next_member_cursor"] == {
        "user_domain": "gamma.localhost",
        "user_id": "77",
    }


def test_guild_snapshot_does_not_export_private_moderation_state() -> None:
    guild = SimpleNamespace(
        onboarding={},
        id=10,
        origin_domain="alpha.localhost",
        next_event_seq=2,
        welcome_enabled=False,
        system_channel_id=88,
        name="Private moderation",
        description=None,
        icon_hash=None,
        banner_hash=None,
        owner_id=11,
        owner_domain="alpha.localhost",
        permission_generation=1,
        federated_history_policy="disabled",
        history_policy_generation=1,
        updated_at=datetime(2026, 7, 18, 11, 30, tzinfo=UTC),
    )
    member = SimpleNamespace(
        onboarding_state={},
        user_id=11,
        user_domain="alpha.localhost",
        nickname=None,
        joined_at=datetime(2026, 7, 18, tzinfo=UTC),
        temporary=False,
        timeout_until=datetime(2026, 7, 19, tzinfo=UTC),
        timeout_indefinite=False,
        timeout_reason="private moderator note",
        voice_flags=3,
        member_version=2,
    )
    user = SimpleNamespace(
        id=11,
        origin_domain="alpha.localhost",
        username="alice",
        account_type="bot",
        display_name="Alice Bot",
        avatar_hash="a" * 64,
        banner_hash="b" * 64,
        bio="Automates snapshot checks",
        custom_status="Testing federation",
        profile_version=7,
        e2ee_device_generation=9,
    )

    payload = guild_snapshot_payload(
        cast(Any, guild),
        [],
        [],
        [(cast(Any, member), cast(Any, user))],
        [],
        [],
        member_snapshot_at=datetime(2026, 7, 18, 12, 0, tzinfo=UTC),
    )

    assert payload["guild"]["system_channel_id"] is None
    projected_member = payload["members"][0]
    assert "timeout_reason" not in projected_member
    assert "voice_flags" not in projected_member
    projected_profile = RemoteUserProfile.model_validate(projected_member["user"])
    assert projected_profile.account_type == "bot"
    assert projected_profile.profile_version == 7
    assert projected_profile.e2ee_device_generation == 9
    assert projected_profile.banner_hash == "b" * 64
    assert projected_profile.bio == "Automates snapshot checks"
    assert projected_profile.custom_status == "Testing federation"
    assert type(projected_member["user"]["profile_version"]) is int
    assert type(projected_member["user"]["e2ee_device_generation"]) is int


async def test_locked_outbox_head_cannot_be_overtaken(postgres_schema, monkeypatch):
    import asyncio
    from uuid import uuid4

    from sqlalchemy import select
    from sqlalchemy.ext.asyncio import async_sessionmaker
    from sqlalchemy.schema import CreateSchema, DropSchema

    from app.db.models import InstanceBlock

    # Two independent PostgreSQL transactions must see the same ordered queue.
    schema = f"outbox_{uuid4().hex}"
    engine = postgres_schema.engine.execution_options(schema_translate_map={None: schema})
    async with engine.begin() as conn:
        await conn.execute(CreateSchema(schema))
        for model in (Instance, InstanceBlock, FederationEvent, FederationOutbox):
            await conn.run_sync(model.__table__.create)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    origin, peer = "alpha.localhost", "beta.localhost"
    events = [{"type": "dm.message.create", "event_id": key} for key in ("first", "next")]
    send = AsyncMock(
        return_value={
            "results": [{"event_id": event["event_id"], "status": "accepted"} for event in events]
        }
    )
    monkeypatch.setattr(federation_delivery, "send_link_batch", send)
    try:
        async with sessions.begin() as db:
            db.add_all([Instance(domain=origin), Instance(domain=peer)])
            await db.flush()
            for index, event in enumerate(events, 1):
                db.add(
                    FederationEvent(
                        origin_domain=origin,
                        event_id=event["event_id"],
                        event_type=event["type"],
                        envelope=event,
                    )
                )
                await db.flush()
                db.add(
                    FederationOutbox(
                        id=index,
                        destination=peer,
                        event_origin_domain=origin,
                        event_id=event["event_id"],
                    )
                )
        async with sessions.begin() as other:
            await other.scalar(
                select(FederationOutbox).where(FederationOutbox.id == 1).with_for_update()
            )
            async with asyncio.timeout(3):
                assert await drain_destination(sessions, settings(), peer) == 0
            send.assert_not_awaited()
        assert await drain_destination(sessions, settings(), peer) == 2
        assert send.await_args.args[-1] == events
    finally:
        async with engine.begin() as conn:
            await conn.execute(DropSchema(schema, cascade=True))
