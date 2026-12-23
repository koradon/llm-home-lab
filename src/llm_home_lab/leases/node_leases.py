"""Taking, renewing and giving back a lease on a node, with the model switch or vacate a client
node's lease asks for (ADR 0013, ADR 0020, ADR 0030)."""

import logging
from collections.abc import Callable
from datetime import datetime, timedelta

from llm_home_lab.backends.base import BackendError, NodeUnroutableError
from llm_home_lab.backends.client import (
    ClientStatusSnapshot,
    NodeAuthenticationError,
    NodeClientError,
)
from llm_home_lab.backends.pool import BackendPool
from llm_home_lab.event_bus import EventBus
from llm_home_lab.fleet.client_nodes import ClientNodeDirectory, ClientNodeState, is_client_host
from llm_home_lab.fleet.client_sync import ClientNodeSync
from llm_home_lab.fleet.fleet import Fleet
from llm_home_lab.fleet.node_control import NodeControl, NodeReleaseOutcome, judge_switch
from llm_home_lab.fleet.node_status import node_status
from llm_home_lab.fleet.ports import ControlledNode
from llm_home_lab.health.monitor import HealthMonitor
from llm_home_lab.health.registration_health import RegistrationHealth
from llm_home_lab.leases.book import NodeLeaseBook
from llm_home_lab.leases.events import LeaseGranted, LeaseReleased
from llm_home_lab.leases.models import (
    REFUSAL_SWITCHING,
    WAITABLE_NODE_REFUSALS,
    LeaseEndedError,
    LeaseNotHeldError,
    LeaseRefusedError,
    NodeLease,
    ReservableHost,
)
from llm_home_lab.leases.reply import lease_body
from llm_home_lab.leases.vacate import NodeVacate
from llm_home_lab.placement.model_discovery import ModelDiscovery
from llm_home_lab.registry.models import HostInfo, HostNotRegisteredError

health_logger = logging.getLogger("llm_home_lab.health")


