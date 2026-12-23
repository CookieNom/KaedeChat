"""Private PhotoDNA service. No database, object store or federation credentials."""

from __future__ import annotations

import asyncio
import hashlib
import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import asdict

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from pydantic import Field, SecretStr, model_validator
from redis.asyncio import Redis

from app.core.settings import PhotoDNASettings
from app.media.photodna import (
    PhotoDNAAnimationDeferred,
    PhotoDNAError,
    PhotoDNAInputRejected,
    PhotoDNARateLimited,
    scan_image,
)
from app.media.photodna_sdk import validate_sdk_installation


class ScannerSettings(PhotoDNASettings):
    dragonfly_url: SecretStr
    media_max_attachment_bytes: int = Field(default=15 * 1024 * 1024, ge=1)

    @model_validator(mode="after")
    def require_provider(self) -> ScannerSettings:
        if (
            not self.photodna_enabled
            or self.photodna_scanner_url
            or not self.photodna_scanner_token
            or not self.photodna_sdk_root
            or not self.photodna_subscription_key
            or self.photodna_subscription_key.get_secret_value()
            .lower()
            .startswith(("replace", "change-me"))
        ):
            raise ValueError(
                "dedicated scanner requires a token, provider credentials and local SDK"
            )
        return self


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings = ScannerSettings(_env_file=None)
    if not settings.photodna_sdk_root:
        raise ValueError("missing scanner SDK")
    validate_sdk_installation(settings.photodna_sdk_root)
    async with Redis.from_url(settings.dragonfly_url.get_secret_value()) as redis:
        await redis.ping()
        app.state.settings = settings
        app.state.redis = redis
        app.state.slots = asyncio.Semaphore(
            settings.photodna_fast_concurrency + settings.photodna_animation_concurrency
        )
        yield


app = FastAPI(lifespan=lifespan, openapi_url=None, docs_url=None, redoc_url=None)


@app.get("/ready")
async def ready(request: Request) -> Response:
    await request.app.state.redis.ping()
    return Response(status_code=204)


@app.post("/scan")
async def scan(request: Request) -> Response:
    settings: ScannerSettings = request.app.state.settings
    token = settings.photodna_scanner_token
    supplied = request.headers.get("authorization", "")
    if (
        not token
        or not supplied.isascii()
        or not secrets.compare_digest(supplied, "Bearer " + token.get_secret_value())
    ):
        raise HTTPException(status_code=401)
    user = request.headers.get("x-scan-user")
    lane = request.headers.get("x-scan-animation")
    if lane not in {"allow", "defer"} or (user and (not user.isascii() or len(user) > 300)):
        raise HTTPException(status_code=400)
    async with request.app.state.slots:
        data = bytearray()
        async with asyncio.timeout(30):
            async for chunk in request.stream():
                if len(data) + len(chunk) > settings.media_max_attachment_bytes:
                    raise HTTPException(status_code=413)
                data.extend(chunk)
        if not data:
            raise HTTPException(status_code=400)
        digest = hashlib.sha256(data).hexdigest()
        result: dict[str, object] = {"digest": digest}
        try:
            finding = await scan_image(
                bytes(data),
                settings,
                redis=request.app.state.redis,
                user_key=user,
                allow_slow_animation=lane == "allow",
            )
        except PhotoDNAAnimationDeferred:
            result["status"] = "deferred"
        except PhotoDNAInputRejected:
            result["status"] = "rejected"
        except PhotoDNARateLimited as exc:
            result.update(status="rate_limited", retry_after=exc.retry_after_seconds)
        except PhotoDNAError:
            return Response(status_code=503)
        else:
            result["status"] = "clean" if finding is None else "match"
            if finding is not None:
                result["finding"] = asdict(finding)
        return JSONResponse(result, headers={"Cache-Control": "no-store"})
