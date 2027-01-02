from __future__ import annotations

import asyncio
import hashlib
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, Mock

import anyio
import httpx
import pytest
from fastapi import HTTPException

import app.api.media as media_api
import app.media.jobs as media_jobs
from app.db.models import RemoteMediaCache, RemoteMediaOrphan
from app.media.photodna import PhotoDNAFinding, PhotoDNAMatchFlag
from app.media.storage import StorageError


class ChunkStream(httpx.AsyncByteStream):
    def __init__(self, chunks: list[bytes]) -> None:
        self.chunks = chunks

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for chunk in self.chunks:
            yield chunk


class DirectAsyncFile:
    """Test-only async facade; production uses AnyIO's worker-backed file API."""

    def __init__(self, path: Path, mode: str) -> None:
        self.handle = path.open(mode)

    async def __aenter__(self) -> DirectAsyncFile:
        return self

    async def __aexit__(self, *_args: object) -> None:
        self.handle.close()

    async def write(self, data: bytes) -> None:
        self.handle.write(data)


class DirectAsyncPath:
    def __init__(self, path: Path) -> None:
        self.path = path

    async def read_bytes(self) -> bytes:
        return self.path.read_bytes()

    async def unlink(self) -> None:
        os.unlink(self.path)

    async def exists(self) -> bool:
        return self.path.exists()


async def direct_open_file(path: Path, mode: str) -> DirectAsyncFile:
    return DirectAsyncFile(path, mode)


def install_direct_file_io(monkeypatch: pytest.MonkeyPatch) -> None:
    # The managed test host does not schedule AnyIO worker-thread jobs; this
    # facade keeps the test deterministic while exercising the chunked code.
    monkeypatch.setattr(media_api.anyio, "open_file", direct_open_file)
    monkeypatch.setattr(media_api.anyio, "Path", DirectAsyncPath)
    # These cache-pipeline tests use narrow session doubles and exercise the
    # spool/scan/reservation/swap phases. Capability revalidation has focused
    # coverage above, so keep that independent database walk out of the doubles.
    monkeypatch.setattr(media_api, "require_remote_media_binding_live", AsyncMock())


class CacheSession:
    def __init__(
        self,
        cached: object | None,
        *,
        total: int = 0,
        lease_expired: bool = False,
        photodna_report: int | None = None,
        photodna_reports: list[int | None] | None = None,
        cached_variants: list[RemoteMediaCache] | None = None,
    ) -> None:
        self.cached = cached
        self.total = total
        self.lease_expired = lease_expired
        self.photodna_report = photodna_report
        self.photodna_reports = list(photodna_reports or [])
        self.cached_variants = cached_variants or []
        self.cache_gets = 0
        self.commits = 0
        self.executed = False
        self.statements: list[object] = []
        self.added: list[object] = []
        self.deleted: list[object] = []
        self.info: dict[str, Any] = {}
        self.safety_report: object | None = None

    async def get(self, model: object, _key: object, **_kwargs: object) -> object | None:
        if model is media_api.RemoteMediaTombstone:
            return None
        if model is media_api.MediaTombstoneSource:
            return None
        if model is media_api.RemoteMediaCache:
            self.cache_gets += 1
            return self.cached if not _kwargs.get("with_for_update") else None
        if model is media_api.RemoteMediaOrphan:
            return None
        if model is media_api.Message:
            return None
        raise AssertionError("unexpected cache model lookup")

    async def scalar(self, statement: object) -> object:
        if getattr(statement, "column_descriptions", [{}])[0].get("name") == "AbuseReport":
            return self.safety_report
        if "FROM abuse_reports" in str(statement):
            if self.photodna_reports:
                return self.photodna_reports.pop(0)
            return self.photodna_report
        if "FROM remote_media_orphans" in str(statement) and "sum(" not in str(statement):
            return None if self.lease_expired else self.added[0]
        return self.total if "sum(remote_media_cache.size)" in str(statement) else None

    async def execute(self, statement: object) -> None:
        self.executed = True
        self.statements.append(statement)

    async def scalars(self, statement: object) -> list[RemoteMediaCache]:
        if "FROM remote_media_cache" not in str(statement):
            raise AssertionError("unexpected scalar collection query")
        return self.cached_variants

    async def delete(self, value: object) -> None:
        self.deleted.append(value)

    def add(self, value: object) -> None:
        self.added.append(value)

    async def rollback(self) -> None:
        return None

    async def commit(self) -> None:
        self.commits += 1


def media_settings(*, max_bytes: int = 2048, cache_bytes: int = 8192) -> SimpleNamespace:
    return SimpleNamespace(
        domain="alpha.localhost",
        media_max_attachment_bytes=max_bytes,
        media_remote_cache_bytes=cache_bytes,
        media_remote_cache_bucket="remote-cache",
        media_remote_cache_ttl_days=30,
        photodna_enabled=False,
    )


def test_live_group_dm_media_query_carries_requester_without_history_scope() -> None:
    assert media_api.remote_media_federation_query(
        None,
        (42, "gamma.localhost"),
    ) == {
        "requester_id": "42",
        "requester_domain": "gamma.localhost",
    }


def test_group_dm_history_media_query_binds_scope_and_requester() -> None:
    assert media_api.remote_media_federation_query(
        ((30, "authority.localhost"), (20, "beta.localhost")),
        (42, "gamma.localhost"),
    ) == {
        "conversation_id": "30",
        "conversation_domain": "authority.localhost",
        "message_id": "20",
        "message_domain": "beta.localhost",
        "requester_id": "42",
        "requester_domain": "gamma.localhost",
    }


