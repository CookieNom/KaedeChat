from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from starlette.datastructures import Headers

import app.gateway as gateway
from app.auth.tokens import AccessGrant, AccessTokenStore
from app.chat.events import (
    PUBLISH_EPHEMERAL_SCRIPT,
    PUBLISH_PRESENCE_SCRIPT,
    publish_ephemeral,
)
from app.core.permissions import Permission
from app.db.models import Channel, Guild, User


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("preferences", "expected"),
    [
        ({"presence_control": {"base_status": "dnd"}}, "dnd"),
        ({"presence_preference": "dnd"}, "online"),
    ],
)
async def test_gateway_presence_respects_managed_settings_and_legacy_commands(
    monkeypatch, preferences, expected
):
    session = AsyncMock()
    session.__aenter__.return_value = session
    session.scalar.return_value = preferences
    redis = AsyncMock()
    redis.get.return_value = None
    user = User(id=7, origin_domain="home.test", username="viewer")
    broadcast = AsyncMock(return_value=(expected, 2))
    monkeypatch.setattr(gateway, "broadcast_presence_preference", broadcast)
    monkeypatch.setattr(gateway, "schedule_presence_fanout", lambda *_: None)
    await gateway.publish_gateway_presence(lambda: session, redis, user, [], "online")
    assert broadcast.await_args.args[2] == expected
    state = broadcast.await_args.kwargs["presence_state"]
    assert (state["suppress_notifications"] if state else False) == (expected == "dnd")


@pytest.mark.asyncio
@pytest.mark.parametrize("peer_delivered", [True, False])
@pytest.mark.parametrize("shared_guild", [True, False])
async def test_presence_reaper_notifies_private_peers_before_finalizing(
    monkeypatch: pytest.MonkeyPatch, peer_delivered: bool, shared_guild: bool
) -> None:
    redis = AsyncMock()
    redis.zrangebyscore.return_value = ["remote.test:7"]
    session = AsyncMock()
    session.__aenter__.return_value = session
    session.scalars.side_effect = [
        [Guild(id=42, origin_domain="alpha.test")] if shared_guild else [],
        [8, 9],
    ]
    session.get.return_value = None
    monkeypatch.setattr(gateway, "settings", SimpleNamespace(domain="alpha.test"))
    monkeypatch.setattr(gateway.time, "time", lambda: 1090.0)
    monkeypatch.setattr(gateway, "renew_reaper_lease", AsyncMock(return_value=True))
    claim = AsyncMock(return_value=2)
    finalize = AsyncMock(return_value=True)
    release = AsyncMock()
    publish = AsyncMock(side_effect=([True] if shared_guild else []) + [peer_delivered, True])
    monkeypatch.setattr(gateway, "claim_expired_presence", claim)
    monkeypatch.setattr(gateway, "finalize_expired_presence", finalize)
    monkeypatch.setattr(gateway, "release_reaper_lease", release)
    monkeypatch.setattr(gateway, "publish_presence", publish)
    monkeypatch.setattr(gateway.asyncio, "sleep", AsyncMock(side_effect=asyncio.CancelledError))

    with pytest.raises(asyncio.CancelledError):
        await gateway.presence_reaper(redis, lambda: session)  # type: ignore[arg-type]

    claim.assert_awaited_once_with(redis, "remote.test:7", 1090)
    assert [call.args[1] for call in publish.await_args_list] == (
        (["guild:alpha.test:42"] if shared_guild else [])
        + ["user:alpha.test:8", "user:alpha.test:9"]
    )
    for call in publish.await_args_list:
        assert call.args[2] == {
            "user_id": "7",
            "user_domain": "remote.test",
            "status": "offline",
            "activities": [],
            "since": None,
            "afk": False,
            "client_status": {},
        }
        assert call.kwargs == {"user_domain": "remote.test", "user_id": 7, "generation": 2}
    if peer_delivered:
        finalize.assert_awaited_once_with(redis, "remote.test:7", 2, 1090)
    else:
        finalize.assert_not_awaited()
    release.assert_awaited_once()


class LimiterRedis:
    def __init__(self) -> None:
        self.counts: dict[str, int] = {}

    async def eval(self, script: str, numkeys: int, *args: str) -> list[int]:
        assert script == gateway.IDENTIFY_LIMIT_SCRIPT
        assert numkeys == 3
        (
            client_key,
            global_key,
            _ready_key,
            _client_rate,
            client_burst,
            _global_rate,
            global_burst,
        ) = args
        if self.counts.get(client_key, 0) >= int(client_burst):
            return [0, 200, max(0, int(global_burst) - self.counts.get(global_key, 0))]
        if self.counts.get(global_key, 0) >= int(global_burst):
            return [0, 10, 0]
        self.counts[client_key] = self.counts.get(client_key, 0) + 1
        self.counts[global_key] = self.counts.get(global_key, 0) + 1
        return [1, 0, int(global_burst) - self.counts[global_key]]


@pytest.mark.asyncio
async def test_private_interaction_replay_rechecks_expiry_at_send_boundary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime.now(UTC)
    valid = {
        "t": "INTERACTION_RESPONSE_CREATE",
        "d": {"expires_at": (now + timedelta(minutes=1)).isoformat()},
        "ephemeral": True,
    }
    expired = {
        "t": "INTERACTION_RESPONSE_UPDATE",
        "d": {"expires_at": (now - timedelta(seconds=1)).isoformat()},
        "ephemeral": True,
    }
    monkeypatch.setattr(
        gateway,
        "interaction_response_replay_events",
        AsyncMock(return_value=[valid, expired]),
    )

    class SessionContext:
        async def __aenter__(self) -> SimpleNamespace:
            return SimpleNamespace()

        async def __aexit__(self, *_args: object) -> None:
            return None

    websocket = SimpleNamespace(send_json=AsyncMock())
    sequence, delivered = await gateway.replay_private_interaction_responses(
        websocket,
        lambda: SessionContext(),  # type: ignore[arg-type]
        SimpleNamespace(id=30, origin_domain="home.example"),
        7,
    )

    assert (sequence, delivered) == (8, 1)
    websocket.send_json.assert_awaited_once_with(
        {
            "op": gateway.GatewayOp.DISPATCH,
            "t": "INTERACTION_RESPONSE_CREATE",
            "d": valid["d"],
            "s": 8,
        }
    )


