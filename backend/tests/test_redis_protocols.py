"""Execute production Lua against TEST_REDIS_URL; each case owns a unique namespace."""

from __future__ import annotations

import asyncio
import json

import pytest

import app.gateway as gateway
from app.auth.tokens import LoginLimiter
from app.chat.events import publish_presence
from app.core.settings import get_settings
from app.db.models import User
from app.voice.state import (
    DM_CALL_ALONE_SECONDS,
    Occupant,
    admit_occupant,
    bump_generation,
    call_key,
    call_recipient_is_ringing,
    claim_voice_connection,
    create_call,
    get_active_call,
    get_call,
    release_voice_connection,
    remove_occupant,
    transition_call,
    voice_connection_matches,
)


@pytest.mark.asyncio
async def test_login_failure_lua_locks_at_threshold_and_sets_expiry(redis_scope) -> None:
    redis, domain = redis_scope
    limiter = LoginLimiter(redis)
    account, ip = domain, f"ip-{domain}"
    assert await limiter.admit(account, ip)
    for _ in range(4):
        await limiter.failure(account, ip)
        assert not await limiter.is_locked(account, ip)
    await limiter.failure(account, ip)
    assert await limiter.is_locked(account, ip)
    assert 0 < await redis.pttl(f"auth:lock:account:{account}") <= 1000
    assert 0 < await redis.ttl(f"auth:fail:account:{account}") <= 3600
    assert not await limiter.is_locked(f"other-{domain}", ip)
    await limiter.failure(account, ip)
    assert 1000 < await redis.pttl(f"auth:lock:account:{account}") <= 2000
    await limiter.success(account)
    assert not await limiter.is_locked(account, ip)
    assert await redis.get(f"auth:fail:account:{account}") is None
    assert await redis.get(f"auth:fail:ip:{ip}") == "6"


@pytest.mark.asyncio
async def test_session_claim_reserves_each_visible_slot_and_rejects_overflow(redis_scope) -> None:
    redis, domain = redis_scope
    user = User(id=7, origin_domain=domain, is_local=True, username="maple")
    sessions = [f"{domain}-{index}" for index in range(gateway.USER_SESSION_LIMIT + 1)]
    results = await asyncio.gather(
        *(gateway.claim_user_gateway_session(redis, user, session) for session in sessions)
    )
    assert sum(results) == gateway.USER_SESSION_LIMIT
    visible = await redis.zrange(f"gateway:user-sessions:{domain}:7", 0, -1)
    assert set(visible) == {
        session for session, accepted in zip(sessions, results, strict=True) if accepted
    }
    for session in visible:
        assert await redis.hget(gateway.session_key(session), "reserved") == "1"
        assert await redis.ttl(gateway.session_key(session)) > 0
    rejected = sessions[results.index(False)]
    assert not await redis.exists(gateway.session_key(rejected))
    await gateway.discard_gateway_session(redis, user, visible[0])
    assert not await redis.exists(gateway.session_key(visible[0]))
    assert await gateway.claim_user_gateway_session(redis, user, rejected)


@pytest.mark.asyncio
async def test_gateway_reuses_only_disconnected_sessions_at_capacity(redis_scope) -> None:
    redis, domain = redis_scope
    user = User(id=7, origin_domain=domain, is_local=True, username="maple")
    index = f"gateway:user-sessions:{domain}:7"
    sessions = [f"{domain}-{i}" for i in range(gateway.USER_SESSION_LIMIT)]
    for session in sessions:
        assert await gateway.claim_user_gateway_session(redis, user, session)
        await gateway.store_gateway_session(redis, session, user, "auth", [])
        assert await gateway.resume_user_gateway_session(redis, user, session, "auth", "owner")

    # Resuming just before expiry must keep the original session through replay.
    expiring = sessions[0]
    for key in (gateway.session_key(expiring), gateway.session_progress_key(expiring), index):
        await redis.expire(key, 15)
    assert await gateway.resume_user_gateway_session(redis, user, expiring, "auth", "resumed")
    for key in (gateway.session_key(expiring), gateway.session_progress_key(expiring), index):
        assert await redis.ttl(key) > 15

    assert not await gateway.claim_user_gateway_session(redis, user, f"{domain}-overflow")
    disconnected = sessions[-1]
    await gateway.release_owned_lease(redis, gateway.connection_owner_key(disconnected), "owner")
    assert await redis.exists(gateway.session_progress_key(disconnected))

    # Two fresh handshakes race for the one disconnected slot.
    results = await asyncio.gather(
        *(gateway.claim_user_gateway_session(redis, user, f"{domain}-new-{i}") for i in range(2))
    )
    assert sum(results) == 1
    assert await redis.zcard(index) == gateway.USER_SESSION_LIMIT
    assert not await redis.exists(
        gateway.session_key(disconnected), gateway.session_progress_key(disconnected)
    )
    # A resume that read the old session before reclamation cannot take it back.
    assert not await gateway.resume_user_gateway_session(redis, user, disconnected, "auth", "late")
    for session in sessions[:-1]:
        assert await redis.zscore(index, session) is not None
        assert await redis.exists(gateway.session_key(session))


