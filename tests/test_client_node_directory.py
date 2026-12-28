import asyncio
import time
from datetime import UTC, datetime
from typing import Any

from llm_home_lab.backends.client import (
    ClientCapabilitiesSnapshot,
    ClientStatusSnapshot,
    parse_capabilities,
    parse_status,
)
from llm_home_lab.fleet.client_nodes import AutomaticSwitch, ClientNodeDirectory
from llm_home_lab.registry.models import HostCapabilities, HostCapacity, HostInfo

GATEWAY_HOLDER = "gateway-autoswap-5f0c"

# The node client contract's capabilities and status answers, as a 16 GB node reports them.
CAPABILITIES: dict[str, Any] = {
    "contract_version": "1",
    "catalog_revision": "example-1",
    "node_id": "node-a",
    "hardware": {
        "os_version": "15.0",
        "chip": "Apple M4",
        "memory_bytes": 17179869184,
        "wired_limit_mb": 12288,
    },
    "policy": {
        "default_engine": "llama-cpp",
        "default_model": "gemma-4-e4b",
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
                    "aliases": ["gemma-4-e4b-it"],
                    "context_window": 32768,
                    "parallel": 4,
                    "tool_calling": True,
                    "estimated_ram_gb": 6.5,
                    "ram_measured": True,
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
                {
                    "id": "example-large",
                    "presence": "cold",
                    "weights_present": False,
                    "aliases": [],
                    "context_window": 8192,
                    "parallel": 1,
                    "tool_calling": False,
                    "estimated_ram_gb": 20.0,
                    "ram_measured": False,
                },
            ],
        },
        {"name": "external", "kind": "observed", "models": []},
    ],
}

STATUS: dict[str, Any] = {
    "contract_version": "1",
    "catalog_revision": "example-1",
    "state": "ready",
    "ready": True,
    "active_engine": "llama-cpp",
    "active_model": "gemma-4-e4b",
    "engine_total_slots": 4,
    "lab_in_flight": 0,
    "foreign_in_flight": 0,
    "external_load": False,
    "memory_pressure": "normal",
    "swap_used_mb": 0,
    "holder": None,
    "holder_expires_at": None,
    "transition": None,
}


def _capabilities(**fields: Any) -> ClientCapabilitiesSnapshot:
    snapshot = parse_capabilities({**CAPABILITIES, **fields})
    assert snapshot is not None
    return snapshot


def _status(**fields: Any) -> ClientStatusSnapshot:
    snapshot = parse_status({**STATUS, **fields})
    assert snapshot is not None
    return snapshot


def _client_node(node_id: str = "node-a", **capabilities: Any) -> HostInfo:
    return HostInfo(
        host_id=node_id,
        capabilities=HostCapabilities(
            backend_type="client",
            context_window=32768,
            base_url=f"http://{node_id}.lan:8081",
            discovery="client",
            **capabilities,
        ),
        capacity=HostCapacity(max_concurrent_requests=4),
        in_flight=0,
        last_seen=datetime(2026, 12, 21, 9, 0, tzinfo=UTC),
    )


def _directory_with_ready_node(**status: Any) -> ClientNodeDirectory:
    directory = ClientNodeDirectory(GATEWAY_HOLDER)
    state = directory.state_for("node-a")
    state.capabilities = _capabilities()
    state.record_status(_status(**status))
    return directory


def _not_leased(host_id: str) -> bool:
    return False


# Issue #193, ADR 0022: a chat may name a client node's catalog model by its id or an alias.
def test_a_ready_node_serves_its_active_model_by_id_and_by_alias_only():
    directory = _directory_with_ready_node()
    node = _client_node()

    answers = {
        name: directory.serves(node, name, _not_leased)
        for name in ("gemma-4-e4b", "gemma-4-e4b-it", "qwen3-8b")
    }

    assert answers == {"gemma-4-e4b": True, "gemma-4-e4b-it": True, "qwen3-8b": False}


# Issue #193, spec on-demand model switching: a node with another holder takes ordinary chats
# only while that holder's lease is live.
def test_a_node_held_by_another_holder_serves_only_under_a_live_lease():
    directory = _directory_with_ready_node(holder="agent-measure-1")
    node = _client_node()
    asked: list[str] = []

    def leased(host_id: str) -> bool:
        asked.append(host_id)
        return host_id == "node-a"

    without_lease = directory.serves(node, "gemma-4-e4b", _not_leased)
    with_lease = directory.serves(node, "gemma-4-e4b", leased)

    assert (without_lease, with_lease) == (False, True)
    assert asked == ["node-a"]


# Issue #193, ADR 0022: a node the gateway is switching takes chats only once the switch is ready.
def test_a_node_under_an_automatic_switch_serves_only_once_the_switch_is_ready():
    directory = _directory_with_ready_node(holder=GATEWAY_HOLDER, active_model="qwen3-8b")
    state = directory.get("node-a")
    assert state is not None and state.capabilities is not None
    state.automatic = AutomaticSwitch(state.capabilities.models[1])
    node = _client_node()

    while_warming = directory.serves(node, "qwen3", _not_leased)
    state.automatic.ready = True
    once_ready = directory.serves(node, "qwen3", _not_leased)

    assert (while_warming, once_ready) == (False, True)


