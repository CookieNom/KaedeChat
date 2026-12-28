"""Bound dead TCP peer detection without imposing a query or stream deadline."""

import socket
import sys
from typing import Any

from redis.asyncio import Redis

# Linux applies USER_TIMEOUT to unacknowledged writes. Keepalives also
# cover the case where a peer acknowledged a request before disappearing.
_KEEPALIVE: dict[int, int] = {}
if sys.platform == "linux":
    _KEEPALIVE = {
        socket.TCP_KEEPIDLE: 15,
        socket.TCP_KEEPINTVL: 5,
        socket.TCP_KEEPCNT: 3,
        socket.TCP_USER_TIMEOUT: 30_000,
    }


def configure_postgres_socket(connection: Any, _record: object) -> None:
    # asyncpg exposes its asyncio transport only through this internal field.
    # Unix sockets and other drivers have no TCP options to configure.
    transport = getattr(connection.driver_connection, "_transport", None)
    sock = transport.get_extra_info("socket") if transport is not None else None
    if sock is None or sock.family not in (socket.AF_INET, socket.AF_INET6):
        return
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
    for key, value in _KEEPALIVE.items():
        sock.setsockopt(socket.IPPROTO_TCP, key, value)


BROKER_TCP: dict[str, Any] = {"socket_keepalive": True, "socket_keepalive_options": _KEEPALIVE}


def broker_client(url: str, *, decode_responses: bool = False) -> Any:
    return Redis.from_url(url, decode_responses=decode_responses, **BROKER_TCP)
