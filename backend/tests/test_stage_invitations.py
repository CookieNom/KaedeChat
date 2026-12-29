from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from app.api import stage_instances as stage
from app.core.permissions import Permission
from app.core.types import EntityRef
from app.voice import service
from app.voice.schemas import CurrentUserVoiceStateUpdate, UserVoiceStateUpdate
from app.voice.state import Occupant
from tests.test_stage_instances import occupant, settings


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["accept", "decline", "reconnect", "disconnect", "request"])
async def test_stage_invitation_consent(monkeypatch: pytest.MonkeyPatch, action: str) -> None:
    config = settings()
    guild = SimpleNamespace(id=12, origin_domain=config.domain)
    channel = SimpleNamespace(id=34, origin_domain=config.domain, type=13)
    listener = SimpleNamespace(id=78, origin_domain=config.domain, account_type="human")
    moderator = SimpleNamespace(id=90, origin_domain=config.domain, account_type="human")
    current = occupant(self_mute=True)
    session = AsyncMock()
    session.scalar.return_value = None
    session.get.side_effect = lambda model, key: listener
    monkeypatch.setattr(stage, "stage_guild_for_actor", AsyncMock(return_value=guild))
    room = AsyncMock(return_value=current.room)
    monkeypatch.setattr(stage, "voice_user_room", room)
    monkeypatch.setattr(stage, "load_voice_channel", AsyncMock(return_value=(channel, guild)))
    monkeypatch.setattr(stage, "room_occupants", AsyncMock(side_effect=lambda *args: [current]))
    for name in ("require_bot_channel_grant", "require_can_manage_member", "enqueue_best_effort"):
        monkeypatch.setattr(stage, name, AsyncMock())
    permissions = AsyncMock()
    monkeypatch.setattr(stage, "require_permissions", permissions)
    monkeypatch.setattr(stage, "get_permissions", AsyncMock(return_value=Permission.STREAM))
    publish = AsyncMock()
    monkeypatch.setattr(stage, "publish_ephemeral", publish)
    monkeypatch.setattr(service, "claim_voice_grant_transition", AsyncMock(return_value=True))
    monkeypatch.setattr(service, "release_voice_grant_transition", AsyncMock())
    monkeypatch.setattr(
        service,
        "current_generation",
        AsyncMock(side_effect=lambda *args: current.participant_metadata["generation"]),
    )

    async def apply(
        redis: Any, settings: Any, old: Occupant, updated: Occupant, *args: Any, **kwargs: Any
    ) -> Occupant:
        nonlocal current
        current = updated
        return updated

    monkeypatch.setattr(service, "_apply_authoritative_occupant_transition", apply)

    async def patch(
        payload: CurrentUserVoiceStateUpdate | UserVoiceStateUpdate,
    ) -> dict[str, object]:
        self_update = isinstance(payload, CurrentUserVoiceStateUpdate)
        return await stage.update_local_stage_voice_state(
            session,
            AsyncMock(),
            config,
            EntityRef("12@alpha.localhost"),
            listener if self_update else moderator,
            EntityRef("78@alpha.localhost"),
            payload,
            current_user=self_update,
        )

    if action == "request":
        await patch(
            CurrentUserVoiceStateUpdate(request_to_speak_timestamp=datetime.now(UTC).isoformat())
        )
    result = await patch(UserVoiceStateUpdate(suppress=False))
    if action == "request":
        assert not current.suppressed and current.can_speak
        assert current.request_to_speak_timestamp is None
        assert result["stage_invitation_id"] is None
        return

    assert current.suppressed and not current.can_speak and not current.can_stream
    assert current.request_to_speak_timestamp is None
    invitation = result["stage_invitation_id"]
    assert isinstance(invitation, str) and invitation
    assert publish.await_args.args[3]["state"]["stage_invitation_id"] == invitation
    session.scalar.assert_not_awaited()
    permissions.reset_mock()
    reply = CurrentUserVoiceStateUpdate(
        stage_invitation_id=invitation,
        invitation_response="decline" if action == "decline" else "accept",
    )
    if action == "disconnect":
        room.return_value = None
    elif action == "reconnect":
        current = occupant(connection_id="d" * 43, self_mute=True)
        await patch(UserVoiceStateUpdate(suppress=False))
    else:
        result = await patch(reply)
        assert result["stage_invitation_id"] is None
        assert current.self_mute
        assert current.suppressed == (action == "decline")
        assert current.can_speak == current.can_stream == (action == "accept")
        permissions.assert_not_awaited()

    before = current
    with pytest.raises(HTTPException) as stale:
        await patch(reply)
    assert stale.value.status_code == (404 if action == "disconnect" else 409)
    assert current is before
