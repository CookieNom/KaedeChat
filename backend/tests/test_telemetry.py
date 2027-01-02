from __future__ import annotations

import json
from unittest.mock import AsyncMock

import httpx
import pytest

from app.core.settings import Settings
from app.core.telemetry import Telemetry, monitoring_status


async def test_bounded_request_export_during_partial_outage() -> None:
    deliveries: dict[str, bytes] = {}

    def receiver(request: httpx.Request) -> httpx.Response:
        deliveries[request.url.host] = request.content
        if request.url.host == "loki":
            raise httpx.ReadTimeout("private collector error")
        return httpx.Response(200, json={})

    telemetry = Telemetry(True, "https://collector.test/v1/traces")
    for _ in range(520):
        telemetry.record(
            "header-secret", "/webhooks/{path_token}", 403, 0.01, server_trace_id="a" * 32
        )
    assert telemetry.dropped == 8
    async with httpx.AsyncClient(transport=httpx.MockTransport(receiver)) as client:
        await telemetry.flush(client)
    assert telemetry.queue.qsize() == 448
    assert telemetry.failed == 1
    assert not any(b"header-secret" in value for value in deliveries.values())
    stream = json.loads(deliveries["loki"])["streams"][0]
    event = json.loads(stream["values"][0][1])
    span = json.loads(deliveries["collector.test"])["resourceSpans"][0]["scopeSpans"][0]["spans"][0]
    assert event["trace_id"] == span["traceId"] == "a" * 32
    assert span["name"] == "_OTHER /webhooks/{path_token}"
    assert int(span["endTimeUnixNano"]) - int(span["startTimeUnixNano"]) == 10_000_000
    redis = AsyncMock()
    totals: dict[str, int] = {}

    async def add(key: str, count: int) -> None:
        totals[key] = totals.get(key, 0) + count

    redis.incr.side_effect = add
    redis.mget.side_effect = lambda *keys: [totals.get(key) for key in keys]
    peer = Telemetry(True, "")
    await telemetry.publish_losses(redis)
    await telemetry.publish_losses(redis)
    assert await peer.metrics(redis) == (
        "\nkaede_telemetry_dropped_total 8\nkaede_telemetry_failed_batches_total 1\n"
    )
    peer.failed = 2
    await peer.publish_losses(redis)
    assert "kaede_telemetry_failed_batches_total 3" in await telemetry.metrics(redis)


async def test_trace_rejection_is_counted_without_retry_or_diagnostic_leak() -> None:
    replies = iter(
        [
            {"partialSuccess": {"rejectedSpans": "1", "errorMessage": "private"}},
            {"partialSuccess": {"rejectedSpans": 0, "errorMessage": "warning"}},
            {"partialSuccess": {"errorMessage": "x" * 65536}},
            {},
        ]
    )

    def receiver(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=next(replies))

    telemetry = Telemetry(False, "https://collector.test/v1/traces")
    async with httpx.AsyncClient(transport=httpx.MockTransport(receiver)) as client:
        for expected in (1, 1, 2, 2):
            telemetry.record("GET", "/health", 200, 0.01, server_trace_id="b" * 32)
            await telemetry.flush(client)
            assert telemetry.failed == expected
            assert telemetry.queue.empty()
    redis = AsyncMock()
    await telemetry.publish_losses(redis)
    redis.incr.assert_awaited_once_with("metrics:counter:telemetry_failed_batches", 2)


def test_trace_export_endpoint_rejects_credentials() -> None:
    for value in (
        "http://public.invalid/v1/traces",
        "https://foo:password@collector.test/v1/traces",
        "https://collector.test/v1/traces?api_key=secret",
    ):
        with pytest.raises(ValueError):
            Settings.validate_collector(value)


async def test_readiness_requires_live_scrapes_and_evaluated_alerts() -> None:
    rows = [
        {"metric": {"job": job, "instance": "api:8000"}, "value": [0, "1"]}
        for job in ("kaede-api", "kaede-dependencies")
    ]
    rules = [
        {"name": name, "health": "ok"}
        for name in (
            "KaedeAPIDown",
            "KaedeTelemetryLoss",
            "KaedeDependencyProbeMissing",
            "KaedeWorkerScratchPressure",
            "KaedeStoragePressure",
        )
    ]

    def service(request: httpx.Request) -> httpx.Response:
        if request.url.host == "loki":
            return httpx.Response(200, text="ready\n")
        if request.url.host == "grafana":
            return httpx.Response(200, json={"database": "ok"})
        if request.url.path.endswith("/query"):
            return httpx.Response(200, json={"status": "success", "data": {"result": rows}})
        return httpx.Response(
            200, json={"status": "success", "data": {"groups": [{"rules": rules}]}}
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(service)) as client:
        assert (await monitoring_status(client))["ready"]
        dependency = rows.pop()
        assert not (await monitoring_status(client))["scrape"]
        rows.append(dependency)
        rows.append({"metric": {"job": "kaede-api", "instance": "other:8000"}, "value": [0, "1"]})
        assert not (await monitoring_status(client))["scrape"]
        rows.pop()
        dependency["value"] = [0, "0"]
        assert not (await monitoring_status(client))["ready"]
        dependency["value"] = [0, "1"]
        storage = rules.pop()
        assert not (await monitoring_status(client))["alerts"]
        rules.append(storage)
        storage["health"] = "private-error"
        report = await monitoring_status(client)
        assert not report["alerts"] and not report["ready"]
        assert "private" not in str(report)
