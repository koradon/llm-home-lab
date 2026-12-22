"""One probe round of every node: its health, routes, router models and external load
(ADR 0006, ADR 0032)."""

import asyncio
import logging
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from typing import Literal

from llm_home_lab.backends.base import (
    BackendError,
    BackendResponse,
    ChatBackend,
    NodeUnroutableError,
    RouterModelState,
    is_loading_response_error,
)
from llm_home_lab.backends.client import NodeAuthenticationError
from llm_home_lab.backends.pool import BackendPool
from llm_home_lab.chat.models import ChatCompletionRequest, Message
from llm_home_lab.fleet.client_nodes import is_client_host
from llm_home_lab.fleet.client_sync import ClientNodeSync, answers_as_node
from llm_home_lab.fleet.fleet import Fleet
from llm_home_lab.fleet.model_slots import ModelSlots
from llm_home_lab.fleet.node_caches import NodeCaches
from llm_home_lab.fleet.ports import NodeStatusSource, RouterModelStateSource
from llm_home_lab.health.monitor import HealthMonitor
from llm_home_lab.health.registration_health import RegistrationHealth
from llm_home_lab.leases.book import NodeLeaseBook
from llm_home_lab.observability.alerts import AlertEvaluator
from llm_home_lab.observability.metrics import MetricsRegistry
from llm_home_lab.placement.model_discovery import (
    ModelDiscovery,
    inventory_readers,
    router_autoload_models,
)
from llm_home_lab.placement.router_model import RouterModelStatus
from llm_home_lab.placement.router_model_catalog import RouterModelCatalog, servable_models
from llm_home_lab.registry.external_load import ExternalLoadBook, ExternalLoadStatus, LoadProbe
from llm_home_lab.registry.models import HostInfo
from llm_home_lab.registry.route import ProbeOutcome
from llm_home_lab.scheduling.queue import SchedulingQueue

health_logger = logging.getLogger("llm_home_lab.health")


def is_healthy_probe_completion(result: BackendResponse) -> bool:
    saw_content = bool(result.content and result.content.strip())
    if result.finish_reason == "stop":
        return saw_content
    if result.finish_reason == "length":
        return saw_content or result.completion_tokens > 0
    return False