@pytest.mark.asyncio
@pytest.mark.parametrize("initial_generation", [0, 1_789_956_123_456_789])
async def test_presence_renewal_fences_old_expiry_and_preserves_empty_arrays(
    redis_scope, monkeypatch, initial_generation
) -> None:
    redis, domain = redis_scope
    user = User(id=7, origin_domain=domain, is_local=True, username="maple")
    handle = f"{domain}:7"
    await redis.set(f"presence:generation:{handle}", initial_generation)
    monkeypatch.setattr(gateway.time, "time", lambda: 1000.0)
    assert (
        await gateway.set_presence_state(redis, user, "online", activities=[])
        == initial_generation + 1
    )
    monkeypatch.setattr(gateway.time, "time", lambda: 1050.0)
    assert await gateway.renew_presence_state(redis, user) == initial_generation + 2
    renewed = gateway.decode_presence_state(await redis.get(f"presence:{handle}"))
    assert renewed is not None and renewed[1:3] == (initial_generation + 2, [])
    assert await gateway.claim_expired_presence(redis, handle, 1090) == 0
    assert await gateway.claim_expired_presence(redis, handle, 1140) == initial_generation + 3
    claimed = gateway.decode_presence_state(await redis.get(f"presence:{handle}"))
    assert claimed is not None and claimed[1:3] == (initial_generation + 3, [])
    assert await gateway.finalize_expired_presence(redis, handle, initial_generation + 3, 1140)
    assert await redis.get(f"presence:{handle}") is None
    assert await redis.zscore("presence:expirations", handle) is None


@pytest.mark.asyncio
async def test_presence_publication_rejects_delayed_offline_generation(redis_scope) -> None:
    redis, domain = redis_scope
    topic = f"guild:{domain}:42"
    await redis.set(f"presence:generation:{domain}:7", "2")
    async with redis.pubsub() as subscription:
        await subscription.subscribe(f"dispatch:{topic}")
        # Consume subscription acknowledgement before publishing.
        acknowledgement = await subscription.get_message(timeout=2)
        assert acknowledgement is not None and acknowledgement["type"] == "subscribe"
        data = {"user_id": "7", "user_domain": domain, "status": "online"}
        assert await publish_presence(
            redis, topic, data, user_domain=domain, user_id=7, generation=2
        )
        assert not await publish_presence(
            redis, topic, {**data, "status": "offline"}, user_domain=domain, user_id=7, generation=1
        )
        event = await subscription.get_message(ignore_subscribe_messages=True, timeout=2)
        assert event is not None
        assert json.loads(event["data"])["d"] == {**data, "generation": 2}
        assert await redis.get(f"presence:published:{topic}:{domain}:7") == "2"


