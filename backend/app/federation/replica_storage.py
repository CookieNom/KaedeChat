from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import and_, case, delete, exists, func, select, tuple_, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement
from sqlalchemy.sql.selectable import Select

from app.chat.postcommit import queue_eviction_log
from app.core.capacity import replica_writes_paused
from app.core.settings import Settings
from app.db.base import Base
from app.db.models import (
    Attachment,
    Channel,
    E2EEControlRecord,
    FederatedHistoryMessage,
    FederationReplicaUsage,
    Guild,
    GuildHistoryStagedMessage,
    Instance,
    Message,
    MessageBookmark,
    MessageCrosspost,
    MessageProjection,
    PeerKey,
    Pin,
    Reaction,
    RemoteMediaCache,
    User,
)

REPLICA_QUOTA_ERROR_CODE = "KAED_FED_REPLICA_QUOTA_EXCEEDED"
REMOTE_IDENTITY_GC_BATCH_SIZE = 250
REMOTE_IDENTITY_GC_QUERY_CHUNK = 1_000


@dataclass(frozen=True, slots=True)
class ReplicaStorageUsage:
    guild_rows: int
    guild_bytes: int
    origin_rows: int
    origin_bytes: int
    instance_rows: int
    instance_bytes: int


class FederationReplicaQuotaExceeded(RuntimeError):
    """A durable replica high-water mark was reached before commit."""

    def __init__(self, scope: str, resource: str, used: int, limit: int) -> None:
        self.scope = scope
        self.resource = resource
        self.used = used
        self.limit = limit
        super().__init__(
            f"remote replica {scope} {resource} high-water mark reached ({used} > {limit})"
        )


def quota_target(limit: int) -> int:
    return limit * 95 // 100


def replica_storage_quota_violation(
    settings: Settings,
    usage: ReplicaStorageUsage,
) -> FederationReplicaQuotaExceeded | None:
    limits = (
        (
            "guild",
            "rows",
            usage.guild_rows,
            settings.federation_replica_max_rows_per_guild,
        ),
        (
            "guild",
            "bytes",
            usage.guild_bytes,
            settings.federation_replica_max_bytes_per_guild,
        ),
        (
            "origin",
            "rows",
            usage.origin_rows,
            settings.federation_replica_max_rows_per_origin,
        ),
        (
            "origin",
            "bytes",
            usage.origin_bytes,
            settings.federation_replica_max_bytes_per_origin,
        ),
        ("instance", "rows", usage.instance_rows, settings.federation_replica_max_rows_total),
        ("instance", "bytes", usage.instance_bytes, settings.federation_replica_max_bytes_total),
    )
    for scope, resource, used, limit in limits:
        if limit is not None and used > limit:
            return FederationReplicaQuotaExceeded(scope, resource, used, limit)
    return None