@pytest.mark.asyncio
async def test_ready_history_status_projection_is_user_scoped_and_safe() -> None:
    class StatusRedis:
        def __init__(self) -> None:
            self.removed_fields: tuple[object, ...] = ()

        async def hgetall(self, key: str) -> dict[bytes, bytes]:
            assert key == gateway.history_status_key("alpha.test", 7)
            # The accessible record deliberately follows more than the old
            # projection cap's worth of stale records. READY must still expose
            # its warning and clean the stale projection entries.
            records = {
                f"{100 + index}@left-{index}.test".encode(): (
                    b'{"status":"failed","code":"not accessible"}'
                )
                for index in range(40)
            }
            records[b"42@remote.test"] = json.dumps(
                {
                    "guild_id": "42",
                    "guild_domain": "remote.test",
                    "status": "retrying",
                    "code": "KAED_FED_HISTORY_CAPACITY",
                    "retry_after_ms": 60_000,
                }
            ).encode()
            records[b"broken"] = b"not-json"
            return records

        async def hdel(self, key: str, *fields: object) -> int:
            assert key == gateway.history_status_key("alpha.test", 7)
            self.removed_fields = fields
            return len(fields)

    user = User(
        id=7,
        origin_domain="alpha.test",
        is_local=True,
        username="maple",
        email="maple@example.com",
        password_hash="hash",
    )
    redis = StatusRedis()
    statuses = await gateway.guild_history_sync_statuses(
        redis,  # type: ignore[arg-type]
        user,
        [SimpleNamespace(id=42, origin_domain="remote.test")],  # type: ignore[list-item]
    )

    assert statuses == {
        (42, "remote.test"): {
            "history_sync_status": "retrying",
            "history_sync_error_code": "KAED_FED_HISTORY_CAPACITY",
            "history_sync_retry_after_ms": 60_000,
        }
    }
    assert len(redis.removed_fields) == 41
    assert b"broken" in redis.removed_fields
    assert b"42@remote.test" not in redis.removed_fields


@pytest.mark.asyncio
@pytest.mark.parametrize("fail_operation", ["read", "cleanup"])
async def test_ready_history_status_cache_failure_does_not_break_login(
    fail_operation: str,
) -> None:
    class UnavailableStatusRedis:
        async def hgetall(self, _key: str) -> dict[bytes, bytes]:
            if fail_operation == "read":
                raise ConnectionError("cache unavailable")
            return {
                b"42@remote.test": b'{"status":"failed","code":"safe"}',
                b"99@left.test": b'{"status":"failed","code":"stale"}',
            }

        async def hdel(self, _key: str, *_fields: object) -> int:
            if fail_operation == "cleanup":
                raise ConnectionError("cache unavailable")
            return 0

    user = User(
        id=7,
        origin_domain="alpha.test",
        is_local=True,
        username="maple",
        email="maple@example.com",
        password_hash="hash",
    )

    statuses = await gateway.guild_history_sync_statuses(
        UnavailableStatusRedis(),  # type: ignore[arg-type]
        user,
        [SimpleNamespace(id=42, origin_domain="remote.test")],  # type: ignore[list-item]
    )

    if fail_operation == "read":
        assert statuses == {}
    else:
        assert statuses == {
            (42, "remote.test"): {
                "history_sync_status": "failed",
                "history_sync_error_code": "safe",
            }
        }


@pytest.mark.asyncio
async def test_fresh_ready_hydrates_history_statuses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user = User(
        id=7,
        origin_domain="alpha.test",
        is_local=True,
        username="maple",
        email="maple@example.com",
        password_hash="hash",
    )
    guild = SimpleNamespace(id=42, origin_domain="remote.test")
    expected_statuses = {
        (42, "remote.test"): {
            "history_sync_status": "retrying",
            "history_sync_error_code": "KAED_FED_HISTORY_CAPACITY",
        }
    }
    captured: dict[str, object] = {}

    async def presence(*_args: object) -> str:
        return "idle"

    async def statuses(*_args: object) -> dict[tuple[int, str], dict[str, object]]:
        return expected_statuses

    expected_presences = [{"user_id": "9", "user_domain": "remote.test", "status": "idle"}]

    async def presences(*_args: object) -> list[dict[str, object]]:
        return expected_presences

    def payload(*args: object) -> dict[str, object]:
        captured["args"] = args
        return {"ready": True}

    monkeypatch.setattr(gateway, "current_presence_preference", presence)
    monkeypatch.setattr(gateway, "guild_history_sync_statuses", statuses)
    monkeypatch.setattr(gateway, "contact_presence_snapshot", presences)
    monkeypatch.setattr(gateway, "gateway_relationships", AsyncMock(return_value=[]))
    monkeypatch.setattr(gateway, "ready_payload", payload)

    result = await gateway.hydrated_ready_payload(
        object(),  # type: ignore[arg-type]
        object(),  # type: ignore[arg-type]
        user,
        [guild],  # type: ignore[list-item]
        [],
        [],
        "fresh-session",
    )

    assert result == {"ready": True, "relationships": [], "presence_initialized": True}
    assert captured["args"] == (
        user,
        [guild],
        [],
        [],
        "fresh-session",
        "idle",
        expected_statuses,
        expected_presences,
    )


@pytest.mark.asyncio
async def test_dm_presence_snapshot_is_scoped_deduplicated_and_visible() -> None:
    class PresenceRedis:
        async def mget(self, *keys: str) -> list[bytes | None]:
            values = {
                "presence:alpha.test:7": b'{"status":"online"}',
                "presence:remote.test:8": b'{"status":"invisible"}',
                "presence:remote.test:9": b'{"status":"idle"}',
            }
            assert set(keys) == set(values) and len(keys) == len(values)
            return [values[key] for key in keys]

    channels: list[dict[str, object]] = [
        {
            "recipients": [
                {"id": "9", "origin_domain": "remote.test"},
                {"id": "8", "origin_domain": "remote.test"},
            ]
        },
        {
            "recipients": [
                {"id": "9", "origin_domain": "remote.test"},
                {"id": "7", "origin_domain": "alpha.test"},
            ]
        },
    ]

    assert await gateway.dm_presence_snapshot(  # type: ignore[arg-type]
        PresenceRedis(), channels
    ) == [
        {"user_id": "7", "user_domain": "alpha.test", "status": "online"},
        {"user_id": "8", "user_domain": "remote.test", "status": "offline"},
        {"user_id": "9", "user_domain": "remote.test", "status": "idle"},
    ]


@pytest.mark.asyncio
async def test_dm_presence_snapshot_cache_failure_defaults_offline() -> None:
    class UnavailablePresenceRedis:
        async def mget(self, *_keys: str) -> list[bytes | None]:
            raise ConnectionError("cache unavailable")

    assert await gateway.dm_presence_snapshot(  # type: ignore[arg-type]
        UnavailablePresenceRedis(),
        [{"recipients": [{"id": "8", "origin_domain": "remote.test"}]}],
    ) == [{"user_id": "8", "user_domain": "remote.test", "status": "offline"}]


