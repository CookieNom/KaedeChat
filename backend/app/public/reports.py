"""Reports from signed-out visitors."""

from __future__ import annotations

import ipaddress
import re
from typing import Any

import structlog
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import Response
from markupsafe import Markup
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.admin_portal import report_message_evidence
from app.auth.turnstile import TurnstileUnavailableError, verify_turnstile_token
from app.core.proxy import connection_client_ip
from app.core.rate_limits import ClientRateLimit, enforce_keyed_rate_limit
from app.db.bot_models import AbuseReport
from app.db.models import Attachment, Message
from app.public import text as words
from app.public.http import (
    CSRF_COOKIE,
    Page,
    PublicError,
    database,
    document,
    form_nonce,
    open_site,
    read_form,
    set_cookie,
)
from app.public.visibility import forum_path, guild_path, row, topic_path

router = APIRouter(include_in_schema=False)
log = structlog.get_logger()
ACTION = "kaede-public-report"
EACH = ClientRateLimit("public-report", 5, 600)
EVERYONE = ClientRateLimit("public-report-global", 120, 600)
EMAIL = re.compile(r"[^\s@<>\"]{1,64}@[^\s@<>\"]{1,189}")


async def find_target(session: AsyncSession, fields: Any) -> tuple[str, str, str, dict[str, Any]]:
    """Return the query name, its value, a label and the row being reported."""
    if value := fields.get("post"):
        found = await row(session, "SELECT * FROM live_posts WHERE id = :id", {"id": value[:16]})
        if found:
            return "post", found["id"], f"{found['title']} · {found['byline']}", dict(found)
    elif value := fields.get("forum"):
        found = await row(
            session, "SELECT * FROM live_forums WHERE slug = :slug", {"slug": value[:80]}
        )
        if found:
            return "forum", found["slug"], f"{found['name']} · {found['guild_name']}", dict(found)
    elif value := fields.get("guild"):
        found = await row(
            session, "SELECT * FROM live_guilds WHERE slug = :slug", {"slug": value[:80]}
        )
        if found:
            return "guild", found["slug"], found["name"], dict(found)
    raise PublicError(404)


def report_form(
    page: Page,
    target: tuple[str, str, str, dict[str, Any]],
    *,
    fields: dict[str, str] | None = None,
    problem: str | None = None,
    status: int = 200,
) -> Response:
    values = fields or {}
    nonce, hidden = form_nonce(page)
    settings = page.settings
    protected = settings.turnstile_enabled and settings.turnstile_site_key
    body = Markup(
        '<h1>{title}</h1><p>{intro}</p>{problem}<div class="card"><p class="soft">{about}</p>'
        '<p><strong>{label}</strong></p></div><form method="post" action="/api/v1/public/reports">'
        '{hidden}<input type="hidden" name="{name}" value="{value}">'
        '<fieldset><legend>{reason}</legend><div class="grid">{reasons}</div></fieldset>'
        '<div class="field"><label for="details">{details}</label>'
        '<textarea id="details" name="details" maxlength="1500" aria-describedby="details-note">'
        '{details_value}</textarea><small id="details-note">{details_note}</small></div>'
        '<div class="field"><label for="contact">{contact}</label>'
        '<input type="email" id="contact" name="contact" maxlength="254" autocomplete="email" '
        'value="{contact_value}"></div>{challenge}<button class="button">{send}</button></form>'
    ).format(
        title=page.t("report_title"),
        intro=page.t("report_intro"),
        problem=Markup('<p class="notice" role="alert">{}</p>').format(page.t(problem))
        if problem
        else "",
        about=page.t("report_target"),
        label=target[2],
        hidden=hidden,
        name=target[0],
        value=target[1],
        reason=page.t("report_reason"),
        reasons=Markup("").join(
            Markup(
                '<label class="choice"><input type="radio" name="reason" value="{}" required{}>'
                "<span>{}</span></label>"
            ).format(
                code,
                Markup(" checked") if values.get("reason") == code else "",
                labels[page.language == "ja"],
            )
            for code, labels in words.REASONS.items()
        ),
        details=page.t("report_details"),
        details_note=page.t("report_details_note"),
        details_value=values.get("details", "")[:1500],
        contact=page.t("report_contact"),
        contact_value=values.get("contact", "")[:254],
        challenge=Markup(
            '<div class="field cf-turnstile" data-sitekey="{}" data-action="{}" '
            'data-language="{}"></div>'
        ).format(settings.turnstile_site_key, ACTION, page.language)
        if protected
        else "",
        send=page.t("report_send"),
    )
    response = document(
        page, page.t("report_title"), body, status=status, challenge=bool(protected)
    )
    set_cookie(page, response, CSRF_COOKIE, nonce, 86_400)
    return response


@router.get("/discover/report")
async def report_page(request: Request) -> Response:
    page = Page(request)
    async with database(request) as session:
        await open_site(session)
        if not any(request.query_params.get(name) for name in ("post", "forum", "guild")):
            return report_contact(page)
        target = await find_target(session, request.query_params)
    return report_form(page, target)


