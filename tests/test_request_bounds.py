"""Bounds on what callers can make the gateway keep: request body size answers 413, the
scheduling queue's depth answers 429 with Retry-After, request metrics hold one series per
route template, and a removed node leaves no health state behind."""

import asyncio
import json
from datetime import UTC, datetime

import httpx
from fastapi.testclient import TestClient
from registry_test_helpers import inert_external_load_probe, new_registry_db_path

from llm_home_lab.api.app import create_app
from llm_home_lab.backends.base import BackendHealth, BackendResponse
from llm_home_lab.health.monitor import HealthMonitor
from llm_home_lab.observability.alerts import AlertEvaluator
from llm_home_lab.observability.metrics import MetricsRegistry
from llm_home_lab.registry.models import HostCapabilities, HostCapacity
from llm_home_lab.registry.registry import HostRegistry
from llm_home_lab.routing.engine import RoutingEngine
from llm_home_lab.routing.models import PolicyRule, RoutingPolicy
from llm_home_lab.scheduling.queue import SchedulingQueue
from llm_home_lab.security.key_store import ApiKeyStore
from llm_home_lab.security.models import ApiKey, ClientConfig

AUTH_HEADERS = {"Authorization": "Bearer test-key"}
JSON_HEADERS = {**AUTH_HEADERS, "Content-Type": "application/json"}
PAYLOAD = {"model": "test-model", "messages": [{"role": "user", "content": "hi"}]}


class HeldBackend:
    """Answers each chat only once the test releases it, so slots stay taken meanwhile."""

    backend_id = "held-backend"

    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def complete(self, request):
        self.started.set()
        await self.release.wait()
        return BackendResponse(
            model=request.model,
            content="done",
            finish_reason="stop",
            prompt_tokens=1,
            completion_tokens=1,
        )

    async def check_health(self):
        return BackendHealth(healthy=True, detail="ok")


def _app(
    backend: HeldBackend | None = None,
    *,
    scheduling_queue: SchedulingQueue | None = None,
    metrics_registry: MetricsRegistry | None = None,
    health_monitor: HealthMonitor | None = None,
    **limits,
):
    registry = HostRegistry(new_registry_db_path())
    if backend is not None:
        registry.register(
            backend.backend_id,
            HostCapabilities(backend_type="held", context_window=8192, base_url="unused"),
            HostCapacity(max_concurrent_requests=1),
            at=datetime.now(UTC),
        )
    return create_app(
        registry=registry,
        router=RoutingEngine(RoutingPolicy(rules=[PolicyRule("flat", lambda c, ctx: 0.0)])),
        health_monitor=health_monitor or HealthMonitor(),
        scheduling_queue=scheduling_queue or SchedulingQueue(),
        backend_factories={"held": lambda caps: backend or HeldBackend()},
        metrics_registry=metrics_registry or MetricsRegistry(),
        alert_evaluator=AlertEvaluator([]),
        key_store=ApiKeyStore(
            [
                ClientConfig(
                    client_id="test-client",
                    allowed_path_prefixes=["/"],
                    keys=[ApiKey(key="test-key", expires_at=None)],
                )
            ]
        ),
        dispatch_wait_timeout=30.0,
        dispatch_poll_interval=0.01,
        external_load_probe=inert_external_load_probe(),
        **limits,
    )


def _released_backend() -> HeldBackend:
    backend = HeldBackend()
    backend.release.set()
    return backend


def _register_payload(host_id: str) -> dict[str, object]:
    return {
        "host_id": host_id,
        "backend_type": "held",
        "context_window": 8192,
        "base_url": "http://127.0.0.1:9",
        "max_concurrent_requests": 1,
    }


def test_a_body_over_the_default_64_mib_limit_is_refused_with_413():
    client = TestClient(_app(_released_backend()))
    body = b" " * (64 * 1024 * 1024 + 1)

    response = client.post("/v1/chat/completions", content=body, headers=JSON_HEADERS)

    assert response.status_code == 413
    assert response.json()["error"]["code"] == "request_body_too_large"


