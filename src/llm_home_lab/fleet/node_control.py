"""Switching and releasing a client node's holder over the node's route, and settling a lost
reply by reading the node instead of sending the request again (issue 137)."""

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Literal, TypeVar

from llm_home_lab.backends.base import (
    BackendDeliveryUncertainError,
    BackendError,
    NodeUnroutableError,
    is_route_fault,
)
from llm_home_lab.backends.client import ClientStatusSnapshot
from llm_home_lab.backends.pool import BackendPool
from llm_home_lab.fleet.client_nodes import ClientNodeState
from llm_home_lab.fleet.fleet import Fleet
from llm_home_lab.fleet.node_state import NodeState
from llm_home_lab.fleet.ports import ControlledNode
from llm_home_lab.registry.models import HostNotRegisteredError

# The route moves are logged beside a chat's own LAN-to-Tailscale fallback.
api_logger = logging.getLogger("llm_home_lab.api")

_Result = TypeVar("_Result")


@dataclass(frozen=True)
class NodeReleaseOutcome:
    """What happened to the node's reservation holder when a lease ended.

    ``released`` means the node confirmed it: a successful release, or a status read showing
    the holder gone after a lost reply. ``skipped`` means no release was sent, ``failed``
    means the node may still hold the reservation (its holder TTL then ends it): a release
    that was refused or never reached the node, a reply that could not be settled, or a
    holder still ours after the one further release. ``not_applicable`` means the host has
    no reservation holder at all.
    """

    outcome: Literal["released", "skipped", "failed", "not_applicable"]
    detail: str | None = None

    def to_dict(self) -> dict[str, str]:
        body: dict[str, str] = {"outcome": self.outcome}
        if self.detail:
            body["detail"] = self.detail
        return body


@dataclass(frozen=True)
class SwitchOutcome:
    """A switch or renewal as the node took it: ``status`` is the node's answer, or the read
    that settled a lost reply; ``unknown`` means that read failed too."""

    verdict: Literal["taken", "not_taken", "unknown"]
    status: ClientStatusSnapshot | None


def judge_switch(
    status: ClientStatusSnapshot,
    *,
    engine: str,
    model: str,
    holder: str,
    expires_before: str | None,
) -> Literal["taken", "not_taken"]:
    """Whether a switch or renewal whose reply was lost reached the node, from its status.

    The holder alone is no proof: a holder that already carried this name before the
    request would read as ours either way. A fresh switch shows as the target model
    ready, or a transition under way. A renewal (``expires_before`` set) shows as a
    later holder expiry than the one read before it was sent.

    A node that reports ``releasing`` is returning to its default model and refuses a
    switch meanwhile. Once that return runs it reports ``draining`` or ``switching`` like a
    switch, and the status does not name the target, so that case still reads as taken.
    """
    if status.holder != holder:
        return "not_taken"
    if expires_before is not None:
        return "taken" if status.holder_expires_at != expires_before else "not_taken"
    if status.ready and (status.active_engine, status.active_model) == (engine, model):
        return "taken"
    if status.state == NodeState.RELEASING:
        return "not_taken"
    if not status.ready and (status.transition is not None or status.state == NodeState.SWITCHING):
        return "taken"
    return "not_taken"


class NodeControl:
    """Sends switch, release and status requests to a client node over the route in force at
    each call, and settles a lost reply by a status read, never by sending it again."""

    def __init__(self, registry: Fleet, backend_pool: BackendPool) -> None:
        self._registry = registry
        self._backend_pool = backend_pool

    async def call(
        self, host_id: str, call: Callable[[ControlledNode], Awaitable[_Result]]
    ) -> _Result:
        """Run one control-plane request on the route in force now.

        For a switch, a release and the status read that settles a lost reply. A failure that
        proves no byte was sent (refused connection, connect timeout) is reported to the
        route, and the request goes once to the new target when there is one, as a chat's
        fallback does. Any other failure propagates. Raises ``HostNotRegisteredError`` and
        ``NodeUnroutableError`` without sending.
        """
        host = self._registry.get(host_id)
        backend, target = self._backend_pool.backend_and_target(host_id, host.capabilities)
        if not isinstance(backend, ControlledNode):
            raise NodeUnroutableError(f"node {host_id} is not a client-managed node")
        try:
            return await call(backend)
        except BackendError as exc:
            if not is_route_fault(exc):
                raise
            route = self._backend_pool.route_for(host_id, host.capabilities)
            after = route.report_fault(target.kind, target.url)
            if after is None or after.url == target.url:
                raise
            api_logger.warning(
                "node=%s route=%s unreachable before sending (%s); retrying on %s",
                host_id,
                target.kind,
                exc,
                after.kind,
            )
            fallback = self._backend_pool.get(host_id, host.capabilities, after.url)
            assert isinstance(fallback, ControlledNode)
            return await call(fallback)

    async def read_status(self, host_id: str) -> ClientStatusSnapshot | None:
        """Read the node's status and reservation holder, ``None`` when it cannot be read."""
        try:
            return await self.call(host_id, lambda backend: backend.fetch_status())
        except (BackendError, HostNotRegisteredError):
            return None

    async def switch(
        self,
        host_id: str,
        state: ClientNodeState,
        *,
        engine: str,
        model: str,
        holder: str,
        ttl_s: int,
        drain_timeout_s: int | None = None,
        warmup_timeout_s: int | None = None,
        expires_before: str | None = None,
    ) -> SwitchOutcome:
        """Send one switch (or TTL renewal); after a lost reply, read and judge, never resend.

        The caller holds ``state.status_lock``. A definite failure raises; a lost reply
        returns ``taken`` or ``not_taken`` from the status read, or ``unknown`` when that
        read failed too (the node's holder TTL is then the last recovery).
        """
        try:
            _, status = await self.call(
                host_id,
                lambda backend: backend.switch_model(
                    engine=engine,
                    model=model,
                    holder=holder,
                    ttl_s=ttl_s,
                    drain_timeout_s=drain_timeout_s,
                    warmup_timeout_s=warmup_timeout_s,
                ),
            )
        except BackendDeliveryUncertainError:
            seen = await self.read_status(host_id)
            if seen is None:
                return SwitchOutcome("unknown", None)
            state.record_status(seen)
            return SwitchOutcome(
                judge_switch(
                    seen, engine=engine, model=model, holder=holder, expires_before=expires_before
                ),
                seen,
            )
        state.record_status(status)
        return SwitchOutcome("taken", status)

    async def release_holder(
        self, host_id: str, state: ClientNodeState, holder: str, *, force: bool
    ) -> NodeReleaseOutcome:
        """Release ``holder`` on the node; the caller holds ``state.status_lock``.

        After a lost reply the status is read before anything else, and a holder that is gone
        or someone else's counts as released. One further release goes out as a new decision
        only while that status shows the holder is still ours. The status is read again after
        a second lost reply; a holder still ours after it, or an unreadable status, is
        reported ``failed`` and left to the node's holder TTL.
        """
        for attempt in (1, 2):
            try:
                _, status = await self.call(
                    host_id, lambda backend: backend.release_holder(holder=holder, force=force)
                )
            except HostNotRegisteredError:
                return NodeReleaseOutcome("skipped", "node is no longer registered")
            except NodeUnroutableError as exc:
                if attempt == 1:
                    return NodeReleaseOutcome("skipped", str(exc))
                return NodeReleaseOutcome(
                    "failed", "no verified route for a second release; the holder TTL ends it"
                )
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
