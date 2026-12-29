"""Dispatching one chat: admit it, queue it while no node can take it, choose a node, send it,
and send a chat lost before any output once more (ADR 0029, ADR 0035)."""

import asyncio
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime

from llm_home_lab.backends.base import (
    BackendConnectionError,
    BackendDeliveryUncertainError,
    BackendError,
    ChatBackend,
    NodeUnroutableError,
    is_loading_response_error,
    resend_reason,
)
from llm_home_lab.backends.http_stream import collect_completion
from llm_home_lab.chat.models import ChatCompletionRequest
from llm_home_lab.dispatch.chat_nodes import ChatNodes
from llm_home_lab.dispatch.errors import (
    ModelCapacityExceededError,
    ModelLoadingError,
    ModelNotAvailableError,
)
from llm_home_lab.dispatch.events import (
    ChatCompleted,
    ChatEnded,
    ChatEndStatus,
    ChatLost,
    ChatSendEnded,
    ChatSent,
    FailoverSettled,
    TokenUsage,
)
from llm_home_lab.dispatch.outcomes import (
    api_logger,
    completion_is_healthy,
    log_backend_request_rejection,
    log_completion_usage,
    request_rejection,
)
from llm_home_lab.dispatch.silence_check import SilenceCheck, watch_for_lost_chat
from llm_home_lab.dispatch.slot_stream import SlotStream
from llm_home_lab.dispatch.stream import noting_first_output, stream_chunks
from llm_home_lab.event_bus import EventBus
from llm_home_lab.fleet.changes import wait_for_change
from llm_home_lab.fleet.client_nodes import ClientNodeDirectory, is_client_host
from llm_home_lab.fleet.fleet import Fleet
from llm_home_lab.fleet.model_slots import ModelSlots
from llm_home_lab.health.monitor import HealthMonitor
from llm_home_lab.health.registration_health import RegistrationHealth
from llm_home_lab.leases.book import NodeLeaseBook
from llm_home_lab.leases.models import LeaseEndedError, LeaseNotHeldError, NodeLease
from llm_home_lab.placement.model_discovery import ModelDiscovery, router_autoload_models
from llm_home_lab.placement.model_placement import ModelPlacement
from llm_home_lab.placement.router_model_catalog import RouterModelCatalog
from llm_home_lab.registry.models import HostInfo
from llm_home_lab.routing.engine import RoutingEngine
from llm_home_lab.routing.models import NoAvailableBackendError, RoutingCandidate
from llm_home_lab.scheduling.queue import SchedulingQueue


@dataclass(frozen=True)
class DispatchSettings:
    # How long a chat waits in the queue for a node before it is refused.
    wait_timeout_s: float
    # The longest a waiting chat goes without looking for a node again. A freed slot, a node
    # registering or leaving, and another chat leaving the queue wake it sooner; other changes,
    # such as health, model loads and switches, are seen at this interval.
    poll_interval_s: float


@dataclass(frozen=True)
class ChatCall:
    """One chat as it reached the gateway."""

    request: ChatCompletionRequest
    # The lease token the caller sent; a leased chat stays on its lease's node.
    lease_token: str | None = None
    # The session a sticky route and the queue's fairness follow.
    session_id: str | None = None
    # The id the gateway logs the request under.
    request_id: str = ""
    # Who sent the chat, as the activity list names it.
    client_label: str = "unknown"
    # Where the sender says the chat comes from and what it is for; shown, never acted on.
    origin: str | None = None
    task: str | None = None
    # time.perf_counter() when the chat reached the gateway, which its activity duration counts
    # from.
    started: float = field(default_factory=time.perf_counter)


@dataclass(frozen=True)
class CompletedChat:
    node_id: str
    body: dict[str, object]


@dataclass(frozen=True)
class StreamedChat:
    """A stream whose first chunk is read already, or which keeps a failure that came before
    any chunk, so the first body read raises it after the response headers go out; the stream
    holds its node's slot until it is closed."""

    node_id: str
    chunks: SlotStream


@dataclass(frozen=True)
class RejectedChat:
    """The node refused the request itself; the caller gets the node's reason and code."""

    status_code: int
    message: str
    code: str


ChatOutcome = CompletedChat | StreamedChat | RejectedChat


@dataclass
class _FirstSend:
    """What a chat's second send needs from the first one; empty while the first runs."""

    node: str | None = None
    reason: str = ""
    error: BackendError | None = None
    # A failed failover outcome waits here: the second send records the request's outcome, or
    # the first failure does when no node takes the second send.
    held_failover: list[bool] = field(default_factory=list)


