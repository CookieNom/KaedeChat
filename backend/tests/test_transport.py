"""Inspect real sockets so driver upgrades cannot silently disable dead peer detection."""

import os
import socket
import sys

import pytest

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


async def test_broker_socket():
    if not (url := os.getenv("TEST_REDIS_URL")):
        pytest.skip("requires disposable Dragonfly")
    async with broker_client(url) as client, client.client() as single:
        assert await single.ping()
        assert_dead_peer_detection(single.connection._writer.get_extra_info("socket"))
