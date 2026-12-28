"""Unit tests for the model placement rules and the automatic switch process, without the
gateway's HTTP app. Intents: ADR 0022 and the on-demand model switching spec
(docs/specs/20261210-on-demand-model-switching.md); a refused switch reports why (issue #196)."""

import json
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest

from llm_home_lab.backends.client import (
    ClientModelEntry,
    NodeClientBackend,
    parse_capabilities,
    parse_status,
)
from llm_home_lab.backends.pool import BackendPool
from llm_home_lab.event_bus import EventBus
from llm_home_lab.fleet.client_nodes import AutomaticSwitch, ClientNodeDirectory, ClientNodeState
from llm_home_lab.health.monitor import HealthMonitor
from llm_home_lab.leases.book import NodeLeaseBook
from llm_home_lab.leases.models import LeaseSettings, ReservableHost
from llm_home_lab.placement.model_placement import (
    ClientNodeReader,
    ModelPlacement,
    PlacementSettings,
)
from llm_home_lab.placement.switch_process import ClientSwitchProcess
from llm_home_lab.placement.switch_rules import SwitchRefusal
from llm_home_lab.registry.models import HostCapabilities, HostCapacity, HostInfo
from llm_home_lab.registry.registry import HostRegistry
from llm_home_lab.scheduling.queue import SchedulingQueue

GATEWAY_HOLDER = "gateway-autoswap-5f0c"
NOW = datetime(2026, 12, 21, 9, 0, tzinfo=UTC)


def _catalog(node_id: str, default_engine: str, default_model: str) -> dict[str, Any]:
    """A node client contract v1 capabilities answer of a 32 GB node with two engines."""
    return {
        "contract_version": "1",
        "catalog_revision": "rev-0001",
        "node_id": node_id,
        "hardware": {
            "os_version": "26.4",
            "chip": "Apple M6",
            "memory_bytes": 34359738368,
            "wired_limit_mb": 29696,
        },
        "policy": {
            "default_engine": default_engine,
            "default_model": default_model,
            "default_holder_ttl_s": 180,
            "drain_timeout_s": 180,
            "warm_switch_timeout_s": 300,
            "cold_warmup_timeout_s": 1200,
        },
        "engines": [
            {
                "name": "llama-cpp",
                "kind": "managed",
                "models": [
                    {
                        "id": "gemma-4-e4b",
                        "presence": "hot",
                        "weights_present": True,
                        "aliases": ["e4b"],
                        "context_window": 131072,
                        "parallel": 4,
                        "tool_calling": True,
                        "estimated_ram_gb": 5.5,
                        "ram_measured": False,
                    },
                    {
                        "id": "qwen3-8b",
                        "presence": "cold",
                        "weights_present": True,
                        "aliases": ["qwen3"],
                        "context_window": 40960,
                        "parallel": 2,
                        "tool_calling": True,
                        "estimated_ram_gb": 9.0,
                        "ram_measured": False,
                    },
                ],
            },
            {
                "name": "splash",
                "kind": "managed",
                "models": [
                    {
                        "id": "qwen4-14b",
                        "presence": "hot",
                        "weights_present": True,
                        "aliases": [],
                        "context_window": 131072,
                        "parallel": 1,
                        "tool_calling": True,
                        "estimated_ram_gb": 9.0,
                        "ram_measured": False,
                    },
                    {
                        "id": "qwen4-35b-a3b",
                        "presence": "cold",
                        "weights_present": True,
                        "aliases": ["qwen4"],
                        "context_window": 131072,
                        "parallel": 1,
                        "tool_calling": True,
                        "estimated_ram_gb": 22.0,
                        "ram_measured": False,
                    },
                ],
            },
        ],
    }


