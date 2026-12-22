"""Lending a client node with its engine stopped: the vacate a lease starts with, and what each
heartbeat of such a lease reads (ADR 0030)."""

import logging
from datetime import datetime

from llm_home_lab.backends.base import (
    BackendDeliveryUncertainError,
    BackendError,
    ChatBackend,
    NodeUnroutableError,
)
from llm_home_lab.backends.client import (
    ClientStatusSnapshot,
    NodeAuthenticationError,
    NodeClientError,
)
from llm_home_lab.backends.pool import BackendPool
from llm_home_lab.fleet.client_nodes import ClientNodeDirectory, ClientNodeState, is_client_host
from llm_home_lab.fleet.client_sync import vacated_for
from llm_home_lab.fleet.node_state import NodeState
from llm_home_lab.leases.book import NodeLeaseBook
from llm_home_lab.leases.models import (
    WAITABLE_NODE_REFUSALS,
    LeaseEndedError,
    LeaseRefusedError,
    NodeLease,
)
from llm_home_lab.leases.reply import lease_body
from llm_home_lab.registry.models import HostInfo

health_logger = logging.getLogger("llm_home_lab.health")

# The lease state a vacate lease reports while a lost vacate reply is not yet settled by a
# status read; the next heartbeat's read keeps the lease or ends it.
STATE_VACATE_UNCONFIRMED = "vacate_unconfirmed"


