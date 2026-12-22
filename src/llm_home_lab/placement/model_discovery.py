"""Which nodes may serve a model now: their model inventories, router model states and memory
budgets (ADR 0035)."""

import asyncio
import logging
import time
from collections.abc import Callable, Sequence
from datetime import datetime

from llm_home_lab.backends.base import BackendTimeoutError, ChatBackend, NodeUnroutableError
from llm_home_lab.backends.pool import BackendPool
from llm_home_lab.fleet.client_nodes import ClientNodeDirectory, is_client_host
from llm_home_lab.fleet.fleet import Fleet
from llm_home_lab.fleet.ports import InventorySource, RouterModelStateSource
from llm_home_lab.health.monitor import HealthMonitor
from llm_home_lab.placement.model_placement import ClientNodeReader, ModelPlacement
from llm_home_lab.placement.router_model import RouterModelStatus
from llm_home_lab.placement.router_model_catalog import RouterModelCatalog, servable_models
from llm_home_lab.registry.models import HostInfo

health_logger = logging.getLogger("llm_home_lab.health")


def fits_in_budget(host: HostInfo, model: str, loaded: list[str]) -> bool:
    budget = host.capabilities.memory_budget_gb
    if budget is None:
        return False  # no on-demand-loading budget configured: strict default applies

    sizes = host.capabilities.model_sizes_gb or {}
    requested_size = sizes.get(model)
    if requested_size is None:
        return False  # can't verify it fits: fail closed

    current_usage = 0.0
    for loaded_model in loaded:
        size = sizes.get(loaded_model)
        if size is None:
            return False  # can't verify current headroom: fail closed
        current_usage += size

    return current_usage + requested_size <= budget


def router_autoload_models(host: HostInfo) -> set[str]:
    caps = host.capabilities
    if (
        caps.swap_mode != "router"
        or caps.allowed_models is not None
        or caps.memory_budget_gb is not None
    ):
        return set()
    return {model for model, limits in (caps.model_limits or {}).items() if limits.autoload}


def inventory_readers(
    host: HostInfo, backend: ChatBackend
) -> tuple[RouterModelStateSource | None, InventorySource | None]:
    """The backend as a router-state source and as a model list; either is None when absent."""
    state_source = (
        backend
        if host.capabilities.swap_mode == "router" and isinstance(backend, RouterModelStateSource)
        else None
    )
    return state_source, backend if isinstance(backend, InventorySource) else None


