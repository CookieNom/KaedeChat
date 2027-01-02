"""Run only inside the pinned backend image. No shell or archive-provided code."""

import asyncio
import base64
import hashlib
import io
import json
import re
import struct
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
from app.core.settings import StorageSettings, get_settings
from app.db.models import Instance
from app.db.schema_compatibility import assert_schema_compatible
from app.db.session import create_engine_and_sessionmaker
from app.media.storage import EMPTY_SHA256, S3Storage, _query, _target
from app.safety.models import ChildSafetyCase, ChildSafetyEvidence, ChildSafetyReport
from app.safety.service import read_evidence
from app.safety.storage import PREFIX, decrypt, encrypt

mode = sys.argv[1]
if mode == "legacy-objects":
    settings = StorageSettings(**json.load(sys.stdin))
    if settings.media_storage_backend != "s3":
        raise ValueError("expected external storage")
    settings.validate_storage_transport()
else:
    settings = get_settings()
storage = S3Storage(settings)
buckets = (
    settings.media_attachments_bucket,
    settings.media_derived_bucket,
    settings.media_remote_cache_bucket,
)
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
                return (
                    await session.scalars(
                        text("SELECT version_num FROM alembic_version")
                    )
                ).one()
        finally:
            await engine.dispose()

    script = ScriptDirectory.from_config(Config("alembic.ini"))
    head = script.get_current_head()
    pending = list(script.iterate_revisions(head, asyncio.run(current_head())))
    revisions = [revision.revision for revision in reversed(pending)]
    require(head and revisions and revisions == plan["revisions"])
    # env.py rechecks the exact pending set under its advisory lock.
    main(
        argv=[
            "-x",
            "maintenance=true",
            "-x",
            "approved=" + ",".join(revisions),
            "upgrade",
            "head",
        ]
    )
    require(asyncio.run(current_head()) == head)


def reseal(previous, envelope, context):
    plain = decrypt(previous, envelope, context)
    replacement = encrypt(settings, plain, context)
    require(decrypt(settings, replacement, context) == plain)
    return replacement


async def rotate_evidence(previous):
    # Only the newly restored database is reachable. Never change case review
    # timestamps or retention metadata while replacing encrypted columns.
    engine, factory = create_engine_and_sessionmaker(
        settings.database_url.get_secret_value()
    )
    try:
        async with factory.begin() as session:
            cases = await session.stream_scalars(
                select(ChildSafetyCase).execution_options(yield_per=32)
            )
            async for case in cases:
                case.details = reseal(previous, case.details, f"case:{case.id}")
                if case.subject_snapshot is not None:
                    case.subject_snapshot = reseal(
                        previous, case.subject_snapshot, f"subject:{case.id}"
                    )
                if case.message_snapshot:
                    require(set(case.message_snapshot) == {"sealed"})
                    raw = base64.b64decode(
                        case.message_snapshot["sealed"], validate=True
                    )
                    sealed = reseal(previous, raw, f"message:{case.id}")
                    case.message_snapshot = {
                        "sealed": base64.b64encode(sealed).decode("ascii")
                    }
                case.updated_at = ChildSafetyCase.updated_at
                await session.flush()
            reports = await session.stream_scalars(
                select(ChildSafetyReport).execution_options(yield_per=32)
            )
            async for report in reports:
                report.snapshot = reseal(
                    previous, report.snapshot, f"report:{report.report_id}"
                )
                await session.flush()
            pending = await session.stream_scalars(
                select(ChildSafetyEvidence)
                .where(ChildSafetyEvidence.pending_blob.is_not(None))
                .execution_options(yield_per=1)
            )
            async for item in pending:
                item.pending_blob = reseal(previous, item.pending_blob, item.object_key)
                await session.flush()
    finally:
        await engine.dispose()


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
                from app.media.jobs import STAGING_UPLOAD_COMPLETION_GRACE_SECONDS

                # A PUT started before expiry can finish afterwards, even
                # for a ticket that has already been finalized or deleted.
                remaining = await session.scalar(
                    text(
                        "SELECT extract(epoch FROM max(upload_expires_at)-clock_timestamp()) FROM attachments"
                    )
                )
                if remaining is not None:
                    require(remaining <= 3600)
                    wait = float(remaining) + STAGING_UPLOAD_COMPLETION_GRACE_SECONDS
                    if wait >= 0:
                        await session.rollback()
                        await asyncio.sleep(wait + 1)
            if mode in {"verify", "verify-recovery"}:
                with httpx.Client(trust_env=False, timeout=120) as client:
                    await check_attachments(session, listed(client, buckets[0]), client)
            rows = await session.stream_scalars(
                select(ChildSafetyEvidence)
                .where(
                    ChildSafetyEvidence.stored_at.is_not(None),
                    ChildSafetyEvidence.deleted_at.is_(None),
                )
                .execution_options(yield_per=1)
            )
            async for item in rows:
                await read_evidence(settings, item)
            if mode == "verify-recovery":
                # A later logout, token rotation or link consumption may be
                # missing from this snapshot. Never resume those credentials.
                await session.execute(
                    text(
                        "UPDATE sessions SET revoked_at=now() WHERE revoked_at IS NULL"
                    )
                )
                await session.execute(
                    text(
                        "UPDATE one_time_tokens SET consumed_at=now() "
                        "WHERE consumed_at IS NULL"
                    )
                )
                await session.execute(
                    text(
                        "UPDATE email_outbox SET status='expired', completed_at=now(), "
                        "updated_at=now(), claimed_at=NULL, claim_token=NULL, "
                        "last_error_code='token_expired' WHERE one_time_token_id IS NOT NULL "
                        "AND status IN ('pending','processing','retry')"
                    )
                )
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
                # Even a completed export can serve further deltas. Its
                # baseline belongs to the previous authority history.
                await session.execute(
                    text(
                        "UPDATE guild_history_exports SET status='revoked' "
                        "WHERE guild_domain=:domain AND status IN ('active','completed')"
                    ),
                    {"domain": instance.domain},
                )
                await session.commit()
            if mode == "proof-recovery":
                # Check older isolated restores too, before opening the edge.
                require(
                    not await session.scalar(
                        text(
                            "SELECT EXISTS(SELECT FROM sessions WHERE revoked_at IS NULL) "
                            "OR EXISTS(SELECT FROM one_time_tokens WHERE consumed_at IS NULL) "
                            "OR EXISTS(SELECT FROM email_outbox WHERE one_time_token_id IS NOT NULL "
                            "AND status IN ('pending','processing','retry'))"
                        )
                    )
                )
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


