"""The chat dispatch decision, run on the use case itself with no HTTP app (ADR 0035).

A chat is admitted only for a model some node serves, a leased chat stays on its leased node
and an open chat stays off it (ADR 0013), a chat waits in the queue while every node is busy
and is refused once its wait runs out, a chat goes to a node with a free slot, and a chat a
client node lost before any output goes once more to another node (ADR 0029).
"""

import asyncio
import contextlib
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine, Mapping
from datetime import UTC, datetime
from pathlib import Path

import pytest
from test_chat_resend import MODEL, URLS, _ScriptedNode
from test_client_discovery import NODE_TOKEN

from llm_home_lab.backends.base import BackendResponse, ChatBackend
from llm_home_lab.backends.client import NodeClientBackend
from llm_home_lab.backends.pool import BackendPool
from llm_home_lab.chat.models import ChatCompletionRequest
from llm_home_lab.dispatch.chat_nodes import ChatNodes
from llm_home_lab.dispatch.dispatch_chat import (
    ChatCall,
    CompletedChat,
    DispatchChat,
    DispatchSettings,
)
from llm_home_lab.dispatch.errors import ModelNotAvailableError
from llm_home_lab.dispatch.silence_check import NodeChatBook
from llm_home_lab.event_bus import EventBus
from llm_home_lab.fleet.client_nodes import ClientNodeDirectory
from llm_home_lab.fleet.client_sync import ClientNodeSync
from llm_home_lab.fleet.model_slots import ModelSlots
from llm_home_lab.fleet.node_caches import NodeCaches
from llm_home_lab.fleet.registration import NodeRegistration
from llm_home_lab.health.monitor import HealthMonitor
from llm_home_lab.health.registration_health import RegistrationHealth
from llm_home_lab.leases.book import NodeLeaseBook
from llm_home_lab.leases.models import ReservableHost
from llm_home_lab.placement.model_discovery import ModelDiscovery
from llm_home_lab.placement.model_placement import ModelPlacement, PlacementSettings
from llm_home_lab.placement.router_model_catalog import RouterModelCatalog
from llm_home_lab.registry.external_load import ExternalLoadBook
from llm_home_lab.registry.models import HostCapabilities, HostCapacity
from llm_home_lab.registry.registry import HostRegistry
from llm_home_lab.routing.engine import RoutingEngine
from llm_home_lab.routing.models import NoAvailableBackendError, PolicyRule, RoutingPolicy
from llm_home_lab.scheduling.queue import SchedulingQueue

PLAIN_MODEL = "gemma-4-e4b"
# Every wait on the use case or a backend ends here, so a broken dispatch fails the test
# instead of hanging the run.
WAIT_LIMIT_S = 5.0


def _now() -> datetime:
    return datetime.now(UTC)


async def _bounded(awaitable: Awaitable[object]) -> object:
    return await asyncio.wait_for(awaitable, WAIT_LIMIT_S)


async def _until(condition: Callable[[], bool]) -> None:
    async with asyncio.timeout(WAIT_LIMIT_S):
        while not condition():
            await asyncio.sleep(0.001)


@contextlib.asynccontextmanager
async def _in_background(
    coroutine: Coroutine[object, object, object],
) -> AsyncIterator[asyncio.Task[object]]:
    task = asyncio.create_task(coroutine)
    try:
        yield task
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


class _HeldBackend:
    """A plain node whose first answer waits until the test lets it go; later answers come at
    once."""

    def __init__(self, node_id: str) -> None:
        self.backend_id = node_id
        self.started = asyncio.Event()
        self.released = asyncio.Event()
        self.calls = 0

    async def complete(self, request: ChatCompletionRequest) -> BackendResponse:
        self.calls += 1
        if self.calls == 1:
            self.started.set()
            await self.released.wait()
        return BackendResponse(
            model=request.model,
            content="done",
            finish_reason="stop",
            prompt_tokens=1,
            completion_tokens=1,
        )


