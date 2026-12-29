"""What the gateway last read from each client node: its status, its catalog, and the automatic
switch it may be running for the gateway."""

import asyncio
import time
import uuid
from collections.abc import Callable, Collection
from dataclasses import dataclass, field

from llm_home_lab.backends.client import (
    ClientCapabilitiesSnapshot,
    ClientModelEntry,
    ClientStatusSnapshot,
)
from llm_home_lab.registry.models import HostInfo


def is_client_host(host: HostInfo) -> bool:
    return host.capabilities.discovery == "client" or host.capabilities.backend_type == "client"


@dataclass
class AutomaticSwitch:
    entry: ClientModelEntry
    ready: bool = False
    last_used: float = 0.0
    task: asyncio.Task[None] | None = None


@dataclass
class ClientNodeState:
    capabilities: ClientCapabilitiesSnapshot | None = None
    status: ClientStatusSnapshot | None = None
    catalog_stale: bool = True
    last_ready_model: tuple[str, str] | None = None
    changed_at: float | None = None
    automatic: AutomaticSwitch | None = None
    plain_chat: dict[tuple[str, str, str], bool] = field(default_factory=dict)
    status_lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    def record_status(self, status: ClientStatusSnapshot | None) -> None:
        self.status = status
        if status is not None and status.ready and status.active_engine and status.active_model:
            pair = (status.active_engine, status.active_model)
            if self.last_ready_model is not None and self.last_ready_model != pair:
                self.changed_at = time.monotonic()
            self.last_ready_model = pair

    def at_default(self) -> bool:
        if self.status is None or self.capabilities is None or not self.status.ready:
            return False
        policy = self.capabilities.policy
        return (self.status.active_engine, self.status.active_model) == (
            policy.default_engine,
            policy.default_model,
        )


class ClientNodeDirectory:
    """The state of each client node, keyed by node id, and the automatic switches running."""

    def __init__(self, automatic_holder: str | None = None) -> None:
        # The holder the gateway names on a client node while an automatic switch keeps a model
        # there. Fresh per gateway, so it never matches a holder a person or agent chose.
        self.automatic_holder = (
            automatic_holder
            if automatic_holder is not None
            else f"gateway-autoswap-{uuid.uuid4().hex}"
        )
        self._states: dict[str, ClientNodeState] = {}
        self._switch_tasks: set[asyncio.Task[None]] = set()

    def get(self, host_id: str) -> ClientNodeState | None:
        return self._states.get(host_id)

    def state_for(self, host_id: str) -> ClientNodeState:
        """The node's state, created empty on first use."""
        return self._states.setdefault(host_id, ClientNodeState())

    def forget(self, host_id: str) -> None:
        self._states.pop(host_id, None)

    def keep(self, host_ids: Collection[str]) -> None:
        """Forget every node whose id is not in ``host_ids``."""
        for stale_id in set(self._states) - set(host_ids):
            del self._states[stale_id]

    def serves(self, host: HostInfo, model: str, is_leased: Callable[[str], bool]) -> bool:
        """Whether the node can take a chat for ``model`` now.

        ``is_leased`` answers whether a node has a live lease; it is asked only when another
        holder than the gateway holds the node.
        """
        if not host.capabilities.enabled:
            return False
        state = self._states.get(host.host_id)
        if state is None or state.status is None or not state.status.ready:
            return False
        status = state.status
        allowed = host.capabilities.allowed_models
        if allowed is not None and model not in allowed:
            return False
        if state.automatic is not None or status.holder == self.automatic_holder:
            if (
                state.automatic is None
                or not state.automatic.ready
                or status.holder != self.automatic_holder
            ):
                return False
        if status.holder is not None and status.holder != self.automatic_holder:
            if not is_leased(host.host_id):
                return False
        if state.capabilities is not None and status.active_engine and status.active_model:
            entry = state.capabilities.find_engine_model(status.active_engine, status.active_model)
            if entry is not None:
                return entry.weights_present and entry.ref.matches(model)
        return status.active_model == model

    def auto_target(self, host: HostInfo, model: str) -> tuple[ClientModelEntry, int, int] | None:
        """The catalog entry an automatic switch would load for ``model``, with its drain and
        load limits in seconds, or ``None`` when the node cannot be switched to it."""
        state = self._states.get(host.host_id)
        if not is_client_host(host) or state is None or state.capabilities is None:
            return None
        allowed = host.capabilities.allowed_models
        if allowed is not None and model not in allowed:
            return None
        caps = state.capabilities
        entry = caps.find_model(model)
        if (
            entry is None
            or entry.engine_kind != "managed"
            or not entry.weights_present
            or state.plain_chat.get((caps.catalog_revision, entry.engine, entry.id)) is False
        ):
            return None
        policy = caps.policy
        load_s = (
            policy.warm_switch_timeout_s
            if entry.presence == "hot"
            else policy.cold_warmup_timeout_s
        )
        return entry, max(1, policy.drain_timeout_s), max(1, load_s)

    def switching_to(self, model: str) -> set[str]:
        """The nodes running an automatic switch for ``model``."""
        return {
            host_id
            for host_id, state in self._states.items()
            if state.automatic is not None and state.automatic.entry.ref.matches(model)
        }

    def names_for_model(self, model: str) -> set[str]:
        """``model`` and every other name a client node's catalog gives the same model."""
        names = {model}
        for state in self._states.values():
            if state.capabilities is None:
                continue
            entry = state.capabilities.find_model(model)
            if entry is not None:
                names |= entry.ref.names
        return names

    def canonical_model(self, name: str) -> str:
        """The id of the model ``name`` refers to in the client nodes' catalogs, or ``name``
        itself when none lists it.

        A name that is some node's model id wins over the same name as an alias elsewhere, and
        nodes that give one alias to different ids resolve to the smallest, so the answer does
        not depend on the order the nodes registered in.
        """
        ids = {
            entry.id
            for state in self._states.values()
            if state.capabilities is not None
            and (entry := state.capabilities.find_model(name)) is not None
        }
        return name if name in ids else min(ids, default=name)

    def incoming_slots(self, model: str) -> int:
        """The slots automatic switches still on their way to ``model`` will add."""
        slots = 0
        for state in self._states.values():
            operation = state.automatic
            if operation is None or operation.ready or not operation.entry.ref.matches(model):
                continue
            slots += max(1, operation.entry.parallel)
        return slots

    def switch_held(self, host_id: str) -> bool:
        state = self._states.get(host_id)
        return state is not None and state.automatic is not None

    def note_switch_used(self, host_id: str) -> None:
        """Restart the idle time of the node's automatic switch, when one is running."""
        state = self._states.get(host_id)
        if state is not None and state.automatic is not None:
            state.automatic.last_used = time.monotonic()

    def track_switch(self, task: asyncio.Task[None]) -> None:
        """Keep ``task`` until it ends, so ``cancel_switches`` can stop it."""
        self._switch_tasks.add(task)
        task.add_done_callback(self._switch_tasks.discard)

    async def cancel_switches(self) -> None:
        """Cancel every tracked switch and wait for each to end."""
        switches = list(self._switch_tasks)
        for switch in switches:
            switch.cancel()
        await asyncio.gather(*switches, return_exceptions=True)
