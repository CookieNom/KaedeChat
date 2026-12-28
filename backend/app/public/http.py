"""Shared response, form and session handling for the signed-out app."""

from __future__ import annotations

import hashlib
import hmac
import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlsplit

from fastapi import Request
from fastapi.responses import HTMLResponse, Response
from markupsafe import Markup
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.settings import Settings, get_settings
from app.public import text as words
from app.public.models import PublicSite

FOLDER = Path(__file__).parent
FONT = (FOLDER / "fonts/bricolage-grotesque.woff2").read_bytes()
FONT_PATH = f"/discover/font-{hashlib.sha256(FONT).hexdigest()[:12]}.woff2"
CSS = (FOLDER / "style.css").read_text(encoding="utf-8").replace("FONT_PATH", FONT_PATH)
CSS_PATH = f"/discover/style-{hashlib.sha256(CSS.encode()).hexdigest()[:12]}.css"
CHALLENGE = "https://challenges.cloudflare.com"
CSRF_COOKIE = "kaede_public_form"
SHOPPING_COOKIE = "kaede_public_shopping"
MAX_FORM = 32 * 1024
SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
    "Cross-Origin-Opener-Policy": "same-origin",
}


def csp(*, challenge: bool = False) -> str:
    policy = (
        "default-src 'none'; style-src 'self'; font-src 'self'; img-src 'self'; media-src 'self'; "
        "form-action 'self'; base-uri 'none'; frame-ancestors 'none'"
    )
    if challenge:
        policy += f"; script-src {CHALLENGE}; frame-src {CHALLENGE}; connect-src {CHALLENGE}"
    return policy


class PublicError(Exception):
    """Ends a page with a generic message. Never carries private details."""

    def __init__(self, status: int) -> None:
        self.status = status


class Page:
    """What every page needs: settings, language and the visitor's own choices."""

    def __init__(self, request: Request) -> None:
        self.request = request
        self.settings: Settings = get_settings()
        self.language = words.pick_language(request.headers.get("Accept-Language"))
        self.strings = words.JA if self.language == "ja" else words.EN
        self.base = self.settings.app_url.rstrip("/")
        self.host = self.settings.domain

    def t(self, key: str, **values: Any) -> str:
        return self.strings[key].format(**values) if values else self.strings[key]

    @property
    def signal(self) -> bool:
        headers = self.request.headers
        return headers.get("Sec-GPC") == "1" or headers.get("DNT") == "1"

    @property
    def shopping_mode(self) -> str:
        """The visitor's choice. Privacy signals turn paid links off until they choose."""
        chosen = self.request.cookies.get(SHOPPING_COOKIE)
        if chosen in {"disabled", "privacy", "extended"}:
            return chosen
        return "disabled" if self.signal else "privacy"


@asynccontextmanager
async def database(request: Request) -> AsyncIterator[AsyncSession]:
    async with request.app.state.sessionmaker() as session:
        # Anonymous traffic must never tie up the database that chat relies on.
        await session.execute(text("SET LOCAL statement_timeout = '5s'"))
        yield session


async def open_site(session: AsyncSession) -> PublicSite:
    site = await session.get(PublicSite, 1)
    if site is None or not site.enabled:
        raise PublicError(404)
    return site


