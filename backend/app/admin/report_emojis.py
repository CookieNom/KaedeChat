import hashlib
from time import monotonic

from fastapi import HTTPException
from sqlalchemy import select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.media import read_emoji_image
from app.chat.custom_emojis import custom_emoji_refs
from app.core.settings import Settings
from app.core.types import EntityRef
from app.db.bot_models import AbuseReport, ApplicationEmoji, BotApplication, ReportEmojiImage
from app.db.models import Emoji, Guild
from app.media.digest_revocation import valid_content_digest


async def add_report_with_emojis(
    session: AsyncSession, settings: Settings, report: AbuseReport
) -> None:
    images = await snapshot_report_emojis(session, settings, report)
    session.add(report)
    if images:
        await session.flush()
        for digest, data in images.items():
            session.add(ReportEmojiImage(report_id=report.id, digest=digest, data=data))


async def snapshot_report_emojis(
    session: AsyncSession, settings: Settings, report: AbuseReport
) -> dict[str, bytes]:
    """Resolve only references in preserved text, including disclosed context.

    Keep the original tokens in content. Names and animation flags supplied in
    the message may differ from the catalog at the time of reporting.
    """
    evidence = report.evidence
    entries = [evidence]
    context = evidence.get("context_messages")
    if isinstance(context, list):
        entries.extend(context)
    for comment in evidence.get("task_comments", []):
        entries.append({"content": comment["text"]})
        entries.extend({"content": emoji} for emoji in comment.get("reactions", {}))
    keys = {
        (ref.id, ref.origin_domain)
        for entry in entries
        if isinstance(content := entry.get("content"), str)
        for ref in custom_emoji_refs(content)
    }
    if not keys:
        return {}

    guilds = (
        select(
            Emoji.id,
            Emoji.origin_domain,
            Emoji.name,
            Emoji.animated,
            Emoji.media_hash,
            Emoji.guild_id,
            Guild.name,
            Emoji.available,
        )
        .join(Guild)
        .where(tuple_(Emoji.id, Emoji.origin_domain).in_(keys))
    )
    applications = (
        select(
            ApplicationEmoji.id,
            ApplicationEmoji.application_domain,
            ApplicationEmoji.name,
            ApplicationEmoji.animated,
            ApplicationEmoji.media_hash,
            ApplicationEmoji.application_id,
            BotApplication.name,
            ApplicationEmoji.available,
        )
        .join(BotApplication)
        .where(tuple_(ApplicationEmoji.id, ApplicationEmoji.application_domain).in_(keys))
    )
    snapshots: dict[str, dict[str, object]] = {}
    for kind, statement in (("application", applications), ("guild", guilds)):
        for (
            emoji_id,
            domain,
            name,
            animated,
            digest,
            owner_id,
            owner,
            available,
        ) in await session.execute(statement):
            snapshots[f"{emoji_id}@{domain}"] = {
                "name": name,
                "animated": animated,
                "media_hash": digest,
                "available": available,
                "source_type": kind,
                "source_ref": f"{owner_id}@{domain}",
                "source_name": owner,
            }
    if not snapshots:
        return {}

    # Bound storage and peer requests even for large disclosed conversations.
    # Acquire local digest locks in a consistent order across concurrent reports.
    images: dict[str, bytes] = {}
    if report.category != "csam":
        remaining = 16 * 1024 * 1024
        deadline = monotonic() + 5
        attempts = 0
        for ref, snapshot in sorted(snapshots.items(), key=lambda item: str(item[1]["media_hash"])):
            digest = snapshot["media_hash"]
            if not snapshot["available"] or not valid_content_digest(digest):
                continue
            if digest not in images:
                if attempts >= 32 or remaining <= 0 or monotonic() >= deadline:
                    continue
                attempts += 1
                try:
                    data = await read_emoji_image(EntityRef(ref), session, settings)
                except HTTPException:
                    # Missing media must not prevent filing a report.
                    continue
                if len(data) > remaining or hashlib.sha256(data).hexdigest() != digest:
                    continue
                images[digest] = data
                remaining -= len(data)
            snapshot["preserved"] = True
    report.evidence = {**evidence, "custom_emojis": snapshots}
    return images
