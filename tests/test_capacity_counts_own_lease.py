import asyncio
from datetime import UTC, datetime, timedelta

import httpx
from fastapi.testclient import TestClient
from registry_test_helpers import inert_external_load_probe, new_registry_db_path

from llm_home_lab.api.app import create_app
from llm_home_lab.backends.base import BackendHealth, BackendResponse
from llm_home_lab.health.monitor import HealthMonitor
from llm_home_lab.leases.models import LEASE_HEADER_NAME, LeaseSettings
from llm_home_lab.observability.alerts import AlertEvaluator
from llm_home_lab.observability.metrics import MetricsRegistry
from llm_home_lab.registry.registry import HostRegistry
from llm_home_lab.routing.engine import RoutingEngine
from llm_home_lab.routing.models import PolicyRule, RoutingPolicy
from llm_home_lab.scheduling.queue import SchedulingQueue
from llm_home_lab.security.key_store import ApiKeyStore
from llm_home_lab.security.models import ApiKey, ClientConfig

AUTH_HEADERS = {"Authorization": "Bearer test-key"}


def _permissive_key_store() -> ApiKeyStore:
    return ApiKeyStore(
        [
            ClientConfig(
                client_id="test-client",
                allowed_path_prefixes=["/"],
                keys=[ApiKey(key="test-key", expires_at=None)],
            )
        ]
    )


class _FakeBackend:
    def __init__(self, *, healthy: bool = True, models: list[str] | None = None) -> None:
        self.backend_id = "fake"
        self._healthy = healthy
        self._models = models

    async def check_health(self) -> BackendHealth:
        return BackendHealth(healthy=self._healthy, detail="ok" if self._healthy else "down")

    async def list_models(self) -> list[str] | None:
        return self._models

    async def complete(self, request) -> BackendResponse:
        return BackendResponse(
            model=request.model,
            content="ok",
            finish_reason="stop",
            prompt_tokens=1,
            completion_tokens=1,
        )


class _Clock:
    def __init__(self) -> None:
        self.now = datetime.now(UTC)

    def __call__(self) -> datetime:
        return self.now


def _app(*, backend_factory=None, health_monitor: HealthMonitor | None = None, lease_clock=None):
    policy = RoutingPolicy(rules=[PolicyRule(name="flat", score_fn=lambda c, ctx: 0.0)])
    return create_app(
        registry=HostRegistry(new_registry_db_path()),
        router=RoutingEngine(policy),
        health_monitor=health_monitor or HealthMonitor(),
        scheduling_queue=SchedulingQueue(),
        backend_factories={"fake": backend_factory or (lambda caps: _FakeBackend())},
        metrics_registry=MetricsRegistry(),
        alert_evaluator=AlertEvaluator([]),
        key_store=_permissive_key_store(),
        external_load_probe=inert_external_load_probe(),
        lease_settings=LeaseSettings(min_active_nodes=0),
        lease_clock=lease_clock,
    )


def _node_payload(host_id: str = "mini-3", **overrides) -> dict:
    base = {
        "host_id": host_id,
        "backend_type": "fake",
        "context_window": 8192,
        "base_url": f"http://{host_id}.local:8081",
        "max_concurrent_requests": 4,
    }
    return base | overrides


def test_an_unleased_caller_still_sees_only_online_unleased_hosts():
    client = TestClient(_app(), headers=AUTH_HEADERS)
    client.post("/v1/nodes/register", json=_node_payload("host-a", allowed_models=["gemma"]))
    client.post("/v1/nodes/register", json=_node_payload("host-b", allowed_models=["gemma"]))
    client.get("/health/ready")
    lease = client.post("/v1/node-leases", json={"holder": "ada", "host_id": "host-a"})
    assert lease.status_code == 201

    capacity = client.get("/v1/capacity", params={"model": "gemma"}).json()

    assert capacity == {"total_max_concurrent_requests": 4}


def test_a_caller_presenting_its_own_live_lease_also_counts_that_host():
    client = TestClient(_app(), headers=AUTH_HEADERS)
    client.post(
        "/v1/nodes/register",
        json=_node_payload(
            "host-a",
            allowed_models=["gemma"],
            model_limits={"gemma": {"max_concurrent_requests": 7}},
        ),
    )
    client.post("/v1/nodes/register", json=_node_payload("host-b", allowed_models=["gemma"]))
    client.get("/health/ready")
    lease = client.post("/v1/node-leases", json={"holder": "ada", "host_id": "host-a"})
    assert lease.status_code == 201
    token = lease.json()["token"]

    capacity = client.get(
        "/v1/capacity", params={"model": "gemma"}, headers={LEASE_HEADER_NAME: token}
    ).json()

    assert capacity == {"total_max_concurrent_requests": 11}