async def test_reseeding_preserves_a_due_presence_transition(redis_scope, monkeypatch) -> None:
    from datetime import UTC, datetime, timedelta
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from app.chat import presence_control

    redis, domain = redis_scope
    key = f"presence:transitions:{domain}"
    monkeypatch.setattr(presence_control, "PRESENCE_TRANSITIONS_KEY", key)
    monkeypatch.setattr(presence_control, "PRESENCE_TRANSITIONS_SEEDED_KEY", f"{key}:seeded")
    now = datetime(2026, 11, 26, 12, tzinfo=UTC)
    later = now + timedelta(hours=1)
    preferences = {
        "presence_control": {"timed_status": "idle", "timed_expires_at": later.isoformat()}
    }
    session = AsyncMock()
    session.__aenter__.return_value = session
    session.execute.return_value = SimpleNamespace(
        all=lambda: [(7, domain, preferences), (8, domain, preferences)]
    )
    await redis.zadd(key, {f"{domain}:7": now.timestamp()})
    assert await presence_control.seed_presence_transitions(redis, lambda: session, now) == 1
    assert await redis.zrange(key, 0, -1, withscores=True) == [
        (f"{domain}:7", now.timestamp()),
        (f"{domain}:8", later.timestamp()),
    ]


@pytest.mark.asyncio
async def test_call_lua_rejects_caller_reaccept_and_completes_declines_atomically(
    redis_scope,
    monkeypatch,
) -> None:
    redis, domain = redis_scope
    settings = get_settings()
    caller, first, second = (f"{user}@{domain}" for user in (7, 8, 9))
    record = {
        "id": "10",
        "channel_id": "20",
        "channel_domain": domain,
        "authority_domain": domain,
        "room": "d.20.10",
        "state": "ringing",
        "created_at": 1000,
        "ended_at": None,
        "caller": caller,
        "participants": [caller, first, second],
    }
    assert await create_call(redis, record, {caller, first, second}, settings, accepted={caller})
    monkeypatch.setattr("app.voice.state.time.time", lambda: 1001)
    assert await call_recipient_is_ringing(redis, 10, domain, f"20@{domain}", first)
    assert not await call_recipient_is_ringing(redis, 10, domain, f"20@{domain}", caller)
    assert not await call_recipient_is_ringing(redis, 10, domain, f"21@{domain}", first)
    assert await transition_call(redis, domain, 10, caller, "accept", settings, now=1001) == (
        False,
        False,
        "accepted",
    )
    assert (await get_call(redis, domain, 10))["state"] == "ringing"
    results = await asyncio.gather(
        *(
            transition_call(redis, domain, 10, participant, "decline", settings, now=1002)
            for participant in (first, second)
        )
    )
    assert all(accepted and changed for accepted, changed, _ in results)
    assert not await call_recipient_is_ringing(redis, 10, domain, f"20@{domain}", first)
    terminal = await get_call(redis, domain, 10)
    assert terminal["state"] == "ended" and terminal["ended_at"] == 1002
    assert await redis.scard(f"{call_key(domain, 10)}:declined") == 2
    replay = await transition_call(redis, domain, 10, second, "decline", settings, now=1003)
    assert replay == (True, False, terminal)
    assert 0 < await redis.ttl(call_key(domain, 10)) <= settings.voice_call_ttl_seconds


@pytest.mark.asyncio
async def test_dm_call_ends_after_uninterrupted_solo_session(redis_scope) -> None:
    redis, domain = redis_scope
    settings = get_settings().model_copy(update={"domain": domain})
    room = "d.20.10"
    occupants = [
        Occupant(
            identity=f"{user}@{domain}",
            user_id=user,
            user_domain=domain,
            room=room,
            guild_id=None,
            channel_id="20",
            joined_at=1000,
        )
        for user in ("7", "8")
    ]
    caller, guest = occupants
    record = {
        "id": "10",
        "channel_id": "20",
        "channel_domain": domain,
        "authority_domain": domain,
        "room": room,
        "state": "active",
        "created_at": 1000,
        "ended_at": None,
        "caller": caller.identity,
        "participants": [o.identity for o in occupants],
    }
    assert await create_call(redis, record, {o.identity for o in occupants}, settings)

    async def check(now: int, sid: str = "session-a") -> bool:
        _, changed, _ = await transition_call(
            redis,
            domain,
            10,
            caller.identity,
            "check_alone",
            settings,
            now=now,
            solo_session_id=sid,
        )
        return changed

    assert await admit_occupant(redis, domain, caller, user_limit=0, bypass_limit=True)
    assert not await check(1000)
    assert not await check(1000 + DM_CALL_ALONE_SECONDS - 1)
    # A brief guest visit between coordinator passes starts a fresh grace period.
    assert await admit_occupant(redis, domain, guest, user_limit=0, bypass_limit=True)
    await remove_occupant(redis, domain, room, guest.identity)
    reset = 1000 + DM_CALL_ALONE_SECONDS
    assert not await check(reset)
    assert not await check(reset + DM_CALL_ALONE_SECONDS, "session-b")
    assert await check(reset + 2 * DM_CALL_ALONE_SECONDS, "session-b")
    assert (await get_call(redis, domain, 10))["state"] == "ended"
    assert await get_active_call(redis, domain, 20) is None