@pytest.mark.asyncio
async def test_final_remote_capability_recheck_observes_concurrent_tombstone() -> None:
    tombstone = SimpleNamespace(event_id="kcfe_delete")

    class TombstonedSession:
        def __init__(self) -> None:
            self.cache_lookup = AsyncMock()
            self.scalar = AsyncMock(return_value=None)

        async def get(self, model: object, _key: object, **_kwargs: object) -> object | None:
            if model is media_api.RemoteMediaTombstone:
                assert _kwargs.get("populate_existing") is True
                return tombstone
            if model is media_api.MediaTombstoneSource:
                return None
            if model is media_api.RemoteMediaCache:
                await self.cache_lookup()
                return None
            raise AssertionError("unexpected model lookup")

    session = TombstonedSession()

    with pytest.raises(HTTPException) as raised:
        await media_api.final_remote_cache_for_capability(
            cast(Any, session),
            origin_domain="beta.localhost",
            attachment_id=8,
            variant="original",
            local_domain="alpha.localhost",
        )

    assert raised.value.status_code == 404
    assert cast(dict[str, object], raised.value.detail)["code"] == "MEDIA_NOT_FOUND"
    session.scalar.assert_awaited_once()
    session.cache_lookup.assert_not_awaited()


async def test_known_remote_photodna_match_is_rejected_without_refetch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stream = AsyncMock()
    monkeypatch.setattr(media_api, "signed_stream_request", stream)
    session = CacheSession(None, photodna_report=900)
    configured = media_settings()

    with pytest.raises(HTTPException) as raised:
        await media_api.cache_remote_media(
            cast(Any, session),
            cast(Any, configured),
            origin_domain="beta.localhost",
            attachment_id=7,
            variant="thumbnail_128",
        )

    assert raised.value.status_code == 422
    assert cast(dict[str, object], raised.value.detail)["code"] == "REMOTE_MEDIA_REJECTED"
    assert session.commits == 0

    stream.assert_not_called()


@pytest.mark.parametrize("variant", ["thumbnail_512", "h264"])
async def test_remote_publication_race_or_legacy_origin(
    monkeypatch: pytest.MonkeyPatch,
    variant: str,
) -> None:
    install_direct_file_io(monkeypatch)
    response = httpx.Response(
        404,
        request=httpx.Request("GET", "https://beta.localhost/media"),
    )
    session = CacheSession(None)

    @asynccontextmanager
    async def stream(*_args: object, **_kwargs: object) -> AsyncIterator[httpx.Response]:
        yield response

    monkeypatch.setattr(media_api, "signed_stream_request", stream)

    with pytest.raises(HTTPException) as raised:
        await media_api.cache_remote_media(
            cast(Any, session),
            cast(Any, media_settings()),
            origin_domain="beta.localhost",
            attachment_id=7,
            variant=variant,
        )

    if variant == "h264":
        assert raised.value.status_code == 404
        assert not raised.value.headers
        return
    assert raised.value.status_code == 503
    assert cast(dict[str, object], raised.value.detail)["code"] == "REMOTE_MEDIA_BUSY"
    assert raised.value.headers == {"Retry-After": "1"}


async def test_photodna_match_retires_every_previously_clean_cached_variant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    thumbnail = SimpleNamespace(object_key="beta/7/thumbnail_128/hash", size=123)
    poster = SimpleNamespace(object_key="beta/7/poster/hash", size=456)
    copy = SimpleNamespace(object_key="beta/7/h264/hash", size=789)
    session = CacheSession(
        None,
        photodna_report=900,
        cached_variants=cast(list[RemoteMediaCache], [thumbnail, poster, copy]),
    )
    enqueue = AsyncMock()
    monkeypatch.setattr(media_api, "enqueue_best_effort", enqueue)

    with pytest.raises(HTTPException) as raised:
        await media_api.reject_known_photodna_match(
            cast(Any, session),
            origin_domain="beta.localhost",
            attachment_id=7,
        )

    assert raised.value.status_code == 422
    assert cast(dict[str, object], raised.value.detail)["code"] == "REMOTE_MEDIA_REJECTED"
    assert session.deleted == [thumbnail, poster, copy]
    assert session.commits == 1
    assert len(session.statements) == 3
    assert all("remote_media_orphans" in str(statement) for statement in session.statements)
    enqueue.assert_awaited_once_with(media_api.media_cache_gc)


async def test_proxy_media_releases_stalled_scanner_without_serving_bytes(monkeypatch):
    body = b"%PDF-1.7\n"

    @asynccontextmanager
    async def stream(*args, **kwargs):
        yield httpx.Response(
            200, headers={"Content-Type": "application/pdf"}, stream=ChunkStream([body])
        )

    config = media_settings()
    config.media_scan_enabled = True
    config.media_clamav_host = "scanner.test"
    config.media_clamav_port = 3310
    writer = Mock()
    writer.drain = asyncio.Event().wait
    monkeypatch.setattr(media_api, "signed_stream_request", stream)
    monkeypatch.setattr("app.media.processing.CLAMAV_SEND_TIMEOUT", 0)
    monkeypatch.setattr(asyncio, "open_connection", AsyncMock(return_value=(AsyncMock(), writer)))
    async with asyncio.timeout(2):
        with pytest.raises(HTTPException) as error:
            await media_api.proxy_history_bytes(
                CacheSession(None), config, "beta.localhost", 7, "original", {}
            )
    assert error.value.status_code == 503
    assert error.value.detail == {"code": "REMOTE_MEDIA_UNAVAILABLE"}
    writer.transport.abort.assert_called_once_with()


