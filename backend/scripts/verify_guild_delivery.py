"""Compare negotiated delivery on a disposable alpha/beta federation fixture."""

import asyncio
import base64
import json
import os
import secrets
import sys
import time
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, NamedTuple

import httpx
from redis.asyncio import Redis
from sqlalchemy import Text, exists, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.settings import get_settings
from app.db.base import Base
from app.db.models import (
    Attachment,
    Channel,
    FederationEvent,
    FederationOutbox,
    FederationReplicaUsage,
    Guild,
    GuildSubscription,
    Message,
    MessageProjection,
    ReadState,
    RemoteMediaCache,
)
from app.db.session import create_engine_and_sessionmaker
from app.federation.cache_policy import Limits
from app.federation.delivery import MAX_QUEUE_AGE, expire_stale_outbox
from app.federation.guild_pages import UNAVAILABLE
from app.federation.rolling_cache import inspect_or_clean, policy_change, sweep
from app.media.storage import S3Storage
from scripts.verification import require
from scripts.verify_federation import (
    ALPHA_DATABASE_URL,
    ALPHA_URL,
    BETA_DATABASE_URL,
    BETA_DRAGONFLY_URL,
    BETA_URL,
    drain_peer_outbox,
    entity_ref,
    hold_outbox_delivery,
    login,
    seed_user,
    wait_for,
)


async def request(response: httpx.Response) -> Any:
    response.raise_for_status()
    return response.json()


class Traffic(NamedTuple):
    idle_bytes: int
    warm_bytes: int
    reopened_bytes: int
    catch_up_ms: int
    projection_count: int
    max_projection_delay_ms: int
    quota_growth_bytes: int
    message_row_bytes: int
    local_send_ms: dict[str, float]


async def check_no_body(s: AsyncSession, marker: str) -> None:
    # Include inboxes and side effects such as notification,
    # search and retry records, including newly added tables.
    for table, relation in Base.metadata.tables.items():
        query = select(
            exists(
                select(1)
                .select_from(relation)
                .where(func.to_jsonb(relation.table_valued()).cast(Text).contains(marker))
            )
        )
        require(not await s.scalar(query), f"retained body in {table}")


async def check_broker_storage(full: bytes, proxy: bytes) -> None:
    # Backups include caches and retry state as well as gateway and worker
    # streams. Inspect logical values because a serialized dump can compress them.
    found_control = False
    types: set[bytes] = set()
    async with Redis.from_url(BETA_DRAGONFLY_URL) as broker:
        async for key in broker.scan_iter(count=256):
            require(proxy not in key, "proxy content retained in a subscriber key")
            kind = await broker.type(key)
            if kind == b"none":  # Expired during SCAN.
                continue
            types.add(kind)
            values: list[bytes] = []
            if kind == b"stream":
                for _, fields in await broker.xrange(key):
                    if key.startswith(b"dispatch:stream:") and any(
                        full in value for value in fields.values()
                    ):
                        found_control = True
                    values.extend(fields)
                    values.extend(fields.values())
            elif kind == b"string":
                values.append(await broker.get(key) or b"")
            elif kind == b"hash":
                entries = await broker.hgetall(key)
                values.extend(entries)
                values.extend(entries.values())
            elif kind == b"list":
                values.extend(await broker.lrange(key, 0, -1))
            elif kind == b"set":
                values.extend(await broker.smembers(key))
            elif kind == b"zset":
                values.extend(await broker.zrange(key, 0, -1))
            else:
                raise AssertionError("Uninspected subscriber broker data type")
            require(
                all(proxy not in value for value in values),
                "proxy content retained in subscriber broker data",
            )
    require(found_control, "fully replicated message missing from subscriber replay streams")
    print("PASS proxy broker storage check", sorted(types), flush=True)


