"""An operator registering, changing and removing a node, and a client node announcing itself
(ADR 0020)."""

from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

from llm_home_lab.event_bus import EventBus
from llm_home_lab.fleet.client_nodes import ClientNodeDirectory
from llm_home_lab.fleet.client_sync import ClientNodeSync
from llm_home_lab.fleet.events import NodeAnnounced
from llm_home_lab.fleet.fleet import Fleet
from llm_home_lab.fleet.node_caches import NodeCaches
from llm_home_lab.health.monitor import HealthMonitor
from llm_home_lab.placement.router_model_catalog import RouterModelCatalog
from llm_home_lab.registry.models import (
    AddressOrigin,
    HostCapabilities,
    HostCapacity,
    HostNotRegisteredError,
    NodeAddress,
    merge_addresses,
)

# The fields of an operator's node change that belong to the node's capabilities and to its
# capacity; addresses are merged on their own.
NODE_CAPABILITY_FIELDS = {
    "backend_type",
    "context_window",
    "base_url",
    "allowed_models",
    "memory_budget_gb",
    "model_sizes_gb",
    "model_aliases",
    "position",
    "model_limits",
    "swap_mode",
    "discovery",
    "enabled",
}
NODE_CAPACITY_FIELDS = {"max_concurrent_requests"}


def addresses_from(
    addresses: list[NodeAddress] | None, origin: AddressOrigin
) -> list[NodeAddress] | None:
    return [addr for addr in addresses or [] if addr.origin == origin] or None


class AnnounceRefusedError(Exception):
    """An announce named a node the operator registered; only a client-discovered node takes
    one."""

    def __init__(self, node_id: str, discovery: str) -> None:
        super().__init__(
            f"node {node_id!r} is registered with discovery "
            f'"{discovery}"; only a node with discovery "client" '
            "accepts an announce"
        )
        self.node_id = node_id
        self.discovery = discovery


class NodeRegistration:
    def __init__(
        self,
        *,
        registry: Fleet,
        client_nodes: ClientNodeDirectory,
        router_model_catalog: RouterModelCatalog,
        health_monitor: HealthMonitor,
        client_sync: ClientNodeSync,
        caches: NodeCaches,
        events: EventBus,
    ) -> None:
        self._registry = registry
        self._client_nodes = client_nodes
        self._router_model_catalog = router_model_catalog
        self._health_monitor = health_monitor
        self._client_sync = client_sync
        self._caches = caches
        self._events = events

    async def register(
        self, host_id: str, capabilities: HostCapabilities, capacity: HostCapacity
    ) -> None:
        self._registry.register(host_id, capabilities, capacity, at=datetime.now(UTC))
        if capabilities.swap_mode != "router":
            self._router_model_catalog.forget_router_models(host_id)
        # An operator's change is answered only once it is on disk; heartbeats and poll
        # rounds never wait for the disk.
        await self._registry.flush()

    async def announce(
        self, node_id: str, base_url: str, announced_addresses: list[NodeAddress] | None
    ) -> None:
        """Create or refresh a client node's registration, then read its catalog and status."""
        registry = self._registry
        now = datetime.now(UTC)
        try:
            existing = registry.get(node_id)
        except HostNotRegisteredError:
            existing = None
        if existing is not None and existing.capabilities.discovery != "client":
            # A node the operator registered keeps its backend and address until the operator
            # changes them; an announce may only create or refresh a client-discovered node.
            raise AnnounceRefusedError(node_id, existing.capabilities.discovery)

        operator_addresses = (
            addresses_from(existing.capabilities.addresses, "operator")
            if existing is not None
            else None
        )
        addresses = merge_addresses(operator_addresses, announced_addresses)
        capabilities = (
            replace(
                existing.capabilities,
                backend_type="client",
                base_url=base_url,
                discovery="client",
                addresses=addresses,
            )
            if existing is not None
            else HostCapabilities(
                backend_type="client",
                context_window=4096,
                base_url=base_url,
                discovery="client",
                addresses=addresses,
            )
        )
        capacity = (
            existing.capacity if existing is not None else HostCapacity(max_concurrent_requests=1)
        )
        if existing is not None and existing.capabilities.base_url != base_url:
            self._client_nodes.forget(node_id)
        registry.register(node_id, capabilities, capacity, at=now)
        host = registry.get(node_id)
        await self._client_sync.sync(host, force_capabilities=True)
        await registry.flush()
        self._events.publish(NodeAnnounced(node_id=node_id, base_url=base_url))

    async def update(
        self,
        host_id: str,
        fields: dict[str, Any],
        operator_addresses: list[NodeAddress] | None,
    ) -> None:
        """Apply an operator's change to a node.

        ``fields`` holds only the fields the operator set. ``operator_addresses`` replaces the
        operator's addresses when ``fields`` names addresses; announced addresses are kept
        unless the base URL changed.
        """
        existing = self._registry.get(host_id)
        if "addresses" not in fields:
            operator_addresses = addresses_from(existing.capabilities.addresses, "operator")
        base_url_changed = fields.get("base_url", existing.capabilities.base_url) != (
            existing.capabilities.base_url
        )
        announced_addresses = (
            None
            if base_url_changed
            else addresses_from(existing.capabilities.addresses, "announced")
        )
        capabilities = replace(
            existing.capabilities,
            **{k: v for k, v in fields.items() if k in NODE_CAPABILITY_FIELDS},
            addresses=merge_addresses(operator_addresses, announced_addresses),
        )
        capacity = replace(
            existing.capacity,
            **{k: v for k, v in fields.items() if k in NODE_CAPACITY_FIELDS},
        )
        self._registry.register(host_id, capabilities, capacity, at=datetime.now(UTC))
        if capabilities.swap_mode != "router":
            self._router_model_catalog.forget_router_models(host_id)
        await self._registry.flush()

    def heartbeat(self, host_id: str) -> None:
        self._registry.heartbeat(host_id, at=datetime.now(UTC))

    async def deregister(self, host_id: str) -> None:
        self._registry.deregister(host_id)
        self._caches.prune()
        self._health_monitor.forget(host_id)
        await self._registry.flush()
