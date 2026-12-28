import base64
import json
import re
from pathlib import Path

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from app.api.mobile_links import android_asset_links, apple_app_site_association
from app.core.settings import AUXILIARY_KAEDE_ENV, Settings

VALID_KEY = base64.urlsafe_b64encode(bytes(range(32))).decode()
VALID_FCM_ACCOUNT = base64.b64encode(
    json.dumps(
        {
            "type": "service_account",
            "project_id": "kaede-mobile",
            "client_email": "firebase@example.iam.gserviceaccount.com",
            "private_key": "-----BEGIN PRIVATE KEY-----\ntest\n-----END PRIVATE KEY-----\n",
            "token_uri": "https://oauth2.googleapis.com/token",
        }
    ).encode()
).decode()


def settings(**overrides: object) -> Settings:
    values: dict[str, object] = {
        "domain": "alpha.localhost",
        "environment": "test",
        "secret_key": VALID_KEY,
        "database_url": "postgresql+asyncpg://test:test@postgres/test",
        "dragonfly_url": "redis://dragonfly:6379/0",
        "media_s3_access_key": "GK00000000000000000000000000000000",
        "media_s3_secret_key": "0" * 64,
    }
    values.update(overrides)
    return Settings(**values)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "domain,valid",
    [("Chat.Example.COM.", True), ("Chat.Example.com.", True), ("chat.example.com..", False)],
)
def test_settings_normalize_domain_and_hide_secrets(domain: str, valid: bool) -> None:
    if not valid:
        with pytest.raises(ValidationError):
            settings(domain=domain)
        return
    configured = settings(domain=domain)
    assert configured.domain == "chat.example.com"
    assert VALID_KEY not in repr(configured)


def test_voice_region_catalog_is_typed_and_unambiguous() -> None:
    configured = settings(
        voice_regions=[
            {
                "id": "edge-eu-1",
                "name": "  Europe Edge  ",
                "optimal": True,
                "deprecated": False,
                "custom": True,
            }
        ]
    )
    assert configured.voice_regions[0].id == "edge-eu-1"
    assert configured.voice_regions[0].name == "Europe Edge"
    with pytest.raises(ValidationError, match="unique"):
        settings(
            voice_regions=[
                {"id": "edge", "name": "Edge"},
                {"id": "EDGE", "name": "Duplicate"},
            ]
        )
    with pytest.raises(ValidationError, match="at most one"):
        settings(
            voice_regions=[
                {"id": "one", "name": "One", "optimal": True},
                {"id": "two", "name": "Two", "optimal": True},
            ]
        )


@pytest.mark.asyncio
async def test_mobile_link_associations_are_configuration_backed() -> None:
    configured = settings(
        mobile_android_sha256_cert_fingerprints="AA:BB, CC:DD",
        mobile_ios_app_ids="TEAM.chat.kaede.mobile",
    )
    android = await android_asset_links(configured)
    apple = await apple_app_site_association(configured)
    assert android[0]["target"] == {
        "namespace": "android_app",
        "package_name": "chat.kaede.mobile",
        "sha256_cert_fingerprints": ["AA:BB", "CC:DD"],
    }
    assert apple["applinks"]["details"][0]["appIDs"] == ["TEAM.chat.kaede.mobile"]
    assert {component["/"] for component in apple["applinks"]["details"][0]["components"]} >= {
        "/applications/*",
        "/g/*",
        "/home/*",
    }


@pytest.mark.asyncio
async def test_mobile_link_associations_fail_closed_without_signing_ids() -> None:
    with pytest.raises(HTTPException) as android_error:
        await android_asset_links(settings())
    with pytest.raises(HTTPException) as apple_error:
        await apple_app_site_association(settings())
    assert android_error.value.status_code == 404
    assert apple_error.value.status_code == 404


def test_secret_must_be_32_bytes() -> None:
    with pytest.raises(ValidationError):
        settings(secret_key=base64.urlsafe_b64encode(b"short").decode())