def queue_proof(redis, proof):
    # Counts alone miss replaced jobs and moved delivery cursors. Read bounded
    # pages in stream order and exclude volatile idle times and worker leases.
    def record(*fields):
        proof.update(struct.pack(">I", len(fields)))
        for field in fields:
            proof.update(struct.pack(">Q", len(field)))
            proof.update(field)

    for key in sorted(set(redis.scan_iter(match="taskiq*"))):
        if redis.type(key) != b"stream":
            continue
        info = redis.xinfo_stream(key)
        record(b"stream", key, info["last-generated-id"])
        cursor = b"-"
        count = 0
        while rows := redis.xrange(key, min=cursor, count=64):
            for identifier, fields in rows:
                record(b"entry", identifier)
                for name, value in sorted(fields.items()):
                    record(b"field", name, value)
            count += len(rows)
            cursor = b"(" + rows[-1][0]
        require(count == info["length"])
        for group in sorted(redis.xinfo_groups(key), key=lambda g: g["name"]):
            name = group["name"]
            record(b"group", name, group["last-delivered-id"])
            cursor = b"-"
            pending = 0
            while claims := redis.xpending_range(key, name, cursor, b"+", 256):
                for claim in claims:
                    record(
                        b"pending",
                        claim["message_id"],
                        claim["consumer"],
                        str(claim["times_delivered"]).encode(),
                    )
                pending += len(claims)
                cursor = b"(" + claims[-1]["message_id"]
            require(pending == group["pending"])


def queue_digest(url):
    proof = hashlib.sha256()
    with Redis.from_url(url) as client:
        queue_proof(client, proof)
    return proof.hexdigest()


def broker_identity(client):
    server = client.info("server")
    replication = client.info("replication")
    require(
        server.get("dragonfly_version") in ("df-v1.39.0", "df-v1.40.2", "df-v2.2.3")
        and client.info("cluster").get("cluster_enabled") == 0
        and replication.get("role") == "master"
        and replication.get("master_replid")
    )
    return replication["master_replid"], client.client_id()


