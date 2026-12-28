"""The node list and the free capacity the gateway reports, as their JSON answers."""

from collections.abc import Callable, Sequence
from datetime import datetime

from llm_home_lab.api.schemas import serialize_addresses, serialize_model_limits
from llm_home_lab.backends.client import ClientModelEntry
from llm_home_lab.backends.pool import BackendPool
from llm_home_lab.fleet.client_nodes import ClientNodeDirectory, is_client_host
from llm_home_lab.fleet.fleet import Fleet
from llm_home_lab.fleet.node_status import node_status
from llm_home_lab.health.monitor import HealthMonitor
from llm_home_lab.leases.book import NodeLeaseBook
from llm_home_lab.leases.models import LeaseEndedError, LeaseNotHeldError, NodeLease
from llm_home_lab.observability.completion_log import CompletionLog
from llm_home_lab.observability.traffic_log import TrafficLog
from llm_home_lab.placement.model_discovery import ModelDiscovery
from llm_home_lab.placement.router_model import RouterModelStatus
from llm_home_lab.placement.router_model_catalog import RouterModelCatalog
from llm_home_lab.registry.external_load import ExternalLoadBook, ExternalLoadStatus
from llm_home_lab.registry.models import HostInfo


def _counted_names(
    models: Sequence[ClientModelEntry], loaded: ClientModelEntry | None
) -> list[list[str]]:
    """For each catalog model, the names whose chats count on its row.

    The gateway counts a chat under the name the caller used, which may be an alias. No name is
    on two rows, so the rows never count one chat twice: a name that is a model's id is that
    model's, and an alias several models share is the loaded model's, where the node runs the
    chat, or else the first model's that has it.
    """
    ids = {entry.id for entry in models}
    rows: list[list[str]] = []
    for entry in models:
        names = [entry.id]
        for alias in dict.fromkeys(entry.aliases):
            if alias in ids:
                continue
            if loaded is not None and alias in loaded.aliases:
                owner = loaded
            else:
                owner = next(other for other in models if alias in other.aliases)
            if owner is entry:
                names.append(alias)
        rows.append(names)
    return rows


