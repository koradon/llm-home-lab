"""A chat waiting in the queue looks for a node again as soon as a slot frees or a node joins,
not only once its poll interval has passed (ADR 0035)."""

import asyncio
import threading

import httpx
from registry_test_helpers import inert_external_load_probe, new_registry_db_path

from llm_home_lab.api.app import create_app
from llm_home_lab.backends.base import BackendHealth, BackendResponse
from llm_home_lab.fleet.changes import ChangeSignal, wait_for_change
from llm_home_lab.health.monitor import HealthMonitor
from llm_home_lab.leases.models import LeaseSettings
from llm_home_lab.observability.alerts import AlertEvaluator
from llm_home_lab.observability.metrics import MetricsRegistry
from llm_home_lab.registry.registry import HostRegistry
from llm_home_lab.routing.engine import RoutingEngine
from llm_home_lab.routing.models import PolicyRule, RoutingPolicy
from llm_home_lab.scheduling.queue import SchedulingQueue
from llm_home_lab.security.key_store import ApiKeyStore
from llm_home_lab.security.models import ApiKey, ClientConfig

AUTH_HEADERS = {"Authorization": "Bearer test-key"}
MODEL = "fast-model"
CHAT = {"model": MODEL, "messages": [{"role": "user", "content": "hi"}]}
# Far longer than any wait below, so a chat that only polls never starts within one.
POLL_INTERVAL_S = 30.0
PROMPT_S = 2.0
FLAT = PolicyRule(name="flat", score_fn=lambda candidate, context: 0.0)


class _HeldBackend:
    """A node whose chats wait until the test lets them go."""

    def __init__(self, backend_id: str) -> None:
        self.backend_id = backend_id
        self.running = 0
        self.started = asyncio.Event()
        self.released = asyncio.Event()

    async def check_health(self) -> BackendHealth:
        return BackendHealth(healthy=True, detail="ok")

    async def complete(self, request) -> BackendResponse:
        self.running += 1
        self.started.set()
        await self.released.wait()
        return BackendResponse(
            model=request.model,
            content="ok",
            finish_reason="stop",
            prompt_tokens=1,
            completion_tokens=1,
        )


def _gateway(backends: dict[str, _HeldBackend], queue: SchedulingQueue) -> httpx.AsyncClient:
    app = create_app(
        registry=HostRegistry(new_registry_db_path()),
        router=RoutingEngine(RoutingPolicy(rules=[FLAT])),
        health_monitor=HealthMonitor(),
        scheduling_queue=queue,
        backend_factories={"fake": lambda caps: backends[caps.base_url]},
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
        lease_settings=LeaseSettings(min_active_nodes=0),
        dispatch_wait_timeout=2 * POLL_INTERVAL_S,
        dispatch_poll_interval=POLL_INTERVAL_S,
    )
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test", headers=AUTH_HEADERS
    )


async def _register(client: httpx.AsyncClient, node_id: str) -> None:
    response = await client.post(
        "/v1/nodes/register",
        json={
            "host_id": node_id,
            "backend_type": "fake",
            "context_window": 8192,
            "base_url": f"http://{node_id}.local:8081",
            "max_concurrent_requests": 1,
            "allowed_models": [MODEL],
        },
    )
    response.raise_for_status()


async def _until_queued(queue: SchedulingQueue, depth: int) -> None:
    async with asyncio.timeout(PROMPT_S):
        while queue.depth() < depth:
            await asyncio.sleep(0.001)


async def test_a_queued_chat_starts_as_soon_as_the_busy_node_frees_its_slot() -> None:
    node = _HeldBackend("node-a")
    queue = SchedulingQueue()
    async with _gateway({"http://node-a.local:8081": node}, queue) as client:
        await _register(client, "node-a")
        first = asyncio.create_task(client.post("/v1/chat/completions", json=CHAT))
        await node.started.wait()
        second = asyncio.create_task(client.post("/v1/chat/completions", json=CHAT))
        await _until_queued(queue, 1)

        node.released.set()

        responses = await asyncio.wait_for(asyncio.gather(first, second), PROMPT_S)

    assert [response.status_code for response in responses] == [200, 200]
    assert node.running == 2


async def test_a_queued_chat_goes_to_a_node_that_joins_while_it_waits() -> None:
    nodes = {f"http://{name}.local:8081": _HeldBackend(name) for name in ("node-a", "node-b")}
    busy, joining = nodes.values()
    queue = SchedulingQueue()
    async with _gateway(nodes, queue) as client:
        await _register(client, "node-a")
        first = asyncio.create_task(client.post("/v1/chat/completions", json=CHAT))
        await busy.started.wait()
        second = asyncio.create_task(client.post("/v1/chat/completions", json=CHAT))
        await _until_queued(queue, 1)
        joining.released.set()

        await _register(client, "node-b")

        response = await asyncio.wait_for(second, PROMPT_S)
        busy.released.set()
        await first

    assert response.status_code == 200
    assert (busy.running, joining.running) == (1, 1)


async def test_a_change_wakes_every_waiter_and_is_not_kept_for_later_ones() -> None:
    signal = ChangeSignal()
    early = [asyncio.create_task(wait_for_change([signal], timeout=30.0)) for _ in range(2)]
    await asyncio.sleep(0)

    signal.notify()

    await asyncio.wait_for(asyncio.gather(*early), PROMPT_S)
    late = asyncio.create_task(wait_for_change([signal], timeout=30.0))
    for _ in range(5):
        await asyncio.sleep(0)
    assert not late.done()
    signal.notify()
    await asyncio.wait_for(late, PROMPT_S)


async def test_a_change_made_on_another_thread_wakes_the_waiter() -> None:
    signal = ChangeSignal()
    waiter = asyncio.create_task(wait_for_change([signal], timeout=30.0))
    await asyncio.sleep(0)

    threading.Thread(target=signal.notify).start()

    await asyncio.wait_for(waiter, PROMPT_S)
