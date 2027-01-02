"""Inspect real sockets so driver upgrades cannot silently disable dead peer detection."""

import asyncio
import os
import socket
import sys

import pytest
from redis.asyncio import Redis
from redis.exceptions import ReadOnlyError
from redis.exceptions import TimeoutError as RedisTimeoutError

from app.core import task_worker
from app.core.transport import broker_client
from app.db.session import create_engine_and_sessionmaker

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux TCP policy")


def assert_dead_peer_detection(sock):
    assert sock.getsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE)
    idle = sock.getsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPIDLE)
    interval = sock.getsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPINTVL)
    retries = sock.getsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPCNT)
    assert 0 < idle + interval * retries <= 60
    assert 0 < sock.getsockopt(socket.IPPROTO_TCP, socket.TCP_USER_TIMEOUT) <= 60_000


@pytest.mark.postgres
async def test_pooled_postgres_socket():
    if not (url := os.getenv("TEST_DATABASE_URL")):
        pytest.skip("requires disposable PostgreSQL")
    engine, _ = create_engine_and_sessionmaker(url)
    try:
        async with engine.connect() as connection:
            raw = await connection.get_raw_connection()
            sock = raw.driver_connection._transport.get_extra_info("socket")
            if sock.family == socket.AF_UNIX:
                pytest.skip("requires TCP")
            assert_dead_peer_detection(sock)
    finally:
        await engine.dispose()


@pytest.mark.postgres
async def test_web_pool_reuses_capacity_after_saturation():
    if not (url := os.getenv("TEST_DATABASE_URL")):
        pytest.skip("requires disposable PostgreSQL")
    engine, _ = create_engine_and_sessionmaker(url, pool_size=1, max_overflow=0)
    try:
        async with engine.connect() as first:
            with pytest.raises(TimeoutError):
                async with asyncio.timeout(0.2), engine.connect():
                    pytest.fail("unexpected extra PostgreSQL connection")
            raw = await first.get_raw_connection()
            original = raw.driver_connection
        async with engine.connect() as reused:
            assert (await reused.get_raw_connection()).driver_connection is original
    finally:
        await engine.dispose()


async def test_broker_socket():
    if not (url := os.getenv("TEST_REDIS_URL")):
        pytest.skip("requires disposable Dragonfly")
    async with broker_client(url) as client, client.client() as single:
        assert await single.ping()
        assert_dead_peer_detection(single.connection._writer.get_extra_info("socket"))


@pytest.mark.parametrize("worker", [False, True])
async def test_demoted_connection_is_discarded_without_replaying_write(redis_scope, worker):
    redis, key = redis_scope
    url = os.environ["TEST_REDIS_URL"]
    if worker:
        client = Redis.from_pool(task_worker.WorkerBroker(url).connection_pool)
    else:
        client = broker_client(url)
    async with client, client.client() as single:
        # A reachable former primary can keep returning READONLY on the old
        # socket even after the stable endpoint points at its replacement.
        with pytest.raises(ReadOnlyError):
            await single.eval(
                "redis.call('INCR', KEYS[1]); return redis.error_reply('READONLY demoted')",
                1,
                key,
            )
        assert await redis.get(key) == "1"
        assert not single.connection.is_connected
        assert await single.incr(key) == 2


async def test_worker_exits_stalled_read_even_if_peer_still_accepts_tcp(redis_scope, monkeypatch):
    redis, stream = redis_scope
    monkeypatch.setattr(task_worker, "STREAM_REPLY_GRACE", 0.2)
    broker = task_worker.WorkerBroker(
        os.environ["TEST_REDIS_URL"], queue_name=stream, xread_block=50
    )
    await broker.startup()
    # The server accepts the read but the reply never reaches the worker.
    broker.block = 0
    messages = broker.listen()
    try:
        async with asyncio.timeout(3):
            with pytest.raises(RedisTimeoutError):
                await anext(messages)
            await redis.xadd(stream, {"data": "after recovery"})
            # Redis can assign the entry to the disconnected reader. Exercise
            # immediate reclaim in this test instead of waiting the production lease.
            broker.idle_timeout = 0
            broker.block = 50
            replacement = broker.listen()
            try:
                message = await anext(replacement)
                assert message.data == b"after recovery"
                await message.ack()
                assert await redis.xlen(stream) == 0
            finally:
                await replacement.aclose()
    finally:
        await messages.aclose()
        await broker.shutdown()
