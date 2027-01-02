"""Permission-bound guild reads. No import, message or profile writes."""

from __future__ import annotations

import contextlib
import json
import secrets
from dataclasses import dataclass
from typing import Literal

from fastapi import HTTPException
from sqlalchemy import exists, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from app.chat.channel_access import load_channel_access, lock_local_channel_mutation
from app.chat.e2ee import validate_message_encryption_policy
from app.chat.forwarding import validate_forward_snapshot
from app.chat.message_flags import MESSAGE_FLAG_IS_CROSSPOST
from app.chat.payloads import message_payload, poll_payloads_for_messages, user_payload
from app.chat.permissions import calculate_permissions
from app.chat.reaction_payloads import reaction_payloads_for_messages
from app.core.channel_types import GUILD_MESSAGE_CHANNEL_TYPES
from app.core.permissions import Permission
from app.core.settings import Settings
from app.core.types import MAX_SNOWFLAKE, EntityRef
from app.db.models import Channel, E2EEControlRecord, Guild, Message, User
from app.federation.client import FederationRequestBusy, signed_request
from app.federation.dm_history import history_media_path
from app.federation.history import _validate_history_message
from app.federation.network import (
    FederationNetworkError,
    decode_federation_response_json,
    peer_advertises,
)
from app.federation.replica_storage import eviction_floor
from app.federation.replication import profile_from_user
from app.media.service import attachments_for_messages

CAPABILITY = "guild-history-page/1"
UNAVAILABLE = "FEDERATED_GUILD_HISTORY_UNAVAILABLE"
Direction = Literal["latest", "before", "after", "around"]


@dataclass(frozen=True)
class Page:
    guild_id: int
    channel_id: int
    origin: str
    actor_id: int
    actor_domain: str
    direction: Direction
    cursor: int | None
    limit: int
    nonce: str

    def binding(self) -> dict[str, str]:
        return {
            "guild_id": str(self.guild_id),
            "channel_id": str(self.channel_id),
            "origin": self.origin,
            "requester_id": str(self.actor_id),
            "requester_domain": self.actor_domain,
            "direction": self.direction,
            "limit": str(self.limit),
            "nonce": self.nonce,
            **({"cursor": str(self.cursor)} if self.cursor is not None else {}),
        }

    def query(self) -> dict[str, str]:
        return {
            k: v for k, v in self.binding().items() if k not in {"guild_id", "channel_id", "origin"}
        }

    async def authorize(self, session: AsyncSession, settings: Settings, actor: User) -> Channel:
        ref = EntityRef(f"{self.channel_id}@{self.origin}")
        access = await load_channel_access(session, settings, actor, ref)
        access = await lock_local_channel_mutation(session, settings, access)
        guild, channel = access.guild, access.channel
        if (
            guild is None
            or (guild.id, guild.origin_domain) != (self.guild_id, self.origin)
            or guild.unavailable
            or channel.type not in GUILD_MESSAGE_CHANNEL_TYPES
            or (actor.id, actor.origin_domain) != (self.actor_id, self.actor_domain)
        ):
            raise HTTPException(404, detail={"code": "CHANNEL_NOT_FOUND"})
        permissions, _ = await calculate_permissions(session, guild, actor, channel=channel)
        required = Permission.VIEW_CHANNEL | Permission.READ_MESSAGE_HISTORY
        if permissions & required != required:
            raise HTTPException(403, detail={"code": "KAED_FED_HISTORY_REVOKED"})
        return channel

    def check_range(self, ids: list[int]) -> None:
        if len(ids) > self.limit or ids != sorted(set(ids), reverse=True):
            raise ValueError("invalid history order")
        if self.cursor is None:
            if self.direction != "latest":
                raise ValueError("missing history cursor")
        elif (
            self.direction == "latest"
            or (self.direction == "before" and any(i >= self.cursor for i in ids))
            or (self.direction == "after" and any(i <= self.cursor for i in ids))
        ):
            raise ValueError("invalid history range")
        elif self.direction == "around":
            older = sum(i < self.cursor for i in ids)
            if older > self.limit // 2 or len(ids) - older > (self.limit + 1) // 2:
                raise ValueError("invalid history split")


