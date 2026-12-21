"""Optional playback hints. Bytes always travel through authorized media routes."""

from __future__ import annotations

from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.settings import Settings
from app.db.models import (
    Attachment,
    AttachmentFederationRecipient,
    Channel,
    DMParticipant,
    Guild,
    Instance,
    MediaTombstoneSource,
    Message,
    RemoteMediaTombstone,
)
from app.federation.client import signed_request
from app.federation.security import FederationPrincipal
from app.media.processing import VIDEO_TYPES
from app.media.transcode import MAX_OUTPUT

CAPABILITY = "media-h264/1"
SIZE_HEADER = "X-Kaede-H264-Size"


def playback_metadata(size: object, max_bytes: int) -> dict[str, object] | None:
    if (
        isinstance(size, bool)
        or not isinstance(size, int)
        or not 0 < size <= min(max_bytes, MAX_OUTPUT)
    ):
        return None
    return {"content_type": "video/mp4", "size": size}


def video_attachment(asset: Attachment) -> bool:
    return (
        asset.purpose == "attachment"
        and asset.deleted_at is None
        and asset.scan_status == "clean"
        and asset.encryption_mode == "plaintext"
        and (asset.detected_content_type or asset.content_type) in VIDEO_TYPES
        and asset.message_id is not None
        and asset.message_domain is not None
    )


async def accept_playback(
    session: AsyncSession,
    redis: Redis,
    settings: Settings,
    origin: str,
    identifier: int,
    size: int,
    *,
    principal: FederationPrincipal | None = None,
) -> None:
    from app.api.federation import require_channel_federation_access
    from app.safety.media_access import safety_blocked
    from app.tasks import _publish_attachment_update

    metadata = playback_metadata(size, settings.media_max_attachment_bytes)
    if not metadata or origin == settings.domain:
        return
    ref = (identifier, origin)
    asset = await session.get(Attachment, ref, with_for_update=True, populate_existing=True)
    if not asset or not video_attachment(asset) or "h264" in asset.variants:
        return
    message = await session.get(Message, (asset.message_id, asset.message_domain))
    if not message or message.deleted_at or message.safety_state:
        return
    channel = await session.get(Channel, (message.channel_id, message.channel_domain))
    if not channel or channel.unavailable:
        return
    if principal:
        require_channel_federation_access(principal, channel)
    if (
        await session.get(RemoteMediaTombstone, (origin, identifier)) is not None
        or await session.get(MediaTombstoneSource, ref) is not None
        or await safety_blocked(session, {f"{identifier}@{origin}"})
    ):
        return
    asset.variants = {**asset.variants, "h264": metadata}
    await session.commit()
    await _publish_attachment_update(session, redis, settings, asset)


async def recipients(session: AsyncSession, domain: str, identifier: int, after: str) -> list[str]:
    ledger = AttachmentFederationRecipient
    return list(
        await session.scalars(
            select(ledger.destination_domain)
            .join(Instance, Instance.domain == ledger.destination_domain)
            .where(
                ledger.attachment_id == identifier,
                ledger.attachment_domain == domain,
                ledger.destination_domain > after,
                Instance.is_self.is_(False),
                Instance.capabilities.contains([CAPABILITY]),
            )
            .order_by(ledger.destination_domain)
            .limit(16)
        )
    )


async def announce_playback(
    session: AsyncSession,
    settings: Settings,
    identifier: int,
    peer: str,
) -> None:
    from app.api.federation import visible_guild_channels_for_origin

    asset = await session.get(Attachment, (identifier, settings.domain))
    if not asset or not video_attachment(asset) or "h264" not in asset.variants:
        return
    message = await session.get(Message, (asset.message_id, asset.message_domain))
    if not message or message.deleted_at or message.safety_state:
        return
    channel = await session.get(Channel, (message.channel_id, message.channel_domain))
    if not channel or channel.unavailable:
        return
    # The ledger also contains former participants. Recheck current visibility.
    if channel.guild_id is not None:
        guild = await session.get(Guild, (channel.guild_id, channel.guild_domain))
        if (
            not guild
            or guild.unavailable
            or channel not in await visible_guild_channels_for_origin(session, guild, peer)
        ):
            return
    elif not await session.scalar(
        select(DMParticipant.user_id)
        .where(
            DMParticipant.conversation_id == channel.id,
            DMParticipant.conversation_domain == channel.origin_domain,
            DMParticipant.user_domain == peer,
        )
        .limit(1)
    ):
        return
    await signed_request(
        session,
        settings,
        "POST",
        peer,
        f"/_kaede/v1/media/{identifier}/playback",
        query={"size": str(asset.variants["h264"]["size"])},
        required_capability=CAPABILITY,
        guild_context=channel.guild_id is not None,
        request_timeout=4,
        max_response_bytes=4096,
    )
