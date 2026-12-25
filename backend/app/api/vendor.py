from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, Literal, Self

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, StrictBool, model_validator
from redis.asyncio import Redis
from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.admin.audit import audit
from app.admin.auth import AdminPrincipal, require_admin
from app.api.dependencies import (
    AuthenticatedUser,
    get_redis,
    get_session,
    get_snowflake,
    require_user,
)
from app.core.snowflake import SnowflakeGenerator
from app.db.models import UserSettings, VendorConfiguration
from app.vendor import LinkRule, Platform, extensions

router = APIRouter(prefix="/api/v1")
Session = Annotated[AsyncSession, Depends(get_session)]
RedisClient = Annotated[Redis, Depends(get_redis)]
User = Annotated[AuthenticatedUser, Depends(require_user)]

# Hold a per-user prompt lease across devices so only one open device shows
# the prompt at a time. If dismissed without saving, another device
# (or the next session after the lease expires) will prompt again.
SHOPPING_PROMPT_LEASE_SECONDS = 86_400


def _shopping_prompt_key(user_domain: str, user_id: int) -> str:
    return f"vendor:shopping_prompt:{user_domain}:{user_id}"


async def require_vendor_admin(
    principal: Annotated[AdminPrincipal, Depends(require_admin)],
) -> AdminPrincipal:
    principal.require("extensions.manage")
    return principal


Admin = Annotated[AdminPrincipal, Depends(require_vendor_admin)]


class Records(BaseModel):
    version: int = Field(ge=0)
    records: list[dict[str, Any]] = Field(max_length=100)


@router.get("/administration/extensions")
async def panes(admin: Admin, session: Session) -> list[dict[str, Any]]:
    if not extensions:
        return []
    rows = {
        r.package: r
        for r in await session.scalars(
            select(VendorConfiguration).where(
                VendorConfiguration.domain == admin.user.origin_domain
            )
        )
    }
    return [
        dict(
            id=key,
            title=ext.title,
            description=ext.description,
            fields=ext.fields,
            actions=ext.actions,
            **(
                ext.editor(rows[key].records if key in rows else [])
                if ext.editor
                else {"records": rows[key].records if key in rows else []}
            ),
            version=rows[key].version if key in rows else 0,
        )
        for key, ext in extensions.items()
    ]


@router.put("/administration/extensions/{key}")
async def save_pane(
    key: str,
    body: Records,
    admin: Admin,
    session: Session,
    snowflake: Annotated[SnowflakeGenerator, Depends(get_snowflake)],
) -> dict[str, Any]:
    ext = extensions.get(key)
    if ext is None:
        raise HTTPException(404, "Extension unavailable")
    domain = admin.user.origin_domain
    try:
        if ext.merge:
            previous = await session.get(VendorConfiguration, (domain, key))
            if (previous.version if previous else 0) != body.version:
                raise HTTPException(409, {"code": "VENDOR_CONFIGURATION_STALE"})
            records = ext.merge(body.records, previous.records if previous else [])
        else:
            records = ext.validate(body.records)
    except ValueError as error:
        raise HTTPException(
            422, {"code": "VENDOR_CONFIGURATION_INVALID", "reason": str(error)}
        ) from error
    if body.version == 0:
        version = await session.scalar(
            insert(VendorConfiguration)
            .values(domain=domain, package=key, records=records, version=1)
            .on_conflict_do_nothing()
            .returning(VendorConfiguration.version)
        )
    else:
        version = await session.scalar(
            update(VendorConfiguration)
            .where(
                VendorConfiguration.domain == domain,
                VendorConfiguration.package == key,
                VendorConfiguration.version == body.version,
            )
            .values(records=records, version=body.version + 1)
            .returning(VendorConfiguration.version)
        )
    if version is None:
        raise HTTPException(409, {"code": "VENDOR_CONFIGURATION_STALE"})
    await audit(
        session,
        snowflake,
        admin,
        "vendor.configuration.update",
        "extension",
        key,
        metadata={"version": version},
    )
    await session.commit()
    return {"version": version, "records": records}


Mode = Literal["disabled", "privacy", "extended"]


def has_link_extension() -> bool:
    return any(ext.link_rules is not None for ext in extensions.values())