class NodeListing:
    def __init__(
        self,
        *,
        registry: Fleet,
        backend_pool: BackendPool,
        client_nodes: ClientNodeDirectory,
        router_model_catalog: RouterModelCatalog,
        health_monitor: HealthMonitor,
        completion_log: CompletionLog,
        external_loads: ExternalLoadBook,
        lease_book: NodeLeaseBook,
        model_discovery: ModelDiscovery,
        traffic_log: TrafficLog,
        health_now: Callable[[], datetime],
        lease_now: Callable[[], datetime],
    ) -> None:
        self._registry = registry
        self._backend_pool = backend_pool
        self._client_nodes = client_nodes
        self._router_model_catalog = router_model_catalog
        self._health_monitor = health_monitor
        self._completion_log = completion_log
        self._external_loads = external_loads
        self._lease_book = lease_book
        self._model_discovery = model_discovery
        self._traffic_log = traffic_log
        self._health_now = health_now
        self._lease_now = lease_now

    def _node_status(self, host_id: str, at: datetime) -> str:
        return node_status(self._registry, self._health_monitor, host_id, at)

    def _node_health(self, host_id: str) -> dict[str, int]:
        return {"recent_failures": self._health_monitor.failure_count(host_id)}

    def _model_throughput(self, host: HostInfo, model_id: str, at: datetime) -> dict[str, object]:
        completion_log = self._completion_log
        slots = host.effective_max_concurrent_requests(model_id)
        return {
            "window_s": completion_log.window.total_seconds(),
            "tasks_per_hour": completion_log.tasks_per_hour_for_model(host.host_id, model_id, at),
            "tasks_per_hour_per_slot": completion_log.tasks_per_hour_per_slot_for_model(
                host.host_id, model_id, at, slots
            ),
        }

    def _names_throughput(
        self, host: HostInfo, model_id: str, names: list[str], at: datetime
    ) -> dict[str, object]:
        """Throughput of one catalog model, counting the chats that named it by an alias."""
        completion_log = self._completion_log
        slots = host.effective_max_concurrent_requests(model_id)
        tasks_per_hour = sum(
            completion_log.tasks_per_hour_for_model(host.host_id, name, at) for name in names
        )
        return {
            "window_s": completion_log.window.total_seconds(),
            "tasks_per_hour": tasks_per_hour,
            "tasks_per_hour_per_slot": tasks_per_hour / slots if slots else None,
        }

    def _client_models(self, host: HostInfo, at: datetime) -> list[dict[str, object]] | None:
        state = self._client_nodes.get(host.host_id)
        if state is None or state.capabilities is None:
            return None
        active_engine = state.status.active_engine if state.status is not None else None
        active_model = state.status.active_model if state.status is not None else None
        models = state.capabilities.models
        loaded = next(
            (m for m in models if active_engine == m.engine and active_model == m.id), None
        )
        items: list[dict[str, object]] = []
        for entry, names in zip(models, _counted_names(models, loaded), strict=True):
            is_active = active_engine == entry.engine and active_model == entry.id
            presence = "hot" if is_active else entry.presence
            items.append(
                {
                    "id": entry.id,
                    "engine": entry.engine,
                    "presence": presence,
                    "weights_present": entry.weights_present,
                    "aliases": list(entry.aliases),
                    "context_window": entry.context_window,
                    "parallel": entry.parallel,
                    "tool_calling": entry.tool_calling,
                    "estimated_ram_gb": entry.estimated_ram_gb,
                    "ram_measured": entry.ram_measured,
                    "state": (
                        RouterModelStatus.LOADED if is_active else RouterModelStatus.UNLOADED
                    ),
                    "healthy": self._model_discovery.is_model_healthy(host, entry.id, at),
                    "in_flight": sum(host.in_flight_by_model.get(name, 0) for name in names),
                    "max_concurrent_requests": host.effective_max_concurrent_requests(entry.id),
                    "throughput": self._names_throughput(host, entry.id, names, at),
                }
            )
        return items

    def _client_state(self, host: HostInfo) -> dict[str, object] | None:
        if not is_client_host(host):
            return None
        state = self._client_nodes.get(host.host_id)
        if state is None:
            return {"catalog_stale": True}
        status = state.status
        policy = state.capabilities.policy if state.capabilities is not None else None
        return {
            "catalog_revision": (
                status.catalog_revision
                if status is not None
                else (state.capabilities.catalog_revision if state.capabilities else None)
            ),
            "catalog_stale": state.catalog_stale,
            "state": status.state if status is not None else "unknown",
            "ready": status.ready if status is not None else False,
            "active_engine": status.active_engine if status is not None else None,
            "active_model": status.active_model if status is not None else None,
            # The client policy's default model, so consumers can tell which model a node falls
            # back to once its lease is released; additive, alongside the active model above.
            "default_engine": policy.default_engine if policy is not None else None,
            "default_model": policy.default_model if policy is not None else None,
            "engine_total_slots": status.engine_total_slots if status is not None else None,
            "lab_in_flight": status.lab_in_flight if status is not None else 0,
            "foreign_in_flight": status.foreign_in_flight if status is not None else 0,
            "memory_pressure": status.memory_pressure if status is not None else "normal",
            "swap_used_mb": status.swap_used_mb if status is not None else 0,
            "holder": status.holder if status is not None else None,
            "holder_expires_at": status.holder_expires_at if status is not None else None,
            "transition": (
                status.transition.to_dict()
                if status is not None and status.transition is not None
                else None
            ),
        }

    def _node_models(self, host: HostInfo, at: datetime) -> list[dict[str, object]] | None:
        if is_client_host(host):
            return self._client_models(host, at)
        catalog = self._router_model_catalog
        health_monitor = self._health_monitor
        is_healthy = self._model_discovery.is_model_healthy
        if host.capabilities.swap_mode != "router" or not catalog.has_states(host.host_id):
            return None
        seen: set[str] = set()
        items: list[dict[str, object]] = []
        for entry in catalog.states(host.host_id):
            seen.add(entry.id)
            items.append(
                {
                    "id": entry.id,
                    "state": entry.state,
                    "healthy": is_healthy(host, entry.id, at),
                    "recent_failures": health_monitor.model_failure_count(host.host_id, entry.id),
                    "in_flight": host.in_flight_by_model.get(entry.id, 0),
                    "max_concurrent_requests": host.effective_max_concurrent_requests(entry.id),
                    "throughput": self._model_throughput(host, entry.id, at),
                }
            )
        for tracked_model in health_monitor.tracked_models(host.host_id):
            if tracked_model in seen:
                continue
            items.append(
                {
                    "id": tracked_model,
                    "state": "unknown",
                    "healthy": is_healthy(host, tracked_model, at),
                    "recent_failures": health_monitor.model_failure_count(
                        host.host_id, tracked_model
                    ),
                    "in_flight": host.in_flight_by_model.get(tracked_model, 0),
                    "max_concurrent_requests": host.effective_max_concurrent_requests(
                        tracked_model
                    ),
                    "throughput": self._model_throughput(host, tracked_model, at),
                }
            )
        return items

    def _model_throughputs(self, host: HostInfo, at: datetime) -> dict[str, dict[str, object]]:
        models: set[str] = set(host.in_flight_by_model) | set(
            self._completion_log.tracked_models(host.host_id)
        )
        if host.capabilities.model_limits:
            models.update(host.capabilities.model_limits)
        return {model_id: self._model_throughput(host, model_id, at) for model_id in sorted(models)}

    def nodes(self) -> list[dict[str, object]]:
        at = self._health_now()
        lease_at = self._lease_now()
        completion_log = self._completion_log
        # sorted() is stable, so unpositioned nodes keep registration order after positioned ones.
        hosts = sorted(
            self._registry.hosts(),
            key=lambda h: (h.capabilities.position is None, h.capabilities.position or 0),
        )
        unprobed = ExternalLoadStatus(available=False, status=None, queued=None, checked_at=at)
        return [
            {
                "host_id": host.host_id,
                "backend_type": host.capabilities.backend_type,
                "context_window": host.capabilities.context_window,
                "effective_context_window": host.effective_context_window(),
                "base_url": host.capabilities.base_url,
                "addresses": serialize_addresses(host.capabilities.addresses),
                "allowed_models": host.capabilities.allowed_models,
                "memory_budget_gb": host.capabilities.memory_budget_gb,
                "model_sizes_gb": host.capabilities.model_sizes_gb,
                "model_aliases": host.capabilities.model_aliases,
                "model_limits": serialize_model_limits(host.capabilities.model_limits),
                "swap_mode": host.capabilities.swap_mode,
                "discovery": host.capabilities.discovery,
                "enabled": host.capabilities.enabled,
                "route": self._backend_pool.route_for(host.host_id, host.capabilities).snapshot(),
                "client_state": self._client_state(host),
                "models": self._node_models(host, at),
                "position": host.capabilities.position,
                "max_concurrent_requests": host.capacity.max_concurrent_requests,
                "effective_max_concurrent_requests": host.effective_max_concurrent_requests(),
                "in_flight": host.in_flight,
                "in_flight_by_model": dict(host.in_flight_by_model),
                "in_flight_by_origin": self._traffic_log.in_flight_by_origin(host.host_id),
                "model_throughput": self._model_throughputs(host, at),
                "last_seen": host.last_seen.isoformat(),
                "status": self._node_status(host.host_id, at),
                "health": self._node_health(host.host_id),
                "external_load": {
                    "available": load.available,
                    "status": load.status,
                    "queued": load.queued,
                    "total_slots": load.total_slots,
                    "busy_slots": load.busy_slots,
                },
                "throughput": {
                    "window_s": completion_log.window.total_seconds(),
                    "tasks_per_hour": completion_log.tasks_per_hour(host.host_id, at),
                    "tasks_per_hour_per_slot": completion_log.tasks_per_hour_per_slot(
                        host.host_id, at, load.total_slots
                    ),
                },
                "lease": self._lease_book.view(host.host_id, lease_at),
            }
            for host in hosts
            for load in [self._external_loads.get(host.host_id) or unprobed]
        ]

    async def capacity(self, model: str | None, lease_token: str | None) -> int:
        """The concurrent requests online nodes take, for ``model`` when one is named.

        A named model counts only nodes that can serve it now, and leased nodes only for the
        caller holding the lease.
        """
        registry = self._registry
        lease_book = self._lease_book
        is_healthy = self._model_discovery.is_model_healthy
        at = self._health_now()
        if model is None:
            return sum(
                host.capacity.max_concurrent_requests
                for host in registry.hosts()
                if self._node_status(host.host_id, at) == "online"
            )

        def _live_own_lease(now: datetime) -> NodeLease | None:
            if not lease_token:
                return None
            try:
                return lease_book.require(lease_token, now)
            except (LeaseNotHeldError, LeaseEndedError):
                return None

        def _counts_for_caller(host_id: str, now: datetime, own_lease: NodeLease | None) -> bool:
            if own_lease is not None and own_lease.host_id == host_id:
                return True
            return not lease_book.is_held(host_id, now)

        lease_at = self._lease_now()
        own_lease = _live_own_lease(lease_at)
        online_eligible = [
            host
            for host in registry.hosts()
            if self._node_status(host.host_id, at) == "online"
            and _counts_for_caller(host.host_id, lease_at, own_lease)
            and is_healthy(host, model, at)
        ]
        capable, _budget_blocked = await self._model_discovery.capable_hosts(
            model, hosts=online_eligible, require_known=True
        )
        at = self._health_now()
        lease_at = self._lease_now()
        own_lease = _live_own_lease(lease_at)
        current_hosts = registry.hosts()
        return sum(
            host.effective_max_concurrent_requests(model)
            for host in capable
            if any(host is current for current in current_hosts)
            and self._node_status(host.host_id, at) == "online"
            and _counts_for_caller(host.host_id, lease_at, own_lease)
            and is_healthy(host, model, at)
        )
