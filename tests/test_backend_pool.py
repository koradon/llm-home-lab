from dataclasses import replace
from datetime import UTC, datetime

import pytest

from llm_home_lab.backends.base import NodeUnroutableError
from llm_home_lab.backends.llamaserver import LlamaCPPServerBackend
from llm_home_lab.backends.pool import BackendPool
from llm_home_lab.registry.models import HostCapabilities, HostCapacity, HostInfo, NodeAddress

NODE_URL = "http://node-a.invalid:8080"
LAN_URLS = {"node-a": "http://192.168.1.20:8080", "node-b": "http://192.168.1.21:8080"}


# Issue #179: a backend replaced because a field its factory reads has changed is closed.
async def test_a_backend_replaced_for_a_new_swap_mode_is_closed():
    pool = BackendPool(
        {
            "llamaserver": lambda caps: LlamaCPPServerBackend(
                caps.base_url, timeout=None, swap_mode=caps.swap_mode
            )
        }
    )
    capabilities = HostCapabilities(
        backend_type="llamaserver", context_window=8192, base_url=NODE_URL
    )
    first = pool.get("node-a", capabilities, NODE_URL)

    second = pool.get("node-a", replace(capabilities, swap_mode="router"), NODE_URL)
    await pool.wait_closed()

    assert isinstance(first, LlamaCPPServerBackend)
    assert isinstance(second, LlamaCPPServerBackend)
    assert (first.swap_mode, second.swap_mode) == ("none", "router")
    assert first._client.is_closed is True
    assert second._client.is_closed is False


def _llamaserver_pool(built: list[str] | None = None) -> BackendPool:
    def build(caps: HostCapabilities) -> LlamaCPPServerBackend:
        if built is not None:
            built.append(caps.base_url)
        return LlamaCPPServerBackend(caps.base_url, timeout=None, swap_mode=caps.swap_mode)

    return BackendPool({"llamaserver": build})


def _two_address_node(host_id: str = "node-a", enabled: bool = True) -> HostInfo:
    return HostInfo(
        host_id=host_id,
        capabilities=HostCapabilities(
            backend_type="llamaserver",
            context_window=8192,
            base_url=f"http://{host_id}.invalid:8080",
            addresses=[
                NodeAddress(url=f"http://{host_id}.tailnet.ts.net:8080", network_type="tailscale"),
                NodeAddress(url=LAN_URLS[host_id], network_type="lan"),
            ],
            enabled=enabled,
        ),
        capacity=HostCapacity(max_concurrent_requests=2),
        in_flight=0,
        last_seen=datetime(2026, 12, 21, 9, 0, tzinfo=UTC),
    )


# Issue #193, ADR 0027: a node's traffic goes to its LAN address first, and the pool remembers
# the backend of that route for probes that check they still talk to it.
def test_a_node_with_two_addresses_is_routed_over_its_lan_address():
    pool = _llamaserver_pool()
    node = _two_address_node()

    backend, target = pool.backend_and_target(node.host_id, node.capabilities)

    assert (target.kind, target.url) == ("lan", "http://192.168.1.20:8080")
    assert isinstance(backend, LlamaCPPServerBackend)
    assert backend.backend_id == "node-a"
    assert pool.current_backend("node-a") is backend


# Issue #193, ADR 0027: a disabled node gets no traffic, so no backend is built for it.
def test_a_disabled_node_is_unroutable_and_gets_no_backend():
    built: list[str] = []
    pool = _llamaserver_pool(built)
    node = _two_address_node(enabled=False)

    with pytest.raises(NodeUnroutableError, match="node node-a is disabled"):
        pool.backend_and_target(node.host_id, node.capabilities)

    assert pool.routable(node.host_id, node.capabilities) is False
    assert (built, pool.current_backend("node-a")) == ([], None)


# Issue #193, issue #179: a removed node's route is forgotten and its backend is closed, while a
# node still registered keeps both.
async def test_keep_nodes_forgets_a_removed_node_and_closes_its_backend():
    pool = _llamaserver_pool()
    kept, removed = _two_address_node("node-a"), _two_address_node("node-b")
    kept_backend = pool.backend_for(kept.host_id, kept.capabilities)
    removed_backend = pool.backend_for(removed.host_id, removed.capabilities)

    pool.keep_nodes([kept])
    await pool.wait_closed()

    assert pool.route("node-b") is None
    assert pool.current_backend("node-b") is None
    assert isinstance(removed_backend, LlamaCPPServerBackend)
    assert removed_backend._client.is_closed is True
    assert pool.route("node-a") is not None
    assert pool.current_backend("node-a") is kept_backend
    assert isinstance(kept_backend, LlamaCPPServerBackend)
    assert kept_backend._client.is_closed is False