class _BusyBackend(_HeldBackend):
    """A plain node on which every chat stays in progress until the test lets them go."""

    async def complete(self, request: ChatCompletionRequest) -> BackendResponse:
        self.calls += 1
        await self.released.wait()
        return BackendResponse(
            model=request.model,
            content="done",
            finish_reason="stop",
            prompt_tokens=1,
            completion_tokens=1,
        )


class _Fleet:
    """The chat dispatch use case and the services it uses, wired as the gateway wires them."""

    def __init__(
        self,
        tmp_path: Path,
        backend_factories: Mapping[str, Callable[[HostCapabilities], ChatBackend]],
        *,
        wait_timeout_s: float = 30.0,
    ) -> None:
        self.registry = HostRegistry(str(tmp_path / "registry.db"))
        self.lease_book = NodeLeaseBook()
        self.events = EventBus()
        health_monitor = HealthMonitor()
        self.scheduling_queue = SchedulingQueue()
        client_nodes = ClientNodeDirectory()
        catalog = RouterModelCatalog()
        external_loads = ExternalLoadBook()
        backend_pool = BackendPool(backend_factories, time.monotonic)
        health = RegistrationHealth(self.registry, health_monitor)
        client_sync = ClientNodeSync(
            registry=self.registry,
            client_nodes=client_nodes,
            backend_pool=backend_pool,
            health=health,
            external_loads=external_loads,
            lease_book=self.lease_book,
            lease_now=_now,
            health_now=_now,
        )
        reader = client_sync.reader()
        placement = ModelPlacement(
            registry=self.registry,
            client_nodes=client_nodes,
            backend_pool=backend_pool,
            health_monitor=health_monitor,
            lease_book=self.lease_book,
            scheduling_queue=self.scheduling_queue,
            reader=reader,
            settings=PlacementSettings(
                min_model_dwell_s=30.0,
                model_idle_timeout_s=60.0,
                min_default_model_nodes=0,
                max_nodes_per_model=None,
                poll_interval_s=0.05,
            ),
            events=self.events,
            lease_now=_now,
            health_now=_now,
        )
        discovery = ModelDiscovery(
            registry=self.registry,
            client_nodes=client_nodes,
            backend_pool=backend_pool,
            router_model_catalog=catalog,
            health_monitor=health_monitor,
            model_placement=placement,
            reader=reader,
            health_now=_now,
            inventory_ttl_s=2.0,
        )
        self.registration = NodeRegistration(
            registry=self.registry,
            client_nodes=client_nodes,
            router_model_catalog=catalog,
            health_monitor=health_monitor,
            client_sync=client_sync,
            caches=NodeCaches(
                registry=self.registry,
                backend_pool=backend_pool,
                external_loads=external_loads,
                router_model_catalog=catalog,
                client_nodes=client_nodes,
            ),
            events=self.events,
        )
        self.dispatch_chat = DispatchChat(
            registry=self.registry,
            router=RoutingEngine(
                RoutingPolicy(
                    rules=[PolicyRule(name="least-loaded", score_fn=lambda c, ctx: -c.latency_ms)]
                )
            ),
            scheduling_queue=self.scheduling_queue,
            lease_book=self.lease_book,
            client_nodes=client_nodes,
            router_model_catalog=catalog,
            health_monitor=health_monitor,
            health=health,
            model_placement=placement,
            model_discovery=discovery,
            slots=ModelSlots(self.registry, client_nodes),
            chat_nodes=ChatNodes(
                registry=self.registry,
                backend_pool=backend_pool,
                health_monitor=health_monitor,
                router_model_catalog=catalog,
                model_placement=placement,
                model_discovery=discovery,
                node_chats=NodeChatBook(time.monotonic),
                silence_clock=time.monotonic,
                silence_sleep=asyncio.sleep,
            ),
            events=self.events,
            settings=DispatchSettings(wait_timeout_s=wait_timeout_s, poll_interval_s=0.01),
            health_now=_now,
            lease_now=_now,
        )

    def register_plain(self, node_id: str, *, allowed_models: list[str], slots: int = 1) -> None:
        self.registry.register(
            node_id,
            HostCapabilities(
                backend_type="plain",
                context_window=8192,
                base_url=f"http://{node_id}.example:8080",
                allowed_models=allowed_models,
            ),
            HostCapacity(max_concurrent_requests=slots),
            at=_now(),
        )

    def lease(self, node_id: str) -> str:
        hosts = [
            ReservableHost(host.host_id, "online", healthy=True, serves_requested_model=True)
            for host in self.registry.hosts()
        ]
        return self.lease_book.reserve(
            holder="benchmark", hosts=hosts, host_id=node_id, model=None, ceiling=None, now=_now()
        ).token


