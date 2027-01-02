from __future__ import annotations

import asyncio
import re
import secrets
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager

import structlog
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, PlainTextResponse
from sqlalchemy import text
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.api.admin import router as admin_router
from app.api.admin_portal import federation_router as report_federation_router
from app.api.admin_portal import router as admin_portal_router
from app.api.application_assets import router as application_assets_router
from app.api.application_directory import (
    federation_router as application_directory_federation_router,
)
from app.api.application_directory import router as application_directory_router
from app.api.application_management_federation import (
    router as application_management_federation_router,
)
from app.api.applications import federation_router as bot_install_federation_router
from app.api.applications import router as applications_router
from app.api.auth import router as auth_router
from app.api.automod import router as automod_router
from app.api.bot_control import router as bot_control_router
from app.api.bot_dm_federation import router as bot_dm_federation_router
from app.api.bot_e2ee import router as bot_e2ee_router
from app.api.bot_federation import router as bot_federation_router
from app.api.bot_gateway import router as bot_gateway_router
from app.api.bot_voice import router as bot_voice_router
from app.api.bots import router as bots_router
from app.api.bulk_moderation import router as bulk_moderation_router
from app.api.calls import router as calls_router
from app.api.channels import router as channels_router
from app.api.developer_management_federation import (
    router as developer_management_federation_router,
)
from app.api.dms import router as dms_router
from app.api.e2ee import router as e2ee_router
from app.api.expressions import federation_router as expression_federation_router
from app.api.expressions import router as expressions_router
from app.api.federation import router as federation_router
from app.api.gifs import router as gifs_router
from app.api.guild_lifecycle import router as guild_lifecycle_router
from app.api.guild_management_federation import router as guild_management_federation_router
from app.api.guilds import router as guilds_router
from app.api.interactions import federation_router as interaction_federation_router
from app.api.interactions import router as interactions_router
from app.api.invites import router as invites_router
from app.api.link_previews import router as link_previews_router
from app.api.management import router as management_router
from app.api.media import router as media_router
from app.api.mobile_links import router as mobile_links_router
from app.api.moderation import federation_router as audit_log_federation_router
from app.api.moderation import router as moderation_router
from app.api.onboarding import router as onboarding_router
from app.api.public_config import router as public_config_router
from app.api.push import relay_router as push_relay_router
from app.api.push import router as push_router
from app.api.relationships import router as relationships_router
from app.api.rtc import router as rtc_router
from app.api.scheduled_events import router as scheduled_events_router
from app.api.search import router as search_router
from app.api.soundboard import federation_router as soundboard_federation_router
from app.api.soundboard import human_router as human_soundboard_router
from app.api.soundboard import router as soundboard_router
from app.api.stage_instances import bot_router as bot_stage_instances_router
from app.api.stage_instances import router as stage_instances_router
from app.api.support import router as support_router
from app.api.threads import bot_router as bot_threads_router
from app.api.threads import federation_router as thread_federation_router
from app.api.threads import router as threads_router
from app.api.tracker import bot_router as bot_tracker_router
from app.api.tracker import router as tracker_router
from app.api.users import router as users_router
from app.api.vendor import router as vendor_router
from app.api.voice import router as voice_router
from app.api.webhook_e2ee import router as webhook_e2ee_router
from app.api.webhooks import router as webhooks_router
from app.core.capacity import watch_scratch
from app.core.errors import (
    API_ERROR_RESPONSES,
    apply_response_cache_policy,
    error_response,
    http_exception_response,
    request_trace_id,
    validation_exception_response,
)
from app.core.json_limits import federation_request_allows_floats, strict_json_loads
from app.core.logging import configure_logging
from app.core.metrics import dependency_metrics, render_metrics
from app.core.settings import get_settings
from app.core.snowflake import SnowflakeGenerator, WorkerLease
from app.core.telemetry import Telemetry
from app.core.transport import broker_client
from app.db.schema_compatibility import assert_schema_compatible
from app.db.session import create_engine_and_sessionmaker
from app.federation.delivery import FederationOutboxCapacityExceeded
from app.federation.identity_storage import FederationIdentityQuotaExceeded
from app.federation.network import FederationInstanceQuotaExceeded
from app.federation.security import bounded_request_body
from app.public.admin_api import router as public_pages_admin_router
from app.public.api import router as public_pages_router
from app.safety.api import router as safety_router
from app.safety.client_api import router as safety_client_router
from app.safety.media_access import router as safety_media_router
from app.vendor import extensions
from app.voice.background import voice_coordinator
from app.voice.rtc import configure_rtc_sessions
from app.voice.rtc_webhooks import webhook_worker