@pytest.mark.asyncio
async def test_discard_gateway_session_releases_reserved_slot() -> None:
    operations: list[tuple[str, tuple[object, ...]]] = []

    class Pipeline:
        async def __aenter__(self) -> Pipeline:
            return self

        async def __aexit__(self, *_args: object) -> None:
            return None

        def delete(self, *args: object) -> None:
            operations.append(("delete", args))

        def zrem(self, *args: object) -> None:
            operations.append(("zrem", args))

        async def execute(self) -> None:
            operations.append(("execute", ()))

    class Redis:
        def pipeline(self, *, transaction: bool) -> Pipeline:
            assert transaction
            return Pipeline()

    user = User(
        id=7,
        origin_domain="alpha.test",
        is_local=True,
        username="maple",
        email="maple@example.com",
        password_hash="hash",
    )

    await gateway.discard_gateway_session(  # type: ignore[arg-type]
        Redis(), user, "fresh-session"
    )

    assert operations[-1] == ("execute", ())
    assert sorted(operations[:-1]) == sorted(
        [
            (
                "delete",
                (
                    "gateway:session:fresh-session",
                    "gateway:session:fresh-session:progress",
                ),
            ),
            ("zrem", ("gateway:user-sessions:alpha.test:7", "fresh-session")),
        ]
    )


class HandshakeWebSocket:
    def __init__(self, app: SimpleNamespace, payload: object | None = None) -> None:
        self.app = app
        self.headers = Headers()
        self.cookies: dict[str, str] = {}
        self.client = SimpleNamespace(host="192.0.2.10")
        self.payload = payload
        self.accepted = False
        self.sent: list[object] = []
        self.close_codes: list[int] = []
        self.denial_statuses: list[int] = []

    async def accept(self) -> None:
        self.accepted = True

    async def send_json(self, payload: object) -> None:
        self.sent.append(payload)

    async def receive_json(self) -> object:
        return self.payload

    async def close(self, code: int, reason: str = "") -> None:
        self.close_codes.append(code)

    async def send_denial_response(self, response: object) -> None:
        self.denial_statuses.append(int(response.status_code))  # type: ignore[attr-defined]


class EphemeralRedis:
    def __init__(self) -> None:
        self.fences: dict[str, int] = {}
        self.generations: dict[str, int] = {}
        self.published: list[tuple[str, dict[str, Any]]] = []

    async def eval(self, script: str, numkeys: int, *args: str) -> int:
        if script == PUBLISH_EPHEMERAL_SCRIPT:
            assert numkeys == 1
            channel, encoded = args
        else:
            assert script == PUBLISH_PRESENCE_SCRIPT
            assert numkeys == 3
            generation_key, fence, channel, raw_generation, encoded = args
            generation = int(raw_generation)
            if self.generations.get(generation_key, generation) > generation:
                return 0
            if self.fences.get(fence, 0) > generation:
                return 0
            if self.fences.get(fence) == generation:
                return 1
            self.fences[fence] = generation
        self.published.append((channel, json.loads(encoded)))
        return 1


class PresenceRedis:
    def __init__(self) -> None:
        self.values: dict[str, str] = {}
        self.scores: dict[str, int] = {}

    async def eval(self, script: str, numkeys: int, *args: str) -> int:
        if script == gateway.SET_PRESENCE_SCRIPT:
            assert numkeys == 3
            (
                generation_key,
                state_key,
                _expiration_key,
                encoded_state,
                raw_expiry,
                handle,
            ) = args
            generation = int(self.values.get(generation_key, "0")) + 1
            self.values[generation_key] = str(generation)
            state = json.loads(encoded_state)
            state["generation"] = generation
            state["expires_at"] = int(raw_expiry)
            self.values[state_key] = json.dumps(state)
            self.scores[handle] = int(raw_expiry)
            return generation
        if script == gateway.RENEW_PRESENCE_SCRIPT:
            assert numkeys == 3
            generation_key, state_key, _expiration_key, raw_expiry, handle = args
            raw_state = self.values.get(state_key)
            if raw_state is None:
                return 0
            state = json.loads(raw_state)
            generation = int(self.values[generation_key]) + 1
            self.values[generation_key] = str(generation)
            state["generation"] = generation
            state["expires_at"] = int(raw_expiry)
            self.values[state_key] = json.dumps(state)
            self.scores[handle] = int(raw_expiry)
            return generation
        if script == gateway.CLAIM_EXPIRED_PRESENCE_SCRIPT:
            assert numkeys == 3
            state_key, _expiration_key, generation_key, handle, raw_now, raw_lease = args
            now = int(raw_now)
            if self.scores.get(handle, now + 1) > now:
                return 0
            raw_state = self.values.get(state_key)
            if raw_state is None:
                self.scores.pop(handle, None)
                return 0
            state = json.loads(raw_state)
            if int(state["expires_at"]) > now:
                self.scores[handle] = int(state["expires_at"])
                return 0
            generation = int(self.values.get(generation_key, "0")) + 1
            self.values[generation_key] = str(generation)
            state["generation"] = generation
            state["claim_until"] = now + int(raw_lease)
            self.values[state_key] = json.dumps(state)
            self.scores[handle] = int(state["claim_until"])
            return generation
        assert script == gateway.FINALIZE_EXPIRED_PRESENCE_SCRIPT
        assert numkeys == 2
        state_key, _expiration_key, handle, raw_generation, raw_now = args
        raw_state = self.values.get(state_key)
        if raw_state is None:
            self.scores.pop(handle, None)
            return 1
        state = json.loads(raw_state)
        if int(state["generation"]) != int(raw_generation):
            return 0
        if int(state["expires_at"]) > int(raw_now):
            return 0
        self.values.pop(state_key)
        self.scores.pop(handle, None)
        return 1


def test_gateway_progress_snapshot_round_trips_redis_text_and_bytes() -> None:
    cursors = {
        "guild:alpha.test:42": 17,
        "user:alpha.test:7": 9,
    }
    topics = ["guild:alpha.test:42", "user:alpha.test:7"]
    encoded = gateway.encode_gateway_progress(cursors, topics)

    assert gateway.decode_gateway_progress(encoded) == (cursors, topics)
    assert gateway.decode_gateway_progress(encoded.encode()) == (cursors, topics)


