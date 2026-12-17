from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.admin.auth import AdminPrincipal
from app.api import vendor
from app.db.bot_models import InstanceAuditEvent
from app.vendor import load_extensions


async def test_extension_management_requires_dedicated_capability():
    principal = AdminPrincipal(None, frozenset({"auditor"}), frozenset({"admin.read"}))
    with pytest.raises(HTTPException) as error:
        await vendor.require_vendor_admin(principal)
    assert error.value.status_code == 403


async def test_installed_pane_and_reader_consent(postgres_schema, tmp_path, monkeypatch):
    package = tmp_path / "example"
    package.mkdir()
    (package / "extension.py").write_text(
        "from app.vendor import Extension, LinkRule\n"
        'extension = Extension("Example", "Example pane", [], lambda rows: rows,\n'
        '    lambda rows, platform: [LinkRule(**r) for r in rows] if platform == "web" else [])'
    )
    monkeypatch.setattr(vendor, "extensions", load_extensions(tmp_path))
    await postgres_schema.execute(
        text(
            "CREATE TABLE user_settings (user_id bigint, user_domain text, "
            "shopping_links boolean, updated_at timestamptz, "
            "shopping_links_extended boolean DEFAULT false)"
        )
    )
    await postgres_schema.execute(
        text(
            "CREATE TABLE vendor_configurations (domain text, package text, records jsonb, "
            "version integer, PRIMARY KEY(domain,package))"
        )
    )
    await postgres_schema.execute(
        text("INSERT INTO user_settings VALUES (1,'local.test',NULL,NULL)")
    )

    class FakeRedis:
        def __init__(self) -> None:
            self.store: dict[str, str] = {}

        async def set(
            self, key: str, value: str, *, ex: int | None = None, nx: bool = False
        ) -> bool:
            if nx and key in self.store:
                return False
            self.store[key] = value
            return True

        async def delete(self, key: str) -> int:
            return int(self.store.pop(key, None) is not None)

    redis = FakeRedis()
    young_auth = SimpleNamespace(
        user=SimpleNamespace(
            id=1,
            origin_domain="local.test",
            account_type="human",
            is_local=True,
            created_at=datetime.now(UTC) - timedelta(days=13, hours=23),
        ),
        grant=SimpleNamespace(session_id=101),
    )
    auth = SimpleNamespace(
        user=SimpleNamespace(
            id=1,
            origin_domain="local.test",
            account_type="human",
            is_local=True,
            created_at=datetime.now(UTC) - timedelta(days=30),
        ),
        grant=SimpleNamespace(session_id=101),
    )
    other_device_auth = SimpleNamespace(
        user=auth.user,
        grant=SimpleNamespace(session_id=202),
    )
    await postgres_schema.run_sync(InstanceAuditEvent.__table__.create)
    snowflake = SimpleNamespace(mint=AsyncMock(return_value=1))
    row = {"host": "store.test", "parameter": "ref", "value": "shared", "replace": True}
    async with AsyncSession(bind=postgres_schema, expire_on_commit=False) as session:
        await vendor.save_pane(
            "example", vendor.Records(version=0, records=[row]), auth, session, snowflake
        )
        assert (await vendor.panes(auth, session))[0]["records"] == [row]
        with pytest.raises(HTTPException) as conflict:
            await vendor.save_pane(
                "example", vendor.Records(version=0, records=[]), auth, session, snowflake
            )
        assert conflict.value.status_code == 409
        assert (
            await session.scalar(text("SELECT action FROM instance_audit_events"))
            == "vendor.configuration.update"
        )
        # Under 14 days old: not prompted and does not claim the lease.
        assert not (await vendor.open_shopping("web", young_auth, session, redis, format=2))[
            "prompt"
        ]
        # Platform with no active rules: not prompted and does not claim the lease.
        assert not (await vendor.open_shopping("mobile", auth, session, redis, format=2))["prompt"]
        # Day 14 or after: first device claims the prompt lease.
        state = await vendor.open_shopping("web", auth, session, redis, format=2)
        assert state["prompt"] and not state["rules"]
        # Second open device does not show the prompt while the lease is held.
        assert not (await vendor.open_shopping("web", other_device_auth, session, redis, format=2))[
            "prompt"
        ]
        # If dismissed without clicking Yes/No and the lease expires, user is prompted again.
        redis.store.clear()
        state = await vendor.open_shopping("web", other_device_auth, session, redis, format=2)
        assert state["prompt"] and not state["rules"]
        # Clicking No acknowledges and persists the choice, preventing future prompts.
        state = await vendor.choose_shopping(
            "web", vendor.Choice(enabled=False), other_device_auth, session, redis, format=2
        )
        assert not state["rules"]
        assert not (await vendor.open_shopping("web", auth, session, redis, format=2))["prompt"]
        # Opting in via Settings enables rules and keeps prompt suppressed.
        state = await vendor.choose_shopping(
            "web", vendor.Choice(enabled=True), auth, session, redis, format=2
        )
        assert state["mode"] == "privacy"
        assert state["rules"][0].parameters == {"ref": "shared"}
        assert "replace" not in state["rules"][0].model_dump()
        assert not (await vendor.get_shopping("web", auth, session))["rules"]
        state = await vendor.choose_shopping(
            "web", vendor.Choice(mode="extended"), auth, session, redis, format=2
        )
        assert state["mode"] == "extended"
        assert (await vendor.get_shopping("web", other_device_auth, session, format=2))[
            "mode"
        ] == "extended"
        # Removing the package also hides old opt-ins, even with cached rules.
        with monkeypatch.context() as absent:
            absent.setattr(vendor, "extensions", load_extensions(tmp_path / "missing"))
            assert await vendor.panes(auth, session) == []
            state = await vendor.open_shopping("web", auth, session, redis, format=2)
            assert state["mode"] == "disabled" and not state["available"]
            assert not state["rules"] and not state["prompt"]
            with pytest.raises(HTTPException) as unavailable:
                await vendor.choose_shopping(
                    "web", vendor.Choice(mode="extended"), auth, session, redis, format=2
                )
            assert unavailable.value.status_code == 404
        auth.user.is_local = False
        assert not (await vendor.get_shopping("web", auth, session, format=2))["rules"]
        with pytest.raises(HTTPException):
            await vendor.choose_shopping(
                "web", vendor.Choice(mode="disabled"), auth, session, redis
            )
        auth.user.is_local = True
        await vendor.choose_shopping("web", vendor.Choice(mode="disabled"), auth, session, redis)
        assert not (await vendor.get_shopping("web", auth, session, format=2))["rules"]
        assert not (await vendor.open_shopping("web", other_device_auth, session, redis, format=2))[
            "prompt"
        ]