@dataclass
class _ActivityNode:
    """The node a chat's activity record names, and whether that node's send may go out once
    more; a send sets both once it has reserved its node."""

    node: str | None = None
    resendable: bool = False


def _hold_activity(
    sink: Callable[[ChatEndStatus], None],
) -> tuple[Callable[[ChatEndStatus], None], Callable[[], None]]:
    """Hold one attempt's activity statuses until it is known that no second send follows.

    A failed first send must not close the request's single activity record. Its late
    statuses stay held for good when the attempt is dropped.
    """
    held: list[ChatEndStatus] = []
    released = False

    def record(status: ChatEndStatus) -> None:
        if released:
            sink(status)
        else:
            held.append(status)

    def release() -> None:
        nonlocal released
        released = True
        for status in held:
            sink(status)

    return record, release


@dataclass
class _Admission:
    """What one send of a chat learned about the fleet when it was admitted; a chat waiting in
    the queue keeps it current."""

    request: ChatCompletionRequest
    token: str | None
    # The node that lost the first send, for a second send.
    lost_node: str | None
    # The health clock's reading when the send started.
    now: datetime
    # The router inventory epoch each autoload host had when its catalog was last read.
    observations: dict[str, object]
    # Hosts counted only because their model inventory could not be read.
    unverified: set[str]
    known_model_hosts: dict[str, HostInfo]
    probed_hosts: dict[str, HostInfo]
    # The longest drain and load of an automatic switch the chat waits for, in seconds;
    # ``None`` when it waits for no switch.
    cold_budget: int | None = None
    failover_in_play: bool = False


@dataclass
class _Send:
    """One send of a chat to the node it reserved."""

    call: ChatCall
    node_id: str
    host: HostInfo
    backend: ChatBackend
    # The model id the node knows the chat's model by, for an automatic switch's alias.
    backend_model: str | None
    is_router_host: bool
    resendable: bool
    silence: SilenceCheck | None
    # Called once, when the send gives its slot back.
    on_slot_released: Callable[[], None]
    failover_in_play: bool
    lost_node: str | None


