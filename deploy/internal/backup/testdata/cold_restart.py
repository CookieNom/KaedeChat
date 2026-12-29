"""Exercise the running API and gateway across broker or database failures."""

import asyncio
import json
import secrets
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from redis import Redis
from redis.exceptions import ConnectionError, TimeoutError
from websockets.sync.client import connect

from app.auth.security import hash_password
from app.core.gateway_ops import GatewayOp
from app.core.settings import get_settings
from app.db.models import User
from app.db.session import create_engine_and_sessionmaker

settings = get_settings()
assert settings.domain == "cold.example.org"
url = settings.dragonfly_url.get_secret_value()
cnpg = sys.argv[1] == "cnpg"
if cnpg:
    assert urlsplit(settings.database_url.get_secret_value()).hostname == "kaede-pg-rw"
assert urlsplit(url).hostname == ("127.0.0.1" if cnpg else "dragonfly")
gateway = "127.0.0.1" if cnpg else "gateway"
broker = Redis.from_url(url, socket_timeout=3)
api = httpx.Client(
    base_url="http://127.0.0.1:8000",
    trust_env=False,
    timeout=10,
    headers={"X-Kaede-Client": "mobile"},
)
names = ("alice", "bob")


async def seed(password):
    engine, factory = create_engine_and_sessionmaker(
        settings.database_url.get_secret_value()
    )
    async with factory.begin() as db:
        for i, name in enumerate(names, 101):
            db.add(
                User(
                    id=i,
                    origin_domain=settings.domain,
                    username=name,
                    is_local=True,
                    account_type="human",
                    password_hash=hash_password(password),
                    password_kdf_version=2,
                    password_auth_salt=secrets.token_bytes(16),
                    e2ee_vault_salt=secrets.token_bytes(16),
                    email=name + "@example.org",
                    email_verified_at=datetime.now(UTC),
                )
            )
    await engine.dispose()


def request(path, token=None, data=None, status=200):
    api.cookies.clear()
    response = api.request(
        "GET" if data is None else "POST",
        "/api/v1/" + path,
        headers={"Authorization": "Bearer " + token} if token else {},
        json=data,
    )
    assert response.status_code == status, (
        path.split("/")[0],
        response.status_code,
    )
    return response.json()


async def verify_worker():
    from app.tasks import expire_custom_statuses

    engine, factory = create_engine_and_sessionmaker(
        settings.database_url.get_secret_value()
    )
    try:
        async with factory.begin() as db:
            user = await db.get(User, (101, settings.domain))
            user.custom_status = "expired"
            user.custom_status_expires_at = datetime.now(UTC)
            version = user.profile_version
        # No scheduler is running. Only the recovered consumer can apply this update.
        await expire_custom_statuses.kiq()
        for _ in range(60):
            async with factory() as db:
                user = await db.get(User, (101, settings.domain))
                if user.custom_status is None and user.profile_version == version + 1:
                    return
            await asyncio.sleep(1)
        raise AssertionError("worker did not process the status expiry")
    finally:
        await engine.dispose()


def login(name, password):
    return request(
        "auth/login",
        data={"identifier": name, "password": password, "password_kdf_version": 2},
    )


def socket(token):
    ws = connect(
        f"ws://{gateway}:8001/gateway?v=1&encoding=json",
        origin=settings.app_url.rstrip("/"),
        additional_headers={"Cookie": "kc_access=" + token},
        open_timeout=10,
        close_timeout=3,
        proxy=None,
    )
    assert json.loads(ws.recv(timeout=10))["op"] == GatewayOp.HELLO
    return ws


def deliver(alice, bob, guild_id, channel, content):
    with socket(bob) as ws:
        ws.send(json.dumps({"op": GatewayOp.IDENTIFY, "d": {}}))
        ready = json.loads(ws.recv(timeout=10))
        assert ready.get("t") == "READY", ready.get("op")
        assert ready["d"]["user"]["username"] == "bob"
        assert [g["id"] for g in ready["d"]["guilds"]] == [guild_id]
        message = request(
            f"channels/{channel}/messages",
            alice,
            {"content": content, "client_nonce": secrets.token_hex(10)},
        )
        until = time.monotonic() + 15
        while True:
            event = json.loads(ws.recv(timeout=max(0, until - time.monotonic())))
            if event.get("t") == "MESSAGE_CREATE":
                assert (
                    event["d"]["id"] == message["id"]
                    and event["d"]["content"] == content
                )
                return {
                    "session_id": ready["d"]["session_id"],
                    "seq": event["s"],
                }, message["id"]


