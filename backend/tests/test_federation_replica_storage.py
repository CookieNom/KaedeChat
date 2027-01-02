from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.settings import Settings
from app.db.models import Guild, GuildEvent, Instance, PeerKey, User
from app.federation.replica_storage import (
    REPLICA_QUOTA_ERROR_CODE,
    FederationReplicaQuotaExceeded,
    ReplicaStorageUsage,
    admit_replica_storage,
    mark_replica_capacity_paused,
    mark_replica_quota_paused,
    orphaned_remote_instance_candidates,
    orphaned_remote_user_candidates,
    purge_orphaned_remote_users,
    reconcile_replica_storage,
    replica_storage_quota_violation,
)
from migrations.versions.c62f4a9d8e31_remote_replica_storage_ledger import TRACKED_TABLES

from .test_settings import settings


def quota_settings() -> Settings:
    return settings(
        federation_replica_max_rows_per_guild=10_000,
        federation_replica_max_bytes_per_guild=16 * 1024 * 1024,
        federation_replica_max_rows_total=30_000,
        federation_replica_max_bytes_total=64 * 1024 * 1024,
        federation_replica_max_rows_per_origin=20_000,
        federation_replica_max_bytes_per_origin=32 * 1024 * 1024,
    )


def test_replica_storage_accepts_exact_high_water_marks() -> None:
    configured = quota_settings()
    usage = ReplicaStorageUsage(
        guild_rows=10_000,
        guild_bytes=16 * 1024 * 1024,
        origin_rows=20_000,
        origin_bytes=32 * 1024 * 1024,
        instance_rows=30_000,
        instance_bytes=64 * 1024 * 1024,
    )

    assert replica_storage_quota_violation(configured, usage) is None


def test_replica_ledger_tracks_history_import_control_rows() -> None:
    tracked = {table: mode for table, _category, mode, _overhead, _minimum in TRACKED_TABLES}

    assert tracked["guild_history_imports"] == "direct"
    assert tracked["guild_history_import_channels"] == "channel"


def test_guild_row_quota_rejection() -> None:
    configured = quota_settings()
    violation = replica_storage_quota_violation(
        configured,
        ReplicaStorageUsage(
            guild_rows=10_001,
            guild_bytes=1,
            origin_rows=10_001,
            origin_bytes=1,
            instance_rows=30_000,
            instance_bytes=64 * 1024 * 1024,
        ),
    )

    assert isinstance(violation, FederationReplicaQuotaExceeded)
    assert (violation.scope, violation.resource, violation.used, violation.limit) == (
        "guild",
        "rows",
        10_001,
        10_000,
    )


def test_replica_storage_bounds_aggregate_origin_state() -> None:
    configured = quota_settings()
    violation = replica_storage_quota_violation(
        configured,
        ReplicaStorageUsage(
            guild_rows=5_000,
            guild_bytes=8 * 1024 * 1024,
            origin_rows=20_001,
            origin_bytes=16 * 1024 * 1024,
            instance_rows=30_000,
            instance_bytes=64 * 1024 * 1024,
        ),
    )

    assert isinstance(violation, FederationReplicaQuotaExceeded)
    assert (violation.scope, violation.resource) == ("origin", "rows")


@pytest.mark.parametrize(
    ("rows", "size", "resource"), [(30_001, 1, "rows"), (10_000, 64 * 1024 * 1024 + 1, "bytes")]
)
def test_other_origins_consume_instance_capacity(rows, size, resource):
    usage = ReplicaStorageUsage(1, 1, 1, 1, rows, size)
    violation = replica_storage_quota_violation(quota_settings(), usage)
    assert violation is not None
    assert (violation.scope, violation.resource) == ("instance", resource)
    assert replica_storage_quota_violation(settings(), usage) is None


def remote_guild() -> Guild:
    guild = Guild(
        id=42,
        origin_domain="remote.example",
        name="Remote guild",
        owner_id=99,
        owner_domain="remote.example",
    )
    guild.sync_status = "ready"
    guild.sync_error_code = None
    guild.sync_error = None
    return guild


@pytest.mark.asyncio
async def test_replica_admission_fences_origin_and_reads_trigger_ledger() -> None:
    guild = remote_guild()
    ledger = SimpleNamespace(
        guild_domain=guild.origin_domain, total_rows=9_000, total_bytes=15 * 1024 * 1024
    )
    session = cast(
        AsyncSession,
        SimpleNamespace(
            flush=AsyncMock(),
            scalar=AsyncMock(side_effect=[None, None, ledger]),
            execute=AsyncMock(
                return_value=SimpleNamespace(
                    one=lambda: (19_000, 31 * 1024 * 1024, 30_000, 64 * 1024 * 1024)
                )
            ),
        ),
    )

    usage = await admit_replica_storage(session, quota_settings(), guild)

    assert usage == ReplicaStorageUsage(
        guild_rows=9_000,
        guild_bytes=15 * 1024 * 1024,
        origin_rows=19_000,
        origin_bytes=31 * 1024 * 1024,
        instance_rows=30_000,
        instance_bytes=64 * 1024 * 1024,
    )
    session.flush.assert_awaited_once()  # type: ignore[attr-defined]
    advisory_sql = str(session.scalar.await_args_list[0].args[0])  # type: ignore[attr-defined]
    ledger_sql = str(session.scalar.await_args_list[2].args[0])  # type: ignore[attr-defined]
    assert "pg_advisory_xact_lock" in advisory_sql
    assert "FOR UPDATE" in ledger_sql


@pytest.mark.asyncio
async def test_replica_admission_rejects_the_atomic_batch_over_high_water(monkeypatch) -> None:
    monkeypatch.setattr(
        "app.federation.replica_storage.evict_replica_history_batch",
        AsyncMock(return_value=False),
    )
    guild = remote_guild()
    ledger = SimpleNamespace(guild_domain=guild.origin_domain, total_rows=10_001, total_bytes=1)
    session = cast(
        AsyncSession,
        SimpleNamespace(
            flush=AsyncMock(),
            scalar=AsyncMock(side_effect=[None, None, ledger]),
            execute=AsyncMock(return_value=SimpleNamespace(one=lambda: (10_001, 1, 10_001, 1))),
        ),
    )

    with pytest.raises(FederationReplicaQuotaExceeded) as caught:
        await admit_replica_storage(session, quota_settings(), guild)

    assert (caught.value.scope, caught.value.resource) == ("guild", "rows")

    # After a limit reduction, an access revocation must remain possible
    # even if it releases fewer rows than the total deficit.
    session.scalar.side_effect = [None, None, ledger]
    usage = await admit_replica_storage(session, quota_settings(), guild, removals_only=True)
    assert usage.guild_rows == 10_001


@pytest.mark.asyncio
async def test_quota_pause_state_mutation() -> None:
    guild = remote_guild()
    session = cast(
        AsyncSession,
        SimpleNamespace(scalar=AsyncMock(return_value=guild)),
    )
    violation = FederationReplicaQuotaExceeded("guild", "bytes", 20, 10)

    assert await mark_replica_quota_paused(
        session,
        cast(Any, SimpleNamespace(domain="local.example")),
        guild.id,
        guild.origin_domain,
        violation,
    )
    assert guild.sync_status == "quota_paused"
    assert guild.sync_error_code == REPLICA_QUOTA_ERROR_CODE
    assert "guild bytes high-water mark reached" in (guild.sync_error or "")

    assert await mark_replica_capacity_paused(
        session,
        cast(Any, SimpleNamespace(domain="local.example")),
        guild.id,
        guild.origin_domain,
        error_code="FEDERATION_IDENTITY_STORAGE_QUOTA_EXCEEDED",
        internal_error="remote identity high-water mark 1000/1000",
    )
    assert guild.sync_status == "quota_paused"
    assert guild.sync_error_code == "FEDERATION_IDENTITY_STORAGE_QUOTA_EXCEEDED"
    assert guild.sync_error == "remote identity high-water mark 1000/1000"


@pytest.mark.asyncio
async def test_replica_reconciliation_repairs_parent_cascade_accounting(
    postgres_schema, migrate_to
) -> None:
    from sqlalchemy import text

    await migrate_to("head")
    for statement in (
        "INSERT INTO instances "
        "(domain,is_self,current_key_id,encrypted_private_key,private_key_nonce) VALUES "
        "('local.example',true,'main',decode(repeat('ab',32),'hex'),decode(repeat('cd',12),'h"
        "ex')),('remote.example',false,NULL,NULL,NULL)",
        "INSERT INTO users "
        "(id,origin_domain,username,is_local,federation_introduced_by_domain) VALUES "
        "(99,'remote.example','owner',false,'remote.example')",
        "INSERT INTO guilds (id,origin_domain,name,owner_id,owner_domain) VALUES "
        "(42,'remote.example','Remote',99,'remote.example')",
        "INSERT INTO guild_members (guild_id,guild_domain,user_id,user_domain,joined_at) VALUES "
        "(42,'remote.example',99,'remote.example',now())",
        "INSERT INTO channels "
        "(id,origin_domain,guild_id,guild_domain,type,name,created_floor_id) VALUES "
        "(10,'remote.example',42,'remote.example',0,'removed',1),(11,'remote.example',42,'rem"
        "ote.example',0,'retained',1)",
        "INSERT INTO messages "
        "(id,origin_domain,channel_id,channel_domain,author_id,author_domain,content) "
        "VALUES "
        "(100,'remote.example',10,'remote.example',99,'remote.example','removed'),(101,'remot"
        "e.example',11,'remote.example',99,'remote.example','retained')",
    ):
        await postgres_schema.execute(text(statement))
    await postgres_schema.execute(
        text(
            "INSERT INTO reactions (message_id,message_domain,user_id,user_domain,emoji_key) "
            "VALUES (100,'remote.example',99,'remote.example','🔥')"
        )
    )
    async with AsyncSession(bind=postgres_schema, expire_on_commit=False) as session:
        await reconcile_replica_storage(session, 42, "remote.example")
        assert (
            await session.scalar(
                text("SELECT message_rows FROM federation_replica_usage WHERE guild_id=42")
            )
            == 2
        )
        await session.execute(
            text("DELETE FROM messages WHERE id=100 AND origin_domain='remote.example'")
        )
        assert list(await session.scalars(text("SELECT id FROM messages"))) == [101]
        # Model stale accounting left by a parent cascade or interrupted repair.
        await session.execute(
            text(
                "UPDATE federation_replica_usage SET "
                "message_rows=999,message_bytes=999999,reaction_rows=999,reaction_bytes=999999 "
                "WHERE guild_id=42"
            )
        )
        await reconcile_replica_storage(session, 42, "remote.example")
        counts = (
            await session.execute(
                text(
                    "SELECT "
                    "message_rows,reaction_rows,member_rows,attachment_rows,projection_rows "
                    "FROM federation_replica_usage WHERE guild_id=42 AND "
                    "guild_domain='remote.example'"
                )
            )
        ).one()
        assert counts == (1, 0, 1, 0, 0)
        assert (
            await session.scalar(
                text("SELECT message_bytes FROM federation_replica_usage WHERE guild_id=42")
            )
            > 0
        )
        before = (
            await session.execute(
                text(
                    "SELECT message_rows,message_bytes,reaction_rows,reaction_bytes,member_rows,"
                    "member_bytes,total_rows,total_bytes FROM federation_replica_usage WHERE "
                    "guild_id=42"
                )
            )
        ).one()
        await reconcile_replica_storage(session, 42, "remote.example")
        after = (
            await session.execute(
                text(
                    "SELECT message_rows,message_bytes,reaction_rows,reaction_bytes,member_rows,"
                    "member_bytes,total_rows,total_bytes FROM federation_replica_usage WHERE "
                    "guild_id=42"
                )
            )
        ).one()
        assert before == after