def test_secret_must_use_the_url_safe_base64_alphabet() -> None:
    standard_alphabet = base64.b64encode(b"\xfb" * 32).decode()
    assert "+" in standard_alphabet or "/" in standard_alphabet
    with pytest.raises(ValidationError, match="URL-safe"):
        settings(secret_key=standard_alphabet)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("database_url", "postgresql://test:test@postgres/test"),
        ("database_url", "postgresql+asyncpg://test:test@postgres/one/two"),
        ("database_url", "postgresql+asyncpg://test:test@bad host/test"),
        ("dragonfly_url", "http://dragonfly:6379/0"),
        ("dragonfly_url", "redis://dragonfly:bad/0"),
        ("app_url", "https://chat.example.com/app"),
        ("app_url", "https://user@chat.example.com"),
        ("smtp_url", "smtp://mail.example.com/path"),
    ],
)
def test_service_urls_are_strict(field: str, value: str) -> None:
    with pytest.raises(ValidationError):
        settings(**{field: value})


def test_conditional_email_and_refresh_settings() -> None:
    cases = [
        ({"email_backend": "smtp"}, "smtp_url"),
        ({"email_backend": "mailtrap_api"}, "mailtrap_api_token"),
        ({"refresh_sliding_days": 91, "refresh_absolute_days": 90}, "cannot exceed"),
        ({"federation_event_retention_days": 6}, "federation_event_retention_days"),
        ({"federation_history_export_ttl_minutes": 9}, "federation_history_export_ttl_minutes"),
        ({"federation_history_page_messages": 501}, "federation_history_page_messages"),
        ({"federation_history_max_messages": 99}, "federation_history_max_messages"),
        (
            {
                "federation_inbox_max_events_per_origin": 2000,
                "federation_inbox_max_events_total": 1000,
            },
            "events_total",
        ),
        (
            {
                "federation_inbox_max_bytes_per_origin": 2 * 1024 * 1024,
                "federation_inbox_max_bytes_total": 1024 * 1024,
            },
            "bytes_total",
        ),
        ({"federation_max_remote_instances": 99}, "federation_max_remote_instances"),
        ({"federation_peer_key_history_limit": 127}, "federation_peer_key_history_limit"),
        (
            {
                "federation_replica_max_rows_per_guild": 20000,
                "federation_replica_max_rows_per_origin": 10000,
            },
            "replica_max_rows_per_origin",
        ),
        (
            {
                "federation_replica_max_bytes_per_guild": 32 * 1024 * 1024,
                "federation_replica_max_bytes_per_origin": 16 * 1024 * 1024,
            },
            "replica_max_bytes_per_origin",
        ),
        (
            {
                "federation_dm_replica_cache_messages_per_conversation": 1001,
                "federation_dm_max_messages_per_conversation": 1000,
            },
            "replica_cache_messages",
        ),
        (
            {
                "federation_dm_replica_cache_bytes_per_conversation": 2 * 1024 * 1024,
                "federation_dm_max_bytes_per_conversation": 1024 * 1024,
            },
            "replica_cache_bytes",
        ),
        (
            {
                "federation_history_page_bytes": 2 * 1024 * 1024,
                "federation_history_max_bytes": 1024 * 1024,
            },
            "history_page_bytes",
        ),
        (
            {"federation_remote_identity_retention_days": 6},
            "federation_remote_identity_retention_days",
        ),
        (
            {
                "media_max_attachment_bytes": 2 * 1024 * 1024,
                "federation_remote_media_inflight_bytes_per_origin": 1024 * 1024,
            },
            "remote_media_inflight_bytes_per_origin",
        ),
        (
            {
                "media_max_attachment_bytes": 1024 * 1024,
                "federation_remote_media_inflight_bytes_per_origin": 2 * 1024 * 1024,
                "federation_remote_media_inflight_bytes_total": 1024 * 1024,
            },
            "remote_media_inflight_bytes_total",
        ),
        ({"audit_retention_days": 89}, "audit_retention_days"),
    ]
    for overrides, error_field in cases:
        with pytest.raises(ValidationError, match=error_field):
            settings(**overrides)