def check_encryption(channel: Channel, body: dict[str, object]) -> None:
    validate_message_encryption_policy(
        channel.encryption_mode,
        content=body.get("content"),
        e2ee=body.get("e2ee"),
        policy_generation=channel.encryption_policy_generation,
        policy_epoch=channel.encryption_epoch,
        policy_group_id=channel.encryption_group_id,
    )


async def serve_page(session: AsyncSession, settings: Settings, page: Page) -> dict[str, object]:
    if (page.cursor is None) != (
        page.direction == "latest"
    ) or page.limit > settings.federation_history_page_messages:
        raise HTTPException(400, detail={"code": "INVALID_PAGINATION"})
    actor = await session.get(User, (page.actor_id, page.actor_domain))
    if actor is None or actor.is_local or page.origin != settings.domain:
        raise HTTPException(404, detail={"code": "CHANNEL_NOT_FOUND"})
    channel = await page.authorize(session, settings, actor)
    if not channel.remote_history_reads:
        raise HTTPException(409, detail={"code": "KAED_FED_INTERACTIVE_HISTORY_DISABLED"})
    query = select(Message).where(
        Message.channel_id == page.channel_id,
        Message.channel_domain == page.origin,
        Message.origin_domain == page.origin,
        Message.id >= channel.created_floor_id,
        Message.deleted_at.is_(None),
        ~exists(
            select(E2EEControlRecord.id).where(
                E2EEControlRecord.id == Message.id,
                E2EEControlRecord.origin_domain == Message.origin_domain,
            )
        ),
    )
    if page.direction == "around" and page.cursor is not None:
        rows = list(
            await session.scalars(
                query.where(Message.id >= page.cursor)
                .order_by(Message.id)
                .limit((page.limit + 1) // 2)
            )
        )
        rows.reverse()
        rows.extend(
            await session.scalars(
                query.where(Message.id < page.cursor)
                .order_by(Message.id.desc())
                .limit(page.limit // 2)
            )
        )
    else:
        if page.cursor is not None:
            query = query.where(
                Message.id < page.cursor if page.direction == "before" else Message.id > page.cursor
            )
        order = Message.id.asc() if page.direction == "after" else Message.id.desc()
        rows = list(await session.scalars(query.order_by(order).limit(page.limit)))
        if page.direction == "after":
            rows.reverse()
    refs = {(m.id, m.origin_domain) for m in rows}
    attachments = await attachments_for_messages(session, refs)
    polls = await poll_payloads_for_messages(session, refs, viewer=actor)
    reactions = await reaction_payloads_for_messages(session, refs, viewer=actor)
    authors = await users_by_ref(session, {(m.author_id, m.author_domain) for m in rows})
    messages: list[dict[str, object]] = []
    result: dict[str, object] = {"request": page.binding(), "messages": messages}
    size = len(json.dumps(result))
    for row in rows:
        author = authors[(row.author_id, row.author_domain)]
        body = message_payload(
            row,
            author,
            attachments.get((row.id, row.origin_domain), []),
            poll=polls.get((row.id, row.origin_domain)),
            include_forward_source=True,
        )
        try:
            check_encryption(channel, body)
        except ValueError as error:
            raise HTTPException(
                409, detail={"code": "KAED_FED_HISTORY_ENCRYPTION_BOUNDARY"}
            ) from error
        body["reaction_counts"], body["reacted_emoji"] = reactions.get(
            (row.id, row.origin_domain), ({}, [])
        )
        body["history_author"] = profile_from_user(author)
        body.pop("author", None)
        body.pop("client_nonce", None)
        size += len(json.dumps(body)) + 2
        if size > settings.federation_history_page_bytes:
            raise HTTPException(413, detail={"code": "KAED_FED_HISTORY_PAGE_LIMIT"})
        messages.append(body)
    from app.federation.subscriptions import warm_after_read

    # Jumping to an old mention can leave newer checkpoints unread.
    # Only the live page catches up to the head before resuming delivery.
    if page.direction == "latest":
        await warm_after_read(
            session, page.guild_id, page.origin, page.actor_domain, page.channel_id
        )
    return result


async def users_by_ref(
    session: AsyncSession, refs: set[tuple[int, str]]
) -> dict[tuple[int, str], User]:
    if not refs:
        return {}
    return {
        (u.id, u.origin_domain): u
        for u in await session.scalars(
            select(User).where(tuple_(User.id, User.origin_domain).in_(refs))
        )
    }


def validate_page(
    response: object, page: Page, channel: Channel, settings: Settings
) -> list[dict[str, object]]:
    if not isinstance(response, dict) or response.get("request") != page.binding():
        raise ValueError("invalid guild history binding")
    messages = response.get("messages")
    if not isinstance(messages, list) or len(messages) > page.limit:
        raise ValueError("invalid guild history length")
    ids = []
    result = []
    for raw in messages:
        identifier, body = _validate_history_message(
            raw,
            guild_origin=page.origin,
            guild_id=page.guild_id,
            channel_id=page.channel_id,
            channel_type=channel.type,
            after=0,
            upper_bound=MAX_SNOWFLAKE,
            attachment_max_bytes=settings.media_max_attachment_bytes,
        )
        if identifier < channel.created_floor_id:
            raise ValueError("message precedes channel")
        ids.append(identifier)
        check_encryption(channel, body)
        counts = body.get("reaction_counts", {})
        reacted = body.get("reacted_emoji", [])
        if (
            not isinstance(counts, dict)
            or not isinstance(reacted, list)
            or any(
                type(value) is not int or not 0 < value <= MAX_SNOWFLAKE
                for value in counts.values()
            )
            or any(not isinstance(emoji, str) or emoji not in counts for emoji in reacted)
        ):
            raise ValueError("invalid reaction summary")
        for attachment in body["attachments"]:
            for field in (
                "history_media_url",
                "history_h264_url",
                "private_media_url",
                "url",
                "object_key",
            ):
                attachment.pop(field, None)
            if attachment.get("encryption_mode", "plaintext") != channel.encryption_mode:
                raise ValueError("attachment encryption mismatch")
            attachment_ref = (int(attachment["id"]), str(attachment["origin_domain"]))
            if attachment_ref[1] != settings.domain:
                for variant, key in (
                    ("original", "history_media_url"),
                    ("h264", "history_h264_url"),
                ):
                    if variant == "h264" and "h264" not in attachment["variants"]:
                        continue
                    attachment[key] = history_media_path(
                        settings,
                        conversation_ref=(page.channel_id, page.origin),
                        message_ref=(identifier, page.origin),
                        attachment_ref=attachment_ref,
                        variant=variant,
                        guild_channel=True,
                    )
        body["history_transient"] = True
        # The peer needs the source to validate the forward. Readers only
        # receive the validated snapshot, including decoded voice durations.
        snapshot = body.pop("forward_snapshot", None)
        body["message_snapshots"] = (
            [{"message": validate_forward_snapshot(snapshot, federation=True)}]
            if snapshot is not None
            else []
        )
        if not int(body.get("flags") or 0) & MESSAGE_FLAG_IS_CROSSPOST:
            for field in (
                "forwarded_message_id",
                "forwarded_message_domain",
                "forwarded_message_ref",
                "forwarded_channel_id",
                "forwarded_channel_domain",
            ):
                body[field] = None
        for field in (
            "history_checkpoint",
            "history_author",
            "author",
            "reactions",
            "poll_votes",
            "pin",
            "client_nonce",
            "decrypted_content",
            "decrypted_attachments",
            "decrypted_allowed_mentions",
            "decrypted_forward_snapshot",
            "e2ee_verified",
            "referenced_message",
            "forwarded_message",
            "delivery_status",
            "history_page_complete",
            "history_page_error_code",
            "history_page_retry_after_ms",
        ):
            body.pop(field, None)
        result.append(body)
    page.check_range(ids)
    return result


def needs_page(
    boundary: int | None,
    local: list[dict[str, object]],
    direction: Direction,
    cursor: int | None,
    limit: int,
) -> bool:
    ids = [int(str(item["id"])) for item in local]
    if direction == "around" and cursor not in ids:
        return True
    if boundary is not None and (
        not ids
        or min(ids) <= boundary
        or (direction == "after" and cursor is not None and cursor < boundary)
    ):
        return True
    # A replica with no bulk grant may have only the post-join live tail.
    return not ids or len(ids) < limit and direction in {"before", "around", "after"}


def unavailable(local: list[dict[str, object]]) -> list[dict[str, object]]:
    if not local:
        raise HTTPException(503, detail={"code": UNAVAILABLE, "retry_after_ms": 2000})
    local[-1]["history_page_error_code"] = UNAVAILABLE
    local[-1]["history_page_retry_after_ms"] = 2000
    return local


async def read_gap(
    session: AsyncSession,
    settings: Settings,
    guild: Guild,
    channel: Channel,
    actor: User,
    local: list[dict[str, object]],
    before: EntityRef | None,
    after: EntityRef | None,
    around: EntityRef | None,
    limit: int,
) -> list[dict[str, object]]:
    direction: Direction = (
        "before" if before else "after" if after else "around" if around else "latest"
    )
    mode = getattr(channel, "federation_delivery", None)
    had_checkpoints = any(item.get("history_checkpoint") for item in local)
    if mode:
        local = (
            []
            if mode == "proxy"
            else [item for item in local if not item.get("history_checkpoint")]
        )
        if mode == "proxy":
            from app.federation.subscriptions import CAPABILITY as SUBSCRIPTIONS

            if channel.encryption_mode != "plaintext" or not await peer_advertises(
                session, guild.origin_domain, SUBSCRIPTIONS
            ):
                return unavailable([])
    anchor = before or after or around
    cursor = None
    if anchor is not None:
        cursor, origin = anchor.resolve(settings.domain)
        if origin != guild.origin_domain:
            return local
    # An "after" cursor may point inside history that was never imported.
    # Even a full local tail is incomplete when the anchor is missing.
    missing_anchor = (
        direction == "after"
        and cursor is not None
        and not await session.scalar(
            select(
                exists().where(
                    Message.id == cursor,
                    Message.origin_domain == guild.origin_domain,
                    Message.channel_id == channel.id,
                    Message.channel_domain == guild.origin_domain,
                )
            )
        )
    )
    floor = eviction_floor(guild, channel)
    snapshot_head = getattr(channel, "replica_snapshot_through_id", None)
    boundary = max(snapshot_head or 0, floor or 0)
    local_ready = not had_checkpoints and not missing_anchor and guild.sync_status == "ready"
    # An older home does not send history heads. Preserve its empty live
    # probe, but never infer continuity between two stored messages.
    if (
        local_ready
        and mode in {None, "selective"}
        and direction == "after"
        and cursor is not None
        and (floor is None or cursor > floor)
        and cursor >= (snapshot_head or 0)
        and (
            snapshot_head is not None
            or (
                not local
                and channel.last_message_domain == guild.origin_domain
                and channel.last_message_id == cursor
            )
        )
    ):
        return local
    ids = [int(str(item["id"])) for item in local]
    # Selective delivery stores a checkpoint for each omitted message. A
    # contiguous older page needs no lease renewal, unlike the latest page.
    if (
        local_ready
        and snapshot_head is not None
        and (mode is None or (mode == "selective" and direction in {"before", "around"}))
    ):
        if direction in {"before", "latest"} and boundary == 0:
            if local and len(local) < limit:
                local[-1]["history_page_complete"] = True
            return local
        if direction == "around" and cursor is not None and cursor in ids:
            enough_older = sum(mid < cursor for mid in ids) == limit // 2
            if boundary == 0 or (min(ids) > boundary and enough_older):
                if boundary == 0 and not enough_older:
                    local[-1]["history_page_complete"] = True
                return local
    snapshot_gap = (
        snapshot_head is not None
        and snapshot_head > 0
        and (
            not ids
            or min(ids) <= snapshot_head
            or (direction == "after" and cursor is not None and cursor < snapshot_head)
        )
    )
    renew = mode == "selective" and direction == "latest" and channel.encryption_mode == "plaintext"
    gap = (
        had_checkpoints
        or missing_anchor
        or snapshot_gap
        or needs_page(floor, local, direction, cursor, limit)
    )
    if not renew and not gap:
        # A short live tail can be followed by uncached history. Defer the
        # network round trip until the user explicitly scrolls back.
        if direction == "latest" and 0 < len(local) < limit:
            if await peer_advertises(session, guild.origin_domain, CAPABILITY):
                local[-1]["history_page_complete"] = False
            elif boundary:
                return unavailable(local)
        return local
    # A failed lease renewal alone doesn't make a full local page incomplete.
    # A short tail needs an explicit empty snapshot head and no eviction.
    renewal_only = (
        renew
        and local_ready
        and not gap
        and (len(local) == limit or (snapshot_head == 0 and floor is None))
    )
    if not await peer_advertises(session, guild.origin_domain, CAPABILITY):
        if mode == "proxy":
            return unavailable([])
        if renewal_only:
            return local
        if direction == "latest" and not boundary and channel.last_message_id is None:
            return local
        return unavailable(local)
    page = Page(
        guild.id,
        channel.id,
        guild.origin_domain,
        actor.id,
        actor.origin_domain,
        direction,
        cursor,
        limit,
        secrets.token_urlsafe(24),
    )
    sequence = guild.last_event_seq
    response = None
    busy = False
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
    except FederationRequestBusy:
        busy = True
    except FederationNetworkError:
        pass
    # No room lock is held across the network. Refresh permissions and fail closed
    # if local events (including edits and deletes) raced the request.
    from app.federation.terminal_rooms import lock_terminal_room

    await lock_terminal_room(session, "guild", page.guild_id, page.origin)
    live = await session.scalar(
        select(Guild)
        .where(Guild.id == page.guild_id, Guild.origin_domain == page.origin)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    # Older Kaede routers use HTTP_404 for an unmatched path. Only that
    # response may fall back to authorized local rows. Channel denials and
    # ambiguous or malformed replies must still fail closed.
    if response is not None and response.status_code == 404:
        with contextlib.suppress(FederationNetworkError):
            error = decode_federation_response_json(response, max_response_bytes=4096)
            if isinstance(error, dict) and error.get("code") == "HTTP_404":
                response = None
    if live is None or response is not None and response.status_code in {403, 404, 410}:
        raise HTTPException(404, detail={"code": "CHANNEL_NOT_FOUND"})
    session.expire(channel)
    await page.authorize(session, settings, actor)
    # A moving replica needs a fresh authorized read, even with local rows.
    # Signal the same bounded client retry as a saturated local reader.
    changed = live.last_event_seq != sequence
    if changed or (busy and not local):
        raise HTTPException(
            503,
            detail={
                "code": UNAVAILABLE,
                "reason": "local_busy",
                "retry_after_ms": 500 if changed else 1000,
            },
        )
    if response is None or response.status_code != 200:
        if renewal_only and (
            response is None or response.status_code in {409, 429} or response.status_code >= 500
        ):
            return local
        if (
            response is not None
            and response.status_code == 409
            and mode != "proxy"
            and direction == "latest"
            and not boundary
            and channel.last_message_id is None
        ):
            return local
        return unavailable(local)
    try:
        data = decode_federation_response_json(
            response, max_response_bytes=settings.federation_history_page_bytes
        )
        rows = validate_page(data, page, channel, settings)
    except (FederationNetworkError, ValueError, TypeError, OverflowError, KeyError):
        return unavailable(local)
    # Use the signed request's logical window. Sparse retained anchors must not
    # shift the cursor, resurrect deleted messages or replace authority edits.
    ids = [int(str(row["id"])) for row in rows]
    hidden = (
        set(
            await session.scalars(
                select(Message.id).where(
                    Message.id.in_(ids),
                    Message.origin_domain == page.origin,
                    (Message.deleted_at.is_not(None) | Message.safety_state.is_not(None)),
                )
            )
        )
        if ids
        else set()
    )
    authors = await users_by_ref(
        session, {(int(str(r["author_id"])), str(r["author_domain"])) for r in rows}
    )
    retained = {(int(str(r["id"])), str(r["origin_domain"])): r for r in local}
    result = []
    for row in rows:
        key = (int(str(row["id"])), str(row["origin_domain"]))
        if key[0] in hidden:
            continue
        existing = retained.get(key)
        if (
            existing is not None
            and not row.get("safety_state")
            and existing.get("author_id") == row.get("author_id")
            and existing.get("author_domain") == row.get("author_domain")
            and (existing.get("edited_at") == row.get("edited_at") or row.get("edited_at") is None)
        ):
            result.append(existing)
            continue
        author = authors.get((int(str(row["author_id"])), str(row["author_domain"])))
        row["author"] = (
            user_payload(author) if author is not None and not row.get("webhook") else None
        )
        result.append(row)
    if hidden and not result and len(rows) == limit:
        # No safe row can carry the next cursor. Never signal end of history.
        return unavailable([])
    if result and direction != "around":
        result[-1]["history_page_complete"] = len(rows) < limit
    return result
