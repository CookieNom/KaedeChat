"""Background work: missed withdrawals, Popular scores and Cloudflare purges."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any, cast

import structlog
from sqlalchemy import delete, select, text
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

from app.admin.report_emojis import snapshot_report_emojis
from app.core.settings import Settings
from app.core.snowflake import SnowflakeGenerator
from app.db.bot_models import AbuseReport, ReportEmojiImage
from app.public.cloudflare import BATCH, PurgeFailed, cdn_configured, purge_prefixes
from app.public.models import PublicCachePurge, PublicForum
from app.public.service import queue_removal, refresh_search
from app.public.visibility import live, rows
from app.safety.enforcement import intake_report

log = structlog.get_logger()
# Purge again once every download that began before the first purge must have ended.
SECOND_PURGE = timedelta(seconds=330)
SCORED_DAYS = 180


async def refresh_visibility(session: AsyncSession) -> int:
    """Notice forums hidden or shown by permissions, ownership or encryption changes."""
    now_live = {item["id"] for item in await rows(session, "SELECT id FROM live_forums")}
    changed = list(
        await session.scalars(
            select(PublicForum)
            .where(PublicForum.was_live.is_distinct_from(PublicForum.id.in_(now_live)))
            .with_for_update(skip_locked=True)
        )
    )
    for forum in changed:
        forum.was_live = forum.id in now_live
    await session.flush()
    await queue_removal(session, [forum.id for forum in changed if not forum.was_live])
    await refresh_search(session, [forum.id for forum in changed if forum.was_live])
    await session.commit()
    return len(changed)


async def intake_guest_reports(
    session: AsyncSession, settings: Settings, snowflake: SnowflakeGenerator
) -> int:
    """Finish reports from signed-out visitors.

    The public service only stores them. Preserving evidence needs keys and private media
    that a process open to anonymous visitors must not hold.
    """
    done = 0
    pending = await session.scalars(
        select(AbuseReport.id)
        .where(AbuseReport.source == "guest", AbuseReport.evidence.has_key("intake_pending"))
        .order_by(AbuseReport.id)
        .limit(100)
    )
    for report_id in list(pending):
        report = await session.scalar(
            select(AbuseReport)
            .where(AbuseReport.id == report_id, AbuseReport.evidence.has_key("intake_pending"))
            .with_for_update(skip_locked=True)
        )
        if report is None:
            await session.rollback()
            continue
        try:
            report.evidence = {
                name: value for name, value in report.evidence.items() if name != "intake_pending"
            }
            images = await snapshot_report_emojis(session, settings, report)
            for digest, data in images.items():
                session.add(ReportEmojiImage(report_id=report.id, digest=digest, data=data))
            await intake_report(session, settings, report, snowflake)
            await session.commit()
            done += 1
        except Exception:
            # Leave the marker so the next run tries again.
            await session.rollback()
            log.exception("guest_report_intake_failed", report_id=report_id)
    return done


async def reconcile_removals(session: AsyncSession) -> int:
    """Withdraw posts and files whose removal bypassed the database triggers."""
    posts = await session.execute(
        text(
            "UPDATE public_posts p SET withdrawn_at = now() WHERE p.withdrawn_at IS NULL "
            "AND NOT EXISTS (SELECT FROM messages m WHERE m.id = p.message_id "
            "AND m.origin_domain = p.message_domain AND m.deleted_at IS NULL AND m.e2ee IS NULL)"
        )
    )
    files = await session.execute(
        text(
            "WITH removed AS (UPDATE public_media b SET removed_at = now() FROM public_posts p "
            "WHERE p.id = b.post_id AND b.removed_at IS NULL AND NOT EXISTS ("
            "SELECT FROM attachments a WHERE a.id = b.attachment_id "
            "AND a.origin_domain = b.attachment_domain AND a.deleted_at IS NULL "
            "AND a.message_id = p.message_id AND a.message_domain = p.message_domain) "
            "RETURNING b.post_id, b.id) INSERT INTO public_cache_purges (path) "
            "SELECT '/media/public/' || post_id || '/' || id || '/' FROM removed"
        )
    )
    await session.commit()
    missed = sum(cast(CursorResult[Any], result).rowcount for result in (posts, files))
    if missed:
        log.warning("public_withdrawals_reconciled", count=missed)
    return missed


async def update_scores(session: AsyncSession) -> None:
    """Rank by how many accounts took part, fading as topics age.

    Each account counts once per topic. The age term is fixed at publication, so scores
    need no decay job: 12.5 hours of age weighs the same as ten times fewer people.
    """
    await session.execute(
        live(
            """, people AS (
    SELECT t.id, r.user_id, r.user_domain FROM live_topics t
    JOIN reactions r ON r.message_id = t.message_id AND r.message_domain = t.message_domain
    WHERE t.published_at > now() - make_interval(days => :days)
    UNION
    SELECT t.id, p.author_id, p.author_domain FROM live_topics t
    JOIN live_posts p ON p.topic_id = t.topic_id AND p.topic_domain = t.topic_domain
        AND NOT p.starter
    WHERE t.published_at > now() - make_interval(days => :days)
), counted AS (
    SELECT p.id, count(u.id) AS total FROM public_posts p
    LEFT JOIN people ON people.id = p.id
        AND (people.user_id, people.user_domain) <> (p.author_id, p.author_domain)
    LEFT JOIN users u ON u.id = people.user_id AND u.origin_domain = people.user_domain
        AND u.account_type = 'human' AND u.disabled_at IS NULL AND u.deleted_at IS NULL
    WHERE p.starter AND p.withdrawn_at IS NULL
      AND p.published_at > now() - make_interval(days => :days)
    GROUP BY p.id
), scored AS (
    SELECT p.id, round((log(greatest(c.total, 1))
        + extract(epoch FROM p.published_at) / 45000)::numeric, 6)::float8 AS score
    FROM public_posts p JOIN counted c ON c.id = p.id
)
UPDATE public_posts p SET score = s.score FROM scored s
WHERE s.id = p.id AND p.score IS DISTINCT FROM s.score"""
        ),
        {"days": SCORED_DAYS},
    )
    await session.commit()


async def process_purges(session: AsyncSession, settings: Settings) -> int:
    if not cdn_configured(settings):
        # Nothing was ever cached at the edge, so there is nothing to clear.
        result = await session.execute(delete(PublicCachePurge))
        await session.commit()
        return cast(CursorResult[Any], result).rowcount
    completed = 0
    for _ in range(20):
        now = datetime.now(UTC)
        batch = list(
            await session.scalars(
                select(PublicCachePurge)
                .where(PublicCachePurge.next_attempt_at <= now)
                .order_by(PublicCachePurge.next_attempt_at, PublicCachePurge.id)
                .limit(BATCH)
                .with_for_update(skip_locked=True)
            )
        )
        if not batch:
            break
        try:
            await purge_prefixes(settings, sorted({item.path for item in batch}))
        except PurgeFailed as exc:
            for item in batch:
                item.attempts += 1
                item.last_error = str(exc)
                item.next_attempt_at = now + timedelta(seconds=min(3600, 30 * 2**item.attempts))
            await session.commit()
            log.error("public_cache_purge_failed", reason=str(exc), pending=len(batch))
            break
        for item in batch:
            if item.stage == 0:
                item.stage, item.attempts, item.last_error = 1, 0, None
                item.next_attempt_at = now + SECOND_PURGE
            else:
                await session.delete(item)
        await session.commit()
        completed += len(batch)
    return completed
