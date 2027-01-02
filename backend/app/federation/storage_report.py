"""Operator-only usage and quota preview. This module never performs eviction."""

import re

from sqlalchemy import exists, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.capacity import capacity_report
from app.core.settings import Settings
from app.db.models import (
    Channel,
    FederationReplicaUsage,
    Guild,
    GuildHistoryStagedMessage,
    RemoteMediaCache,
    RemoteMediaOrphan,
)
from app.federation.identity_storage import FederationIdentityQuotaExceeded
from app.federation.network import FederationInstanceQuotaExceeded
from app.federation.replica_storage import (
    REPLICA_QUOTA_ERROR_CODE,
    ReplicaStorageUsage,
    replica_message_candidates,
    replica_storage_quota_violation,
)


def last_rejection(code: str | None, detail: str | None) -> dict[str, str | int] | None:
    # The rejected transaction is gone from the ledger. Only decode the
    # bounded fields written by known quota exceptions, never relay
    # arbitrary sync errors or present the previous limit as the current one.
    if code == FederationIdentityQuotaExceeded.code:
        identity = re.fullmatch(
            r"federated identity (remote identities|third-party instance namespaces) "
            r"quota exceeded \(([0-9]+) >= ([0-9]+)\)",
            detail or "",
        )
        if not identity:
            return None
        kind, used, limit = identity.groups()
        return {
            "scope": "introducer",
            "resource": "remote_users" if kind == "remote identities" else "third_party_instances",
            "used": int(used),
            "limit": int(limit),
        }
    if code == FederationInstanceQuotaExceeded.code:
        instances = re.fullmatch(
            r"remote instance cache has reached its configured limit \(([0-9]+) >= ([0-9]+)\)",
            detail or "",
        )
        if not instances:
            return None
        return {
            "scope": "instance",
            "resource": "remote_instances",
            "used": int(instances[1]),
            "limit": int(instances[2]),
        }
    if code != REPLICA_QUOTA_ERROR_CODE:
        return None
    if detail == "remote replica physical replica_writes high-water mark reached (1 > 0)":
        return {"scope": "physical", "resource": "replica_writes"}
    match = re.fullmatch(
        r"remote replica (guild|origin|instance) (rows|bytes) high-water mark reached "
        r"\(([0-9]+) > ([0-9]+)\)",
        detail or "",
    )
    if not match:
        return None
    scope, resource, used, limit = match.groups()
    return {"scope": scope, "resource": resource, "used": int(used), "limit": int(limit)}


async def storage_report(
    session: AsyncSession, settings: Settings, *, preview: bool = False
) -> dict[str, object]:
    ledger = FederationReplicaUsage
    statement = (
        select(
            ledger.guild_domain,
            ledger.guild_id,
            Guild.sync_status,
            Guild.sync_error_code,
            Guild.sync_error,
            ledger.total_rows,
            ledger.total_bytes,
            func.sum(ledger.total_rows).over(partition_by=ledger.guild_domain),
            func.sum(ledger.total_bytes).over(partition_by=ledger.guild_domain),
            func.sum(ledger.total_rows).over(),
            func.sum(ledger.total_bytes).over(),
        )
        .join(Guild, (Guild.id == ledger.guild_id) & (Guild.origin_domain == ledger.guild_domain))
        .order_by(ledger.guild_domain, ledger.guild_id)
    )
    guilds = []
    messages = staged = 0
    total_rows = total_bytes = 0
    for row in await session.execute(statement):
        domain, guild_id, status, code, detail, *counts = row
        usage = ReplicaStorageUsage(*(int(n) for n in counts))
        total_rows, total_bytes = usage.instance_rows, usage.instance_bytes
        violation = replica_storage_quota_violation(settings, usage)
        if violation or status == "quota_paused":
            guilds.append(
                {
                    "domain": domain,
                    "guild_id": str(guild_id),
                    "rows": usage.guild_rows,
                    "bytes": usage.guild_bytes,
                    "paused": status == "quota_paused",
                    "error_code": code if status == "quota_paused" else None,
                    "last_rejection": last_rejection(code, detail)
                    if status == "quota_paused"
                    else None,
                    "blocked_by": None
                    if violation is None
                    else {
                        "scope": violation.scope,
                        "resource": violation.resource,
                        "used": violation.used,
                        "limit": violation.limit,
                    },
                }
            )
            if preview and violation:
                guild = await session.get(Guild, (guild_id, domain))
                if guild is None:
                    continue
                # Count every eligible row, including batches beyond the first 500.
                candidates = (
                    replica_message_candidates(settings, guild, lock=False)
                    .order_by(None)
                    .limit(None)
                )
                eligible = await session.scalar(
                    select(func.count()).select_from(candidates.subquery())
                )
                queued = await session.scalar(
                    select(func.count())
                    .select_from(GuildHistoryStagedMessage)
                    .join(
                        Channel,
                        (Channel.id == GuildHistoryStagedMessage.channel_id)
                        & (Channel.origin_domain == GuildHistoryStagedMessage.channel_domain),
                    )
                    .where(Channel.guild_id == guild_id, Channel.guild_domain == domain)
                )
                guilds[-1].update(
                    name=guild.name, eligible_messages=eligible, eligible_staged=queued
                )
                messages += eligible or 0
                staged += queued or 0
    cached, pending = await remote_cache_usage(session)
    return {
        "version": 1,
        "capacity": await capacity_report(settings),
        "replicas": {
            "rows": total_rows,
            "bytes": total_bytes,
            "row_limit": settings.federation_replica_max_rows_total,
            "byte_limit": settings.federation_replica_max_bytes_total,
            "affected_guilds": guilds,
            **({"eligible_messages": messages, "eligible_staged": staged} if preview else {}),
        },
        "remote_media": {
            "cached_bytes": int(cached),
            "reserved_or_pending_deletion_bytes": int(pending),
            "byte_limit": settings.media_remote_cache_bytes,
            "over_limit": cached + pending > settings.media_remote_cache_bytes,
        },
    }


async def remote_cache_usage(session: AsyncSession) -> tuple[int, int]:
    # Pending writes and objects awaiting deletion share an orphan ledger.
    # Do not charge an object twice when it also has a cache reference.
    cached, pending = (
        await session.execute(
            select(
                select(func.coalesce(func.sum(RemoteMediaCache.size), 0)).scalar_subquery(),
                select(func.coalesce(func.sum(RemoteMediaOrphan.size), 0))
                .where(
                    ~exists(
                        select(RemoteMediaCache.object_key).where(
                            RemoteMediaCache.object_key == RemoteMediaOrphan.object_key
                        )
                    )
                )
                .scalar_subquery(),
            )
        )
    ).one()
    return int(cached), int(pending)
