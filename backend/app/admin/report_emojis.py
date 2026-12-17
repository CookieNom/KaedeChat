from sqlalchemy import select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from app.chat.custom_emojis import custom_emoji_refs
from app.db.bot_models import ApplicationEmoji, BotApplication
from app.db.models import Emoji, Guild


async def snapshot_report_emojis(session: AsyncSession, evidence: dict[str, object]) -> None:
    """Resolve only references in preserved text, including disclosed context.

    Keep the original tokens in content. Names and animation flags supplied in
    the message may differ from the catalog at the time of reporting.
    """
    entries = [evidence]
    context = evidence.get("context_messages")
    if isinstance(context, list):
        entries.extend(context)
    keys = {
        (ref.id, ref.origin_domain)
        for entry in entries
        if isinstance(content := entry.get("content"), str)
        for ref in custom_emoji_refs(content)
    }
    if not keys:
        return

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
    snapshots: dict[str, object] = {}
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
    if snapshots:
        evidence["custom_emojis"] = snapshots