settings = get_settings()
configure_logging(settings.log_level)
log = structlog.get_logger()
TRACE_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    engine, sessionmaker = create_engine_and_sessionmaker(
        settings.database_url.get_secret_value(),
        pool_size=settings.api_db_pool_size,
        max_overflow=settings.api_db_max_overflow,
    )
    redis = broker_client(settings.dragonfly_url.get_secret_value(), decode_responses=True)
    snowflake: SnowflakeGenerator | None = None
    voice_task: asyncio.Task[None] | None = None
    webhook_task: asyncio.Task[None] | None = None
    background_tasks: list[asyncio.Task[None]] = []
    app.state.telemetry = None
    try:
        await assert_schema_compatible(engine)
        snowflake = SnowflakeGenerator(await WorkerLease.acquire_with_retry(redis))
        snowflake.start_heartbeat()
        app.state.engine = engine
        app.state.sessionmaker = sessionmaker
        configure_rtc_sessions(sessionmaker)
        app.state.redis = redis
        app.state.snowflake = snowflake
        webhook_task = asyncio.create_task(
            webhook_worker(sessionmaker, redis, settings),
            name="rtc-webhooks",
        )
        if settings.capacity_protection_enabled:
            background_tasks.append(asyncio.create_task(watch_scratch(), name="api-scratch"))
        if settings.voice_enabled:
            voice_task = asyncio.create_task(
                voice_coordinator(redis, sessionmaker, settings),
                name="voice-coordinator",
            )
        for key, extension in extensions.items():
            if extension.worker is not None:
                background_tasks.append(
                    asyncio.create_task(
                        extension.worker(sessionmaker, settings.domain), name=f"vendor-{key}"
                    )
                )
        if settings.request_logs_enabled or settings.otlp_traces_endpoint:
            telemetry = Telemetry(settings.request_logs_enabled, settings.otlp_traces_endpoint)
            app.state.telemetry = telemetry
            background_tasks.append(asyncio.create_task(telemetry.run(redis), name="api-telemetry"))
        log.info("service_started", service="api", domain=settings.domain)
        yield
    finally:
        app.state.telemetry = None
        for task in background_tasks:
            task.cancel()
        await asyncio.gather(*background_tasks, return_exceptions=True)
        if webhook_task is not None:
            webhook_task.cancel()
            await asyncio.gather(webhook_task, return_exceptions=True)
        if voice_task is not None:
            voice_task.cancel()
            await asyncio.gather(voice_task, return_exceptions=True)
        if snowflake is not None:
            await snowflake.close()
        await redis.aclose()
        configure_rtc_sessions(None)
        await engine.dispose()
        log.info("service_stopped", service="api")


app = FastAPI(
    title="Kaede Chat API",
    version="0.1.0",
    default_response_class=JSONResponse,
    responses=API_ERROR_RESPONSES,
    lifespan=lifespan,
)
app.include_router(auth_router)
app.include_router(public_config_router)
app.include_router(support_router)
app.include_router(automod_router)
app.include_router(admin_router)
app.include_router(vendor_router)
app.include_router(admin_portal_router)
app.include_router(public_pages_router)
app.include_router(public_pages_admin_router)
app.include_router(safety_router)
app.include_router(safety_client_router)
app.include_router(safety_media_router)