def test_a_host_leased_by_someone_else_stays_excluded():
    client = TestClient(_app(), headers=AUTH_HEADERS)
    client.post("/v1/nodes/register", json=_node_payload("host-a", allowed_models=["gemma"]))
    client.post("/v1/nodes/register", json=_node_payload("host-b", allowed_models=["gemma"]))
    client.get("/health/ready")
    lease_a = client.post("/v1/node-leases", json={"holder": "ada", "host_id": "host-a"})
    assert lease_a.status_code == 201
    other_lease = client.post("/v1/node-leases", json={"holder": "bea", "host_id": "host-b"})
    assert other_lease.status_code == 201
    other_token = other_lease.json()["token"]

    capacity = client.get(
        "/v1/capacity", params={"model": "gemma"}, headers={LEASE_HEADER_NAME: other_token}
    ).json()

    assert capacity == {"total_max_concurrent_requests": 4}


def test_a_released_lease_token_gets_the_unleased_count():
    client = TestClient(_app(), headers=AUTH_HEADERS)
    client.post("/v1/nodes/register", json=_node_payload("host-a", allowed_models=["gemma"]))
    client.post("/v1/nodes/register", json=_node_payload("host-b", allowed_models=["gemma"]))
    client.get("/health/ready")
    lease = client.post("/v1/node-leases", json={"holder": "ada", "host_id": "host-a"})
    assert lease.status_code == 201
    token = lease.json()["token"]
    released = client.delete("/v1/node-leases", headers={LEASE_HEADER_NAME: token})
    assert released.status_code == 200

    capacity = client.get(
        "/v1/capacity", params={"model": "gemma"}, headers={LEASE_HEADER_NAME: token}
    )

    assert capacity.status_code == 200
    assert capacity.json() == {"total_max_concurrent_requests": 8}


def test_an_unknown_lease_token_gets_the_unleased_count_excluding_held_hosts():
    client = TestClient(_app(), headers=AUTH_HEADERS)
    client.post("/v1/nodes/register", json=_node_payload("host-a", allowed_models=["gemma"]))
    client.post("/v1/nodes/register", json=_node_payload("host-b", allowed_models=["gemma"]))
    client.get("/health/ready")
    lease = client.post("/v1/node-leases", json={"holder": "ada", "host_id": "host-a"})
    assert lease.status_code == 201

    capacity = client.get(
        "/v1/capacity",
        params={"model": "gemma"},
        headers={LEASE_HEADER_NAME: "not-a-real-lease-token"},
    )

    assert capacity.status_code == 200
    assert capacity.json() == {"total_max_concurrent_requests": 4}


def test_an_expired_lease_token_gets_the_unleased_count():
    clock = _Clock()
    client = TestClient(_app(lease_clock=clock), headers=AUTH_HEADERS)
    client.post("/v1/nodes/register", json=_node_payload("host-a", allowed_models=["gemma"]))
    client.post("/v1/nodes/register", json=_node_payload("host-b", allowed_models=["gemma"]))
    client.get("/health/ready")
    lease = client.post("/v1/node-leases", json={"holder": "ada", "host_id": "host-a"})
    assert lease.status_code == 201
    token = lease.json()["token"]
    clock.now += timedelta(hours=1)

    capacity = client.get(
        "/v1/capacity", params={"model": "gemma"}, headers={LEASE_HEADER_NAME: token}
    )

    assert capacity.status_code == 200
    assert capacity.json() == {"total_max_concurrent_requests": 8}


async def test_a_lease_taken_over_during_inventory_lookup_stops_counting():
    class SlowInventory(_FakeBackend):
        def __init__(self):
            super().__init__(models=["gemma"])
            self.started = asyncio.Event()
            self.release = asyncio.Event()

        async def list_models(self):
            self.started.set()
            await self.release.wait()
            return self._models

    clock = _Clock()
    backend = SlowInventory()
    app = _app(backend_factory=lambda caps: backend, lease_clock=clock)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test", headers=AUTH_HEADERS
    ) as client:
        await client.post("/v1/nodes/register", json=_node_payload("host-a"))
        await client.get("/health/ready")
        # The health poll reads the inventory too; only the capacity read below opens the gate.
        backend.started.clear()
        lease = await client.post("/v1/node-leases", json={"holder": "ada", "host_id": "host-a"})
        assert lease.status_code == 201
        token = lease.json()["token"]
        capacity = asyncio.create_task(
            client.get(
                "/v1/capacity", params={"model": "gemma"}, headers={LEASE_HEADER_NAME: token}
            )
        )
        await backend.started.wait()
        clock.now += timedelta(hours=1)
        takeover = await client.post("/v1/node-leases", json={"holder": "bea", "host_id": "host-a"})
        assert takeover.status_code == 201
        backend.release.set()

        response = await capacity

    assert response.status_code == 200
    assert response.json() == {"total_max_concurrent_requests": 0}


def test_a_request_with_no_model_keeps_todays_total_of_online_hosts():
    client = TestClient(_app(), headers=AUTH_HEADERS)
    client.post("/v1/nodes/register", json=_node_payload("host-a", allowed_models=["gemma"]))
    client.post("/v1/nodes/register", json=_node_payload("host-b", allowed_models=["gemma"]))
    client.get("/health/ready")
    lease = client.post("/v1/node-leases", json={"holder": "ada", "host_id": "host-a"})
    assert lease.status_code == 201
    token = lease.json()["token"]

    capacity = client.get("/v1/capacity", headers={LEASE_HEADER_NAME: token}).json()

    assert capacity == {"total_max_concurrent_requests": 8}