def test_orphan_remote_identity_candidates_cover_the_fk_graph_and_lock_a_small_batch() -> None:
    statement = orphaned_remote_user_candidates(
        quota_settings(),
        now=datetime(2026, 8, 12, tzinfo=UTC),
        limit=17,
    )
    sql = str(
        statement.compile(
            dialect=postgresql.dialect(),
            compile_kwargs={"literal_binds": True},
        )
    )
    referenced_tables = {
        table.name
        for table in User.__table__.metadata.sorted_tables
        if any(
            constraint.referred_table is User.__table__
            for constraint in table.foreign_key_constraints
        )
    }

    assert "users.is_local IS false" in sql
    assert "users.updated_at < '2026-07-13" in sql
    assert "LIMIT 17" in sql
    assert "FOR UPDATE SKIP LOCKED" in sql
    for table_name in referenced_tables:
        assert f"FROM {table_name}" in sql


def test_orphan_remote_identity_candidates_reject_unsafe_bounds() -> None:
    with pytest.raises(ValueError, match="between 1 and 10000"):
        orphaned_remote_user_candidates(quota_settings(), limit=0)
    with pytest.raises(ValueError, match="timezone-aware"):
        orphaned_remote_user_candidates(
            quota_settings(),
            now=datetime(2026, 8, 12),
        )


async def test_orphan_remote_instance_gc_does_not_treat_cached_peer_keys_as_ownership(
    postgres_schema, migrate_to
) -> None:
    from datetime import timedelta

    from sqlalchemy import select

    from app.federation.replica_storage import purge_orphaned_remote_instances

    await migrate_to("head")
    now = datetime.now(UTC)
    old = now - timedelta(days=90)
    async with AsyncSession(bind=postgres_schema, expire_on_commit=False) as session:
        session.add_all(
            [
                Instance(domain=domain, updated_at=old)
                for domain in ("keys.example", "owned.example", "empty.example")
            ]
        )
        await session.flush()
        session.add_all(
            [
                PeerKey(domain="keys.example", key_id="main", public_key=b"k" * 32),
                User(
                    id=99,
                    origin_domain="owned.example",
                    username="owner",
                    is_local=False,
                    federation_introduced_by_domain="owned.example",
                ),
            ]
        )
        await session.flush()
        candidates = list(
            await session.scalars(
                orphaned_remote_instance_candidates(quota_settings(), now=now, limit=10)
            )
        )
        assert {row.domain for row in candidates} == {"keys.example", "empty.example"}
        assert (
            await purge_orphaned_remote_instances(session, quota_settings(), now=now, limit=10) == 2
        )
        await session.flush()
        assert set(await session.scalars(select(Instance.domain))) == {"owned.example"}
        assert list(await session.scalars(select(PeerKey.key_id))) == []


@pytest.mark.asyncio
async def test_orphan_remote_identity_gc_deletes_only_the_locked_candidates() -> None:
    candidate = User(
        id=99,
        origin_domain="remote.example",
        is_local=False,
        username="remote_user",
    )
    session = cast(
        AsyncSession,
        SimpleNamespace(
            scalars=AsyncMock(return_value=[candidate]),
            delete=AsyncMock(),
        ),
    )

    assert (
        await purge_orphaned_remote_users(
            session,
            quota_settings(),
            now=datetime(2026, 8, 12, tzinfo=UTC),
            limit=1,
        )
        == 1
    )

    session.delete.assert_awaited_once_with(candidate)  # type: ignore[attr-defined]


async def _seed_remote_guild(postgres_schema, migrate_to):
    from sqlalchemy import text

    await migrate_to("head")
    for statement in (
        "INSERT INTO instances "
        "(domain,is_self,current_key_id,encrypted_private_key,private_key_nonce) VALUES "
        "('local.example',true,'main',decode(repeat('ab',32),'hex'),decode(repeat('cd',12),'hex')),"
        "('remote.example',false,NULL,NULL,NULL)",
        "INSERT INTO users "
        "(id,origin_domain,username,is_local,federation_introduced_by_domain,account_type) "
        "VALUES (99,'remote.example','owner',false,'remote.example','human'),"
        "(7,'local.example','local',true,NULL,'bot')",
        "INSERT INTO guilds (id,origin_domain,name,owner_id,owner_domain) "
        "VALUES (42,'remote.example','Remote',99,'remote.example')",
        "INSERT INTO channels (id,origin_domain,guild_id,guild_domain,type,name,created_floor_id) "
        "VALUES (10,'remote.example',42,'remote.example',0,'general',1)",
        "INSERT INTO messages "
        "(id,origin_domain,channel_id,channel_domain,author_id,author_domain,content) "
        "SELECT id,'remote.example',10,'remote.example',99,'remote.example','cached' "
        "FROM generate_series(100,110) AS id",
        "UPDATE channels SET last_message_id=110,last_message_domain='remote.example' WHERE id=10",
        "UPDATE messages SET author_id=7,author_domain='local.example' WHERE id=103",
        "INSERT INTO pins "
        "(channel_id,channel_domain,message_id,message_domain,pinned_by_id,pinned_by_domain) "
        "VALUES (10,'remote.example',104,'remote.example',99,'remote.example')",
        "INSERT INTO message_bookmarks (user_id,user_domain,message_id,message_domain) VALUES "
        "(7,'local.example',105,'remote.example')",
        "INSERT INTO message_projections (message_id,message_domain,channel_id,channel_domain) "
        "VALUES "
        "(106,'remote.example',10,'remote.example'),(100,'remote.example',10,'remote.example')",
        "UPDATE message_projections SET processed_at=now() WHERE message_id=100",
        "INSERT INTO reactions (message_id,message_domain,user_id,user_domain,emoji_key) "
        "VALUES (100,'remote.example',99,'remote.example','🔥')",
        "INSERT INTO attachments (id,origin_domain,message_id,message_domain,uploader_id,"
        "uploader_domain,filename,content_type,size,object_key) VALUES "
        "(1,'local.example',107,'remote.example',7,'local.example','a','text/plain',1,'a'),"
        "(2,'remote.example',100,'remote.example',99,'remote.example','b','text/plain',1,'b')",
        "INSERT INTO guild_history_imports (export_id,export_domain,guild_id,guild_domain,"
        "requester_user_id,requester_user_domain,requester_member_version,baseline_seq,"
        "permission_generation,history_policy_generation) VALUES "
        "(1,'remote.example',42,'remote.example',7,'local.example',1,0,1,1)",
        "INSERT INTO guild_history_staged_messages (export_id,export_domain,message_id,"
        "message_domain,channel_id,channel_domain,payload) VALUES "
        "(1,'remote.example',90,'remote.example',10,'remote.example','{}')",
        "INSERT INTO federated_history_messages "
        "(message_id,message_domain,export_id,export_domain) "
        "VALUES (100,'remote.example',1,'remote.example')",
        "UPDATE search_index_state SET enabled=true WHERE id=1",
    ):
        await postgres_schema.execute(text(statement))


@pytest.mark.asyncio
async def test_history_retry_replaces_expired_export_but_keeps_provenance(
    postgres_schema, migrate_to, monkeypatch
):
    from datetime import timedelta

    import httpx
    from sqlalchemy import text

    from app.db.models import GuildHistoryImport
    from app.federation import history

    await _seed_remote_guild(postgres_schema, migrate_to)
    await postgres_schema.execute(
        text(
            "INSERT INTO guild_members (guild_id,guild_domain,user_id,user_domain,joined_at) "
            "VALUES (42,'remote.example',7,'local.example',now())"
        )
    )
    await postgres_schema.execute(
        text(
            "INSERT INTO guild_history_import_channels (export_id,export_domain,channel_id,"
            "channel_domain,upper_bound_id,next_before_id,complete) "
            "VALUES (1,'remote.example',10,'remote.example',100,100,true)"
        )
    )
    local = quota_settings().model_copy(
        update={"domain": "local.example", "federation_history_import_enabled": True}
    )
    remote = "remote.example"
    monkeypatch.setattr(
        history,
        "ensure_peer",
        AsyncMock(
            return_value=SimpleNamespace(capabilities=[history.HISTORY_RECENT_FIRST_CAPABILITY])
        ),
    )
    calls = []
    pressure_after = None

    async def paused(_settings):
        return bool(calls and calls[-1] == pressure_after)

    monkeypatch.setattr(history, "imports_paused", paused)
    monkeypatch.setattr(history, "history_channel_allowed", AsyncMock(return_value=True))

    async def request(session, settings, method, origin, path, **kwargs):
        calls.append(path.split("/history-exports")[-1])
        if path.endswith("/history-exports"):
            return httpx.Response(
                200,
                json={
                    "available": True,
                    "export_id": "2",
                    "guild_id": "42",
                    "guild_domain": remote,
                    "requester_user": {"id": "7", "domain": local.domain},
                    "baseline_seq": "41",
                    "requester_member_version": "1",
                    "permission_generation": "1",
                    "history_policy_generation": "1",
                    "expires_at": (datetime.now(UTC) + timedelta(minutes=5)).isoformat(),
                    "channels": [{"id": "10", "origin_domain": remote, "upper_bound_id": "110"}],
                },
            )
        if path.endswith("/channels/10"):
            return httpx.Response(
                200,
                json={
                    "export_id": "2",
                    "channel_id": "10",
                    "channel_domain": remote,
                    "upper_bound_id": "110",
                    "messages": [],
                    "page_bytes": 0,
                    "order": "recent_first",
                    "complete": True,
                    "next_before": None,
                    "next_after": None,
                },
            )
        if path.endswith("/delta"):
            assert kwargs["query"] == {"after_seq": "41"}
            if calls.count("/2/delta") == 1:
                return httpx.Response(503)
            return httpx.Response(
                200, json={"events": [], "cursor_seq": "41", "latest_seq": "41", "complete": True}
            )
        if path.endswith("/complete") and calls.count("/2/complete") == 1:
            return httpx.Response(503, headers={"Retry-After": "30"})
        return httpx.Response(204)

    monkeypatch.setattr(history, "signed_request", request)
    async with AsyncSession(
        bind=postgres_schema, expire_on_commit=False, join_transaction_mode="create_savepoint"
    ) as session:

        async def sync():
            guild = await session.get(Guild, (42, remote))
            user = await session.get(User, (7, local.domain))
            return await history.request_and_import_history(session, local, guild, user)

        candidates = history.history_sync_candidates(local.domain)
        transfer = await session.get(GuildHistoryImport, (1, remote))
        transfer.status = "reconciling"
        transfer.lease_owner = "interrupted"
        transfer.lease_expires_at = datetime.now(UTC) + timedelta(minutes=5)
        await session.commit()
        assert not (await session.execute(candidates)).all()
        assert await sync() == 0
        assert calls == [""]
        calls.clear()
        transfer.lease_expires_at = datetime.now(UTC) - timedelta(minutes=5)
        await session.commit()
        assert (await session.execute(candidates)).all() == [(42, remote, 7)]
        # An instance budget reduction can reject admission before the worker
        # owns a lease. Roll back attempted eviction and keep the resumable grant.
        tight = local.model_copy(update={"federation_replica_max_rows_total": 1})
        with pytest.raises(history.FederatedHistorySyncError) as rejected:
            await history.request_and_import_history(
                session,
                tight,
                await session.get(Guild, (42, remote)),
                await session.get(User, (7, local.domain)),
            )
        assert rejected.value.code == REPLICA_QUOTA_ERROR_CODE
        assert (await session.get(Guild, (42, remote))).sync_status == "quota_paused"
        assert await session.scalar(text("SELECT count(*) FROM guild_history_staged_messages")) == 1
        assert (await session.get(GuildHistoryImport, (1, remote))).lease_owner == "interrupted"
        assert calls == [""]
        calls.clear()
        # Pressure can begin while waiting for the grant or a page. Neither
        # response may replace earlier work or advance a download cursor.
        pressure_after = ""
        with pytest.raises(history.FederatedHistorySyncError) as paused_grant:
            await sync()
        assert paused_grant.value.retry_after_ms == 60_000
        assert await session.scalar(text("SELECT count(*) FROM guild_history_staged_messages")) == 1
        assert (await session.get(GuildHistoryImport, (1, remote))).remote_export_id is None
        calls.clear()
        pressure_after = "/2/channels/10"
        with pytest.raises(history.FederatedHistorySyncError) as paused_page:
            await sync()
        assert paused_page.value.retry_after_ms == 60_000
        transfer = await session.get(GuildHistoryImport, (1, remote))
        assert transfer.lease_owner is None and transfer.pages_downloaded == 0
        complete = await session.scalar(text("SELECT complete FROM guild_history_import_channels"))
        assert complete is False
        assert calls == ["", "/2/channels/10"]
        calls.clear()
        pressure_after = None
        with pytest.raises(history.FederatedHistorySyncError) as err:
            await sync()
        assert err.value.retryable
        assert (await session.get(Guild, (42, remote))).sync_status != "quota_paused"
        transfer = await session.get(GuildHistoryImport, (1, remote))
        assert transfer.status == "failed" and transfer.lease_owner is None
        with pytest.raises(history.FederatedHistorySyncError) as ack:
            await sync()
        assert ack.value.retry_after_ms == 30_000
        assert transfer.status == "completed" and transfer.remote_acknowledged_at is None
        assert (await session.execute(candidates)).all() == [(42, remote, 7)]
        assert await sync() == 0
        assert calls == [
            "",
            "/2/channels/10",
            "/2/delta",
            "",
            "/2/delta",
            "/2/delta",
            "/2/complete",
            "/2/complete",
        ]
        assert transfer.status == "completed" and transfer.remote_acknowledged_at
        assert not (await session.execute(candidates)).all()
        # A crash after the merge can also leave no acknowledgement or error.
        # If the export expired meanwhile, stop without claiming a successful ack.
        transfer.remote_acknowledged_at = None
        await session.commit()
        assert (await session.execute(candidates)).all() == [(42, remote, 7)]
        expired = AsyncMock(
            return_value=httpx.Response(410, json={"code": "KAED_FED_HISTORY_EXPIRED"})
        )
        monkeypatch.setattr(history, "signed_request", expired)
        assert await sync() == 0
        assert await sync() == 0
        expired.assert_awaited_once()
        assert expired.await_args.args[4].endswith("/2/complete")
        assert transfer.status == "completed" and transfer.remote_acknowledged_at is None
        assert not (await session.execute(candidates)).all()
        assert not await session.scalar(text("SELECT count(*) FROM guild_history_staged_messages"))
        assert (
            await session.scalar(
                text("SELECT export_id FROM federated_history_messages WHERE message_id=100")
            )
            == 1
        )