def test_federation_storage_defaults_have_realistic_import_headroom() -> None:
    configured = settings()

    assert (
        configured.federation_dm_replica_cache_messages_per_conversation
        < configured.federation_dm_max_messages_per_conversation
    )
    assert (
        configured.federation_dm_replica_cache_bytes_per_conversation
        < configured.federation_dm_max_bytes_per_conversation
    )
    for local, aggregate in (
        (
            configured.federation_inbox_max_events_per_origin,
            configured.federation_inbox_max_events_total,
        ),
        (
            configured.federation_inbox_max_bytes_per_origin,
            configured.federation_inbox_max_bytes_total,
        ),
        (
            configured.federation_replica_max_rows_per_guild,
            configured.federation_replica_max_rows_per_origin,
        ),
        (
            configured.federation_replica_max_bytes_per_guild,
            configured.federation_replica_max_bytes_per_origin,
        ),
        (
            configured.federation_history_max_messages,
            configured.federation_replica_max_rows_per_guild,
        ),
        (
            configured.federation_history_max_bytes,
            configured.federation_replica_max_bytes_per_guild,
        ),
    ):
        assert 0 < local <= aggregate


def test_blank_optional_secrets_are_treated_as_unset() -> None:
    configured = settings(
        proxy_secret="",
        admin_token=" ",
        smtp_url="",
        mailtrap_api_token="",
        federation_ca_file="",
        klipy_api_key="",
        turnstile_site_key="",
        turnstile_secret="",
        push_fcm_service_account_b64="",
        push_relay_apns_key_b64="",
        push_relay_apns_key_id="",
        push_relay_apns_team_id=" ",
    )
    assert configured.proxy_secret is None
    assert configured.admin_token is None
    assert configured.smtp_url is None
    assert configured.mailtrap_api_token is None
    assert configured.federation_ca_file is None
    assert configured.klipy_api_key is None
    assert configured.turnstile_secret is None
    assert configured.push_fcm_service_account_b64 is None
    assert configured.push_relay_apns_key_b64 is None
    assert configured.push_relay_apns_key_id is None
    assert configured.push_relay_apns_team_id is None


def test_optional_interaction_services_require_credentials_and_hide_them() -> None:
    with pytest.raises(ValidationError, match="klipy_api_key"):
        settings(service_role="api", klipy_enabled=True)
    with pytest.raises(ValidationError, match="TURNSTILE_SECRET"):
        settings(
            service_role="api",
            turnstile_enabled=True,
            turnstile_site_key="0x4AAAAAAExampleSiteKey",
        )
    configured = settings(
        service_role="api",
        klipy_enabled=True,
        klipy_api_key="klipy_example_key",
        turnstile_enabled=True,
        turnstile_site_key="0x4AAAAAAExampleSiteKey",
        turnstile_secret="0x4AAAAAAExampleSecret",
    )
    assert "klipy_example_key" not in repr(configured)
    assert "0x4AAAAAAExampleSecret" not in repr(configured)


def test_service_account_shape_endpoints_and_secret_hiding() -> None:
    with pytest.raises(ValidationError, match="push_fcm_service_account_b64"):
        settings(service_role="worker", push_enabled=True)
    with pytest.raises(ValidationError, match="base64-encoded"):
        settings(push_fcm_service_account_b64="not-base64")
    malformed = base64.b64encode(json.dumps({"type": "authorized_user"}).encode()).decode()
    with pytest.raises(ValidationError, match="missing required fields"):
        settings(push_fcm_service_account_b64=malformed)
    alternate_endpoint = base64.b64encode(
        json.dumps(
            {
                "type": "service_account",
                "project_id": "kaede-mobile",
                "client_email": "firebase@example.iam.gserviceaccount.com",
                "private_key": "test",
                "token_uri": "https://oauth.example.test/token",
            }
        ).encode()
    ).decode()
    with pytest.raises(ValidationError, match="Google's OAuth token endpoint"):
        settings(push_fcm_service_account_b64=alternate_endpoint)
    configured = settings(
        service_role="worker",
        push_enabled=True,
        push_fcm_service_account_b64=VALID_FCM_ACCOUNT,
    )
    assert VALID_FCM_ACCOUNT not in repr(configured)
    gateway = settings(service_role="gateway", push_enabled=True)
    assert gateway.push_enabled is True