@pytest.mark.parametrize("failure", ["scanner", "storage"])
async def test_remote_scan_failure_or_pressure_removes_spool_before_reservation(
    monkeypatch, failure
):
    session = CacheSession(None)
    install_direct_file_io(monkeypatch)
    body = b"%PDF-1.7\n"
    paths = []

    @asynccontextmanager
    async def stream(*args, **kwargs):
        yield httpx.Response(
            200, headers={"Content-Type": "application/pdf"}, stream=ChunkStream([body])
        )

    async def scan(path, settings):
        paths.append(path)
        if failure == "scanner":
            raise RuntimeError("malware scanner is unavailable")
        return "clean"

    async def pressure(settings):
        return failure == "storage" and bool(paths)

    storage = AsyncMock()
    monkeypatch.setattr(media_api, "S3Storage", lambda _: storage)
    monkeypatch.setattr(media_api, "cache_pressure", pressure)
    monkeypatch.setattr(media_api, "enqueue_best_effort", AsyncMock())
    monkeypatch.setattr(media_api, "signed_stream_request", stream)
    monkeypatch.setattr(media_api, "clamav_scan_file", scan)
    with pytest.raises(HTTPException) as error:
        await media_api.cache_remote_media(
            session,
            media_settings(),
            origin_domain="beta.localhost",
            attachment_id=7,
            variant="original",
        )
    assert error.value.status_code == 503
    assert len(paths) == 1 and not paths[0].exists()
    storage.put_file.assert_not_awaited()
    assert not session.added and not session.commits


@pytest.mark.parametrize("variant", ["original", "h264"])
async def test_spool_scan_upload_pipeline_behavior(
    monkeypatch: pytest.MonkeyPatch,
    variant: str,
) -> None:
    body = b"\x89PNG\r\n\x1a\n" + (b"a" * 700)
    content_type = "image/png"
    if variant == "h264":
        body = b"\x00\x00\x00\x18ftypisom" + bytes(700)
        content_type = "video/mp4"
    digest = hashlib.sha256(body).hexdigest()
    response = httpx.Response(
        200,
        headers={"Content-Type": content_type, "Content-Length": str(len(body))},
        stream=ChunkStream([body[:17], body[17:513], body[513:]]),
        request=httpx.Request("GET", "https://beta.localhost/media"),
    )
    captured_path: Path | None = None
    uploads: list[tuple[str, int, str, bytes]] = []
    cached = SimpleNamespace(object_key=f"beta.localhost/7/{variant}/{digest}")
    session = CacheSession(cached)
    install_direct_file_io(monkeypatch)
    signed_query: dict[str, str] | None = None

    @asynccontextmanager
    async def stream(*_args: object, **_kwargs: object) -> AsyncIterator[httpx.Response]:
        nonlocal signed_query
        assert _args[4] == f"/_kaede/v1/media/7/{variant}"
        signed_query = cast(dict[str, str] | None, _kwargs.get("query"))
        try:
            yield response
        finally:
            await response.aclose()

    async def scan(path: Path, _settings: object) -> str:
        nonlocal captured_path
        captured_path = path
        assert await anyio.Path(path).read_bytes() == body
        return "clean"

    class Storage:
        def __init__(self, _settings: object) -> None:
            pass

        async def put_file(
            self,
            _bucket: str,
            key: str,
            path: Path,
            *,
            size: int,
            sha256: str,
            content_type: str,
        ) -> None:
            uploads.append((key, size, content_type, await anyio.Path(path).read_bytes()))
            assert sha256 == digest

        async def delete(self, _bucket: str, _key: str) -> None:
            raise AssertionError("a new cache entry has no superseded object")

    async def enqueue(*_args: object, **_kwargs: object) -> None:
        return None

    monkeypatch.setattr(media_api, "signed_stream_request", stream)
    monkeypatch.setattr(media_api, "clamav_scan_file", scan)
    monkeypatch.setattr(media_api, "S3Storage", Storage)
    monkeypatch.setattr(media_api, "enqueue_best_effort", enqueue)

    with anyio.fail_after(10):
        result = await media_api.cache_remote_media(
            cast(Any, session),
            cast(Any, media_settings()),
            origin_domain="beta.localhost",
            attachment_id=7,
            variant=variant,
            dm_history_scope=(
                (30, "authority.localhost"),
                (20, "beta.localhost"),
            ),
        )

    assert result is cached
    assert session.executed is True
    assert session.commits == 2
    assert len(session.added) == 1
    assert isinstance(session.added[0], media_api.RemoteMediaOrphan)
    reservation = cast(RemoteMediaOrphan, session.added[0])
    assert reservation.next_retry_at > media_jobs.datetime.now(media_jobs.UTC)
    assert reservation.object_key.startswith(f"beta.localhost/7/{variant}/{digest}.")
    assert uploads == [(reservation.object_key, len(body), content_type, body)]
    assert captured_path is not None
    assert not await anyio.Path(captured_path).exists()
    assert signed_query == {
        "conversation_id": "30",
        "conversation_domain": "authority.localhost",
        "message_id": "20",
        "message_domain": "beta.localhost",
    }