async def probe(mode: Literal["selective", "proxy", "full"], marker: str) -> Traffic:
    settings = get_settings()
    require(
        settings.environment != "production" and settings.domain == "alpha.localhost",
        "Use the isolated alpha test fixture",
    )
    cfg = settings.model_copy(update={"domain": "beta.localhost"})
    db, sessions = create_engine_and_sessionmaker(BETA_DATABASE_URL)
    authority, homes = create_engine_and_sessionmaker(ALPHA_DATABASE_URL)
    username = "rollingowner" if mode == "full" else "tester" + secrets.token_hex(4)
    uid = 9_000_000_010_000 + secrets.randbelow(100000)
    await seed_user(ALPHA_DATABASE_URL, "alpha.localhost", uid, username)
    bob_id = 9_000_000_000_002
    await seed_user(BETA_DATABASE_URL, "beta.localhost", bob_id, "bob")
    async with (
        httpx.AsyncClient(base_url=ALPHA_URL, timeout=25) as alpha,
        httpx.AsyncClient(base_url=BETA_URL, timeout=25) as beta,
    ):
        alice = await login(alpha, username, "alpha.localhost")
        bob = await login(beta, "bob", "beta.localhost")
        guild = await request(
            await alpha.post("/api/v1/guilds", headers=alice, json={"name": "Probe " + mode})
        )
        scope = entity_ref(guild)
        channel = guild["channels"][0]
        ref = entity_ref(channel)
        path = f"/api/v1/channels/{ref}"
        print("created", scope, ref, mode, flush=True)
        if mode != "full":
            async with sessions() as s:
                policy = Limits(delivery=mode)
                pending = await policy_change(s, cfg, scope, policy, None)
                await policy_change(s, cfg, scope, policy, str(pending["confirm"]))
        await request(
            await alpha.put(
                f"{path}/remote-history-reads", params={"enabled": "true"}, headers=alice
            )
        )
        readers = [bob]
        if mode == "proxy":
            for i in range(7):
                name = "reader" + secrets.token_hex(4)
                await seed_user(BETA_DATABASE_URL, "beta.localhost", 9_000_000_010_000 + i, name)
                readers.append(await login(beta, name, "beta.localhost"))
        invite = await request(
            await alpha.post(
                f"/api/v1/guilds/{scope}/invites",
                headers=alice,
                json={"channel_id": channel["id"], "max_uses": len(readers)},
            )
        )
        for reader in readers:
            await request(
                await beta.post(f"/api/v1/invites/{invite['code']}@alpha.localhost", headers=reader)
            )
        print("joined", flush=True)

        # Keep the local sender independent of remote memberships and send limits.
        local_name = "local" + mode
        local_id = 9_000_000_020_000 + ("full", "selective", "proxy").index(mode)
        await seed_user(BETA_DATABASE_URL, "beta.localhost", local_id, local_name)
        sender = await login(beta, local_name, "beta.localhost")
        local_guild = await request(
            await beta.post("/api/v1/guilds", headers=sender, json={"name": "Local " + mode})
        )
        local_ref = entity_ref(local_guild["channels"][0])
        local_ms: dict[str, float] = {}

        async def local_send(phase: str) -> None:
            content = "Local chat " + phase
            started = time.perf_counter()
            result = await request(
                await beta.post(
                    f"/api/v1/channels/{local_ref}/messages",
                    headers=sender,
                    json={"content": content, "client_nonce": secrets.token_hex(12)},
                )
            )
            local_ms[phase] = round(1000 * (time.perf_counter() - started), 1)
            require(
                result["content"] == content and result["origin_domain"] == "beta.localhost",
                "local chat send failed during federation delivery",
            )

        # Quota charges include a minimum per row, even for body-free checkpoints.
        async def quota_bytes() -> int:
            async with sessions() as s:
                usage = await s.get(FederationReplicaUsage, (int(guild["id"]), "alpha.localhost"))
                if usage is None:
                    raise AssertionError("missing subscriber usage")
                return usage.message_bytes

        initial_bytes = await quota_bytes()
        await local_send("baseline")
        sent_ids: list[str] = []

        async def send(i: int) -> dict[str, Any]:
            await asyncio.sleep(0.5)
            message = dict(
                await request(
                    await alpha.post(
                        path + "/messages",
                        headers=alice,
                        json={
                            "content": f"{marker} {i} "
                            + ("abcd" * 350)
                            + " <@9000000000002@beta.localhost>",
                            "mention_user_ids": ["9000000000002@beta.localhost"],
                            "client_nonce": "mode-" + secrets.token_hex(8),
                        },
                    )
                )
            )

            sent_ids.append(message["id"])
            return message

        async def measure(expected_id: str) -> tuple[list[Any], int]:
            # A worker can already hold the destination lock. An empty drain
            # is not evidence that its transaction reached the other peer.
            async def delivered() -> bool:
                await drain_peer_outbox(ALPHA_DATABASE_URL, settings, "beta.localhost")
                async with sessions() as s:
                    return bool(
                        await s.scalar(
                            text(
                                "SELECT EXISTS(SELECT 1 FROM messages "
                                "WHERE id=:id AND origin_domain='alpha.localhost' "
                                "AND channel_id=:cid)"
                            ),
                            {"id": int(expected_id), "cid": int(channel["id"])},
                        )
                    )

            started = time.perf_counter()
            await wait_for(delivered, bool, f"{mode} delivery did not settle", poll_seconds=0.5)
            elapsed = round((time.perf_counter() - started) * 1000)
            async with sessions() as s:
                res = (
                    await s.execute(
                        text(
                            "SELECT event_type, sum(envelope_bytes), count(*) "
                            "FROM federation_events WHERE envelope->'context'->>'guild_id'=:id "
                            "AND origin_domain='alpha.localhost' "
                            "AND event_type IN ('guild.message.create', 'guild.message.committed', "
                            "'guild.event.redacted') AND COALESCE("
                            "envelope #>> '{content,message,id}', "
                            "envelope #>> '{content,checkpoint,id}') = ANY(CAST(:ids AS text[])) "
                            "GROUP BY event_type"
                        ),
                        {"id": guild["id"], "ids": sent_ids},
                    )
                ).all()
                rows = (
                    await s.execute(
                        text(
                            "SELECT id, history_checkpoint, content IS NULL, "
                            "jsonb_array_length(mention_user_refs), pg_column_size(m) "
                            "FROM messages m WHERE channel_id=:cid "
                            "AND origin_domain='alpha.localhost' "
                            "AND id = ANY(CAST(:ids AS bigint[])) ORDER BY id"
                        ),
                        {"cid": int(channel["id"]), "ids": [int(mid) for mid in sent_ids]},
                    )
                ).all()
                print("settle ms", elapsed, "received envelopes", res, "messages", rows, flush=True)
                require(len(rows) == len(sent_ids), "missing subscriber message rows")
                require(sum(row[2] for row in res) == len(sent_ids), "wrong envelope count")
                return list(rows), sum(int(row[1]) for row in res)

        async def sample(phase: str, expected_id: str) -> tuple[list[Any], int]:
            delivery: tuple[list[Any], int]
            delivery, _ = await asyncio.gather(measure(expected_id), local_send(phase))
            return delivery

        read_key = (bob_id, "beta.localhost", int(channel["id"]), "alpha.localhost")

        async def check_mentions() -> None:
            # Wait for the subscriber's worker, not just the inbox commit.
            async def count() -> int:
                async with sessions() as s:
                    state = await s.get(ReadState, read_key)
                    return state.mention_count if state else 0

            started = time.perf_counter()
            actual = await wait_for(
                count,
                lambda n: n >= len(sent_ids),
                f"{mode} mentions did not settle",
                poll_seconds=0.5,
            )
            require(actual == len(sent_ids), "duplicate mention notification")
            print(
                "worker mentions",
                actual,
                "wait ms",
                round(1000 * (time.perf_counter() - started)),
                flush=True,
            )

        first = await send(0)
        rows, initial = await sample("idle", first["id"])
        require(rows and rows[-1][1] == (mode != "full"), "wrong idle path")
        await check_mentions()
        start = time.perf_counter()
        listing = await request(await beta.get(path + "/messages", headers=bob))
        print("reopen ms", round(1000 * (time.perf_counter() - start)), flush=True)
        require(
            any(m["id"] == first["id"] and m["content"] == first["content"] for m in listing),
            "cold gap",
        )
        last = first
        for i in range(1, 4):
            last = await send(i)
        rows, received = await sample("warm", last["id"])
        require(len(rows) >= 4 and rows[-1][1] == (mode == "proxy"), "wrong warm path")
        require(sum(row[3] for row in rows) == 4, "missing or duplicate mentions")
        await check_mentions()

        # End the shared lease without a five-minute sleep. Use the same
        # workload on both control modes so the byte counts are comparable.
        if mode == "selective":
            async with homes() as s:
                lease = await s.get(
                    GuildSubscription,
                    (int(guild["id"]), "alpha.localhost", "beta.localhost"),
                    with_for_update=True,
                )
                require(
                    lease is not None and str(channel["id"]) in lease.warm, "missing warm lease"
                )
                if lease is not None:
                    lease.warm = {str(channel["id"]): 1}
                    await s.commit()

        anchor = await send(4)
        last = await send(5)
        await measure(last["id"])
        # Jumping to an older mention must not end the idle phase.
        jump = await request(
            await beta.get(
                path + "/messages", params={"around": entity_ref(anchor), "limit": 1}, headers=bob
            )
        )
        require(
            len(jump) == 1 and jump[0]["content"] == anchor["content"],
            "old mention jump missed the requested message",
        )
        last = await send(6)
        rows, idle = await sample("idle_burst", last["id"])
        require(all(row[1] == (mode != "full") for row in rows[-3:]), "wrong idle burst delivery")
        await check_mentions()
        start = time.perf_counter()
        reopened = await request(await beta.get(path + "/messages", headers=bob))
        elapsed = round(1000 * (time.perf_counter() - start))
        ids = [m["id"] for m in reopened if m["id"] in sent_ids]
        require(
            len(ids) == len(sent_ids) and set(ids) == set(sent_ids), "missing or duplicate catch-up"
        )
        require(
            all(marker in m["content"] for m in reopened if m["id"] in sent_ids), "missing body"
        )
        print("catch-up ms", elapsed, "messages", len(ids), flush=True)
        last = await send(7)
        rows, final = await sample("reopened", last["id"])
        require(rows[-1][1] == (mode == "proxy"), "wrong delivery after reopening")
        await check_mentions()
        # Scroll from the idle mention across the lease change, then probe the
        # live edge as the client does after an exactly full page.
        newer = await request(
            await beta.get(
                path + "/messages", params={"after": entity_ref(anchor), "limit": 3}, headers=bob
            )
        )
        require(
            [m["id"] for m in newer] == sent_ids[5:8][::-1]
            and all(marker in m["content"] and not m.get("history_page_error_code") for m in newer),
            "forward page skipped a reply or returned a checkpoint",
        )
        probe = await request(
            await beta.get(
                path + "/messages", params={"after": entity_ref(newer[0]), "limit": 1}, headers=bob
            )
        )
        require(probe == [], "expected an empty page at the live edge")
        # Acknowledging a checkpoint clears only the mentions up to that cursor.
        for index in (5, 7):
            cursor = sent_ids[index]
            ack = await beta.post(
                path + "/ack", headers=bob, json={"message_id": f"{cursor}@alpha.localhost"}
            )
            require(ack.status_code == 204, f"{mode} acknowledgement failed: {ack.status_code}")
            async with sessions() as s:
                state = await s.get(ReadState, read_key)
                require(
                    state is not None
                    and state.last_message_id == int(cursor)
                    and state.last_message_domain == "alpha.localhost"
                    and state.mention_count == len(sent_ids) - index - 1,
                    f"{mode} read cursor or remaining mentions incorrect",
                )
        async with sessions() as s:
            timings = await s.execute(
                select(MessageProjection.created_at, MessageProjection.processed_at).where(
                    MessageProjection.message_domain == "alpha.localhost",
                    MessageProjection.message_id.in_([int(mid) for mid in sent_ids]),
                )
            )
            delays = [
                round((processed - created).total_seconds() * 1000)
                for created, processed in timings
                if processed is not None
            ]
        require(len(delays) == len(sent_ids), "missing worker projection")
        traffic = Traffic(
            initial + idle - received,
            received - initial,
            final - idle,
            elapsed,
            len(delays),
            max(delays),
            await quota_bytes() - initial_bytes,
            sum(row[4] for row in rows),
            local_ms,
        )
        if mode == "proxy":
            outbound = {
                "content": marker + " outbound",
                "client_nonce": "mode-" + secrets.token_hex(8),
            }
            sent = await request(await beta.post(path + "/messages", headers=bob, json=outbound))
            require(sent.get("history_transient") is True, "not transient")
            await measure(sent["id"])
            # Retry after the body-free checkpoint arrives, as if the first reply was lost.
            retry = await request(await beta.post(path + "/messages", headers=bob, json=outbound))
            require(
                retry["id"] == sent["id"]
                and retry["content"] == outbound["content"]
                and retry.get("history_transient") is True,
                "proxy retry did not return the original transient message",
            )
            conflict = await beta.post(
                path + "/messages", headers=bob, json=outbound | {"content": marker + " changed"}
            )
            require(
                conflict.status_code == 409
                and conflict.json().get("code") == "KAED_GUILD_NONCE_STATE_CONFLICT",
                "proxy accepted changed content for a committed nonce",
            )
            body = base64.b64decode(
                "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwC"
                "AAAAC0lEQVR42mP8/x8AAwMCAO+a/7sAAAAASUVORK5CYII="
            )
            key = f"test-media/{first['id']}"
            await S3Storage(settings).put(settings.media_attachments_bucket, key, body, "image/png")
            async with homes() as s:
                s.add(
                    Attachment(
                        id=int(first["id"]) + 1,
                        origin_domain=first["origin_domain"],
                        message_id=int(first["id"]),
                        message_domain=first["origin_domain"],
                        uploader_id=int(first["author_id"]),
                        uploader_domain=first["author_domain"],
                        filename=f"{marker}-pixel.png",
                        content_type="image/png",
                        size=len(body),
                        object_key=key,
                        scan_status="clean",
                        width=1,
                        height=1,
                        finalized_at=datetime.now(UTC),
                    )
                )
                await s.commit()

            async def read(headers: dict[str, str]) -> tuple[int, int, int, str]:
                start = time.perf_counter()
                response = await beta.get(path + "/messages", headers=headers)
                first_ms = round((time.perf_counter() - start) * 1000)
                status = response.status_code
                if status == 503:
                    error = response.json()
                    require(
                        error.get("code") == UNAVAILABLE
                        and error.get("reason") == "local_busy"
                        and error.get("retry_after_ms") == 1000,
                        "unexpected proxy outage during concurrent reads",
                    )
                    await asyncio.sleep(error["retry_after_ms"] / 1000)
                    response = await beta.get(path + "/messages", headers=headers)
                messages = await request(response)
                require(all(m.get("history_transient") for m in messages), "not transient")
                require(
                    sorted(m["id"] for m in messages if marker in (m.get("content") or ""))
                    == sorted([*sent_ids, sent["id"]]),
                    "missing or duplicate proxy message",
                )
                media = next(m for m in messages if m["id"] == first["id"])["attachments"][0]
                return (
                    first_ms,
                    status,
                    round((time.perf_counter() - start) * 1000),
                    media["history_media_url"],
                )

            started = time.time()
            concurrent = await asyncio.gather(*(read(reader) for reader in readers))
            print(
                json.dumps({"proxy_read_window": [started, time.time(), len(readers)]}), flush=True
            )
            print(
                "proxy readers (first ms, status, total ms)",
                [m[:3] for m in concurrent],
                "local busy retries",
                sum(m[1] == 503 for m in concurrent),
                flush=True,
            )
            # Replay the same signed link after one reader leaves. Another
            # member must still be able to fetch it from the shared replica.
            departing = readers[-1]
            media = concurrent[-1][3]
            require((await beta.get(media, headers=departing)).content == body, "initial media")
            left = await beta.delete(f"/api/v1/guilds/{scope}/members/@me", headers=departing)
            require(left.status_code == 204, "proxy reader could not leave")
            await wait_for(
                lambda: beta.get(f"/api/v1/guilds/{scope}", headers=departing),
                lambda item: item.status_code == 404,
                "departed reader still sees the guild",
            )
            for url in (path + "/messages", media):
                denied = await beta.get(url, headers=departing)
                require(
                    denied.status_code == 404
                    and body not in denied.content
                    and marker not in denied.text,
                    "departed reader retained proxy access",
                )
            response = await beta.get(media, headers=bob)
            print("proxy media", response.status_code, len(response.content), flush=True)
            require(
                response.content == body
                and response.status_code == 200
                and "no-store" in response.headers["cache-control"],
                "memory-only media",
            )
            async with sessions() as s:
                await check_no_body(s, marker)
                require(
                    not await s.get(Attachment, (int(first["id"]) + 1, "alpha.localhost")),
                    "retained media",
                )
                require(
                    not await s.get(
                        RemoteMediaCache, ("alpha.localhost", int(first["id"]) + 1, "original")
                    ),
                    "retained file",
                )
        if mode == "selective":
            # Lose the ownership update in transit. The expiry sweep signs
            # its recovery marker for the new owner, unknown to beta so far.
            home = "alpha.localhost"
            peer = "beta.localhost"
            gid = int(guild["id"])
            outgoing = (
                select(FederationOutbox)
                .join(FederationEvent)
                .where(
                    FederationOutbox.destination == peer,
                    FederationEvent.envelope["context"]["guild_id"].as_string() == str(gid),
                )
            )
            async with hold_outbox_delivery(ALPHA_DATABASE_URL, peer) as locked:
                version = (
                    await locked.scalars(
                        select(Guild.updated_at).where(Guild.id == gid, Guild.origin_domain == home)
                    )
                ).one()
                await request(
                    await alpha.put(
                        f"/api/v1/guilds/{scope}/owner",
                        headers=alice | {"If-Match": version.isoformat()},
                        json={"owner_id": f"{bob_id}@{peer}"},
                    )
                )
                transfer = (
                    await locked.scalars(
                        outgoing.where(
                            FederationOutbox.status == "pending",
                            FederationEvent.event_type == "guild.update",
                        )
                    )
                ).one()
                transfer.created_at = datetime.now(UTC) - MAX_QUEUE_AGE - timedelta(minutes=1)
                await locked.flush()
                require(await expire_stale_outbox(locked, settings) == 1, "transfer did not expire")

            async def owner_recovered() -> bool:
                await drain_peer_outbox(ALPHA_DATABASE_URL, settings, peer)
                async with homes() as origin_session:
                    marker_row = (
                        await origin_session.scalars(
                            outgoing.where(FederationEvent.event_type == "guild.resync.required")
                        )
                    ).one()
                    if marker_row.status != "delivered":
                        return False
                async with sessions() as s:
                    replica = await s.get(Guild, (gid, home))
                    return (
                        replica is not None
                        and replica.sync_status == "ready"
                        and (replica.owner_id, replica.owner_domain) == (bob_id, peer)
                    )

            await wait_for(owner_recovered, bool, "missed owner transfer", poll_seconds=1)
            print("PASS expired ownership transfer recovery", flush=True)
        print("PASS", mode, flush=True)
    await db.dispose()
    await authority.dispose()
    return traffic