class ScriptedNode:
    """A client node answering the node client contract v1 behind an ``httpx.MockTransport``.

    A switch it accepts is ready at once; ``rejects_plain_chat`` answers a plain-string chat
    with 422, as a Splash engine that takes only content arrays does.
    """

    def __init__(
        self,
        node_id: str,
        *,
        default_engine: str = "llama-cpp",
        default_model: str = "gemma-4-e4b",
        rejects_plain_chat: bool = False,
    ) -> None:
        self.node_id = node_id
        self.catalog = _catalog(node_id, default_engine, default_model)
        self.default = (default_engine, default_model)
        self.rejects_plain_chat = rejects_plain_chat
        self.active = self.default
        self.holder: str | None = None
        self.lab_in_flight = 0
        self.foreign_in_flight = 0
        # The control and chat requests the node took, in order; status reads are left out.
        self.requests: list[str] = []

    def status(self) -> dict[str, Any]:
        engine, model = self.active
        return {
            "contract_version": "1",
            "catalog_revision": "rev-0001",
            "state": "ready",
            "ready": True,
            "active_engine": engine,
            "active_model": model,
            "engine_total_slots": 1 if engine == "splash" else 4,
            "lab_in_flight": self.lab_in_flight,
            "foreign_in_flight": self.foreign_in_flight,
            "external_load": self.foreign_in_flight > 0,
            "memory_pressure": "normal",
            "swap_used_mb": 128,
            "holder": self.holder,
            "holder_expires_at": None if self.holder is None else "2026-12-21T09:03:00Z",
            "transition": None,
        }

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self._handle)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/v1/node/status":
            return httpx.Response(200, json=self.status())
        if path == "/v1/node/capabilities":
            return httpx.Response(200, json=self.catalog)
        body = json.loads(request.content.decode())
        if path == "/v1/node/switch":
            self.requests.append(f"switch {body['engine']}/{body['model']} for {body['holder']}")
            self.active = (body["engine"], body["model"])
            self.holder = body["holder"]
            return httpx.Response(202, json=self.status())
        if path == "/v1/node/release":
            self.requests.append(f"release for {body['holder']}")
            self.active = self.default
            self.holder = None
            return httpx.Response(202, json=self.status())
        if path == "/v1/chat/completions":
            self.requests.append(f"chat {body['model']}")
            if self.rejects_plain_chat:
                return httpx.Response(422, json={"error": "content must be an array"})
            chunk = {"choices": [{"delta": {"content": "Hi"}, "finish_reason": "stop"}]}
            sse = f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n"
            return httpx.Response(
                200, content=sse.encode(), headers={"content-type": "text/event-stream"}
            )
        return httpx.Response(404, json={"error": {"code": "not_found", "message": path}})


class Fleet:
    """Client nodes, the gateway's books about them, and the placement service over both."""

    def __init__(self, tmp_path: Path, **settings: Any) -> None:
        self.nodes: dict[str, ScriptedNode] = {}
        self.registry = HostRegistry(str(tmp_path / "registry.db"))
        self.client_nodes = ClientNodeDirectory(GATEWAY_HOLDER)
        self.health = HealthMonitor()
        # Any one node may be leased, whatever is left in ordinary routing.
        self.leases = NodeLeaseBook(LeaseSettings(min_active_nodes=0))
        self.queue = SchedulingQueue()
        self.pool = BackendPool({"client": self._backend})
        self.events = EventBus()
        self.settings = PlacementSettings(
            **{
                "min_model_dwell_s": 30.0,
                "model_idle_timeout_s": 60.0,
                "min_default_model_nodes": 0,
                "max_nodes_per_model": None,
                "poll_interval_s": 0.01,
                **settings,
            }
        )
        self.placement = ModelPlacement(
            registry=self.registry,
            client_nodes=self.client_nodes,
            backend_pool=self.pool,
            health_monitor=self.health,
            lease_book=self.leases,
            scheduling_queue=self.queue,
            reader=ClientNodeReader(
                is_same_client=self._is_same_client,
                read=self._read,
                sync=self._sync,
                is_enabled=lambda host_id: True,
            ),
            settings=self.settings,
            events=self.events,
            lease_now=lambda: NOW,
            health_now=lambda: NOW,
        )

    def _backend(self, capabilities: HostCapabilities) -> NodeClientBackend:
        node_id = capabilities.base_url.removeprefix("http://").removesuffix(".lan:8081")
        return NodeClientBackend(
            capabilities.base_url, 30.0, transport=self.nodes[node_id].transport()
        )

    def _is_same_client(self, host: HostInfo, state: ClientNodeState) -> bool:
        return self.client_nodes.get(host.host_id) is state and any(
            current.host_id == host.host_id for current in self.registry.hosts()
        )

    async def _read(self, host: HostInfo, state: ClientNodeState) -> object:
        status = parse_status(self.nodes[host.host_id].status())
        state.record_status(status)
        return status

    async def _sync(self, host: HostInfo) -> object:
        state = self.client_nodes.state_for(host.host_id)
        async with state.status_lock:
            return await self._read(host, state)

    def add(self, node: ScriptedNode) -> tuple[HostInfo, ClientNodeState]:
        """Register ``node`` as an announced client node and record its catalog and status."""
        self.nodes[node.node_id] = node
        self.registry.register(
            node.node_id,
            HostCapabilities(
                backend_type="client",
                context_window=131072,
                base_url=f"http://{node.node_id}.lan:8081",
                discovery="client",
            ),
            HostCapacity(max_concurrent_requests=4),
            at=NOW,
        )
        state = self.client_nodes.state_for(node.node_id)
        state.capabilities = parse_capabilities(node.catalog)
        state.record_status(parse_status(node.status()))
        state.catalog_stale = False
        return self.registry.get(node.node_id), state

    def entry(self, node_id: str, model: str) -> ClientModelEntry:
        state = self.client_nodes.get(node_id)
        assert state is not None and state.capabilities is not None
        entry = state.capabilities.find_model(model)
        assert entry is not None
        return entry

    def lease(self, node_id: str) -> None:
        self.leases.reserve(
            holder="alice",
            hosts=[ReservableHost(node_id, "online", True, True)],
            host_id=node_id,
            model=None,
            ceiling=None,
            now=NOW,
        )

    def queue_chats(self, model: str, count: int) -> None:
        for index in range(count):
            self.queue.enqueue(f"chat-{model}-{index}", f"session-{index}", 0, NOW, model=model)