def replica_message_candidates(
    settings: Settings, guild: Guild, *, lock: bool = True
) -> Select[tuple[int]]:
    """Only replaceable history: preserve local assets, user intent and channel heads."""
    newer = Message.__table__.alias("newer_guild_message")
    conditions = [
        Channel.guild_id == guild.id,
        Channel.guild_domain == guild.origin_domain,
        Message.origin_domain == guild.origin_domain,
        Message.safety_state.is_(None),
        Message.author_domain != settings.domain,
        exists().where(
            newer.c.channel_id == Message.channel_id,
            newer.c.channel_domain == Message.channel_domain,
            newer.c.id > Message.id,
        ),
        ~exists()
        .where(
            Channel.starter_message_id == Message.id,
            Channel.starter_message_domain == Message.origin_domain,
        )
        .correlate(Message),
        ~exists().where(
            Attachment.message_id == Message.id,
            Attachment.message_domain == Message.origin_domain,
            Attachment.origin_domain == settings.domain,
        ),
        ~exists().where(
            MessageProjection.message_id == Message.id,
            MessageProjection.message_domain == Message.origin_domain,
            MessageProjection.processed_at.is_(None),
        ),
        ~exists().where(
            E2EEControlRecord.id == Message.id,
            E2EEControlRecord.origin_domain == Message.origin_domain,
        ),
    ]
    # Non-cascading references (including channel heads) must survive. Pins,
    # bookmarks and crosspost delivery records also express durable user intent.
    for table in Base.metadata.sorted_tables:
        for constraint in table.foreign_key_constraints:
            if constraint.referred_table is not Message.__table__:
                continue
            if constraint.ondelete == "CASCADE" and table not in (
                Pin.__table__,
                MessageBookmark.__table__,
                MessageCrosspost.__table__,
            ):
                continue
            conditions.append(
                ~exists(
                    select(1)
                    .select_from(table)
                    .where(
                        and_(
                            *(
                                element.parent == Message.__table__.c[element.column.name]
                                for element in constraint.elements
                            )
                        )
                    )
                ).correlate(Message)
            )
    candidates = (
        select(Message.id)
        .join(
            Channel,
            (Channel.id == Message.channel_id) & (Channel.origin_domain == Message.channel_domain),
        )
        .where(*conditions)
        .order_by(Message.id)
        .limit(500)
    )
    return candidates.with_for_update(of=Message, skip_locked=True) if lock else candidates


async def evict_replica_history_batch(
    session: AsyncSession,
    settings: Settings,
    guild: Guild,
) -> bool:
    """Discard one oldest batch without emitting authoritative deletions."""
    if guild.origin_domain == settings.domain:
        return False
    message_ids = list(await session.scalars(replica_message_candidates(settings, guild)))
    staged_ids = list(
        await session.scalars(
            select(GuildHistoryStagedMessage.message_id)
            .join(
                Channel,
                (Channel.id == GuildHistoryStagedMessage.channel_id)
                & (Channel.origin_domain == GuildHistoryStagedMessage.channel_domain),
            )
            .where(Channel.guild_id == guild.id, Channel.guild_domain == guild.origin_domain)
            .order_by(GuildHistoryStagedMessage.message_id)
            .limit(500)
        )
    )
    selected = sorted(set(message_ids + staged_ids))[:500]
    if not selected:
        return False
    retained_ids = set(message_ids).intersection(selected)
    removed = await session.execute(
        delete(GuildHistoryStagedMessage)
        .where(
            GuildHistoryStagedMessage.message_domain == guild.origin_domain,
            GuildHistoryStagedMessage.message_id.in_(selected),
        )
        .returning(GuildHistoryStagedMessage.channel_id, GuildHistoryStagedMessage.message_id)
    )
    boundaries: dict[int, int] = {}
    staged = 0
    for channel_id, identifier in removed:
        staged += 1
        boundaries[channel_id] = max(boundaries.get(channel_id, 0), identifier)
    await discard_replica_messages(
        session, guild, retained_ids, boundaries, reason="quota", staged=staged
    )
    return True


def eviction_floor(guild: Guild, channel: Channel) -> int | None:
    return (
        max(
            guild.replica_evicted_through_id or 0,
            getattr(channel, "replica_evicted_through_id", None) or 0,
        )
        or None
    )