async def check_retired_history(
    session: AsyncSession,
    channel: Channel,
    beta: httpx.AsyncClient,
    bob: dict[str, str],
    path: str,
    anchor: str,
    older: str,
) -> None:
    """Delete one evicted original, then revoke history access to the other."""

    async def sequence() -> int:
        return (
            await session.execute(
                select(Guild.last_event_seq).where(
                    Guild.id == channel.guild_id, Guild.origin_domain == channel.guild_domain
                )
            )
        ).scalar_one()

    async with httpx.AsyncClient(base_url=ALPHA_URL, timeout=20) as alpha:
        owner = await login(alpha, "rollingowner", "alpha.localhost")
        before = await sequence()
        deleted = await alpha.delete(f"{path}/{anchor}", headers=owner)
        require(deleted.status_code == 204, "authority did not delete the evicted message")
        # The subscriber refuses a page if the deletion arrives during its read.
        await wait_for(sequence, lambda n: n > before, "subscriber missed the deletion")

        async def read() -> httpx.Response:
            return await beta.get(path, params={"around": anchor}, headers=bob)

        rows = await request(await read())
        require(
            any(m["id"] == older and m.get("history_transient") for m in rows),
            "surviving history unavailable after deletion",
        )
        require(all(entity_ref(m) != anchor for m in rows), "deleted body returned")
        grant = await alpha.put(
            path.removesuffix("/messages") + "/remote-history-reads",
            params={"enabled": "false"},
            headers=owner,
        )
        require(grant.status_code == 200 and not grant.json()["enabled"], "revocation failed")
        rows = await request(await read())
        require(
            rows
            and rows[-1].get("history_page_error_code") == UNAVAILABLE
            and all(not m.get("history_transient") and m["id"] != older for m in rows),
            "revoked history returned",
        )