def _no_status(fleet: Fleet, host: HostInfo, state: ClientNodeState) -> None:
    state.status = None


def _draining(fleet: Fleet, host: HostInfo, state: ClientNodeState) -> None:
    draining = {"state": "draining", "ready": False, "engine_total_slots": None}
    state.record_status(parse_status({**fleet.nodes["node-a"].status(), **draining}))


def _held_by_alice(fleet: Fleet, host: HostInfo, state: ClientNodeState) -> None:
    fleet.nodes["node-a"].holder = "alice"
    state.record_status(parse_status(fleet.nodes["node-a"].status()))


def _catalog_stale(fleet: Fleet, host: HostInfo, state: ClientNodeState) -> None:
    state.catalog_stale = True


def _gateway_chat(fleet: Fleet, host: HostInfo, state: ClientNodeState) -> None:
    fleet.registry.acquire_slot("node-a")


def _lab_chat(fleet: Fleet, host: HostInfo, state: ClientNodeState) -> None:
    fleet.nodes["node-a"].lab_in_flight = 1
    state.record_status(parse_status(fleet.nodes["node-a"].status()))


def _foreign_chat(fleet: Fleet, host: HostInfo, state: ClientNodeState) -> None:
    fleet.nodes["node-a"].foreign_in_flight = 1
    state.record_status(parse_status(fleet.nodes["node-a"].status()))


def _external_load(fleet: Fleet, host: HostInfo, state: ClientNodeState) -> None:
    state.record_status(parse_status({**fleet.nodes["node-a"].status(), "external_load": True}))


def _failed_probes(fleet: Fleet, host: HostInfo, state: ClientNodeState) -> None:
    for _ in range(3):
        fleet.health.record_probe("node-a", False, NOW)


def _leased(fleet: Fleet, host: HostInfo, state: ClientNodeState) -> None:
    fleet.lease("node-a")


def _model_just_changed(fleet: Fleet, host: HostInfo, state: ClientNodeState) -> None:
    state.changed_at = time.monotonic()


@pytest.mark.parametrize(
    ("make_unfit", "refusal"),
    [
        (_no_status, SwitchRefusal.NO_STATUS),
        (_draining, SwitchRefusal.NOT_READY),
        (_held_by_alice, SwitchRefusal.HOLDER_MISMATCH),
        (_catalog_stale, SwitchRefusal.CATALOG_STALE),
        (_gateway_chat, SwitchRefusal.GATEWAY_CHATS),
        (_lab_chat, SwitchRefusal.LAB_CHATS),
        (_foreign_chat, SwitchRefusal.FOREIGN_CHATS),
        (_external_load, SwitchRefusal.EXTERNAL_LOAD),
        (_failed_probes, SwitchRefusal.UNHEALTHY),
        (_leased, SwitchRefusal.LEASED),
        (_model_just_changed, SwitchRefusal.DWELL),
    ],
)
def test_a_refused_switch_names_the_condition_the_node_fails(
    tmp_path: Path,
    make_unfit: Callable[[Fleet, HostInfo, ClientNodeState], None],
    refusal: SwitchRefusal,
) -> None:
    # Spec: select a ready, unleased node with no gateway requests, no reported work and no
    # other holder, past the minimum dwell; issue #196: a refused switch reports why.
    fleet = Fleet(tmp_path)
    host, state = fleet.add(ScriptedNode("node-a"))
    make_unfit(fleet, host, state)

    reason = fleet.placement.switch_refusal(host, state, fleet.entry("node-a", "qwen3-8b"))

    assert reason == refusal


