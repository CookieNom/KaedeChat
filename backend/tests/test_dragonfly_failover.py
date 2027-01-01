"""Opt-in Linux Docker drill. Never operates on a configured application broker."""

from __future__ import annotations

import asyncio
import json
import os
import secrets
import time
from contextlib import AsyncExitStack, ExitStack, suppress
from pathlib import Path

import pytest
from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.core.snowflake import LEASE_TTL_SECONDS, SnowflakeGenerator, WorkerLease
from app.core.task_worker import WorkerBroker
from app.core.transport import broker_client


@pytest.fixture
def stores():
    if os.getenv("TEST_DRAGONFLY_FAILOVER") != "1":
        pytest.skip("requires disposable local Docker brokers")
    import docker

    images = Path(__file__).resolve().parents[2] / "deploy/server-images.json"
    password = secrets.token_hex(32)
    with ExitStack() as cleanup:
        engine = docker.DockerClient(base_url="unix:///var/run/docker.sock")
        cleanup.callback(engine.close)
        image = engine.images.get(json.loads(images.read_text())["dragonfly"])

        def start():
            container = engine.containers.run(
                image.id,
                [
                    "--force_epoll",
                    "--proactor_threads=2",
                    "--maxmemory=512mb",
                    "--dbfilename=",
                    "--noversion_check",
                    f"--requirepass={password}",
                    f"--masterauth={password}",
                ],
                detach=True,
                network="bridge",
                tmpfs={"/data": "size=64m"},
                ports={"6379/tcp": ("127.0.0.1", None)},
                mem_limit="1g",
            )
            cleanup.callback(container.remove, force=True, v=True)
            container.reload()
            return container, int(container.ports["6379/tcp"][0]["HostPort"])

        yield start(), start(), password


class Endpoint:
    """Stable loopback endpoint. No forwarding until the promoted node is writable."""

    def __init__(self, port: int):
        self.port: int | None = port
        self.drop_replies = False

    async def accept(self, reader, writer):
        async def forward(source, target):
            try:
                while chunk := await source.read(65536):
                    if target is writer and self.drop_replies:
                        continue
                    target.write(chunk)
                    await target.drain()
            finally:
                target.close()

        try:
            if self.port is not None:
                upstream, connection = await asyncio.open_connection("127.0.0.1", self.port)
                await asyncio.gather(forward(reader, connection), forward(upstream, writer))
        except OSError:
            pass
        finally:
            writer.close()


async def ready(store):
    async with asyncio.timeout(20):
        while True:
            with suppress(RedisError):
                if await store.ping():
                    return
            await asyncio.sleep(0.1)


