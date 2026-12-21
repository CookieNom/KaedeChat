from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import Response
from sqlalchemy import Column, MetaData, Table, event, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.api import channels, media
from app.core.permissions import Permission
from app.db.base import Base
from app.safety import client_api


def test_history_tag_covers_viewer_projection_and_federated_identity():
    message = {
        "id": "12",
        "origin_domain": "one.test",
        "attachments": [{"id": "1", "origin_domain": "two.test"}],
        "reacted_emoji": [],
        "content": "first",
    }
    initial = channels.conditional_history([message], "new")
    tag = str(initial["tag"])
    assert initial["messages"] == [message]
    assert channels.conditional_history([dict(reversed(message.items()))], tag)["messages"] is None
    for difference in [
        {"origin_domain": "two.test"},
        {"content": "edited"},
        {"attachments": []},
        {"reacted_emoji": ["ok"]},
        {"deleted_at": "2026-07-20T00:00:01Z", "content": None},
    ]:
        changed = [message | difference]
        assert channels.conditional_history(changed, tag)["messages"] == changed
    assert channels.conditional_history([], tag)["messages"] == []


@pytest.mark.asyncio
async def test_cache_sync_and_media_are_bounded_and_respect_revocations(
    postgres_schema, monkeypatch
):
    # Project only the model column types to exercise PostgreSQL queries and
    # locks without bootstrapping unrelated account or storage infrastructure.
    schema = MetaData()
    for name in [
        "messages",
        "attachments",
        "video_encodes",
        "channels",
        "guilds",
        "guild_members",
        "roles",
        "member_roles",
        "channel_overwrites",
        "thread_members",
        "dm_participants",
        "dm_conversations",
        "terminal_room_deletions",
        "media_tombstone_sources",
        "remote_media_tombstones",
        "remote_media_cache",
        "abuse_reports",
        "child_safety_cases",
        "child_safety_reports",
        "child_safety_evidence",
        "safety_client_events",
    ]:
        Table(
            name,
            schema,
            *(Column(col.name, col.type) for col in Base.metadata.tables[name].columns),
        )
    await postgres_schema.run_sync(schema.create_all)

    async def sql(statement):
        await postgres_schema.execute(text(statement))

    await sql("ALTER TABLE video_encodes ADD PRIMARY KEY (attachment_id, origin_domain)")
    await sql("INSERT INTO guilds(id,origin_domain,unavailable) VALUES(3,'peer.test',false)")
    await sql(
        "INSERT INTO guild_members(guild_id,guild_domain,user_id,user_domain)"
        " VALUES(3,'peer.test',7,'home.test')"
    )
    bits = int(Permission.VIEW_CHANNEL | Permission.READ_MESSAGE_HISTORY)
    await sql(
        "INSERT INTO roles(id,origin_domain,guild_id,guild_domain,permissions)"
        f" VALUES(3,'peer.test',3,'peer.test',{bits})"
    )
    await sql(
        "INSERT INTO channels(id,origin_domain,guild_id,guild_domain,type,unavailable,"
        "created_floor_id)"
        " SELECT i,'peer.test',3,'peer.test',0,false,1"
        " FROM generate_series(1,64) i"
    )
    await sql(
        "INSERT INTO messages(id,origin_domain,channel_id,channel_domain)"
        " SELECT i,'peer.test',1+i%64,'peer.test'"
        " FROM generate_series(1,1024) i"
    )
    await sql(
        "INSERT INTO attachments(id,origin_domain,message_id,message_domain,scan_status)"
        " VALUES(44,'peer.test',1,'peer.test','clean')"
    )
    await sql(
        "INSERT INTO remote_media_cache(attachment_id,origin_domain,variant,"
        "scan_status,expires_at)"
        " VALUES(44,'peer.test','original','clean',now()+interval '1 hour')"
    )
    auth = SimpleNamespace(
        user=SimpleNamespace(id=7, origin_domain="home.test", account_type="user")
    )
    settings = SimpleNamespace(
        domain="home.test",
        secret_key_bytes=bytes(range(32)),
        media_attachments_bucket="attachments",
        media_video_encode_slots=2,
    )
    monkeypatch.setattr(client_api, "enforce_client_rate_limit", AsyncMock())
    monkeypatch.setattr(media, "enforce_client_rate_limit", AsyncMock())
    selects = []
    event.listen(
        postgres_schema.sync_connection,
        "before_cursor_execute",
        lambda conn, cursor, stmt, *args: selects.append(stmt),
    )
    async with AsyncSession(bind=postgres_schema) as session:

        async def sync(n):
            selects.clear()
            result = await client_api.cache_sync(
                client_api.CacheSync(
                    after="0",
                    message_refs=[f"{i}@peer.test" for i in range(1, n + 1)],
                    attachment_refs=["44@peer.test"],
                ),
                auth,
                session,
                settings,
                None,
                Response(),
            )
            assert result["checked"] == n + 1
            return result

        assert (await sync(1))["changes"] == []
        small = len(selects)
        full = await sync(1024)
        assert len(selects) == small <= 10
        assert full["changes"] == []
        assert full["bindings"] == {"44@peer.test": "1@peer.test"}
        path = "/media/peer.test/44/original"

        async def access():
            return (
                await media.cached_attachment_access(
                    [path], Response(), auth, session, None, settings
                )
            )["available"]

        assert await access() == [path]
        await sql(
            "INSERT INTO attachments(id,origin_domain,message_id,message_domain,scan_status,"
            "encryption_mode,content_sha256) VALUES"
            "(45,'home.test',1,'peer.test','clean','plaintext',repeat('a',64)),"
            "(46,'home.test',1,'peer.test','clean','plaintext',repeat('a',64)),"
            "(47,'home.test',1,'peer.test','encrypted','e2ee',repeat('a',64))"
        )
        await sql(
            "INSERT INTO guild_members(guild_id,guild_domain,user_id,user_domain)"
            " VALUES(3,'peer.test',8,'home.test')"
        )
        local, duplicate, encrypted = [f"/media/home.test/{i}/original" for i in (45, 46, 47)]

        async def identities(viewer):
            result = await media.cached_attachment_access(
                [path, local, duplicate, encrypted], Response(), viewer, session, None, settings
            )
            return result["identities"]

        await sql(
            "UPDATE attachments SET detected_content_type='video/quicktime',"
            "purpose='attachment',size=1024,variants='{}' WHERE id IN (45,46,47)"
        )
        hints = await identities(auth)
        assert set(hints) == {local, duplicate}
        assert hints[local] == hints[duplicate] != "a" * 64
        other = SimpleNamespace(
            user=SimpleNamespace(id=8, origin_domain="home.test", account_type="user")
        )
        assert (await identities(other))[local] != hints[local]
        # A cached video can skip the original GET entirely. Queue once even
        # across viewers and never schedule the encrypted attachment.
        assert list(
            await session.scalars(
                text("SELECT attachment_id FROM video_encodes ORDER BY attachment_id")
            )
        ) == [45, 46]
        await sql(
            "INSERT INTO channel_overwrites(channel_id,channel_domain,target_type,"
            "target_id,target_domain,allow,deny) VALUES(2,'peer.test','member',7,"
            f"'home.test',0,{bits})"
        )
        assert await access() == []
        assert await identities(auth) == {}
        assert (await sync(1))["changes"][0]["state"] == "unavailable"
        await sql("DELETE FROM channel_overwrites")
        await sql(
            "INSERT INTO child_safety_cases(id,status,message_ref)"
            " VALUES(1,'confirmed','2@peer.test')"
        )
        assert (await sync(2))["changes"][0]["state"] == "removed"
        await sql("DELETE FROM child_safety_cases")
        await sql(
            "INSERT INTO remote_media_tombstones(attachment_id,origin_domain)"
            " VALUES(44,'peer.test')"
        )
        assert await access() == []
        await sql("UPDATE messages SET deleted_at=now() WHERE id=1")
        result = await sync(2)
        assert result["changes"][0]["deleted"]
        assert result["changes"][0]["message_refs"] == ["1@peer.test"]
        await sql("DELETE FROM guild_members")
        result = await sync(2)
        assert result["changes"][0]["message_refs"] == ["1@peer.test", "2@peer.test"]
        assert "deleted" not in result["changes"][0]