async def rolling(phase: str) -> None:
    """Exercise beta restart, authority outage and recovery on the same cache."""
    settings = get_settings()
    require(
        settings.environment == "test" and settings.domain == "beta.localhost",
        "Use the isolated beta fixture",
    )
    engine, sessions = create_engine_and_sessionmaker(BETA_DATABASE_URL)
    origin = "alpha.localhost"
    async with sessions() as s, httpx.AsyncClient(base_url=BETA_URL, timeout=20) as beta:

        async def find_channel(mode: str) -> Channel:
            return (
                await s.scalars(
                    select(Channel)
                    .join(
                        Guild,
                        (Guild.id == Channel.guild_id)
                        & (Guild.origin_domain == Channel.guild_domain),
                    )
                    .where(
                        Guild.origin_domain == origin,
                        Guild.name == "Probe " + mode,
                        Channel.last_message_id.is_not(None),
                    )
                )
            ).one()

        channel = await find_channel("full")
        scope = f"{channel.guild_id}@{origin}"
        usage_key = (channel.guild_id, origin)
        if phase == "evict":
            usage = await s.get(FederationReplicaUsage, usage_key)
            if usage is None or usage.message_rows < 8:
                raise AssertionError("missing full replica usage")
            before = usage.message_bytes
            limits = Limits(rolling=True, max_messages=usage.message_rows - 2)
            preview = await policy_change(s, settings, scope, limits, None)
            batches = preview["next_batches"]
            if not isinstance(batches, list) or len(batches) != 1:
                raise AssertionError("expected one guild in the rolling preview")
            prediction = batches[0]
            require(prediction["verified"] == 2, "preview did not verify both messages")
            await policy_change(s, settings, scope, limits, str(preview["confirm"]))
            # A scheduled sweep can race this one. Check the committed
            # ledger rather than which worker performed the eviction.
            await sweep(s, settings)
            await s.refresh(usage)
            require(
                usage.message_rows == limits.max_messages and usage.message_bytes < before,
                "wrong cache savings",
            )
            released = before - usage.message_bytes
            require(prediction["recoverable_bytes"] == released, "incorrect preview savings")
            print("rolling released bytes", released, flush=True)
            await s.refresh(channel)

        boundary = channel.replica_evicted_through_id
        if boundary is None or channel.last_message_id is None:
            raise AssertionError("missing persisted channel boundary or live head")
        require(await s.get(Message, (boundary, origin)) is None, "evicted message retained")
        if phase != "evict":
            bob = await login(beta, "bob", settings.domain)
            path = f"/api/v1/channels/{channel.id}@{origin}/messages"
            head = await request(await beta.get(path, params={"limit": 1}, headers=bob))
            require(
                len(head) == 1
                and head[0]["id"] == str(channel.last_message_id)
                and not head[0].get("history_transient"),
                "lost cached head",
            )
            start = time.perf_counter()
            messages = await request(
                await beta.get(path, params={"around": f"{boundary}@{origin}"}, headers=bob)
            )
            hits = [m for m in messages if m["id"] == str(boundary)]
            marker = os.environ["PROXY_TEST_MARKER"]
            proxy = await find_channel("proxy")
            proxy_path = f"/api/v1/channels/{proxy.id}@{origin}/messages"
            if phase in {"reopen", "recover"}:
                require(
                    len(hits) == 1
                    and hits[0].get("history_transient")
                    and hits[0]["content"].split()[0] == head[0]["content"].split()[0],
                    "missing transient history after restart",
                )
                print("rolling reopen ms", round(1000 * (time.perf_counter() - start)), flush=True)
                if phase == "recover":
                    restored = await request(await beta.get(proxy_path, headers=bob))
                    bodies = [m for m in restored if marker in (m.get("content") or "")]
                    require(
                        len(bodies) == len({entity_ref(m) for m in bodies}) == 9
                        and all(m.get("history_transient") for m in bodies)
                        and sorted(m["content"].split()[1] for m in bodies)
                        == [*(str(i) for i in range(8)), "outbound"],
                        "proxy recovery lost, duplicated or replayed a rejected send",
                    )
                    older = [
                        m["id"]
                        for m in messages
                        if int(m["id"]) < boundary and m.get("history_transient")
                    ]
                    require(len(older) == 1, "missing second evicted original")
                    await check_retired_history(
                        s, channel, beta, bob, path, f"{boundary}@{origin}", older[0]
                    )
            else:
                require(
                    not hits
                    and messages
                    and messages[-1].get("history_page_error_code") == UNAVAILABLE,
                    "offline gap was hidden",
                )
                denied = await beta.get(proxy_path, headers=bob)
                require(
                    denied.status_code == 503 and denied.json().get("code") == UNAVAILABLE,
                    "offline proxy read must fail closed",
                )
                failed = await beta.post(
                    proxy_path,
                    headers=bob,
                    json={
                        "content": marker + " offline",
                        "client_nonce": "offline-" + secrets.token_hex(8),
                    },
                )
                require(
                    failed.status_code == 503
                    and failed.json().get("code") == "FEDERATED_WRITE_UNAVAILABLE",
                    "offline proxy write was not rejected",
                )
                usage = await s.get(FederationReplicaUsage, usage_key)
                if usage is None:
                    raise AssertionError("missing offline usage")
                before_usage = (usage.message_rows, usage.message_bytes)
                tighter = Limits(rolling=True, max_messages=usage.message_rows - 1)
                pending = await policy_change(s, settings, scope, tighter, None)
                await policy_change(s, settings, scope, tighter, str(pending["confirm"]))
                preview = await inspect_or_clean(s, settings, scope, clean=False, confirm=None)
                require(
                    preview["candidates"] == 1
                    and preview["status"] == "recovery_unverified"
                    and "cleanup_command" not in preview,
                    "offline cleanup must have a candidate but no approval",
                )
                require(await sweep(s, settings) == 0, "offline sweep evicted history")
                await s.refresh(usage)
                require(
                    (usage.message_rows, usage.message_bytes) == before_usage,
                    "offline sweep changed cache usage",
                )
                # Avoid a scheduled sweep trimming the control after alpha restarts.
                removal = await policy_change(s, settings, scope, None, None)
                await policy_change(s, settings, scope, None, str(removal["confirm"]))
            if phase in {"offline", "recover"}:
                await check_no_body(s, marker)
                await check_broker_storage(head[0]["content"].split()[0].encode(), marker.encode())
                print("PASS transient proxy", phase, flush=True)
            print(
                "rolling",
                phase,
                "cached messages",
                len(head) + sum(not m.get("history_transient") for m in messages),
                "of",
                len(head) + len(messages),
                flush=True,
            )
            await s.refresh(channel)
            require(
                channel.replica_evicted_through_id == boundary
                and await s.get(Message, (boundary, origin)) is None,
                "page refilled the replica",
            )
    await engine.dispose()
    print("PASS rolling", phase, flush=True)