def test_strictest_cache_limits_win() -> None:
    from app.federation.cache_policy import Limits, resolve

    assert resolve({}, remote_guild()).rolling is False
    proxy = resolve({"42@remote.example": Limits(delivery="proxy")}, remote_guild())
    assert not proxy.rolling and not proxy.media and not proxy.bulk
    assert resolve(
        {
            "*": Limits(max_days=30, max_messages=10, media=False, rolling=True),
            "remote.example": Limits(max_days=7, max_bytes=10000, bulk=False),
            "42@remote.example": Limits(max_bytes=20000, max_messages=5, rolling=False),
            "43@remote.example": Limits(max_messages=1),
        },
        remote_guild(),
    ) == Limits(
        max_days=7,
        max_messages=5,
        max_bytes=10000,
        media=False,
        bulk=False,
        rolling=False,
    )


@pytest.mark.asyncio
async def test_paused_guild_retries_through_storage_admission(
    postgres_schema, migrate_to, monkeypatch
):
    import httpx
    from sqlalchemy import text

    from app.federation import guilds
    from app.federation.storage_report import storage_report

    await _seed_remote_guild(postgres_schema, migrate_to)
    async with AsyncSession(
        bind=postgres_schema, expire_on_commit=False, join_transaction_mode="create_savepoint"
    ) as session:
        guild = await session.get(Guild, (42, "remote.example"))
        settings = quota_settings().model_copy(update={"domain": "local.example"})
        query = guilds.replicated_guild_sync_candidates(settings.domain, paused=True)
        request = AsyncMock(
            return_value=httpx.Response(200, json={"events": [], "latest_seq": "0"})
        )
        monkeypatch.setattr(guilds, "signed_request", request)
        for code, refusal, scope, resource in (
            (
                REPLICA_QUOTA_ERROR_CODE,
                FederationReplicaQuotaExceeded("guild", "rows", 2, 1),
                "guild",
                "rows",
            ),
            (
                guilds.FederationIdentityQuotaExceeded.code,
                guilds.FederationIdentityQuotaExceeded("remote identities", 100, 100),
                "introducer",
                "remote_users",
            ),
            (
                guilds.FederationIdentityQuotaExceeded.code,
                guilds.FederationIdentityQuotaExceeded("third-party instance namespaces", 15, 10),
                "introducer",
                "third_party_instances",
            ),
            (
                guilds.FederationInstanceQuotaExceeded.code,
                guilds.FederationInstanceQuotaExceeded(20, 20),
                "instance",
                "remote_instances",
            ),
        ):
            await mark_replica_capacity_paused(
                session,
                settings,
                guild.id,
                guild.origin_domain,
                error_code=code,
                internal_error="capacity",
            )
            await session.flush()
            if code == REPLICA_QUOTA_ERROR_CODE:
                assert not (await session.execute(query)).all()
                await session.execute(
                    text(
                        "INSERT INTO guild_members(guild_id,guild_domain,user_id,user_domain,"
                        "joined_at) VALUES(42,'remote.example',7,'local.example',now())"
                    )
                )
                await session.commit()
                tight = settings.model_copy(update={"federation_replica_max_rows_per_guild": 1})
                assert await guilds.synchronize_guild(session, tight, guild) == []
                await session.refresh(guild)
                assert guild.sync_status == "quota_paused"
                assert guild.sync_error_code == REPLICA_QUOTA_ERROR_CODE
                assert guild.last_event_seq == 0
            assert (await session.execute(query)).all() == [("remote.example", 42)]
            ok = request.return_value
            snapshot = AsyncMock(return_value={})
            monkeypatch.setattr(guilds, "fetch_guild_snapshot", snapshot)
            monkeypatch.setattr(guilds, "apply_guild_snapshot", AsyncMock(side_effect=refusal))
            monkeypatch.setattr(guilds, "validated_event_envelope", AsyncMock(side_effect=refusal))
            request.return_value = httpx.Response(200, json={"events": [{}], "latest_seq": "1"})
            assert await guilds.synchronize_guild(session, settings, guild) == []
            snapshot.assert_not_awaited()
            await session.refresh(guild)
            assert guild.sync_status == "quota_paused" and not guild.unavailable
            request.return_value = httpx.Response(410)
            assert await guilds.synchronize_guild(session, settings, guild) == []
            snapshot.assert_awaited_once()
            await session.refresh(guild)
            assert guild.sync_status == "quota_paused" and not guild.unavailable
            assert guild.sync_error_code == code
            report = await storage_report(session, settings)
            [paused] = report["replicas"]["affected_guilds"]
            assert paused["last_rejection"] == {
                "scope": scope,
                "resource": resource,
                "used": refusal.used,
                "limit": refusal.limit,
            }
            request.return_value = ok
            assert await guilds.synchronize_guild(session, settings, guild) == []
            await session.flush()
            assert guild.sync_status == "ready"
            assert guild.sync_error_code is None and guild.sync_error is None
            assert not (await session.execute(query)).all()
            assert not (await storage_report(session, settings))["replicas"]["affected_guilds"]


async def _enable_paging(session, guild):
    from app.federation.guild_pages import CAPABILITY

    peer = await session.get(Instance, guild.origin_domain)
    peer.capabilities = [CAPABILITY]
    await session.flush()
    return peer


@pytest.mark.asyncio
async def test_rolling_shared_pressure_rechecked_after_proof(
    postgres_schema, migrate_to, monkeypatch
):
    from sqlalchemy import text

    from app.federation import rolling_cache
    from app.federation.cache_policy import Limits
    from app.federation.guild_pages import Page
    from app.federation.replica_storage import replica_storage_usage

    await _seed_remote_guild(postgres_schema, migrate_to)
    async with AsyncSession(bind=postgres_schema, expire_on_commit=False) as session:
        guild = await session.get(Guild, (42, "remote.example"))
        initial = await replica_storage_usage(session, guild)
        configured = quota_settings().model_copy(
            update={
                "domain": "local.example",
                "federation_replica_max_rows_per_origin": (initial.origin_rows * 100 + 94) // 95,
            }
        )
        limits = Limits(rolling=True, max_messages=1000)
        assert not await rolling_cache.candidates(session, configured, guild, limits)
        await session.execute(
            text(
                "INSERT INTO guilds (id,origin_domain,name,owner_id,owner_domain) "
                "VALUES (43,'remote.example','Sibling',99,'remote.example')"
            )
        )
        await session.execute(
            text(
                "INSERT INTO channels (id,origin_domain,guild_id,guild_domain,type,name,"
                "created_floor_id) "
                "VALUES (11,'remote.example',43,'remote.example',0,'other',1)"
            )
        )
        assert not await rolling_cache.candidates(session, configured, guild, Limits())
        assert await rolling_cache.candidates(session, configured, guild, limits)

        async def prove(session, settings, guild, batch):
            await session.execute(text("DELETE FROM channels WHERE id=11"))
            await session.execute(text("DELETE FROM guilds WHERE id=43"))
            return Page(
                42, 10, "remote.example", 7, "local.example", "after", 100, 2, "nonce"
            ), batch

        monkeypatch.setattr(rolling_cache, "effective_limits", AsyncMock(return_value=limits))
        await _enable_paging(session, guild)
        monkeypatch.setattr(rolling_cache, "prove", prove)
        monkeypatch.setattr(Page, "authorize", AsyncMock())
        assert await rolling_cache.sweep_guild(session, configured, guild) == 0
        assert await replica_storage_usage(session, guild) == initial
        instance = quota_settings().model_copy(
            update={
                "domain": "local.example",
                "federation_replica_max_bytes_total": initial.instance_bytes,
            }
        )
        assert await rolling_cache.candidates(session, instance, guild, limits)


