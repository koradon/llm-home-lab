"""Releasing a client node's holder, and the status read that settles a lost control reply
(issue 137)."""

from dataclasses import dataclass
from typing import Literal

from llm_home_lab.backends.base import (
    BackendDeliveryUncertainError,
    BackendError,
    NodeUnroutableError,
)
from llm_home_lab.backends.client import ClientStatusSnapshot
from llm_home_lab.backends.pool import BackendPool
from llm_home_lab.fleet.client_nodes import ClientNodeState
from llm_home_lab.fleet.fleet import Fleet
from llm_home_lab.fleet.ports import ControlledNode
from llm_home_lab.registry.models import HostNotRegisteredError


@dataclass(frozen=True)
class NodeReleaseOutcome:
    """What happened to the node's reservation holder when a lease ended.

    ``released`` means the node confirmed it: a successful release, or a status read showing
    the holder gone after a lost reply. ``skipped`` means no release was sent, ``failed``
    means one was sent and the node may still hold the reservation (its holder TTL then
    ends it), and ``not_applicable`` means the host has no reservation holder at all.
    """

    outcome: Literal["released", "skipped", "failed", "not_applicable"]
    detail: str | None = None

    def to_dict(self) -> dict[str, str]:
        body: dict[str, str] = {"outcome": self.outcome}
        if self.detail:
            body["detail"] = self.detail
        return body


class NodeControl:
    """Reads and releases a client node over the route in force at each call."""

    def __init__(self, registry: Fleet, backend_pool: BackendPool) -> None:
        self._registry = registry
        self._backend_pool = backend_pool

    def backend(self, host_id: str) -> ControlledNode | None:
        """The backend of the node's route as decided now, ``None`` when it has none.

        Called afresh for every decision after a lost reply: the route may have moved since
        the request went out, and a status read is safe over any verified route of the node.
        """
        try:
            host = self._registry.get(host_id)
            backend = self._backend_pool.backend_for(host_id, host.capabilities)
        except (HostNotRegisteredError, NodeUnroutableError):
            return None
        return backend if isinstance(backend, ControlledNode) else None

    async def read_status(self, host_id: str) -> ClientStatusSnapshot | None:
        """Read the node's status and reservation holder, ``None`` when it cannot be read."""
        backend = self.backend(host_id)
        if backend is None:
            return None
        try:
            return await backend.get_status()
        except BackendError:
            return None

    async def release_holder(
        self, host_id: str, state: ClientNodeState, holder: str, *, force: bool
    ) -> NodeReleaseOutcome:
        """Release ``holder`` on the node; the caller holds ``state.status_lock``.

        After a lost reply the status is read before anything else. A further release goes
        out only when that status shows the holder is still ours, and only once: a second
        lost reply leaves the node's holder TTL to end it.
        """
        for attempt in (1, 2):
            backend = self.backend(host_id)
            if backend is None:
                if attempt == 1:
                    return NodeReleaseOutcome(
                        "skipped", "node is disabled or has no verified route"
                    )
                return NodeReleaseOutcome(
                    "failed", "no verified route for a second release; the holder TTL ends it"
                )
            try:
                _, status = await backend.release_holder(holder=holder, force=force)
            except BackendDeliveryUncertainError:
                seen = await self.read_status(host_id)
                if seen is None:
                    return NodeReleaseOutcome(
                        "failed",
                        "release reply lost and node status unreadable; holder TTL ends it",
                    )
                state.record_status(seen)
                if seen.holder != holder:
                    return NodeReleaseOutcome("released", "confirmed by status after a lost reply")
                continue
            except BackendError as exc:
                return NodeReleaseOutcome("failed", str(exc))
            if status is not None:
                state.record_status(status)
            return NodeReleaseOutcome("released")
        return NodeReleaseOutcome(
            "failed", "holder still ours after a second release; holder TTL ends it"
        )