async def main() -> None:
    full_marker = secrets.token_hex(16)
    proxy_marker = os.getenv("PROXY_TEST_MARKER") or secrets.token_hex(16)
    full = await probe("full", full_marker)
    selective = await probe("selective", secrets.token_hex(16))
    proxy = await probe("proxy", proxy_marker)
    await check_broker_storage(full_marker.encode(), proxy_marker.encode())
    print(
        "Delivery for four idle, three warm and one reopened send",
        dict(full=full, selective=selective, proxy=proxy),
        flush=True,
    )
    require(
        0 < selective.idle_bytes < full.idle_bytes and 0 < proxy.idle_bytes < full.idle_bytes,
        "expected smaller idle delivery envelopes",
    )
    require(
        0 < proxy.message_row_bytes < selective.message_row_bytes < full.message_row_bytes,
        "expected subscriber storage to reflect retained bodies and checkpoints",
    )
    require(
        0 < proxy.warm_bytes < selective.warm_bytes
        and 0 < proxy.reopened_bytes < selective.reopened_bytes,
        "proxy should still omit message bodies after catch-up",
    )


if __name__ == "__main__":
    if len(sys.argv) == 1:
        asyncio.run(main())
    else:
        require(sys.argv[1] in {"evict", "reopen", "offline", "recover"}, "unknown cache phase")
        asyncio.run(rolling(sys.argv[1]))