def _plain_fleet(
    tmp_path: Path,
    *node_ids: str,
    allowed_models: list[str] | None = None,
    wait_timeout_s: float = 30.0,
) -> tuple[_Fleet, dict[str, _HeldBackend]]:
    backends = {f"http://{node_id}.example:8080": _HeldBackend(node_id) for node_id in node_ids}
    fleet = _Fleet(
        tmp_path,
        {"plain": lambda caps: backends[caps.base_url]},
        wait_timeout_s=wait_timeout_s,
    )
    for node_id in node_ids:
        fleet.register_plain(node_id, allowed_models=allowed_models or [PLAIN_MODEL])
    return fleet, {backend.backend_id: backend for backend in backends.values()}


def _call(model: str = PLAIN_MODEL, *, lease_token: str | None = None) -> ChatCall:
    request = ChatCompletionRequest.model_validate(
        {"model": model, "messages": [{"role": "user", "content": "Answer"}]}
    )
    return ChatCall(request=request, lease_token=lease_token)


async def test_a_chat_for_a_model_no_node_serves_is_refused_before_any_send(
    tmp_path: Path,
) -> None:
    fleet, backends = _plain_fleet(tmp_path, "node-a", allowed_models=["other-model"])

    with pytest.raises(ModelNotAvailableError, match="no registered host serves model"):
        await _bounded(fleet.dispatch_chat(_call(PLAIN_MODEL)))

    assert backends["node-a"].calls == 0


async def test_a_leased_chat_stays_on_its_leased_node(tmp_path: Path) -> None:
    fleet, backends = _plain_fleet(tmp_path, "node-a", "node-b")
    token = fleet.lease("node-b")
    for backend in backends.values():
        backend.released.set()

    outcome = await _bounded(fleet.dispatch_chat(_call(lease_token=token)))

    assert isinstance(outcome, CompletedChat)
    assert outcome.node_id == "node-b"
    assert (backends["node-a"].calls, backends["node-b"].calls) == (0, 1)


async def test_an_open_chat_stays_off_a_leased_node(tmp_path: Path) -> None:
    fleet, backends = _plain_fleet(tmp_path, "node-a", "node-b")
    fleet.lease("node-a")
    for backend in backends.values():
        backend.released.set()

    outcome = await _bounded(fleet.dispatch_chat(_call()))

    assert isinstance(outcome, CompletedChat)
    assert outcome.node_id == "node-b"
    assert backends["node-a"].calls == 0


async def test_a_chat_goes_to_the_node_with_a_free_slot(tmp_path: Path) -> None:
    fleet, backends = _plain_fleet(tmp_path, "node-a", "node-b")
    async with _in_background(fleet.dispatch_chat(_call())) as first:
        await _bounded(backends["node-a"].started.wait())
        backends["node-b"].released.set()

        second = await _bounded(fleet.dispatch_chat(_call()))

        backends["node-a"].released.set()
        first_outcome = await _bounded(first)

    assert isinstance(first_outcome, CompletedChat) and isinstance(second, CompletedChat)
    assert (first_outcome.node_id, second.node_id) == ("node-a", "node-b")


