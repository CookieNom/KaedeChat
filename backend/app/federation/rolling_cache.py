"""Prove recoverability with a fresh actor-bound read before retiring remote copies."""

from __future__ import annotations

import hashlib
import json
import secrets
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from typing import cast

from fastapi import HTTPException
from sqlalchemy import Table, delete, exists, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.chat.permissions import calculate_permissions
from app.core.permissions import Permission
from app.core.settings import Settings
from app.db.models import (
    Attachment,
    Channel,
    FederationReplicaUsage,
    Guild,
    GuildMember,
    Instance,
    Message,
    MessageView,
    Poll,
    Reaction,
    ReadState,
    ReplicaCachePolicy,
    User,
)
from app.federation.cache_policy import (
    Limits,
    effective_limits,
    load_policies,
    resolve,
    scopes,
    validate_scope,
)
from app.federation.client import signed_request
from app.federation.guild_pages import CAPABILITY, Page, validate_page
from app.federation.network import (
    FederationNetworkError,
    decode_federation_response_json,
    peer_advertises,
)
from app.federation.replica_storage import (
    discard_replica_messages,
    quota_target,
    replica_message_candidates,
    replica_usage_totals,
)
from app.federation.terminal_rooms import lock_terminal_room

BATCH = 50


@dataclass(frozen=True)
class Candidate:
    id: int
    channel_id: int
    author_id: int
    author_domain: str
    content: str
    charge: int


async def candidates(
    session: AsyncSession,
    settings: Settings,
    guild: Guild,
    limits: Limits,
    *,
    lock: bool = False,
    only_channel: int | None = None,
    exclude_channel: int | None = None,
) -> list[Candidate]:
    if (
        not limits.rolling
        or guild.origin_domain == settings.domain
        or guild.unavailable
        or guild.sync_status != "ready"
    ):
        return []
    usage = await session.get(
        FederationReplicaUsage, (guild.id, guild.origin_domain), populate_existing=True
    )
    if usage is None:
        return []
    extra = max(0, usage.message_rows - (limits.max_messages or usage.message_rows))
    over = max(0, usage.message_bytes - (limits.max_bytes or usage.message_bytes))
    # Share the live admission headroom across opted-in caches. Recompute
    # after proof under policy_lock so concurrent sweeps cannot spend the
    # same deficit twice. Live writes still lock only their own guild.
    totals = await replica_usage_totals(session, usage)
    extra = max(
        extra, totals.origin_rows - quota_target(settings.federation_replica_max_rows_per_origin)
    )
    over = max(
        over, totals.origin_bytes - quota_target(settings.federation_replica_max_bytes_per_origin)
    )
    if settings.federation_replica_max_rows_total is not None:
        extra = max(
            extra, totals.instance_rows - quota_target(settings.federation_replica_max_rows_total)
        )
    if settings.federation_replica_max_bytes_total is not None:
        over = max(
            over, totals.instance_bytes - quota_target(settings.federation_replica_max_bytes_total)
        )
    if not (extra or over or limits.max_days):
        return []
    # Retain even non-FK cursors, replies and encrypted or interactive state.
    # A committed remote author can supply a nonce too. Local authors and
    # outstanding projections are excluded by replica_message_candidates.
    # Attachment recovery depends on another authority and cannot be proved by
    # the text page alone.
    incoming = Message.__table__.alias("reply_source")
    query = replica_message_candidates(settings, guild, lock=lock).where(
        Channel.encryption_mode == "plaintext",
        Channel.unavailable.is_(False),
        Message.deleted_at.is_(None),
        Message.e2ee.is_(None),
        Message.encryption_epoch.is_(None),
        Message.proxy_request_fingerprint.is_(None),
        Message.message_type == 0,
        Message.content.is_not(None),
        Message.referenced_message_id.is_(None),
        Message.forwarded_message_id.is_(None),
        ~exists().where(
            incoming.c.referenced_message_id == Message.id,
            incoming.c.referenced_message_domain == Message.origin_domain,
        ),
        ~exists().where(
            incoming.c.forwarded_message_id == Message.id,
            incoming.c.forwarded_message_domain == Message.origin_domain,
        ),
        ~exists().where(
            ReadState.channel_id == Message.channel_id,
            ReadState.channel_domain == Message.channel_domain,
            ReadState.last_message_id == Message.id,
            ReadState.last_message_domain == Message.origin_domain,
        ),
        *(
            ~exists().where(
                child.message_id == Message.id, child.message_domain == Message.origin_domain
            )
            for child in (Attachment, Poll, Reaction, MessageView)
        ),
    )
    if only_channel is not None:
        query = query.where(Message.channel_id == only_channel)
    if exclude_channel is not None:
        query = query.where(Message.channel_id != exclude_channel)
    cutoff = datetime.now(UTC) - timedelta(days=limits.max_days or 0)
    if not extra and not over:
        query = query.where(Message.created_at < cutoff)
    # Use the same conservative charge as the database ledger.
    charge = func.greatest(
        func.pg_column_size(func.to_jsonb(cast(Table, Message.__table__).table_valued())) + 512,
        4096,
    )
    rows = await session.execute(
        query.add_columns(
            Message.channel_id,
            Message.author_id,
            Message.author_domain,
            Message.content,
            charge,
            Message.created_at,
        ).limit(BATCH)
    )
    result = []
    for identifier, channel_id, author, domain, content, size, created in rows:
        if extra > 0 or over > 0 or (limits.max_days and created < cutoff):
            result.append(Candidate(identifier, channel_id, author, domain, content, size))
            extra -= 1
            over -= size
    return result


