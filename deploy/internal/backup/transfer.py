"""Run only inside the pinned backend image. No shell or archive-provided code."""

import asyncio
import hashlib
import io
import json
import re
import sys
import tarfile
import tempfile
import time
from pathlib import Path
from xml.etree import ElementTree

import httpx
from redis import Redis
from sqlalchemy import select, text

from app.bootstrap import verify_stored_identity
from app.core.settings import get_settings
from app.db.models import Instance
from app.db.schema_compatibility import assert_schema_compatible
from app.db.session import create_engine_and_sessionmaker
from app.media.storage import EMPTY_SHA256, S3Storage, _query, _target
from app.safety.models import ChildSafetyEvidence
from app.safety.storage import EvidenceStorage

settings = get_settings()
storage = S3Storage(settings)
buckets = (
    settings.media_attachments_bucket,
    settings.media_derived_bucket,
    settings.media_remote_cache_bucket,
)
mode = sys.argv[1]
source = sys.stdin.buffer
output = sys.stdout.buffer


def require(condition):
    if not condition:
        raise ValueError("recovery invariant failed")


def migrate_setup():
    # The installer supplies this path from the verified target release.
    # Check the files inside the image before executing any migration code.
    plan = json.load(source)
    files = {
        "backend/" + path.as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in Path("migrations").rglob("*.py")
    }
    digest = hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest()
    require(files and digest == plan["target_sha256"])

    from alembic.config import Config, main
    from alembic.script import ScriptDirectory

    async def current_head():
        engine, factory = create_engine_and_sessionmaker(
            settings.database_url.get_secret_value()
        )
        try:
            async with factory() as session:
                return (await session.scalars(text("SELECT version_num FROM alembic_version"))).one()
        finally:
            await engine.dispose()

    script = ScriptDirectory.from_config(Config("alembic.ini"))
    head = script.get_current_head()
    pending = list(script.iterate_revisions(head, asyncio.run(current_head())))
    revisions = [revision.revision for revision in reversed(pending)]
    require(head and revisions and revisions == plan["revisions"])
    # env.py rechecks the exact pending set under its advisory lock.
    main(argv=["-x", "maintenance=true", "-x", "approved=" + ",".join(revisions), "upgrade", "head"])
    require(asyncio.run(current_head()) == head)