def document(
    page: Page,
    title: str,
    body: Markup,
    *,
    path: str | None = None,
    description: str | None = None,
    image: str | None = None,
    index: bool = False,
    status: int = 200,
    challenge: bool = False,
    report: str = "/discover/report",
    article: bool = False,
    wide: bool = False,
) -> HTMLResponse:
    head = [Markup("<title>{}</title>").format(f"{title} · {page.host}")]
    if path is not None:
        url = page.base + path
        head.append(Markup('<link rel="canonical" href="{}">').format(url))
        properties = {
            "og:title": title,
            "og:type": "article" if article else "website",
            "og:url": url,
            "og:site_name": page.host,
        }
        if description:
            head.append(Markup('<meta name="description" content="{}">').format(description))
            properties["og:description"] = description
        if image:
            properties["og:image"] = page.base + image
        head += [
            Markup('<meta property="{}" content="{}">').format(name, value)
            for name, value in properties.items()
        ]
    if not index:
        head.append(Markup('<meta name="robots" content="noindex">'))
    if challenge:
        head.append(
            Markup('<script src="{}/turnstile/v0/api.js" async defer></script>').format(CHALLENGE)
        )
    contact = page.settings.legal_contact_email
    links = [("/", page.t("home"))]
    if contact is not None:
        links += [("/terms", page.t("terms")), ("/privacy", page.t("privacy"))]
        links.append((f"mailto:{contact}", page.t("contact")))
    links += [("/discover/preferences", page.t("shopping")), (report, page.t("report"))]
    # Without this, the site's no-referrer policy makes browsers send "Origin: null"
    # with forms. Links set their own stricter policy.
    html = Markup(
        '<!doctype html><html lang="{language}"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        '<meta name="referrer" content="same-origin">'
        '<link rel="icon" href="/favicon.ico"><link rel="stylesheet" href="{css}">{head}</head>'
        '<body><a class="skip" href="#main">{skip}</a><header class="top"><div class="wrap">'
        '<a class="brand" href="/" aria-label="{host}">'
        '<span class="mark" aria-hidden="true">K</span>'
        '<span class="host">{host}</span></a><a href="/discover">{discover}</a>'
        '<a class="push signin" href="/login" rel="nofollow">{sign_in}</a>'
        '<a class="button" href="/register" rel="nofollow">{create_account}</a></div></header>'
        '<main id="main" class="wrap"><div{width}>{body}</div></main>'
        '<footer><div class="wrap"><nav aria-label="{host}">{links}</nav>'
        '<p class="soft">{rights}</p></div></footer></body></html>'
    ).format(
        language=page.language,
        css=CSS_PATH,
        head=Markup("").join(head),
        skip=page.t("skip"),
        host=page.host,
        discover=page.t("discover_short"),
        sign_in=page.t("sign_in"),
        create_account=page.t("create_account"),
        width="" if wide else Markup(' class="read"'),
        body=body,
        links=Markup("").join(
            Markup('<a href="{}" rel="nofollow">{}</a>').format(href, label)
            for href, label in links
        ),
        rights=page.t("copyright_note"),
    )
    headers = {
        **SECURITY_HEADERS,
        "Cache-Control": "no-store",
        "Content-Security-Policy": csp(challenge=challenge),
        "Content-Language": page.language,
    }
    if not index:
        headers["X-Robots-Tag"] = "noindex"
    return HTMLResponse(str(html), status_code=status, headers=headers)


def error_page(request: Request, status: int) -> Response:
    page = Page(request)
    key = {404: "missing", 410: "gone"}.get(status, "busy")
    body = Markup('<h1>{}</h1><p>{}</p><p class="actions"><a class="button" href="/">{}</a></p>')
    response = document(
        page,
        page.t(f"{key}_title"),
        body.format(page.t(f"{key}_title"), page.t(key), page.t("home")),
        status=status,
    )
    if status == 503:
        response.headers["Retry-After"] = "5"
    return response


def _token(settings: Settings, nonce: str) -> str:
    key = settings.secret_key.get_secret_value().encode()
    return hmac.new(key, f"public-form:{nonce}".encode(), hashlib.sha256).hexdigest()


def set_cookie(page: Page, response: Response, name: str, value: str, age: int) -> None:
    response.set_cookie(
        name,
        value,
        max_age=age,
        path="/",
        secure=urlsplit(page.base).scheme == "https",
        httponly=True,
        samesite="lax",
    )


def form_nonce(page: Page) -> tuple[str, Markup]:
    """Bind a form to this browser. Returns the cookie value and the hidden field."""
    nonce = page.request.cookies.get(CSRF_COOKIE, "")
    if len(nonce) != 43 or not nonce.replace("-", "").replace("_", "").isalnum():
        nonce = secrets.token_urlsafe(32)
    field = Markup('<input type="hidden" name="form" value="{}">').format(
        _token(page.settings, nonce)
    )
    return nonce, field


async def read_form(page: Page) -> dict[str, str] | None:
    """Return submitted fields, or None unless this site's own form sent them."""
    request = page.request
    site = request.headers.get("Sec-Fetch-Site")
    if request.headers.get("Origin") != page.base and site != "same-origin":
        return None
    if request.headers.get("Content-Type", "").split(";")[0].strip().lower() != (
        "application/x-www-form-urlencoded"
    ):
        return None
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_FORM:
            raise PublicError(413)
    try:
        fields = dict(parse_qsl(body.decode("ascii"), keep_blank_values=True, max_num_fields=30))
    except ValueError:
        return None
    nonce = request.cookies.get(CSRF_COOKIE, "")
    if not nonce or not hmac.compare_digest(
        fields.get("form", "").encode(), _token(page.settings, nonce).encode()
    ):
        return None
    return fields