def test_official_push_relay_needs_no_home_firebase_secret() -> None:
    for capability, expected in (("true", True), ("", False), ("false", False)):
        api = settings(service_role="api", push_relay_voip_available=capability)
        assert api.push_relay_voip_available is expected
        assert api.push_relay_apns_key_b64 is None
    home = settings(service_role="worker", push_relay_enabled=True)
    assert home.push_relay_url == "https://push.kaede.chat"
    assert home.push_relay_origin == "kaede.chat"
    assert home.push_relay_fcm_service_account_b64 is None

    with pytest.raises(ValidationError, match="push_relay_origin"):
        settings(
            service_role="worker",
            domain="relay.example",
            push_relay_origin="other.example",
            push_relay_service_enabled=True,
            push_relay_fcm_service_account_b64=VALID_FCM_ACCOUNT,
        )
    with pytest.raises(ValidationError, match="push_relay_fcm_service_account_b64"):
        settings(
            service_role="worker",
            domain="relay.example",
            push_relay_origin="relay.example",
            push_relay_service_enabled=True,
        )

    relay = settings(
        service_role="worker",
        domain="relay.example",
        push_relay_url="https://push.relay.example",
        push_relay_origin="relay.example",
        push_relay_service_enabled=True,
        push_relay_fcm_service_account_b64=VALID_FCM_ACCOUNT,
    )
    assert VALID_FCM_ACCOUNT not in repr(relay)

    with pytest.raises(ValidationError, match="origin URL"):
        settings(push_relay_url="https://push.kaede.chat/tenant-a")


def test_media_configuration_is_bounded_and_secret_safe() -> None:
    configured = settings()
    assert "GK00000000000000000000000000000000" not in repr(configured)
    assert configured.media_s3_create_buckets is True
    with pytest.raises(ValidationError, match="inflight"):
        settings(media_max_attachment_bytes=100, media_inflight_quota_bytes=99)
    with pytest.raises(ValidationError, match="bucket"):
        settings(media_derived_bucket="Bad_Bucket")
    with pytest.raises(ValidationError, match="without dots"):
        settings(media_s3_addressing_style="virtual", media_derived_bucket="derived.assets")


@pytest.mark.parametrize(
    "override",
    [
        {
            "federation_history_max_active_exports_per_origin": 11,
            "federation_history_max_active_exports_total": 10,
        },
        {
            "federation_history_max_active_channel_grants_per_origin": 101,
            "federation_history_max_active_channel_grants_total": 100,
        },
        {
            "federation_history_max_active_exports_per_origin": 11,
            "federation_history_max_active_channel_grants_per_origin": 10,
        },
    ],
)
def test_history_export_capacity_configuration_preserves_aggregate_bounds(
    override: dict[str, object],
) -> None:
    with pytest.raises(ValidationError, match="federation_history_max_active"):
        settings(**override)


def test_external_s3_defaults_to_non_mutating_bucket_verification() -> None:
    configured = settings(media_storage_backend="s3")
    assert configured.media_s3_create_buckets is False


def production_settings(**overrides: object) -> Settings:
    values: dict[str, object] = {
        "domain": "chat.example.com",
        "environment": "production",
        "app_url": "https://chat.example.com",
        "email_backend": "smtp",
        "smtp_url": "smtps://mail.example.com:465",
        "email_from_address": "no-reply@example.com",
        "proxy_secret": "p" * 32,
        "admin_token": None,
    }
    values.update(overrides)
    return settings(**values)


def test_valid_production_settings() -> None:
    configured = production_settings()
    assert configured.domain == "chat.example.com"
    voice = production_settings(
        voice_enabled=True,
        voice_public_url="wss://chat.example.com/livekit",
        voice_livekit_url="http://livekit:7880",
        voice_api_key="test-livekit-key",
        voice_api_secret="test-livekit-secret-0000000000000000",
    )
    assert voice.voice_livekit_url == "http://livekit:7880"


def test_production_can_disable_email_delivery() -> None:
    configured = production_settings(
        email_backend="disabled",
        smtp_url=None,
        email_from_address="no-reply@localhost",
    )
    assert configured.email_backend == "disabled"