def test_an_idle_ready_node_on_its_default_may_switch(tmp_path: Path) -> None:
    # Spec: select a ready, unleased node with matching, present weights on a managed engine.
    fleet = Fleet(tmp_path)
    host, state = fleet.add(ScriptedNode("node-a"))

    reason = fleet.placement.switch_refusal(host, state, fleet.entry("node-a", "qwen3-8b"))

    assert reason is None


def test_a_node_may_switch_again_once_the_dwell_has_passed(tmp_path: Path) -> None:
    # Spec: track the minimum dwell following a successful model change.
    fleet = Fleet(tmp_path, min_model_dwell_s=30.0)
    host, state = fleet.add(ScriptedNode("node-a"))
    state.changed_at = time.monotonic() - 31

    reason = fleet.placement.switch_refusal(host, state, fleet.entry("node-a", "qwen3-8b"))

    assert reason is None


@pytest.mark.parametrize(
    ("holder", "refusal"),
    [(GATEWAY_HOLDER, None), (None, SwitchRefusal.HOLDER_MISMATCH)],
)
def test_a_takeover_needs_the_gateway_to_hold_the_node(
    tmp_path: Path, holder: str | None, refusal: SwitchRefusal | None
) -> None:
    # Spec: when another cold model needs the same node, the gateway can reuse its holder.
    fleet = Fleet(tmp_path)
    node = ScriptedNode("node-a")
    node.holder = holder
    host, state = fleet.add(node)

    reason = fleet.placement.switch_refusal(
        host, state, fleet.entry("node-a", "qwen3-8b"), reuse_holder=True
    )

    assert reason == refusal


@pytest.mark.parametrize(
    ("target", "refusal"),
    [("qwen4-35b-a3b", None), ("qwen4-14b", SwitchRefusal.SAME_MODEL)],
)
def test_a_splash_node_switches_only_to_a_splash_model_it_does_not_run(
    tmp_path: Path, target: str, refusal: SwitchRefusal | None
) -> None:
    # ADR 0022, LLHL-161 plan: a chat for another Splash model must not wait until the node
    # has gone back to its default model.
    fleet = Fleet(tmp_path)
    host, state = fleet.add(
        ScriptedNode("node-a", default_engine="splash", default_model="qwen4-14b")
    )

    reason = fleet.placement.switch_refusal(host, state, fleet.entry("node-a", target))

    assert reason == refusal


@pytest.mark.parametrize(
    ("make_unfit", "refusal"),
    [
        (_gateway_chat, SwitchRefusal.GATEWAY_CHATS),
        (_lab_chat, SwitchRefusal.LAB_CHATS),
        (_model_just_changed, SwitchRefusal.DWELL),
        (_leased, SwitchRefusal.LEASED),
        (None, SwitchRefusal.DEFAULT_MODEL_FLOOR),
    ],
)
def test_a_change_between_splash_models_keeps_every_other_rule(
    tmp_path: Path,
    make_unfit: Callable[[Fleet, HostInfo, ClientNodeState], None] | None,
    refusal: SwitchRefusal,
) -> None:
    # LLHL-161 plan: running chats, the dwell, a lease and the default-model floor still refuse.
    fleet = Fleet(tmp_path, min_default_model_nodes=1 if make_unfit is None else 0)
    host, state = fleet.add(
        ScriptedNode("node-a", default_engine="splash", default_model="qwen4-14b")
    )
    if make_unfit is not None:
        make_unfit(fleet, host, state)

    reason = fleet.placement.switch_refusal(host, state, fleet.entry("node-a", "qwen4-35b-a3b"))

    assert reason == refusal


@pytest.mark.parametrize(
    ("other_nodes", "refusal"),
    [([], SwitchRefusal.DEFAULT_MODEL_FLOOR), (["node-b"], None)],
)
def test_a_node_leaves_its_default_only_while_enough_others_stay_on_theirs(
    tmp_path: Path, other_nodes: list[str], refusal: SwitchRefusal | None
) -> None:
    # Spec: preserve a configurable minimum of ready, unleased client nodes on their defaults.
    fleet = Fleet(tmp_path, min_default_model_nodes=1)
    host, state = fleet.add(ScriptedNode("node-a"))
    for node_id in other_nodes:
        fleet.add(ScriptedNode(node_id))

    reason = fleet.placement.switch_refusal(host, state, fleet.entry("node-a", "qwen3-8b"))

    assert reason == refusal