class FleetProbe:
    def __init__(
        self,
        *,
        registry: Fleet,
        backend_pool: BackendPool,
        health_monitor: HealthMonitor,
        health: RegistrationHealth,
        lease_book: NodeLeaseBook,
        router_model_catalog: RouterModelCatalog,
        external_loads: ExternalLoadBook,
        external_load_probe: LoadProbe,
        client_sync: ClientNodeSync,
        model_discovery: ModelDiscovery,
        slots: ModelSlots,
        caches: NodeCaches,
        alert_evaluator: AlertEvaluator,
        metrics_registry: MetricsRegistry,
        scheduling_queue: SchedulingQueue,
        health_now: Callable[[], datetime],
        lease_now: Callable[[], datetime],
    ) -> None:
        self._registry = registry
        self._backend_pool = backend_pool
        self._health_monitor = health_monitor
        self._health = health
        self._lease_book = lease_book
        self._router_model_catalog = router_model_catalog
        self._external_loads = external_loads
        self._external_load_probe = external_load_probe
        self._client_sync = client_sync
        self._model_discovery = model_discovery
        self._slots = slots
        self._caches = caches
        self._alert_evaluator = alert_evaluator
        self._metrics_registry = metrics_registry
        self._scheduling_queue = scheduling_queue
        self._health_now = health_now
        self._lease_now = lease_now

    async def _probe_unhealthy_router_models(
        self,
        host: HostInfo,
        backend: ChatBackend,
        states: Sequence[RouterModelState],
        epoch: object,
    ) -> None:
        registry = self._registry
        backend_pool = self._backend_pool
        lease_book = self._lease_book
        if not callable(getattr(backend, "complete", None)):
            return
        probe_timeout = getattr(backend, "health_timeout", 10.0)
        for entry in states:
            if entry.failed or entry.state != RouterModelStatus.LOADED:
                continue
            current = next((h for h in registry.hosts() if h.host_id == host.host_id), None)
            if (
                current is None
                or current is not host
                or current.router_inventory_epoch is not epoch
                or current.capabilities.swap_mode != "router"
                or backend_pool.current_backend(host.host_id) is not backend
            ):
                return
            allowed = current.capabilities.allowed_models
            if allowed is not None and entry.id not in allowed:
                continue
            if lease_book.is_held(host.host_id, self._lease_now()):
                return
            probe_now = self._health_now()
            if not self._health_monitor.is_healthy(host.host_id, probe_now):
                return
            if not current.has_free_slot(entry.id):
                continue

            trial_owned = False
            reserved_host: HostInfo | None = None
            try:
                if not self._health.of(host).claim_unhealthy_model_trial(
                    host.host_id, entry.id, probe_now
                ):
                    continue
                trial_owned = True

                live = next((h for h in registry.hosts() if h.host_id == host.host_id), None)
                if (
                    live is None
                    or live is not current
                    or self._model_discovery.router_swap_blocks(live, entry.id)
                    or live.capabilities.swap_mode != "router"
                    or backend_pool.current_backend(host.host_id) is not backend
                    or lease_book.is_held(host.host_id, self._lease_now())
                ):
                    continue
                try:
                    self._slots.reserve(live, entry.id)
                except KeyError:
                    continue
                reserved_host = registry.get(host.host_id)
                if reserved_host is not current:
                    return

                probe_request = ChatCompletionRequest(
                    model=entry.id,
                    messages=[Message(role="user", content="hi")],
                    max_tokens=1,
                )
                probe_outcome: str | None = None
                try:
                    result = await asyncio.wait_for(
                        backend.complete(probe_request), timeout=probe_timeout
                    )
                except BackendError as exc:
                    probe_outcome = "loading" if is_loading_response_error(exc) else "failure"
                except TimeoutError:
                    probe_outcome = "failure"
                except Exception:
                    probe_outcome = "failure"
                else:
                    probe_outcome = "success" if is_healthy_probe_completion(result) else "failure"

                after = next((h for h in registry.hosts() if h.host_id == host.host_id), None)
                if (
                    after is None
                    or after is not reserved_host
                    or after.capabilities.swap_mode != "router"
                    or backend_pool.current_backend(host.host_id) is not backend
                    or lease_book.is_held(host.host_id, self._lease_now())
                ):
                    self._health.of(host).release_model_trial(host.host_id, entry.id)
                    trial_owned = False
                    return

                if probe_outcome == "loading":
                    self._health.of(host).release_model_trial(host.host_id, entry.id)
                else:
                    self._health.of(host).record_model_probe(
                        host.host_id,
                        entry.id,
                        healthy=probe_outcome == "success",
                        at=self._health_now(),
                    )
                trial_owned = False
            finally:
                if reserved_host is not None:
                    self._slots.release(reserved_host, entry.id)
                if trial_owned:
                    self._health.of(host).release_model_trial(host.host_id, entry.id)

    async def _check_route_leg(self, host: HostInfo, backend: ChatBackend) -> ProbeOutcome:
        try:
            if isinstance(backend, NodeStatusSource):
                snapshot = await backend.get_capabilities()
                if snapshot is None:
                    return "down"
                return "up" if answers_as_node(host, snapshot) else "wrong_node"
            health = await backend.check_health()
        except NodeAuthenticationError:
            return "auth_refused"
        except BackendError:
            return "down"
        return "up" if health.healthy else "down"

    async def _probe_node_routes(self, host: HostInfo) -> None:
        """Check each address of a node, so the route can fall back and come back.

        A node with one trusted address has nothing to decide; one without a target is probed
        so it can be trusted again once it answers correctly.
        """
        route = self._backend_pool.route_for(host.host_id, host.capabilities)
        if not route.needs_probe():
            return
        legs = route.probe_targets()

        async def probe_leg(kind: Literal["lan", "tailscale"]) -> None:
            ticket = route.begin_probe(kind)
            if ticket is None:
                return
            backend = self._backend_pool.get(host.host_id, host.capabilities, ticket.url)
            outcome = await self._check_route_leg(host, backend)
            if not route.finish_probe(ticket, outcome):
                health_logger.debug(
                    "ignored stale %s route probe %d for %s", kind, ticket.number, host.host_id
                )

        await asyncio.gather(*(probe_leg(leg.kind) for leg in legs))

    def _record_unavailable(self, host_id: str, now: datetime) -> None:
        self._external_loads.record(
            host_id,
            ExternalLoadStatus(available=False, status=None, queued=None, checked_at=now),
        )

    async def probe_host(self, host: HostInfo) -> dict[str, object]:
        """Probe one node and record what it showed; the answer is its health report."""
        if not host.capabilities.enabled:
            return {"id": host.host_id, "healthy": False, "detail": "node disabled"}
        await self._probe_node_routes(host)
        if is_client_host(host):
            return await self._client_sync.sync(host)
        try:
            backend, route_target = self._backend_pool.backend_and_target(
                host.host_id, host.capabilities
            )
        except NodeUnroutableError as exc:
            now = self._health_now()
            self._health.of(host).record_probe(host.host_id, False, now)
            self._record_unavailable(host.host_id, now)
            return {"id": host.host_id, "healthy": False, "detail": str(exc)}
        health = await backend.check_health()
        now = self._health_now()
        self._health.of(host).record_probe(host.host_id, health.healthy, now)
        external_loads = self._external_loads
        router_model_catalog = self._router_model_catalog
        if host.capabilities.swap_mode == "router":
            state_source = backend if isinstance(backend, RouterModelStateSource) else None
            epoch = (
                object()
                if router_autoload_models(host).intersection(host.in_flight_by_model)
                else host.router_inventory_epoch
            )
            states = await state_source.list_model_states() if state_source is not None else None
            if host.router_inventory_epoch is epoch:
                router_model_catalog.sync(host.host_id, states)
            if state_source is not None and host.capabilities.allowed_models is None:
                router_model_catalog.remember_inventory(
                    host, None if states is None else servable_models(states)
                )
            slot_models: list[str] = []
            if states is not None:
                slot_models = [
                    entry.id for entry in states if entry.state == RouterModelStatus.LOADED
                ]
                if not slot_models:
                    slot_models = [
                        entry.id for entry in states if entry.state == RouterModelStatus.SLEEPING
                    ]
            probe_models_fn = getattr(self._external_load_probe, "probe_models", None)
            if probe_models_fn is not None:
                external_loads.record(
                    host.host_id,
                    await probe_models_fn(host.host_id, route_target.url, slot_models, now),
                )
            else:
                self._record_unavailable(host.host_id, now)
            if (
                health.healthy
                and self._health_monitor.is_healthy(host.host_id, now)
                and states is not None
            ):
                await self._probe_unhealthy_router_models(host, backend, states, epoch)
        else:
            router_model_catalog.forget_router_models(host.host_id)
            external_loads.record(
                host.host_id,
                await self._external_load_probe.probe(host.host_id, route_target.url, now),
            )
            if (
                health.healthy
                and host.capabilities.allowed_models is None
                and inventory_readers(host, backend) != (None, None)
            ):
                # Not awaited: /health/ready answers on health alone, and a host whose inventory
                # stalls must not hold the poll tick of every other host.
                self._model_discovery.refresh_inventory(host, backend)
        return {"id": host.host_id, "healthy": health.healthy, "detail": health.detail}

    async def probe_all(self) -> list[dict[str, object]]:
        """Probe every registered host once, recording results into health_monitor and
        external_load_probe. Shared by the background poll loop (continuous) and /health/ready
        (on demand, only while the poller has no complete round to serve) so health state never
        depends on which of the two — or whether either — happens to run (see
        docs/adr/0006-background-health-poller.md and
        docs/adr/0032-guard-metrics-and-serve-readiness-from-the-poller.md).

        Hosts are probed concurrently, not sequentially: each backend's check_health() is
        already individually bounded (see health_timeout in llamaserver.py/lmstudio.py), but
        one dead-on-arrival host still shouldn't delay every other host's probe behind it —
        with N unreachable hosts, a sequential loop pays N times the per-host timeout instead
        of paying it once.
        """
        self._caches.prune()
        reports = list(
            await asyncio.gather(*(self.probe_host(host) for host in self._registry.hosts()))
        )
        alert_now = datetime.now(UTC)
        self._alert_evaluator.evaluate(
            self._metrics_registry.snapshot(alert_now, self._registry, self._scheduling_queue),
            alert_now,
        )
        return reports