def test_valid_external_s3_production_settings() -> None:
    configured = production_settings(
        media_storage_backend="s3",
        media_s3_endpoint="https://s3.us-west-004.backblazeb2.com",
        media_public_base_url="https://s3.us-west-004.backblazeb2.com",
        media_s3_region="us-west-004",
        media_s3_create_buckets=False,
        media_s3_secret_key="external/secret+key=" + "z" * 16,
    )
    assert configured.media_s3_region == "us-west-004"
    assert configured.media_s3_create_buckets is False


@pytest.mark.asyncio
async def test_bucket_initializer_only_needs_storage_settings(monkeypatch, tmp_path):
    from unittest.mock import AsyncMock

    from app.media import init_buckets

    monkeypatch.chdir(tmp_path)
    for key in ("KAEDE_DATABASE_URL", "KAEDE_DRAGONFLY_URL", "KAEDE_SECRET_KEY", "KAEDE_DOMAIN"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("KAEDE_MEDIA_S3_ACCESS_KEY", "GK" + "a" * 24)
    monkeypatch.setenv("KAEDE_MEDIA_S3_SECRET_KEY", "b" * 32)
    ensure = AsyncMock()
    monkeypatch.setattr(init_buckets.S3Storage, "ensure_bucket", ensure)
    await init_buckets.initialize()
    assert [call.args[0] for call in ensure.await_args_list] == [
        "kaede-attachments",
        "kaede-derived",
        "kaede-remote-cache",
    ]


def test_external_s3_production_requires_explicit_https_endpoints() -> None:
    with pytest.raises(ValidationError, match="media_public_base_url"):
        production_settings(media_storage_backend="s3", media_public_base_url=None)
    with pytest.raises(ValidationError, match="HTTPS"):
        production_settings(
            media_storage_backend="s3",
            media_s3_endpoint="http://s3.example.com",
            media_public_base_url="https://s3.example.com",
        )


def test_gateway_production_settings_do_not_require_email_credentials() -> None:
    configured = production_settings(
        service_role="gateway",
        email_backend="console",
        smtp_url=None,
        email_from_address="unused@localhost",
    )
    assert configured.service_role == "gateway"


@pytest.mark.parametrize(
    "override",
    [
        {"domain": "chat.localhost"},
        {"app_url": "http://chat.example.com"},
        {"app_url": "https://web.example.com"},
        {"email_backend": "console"},
        {"proxy_secret": "short"},
        {"federation_peer_overrides": {"peer.example.com": "http://127.0.0.1"}},
        {"federation_ca_file": "/var/empty/test-ca.crt"},
        {"admin_token": "short"},
        {"email_from_address": "root@localhost"},
    ],
)
def test_production_rejects_unsafe_configuration(override: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        production_settings(**override)


def test_unknown_kaede_environment_setting_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("KAEDE_DATABSE_URL", "typo")
    with pytest.raises(ValueError, match="KAEDE_DATABSE_URL"):
        settings()


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("KAEDE_VOICE_ENABLED", "false"),
        ("KAEDE_WORKER_PROBE", "1"),
        ("KAEDE_DEV_SCHEMA_HEAD", "a4d81c6f20be"),
        ("KAEDE_WORKER_START_READY", "1"),
    ],
)
def test_deployment_only_setting_is_allowed(
    monkeypatch: pytest.MonkeyPatch, name: str, value: str
) -> None:
    monkeypatch.setenv(name, value)
    assert settings().environment == "test"


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("KAEDE_LANDING_PAGE", "custom"),
        ("KAEDE_LEGAL_INSTANCE_NAME", "Kaede Test"),
        ("KAEDE_LEGAL_OPERATOR_NAME", "Test Operator"),
        ("KAEDE_LEGAL_EFFECTIVE_DATE", "2026-08-29"),
        ("KAEDE_LEGAL_MINIMUM_AGE", "16"),
        ("KAEDE_LEGAL_JURISDICTION", "Test Jurisdiction"),
    ],
)
def test_incomplete_legal_environment_is_rejected(
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    value: str,
) -> None:
    monkeypatch.setenv(name, value)
    with pytest.raises(ValueError, match="complete operator legal"):
        settings()


