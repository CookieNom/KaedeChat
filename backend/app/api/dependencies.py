from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, cast

from fastapi import Depends, HTTPException, Request, status
from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.account_status import account_is_banned, account_is_temporarily_suspended
from app.auth.tokens import AccessGrant, AccessTokenStore
from app.core.settings import Settings, get_settings
from app.core.snowflake import SnowflakeGenerator
from app.core.types import EntityRef
from app.db.models import Session as AuthSession
from app.db.models import User

if TYPE_CHECKING:
    from app.federation.guild_management import GuildManagementOperation, GuildManagementResult


async def get_session(request: Request) -> AsyncIterator[AsyncSession]:
    async with request.app.state.sessionmaker() as session:
        try:
            yield session
        finally:
            # Audit/integration dispatches are projections of already-committed
            # SQL state. Draining in dependency teardown keeps them strictly
            # post-commit without coupling every mutation route to gateway I/O.
            from app.chat.postcommit import publish_committed_dispatches

            await publish_committed_dispatches(session, request.app.state.redis)


def get_redis(request: Request) -> Redis:
    return cast(Redis, request.app.state.redis)


def get_snowflake(request: Request) -> SnowflakeGenerator:
    return cast(SnowflakeGenerator, request.app.state.snowflake)


@dataclass(frozen=True, slots=True)
class AuthenticatedUser:
    user: User
    grant: AccessGrant
    access_token: str
    cookie_authenticated: bool


def federated_authenticated_user(user: object) -> AuthenticatedUser:
    """Adapt an already authenticated signed-RPC actor for local services."""

    return AuthenticatedUser(
        user=cast(User, user),
        grant=cast(AccessGrant, None),
        access_token="",
        cookie_authenticated=False,
    )


def unauthorized() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail={"code": "AUTHENTICATION_REQUIRED", "message": "Authentication required"},
    )


def suspension_blocks_request(request: Request) -> bool:
    """Keep suspended accounts readable and able to secure/report their account."""

    if request.method not in {"POST", "PUT", "PATCH"}:
        return False
    path = request.url.path
    if path.startswith("/api/v1/auth/"):
        return False
    return not (
        path == "/api/v1/reports"
        or path
        in {
            "/api/v1/safety/content-status",
            "/api/v1/safety/cache-sync",
            "/api/v1/media/cache-access",
        }
        or (path.startswith("/api/v1/reports/") and path.endswith("/attachment-evidence"))
    )


async def require_user(
    request: Request,
    session: AsyncSession = Depends(get_session),
    redis: Redis = Depends(get_redis),
    settings: Settings = Depends(get_settings),
) -> AuthenticatedUser:
    authorization = request.headers.get("Authorization", "")
    cookie_token = request.cookies.get("kc_access")
    bearer_token: str | None = None
    if authorization.lower().startswith("bearer "):
        bearer_token = authorization[7:]
        # An explicitly supplied, malformed bearer credential must never fall
        # through to an ambient cookie while also disabling the cookie CSRF
        # branch.
        if not bearer_token:
            raise unauthorized()
    token = bearer_token if bearer_token is not None else cookie_token
    if token is None:
        raise unauthorized()
    grant = await AccessTokenStore(redis, settings.access_token_ttl_seconds).get(token)
    if grant is None:
        raise unauthorized()
    now = datetime.now(UTC)
    user = await session.scalar(
        select(User)
        .join(AuthSession, AuthSession.id == grant.session_id)
        .where(
            User.id == grant.user_id,
            User.origin_domain == grant.user_domain,
            AuthSession.user_id == grant.user_id,
            AuthSession.user_domain == grant.user_domain,
            AuthSession.revoked_at.is_(None),
            AuthSession.expires_at > now,
            AuthSession.absolute_expires_at > now,
        )
    )
    if user is None or user.account_type == "system" or account_is_banned(user):
        raise unauthorized()
    cookie_authenticated = bearer_token is None and cookie_token is not None
    if (
        cookie_authenticated
        and request.method not in {"GET", "HEAD", "OPTIONS"}
        and request.headers.get("X-Kaede-Client") != "web"
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"code": "CSRF_GUARD", "message": "Missing web client header"},
        )
    suspended_until = user.suspended_until
    if (
        suspension_blocks_request(request)
        and suspended_until is not None
        and account_is_temporarily_suspended(user, now=now)
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "ACCOUNT_SUSPENDED",
                "message": (
                    "This account is temporarily suspended from creating or changing content"
                ),
                "suspended_until": suspended_until.isoformat(),
            },
        )
    return AuthenticatedUser(user, grant, token, cookie_authenticated)


async def optional_user(
    request: Request,
    session: AsyncSession = Depends(get_session),
    redis: Redis = Depends(get_redis),
    settings: Settings = Depends(get_settings),
) -> AuthenticatedUser | None:
    """Authenticate a request when it supplied credentials, otherwise stay anonymous."""

    if not request.headers.get("Authorization") and request.cookies.get("kc_access") is None:
        return None
    # Invalid explicit credentials remain an authentication error. Treating
    # them as anonymous could leak whether a targeted invite exists.
    return await require_user(request, session, redis, settings)


async def proxy_authenticated_guild_management(
    session: AsyncSession,
    settings: Settings,
    guild_ref: EntityRef,
    auth: AuthenticatedUser,
    operation: GuildManagementOperation,
    payload: dict[str, Any],
) -> tuple[bool, GuildManagementResult | None]:
    """Adapt a human request to the shared guild authority transport."""
    from app.federation.guild_management import proxy_remote_guild_management

    result = await proxy_remote_guild_management(
        session, settings, guild_ref, auth.user, operation, payload
    )
    return result is not None, result
