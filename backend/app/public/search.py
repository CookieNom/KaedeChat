"""A separate search index that only ever holds public text."""

from __future__ import annotations

import json
from typing import Any

import structlog
from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.settings import Settings
from app.public.models import PublicSearchOutbox
from app.public.visibility import rows
from app.search.meili import MeiliClient, SearchUnavailable

log = structlog.get_logger()
PAGE_SIZE = 20
MAX_PAGES = 10
FILTERS = ("category", "language", "tags")


class PublicIndex(MeiliClient):
    def __init__(self, settings: Settings) -> None:
        super().__init__(settings)
        self.uid = f"{self.uid}_public"

    async def prepare(self) -> bool:
        """Create the index when missing. Returns whether it needs filling."""
        try:
            await self.request("GET", f"/indexes/{self.uid}")
            return False
        except SearchUnavailable:
            created = await self.request(
                "POST", "/indexes", payload={"uid": self.uid, "primaryKey": "id"}
            )
        await self.wait_task(int(created["taskUid"]))
        configured = await self.request(
            "PATCH",
            f"/indexes/{self.uid}/settings",
            payload={
                "searchableAttributes": ["title", "content"],
                "filterableAttributes": list(FILTERS),
                "displayedAttributes": ["id"],
                "pagination": {"maxTotalHits": PAGE_SIZE * MAX_PAGES * 5},
            },
        )
        await self.wait_task(int(configured["taskUid"]))
        return True


async def process_outbox(session: AsyncSession, settings: Settings) -> int:
    if not settings.search_enabled:
        await session.execute(delete(PublicSearchOutbox))
        await session.commit()
        return 0
    index = PublicIndex(settings)
    processed = 0
    try:
        if await index.prepare():
            await session.execute(
                text(
                    "INSERT INTO public_search_outbox (post_id) SELECT id FROM public_posts "
                    "WHERE withdrawn_at IS NULL ON CONFLICT DO NOTHING"
                )
            )
            await session.commit()
        for _ in range(20):
            batch = {
                item.post_id: item.queued_at
                for item in await session.scalars(
                    select(PublicSearchOutbox)
                    .order_by(PublicSearchOutbox.queued_at)
                    .limit(settings.search_batch_size)
                )
            }
            if not batch:
                break
            documents = [
                {
                    "id": item["id"],
                    "title": item["title"],
                    "content": item["content"] or "",
                    "category": item["category"],
                    "language": item["language"],
                    "tags": item["tags"],
                }
                for item in await rows(
                    session,
                    "SELECT * FROM live_posts WHERE listed AND id = ANY(:ids)",
                    {"ids": list(batch)},
                )
            ]
            # Do not hold a database connection while the index catches up.
            await session.commit()
            await index.remove(sorted(set(batch) - {str(item["id"]) for item in documents}))
            await index.upsert(documents)
            for post_id, queued_at in batch.items():
                # Keep the row when the post changed again in the meantime.
                await session.execute(
                    delete(PublicSearchOutbox).where(
                        PublicSearchOutbox.post_id == post_id,
                        PublicSearchOutbox.queued_at == queued_at,
                    )
                )
            await session.commit()
            processed += len(batch)
    except SearchUnavailable:
        await session.rollback()
        log.warning("public_search_unavailable")
    return processed


async def matching_posts(
    settings: Settings, query: str, filters: dict[str, str], page: int
) -> list[str]:
    """Candidate post IDs. Callers must check each one in SQL before showing it."""
    clauses = [f"{name} = {json.dumps(value)}" for name, value in filters.items() if value]
    payload: dict[str, Any] = {
        "q": query,
        "limit": PAGE_SIZE + 1,
        "offset": page * PAGE_SIZE,
        "attributesToRetrieve": ["id"],
    }
    if clauses:
        payload["filter"] = clauses
    result = await PublicIndex(settings).search(payload)
    hits = result.get("hits")
    if not isinstance(hits, list):
        raise SearchUnavailable("public search returned an invalid response")
    return [str(hit["id"]) for hit in hits if isinstance(hit, dict) and "id" in hit]