@pytest.mark.parametrize("preservation_fails", [False, True])
async def test_remote_photodna_match_is_preserved_privately_and_never_cached(
    monkeypatch: pytest.MonkeyPatch,
    preservation_fails: bool,
) -> None:
    from app.safety import service

    body = b"\x89PNG\r\n\x1a\n" + (b"safe-test-payload" * 40)
    response = httpx.Response(
        200,
        headers={"Content-Type": "image/png", "Content-Length": str(len(body))},
        stream=ChunkStream([body]),
        request=httpx.Request("GET", "https://beta.localhost/media"),
    )
    session = CacheSession(None)
    session.safety_report = SimpleNamespace(id=900)
    redis = object()
    install_direct_file_io(monkeypatch)

    @asynccontextmanager
    async def stream(*_args: object, **_kwargs: object) -> AsyncIterator[httpx.Response]:
        try:
            yield response
        finally:
            await response.aclose()

    async def scan(data: bytes, _settings: object, **_kwargs: object) -> PhotoDNAFinding:
        assert data == body
        return PhotoDNAFinding(
            tracking_id="tracking",
            flags=(PhotoDNAMatchFlag("Test", ("A1",), 12, "2600000"),),
        )

    class Snowflake:
        async def mint(self) -> int:
            return 900

    class Storage:
        def __init__(self, _settings: object) -> None:
            raise AssertionError("a matched remote image must never reach public cache storage")

    increment = AsyncMock()
    capture = AsyncMock(
        side_effect=StorageError("preservation unavailable") if preservation_fails else None
    )
    monkeypatch.setattr(service, "capture_finding", capture)
    monkeypatch.setattr(media_api, "signed_stream_request", stream)
    monkeypatch.setattr(media_api, "clamav_scan_file", AsyncMock(return_value="clean"))
    monkeypatch.setattr(media_api, "scan_image", scan)
    monkeypatch.setattr(media_api, "S3Storage", Storage)
    monkeypatch.setattr(media_api, "increment_metric", increment)

    with pytest.raises(StorageError if preservation_fails else HTTPException) as raised:
        await media_api.cache_remote_media(
            cast(Any, session),
            cast(Any, media_settings()),
            redis=cast(Any, redis),
            origin_domain="beta.localhost",
            attachment_id=7,
            variant="original",
            snowflake=cast(Any, Snowflake()),
            message_ref=(8, "beta.localhost"),
        )

    capture.assert_awaited_once()
    assert capture.await_args.args[2] is session.safety_report
    assert capture.await_args.args[4] == body
    assert capture.await_args.kwargs["provenance"] == "federated_origin"
    if preservation_fails:
        assert session.commits == 0
        increment.assert_not_awaited()
        return
    assert cast(dict[str, object], raised.value.detail)["code"] == "REMOTE_MEDIA_REJECTED"
    assert session.commits == 1
    assert len(session.statements) == 1
    statement = session.statements[0]
    assert "ON CONFLICT" in str(statement)
    assert statement.compile().params["source"] == "photodna"  # type: ignore[attr-defined]
    assert statement.compile().params["target_ref"] == "7@beta.localhost"  # type: ignore[attr-defined]
    evidence = statement.compile().params["evidence"]
    assert evidence["origin_domain"] == "beta.localhost"
    assert evidence["source_url"] == "https://beta.localhost/_kaede/v1/media/7/original"
    assert evidence["size_bytes"] == len(body)
    assert evidence["bytes_retained"] is False
    increment.assert_awaited_once_with(redis, "media_photodna_matches")


