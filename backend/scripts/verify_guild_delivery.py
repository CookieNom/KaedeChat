"""Compare negotiated delivery on a disposable alpha/beta federation fixture."""

import asyncio
import base64
import secrets
import time
from datetime import UTC, datetime
from typing import Any, Literal

import httpx
from sqlalchemy import Text, exists, func, select, text

from app.core.settings import get_settings
from app.db.base import Base
from app.db.models import Attachment, RemoteMediaCache
from app.db.session import create_engine_and_sessionmaker
from app.federation.cache_policy import Limits
from app.federation.rolling_cache import policy_change
from app.media.storage import S3Storage
from scripts.verification import require
from scripts.verify_federation import (
    ALPHA_DATABASE_URL,
    ALPHA_URL,
    BETA_DATABASE_URL,
    BETA_URL,
    drain_peer_outbox,
    entity_ref,
    login,
    seed_user,
    wait_for,
)


async def request(response: httpx.Response) -> Any:
    response.raise_for_status()
    return response.json()


async def probe(mode: Literal["selective", "proxy", "full"]) -> int:
    settings = get_settings()
    require(
        settings.environment != "production" and settings.domain == "alpha.localhost",
        "Use the isolated alpha test fixture",
    )
    cfg = settings.model_copy(update={"domain": "beta.localhost"})
    db, sessions = create_engine_and_sessionmaker(BETA_DATABASE_URL)
    authority, homes = create_engine_and_sessionmaker(ALPHA_DATABASE_URL)
    username = "tester" + secrets.token_hex(4)
    uid = 9_000_000_010_000 + secrets.randbelow(100000)
    await seed_user(ALPHA_DATABASE_URL, "alpha.localhost", uid, username)
    await seed_user(BETA_DATABASE_URL, "beta.localhost", 9_000_000_000_002, "bob")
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
        invite = await request(
            await alpha.post(
                f"/api/v1/guilds/{scope}/invites",
                headers=alice,
                json={"channel_id": channel["id"], "max_uses": 1},
            )
        )
        await request(
            await beta.post(f"/api/v1/invites/{invite['code']}@alpha.localhost", headers=bob)
        )
        print("joined", flush=True)
        marker = secrets.token_hex(16)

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
                            "jsonb_array_length(mention_user_refs) FROM messages "
                            "WHERE channel_id=:cid ORDER BY id"
                        ),
                        {"cid": int(channel["id"])},
                    )
                ).all()
                print("settle ms", elapsed, "received envelopes", res, "messages", rows, flush=True)
                require(sum(row[2] for row in res) == len(sent_ids), "wrong envelope count")
                return list(rows), sum(int(row[1]) for row in res)

        first = await send(0)
        rows, _ = await measure(first["id"])
        require(rows and rows[-1][1] == (mode != "full"), "wrong idle path")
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
        rows, received = await measure(last["id"])
        require(len(rows) >= 4 and rows[-1][1] == (mode == "proxy"), "wrong warm path")
        require(sum(row[3] for row in rows) == 4, "missing or duplicate mentions")
        if mode == "proxy":
            response = await request(
                await beta.post(
                    path + "/messages",
                    headers=bob,
                    json={
                        "content": marker + " outbound",
                        "client_nonce": "mode-" + secrets.token_hex(8),
                    },
                )
            )
            require(response.get("history_transient") is True, "not transient")
            await measure(response["id"])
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
                        filename="pixel.png",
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

            async def read() -> tuple[int, list[dict[str, Any]]]:
                start = time.perf_counter()
                response = await beta.get(path + "/messages", headers=bob)
                retried = response.status_code == 503
                if retried:
                    await asyncio.sleep(2)
                    response = await beta.get(path + "/messages", headers=bob)
                messages = await request(response)
                require(all(m.get("history_transient") for m in messages), "not transient")
                return round((time.perf_counter() - start) * 1000), messages

            concurrent = await asyncio.gather(*(read() for _ in range(8)))
            print("proxy concurrent ms", [m[0] for m in concurrent], flush=True)
            media = next(m for m in concurrent[0][1] if m["id"] == first["id"])["attachments"][0][
                "history_media_url"
            ]
            response = await beta.get(media, headers=bob)
            print("proxy media", response.status_code, len(response.content), flush=True)
            require(
                response.content == body
                and response.status_code == 200
                and "no-store" in response.headers["cache-control"],
                "memory-only media",
            )
            async with sessions() as s:
                for table in [
                    "messages",
                    "federation_events",
                    "guild_events",
                    "message_projections",
                    "guild_history_staged_messages",
                    "attachments",
                    "remote_media_cache",
                ]:
                    relation = Base.metadata.tables[table]
                    query = select(
                        exists(
                            select(1)
                            .select_from(relation)
                            .where(
                                func.to_jsonb(relation.table_valued()).cast(Text).contains(marker)
                            )
                        )
                    )
                    require(not await s.scalar(query), f"retained body in {table}")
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
        print("PASS", mode, flush=True)
    await db.dispose()
    await authority.dispose()
    return received


async def main() -> None:
    full = await probe("full")
    selective = await probe("selective")
    proxy = await probe("proxy")
    print(
        "Received message envelope bytes for four sends",
        dict(full=full, selective=selective, proxy=proxy),
        flush=True,
    )
    require(0 < selective < full and 0 < proxy < full, "expected smaller idle delivery envelopes")


if __name__ == "__main__":
    asyncio.run(main())