@pytest.mark.asyncio
async def test_dm_call_leave_keeps_call_open_until_last_participant_leaves(redis_scope) -> None:
    redis, domain = redis_scope
    settings = get_settings().model_copy(update={"domain": domain})
    room = "d.21.11"
    caller, guest = [
        Occupant(
            identity=f"{user}@{domain}",
            user_id=user,
            user_domain=domain,
            room=room,
            guild_id=None,
            channel_id="21",
            joined_at=1000,
        )
        for user in ("7", "8")
    ]
    record = {
        "id": "11",
        "channel_id": "21",
        "channel_domain": domain,
        "authority_domain": domain,
        "room": room,
        "state": "active",
        "created_at": 1000,
        "ended_at": None,
        "caller": caller.identity,
        "participants": [caller.identity, guest.identity],
    }
    assert await create_call(redis, record, {caller.identity, guest.identity}, settings)
    assert await admit_occupant(redis, domain, caller, user_limit=0, bypass_limit=True)
    assert await admit_occupant(redis, domain, guest, user_limit=0, bypass_limit=True)

    # Guest leaves while caller is still in the room: call stays active.
    accepted, changed, updated = await transition_call(
        redis, domain, 11, guest.identity, "leave", settings, now=1010
    )
    assert accepted and not changed
    assert isinstance(updated, dict) and updated["state"] == "active"
    await remove_occupant(redis, domain, room, guest.identity)
    assert (await get_active_call(redis, domain, 21)) is not None

    # Caller is the last participant and leaves: call ends immediately.
    accepted, changed, terminal = await transition_call(
        redis, domain, 11, caller.identity, "leave", settings, now=1020
    )
    assert accepted and changed
    assert isinstance(terminal, dict) and terminal["state"] == "ended"
    assert await get_active_call(redis, domain, 21) is None


@pytest.mark.asyncio
async def test_dispatch_lua_preserves_empty_arrays_in_live_and_retained_events(redis_scope) -> None:
    from app.chat.events import publish_dispatch

    redis, domain = redis_scope
    topic = f"guild:{domain}:42"
    data = {
        "id": "9007199254740993",
        "attachments": [],
        "mention_user_refs": [],
        "nested": {"items": []},
    }
    async with redis.pubsub() as subscription:
        await subscription.subscribe(f"dispatch:{topic}")
        assert (await subscription.get_message(timeout=2))["type"] == "subscribe"
        for sequence in (1, 2):
            published = await publish_dispatch(redis, topic, "MESSAGE_CREATE", data)
            assert published["d"] == data
            assert published["topic_seq"] == sequence
            live = await subscription.get_message(ignore_subscribe_messages=True, timeout=2)
            assert json.loads(live["data"]) == published
            retained = await redis.xrevrange(f"dispatch:stream:{topic}", count=1)
            assert json.loads(retained[0][1]["event"]) == published