# ADR 0025, amendment: node load is a share of slots, so the affinity slack must be one too.
async def test_chats_with_one_prompt_reach_an_idle_node_before_the_warm_one_is_full(
    tmp_path: Path,
) -> None:
    backends = {node_id: _BusyBackend(node_id) for node_id in ("node-a", "node-b")}
    by_url = {f"http://{node_id}.example:8080": node for node_id, node in backends.items()}
    fleet = _Fleet(tmp_path, {"plain": lambda caps: by_url[caps.base_url]})
    for node_id in backends:
        fleet.register_plain(node_id, allowed_models=[PLAIN_MODEL], slots=8)
    messages = [{"role": "system", "content": "Judge the fact. " * 200}]
    call = ChatCall(
        request=ChatCompletionRequest.model_validate({"model": PLAIN_MODEL, "messages": messages})
    )

    async with contextlib.AsyncExitStack() as chats:
        for sent in range(1, 7):
            await chats.enter_async_context(_in_background(fleet.dispatch_chat(call)))
            await _until(lambda sent=sent: sum(b.calls for b in backends.values()) == sent)

        assert backends["node-a"].calls < 6
        assert backends["node-b"].calls >= 2


async def test_a_chat_waits_in_the_queue_until_the_busy_node_frees_its_slot(
    tmp_path: Path,
) -> None:
    fleet, backends = _plain_fleet(tmp_path, "node-a")
    backend = backends["node-a"]
    queue = fleet.scheduling_queue
    async with _in_background(fleet.dispatch_chat(_call())) as first:
        await _bounded(backend.started.wait())
        async with _in_background(fleet.dispatch_chat(_call())) as second:
            await _until(lambda: queue.depth() == 1)
            queued_while_busy = (queue.depth(), second.done())

            backend.released.set()
            outcomes = [await _bounded(first), await _bounded(second)]

    assert queued_while_busy == (1, False)
    assert queue.depth() == 0
    assert all(isinstance(outcome, CompletedChat) for outcome in outcomes)
    assert [getattr(outcome, "node_id", None) for outcome in outcomes] == ["node-a", "node-a"]
    assert backend.calls == 2


async def test_a_chat_is_refused_once_its_wait_for_a_node_runs_out(tmp_path: Path) -> None:
    fleet, backends = _plain_fleet(tmp_path, "node-a", wait_timeout_s=0.05)
    async with _in_background(fleet.dispatch_chat(_call())) as first:
        await _bounded(backends["node-a"].started.wait())

        with pytest.raises(NoAvailableBackendError, match="before the dispatch timeout"):
            await _bounded(fleet.dispatch_chat(_call()))

        backends["node-a"].released.set()
        await _bounded(first)

    assert fleet.scheduling_queue.depth() == 0
    assert backends["node-a"].calls == 1


async def test_a_chat_a_client_node_lost_before_any_output_goes_once_to_another_node(
    tmp_path: Path,
) -> None:
    nodes = {
        URLS["node-a"]: _ScriptedNode("node-a", "lost"),
        URLS["node-b"]: _ScriptedNode("node-b", "ok"),
    }
    fleet = _Fleet(
        tmp_path,
        {
            "client": lambda caps: NodeClientBackend(
                base_url=caps.base_url,
                timeout=10.0,
                bearer_token=NODE_TOKEN,
                transport=nodes[caps.base_url].transport(),
            )
        },
    )
    for url, node in nodes.items():
        await fleet.registration.announce(node.node_id, url, None)

    outcome = await _bounded(fleet.dispatch_chat(_call(MODEL)))

    assert isinstance(outcome, CompletedChat)
    assert outcome.node_id == "node-b"
    assert [node.posts for node in nodes.values()] == [1, 1]