class ModelDiscovery:
    """Finds the nodes that may serve a model, from each node's inventory, router model states
    and memory budget, and answers whether a router node's model may take a chat."""

    def __init__(
        self,
        *,
        registry: Fleet,
        client_nodes: ClientNodeDirectory,
        backend_pool: BackendPool,
        router_model_catalog: RouterModelCatalog,
        health_monitor: HealthMonitor,
        model_placement: ModelPlacement,
        reader: ClientNodeReader,
        health_now: Callable[[], datetime],
        inventory_ttl_s: float,
    ) -> None:
        self._registry = registry
        self._client_nodes = client_nodes
        self._backend_pool = backend_pool
        self._router_model_catalog = router_model_catalog
        self._health_monitor = health_monitor
        self._model_placement = model_placement
        self._reader = reader
        self._health_now = health_now
        self._inventory_ttl_s = inventory_ttl_s

    def is_model_healthy(self, host: HostInfo, model: str | None, at: datetime) -> bool:
        if model is None or host.capabilities.swap_mode != "router":
            return True
        return self._health_monitor.is_model_healthy(host.host_id, model, at) and not (
            self._router_model_catalog.is_failed(host, model)
        )

    def may_admit(self, host: HostInfo, model: str | None, at: datetime) -> bool:
        if model is None or host.capabilities.swap_mode != "router":
            return True
        if self._router_model_catalog.is_failed(host, model):
            return False
        return self._health_monitor.may_admit_model(host.host_id, model, at)

    def any_loading_router_host(self, hosts: Sequence[HostInfo], model: str, at: datetime) -> bool:
        return any(
            host.capabilities.swap_mode == "router"
            and self._health_monitor.is_healthy(host.host_id, at)
            and self.may_admit(host, model, at)
            and (
                host.capabilities.allowed_models is None
                or model in host.capabilities.allowed_models
            )
            and self._router_model_catalog.is_loading(host, model)
            for host in hosts
        )

    def router_has_conflicting_work(self, host: HostInfo, model: str) -> bool:
        autoload_models = router_autoload_models(host)
        return host.in_flight > host.in_flight_by_model.get(model, 0) and (
            model in autoload_models
            or any(active in autoload_models for active in host.in_flight_by_model)
        )

    def other_autoload_model_is_loading(self, host: HostInfo, model: str) -> bool:
        autoload_models = router_autoload_models(host)
        return any(
            entry.id != model
            and entry.id in autoload_models
            and entry.state == RouterModelStatus.LOADING
            and not entry.failed
            for entry in self._router_model_catalog.states(host.host_id)
        )

    def router_swap_blocks(self, host: HostInfo, model: str) -> bool:
        return self.router_has_conflicting_work(host, model) or (
            self.other_autoload_model_is_loading(host, model)
        )

    async def read_inventory(self, host: HostInfo, backend: ChatBackend) -> list[str] | None:
        timeout = getattr(backend, "health_timeout", 10.0)
        state_source, model_source = inventory_readers(host, backend)
        epoch = host.router_inventory_epoch
        try:
            if state_source is not None:
                states = await asyncio.wait_for(
                    state_source.list_model_states(raise_on_timeout=True), timeout=timeout
                )
                if host.router_inventory_epoch is epoch:
                    self._router_model_catalog.sync(host.host_id, states)
                return None if states is None else servable_models(states)
            if model_source is None:
                return None
            loaded: list[str] | None = await asyncio.wait_for(
                model_source.list_models(), timeout=timeout
            )
            return loaded
        except (TimeoutError, BackendTimeoutError):
            if state_source is not None and host.router_inventory_epoch is epoch:
                self._router_model_catalog.sync(host.host_id, None)
            return None
        except Exception:
            # A failed read counts as an unknown inventory, as a transport error does. The read
            # may run as a background task nobody awaits, where an error raised here would only
            # surface when the task is garbage-collected.
            health_logger.exception("Model inventory read failed for host %s", host.host_id)
            return None

    def refresh_inventory(self, host: HostInfo, backend: ChatBackend) -> asyncio.Task[None]:
        """Start one read of the host's inventory, or join the read already running."""
        return self._router_model_catalog.refresh_inventory(
            host, lambda: self.read_inventory(host, backend)
        )

    async def cached_inventory(self, host: HostInfo, backend: ChatBackend) -> list[str] | None:
        """What a static host serves, as a chat sees it, without waiting on a silent host.

        The health poller keeps each healthy host's inventory read. A chat answers from that
        record; one older than `inventory_ttl_s` is refreshed in the background. A host the
        monitor marks unhealthy is never read for a chat. A healthy host with no record yet is
        read inside the chat, bounded by the host's health timeout, so cancelling the chat's
        discovery cancels that read as it always has.
        """
        if inventory_readers(host, backend) == (None, None):
            return None
        entry = self._router_model_catalog.inventory(host)
        if not self._health_monitor.is_healthy(host.host_id, self._health_now()):
            return None if entry is None else entry.loaded
        if entry is None:
            loaded = await self.read_inventory(host, backend)
            self._router_model_catalog.remember_inventory(host, loaded)
            return loaded
        if time.monotonic() - entry.read_at >= self._inventory_ttl_s:
            self.refresh_inventory(host, backend)
        return entry.loaded

    async def capable_hosts(
        self,
        model: str,
        hosts: Sequence[HostInfo] | None = None,
        *,
        require_known: bool = False,
        observations: dict[str, object] | None = None,
        cached_inventory: bool = False,
        unverified: set[str] | None = None,
    ) -> tuple[list[HostInfo], bool]:
        """Return the hosts that may serve ``model`` and whether a memory budget excluded one.

        ``unverified`` receives the id of each host counted only because its model inventory
        could not be read, and loses the ids of the other hosts this call checks.
        """
        registry = self._registry
        router_model_catalog = self._router_model_catalog
        observed = {} if observations is None else observations
        checked = registry.hosts() if hosts is None else hosts
        if unverified is not None:
            unverified.difference_update(host.host_id for host in checked)

        async def discover(host: HostInfo) -> tuple[HostInfo | None, bool]:
            if not host.capabilities.enabled:
                return None, False
            if is_client_host(host):
                state = self._client_nodes.get(host.host_id)
                if state is None or state.status is None:
                    await self._reader.sync(host)
                current = next((h for h in registry.hosts() if h.host_id == host.host_id), None)
                return (
                    current
                    if current is not None and self._model_placement.serves(current, model)
                    else None
                ), False
            epoch = host.router_inventory_epoch
            conflicting_work = self.router_has_conflicting_work(host, model)
            loaded = None
            known_unloaded = False
            if host.capabilities.allowed_models is None:
                try:
                    backend = self._backend_pool.backend_for(host.host_id, host.capabilities)
                except NodeUnroutableError:
                    return None, False
                state_source, model_source = inventory_readers(host, backend)
                inventory_timeout = getattr(backend, "health_timeout", 10.0)
                if cached_inventory and not router_autoload_models(host):
                    loaded = await self.cached_inventory(host, backend)
                elif state_source is not None:
                    try:
                        states = await asyncio.wait_for(
                            state_source.list_model_states(raise_on_timeout=True),
                            timeout=inventory_timeout,
                        )
                    except (TimeoutError, BackendTimeoutError):
                        if not conflicting_work and host.router_inventory_epoch is epoch:
                            router_model_catalog.sync(host.host_id, None)
                        if require_known:
                            health_logger.warning(
                                "Model inventory timed out for host %s", host.host_id
                            )
                            return None, False
                    else:
                        if not conflicting_work and host.router_inventory_epoch is epoch:
                            router_model_catalog.sync(host.host_id, states)
                        if states is not None:
                            loaded = servable_models(states)
                            known_unloaded = any(
                                entry.id == model
                                and entry.state == RouterModelStatus.UNLOADED
                                and not entry.failed
                                for entry in states
                            )
                elif model_source is not None:
                    try:
                        loaded = await asyncio.wait_for(
                            model_source.list_models(), timeout=inventory_timeout
                        )
                    except (TimeoutError, BackendTimeoutError):
                        if require_known:
                            health_logger.warning(
                                "Model inventory timed out for host %s", host.host_id
                            )
                            return None, False
            current = next((h for h in registry.hosts() if h.host_id == host.host_id), None)
            if current is None:
                return None, False
            allowed = current.capabilities.allowed_models
            if allowed is not None:
                return (current if model in allowed else None), False
            if (current.capabilities.backend_type, current.capabilities.base_url) != (
                host.capabilities.backend_type,
                host.capabilities.base_url,
            ) or host.capabilities.allowed_models is not None:
                return await discover(current)
            autoload_models = router_autoload_models(current)
            if autoload_models and current is not host:
                return await discover(current)
            if autoload_models:
                observed[host.host_id] = (
                    object() if conflicting_work and observations is not None else epoch
                )
            if loaded is None:
                if require_known or autoload_models:
                    return None, False
                if unverified is not None:
                    unverified.add(current.host_id)
                return current, False
            if known_unloaded and model in autoload_models:
                return current, False
            if model in loaded or fits_in_budget(current, model, loaded):
                return current, False
            return None, current.capabilities.memory_budget_gb is not None

        tasks = [asyncio.create_task(discover(host)) for host in checked]
        if not tasks:
            return [], False
        try:
            done, _ = await asyncio.wait(tasks)
            results = [task.result() for task in done]
            matching = [
                host
                for host, _ in results
                if host is not None
                and (
                    observations is not None
                    or observed.get(host.host_id, host.router_inventory_epoch)
                    is host.router_inventory_epoch
                )
            ]
            return matching, any(blocked for _, blocked in results)
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