@pytest.mark.asyncio
async def test_remote_presence_lua_preserves_payload_and_rejects_older_generation(
    redis_scope,
) -> None:
    from app.chat.presence import encode_presence_state
    from app.federation.presence import SET_REMOTE_PRESENCE_SCRIPT

    redis, domain = redis_scope
    handle = f"{domain}:7"
    keys = (f"presence:generation:{handle}", f"presence:{handle}", "presence:expirations")
    observed_at = 1_789_956_123_456_789
    for generation, status, activities in (
        (observed_at, "online", [{"name": "Game", "type": 0}]),
        (observed_at + 1, "idle", []),
    ):
        encoded = encode_presence_state(
            status, activities, None, False, generation=generation, expires_at=1140
        )
        assert (
            await redis.eval(
                SET_REMOTE_PRESENCE_SCRIPT, 3, *keys, generation, encoded, 1140, handle
            )
            == 1
        )
        assert await redis.get(keys[1]) == encoded
        assert json.loads(await redis.get(keys[1]))["activities"] == activities
    assert await redis.eval(SET_REMOTE_PRESENCE_SCRIPT, 3, *keys, 1, "{}", 1000, handle) == 0
    assert await redis.get(keys[0]) == str(observed_at + 1)
    assert await redis.get(keys[1]) == encoded
    assert await redis.zscore(keys[2], handle) == 1140
    generation = await gateway.claim_expired_presence(redis, handle, 1140)
    assert generation == observed_at + 2
    assert await gateway.finalize_expired_presence(redis, handle, generation, 1140)
    assert await redis.get(keys[1]) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("room", ["d.10.20", "g.10.20"])
async def test_voice_replacement_is_atomic_and_fences_late_disconnects(redis_scope, room) -> None:
    redis, domain = redis_scope
    identity = f"7@{domain}"
    common = redis, domain, identity

    async def claim(new, old=None, target=room, kind="mobile", recovery=None):
        return await claim_voice_connection(
            *common,
            connection_id=new * 43,
            room=target,
            client_kind=kind,
            previous_connection_id=old * 43 if old else None,
            recovery_generation=recovery,
            takeover=False,
        )

    ok, generation, *_ = await claim("a")
    assert ok
    assert not (await claim("b", "a", target="g.10.21"))[0]
    assert not (await claim("b", "a", kind="web"))[0]
    assert not (await claim("b", "x"))[0]
    results = await asyncio.gather(claim("b", "a"), claim("c", "a"))
    assert sum(result[0] for result in results) == 1
    winner = "b" if results[0][0] else "c"
    assert not await release_voice_connection(
        *common, "a" * 43, room=room, generation=generation, client_kind="mobile"
    )
    assert await voice_connection_matches(
        *common, connection_id=winner * 43, room=room, generation=generation + 1
    )

    # Retrying a lost grant response must not rotate a second time.
    recovered = await claim("e", winner, recovery=generation + 1)
    assert recovered[0] and recovered[1] == generation + 2
    assert (await claim("e", winner, recovery=generation + 1))[:2] == recovered[:2]

    # A server-side removal must win even when no terminal event reached the app.
    await bump_generation(redis, domain, room, identity)
    await release_voice_connection(*common, "e" * 43, room=room, client_kind="mobile")
    assert not (await claim("d", "e", recovery=generation + 2))[0]
    assert (await claim("d"))[0]


@pytest.mark.asyncio
async def test_history_sweep_reserves_once_and_preserves_worker_backoff(redis_scope, monkeypatch):
    from app import tasks

    redis, domain = redis_scope
    key = f"history:{domain}"
    member = f"42@{domain}:7"
    monkeypatch.setattr(tasks, "HISTORY_RETRY_KEY", key)
    calls = []

    async def enqueue(*args):
        calls.append(args)
        # Simulate a worker setting a long delay before the enqueue reply.
        await redis.zadd(key, {member: 9_000_000})
        return True

    monkeypatch.setattr(tasks, "enqueue_best_effort", enqueue)
    await redis.zadd(key, {member: 100})
    await asyncio.gather(
        *(tasks._enqueue_due_history_sync(redis, 42, domain, 7, 100) for _ in range(2))
    )
    assert calls == [(tasks.federation_history_sync, 42, domain, 7)]
    assert await redis.zscore(key, member) == 9_000_000

    async def fail(*args):
        return False

    monkeypatch.setattr(tasks, "enqueue_best_effort", fail)
    await tasks._enqueue_due_history_sync(redis, 42, domain, 7, 9_000_000)
    assert await redis.zscore(key, member) is None