async def discard_replica_messages(
    session: AsyncSession,
    guild: Guild,
    retained_ids: set[int],
    boundaries: dict[int, int],
    *,
    reason: str,
    staged: int = 0,
) -> None:
    """Release charges for locked candidates and record the history gap."""
    messages = 0
    if retained_ids:
        refs = [(identifier, guild.origin_domain) for identifier in retained_ids]
        attachment_refs = select(Attachment.id, Attachment.origin_domain).where(
            tuple_(Attachment.message_id, Attachment.message_domain).in_(refs)
        )
        await session.execute(
            update(RemoteMediaCache)
            .where(
                tuple_(RemoteMediaCache.attachment_id, RemoteMediaCache.origin_domain).in_(
                    attachment_refs
                )
            )
            .values(expires_at=datetime.now(UTC))
        )
        # Delete message-accounted children while their parent still exists so
        # the ledger triggers can release charges without a whole-guild scan.
        for model in (Reaction, Attachment, FederatedHistoryMessage):
            await session.execute(
                delete(model).where(tuple_(model.message_id, model.message_domain).in_(refs))
            )
        deleted = await session.execute(
            delete(Message)
            .where(tuple_(Message.id, Message.origin_domain).in_(refs))
            .returning(Message.channel_id, Message.id)
        )
        for channel_id, identifier in deleted:
            messages += 1
            boundaries[channel_id] = max(boundaries.get(channel_id, 0), identifier)
    if boundaries:
        # Refresh any loaded Channel objects without manufacturing a new
        # authoritative channel timestamp.
        updated = await session.scalars(
            update(Channel)
            .where(
                Channel.guild_id == guild.id,
                Channel.guild_domain == guild.origin_domain,
                Channel.id.in_(boundaries),
            )
            .values(
                replica_evicted_through_id=func.greatest(
                    Channel.replica_evicted_through_id,
                    case(boundaries, value=Channel.id),
                ),
                updated_at=Channel.updated_at,
            )
            .returning(Channel)
            .execution_options(populate_existing=True)
        )
        updated.all()
    await session.flush()
    queue_eviction_log(
        session,
        guild_id=guild.id,
        origin=guild.origin_domain,
        reason=reason,
        messages=messages,
        staged=staged,
    )


