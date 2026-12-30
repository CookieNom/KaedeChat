from __future__ import annotations

import json
import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from app.core import metrics


class _Result:
    def __init__(self, row: tuple[int, ...]) -> None:
        self.row = row

    def one(self) -> tuple[int, ...]:
        return self.row


class _Session:
    def __init__(self) -> None:
        now = datetime.now(UTC)
        self.rows = iter(
            (
                (7, 2),
                (80, 800),
                (120, 1200, 3),
                (11, 4),
                (5, now - timedelta(seconds=12)),
                (3, now - timedelta(seconds=8)),
                (80, 24),
                (12, 2, 1),
            )
        )

    async def execute(self, _statement: object) -> _Result:
        return _Result(next(self.rows))


class _SessionContext:
    async def __aenter__(self) -> _Session:
        return _Session()

    async def __aexit__(self, *_args: object) -> None:
        return None


class _Redis:
    async def scan_iter(self, **_kwargs: object) -> Any:
        if _kwargs["match"] == "taskiq:ready:*":
            yield "old"
            yield "healthy"
            yield "low"

    async def get(self, _key: str) -> int | str:
        if _key == "taskiq:last-scheduler-route":
            return "legacy"
        if _key == "old":
            return "{}"
        if _key in ("healthy", "low"):
            return json.dumps(
                {
                    "consume_roles": True,
                    "legacy": _key == "low",
                    "roles": ["chat"],
                    "scratch": {
                        "device": "a",
                        "sampled_at": int(time.time()),
                        "free_bytes": 9 if _key == "low" else 85,
                        "total_bytes": 100,
                        "state": "low" if _key == "low" else "normal",
                    },
                }
            )
        return 0

    async def hgetall(self, _key: str) -> dict[str, str]:
        return {}


@pytest.mark.asyncio
@pytest.mark.parametrize("routes", ["legacy", "roles"])
async def test_metrics_expose_federation_capacity_and_replica_pauses(
    monkeypatch: pytest.MonkeyPatch,
    routes: str,
) -> None:
    monkeypatch.setattr(
        metrics,
        "get_settings",
        lambda: SimpleNamespace(
            task_routes=routes,
            task_enabled_roles=None,
            federation_inbox_max_events_total=5_000,
            federation_inbox_max_bytes_total=50_000,
            media_remote_cache_bytes=500_000,
            domain="test.local",
            media_video_encode_slots=2,
            federation_replica_max_rows_total=None,
            federation_replica_max_bytes_total=100_000,
        ),
    )

    rendered = await metrics.render_metrics(_Redis(), lambda: _SessionContext())  # type: ignore[arg-type]

    samples = set(rendered.splitlines())
    if routes == "roles":
        assert 'kaede_queue_ready_consumers{queue="taskiq:role:chat"} 2' in samples
        assert 'kaede_queue_ready_consumers{queue="taskiq:role:federation"} 0' in samples
        assert "kaede_scheduler_publishing 0" in samples
    else:
        assert 'kaede_queue_ready_consumers{queue="taskiq"} 1' in samples
        assert "kaede_scheduler_publishing 1" in samples

    assert "kaede_federation_inbox_capacity_events 5000" in samples
    assert "kaede_federation_inbox_capacity_bytes 50000" in samples
    assert "kaede_federation_replica_retained_rows 120" in samples
    assert "kaede_federation_replica_retained_bytes 1200" in samples
    assert "kaede_federation_replica_quota_paused_guilds 3" in samples
    assert "kaede_federation_remote_media_cache_capacity_bytes 500000" in samples
    assert "kaede_search_index_pending_messages 11" in samples
    assert "kaede_search_index_retrying_messages 4" in samples
    assert "kaede_push_home_outbox_pending 5" in samples
    assert "kaede_push_relay_queue_pending 3" in samples
    assert "kaede_federation_replica_capacity_bytes 100000" in samples
    assert "kaede_federation_replica_capacity_rows" not in rendered
    assert "kaede_federation_remote_media_cached_bytes 80" in samples
    assert "kaede_federation_remote_media_reserved_bytes 24" in samples
    assert "kaede_video_encode_slots 2" in samples
    assert "kaede_video_encode_occupied 2" in samples
    assert "kaede_video_encode_due 12" in samples
    assert "kaede_video_encode_failed 1" in samples
    assert "kaede_worker_scratch_min_free_bytes 9" in samples
    assert 'kaede_worker_scratch_consumers{state="low"} 1' in samples
    assert 'kaede_worker_scratch_consumers{state="unknown"} 1' in samples


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("database_down", "scanner_state"),
    [
        (True, "disabled"),
        (False, "unavailable"),
        (False, "unknown"),
        (True, "stale"),
        (False, "fresh"),
    ],
)
async def test_dependency_failure_isolated_and_redacted(
    monkeypatch: pytest.MonkeyPatch, database_down: bool, scanner_state: str
) -> None:
    from unittest.mock import AsyncMock, MagicMock

    engine = MagicMock()
    query = engine.connect.return_value.__aenter__.return_value.scalar
    query.return_value = 1
    broker = AsyncMock()
    broker.ping.return_value = True
    failed = query if database_down else broker.ping
    failed.side_effect = ConnectionError("private connection details")
    settings = SimpleNamespace(
        media_scan_enabled=scanner_state != "disabled",
        media_clamav_host="private",
        media_clamav_port=3310,
    )
    monkeypatch.setattr(metrics, "get_settings", lambda: settings)
    scanner = AsyncMock(return_value={"ready": True, "signatures": scanner_state})
    if scanner_state == "unavailable":
        scanner.side_effect = TimeoutError("private scanner details")
    monkeypatch.setattr(metrics, "scanner_status", scanner)

    body = await metrics.dependency_metrics(broker, engine)

    assert "private" not in body
    assert f'kaede_dependency_up{{service="postgres"}} {int(not database_down)}' in body
    assert f'kaede_dependency_up{{service="dragonfly"}} {int(database_down)}' in body
    if scanner_state == "disabled":
        scanner.assert_not_awaited()
        assert "clamav" not in body
    elif scanner_state == "unavailable":
        assert 'kaede_dependency_up{service="clamav"} 0' in body
        assert "kaede_clamav_signatures_fresh" not in body
    else:
        scanner.assert_awaited_once_with("private", 3310, 48)
        assert 'kaede_dependency_up{service="clamav"} 1' in body
        assert f"kaede_clamav_signatures_fresh {int(scanner_state == 'fresh')}" in body
