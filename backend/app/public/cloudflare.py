"""Clear withdrawn media from Cloudflare."""

from __future__ import annotations

from collections.abc import Sequence

import httpx

from app.core.settings import Settings

# Cloudflare accepts up to 30 prefixes in one request on every plan.
BATCH = 30


class PurgeFailed(Exception):
    """Carries a short code that is safe to show staff."""


def cdn_configured(settings: Settings) -> bool:
    return bool(settings.cloudflare_zone_id and settings.cloudflare_purge_token)


async def purge_prefixes(
    settings: Settings, paths: Sequence[str], *, client: httpx.AsyncClient | None = None
) -> None:
    if not settings.cloudflare_zone_id or settings.cloudflare_purge_token is None:
        raise PurgeFailed("not_configured")
    if client is None:
        async with httpx.AsyncClient(timeout=15, trust_env=False) as owned:
            return await purge_prefixes(settings, paths, client=owned)
    try:
        response = await client.post(
            f"https://api.cloudflare.com/client/v4/zones/{settings.cloudflare_zone_id}/purge_cache",
            headers={
                "Authorization": f"Bearer {settings.cloudflare_purge_token.get_secret_value()}"
            },
            json={"prefixes": [f"{settings.domain}{path}" for path in paths]},
        )
        accepted = response.status_code == 200 and response.json().get("success") is True
    except (httpx.HTTPError, ValueError, AttributeError) as exc:
        raise PurgeFailed("unreachable") from exc
    if not accepted:
        raise PurgeFailed(f"http_{response.status_code}")