def report_contact(page: Page) -> Response:
    """The footer link on pages that aren't about one community."""
    email = page.settings.legal_contact_email
    body = Markup(
        '<h1>{}</h1><p>{}</p><div class="actions">{}<a class="button{}" href="{}">{}</a></div>'
    )
    return document(
        page,
        page.t("report_title"),
        body.format(
            page.t("report_title"),
            page.t("report_where"),
            Markup('<a class="button" href="mailto:{}">{}</a>').format(email, page.t("contact"))
            if email
            else "",
            " quiet" if email else "",
            "/discover",
            page.t("discover"),
        ),
    )


def client_group(address: str) -> str:
    """One household usually holds a whole IPv6 /64, so count it as one visitor."""
    try:
        parsed = ipaddress.ip_address(address)
    except ValueError:
        return address
    if parsed.version == 4:
        return address
    return str(ipaddress.ip_network((parsed, 64), strict=False).network_address)


@router.post("/api/v1/public/reports")
async def submit_report(request: Request) -> Response:
    page = Page(request)
    settings = page.settings
    fields = await read_form(page)
    async with database(request) as session:
        await open_site(session)
        if fields is None:
            return expired(page)
        target = await find_target(session, fields)
    reason = fields.get("reason", "")
    details = fields.get("details", "").replace("\x00", "").strip()
    contact = fields.get("contact", "").strip()
    if (
        reason not in words.REASONS
        or len(details) > 1500
        or (contact and not EMAIL.fullmatch(contact))
    ):
        return report_form(page, target, fields=fields, problem="report_invalid", status=422)
    address = connection_client_ip(request, settings)
    limits = Response()
    try:
        await enforce_keyed_rate_limit(
            request.app.state.redis, limits, EACH, identity=client_group(address)
        )
        await enforce_keyed_rate_limit(request.app.state.redis, limits, EVERYONE, identity="all")
    except HTTPException:
        return report_form(page, target, fields=fields, problem="report_busy", status=429)
    if settings.turnstile_enabled:
        token = fields.get("cf-turnstile-response", "")
        try:
            passed = 0 < len(token) <= 2048 and await verify_turnstile_token(
                settings, token, address, action=ACTION
            )
        except TurnstileUnavailableError:
            return report_form(page, target, fields=fields, problem="busy", status=503)
        if not passed:
            return report_form(page, target, fields=fields, problem="report_check", status=422)
    if contact:
        details = f"{details}\n\nReply to: {contact}".strip()
    receipt = await request.app.state.snowflake.mint()
    async with database(request) as session:
        # The page may have been taken down while the visitor was writing.
        kind, _, _, found = await find_target(session, fields)
        report = AbuseReport(
            id=receipt, source="guest", category=reason, description=details or None
        )
        if kind == "post":
            await add_post(session, report, found)
        else:
            report.target_type = "guild"
            report.target_ref = f"{found['guild_id']}@{found['guild_domain']}"
            path = (
                forum_path(found["guild_slug"], found["slug"])
                if kind == "forum"
                else guild_path(found["slug"])
            )
            report.evidence = {
                "public_url": page.base + path,
                "name": found["name"],
                "content": found["description"] or "",
            }
        if kind == "post":
            report.evidence["public_url"] = page.base + topic_path(
                found["guild_slug"], found["forum_slug"], found["id"]
            )
        # A worker with the evidence keys finishes the rest within a minute.
        report.evidence["intake_pending"] = True
        session.add(report)
        await session.commit()
    log.info("guest_report_received", report_id=receipt)
    body = Markup(
        '<h1>{}</h1><p role="status">{}</p><p>{}</p>'
        '<p class="actions"><a class="button" href="/">{}</a></p>'
    ).format(
        page.t("report_done"),
        page.t("report_receipt", receipt=receipt),
        page.t("report_intro"),
        page.t("home"),
    )
    return document(page, page.t("report_done"), body)


async def add_post(session: AsyncSession, report: AbuseReport, found: dict[str, Any]) -> None:
    message = await session.get(Message, (found["message_id"], found["message_domain"]))
    if message is None:
        raise PublicError(410)
    attachments = list(
        await session.scalars(
            select(Attachment)
            .where(
                Attachment.message_id == message.id,
                Attachment.message_domain == message.origin_domain,
                Attachment.purpose == "attachment",
                Attachment.deleted_at.is_(None),
            )
            .order_by(Attachment.created_at, Attachment.origin_domain, Attachment.id)
        )
    )
    report.target_type = "message"
    report.target_ref = report.message_ref = f"{message.id}@{message.origin_domain}"
    report.evidence, report.encryption_mode = report_message_evidence(
        message,
        disclosed_content=None,
        disclosure_acknowledged=False,
        attachments=attachments,
    )


def expired(page: Page) -> Response:
    body = Markup(
        '<h1>{}</h1><p>{}</p><p class="actions"><a class="button" href="/discover">{}</a></p>'
    )
    return document(
        page,
        page.t("report_title"),
        body.format(page.t("report_title"), page.t("report_expired"), page.t("discover")),
        status=403,
    )