async def replica_storage_usage(session: AsyncSession, guild: Guild) -> ReplicaStorageUsage:
    ledger = await session.scalar(
        select(FederationReplicaUsage)
        .where(
            FederationReplicaUsage.guild_id == guild.id,
            FederationReplicaUsage.guild_domain == guild.origin_domain,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if ledger is None:
        raise RuntimeError("remote replica storage ledger is missing")
    return await replica_usage_totals(session, ledger)


async def replica_usage_totals(
    session: AsyncSession, ledger: FederationReplicaUsage
) -> ReplicaStorageUsage:
    """Read shared charges without locking other guilds or reserving capacity."""
    origin = FederationReplicaUsage.guild_domain == ledger.guild_domain
    totals = (
        await session.execute(
            select(
                func.coalesce(func.sum(FederationReplicaUsage.total_rows).filter(origin), 0),
                func.coalesce(func.sum(FederationReplicaUsage.total_bytes).filter(origin), 0),
                func.coalesce(func.sum(FederationReplicaUsage.total_rows), 0),
                func.coalesce(func.sum(FederationReplicaUsage.total_bytes), 0),
            )
        )
    ).one()
    return ReplicaStorageUsage(
        guild_rows=int(ledger.total_rows),
        guild_bytes=int(ledger.total_bytes),
        origin_rows=int(totals[0]),
        origin_bytes=int(totals[1]),
        instance_rows=int(totals[2]),
        instance_bytes=int(totals[3]),
    )


# Only mutations that remove existing state. Never grant quota relief to
# mixed batches, membership additions, snapshots or generic update events.
REPLICA_REMOVALS = frozenset(
    {
        "guild.access.revoked",
        "guild.instance_access.revoked",
        "guild.member.remove",
        "guild.members.origin.remove",
        "guild.member.role.remove",
        "guild.thread.member.delete",
        "guild.role.delete",
        "guild.channel.delete",
        "guild.message.delete",
        "guild.message.bulk_delete",
        "guild.message.purge",
        "guild.reaction.remove",
        "guild.reaction.clear",
        "guild.pin.remove",
    }
)


def grows_replica(event_type: str, content: Mapping[str, object]) -> bool:
    # A checkpoint still allocates a message row and pending projection.
    if event_type == "guild.event.redacted":
        return "checkpoint" in content
    return event_type != "guild.ban.add" and event_type.endswith(
        (".create", ".add", ".committed", ".upsert")
    )


async def admit_replica_storage(
    session: AsyncSession,
    settings: Settings,
    guild: Guild,
    *,
    growing: bool = False,
    removals_only: bool = False,
) -> ReplicaStorageUsage:
    """Fence and admit the trigger-accounted state in the current transaction.

    Row triggers update the per-guild ledger in the same transaction as each
    replica mutation. The origin-scoped advisory lock serializes admission for
    different guilds from the same peer, so concurrent workers cannot each
    admit against a stale aggregate. Call this after all bounded mutations and
    immediately before committing their transaction.
    """

    if guild.origin_domain == settings.domain:
        return ReplicaStorageUsage(0, 0, 0, 0, 0, 0)
    if growing and await replica_writes_paused(settings):
        raise FederationReplicaQuotaExceeded("physical", "replica_writes", 1, 0)
    if guild.sync_error_code == REPLICA_QUOTA_ERROR_CODE and guild.sync_status != "quota_paused":
        # A replaying live event may already have restored ``ready`` before
        # admission. Clear the old pause marker before the first flush so the
        # guild-level status/error invariant remains valid.
        guild.sync_error_code = None
        guild.sync_error = None
    await session.flush()
    await session.scalar(
        select(
            func.pg_advisory_xact_lock(
                func.hashtextextended(
                    f"kaede-federation-replica:{guild.origin_domain}",
                    0,
                )
            )
        )
    )
    # The uncommitted trigger charges are the reservation. Take the global
    # lock in a separate statement so READ COMMITTED refreshes the snapshot
    # after any competing batch commits. Rollback releases charges and locks.
    if (
        settings.federation_replica_max_rows_total is not None
        or settings.federation_replica_max_bytes_total is not None
    ):
        await session.scalar(
            select(
                func.pg_advisory_xact_lock(
                    func.hashtextextended("kaede-federation-replica-total", 0)
                )
            )
        )
    usage = await replica_storage_usage(session, guild)
    if replica_storage_quota_violation(settings, usage) is not None:
        # An operator can lower limits below retained usage. A deletion or
        # revocation must commit even when it cannot clear the entire deficit.
        if removals_only and not growing:
            return usage
        # Aim for headroom, but bound work in a live event transaction. Origin
        # pressure is relieved from this guild only, preserving lock ordering
        # with concurrent guild mutations on the same origin.
        target = settings.model_copy(
            update={
                name: quota_target(getattr(settings, name))
                for name in (
                    "federation_replica_max_rows_per_guild",
                    "federation_replica_max_bytes_per_guild",
                    "federation_replica_max_rows_per_origin",
                    "federation_replica_max_bytes_per_origin",
                    "federation_replica_max_rows_total",
                    "federation_replica_max_bytes_total",
                )
                if getattr(settings, name) is not None
            }
        )
        for _ in range(10):
            if not await evict_replica_history_batch(session, settings, guild):
                break
            usage = await replica_storage_usage(session, guild)
            if replica_storage_quota_violation(target, usage) is None:
                break
        violation = replica_storage_quota_violation(settings, usage)
        if violation is not None:
            raise violation
    if guild.sync_status == "quota_paused":
        # The caller still owns deciding whether the successful operation has
        # fully synchronized the replica. Only remove the obsolete error here.
        guild.sync_status = "stale"
        guild.sync_error_code = None
        guild.sync_error = None
    return usage


async def mark_replica_quota_paused(
    session: AsyncSession,
    settings: Settings,
    guild_id: int,
    guild_domain: str,
    violation: FederationReplicaQuotaExceeded,
) -> bool:
    """Persist a retryable pause after the over-limit savepoint is rolled back."""

    return await mark_replica_capacity_paused(
        session,
        settings,
        guild_id,
        guild_domain,
        error_code=REPLICA_QUOTA_ERROR_CODE,
        internal_error=str(violation),
    )


async def mark_replica_capacity_paused(
    session: AsyncSession,
    settings: Settings,
    guild_id: int,
    guild_domain: str,
    *,
    error_code: str,
    internal_error: str,
) -> bool:
    """Pause a remote guild whose next change cannot fit a bounded cache.

    ``error_code`` is safe client-facing metadata. ``internal_error`` is kept
    only for operators and is never included in the public guild payload.
    """

    if guild_domain == settings.domain:
        return False
    guild = await session.scalar(
        select(Guild)
        .where(Guild.id == guild_id, Guild.origin_domain == guild_domain)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if guild is None:
        return False
    guild.sync_status = "quota_paused"
    guild.sync_error_code = error_code
    guild.sync_error = internal_error[:500]
    return True


async def reconcile_replica_storage(
    session: AsyncSession,
    guild_id: int,
    guild_domain: str,
) -> None:
    """Repair one remote guild ledger after a parent-row cascade.

    PostgreSQL removes a parent before firing cascaded child DELETE triggers,
    so a child trigger cannot always rediscover its guild through the deleted
    message/channel. Explicit cache/history purges therefore reconcile from the
    surviving rows before quota admission or commit.
    """

    # Wait for trigger updates before counting. Waiting only at the final
    # upsert lets a stale count overwrite a concurrent commit. A separate
    # statement gives the recount a fresh READ COMMITTED snapshot.
    await session.scalar(
        select(FederationReplicaUsage.guild_id)
        .where(
            FederationReplicaUsage.guild_id == guild_id,
            FederationReplicaUsage.guild_domain == guild_domain,
        )
        .with_for_update()
    )
    await session.scalar(select(func.kaede_reconcile_replica_usage(guild_id, guild_domain)))
    await session.scalar(select(func.kaede_reconcile_tracker_replica_usage(guild_id, guild_domain)))


def _remote_user_reference_absence() -> tuple[ColumnElement[bool], ...]:
    """Build anti-reference predicates from the actual SQLAlchemy FK graph.

    This deliberately derives the list instead of maintaining a hand-written
    set of tables.  Adding a future durable foreign key to ``users`` therefore
    makes the collector preserve that user automatically.  It also avoids the
    destructive behavior of relying on ``ON DELETE CASCADE`` for relationships
    and history-transfer rows.
    """

    predicates: list[ColumnElement[bool]] = []
    user_table = User.__table__
    for table in Base.metadata.sorted_tables:
        for constraint in table.foreign_key_constraints:
            if constraint.referred_table is not user_table:
                continue
            matches = [
                element.parent == user_table.c[element.column.name]
                for element in constraint.elements
            ]
            predicates.append(~exists(select(1).select_from(table).where(and_(*matches))))
    return tuple(predicates)


def _remote_instance_reference_absence() -> tuple[ColumnElement[bool], ...]:
    """Derive safe anti-reference checks for cached remote namespaces."""

    predicates: list[ColumnElement[bool]] = []
    instance_table = Instance.__table__
    for table in Base.metadata.sorted_tables:
        # Peer keys are a discovery cache owned by the Instance row and
        # cascade with it. Counting that child as a semantic reference would
        # make every normally discovered (including sybil) namespace immortal.
        if table is PeerKey.__table__:
            continue
        for constraint in table.foreign_key_constraints:
            if constraint.referred_table is not instance_table:
                continue
            matches = [
                element.parent == instance_table.c[element.column.name]
                for element in constraint.elements
            ]
            predicates.append(~exists(select(1).select_from(table).where(and_(*matches))))
    return tuple(predicates)


def orphaned_remote_user_candidates(
    settings: Settings,
    *,
    now: datetime | None = None,
    limit: int = REMOTE_IDENTITY_GC_BATCH_SIZE,
) -> Select[tuple[User]]:
    """Return a small, lock-safe batch of aged and wholly unreferenced profiles."""

    if limit < 1 or limit > 10_000:
        raise ValueError("remote identity GC limit must be between 1 and 10000")
    current = now or datetime.now(UTC)
    if current.tzinfo is None:
        raise ValueError("remote identity GC time must be timezone-aware")
    cutoff = current - timedelta(days=settings.federation_remote_identity_retention_days)
    return (
        select(User)
        .where(
            User.is_local.is_(False),
            User.updated_at < cutoff,
            *_remote_user_reference_absence(),
        )
        .order_by(User.updated_at, User.origin_domain, User.id)
        .limit(limit)
        .with_for_update(skip_locked=True)
    )


async def purge_orphaned_remote_users(
    session: AsyncSession,
    settings: Settings,
    *,
    now: datetime | None = None,
    limit: int | None = None,
) -> int:
    """Delete one bounded batch of aged remote users with no durable references.

    The candidate rows are locked before deletion.  A concurrent transaction
    trying to create a new foreign-key reference must wait for that row lock and
    will either see the retained profile or fail cleanly after it is collected;
    it cannot race the anti-reference checks and silently lose related data.
    The caller owns the transaction and commit.
    """

    maximum = settings.federation_remote_identity_gc_batch_size if limit is None else limit
    if maximum < 1 or maximum > 50_000:
        raise ValueError("remote identity GC cycle limit must be between 1 and 50000")
    cleaned = 0
    while cleaned < maximum:
        chunk_size = min(REMOTE_IDENTITY_GC_QUERY_CHUNK, maximum - cleaned)
        candidates = list(
            await session.scalars(
                orphaned_remote_user_candidates(settings, now=now, limit=chunk_size)
            )
        )
        for user in candidates:
            await session.delete(user)
        cleaned += len(candidates)
        if len(candidates) < chunk_size or cleaned >= maximum:
            break
        # Make deleted rows disappear from the next anti-reference query while
        # retaining one bounded transaction for the scheduler cycle.
        await session.flush()
    return cleaned


def orphaned_remote_instance_candidates(
    settings: Settings,
    *,
    now: datetime | None = None,
    limit: int = REMOTE_IDENTITY_GC_QUERY_CHUNK,
) -> Select[tuple[Instance]]:
    """Return aged remote namespaces after every durable reference is gone."""

    if limit < 1 or limit > 10_000:
        raise ValueError("remote instance GC limit must be between 1 and 10000")
    current = now or datetime.now(UTC)
    if current.tzinfo is None:
        raise ValueError("remote instance GC time must be timezone-aware")
    cutoff = current - timedelta(days=settings.federation_remote_identity_retention_days)
    return (
        select(Instance)
        .where(
            Instance.is_self.is_(False),
            Instance.updated_at < cutoff,
            *_remote_instance_reference_absence(),
        )
        .order_by(Instance.updated_at, Instance.domain)
        .limit(limit)
        .with_for_update(skip_locked=True)
    )


async def purge_orphaned_remote_instances(
    session: AsyncSession,
    settings: Settings,
    *,
    now: datetime | None = None,
    limit: int | None = None,
) -> int:
    """Adaptively delete a bounded number of unused cached namespaces."""

    maximum = settings.federation_remote_identity_gc_batch_size if limit is None else limit
    if maximum < 1 or maximum > 50_000:
        raise ValueError("remote instance GC cycle limit must be between 1 and 50000")
    cleaned = 0
    while cleaned < maximum:
        chunk_size = min(REMOTE_IDENTITY_GC_QUERY_CHUNK, maximum - cleaned)
        candidates = list(
            await session.scalars(
                orphaned_remote_instance_candidates(settings, now=now, limit=chunk_size)
            )
        )
        for instance in candidates:
            await session.delete(instance)
        cleaned += len(candidates)
        if len(candidates) < chunk_size or cleaned >= maximum:
            break
        await session.flush()
    return cleaned