async def verify_database(proof=None):
    engine, factory = create_engine_and_sessionmaker(
        settings.database_url.get_secret_value()
    )
    try:
        await assert_schema_compatible(engine)
        async with factory() as session:
            instance = (
                await session.scalars(
                    select(Instance).where(Instance.is_self.is_(True))
                )
            ).one()
            require(instance.domain == settings.domain)
            await verify_stored_identity(session, settings, instance)
            if mode == "drain":
                # Even a finalized ticket can still authorize a staging PUT.
                remaining = await session.scalar(
                    text(
                        "SELECT extract(epoch FROM max(upload_expires_at)-now()) FROM attachments"
                    )
                )
                if remaining and remaining > 0:
                    require(remaining <= 3600)
                    await asyncio.sleep(float(remaining) + 1)
            if mode in {"verify", "verify-recovery"}:
                with httpx.Client(trust_env=False, timeout=120) as client:
                    await check_attachments(session, listed(client, buckets[0]))
            evidence = EvidenceStorage(settings)
            rows = await session.stream_scalars(
                select(ChildSafetyEvidence).where(
                    ChildSafetyEvidence.stored_at.is_not(None),
                    ChildSafetyEvidence.deleted_at.is_(None),
                )
            )
            async for item in rows:
                await evidence.get(item.object_key, size=item.size, sha256=item.sha256)
            if mode == "verify-recovery":
                # Peers may have seen later events. Leave a deliberate gap
                # before any new deliveries so their next sync needs a
                # snapshot. Never move a replica's inbound cursor.
                floor = time.time_ns() // 1000
                await session.execute(
                    text(
                        "UPDATE guilds SET "
                        "last_event_seq=greatest(next_event_seq, :floor), "
                        "next_event_seq=greatest(next_event_seq, :floor)+1 "
                        "WHERE origin_domain=:domain"
                    ),
                    {"floor": floor, "domain": instance.domain},
                )
                await session.commit()
            if proof is not None:
                system = await session.scalar(
                    text("SELECT system_identifier FROM pg_control_system()")
                )
                proof.update(str(system).encode())
                # Hash rows in PostgreSQL. The order of rows on disk can
                # change between verification and promotion.
                tables = await session.scalars(
                    text(
                        "SELECT tablename FROM pg_tables "
                        "WHERE schemaname=current_schema() ORDER BY tablename"
                    )
                )
                for name in tables:
                    require(re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", name))
                    proof.update(json.dumps(name).encode())
                    hashes = await session.stream_scalars(
                        text(
                            "SELECT sha256(convert_to(row_to_json(t)::text,'UTF8')) "
                            f'FROM "{name}" t ORDER BY 1'
                        )
                    )
                    async for digest in hashes:
                        proof.update(digest)
    finally:
        await engine.dispose()


def queues(redis):
    return {
        key: [
            redis.xlen(key),
            sorted((g["name"], g["pending"]) for g in redis.xinfo_groups(key)),
        ]
        for key in redis.scan_iter(match="taskiq*")
        if redis.type(key) == "stream"
    }


def broker():
    root = Path("/broker")
    pattern = re.compile(r"dump-(?:summary|[0-9]+)\.dfs|dump\.rdb")
    if mode == "load-broker":
        # Fresh ext4 volumes can have an empty filesystem recovery directory.
        for path in root.iterdir():
            require(
                path.name == "lost+found"
                and not path.is_symlink()
                and path.is_dir()
                and not any(path.iterdir())
            )
        seen = set()
        with tarfile.open(fileobj=source, mode="r|") as archive:
            for item in archive:
                require(item.isfile() and item.name not in seen)
                seen.add(item.name)
                if item.name == "queues.json":
                    require(item.size < 16 << 20)
                    output.write(archive.extractfile(item).read())
                    continue
                require(pattern.fullmatch(item.name))
                with (root / item.name).open("xb") as dest:
                    data = archive.extractfile(item)
                    while chunk := data.read(1 << 20):
                        dest.write(chunk)
        require(
            "queues.json" in seen and ("dump-summary.dfs" in seen or "dump.rdb" in seen)
        )
        return
    redis = Redis.from_url(
        settings.dragonfly_url.get_secret_value(), decode_responses=True
    )
    if mode == "check-broker":
        expected = json.load(source)
        for _ in range(60):
            try:
                if redis.ping() and json.loads(json.dumps(queues(redis))) == expected:
                    return
            except Exception:
                pass
            time.sleep(1)
        raise ValueError("queue recovery mismatch")
    require(redis.save())
    files = sorted(p for p in root.iterdir() if pattern.fullmatch(p.name))
    require(any(f.name in {"dump-summary.dfs", "dump.rdb"} for f in files))
    with tarfile.open(fileobj=output, mode="w|") as archive:
        payload = json.dumps(queues(redis)).encode()
        header = tarfile.TarInfo("queues.json")
        header.size = len(payload)
        archive.addfile(header, io.BytesIO(payload))
        for path in files:
            require(path.is_file() and not path.is_symlink() and path.stat().st_size)
            archive.add(str(path), arcname=path.name)


def request(
    client,
    method,
    bucket,
    key,
    params=None,
    body=None,
    digest=EMPTY_SHA256,
    headers=None,
):
    target = _target(storage.endpoint, bucket, key, storage.addressing_style)
    query = _query(params or {})
    extras = {k: v for k, v in (headers or {}).items() if k.startswith("x-amz-meta-")}
    if extras:
        signed = storage._headers_for_hash(
            method, target, digest, query, metadata=extras
        )
    else:
        signed = storage._headers_for_hash(method, target, digest, query)
    signed.update(headers or {})
    url = target.url + ("?" + query if query else "")
    return client.stream(method, url, headers=signed, content=body)


def listed(client, bucket):
    params = {"list-type": "2", "max-keys": "1000"}
    while True:
        with request(client, "GET", bucket, "", params) as response:
            response.raise_for_status()
            root = ElementTree.fromstring(response.read())
        for item in root.findall("{*}Contents"):
            key = item.findtext("{*}Key")
            require(key and not {".", ".."}.intersection(key.split("/")))
            yield key, int(item.findtext("{*}Size")), None
        if root.findtext("{*}IsTruncated") != "true":
            return
        cursor = root.findtext("{*}NextContinuationToken")
        require(cursor and cursor != params.get("continuation-token"))
        params["continuation-token"] = cursor


def keys(client, bucket):
    for key, _, _ in listed(client, bucket):
        yield key


async def check_attachments(session, objects):
    # Merge the ordered S3 listing with a server-side cursor. This also
    # handles multiple attachment identities sharing one immutable blob.
    rows = await session.stream(
        text(
            """
            SELECT object_key, size, content_sha256 FROM attachments
            WHERE origin_domain = :domain AND deleted_at IS NULL
              AND scan_status IN ('clean', 'encrypted')
              AND (source_attachment_domain IS NULL OR source_attachment_domain = :domain)
            ORDER BY object_key COLLATE "C"
            """
        ),
        {"domain": settings.domain},
    )
    expected = await anext(rows, None)
    for key, size, digest in objects:
        while expected is not None and expected.object_key <= key:
            if (
                expected.object_key != key
                or expected.size != size
                or (
                    digest is not None
                    and expected.content_sha256 is not None
                    and expected.content_sha256 != digest
                )
            ):
                raise ValueError("missing or inconsistent local attachment")
            expected = await anext(rows, None)
    if expected is not None:
        raise ValueError("missing local attachment")


def metadata(response):
    fields = {
        "content-type",
        "content-encoding",
        "content-language",
        "content-disposition",
        "cache-control",
        "expires",
    }
    return {
        key: value
        for key, value in response.headers.items()
        if key in fields or key.startswith("x-amz-meta-")
    }


def capture_bucket(client, bucket):
    for key in keys(client, bucket):
        with request(client, "GET", bucket, key) as response:
            response.raise_for_status()
            size = int(response.headers["content-length"])
            header = [bucket, key, size, metadata(response)]
            output.write(json.dumps(header).encode() + b"\n")
            digest = hashlib.sha256()
            count = 0
            for chunk in response.iter_raw():
                output.write(chunk)
                digest.update(chunk)
                count += len(chunk)
            require(size == count)
            output.write(digest.digest())
            yield key, count, digest.hexdigest()


async def objects(client):
    engine, factory = create_engine_and_sessionmaker(
        settings.database_url.get_secret_value()
    )
    try:
        async with factory() as session:
            for bucket in buckets:
                entries = capture_bucket(client, bucket)
                if bucket == buckets[0]:
                    await check_attachments(session, entries)
                else:
                    for _ in entries:
                        pass
                output.write(json.dumps([bucket]).encode() + b"\n")
    finally:
        await engine.dispose()


def load_objects(client):
    for bucket in buckets:
        require(next(keys(client, bucket), None) is None)
        count = 0
        while True:
            header = json.loads(source.readline(1 << 20))
            if header == [bucket]:
                break
            name, key, size, headers = header
            require(
                name == bucket
                and size >= 0
                and key
                and not {".", ".."}.intersection(key.split("/"))
            )
            require(metadata(httpx.Response(200, headers=headers)) == headers)
            digest = hashlib.sha256()
            with tempfile.TemporaryFile() as data:
                remaining = size
                while remaining:
                    chunk = source.read(min(1 << 20, remaining))
                    require(chunk)
                    data.write(chunk)
                    digest.update(chunk)
                    remaining -= len(chunk)
                require(source.read(32) == digest.digest())
                data.seek(0)
                with request(
                    client,
                    "PUT",
                    bucket,
                    key,
                    body=data,
                    digest=digest.hexdigest(),
                    headers=headers,
                ) as response:
                    response.raise_for_status()
            # Verify what the destination actually serves, including metadata.
            with request(client, "GET", bucket, key) as response:
                response.raise_for_status()
                require(metadata(response) == headers)
                restored = hashlib.sha256()
                for chunk in response.iter_raw():
                    restored.update(chunk)
                require(restored.digest() == digest.digest())
            count += 1
        require(sum(1 for _ in keys(client, bucket)) == count)
    require(not source.read(1))


def recovery_proof():
    proof = hashlib.sha256()
    asyncio.run(verify_database(proof))
    redis = Redis.from_url(
        settings.dragonfly_url.get_secret_value(), decode_responses=True
    )
    proof.update(json.dumps(queues(redis), sort_keys=True).encode())
    with httpx.Client(trust_env=False, timeout=120) as client:
        for bucket in buckets:
            proof.update(json.dumps(bucket).encode())
            for key in keys(client, bucket):
                with request(client, "GET", bucket, key) as response:
                    response.raise_for_status()
                    proof.update(
                        json.dumps([key, metadata(response)], sort_keys=True).encode()
                    )
                    body = hashlib.sha256()
                    for chunk in response.iter_raw():
                        body.update(chunk)
                    proof.update(body.digest())
    output.write(proof.hexdigest().encode())


class Capture:
    def __init__(self):
        self.size = 0
        self.digest = hashlib.sha256()

    def write(self, data):
        self.size += len(data)
        self.digest.update(data)
        return sys.stdout.buffer.write(data)

    def finish(self):
        trailer = f"{self.size:020d}{self.digest.hexdigest()}"
        sys.stdout.buffer.write(trailer.encode("ascii"))


if mode in {"objects", "save-broker"}:
    output = Capture()

if mode == "migrate-setup":
    migrate_setup()
elif mode == "proof":
    recovery_proof()
elif mode in {"drain", "verify", "verify-recovery"}:
    asyncio.run(verify_database())
elif mode in {"save-broker", "load-broker", "check-broker"}:
    broker()
elif mode in {"objects", "load-objects"}:
    with httpx.Client(trust_env=False, timeout=120) as client:
        if mode == "objects":
            asyncio.run(objects(client))
        else:
            load_objects(client)
else:
    raise ValueError("unexpected recovery operation")

if isinstance(output, Capture):
    output.finish()