class NodeVacate:
    def __init__(
        self,
        *,
        lease_book: NodeLeaseBook,
        client_nodes: ClientNodeDirectory,
        backend_pool: BackendPool,
    ) -> None:
        self._lease_book = lease_book
        self._client_nodes = client_nodes
        self._backend_pool = backend_pool

    def _body(
        self,
        lease: NodeLease,
        now: datetime,
        *,
        include_token: bool,
        ready: bool = True,
        state: str | None = None,
        transition: dict[str, object] | None = None,
    ) -> dict[str, object]:
        return lease_body(
            lease,
            now,
            self._lease_book.settings,
            include_token=include_token,
            ready=ready,
            state=state,
            transition=transition,
        )

    def _ttl_s(self) -> int:
        return max(1, int(self._lease_book.settings.ttl.total_seconds()))

    async def start(self, lease: NodeLease, host: HostInfo, now: datetime) -> dict[str, object]:
        """Ask a client node to stop its engine for this lease, or drop the lease and refuse."""
        lease_book = self._lease_book
        if not is_client_host(host):
            lease_book.release(lease.token, now)
            raise LeaseRefusedError(
                f"{host.host_id} cannot stop its engine: only nodes run by "
                "llm-home-lab-client can be vacated"
            )
        try:
            backend = self._backend_pool.backend_for(host.host_id, host.capabilities)
        except NodeUnroutableError as exc:
            lease_book.release(lease.token, now)
            raise LeaseRefusedError(f"{host.host_id} cannot be reached: {exc}") from exc
        vacate_fn = getattr(backend, "vacate_node", None)
        if vacate_fn is None:
            lease_book.release(lease.token, now)
            raise LeaseRefusedError(f"{host.host_id} cannot stop its engine")
        ttl_s = self._ttl_s()
        node_state = self._client_nodes.state_for(host.host_id)
        # The vacate, the read that settles a lost reply and the status they record share one
        # hold of the lock, so a poll that read the node before them cannot overwrite it.
        async with node_state.status_lock:
            try:
                _, client_status = await vacate_fn(holder=lease.holder, ttl_s=ttl_s)
            except NodeClientError as exc:
                lease_book.release(lease.token, now)
                if exc.status_code == 404:
                    raise LeaseRefusedError(
                        f"{host.host_id} cannot stop its engine: its llm-home-lab-client has no "
                        "vacate operation; update the node program"
                    ) from exc
                raise LeaseRefusedError(
                    f"node vacate refused on {host.host_id}: {exc}",
                    reason=WAITABLE_NODE_REFUSALS.get(exc.code),
                ) from exc
            except BackendDeliveryUncertainError as exc:
                return await self._settle_lost(lease, host, now, backend, node_state, exc)
            except BackendError as exc:
                lease_book.release(lease.token, now)
                raise LeaseRefusedError(f"node vacate refused on {host.host_id}: {exc}") from exc
            node_state.record_status(client_status)
        return self._vacate_body(lease, now, client_status)

    def _vacate_body(
        self, lease: NodeLease, now: datetime, client_status: ClientStatusSnapshot
    ) -> dict[str, object]:
        return self._body(
            lease,
            now,
            include_token=True,
            ready=vacated_for(client_status, lease.holder),
            state=client_status.state,
            transition=client_status.transition.to_dict() if client_status.transition else None,
        )

    async def _settle_lost(
        self,
        lease: NodeLease,
        host: HostInfo,
        now: datetime,
        backend: ChatBackend,
        node_state: ClientNodeState,
        lost: BackendDeliveryUncertainError,
    ) -> dict[str, object]:
        """Decide a vacate whose reply was lost from one status read; never send it again.

        The caller holds the node's status lock. A vacate the node took leaves it draining,
        then vacant, for the lease's holder, and either state keeps the lease. Any other status
        means the node did not take it, and the lease is refused: a holder of the same name
        with an engine running may be left from an earlier lease. When the status cannot be
        read, the lease stays unconfirmed; the next heartbeat reads the holder and keeps or
        ends it.
        """
        get_status = getattr(backend, "get_status", None)
        try:
            seen: ClientStatusSnapshot | None = (
                await get_status() if get_status is not None else None
            )
        except NodeAuthenticationError as exc:
            # The node checks the same credentials on the vacate, so it did not act on it.
            self._lease_book.release(lease.token, now)
            raise LeaseRefusedError(
                f"node vacate reply lost on {host.host_id}, and the node refused its status "
                f"read: {exc}"
            ) from exc
        if seen is None:
            health_logger.warning(
                "node vacate reply lost on %s and status unreadable; lease kept unconfirmed",
                host.host_id,
            )
            return self._body(
                lease, now, include_token=True, ready=False, state=STATE_VACATE_UNCONFIRMED
            )
        node_state.record_status(seen)
        if seen.holder == lease.holder and seen.state in (NodeState.VACANT, NodeState.DRAINING):
            return self._vacate_body(lease, now, seen)
        self._lease_book.release(lease.token, now)
        raise LeaseRefusedError(
            f"node vacate on {host.host_id} was not taken: its reply was lost and the node "
            f"reports state={seen.state} holder={seen.holder}"
        ) from lost

    async def heartbeat(
        self, lease: NodeLease, now: datetime, backend: ChatBackend, node_state: ClientNodeState
    ) -> dict[str, object]:
        """Report whether the engine has stopped, and renew the node's holder once it has.

        The caller holds the node's status lock from the read to the renewal, so neither status
        recorded here is older than one a poll recorded meanwhile.
        """
        get_status = getattr(backend, "get_status", None)
        if get_status is None:
            return self._body(lease, now, include_token=False, ready=True)
        try:
            client_status: ClientStatusSnapshot | None = await get_status()
        except NodeAuthenticationError:
            return self._body(
                lease, now, include_token=False, ready=False, state="authentication_refused"
            )
        if client_status is None:
            return self._body(lease, now, include_token=False, ready=False, state="unreachable")
        node_state.record_status(client_status)
        if client_status.holder != lease.holder:
            # The node dropped the holder (abandoned drain, expiry or a restarted node program)
            # and is starting its default model, so the borrowed machine is no longer empty;
            # or it never took a vacate whose reply was lost. Ending the lease stops the
            # wrapped command instead of letting it run beside a model.
            self._lease_book.release(lease.token, now)
            raise LeaseEndedError(
                f"{lease.host_id} does not hold its engine stopped for {lease.holder} "
                f"(state={client_status.state})"
            )
        is_vacant = vacated_for(client_status, lease.holder)
        vacate_fn = getattr(backend, "vacate_node", None)
        if is_vacant and vacate_fn is not None:
            ttl_s = self._ttl_s()
            try:
                _, renewed = await vacate_fn(holder=lease.holder, ttl_s=ttl_s)
                node_state.record_status(renewed)
                client_status = renewed
            except BackendError as exc:
                health_logger.warning("client vacate renewal failed on %s: %s", lease.host_id, exc)
        return self._body(
            lease,
            now,
            include_token=False,
            ready=is_vacant,
            state=client_status.state,
            transition=client_status.transition.to_dict() if client_status.transition else None,
        )