def test_guild_topics_require_canonical_positive_composite_identity() -> None:
    assert str(gateway.parse_guild_topic("guild:alpha.test:42")) == "42@alpha.test"
    for malformed in (
        "guild:alpha.test:0",
        "guild:alpha.test:042",
        "guild:Alpha.Test:42",
        "guild:alpha.test:9223372036854775808",
    ):
        assert gateway.parse_guild_topic(malformed) is None


@pytest.mark.parametrize(
    "encoded",
    [
        "[]",
        '{"cursors":{},"topics":"guild:alpha.test:42"}',
        '{"cursors":[],"topics":[]}',
        '{"cursors":{},"topics":[42]}',
    ],
)
def test_gateway_progress_snapshot_rejects_invalid_shapes(encoded: str) -> None:
    with pytest.raises(TypeError):
        gateway.decode_gateway_progress(encoded)


@pytest.mark.asyncio
async def test_identify_client_limit_does_not_consume_global_capacity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    redis = LimiterRedis()
    results = [
        await gateway.identify_admitted(redis, "192.0.2.1")  # type: ignore[arg-type]
        for _ in range(gateway.settings.gateway_identify_ip_burst + 1)
    ]

    assert results == [True] * gateway.settings.gateway_identify_ip_burst + [False]
    assert redis.counts["gateway:identify:global"] == gateway.settings.gateway_identify_ip_burst
    for index in range(
        gateway.settings.gateway_identify_burst - gateway.settings.gateway_identify_ip_burst
    ):
        assert await gateway.identify_admitted(  # type: ignore[arg-type]
            redis, f"198.51.100.{index}"
        )
    assert not await gateway.identify_admitted(redis, "203.0.113.1")  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_gateway_rejects_excess_preauth_connection_before_accept() -> None:
    admission = gateway.PreAuthAdmission(limit=1)
    blocker = object()
    assert admission.try_acquire(blocker)
    app = SimpleNamespace(state=SimpleNamespace(preauth_admission=admission, connections=set()))
    websocket = HandshakeWebSocket(app)

    await gateway.gateway(websocket)  # type: ignore[arg-type]

    assert not websocket.accepted
    assert websocket.denial_statuses == [429]
    assert not websocket.close_codes
    assert not websocket.sent
    admission.release(blocker)


@pytest.mark.asyncio
async def test_gateway_releases_preauth_capacity_after_invalid_handshake() -> None:
    admission = gateway.PreAuthAdmission(limit=1)
    app = SimpleNamespace(state=SimpleNamespace(preauth_admission=admission, connections=set()))
    websocket = HandshakeWebSocket(app, payload=[])

    await gateway.gateway(websocket)  # type: ignore[arg-type]

    assert websocket.accepted
    assert websocket.close_codes == [gateway.GatewayCloseCode.DECODE_ERROR]
    probe = object()
    assert admission.try_acquire(probe)
    admission.release(probe)