def export_broker(client, metadata, destination):
    # Dedicated, fenced database. SCAN may repeat keys. Keep only digests
    # and absolute expirations between passes, never the full payload.
    identity = broker_identity(client)
    seen = {}

    def add(name, data):
        header = tarfile.TarInfo(name)
        header.size = len(data)
        archive.addfile(header, io.BytesIO(data))

    with tarfile.open(fileobj=destination, mode="w|") as archive:
        add("logical-v1.json", json.dumps(metadata).encode())
        for verify in (False, True):
            for key in client.scan_iter(count=256):
                token = hashlib.sha256(key).digest()
                expiry = client.pexpiretime(key)
                if expiry == -2:
                    continue
                payload = client.dump(key)
                if payload is None:
                    require(expiry > 0 and client.pexpiretime(key) == -2)
                    continue
                expiry = 0 if expiry == -1 else expiry
                fingerprint = (expiry, hashlib.sha256(payload).digest())
                if verify or token in seen:
                    require(seen.get(token) == fingerprint)
                    continue
                require(len(key) <= 1 << 20 and 10 < len(payload) <= 512 << 20)
                add(
                    f"key-{len(seen)}",
                    struct.pack(">IQ", len(key), expiry) + key + payload,
                )
                seen[token] = fingerprint
            require(broker_identity(client) == identity)
            if verify:
                # Catch removals even when SCAN skips the deleted key.
                seconds, micros = client.time()
                now = seconds * 1000 + micros // 1000
                require(
                    sum(not expiry or expiry > now for expiry, _ in seen.values())
                    == client.dbsize()
                )
        add("end", str(len(seen)).encode())


def stale_sessions(client):
    # Read raw keys in one pass. Keep throttles, replay guards, expiring
    # worker leases and Taskiq delivery state, including pending claims.
    prefixes = (
        b"auth:access:",
        b"auth:session_access:",
        b"auth:mfa_active:",
        b"auth:mfa_ticket:",
        b"auth:mfa_setup:",
        b"gateway:session:",
        b"gateway:connection-owner:",
        b"gateway:user-sessions:",
        b"gateway:cache:",
    )
    for key in client.scan_iter(count=512):
        if key.startswith(prefixes) or key == b"gateway:presence-reaper":
            yield key


def invalidate_sessions(client):
    pending = []
    for key in stale_sessions(client):
        pending.append(key)
        if len(pending) == 256:
            client.delete(*pending)
            pending.clear()
    if pending:
        client.delete(*pending)
    require(next(stale_sessions(client), None) is None)
    require(client.save())


def import_broker(client, stream):
    require(client.dbsize() == 0)
    with tarfile.open(fileobj=stream, mode="r|") as archive:
        entries = iter(archive)
        header = next(entries)
        require(
            header.isfile()
            and header.name == "logical-v1.json"
            and header.size < 16 << 20
        )
        expected = json.load(archive.extractfile(header))
        for index, item in enumerate(entries):
            require(item.isfile())
            data = archive.extractfile(item)
            if item.name == "end":
                require(item.size < 24 and data.read() == str(index).encode())
                require(next(entries, None) is None)
                break
            require(item.name == f"key-{index}")
            size, expiry = struct.unpack(">IQ", data.read(12))
            require(size <= 1 << 20 and 10 < item.size - 12 - size <= 512 << 20)
            key, payload = data.read(size), data.read()
            if expiry:
                seconds, micros = client.time()
                if expiry <= seconds * 1000 + micros // 1000:
                    continue
            require(client.restore(key, expiry, payload, absttl=bool(expiry)))
            if key.startswith(b"taskiq") and client.type(key) == b"stream":
                require(client.dump(key) == payload)
        else:
            raise ValueError("missing broker trailer")
    return expected


def broker():
    root = Path("/broker")
    pattern = re.compile(r"dump-(?:summary|[0-9]+)\.dfs|dump\.rdb")
    if mode in {"load-broker", "empty-broker"}:
        # Fresh ext4 volumes can have an empty filesystem recovery directory.
        for path in root.iterdir():
            require(
                path.name == "lost+found"
                and not path.is_symlink()
                and path.is_dir()
                and not any(path.iterdir())
            )
        if mode == "empty-broker":
            return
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
    url = settings.dragonfly_url.get_secret_value()
    if mode == "save-broker" and url.startswith("rediss://"):
        metadata = queues(redis)
        with Redis.from_url(url, single_connection_client=True) as client:
            export_broker(client, metadata, output)
        require(queues(redis) == metadata)
        return
    if mode in {"check-broker", "finalize-broker", "restore-broker"}:
        require(re.fullmatch(r"redis://:[A-Za-z0-9_-]+@dragonfly:6379/0", url))
        expected = None if mode == "restore-broker" else json.load(source)
        # Older native archives carry only the taskiq stream counts.
        digest = None
        if expected is not None and "sha256" in expected:
            digest = expected["sha256"]
            require(re.fullmatch("[0-9a-f]{64}", digest))
            expected = expected["streams"]
        for _ in range(60):
            try:
                if redis.ping():
                    if mode == "restore-broker":
                        break
                    if json.loads(json.dumps(queues(redis))) == expected:
                        break
            except Exception:
                pass
            time.sleep(1)
        else:
            raise ValueError("broker startup or queue recovery timeout")
        if mode == "restore-broker":
            with Redis.from_url(url) as client:
                expected = import_broker(client, source)
            require(json.loads(json.dumps(queues(redis))) == expected)
        elif digest is not None:
            require(queue_digest(url) == digest)
        if mode != "check-broker":
            # Only the fenced, freshly loaded destination may be changed.
            with Redis.from_url(url) as client:
                invalidate_sessions(client)
        return
    digest = queue_digest(url)
    require(redis.save())
    require(queue_digest(url) == digest)
    files = sorted(p for p in root.iterdir() if pattern.fullmatch(p.name))
    require(any(f.name in {"dump-summary.dfs", "dump.rdb"} for f in files))
    with tarfile.open(fileobj=output, mode="w|") as archive:
        payload = json.dumps({"streams": queues(redis), "sha256": digest}).encode()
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