def test_committed_environment_templates_use_known_kaede_settings() -> None:
    repository = Path(__file__).resolve().parents[2]
    if not (repository / ".env.example").is_file():
        repository = Path("/repository")
    assert (repository / ".env.example").is_file()
    templates = (
        repository / ".env.example",
        repository / ".env.s3.example",
        repository / "deploy" / "reference.env.example",
        repository / "deploy" / ".env.alpha",
        repository / "deploy" / ".env.beta",
        repository / "deploy" / ".env.schema",
    )
    known = {f"KAEDE_{name.upper()}" for name in Settings.model_fields} | AUXILIARY_KAEDE_ENV
    unknown: dict[str, list[str]] = {}
    for template in templates:
        names = set(
            re.findall(
                r"^(KAEDE_[A-Z0-9_]+)=",
                template.read_text(encoding="utf-8"),
                re.MULTILINE,
            )
        )
        if unexpected := sorted(names - known):
            unknown[str(template.relative_to(repository))] = unexpected
    assert unknown == {}


def test_support_recipient_is_loaded_and_validated(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("KAEDE_LEGAL_CONTACT_EMAIL", "operator@example.com")
    assert settings().legal_contact_email == "operator@example.com"
    monkeypatch.setenv("KAEDE_LEGAL_CONTACT_EMAIL", " ")
    assert settings().legal_contact_email is None
    monkeypatch.setenv("KAEDE_LEGAL_CONTACT_EMAIL", "not-an-email")
    with pytest.raises(ValueError, match="legal_contact_email"):
        settings()


@pytest.mark.parametrize("name", ["media_user_quota_bytes", "media_daily_upload_quota_bytes"])
def test_upload_quotas_accept_zero_but_reject_negative(name: str) -> None:
    assert getattr(settings(**{name: 0}), name) == 0
    with pytest.raises(ValidationError):
        settings(**{name: -1})


@pytest.mark.asyncio
async def test_public_configuration_is_scoped_to_one_instance():
    from fastapi import Response

    from app.api.public_config import public_configuration

    response = Response()
    private = await public_configuration(
        response, settings(legal_contact_email="private@example.com")
    )
    assert private["KAEDE_LEGAL_CONTACT_EMAIL"] is None
    assert response.headers["cache-control"] == "private, no-store"
    assert response.headers["vary"] == "Host"
    policy = dict(
        landing_page=" Custom ",
        legal_instance_name="Community",
        legal_operator_name="Cooperative",
        legal_contact_email="public@example.com",
        legal_jurisdiction="Example State",
        legal_effective_date="2026-08-29",
        legal_minimum_age="16",
        media_public_base_url="https://storage.example.com",
    )
    public = await public_configuration(Response(), settings(**policy))
    assert public["KAEDE_LANDING_PAGE"] == "custom"
    assert public["KAEDE_LEGAL_CONTACT_EMAIL"] == "public@example.com"
    assert public["KAEDE_MEDIA_PUBLIC_BASE_URL"] == "https://storage.example.com"
    assert set(public) == {
        "KAEDE_LANDING_PAGE",
        "KAEDE_LEGAL_INSTANCE_NAME",
        "KAEDE_LEGAL_OPERATOR_NAME",
        "KAEDE_LEGAL_CONTACT_EMAIL",
        "KAEDE_LEGAL_JURISDICTION",
        "KAEDE_LEGAL_EFFECTIVE_DATE",
        "KAEDE_LEGAL_MINIMUM_AGE",
        "KAEDE_MEDIA_PUBLIC_BASE_URL",
        "KAEDE_MEDIA_UPLOAD_ORIGINS",
        "KAEDE_MEDIA_S3_ADDRESSING_STYLE",
        "KAEDE_MEDIA_ATTACHMENTS_BUCKET",
    }
    for invalid in [
        {"legal_instance_name": ""},
        {"legal_effective_date": "2026-02-30"},
        {"legal_minimum_age": "12.5"},
        {"legal_operator_name": "[Operator name]"},
        {"media_upload_origins": "http://evil.example"},
        {"media_upload_origins": "https://a:b@storage.example"},
    ]:
        with pytest.raises(ValidationError):
            settings(**(policy | invalid))