async def prove(
    session: AsyncSession, settings: Settings, guild: Guild, batch: list[Candidate]
) -> tuple[Page, list[Candidate]] | None:
    if not batch or not await peer_advertises(session, guild.origin_domain, CAPABILITY):
        return None
    channel = await session.get(Channel, (batch[0].channel_id, guild.origin_domain))
    if channel is None:
        return None
    actors = await session.scalars(
        select(User)
        .join(
            GuildMember,
            (User.id == GuildMember.user_id) & (User.origin_domain == GuildMember.user_domain),
        )
        .where(
            GuildMember.guild_id == guild.id,
            GuildMember.guild_domain == guild.origin_domain,
            User.origin_domain == settings.domain,
            User.is_local.is_(True),
            User.account_type == "human",
            User.deleted_at.is_(None),
            User.disabled_at.is_(None),
            User.suspended_until.is_(None),
        )
        .order_by(GuildMember.last_guild_activity_at.desc().nulls_last(), User.id)
        .limit(8)
    )
    required = Permission.VIEW_CHANNEL | Permission.READ_MESSAGE_HISTORY
    for actor in actors:
        permissions, _ = await calculate_permissions(session, guild, actor, channel=channel)
        if permissions & required == required:
            break
    else:
        return None
    page = Page(
        guild.id,
        channel.id,
        guild.origin_domain,
        actor.id,
        actor.origin_domain,
        "after",
        batch[0].id - 1,
        min(settings.federation_history_page_messages, BATCH),
        secrets.token_urlsafe(24),
    )
    try:
        response = await signed_request(
            session,
            settings,
            "GET",
            page.origin,
            f"/_kaede/v1/guilds/{page.guild_id}/channels/{page.channel_id}/messages",
            query=page.query(),
            request_timeout=5,
            max_response_bytes=settings.federation_history_page_bytes,
            required_capability=CAPABILITY,
            guild_context=True,
        )
        if response.status_code != 200:
            return None
        data = decode_federation_response_json(
            response, max_response_bytes=settings.federation_history_page_bytes
        )
        rows = validate_page(data, page, channel, settings)
    except (FederationNetworkError, ValueError, TypeError, OverflowError, KeyError):
        return None
    returned = {
        (row["id"], row["author_id"], row["author_domain"], row["content"])
        for row in rows
        if not row.get("safety_state")
        and not row.get("attachments")
        and isinstance(row.get("content"), str)
    }
    confirmed = [
        item
        for item in batch
        if item.channel_id == channel.id
        and (str(item.id), str(item.author_id), item.author_domain, item.content) in returned
    ]
    return (page, confirmed) if confirmed else None