@pytest.mark.asyncio
async def test_opt_in_sweep_requires_live_proof_and_preserves_cursors(
    postgres_schema,
    migrate_to,
    monkeypatch,
):
    from fastapi import HTTPException
    from sqlalchemy import text

    from app.federation import rolling_cache
    from app.federation.cache_policy import Limits, effective_limits
    from app.federation.guild_pages import Page
    from app.federation.replica_storage import replica_storage_usage

    await _seed_remote_guild(postgres_schema, migrate_to)
    await postgres_schema.execute(
        text(
            "INSERT INTO read_states(user_id,user_domain,channel_id,channel_domain,"
            "last_message_id,last_message_domain) VALUES "
            "(7,'local.example',10,'remote.example',101,'remote.example')"
        )
    )
    async with AsyncSession(bind=postgres_schema, expire_on_commit=False) as session:
        guild = await session.get(Guild, (42, "remote.example"))
        configured = quota_settings().model_copy(update={"domain": "local.example"})
        before = await replica_storage_usage(session, guild)
        scope = "42@remote.example"
        limits = Limits(max_messages=9, rolling=True, media=False, bulk=False)
        preview = await rolling_cache.policy_change(session, configured, scope, limits, None)
        assert preview["next_batches"][0]["candidates"] == 2
        impact = preview["next_batches"][0]
        assert impact["verified"] == 0
        assert impact["message_rows"] == 11 and impact["candidate_bytes"] > 0
        assert impact["status"] == "recovery_unverified" and "cleanup_command" not in impact
        assert not (await effective_limits(session, guild)).rolling
        with pytest.raises(ValueError, match="preview changed"):
            await rolling_cache.policy_change(
                session, configured, scope, Limits(), preview["confirm"]
            )
        await rolling_cache.policy_change(session, configured, scope, limits, preview["confirm"])
        assert await effective_limits(session, guild) == limits
        assert await rolling_cache.sweep_guild(session, configured, guild) == 0
        assert await replica_storage_usage(session, guild) == before

        unchanged = await rolling_cache.policy_change(session, configured, scope, limits, None)
        assert unchanged["unchanged"] and "confirm" not in unchanged

        async def prove(session, settings, guild, batch):
            expected = (
                [102, 108]
                if not await session.scalar(
                    text("SELECT replica_evicted_through_id FROM channels WHERE id=10")
                )
                else [108]
            )
            assert [item.id for item in batch] == expected
            return Page(
                42, 10, "remote.example", 7, "local.example", "after", 101, 2, "nonce"
            ), batch[:1]

        peer = await _enable_paging(session, guild)

        async def withdraw_paging(*args):
            proof = await prove(*args)
            # Simulate discovery updating the row while the HTTP reply is in flight.
            # Keep the old instance in this session's identity map.
            await session.execute(
                text("UPDATE instances SET capabilities='[]' WHERE domain='remote.example'")
            )
            assert rolling_cache.CAPABILITY in peer.capabilities
            return proof

        async def assert_unverified():
            result = await rolling_cache.preview_batch(
                session, configured, guild, limits, current=True
            )
            assert result["status"] == "recovery_unverified"
            assert result["verified"] == result["recoverable_bytes"] == 0
            assert "cleanup_command" not in result

        monkeypatch.setattr(rolling_cache, "prove", prove)
        monkeypatch.setattr(Page, "authorize", AsyncMock(side_effect=HTTPException(403)))
        await assert_unverified()
        monkeypatch.setattr(rolling_cache, "prove", withdraw_paging)
        monkeypatch.setattr(Page, "authorize", AsyncMock())
        await assert_unverified()
        assert await rolling_cache.sweep_guild(session, configured, guild) == 0
        assert await replica_storage_usage(session, guild) == before
        await session.refresh(peer)
        await _enable_paging(session, guild)
        monkeypatch.setattr(rolling_cache, "prove", prove)
        assert await rolling_cache.sweep(session, configured) == 1
        assert guild.replica_evicted_through_id is None
        assert (
            await session.scalar(
                text("SELECT replica_evicted_through_id FROM channels WHERE id=10")
            )
            == 102
        )
        assert (await replica_storage_usage(session, guild)).guild_bytes < before.guild_bytes
        assert list(await session.scalars(text("SELECT id FROM messages ORDER BY id"))) == [
            100,
            101,
            103,
            104,
            105,
            106,
            107,
            108,
            109,
            110,
        ]
        assert await session.scalar(text("SELECT count(*) FROM guild_history_staged_messages")) == 1

        async def inspect_or_clean(confirm=None):
            return await rolling_cache.inspect_or_clean(
                session, configured, scope, clean=confirm is not None, confirm=confirm
            )

        preview = await inspect_or_clean()
        assert preview["verified"] == 1
        token = preview["cleanup_command"].split()[-1]

        async def edit_during_read(*args):
            proof = await prove(*args)
            await session.execute(text("UPDATE messages SET content='edit' WHERE id=108"))
            return proof

        with monkeypatch.context() as patch:
            patch.setattr(rolling_cache, "prove", edit_during_read)
            await assert_unverified()
        with pytest.raises(ValueError, match="cleanup candidates changed"):
            await inspect_or_clean(token)
        assert await session.scalar(text("SELECT content FROM messages WHERE id=108")) == "edit"

        async def disconnect_during_read(*args):
            proof = await prove(*args)
            await session.execute(text("UPDATE guilds SET unavailable=true WHERE id=42"))
            return proof

        with monkeypatch.context() as patch:
            patch.setattr(rolling_cache, "prove", disconnect_during_read)
            preview = await inspect_or_clean()
            assert preview["status"] == "replica_unavailable"
            assert preview["verified"] == 0 and "cleanup_command" not in preview
        guild.unavailable = False
        await session.flush()
        updated_token = (await inspect_or_clean())["cleanup_command"].split()[-1]
        assert (await inspect_or_clean(updated_token))["removed"] == 1
        assert await session.scalar(text("SELECT count(*) FROM messages")) == 9
        monkeypatch.setattr(rolling_cache, "prove", AsyncMock(return_value=None))
        assert "cleanup_command" not in await inspect_or_clean()


@pytest.mark.asyncio
async def test_rolling_cleanup_skips_unconfirmed_channel(postgres_schema, migrate_to, monkeypatch):
    from sqlalchemy import text

    from app.federation import rolling_cache
    from app.federation.cache_policy import Limits
    from app.federation.guild_pages import Page

    await _seed_remote_guild(postgres_schema, migrate_to)
    await postgres_schema.execute(
        text(
            "INSERT INTO channels (id,origin_domain,guild_id,guild_domain,type,name,"
            "created_floor_id) VALUES (11,'remote.example',42,'remote.example',0,'other',1),"
            "(9,'remote.example',42,'remote.example',0,'blocked',1)"
        )
    )
    await postgres_schema.execute(text("UPDATE messages SET channel_id=11 WHERE id IN (108,109)"))
    # The first alternate by channel ID holds only its protected head.
    await postgres_schema.execute(text("UPDATE messages SET channel_id=9 WHERE id=102"))
    clock = SimpleNamespace(now=lambda tz: datetime.fromtimestamp(600, tz))
    monkeypatch.setattr(rolling_cache, "datetime", clock)
    async with AsyncSession(bind=postgres_schema, expire_on_commit=False) as session:
        settings = quota_settings().model_copy(update={"domain": "local.example"})
        guild = await session.get(Guild, (42, "remote.example"))
        limits = Limits(max_messages=10, rolling=True, media=False, bulk=False)
        monkeypatch.setattr(rolling_cache, "effective_limits", AsyncMock(return_value=limits))
        await _enable_paging(session, guild)
        monkeypatch.setattr(Page, "authorize", AsyncMock())
        attempts = []

        async def prove(session, settings, guild, batch):
            attempts.append(batch[0].channel_id)
            if batch[0].channel_id == 10:
                return None
            return Page(
                42, 11, "remote.example", 7, "local.example", "after", 107, 1, "nonce"
            ), batch

        monkeypatch.setattr(rolling_cache, "prove", prove)
        assert await rolling_cache.sweep_guild(session, settings, guild) == 0
        assert attempts == [10]
        attempts.clear()
        preview = await rolling_cache.preview_batch(session, settings, guild, limits, current=True)
        token = preview["cleanup_command"].split()[-1]
        clock.now = lambda tz: datetime.fromtimestamp(900, tz)
        # A bookmark created after the preview must defeat its confirmation.
        async with session.begin_nested() as pending:
            await session.execute(
                text(
                    "INSERT INTO message_bookmarks (user_id,user_domain,message_id,message_domain) "
                    "VALUES (7,'local.example',108,'remote.example')"
                )
            )
            assert await rolling_cache.sweep_guild(session, settings, guild, confirm=token) == 0
            assert await session.scalar(text("SELECT id FROM messages WHERE id=108")) == 108
            await pending.rollback()
        assert await rolling_cache.sweep_guild(session, settings, guild, confirm=token) == 1
        assert guild.replica_evicted_through_id is None
        assert list(
            await session.execute(
                text(
                    "SELECT id, replica_evicted_through_id FROM channels "
                    "WHERE id IN (9,10,11) ORDER BY id"
                )
            )
        ) == [(9, None), (10, None), (11, 108)]
        assert attempts == [10, 11, 10, 10, 11]
        assert list(
            await session.scalars(text("SELECT id FROM messages WHERE id IN (101,108)"))
        ) == [101]


@pytest.mark.asyncio
@pytest.mark.parametrize("quota_scope", ["guild", "origin", "instance"])
async def test_replica_quota_evicts_old_history_and_preserves_anchors(
    postgres_schema,
    migrate_to,
    quota_scope,
    monkeypatch,
):
    from sqlalchemy import text

    from app.federation.replica_storage import replica_storage_usage

    await _seed_remote_guild(postgres_schema, migrate_to)
    async with AsyncSession(bind=postgres_schema, expire_on_commit=False) as session:
        guild = await session.get(Guild, (42, "remote.example"))
        assert guild is not None
        configured = quota_settings().model_copy(update={"domain": "local.example"})
        before = await replica_storage_usage(session, guild)
        configured = configured.model_copy(
            update={
                (
                    "federation_replica_max_rows_total"
                    if quota_scope == "instance"
                    else f"federation_replica_max_rows_per_{quota_scope}"
                ): before.guild_rows - 1,
            }
        )
        from unittest.mock import Mock

        from app.federation.storage_report import storage_report

        log = Mock()
        monkeypatch.setattr("app.chat.postcommit.log", log)
        preview = await storage_report(session, configured, preview=True)
        assert preview["replicas"]["eligible_messages"] == 5
        assert preview["replicas"]["eligible_staged"] == 1
        assert preview["replicas"]["affected_guilds"][0]["name"] == "Remote"
        assert preview["replicas"]["affected_guilds"][0]["blocked_by"]["scope"] == quota_scope
        assert await replica_storage_usage(session, guild) == before
        if quota_scope == "instance":
            async with session.begin_nested() as bulk:
                await session.execute(
                    text(
                        "INSERT INTO messages (id,origin_domain,channel_id,channel_domain,"
                        "author_id,author_domain,content) SELECT id,'remote.example',10,"
                        "'remote.example',99,'remote.example','cached' "
                        "FROM generate_series(200,699) AS id"
                    )
                )
                full = await storage_report(session, configured, preview=True)
                assert full["replicas"]["eligible_messages"] == 504
                await bulk.rollback()
        async with session.begin_nested() as savepoint:
            await admit_replica_storage(session, configured, guild)
            await savepoint.rollback()
        await session.refresh(guild)
        guild.last_event_seq = 500
        guild.next_event_seq = 501
        usage = await admit_replica_storage(session, configured, guild)
        assert replica_storage_quota_violation(configured, usage) is None
        assert await session.scalar(text("SELECT count(*) FROM guild_history_staged_messages")) == 0
        assert await session.scalar(text("SELECT count(*) FROM federated_history_messages")) == 0
        assert list(await session.scalars(text("SELECT id FROM attachments"))) == [1]
        assert guild.last_event_seq == 500
        assert guild.replica_evicted_through_id is None
        assert (
            await session.scalar(
                text("SELECT replica_evicted_through_id FROM channels WHERE id=10")
            )
            == 109
        )
        assert list(await session.scalars(text("SELECT id FROM messages ORDER BY id"))) == [
            103,
            104,
            105,
            106,
            107,
            110,
        ]
        assert await session.scalar(text("SELECT count(*) FROM reactions")) == 0
        assert (
            await session.scalar(
                text("SELECT count(*) FROM message_projections WHERE message_id=100")
            )
            == 0
        )
        assert (
            await session.scalar(
                text("SELECT count(*) FROM search_index_outbox WHERE message_id=100")
            )
            == 1
        )
        await reconcile_replica_storage(session, guild.id, guild.origin_domain)
        assert await replica_storage_usage(session, guild) == usage
        log.info.assert_not_called()
        await session.commit()
        log.info.assert_called_once_with(
            "replica_history_evicted",
            guild_id="42",
            origin="remote.example",
            reason="quota",
            messages=5,
            staged=1,
        )


