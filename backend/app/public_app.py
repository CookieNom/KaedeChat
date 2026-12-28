"""Signed-out pages, media and reports, kept apart from the chat API."""

from __future__ import annotations

import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import structlog
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response
from redis.asyncio import Redis
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.exc import TimeoutError as PoolTimeout
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.errors import error_response, http_exception_response
from app.core.logging import configure_logging
from app.core.settings import get_settings
from app.core.snowflake import SnowflakeGenerator, WorkerLease
from app.db.schema_compatibility import assert_schema_compatible
from app.db.session import create_engine_and_sessionmaker
from app.public.http import SECURITY_HEADERS, PublicError, error_page
from app.public.media import Slots
from app.public.media import router as media_router
from app.public.pages import router as pages_router
from app.public.reports import router as reports_router

settings = get_settings()
configure_logging(settings.log_level)
log = structlog.get_logger()


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    engine, sessionmaker = create_engine_and_sessionmaker(
        settings.database_url.get_secret_value(),
        pool_size=settings.api_db_pool_size,
        max_overflow=settings.api_db_max_overflow,
    )
    redis = Redis.from_url(settings.dragonfly_url.get_secret_value(), decode_responses=True)
    snowflake: SnowflakeGenerator | None = None
    try:
        await assert_schema_compatible(engine)
        # Report receipts need IDs. The generator keeps them unique across services.
        snowflake = SnowflakeGenerator(await WorkerLease.acquire_with_retry(redis))
        snowflake.start_heartbeat()
        app.state.engine, app.state.sessionmaker = engine, sessionmaker
        app.state.redis, app.state.snowflake = redis, snowflake
        app.state.media_slots = Slots(settings.public_media_max_streams)
        log.info("service_started", service="public", domain=settings.domain)
        yield
    finally:
        if snowflake is not None:
            await snowflake.close()
        await redis.aclose()
        await engine.dispose()
        log.info("service_stopped", service="public")


class Defaults:
    """Fill in safe headers and log each request, without buffering streamed bodies."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        if scope["method"] == "HEAD" and not scope["path"].startswith("/media/"):
            # The server drops the body, so link checkers get the headers of the real page.
            scope = {**scope, "method": "GET"}
        started, status = time.monotonic(), 0

        async def with_headers(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                headers = message.setdefault("headers", [])
                present = {bytes(name).lower() for name, _ in headers}
                defaults = {
                    **SECURITY_HEADERS,
                    "Cache-Control": "no-store",
                    "Content-Security-Policy": "default-src 'none'; frame-ancestors 'none'",
                }
                headers.extend(
                    (name.lower().encode(), value.encode())
                    for name, value in defaults.items()
                    if name.lower().encode() not in present
                )
            await send(message)

        try:
            await self.app(scope, receive, with_headers)
        finally:
            route = scope.get("route")
            log.info(
                "request_completed",
                method=scope["method"],
                route=getattr(route, "path", "unmatched"),
                status_code=status,
                duration_ms=round((time.monotonic() - started) * 1000, 2),
            )


app = FastAPI(title="Kaede public pages", openapi_url=None, lifespan=lifespan)
app.include_router(pages_router)
app.include_router(reports_router)
app.include_router(media_router)


def failure(request: Request, status: int) -> Response:
    path = request.url.path
    if path.startswith("/api/"):
        return http_exception_response(request, StarletteHTTPException(status))
    if path.startswith("/media/"):
        return Response(status_code=status)
    return error_page(request, status)


@app.exception_handler(PublicError)
async def handle_public_error(request: Request, exc: PublicError) -> Response:
    # Form posts live under /api but are read by people, so they get a page too.
    if request.method == "POST":
        return error_page(request, exc.status)
    return failure(request, exc.status)


@app.exception_handler(StarletteHTTPException)
async def handle_http_exception(request: Request, exc: StarletteHTTPException) -> Response:
    response = failure(request, exc.status_code)
    response.headers.update(exc.headers or {})
    return response


@app.exception_handler(DBAPIError)
@app.exception_handler(PoolTimeout)
async def handle_database_error(request: Request, exc: Exception) -> Response:
    log.warning("public_database_unavailable", error_type=type(exc).__name__)
    return failure(request, 503)


@app.exception_handler(Exception)
async def handle_unexpected_exception(request: Request, exc: Exception) -> Response:
    log.exception("unhandled_request_error", error_type=type(exc).__name__)
    return failure(request, 500)


@app.get("/health/live", include_in_schema=False)
async def live() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/health/ready", include_in_schema=False)
async def ready(request: Request) -> JSONResponse:
    try:
        async with request.app.state.engine.connect() as connection:
            await connection.execute(text("SELECT 1"))
        await request.app.state.redis.ping()
        if not request.app.state.snowflake.available:
            raise RuntimeError("snowflake worker lease is unavailable")
    except Exception:
        log.exception("readiness_failed")
        return error_response(
            request,
            status_code=503,
            code="SERVICE_NOT_READY",
            message="Kaede is still starting or one of its required services is unavailable.",
        )
    return JSONResponse({"status": "ready"})


app.add_middleware(Defaults)