def test_a_refused_switch_does_not_start(tmp_path: Path) -> None:
    # Issue #196: a refused switch reports why; the spec selects only an unleased node.
    fleet = Fleet(tmp_path)
    host, state = fleet.add(ScriptedNode("node-a"))
    fleet.lease("node-a")
    entry = fleet.entry("node-a", "qwen3-8b")

    reason = fleet.placement.begin_switch(host, entry, 180, 1200, reuse_holder=False)

    assert (reason, state.automatic) == (SwitchRefusal.LEASED, None)


def _hold(fleet: Fleet, model: str, *, last_used_s_ago: float) -> tuple[HostInfo, AutomaticSwitch]:
    """node-a, held by the gateway on ``model`` since 120 s ago."""
    node = ScriptedNode("node-a")
    host, state = fleet.add(node)
    entry = fleet.entry("node-a", model)
    node.active, node.holder = (entry.engine, entry.id), GATEWAY_HOLDER
    state.record_status(parse_status(node.status()))
    state.changed_at = time.monotonic() - 120
    operation = AutomaticSwitch(entry, ready=True, last_used=time.monotonic() - last_used_s_ago)
    state.automatic = operation
    return host, operation


def test_the_gateway_gives_a_node_back_once_its_model_idles_past_dwell(tmp_path: Path) -> None:
    # Spec: return to the default once dwell and idle have elapsed and no work uses the model.
    fleet = Fleet(tmp_path, min_model_dwell_s=30.0, model_idle_timeout_s=60.0)
    host, operation = _hold(fleet, "qwen3-8b", last_used_s_ago=61)
    state = fleet.client_nodes.get("node-a")
    assert state is not None

    may_end = fleet.placement.switch_may_end(host, state, operation, time.monotonic())

    assert may_end is True


@pytest.mark.parametrize(
    "keeps_it",
    ["dwell", "idle", "waiting_chat", "gateway_chat"],
)
def test_the_gateway_keeps_a_node_its_model_still_needs(tmp_path: Path, keeps_it: str) -> None:
    # Spec: return only once dwell and idle have elapsed and no queued or in-flight work uses
    # the automatic model.
    fleet = Fleet(tmp_path, min_model_dwell_s=30.0, model_idle_timeout_s=60.0)
    host, operation = _hold(fleet, "qwen3-8b", last_used_s_ago=10 if keeps_it == "idle" else 61)
    state = fleet.client_nodes.get("node-a")
    assert state is not None
    if keeps_it == "dwell":
        state.changed_at = time.monotonic() - 5
    elif keeps_it == "waiting_chat":
        fleet.queue_chats("qwen3", 1)
    elif keeps_it == "gateway_chat":
        fleet.registry.acquire_slot("node-a")

    may_end = fleet.placement.switch_may_end(host, state, operation, time.monotonic())

    assert may_end is False


def _busy_gemma_fleet(tmp_path: Path, **settings: Any) -> Fleet:
    """node-a serves gemma-4-e4b with all four slots busy; node-b idles on qwen3-8b."""
    fleet = Fleet(tmp_path, **settings)
    fleet.add(ScriptedNode("node-a"))
    fleet.add(ScriptedNode("node-b", default_model="qwen3-8b"))
    for _ in range(4):
        fleet.registry.acquire_slot("node-a")
    return fleet


async def test_a_model_with_every_slot_busy_and_chats_waiting_scales_out(tmp_path: Path) -> None:
    # Spec: when every slot serving a model is busy and requests wait, switch another node.
    fleet = _busy_gemma_fleet(tmp_path)
    fleet.queue_chats("gemma-4-e4b", 1)

    fleet.placement.maybe_scale_out("gemma-4-e4b")

    assert fleet.client_nodes.switching_to("gemma-4-e4b") == {"node-b"}
    await fleet.client_nodes.cancel_switches()