app.include_router(rtc_router)
app.include_router(report_federation_router)
app.include_router(applications_router)
app.include_router(application_directory_router)
app.include_router(application_directory_federation_router)
app.include_router(application_assets_router)
app.include_router(application_management_federation_router)
app.include_router(developer_management_federation_router)
app.include_router(bot_install_federation_router)
app.include_router(bots_router)
app.include_router(bot_control_router)
app.include_router(bot_dm_federation_router)
app.include_router(bot_e2ee_router)
app.include_router(bot_federation_router)
app.include_router(bot_gateway_router)
app.include_router(bot_voice_router)
app.include_router(bulk_moderation_router)
app.include_router(human_soundboard_router)
app.include_router(soundboard_router)
app.include_router(soundboard_federation_router)
app.include_router(stage_instances_router)
app.include_router(bot_stage_instances_router)
app.include_router(guild_management_federation_router)
app.include_router(federation_router)
app.include_router(users_router)
app.include_router(voice_router)
app.include_router(guilds_router)
app.include_router(gifs_router)
app.include_router(guild_lifecycle_router)
app.include_router(channels_router)
app.include_router(threads_router)
app.include_router(bot_threads_router)
app.include_router(tracker_router)
app.include_router(bot_tracker_router)
app.include_router(thread_federation_router)
app.include_router(calls_router)
app.include_router(dms_router)
app.include_router(e2ee_router)
app.include_router(expressions_router)
app.include_router(expression_federation_router)
app.include_router(invites_router)
app.include_router(interactions_router)
app.include_router(interaction_federation_router)
app.include_router(link_previews_router)
app.include_router(management_router)
app.include_router(media_router)
app.include_router(mobile_links_router)
app.include_router(moderation_router)
app.include_router(audit_log_federation_router)
app.include_router(push_router)
app.include_router(push_relay_router)
app.include_router(relationships_router)
app.include_router(search_router)
app.include_router(scheduled_events_router)
app.include_router(onboarding_router)
app.include_router(webhooks_router)
app.include_router(webhook_e2ee_router)


@app.exception_handler(StarletteHTTPException)
async def handle_http_exception(request: Request, exc: StarletteHTTPException) -> JSONResponse:
    return http_exception_response(request, exc)


@app.exception_handler(RequestValidationError)
async def handle_validation_exception(
    request: Request, exc: RequestValidationError
) -> JSONResponse:
    return validation_exception_response(request, exc)


@app.exception_handler(FederationIdentityQuotaExceeded)
@app.exception_handler(FederationInstanceQuotaExceeded)
@app.exception_handler(FederationOutboxCapacityExceeded)
async def handle_federation_capacity_exception(
    request: Request,
    exc: (
        FederationIdentityQuotaExceeded
        | FederationInstanceQuotaExceeded
        | FederationOutboxCapacityExceeded
    ),
) -> JSONResponse:
    return http_exception_response(
        request,
        HTTPException(
            status_code=507,
            detail=exc.detail(federation=request.url.path.startswith("/_kaede/")),
        ),
    )


@app.exception_handler(Exception)
async def handle_unexpected_exception(request: Request, exc: Exception) -> JSONResponse:
    log.exception(
        "unhandled_request_error", error_type=type(exc).__name__, trace_id=request_trace_id(request)
    )
    return error_response(
        request,
        status_code=500,
        code="INTERNAL_SERVER_ERROR",
        message=(
            "Kaede could not complete this request because of a server error. "
            "Try again; if it continues, provide the error reference to support."
        ),
    )