async def test_positive_decision_racing_final_cache_admission_leaves_only_an_orphan(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    body = b"\x89PNG\r\n\x1a\n" + (b"safe-test-payload" * 40)
    response = httpx.Response(
        200,
        headers={"Content-Type": "image/png", "Content-Length": str(len(body))},
        stream=ChunkStream([body]),
        request=httpx.Request("GET", "https://beta.localhost/media"),
    )
    # The first lookup precedes the download. The second happens under the
    # attachment-scoped advisory lock after object upload and observes the
    # positive report committed by a concurrent variant scan.
    session = CacheSession(None, photodna_reports=[None, 900])
    install_direct_file_io(monkeypatch)
    uploads: list[str] = []

    @asynccontextmanager
    async def stream(*_args: object, **_kwargs: object) -> AsyncIterator[httpx.Response]:
        try:
            yield response
        finally:
            await response.aclose()

    class Storage:
        def __init__(self, _settings: object) -> None:
            pass

        async def put_file(
            self,
            _bucket: str,
            key: str,
            _path: Path,
            **_kwargs: object,
        ) -> None:
            uploads.append(key)

    enqueue = AsyncMock()
    monkeypatch.setattr(media_api, "signed_stream_request", stream)
    monkeypatch.setattr(media_api, "clamav_scan_file", AsyncMock(return_value="clean"))
    monkeypatch.setattr(media_api, "scan_image", AsyncMock(return_value=None))
    monkeypatch.setattr(media_api, "S3Storage", Storage)
    monkeypatch.setattr(media_api, "enqueue_best_effort", enqueue)

    with pytest.raises(HTTPException) as raised:
        await media_api.cache_remote_media(
            cast(Any, session),
            cast(Any, media_settings()),
            origin_domain="beta.localhost",
            attachment_id=7,
            variant="thumbnail_128",
        )

    assert raised.value.status_code == 422
    assert cast(dict[str, object], raised.value.detail)["code"] == "REMOTE_MEDIA_REJECTED"
    assert len(uploads) == 1
    assert len(session.added) == 1
    assert isinstance(session.added[0], RemoteMediaOrphan)
    assert session.statements == []
    enqueue.assert_awaited_with(media_api.media_cache_gc)


@pytest.mark.parametrize("budget", [8192, 6000, 500])
async def test_remote_media_cache_ceiling_emits_operator_metric(
    monkeypatch: pytest.MonkeyPatch,
    budget: int,
) -> None:
    body = b"\x89PNG\r\n\x1a\n" + (b"a" * 700)
    response = httpx.Response(
        200,
        headers={"Content-Type": "image/png", "Content-Length": str(len(body))},
        stream=ChunkStream([body]),
        request=httpx.Request("GET", "https://beta.localhost/media"),
    )
    session = CacheSession(None, total=max(0, budget - 600))
    redis = object()
    increment = AsyncMock()
    enqueue = AsyncMock()
    install_direct_file_io(monkeypatch)

    @asynccontextmanager
    async def stream(*_args: object, **_kwargs: object) -> AsyncIterator[httpx.Response]:
        try:
            yield response
        finally:
            await response.aclose()

    class Storage:
        def __init__(self, _settings: object) -> None:
            pass

    monkeypatch.setattr(media_api, "signed_stream_request", stream)
    monkeypatch.setattr(media_api, "clamav_scan_file", AsyncMock(return_value="clean"))
    monkeypatch.setattr(media_api, "S3Storage", Storage)
    monkeypatch.setattr(media_api, "increment_metric", increment)
    monkeypatch.setattr(media_api, "enqueue_best_effort", enqueue)

    with pytest.raises(HTTPException) as raised:
        await media_api.cache_remote_media(
            cast(Any, session),
            cast(Any, media_settings(cache_bytes=budget)),
            redis=cast(Any, redis),
            origin_domain="beta.localhost",
            attachment_id=7,
            variant="original",
        )

    assert cast(dict[str, object], raised.value.detail)["code"] == "REMOTE_MEDIA_CACHE_FULL"
    increment.assert_awaited_once_with(
        redis,
        "federation_remote_media_cache_quota_rejections",
    )
    if budget < len(body):
        enqueue.assert_not_awaited()
    else:
        enqueue.assert_awaited_once_with(media_api.media_cache_gc, required_bytes=len(body))


@pytest.mark.parametrize("race", ["late_delete", "expired", "concurrent_refresh"])
async def test_cache_upload_isolated_from_prior_deletes_and_lost_leases(
    race: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    body = b"\x89PNG\r\n\x1a\n" + (b"r" * 700)
    digest = hashlib.sha256(body).hexdigest()
    key = f"beta.localhost/7/original/{digest}"
    response = httpx.Response(
        200,
        headers={"Content-Type": "image/png", "Content-Length": str(len(body))},
        stream=ChunkStream([body]),
        request=httpx.Request("GET", "https://beta.localhost/media"),
    )

    class UploadSession(CacheSession):
        async def get(self, model: object, _key: object, **kwargs: object) -> object | None:
            if model is RemoteMediaCache and self.commits == 1 and race == "concurrent_refresh":
                return SimpleNamespace(object_key=key + ".other")
            return await super().get(model, _key, **kwargs)

    cached = SimpleNamespace(object_key=key)
    session = UploadSession(cached, lease_expired=race == "expired")
    objects = {key}
    put_file = AsyncMock()
    install_direct_file_io(monkeypatch)

    @asynccontextmanager
    async def stream(*_args: object, **_kwargs: object) -> AsyncIterator[httpx.Response]:
        try:
            yield response
        finally:
            await response.aclose()

    class Storage:
        def __init__(self, _settings: object) -> None:
            pass

        async def put_file(self, *args: object, **kwargs: object) -> None:
            reservation = cast(RemoteMediaOrphan, session.added[0])
            assert reservation.object_key == args[1]
            objects.add(reservation.object_key)
            cached.object_key = reservation.object_key
            assert session.commits == 1
            await put_file(*args, **kwargs)

        async def delete(self, *_args: object, **_kwargs: object) -> None:
            return None

    monkeypatch.setattr(media_api, "signed_stream_request", stream)
    monkeypatch.setattr(media_api, "clamav_scan_file", AsyncMock(return_value="clean"))
    monkeypatch.setattr(media_api, "S3Storage", Storage)
    monkeypatch.setattr(media_api, "enqueue_best_effort", AsyncMock())

    upload = media_api.cache_remote_media(
        cast(Any, session),
        cast(Any, media_settings()),
        origin_domain="beta.localhost",
        attachment_id=7,
        variant="original",
    )
    if race != "late_delete":
        with pytest.raises(HTTPException) as raised:
            await upload
        assert raised.value.status_code == 503
        assert session.commits == 1
        assert not session.executed
        return
    assert await upload is cached
    objects.remove(key)  # Earlier DELETE completes after identical bytes were republished.
    assert cached.object_key in objects
    assert session.commits == 2
    put_file.assert_awaited_once()


@pytest.mark.parametrize("generation", [None, "", "." + "a" * 32])
async def test_refresh_reloads_cache_after_gc_budget_lock_before_reusing_object(
    generation: str | None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    body = b"\x89PNG\r\n\x1a\n" + (b"g" * 700)
    digest = hashlib.sha256(body).hexdigest()
    key = f"beta.localhost/7/original/{digest}"
    response = httpx.Response(
        200,
        headers={"Content-Type": "image/png", "Content-Length": str(len(body))},
        stream=ChunkStream([body]),
        request=httpx.Request("GET", "https://beta.localhost/media"),
    )
    before = media_jobs.datetime.now(media_jobs.UTC)
    stale = SimpleNamespace(object_key=key, size=len(body))
    refreshed = SimpleNamespace(object_key=key + (generation or ""), size=len(body))

    class GcRaceSession:
        def __init__(self) -> None:
            self.budget_locked = False
            self.cache_gets = 0
            self.prelock_cache_gets = 0
            self.commits = 0

        async def get(self, model: object, _key: object, **_kwargs: object) -> object | None:
            if model is media_api.RemoteMediaTombstone:
                return None
            if model is media_api.MediaTombstoneSource:
                return None
            if model is media_api.RemoteMediaCache:
                self.cache_gets += 1
                if self.cache_gets == 1:
                    if not self.budget_locked:
                        self.prelock_cache_gets += 1
                        return stale
                    # The live row may have been evicted or replaced while waiting.
                    return refreshed if generation is not None else None
                return None if _kwargs.get("with_for_update") else refreshed
            raise AssertionError("unexpected model lookup")

        async def scalar(self, statement: object) -> object:
            rendered = str(statement)
            if "pg_advisory_xact_lock" in rendered:
                self.budget_locked = True
                return True
            if "FROM remote_media_orphans" in rendered and "sum(" not in rendered:
                return self.new_key
            if "sum(remote_media_cache.size)" in rendered:
                return 0
            return None

        async def execute(self, _statement: object) -> None:
            return None

        def add(self, _value: object) -> None:
            assert isinstance(_value, RemoteMediaOrphan)
            assert _value.next_retry_at > before
            self.new_key = _value.object_key
            refreshed.object_key = self.new_key

        async def commit(self) -> None:
            self.commits += 1
            self.budget_locked = False

        async def rollback(self) -> None:
            return None

    session = GcRaceSession()
    put_file = AsyncMock()
    install_direct_file_io(monkeypatch)

    @asynccontextmanager
    async def stream(*_args: object, **_kwargs: object) -> AsyncIterator[httpx.Response]:
        try:
            yield response
        finally:
            await response.aclose()

    class Storage:
        def __init__(self, _settings: object) -> None:
            pass

        async def put_file(self, *args: object, **kwargs: object) -> None:
            await put_file(*args, **kwargs)

        async def delete(self, *_args: object, **_kwargs: object) -> None:
            return None

    monkeypatch.setattr(media_api, "signed_stream_request", stream)
    monkeypatch.setattr(media_api, "clamav_scan_file", AsyncMock(return_value="clean"))
    monkeypatch.setattr(media_api, "S3Storage", Storage)
    monkeypatch.setattr(media_api, "enqueue_best_effort", AsyncMock())

    assert (
        await media_api.cache_remote_media(
            cast(Any, session),
            cast(Any, media_settings()),
            origin_domain="beta.localhost",
            attachment_id=7,
            variant="original",
        )
        is refreshed
    )
    assert session.prelock_cache_gets == 0
    if generation is not None:
        assert refreshed.object_key == key + generation
        assert session.commits == 1
        put_file.assert_not_awaited()
        return
    assert session.cache_gets == 3
    assert session.commits == 2
    assert refreshed.object_key != key
    put_file.assert_awaited_once()


async def test_failed_cache_swap_never_deletes_the_still_referenced_old_object(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    body = b"\x89PNG\r\n\x1a\n" + (b"b" * 700)
    response = httpx.Response(
        200,
        headers={"Content-Type": "image/png", "Content-Length": str(len(body))},
        stream=ChunkStream([body]),
        request=httpx.Request("GET", "https://beta.localhost/media"),
    )
    existing = SimpleNamespace(object_key="beta.localhost/7/original/old", size=128)

    class SwapSession:
        def __init__(self) -> None:
            self.scalar_values = iter([True, 128, 0, True, True, "claimed"])
            self.execute_count = 0
            self.commits = 0
            self.rollbacks = 0

        async def get(self, model: object, _key: object, **_kwargs: object) -> object | None:
            if model is media_api.RemoteMediaTombstone:
                return None
            if model is media_api.MediaTombstoneSource:
                return None
            if model is media_api.RemoteMediaCache:
                return existing
            if model is media_api.RemoteMediaOrphan:
                return None
            raise AssertionError("unexpected model lookup")

        async def scalar(self, _statement: object) -> object:
            if "FROM abuse_reports" in str(_statement):
                return None
            return next(self.scalar_values)

        async def execute(self, _statement: object) -> None:
            self.execute_count += 1
            if self.execute_count == 2:
                raise RuntimeError("simulated cache row failure")

        def add(self, _value: object) -> None:
            return None

        async def commit(self) -> None:
            self.commits += 1

        async def rollback(self) -> None:
            self.rollbacks += 1

    session = SwapSession()
    storage_delete = AsyncMock()
    install_direct_file_io(monkeypatch)

    @asynccontextmanager
    async def stream(*_args: object, **_kwargs: object) -> AsyncIterator[httpx.Response]:
        try:
            yield response
        finally:
            await response.aclose()

    class Storage:
        def __init__(self, _settings: object) -> None:
            pass

        async def put_file(self, *_args: object, **_kwargs: object) -> None:
            return None

        async def delete(self, bucket: str, key: str) -> None:
            await storage_delete(bucket, key)

    monkeypatch.setattr(media_api, "signed_stream_request", stream)
    monkeypatch.setattr(media_api, "clamav_scan_file", AsyncMock(return_value="clean"))
    monkeypatch.setattr(media_api, "S3Storage", Storage)
    monkeypatch.setattr(media_api, "enqueue_best_effort", AsyncMock())

    with pytest.raises(RuntimeError, match="cache row failure"):
        await media_api.cache_remote_media(
            cast(Any, session),
            cast(Any, media_settings()),
            origin_domain="beta.localhost",
            attachment_id=7,
            variant="original",
        )

    assert session.commits == 1  # only the durable new-object reservation
    assert session.rollbacks == 1
    storage_delete.assert_not_awaited()


async def test_remote_media_stream_without_length_is_stopped_at_the_byte_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    response = httpx.Response(
        200,
        headers={"Content-Type": "application/octet-stream"},
        stream=ChunkStream([b"a" * 10, b"b" * 10]),
        request=httpx.Request("GET", "https://beta.localhost/media"),
    )
    session = CacheSession(None)
    install_direct_file_io(monkeypatch)

    @asynccontextmanager
    async def stream(*_args: object, **_kwargs: object) -> AsyncIterator[httpx.Response]:
        try:
            yield response
        finally:
            await response.aclose()

    async def no_scan(*_args: object, **_kwargs: object) -> str:
        raise AssertionError("an oversized stream reached the malware scanner")

    monkeypatch.setattr(media_api, "signed_stream_request", stream)
    monkeypatch.setattr(media_api, "clamav_scan_file", no_scan)

    with pytest.raises(HTTPException) as raised:
        await media_api.cache_remote_media(
            cast(Any, session),
            cast(Any, media_settings(max_bytes=16)),
            origin_domain="beta.localhost",
            attachment_id=7,
            variant="original",
        )

    assert raised.value.status_code == 422
    assert cast(dict[str, object], raised.value.detail)["code"] == "REMOTE_MEDIA_REJECTED"
    assert session.executed is False
    assert session.commits == 0


async def test_failed_physical_orphan_delete_remains_durable_for_retry() -> None:
    now = media_jobs.datetime.now(media_jobs.UTC)
    orphan = RemoteMediaOrphan(
        object_key="beta.example/7/original/deadbeef",
        size=128,
        attempts=0,
        next_retry_at=now,
        created_at=now,
    )
    session = SimpleNamespace(
        scalars=AsyncMock(return_value=[orphan]),
        scalar=AsyncMock(return_value=False),
        delete=AsyncMock(),
        commit=AsyncMock(),
    )
    storage = SimpleNamespace(delete=AsyncMock(side_effect=StorageError("offline")))

    removed = await media_jobs.drain_remote_media_orphans(
        cast(Any, session),
        cast(Any, media_settings()),
        storage=cast(Any, storage),
    )

    assert removed == 0
    assert orphan.attempts == 1
    assert orphan.last_error is not None
    assert orphan.next_retry_at > now
    session.delete.assert_not_awaited()
    session.commit.assert_awaited_once()


@pytest.mark.parametrize(
    ("total", "reserved", "requested", "expected"),
    [
        (100, 0, 0, 2),  # Routine sweep restores ten percent headroom.
        (85, 0, 20, 2),  # Already below the routine target but insufficient space.
        (80, 5, 20, 2),  # Pending objects consume the same physical budget.
        (80, 0, 20, 0),  # A duplicate wake after a successful sweep.
        (50, 35, 70, 0),  # No amount of eviction could fit it alongside reservations.
        (95, 0, 0, 0),  # A lone large file survives its own post-fill sweep.
        (95, 0, 5, 0),  # Exact fit.
        (95, 0, 6, 1),  # A competing download needs the space.
        (85, 0, 101, 0),  # The limit shrank while the wake was queued.
    ],
)
async def test_cache_gc_makes_room_for_pending_downloads(
    monkeypatch: pytest.MonkeyPatch,
    total: int,
    reserved: int,
    requested: int,
    expected: int,
) -> None:
    candidates = [
        SimpleNamespace(
            origin_domain="beta.example",
            attachment_id=index,
            variant="original",
            object_key=f"beta.example/{index}/original/hash",
            size=size,
        )
        for index, size in enumerate([95] if total == 95 else [4, 7, total - 11], start=7)
    ]
    session = SimpleNamespace(
        scalar=AsyncMock(side_effect=[True, total, reserved]),
        scalars=AsyncMock(side_effect=[[], candidates]),
        execute=AsyncMock(),
        delete=AsyncMock(),
        commit=AsyncMock(),
    )
    drain = AsyncMock(return_value=0)
    monkeypatch.setattr(media_jobs, "drain_remote_media_orphans", drain)
    monkeypatch.setattr(media_jobs, "S3Storage", lambda _settings: SimpleNamespace())

    removed = await media_jobs.enforce_remote_cache_limit(
        cast(Any, session),
        cast(Any, media_settings(cache_bytes=100)),
        required_bytes=requested,
    )

    assert removed == expected
    assert [call.args[0] for call in session.delete.await_args_list] == candidates[:expected]
    session.commit.assert_awaited_once()
    assert drain.await_count == 2


async def test_video_announcement_only_reaches_upgraded_peers_and_updates_once(
    postgres_schema, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import AsyncSession

    from app import tasks
    from app.api import federation
    from app.db.models import Attachment
    from app.federation import video
    from app.federation.security import FederationPrincipal
    from app.safety import media_access

    for table in (
        "instances",
        "attachment_federation_recipients",
        "attachments",
        "messages",
        "channels",
        "dm_participants",
        "remote_media_tombstones",
        "media_tombstone_sources",
    ):
        await postgres_schema.execute(
            text(f"CREATE TABLE {table} AS TABLE public.{table} WITH NO DATA")
        )
    for sql in (
        """INSERT INTO instances(domain,is_self,capabilities) VALUES
        ('new.example',false,'["media-h264/1"]'),('legacy.example',false,'[]'),
        ('other.example',false,'["media-h264/1"]')""",
        """INSERT INTO attachment_federation_recipients
        (attachment_id,attachment_domain,destination_domain)
        VALUES(7,'origin.example','new.example'),(7,'origin.example','legacy.example')""",
        """INSERT INTO attachments(id,origin_domain,purpose,scan_status,encryption_mode,
        content_type,message_id,message_domain,variants)
        VALUES(7,'origin.example','attachment','clean','plaintext',
        'video/quicktime',8,'origin.example',
        '{"h264":{"size": 120,"content_type":"video/mp4"}}')""",
        "INSERT INTO messages(id,origin_domain,channel_id,channel_domain)"
        " VALUES(8,'origin.example',9,'origin.example')",
        "INSERT INTO channels(id,origin_domain,unavailable) VALUES(9,'origin.example',false)",
        "INSERT INTO dm_participants(conversation_id,conversation_domain,user_id,user_domain)"
        " VALUES(9,'origin.example',1,'new.example')",
    ):
        await postgres_schema.execute(text(sql))
    send = AsyncMock()
    publish = AsyncMock()
    monkeypatch.setattr(video, "signed_request", send)
    monkeypatch.setattr(tasks, "_publish_attachment_update", publish)
    monkeypatch.setattr(media_access, "safety_blocked", AsyncMock(return_value=False))
    monkeypatch.setattr(federation, "enforce_federation_route_rate_limit", AsyncMock())
    async with AsyncSession(bind=postgres_schema, expire_on_commit=False) as session:
        assert await video.recipients(session, "origin.example", 7, "") == ["new.example"]
        await video.announce_playback(
            session, SimpleNamespace(domain="origin.example"), 7, "new.example"
        )
        assert send.await_args.args[2:] == ("POST", "new.example", "/_kaede/v1/media/7/playback")
        assert send.await_args.kwargs["required_capability"] == "media-h264/1"
        size = int(send.await_args.kwargs["query"]["size"])
        # Simulate the receiving replica before the encode completed.
        asset = await session.get(Attachment, (7, "origin.example"))
        asset.variants = {"poster": {}}
        await session.flush()

        async def announce(origin):
            await federation.federation_playback_ready(
                "7",
                size,
                FederationPrincipal(origin, "key"),
                session,
                None,
                SimpleNamespace(domain="new.example", media_max_attachment_bytes=1024),
            )

        await announce("other.example")
        assert asset.variants == {"poster": {}}
        await announce("origin.example")
        await announce("origin.example")
        assert asset.variants == {"poster": {}, "h264": {"size": 120, "content_type": "video/mp4"}}
        publish.assert_awaited_once()


@pytest.mark.asyncio
async def test_guild_page_media_rechecks_after_remote_authorization(monkeypatch):
    """A cached image must not outlive a revoked channel grant."""
    from datetime import UTC, datetime, timedelta
    from urllib.parse import parse_qsl, urlsplit

    from fastapi import Response

    from app.core.types import EntityRef
    from app.db.models import Channel
    from app.federation import guild_pages
    from app.federation.dm_history import history_media_path

    from .test_settings import settings

    configured = settings()
    path = history_media_path(
        configured,
        conversation_ref=(1, "home.example"),
        message_ref=(2, "home.example"),
        attachment_ref=(3, "files.example"),
        guild_channel=True,
    )
    params = dict(parse_qsl(urlsplit(path).query))
    channel = Channel(id=1, origin_domain="home.example", guild_id=10, guild_domain="home.example")
    cached = RemoteMediaCache(
        origin_domain="files.example",
        attachment_id=3,
        variant="original",
        object_key="remote/3",
        size=128,
        content_type="image/png",
        scan_status="clean",
        expires_at=datetime.now(UTC) + timedelta(hours=1),
    )

    async def get(model, key, **kwargs):
        if model is Channel:
            return channel
        if model is RemoteMediaCache:
            return cached
        return None

    session = SimpleNamespace(get=get, scalar=AsyncMock(return_value=None), commit=AsyncMock())
    access = SimpleNamespace(channel=channel, guild=SimpleNamespace(origin_domain="home.example"))
    monkeypatch.setattr(media_api, "load_channel_access", AsyncMock(return_value=access))
    monkeypatch.setattr(media_api, "signed_request", AsyncMock(return_value=httpx.Response(204)))
    presign = Mock(return_value="https://objects.example/signed")
    monkeypatch.setattr(media_api.S3Storage, "presign", presign)
    allowed = [{"id": "2", "attachments": [{"id": "3", "origin_domain": "files.example"}]}]
    monkeypatch.setattr(
        guild_pages,
        "read_gap",
        AsyncMock(side_effect=[allowed, HTTPException(status_code=403), allowed, allowed, allowed]),
    )

    async def fetch():
        return await media_api.authorized_guild_history_media(
            EntityRef("1@home.example"),
            EntityRef("2@home.example"),
            EntityRef("3@files.example"),
            Response(),
            expires=int(params["expires"]),
            token=params["token"],
            variant="original",
            auth=SimpleNamespace(user=SimpleNamespace(id=9, origin_domain=configured.domain)),
            session=session,
            redis=object(),
            settings=configured,
        )

    with pytest.raises(HTTPException) as revoked:
        await fetch()
    assert revoked.value.status_code == 403
    presign.assert_not_called()
    response = await fetch()
    assert response.status_code == 302
    assert response.headers["Cache-Control"] == "private, no-store"
    presign.assert_called_once()

    cached.expires_at = datetime.now(UTC) - timedelta(seconds=1)
    monkeypatch.setattr(
        media_api, "effective_limits", AsyncMock(return_value=SimpleNamespace(media=False))
    )
    with pytest.raises(HTTPException) as disabled:
        await fetch()
    assert disabled.value.detail == {"code": "REMOTE_MEDIA_CACHE_DISABLED"}
    presign.assert_called_once()