class Choice(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: Mode | None = None
    enabled: StrictBool | None = None

    @model_validator(mode="after")
    def one_choice(self) -> Self:
        if (self.mode is None) == (self.enabled is None):
            raise ValueError("Choose one shopping link preference.")
        return self


def permitted_rules(rules: list[LinkRule], mode: Mode) -> list[LinkRule]:
    if mode == "disabled":
        return []
    attribution: dict[str, set[str]] = {}
    for rule in rules:
        attribution.setdefault(rule.host, set()).update(rule.attribution, rule.parameters)
    allowed = []
    for rule in rules:
        if mode == "privacy" and (
            rule.kind != "direct" or rule.replacement_host or rule.redirect_template
        ):
            continue
        # Existing attribution from a different network still prevents conversion.
        names = sorted(attribution[rule.host].difference(rule.parameters))
        allowed.append(rule.model_copy(update={"attribution": names}))
    return sorted(
        allowed, key=lambda rule: (-rule.payout_rank, rule.kind != "direct", rule.priority)
    )


# Each API process caches only public rules. Checking the monotonically increasing
# version avoids loading a full merchant catalog for every session or tab focus.
_rule_cache: dict[tuple[str, str, Platform], tuple[int, list[LinkRule]]] = {}


async def home_rules(session: AsyncSession, domain: str, platform: Platform) -> list[LinkRule]:
    versions = await session.execute(
        select(VendorConfiguration.package, VendorConfiguration.version)
        .where(VendorConfiguration.domain == domain)
        .order_by(VendorConfiguration.package)
    )
    rules = []
    for package, version in versions:
        ext = extensions.get(package)
        if not ext or not ext.link_rules:
            continue
        key = (domain, package, platform)
        cached = _rule_cache.get(key)
        if not cached or cached[0] != version:
            row = await session.get(VendorConfiguration, (domain, package), populate_existing=True)
            if not row:
                continue
            cached = (row.version, ext.link_rules(row.records, platform))
            _rule_cache[key] = cached
        rules.extend(cached[1])
    return rules


async def shopping_state(
    platform: Platform,
    auth: AuthenticatedUser,
    session: AsyncSession,
    claim: bool,
    redis: Redis | None = None,
    format: Literal[1, 2] = 2,
) -> dict[str, Any]:
    user = auth.user
    if not has_link_extension():
        return {
            "available": False,
            "prompt": False,
            "enabled": False,
            "mode": "disabled",
            "rules": [],
        }
    rules: list[LinkRule] = []
    # Older clients cannot enforce sensitive URL filtering or three-way consent.
    if format == 2 and user.account_type == "human" and user.is_local:
        rules = await home_rules(session, user.origin_domain, platform)
    preference = (UserSettings.user_id == user.id, UserSettings.user_domain == user.origin_domain)
    row = (
        await session.execute(
            select(UserSettings.shopping_links, UserSettings.shopping_links_extended).where(
                *preference
            )
        )
    ).first()
    enabled = row.shopping_links if row is not None else None
    mode: Mode = "disabled"
    if enabled and row:
        mode = "extended" if row.shopping_links_extended else "privacy"
    prompt = False
    if (
        claim
        and redis is not None
        and rules
        and row is not None
        and enabled is None
        and datetime.now(UTC) - user.created_at >= timedelta(days=14)
    ):
        owner = str(auth.grant.session_id) if getattr(auth, "grant", None) is not None else "1"
        prompt = bool(
            await redis.set(
                _shopping_prompt_key(user.origin_domain, user.id),
                owner,
                ex=SHOPPING_PROMPT_LEASE_SECONDS,
                nx=True,
            )
        )
    return {
        "available": bool(rules),
        "prompt": prompt,
        "enabled": enabled is True,
        "mode": mode,
        "rules": permitted_rules(rules, mode),
    }


@router.post("/users/@me/shopping-links/open")
async def open_shopping(
    platform: Platform, auth: User, session: Session, redis: RedisClient, format: int = 1
) -> dict[str, Any]:
    return await shopping_state(platform, auth, session, True, redis, 2 if format == 2 else 1)


@router.get("/users/@me/shopping-links")
async def get_shopping(
    platform: Platform, auth: User, session: Session, format: int = 1
) -> dict[str, Any]:
    return await shopping_state(platform, auth, session, False, format=2 if format == 2 else 1)


@router.put("/users/@me/shopping-links")
async def choose_shopping(
    platform: Platform,
    body: Choice,
    auth: User,
    session: Session,
    redis: RedisClient,
    format: int = 1,
) -> dict[str, Any]:
    if not auth.user.is_local or auth.user.account_type != "human":
        raise HTTPException(403, "Only a local account can change shopping link preferences.")
    mode = body.mode or ("privacy" if body.enabled else "disabled")
    if mode != "disabled" and not has_link_extension():
        raise HTTPException(404, "Shopping links are unavailable on this server.")
    await session.execute(
        update(UserSettings)
        .where(
            UserSettings.user_id == auth.user.id,
            UserSettings.user_domain == auth.user.origin_domain,
        )
        .values(shopping_links=mode != "disabled", shopping_links_extended=mode == "extended")
    )
    await session.commit()
    await redis.delete(_shopping_prompt_key(auth.user.origin_domain, auth.user.id))
    return await shopping_state(platform, auth, session, False, format=2 if format == 2 else 1)


for key, extension in extensions.items():
    if extension.admin_router is not None:
        router.include_router(
            extension.admin_router,
            prefix=f"/administration/extensions/{key}",
            dependencies=[Depends(require_vendor_admin)],
        )
