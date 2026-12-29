from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.api import applications
from app.core.permissions import Permission
from app.db.bot_models import BotInstallation
from app.db.models import Guild


async def test_local_guild_lists_installed_bot(monkeypatch: pytest.MonkeyPatch) -> None:
    guild = Guild(id=70, origin_domain="guild.example", unavailable=False)
    created = datetime(2026, 1, 1, tzinfo=UTC)
    installation = BotInstallation(
        id=12,
        guild_id=guild.id,
        guild_domain=guild.origin_domain,
        application_id=9,
        application_domain="apps.example",
        status="active",
        created_at=created,
        updated_at=datetime(2026, 2, 1, tzinfo=UTC),
    )
    rows = SimpleNamespace(all=lambda: [(installation, {"name": "Kaede Bridge"}, None)])
    session = SimpleNamespace(
        get=AsyncMock(return_value=guild), execute=AsyncMock(return_value=rows)
    )
    monkeypatch.setattr(
        applications, "get_permissions", AsyncMock(return_value=Permission.MANAGE_GUILD)
    )
    monkeypatch.setattr(applications, "application_payload", lambda app, bot: app)

    result = await applications.list_guild_bot_integrations(
        applications.EntityRef("70@guild.example"),
        SimpleNamespace(user=object()),
        session,
        SimpleNamespace(),
        SimpleNamespace(domain=guild.origin_domain),
    )

    assert len(result) == 1
    assert result[0]["application_ref"] == "9@apps.example"
    assert result[0]["installed_at"] == created.isoformat()
