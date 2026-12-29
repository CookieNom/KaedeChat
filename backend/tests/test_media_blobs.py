from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Attachment, MediaBlob
from app.media import blobs, jobs
from app.media.payloads import federation_attachment_payload
from app.media.processing import content_digest
from app.media.service import clean_object_key
from app.media.storage import StorageError

CONFIG = SimpleNamespace(
    domain="home.test",
    media_attachments_bucket="uploads",
    media_derived_bucket="derived",
    media_max_attachment_bytes=1024,
)


def upload(identifier):
    digest = content_digest(b"test")
    return Attachment(
        id=identifier,
        origin_domain=CONFIG.domain,
        purpose="attachment",
        encryption_mode="plaintext",
        scan_status="clean",
        detected_content_type="image/jpeg",
        filename=f"{identifier}.jpg",
        size=4,
        content_sha256=digest,
        object_key=clean_object_key(CONFIG.domain, identifier, digest),
        variants={
            "poster": {
                "object_key": f"home.test/{identifier}/poster.webp",
                "size": 4,
                "content_type": "image/webp",
            }
        },
    )


@pytest.fixture
async def registry(postgres_schema):
    for table in ("attachments", "child_safety_cases", "child_safety_evidence", "video_encodes"):
        await postgres_schema.execute(
            text(f"CREATE TABLE {table} AS TABLE public.{table} WITH NO DATA")
        )
    await postgres_schema.execute(
        text("ALTER TABLE attachments ADD PRIMARY KEY (id,origin_domain)")
    )
    await postgres_schema.run_sync(MediaBlob.__table__.create)
    async with AsyncSession(
        postgres_schema, expire_on_commit=False, join_transaction_mode="create_savepoint"
    ) as session:
        yield session


async def sweep(session, storage):
    await session.execute(update(MediaBlob).values(check_at=datetime.now(UTC)))
    return await blobs.sweep_blobs(session, CONFIG, storage)


async def test_backfill_preserves_identity_and_reclaims_only_unreferenced_generations(
    registry, monkeypatch
):
    storage = AsyncMock()
    storage.get.return_value = b"test"
    monkeypatch.setattr(jobs, "S3Storage", lambda _: storage)
    first, second, encrypted, remote = map(upload, range(1, 5))
    encrypted.encryption_mode = "e2ee"
    remote.origin_domain = "peer.test"
    registry.add_all([first, second, encrypted, remote])
    await registry.commit()
    assert await blobs.backfill(registry, CONFIG, storage, limit=1) == 1
    assert await blobs.backfill(registry, CONFIG, storage, limit=5) == 1
    assert await blobs.backfill(registry, CONFIG, storage, limit=5) == 0
    assert first.object_key == second.object_key and blobs.shared(first.object_key)
    assert first.variants == second.variants
    assert storage.put.await_count == 2
    assert await blobs.storage_stats(registry, CONFIG.domain) == {
        "media_logical_bytes": 16,
        "media_stored_bytes": 8,
        "media_duplicate_count": 2,
    }
    assert await sweep(registry, storage) == 4
    storage.delete.reset_mock()
    first.deleted_at = datetime.now(UTC)
    await registry.commit()
    await jobs.purge_local_attachment(registry, CONFIG, first.id, CONFIG.domain)
    assert await sweep(registry, storage) == 0
    storage.delete.assert_not_awaited()
    wire = federation_attachment_payload(second)
    assert wire["id"] == "2" and wire["filename"] == "2.jpg"
    assert "object_key" not in wire["variants"]["poster"]
    assert wire["content_sha256"] == content_digest(b"test")
    second.deleted_at = datetime.now(UTC)
    await registry.commit()
    assert await sweep(registry, storage) == 0
    storage.delete.side_effect = StorageError("outage")
    assert await sweep(registry, storage) == 0
    third = upload(5)
    third.object_key = await blobs.store_blob(
        registry, CONFIG, storage, third, "original", b"test", "image/jpeg", third.content_sha256, 4
    )
    assert third.object_key != first.object_key
    registry.add(third)
    await registry.commit()
    storage.delete.side_effect = None
    assert await sweep(registry, storage) == 2
    assert all(c.args[1] != third.object_key for c in storage.delete.await_args_list)