async def test_fenced_promotion_and_cold_restart(stores):
    from app import gateway
    from app.auth.tokens import AccessGrant, AccessTokenStore
    from app.db.models import User

    (primary, port), (standby, alternate), password = stores
    endpoint = Endpoint(port)
    async with AsyncExitStack() as stack, asyncio.timeout(420):
        listener = await stack.enter_async_context(
            await asyncio.start_server(endpoint.accept, "127.0.0.1", 0)
        )
        url = f"redis://:{password}@127.0.0.1:{listener.sockets[0].getsockname()[1]}/0"
        client = await stack.enter_async_context(broker_client(url))
        replica = await stack.enter_async_context(
            Redis(host="127.0.0.1", port=alternate, password=password)
        )
        await asyncio.gather(ready(client), ready(replica))
        ip = primary.attrs["NetworkSettings"]["Networks"]["bridge"]["IPAddress"]
        await replica.execute_command("REPLICAOF", ip, 6379)
        async with asyncio.timeout(30):
            while True:
                if (await replica.info("replication")).get("master_link_status") == "up":
                    break
                await asyncio.sleep(0.2)

        queue = "taskiq:role:fixture"
        await client.xgroup_create(queue, "taskiq", id="0", mkstream=True)
        for payload in ["pending", "unread"]:
            await client.xadd(queue, {"data": payload})
        await client.xreadgroup("taskiq", "failed", {queue: ">"}, count=1)

        async def stream_state(db):
            return (
                await db.xrange(queue),
                await db.xinfo_groups(queue),
                await db.xpending(queue, "taskiq"),
            )

        expected_state = await stream_state(client)
        async with asyncio.timeout(15):
            while True:
                if await stream_state(replica) == expected_state:
                    break
                await asyncio.sleep(0.2)
        print("Pending and unread work replicated", flush=True)

        sessions = await stack.enter_async_context(broker_client(url, decode_responses=True))
        tokens = AccessTokenStore(sessions, ttl_seconds=600)

        async def identify(user_id, prefix):
            user = User(id=user_id, origin_domain="lab.test", is_local=True, username=f"u{user_id}")
            session_id = f"{prefix}-{user.id}"
            grant = AccessGrant(user.id, user.origin_domain, f"auth-{session_id}")
            token = await tokens.issue(grant)
            assert await gateway.claim_user_gateway_session(sessions, user, session_id)
            await gateway.store_gateway_session(sessions, session_id, user, grant.session_id, [])
            return user, session_id, grant, token

        async def reconnect(entry, intact):
            user, session, grant, token = entry
            assert await tokens.get(token) == (grant if intact else None)
            assert (
                await gateway.resume_user_gateway_session(
                    sessions, user, session, grant.session_id, "new-owner"
                )
                is intact
            )

        async def burst(prefix):
            return await asyncio.gather(*(identify(i, prefix) for i in range(1, 33)))

        established = await burst("initial")
        leases = await asyncio.gather(WorkerLease.acquire(client), WorkerLease.acquire(client))
        generators = [SnowflakeGenerator(lease) for lease in leases]
        for generator in generators:
            generator.start_heartbeat()
            stack.push_async_callback(generator.close)
        minted = set()

        async def traffic():
            for _ in range(1000):
                for identifier in await asyncio.gather(*(g.mint() for g in generators)):
                    assert identifier not in minted
                    minted.add(identifier)

        async def interrupt(container):
            endpoint.port = None
            killing = asyncio.create_task(asyncio.to_thread(container.kill))
            try:
                while any(g.available for g in generators):
                    for generator in generators:
                        try:
                            identifier = await generator.mint()
                        except RuntimeError:
                            assert not generator.available
                        else:
                            assert identifier not in minted
                            minted.add(identifier)
            finally:
                await killing
            await asyncio.to_thread(container.reload)
            assert container.status == "exited"

        async def recover(target_port):
            start = time.monotonic()
            for generator in generators:
                with pytest.raises(RuntimeError, match="lease"):
                    await generator.mint()
                assert not generator.available
            endpoint.port = target_port
            await ready(client)
            for generator in generators:
                with pytest.raises(RuntimeError, match="lease"):
                    await generator.assert_ready()
            while not all(g.available for g in generators):
                if time.monotonic() - start < LEASE_TTL_SECONDS:
                    assert not any(g.available for g in generators)
                await asyncio.sleep(0.1)
            elapsed = time.monotonic() - start
            assert elapsed >= LEASE_TTL_SECONDS
            await traffic()
            print(f"Recovered after {elapsed:.1f}s, {len(minted)} unique IDs", flush=True)

        await traffic()
        # The broker still accepts renewals and TCP keepalives, but no
        # application response gets back to the issuer.
        endpoint.drop_replies = True
        async with asyncio.timeout(30):
            outcomes = await asyncio.gather(*(g.mint() for g in generators), return_exceptions=True)
        assert all(isinstance(outcome, RuntimeError) for outcome in outcomes)
        assert all(lease.lost for lease in leases)
        endpoint.drop_replies = False
        await recover(port)
        print("Recovered from lost broker replies", flush=True)

        await interrupt(primary)
        await replica.execute_command("REPLICAOF", "NO", "ONE")
        assert (await replica.info("replication"))["role"] == "master"
        await recover(alternate)
        assert all(lease.lost for lease in leases)
        assert await stream_state(client) == expected_state
        await asyncio.gather(*(reconnect(entry, True) for entry in established))
        print("32 replicated sessions resumed", flush=True)
        worker = WorkerBroker(url, queue_name=queue, idle_timeout=1)
        await worker.startup()
        stack.push_async_callback(worker.shutdown)
        messages = worker.listen()
        stack.push_async_callback(messages.aclose)
        for expected in [b"pending", b"unread"]:
            message = await asyncio.wait_for(anext(messages), timeout=5)
            assert message.data == expected
            await message.ack()
        assert await client.xlen(queue) == 0
        assert (await client.xpending(queue, "taskiq"))["pending"] == 0
        print("Recovered and acknowledged both entries", flush=True)

        await interrupt(standby)
        await asyncio.to_thread(standby.start)
        await asyncio.to_thread(standby.reload)
        alternate = int(standby.ports["6379/tcp"][0]["HostPort"])
        async with Redis(host="127.0.0.1", port=alternate, password=password) as empty:
            await ready(empty)
            assert await empty.dbsize() == 0
        await recover(alternate)
        started = time.monotonic()
        await asyncio.gather(*(reconnect(entry, False) for entry in established))
        fresh = await burst("fresh")
        await asyncio.gather(*(reconnect(entry, True) for entry in fresh))
        print(f"32 cold sessions replaced in {time.monotonic() - started:.2f}s", flush=True)
