"""Rewrap application secrets only in an isolated, restored database."""

import asyncio
import secrets
import sys

from alembic.config import Config
from alembic.script import ScriptDirectory
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from pydantic import SecretStr
from sqlalchemy import select, text

from app.api.webhooks import webhook_token_context
from app.bootstrap import verify_stored_identity
from app.bots.interaction_dispatch import _event_context
from app.core.settings import get_settings
from app.db.bot_models import BotInteraction, InteractionCreateDispatchOutbox
from app.db.models import (
    EmailOutbox,
    Instance,
    OneTimeToken,
    PushDevice,
    PushRelaySubscription,
    RTCConfiguration,
    RTCRoomPlacement,
    User,
    Webhook,
)
from app.db.schema_compatibility import assert_schema_compatible
from app.db.session import create_engine_and_sessionmaker
from app.email.outbox import _payload_context
from app.push.relay import PUSH_RELAY_TOKEN_CONTEXT, PUSH_WAKE_SECRET_CONTEXT
from app.push.service import PUSH_TOKEN_CONTEXT


async def rotate():
    settings = get_settings()
    previous = settings.model_copy(update={"secret_key": SecretStr(sys.stdin.read(45))})
    if (
        len(previous.secret_key_bytes) != 32
        or previous.secret_key_bytes == settings.secret_key_bytes
    ):
        raise ValueError("invalid application key transition")
    old = AESGCM(previous.secret_key_bytes)
    new = AESGCM(settings.secret_key_bytes)

    def reseal(blob, context):
        plain = old.decrypt(blob[:12], blob[12:], context)
        nonce = secrets.token_bytes(12)
        ciphertext = new.encrypt(nonce, plain, context)
        if new.decrypt(nonce, ciphertext, context) != plain:
            raise ValueError("application secret verification failed")
        return nonce + ciphertext

    head = ScriptDirectory.from_config(Config("alembic.ini")).get_current_head()
    engine, factory = create_engine_and_sessionmaker(
        settings.database_url.get_secret_value()
    )
    try:
        await assert_schema_compatible(engine)
        async with factory.begin() as session:
            revision = (
                await session.scalars(text("SELECT version_num FROM alembic_version"))
            ).one()
            if not head or revision != head:
                raise ValueError("rotation requires the matching application schema")

            async def rows(query):
                result = await session.stream_scalars(
                    query.execution_options(yield_per=32)
                )
                async for row in result:
                    yield row
                    # Changing the envelope must not change business timestamps.
                    if session.is_modified(row) and hasattr(type(row), "updated_at"):
                        row.updated_at = type(row).updated_at
                    await session.flush()

            instance = (
                await session.scalars(
                    select(Instance).where(Instance.is_self.is_(True))
                )
            ).one()
            if instance.domain != settings.domain:
                raise ValueError("instance domain mismatch")
            await verify_stored_identity(session, previous, instance)
            key = reseal(
                instance.private_key_nonce + instance.encrypted_private_key,
                instance.domain.encode("ascii"),
            )
            instance.private_key_nonce, instance.encrypted_private_key = (
                key[:12],
                key[12:],
            )
            instance.updated_at = Instance.updated_at
            await session.flush()
            await verify_stored_identity(session, settings, instance)

            async for row in rows(
                select(User).where(User.totp_secret_encrypted.is_not(None))
            ):
                row.totp_secret_encrypted = reseal(
                    row.totp_secret_encrypted,
                    f"totp:{row.id}@{row.origin_domain}".encode(),
                )
            async for row in rows(
                select(Webhook).where(Webhook.token_ciphertext.is_not(None))
            ):
                row.token_ciphertext = reseal(
                    row.token_ciphertext, webhook_token_context(row)
                )
            async for row in rows(select(PushDevice)):
                for field, context in (
                    ("token_encrypted", PUSH_TOKEN_CONTEXT),
                    ("relay_wake_secret_encrypted", PUSH_WAKE_SECRET_CONTEXT),
                    ("relay_voip_wake_secret_encrypted", PUSH_WAKE_SECRET_CONTEXT),
                ):
                    value = getattr(row, field)
                    if value is not None:
                        setattr(row, field, reseal(value, context))
            async for row in rows(select(PushRelaySubscription)):
                row.provider_token_encrypted = reseal(
                    row.provider_token_encrypted, PUSH_RELAY_TOKEN_CONTEXT
                )
            for model in (RTCConfiguration, RTCRoomPlacement):
                async for row in rows(
                    select(model).where(model.credentials.is_not(None))
                ):
                    row.credentials = reseal(row.credentials, b"kaede-rtc-v1")
            async for row in rows(
                select(OneTimeToken).where(
                    OneTimeToken.payload.has_key("email_encrypted")
                )
            ):
                email = bytes.fromhex(row.payload["email_encrypted"])
                row.payload = {
                    **row.payload,
                    "email_encrypted": reseal(
                        email, f"kaede-email-change:v1:{row.id}".encode()
                    ).hex(),
                }
            async for row in rows(select(EmailOutbox)):
                row.encrypted_payload = reseal(
                    row.encrypted_payload,
                    _payload_context(settings, row.id, row.one_time_token_id),
                )
            async for row in rows(select(InteractionCreateDispatchOutbox)):
                interaction = await session.get(BotInteraction, row.interaction_id)
                row.event_ciphertext = reseal(
                    row.event_ciphertext,
                    _event_context(
                        settings, interaction, row.topic, row.audience_user_ref
                    ),
                )
    finally:
        await engine.dispose()


try:
    asyncio.run(rotate())
except Exception:
    # SQL errors may contain bound parameters.
    sys.exit("application key rotation failed")