class NodeLeases:
    def __init__(
        self,
        *,
        registry: Fleet,
        lease_book: NodeLeaseBook,
        client_nodes: ClientNodeDirectory,
        backend_pool: BackendPool,
        health_monitor: HealthMonitor,
        health: RegistrationHealth,
        client_sync: ClientNodeSync,
        model_discovery: ModelDiscovery,
        vacate: NodeVacate,
        events: EventBus,
        lease_now: Callable[[], datetime],
        health_now: Callable[[], datetime],
    ) -> None:
        self._registry = registry
        self._lease_book = lease_book
        self._client_nodes = client_nodes
        self._backend_pool = backend_pool
        self._health_monitor = health_monitor
        self._health = health
        self._client_sync = client_sync
        self._model_discovery = model_discovery
        self._vacate = vacate
        self._events = events
        self._lease_now = lease_now
        self._health_now = health_now
        self._node_control = NodeControl(registry, backend_pool)
        # Leases whose node switch reply was lost while the status was unreadable, with that
        # switch's engine and model; a heartbeat judges its next read against them.
        self._unconfirmed: dict[str, tuple[str, str]] = {}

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

    async def _reservable_hosts(self, model: str | None) -> list[ReservableHost]:
        registry = self._registry
        static_hosts = [host for host in registry.hosts() if not is_client_host(host)]
        client_hosts = [host for host in registry.hosts() if is_client_host(host)]
        capable_ids: set[str] | None
        if model is None:
            capable_ids = None
        else:
            capable, _budget_blocked = await self._model_discovery.capable_hosts(
                model, hosts=static_hosts
            )
            capable_ids = {host.host_id for host in capable}
            for host in client_hosts:
                state = self._client_nodes.get(host.host_id)
                if state is None or state.capabilities is None:
                    await self._client_sync.sync(host, force_capabilities=True)
                    state = self._client_nodes.get(host.host_id)
                entry = (
                    state.capabilities.find_model(model)
                    if state is not None and state.capabilities is not None
                    else None
                )
                if entry is not None and entry.weights_present:
                    capable_ids.add(host.host_id)
        now = self._lease_now()
        return [
            ReservableHost(
                host_id=host.host_id,
                status=node_status(registry, self._health_monitor, host.host_id, now),
                healthy=host.capabilities.enabled
                and self._health_monitor.is_healthy(host.host_id, now)
                and not self._client_nodes.switch_held(host.host_id),
                serves_requested_model=capable_ids is None or host.host_id in capable_ids,
            )
            for host in registry.hosts()
        ]

    def _switch_target(self, host: HostInfo, requested_model: str | None) -> tuple[str, str] | None:
        """The engine and model a client node's lease asks it to run."""
        state = self._client_nodes.get(host.host_id)
        if state is not None and state.capabilities is not None:
            if requested_model is not None:
                entry = state.capabilities.find_model(requested_model)
                if entry is not None:
                    return entry.engine, entry.id
                return None
            if (
                state.status is not None
                and state.status.active_engine
                and state.status.active_model
            ):
                return state.status.active_engine, state.status.active_model
            return state.capabilities.policy.default_engine, state.capabilities.policy.default_model
        if state is not None and state.status is not None:
            if state.status.active_engine and state.status.active_model:
                return state.status.active_engine, state.status.active_model
        return None

    async def _refuse_untaken_switch(
        self,
        lease: NodeLease,
        state: ClientNodeState,
        status: ClientStatusSnapshot,
        now: datetime,
    ) -> LeaseRefusedError:
        """End a lease whose switch the node did not take; the caller holds the status lock.

        A holder that still carries this lease's name (an earlier lease of the same holder)
        would block the node until its TTL, so it is released and the outcome is reported.
        """
        self._lease_book.release(lease.token, now)
        message = f"node switch on {lease.host_id} was not taken"
        if status.holder == lease.holder:
            outcome = await self._node_control.release_holder(
                lease.host_id, state, lease.holder, force=False
            )
            if outcome.outcome != "released":
                health_logger.warning(
                    "client holder release %s on %s: %s",
                    outcome.outcome,
                    lease.host_id,
                    outcome.detail,
                )
            message += f"; node release {outcome.outcome}"
            if outcome.detail:
                message += f": {outcome.detail}"
        return LeaseRefusedError(message)

    async def create(
        self,
        *,
        holder: str,
        host_id: str | None,
        model: str | None,
        ceiling_s: int | None,
        allow_empty_routing: bool,
        vacate: bool,
    ) -> dict[str, object]:
        """Take a lease on a node, switching a client node to the model the lease asks for or
        stopping its engine for a vacate."""
        lease, body = await self._take(
            holder=holder,
            host_id=host_id,
            model=model,
            ceiling_s=ceiling_s,
            allow_empty_routing=allow_empty_routing,
            vacate=vacate,
        )
        self._events.publish(
            LeaseGranted(
                node_id=lease.host_id,
                holder=lease.holder,
                model=lease.requested_model,
                vacate=lease.vacate,
            )
        )
        return body

    async def _take(
        self,
        *,
        holder: str,
        host_id: str | None,
        model: str | None,
        ceiling_s: int | None,
        allow_empty_routing: bool,
        vacate: bool,
    ) -> tuple[NodeLease, dict[str, object]]:
        """The granted lease and its reply body; a refusal gives the lease back and raises."""
        lease_book = self._lease_book
        hosts = await self._reservable_hosts(model)
        if host_id is not None and self._client_nodes.switch_held(host_id):
            raise LeaseRefusedError(
                f"{host_id} is serving an automatic model switch", reason=REFUSAL_SWITCHING
            )
        now = self._lease_now()
        ceiling = None if ceiling_s is None else timedelta(seconds=ceiling_s)
        lease = lease_book.reserve(
            holder=holder,
            hosts=hosts,
            host_id=host_id,
            model=model,
            ceiling=ceiling,
            now=now,
            allow_empty_routing=allow_empty_routing,
            vacate=vacate,
        )
        host = self._registry.get(lease.host_id)
        if lease.vacate:
            return lease, await self._vacate.start(lease, host, now)
        if not is_client_host(host):
            return lease, self._body(lease, now, include_token=True, ready=True)

        target = self._switch_target(host, model)
        if target is None:
            lease_book.release(lease.token, now)
            raise LeaseRefusedError(f"{host.host_id} has no servable model matching {model!r}")
        engine, model_id = target
        try:
            backend = self._backend_pool.backend_for(host.host_id, host.capabilities)
        except NodeUnroutableError as exc:
            lease_book.release(lease.token, now)
            raise LeaseRefusedError(f"{host.host_id} cannot be reached: {exc}") from exc
        if not isinstance(backend, ControlledNode):
            return lease, self._body(lease, now, include_token=True, ready=True)
        ttl_s = self._ttl_s()
        node_state = self._client_nodes.state_for(host.host_id)
        async with node_state.status_lock:
            try:
                outcome = await self._node_control.switch(
                    host.host_id,
                    node_state,
                    engine=engine,
                    model=model_id,
                    holder=lease.holder,
                    ttl_s=ttl_s,
                )
            except NodeClientError as exc:
                lease_book.release(lease.token, now)
                raise LeaseRefusedError(
                    f"node switch refused on {host.host_id}: {exc}",
                    reason=WAITABLE_NODE_REFUSALS.get(exc.code),
                ) from exc
            except (BackendError, HostNotRegisteredError) as exc:
                lease_book.release(lease.token, now)
                raise LeaseRefusedError(f"node switch refused on {host.host_id}: {exc}") from exc
            if outcome.verdict == "unknown":
                # The node may hold the reservation, so the lease stays until a status read
                # says otherwise. The switch is never sent again from here.
                # Entries of leases that ended unconfirmed, with no heartbeat or release, go
                # here, so the map holds only live leases.
                for token in list(self._unconfirmed):
                    try:
                        lease_book.require(token, now)
                    except (LeaseEndedError, LeaseNotHeldError):
                        del self._unconfirmed[token]
                self._unconfirmed[lease.token] = (engine, model_id)
                health_logger.warning(
                    "node switch reply lost on %s and status unreadable; lease kept",
                    host.host_id,
                )
                return lease, self._body(
                    lease, now, include_token=True, ready=False, state="switch_unconfirmed"
                )
            if outcome.verdict == "not_taken":
                assert outcome.status is not None
                raise await self._refuse_untaken_switch(lease, node_state, outcome.status, now)
            assert outcome.status is not None
            client_status = outcome.status
        self._health.of(host).record_probe(host.host_id, client_status.ready, self._health_now())
        is_ready = client_status.ready and client_status.active_model == model_id
        if is_ready and node_state.capabilities is not None:
            self._client_sync.apply_capabilities(
                host.host_id, node_state.capabilities, client_status, now
            )
        return lease, self._body(
            lease,
            now,
            include_token=True,
            ready=is_ready,
            state=client_status.state,
            transition=client_status.transition.to_dict() if client_status.transition else None,
        )

    async def heartbeat(self, token: str) -> dict[str, object]:
        """Renew a lease, and report whether its node is ready for the holder."""
        now = self._lease_now()
        lease = self._lease_book.heartbeat(token, now)
        try:
            host = self._registry.get(lease.host_id)
        except HostNotRegisteredError:
            return self._body(lease, now, include_token=False, ready=True)
        if not is_client_host(host):
            return self._body(lease, now, include_token=False, ready=True)

        try:
            backend = self._backend_pool.backend_for(host.host_id, host.capabilities)
        except NodeUnroutableError:
            return self._body(lease, now, include_token=False, ready=False, state="unreachable")
        node_state = self._client_nodes.state_for(host.host_id)
        # One hold covers the lease check, the read and the renewal: a read taken outside it
        # could be older than a poll's or a release's, and a heartbeat that waited behind a
        # release would otherwise renew a holder whose lease has ended.
        async with node_state.status_lock:
            self._lease_book.require(lease.token, self._lease_now())
            if lease.vacate:
                return await self._vacate.heartbeat(lease, now, backend, node_state)
            if not isinstance(backend, ControlledNode):
                return self._body(lease, now, include_token=False, ready=True)
            try:
                client_status: ClientStatusSnapshot | None = await self._node_control.call(
                    host.host_id, lambda node: node.fetch_status()
                )
            except NodeAuthenticationError:
                return self._body(
                    lease, now, include_token=False, ready=False, state="authentication_refused"
                )
            except (BackendError, HostNotRegisteredError):
                client_status = None
            if client_status is None:
                return self._body(lease, now, include_token=False, ready=False, state="unreachable")
            node_state.record_status(client_status)
            unconfirmed = self._unconfirmed.pop(lease.token, None)
            if unconfirmed is not None:
                engine, model = unconfirmed
                verdict = judge_switch(
                    client_status,
                    engine=engine,
                    model=model,
                    holder=lease.holder,
                    expires_before=None,
                )
                if verdict != "taken":
                    raise await self._refuse_untaken_switch(lease, node_state, client_status, now)
            target = self._switch_target(host, lease.requested_model)
            target_model = target[1] if target is not None else lease.requested_model
            is_ready = client_status.ready and (
                target_model is None or client_status.active_model == target_model
            )
            if is_ready:
                self._health.of(host).record_probe(host.host_id, True, self._health_now())
                if node_state.capabilities is not None:
                    self._client_sync.apply_capabilities(
                        host.host_id, node_state.capabilities, client_status, now
                    )
                if (
                    client_status.active_engine
                    and client_status.active_model
                    and client_status.holder == lease.holder
                ):
                    try:
                        renewal = await self._node_control.switch(
                            host.host_id,
                            node_state,
                            engine=client_status.active_engine,
                            model=client_status.active_model,
                            holder=lease.holder,
                            ttl_s=self._ttl_s(),
                            expires_before=client_status.holder_expires_at,
                        )
                    except (BackendError, HostNotRegisteredError) as exc:
                        health_logger.warning(
                            "client TTL renewal failed on %s: %s", host.host_id, exc
                        )
                    else:
                        if renewal.status is not None:
                            client_status = renewal.status
                        if renewal.verdict != "taken":
                            health_logger.warning(
                                "client TTL renewal reply lost on %s; renewal %s",
                                host.host_id,
                                "not confirmed" if renewal.verdict == "unknown" else "not taken",
                            )
            return self._body(
                lease,
                now,
                include_token=False,
                ready=is_ready,
                state=client_status.state,
                transition=(
                    client_status.transition.to_dict() if client_status.transition else None
                ),
            )

    async def _release_client_holder(
        self, host_id: str, holder: str, *, force: bool
    ) -> NodeReleaseOutcome:
        try:
            host = self._registry.get(host_id)
        except HostNotRegisteredError:
            return NodeReleaseOutcome("skipped", "node is no longer registered")
        if not is_client_host(host):
            return NodeReleaseOutcome("not_applicable")
        state = self._client_nodes.state_for(host_id)
        async with state.status_lock:
            outcome = await self._node_control.release_holder(host_id, state, holder, force=force)
        if outcome.outcome != "released":
            health_logger.warning(
                "client holder release %s on %s: %s", outcome.outcome, host_id, outcome.detail
            )
        return outcome

    async def release(self, token: str) -> NodeReleaseOutcome:
        """Give back the lease that ``token`` holds, and the node's holder with it."""
        lease = self._lease_book.release(token, self._lease_now())
        self._unconfirmed.pop(lease.token, None)
        self._events.publish(
            LeaseReleased(node_id=lease.host_id, holder=lease.holder, forced=False)
        )
        return await self._release_client_holder(lease.host_id, lease.holder, force=False)

    async def force_release(self, host_id: str) -> NodeReleaseOutcome:
        """End whichever lease holds the node, and its holder on the node."""
        lease = self._lease_book.force_release(host_id, self._lease_now())
        self._unconfirmed.pop(lease.token, None)
        self._events.publish(LeaseReleased(node_id=lease.host_id, holder=lease.holder, forced=True))
        return await self._release_client_holder(lease.host_id, lease.holder, force=True)