@pytest.mark.asyncio
async def test_recount_keeps_concurrent_message_charges(postgres_schema, wait_for_postgres_lock):
    import asyncio
    from uuid import uuid4

    from sqlalchemy import delete, text
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from app.db.models import Channel, FederationReplicaUsage, Message

    # Independent transactions need a committed replica on the migrated database.
    engine = postgres_schema.engine
    sessions = async_sessionmaker(engine)
    domain = f"ledger-{uuid4().hex}.example"
    async with sessions.begin() as seed:
        for sql in (
            "INSERT INTO instances(domain,is_self) VALUES (:d,false)",
            "INSERT INTO users(id,origin_domain,username,is_local,federation_introduced_by_domain) "
            "VALUES (99,:d,'owner',false,:d)",
            "INSERT INTO guilds(id,origin_domain,name,owner_id,owner_domain) "
            "VALUES (42,:d,'Remote',99,:d)",
            "INSERT INTO guild_members(guild_id,guild_domain,user_id,user_domain,joined_at) "
            "VALUES (42,:d,99,:d,now())",
            "INSERT INTO channels(id,origin_domain,guild_id,guild_domain,type,name,"
            "created_floor_id) "
            "VALUES (10,:d,42,:d,0,'general',1)",
        ):
            await seed.execute(text(sql), {"d": domain})

    async def recount():
        async with sessions.begin() as session:
            await reconcile_replica_storage(session, 42, domain)

    try:
        for expected, mutation in (
            (
                1,
                "INSERT INTO messages(id,origin_domain,channel_id,channel_domain,author_id,"
                "author_domain,content) VALUES (100,:d,10,:d,99,:d,'cached')",
            ),
            (0, "DELETE FROM messages WHERE id=100 AND origin_domain=:d"),
        ):
            async with asyncio.TaskGroup() as tasks, sessions.begin() as writer:
                await writer.execute(text(mutation), {"d": domain})
                await wait_for_postgres_lock(engine, tasks.create_task(recount()))
            async with sessions() as reader:
                ledger = await reader.get(FederationReplicaUsage, (42, domain))
                assert ledger.message_rows == expected
                assert ledger.message_bytes == expected * 4096
    finally:
        async with sessions.begin() as cleanup:
            for model in (Message, Channel, Guild, User):
                await cleanup.execute(delete(model).where(model.origin_domain == domain))
            await cleanup.execute(delete(Instance).where(Instance.domain == domain))


@pytest.mark.asyncio
async def test_concurrent_origins_cannot_spend_same_capacity(postgres_schema, monkeypatch):
    import asyncio
    from uuid import uuid4

    from sqlalchemy import text
    from sqlalchemy.schema import CreateTable

    from app.db.models import FederationReplicaUsage

    # Independent transactions need a committed schema. Only the ledger is
    # required here. The migration tests separately cover charge triggers.
    engine = postgres_schema.engine
    schema = f"quota_{uuid4().hex}"
    async with engine.begin() as conn:
        await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
        await conn.execute(text(f'SET LOCAL search_path TO "{schema}"'))
        await conn.execute(
            CreateTable(FederationReplicaUsage.__table__, include_foreign_key_constraints=[])
        )
    monkeypatch.setattr(
        "app.federation.replica_storage.evict_replica_history_batch", AsyncMock(return_value=False)
    )
    ready = asyncio.Barrier(2)
    configured = quota_settings().model_copy(update={"federation_replica_max_rows_total": 10000})

    async def attempt(domain):
        guild = remote_guild()
        guild.origin_domain = domain
        try:
            async with AsyncSession(engine) as session, session.begin():
                await session.execute(text(f'SET LOCAL search_path TO "{schema}"'))
                session.add(
                    FederationReplicaUsage(
                        guild_id=guild.id, guild_domain=domain, message_rows=6000
                    )
                )
                await session.flush()
                await ready.wait()
                await admit_replica_storage(session, configured, guild)
            return "committed"
        except FederationReplicaQuotaExceeded as exc:
            return exc.scope

    try:
        async with asyncio.timeout(15), asyncio.TaskGroup() as tasks:
            results = [
                tasks.create_task(attempt(domain)) for domain in ("one.example", "two.example")
            ]
        assert sorted(task.result() for task in results) == ["committed", "instance"]
        async with engine.connect() as conn:
            await conn.execute(text(f'SET LOCAL search_path TO "{schema}"'))
            assert (
                await conn.scalar(text("SELECT sum(total_rows) FROM federation_replica_usage"))
                == 6000
            )
    finally:
        async with engine.begin() as conn:
            await conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))


@pytest.mark.asyncio
@pytest.mark.parametrize("delivery", ["proxy", "selective"])
async def test_checkpoint_preserves_order_and_mentions_without_payload(
    postgres_schema, migrate_to, delivery
):
    from sqlalchemy import text

    from app.db.models import MessageProjection
    from app.federation.cache_policy import Limits
    from app.federation.guilds import (
        GuildSequenceGap,
        apply_guild_message_event,
        apply_guild_mutation_event,
        apply_guild_redaction_event,
    )
    from app.federation.replica_storage import grows_replica
    from app.federation.rolling_cache import policy_change
    from app.federation.subscriptions import minimal_checkpoint, minimal_redaction

    await _seed_remote_guild(postgres_schema, migrate_to)
    await postgres_schema.execute(
        text(
            "INSERT INTO guild_members(guild_id,guild_domain,user_id,user_domain,joined_at) "
            "VALUES(42,'remote.example',99,'remote.example',now()),"
            "(42,'remote.example',7,'local.example',now())"
        )
    )
    async with AsyncSession(bind=postgres_schema, expire_on_commit=False) as session:
        guild = await session.get(Guild, (42, "remote.example"))
        assert guild is not None
        with pytest.raises(ValueError, match="before joining"):
            await policy_change(
                session, quota_settings(), "42@remote.example", Limits(delivery="proxy"), None
            )
        await session.execute(
            text("UPDATE channels SET federation_delivery=:mode WHERE id=10"), {"mode": delivery}
        )
        refs = [{"id": "7", "origin_domain": "local.example"}]
        notice = {
            "id": "111",
            "channel_id": "10",
            "author_id": "99",
            "author_domain": "remote.example",
            "created_at": datetime.now(UTC).isoformat(),
            "mention_user_refs": refs,
            "direct_mention_user_refs": refs,
        }
        content = {"original_type": "guild.message.create", "checkpoint": notice}
        assert minimal_checkpoint(content)
        assert grows_replica("guild.event.redacted", content)
        update = {"original_type": "guild.message.update", "invalidate_id": "111"}
        assert minimal_redaction(update)
        assert not grows_replica("guild.event.redacted", update)
        assert not minimal_redaction(update | {"content": "private"})
        assert not minimal_redaction(update | {"invalidate_id": "private"})
        for extra in (
            {"id": "private"},
            {"created_at": "private"},
            {"content": "private"},
            {"attachments": [{}]},
            {"mention_user_refs": [{"content": "test"}]},
        ):
            assert not minimal_checkpoint(content | {"checkpoint": notice | extra})
        context = {"guild_id": "42", "guild_domain": "remote.example", "seq": "1"}
        event = {
            "type": "guild.event.redacted",
            "actor": {"id": "99", "domain": "remote.example"},
            "context": context,
            "content": content,
        }
        row = await apply_guild_redaction_event(session, guild, event)
        assert row and row.history_checkpoint and row.content is None and row.e2ee is None
        assert row.mention_user_refs == refs
        projection = await session.get(MessageProjection, (111, "remote.example"))
        assert projection and projection.direct_mention_user_refs == refs
        assert await apply_guild_redaction_event(session, guild, event) is None
        assert guild.last_event_seq == 1
        context["seq"] = "3"
        with pytest.raises(GuildSequenceGap):
            await apply_guild_redaction_event(session, guild, event)
        assert guild.last_event_seq == 1 and guild.sync_status == "stale"

        context.update(channel_id="10", channel_domain="remote.example")
        ref = {"id": "111", "origin_domain": "remote.example"}
        for seq, action in enumerate(("add", "remove"), 2):
            context["seq"] = str(seq)
            vote = event | {
                "type": f"guild.poll.vote.{action}",
                "content": {"message": ref, "user": refs[0], "answer_id": 1},
            }
            result = await apply_guild_mutation_event(session, quota_settings(), guild, vote)
            assert result and result[0] == f"MESSAGE_POLL_VOTE_{action.upper()}"
            assert guild.last_event_seq == seq and guild.sync_status == "ready"
        assert not await session.scalar(
            text("SELECT count(*) FROM poll_votes WHERE message_id=111")
        )
        context["seq"] = "4"
        edit = event | {
            "type": "guild.message.update",
            "ts": int(datetime.now(UTC).timestamp() * 1000),
            "content": {
                "message": ref
                | notice
                | {"channel_domain": "remote.example", "content": "edited", "tts": True}
            },
        }
        if delivery == "proxy":
            with pytest.raises(ValueError, match="cannot accept a durable update"):
                await apply_guild_mutation_event(session, quota_settings(), guild, edit)
            create = edit | {
                "type": "guild.message.create",
                "content": {
                    "message": edit["content"]["message"]
                    | {"id": "112", "attachments": [{"id": "999"}]}
                },
            }
            with pytest.raises(ValueError, match="cannot accept a durable message"):
                await apply_guild_message_event(session, quota_settings(), guild, create)
            await session.flush()
            await session.refresh(row)
            assert row.history_checkpoint and row.content is None and guild.last_event_seq == 3
            assert not await session.scalar(text("SELECT count(*) FROM messages WHERE id=112"))
            assert not await session.scalar(text("SELECT count(*) FROM attachments WHERE id=999"))
        else:
            assert await apply_guild_mutation_event(session, quota_settings(), guild, edit) == (
                "MESSAGE_UPDATE",
                ref
                | {
                    "channel_id": "10",
                    "channel_domain": "remote.example",
                    "history_checkpoint": True,
                },
            )
            await session.flush()
            await session.refresh(row)
            assert row.history_checkpoint and row.content is None and guild.last_event_seq == 4


@pytest.mark.asyncio
async def test_proxy_invalid_event_keeps_peer_content_out_of_logs(monkeypatch):
    import io
    import json

    import httpx
    import structlog
    from fastapi import HTTPException, Response

    from app.api import channels
    from app.federation import subscriptions

    marker = "private-proxy-body"
    # Missing envelope fields make validation errors include the raw input.
    reply = {"message": {"content": marker}, "seq": 1, "event": {"content": marker}}
    output = io.StringIO()
    logger = structlog.wrap_logger(
        structlog.PrintLogger(file=output),
        wrapper_class=structlog.stdlib.BoundLogger,
        processors=[structlog.processors.format_exc_info, structlog.processors.JSONRenderer()],
    )
    monkeypatch.setattr(channels, "log", logger)
    monkeypatch.setattr(subscriptions, "require_support", AsyncMock())
    monkeypatch.setattr(channels, "federated_message_create_payload", lambda *_: {})
    monkeypatch.setattr(
        channels, "signed_request", AsyncMock(return_value=httpx.Response(200, json=reply))
    )
    with pytest.raises(HTTPException) as rejected:
        await channels.proxy_remote_guild_message_create(
            AsyncMock(),
            AsyncMock(),
            quota_settings(),
            Response(),
            SimpleNamespace(guild=remote_guild()),
            User(),
            SimpleNamespace(id=10, origin_domain="remote.example", federation_delivery="proxy"),
            SimpleNamespace(client_nonce="attempt"),
            channels.MessageAdmissionOptions(),
            SimpleNamespace(message_attachments=[]),
        )
    assert rejected.value.status_code == 502
    assert rejected.value.detail == {"code": "FEDERATED_WRITE_RESPONSE_INVALID"}
    assert marker not in output.getvalue()
    assert json.loads(output.getvalue())["validation_stage"] == "event_signature"


