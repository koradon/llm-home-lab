"""Reading a client node's status and catalog into the gateway's record of it (ADR 0020)."""

from collections.abc import Callable
from dataclasses import replace
from datetime import datetime

from llm_home_lab.backends.base import NodeUnroutableError
from llm_home_lab.backends.client import (
    ClientCapabilitiesSnapshot,
    ClientModelEntry,
    ClientStatusSnapshot,
    NodeAuthenticationError,
)
from llm_home_lab.backends.pool import BackendPool
from llm_home_lab.fleet.client_nodes import ClientNodeDirectory, ClientNodeState, is_client_host
from llm_home_lab.fleet.node_state import NodeState
from llm_home_lab.fleet.node_status import node_enabled
from llm_home_lab.health.registration_health import RegistrationHealth
from llm_home_lab.leases.book import NodeLeaseBook
from llm_home_lab.placement.model_placement import ClientNodeReader
from llm_home_lab.registry.external_load import ExternalLoadBook, ExternalLoadStatus
from llm_home_lab.registry.models import HostCapacity, HostInfo
from llm_home_lab.registry.registry import HostRegistry


def vacated_for(status: ClientStatusSnapshot, holder: str) -> bool:
    """Whether the node has stopped its engine for ``holder``."""
    return status.state == NodeState.VACANT and status.holder == holder


def answers_as_node(host: HostInfo, capabilities: ClientCapabilitiesSnapshot) -> bool:
    # An announced node's id is its host_id; a hand-registered client keeps any label.
    return host.capabilities.discovery != "client" or capabilities.node_id == host.host_id


