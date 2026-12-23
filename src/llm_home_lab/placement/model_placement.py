"""Which model runs where on client nodes: the automatic switch, scale-out and dwell rules
(ADR 0022, ADR 0035)."""

import asyncio
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime

from llm_home_lab.backends.base import NodeUnroutableError
from llm_home_lab.backends.client import ClientModelEntry
from llm_home_lab.backends.pool import BackendPool
from llm_home_lab.event_bus import EventBus
from llm_home_lab.fleet.client_nodes import (
    AutomaticSwitch,
    ClientNodeDirectory,
    ClientNodeState,
    is_client_host,
)
from llm_home_lab.fleet.fleet import Fleet
from llm_home_lab.fleet.node_control import NodeControl
from llm_home_lab.fleet.ports import ModelSwitcher
from llm_home_lab.health.monitor import HealthMonitor
from llm_home_lab.leases.book import NodeLeaseBook
from llm_home_lab.placement.switch_process import ClientSwitchProcess
from llm_home_lab.placement.switch_rules import (
    SwitchCandidate,
    SwitchRefusal,
    dwell_over,
    first_refusal,
)
from llm_home_lab.registry.models import HostInfo
from llm_home_lab.scheduling.queue import SchedulingQueue


@dataclass(frozen=True)
class PlacementSettings:
    # The least time between two model changes on one node.
    min_model_dwell_s: float
    # How long an automatically switched model goes unused before its node is given back.
    model_idle_timeout_s: float
    # Client nodes to keep on their default models; 0 keeps none.
    min_default_model_nodes: int
    # The most nodes an automatic switch puts on one model; ``None`` sets no limit.
    max_nodes_per_model: int | None
    # How often a switch reads its node while it waits and holds, kept within 0.05 to 1 s.
    poll_interval_s: float


@dataclass(frozen=True)
class ClientNodeReader:
    """How placement reads a client node; the fleet owns these reads."""

    # Whether ``state`` still belongs to the node's current, enabled client registration.
    is_same_client: Callable[[HostInfo, ClientNodeState], bool]
    # Reads the node's status, and its catalog when needed, into ``state``. The caller holds
    # ``state.status_lock``.
    read: Callable[[HostInfo, ClientNodeState], Awaitable[object]]
    # As ``read``, taking the node's status lock itself.
    sync: Callable[[HostInfo], Awaitable[object]]
    is_enabled: Callable[[str], bool]