@pytest.mark.asyncio
async def test_proxy_inbox_rejects_payload_outside_redacted_content(postgres_schema, migrate_to):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from sqlalchemy import select, text

    from app.api.federation import process_event
    from app.core.federation import sign_envelope
    from app.db.models import FederationEvent, ReplicaCachePolicy
    from app.federation.schemas import EventEnvelope
    from app.federation.security import FederationPrincipal

    await _seed_remote_guild(postgres_schema, migrate_to)
    origin = "remote.example"
    key = Ed25519PrivateKey.generate()
    principal = FederationPrincipal(origin=origin, key_id="ed25519:test")
    configured = quota_settings().model_copy(update={"domain": "local.example"})
    async with AsyncSession(bind=postgres_schema, expire_on_commit=False) as session:
        session.add(
            PeerKey(
                domain=origin,
                key_id=principal.key_id,
                public_key=key.public_key().public_bytes_raw(),
            )
        )
        session.add(ReplicaCachePolicy(scope="42@remote.example", limits={"delivery": "proxy"}))
        await session.execute(text("UPDATE channels SET federation_delivery='proxy' WHERE id=10"))
        await session.execute(
            text(
                "INSERT INTO guild_members(guild_id,guild_domain,user_id,user_domain,joined_at) "
                "VALUES(42,'remote.example',7,'local.example',now())"
            )
        )
        await session.flush()
        event = {
            "origin": origin,
            "type": "guild.event.redacted",
            "ts": int(datetime.now(UTC).timestamp() * 1000),
            "actor": {"id": "99", "domain": origin},
            "context": {"guild_id": "42", "guild_domain": origin, "seq": "1"},
            "content": {"original_type": "guild.message.create"},
        }

        async def receive(index, change, extra_signatures=None):
            raw = event | change | {"event_id": f"kcfe_proxy_inbox_test_{index}"}
            raw["signatures"] = {origin: {principal.key_id: sign_envelope(raw, key)}}
            if extra_signatures:
                raw["signatures"].update(extra_signatures)
            return await process_event(
                session,
                AsyncMock(),
                configured,
                principal,
                EventEnvelope.model_validate(raw),
                AsyncMock(),
            )

        payload = {"message": {"content": "private", "attachments": [{"id": "111"}]}}
        for index, change in enumerate(
            (
                {"type": "guild.message.create", "content": payload},
                {"content": event["content"] | payload},
                {"context": event["context"] | payload},
                {"context": event["context"] | {"snapshot_required": payload}},
                {"context": event["context"] | {"guild_version": payload}},
                {"actor": event["actor"] | payload},
                payload,
            )
        ):
            result = await receive(index, change)
            assert result.status == "rejected", (index, result)
            assert await session.scalar(select(FederationEvent)) is None

        result = await receive(9, {}, {"other.example": {"ed25519:other": "private text"}})
        assert result.code == "KAED_FED_PROXY_BODY_REJECTED"
        assert await session.scalar(select(FederationEvent)) is None

        result = await receive(
            10,
            {
                "context": event["context"]
                | {
                    "channel_id": "10",
                    "channel_domain": origin,
                    "guild_version": datetime.now(UTC).isoformat(),
                    "snapshot_generation": "1",
                }
            },
        )
        assert result.status == "accepted", result
        saved = (await session.scalars(select(FederationEvent))).one()
        assert saved.envelope["content"] == event["content"]

        # Full replication continues to preserve signed optional fields.
        await session.execute(text("DELETE FROM replica_cache_policies"))
        await session.execute(text("UPDATE channels SET federation_delivery=NULL WHERE id=10"))
        result = await receive(11, {"context": event["context"] | {"seq": "2"}, "extension": True})
        assert result.status == "accepted", result
        stored = await session.scalar(
            select(FederationEvent).where(FederationEvent.event_id == result.event_id)
        )
        assert stored.envelope["extension"] is True


@pytest.mark.asyncio
async def test_selective_lease_is_shared_and_never_suppresses_controls(monkeypatch):
    from app.chat import guild_revision
    from app.db.models import Channel, GuildMember, GuildSubscription
    from app.federation.subscriptions import delivery_envelope, warm_after_read

    guild = remote_guild()
    configured = quota_settings().model_copy(update={"domain": guild.origin_domain})
    channel = Channel(
        id=10,
        origin_domain=guild.origin_domain,
        remote_history_reads=True,
        encryption_mode="plaintext",
    )
    advertised = Instance(capabilities=["guild-subscriptions/1", "guild-history-page/1"])
    subscription = GuildSubscription(mode="selective", warm={"10": 1})
    subscriber = "local.example"
    member = SimpleNamespace(joined_at=datetime.fromtimestamp(0, UTC))

    async def get(model, key, **kwargs):
        if model is GuildMember:
            assert key == (42, guild.origin_domain, 99, guild.origin_domain)
            return member
        if model is Instance:
            return advertised
        if model is GuildSubscription:
            return subscription if key[-1] == subscriber else None
        return {Channel: channel, Guild: guild}[model]

    session = SimpleNamespace(get=get)

    async def signed(session, settings, guild, kind, owner, content, *, context):
        return {"type": kind, "content": content, "context": context}

    monkeypatch.setattr(guild_revision, "guild_authority_owner", AsyncMock())
    monkeypatch.setattr(guild_revision, "build_guild_authority_envelope", signed)
    raw = {
        "channel_id": "10",
        "id": "111",
        "author_id": "99",
        "author_domain": guild.origin_domain,
        "created_at": datetime.now(UTC).isoformat(),
        "content": "test",
        "attachments": [{"id": "1"}],
    }
    event = {
        "type": "guild.message.create",
        "content": {"message": raw},
        "context": {"guild_id": "42", "guild_domain": guild.origin_domain, "seq": "5"},
    }

    async def deliver(envelope=event):
        return await delivery_envelope(session, configured, subscriber, envelope)

    poll = event | {"content": {"message": raw | {"poll": {"question": "private"}}}}
    finalized = event | {
        "type": "guild.poll.finalize",
        "content": {
            "message": {"id": raw["id"], "origin_domain": guild.origin_domain},
            "finalized_at": datetime.now(UTC).isoformat(),
        },
    }
    webhook = event | {"content": {"message": raw | {"webhook": {"name": "private"}}}}
    assert await deliver(poll) is poll
    assert await deliver(finalized) is finalized
    assert await deliver(webhook) is webhook
    for missing in advertised.capabilities:
        original = advertised.capabilities
        advertised.capabilities = [cap for cap in original if cap != missing]
        assert await deliver() is event
        advertised.capabilities = original
    cold = await deliver()
    assert cold["type"] == "guild.event.redacted"
    assert cold["context"]["seq"] == "5"
    assert not {"attachments", "content"} & cold["content"]["checkpoint"].keys()
    encrypted = event | {"content": {"message": raw | {"e2ee": {"operation": "commit"}}}}
    assert await deliver(encrypted) is encrypted
    for kind in ("guild.access.revoked", "guild.overwrite.delete", "guild.message.delete"):
        control = event | {"type": kind}
        assert await deliver(control) is control
    assert await delivery_envelope(session, configured, "other.example", event) is event
    await warm_after_read(session, guild.id, guild.origin_domain, subscriber, 10)
    assert await deliver() is event
    subscription.mode = "proxy"
    advertised.capabilities = []
    assert await deliver() == cold
    assert await deliver(poll) == cold
    closed = await deliver(finalized)
    assert closed == await deliver(event | {"type": "guild.message.update"})
    assert closed["content"] == {"original_type": "guild.message.update", "invalidate_id": "111"}
    assert await deliver(webhook) == cold
    member = None
    departed = await deliver(webhook)
    assert departed["content"] == {"original_type": "guild.message.create"}
    member = SimpleNamespace(joined_at=datetime.now(UTC))
    assert await deliver(webhook) == departed


@pytest.mark.asyncio
async def test_snapshot_does_not_swallow_queued_moderation(postgres_schema, migrate_to):
    from datetime import timedelta

    from sqlalchemy import text

    from app.federation.guilds import (
        GuildSequenceGap,
        apply_guild_mutation_event,
        guild_history_requires_snapshot,
    )

    await _seed_remote_guild(postgres_schema, migrate_to)
    domain = "remote.example"
    now = datetime.now(UTC)
    # The structural snapshot already includes the surviving thread count.
    await postgres_schema.execute(
        text(
            "INSERT INTO channels (id,origin_domain,guild_id,guild_domain,"
            "type,name,created_floor_id) "
            "VALUES (11,'remote.example',42,'remote.example',0,'parent',1)"
        )
    )
    await postgres_schema.execute(
        text(
            "UPDATE channels SET type=11,parent_id=11,parent_domain='remote.example',"
            "owner_id=99,owner_domain='remote.example',archived=false,locked=false,"
            "auto_archive_duration=60,archive_timestamp=now(),last_activity_at=now(),"
            "message_count=2,total_message_sent=11,member_count=1 WHERE id=10"
        )
    )
    await postgres_schema.execute(
        text("UPDATE messages SET created_at=:future WHERE id=110"),
        {"future": now + timedelta(seconds=5)},
    )
    async with AsyncSession(bind=postgres_schema, expire_on_commit=False) as session:
        guild = await session.get(Guild, (42, domain))
        assert guild is not None
        guild.last_event_seq = 22
        guild.next_event_seq = 23
        guild.permission_generation = 4
        guild.sync_status = "stale"
        settings = quota_settings()

        def ref(number):
            return {"id": str(number), "origin_domain": domain}

        async def apply(seq, kind, **content):
            return await apply_guild_mutation_event(
                session,
                settings,
                guild,
                {
                    "type": "guild.message." + kind,
                    "ts": int(now.timestamp() * 1000),
                    "actor": {"id": "99", "domain": domain},
                    "context": {
                        "guild_id": "42",
                        "guild_domain": domain,
                        "seq": str(seq),
                        "channel_id": "10",
                        "channel_domain": domain,
                        "permission_generation": "2",
                    },
                    "content": content,
                },
            )

        edit = ref(102) | {
            "content": "corrected",
            "flags": 0,
            "edited_at": now.isoformat(),
            "channel_id": "10",
            "channel_domain": domain,
        }
        assert await apply(14, "update", message=edit)
        assert not await apply(
            13,
            "update",
            message=edit
            | {"content": "older", "edited_at": (now - timedelta(seconds=1)).isoformat()},
        )
        await session.flush()
        assert (
            await session.scalar(text("SELECT content FROM messages WHERE id=102")) == "corrected"
        )
        assert await apply(15, "delete", message=ref(102), deleted_at=now.isoformat())
        assert not await apply(14, "update", message=edit)
        assert not await apply(15, "delete", message=ref(102), deleted_at=now.isoformat())
        assert await apply(
            16, "bulk_delete", messages=[ref(100), ref(101)], deleted_at=now.isoformat()
        )
        await session.flush()
        assert (
            await session.scalar(
                text(
                    "SELECT count(*) FROM messages WHERE id BETWEEN 100 AND 102 "
                    "AND content IS NULL AND deleted_at IS NOT NULL"
                )
            )
            == 3
        )
        await apply(
            18,
            "purge",
            author=ref(99),
            created_after=(now - timedelta(days=1)).isoformat(),
            deleted_at=now.isoformat(),
        )
        assert list(
            await session.scalars(
                text("SELECT id FROM messages WHERE deleted_at IS NULL ORDER BY id")
            )
        ) == [103, 110]
        assert await session.scalar(text("SELECT message_count FROM channels WHERE id=10")) == 2
        assert (
            guild.last_event_seq,
            guild.next_event_seq,
            guild.permission_generation,
            guild.sync_status,
        ) == (22, 23, 4, "stale")

        # An authority restored from an older archive deliberately leaves a
        # gap. The first deletion must survive a snapshot followed by retry.
        seq = 1_800_000_000_000_001
        guild.sync_status = "ready"
        with pytest.raises(GuildSequenceGap):
            await apply(seq, "delete", message=ref(103), deleted_at=now.isoformat())
        assert guild.sync_status == "stale"
        assert guild_history_requires_snapshot(
            after_seq=guild.last_event_seq, latest_seq=seq, events=[GuildEvent(seq=seq)]
        )
        guild.last_event_seq, guild.next_event_seq = seq, seq + 1
        guild.sync_status = "ready"
        assert await apply(seq, "delete", message=ref(103), deleted_at=now.isoformat())
        await session.flush()
        assert await session.scalar(text("SELECT deleted_at FROM messages WHERE id=103"))


