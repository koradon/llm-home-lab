import asyncio
from dataclasses import replace
from datetime import UTC, datetime

from llm_home_lab.backends.base import RouterModelState
from llm_home_lab.placement.router_model_catalog import RouterModelCatalog
from llm_home_lab.registry.models import HostCapabilities, HostCapacity, HostInfo, SwapMode

# The states a llama-server router's model list reports while one model loads and one has crashed.
ROUTER_STATES = [
    RouterModelState(id="gemma-4-26b-a4b", state="loaded"),
    RouterModelState(id="qwen3-coder-30b", state="loading"),
    RouterModelState(id="devstral-small", state="failed", failed=True, exit_code=1),
]


def _node(swap_mode: SwapMode = "router", base_url: str = "http://node-a.lan:8080") -> HostInfo:
    return HostInfo(
        host_id="node-a",
        capabilities=HostCapabilities(
            backend_type="llamaserver",
            context_window=32768,
            base_url=base_url,
            swap_mode=swap_mode,
        ),
        capacity=HostCapacity(max_concurrent_requests=4),
        in_flight=0,
        last_seen=datetime(2026, 12, 21, 9, 0, tzinfo=UTC),
    )


# Issue #193, ADR 0016: a failed router entry blocks admission until the model list clears it,
# so a model list read that fails keeps the states the node last reported.
def test_a_failed_router_read_keeps_the_last_states_but_reports_none_available():
    catalog = RouterModelCatalog()
    catalog.sync("node-a", ROUTER_STATES)

    catalog.sync("node-a", None)

    assert catalog.has_states("node-a") is False
    assert catalog.states("node-a") == ROUTER_STATES
    assert catalog.is_failed(_node(), "devstral-small") is True


# Issue #193, ADR 0016: router model states decide failed and loading only on a router node.
def test_router_states_mark_failed_and_loading_models_only_on_a_router_node():
    catalog = RouterModelCatalog()
    catalog.sync("node-a", ROUTER_STATES)
    router, plain = _node(), _node(swap_mode="none")

    answers = {
        model: (
            catalog.is_failed(router, model),
            catalog.is_loading(router, model),
            catalog.is_failed(plain, model),
            catalog.is_loading(plain, model),
        )
        for model in ("gemma-4-26b-a4b", "qwen3-coder-30b", "devstral-small")
    }

    assert answers == {
        "gemma-4-26b-a4b": (False, False, False, False),
        "qwen3-coder-30b": (False, True, False, False),
        "devstral-small": (True, False, False, False),
    }


# Issue #193, issue #173: a failed inventory refresh keeps the last answer.
async def test_a_failed_inventory_read_keeps_the_last_answer_from_the_same_address():
    catalog = RouterModelCatalog()
    node = _node(swap_mode="none")
    answers: list[list[str] | None] = [["gemma-4-26b-a4b"], None]

    async def read() -> list[str] | None:
        return answers.pop(0)

    await catalog.refresh_inventory(node, read)
    first = catalog.inventory(node)
    await catalog.refresh_inventory(node, read)

    assert catalog.inventory(node) is first
    assert first is not None and first.loaded == ["gemma-4-26b-a4b"]


# Issue #193, issue #173: an inventory read from the node's old address is not its inventory.
def test_an_inventory_read_from_another_address_is_not_returned():
    catalog = RouterModelCatalog()
    catalog.remember_inventory(_node(swap_mode="none"), ["gemma-4-26b-a4b"])
    moved = _node(swap_mode="none", base_url="http://node-a.tailnet.ts.net:8080")

    inventory = catalog.inventory(moved)

    assert inventory is None


# Issue #193, issue #173: chats that find the same stale inventory start one read between them.
async def test_a_second_refresh_joins_the_inventory_read_already_running():
    catalog = RouterModelCatalog()
    node = _node(swap_mode="none")
    release = asyncio.Event()
    reads = 0

    async def read() -> list[str] | None:
        nonlocal reads
        reads += 1
        await release.wait()
        return ["gemma-4-26b-a4b"]

    first = catalog.refresh_inventory(node, read)
    second = catalog.refresh_inventory(node, read)
    release.set()
    await asyncio.gather(first, second)

    assert second is first
    assert reads == 1


# Issue #193: the records of a node that is no longer registered are dropped.
def test_keep_drops_the_records_of_nodes_no_longer_registered():
    catalog = RouterModelCatalog()
    node_b = replace(_node(swap_mode="none"), host_id="node-b")
    catalog.sync("node-a", ROUTER_STATES)
    catalog.sync("node-b", ROUTER_STATES)
    catalog.remember_inventory(node_b, ["gemma-4-26b-a4b"])

    catalog.keep(["node-a"])

    assert catalog.has_states("node-a") is True
    assert (catalog.has_states("node-b"), catalog.states("node-b")) == (False, ())
    assert catalog.inventory(node_b) is None


# Issue #193: shutting the gateway down stops every inventory read still running.
async def test_cancel_reads_stops_every_running_inventory_read():
    catalog = RouterModelCatalog()

    async def read() -> list[str] | None:
        await asyncio.sleep(3600)
        return None

    running = catalog.refresh_inventory(_node(swap_mode="none"), read)
    await asyncio.sleep(0)

    await catalog.cancel_reads()

    assert running.cancelled()