def create_chat():
    password = secrets.token_urlsafe(32)
    asyncio.run(seed(password))
    alice = login("alice", password)["access_token"]
    session = login("bob", password)
    bob = session["access_token"]
    guild = request("guilds", alice, {"name": "Recovery"}, 201)
    channel = guild["channels"][0]["id"]
    invite = request(
        f"guilds/{guild['id']}/invites", alice, {"channel_id": channel, "max_uses": 1}
    )
    request("invites/" + invite["code"], bob, {})
    return password, alice, session, guild["id"], channel


def before():
    password, alice, session, guild_id, channel = create_chat()
    bob = session["access_token"]
    resume, first = deliver(alice, bob, guild_id, channel, "before")
    assert broker.set("rehearsal:marker", "present")
    with socket(bob) as ws:
        ws.send(json.dumps({"op": GatewayOp.RESUME, "d": resume}))
        until = time.monotonic() + 10
        while True:
            event = json.loads(ws.recv(timeout=max(0, until - time.monotonic())))
            assert event["op"] != GatewayOp.INVALID_SESSION
            if event.get("t") == "RESUMED":
                break
    print(
        json.dumps(
            [
                password,
                guild_id,
                channel,
                resume,
                first,
                session["refresh_token"],
                bob,
            ]
        )
    )


def after():
    password, guild_id, channel, resume, first, refresh, old_token = json.load(
        sys.stdin
    )
    # Compose can return before the new broker accepts connections.
    deadline = time.monotonic() + 15
    while True:
        try:
            assert broker.ping()
            break
        except (ConnectionError, TimeoutError):
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.25)
    assert not broker.exists("rehearsal:marker")
    assert api.get("/health/live").status_code == 200
    assert api.get("/health/ready").status_code == 503
    until = time.monotonic() + 150
    while (
        api.get("/health/ready").status_code != 200
        or api.get("http://gateway:8001/health/ready").status_code != 200
    ):
        assert time.monotonic() < until, "application did not recover"
        time.sleep(1)
    request("users/@me", old_token, status=401)
    alice = login("alice", password)["access_token"]
    bob = request("auth/refresh", data={"refresh_token": refresh})["access_token"]
    with socket(bob) as ws:
        ws.send(json.dumps({"op": GatewayOp.RESUME, "d": resume}))
        assert json.loads(ws.recv(timeout=10))["op"] == GatewayOp.INVALID_SESSION
    history = request(f"channels/{channel}/messages", bob)
    assert any(m["id"] == first and m["content"] == "before" for m in history)
    _, second = deliver(alice, bob, guild_id, channel, "after")
    assert int(second) > int(first)
    asyncio.run(verify_worker())


def check_cnpg(phase):
    until = time.monotonic() + 90
    for port in (8000, 8001):
        while True:
            try:
                if api.get(f"http://127.0.0.1:{port}/health/ready").status_code == 200:
                    break
            except httpx.TransportError:
                pass
            assert time.monotonic() < until, f"service on port {port} did not recover"
            time.sleep(1)
    # Retain the original access tokens only inside this throwaway container.
    state = Path("/tmp/cnpg-chat.json")
    if phase == "before":
        _, alice, session, guild_id, channel = create_chat()
        bob = session["access_token"]
        previous = {}
    else:
        alice, bob, guild_id, channel, previous = json.loads(state.read_text())
    _, current = deliver(alice, bob, guild_id, channel, phase)
    assert current not in previous
    previous[current] = phase
    history = request(f"channels/{channel}/messages", bob)
    for message_id, content in previous.items():
        assert [m["id"] for m in history if m["content"] == content] == [message_id]
    state.touch(mode=0o600, exist_ok=True)
    state.write_text(json.dumps([alice, bob, guild_id, channel, previous]))
    print(
        f"Verified gateway delivery ({phase}) and history of {len(previous)} test posts"
    )


if cnpg:
    check_cnpg(sys.argv[2])
elif sys.argv[1] == "before":
    before()
else:
    after()