def object_digest(response):
    body = hashlib.sha256()
    for chunk in response.iter_raw():
        body.update(chunk)
    return body.digest()


async def check_attachments(session, objects, client=None):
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
            if expected.object_key != key or expected.size != size:
                raise ValueError("missing or inconsistent local attachment")
            if expected.content_sha256 is not None:
                # Capture supplies a digest. Restore listings only provide sizes,
                # so read the original once even when several rows share it.
                if digest is None:
                    with request(client, "GET", buckets[0], key) as response:
                        response.raise_for_status()
                        digest = object_digest(response).hex()
                        require(response.num_bytes_downloaded == size)
                if expected.content_sha256 != digest:
                    raise ValueError("inconsistent local attachment digest")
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
    previous = None
    if mode == "rekey-objects":
        from pydantic import SecretStr

        key = source.read(64)
        require(re.fullmatch(rb"[a-fA-F0-9]{64}", key))
        previous = settings.model_copy(
            update={"safety_evidence_key": SecretStr(key.decode("ascii"))}
        )
        require(
            previous.safety_evidence_key_bytes != settings.safety_evidence_key_bytes
        )
        asyncio.run(rotate_evidence(previous))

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
                if (
                    previous is not None
                    and bucket == buckets[0]
                    and key.startswith(PREFIX)
                ):
                    replacement = reseal(previous, data.read(), key)
                    require(len(replacement) == size)
                    data.seek(0)
                    data.write(replacement)
                    digest = hashlib.sha256(replacement)
                    del replacement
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
                require(object_digest(response) == digest.digest())
            count += 1
        require(sum(1 for _ in keys(client, bucket)) == count)
    require(not source.read(1))


def recovery_proof():
    proof = hashlib.sha256()
    asyncio.run(verify_database(proof))
    with Redis.from_url(settings.dragonfly_url.get_secret_value()) as redis:
        require(next(stale_sessions(redis), None) is None)
        queue_proof(redis, proof)
    with httpx.Client(trust_env=False, timeout=120) as client:
        for bucket in buckets:
            proof.update(json.dumps(bucket).encode())
            for key in keys(client, bucket):
                with request(client, "GET", bucket, key) as response:
                    response.raise_for_status()
                    proof.update(
                        json.dumps([key, metadata(response)], sort_keys=True).encode()
                    )
                    proof.update(object_digest(response))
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


if mode in {"objects", "save-broker", "legacy-objects"}:
    output = Capture()

if mode == "legacy-objects":
    with httpx.Client(trust_env=False, timeout=120) as client:
        for bucket in buckets:
            for _ in capture_bucket(client, bucket):
                pass
            output.write(json.dumps([bucket]).encode() + b"\n")
elif mode == "migrate-setup":
    migrate_setup()
elif mode in {"proof", "proof-recovery"}:
    recovery_proof()
elif mode in {"drain", "verify", "verify-recovery"}:
    asyncio.run(verify_database())
elif mode in {
    "save-broker",
    "empty-broker",
    "restore-broker",
    "load-broker",
    "check-broker",
    "finalize-broker",
}:
    broker()
elif mode in {"objects", "load-objects", "rekey-objects"}:
    with httpx.Client(trust_env=False, timeout=120) as client:
        if mode == "objects":
            asyncio.run(objects(client))
        else:
            load_objects(client)
else:
    raise ValueError("unexpected recovery operation")

if isinstance(output, Capture):
    output.finish()
