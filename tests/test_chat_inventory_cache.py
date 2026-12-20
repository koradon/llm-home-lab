"""A chat reads static hosts' model inventories from the health poller's cache.

A host that stops answering its inventory call must not delay a chat that another host can
serve: the chat path uses the inventory the poller last read, refreshes an entry older than a
short TTL in the background, and never reads the inventory of a host the health monitor
marks unhealthy.
"""

import asyncio
from datetime import UTC, datetime

import httpx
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
# Long enough that a chat which waited for a silent host's inventory fails the test instead of
# hanging it, short enough that the suite stays quick.
CHAT_DEADLINE_S = 2.0


class _StaticHost:
    def __init__(self, host_id: str, loaded: list[str]) -> None:
        self.host_id = host_id
        self.base_url = f"http://{host_id}:1234"
        self.loaded = loaded
        self.silent = False
        self.inventory_calls = 0
        self.completions = 0

    async def check_health(self) -> BackendHealth:
        return BackendHealth(healthy=True, detail="ok")

    async def list_models(self) -> list[str]:
        self.inventory_calls += 1
        if self.silent:
            await asyncio.Event().wait()
        return list(self.loaded)

    async def complete(self, request) -> BackendResponse:
        self.completions += 1
        return BackendResponse(
            model=request.model,
            content="hi",
            finish_reason="stop",
            prompt_tokens=1,
            completion_tokens=1,
        )


def _app(*hosts: _StaticHost, health_monitor: HealthMonitor, model_inventory_ttl_s: float):
    registry = HostRegistry(new_registry_db_path())
    for host in hosts:
        registry.register(
            host.host_id,
            HostCapabilities(backend_type="fake", context_window=8192, base_url=host.base_url),
            HostCapacity(max_concurrent_requests=4),
            at=datetime.now(UTC),
        )
    by_url = {host.base_url: host for host in hosts}
    return create_app(
        registry=registry,
        router=RoutingEngine(
            RoutingPolicy(rules=[PolicyRule(name="flat", score_fn=lambda c, ctx: 0.0)])
        ),
        health_monitor=health_monitor,
        scheduling_queue=SchedulingQueue(),
        backend_factories={"fake": lambda caps: by_url[caps.base_url]},
        metrics_registry=MetricsRegistry(),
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
        external_load_probe=inert_external_load_probe(),
        model_inventory_ttl_s=model_inventory_ttl_s,
    )


async def _chat(app, model: str) -> httpx.Response:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://gateway", headers=AUTH_HEADERS
    ) as client:
        return await asyncio.wait_for(
            client.post(
                "/v1/chat/completions",
                json={"model": model, "messages": [{"role": "user", "content": "hi"}]},
            ),
            timeout=CHAT_DEADLINE_S,
        )


async def _poll(app) -> None:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://gateway", headers=AUTH_HEADERS
    ) as client:
        await client.get("/health/ready")


async def test_a_chat_does_not_read_the_inventory_of_a_host_the_monitor_marks_unhealthy():
    silent = _StaticHost("host-a", loaded=[])
    silent.silent = True
    serving = _StaticHost("host-b", loaded=["m"])
    health_monitor = HealthMonitor(failure_threshold=1)
    health_monitor.record_probe("host-a", healthy=False, at=datetime.now(UTC))
    app = _app(silent, serving, health_monitor=health_monitor, model_inventory_ttl_s=60.0)

    async with app.router.lifespan_context(app):
        response = await _chat(app, "m")

    assert response.status_code == 200
    assert serving.completions == 1
    assert silent.inventory_calls == 0


async def test_a_chat_does_not_wait_for_the_background_refresh_of_a_stale_inventory():
    stalling = _StaticHost("host-a", loaded=["other-model"])
    serving = _StaticHost("host-b", loaded=["m"])
    app = _app(stalling, serving, health_monitor=HealthMonitor(), model_inventory_ttl_s=0.0)

    async with app.router.lifespan_context(app):
        await _poll(app)
        stalling.silent = True

        response = await _chat(app, "m")

    assert response.status_code == 200
    assert serving.completions == 1
    assert stalling.inventory_calls == 2


async def test_a_chat_within_the_ttl_answers_from_the_polled_inventory_without_reading_it():
    stalling = _StaticHost("host-a", loaded=["other-model"])
    serving = _StaticHost("host-b", loaded=["m"])
    app = _app(stalling, serving, health_monitor=HealthMonitor(), model_inventory_ttl_s=60.0)

    async with app.router.lifespan_context(app):
        await _poll(app)
        stalling.silent = True

        response = await _chat(app, "m")

    assert response.status_code == 200
    assert serving.completions == 1
    assert (stalling.inventory_calls, serving.inventory_calls) == (1, 1)