@pytest.mark.asyncio
async def test_snapshot_fence_replays_cached_message_deletions_from_gap_pages(
    postgres_schema, migrate_to, monkeypatch
):
    import httpx
    from sqlalchemy import text

    from app.core.snowflake import EPOCH_MS
    from app.federation import guilds

    await _seed_remote_guild(postgres_schema, migrate_to)
    domain = "remote.example"

    def event(seq, kind, **extra):
        return {
            "type": "guild." + kind,
            "actor": {"id": "99", "domain": domain},
            "context": {
                "guild_id": "42",
                "guild_domain": domain,
                "seq": str(seq),
                "channel_id": "10",
                "channel_domain": domain,
                **extra,
            },
            "content": {
                "message": {"id": str(99 + seq), "origin_domain": domain},
                "deleted_at": datetime.now(UTC).isoformat(),
            },
        }

    created = datetime.fromtimestamp(EPOCH_MS / 1000, UTC)
    create = event(4, "message.create")
    create["ts"] = EPOCH_MS
    create["content"] = {
        "author": {"id": "99", "origin_domain": domain, "username": "owner"},
        "message": {
            "id": "112",
            "origin_domain": domain,
            "channel_id": "10",
            "channel_domain": domain,
            "author_id": "99",
            "author_domain": domain,
            "content": "during snapshot",
            "flags": 0,
            "created_at": created.isoformat(),
        },
    }
    deleted = event(5, "message.delete")
    deleted["content"]["message"]["id"] = "112"
    unpin = event(6, "pin.remove")
    unpin["content"] = {
        "message": {"id": "104", "origin_domain": domain},
        "channel": {"id": "10", "origin_domain": domain},
    }
    reaction = event(7, "reaction.add")
    reaction["content"] = {
        "message": {"id": "106", "origin_domain": domain},
        "user": {"id": "99", "origin_domain": domain},
        "emoji": "🔥",
    }
    for statement in (
        "INSERT INTO guild_members (guild_id,guild_domain,user_id,user_domain,joined_at) "
        "VALUES (42,'remote.example',99,'remote.example',now())",
        "INSERT INTO polls (message_id,message_domain,question,expires_at) "
        "VALUES (108,'remote.example','{}',now()+interval '1 hour')",
        "INSERT INTO poll_answers (message_id,message_domain,answer_id,text) "
        "VALUES (108,'remote.example',1,'yes'),(108,'remote.example',2,'no')",
    ):
        await postgres_schema.execute(text(statement))
    vote = event(8, "poll.vote.add")
    vote["content"] = {
        "message": {"id": "108", "origin_domain": domain},
        "user": {"id": "99", "origin_domain": domain},
        "answer_id": 1,
    }
    clear = event(9, "reaction.clear")
    clear["content"] = {"message": reaction["content"]["message"]}
    final_delete = event(10, "message.delete")
    pages = [
        [event(1, "message.delete")],
        [
            event(2, "role.update", snapshot_required=True),
            event(3, "message.delete"),
            create,
        ],
        [deleted],
        [unpin, reaction, vote, clear],
        [clear],  # The next sync starts at the installed snapshot boundary.
        [final_delete],
    ]

    async def validated(_session, _settings, origin, raw, **kwargs):
        assert origin == domain
        return SimpleNamespace(model_dump=lambda **kwargs: raw)

    async def snapshot(session, *args, **kwargs):
        row = await session.get(Guild, (42, domain))
        row.last_event_seq = 8
        row.next_event_seq = 9
        row.sync_status = "ready"
        row.unavailable = False
        return row

    monkeypatch.setattr(
        guilds,
        "signed_request",
        AsyncMock(
            side_effect=[
                httpx.Response(
                    200,
                    json={"latest_seq": latest, "events": page},
                )
                for page, latest in zip(pages, ("5", "5", "5", "10", "10", "10"), strict=True)
            ]
        ),
    )
    monkeypatch.setattr(guilds, "validated_event_envelope", validated)
    monkeypatch.setattr(
        guilds, "fetch_guild_snapshot", AsyncMock(return_value={"snapshot_seq": "8"})
    )
    monkeypatch.setattr(guilds, "apply_guild_snapshot", snapshot)
    async with AsyncSession(
        bind=postgres_schema, expire_on_commit=False, join_transaction_mode="create_savepoint"
    ) as session:
        guild = await session.get(Guild, (42, domain))
        assert await guilds.synchronize_guild(session, quota_settings(), guild) == []
        assert list(
            await session.scalars(
                text("SELECT id FROM messages WHERE deleted_at IS NOT NULL ORDER BY id")
            )
        ) == [100, 102, 112]
        assert (
            await guilds.apply_guild_message_event(session, quota_settings(), guild, create) is None
        )
        assert (
            await session.scalar(text("SELECT answer_id FROM poll_votes WHERE message_id=108")) == 1
        )
        assert guild.last_event_seq == 8 and guild.sync_status == "stale"
        assert not await session.scalar(text("SELECT count(*) FROM pins WHERE message_id=104"))
        count = text("SELECT count(*) FROM reactions WHERE message_id=106")
        assert await session.scalar(count) == 1
        await session.commit()
        # Force the remaining changes into separate sync runs.
        monkeypatch.setattr(guilds, "MAX_GUILD_SYNC_PAGES", 1)
        assert await guilds.synchronize_guild(session, quota_settings(), guild) == []
        assert guilds.signed_request.call_args.kwargs["query"] == {"after_seq": "8"}
        assert guild.last_event_seq == 9 and guild.sync_status == "stale"
        assert await session.scalar(count) == 0
        await session.commit()
        assert await guilds.synchronize_guild(session, quota_settings(), guild) == []
        assert guilds.signed_request.call_args.kwargs["query"] == {"after_seq": "9"}
        assert guild.last_event_seq == 10 and guild.sync_status == "ready"
        assert await session.scalar(text("SELECT deleted_at FROM messages WHERE id=109"))
        guilds.fetch_guild_snapshot.assert_awaited_once()
        # A later standalone redelivery cannot resurrect the cleared reaction.
        await guilds.apply_guild_mutation_event(session, quota_settings(), guild, reaction)
        assert await session.scalar(count) == 0


@pytest.mark.asyncio
async def test_last_member_revocation_requires_confirmed_home_denial(
    postgres_schema, migrate_to, monkeypatch
):
    import httpx
    from sqlalchemy import text

    from app.api.federation import replica_access_ended
    from app.chat.guild_revision import remote_guild_destinations, removing_guild_member
    from app.federation import guilds

    await _seed_remote_guild(postgres_schema, migrate_to)
    await postgres_schema.execute(
        text(
            "INSERT INTO guild_members (guild_id,guild_domain,user_id,user_domain,joined_at) "
            "VALUES (42,'remote.example',7,'local.example',now())"
        )
    )
    local = quota_settings().model_copy(update={"domain": "local.example"})
    home = local.model_copy(update={"domain": "remote.example"})
    denied = httpx.Response(403, json={"code": "NOT_A_GUILD_MEMBER"})
    forbidden = httpx.Response(403, json={"code": "FORBIDDEN"})
    removed: list[int] = []
    async with AsyncSession(
        bind=postgres_schema, expire_on_commit=False, join_transaction_mode="create_savepoint"
    ) as session:
        guild = await session.get(Guild, (42, "remote.example"))
        with removing_guild_member(guild, 7, "local.example"):
            assert await remote_guild_destinations(session, home, guild) == set()
        with removing_guild_member(guild, 8, "local.example"):
            assert await remote_guild_destinations(session, home, guild) == {"local.example"}
        assert await remote_guild_destinations(session, home, guild) == {"local.example"}
        for replies in ([forbidden], [denied, forbidden], [denied, httpx.Response(200, json={})]):
            monkeypatch.setattr(guilds, "signed_request", AsyncMock(side_effect=replies))
            with pytest.raises(RuntimeError):
                await guilds.synchronize_guild(session, local, guild, revoked_user_ids=removed)
            await session.rollback()
            await session.refresh(guild)
            assert not await replica_access_ended(session, local, guild)
            assert await session.scalar(text("SELECT count(*) FROM messages")) == 11
            assert not removed

        await session.execute(
            text(
                "INSERT INTO remote_guild_membership_intents "
                "(guild_id,guild_domain,user_id,user_domain,state) "
                "VALUES (42,'remote.example',7,'local.example','joining')"
            )
        )
        await session.commit()
        request = AsyncMock(return_value=denied)
        monkeypatch.setattr(guilds, "signed_request", request)
        with pytest.raises(RuntimeError, match="join in progress"):
            await guilds.synchronize_guild(session, local, guild, revoked_user_ids=removed)
        assert request.await_count == 1 and not removed
        await session.execute(text("DELETE FROM remote_guild_membership_intents"))
        guild.sync_status = "failed"
        guild.unavailable = True
        await session.commit()
        assert not await replica_access_ended(session, local, guild)
        assert await guilds.synchronize_guild(session, local, guild, revoked_user_ids=removed) == []
        await session.commit()
        assert [call.args[4].split("/")[-1] for call in request.await_args_list] == [
            "events",
            "snapshot",
            "events",
        ]
        assert removed == [7]
        assert await replica_access_ended(session, local, guild)
        # The local attachment must retain its inaccessible FK anchor.
        assert list(await session.scalars(text("SELECT id FROM messages"))) == [107]
        assert await session.scalar(text("SELECT unavailable FROM channels WHERE id=10"))


@pytest.mark.asyncio
async def test_full_peer_queue_preserves_guild_writes_and_security_controls(
    postgres_schema, migrate_to, monkeypatch, caplog
):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from sqlalchemy import select, text

    from app.db.models import FederationEvent, FederationOutbox, InstanceBlock
    from app.federation import delivery, events

    await _seed_remote_guild(postgres_schema, migrate_to)
    await postgres_schema.execute(
        text(
            "INSERT INTO guilds (id,origin_domain,name,owner_id,owner_domain) "
            "VALUES (43,'local.example','Home',7,'local.example')"
        )
    )
    local = quota_settings().model_copy(update={"domain": "local.example"})
    peer = "remote.example"
    monkeypatch.setattr(delivery, "MAX_QUEUE_EVENTS", 1)
    monkeypatch.setattr(
        events,
        "self_private_key",
        AsyncMock(return_value=("ed25519:test", Ed25519PrivateKey.generate())),
    )
    async with AsyncSession(bind=postgres_schema, expire_on_commit=False) as session:

        async def send(kind, seq, *, retained=True):
            context = {"guild_id": "43", "guild_domain": local.domain}
            if retained:
                context["seq"] = str(seq)
            event = {
                "type": kind,
                "context": context,
                "origin": local.domain,
                "event_id": f"kcfe_example_event_{seq}",
                "content": {},
            }
            if retained:
                session.add(
                    GuildEvent(
                        guild_id=43,
                        guild_domain=local.domain,
                        seq=seq,
                        event_id=event["event_id"],
                        envelope=event,
                    )
                )
            await events.queue_event(session, local, peer, event)

        await send("guild.channel.update", 1)
        await send("guild.message.delete", 2)
        await send("guild.event.redacted", 3)
        await send("guild.access.revoked", 40, retained=False)
        await session.commit()
        assert peer in caplog.text
        session.add(InstanceBlock(domain=peer, level="suspend"))
        await session.flush()
        await send("guild.channel.update", 4)
        await session.commit()
        queued = list(
            await session.scalars(
                select(FederationEvent).join(FederationOutbox).order_by(FederationOutbox.id)
            )
        )
        assert [row.event_type for row in queued] == [
            "guild.channel.update",
            "guild.resync.required",
            "guild.access.revoked",
        ]
        assert await session.scalar(text("SELECT count(*) FROM federation_events")) == 3
        marker = queued[1].envelope
        assert marker["context"]["snapshot_seq"] == "3"
        assert marker["signatures"][local.domain]["ed25519:test"]
        assert await session.scalar(text("SELECT count(*) FROM guild_events")) == 4
        with pytest.raises(delivery.FederationOutboxCapacityExceeded):
            await send("dm.open.request", 5, retained=False)


