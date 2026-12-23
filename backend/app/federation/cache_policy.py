"""Instance-local defaults and tighter overrides for each remote guild cache."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.types import MAX_SNOWFLAKE, validate_entity_reference
from app.db.models import Guild, ReplicaCachePolicy


class Limits(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    max_days: int | None = Field(None, ge=1, le=36500)
    max_messages: int | None = Field(None, ge=1, le=MAX_SNOWFLAKE)
    max_bytes: int | None = Field(None, ge=1, le=MAX_SNOWFLAKE)
    media: bool = True
    bulk: bool = True
    rolling: bool | None = None
    delivery: Literal["selective", "proxy"] | None = None


def scopes(guild: Guild) -> tuple[str, str, str]:
    return "*", guild.origin_domain, f"{guild.id}@{guild.origin_domain}"


def validate_scope(scope: str, local_domain: str) -> None:
    if scope == "*":
        return
    ref = validate_entity_reference(scope if "@" in scope else f"1@{scope}")
    if ref.domain == local_domain or not ref.id:
        raise ValueError("choose a remote domain or a qualified remote guild ID")


def resolve(policies: dict[str, Limits], guild: Guild) -> Limits:
    active = [policies[s] for s in scopes(guild) if s in policies]
    rolling = {p.rolling for p in active}
    delivery = policies.get(scopes(guild)[2], Limits()).delivery
    return Limits(
        delivery=delivery,
        max_days=min((p.max_days for p in active if p.max_days), default=None),
        max_messages=min((p.max_messages for p in active if p.max_messages), default=None),
        max_bytes=min((p.max_bytes for p in active if p.max_bytes), default=None),
        media=delivery != "proxy" and all(p.media for p in active),
        bulk=delivery is None and all(p.bulk for p in active),
        rolling=delivery != "proxy" and True in rolling and False not in rolling,
    )


async def load_policies(session: AsyncSession, guild: Guild | None = None) -> dict[str, Limits]:
    query = select(ReplicaCachePolicy.scope, ReplicaCachePolicy.limits)
    if guild is not None:
        query = query.where(ReplicaCachePolicy.scope.in_(scopes(guild)))
    return {name: Limits.model_validate(raw) for name, raw in await session.execute(query)}


async def effective_limits(session: AsyncSession, guild: Guild) -> Limits:
    return resolve(await load_policies(session, guild), guild)