async def recoverable_batch(
    session: AsyncSession,
    settings: Settings,
    guild: Guild,
    limits: Limits,
    *,
    automatic: bool = False,
) -> tuple[list[Candidate], tuple[Page, list[Candidate]] | None, int | None]:
    batch = await candidates(session, settings, guild, limits)
    proof = await prove(session, settings, guild, batch)
    if batch and not proof and await peer_advertises(session, guild.origin_domain, CAPABILITY):
        if not automatic:
            # Preview and confirmation need a stable second choice. Skip
            # channels containing only protected rows without a network call.
            alternate = await candidates(
                session, settings, guild, limits, exclude_channel=batch[0].channel_id
            )
            if alternate and (proof := await prove(session, settings, guild, alternate)):
                return alternate, proof, alternate[0].channel_id
            return batch, None, None
        # Rotate the fallback across channels, without sorting message history
        # or issuing an unbounded number of network requests.
        window = int(datetime.now(UTC).timestamp() // 300)
        fallback = (
            select(
                Channel.id,
                func.row_number().over(order_by=Channel.id).label("position"),
                func.count().over().label("total"),
            )
            .where(
                Channel.guild_id == guild.id,
                Channel.guild_domain == guild.origin_domain,
                Channel.origin_domain == guild.origin_domain,
                Channel.id != batch[0].channel_id,
                Channel.encryption_mode == "plaintext",
                Channel.unavailable.is_(False),
                exists().where(
                    Message.channel_id == Channel.id,
                    Message.channel_domain == Channel.origin_domain,
                    Message.deleted_at.is_(None),
                ),
            )
            .subquery()
        )
        channel = await session.scalar(
            select(fallback.c.id).where(fallback.c.position == 1 + window % fallback.c.total)
        )
        if channel is not None:
            alternate = await candidates(session, settings, guild, limits, only_channel=channel)
            if alternate and (proof := await prove(session, settings, guild, alternate)):
                return alternate, proof, channel
    return batch, proof, None


def cleanup_token(guild: Guild, limits: Limits, selected: list[Candidate]) -> str:
    # Bind the confirmation to the actual rows, including their text and authors.
    # Never expose those fields to the operator.
    state = [scopes(guild)[2], limits.model_dump(), [asdict(row) for row in selected]]
    return hashlib.sha256(json.dumps(state, sort_keys=True).encode()).hexdigest()


async def recovery_authorized(
    session: AsyncSession, settings: Settings, page: Page, *, lock: bool
) -> bool:
    # Discovery can withdraw paging during the request. Read past the ORM
    # identity map and hold the capability stable only for actual deletion.
    query = select(Instance.capabilities).where(Instance.domain == page.origin)
    if lock:
        query = query.with_for_update(read=True, skip_locked=True)
    capabilities = await session.scalar(query)
    if not capabilities or CAPABILITY not in capabilities:
        return False
    actor = await session.get(User, (page.actor_id, page.actor_domain), populate_existing=True)
    if not actor or actor.disabled_at or actor.deleted_at or actor.suspended_until:
        return False
    try:
        await page.authorize(session, settings, actor)
    except HTTPException:
        return False
    return True


async def sweep_guild(
    session: AsyncSession, settings: Settings, guild: Guild, *, confirm: str | None = None
) -> int:
    limits = await effective_limits(session, guild)
    sequence = guild.last_event_seq
    _, proof, channel = await recoverable_batch(
        session, settings, guild, limits, automatic=confirm is None
    )
    if not proof:
        return 0
    page, confirmed = proof
    # Never hold the room lock over network traffic. Revalidate every mutable
    # condition under the same fence as event delivery before releasing charges.
    await lock_terminal_room(session, "guild", page.guild_id, page.origin)
    live = await session.get(
        Guild, (page.guild_id, page.origin), populate_existing=True, with_for_update=True
    )
    if live is None or live.last_event_seq != sequence:
        return 0
    await policy_lock(session)
    if limits != await effective_limits(session, live):
        return 0
    if not await recovery_authorized(session, settings, page, lock=True):
        return 0
    eligible = set(
        await candidates(session, settings, live, limits, lock=True, only_channel=channel)
    )
    verified = [item for item in confirmed if item in eligible]
    if confirm is not None and confirm != cleanup_token(live, limits, verified):
        raise ValueError("cleanup candidates changed, review the latest preview")
    selected = {item.id for item in verified}
    if selected:
        await discard_replica_messages(session, live, selected, {}, reason="rolling")
    return len(selected)


async def policy_lock(session: AsyncSession) -> None:
    await session.scalar(
        select(func.pg_advisory_xact_lock(func.hashtextextended("kaede-replica-policy", 0)))
    )


async def sweep(session: AsyncSession, settings: Settings) -> int:
    policy = ReplicaCachePolicy
    enabled = policy.limits["rolling"].as_boolean()
    if not await session.scalar(select(exists().where(enabled.is_(True)))):
        return 0
    # Sample across opted-in guilds so an unreachable origin cannot monopolize
    # every run. Bound both ORM materialization and network attempts.
    applies = policy.scope.in_(
        ["*", Guild.origin_domain, func.concat(Guild.id, "@", Guild.origin_domain)]
    )
    guilds = await session.scalars(
        select(Guild)
        .where(
            Guild.origin_domain != settings.domain,
            Guild.sync_status == "ready",
            Guild.unavailable.is_(False),
            exists().where(applies, enabled.is_(True)),
            ~exists().where(applies, enabled.is_(False)),
        )
        .order_by(func.random())
        .limit(4)
    )
    count = 0
    for guild in guilds:
        count += await sweep_guild(session, settings, guild)
        await session.commit()
    return count


async def preview_batch(
    session: AsyncSession, settings: Settings, guild: Guild, limits: Limits, *, current: bool
) -> dict[str, object]:
    key = (guild.id, guild.origin_domain)
    sequence = guild.last_event_seq
    batch, proof, channel = await recoverable_batch(session, settings, guild, limits)
    confirmed: list[Candidate] = []
    if proof:
        # Mirror the sweep's post-request checks without locking a preview or
        # replacing proposed policy limits with the currently saved ones.
        live = await session.get(Guild, key, populate_existing=True)
        if live is None:
            raise ValueError("remote guild replica not found")
        guild = live
        if current:
            limits = await effective_limits(session, guild)
        batch = await candidates(session, settings, guild, limits, only_channel=channel)
        if (
            batch
            and guild.last_event_seq == sequence
            and await recovery_authorized(session, settings, proof[0], lock=False)
        ):
            eligible = set(batch)
            confirmed = [item for item in proof[1] if item in eligible]
    usage = await session.get(FederationReplicaUsage, key, populate_existing=True)
    scope = scopes(guild)[2]
    if not limits.rolling:
        status = "rolling_disabled"
    elif guild.unavailable or guild.sync_status != "ready":
        status = "replica_unavailable"
    elif usage is None:
        status = "usage_unavailable"
    elif not batch:
        status = "no_eligible_messages"
    elif not confirmed:
        status = "recovery_unverified"
    else:
        status = "verified"
    result: dict[str, object] = {
        "guild": scope,
        "effective": limits.model_dump(),
        "message_rows": usage.message_rows if usage else None,
        "message_bytes": usage.message_bytes if usage else None,
        "candidates": len(batch),
        "candidate_bytes": sum(item.charge for item in batch),
        "verified": len(confirmed),
        "recoverable_bytes": sum(item.charge for item in confirmed),
        "status": status,
    }
    if current and confirmed:
        token = cleanup_token(guild, limits, confirmed)
        result["cleanup_command"] = f"kaede replica-policy {scope} clean --confirm {token}"
    return result


async def inspect_or_clean(
    session: AsyncSession, settings: Settings, scope: str, *, clean: bool, confirm: str | None
) -> dict[str, object]:
    validate_scope(scope, settings.domain)
    if "@" not in scope:
        raise ValueError("choose a qualified remote guild ID")
    identifier, origin = scope.split("@")
    guild = await session.get(Guild, (int(identifier), origin))
    if guild is None:
        raise ValueError("remote guild replica not found")
    if clean:
        if not confirm:
            raise ValueError("review the current policy with show before cleaning")
        removed = await sweep_guild(session, settings, guild, confirm=confirm)
        if not removed:
            raise ValueError("no verified messages remain, review the latest preview")
        await session.commit()
        return {"guild": scope, "removed": removed}
    if confirm is not None:
        raise ValueError("show does not accept confirmation")
    limits = await effective_limits(session, guild)
    return await preview_batch(session, settings, guild, limits, current=True)


async def policy_change(
    session: AsyncSession,
    settings: Settings,
    scope: str,
    proposed: Limits | None,
    confirm: str | None,
) -> dict[str, object]:
    validate_scope(scope, settings.domain)
    existing = await load_policies(session)
    previous_mode = existing.get(scope, Limits()).delivery
    proposed_mode = proposed.delivery if proposed else None
    if previous_mode != proposed_mode:
        if "@" not in scope:
            raise ValueError("delivery requires a qualified remote guild ID")
        from app.db.models import RemoteGuildMembershipIntent

        identifier, origin = scope.split("@")
        if confirm is not None:
            await policy_lock(session)
        if await session.get(Guild, (int(identifier), origin)) or await session.scalar(
            select(
                exists().where(
                    RemoteGuildMembershipIntent.guild_id == int(identifier),
                    RemoteGuildMembershipIntent.guild_domain == origin,
                )
            )
        ):
            raise ValueError("set delivery before joining the remote guild")
    updated = existing.copy()
    if proposed is None:
        updated.pop(scope, None)
    else:
        updated[scope] = proposed
    report = []
    guilds = await session.scalars(
        select(Guild)
        .where(Guild.origin_domain != settings.domain)
        .order_by(Guild.origin_domain, Guild.id)
    )
    for guild in guilds:
        if scope not in scopes(guild):
            continue
        limits = resolve(updated, guild)
        report.append(await preview_batch(session, settings, guild, limits, current=False))
    impact = {
        "scope": scope,
        "previous": existing[scope].model_dump() if scope in existing else None,
        "proposed": proposed.model_dump() if proposed else None,
        "next_batches": report,
    }
    # Do not invalidate an unrelated settings preview merely because a busy
    # channel received traffic that does not change the eviction impact.
    projected = [
        {k: v for k, v in item.items() if k not in {"message_rows", "message_bytes"}}
        for item in report
    ]
    token = hashlib.sha256(
        json.dumps({**impact, "next_batches": projected}, sort_keys=True).encode()
    ).hexdigest()
    if confirm is None:
        if existing == updated:
            return {**impact, "unchanged": True}
        return {**impact, "confirm": token}
    await policy_lock(session)
    if confirm != token or existing != await load_policies(session):
        raise ValueError("preview changed, review the updated policy impact before saving")
    if proposed is None:
        await session.execute(delete(ReplicaCachePolicy).where(ReplicaCachePolicy.scope == scope))
    else:
        query = insert(ReplicaCachePolicy).values(scope=scope, limits=proposed.model_dump())
        await session.execute(
            query.on_conflict_do_update(
                index_elements=["scope"], set_={"limits": query.excluded.limits}
            )
        )
    await session.commit()
    return {**impact, "saved": True}