# Issue #193, spec on-demand model switching: the dwell runs from a model change, not from the
# first ready status the gateway reads.
def test_the_dwell_clock_starts_only_when_the_ready_model_changes():
    directory = ClientNodeDirectory(GATEWAY_HOLDER)
    state = directory.state_for("node-a")
    state.record_status(_status())
    state.record_status(_status())
    unchanged = state.changed_at
    before = time.monotonic()

    state.record_status(_status(active_model="qwen3-8b"))

    after = time.monotonic()
    assert unchanged is None
    assert state.changed_at is not None and before <= state.changed_at <= after


# Issue #193, spec on-demand model switching: a hot catalog entry uses the warm load limit, any
# other the cold warmup limit, each after the drain limit.
def test_an_automatic_switch_target_carries_the_drain_and_load_limits_for_its_presence():
    directory = _directory_with_ready_node()
    node = _client_node()

    hot = directory.auto_target(node, "gemma-4-e4b")
    cold = directory.auto_target(node, "qwen3")

    assert hot is not None and cold is not None
    assert (hot[0].id, hot[1], hot[2]) == ("gemma-4-e4b", 180, 300)
    assert (cold[0].id, cold[1], cold[2]) == ("qwen3-8b", 180, 1200)


# Issue #193, spec on-demand model switching: a node is switched only to a model whose weights
# are present and which did not fail the plain-string chat check.
def test_no_automatic_switch_targets_missing_weights_or_a_model_that_failed_the_chat_check():
    directory = _directory_with_ready_node()
    state = directory.get("node-a")
    assert state is not None
    state.plain_chat[("example-1", "llama-cpp", "qwen3-8b")] = False
    node = _client_node()

    targets = [directory.auto_target(node, name) for name in ("example-large", "qwen3-8b")]

    assert targets == [None, None]


# Issue #193, ADR 0022: a chat waiting under any of a model's names counts toward scaling out.
def test_names_for_a_model_gather_the_aliases_every_node_catalog_gives_it():
    directory = ClientNodeDirectory(GATEWAY_HOLDER)
    directory.state_for("node-a").capabilities = _capabilities()
    other_engines = [
        {
            **CAPABILITIES["engines"][0],
            "models": [{**CAPABILITIES["engines"][0]["models"][0], "aliases": ["e4b"]}],
        }
    ]
    directory.state_for("node-b").capabilities = _capabilities(
        node_id="node-b", engines=other_engines
    )

    names = directory.names_for_model("gemma-4-e4b")

    assert names == {"gemma-4-e4b", "gemma-4-e4b-it", "e4b"}


def _engines_naming(model_id: str, *aliases: str) -> list[dict[str, Any]]:
    engine = CAPABILITIES["engines"][0]
    entry = {**engine["models"][0], "id": model_id, "aliases": list(aliases)}
    return [{**engine, "models": [entry]}]


# LLHL-161 plan: an alias and the full id are one model for session and prefix affinity.
def test_a_model_has_one_canonical_id_whatever_name_a_chat_uses():
    directory = _directory_with_ready_node()

    ids = [
        directory.canonical_model(name)
        for name in ("gemma-4-e4b-it", "gemma-4-e4b", "model-of-a-static-host")
    ]

    assert ids == ["gemma-4-e4b", "gemma-4-e4b", "model-of-a-static-host"]


# LLHL-161 plan: one name must give one affinity key, whichever node registered first.
def test_the_canonical_id_does_not_depend_on_the_order_the_nodes_registered_in():
    catalogs = {
        "node-a": _engines_naming("org/Qwen-B", "qwen", "org/Qwen-C"),
        "node-b": _engines_naming("org/Qwen-A", "qwen"),
        "node-c": _engines_naming("org/Qwen-C"),
    }
    answers = []

    for order in (list(catalogs), list(reversed(catalogs))):
        directory = ClientNodeDirectory(GATEWAY_HOLDER)
        for node_id in order:
            directory.state_for(node_id).capabilities = _capabilities(
                node_id=node_id, engines=catalogs[node_id]
            )
        answers.append([directory.canonical_model(name) for name in ("qwen", "org/Qwen-C")])

    assert answers == [["org/Qwen-A", "org/Qwen-C"]] * 2


# Issue #193, spec on-demand model switching: committed slots include the slot count of nodes
# still switching to the model.
def test_incoming_slots_count_only_switches_that_are_not_ready_yet():
    directory = ClientNodeDirectory(GATEWAY_HOLDER)
    qwen = _capabilities().models[1]
    for node_id, ready in (("node-a", False), ("node-b", True)):
        directory.state_for(node_id).automatic = AutomaticSwitch(qwen, ready=ready)

    slots = directory.incoming_slots("qwen3")

    assert slots == 2


# Issue #193: the state of a node that is no longer registered is dropped.
def test_keep_drops_the_state_of_nodes_no_longer_registered():
    directory = ClientNodeDirectory(GATEWAY_HOLDER)
    kept = directory.state_for("node-a")
    directory.state_for("node-b")

    directory.keep(["node-a"])

    assert directory.get("node-a") is kept
    assert directory.get("node-b") is None


# Issue #193: shutting the gateway down stops every automatic switch still running.
async def test_cancel_switches_stops_every_running_switch():
    directory = ClientNodeDirectory(GATEWAY_HOLDER)
    switch = asyncio.create_task(asyncio.sleep(3600))
    directory.track_switch(switch)

    await directory.cancel_switches()

    assert switch.cancelled()