@app.middleware("http")
async def trace_request(
    request: Request, call_next: Callable[[Request], Awaitable[Response]]
) -> Response:
    started_at = time.monotonic()
    status_code = 500
    server_trace_id = secrets.token_hex(16)
    candidate = request.headers.get("X-Kaede-Trace-Id")
    trace_id = candidate if candidate and TRACE_ID_RE.fullmatch(candidate) else server_trace_id
    request.state.trace_id = trace_id
    structlog.contextvars.bind_contextvars(trace_id=trace_id)
    if trace_id != server_trace_id and getattr(request.app.state, "telemetry", None) is not None:
        structlog.contextvars.bind_contextvars(server_trace_id=server_trace_id)
    try:
        mutation = request.method in {
            "POST",
            "PUT",
            "PATCH",
            "DELETE",
        }
        is_federation = request.url.path.startswith("/_kaede/")
        is_api = request.url.path.startswith("/api/v1/")
        response: Response
        if mutation and (is_federation or is_api):
            try:
                body = await bounded_request_body(
                    request,
                    max_bytes=1024 * 1024 if is_federation else 2 * 1024 * 1024,
                    too_large_code=(
                        "KAED_FED_BATCH_TOO_LARGE" if is_federation else "REQUEST_BODY_TOO_LARGE"
                    ),
                )
                if is_federation and body:
                    request.state.federation_json = strict_json_loads(
                        body,
                        allow_floats=federation_request_allows_floats(request.url.path),
                    )
            except ValueError:
                response = error_response(
                    request,
                    status_code=400,
                    code="KAED_FED_INVALID_JSON",
                    message="The federated request is not valid, unambiguous JSON.",
                )
            except StarletteHTTPException as exc:
                response = http_exception_response(request, exc)
            else:
                response = await call_next(request)
        else:
            response = await call_next(request)
        status_code = response.status_code
        response.headers["X-Kaede-Trace-Id"] = trace_id
        apply_response_cache_policy(request.url.path, response)
        route = request.scope.get("route")
        route_template = getattr(route, "path", "unmatched")
        log.info(
            "request_completed",
            method=request.method,
            route=route_template,
            status_code=response.status_code,
            duration_ms=round((time.monotonic() - started_at) * 1000, 2),
        )
        return response
    finally:
        structlog.contextvars.clear_contextvars()
        telemetry = getattr(request.app.state, "telemetry", None)
        if telemetry is not None:
            template = getattr(request.scope.get("route"), "path", "unmatched")
            telemetry.record(
                request.method,
                template,
                status_code,
                time.monotonic() - started_at,
                server_trace_id=server_trace_id,
            )


@app.get("/health/live", include_in_schema=False)
async def live() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/health/ready", include_in_schema=False)
async def ready(request: Request) -> JSONResponse:
    try:
        async with request.app.state.engine.connect() as connection:
            await connection.execute(text("SELECT 1"))
        await request.app.state.snowflake.assert_ready()
    except Exception:
        log.exception("readiness_failed")
        return error_response(
            request,
            status_code=503,
            code="SERVICE_NOT_READY",
            message="Kaede is still starting or one of its required services is unavailable.",
        )
    return JSONResponse({"status": "ready"})


@app.get("/metrics/dependencies", include_in_schema=False)
async def dependencies(request: Request) -> PlainTextResponse:
    if not settings.metrics_enabled:
        return PlainTextResponse("Metrics are disabled on this server.\n", status_code=404)
    return PlainTextResponse(
        await dependency_metrics(request.app.state.redis, request.app.state.engine),
        media_type="text/plain; version=0.0.4",
    )


@app.get("/metrics", include_in_schema=False)
async def metrics(request: Request) -> PlainTextResponse:
    if not settings.metrics_enabled:
        return PlainTextResponse("Metrics are disabled on this server.\n", status_code=404)
    telemetry = getattr(request.app.state, "telemetry", None)
    data = await render_metrics(request.app.state.redis, request.app.state.sessionmaker)
    return PlainTextResponse(
        data + (await telemetry.metrics(request.app.state.redis) if telemetry else ""),
        media_type="text/plain; version=0.0.4",
    )