async def test_failed_put_never_reused_and_renditions_must_match(registry):
    storage = AsyncMock()
    item = upload(1)

    async def publish(data):
        return await blobs.store_blob(
            registry,
            CONFIG,
            storage,
            item,
            "poster",
            data,
            "image/webp",
            content_digest(data),
            len(data),
        )

    storage.put.side_effect = StorageError("outage")
    with pytest.raises(StorageError):
        await publish(b"one")
    await registry.commit()
    storage.put.side_effect = None
    key = await publish(b"one")
    assert key == await publish(b"one")
    assert key != await publish(b"two")
    assert storage.put.await_count == 3


async def test_identical_uploads_scan_separately_and_share_only_clean_bytes(registry, monkeypatch):
    body = b"%PDF-1.7\n"
    storage = AsyncMock()
    storage.get.return_value = body
    scan = AsyncMock(return_value="clean")
    monkeypatch.setattr(jobs, "S3Storage", lambda _: storage)
    monkeypatch.setattr(jobs, "clamav_scan", scan)
    assets = [upload(1), upload(2)]
    for asset in assets:
        asset.scan_status = "pending"
        asset.finalized_at = datetime.now(UTC)
        asset.object_key = f"home.test/{asset.id}/staging/original"
        asset.size = len(body)
        asset.content_type = "application/pdf"
        asset.content_sha256 = None
        asset.variants = {}
        registry.add(asset)
        await registry.commit()
        assert (
            await jobs.process_attachment_record(registry, CONFIG, asset.id, CONFIG.domain)
            == "clean"
        )
    assert scan.await_count == 2
    assert storage.delete.await_count == 2
    storage.put.assert_awaited_once_with("uploads", assets[0].object_key, body, "application/pdf")
    assert assets[0].object_key == assets[1].object_key


async def test_scanner_outage_leaves_upload_private_and_retryable(registry, monkeypatch):
    config = SimpleNamespace(
        **vars(CONFIG),
        media_scan_enabled=True,
        media_clamav_host="scanner.test",
        media_clamav_port=3310,
    )
    body = b"%PDF-1.7\n"
    asset = upload(8)
    asset.scan_status = "pending"
    asset.finalized_at = datetime.now(UTC)
    staging = "home.test/8/staging/original"
    asset.object_key = staging
    asset.size = len(body)
    asset.content_type = "application/pdf"
    asset.content_sha256 = None
    asset.variants = {}
    registry.add(asset)
    await registry.commit()
    storage = AsyncMock()
    storage.get.return_value = body
    monkeypatch.setattr(jobs, "S3Storage", lambda _: storage)
    with monkeypatch.context() as unavailable:
        unavailable.setattr(
            "asyncio.open_connection", AsyncMock(side_effect=ConnectionRefusedError())
        )
        with pytest.raises(RuntimeError, match="scanner is unavailable"):
            await jobs.process_attachment_record(registry, config, 8, CONFIG.domain)
    assert asset.scan_status == "failed" and asset.object_key == staging
    storage.put.assert_not_awaited()
    storage.delete.assert_not_awaited()
    monkeypatch.setattr(jobs, "clamav_scan", AsyncMock(return_value="clean"))
    assert await jobs.process_attachment_record(registry, config, 8, CONFIG.domain) == "clean"
    assert asset.object_key != staging


async def test_concurrent_publication_and_rollback_receipt(postgres_schema):
    import asyncio
    from uuid import uuid4

    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    schema = f"blob_{uuid4().hex}"
    engine = create_async_engine(
        postgres_schema.engine.url, connect_args={"server_settings": {"search_path": schema}}
    )
    factory = async_sessionmaker(engine)
    storage = AsyncMock()
    try:
        async with engine.begin() as conn:
            await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
            await conn.run_sync(MediaBlob.__table__.create)

        async def publish(identifier):
            async with factory.begin() as session:
                return await blobs.store_blob(
                    session,
                    CONFIG,
                    storage,
                    upload(identifier),
                    "original",
                    b"test",
                    "image/jpeg",
                    content_digest(b"test"),
                    4,
                )

        first, second = await asyncio.gather(publish(1), publish(2))
        assert first == second
        assert storage.put.await_count == 1

        async with factory() as session:
            key = await blobs.store_blob(
                session,
                CONFIG,
                storage,
                upload(3),
                "poster",
                b"test",
                "image/webp",
                content_digest(b"test"),
                4,
            )
            await session.rollback()
            receipt = await session.get(MediaBlob, key)
            assert receipt is not None and receipt.fingerprint is None
    finally:
        async with engine.begin() as conn:
            await conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        await engine.dispose()


