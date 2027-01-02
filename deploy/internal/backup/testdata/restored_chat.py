"""Exercise the restored API in-process without publishing a listener."""

import secrets
import sys

from fastapi.testclient import TestClient

from app.api.auth import decode_password_salt
from app.core.settings import get_settings
from app.main import app
from scripts.verification import authentication_secret
from scripts.verify_media import garage_request

password = sys.stdin.buffer.read().hex()
history = "/api/v1/channels/207/messages"
media = f"/media/{get_settings().domain}/201/original"


def login(api, name):
    api.cookies.clear()
    lookup = api.post("/api/v1/auth/key-derivation", json={"identifier": name})
    assert lookup.status_code == 200, lookup.status_code
    salt = decode_password_salt(lookup.json()["auth_salt"])
    secret = authentication_secret(password, get_settings().domain, salt)
    response = api.post(
        "/api/v1/auth/login",
        headers={"X-Kaede-Client": "mobile"},
        json={"identifier": name, "password": secret, "password_kdf_version": 2},
    )
    assert response.status_code == 200, (name, response.status_code)
    api.cookies.clear()
    return {"Authorization": "Bearer " + response.json()["access_token"]}


with TestClient(app, follow_redirects=False) as api:
    refreshed = api.post(
        "/api/v1/auth/refresh",
        headers={"X-Kaede-Client": "mobile"},
        json={"refresh_token": "kc1_rt_" + password},
    )
    assert refreshed.status_code == (200 if sys.argv[1] == "handoff" else 401)
    owner = login(api, "recovery_probe")
    response = api.get(history, headers=owner)
    assert response.status_code == 200, response.status_code
    original = response.json()[0]
    assert original["id"] == "208" and original["content"] == "before backup"
    assert [item["id"] for item in original["attachments"]] == ["201"]

    redirect = api.get(media, headers=owner)
    assert redirect.status_code == 302, redirect.status_code
    download = garage_request(redirect.headers["location"], "GET")
    assert download.status_code == 200 and download.content == b"synthetic"

    outsider = login(api, "outsider")
    for path in (history, media):
        denied = api.get(path, headers=outsider)
        assert denied.status_code in (403, 404), (path, denied.status_code)

    sent = api.post(
        history,
        headers=owner,
        json={"content": "after restore", "client_nonce": secrets.token_hex(10)},
    )
    assert sent.status_code == 200, sent.status_code
    latest = api.get(history, headers=owner).json()[0]
    assert latest["id"] == sent.json()["id"] and latest["content"] == "after restore"
