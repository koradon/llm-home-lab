"""The registered nodes, kept in memory and saved through a node repository (ADR 0035)."""

from collections.abc import Sequence
from datetime import datetime, timedelta

from llm_home_lab.fleet.changes import ChangeSignal
from llm_home_lab.fleet.node_repository import NodeRepository
from llm_home_lab.registry.models import (
    HostCapabilities,
    HostCapacity,
    HostNotRegisteredError,
    Node,
)

# last_seen is only shown, never routed on, and a heartbeat arrives every few seconds, so a
# stored value up to this old is close enough and saves a disk write per heartbeat.
LAST_SEEN_WRITE_INTERVAL = timedelta(minutes=1)


class Fleet:
    """Every registered node with the chats it runs.

    The nodes and their slots live in memory; registrations are saved to ``repository`` and
    read back from it when the fleet is built. ``changes`` wakes whoever waits for a node to
    free a slot, join, change or leave.
    """

    def __init__(self, repository: NodeRepository) -> None:
        self._repository = repository
        self._hosts: dict[str, Node] = {host.host_id: host for host in repository.load_hosts()}
        self._stored_last_seen = {host_id: host.last_seen for host_id, host in self._hosts.items()}
        self.changes = ChangeSignal()
        # The model of the reservation in progress; see acquire_slot.
        self._slot_model: str | None = None

    def register(
        self,
        host_id: str,
        capabilities: HostCapabilities,
        capacity: HostCapacity,
        at: datetime,
    ) -> None:
        existing = self._hosts.get(host_id)
        self._hosts[host_id] = Node(
            host_id=host_id,
            capabilities=capabilities,
            capacity=capacity,
            in_flight=existing.in_flight if existing is not None else 0,
            last_seen=at,
            registration_id=existing.registration_id if existing is not None else object(),
            in_flight_by_model=(dict(existing.in_flight_by_model) if existing is not None else {}),
        )
        self._repository.upsert(host_id, capabilities, capacity, at)
        self._stored_last_seen[host_id] = at
        self.changes.notify()

    def get(self, host_id: str) -> Node:
        if host_id not in self._hosts:
            raise HostNotRegisteredError(host_id)
        return self._hosts[host_id]

    def hosts(self) -> Sequence[Node]:
        return list(self._hosts.values())

    def in_flight(self, host_id: str) -> int:
        return self._hosts[host_id].in_flight

    def acquire_slot(self, host_id: str) -> None:
        """Reserve one chat's slot on the node; ``KeyError`` when it is not registered.

        Every reservation passes through here, also one ``acquire_slot_for_model`` makes, so a
        subclass that overrides this one method sees each of them. The model of that
        reservation is therefore read from ``_slot_model`` rather than passed in.
        """
        self._hosts[host_id].reserve_slot(self._slot_model)

    def acquire_slot_for_model(self, host_id: str, model: str | None = None) -> None:
        """Reserve one chat's slot on the node for ``model``, within that model's slot count."""
        outer, self._slot_model = self._slot_model, model
        try:
            self.acquire_slot(host_id)
        finally:
            self._slot_model = outer

    def release_slot(self, host_id: str) -> None:
        """Give back one chat's slot; like ``acquire_slot``, every release passes through here."""
        self._hosts[host_id].release_slot(self._slot_model)
        self.changes.notify()

    def release_owned_slot(
        self, host_id: str, registration_id: object, model: str | None = None
    ) -> None:
        """Give back a slot taken for ``model`` while the node's registration is still the
        one that took it; a slot of a removed or replaced registration stays with it."""
        host = self._hosts.get(host_id)
        if host is None or host.registration_id is not registration_id:
            return
        outer, self._slot_model = self._slot_model, model
        try:
            self.release_slot(host_id)
        finally:
            self._slot_model = outer

    def heartbeat(self, host_id: str, at: datetime) -> None:
        if host_id not in self._hosts:
            raise HostNotRegisteredError(host_id)
        self._hosts[host_id].last_seen = at
        if at - self._stored_last_seen[host_id] < LAST_SEEN_WRITE_INTERVAL:
            return
        self._repository.update_last_seen(host_id, at)
        self._stored_last_seen[host_id] = at

    def deregister(self, host_id: str) -> None:
        self._hosts.pop(host_id, None)
        self._stored_last_seen.pop(host_id, None)
        self._repository.delete(host_id)
        self.changes.notify()

    async def flush(self) -> None:
        """Wait until every registration write made so far is saved."""
        await self._repository.flush()