@pytest.mark.parametrize("holds_back", ["free_slot", "switch_on_its_way", "max_nodes"])
async def test_scale_out_waits_while_committed_slots_cover_the_queue(
    tmp_path: Path, holds_back: str
) -> None:
    # Spec: switch another node only when more requests wait than the slots already committed
    # to the model, and stop at the configured maximum number of nodes for it.
    fleet = _busy_gemma_fleet(
        tmp_path, max_nodes_per_model=1 if holds_back == "max_nodes" else None
    )
    fleet.queue_chats("gemma-4-e4b", 1)
    if holds_back == "free_slot":
        fleet.registry.release_slot("node-a")
    elif holds_back == "switch_on_its_way":
        fleet.add(ScriptedNode("node-c", default_model="qwen3-8b"))
        state_c = fleet.client_nodes.get("node-c")
        assert state_c is not None
        state_c.automatic = AutomaticSwitch(fleet.entry("node-c", "gemma-4-e4b"))

    fleet.placement.maybe_scale_out("gemma-4-e4b")

    state_b = fleet.client_nodes.get("node-b")
    assert state_b is not None and state_b.automatic is None


async def test_concurrent_chats_for_a_cold_model_start_one_switch(tmp_path: Path) -> None:
    # Spec: submit one switch for concurrent requests for the same model.
    fleet = Fleet(tmp_path)
    fleet.add(ScriptedNode("node-a"))
    fleet.add(ScriptedNode("node-b"))

    fleet.placement.start_switch("qwen3-8b", set())
    fleet.placement.start_switch("qwen3-8b", set())

    assert fleet.client_nodes.switching_to("qwen3-8b") == {"node-a"}
    await fleet.client_nodes.cancel_switches()


def _process(fleet: Fleet, model: str) -> tuple[ClientSwitchProcess, ClientNodeState]:
    host = fleet.registry.get("node-a")
    state = fleet.client_nodes.get("node-a")
    assert state is not None
    backend = fleet.pool.backend_for("node-a", host.capabilities)
    assert isinstance(backend, NodeClientBackend)
    operation = AutomaticSwitch(fleet.entry("node-a", model))
    state.automatic = operation
    return (
        ClientSwitchProcess(
            fleet.placement, host, state, backend, operation, 180, 1200, reuse_holder=False
        ),
        state,
    )


async def test_a_switch_claims_the_node_checks_a_plain_chat_and_gives_it_back(
    tmp_path: Path,
) -> None:
    # ADR 0022: hold the node while the model is used, check plain-string chat before
    # admitting requests, and release the holder after the idle period.
    fleet = Fleet(tmp_path, min_model_dwell_s=0.0, model_idle_timeout_s=0.0)
    node = ScriptedNode("node-a")
    fleet.add(node)
    process, state = _process(fleet, "qwen3-8b")

    await process.run()

    assert node.requests == [
        f"switch llama-cpp/qwen3-8b for {GATEWAY_HOLDER}",
        "chat qwen3-8b",
        f"release for {GATEWAY_HOLDER}",
    ]
    assert state.plain_chat == {("rev-0001", "llama-cpp", "qwen3-8b"): True}
    assert (state.automatic, node.active) == (None, ("llama-cpp", "gemma-4-e4b"))


async def test_a_model_refusing_a_plain_chat_is_skipped_and_its_node_given_back(
    tmp_path: Path,
) -> None:
    # Spec: skip a model on a node when the plain-string check rejects the request with a
    # validation error; the node is given back whatever ends the switch.
    fleet = Fleet(tmp_path)
    node = ScriptedNode("node-a", rejects_plain_chat=True)
    host, _ = fleet.add(node)
    process, state = _process(fleet, "qwen4-35b-a3b")

    await process.run()

    assert node.requests == [
        f"switch splash/qwen4-35b-a3b for {GATEWAY_HOLDER}",
        "chat qwen4-35b-a3b",
        f"release for {GATEWAY_HOLDER}",
    ]
    assert (state.automatic, node.holder) == (None, None)
    assert fleet.client_nodes.auto_target(host, "qwen4-35b-a3b") is None


async def test_a_switch_the_node_no_longer_meets_reports_why_and_sends_nothing(
    tmp_path: Path,
) -> None:
    # Issue #196: a refused switch reports why, here when the claim step reads the node again.
    fleet = Fleet(tmp_path)
    node = ScriptedNode("node-a")
    fleet.add(node)
    process, state = _process(fleet, "qwen3-8b")
    fleet.lease("node-a")

    await process.run()

    assert (process.refusal, node.requests, state.automatic) == (
        SwitchRefusal.LEASED,
        [],
        None,
    )
