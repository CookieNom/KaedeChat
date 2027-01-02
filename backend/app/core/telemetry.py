"""Bounded, opt-in export of API request summaries and OTLP server spans."""

from __future__ import annotations

import asyncio
import json
import secrets
import time
from dataclasses import asdict, dataclass
from typing import Any

import httpx
from redis.asyncio import Redis

from app.core.metrics import increment_metric

LOKI = "http://loki:3100"
PROMETHEUS = "http://prometheus:9090/api/v1"
METHODS = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD"})


@dataclass(frozen=True, slots=True)
class Event:
    method: str
    route: str
    status: int
    trace_id: str
    end_ns: int
    elapsed_ns: int

    def span(self) -> dict[str, Any]:
        return {
            "traceId": self.trace_id,
            "spanId": secrets.token_hex(8),
            "name": f"{self.method} {self.route}",
            "kind": 2,
            "startTimeUnixNano": str(self.end_ns - self.elapsed_ns),
            "endTimeUnixNano": str(self.end_ns),
            "attributes": [
                {"key": "http.request.method", "value": {"stringValue": self.method}},
                {"key": "http.route", "value": {"stringValue": self.route}},
                {"key": "http.response.status_code", "value": {"intValue": str(self.status)}},
            ],
            "status": {"code": 2 if self.status >= 500 else 0},
        }


class Telemetry:
    def __init__(self, logs: bool, traces: str) -> None:
        self.logs = logs
        self.traces = traces
        self.queue: asyncio.Queue[Event] = asyncio.Queue(maxsize=512)
        self.dropped = 0
        self.failed = 0

    def record(
        self, method: str, route_template: str, status: int, elapsed: float, *, server_trace_id: str
    ) -> None:
        # Accept route metadata only. Client headers (including trace IDs), raw
        # URLs, bodies, exception messages and user identifiers never enter the queue.
        event = Event(
            method if method in METHODS else "_OTHER",
            route_template[:256],
            status,
            server_trace_id,
            time.time_ns(),
            max(0, round(elapsed * 1e9)),
        )
        try:
            self.queue.put_nowait(event)
        except asyncio.QueueFull:
            self.dropped += 1

    async def publish_losses(self, redis: Redis) -> None:
        # Scrapes can land on any API worker. Drain only new losses, outside
        # the request path, before yielding to concurrent record() calls.
        dropped, failed = self.dropped, self.failed
        self.dropped = self.failed = 0
        if dropped:
            await increment_metric(redis, "telemetry_dropped", dropped)
        if failed:
            await increment_metric(redis, "telemetry_failed_batches", failed)

    @staticmethod
    async def metrics(redis: Redis) -> str:
        dropped, failed = await redis.mget(
            "metrics:counter:telemetry_dropped", "metrics:counter:telemetry_failed_batches"
        )
        return (
            f"\nkaede_telemetry_dropped_total {int(dropped or 0)}\n"
            f"kaede_telemetry_failed_batches_total {int(failed or 0)}\n"
        )

    async def _post(self, client: httpx.AsyncClient, url: str, data: dict[str, Any]) -> None:
        try:
            async with asyncio.timeout(3):
                headers = {"Accept-Encoding": "identity"}
                async with client.stream("POST", url, json=data, headers=headers) as response:
                    response.raise_for_status()
                    if url == self.traces and not await _accepted_spans(response):
                        self.failed += 1
        except (TimeoutError, httpx.HTTPError, ValueError, RecursionError):
            self.failed += 1

    async def flush(self, client: httpx.AsyncClient) -> None:
        batch = [self.queue.get_nowait() for _ in range(min(self.queue.qsize(), 64))]
        if not batch:
            return
        calls = []
        if self.logs:
            stream = {
                "stream": {"service_name": "kaede-api"},
                "values": [[str(e.end_ns), json.dumps(asdict(e))] for e in batch],
            }
            calls.append(self._post(client, LOKI + "/loki/api/v1/push", {"streams": [stream]}))
        if self.traces:
            service = {"key": "service.name", "value": {"stringValue": "kaede-api"}}
            spans = {
                "resource": {"attributes": [service]},
                "scopeSpans": [{"scope": {"name": "kaede"}, "spans": [e.span() for e in batch]}],
            }
            calls.append(self._post(client, self.traces, {"resourceSpans": [spans]}))
        await asyncio.gather(*calls)

    async def run(self, redis: Redis) -> None:
        async with httpx.AsyncClient(trust_env=False, timeout=2, follow_redirects=False) as client:
            while True:
                await asyncio.sleep(0.25)
                await self.flush(client)
                await self.publish_losses(redis)


async def _accepted_spans(response: httpx.Response) -> bool:
    # OTLP can reject part of a batch with HTTP 200. Never retry an accepted
    # subset or log the collector's diagnostic, which can contain span data.
    if (
        response.status_code != 200
        or response.headers.get("content-encoding", "identity") != "identity"
    ):
        return False
    raw = bytearray()
    async for chunk in response.aiter_bytes():
        if len(raw) + len(chunk) > 65536:
            return False
        raw.extend(chunk)
    result = json.loads(raw)
    if not isinstance(result, dict):
        return False
    partial = result.get("partialSuccess", {})
    if not isinstance(partial, dict):
        return False
    rejected = partial.get("rejectedSpans", 0)
    return rejected == "0" or (type(rejected) is int and rejected == 0)


async def monitoring_status(client: httpx.AsyncClient) -> dict[str, bool]:
    """Return fixed readiness fields only, never upstream errors or sample data."""
    checks = {"grafana": False, "loki": False, "scrape": False, "alerts": False}
    urls = {
        "grafana": "http://grafana:3000/api/health",
        "loki": LOKI + "/ready",
        "scrape": PROMETHEUS + "/query",
        "alerts": PROMETHEUS + "/rules?type=alert",
    }

    async def check(key: str, url: str) -> None:
        try:
            params = (
                {"query": 'up{job=~"kaede-api|kaede-dependencies"}'} if key == "scrape" else None
            )
            async with asyncio.timeout(4), client.stream("GET", url, params=params) as response:
                response.raise_for_status()
                raw = bytearray()
                async for chunk in response.aiter_bytes():
                    raw.extend(chunk)
                    if len(raw) > 1024 * 1024:
                        return
                if key == "loki":
                    checks[key] = raw.strip() == b"ready"
                elif key == "grafana":
                    checks[key] = json.loads(raw)["database"] == "ok"
                else:
                    payload = json.loads(raw)
                    if payload["status"] != "success":
                        return
                    if key == "scrape":
                        rows = payload["data"]["result"]
                        # Both jobs discover the same API endpoints, including unready pods.
                        targets: dict[str, set[str]] = {}
                        for row in rows:
                            if row["value"][1] != "1":
                                return
                            metric = row["metric"]
                            targets.setdefault(metric["job"], set()).add(metric["instance"])
                        checks[key] = targets["kaede-api"] == targets["kaede-dependencies"]
                    else:
                        rules = {
                            rule["name"]
                            for group in payload["data"]["groups"]
                            for rule in group["rules"]
                            if rule["health"] == "ok"
                        }
                        checks[key] = {
                            "KaedeAPIDown",
                            "KaedeTelemetryLoss",
                            "KaedeDependencyProbeMissing",
                            "KaedeStoragePressure",
                            "KaedeWorkerScratchPressure",
                        } <= rules
        except (TimeoutError, httpx.HTTPError, IndexError, KeyError, TypeError, ValueError):
            return

    await asyncio.gather(*(check(key, url) for key, url in urls.items()))
    return {"ready": all(checks.values()), **checks}