async def test_federated_peer_cannot_follow_shared_bytes_into_another_dm(registry, monkeypatch):
    from fastapi import HTTPException

    from app.api import federation

    for table in (
        "messages",
        "channels",
        "dm_participants",
        "dm_conversations",
        "media_tombstone_sources",
    ):
        await registry.execute(text(f"CREATE TABLE {table} AS TABLE public.{table} WITH NO DATA"))
    storage = AsyncMock()
    storage.get.return_value = b"test"
    monkeypatch.setattr(federation, "S3Storage", lambda _: storage)
    monkeypatch.setattr(federation, "enforce_federation_route_rate_limit", AsyncMock())
    record = AsyncMock()
    monkeypatch.setattr(federation, "record_attachment_recipients", record)
    for identifier in (1, 2):
        item = upload(identifier)
        item.message_id, item.message_domain = identifier, CONFIG.domain
        item.object_key = await blobs.store_blob(
            registry,
            CONFIG,
            storage,
            item,
            "original",
            b"test",
            "image/jpeg",
            item.content_sha256,
            4,
        )
        registry.add(item)
        await registry.execute(
            text("INSERT INTO channels(id,origin_domain) VALUES (:id,'home.test')"),
            {"id": identifier},
        )
        await registry.execute(
            text(
                "INSERT INTO messages(id,origin_domain,channel_id,channel_domain) "
                "VALUES (:id,'home.test',:id,'home.test')"
            ),
            {"id": identifier},
        )
    await registry.execute(
        text(
            "INSERT INTO dm_participants(conversation_id,conversation_domain,user_id,user_domain) "
            "VALUES (2,'home.test',10,'peer.test')"
        )
    )
    await registry.commit()
    assert storage.put.await_count == 1

    async def get(identifier):
        return await federation.federation_media_get(
            str(identifier),
            "original",
            conversation_id=None,
            conversation_domain=None,
            message_id=None,
            message_domain=None,
            requester_id=None,
            requester_domain=None,
            principal=SimpleNamespace(origin="peer.test"),
            session=registry,
            redis=AsyncMock(),
            settings=CONFIG,
        )

    with pytest.raises(HTTPException) as denied:
        await get(1)
    assert denied.value.status_code == 404
    storage.get.assert_not_awaited()
    assert (await get(2)).body == b"test"
    assert record.await_args.args[1] == {(2, CONFIG.domain)}


async def test_scheduled_batches_resume_past_failed_upload_and_retry_next_pass(registry):
    registry.add_all([upload(1), upload(2), upload(3)])
    await registry.commit()
    storage = AsyncMock()
    storage.get.side_effect = [StorageError("missing"), b"test", b"test"]
    redis = AsyncMock()
    state = {}

    async def save(key, value, *, nx=False, ex=None):
        if nx and key in state:
            return False
        state[key] = value
        return True

    redis.set.side_effect = save
    redis.get.side_effect = state.get

    async def run():
        return await blobs.backfill(registry, CONFIG, storage, limit=2, redis=redis)

    assert await run() == 1
    storage.get.side_effect = None
    storage.get.return_value = b"test"
    storage.get.reset_mock()
    # A second delivery within the same lease must do no work.
    assert await run() == 0
    storage.get.assert_not_awaited()

    lease = next(k for k in state if k.endswith(":lease"))
    del state[lease]
    assert await run() == 1
    assert storage.get.await_count == 2
    assert not blobs.shared((await registry.get(Attachment, (1, CONFIG.domain))).object_key)
    # No more work until the end-of-pass cooldown expires.
    del state[lease]
    assert await run() == 0
    state.clear()
    assert await run() == 1
    assert blobs.shared((await registry.get(Attachment, (1, CONFIG.domain))).object_key)
    assert storage.put.await_count == 2


