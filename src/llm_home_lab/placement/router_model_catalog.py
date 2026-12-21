"""What each static node last reported about its models: a router node's model states, and the
models a node can serve now, kept for the chat path."""

import asyncio
import time
from collections.abc import Awaitable, Callable, Collection, Sequence
from dataclasses import dataclass

from llm_home_lab.backends.base import RouterModelState
from llm_home_lab.placement.router_model import RouterModelStatus
from llm_home_lab.registry.models import HostCapabilities, HostInfo


@dataclass(frozen=True)
class ModelInventory:
    """The models a static host last reported as servable.

    `source` is the (backend_type, base_url, swap_mode) the read went to; an entry for any
    other source is not this host's inventory any more. `loaded` is None when the host has
    never told. `read_at` is on the gateway's monotonic clock.
    """

    source: tuple[str, str, str]
    loaded: list[str] | None
    read_at: float


def inventory_source(capabilities: HostCapabilities) -> tuple[str, str, str]:
    return (capabilities.backend_type, capabilities.base_url, capabilities.swap_mode)


def servable_models(states: list[RouterModelState]) -> list[str]:
    return [entry.id for entry in states if not entry.failed and entry.state.is_servable]


class RouterModelCatalog:
    """Router model states and model inventories, keyed by node id."""

    def __init__(self) -> None:
        self._router_models: dict[str, list[RouterModelState]] = {}
        # Nodes whose last router model read answered; a failed read keeps the states it had.
        self._router_models_available: set[str] = set()
        self._inventories: dict[str, ModelInventory] = {}
        self._inventory_reads: dict[str, asyncio.Task[None]] = {}

    def sync(self, host_id: str, states: list[RouterModelState] | None) -> None:
        """Record a router model read: its states, or ``None`` for a read that failed."""
        if states is None:
            self._router_models_available.discard(host_id)
        else:
            self._router_models[host_id] = states
            self._router_models_available.add(host_id)

    def states(self, host_id: str) -> Sequence[RouterModelState]:
        return self._router_models.get(host_id, ())

    def has_states(self, host_id: str) -> bool:
        """Whether the node's last router model read answered."""
        return host_id in self._router_models_available

    def forget_router_models(self, host_id: str) -> None:
        self._router_models.pop(host_id, None)
        self._router_models_available.discard(host_id)

    def keep(self, host_ids: Collection[str]) -> None:
        """Forget every node whose id is not in ``host_ids``."""
        live_ids = set(host_ids)
        for stale_id in set(self._router_models) - live_ids:
            del self._router_models[stale_id]
        for stale_id in set(self._inventories) - live_ids:
            del self._inventories[stale_id]
        self._router_models_available.intersection_update(live_ids)

    def model_map(self, host_id: str) -> dict[str, RouterModelState]:
        return {entry.id: entry for entry in self._router_models.get(host_id, ())}

    def is_failed(self, host: HostInfo, model: str) -> bool:
        if host.capabilities.swap_mode != "router":
            return False
        entry = self.model_map(host.host_id).get(model)
        return entry is not None and (entry.failed or entry.state == RouterModelStatus.FAILED)

    def is_loading(self, host: HostInfo, model: str) -> bool:
        if host.capabilities.swap_mode != "router":
            return False
        entry = self.model_map(host.host_id).get(model)
        return entry is not None and entry.state == RouterModelStatus.LOADING

    def inventory(self, host: HostInfo) -> ModelInventory | None:
        """The host's last inventory, unless it was read from another backend or address."""
        entry = self._inventories.get(host.host_id)
        if entry is not None and entry.source != inventory_source(host.capabilities):
            return None
        return entry

    def remember_inventory(self, host: HostInfo, loaded: list[str] | None) -> None:
        source = inventory_source(host.capabilities)
        previous = self._inventories.get(host.host_id)
        if loaded is None and previous is not None and previous.source == source:
            # A failed read says nothing about what is loaded. The last answer stays, still
            # stale, so the next chat starts another read.
            return
        self._inventories[host.host_id] = ModelInventory(source, loaded, time.monotonic())

    def refresh_inventory(
        self, host: HostInfo, read: Callable[[], Awaitable[list[str] | None]]
    ) -> asyncio.Task[None]:
        """Start one ``read`` of the host's inventory, or join the read already running."""
        loop = asyncio.get_running_loop()
        running = self._inventory_reads.get(host.host_id)
        # A read started on another event loop (each request of a test client without a
        # lifespan runs on its own loop) can never finish on this one.
        if running is not None and not running.done() and running.get_loop() is loop:
            return running

        async def refresh() -> None:
            self.remember_inventory(host, await read())

        task = loop.create_task(refresh())
        self._inventory_reads[host.host_id] = task

        def forget(done: asyncio.Task[None]) -> None:
            if self._inventory_reads.get(host.host_id) is done:
                del self._inventory_reads[host.host_id]

        task.add_done_callback(forget)
        return task

    async def cancel_reads(self) -> None:
        """Cancel the inventory reads started on this event loop and wait for each to end."""
        reads = [
            read
            for read in self._inventory_reads.values()
            if read.get_loop() is asyncio.get_running_loop()
        ]
        for read in reads:
            read.cancel()
        await asyncio.gather(*reads, return_exceptions=True)
