from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.api.media import select_variant
from app.db.models import Attachment, MediaBlob, VideoEncode
from app.media import video_queue
from app.media.processing import content_digest
from app.media.storage import StorageError


def config():
    return SimpleNamespace(
        domain="home.test",
        media_video_encode_slots=1,
        media_attachments_bucket="uploads",
        media_derived_bucket="derived",
    )


def video(identifier=1):
    return Attachment(
        id=identifier,
        origin_domain="home.test",
        message_id=10,
        message_domain="home.test",
        purpose="attachment",
        encryption_mode="plaintext",
        scan_status="clean",
        detected_content_type="video/quicktime",
        filename="movie.mov",
        object_key="original",
        size=4,
        content_sha256=content_digest(b"test"),
        variants={"poster": {"object_key": "poster.webp"}},
    )


@pytest.mark.parametrize(
    "changes",
    [
        {"encryption_mode": "e2ee"},
        {"origin_domain": "other.test"},
        {"scan_status": "pending"},
        {"report_id": 1},
        {"deleted_at": datetime.now(UTC)},
        {"source_attachment_id": 2},
        {"size": video_queue.MAX_INPUT + 1},
        {"purpose": "report_evidence"},
    ],
)
def test_only_scanned_local_video_enters_queue(changes):
    item = video()
    for key, value in changes.items():
        setattr(item, key, value)
    assert not video_queue.eligible(item, config())


@pytest.fixture
async def queue(postgres_schema):
    # Copy just the projections needed here, without setting up a whole guild.
    for table in ("attachments", "messages"):
        await postgres_schema.execute(
            text(f"CREATE TABLE {table} AS TABLE public.{table} WITH NO DATA")
        )
    await postgres_schema.execute(
        text("ALTER TABLE attachments ADD PRIMARY KEY (id,origin_domain)")
    )
    await postgres_schema.run_sync(MediaBlob.__table__.create)
    await postgres_schema.run_sync(VideoEncode.__table__.create)
    await postgres_schema.execute(
        text("INSERT INTO messages(id,origin_domain) VALUES(10,'home.test')")
    )
    factory = async_sessionmaker(
        postgres_schema, expire_on_commit=False, join_transaction_mode="create_savepoint"
    )
    async with factory.begin() as session:
        for item in [video(1), video(2)]:
            session.add(item)
            await session.flush()
            await video_queue.queue_video(session, config(), item)
            await video_queue.queue_video(session, config(), item)
    return factory


async def test_queue_limits_claims_and_fences_expired_worker(queue):
    async with queue.begin() as session:
        assert len(list(await session.scalars(select(VideoEncode)))) == 2
        first = await video_queue.claim(session, config())
        assert first.attempts == 1
    async with queue.begin() as session:
        assert await video_queue.claim(session, config()) is None
        job = await video_queue.own_job(session, first)
        job.run_at = datetime.now(UTC) - timedelta(seconds=2)
    async with queue.begin() as session:
        replacement = await video_queue.claim(session, config())
        assert replacement.attempts == 2
    async with queue.begin() as session:
        assert await video_queue.own_job(session, first) is None


async def test_publish_only_after_successful_upload_and_retry_notification(queue, monkeypatch):
    cfg = config()
    storage = AsyncMock()
    monkeypatch.setattr(video_queue, "S3Storage", lambda _: storage)
    monkeypatch.setattr(video_queue, "fetch_source", AsyncMock())

    async def encode(source, output, mime):
        output.write_bytes(b"encoded")
        return {"size": 7, "content_type": "video/mp4"}

    monkeypatch.setattr(video_queue, "encode_video", encode)
    notify = AsyncMock()
    storage.put_file.side_effect = StorageError("unavailable")
    assert await video_queue.work_one(queue, cfg, notify)
    async with queue.begin() as session:
        item = await session.get(Attachment, (1, cfg.domain))
        assert select_variant(cfg, item, "original")[1] == "original"
        with pytest.raises(HTTPException):
            select_variant(cfg, item, "h264")
        job = await session.get(VideoEncode, (1, cfg.domain))
        job.run_at = datetime.now(UTC) - timedelta(seconds=1)
    notify.assert_not_awaited()
    storage.put_file.side_effect = None
    notify.side_effect = OSError("gateway down")
    assert await video_queue.work_one(queue, cfg, notify)
    async with queue.begin() as session:
        item = await session.get(Attachment, (1, cfg.domain))
        key = storage.put_file.await_args.args[1]
        assert select_variant(cfg, item, "h264") == ("derived", key, "movie.mp4")
        assert item.variants["poster"]["object_key"] == "poster.webp"
        job = await session.get(VideoEncode, (1, cfg.domain))
        job.run_at = datetime.now(UTC) - timedelta(seconds=1)
    notify.side_effect = None
    assert await video_queue.work_one(queue, cfg, notify)
    assert storage.put_file.await_count == 2
    assert notify.await_count == 2
    async with queue.begin() as session:
        assert await session.get(VideoEncode, (1, cfg.domain)) is None


