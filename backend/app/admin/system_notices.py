from datetime import UTC, datetime
from typing import Literal

import structlog
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.chat.events import user_topic
from app.chat.payloads import dm_channel_payload, message_payload
from app.chat.postcommit import queue_postcommit_dispatch
from app.core.dm import dm_pair_key
from app.core.settings import Settings
from app.core.snowflake import SnowflakeGenerator
from app.db.bot_models import InstanceAdminGrant
from app.db.models import (
    Channel,
    DMConversation,
    DMParticipant,
    Message,
    MessageProjection,
    SystemUpdateNotice,
    User,
)

_REPORT_CATEGORY_LABELS = {
    "spam": "Spam",
    "harassment": "Harassment",
    "hate": "Hate",
    "sexual_content": "Sexual content",
    "revenge_porn": "Revenge porn",
    "unsolicited_sexual_content": "Unsolicited sexual content",
    "violence": "Extreme Violence/Gore",
    "self_harm": "Glorifying or encouraging self-harm",
    "impersonation": "Impersonation",
    "privacy": "Privacy",
    "copyright": "Copyright",
    "malware": "Malware",
    "illegal_content": "Illegal content",
    "other": "Other",
}


async def notify_reviewers(
    session: AsyncSession,
    settings: Settings,
    snowflake: SnowflakeGenerator,
    kind: Literal["report", "safety"],
    record_id: int,
    *,
    category: str | None = None,
) -> None:
    from app.admin.auth import ROLE_CAPABILITIES

    if kind == "safety":
        capability = "safety.manage"
        title = "Child safety case"
        queue = "Child safety"
    else:
        capability = "reports.manage"
        title = "Report"
        queue = "Reports"
    roles = [
        role for role, grants in ROLE_CAPABILITIES.items() if "*" in grants or capability in grants
    ]
    # Keep evidence and user-supplied text out of plaintext DMs.
    heading = f"{title} needs review"
    if kind == "report" and category and category in _REPORT_CATEGORY_LABELS:
        heading += f" · {_REPORT_CATEGORY_LABELS[category]}"
    content = (
        f"**{heading}**\n\nOpen Administration → {queue} to review {title.lower()} `{record_id}`."
    )
    # A notification failure must not prevent a report from reaching its queue.
    try:
        async with session.begin_nested():
            await deliver_system_notice(session, settings, snowflake, roles=roles, content=content)
    except Exception:
        structlog.get_logger().exception("review_notice_failed", kind=kind, record_id=record_id)


async def deliver_system_notice(
    session: AsyncSession,
    settings: Settings,
    snowflake: SnowflakeGenerator,
    *,
    roles: list[str],
    content: str,
    revision: str | None = None,
) -> int:
    # Serialize system account and DM creation with the operator update command.
    await session.execute(text("SELECT pg_advisory_xact_lock(hashtext('kaede-update-notices'))"))
    now = datetime.now(UTC)
    recipients = list(
        await session.scalars(
            select(User)
            .join(
                InstanceAdminGrant,
                (InstanceAdminGrant.user_id == User.id)
                & (InstanceAdminGrant.user_domain == User.origin_domain),
            )
            .where(
                InstanceAdminGrant.role.in_(roles),
                InstanceAdminGrant.revoked_at.is_(None),
                (InstanceAdminGrant.expires_at.is_(None) | (InstanceAdminGrant.expires_at > now)),
                User.is_local.is_(True),
                User.origin_domain == settings.domain,
                User.account_type == "human",
                User.disabled_at.is_(None),
                User.deleted_at.is_(None),
            )
            .with_for_update(of=InstanceAdminGrant)
        )
    )
    recipients = list(dict.fromkeys(recipients))
    if not recipients:
        return 0
    system = await session.scalar(select(User).where(User.account_type == "system"))
    if system is None:
        identifier = await snowflake.mint()
        system = User(
            id=identifier,
            origin_domain=settings.domain,
            is_local=True,
            account_type="system",
            username=f"system_{identifier}",
            display_name="Kaede System",
            bio="Official notices from this instance. This account cannot receive replies.",
        )
        session.add(system)
        await session.flush()
    count = 0
    for recipient in recipients:
        if revision is not None:
            receipt_key = (revision, recipient.id, recipient.origin_domain)
            if await session.get(SystemUpdateNotice, receipt_key) is not None:
                continue
        pair_key = dm_pair_key(
            f"{system.username}@{settings.domain}", f"{recipient.username}@{settings.domain}"
        )
        conversation = await session.scalar(
            select(DMConversation).where(DMConversation.pair_key == pair_key)
        )
        channel: Channel | None
        if conversation is None:
            identifier = await snowflake.mint()
            channel = Channel(
                id=identifier, origin_domain=settings.domain, type=1, created_floor_id=identifier
            )
            session.add(channel)
            await session.flush()
            conversation = DMConversation(
                id=identifier,
                origin_domain=settings.domain,
                pair_key=pair_key,
                authority_domain=settings.domain,
                type="direct",
            )
            session.add(conversation)
            await session.flush()
            session.add_all(
                [
                    DMParticipant(
                        conversation_id=identifier,
                        conversation_domain=settings.domain,
                        user_id=user.id,
                        user_domain=settings.domain,
                    )
                    for user in (system, recipient)
                ]
            )
            await session.flush()
        else:
            channel = await session.get(Channel, (conversation.id, settings.domain))
            if channel is None or channel.encryption_mode != "plaintext":
                raise ValueError("system notices require their dedicated plaintext conversation")
        channel.unavailable = False
        message = Message(
            id=await snowflake.mint(),
            origin_domain=settings.domain,
            channel_id=channel.id,
            channel_domain=settings.domain,
            author_id=system.id,
            author_domain=settings.domain,
            content=content,
            created_at=now,
        )
        session.add(message)
        await session.flush()
        channel.last_message_id = message.id
        channel.last_message_domain = settings.domain
        channel.updated_at = now
        session.add(
            MessageProjection(
                message_id=message.id,
                message_domain=settings.domain,
                channel_id=channel.id,
                channel_domain=settings.domain,
                mention_user_refs=[{"id": str(recipient.id), "origin_domain": settings.domain}],
            )
        )
        if revision is not None:
            session.add(
                SystemUpdateNotice(
                    revision=revision,
                    user_id=recipient.id,
                    user_domain=settings.domain,
                )
            )
        topic = user_topic(settings.domain, recipient.id)
        queue_postcommit_dispatch(
            session,
            topic,
            "CHANNEL_CREATE",
            dm_channel_payload(channel, [system], conversation=conversation),
        )
        queue_postcommit_dispatch(
            session, topic, "MESSAGE_CREATE", message_payload(message, system)
        )
        await session.flush()
        count += 1
    return count