@pytest.mark.asyncio
async def test_catch_up_after_missed_ownership_transfer(postgres_schema, migrate_to, monkeypatch):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from sqlalchemy import text

    from app.api import federation
    from app.core.federation import sign_envelope
    from app.federation.schemas import EventEnvelope
    from app.federation.security import FederationPrincipal

    await _seed_remote_guild(postgres_schema, migrate_to)
    origin = "remote.example"
    key = Ed25519PrivateKey.generate()
    principal = FederationPrincipal(origin=origin, key_id="ed25519:test")
    local = quota_settings().model_copy(update={"domain": "local.example"})
    enqueue = AsyncMock()
    monkeypatch.setattr(federation, "enqueue_best_effort", enqueue)
    timestamp = int(datetime.now(UTC).timestamp() * 1000)
    async with AsyncSession(bind=postgres_schema, expire_on_commit=False) as session:
        session.add(
            PeerKey(
                domain=origin,
                key_id=principal.key_id,
                public_key=key.public_key().public_bytes_raw(),
            )
        )
        await session.execute(
            text(
                "INSERT INTO users (id,origin_domain,username,is_local,"
                "federation_introduced_by_domain,account_type) VALUES "
                "(98,'remote.example','successor',false,'remote.example','human')"
            )
        )
        await session.execute(
            text(
                "INSERT INTO guild_members(guild_id,guild_domain,user_id,user_domain,joined_at) "
                "VALUES(42,'remote.example',7,'local.example',now()),"
                "(42,'remote.example',98,'remote.example',now())"
            )
        )
        await session.flush()
        guild = await session.get(Guild, (42, origin))
        assert guild.owner_id == 99

        async def receive(actor):
            raw = {
                "event_id": f"kcfe_catch_up_after_transfer_{actor}",
                "origin": origin,
                "type": "guild.resync.required",
                "ts": timestamp,
                "actor": {"id": str(actor), "domain": origin},
                "context": {"guild_id": "42", "guild_domain": origin, "snapshot_seq": "2"},
                "content": {"reason": "catch_up"},
            }
            raw["signatures"] = {origin: {principal.key_id: sign_envelope(raw, key)}}
            return await federation.process_event(
                session,
                AsyncMock(),
                local,
                principal,
                EventEnvelope.model_validate(raw),
                AsyncMock(),
            )

        result = await receive(98)
        assert result.code == "KAED_FED_RESYNC_RETRY", result
        enqueue.assert_awaited_once_with(federation.federation_guild_sync, origin, 42)
        await session.refresh(guild)
        assert guild.sync_status == "stale" and guild.owner_id == 99

        # A marker cannot change ownership. Only the authoritative sync can.
        guild.owner_id = 98
        guild.last_event_seq = 2
        guild.next_event_seq = 3
        guild.sync_status = "ready"
        await session.commit()
        assert (await receive(98)).status == "accepted"
        assert (await receive(99)).status == "rejected"


@pytest.mark.asyncio
async def test_abandoned_join_stops_delaying_delivery_and_a_retry_owns_its_intent(
    postgres_schema, migrate_to
):
    from sqlalchemy import text

    from app.api.federation import remote_guild_snapshot_is_pending
    from app.federation.guilds import begin_remote_guild_join, fail_remote_guild_join

    await _seed_remote_guild(postgres_schema, migrate_to)
    local = quota_settings().model_copy(update={"domain": "local.example"})
    target = dict(guild_id=43, guild_domain="remote.example", user_id=7, user_domain=local.domain)
    async with AsyncSession(bind=postgres_schema, expire_on_commit=False) as session:

        async def pending():
            return await remote_guild_snapshot_is_pending(session, local, 43, "remote.example")

        first = await begin_remote_guild_join(session, local, **target)
        await session.commit()
        assert await pending()
        await session.execute(
            text("UPDATE remote_guild_membership_intents SET updated_at=now()-interval '3 minutes'")
        )
        assert not await pending()
        retry = await begin_remote_guild_join(session, local, **target)
        await session.commit()
        await fail_remote_guild_join(session, attempt=first, **target)
        assert await pending()
        await fail_remote_guild_join(session, attempt=retry, **target)
        assert not await pending()


@pytest.mark.asyncio
async def test_remote_commit_waits_for_replica_capacity_without_resending(
    postgres_schema, migrate_to, monkeypatch
):
    from fastapi import Response
    from sqlalchemy import text

    from app.api import channels
    from app.federation.storage_report import storage_report

    await _seed_remote_guild(postgres_schema, migrate_to)
    enqueue = AsyncMock()
    monkeypatch.setattr(channels, "enqueue_best_effort", enqueue)
    monkeypatch.setattr(channels, "publish_replica_guild_status", AsyncMock())
    tight = quota_settings().model_copy(
        update={"domain": "local.example", "federation_replica_max_rows_per_guild": 1}
    )
    async with AsyncSession(
        bind=postgres_schema, expire_on_commit=False, join_transaction_mode="create_savepoint"
    ) as session:
        guild = await session.get(Guild, (42, "remote.example"))
        await session.execute(
            text(
                "INSERT INTO messages (id,origin_domain,channel_id,channel_domain,"
                "author_id,author_domain,content) "
                "VALUES(111,'remote.example',10,'remote.example',7,'local.example','committed')"
            )
        )
        guild.last_event_seq, guild.next_event_seq = 1, 2
        response = Response()
        result = await channels._admit_committed_guild_message(
            session, AsyncMock(), tight, guild, {(1, "local.example")}, response, "nonce"
        )
        assert response.status_code == 202
        assert result == {"status": "queued", "client_nonce": "nonce"}
        assert guild.sync_status == "quota_paused" and guild.last_event_seq == 0
        assert not await session.scalar(text("SELECT count(*) FROM messages WHERE id=111"))
        enqueue.assert_awaited_once_with(channels.media_process, 1, "local.example")
        # A new budget can fit the current ledger before the retry runs.
        report = await storage_report(session, quota_settings())
        [paused] = report["replicas"]["affected_guilds"]
        assert paused["paused"] and paused["blocked_by"] is None
        rejected = paused["last_rejection"]
        assert rejected["scope"] == "guild" and rejected["resource"] == "rows"
        assert rejected["used"] > rejected["limit"] == 1
        guild.sync_error = "private diagnostic details"
        await session.flush()
        report = await storage_report(session, quota_settings())
        assert report["replicas"]["affected_guilds"][0]["last_rejection"] is None
        assert "private diagnostic details" not in str(report)


@pytest.mark.asyncio
async def test_history_sweeps_pass_persistent_candidates_and_wrap(
    postgres_schema, migrate_to, monkeypatch
):
    from sqlalchemy import text

    from app.federation import history

    await _seed_remote_guild(postgres_schema, migrate_to)
    for statement in (
        "INSERT INTO guilds (id,origin_domain,name,owner_id,owner_domain) "
        "VALUES (43,'remote.example','More',99,'remote.example')",
        "INSERT INTO guild_members (guild_id,guild_domain,user_id,user_domain,joined_at) "
        "SELECT id,origin_domain,7,'local.example',now() FROM guilds",
        "INSERT INTO channels (id,origin_domain,guild_id,guild_domain,type,name,created_floor_id) "
        "VALUES (11,'remote.example',43,'remote.example',0,'general',1)",
        "INSERT INTO messages (id,origin_domain,channel_id,channel_domain,author_id,"
        "author_domain,content) "
        "VALUES (111,'remote.example',11,'remote.example',99,'remote.example','cached')",
        "INSERT INTO guild_history_imports (export_id,export_domain,guild_id,guild_domain,"
        "requester_user_id,requester_user_domain,requester_member_version,baseline_seq,"
        "permission_generation,history_policy_generation) VALUES "
        "(2,'remote.example',43,'remote.example',7,'local.example',1,0,1,1)",
        "INSERT INTO federated_history_messages (message_id,message_domain,export_id,"
        "export_domain) "
        "VALUES (111,'remote.example',2,'remote.example')",
    ):
        await postgres_schema.execute(text(statement))

    monkeypatch.setattr(history, "HISTORY_SWEEP_BATCH", 1)
    async with AsyncSession(bind=postgres_schema) as session:
        for query in (history.history_sync_candidates, history.history_revocation_candidates):
            cursor = AsyncMock()
            cursor.get.return_value = None

            async def page(cursor=cursor, query=query):
                rows = await history.history_sweep_page(
                    session, cursor, "position", query("local.example")
                )
                return [row[0] for row in rows]

            assert await page() == [42]
            cursor.get.return_value = cursor.set.await_args.args[1].encode()
            assert await page() == [43]
            cursor.delete.assert_awaited_once_with("position")
            cursor.get.return_value = None
            assert await page() == [42]


@pytest.mark.asyncio
async def test_history_revocation_repairs_only_purged_cursors_and_expires_media(
    postgres_schema, migrate_to
):
    from sqlalchemy import text

    from app.db.models import Channel
    from app.federation.history import purge_ineligible_federated_history

    await _seed_remote_guild(postgres_schema, migrate_to)
    # 107 has a local attachment, 109 is held for safety review. Both
    # survive even though other imports from the same channel must go.
    for statement in (
        "INSERT INTO guild_members(guild_id,guild_domain,user_id,user_domain,joined_at) "
        "VALUES (42,'remote.example',99,'remote.example',now())",
        "INSERT INTO federated_history_messages "
        "(message_id,message_domain,export_id,export_domain) "
        "SELECT id,origin_domain,1,origin_domain FROM messages WHERE id>=107",
        "UPDATE messages SET safety_state='pending_review' WHERE id=109",
        "INSERT INTO users (id,origin_domain,username,is_local,account_type) "
        "VALUES (8,'local.example','second',true,'bot')",
        "UPDATE channels SET updated_at='2026-01-01' WHERE id=10",
        "INSERT INTO read_states(user_id,user_domain,channel_id,channel_domain,"
        "last_message_id,last_message_domain,read_version) VALUES "
        "(7,'local.example',10,'remote.example',108,'remote.example',3),"
        "(8,'local.example',10,'remote.example',100,'remote.example',4)",
        "INSERT INTO remote_media_cache(origin_domain,attachment_id,variant,object_key,size,"
        "expires_at) VALUES ('remote.example',2,'original','original',1,now()+interval '1 day'),"
        "('remote.example',2,'preview','preview',1,now()+interval '1 day'),"
        "('remote.example',3,'original','other',1,now()+interval '1 day')",
    ):
        await postgres_schema.execute(text(statement))
    async with AsyncSession(bind=postgres_schema, expire_on_commit=False) as session:
        guild = await session.get(Guild, (42, "remote.example"))
        channel = await session.get(Channel, (10, "remote.example"))
        assert channel.last_message_id == 110
        authority_version = channel.updated_at
        local = quota_settings().model_copy(update={"domain": "local.example"})
        assert await purge_ineligible_federated_history(session, local, guild) == 3
        await session.execute(text("SET CONSTRAINTS ALL IMMEDIATE"))
        assert (
            await session.execute(
                text(
                    "SELECT last_message_id,last_message_domain,read_version "
                    "FROM read_states ORDER BY user_id"
                )
            )
        ).all() == [(107, "remote.example", 3), (None, None, 4)]
        assert channel.last_message_id == 109 and channel.updated_at == authority_version
        assert await session.scalar(text("SELECT last_message_id FROM channels WHERE id=10")) == 109
        assert await session.scalar(text("SELECT message_id FROM attachments WHERE id=1")) == 107
        assert (
            await session.scalars(
                text(
                    "SELECT object_key FROM remote_media_cache WHERE expires_at<=now() "
                    "ORDER BY object_key"
                )
            )
        ).all() == ["original", "preview"]
        assert await purge_ineligible_federated_history(session, local, guild) == 0
        assert await session.scalar(text("SELECT last_message_id FROM channels WHERE id=10")) == 109