@pytest.mark.parametrize("revoke", [False, True])
async def test_detached_render_rechecks_revocation_and_never_reads_staging(
    registry, monkeypatch, revoke
):
    import io

    from PIL import Image

    source = io.BytesIO()
    Image.new("RGB", (48, 48), "blue").save(source, format="PNG")
    data = source.getvalue()
    asset = upload(8)
    asset.scan_status = "pending"
    asset.finalized_at = datetime.now(UTC)
    asset.object_key = "home.test/8/staging/original"
    asset.size = len(data)
    asset.content_type = "image/png"
    asset.content_sha256 = None
    asset.variants = {}
    asset.uploader_domain = CONFIG.domain
    asset.uploader_id = 1
    registry.add(asset)
    await registry.commit()
    objects = {asset.object_key: data}
    storage = AsyncMock()
    storage.get.side_effect = lambda bucket, key, **kwargs: objects[key]
    storage.put.side_effect = lambda bucket, key, body, kind: objects.update({key: body})
    scan = AsyncMock(return_value="clean")
    monkeypatch.setattr(jobs, "S3Storage", lambda _: storage)
    monkeypatch.setattr(jobs, "clamav_scan", scan)
    monkeypatch.setattr(jobs, "scan_image", AsyncMock(return_value=None))
    monkeypatch.setattr(jobs, "discard_attachment", AsyncMock())
    config = SimpleNamespace(**vars(CONFIG), photodna_enabled=False)
    enqueue = AsyncMock()
    assert (
        await jobs.process_attachment_record(
            registry, config, 8, CONFIG.domain, defer_render=enqueue
        )
        == "deferred_image"
    )
    stage = enqueue.await_args.args[0]
    assert objects[stage.key] == data and asset.scan_status == "pending"
    objects[asset.staging_object_key] = b"client rewrote the upload"
    if revoke:
        terminal = upload(9)
        terminal.content_sha256 = stage.digest
        terminal.scan_status = "infected"
        registry.add(terminal)
        await registry.commit()
    monkeypatch.setattr(jobs, "scratch_paused", lambda _: True)
    if not revoke:
        assert (
            await jobs.process_attachment_record(
                registry, config, 8, CONFIG.domain, render_input=stage
            )
            == "deferred_scratch"
        )
        assert asset.scan_status == "pending" and not asset.variants
        monkeypatch.setattr(jobs, "scratch_paused", lambda _: False)
    result = await jobs.process_attachment_record(
        registry, config, 8, CONFIG.domain, render_input=stage
    )
    assert storage.get.await_args.args[1] == stage.key
    scan.assert_awaited_once()
    if revoke:
        assert result == "rejected" and not asset.variants
    else:
        assert result == "clean" and blobs.shared(asset.object_key)
        assert objects[asset.object_key] == data
        key = asset.object_key
        assert (
            await jobs.process_attachment_record(
                registry, config, 8, CONFIG.domain, render_input=stage
            )
            == "stale"
        )
        assert asset.object_key == key


async def test_media_sweep_reaches_past_a_full_batch_of_failed_scans(registry, monkeypatch):
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from app import tasks
    from app.core import metrics
    from app.core.settings import get_settings

    settings = get_settings().model_copy(update={"domain": CONFIG.domain})
    sessions = async_sessionmaker(registry.bind, expire_on_commit=False)
    for i in range(1, 102):
        asset = upload(i)
        asset.scan_status = "failed" if i <= 100 else "pending"
        asset.finalized_at = datetime.now(UTC)
        registry.add(asset)
    await registry.commit()

    cursor = {}
    redis = AsyncMock()
    redis.get.side_effect = cursor.get
    redis.set.side_effect = lambda key, value, **kw: cursor.update({key: value})
    redis.delete.side_effect = lambda key: cursor.pop(key, None)
    wake = AsyncMock()
    monkeypatch.setattr(tasks, "get_settings", lambda: settings)
    monkeypatch.setattr(
        tasks, "create_engine_and_sessionmaker", lambda url: (AsyncMock(), sessions)
    )
    monkeypatch.setattr(tasks, "broker_client", lambda *args, **kw: redis)
    monkeypatch.setattr(tasks, "enqueue_best_effort", wake)
    monkeypatch.setattr(metrics, "observe_job", AsyncMock())
    # No change in scan status between ticks. Each eligible upload should get
    # one wake before the sweep starts over.
    assert await tasks.media_processing_sweep() == 100
    assert await tasks.media_processing_sweep() == 1
    assert {call.args[1] for call in wake.await_args_list} == set(range(1, 102))
    assert await tasks.media_processing_sweep() == 100
