"""Digest-bound verdicts from the private, authenticated scanner."""

import hashlib
import json

import httpx
from pydantic import TypeAdapter

from app.core.settings import PhotoDNASettings
from app.media.photodna import (
    MAX_RESPONSE_BYTES,
    PhotoDNAAnimationDeferred,
    PhotoDNAFinding,
    PhotoDNAInputRejected,
    PhotoDNARateLimited,
    PhotoDNAUnavailable,
)

_FINDING = TypeAdapter(PhotoDNAFinding)


async def remote_scan(
    data: bytes,
    settings: PhotoDNASettings,
    *,
    user_key: str | None,
    allow_slow_animation: bool,
) -> PhotoDNAFinding | None:
    token = settings.photodna_scanner_token
    if not token or not settings.photodna_scanner_url:
        raise PhotoDNAUnavailable("scanner authentication unavailable")
    headers = {
        "Authorization": "Bearer " + token.get_secret_value(),
        "X-Scan-Animation": "allow" if allow_slow_animation else "defer",
        "Content-Type": "application/octet-stream",
    }
    if user_key:
        headers["X-Scan-User"] = user_key
    timeout = settings.photodna_hash_timeout_seconds + settings.photodna_match_timeout_seconds + 15
    try:
        async with (
            httpx.AsyncClient(
                trust_env=False, follow_redirects=False, timeout=httpx.Timeout(timeout, connect=5)
            ) as client,
            client.stream(
                "POST", settings.photodna_scanner_url + "/scan", content=data, headers=headers
            ) as response,
        ):
            if response.status_code != 200:
                raise PhotoDNAUnavailable("scanner did not return a verdict")
            payload = bytearray()
            async for chunk in response.aiter_bytes():
                if len(payload) + len(chunk) > MAX_RESPONSE_BYTES:
                    raise PhotoDNAUnavailable("oversized scanner verdict")
                payload.extend(chunk)
        result = json.loads(payload)
        if not isinstance(result, dict) or result.get("digest") != hashlib.sha256(data).hexdigest():
            raise PhotoDNAUnavailable("scanner verdict does not match the requested file")
        status = result.get("status")
        if status == "clean" and set(result) == {"status", "digest"}:
            return None
        if status == "match":
            finding = _FINDING.validate_json(json.dumps(result.get("finding")), strict=True)
            if finding.flags and finding.tracking_id:
                return finding
        if status == "rejected":
            raise PhotoDNAInputRejected("scanner could not verify this image")
        if status == "deferred" and not allow_slow_animation:
            raise PhotoDNAAnimationDeferred
        delay = result.get("retry_after")
        if status == "rate_limited" and type(delay) is int and 0 < delay <= 86400:
            raise PhotoDNARateLimited("scanner capacity reached", retry_after_seconds=delay)
    except (httpx.HTTPError, ValueError) as exc:
        if isinstance(exc, PhotoDNAInputRejected):
            raise
        raise PhotoDNAUnavailable("scanner response unavailable") from None
    raise PhotoDNAUnavailable("invalid scanner verdict")