class DispatchChat:
    """Admits a chat, queues it while no node can take it, chooses a node, sends it, and sends
    a chat a client node lost before any output once more."""

    def __init__(
        self,
        *,
        registry: Fleet,
        router: RoutingEngine,
        scheduling_queue: SchedulingQueue,
        lease_book: NodeLeaseBook,
        client_nodes: ClientNodeDirectory,
        router_model_catalog: RouterModelCatalog,
        health_monitor: HealthMonitor,
        health: RegistrationHealth,
        model_placement: ModelPlacement,
        model_discovery: ModelDiscovery,
        slots: ModelSlots,
        chat_nodes: ChatNodes,
        events: EventBus,
        settings: DispatchSettings,
        health_now: Callable[[], datetime],
        lease_now: Callable[[], datetime],
    ) -> None:
        self._registry = registry
        self._router = router
        self._scheduling_queue = scheduling_queue
        self._lease_book = lease_book
        self._client_nodes = client_nodes
        self._router_model_catalog = router_model_catalog
        self._health_monitor = health_monitor
        self._health = health
        self._model_placement = model_placement
        self._model_discovery = model_discovery
        self._slots = slots
        self._chat_nodes = chat_nodes
        self._events = events
        self._settings = settings
        self._health_now = health_now
        self._lease_now = lease_now

    async def __call__(self, call: ChatCall) -> ChatOutcome:
        """Dispatch the chat and publish its one ``ChatEnded``, which the activity list records.

        A send that fails before any output on a client node goes out once more. When no node
        takes the second send, the error the first send met is raised; when a node takes it and
        it fails too, the second send's error is raised.
        """
        activity = _ActivityNode()
        activity_recorded = False

        def _record_activity(status: ChatEndStatus, *, node: str | None) -> None:
            nonlocal activity_recorded
            if activity_recorded:
                return
            activity_recorded = True
            self._events.publish(
                ChatEnded(
                    at=datetime.now(UTC),
                    model=call.request.model,
                    node=node,
                    duration_ms=(time.perf_counter() - call.started) * 1000,
                    status=status,
                    client=call.client_label,
                    origin=call.origin,
                    task=call.task,
                )
            )

        first = _FirstSend()
        try:
            while True:
                record, release = _hold_activity(
                    lambda status: _record_activity(status, node=activity.node)
                )
                try:
                    result = await self._send_once(call, activity, record, first)
                except Exception as exc:
                    if first.error is not None:
                        if activity.node is None:
                            # No node took the second send, so the first failure is the answer.
                            activity.node = first.node
                            for succeeded in first.held_failover:
                                self._events.publish(
                                    FailoverSettled(succeeded=succeeded, at=datetime.now(UTC))
                                )
                            raise first.error from None
                        release()
                        raise
                    node = activity.node
                    reason = resend_reason(exc)
                    if (
                        not isinstance(exc, BackendError)
                        or reason is None
                        or node is None
                        or not activity.resendable
                    ):
                        release()
                        raise
                    first.node, first.reason, first.error = node, reason, exc
                    activity.node = None
                    continue
                except BaseException:
                    release()
                    raise
                release()
                return result
        except ModelLoadingError:
            _record_activity("loading", node=activity.node)
            raise
        except BaseException:
            _record_activity("failed", node=activity.node)
            raise

    async def _send_once(
        self,
        call: ChatCall,
        activity: _ActivityNode,
        record_activity: Callable[[ChatEndStatus], None],
        first: _FirstSend,
    ) -> ChatOutcome:
        admission = await self._admit(call, first.node)
        node_id, reserved_host = await self._choose(call, admission)
        send = self._start_send(call, admission, node_id, reserved_host, activity, first)
        if call.request.stream:
            return await self._stream(send, record_activity, first)
        return await self._complete(send, record_activity, first)

    # Admit: which hosts may take the chat, and whether it waits for an automatic switch.

    async def _admit(self, call: ChatCall, lost_node: str | None) -> _Admission:
        request = call.request
        now = self._health_now()
        lease_now = self._lease_now()
        token = call.lease_token
        if token:
            # A chat on a lease that is not held is refused before any node is read.
            self._lease_book.require(token, lease_now)
        probed_hosts = {host.host_id: host for host in self._registry.hosts()}
        observations: dict[str, object] = {}
        unverified: set[str] = set()
        model_hosts, budget_blocked = await self._model_discovery.capable_hosts(
            request.model, observations=observations, cached_inventory=True, unverified=unverified
        )
        lease_now = self._lease_now()
        pinned = self._lease_book.require(token, lease_now) if token else None
        admission = _Admission(
            request=request,
            token=token,
            lost_node=lost_node,
            now=now,
            observations=observations,
            unverified=unverified,
            known_model_hosts={host.host_id: host for host in model_hosts},
            probed_hosts=probed_hosts,
        )
        if pinned is not None:
            model_hosts = self._admit_leased(admission, pinned, model_hosts)
        else:
            model_hosts = self._admit_open(admission, model_hosts, budget_blocked, lease_now)
        admission.failover_in_play = any(
            not self._health_monitor.is_healthy(host.host_id, now)
            or not self._model_discovery.is_model_healthy(host, request.model, now)
            for host in model_hosts
        )
        return admission

    def _admit_leased(
        self, admission: _Admission, pinned: NodeLease, model_hosts: list[HostInfo]
    ) -> list[HostInfo]:
        # A leased request stays on that one node. Model matching is unchanged,
        # and a miss does not fall through to any other host.
        request = admission.request
        model_hosts = [host for host in model_hosts if host.host_id == pinned.host_id]
        if model_hosts:
            return model_hosts
        pinned_hosts = [h for h in self._registry.hosts() if h.host_id == pinned.host_id]
        if self._model_discovery.any_loading_router_host(
            pinned_hosts, request.model, admission.now
        ):
            raise ModelLoadingError(f"model {request.model!r} is currently loading; retry shortly")
        for ph in pinned_hosts:
            if is_client_host(ph):
                cstate = self._client_nodes.get(ph.host_id)
                if (
                    cstate is not None
                    and cstate.status is not None
                    and cstate.status.state.is_in_transition
                ):
                    raise ModelLoadingError(
                        f"model {request.model!r} is switching on {ph.host_id}; retry shortly"
                    )
        raise ModelNotAvailableError(
            f"leased node {pinned.host_id!r} does not serve model {request.model!r}"
        )

    def _admit_open(
        self,
        admission: _Admission,
        model_hosts: list[HostInfo],
        budget_blocked: bool,
        lease_now: datetime,
    ) -> list[HostInfo]:
        request = admission.request
        lease_book = self._lease_book
        open_hosts = []
        leased_any = False
        for host in model_hosts:
            if lease_book.is_held(host.host_id, lease_now):
                leased_any = True
                continue
            open_hosts.append(host)
        if not open_hosts:
            if leased_any:
                under_maintenance = any(
                    lease_book.is_empty_routing_held(host.host_id, lease_now)
                    for host in model_hosts
                )
                raise NoAvailableBackendError(
                    "every host that serves this model is under maintenance"
                    if under_maintenance
                    else "every host that serves this model is reserved for a test"
                )
            unleased_hosts = [
                h for h in self._registry.hosts() if not lease_book.is_held(h.host_id, lease_now)
            ]
            admission.cold_budget = self._switch_budget(request.model)
            if admission.cold_budget is None:
                if self._model_discovery.any_loading_router_host(
                    unleased_hosts, request.model, admission.now
                ):
                    raise ModelLoadingError(
                        f"model {request.model!r} is currently loading; retry shortly"
                    )
                if budget_blocked:
                    raise ModelCapacityExceededError(
                        f"model {request.model!r} would exceed a host's memory budget right now"
                    )
                raise ModelNotAvailableError(f"no registered host serves model {request.model!r}")
        elif not leased_any and all(
            self._offline_and_unverified(admission, host) for host in open_hosts
        ):
            # An offline host whose model inventory could not be read gives no sign that it
            # has this model, so it must not keep a client node from switching to it. With
            # no node to switch, the chat waits for that host.
            admission.cold_budget = self._switch_budget(request.model)
        return open_hosts

    def _switch_budget(self, model: str) -> int | None:
        targets = [
            drain_s + load_s
            for host in self._registry.hosts()
            if (target := self._client_nodes.auto_target(host, model)) is not None
            for _, drain_s, load_s in (target,)
        ]
        return max(targets, default=None)

    def _offline_and_unverified(self, admission: _Admission, host: HostInfo) -> bool:
        return host.host_id in admission.unverified and not self._health_monitor.is_healthy(
            host.host_id, self._health_now()
        )

    # Choose: the hosts and candidates as they stand now.

    def _catalog_is_current(self, admission: _Admission, host: HostInfo) -> bool:
        autoload_models = router_autoload_models(host)
        return (
            not autoload_models
            or admission.observations.get(host.host_id) is host.router_inventory_epoch
        )

    def _lease_eligible_hosts(self, admission: _Admission) -> list[HostInfo]:
        at = self._lease_now()
        token = admission.token
        live = self._lease_book.require(token, at) if token else None
        return [
            host
            for host in self._registry.hosts()
            if (
                host.host_id == live.host_id
                if live
                else not self._lease_book.is_held(host.host_id, at)
            )
        ]

    def _current_matching_hosts(self, admission: _Admission) -> list[HostInfo]:
        model = admission.request.model

        def matches(host: HostInfo) -> bool:
            if is_client_host(host):
                return self._model_placement.serves(host, model)
            if host.capabilities.allowed_models is not None:
                return model in host.capabilities.allowed_models
            return admission.known_model_hosts.get(
                host.host_id
            ) is host and self._catalog_is_current(admission, host)

        return [host for host in self._lease_eligible_hosts(admission) if matches(host)]

    def _current_candidates(self, admission: _Admission) -> list[RoutingCandidate]:
        lost_node = admission.lost_node
        found = self._chat_nodes.eligible_candidates(
            self._current_matching_hosts(admission),
            self._health_now(),
            model=admission.request.model,
            retry_host=lost_node,
        )
        # The second send goes to another node when one can take it, else back to the same.
        others = [c for c in found if c.backend.backend_id != lost_node]
        return others or found

    def _queued_host_ids(self, admission: _Admission) -> set[str]:
        try:
            return {
                candidate.backend.backend_id for candidate in self._current_candidates(admission)
            }
        except (LeaseEndedError, LeaseNotHeldError):
            return set()

    async def _choose(self, call: ChatCall, admission: _Admission) -> tuple[str, HostInfo]:
        """Reserve a slot on the node the chat goes to, waiting in the queue when it must."""
        request = call.request
        lost_node = admission.lost_node
        candidates = self._current_candidates(admission)
        if lost_node is not None and (not candidates or admission.cold_budget is not None):
            # A second send never waits for a model switch or a free node; the caller gets
            # the first failure instead.
            raise NoAvailableBackendError("no node can take the second send")
        if not candidates or admission.cold_budget is not None:
            return await self._wait_for_node(call, admission)
        decision = self._router.select_backend(
            request,
            candidates,
            session_id=call.session_id,
            rebind_sticky_from=lost_node,
            canonical_model=self._client_nodes.canonical_model(request.model),
        )
        reserved_host = self._registry.get(decision.backend_id)
        self._slots.reserve(reserved_host, request.model)
        return decision.backend_id, reserved_host

    async def _wait_for_node(self, call: ChatCall, admission: _Admission) -> tuple[str, HostInfo]:
        """Queue the chat until a node can take it, its automatic switch is done, or its time
        runs out."""
        request = call.request
        cold_budget = admission.cold_budget
        check_now = self._health_now()
        matching_now = self._current_matching_hosts(admission)
        healthy_matching = [
            host
            for host in matching_now
            if self._health_monitor.is_healthy(host.host_id, check_now)
            and self._model_discovery.may_admit(host, request.model, check_now)
        ]
        if (
            cold_budget is None
            and healthy_matching
            and all(
                self._router_model_catalog.is_loading(host, request.model)
                for host in healthy_matching
            )
        ):
            raise ModelLoadingError(f"model {request.model!r} is currently loading; retry shortly")
        queue_request_id = uuid.uuid4().hex
        queue_session_id = call.session_id or queue_request_id
        deadline = time.monotonic() + (
            cold_budget if cold_budget is not None else self._settings.wait_timeout_s
        )
        self._scheduling_queue.enqueue(
            queue_request_id,
            session_id=queue_session_id,
            priority=0,
            at=admission.now,
            eligible_host_ids=lambda: self._queued_host_ids(admission),
            model=request.model,
        )
        discovery_tasks: dict[str, tuple[HostInfo, asyncio.Task[tuple[list[HostInfo], bool]]]] = {}
        decision = None
        reserved_host = None
        attempted: set[str] = set()
        candidates: list[RoutingCandidate] = []
        try:
            while (remaining := deadline - time.monotonic()) > 0:
                if cold_budget is not None and all(
                    self._offline_and_unverified(admission, host)
                    for host in self._current_matching_hosts(admission)
                ):
                    self._model_placement.start_switch(request.model, attempted)
                self._model_placement.maybe_scale_out(request.model)
                await wait_for_change(
                    (self._registry.changes, self._scheduling_queue.changes),
                    timeout=min(self._settings.poll_interval_s, remaining),
                )
                self._take_finished_discoveries(admission, discovery_tasks)
                self._start_discoveries(admission, discovery_tasks)
                candidates = self._current_candidates(admission)
                if (
                    time.monotonic() <= deadline
                    and candidates
                    and self._scheduling_queue.dispatch(
                        self._registry,
                        datetime.now(UTC),
                        available_host_ids={c.backend.backend_id for c in candidates},
                        request_id=queue_request_id,
                        model=request.model,
                    )
                    == queue_request_id
                ):
                    break
            else:
                timeout_now = self._health_now()
                if cold_budget is not None or self._model_discovery.any_loading_router_host(
                    self._lease_eligible_hosts(admission), request.model, timeout_now
                ):
                    raise ModelLoadingError(
                        f"model {request.model!r} is currently loading; retry shortly"
                    )
                if admission.failover_in_play:
                    self._events.publish(FailoverSettled(succeeded=False, at=timeout_now))
                raise NoAvailableBackendError(
                    "no host became available before the dispatch timeout"
                )
            decision = self._router.select_backend(
                request,
                candidates,
                session_id=call.session_id,
                canonical_model=self._client_nodes.canonical_model(request.model),
            )
            reserved_host = self._registry.get(decision.backend_id)
            self._slots.reserve(reserved_host, request.model)
            admission.observations[decision.backend_id] = reserved_host.router_inventory_epoch
        finally:
            for _, task in discovery_tasks.values():
                task.cancel()
            self._scheduling_queue.cancel(queue_request_id, session_id=queue_session_id, priority=0)
            try:
                await asyncio.gather(
                    *(task for _, task in discovery_tasks.values()), return_exceptions=True
                )
            except BaseException:
                if decision is not None and reserved_host is not None:
                    self._slots.release(reserved_host, request.model)
                raise
        assert reserved_host is not None
        try:
            self._revalidate(admission, decision.backend_id, reserved_host)
        except BaseException:
            self._slots.release(reserved_host, request.model)
            raise
        return decision.backend_id, reserved_host

    def _take_finished_discoveries(
        self,
        admission: _Admission,
        discovery_tasks: dict[str, tuple[HostInfo, asyncio.Task[tuple[list[HostInfo], bool]]]],
    ) -> None:
        for host_id, (probed_host, task) in list(discovery_tasks.items()):
            if task.done():
                refreshed_hosts, _ = task.result()
                if not refreshed_hosts and router_autoload_models(probed_host):
                    admission.probed_hosts.pop(host_id, None)
                else:
                    admission.probed_hosts[host_id] = probed_host
                admission.known_model_hosts.pop(host_id, None)
                admission.known_model_hosts.update({host.host_id: host for host in refreshed_hosts})
                del discovery_tasks[host_id]

    def _start_discoveries(
        self,
        admission: _Admission,
        discovery_tasks: dict[str, tuple[HostInfo, asyncio.Task[tuple[list[HostInfo], bool]]]],
    ) -> None:
        """Read again each static host whose inventory a waiting chat has not seen current."""
        model = admission.request.model
        for host in self._registry.hosts():
            if (
                not is_client_host(host)
                and host.capabilities.allowed_models is None
                and (
                    admission.probed_hosts.get(host.host_id) is not host
                    or not self._catalog_is_current(admission, host)
                    or self._model_discovery.other_autoload_model_is_loading(host, model)
                )
                and host.host_id not in discovery_tasks
                and not self._model_discovery.router_has_conflicting_work(host, model)
            ):
                admission.known_model_hosts.pop(host.host_id, None)
                discovery_tasks[host.host_id] = (
                    host,
                    asyncio.create_task(
                        self._model_discovery.capable_hosts(
                            model,
                            hosts=[host],
                            observations=admission.observations,
                            cached_inventory=True,
                            unverified=admission.unverified,
                        )
                    ),
                )

    def _revalidate(self, admission: _Admission, node_id: str, reserved_host: HostInfo) -> None:
        """Refuse a node the queue gave the chat when it changed while the chat waited."""
        model = admission.request.model
        token = admission.token
        current = next((h for h in self._registry.hosts() if h.host_id == node_id), None)
        at = self._lease_now()
        live = self._lease_book.require(token, at) if token else None
        revalidate_now = self._health_now()
        if (
            current is not reserved_host
            or not self._health_monitor.is_healthy(node_id, revalidate_now)
            or not self._model_discovery.may_admit(current, model, revalidate_now)
            or self._router_model_catalog.is_loading(current, model)
            or not self._catalog_is_current(admission, current)
            or self._model_discovery.router_swap_blocks(current, model)
            or (is_client_host(current) and not self._model_placement.serves(current, model))
            or (live is not None and live.host_id != node_id)
            or (live is None and self._lease_book.is_held(node_id, at))
        ):
            raise NoAvailableBackendError("reserved host changed before dispatch")

    # Send: the reserved node takes the chat.

    def _start_send(
        self,
        call: ChatCall,
        admission: _Admission,
        node_id: str,
        reserved_host: HostInfo,
        activity: _ActivityNode,
        first: _FirstSend,
    ) -> _Send:
        request = call.request
        lost_node = admission.lost_node
        try:
            backend = self._chat_nodes.chat_backend(reserved_host)
        except NodeUnroutableError as exc:
            self._slots.release(reserved_host, request.model)
            raise NoAvailableBackendError("the reserved node has no route left") from exc
        client_state = self._client_nodes.get(node_id)
        backend_model = (
            client_state.automatic.entry.id
            if client_state is not None and client_state.automatic is not None
            else None
        )
        activity.node = node_id
        if first.error is not None:
            self._events.publish(ChatLost(node_id=lost_node or "", reason=first.reason))
            api_logger.warning(
                "request_id=%s node=%s model=%s chat lost before any output (%s); "
                "sending it once more to node=%s",
                call.request_id,
                lost_node,
                request.model,
                first.reason,
                node_id,
            )
        is_router_host = reserved_host.capabilities.swap_mode == "router"
        # Read from the host this chat reserved, so a node removed while it runs still counts.
        resendable = is_client_host(reserved_host) and not is_router_host
        activity.resendable = resendable
        silence = self._chat_nodes.silence_check(reserved_host) if resendable else None
        leave_book = self._chat_nodes.note_sent(node_id) if resendable else (lambda: None)

        if is_router_host and not self._health.of(reserved_host).claim_model_trial(
            node_id, request.model, self._health_now()
        ):
            self._slots.release(reserved_host, request.model)
            raise NoAvailableBackendError("no healthy backend available for model trial")
        send_id = uuid.uuid4().hex
        self._events.publish(
            ChatSent(
                send_id=send_id,
                at=datetime.now(UTC),
                node_id=node_id,
                model=request.model,
                client=call.client_label,
                origin=call.origin,
                task=call.task,
            )
        )

        def _slot_given_back() -> None:
            leave_book()
            self._events.publish(ChatSendEnded(send_id=send_id, at=datetime.now(UTC)))

        return _Send(
            call=call,
            node_id=node_id,
            host=reserved_host,
            backend=backend,
            backend_model=backend_model,
            is_router_host=is_router_host,
            resendable=resendable,
            silence=silence,
            on_slot_released=_slot_given_back,
            failover_in_play=admission.failover_in_play,
            lost_node=lost_node,
        )

    def _record_failover_failure(self, send: _Send, first: _FirstSend, exc: BaseException) -> None:
        if not send.failover_in_play:
            return
        if send.resendable and send.lost_node is None and resend_reason(exc) is not None:
            first.held_failover.append(False)
        else:
            self._events.publish(FailoverSettled(succeeded=False, at=datetime.now(UTC)))

    async def _stream(
        self,
        send: _Send,
        record_activity: Callable[[ChatEndStatus], None],
        first: _FirstSend,
    ) -> ChatOutcome:
        request = send.call.request
        node_id = send.node_id
        reserved_host = send.host
        is_router_host = send.is_router_host
        silence = send.silence

        def _release_stream_slot() -> None:
            self._slots.release(reserved_host, request.model)
            send.on_slot_released()
            record_activity("failed")

        chunks = SlotStream(
            stream_chunks(
                send.backend,
                request,
                self._events,
                lambda: self._health.of(reserved_host),
                node_id,
                router_mode=is_router_host,
                backend_model=send.backend_model,
                health_clock=self._health_now,
                on_activity_finish=record_activity,
                request_id=send.call.request_id,
            ),
            _release_stream_slot,
        )
        # Read the backend status or first chunk before any response headers.
        try:
            if silence is None:
                await chunks.prefetch()
            else:
                await watch_for_lost_chat(chunks.prefetch(), silence)
        except BaseException as exc:
            await chunks.aclose()
            if is_router_host:
                self._health.of(reserved_host).release_model_trial(node_id, request.model)
            if silence is not None and isinstance(exc, BackendDeliveryUncertainError):
                self._health.of(reserved_host).record_probe(
                    node_id, healthy=False, at=self._health_now()
                )
                self._record_failover_failure(send, first, exc)
            raise
        pending = chunks.pending_error()
        if isinstance(pending, BackendError):
            rejection = request_rejection(pending)
            if rejection is not None:
                chunks.discard_pending_error()
                await chunks.aclose()
                status_code, error_message, code = rejection
                log_backend_request_rejection(
                    send.call.request_id,
                    node_id,
                    request.model,
                    code,
                )
                return RejectedChat(status_code, error_message, code)
            if not is_router_host:
                # Headers are not sent yet, so the caller gets the error instead of a
                # 200 whose stream ends with no bytes, which OpenAI clients read as an
                # empty success; a client node's chat can still be sent once more.
                chunks.discard_pending_error()
                await chunks.aclose()
                self._health.of(reserved_host).record_probe(
                    node_id, healthy=False, at=self._health_now()
                )
                self._record_failover_failure(send, first, pending)
                raise pending
            if is_router_host:
                chunks.discard_pending_error()
                await chunks.aclose()
                if is_loading_response_error(pending):
                    self._health.of(reserved_host).release_model_trial(node_id, request.model)
                    raise ModelLoadingError(
                        f"model {request.model!r} is currently loading; retry shortly"
                    ) from pending
                if isinstance(pending, BackendConnectionError):
                    if self._health.of(reserved_host).has_model_trial(node_id, request.model):
                        self._health.of(reserved_host).record_model_probe(
                            node_id,
                            request.model,
                            healthy=False,
                            at=self._health_now(),
                        )
                    else:
                        self._health.of(reserved_host).release_model_trial(node_id, request.model)
                if send.failover_in_play:
                    self._events.publish(FailoverSettled(succeeded=False, at=datetime.now(UTC)))
                raise pending
        elif pending is not None and is_router_host:
            chunks.discard_pending_error()
            await chunks.aclose()
            self._health.of(reserved_host).release_model_trial(node_id, request.model)
            raise pending
        if send.failover_in_play:
            self._events.publish(FailoverSettled(succeeded=True, at=datetime.now(UTC)))
        return StreamedChat(node_id, chunks)

    async def _complete(
        self,
        send: _Send,
        record_activity: Callable[[ChatEndStatus], None],
        first: _FirstSend,
    ) -> ChatOutcome:
        request = send.call.request
        node_id = send.node_id
        reserved_host = send.host
        is_router_host = send.is_router_host
        backend = send.backend
        backend_model = send.backend_model
        backend_call_start = time.perf_counter()
        try:
            try:
                backend_request = (
                    request
                    if backend_model is None
                    else request.model_copy(update={"model": backend_model})
                )
                if send.silence is None:
                    result = await backend.complete(backend_request)
                else:
                    # The adapter's own complete() hides the first chunk; collecting the
                    # stream here shows when the first visible output arrives, which ends
                    # the check because a chat with output is never sent again.
                    output_seen = asyncio.Event()
                    result = await watch_for_lost_chat(
                        collect_completion(
                            noting_first_output(backend.stream(backend_request), output_seen),
                            model=backend_request.model,
                            backend_id=node_id,
                            logger=api_logger,
                        ),
                        send.silence,
                        output_seen,
                    )
            except BackendError as exc:
                if is_router_host and is_loading_response_error(exc):
                    self._health.of(reserved_host).release_model_trial(node_id, request.model)
                    raise ModelLoadingError(
                        f"model {request.model!r} is currently loading; retry shortly"
                    ) from exc
                self._record_failover_failure(send, first, exc)
                rejection = request_rejection(exc)
                if rejection is not None:
                    if is_router_host:
                        self._health.of(reserved_host).release_model_trial(node_id, request.model)
                elif is_router_host and (
                    not isinstance(exc, BackendConnectionError)
                    or self._health.of(reserved_host).has_model_trial(node_id, request.model)
                ):
                    self._health.of(reserved_host).record_model_probe(
                        node_id, request.model, healthy=False, at=self._health_now()
                    )
                else:
                    if is_router_host:
                        self._health.of(reserved_host).release_model_trial(node_id, request.model)
                    self._health.of(reserved_host).record_probe(
                        node_id, healthy=False, at=self._health_now()
                    )
                if rejection is not None:
                    status_code, error_message, code = rejection
                    log_backend_request_rejection(
                        send.call.request_id,
                        node_id,
                        request.model,
                        code,
                    )
                    record_activity("failed")
                    return RejectedChat(status_code, error_message, code)
                raise
            finally:
                self._slots.release(reserved_host, request.model)
                send.on_slot_released()
            backend_call_latency_ms = (time.perf_counter() - backend_call_start) * 1000

            if send.failover_in_play:
                self._events.publish(FailoverSettled(succeeded=True, at=datetime.now(UTC)))
            log_completion_usage(
                send.call.request_id,
                node_id,
                request.model,
                result.prompt_tokens,
                result.completion_tokens,
                result.cached_tokens,
            )
            is_healthy_completion = completion_is_healthy(
                bool(result.content and result.content.strip()),
                bool(result.tool_calls),
                result.finish_reason,
            )
            self._events.publish(
                ChatCompleted(
                    node_id=node_id,
                    model=request.model,
                    at=datetime.now(UTC),
                    latency_ms=backend_call_latency_ms,
                    healthy=is_healthy_completion,
                    usage=TokenUsage(
                        prompt_tokens=result.prompt_tokens,
                        completion_tokens=result.completion_tokens,
                        cached_tokens=result.cached_tokens,
                    ),
                )
            )
            if is_router_host:
                self._health.of(reserved_host).record_model_probe(
                    node_id,
                    request.model,
                    healthy=is_healthy_completion,
                    at=self._health_now(),
                )
            else:
                self._health.of(reserved_host).record_probe(
                    node_id, healthy=is_healthy_completion, at=self._health_now()
                )

            record_activity("completed" if is_healthy_completion else "failed")
            message: dict[str, object] = {"role": "assistant", "content": result.content}
            if result.tool_calls:
                message["tool_calls"] = result.tool_calls
            if result.reasoning_content:
                message["reasoning_content"] = result.reasoning_content
            usage_payload: dict[str, object] = {
                "prompt_tokens": result.prompt_tokens,
                "completion_tokens": result.completion_tokens,
                "total_tokens": result.prompt_tokens + result.completion_tokens,
            }
            return CompletedChat(
                node_id,
                {
                    "id": f"chatcmpl-{uuid.uuid4().hex}",
                    "object": "chat.completion",
                    "created": int(time.time()),
                    "model": request.model if backend_model is not None else result.model,
                    "choices": [
                        {
                            "index": 0,
                            "message": message,
                            "finish_reason": result.finish_reason,
                        }
                    ],
                    "usage": usage_payload,
                },
            )
        finally:
            if is_router_host and self._health.of(reserved_host).has_model_trial(
                node_id, request.model
            ):
                self._health.of(reserved_host).release_model_trial(node_id, request.model)
