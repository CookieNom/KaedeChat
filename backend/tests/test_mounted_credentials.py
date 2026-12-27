import os

import pytest

from app.core import credential_file, credentials

from .test_settings import settings


def test_mounted_secret_is_read_at_startup_only(monkeypatch, tmp_path):
    monkeypatch.setattr(credential_file, "ROOT", tmp_path)
    key = "KAEDE_ADMIN_TOKEN"
    path = tmp_path / "admin_token"
    monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv(key + "_FILE", str(path))
    for data in (None, b"", b"\xff", b"a\0b"):
        if data is not None:
            path.write_bytes(data)
        with pytest.raises(ValueError, match="KAEDE_ADMIN_TOKEN_FILE"):
            settings()
    path.write_bytes(b"  first\r\nsecond\n")
    assert credential_file.read_credential(key, str(path)) == "  first\r\nsecond\n"
    path.write_text("x" * 64)
    first = settings()
    path.write_text("y" * 64)
    assert first.admin_token.get_secret_value() == "x" * 64
    assert settings().admin_token.get_secret_value() == "y" * 64
    assert key not in os.environ
    monkeypatch.setenv(key, "z" * 64)
    with pytest.raises(ValueError, match="conflicting sources") as exc:
        settings()
    assert "z" * 64 not in str(exc.value)


def test_mounted_secret_rejects_escape_and_non_secret_settings(monkeypatch, tmp_path):
    root = tmp_path / "mount"
    root.mkdir()
    monkeypatch.setattr(credential_file, "ROOT", root)
    outside = tmp_path / "outside"
    outside.write_text("private")
    (root / "key").symlink_to(outside)
    with pytest.raises(ValueError, match="requires a readable"):
        credential_file.read_credential("KAEDE_SECRET_KEY_FILE", str(root / "key"))
    monkeypatch.setenv("KAEDE_DOMAIN_FILE", str(root / "key"))
    with pytest.raises(ValueError, match="unknown Kaede"):
        settings()


def test_service_preflight_resolves_external_files_without_export(monkeypatch, tmp_path):
    monkeypatch.setattr(credential_file, "ROOT", tmp_path)
    path = tmp_path / "edge"
    path.write_text("opaque")
    monkeypatch.delenv("KAEDE_EDGE_SECRET", raising=False)
    monkeypatch.setenv("KAEDE_EDGE_SECRET_FILE", str(path))
    assert credentials.preflight_values(settings())["KAEDE_EDGE_SECRET"] == "opaque"
    assert "KAEDE_EDGE_SECRET" not in os.environ
    monkeypatch.setenv("KAEDE_EDGE_SECRET", "direct")
    with pytest.raises(ValueError, match="conflicting sources"):
        credentials.preflight_values(settings())


def test_legacy_turnstile_alias_accepts_files(monkeypatch, tmp_path):
    monkeypatch.setattr(credential_file, "ROOT", tmp_path)
    path = tmp_path / "turnstile"
    path.write_text("x" * 32)
    monkeypatch.delenv("TURNSTILE_SECRET", raising=False)
    monkeypatch.setenv("TURNSTILE_SECRET_FILE", str(path))
    assert settings().turnstile_secret.get_secret_value() == "x" * 32
    monkeypatch.setenv("TURNSTILE_SECRET", "y" * 32)
    with pytest.raises(ValueError, match="conflicting sources"):
        settings()
