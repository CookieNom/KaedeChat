import pytest
from pydantic import SecretStr
from starlette.requests import HTTPConnection

from app.core.proxy import connection_client_ip, resolve_client_ip
from app.core.settings import Settings


def test_authenticated_proxy_address_is_used() -> None:
    assert (
        resolve_client_ip(
            supplied_secret="secret",
            configured_secret="secret",
            forwarded_for="2001:0db8::1",
            direct_host="127.0.0.1",
        )
        == "2001:db8::1"
    )


def test_unauthenticated_or_unsanitized_forwarding_is_rejected() -> None:
    arguments = {
        "configured_secret": "secret",
        "forwarded_for": "198.51.100.4",
        "direct_host": "127.0.0.1",
    }
    assert resolve_client_ip(supplied_secret="wrong", **arguments) == "127.0.0.1"
    assert (
        resolve_client_ip(
            supplied_secret="secret",
            configured_secret="secret",
            forwarded_for="198.51.100.4, 10.0.0.1",
            direct_host="127.0.0.1",
        )
        == "127.0.0.1"
    )


def test_invalid_direct_address_is_unknown() -> None:
    assert (
        resolve_client_ip(
            supplied_secret=None,
            configured_secret=None,
            forwarded_for=None,
            direct_host="not-an-address",
        )
        == "unknown"
    )


@pytest.mark.parametrize("protocol", ["http", "websocket"])
def test_only_one_authenticated_address_is_trusted(protocol: str) -> None:
    settings = Settings.model_construct(proxy_secret=SecretStr("secret"))
    secret = (b"x-kaede-proxy-secret", b"secret")
    address = (b"x-forwarded-for", b"198.51.100.4")

    def peer(*headers: tuple[bytes, bytes]) -> str:
        connection = HTTPConnection(
            {"type": protocol, "client": ("127.0.0.1", 1234), "headers": list(headers)}
        )
        return connection_client_ip(connection, settings)

    assert peer(secret, address) == "198.51.100.4"
    assert peer(secret, address, (address[0], b"192.0.2.1")) == "127.0.0.1"
    assert peer(secret, address, (secret[0], b"wrong")) == "127.0.0.1"
    assert peer((secret[0], b"\xff"), address) == "127.0.0.1"
    assert peer(secret, (address[0], b"fe80::1%eth0")) == "127.0.0.1"
    settings.proxy_secret = SecretStr("")
    assert peer((secret[0], b""), address) == "127.0.0.1"