class ModelPlacement:
    """Moves client nodes between models for the gateway: an automatic switch for a model no
    ready node serves, scale-out for a model whose slots are all busy, and the rules both
    follow, dwell among them."""

    def __init__(
        self,
        *,
        registry: Fleet,
        client_nodes: ClientNodeDirectory,
        backend_pool: BackendPool,
        health_monitor: HealthMonitor,
        lease_book: NodeLeaseBook,
        scheduling_queue: SchedulingQueue,
        reader: ClientNodeReader,
        settings: PlacementSettings,
        events: EventBus,
        lease_now: Callable[[], datetime],
        health_now: Callable[[], datetime],
    ) -> None:
        self.registry = registry
        self.client_nodes = client_nodes
        self.reader = reader
        self.settings = settings
        self.events = events
        self.node_control = NodeControl(registry, backend_pool)
        self._backend_pool = backend_pool
        self._health_monitor = health_monitor
        self._lease_book = lease_book
        self._scheduling_queue = scheduling_queue
        self._lease_now = lease_now
        self._health_now = health_now

    def serves(self, host: HostInfo, model: str) -> bool:
        """Whether the client node can take a chat for ``model`` now."""
        return self.client_nodes.serves(
            host, model, lambda host_id: self._lease_book.is_held(host_id, self._lease_now())
        )

    def switch_refusal(
        self,
        host: HostInfo,
        state: ClientNodeState,
        entry: ClientModelEntry,
        *,
        reuse_holder: bool = False,
    ) -> SwitchRefusal | None:
        """Why the gateway may not switch the node to ``entry`` now, or ``None`` when it may.

        With ``reuse_holder`` the switch takes over the holder of the gateway's running switch
        on the node, instead of claiming a node nobody holds.
        """
        status = state.status
        at = self._lease_now()
        if status is None:
            return SwitchRefusal.NO_STATUS
        return first_refusal(
            SwitchCandidate(
                host=host,
                state=state,
                status=status,
                entry=entry,
                expected_holder=self.client_nodes.automatic_holder if reuse_holder else None,
                is_healthy=lambda: self._health_monitor.is_healthy(
                    host.host_id, self._health_now()
                ),
                is_leased=lambda: self._lease_book.is_held(host.host_id, at),
                dwell_over=lambda: dwell_over(
                    state.changed_at, time.monotonic(), self.settings.min_model_dwell_s
                ),
                min_default_nodes=self.settings.min_default_model_nodes,
                other_default_nodes=lambda: self._nodes_left_at_default(host, at),
            )
        )

    def _nodes_left_at_default(self, host: HostInfo, at: datetime) -> int:
        """The other client nodes serving their default models in ordinary routing."""
        return sum(
            1
            for other in self.registry.hosts()
            if other.host_id != host.host_id
            and is_client_host(other)
            and (other_state := self.client_nodes.get(other.host_id)) is not None
            and other_state.automatic is None
            and other_state.status is not None
            and other_state.status.holder is None
            and not other_state.catalog_stale
            and other_state.at_default()
            and self._health_monitor.is_healthy(other.host_id, self._health_now())
            and not self._lease_book.is_held(other.host_id, at)
        )

    def switch_may_end(
        self, host: HostInfo, state: ClientNodeState, operation: AutomaticSwitch, now: float
    ) -> bool:
        """Whether the gateway may give back a node it holds for ``operation`` at ``now``: the
        node is ready with no work, no chat waits for the model, the model went unused for the
        idle timeout, and the dwell is over."""
        status = state.status
        return (
            status is not None
            and status.ready
            and not status.lab_in_flight
            and not status.foreign_in_flight
            and not status.external_load
            and not self.registry.in_flight(host.host_id)
            and not self._scheduling_queue.has_waiters_for(operation.entry.ref.names)
            and now - operation.last_used >= self.settings.model_idle_timeout_s
            and dwell_over(state.changed_at, now, self.settings.min_model_dwell_s)
        )

    def begin_switch(
        self,
        host: HostInfo,
        entry: ClientModelEntry,
        drain_s: int,
        load_s: int,
        *,
        reuse_holder: bool,
    ) -> SwitchRefusal | None:
        """Start an automatic switch of the node to ``entry``; why it was refused, or ``None``
        once it has started. A started switch replaces and cancels the node's running one."""
        state = self.client_nodes.get(host.host_id)
        assert state is not None
        refusal = self.switch_refusal(host, state, entry, reuse_holder=reuse_holder)
        if refusal is not None:
            return refusal
        try:
            backend = self._backend_pool.backend_for(host.host_id, host.capabilities)
        except NodeUnroutableError:
            return SwitchRefusal.UNROUTABLE
        if not isinstance(backend, ModelSwitcher):
            return SwitchRefusal.NOT_A_NODE_CLIENT
        operation = AutomaticSwitch(entry)
        previous = state.automatic
        state.automatic = operation
        if previous is not None and previous.task is not None:
            previous.task.cancel()
        process = ClientSwitchProcess(
            self, host, state, backend, operation, drain_s, load_s, reuse_holder=reuse_holder
        )
        task = asyncio.create_task(process.run())
        operation.task = task
        self.client_nodes.track_switch(task)
        return None

    def start_switch(self, model: str, attempted: set[str]) -> None:
        """Switch one more client node to ``model`` for a chat no ready node can serve, unless a
        switch to it is already running. ``attempted`` collects the nodes tried, so a waiting
        chat tries each node once."""
        pending = self.client_nodes.switching_to(model)
        attempted.update(pending)
        if pending:
            return
        hosts = sorted(
            self.registry.hosts(),
            key=lambda host: (self.client_nodes.switch_held(host.host_id), host.host_id),
        )
        for host in hosts:
            target = self.client_nodes.auto_target(host, model)
            if target is None or host.host_id in attempted:
                continue
            state = self.client_nodes.get(host.host_id)
            assert state is not None
            entry, drain_s, load_s = target
            previous = state.automatic
            assert state.capabilities is not None
            policy = state.capabilities.policy
            if previous is not None and (
                not previous.ready
                or self._scheduling_queue.has_waiters_for(previous.entry.ref.names)
                or (entry.engine, entry.id) == (policy.default_engine, policy.default_model)
            ):
                continue
            if (
                self.begin_switch(host, entry, drain_s, load_s, reuse_holder=previous is not None)
                is None
            ):
                attempted.add(host.host_id)
                return

    def nodes_committed_to(self, model: str) -> int:
        """The nodes serving ``model`` or running an automatic switch to it."""
        count = 0
        for host in self.registry.hosts():
            state = self.client_nodes.get(host.host_id)
            operation = None if state is None else state.automatic
            if operation is not None and operation.entry.ref.matches(model):
                count += 1
            elif self.serves(host, model):
                count += 1
        return count

    def maybe_scale_out(self, model: str) -> None:
        """Switch one more idle node onto a model whose serving slots are all busy."""
        serving = [host for host in self.registry.hosts() if self.serves(host, model)]
        if not serving:
            return
        free = sum(
            max(0, host.effective_max_concurrent_requests(model) - host.in_flight)
            for host in serving
        )
        if free > 0:
            return
        waiters = self._scheduling_queue.waiting_for(self.client_nodes.names_for_model(model))
        if not waiters:
            return
        if len(waiters) <= self.client_nodes.incoming_slots(model):
            return
        max_nodes = self.settings.max_nodes_per_model
        if max_nodes is not None and self.nodes_committed_to(model) >= max_nodes:
            return
        for host in sorted(self.registry.hosts(), key=lambda item: item.host_id):
            state = self.client_nodes.get(host.host_id)
            if (
                state is None
                or state.automatic is not None
                or not state.at_default()
                or self.serves(host, model)
            ):
                continue
            target = self.client_nodes.auto_target(host, model)
            if target is None:
                continue
            entry, drain_s, load_s = target
            if self.begin_switch(host, entry, drain_s, load_s, reuse_holder=False) is None:
                return
