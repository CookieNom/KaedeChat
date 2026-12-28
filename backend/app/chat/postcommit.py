from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

import structlog
from redis.asyncio import Redis
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session, SessionTransaction

from app.chat.events import publish_dispatch

log = structlog.get_logger()
_PENDING_EVICTIONS = "kaede_pending_evictions"
_LISTENERS_INSTALLED = "kaede_postcommit_listeners_installed"
_PENDING_DISPATCHES = "kaede_pending_dispatches"
_COMMITTED_DISPATCHES = "kaede_committed_dispatches"
_PENDING_FEDERATION_WAKES = "kaede_pending_federation_wakes"
_COMMITTED_FEDERATION_WAKES = "kaede_committed_federation_wakes"


@dataclass(frozen=True, slots=True)
class PostCommitDispatch:
    topic: str
    event_type: str
    data: dict[str, Any]
    audience_user_refs: tuple[str, ...] | None = None


def _transaction(session: Session) -> SessionTransaction:
    return session.get_nested_transaction() or session.get_transaction() or session.begin()


def _after_commit(session: Session) -> None:
    transaction = _transaction(session)
    evictions = session.info.get(_PENDING_EVICTIONS, {})
    batches = evictions.pop(transaction, [])
    if batches and transaction.nested:
        evictions.setdefault(transaction.parent, []).extend(batches)
    else:
        for batch in batches:
            log.info("replica_history_evicted", **batch)
    for pending_key, committed_key, factory in (
        (_PENDING_DISPATCHES, _COMMITTED_DISPATCHES, list),
        (_PENDING_FEDERATION_WAKES, _COMMITTED_FEDERATION_WAKES, set),
    ):
        scopes = session.info.get(pending_key, {})
        pending = scopes.pop(transaction, factory())
        if not pending:
            continue
        target = (
            scopes.setdefault(transaction.parent, factory())
            if transaction.nested
            else session.info.setdefault(committed_key, factory())
        )
        if isinstance(target, list):
            target.extend(pending)
        else:
            target.update(pending)


def _after_transaction_end(session: Session, transaction: SessionTransaction) -> None:
    # Released savepoints were merged by after_commit; rollback/close discards
    # only the ended scope, preserving events queued by its outer transaction.
    for key in (_PENDING_DISPATCHES, _PENDING_FEDERATION_WAKES, _PENDING_EVICTIONS):
        session.info.get(key, {}).pop(transaction, None)


def _sync_session(session: AsyncSession) -> Session | None:
    sync_session = getattr(session, "sync_session", None)
    return sync_session if isinstance(sync_session, Session) else None


def _install_listeners(session: AsyncSession) -> Session | None:
    sync_session = _sync_session(session)
    if sync_session is None:
        # Lightweight service-unit fixtures may supply a protocol-compatible
        # mock instead of SQLAlchemy's AsyncSession. Production dependencies
        # always provide the real transaction-bearing session.
        return None
    if sync_session.info.get(_LISTENERS_INSTALLED):
        return sync_session
    event.listen(sync_session, "after_commit", _after_commit)
    event.listen(sync_session, "after_transaction_end", _after_transaction_end)
    sync_session.info[_LISTENERS_INSTALLED] = True
    return sync_session


def queue_postcommit_dispatch(
    session: AsyncSession,
    topic: str,
    event_type: str,
    data: dict[str, Any],
    *,
    audience_user_refs: Sequence[str] | None = None,
) -> None:
    """Queue a gateway projection in the caller's current SQL transaction.

    The queue moves to the publishable set only from SQLAlchemy's
    ``after_commit`` hook. A rollback therefore cannot leak an event for state
    that never became authoritative.
    """

    sync_session = _install_listeners(session)
    if sync_session is None:
        return
    audience = tuple(dict.fromkeys(audience_user_refs)) if audience_user_refs else None
    sync_session.info.setdefault(_PENDING_DISPATCHES, {}).setdefault(
        _transaction(sync_session), []
    ).append(
        PostCommitDispatch(
            topic=topic,
            event_type=event_type,
            data=data,
            audience_user_refs=audience,
        )
    )


def queue_postcommit_federation_wakes(
    session: AsyncSession,
    destinations: Sequence[str],
) -> None:
    """Wake durable federation outboxes only after their SQL commit."""

    sync_session = _install_listeners(session)
    if sync_session is None:
        return
    sync_session.info.setdefault(_PENDING_FEDERATION_WAKES, {}).setdefault(
        _transaction(sync_session), set()
    ).update(destinations)


async def publish_committed_dispatches(session: AsyncSession, redis: Redis) -> int:
    """Publish every committed request dispatch as a best-effort projection."""

    sync_session = _sync_session(session)
    if sync_session is None:
        return 0
    queued = list(sync_session.info.pop(_COMMITTED_DISPATCHES, []))
    for item in queued:
        await publish_dispatch(
            redis,
            item.topic,
            item.event_type,
            item.data,
            audience_user_refs=item.audience_user_refs,
        )
    destinations = set(sync_session.info.pop(_COMMITTED_FEDERATION_WAKES, set()))
    if destinations:
        from app.core.task_wake import wake_federation_destinations

        await wake_federation_destinations(destinations)
    return len(queued) + len(destinations)


def queue_eviction_log(
    session: AsyncSession, *, guild_id: int, origin: str, reason: str, messages: int, staged: int
) -> None:
    sync = _install_listeners(session)
    if sync is None or not (messages or staged):
        return
    sync.info.setdefault(_PENDING_EVICTIONS, {}).setdefault(_transaction(sync), []).append(
        dict(guild_id=str(guild_id), origin=origin, reason=reason, messages=messages, staged=staged)
    )
