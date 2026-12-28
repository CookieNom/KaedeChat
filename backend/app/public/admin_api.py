"""Staff controls for public pages."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import Field, StrictBool
from sqlalchemy import delete, func, select, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.admin.audit import audit
from app.admin.auth import AdminPrincipal, require_admin
from app.api.dependencies import get_session, get_snowflake
from app.chat.schemas import RequestModel
from app.core.settings import Settings, get_settings
from app.core.snowflake import SnowflakeGenerator
from app.core.types import EntityRef
from app.db.bot_models import AbuseReport
from app.db.models import Channel, User
from app.public.cloudflare import PurgeFailed, cdn_configured, purge_prefixes
from app.public.models import (
    PublicAuthorSuspension,
    PublicCachePurge,
    PublicForum,
    PublicGuild,
    PublicPost,
    PublicSite,
)
from app.public.service import queue_removal
from app.public.shopping import public_shopping_capability
from app.public.visibility import forum_path, guild_path, rows

router = APIRouter(prefix="/api/v1/administration/public-pages", tags=["administration"])
Principal = Annotated[AdminPrincipal, Depends(require_admin)]
Session = Annotated[AsyncSession, Depends(get_session)]
Config = Annotated[Settings, Depends(get_settings)]
Snowflake = Annotated[SnowflakeGenerator, Depends(get_snowflake)]
LISTED = 200


class SitePut(RequestModel):
    version: int = Field(ge=1)
    enabled: StrictBool
    discover_enabled: StrictBool


class ShoppingPut(RequestModel):
    version: int = Field(ge=1)
    enabled: StrictBool


class SuspensionPost(RequestModel):
    target_type: Literal["guild", "forum", "post", "author"]
    target: str = Field(min_length=1, max_length=320)
    suspended: StrictBool
    reason: str = Field(default="", max_length=500)


def error(status: int, code: str) -> HTTPException:
    return HTTPException(status, detail={"code": code})


def readiness(settings: Settings) -> dict[str, bool]:
    # The frontend build refuses a partly filled policy, so the contact address
    # is set only when the terms and privacy pages are published too.
    published = settings.legal_contact_email is not None
    return {
        "policies": published,
        "contact": published,
        "turnstile": settings.turnstile_enabled,
        "ready": published,
    }


async def locked_site(session: AsyncSession, version: int | None = None) -> PublicSite:
    site = await session.get(PublicSite, 1, with_for_update=True, populate_existing=True)
    if site is None:
        raise RuntimeError("public_site row is missing")
    if version is not None and site.version != version:
        raise error(409, "PUBLIC_PAGES_STALE")
    return site


async def payload(
    session: AsyncSession, settings: Settings, principal: AdminPrincipal
) -> dict[str, Any]:
    site = await session.get(PublicSite, 1)
    if site is None:
        raise RuntimeError("public_site row is missing")
    supported, programs, reason = await public_shopping_capability(
        session, settings.domain, settings.domain
    )
    pending, oldest = (
        await session.execute(
            select(func.count(), func.min(PublicCachePurge.created_at)).where(
                PublicCachePurge.stage == 0
            )
        )
    ).one()
    last_error = await session.scalar(
        select(PublicCachePurge.last_error)
        .where(PublicCachePurge.last_error.is_not(None))
        .order_by(PublicCachePurge.id.desc())
        .limit(1)
    )
    live = await rows(
        session,
        "SELECT f.id, f.guild_id, f.guild_domain, (SELECT count(*) FROM live_posts p "
        "WHERE p.forum_id = f.id) AS posts FROM live_forums f",
    )
    live_ids = {item["id"] for item in live}
    guilds = list(
        await session.scalars(
            select(PublicGuild)
            .where(PublicGuild.published | PublicGuild.suspended_at.is_not(None))
            .order_by(PublicGuild.name, PublicGuild.guild_id)
            .limit(LISTED)
        )
    )
    forums: dict[tuple[int, str], list[dict[str, Any]]] = {}
    slugs = {(item.guild_id, item.guild_domain): item.slug for item in guilds}
    base = settings.app_url.rstrip("/")
    for forum, name in await session.execute(
        select(PublicForum, Channel.name)
        .outerjoin(
            Channel,
            (Channel.id == PublicForum.channel_id)
            & (Channel.origin_domain == PublicForum.channel_domain),
        )
        .where(
            PublicForum.guild_id.in_([item.guild_id for item in guilds]),
            PublicForum.disabled_at.is_(None) | PublicForum.suspended_at.is_not(None),
        )
        .order_by(PublicForum.enabled_at)
    ):
        key = (forum.guild_id, forum.guild_domain)
        forums.setdefault(key, []).append(
            {
                "id": forum.id,
                "name": name or "",
                "url": base + forum_path(slugs[key], forum.slug) if forum.id in live_ids else None,
                "public": forum.disabled_at is None,
                "suspended": forum.suspended_at is not None,
                "suspend_reason": forum.suspend_reason,
            }
        )
    authors = await session.execute(
        select(PublicAuthorSuspension, User.username)
        .outerjoin(
            User,
            (User.id == PublicAuthorSuspension.user_id)
            & (User.origin_domain == PublicAuthorSuspension.user_domain),
        )
        .order_by(PublicAuthorSuspension.created_at.desc())
        .limit(LISTED)
    )
    posts = await session.execute(
        select(PublicPost.id, Channel.name, PublicPost.suspend_reason)
        .outerjoin(
            Channel,
            (Channel.id == PublicPost.topic_id)
            & (Channel.origin_domain == PublicPost.topic_domain),
        )
        .where(PublicPost.suspended_at.is_not(None), PublicPost.withdrawn_at.is_(None))
        .order_by(PublicPost.suspended_at.desc())
        .limit(LISTED)
    )
    open_reports = await session.scalar(
        select(func.count()).where(
            AbuseReport.source == "guest",
            AbuseReport.category != "csam",
            AbuseReport.status.in_(["submitted", "triaged", "in_review", "reopened"]),
        )
    )
    return {
        "enabled": site.enabled,
        "discover_enabled": site.discover_enabled,
        "version": site.version,
        "can_manage": principal.can("instances.manage"),
        "can_moderate": principal.can("reports.manage"),
        "can_manage_shopping": principal.can("extensions.manage"),
        "shopping": {
            "available": supported,
            "enabled": site.shopping_enabled,
            "programs": programs,
            "reason": reason,
        },
        "readiness": readiness(settings),
        "cdn": {
            "enabled": settings.public_media_cdn_enabled,
            "configured": cdn_configured(settings),
            "verified_at": site.cdn_verified_at.isoformat() if site.cdn_verified_at else None,
            "pending": pending,
            "oldest_seconds": (
                int((datetime.now(UTC) - oldest).total_seconds()) if oldest is not None else None
            ),
            "last_error": last_error,
        },
        "counts": {
            "communities": len({(item["guild_id"], item["guild_domain"]) for item in live}),
            "forums": len(live),
            "posts": sum(item["posts"] for item in live),
            "open_reports": open_reports or 0,
        },
        "communities": [
            {
                "guild_ref": f"{item.guild_id}@{item.guild_domain}",
                "name": item.name,
                "url": (
                    base + guild_path(item.slug)
                    if site.enabled and item.published and item.suspended_at is None
                    else None
                ),
                "published": item.published,
                "suspended": item.suspended_at is not None,
                "suspend_reason": item.suspend_reason,
                "forums": forums.get((item.guild_id, item.guild_domain), []),
            }
            for item in guilds
        ],
        "suspended_authors": [
            {
                "user_ref": f"{item.user_id}@{item.user_domain}",
                "username": username,
                "reason": item.reason,
            }
            for item, username in authors
        ],
        "suspended_posts": [
            {"id": identifier, "title": title, "reason": why} for identifier, title, why in posts
        ],
    }


@router.get("")
async def read_site(principal: Principal, session: Session, settings: Config) -> dict[str, Any]:
    principal.require("admin.read")
    return await payload(session, settings, principal)


@router.put("")
async def save_site(
    body: SitePut, principal: Principal, session: Session, settings: Config, snowflake: Snowflake
) -> dict[str, Any]:
    principal.require("instances.manage")
    site = await locked_site(session, body.version)
    if body.enabled and not site.enabled and not readiness(settings)["ready"]:
        raise error(409, "PUBLIC_PAGES_NOT_READY")
    if site.enabled and not body.enabled:
        session.add(PublicCachePurge(path="/media/public/"))
    site.enabled = body.enabled
    site.discover_enabled = body.enabled and body.discover_enabled
    site.version += 1
    await audit(
        session,
        snowflake,
        principal,
        "admin.public_pages.update",
        "instance",
        settings.domain,
        metadata={"enabled": site.enabled, "discover_enabled": site.discover_enabled},
    )
    await session.commit()
    return await payload(session, settings, principal)


@router.put("/shopping")
async def save_shopping(
    body: ShoppingPut,
    principal: Principal,
    session: Session,
    settings: Config,
    snowflake: Snowflake,
) -> dict[str, Any]:
    principal.require("extensions.manage")
    site = await locked_site(session, body.version)
    supported, _, _ = await public_shopping_capability(session, settings.domain, settings.domain)
    if body.enabled and not supported:
        raise error(409, "PUBLIC_SHOPPING_UNAVAILABLE")
    site.shopping_enabled = body.enabled
    site.version += 1
    await audit(
        session,
        snowflake,
        principal,
        "admin.public_pages.shopping",
        "instance",
        settings.domain,
        metadata={"enabled": body.enabled},
    )
    await session.commit()
    return await payload(session, settings, principal)


def entity(target: str, settings: Settings) -> tuple[int, str]:
    try:
        return EntityRef(target).resolve(settings.domain)
    except ValueError as exc:
        raise error(404, "PUBLIC_TARGET_NOT_FOUND") from exc


async def suspend(session: AsyncSession, settings: Settings, body: SuspensionPost) -> None:
    now = datetime.now(UTC) if body.suspended else None
    reason = body.reason if body.suspended else None
    if body.target_type == "author":
        user_id, domain = entity(body.target, settings)
        if body.suspended:
            if await session.get(User, (user_id, domain)) is None:
                raise error(404, "PUBLIC_TARGET_NOT_FOUND")
            await session.execute(
                insert(PublicAuthorSuspension)
                .values(user_id=user_id, user_domain=domain, reason=body.reason)
                .on_conflict_do_update(
                    index_elements=["user_id", "user_domain"], set_={"reason": body.reason}
                )
            )
        else:
            await session.execute(
                delete(PublicAuthorSuspension).where(
                    PublicAuthorSuspension.user_id == user_id,
                    PublicAuthorSuspension.user_domain == domain,
                )
            )
        await session.execute(
            text(
                "SELECT kaede_public_post_touched(topic_id, topic_domain, id, starter) "
                "FROM public_posts WHERE author_id = :id AND author_domain = :domain "
                "AND withdrawn_at IS NULL"
            ),
            {"id": user_id, "domain": domain},
        )
        return
    if body.target_type == "post":
        # A report names the message, while the list of suspended posts uses public IDs.
        if "@" in body.target:
            message_id, domain = entity(body.target, settings)
            match = [PublicPost.message_id == message_id, PublicPost.message_domain == domain]
        else:
            match = [PublicPost.id == body.target]
        changed = await session.scalar(
            update(PublicPost)
            .where(*match)
            .values(suspended_at=now, suspend_reason=reason)
            .returning(PublicPost.id)
        )
        if changed is None:
            raise error(404, "PUBLIC_TARGET_NOT_FOUND")
        return
    target: PublicGuild | PublicForum | None
    if body.target_type == "guild":
        target = await session.get(PublicGuild, entity(body.target, settings), with_for_update=True)
    else:
        target = await session.get(PublicForum, body.target, with_for_update=True)
    if target is None:
        raise error(404, "PUBLIC_TARGET_NOT_FOUND")
    target.suspended_at, target.suspend_reason = now, reason
    await session.flush()
    if isinstance(target, PublicForum):
        forums = [target.id]
    else:
        forums = list(
            await session.scalars(
                select(PublicForum.id).where(
                    PublicForum.guild_id == target.guild_id,
                    PublicForum.guild_domain == target.guild_domain,
                    PublicForum.disabled_at.is_(None),
                )
            )
        )
    await queue_removal(session, forums)


@router.post("/suspensions")
async def save_suspension(
    body: SuspensionPost,
    principal: Principal,
    session: Session,
    settings: Config,
    snowflake: Snowflake,
) -> dict[str, Any]:
    principal.require("reports.manage")
    body.reason = body.reason.strip()
    if body.suspended and not body.reason:
        raise error(422, "PUBLIC_SUSPENSION_REASON_REQUIRED")
    await suspend(session, settings, body)
    await audit(
        session,
        snowflake,
        principal,
        "admin.public_pages.suspend" if body.suspended else "admin.public_pages.restore",
        f"public_{body.target_type}",
        body.target,
        metadata={"reason": body.reason},
    )
    await session.commit()
    return await payload(session, settings, principal)


@router.post("/cdn-test")
async def test_cdn(
    principal: Principal, session: Session, settings: Config, snowflake: Snowflake
) -> dict[str, Any]:
    principal.require("instances.manage")
    if not cdn_configured(settings):
        raise error(409, "PUBLIC_CDN_NOT_CONFIGURED")
    # Do not hold a database transaction open while waiting for Cloudflare.
    await session.commit()
    failure: PurgeFailed | None = None
    try:
        await purge_prefixes(settings, ["/media/public/"])
    except PurgeFailed as exc:
        failure = exc
    site = await locked_site(session)
    site.cdn_verified_at = None if failure else datetime.now(UTC)
    await audit(
        session,
        snowflake,
        principal,
        "admin.public_pages.cdn_test",
        "instance",
        settings.domain,
        metadata={"accepted": failure is None},
    )
    await session.commit()
    if failure:
        raise error(409, "PUBLIC_CDN_TEST_FAILED") from failure
    return await payload(session, settings, principal)