class ClientNodeSync:
    """Keeps the registry, health and external load of client nodes in step with what each
    node reports about itself."""

    def __init__(
        self,
        *,
        registry: HostRegistry,
        client_nodes: ClientNodeDirectory,
        backend_pool: BackendPool,
        health: RegistrationHealth,
        external_loads: ExternalLoadBook,
        lease_book: NodeLeaseBook,
        lease_now: Callable[[], datetime],
        health_now: Callable[[], datetime],
    ) -> None:
        self._registry = registry
        self._client_nodes = client_nodes
        self._backend_pool = backend_pool
        self._health = health
        self._external_loads = external_loads
        self._lease_book = lease_book
        self._lease_now = lease_now
        self._health_now = health_now

    def reader(self) -> ClientNodeReader:
        """These reads as model placement takes them."""
        return ClientNodeReader(
            is_same_client=self.is_same_client,
            read=self.read,
            sync=self.sync,
            is_enabled=lambda host_id: node_enabled(self._registry, host_id),
        )

    def _lent_with_engine_stopped(self, host_id: str, status: ClientStatusSnapshot) -> bool:
        lease = self._lease_book.view(host_id, self._lease_now())
        return (
            lease is not None
            and lease.get("vacate") is True
            and vacated_for(status, str(lease.get("holder")))
        )

    def apply_capabilities(
        self,
        host_id: str,
        capabilities: ClientCapabilitiesSnapshot,
        status: ClientStatusSnapshot | None,
        at: datetime,
    ) -> HostInfo:
        """Record the node's slots, context window and aliases as its catalog states them."""
        registry = self._registry
        existing = registry.get(host_id)
        active_entry: ClientModelEntry | None = None
        if status is not None and status.active_engine and status.active_model:
            active_entry = capabilities.find_engine_model(status.active_engine, status.active_model)
        if active_entry is None:
            active_entry = capabilities.find_engine_model(
                capabilities.policy.default_engine, capabilities.policy.default_model
            )
        if active_entry is None and capabilities.models:
            active_entry = capabilities.models[0]

        slots = existing.capacity.max_concurrent_requests
        if status is not None and status.engine_total_slots and status.engine_total_slots > 0:
            slots = status.engine_total_slots
        elif active_entry is not None and active_entry.parallel > 0:
            slots = active_entry.parallel

        context_window = existing.capabilities.context_window
        if active_entry is not None and active_entry.context_window > 0:
            context_window = active_entry.context_window
        elif capabilities.models:
            context_window = max(m.context_window for m in capabilities.models)

        aliases = {m.id: list(m.aliases) for m in capabilities.models if m.aliases}
        new_caps = replace(
            existing.capabilities,
            context_window=context_window,
            model_aliases=aliases or None,
            discovery="client",
        )
        new_capacity = HostCapacity(max_concurrent_requests=max(1, slots))
        if existing.capabilities == new_caps and existing.capacity == new_capacity:
            registry.heartbeat(host_id, at=at)
        else:
            registry.register(host_id, new_caps, new_capacity, at=at)
        return registry.get(host_id)

    async def sync(self, host: HostInfo, *, force_capabilities: bool = False) -> dict[str, object]:
        """As ``read``, taking the node's status lock itself."""
        state = self._client_nodes.state_for(host.host_id)
        async with state.status_lock:
            return await self.read(host, state, force_capabilities=force_capabilities)

    def is_same_client(self, host: HostInfo, state: ClientNodeState) -> bool:
        """Whether ``state`` still belongs to the node's current, enabled client registration."""
        return self._client_nodes.get(host.host_id) is state and any(
            current.host_id == host.host_id
            and current.registration_id is host.registration_id
            and current.capabilities.base_url == host.capabilities.base_url
            and current.capabilities.enabled
            and is_client_host(current)
            for current in self._registry.hosts()
        )

    def _record_unavailable(self, host_id: str, now: datetime) -> None:
        self._external_loads.record(
            host_id,
            ExternalLoadStatus(available=False, status=None, queued=None, checked_at=now),
        )

    async def read(
        self, host: HostInfo, state: ClientNodeState, *, force_capabilities: bool = False
    ) -> dict[str, object]:
        """Read the node's status, and its catalog when needed, into ``state``.

        The caller holds ``state.status_lock``. The answer is the node's health report.
        """
        if not host.capabilities.enabled:
            return {"id": host.host_id, "healthy": False, "detail": "node disabled"}
        if not self.is_same_client(host, state):
            return {"id": host.host_id, "healthy": False, "detail": "client registration changed"}
        try:
            backend, route_target = self._backend_pool.backend_and_target(
                host.host_id, host.capabilities
            )
        except NodeUnroutableError as exc:
            now = self._health_now()
            state.status = None
            state.catalog_stale = True
            self._health.of(host).record_probe(host.host_id, False, now)
            self._record_unavailable(host.host_id, now)
            return {"id": host.host_id, "healthy": False, "detail": str(exc)}
        get_status = getattr(backend, "get_status", None)
        get_capabilities = getattr(backend, "get_capabilities", None)
        if get_status is None or get_capabilities is None:
            health = await backend.check_health()
            now = self._health_now()
            self._health.of(host).record_probe(host.host_id, health.healthy, now)
            return {"id": host.host_id, "healthy": health.healthy, "detail": health.detail}

        try:
            status: ClientStatusSnapshot | None = await get_status()
        except NodeAuthenticationError as exc:
            if not self.is_same_client(host, state):
                return {
                    "id": host.host_id,
                    "healthy": False,
                    "detail": "client registration changed",
                }
            state.status = None
            state.catalog_stale = True
            now = self._health_now()
            self._health.of(host).record_probe(host.host_id, False, now)
            self._record_unavailable(host.host_id, now)
            return {
                "id": host.host_id,
                "healthy": False,
                "detail": f"client authentication refused (HTTP {exc.status_code})",
            }
        if not self.is_same_client(host, state):
            return {"id": host.host_id, "healthy": False, "detail": "client registration changed"}
        now = self._health_now()
        if status is None:
            state.status = None
            state.catalog_stale = True
            self._health.of(host).record_probe(host.host_id, False, now)
            self._record_unavailable(host.host_id, now)
            return {"id": host.host_id, "healthy": False, "detail": "client status unreachable"}

        state.record_status(status)
        needs_caps = (
            force_capabilities
            or state.capabilities is None
            or state.catalog_stale
            or state.capabilities.catalog_revision != status.catalog_revision
        )
        if needs_caps:
            try:
                caps: ClientCapabilitiesSnapshot | None = await get_capabilities()
            except NodeAuthenticationError as exc:
                if self.is_same_client(host, state):
                    state.catalog_stale = True
                    self._health.of(host).record_probe(host.host_id, False, now)
                return {
                    "id": host.host_id,
                    "healthy": False,
                    "detail": f"client authentication refused (HTTP {exc.status_code})",
                }
            if not self.is_same_client(host, state):
                return {
                    "id": host.host_id,
                    "healthy": False,
                    "detail": "client registration changed",
                }
            if caps is not None and not answers_as_node(host, caps):
                self._backend_pool.route_for(host.host_id, host.capabilities).report_fault(
                    route_target.kind, route_target.url, "wrong_node"
                )
                state.catalog_stale = True
                self._health.of(host).record_probe(host.host_id, False, now)
                return {
                    "id": host.host_id,
                    "healthy": False,
                    "detail": f"address answers as node {caps.node_id!r}, not {host.host_id!r}",
                }
            if caps is not None:
                if (
                    state.capabilities is None
                    or state.capabilities.catalog_revision != caps.catalog_revision
                ):
                    state.plain_chat.clear()
                state.capabilities = caps
                state.catalog_stale = caps.catalog_revision != status.catalog_revision
            else:
                state.catalog_stale = True

        if state.capabilities is not None:
            self.apply_capabilities(host.host_id, state.capabilities, status, now)
        else:
            self._registry.heartbeat(host.host_id, at=now)

        self._external_loads.record(
            host.host_id,
            ExternalLoadStatus(
                available=True,
                status="busy" if status.external_load else "idle",
                queued=status.foreign_in_flight,
                checked_at=now,
                total_slots=status.engine_total_slots,
                busy_slots=status.lab_in_flight + status.foreign_in_flight,
            ),
        )
        # A node lent with its engine stopped cannot serve, but it is not a fault: recording it
        # unhealthy would show the borrowed node as offline for the whole lease.
        switching = state.automatic is not None and status.state.is_in_transition
        if not switching and not self._lent_with_engine_stopped(host.host_id, status):
            self._health.of(host).record_probe(host.host_id, status.ready, now)
        return {"id": host.host_id, "healthy": status.ready, "detail": status.state}
