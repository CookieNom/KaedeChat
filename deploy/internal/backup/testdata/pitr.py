"""Exercise Kaede data on either side of the disposable CNPG recovery."""

import asyncio
import hashlib
import secrets
import sys
from datetime import UTC, datetime
from urllib.parse import urlsplit

from sqlalchemy import text

from app.bootstrap import bootstrap_instance, verify_stored_identity
from app.core.settings import get_settings
from app.db.models import (
    Attachment,
    Instance,
    Message,
    PeerKey,
    SearchIndexOutbox,
    User,
)
from app.db.session import create_engine_and_sessionmaker
from app.media.storage import S3Storage


async def main():
    seed = sys.argv[1] == "chat"
    settings = get_settings()
    domain = settings.domain
    url = settings.database_url.get_secret_value()
    assert domain == "pitr.example.org"
    assert urlsplit(url).hostname == ("kaede-pg-rw" if seed else "kaede-recovery-rw")
    assert settings.media_s3_endpoint == "http://garage.archive.svc.cluster.local:3900"
    storage = S3Storage(settings)
    engine, sessions = create_engine_and_sessionmaker(url)
    try:
        if seed:
            async with sessions() as db:
                await bootstrap_instance(db, settings)
            body = secrets.token_bytes(4096)
            key = "private/" + secrets.token_hex(16)
            await storage.put(
                settings.media_attachments_bucket, key, body, "application/octet-stream"
            )
            async with sessions.begin() as db:
                db.add(
                    User(
                        id=101,
                        origin_domain=domain,
                        username="probe",
                        is_local=True,
                        account_type="human",
                        password_hash="fixture",
                        password_kdf_version=2,
                        password_auth_salt=secrets.token_bytes(16),
                        e2ee_vault_salt=secrets.token_bytes(16),
                    )
                )
                await db.flush()
                for statement in (
                    "INSERT INTO guilds(id,origin_domain,name,owner_id,owner_domain) "
                    "VALUES(102,:domain,'Recovery',101,:domain)",
                    "INSERT INTO guild_members(guild_id,guild_domain,user_id,user_domain,joined_at) "
                    "VALUES(102,:domain,101,:domain,now())",
                    "INSERT INTO channels(id,origin_domain,guild_id,guild_domain,type,name,created_floor_id) "
                    "VALUES(207,:domain,102,:domain,0,'general',1)",
                    "INSERT INTO messages(id,origin_domain,channel_id,channel_domain,author_id,author_domain,content) "
                    "VALUES(208,:domain,207,:domain,101,:domain,'before target')",
                    "INSERT INTO search_index_outbox(message_id,message_domain) VALUES(208,:domain) "
                    "ON CONFLICT DO NOTHING",
                ):
                    await db.execute(text(statement), {"domain": domain})
                db.add(
                    Attachment(
                        id=201,
                        origin_domain=domain,
                        uploader_id=101,
                        uploader_domain=domain,
                        message_id=208,
                        message_domain=domain,
                        filename="probe.bin",
                        content_type="application/octet-stream",
                        size=len(body),
                        object_key=key,
                        scan_status="clean",
                        finalized_at=datetime.now(UTC),
                        content_sha256=hashlib.sha256(body).hexdigest(),
                    )
                )
        async with sessions.begin() as db:
            await db.execute(text("SET TRANSACTION READ ONLY"))
            instance = await db.get(Instance, domain)
            await verify_stored_identity(db, settings, instance)
            public = await db.get(PeerKey, (domain, instance.current_key_id))
            message = await db.get(Message, (208, domain))
            assert message.content == "before target"
            pending = await db.get(SearchIndexOutbox, (208, domain))
            assert pending.attempts == 0 and pending.locked_at is None
            asset = await db.get(Attachment, (201, domain))
            assert (asset.message_id, asset.message_domain) == (message.id, domain)
            data = await storage.get(
                settings.media_attachments_bucket, asset.object_key, max_bytes=4096
            )
            assert len(data) == asset.size == 4096
            assert hashlib.sha256(data).hexdigest() == asset.content_sha256
            print(hashlib.sha256(public.public_key + data).hexdigest())
    finally:
        await engine.dispose()


asyncio.run(main())