@pytest.mark.parametrize("verdict", ["deleted", "infected", "quarantined", "rejected"])
async def test_revocation_during_encode(queue, monkeypatch, verdict):
    storage = AsyncMock()
    monkeypatch.setattr(video_queue, "S3Storage", lambda _: storage)
    monkeypatch.setattr(video_queue, "fetch_source", AsyncMock())

    async def remove_during_encode(source, output, mime):
        async with queue.begin() as session:
            if verdict == "deleted":
                item = await session.get(Attachment, (1, "home.test"))
                item.deleted_at = datetime.now(UTC)
            else:
                # A separate upload of the same bytes receives a verdict mid-encode.
                duplicate = await session.get(Attachment, (2, "home.test"))
                duplicate.scan_status = verdict
        output.write_bytes(b"encoded")
        return {"size": 7, "content_type": "video/mp4"}

    monkeypatch.setattr(video_queue, "encode_video", remove_during_encode)
    notify = AsyncMock()
    assert await video_queue.work_one(queue, config(), notify)
    if verdict == "rejected":
        # A neutral rejection is not evidence against other copies.
        storage.put_file.assert_awaited_once()
        notify.assert_awaited_once()
    else:
        storage.put_file.assert_not_awaited()
        notify.assert_not_awaited()


async def test_encode_produces_fast_start_mp4_with_every_frame(tmp_path):
    import asyncio
    import json
    import shutil

    if not shutil.which("ffmpeg") or not shutil.which("prlimit"):
        pytest.skip("Requires worker image")
    source = tmp_path / "video.mov"
    output = tmp_path / "playback.mp4"
    create = await asyncio.create_subprocess_exec(
        "ffmpeg",
        "-loglevel",
        "error",
        "-f",
        "lavfi",
        "-i",
        "testsrc2=s=96x160:r=30:d=0.5",
        "-c:v",
        "mpeg4",
        "-threads",
        "1",
        str(source),
    )
    assert await create.wait() == 0
    before = source.read_bytes()
    info = await video_queue.encode_video(source, output, "video/quicktime")
    assert source.read_bytes() == before
    encoded = output.read_bytes()
    assert info == {"width": 96, "height": 160, "size": len(encoded), "content_type": "video/mp4"}
    assert encoded.index(b"moov") < encoded.index(b"mdat")
    probe = await asyncio.create_subprocess_exec(
        "ffprobe",
        "-v",
        "error",
        "-show_entries",
        "stream=codec_name,nb_frames,pix_fmt",
        "-of",
        "json",
        str(output),
        stdout=asyncio.subprocess.PIPE,
    )
    reply, _ = await probe.communicate()
    assert json.loads(reply)["streams"][0] == {
        "codec_name": "h264",
        "nb_frames": "15",
        "pix_fmt": "yuv420p",
    }


async def test_hlg_highlights_retain_detail_in_sdr(tmp_path):
    import asyncio
    import shutil

    if not shutil.which("ffmpeg") or not shutil.which("prlimit"):
        pytest.skip("Requires worker image")

    async def ffmpeg(*args):
        process = await asyncio.create_subprocess_exec(
            "ffmpeg", "-v", "error", *args, stdout=asyncio.subprocess.PIPE
        )
        data, _ = await process.communicate()
        assert process.returncode == 0
        return data

    source = tmp_path / "hlg.mov"
    output = tmp_path / "playback.mp4"
    # Neutral 10-bit HLG patches at 75%, 87.5% and reference display peak.
    await ffmpeg(
        "-f",
        "lavfi",
        "-i",
        "nullsrc=s=96x64,format=yuv420p10le,geq=721+109.5*floor(X/32):512:512,"
        "setparams=range=tv:color_primaries=bt2020:colorspace=bt2020nc:color_trc=arib-std-b67",
        "-frames:v",
        "1",
        "-c:v",
        "libx264",
        "-crf",
        "0",
        str(source),
    )
    await video_queue.encode_video(source, output, "video/quicktime")
    frame = await ffmpeg("-i", str(output), "-pix_fmt", "yuv420p", "-f", "rawvideo", "-")
    diffuse, bright, peak = frame[16:96:32]
    assert 160 < diffuse < 200
    assert diffuse + 10 < bright < peak - 10
    assert 230 <= peak <= 237