@pytest.mark.asyncio
async def test_gateway_releases_preauth_capacity_after_redis_admission(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    admission = gateway.PreAuthAdmission(limit=1)
    app = SimpleNamespace(
        state=SimpleNamespace(
            preauth_admission=admission,
            connections=set(),
            sessionmaker=object(),
            redis=object(),
        )
    )
    websocket = HandshakeWebSocket(
        app,
        {"op": gateway.GatewayOp.IDENTIFY, "d": {"token": "kc1_at_invalid"}},
    )

    async def admitted(_redis: object, _client: str) -> tuple[bool, int]:
        return True, 0

    async def missing_identity(*_args: object) -> None:
        probe = object()
        assert admission.try_acquire(probe)
        admission.release(probe)
        return None

    monkeypatch.setattr(gateway, "identify_admission", admitted)
    monkeypatch.setattr(gateway, "identify", missing_identity)

    await gateway.gateway(websocket)  # type: ignore[arg-type]

    assert websocket.accepted
    assert websocket.close_codes == [gateway.GatewayCloseCode.AUTHENTICATION_FAILED]


def test_limiter_wrapper_result_handling() -> None:
    limiter = gateway.ConnectionOpLimiter(limit=2, window=10)

    assert limiter.admit(100)
    assert limiter.admit(101)
    assert not limiter.admit(109.99)
    assert limiter.admit(110)


@pytest.mark.asyncio
async def test_presence_fanout_is_queued_without_signing_in_gateway(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    queued: list[tuple[object, ...]] = []

    async def enqueue(_task: object, *args: object, **_kwargs: object) -> bool:
        queued.append(args)
        return True

    monkeypatch.setattr(gateway, "enqueue_best_effort", enqueue)
    user = User(
        id=7,
        origin_domain="alpha.test",
        is_local=True,
        username="maple",
        email="maple@example.com",
        password_hash="hash",
    )

    gateway.schedule_presence_fanout(user, "online", 4)
    tasks = list(gateway.presence_fanout_tasks)
    assert len(tasks) == 1
    assert await asyncio.gather(*tasks) == [True]
    await asyncio.sleep(0)
    assert not gateway.presence_fanout_tasks

    assert queued == [(7, "alpha.test", "online", 4)]


@pytest.mark.asyncio
async def test_ephemeral_events_never_receive_a_durable_topic_sequence() -> None:
    redis = EphemeralRedis()

    assert await publish_ephemeral(  # type: ignore[arg-type]
        redis, "guild:alpha.test:42", "TYPING_START", {"user_id": "7"}
    )

    channel, event = redis.published[0]
    assert channel == "dispatch:guild:alpha.test:42"
    assert event["ephemeral"] is True
    assert "topic_seq" not in event


@pytest.mark.asyncio
async def test_ephemeral_delivery_does_not_advance_durable_cursor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Socket:
        sent: list[dict[str, Any]] = []

        async def send_json(self, payload: dict[str, Any]) -> None:
            self.sent.append(payload)

    class PubSub:
        async def unsubscribe(self, channel: str) -> None:
            raise AssertionError(f"unexpected unsubscribe: {channel}")

    async def visible(*args: object) -> tuple[bool, bool]:
        del args
        return True, True

    async def no_control(*args: object) -> None:
        del args

    monkeypatch.setattr(gateway, "event_visibility", visible)
    monkeypatch.setattr(gateway, "persist_gateway_progress", AsyncMock())
    monkeypatch.setattr(gateway, "apply_user_topic_control", no_control)
    socket = Socket()
    cursors = {"guild:alpha.test:42": 9}
    user = User(
        id=7,
        origin_domain="alpha.test",
        is_local=True,
        username="maple",
        email="maple@example.com",
        password_hash="hash",
    )

    sequence = await gateway.deliver_ephemeral_topic_event(
        socket,  # type: ignore[arg-type]
        PubSub(),  # type: ignore[arg-type]
        object(),  # type: ignore[arg-type]
        object(),  # type: ignore[arg-type]
        user,
        gateway.VisibilitySummary({(42, "alpha.test")}, {}),
        "guild:alpha.test:42",
        {
            "t": "PRESENCE_UPDATE",
            "d": {"user_id": "7", "user_domain": "alpha.test", "status": "online"},
            "ephemeral": True,
        },
        ["guild:alpha.test:42"],
        cursors,
        3,
        "test-session",
    )

    assert sequence == 4
    assert cursors == {"guild:alpha.test:42": 9}
    assert socket.sent[0]["t"] == "PRESENCE_UPDATE"


@pytest.mark.asyncio
async def test_acl_fanout_checks_exact_members_and_rechecks_removal(postgres_schema) -> None:
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import async_sessionmaker

    for statement in (
        "CREATE TABLE guilds (id bigint, origin_domain text, permission_generation bigint, "
        "unavailable boolean)",
        "CREATE TABLE guild_members (guild_id bigint, guild_domain text, user_id bigint, "
        "user_domain text, member_version bigint)",
        "INSERT INTO guilds VALUES (42, 'home.test', 3, false), (42, 'away.test', 5, true)",
        "INSERT INTO guild_members VALUES (42, 'home.test', 7, 'alpha.test', 8), "
        "(42, 'home.test', 7, 'beta.test', 9), (42, 'away.test', 7, 'alpha.test', 10)",
    ):
        await postgres_schema.execute(text(statement))
    sessions = async_sessionmaker(postgres_schema)

    async def check(domain: str, guild: str = "home.test") -> tuple[int, int] | None:
        return await gateway.current_acl_fence(
            sessions, User(id=7, origin_domain=domain), 42, guild
        )

    assert await asyncio.gather(check("alpha.test"), check("beta.test"), check("missing.test")) == [
        (3, 8),
        (3, 9),
        None,
    ]
    assert await check("alpha.test", "away.test") is None
    await postgres_schema.execute(text("DELETE FROM guild_members WHERE user_domain='alpha.test'"))
    assert await check("alpha.test") is None


@pytest.mark.asyncio
async def test_acl_fanout_cannot_join_an_inflight_snapshot() -> None:
    started = asyncio.Event()
    release = asyncio.Event()

    async def read(_statement):
        if started.is_set():
            return []
        started.set()
        await release.wait()
        return [(7, "alpha.test", 3, 8)]

    session = AsyncMock()
    session.__aenter__.return_value = session
    session.execute.side_effect = read

    def sessions():
        return session

    def check():
        return gateway.current_acl_fence(
            sessions, User(id=7, origin_domain="alpha.test"), 42, "home.test"
        )

    async with asyncio.timeout(5):
        first, peer = asyncio.create_task(check()), asyncio.create_task(check())
        await started.wait()
        assert session.execute.await_count == 1
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        assert await check() is None
        release.set()
        assert await peer == (3, 8)


@pytest.mark.asyncio
async def test_guild_delivery_fails_closed_after_lost_membership_dispatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A committed kick must fence later events even if its dispatch was lost."""

    async def membership_was_removed(*args: object) -> None:
        del args
        return None

    monkeypatch.setattr(gateway, "current_acl_fence", membership_was_removed)
    summary = gateway.VisibilitySummary(
        {(42, "alpha.test")},
        {(42, "alpha.test"): {(99, "alpha.test")}},
        {(42, "alpha.test"): (3, 7)},
    )
    user = User(
        id=7,
        origin_domain="alpha.test",
        is_local=True,
        username="maple",
        email="maple@example.com",
        password_hash="hash",
    )

    visible, member = await gateway.event_visibility(
        object(),  # type: ignore[arg-type]
        object(),  # type: ignore[arg-type]
        user,
        summary,
        "guild:alpha.test:42",
        {
            "t": "MESSAGE_CREATE",
            "d": {"channel_id": "99", "channel_domain": "alpha.test"},
        },
    )

    assert not visible
    assert not member
    assert (42, "alpha.test") not in summary.guilds
    assert (42, "alpha.test") not in summary.channels
    assert (42, "alpha.test") not in summary.acl_fences


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("event_type", "permissions", "expected_visible"),
    [
        ("AUTO_MODERATION_ACTION_EXECUTION", gateway.Permission.MANAGE_GUILD, True),
        ("AUTO_MODERATION_RULE_UPDATE", gateway.Permission.VIEW_CHANNEL, False),
        ("GUILD_AUDIT_LOG_ENTRY_CREATE", gateway.Permission.VIEW_CHANNEL, False),
        ("GUILD_AUDIT_LOG_ENTRY_CREATE", gateway.Permission.VIEW_AUDIT_LOG, True),
        ("INVITE_CREATE", gateway.Permission.VIEW_CHANNEL, False),
        ("INVITE_CREATE", gateway.Permission.MANAGE_CHANNELS, True),
        ("GUILD_MEMBERS_PRUNED", gateway.Permission.KICK_MEMBERS, False),
    ],
)
async def test_sensitive_dispatch_requires_current_permissions_for_human_gateway(
    monkeypatch: pytest.MonkeyPatch,
    event_type: str,
    permissions: gateway.Permission,
    expected_visible: bool,
) -> None:
    monkeypatch.setattr(gateway, "current_acl_fence", AsyncMock(return_value=(3, 7)))
    monkeypatch.setattr(gateway, "get_permissions", AsyncMock(return_value=permissions))
    guild = Guild(
        id=42,
        origin_domain="alpha.test",
        owner_id=1,
        owner_domain="alpha.test",
        name="Guild",
    )

    class Session:
        get = AsyncMock(return_value=guild)

    class SessionContext:
        async def __aenter__(self) -> Session:
            return Session()

        async def __aexit__(self, *_args: object) -> None:
            return None

    user = User(
        id=7,
        origin_domain="alpha.test",
        is_local=True,
        username="maple",
        email="maple@example.com",
        password_hash="hash",
    )
    summary = gateway.VisibilitySummary(
        {(42, "alpha.test")},
        {(42, "alpha.test"): set()},
        {(42, "alpha.test"): (3, 7)},
    )

    visible, member = await gateway.event_visibility(
        lambda: SessionContext(),  # type: ignore[arg-type]
        object(),  # type: ignore[arg-type]
        user,
        summary,
        "guild:alpha.test:42",
        {
            "t": event_type,
            "d": {
                "guild_id": "42",
                "guild_domain": "alpha.test",
                "rule_id": "9",
                "rule_domain": "alpha.test",
            },
        },
    )

    assert visible is expected_visible
    assert member


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("permissions", "expected_visible"),
    [
        (gateway.Permission.MANAGE_CHANNELS | gateway.Permission.VIEW_CHANNEL, True),
        (gateway.Permission.VIEW_CHANNEL, False),
        (gateway.Permission.MANAGE_CHANNELS, False),
    ],
)
async def test_invite_events_require_manage_channels_on_the_event_channel(
    monkeypatch: pytest.MonkeyPatch,
    permissions: gateway.Permission,
    expected_visible: bool,
) -> None:
    monkeypatch.setattr(gateway, "current_acl_fence", AsyncMock(return_value=(3, 7)))
    permission_check = AsyncMock(return_value=permissions)
    monkeypatch.setattr(gateway, "get_permissions", permission_check)
    guild = Guild(
        id=42,
        origin_domain="alpha.test",
        owner_id=1,
        owner_domain="alpha.test",
        name="Guild",
    )
    channel = Channel(
        id=99,
        origin_domain="alpha.test",
        guild_id=42,
        guild_domain="alpha.test",
        type=0,
        name="general",
    )

    class Session:
        async def get(self, model: object, key: object) -> object | None:
            if model is Guild and key == (42, "alpha.test"):
                return guild
            if model is Channel and key == (99, "alpha.test"):
                return channel
            return None

    class SessionContext:
        async def __aenter__(self) -> Session:
            return Session()

        async def __aexit__(self, *_args: object) -> None:
            return None

    user = User(
        id=7,
        origin_domain="alpha.test",
        is_local=True,
        username="maple",
        email="maple@example.com",
        password_hash="hash",
    )
    summary = gateway.VisibilitySummary(
        {(42, "alpha.test")},
        {
            (42, "alpha.test"): (
                {(99, "alpha.test")} if permissions & gateway.Permission.VIEW_CHANNEL else set()
            )
        },
        {(42, "alpha.test"): (3, 7)},
    )

    visible, member = await gateway.event_visibility(
        lambda: SessionContext(),  # type: ignore[arg-type]
        object(),  # type: ignore[arg-type]
        user,
        summary,
        "guild:alpha.test:42",
        {
            "t": "INVITE_CREATE",
            "d": {
                "guild_id": "42",
                "guild_domain": "alpha.test",
                "channel_id": "99",
                "channel_domain": "alpha.test",
                "code": "Ab12Cd34",
            },
        },
    )

    assert visible is expected_visible
    assert member
    assert permission_check.await_args.kwargs == {"channel": channel}


@pytest.mark.asyncio
async def test_disconnect_during_gap_replay_can_resume_after_last_received_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    topic = "dm:alpha.test:42"
    events = [(topic, {"topic_seq": i, "t": "MESSAGE_CREATE", "d": {"id": i}}) for i in (10, 11)]
    monkeypatch.setattr(gateway, "replay_topic_events", AsyncMock(return_value=events))
    monkeypatch.setattr(gateway, "event_visibility", AsyncMock(return_value=(True, True)))
    saved = AsyncMock()
    monkeypatch.setattr(gateway, "persist_gateway_progress", saved)
    redis = AsyncMock()

    class Socket:
        async def send_json(self, payload: dict[str, Any]) -> None:
            assert payload["s"] == 4 and payload["d"]["id"] == 10
            saved.assert_awaited_once_with(redis, "session", 4, {topic: 10}, [topic])
            raise gateway.WebSocketDisconnect()

    with pytest.raises(gateway.WebSocketDisconnect):
        await gateway.deliver_with_gap_recovery(
            Socket(),  # type: ignore[arg-type]
            AsyncMock(),
            redis,
            AsyncMock(),
            User(id=7, origin_domain="alpha.test"),
            gateway.VisibilitySummary(set(), {}),
            topic,
            events[-1][1],
            [topic],
            {topic: 9},
            3,
            "session",
        )


@pytest.mark.asyncio
async def test_live_interaction_delivery_is_hidden_from_human_guild_members(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(gateway, "persist_gateway_progress", AsyncMock())
    monkeypatch.setattr(gateway, "current_acl_fence", AsyncMock(return_value=(3, 7)))

    class Socket:
        sent: list[dict[str, Any]] = []

        async def send_json(self, value: dict[str, Any]) -> None:
            self.sent.append(value)

    class PubSub:
        async def unsubscribe(self, *_topics: str) -> None:
            raise AssertionError("a targeted event must not revoke guild membership")

    user = User(
        id=7,
        origin_domain="alpha.test",
        is_local=True,
        username="maple",
        email="maple@example.com",
        password_hash="hash",
    )
    visibility = gateway.VisibilitySummary(
        {(42, "alpha.test")},
        {(42, "alpha.test"): {(99, "alpha.test")}},
        {(42, "alpha.test"): (3, 7)},
    )
    cursors = {"guild:alpha.test:42": 0}
    socket = Socket()
    sequence = await gateway.deliver_topic_event(
        socket,  # type: ignore[arg-type]
        PubSub(),  # type: ignore[arg-type]
        object(),  # type: ignore[arg-type]
        object(),  # type: ignore[arg-type]
        user,
        visibility,
        "guild:alpha.test:42",
        {
            "t": "INTERACTION_CREATE",
            "topic_seq": 1,
            # Even a list that contains the current user must fail closed when
            # an interaction has more than its one canonical bot recipient.
            "audience_user_refs": ["10@apps.test", "7@alpha.test"],
            "d": {
                "bot_user_ref": "10@apps.test",
                "channel_id": "99",
                "channel_domain": "alpha.test",
                "options": {"secret": "value"},
            },
        },
        ["guild:alpha.test:42"],
        cursors,
        4,
        "session",
    )

    assert sequence == 4
    assert socket.sent == []
    assert cursors == {"guild:alpha.test:42": 1}


def test_interactions_without_a_valid_explicit_audience_fail_closed() -> None:
    user = User(
        id=10,
        origin_domain="apps.test",
        is_local=False,
        account_type="bot",
        username="weather_bot",
        password_hash=None,
    )
    base = {
        "t": "INTERACTION_CREATE",
        "d": {"bot_user_ref": "10@apps.test", "options": {"secret": "value"}},
    }
    assert not gateway.dispatch_audience_allows(user, base)
    assert not gateway.dispatch_audience_allows(user, {**base, "audience_user_refs": []})
    assert not gateway.dispatch_audience_allows(
        user, {**base, "audience_user_refs": ["11@apps.test"]}
    )
    assert not gateway.dispatch_audience_allows(
        user, {**base, "audience_user_refs": ["10@apps.test", "7@people.test"]}
    )
    assert not gateway.dispatch_audience_allows(
        user,
        {
            **base,
            "d": {**base["d"], "bot_user_ref": "010@apps.test"},
            "audience_user_refs": ["010@apps.test"],
        },
    )
    assert gateway.dispatch_audience_allows(user, {**base, "audience_user_refs": ["10@apps.test"]})


@pytest.mark.asyncio
async def test_attachment_update_is_filtered_by_private_channel_visibility(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def unchanged_fence(*_args: object) -> tuple[int, int]:
        return 3, 7

    monkeypatch.setattr(gateway, "current_acl_fence", unchanged_fence)
    summary = gateway.VisibilitySummary(
        {(42, "alpha.test")},
        {(42, "alpha.test"): {(99, "alpha.test")}},
        {(42, "alpha.test"): (3, 7)},
    )
    user = User(
        id=7,
        origin_domain="alpha.test",
        is_local=True,
        username="maple",
        email="maple@example.com",
        password_hash="hash",
    )

    visible, member = await gateway.event_visibility(
        object(),  # type: ignore[arg-type]
        object(),  # type: ignore[arg-type]
        user,
        summary,
        "guild:alpha.test:42",
        {
            "t": "ATTACHMENT_UPDATE",
            "d": {
                "message_id": "11",
                "message_domain": "alpha.test",
                "channel_id": "100",
                "channel_domain": "alpha.test",
                "attachment": {"id": "13", "scan_status": "rejected"},
            },
        },
    )

    assert not visible
    assert member


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "channel_fields",
    [
        {},
        {"channel_id": "99"},
        {"channel_domain": "alpha.test"},
        {"channel_id": "not-a-snowflake", "channel_domain": "alpha.test"},
    ],
)
async def test_attachment_update_without_a_canonical_channel_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
    channel_fields: dict[str, str],
) -> None:
    async def unchanged_fence(*_args: object) -> tuple[int, int]:
        return 3, 7

    monkeypatch.setattr(gateway, "current_acl_fence", unchanged_fence)
    summary = gateway.VisibilitySummary(
        {(42, "alpha.test")},
        {(42, "alpha.test"): {(99, "alpha.test")}},
        {(42, "alpha.test"): (3, 7)},
    )
    user = User(
        id=7,
        origin_domain="alpha.test",
        is_local=True,
        username="maple",
        email="maple@example.com",
        password_hash="hash",
    )

    visible, member = await gateway.event_visibility(
        object(),  # type: ignore[arg-type]
        object(),  # type: ignore[arg-type]
        user,
        summary,
        "guild:alpha.test:42",
        {
            "t": "ATTACHMENT_UPDATE",
            "d": {
                "message_id": "11",
                "message_domain": "alpha.test",
                "attachment": {"id": "13", "scan_status": "rejected"},
                **channel_fields,
            },
        },
    )

    assert not visible
    assert member


@pytest.mark.asyncio
async def test_gateway_subscription_hub_reference_counts_channels() -> None:
    class PubSub:
        subscribed: list[tuple[str, ...]] = []
        unsubscribed: list[tuple[str, ...]] = []

        async def subscribe(self, *channels: str) -> None:
            self.subscribed.append(channels)

        async def unsubscribe(self, *channels: str) -> None:
            self.unsubscribed.append(channels)

        async def aclose(self) -> None:
            return None

    pubsub = PubSub()
    redis = SimpleNamespace(pubsub=lambda: pubsub)
    hub = gateway.GatewaySubscriptionHub(redis)  # type: ignore[arg-type]
    first = await hub.open()
    second = await hub.open()

    await first.subscribe("dispatch:guild:alpha.test:42")
    await second.subscribe("dispatch:guild:alpha.test:42")
    assert pubsub.subscribed == [("dispatch:guild:alpha.test:42",)]

    await first.aclose()
    assert pubsub.unsubscribed == []
    await second.aclose()
    assert pubsub.unsubscribed == [("dispatch:guild:alpha.test:42",)]
    await hub.aclose()


@pytest.mark.asyncio
async def test_gateway_subscription_overflow_is_explicit() -> None:
    hub = SimpleNamespace(close_subscription=lambda subscription: None)
    subscription = gateway.GatewaySubscription(hub, 1)  # type: ignore[arg-type]
    subscription.deliver({"type": "message", "data": "first"})
    subscription.deliver({"type": "message", "data": "second"})

    assert await subscription.get_message(timeout=0.1) == {"type": "overflow"}


def test_channel_info_request_accepts_canonical_federated_guild_refs() -> None:
    from app.voice.channel_info import validate_channel_info_request

    assert validate_channel_info_request(
        {
            "guild_id": "42@guild.example",
            "fields": ["status", "voice_start_time"],
        }
    ) == ("42@guild.example", ("status", "voice_start_time"))
    for guild_id in ("042@guild.example", "42@Guild.example", "42@guild.example.", True):
        with pytest.raises(ValueError, match="channel info guild"):
            validate_channel_info_request({"guild_id": guild_id, "fields": ["status"]})


@pytest.mark.asyncio
async def test_remote_channel_info_request_is_authority_computed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    guild = Guild(
        id=42,
        origin_domain="guild.example",
        name="Guild",
        owner_id=7,
        owner_domain="people.example",
        unavailable=False,
    )
    user = User(
        id=7,
        origin_domain="people.example",
        username="maple",
        is_local=True,
    )
    session = object()

    class Context:
        async def __aenter__(self) -> object:
            return session

        async def __aexit__(self, *_args: object) -> None:
            return None

    socket = SimpleNamespace(send_json=AsyncMock())
    proxy = AsyncMock(
        return_value=SimpleNamespace(
            body={
                "guild_id": "42",
                "guild_domain": "guild.example",
                "channels": [{"id": "99", "status": "Pairing", "voice_start_time": 1_777_777_777}],
            }
        )
    )
    monkeypatch.setattr(gateway, "_gateway_guild_for_user", AsyncMock(return_value=guild))
    monkeypatch.setattr(
        "app.federation.guild_management.proxy_remote_guild_management",
        proxy,
    )

    sequence = await gateway.handle_channel_info_request(
        socket,
        lambda: Context(),  # type: ignore[arg-type]
        SimpleNamespace(),  # type: ignore[arg-type]
        user,
        {"guild_id": "42@guild.example", "fields": ["status", "voice_start_time"]},
        4,
    )

    assert sequence == 5
    assert proxy.await_args.args[4:] == (
        "voice_channel_info.get",
        {"fields": ["status", "voice_start_time"]},
    )
    socket.send_json.assert_awaited_once_with(
        {
            "op": gateway.GatewayOp.DISPATCH,
            "t": "CHANNEL_INFO",
            "s": 5,
            "d": proxy.return_value.body,
        }
    )

    assert proxy.await_args.args[0] is session
    assert proxy.await_args.args[2:4] == ("42@guild.example", user)


@pytest.mark.asyncio
async def test_contact_presence_snapshot_includes_friends_without_dms(monkeypatch):
    from unittest.mock import AsyncMock, MagicMock

    session = AsyncMock()
    result = MagicMock()
    result.all.return_value = [(9, "remote.test")]
    session.execute.return_value = result
    sessionmaker = MagicMock()
    sessionmaker.return_value.__aenter__.return_value = session
    snapshot = AsyncMock(return_value=[])
    monkeypatch.setattr(gateway, "dm_presence_snapshot", snapshot)
    user = User(id=7, origin_domain="alpha.test", username="maple", is_local=True)
    redis = object()
    await gateway.contact_presence_snapshot(sessionmaker, redis, user, [])
    snapshot.assert_awaited_once_with(
        redis, [{"recipients": [{"id": "9", "origin_domain": "remote.test"}]}]
    )
    assert set(session.execute.await_args.args[0].compile().params.values()) == {
        7,
        "alpha.test",
        "friend",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["renew", "wrong_session", "revoked", "legacy", "timeout"])
async def test_heartbeat_renewal_requires_same_live_session(monkeypatch, case):
    grant = AccessGrant(7, "home.test", "original")
    replacement = AccessGrant(7, "home.test", "other") if case == "wrong_session" else grant
    lookup = AsyncMock(side_effect=[None, replacement, grant])
    monkeypatch.setattr(AccessTokenStore, "get", lookup)
    check_session = AsyncMock(return_value=case != "revoked")
    monkeypatch.setattr(gateway, "gateway_grant_is_current", check_session)
    monkeypatch.setattr(gateway, "renew_presence_state", AsyncMock(return_value=False))
    presence = AsyncMock()
    monkeypatch.setattr(gateway, "publish_gateway_presence", presence)
    redis = AsyncMock()
    redis.hmget.return_value = [None, None]
    socket = AsyncMock()
    heartbeat = {"op": gateway.GatewayOp.HEARTBEAT, "d": 4}
    socket.receive_json.side_effect = [
        heartbeat,
        {"op": gateway.GatewayOp.PRESENCE_UPDATE, "d": {"status": "idle"}},
        TimeoutError() if case == "timeout" else {**heartbeat, "token": "fresh"},
        heartbeat,
        {"op": -1},
    ]
    subscription = gateway.GatewaySubscription(AsyncMock(), 10)
    await gateway.fanout_loop(
        socket,
        redis,
        subscription,
        "old",
        [],
        "socket",
        User(id=7),
        None,
        None,
        grant,
        "lease",
        "owner",
        4,
        {},
        heartbeat_auth=case != "legacy",
    )
    replies = [call.args[0] for call in socket.send_json.await_args_list]
    challenge = {"op": gateway.GatewayOp.HEARTBEAT_ACK, "d": {"renew_token": True}}
    ack = {"op": gateway.GatewayOp.HEARTBEAT_ACK, "d": None}
    if case == "renew":
        assert replies == [challenge, ack, ack]
        assert lookup.await_args.args == ("fresh",)
        check_session.assert_awaited_once_with(None, grant)
        presence.assert_awaited_once()
    else:
        assert replies == ([] if case == "legacy" else [challenge])
        presence.assert_not_awaited()
        socket.close.assert_awaited_once_with(code=gateway.GatewayCloseCode.AUTHENTICATION_FAILED)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("permissions", "last_message", "expected_present"),
    [
        (
            int(Permission.VIEW_CHANNEL | Permission.READ_MESSAGE_HISTORY),
            {"id": "99", "content": "hi"},
            True,
        ),
        (int(Permission.VIEW_CHANNEL), {"id": "99", "content": "secret"}, False),
        (int(Permission.VIEW_CHANNEL), None, True),
    ],
)
async def test_thread_update_last_message_requires_read_message_history(
    monkeypatch,
    permissions,
    last_message,
    expected_present,
):
    from contextlib import asynccontextmanager

    guild_obj = SimpleNamespace(id=10, origin_domain="home.test")
    thread_obj = SimpleNamespace(id=20, origin_domain="home.test")

    class DummySession:
        async def get(self, model, key):
            if model is gateway.Guild and key == (10, "home.test"):
                return guild_obj
            if model is gateway.Channel and key == (20, "home.test"):
                return thread_obj
            return None

    @asynccontextmanager
    async def sessionmaker():
        yield DummySession()

    perm_mock = AsyncMock(return_value=permissions)
    progress = AsyncMock()
    monkeypatch.setattr(gateway, "persist_gateway_progress", progress)
    monkeypatch.setattr(gateway, "get_permissions", perm_mock)
    monkeypatch.setattr(gateway, "event_visibility", AsyncMock(return_value=(True, True)))
    monkeypatch.setattr(gateway, "apply_user_topic_control", AsyncMock())
    monkeypatch.setattr(gateway, "interaction_response_dispatch_expired", lambda _event: False)
    monkeypatch.setattr(gateway.settings, "domain", "home.test")

    source_data = {
        "id": "20",
        "origin_domain": "home.test",
        "guild_id": "10",
        "guild_domain": "home.test",
        "last_message": last_message,
    }
    event = {"t": "THREAD_UPDATE", "d": source_data, "topic_seq": 2}
    socket = AsyncMock()
    visibility = gateway.VisibilitySummary(guilds={(10, "home.test")}, channels={})

    await gateway.deliver_topic_event(
        socket,
        AsyncMock(),
        AsyncMock(),
        sessionmaker,
        User(id=7, origin_domain="home.test"),
        visibility,
        gateway.guild_topic("home.test", 10),
        event,
        [],
        {},
        0,
        "thread-session",
    )

    progress.assert_awaited_once()
    assert socket.send_json.await_count == 1
    sent = socket.send_json.await_args.args[0]["d"]
    assert ("last_message" in sent) is expected_present
    if expected_present:
        assert sent["last_message"] == last_message
    # Source event dict must never be mutated for other subscribers.
    assert "last_message" in source_data
    if last_message is None:
        perm_mock.assert_not_awaited()
    else:
        perm_mock.assert_awaited_once()