def test_a_body_one_byte_over_a_configured_limit_is_refused_and_one_at_it_is_served():
    body = json.dumps(PAYLOAD).encode()
    client = TestClient(_app(_released_backend(), max_request_body_bytes=len(body)))

    at_limit = client.post("/v1/chat/completions", content=body, headers=JSON_HEADERS)
    over_limit = client.post("/v1/chat/completions", content=body + b" ", headers=JSON_HEADERS)

    assert (at_limit.status_code, over_limit.status_code) == (200, 413)


def test_a_chunked_body_without_content_length_is_counted_against_the_limit():
    body = json.dumps(PAYLOAD).encode()
    client = TestClient(_app(_released_backend(), max_request_body_bytes=len(body)))

    def chunks(extra: bytes):
        yield body[:10]
        yield body[10:] + extra

    at_limit = client.post("/v1/chat/completions", content=chunks(b""), headers=JSON_HEADERS)
    over_limit = client.post("/v1/chat/completions", content=chunks(b" "), headers=JSON_HEADERS)

    assert (at_limit.status_code, over_limit.status_code) == (200, 413)
    assert over_limit.json()["error"]["code"] == "request_body_too_large"


async def test_a_chat_that_finds_the_queue_full_gets_429_with_retry_after():
    backend = HeldBackend()
    queue = SchedulingQueue(max_depth=1)
    transport = httpx.ASGITransport(app=_app(backend, scheduling_queue=queue))
    async with httpx.AsyncClient(
        transport=transport, base_url="http://test", headers=AUTH_HEADERS
    ) as client:
        holding = asyncio.create_task(client.post("/v1/chat/completions", json=PAYLOAD))
        await backend.started.wait()
        waiting = asyncio.create_task(client.post("/v1/chat/completions", json=PAYLOAD))
        async with asyncio.timeout(5):
            while queue.depth() < 1:
                await asyncio.sleep(0.01)

        refused = await client.post("/v1/chat/completions", json=PAYLOAD)

        backend.release.set()
        holding_response, waiting_response = await holding, await waiting

    assert refused.status_code == 429
    assert int(refused.headers["Retry-After"]) > 0
    assert refused.json()["error"]["code"] == "queue_full"
    assert (holding_response.status_code, waiting_response.status_code) == (200, 200)


def test_heartbeats_for_two_node_ids_are_one_metric_series():
    metrics = MetricsRegistry()
    client = TestClient(_app(metrics_registry=metrics), headers=AUTH_HEADERS)
    for host_id in ("node-a", "node-b"):
        client.post("/v1/nodes/register", json=_register_payload(host_id))

    for host_id in ("node-a", "node-b"):
        client.post(f"/v1/nodes/{host_id}/heartbeat")

    assert metrics.request_counts(datetime.now(UTC)) == {
        "/v1/nodes/register": 2,
        "/v1/nodes/{host_id}/heartbeat": 2,
    }


def test_requests_to_unknown_paths_share_one_metric_series():
    metrics = MetricsRegistry()
    client = TestClient(_app(metrics_registry=metrics), headers=AUTH_HEADERS)

    for path in ("/no/such/path-1", "/no/such/path-2"):
        client.get(path)

    assert metrics.request_counts(datetime.now(UTC)) == {"unmatched": 2}


def test_removing_a_node_drops_its_health_state_and_keeps_the_others():
    monitor = HealthMonitor()
    client = TestClient(_app(health_monitor=monitor), headers=AUTH_HEADERS)
    now = datetime.now(UTC)
    for host_id in ("node-a", "node-b"):
        client.post("/v1/nodes/register", json=_register_payload(host_id))
        monitor.record_probe(host_id, healthy=False, at=now)
        monitor.record_model_probe(host_id, "test-model", healthy=False, at=now)

    client.delete("/v1/nodes/node-a")

    assert (monitor.has_probe_history("node-a"), monitor.tracked_models("node-a")) == (False, [])
    assert (monitor.has_probe_history("node-b"), monitor.tracked_models("node-b")) == (
        True,
        ["test-model"],
    )
