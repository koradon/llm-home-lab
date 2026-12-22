"""The nodes a chat may go to now, and how a chat reaches the node it reserved."""

import logging
from collections.abc import Awaitable, Callable
from datetime import datetime

from llm_home_lab.backends.base import BackendError, ChatBackend
from llm_home_lab.backends.client import ClientStatusSnapshot
from llm_home_lab.backends.pool import BackendPool
from llm_home_lab.backends.route_fallback import RouteFallbackBackend
from llm_home_lab.dispatch.silence_check import NodeChatBook, SilenceCheck, StatusReadSkipped
from llm_home_lab.fleet.client_nodes import is_client_host
from llm_home_lab.health.monitor import HealthMonitor
from llm_home_lab.placement.model_discovery import ModelDiscovery
from llm_home_lab.placement.model_placement import ModelPlacement
from llm_home_lab.placement.router_model_catalog import RouterModelCatalog
from llm_home_lab.registry.models import HostInfo, HostNotRegisteredError
from llm_home_lab.registry.registry import HostRegistry
from llm_home_lab.routing.models import RoutingCandidate

# The gateway's log setup sends the "llm_home_lab.api" logger to its own handler at INFO, so the
# route fallback line keeps that name after leaving the HTTP layer.
api_logger = logging.getLogger("llm_home_lab.api")


class ChatNodes:
    def __init__(
        self,
        *,
        registry: HostRegistry,
        backend_pool: BackendPool,
        health_monitor: HealthMonitor,
        router_model_catalog: RouterModelCatalog,
        model_placement: ModelPlacement,
        model_discovery: ModelDiscovery,
        node_chats: NodeChatBook,
        silence_clock: Callable[[], float],
        silence_sleep: Callable[[float], Awaitable[None]],
    ) -> None:
        self._registry = registry
        self._backend_pool = backend_pool
        self._health_monitor = health_monitor
        self._router_model_catalog = router_model_catalog
        self._model_placement = model_placement
        self._model_discovery = model_discovery
        self._node_chats = node_chats
        self._silence_clock = silence_clock
        self._silence_sleep = silence_sleep

    def note_sent(self, node_id: str) -> Callable[[], None]:
        """Count a chat as sent to the node until the returned call takes it back; the node's
        silence check expects its status to show every chat counted here."""
        return self._node_chats.enter(node_id)

    def eligible_candidates(
        self,
        hosts: list[HostInfo],
        at: datetime,
        model: str | None = None,
        *,
        retry_host: str | None = None,
    ) -> list[RoutingCandidate]:
        backend_pool = self._backend_pool
        candidates = []
        for host in hosts:
            if not backend_pool.routable(host.host_id, host.capabilities):
                continue
            # A node that just lost this chat was healthy when the chat went to it. Its own
            # failure may have tripped the monitor, which must not leave a single-node fleet
            # with nowhere to send the second try.
            if host.host_id != retry_host and not self._health_monitor.is_healthy(host.host_id, at):
                continue
            if not self._model_discovery.may_admit(host, model, at):
                continue
            if (
                model is not None
                and is_client_host(host)
                and not self._model_placement.serves(host, model)
            ):
                continue
            if model is not None and self._router_model_catalog.is_loading(host, model):
                continue
            if model is not None and self._model_discovery.router_swap_blocks(host, model):
                continue
            effective_max = host.effective_max_concurrent_requests(model)
            if host.in_flight >= effective_max:
                continue
            # No real latency measurement yet (see routing spec's Open Questions), so use
            # each host's current load relative to its own capacity as a least-connections
            # proxy — otherwise every request ties and falls back to alphabetical backend_id,
            # filling one host before ever trying the others.
            load_ratio = host.in_flight / effective_max
            candidates.append(
                RoutingCandidate(
                    backend=backend_pool.backend_for(host.host_id, host.capabilities),
                    latency_ms=load_ratio,
                    context_window=host.effective_context_window(model),
                )
            )
        return candidates

    def chat_backend(self, host: HostInfo) -> ChatBackend:
        """The backend one chat uses from start to end, with its one LAN-to-Tailscale fallback.

        The route is read once here: a route change after this point never moves a chat that
        has started. The fallback runs only for a failure proving no byte was sent.
        """
        backend_pool = self._backend_pool
        capabilities = host.capabilities
        backend, target = backend_pool.backend_and_target(host.host_id, capabilities)
        route = backend_pool.route_for(host.host_id, capabilities)
        if target.kind != "lan" or route.endpoint("tailscale") is None:
            return backend_pool.for_chat(backend)

        def fall_back(exc: BackendError) -> ChatBackend | None:
            api_logger.warning(
                "node=%s route=lan unreachable before sending (%s); using tailscale for this chat",
                host.host_id,
                exc,
            )
            after = route.report_fault("lan", target.url)
            if after is None or after.kind != "tailscale":
                return None
            return backend_pool.for_chat(backend_pool.get(host.host_id, capabilities, after.url))

        return RouteFallbackBackend(backend_pool.for_chat(backend), fall_back)

    def silence_check(self, host: HostInfo) -> SilenceCheck | None:
        """The check for a chat on this client node, or ``None`` when it has no status to read."""
        backend_pool = self._backend_pool
        registry = self._registry
        targets = backend_pool.route_for(host.host_id, host.capabilities).read_targets()
        if not targets or not hasattr(
            backend_pool.get(host.host_id, host.capabilities, targets[0].url), "get_status"
        ):
            return None

        async def read_status() -> ClientStatusSnapshot | None:
            # Every read starts from the registry's current record and the route as the health
            # poll last decided it, never from what this chat captured at dispatch, so an
            # address change is followed and an operator's edit is respected.
            try:
                current = registry.get(host.host_id)
            except HostNotRegisteredError:
                raise StatusReadSkipped from None
            if current.registration_id is not host.registration_id or (
                not current.capabilities.enabled
            ):
                # A removed, replaced or disabled node gets no traffic, so there is nothing
                # to read; the running chat is left to the read limit.
                raise StatusReadSkipped
            route = backend_pool.route(host.host_id)
            # No address left to try means every one failed: that is a miss, not a skip.
            targets = [] if route is None else route.read_targets()
            for target in targets:
                get_status = getattr(
                    backend_pool.get(host.host_id, current.capabilities, target.url),
                    "get_status",
                    None,
                )
                if get_status is None:
                    return None
                status: ClientStatusSnapshot | None = await get_status()
                if status is not None:
                    return status
            return None

        return SilenceCheck(
            node_id=host.host_id,
            book=self._node_chats,
            read_status=read_status,
            clock=self._silence_clock,
            sleep=self._silence_sleep,
        )
