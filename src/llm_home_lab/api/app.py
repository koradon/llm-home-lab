"""The gateway's composition root: it builds each context's services from the app's
dependencies and serves them through one router per context."""

import asyncio
import contextlib
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from datetime import UTC, datetime

from fastapi import FastAPI

from llm_home_lab.api.body_limit import (
    DEFAULT_MAX_REQUEST_BODY_BYTES,
    RequestBodyLimitMiddleware,
    check_max_body_bytes,
)
from llm_home_lab.api.errors import install_error_handlers
from llm_home_lab.api.lease_runtime import gateway_build
from llm_home_lab.api.lifetime import RequestLifetimeMiddleware
from llm_home_lab.api.middleware import LeasePathMiddleware, install_auth, install_request_log
from llm_home_lab.api.node_listing import NodeListing
from llm_home_lab.api.routers.chat import chat_router
from llm_home_lab.api.routers.leases import lease_router
from llm_home_lab.api.routers.nodes import node_router
from llm_home_lab.api.routers.observability import observability_router
from llm_home_lab.backends.base import ChatBackend
from llm_home_lab.backends.pool import BackendPool
from llm_home_lab.dispatch.chat_nodes import ChatNodes
from llm_home_lab.dispatch.dispatch_chat import DispatchChat, DispatchSettings
from llm_home_lab.dispatch.silence_check import NodeChatBook
from llm_home_lab.event_bus import EventBus
from llm_home_lab.fleet.client_nodes import ClientNodeDirectory
from llm_home_lab.fleet.client_sync import ClientNodeSync
from llm_home_lab.fleet.fleet import Fleet
from llm_home_lab.fleet.model_slots import ModelSlots
from llm_home_lab.fleet.node_caches import NodeCaches
from llm_home_lab.fleet.registration import NodeRegistration
from llm_home_lab.health.fleet_probe import FleetProbe
from llm_home_lab.health.monitor import HealthMonitor
from llm_home_lab.health.poller import HealthPoller
from llm_home_lab.health.registration_health import RegistrationHealth
from llm_home_lab.leases.book import NodeLeaseBook
from llm_home_lab.leases.models import LeaseSettings
from llm_home_lab.leases.node_leases import NodeLeases
from llm_home_lab.leases.vacate import NodeVacate
from llm_home_lab.observability.activity_log import ActivityLog
from llm_home_lab.observability.alerts import AlertEvaluator
from llm_home_lab.observability.completion_log import CompletionLog
from llm_home_lab.observability.metrics import MetricsRegistry
from llm_home_lab.observability.subscriptions import (
    subscribe_activity_log,
    subscribe_alerts,
    subscribe_audit,
    subscribe_completion_log,
    subscribe_metrics,
    subscribe_traffic_log,
)
from llm_home_lab.observability.traffic_log import TrafficLog
from llm_home_lab.placement.model_discovery import ModelDiscovery
from llm_home_lab.placement.model_placement import ModelPlacement, PlacementSettings
from llm_home_lab.placement.router_model_catalog import RouterModelCatalog
from llm_home_lab.registry.external_load import ExternalLoadBook, ExternalLoadProbe, LoadProbe
from llm_home_lab.registry.models import HostCapabilities
from llm_home_lab.routing.engine import RoutingEngine
from llm_home_lab.scheduling.queue import SchedulingQueue
from llm_home_lab.security.key_store import ApiKeyStore


def create_app(
    registry: Fleet,
    router: RoutingEngine,
    health_monitor: HealthMonitor,
    scheduling_queue: SchedulingQueue,
    backend_factories: Mapping[str, Callable[[HostCapabilities], ChatBackend]],
    metrics_registry: MetricsRegistry,
    alert_evaluator: AlertEvaluator,
    key_store: ApiKeyStore | None = None,
    auth_enabled: bool = True,
    dispatch_wait_timeout: float = 30.0,
    dispatch_poll_interval: float = 0.1,
    external_load_probe: LoadProbe | None = None,
    health_poll_interval: float | None = None,
    completion_log: CompletionLog | None = None,
    activity_log: ActivityLog | None = None,
    lease_book: NodeLeaseBook | None = None,
    lease_settings: LeaseSettings | None = None,
    lease_clock: Callable[[], datetime] | None = None,
    health_clock: Callable[[], datetime] | None = None,
    node_token: str | None = None,
    metrics_token: str | None = None,
    min_model_dwell_s: float = 30.0,
    model_idle_timeout_s: float = 60.0,
    min_default_model_nodes: int = 0,
    max_nodes_per_model: int | None = None,
    route_clock: Callable[[], float] | None = None,
    silence_clock: Callable[[], float] | None = None,
    silence_sleep: Callable[[float], Awaitable[None]] | None = None,
    model_inventory_ttl_s: float = 2.0,
    max_request_body_bytes: int = DEFAULT_MAX_REQUEST_BODY_BYTES,
    backend_pool: BackendPool | None = None,
    client_nodes: ClientNodeDirectory | None = None,
    router_model_catalog: RouterModelCatalog | None = None,
    events: EventBus | None = None,
) -> FastAPI:
    if auth_enabled and key_store is None:
        raise ValueError("key_store is required when auth_enabled is True")

    external_load_probe = external_load_probe or ExternalLoadProbe()
    completion_log = completion_log or CompletionLog()
    activity_log = activity_log or ActivityLog()
    lease_book = lease_book or NodeLeaseBook(lease_settings)
    # A caller's own bus lets it subscribe to what the contexts publish, beside observability.
    events = events or EventBus()
    subscribe_metrics(events, metrics_registry)
    subscribe_completion_log(events, completion_log)
    subscribe_activity_log(events, activity_log)
    traffic_log = TrafficLog()
    subscribe_traffic_log(events, traffic_log)
    subscribe_alerts(events, alert_evaluator, metrics_registry, registry, scheduling_queue)
    subscribe_audit(events)

    def _lease_now() -> datetime:
        if lease_clock is None:
            return datetime.now(UTC)
        return lease_clock()

    def _health_now() -> datetime:
        if health_clock is None:
            return datetime.now(UTC)
        return health_clock()

    backend_pool = backend_pool or BackendPool(backend_factories, route_clock or time.monotonic)
    client_nodes = client_nodes or ClientNodeDirectory()
    router_model_catalog = router_model_catalog or RouterModelCatalog()
    external_loads = ExternalLoadBook()

    health = RegistrationHealth(registry, health_monitor)
    client_sync = ClientNodeSync(
        registry=registry,
        client_nodes=client_nodes,
        backend_pool=backend_pool,
        health=health,
        external_loads=external_loads,
        lease_book=lease_book,
        lease_now=_lease_now,
        health_now=_health_now,
    )
    client_reader = client_sync.reader()
    model_placement = ModelPlacement(
        registry=registry,
        client_nodes=client_nodes,
        backend_pool=backend_pool,
        health_monitor=health_monitor,
        lease_book=lease_book,
        scheduling_queue=scheduling_queue,
        reader=client_reader,
        settings=PlacementSettings(
            min_model_dwell_s=min_model_dwell_s,
            model_idle_timeout_s=model_idle_timeout_s,
            min_default_model_nodes=min_default_model_nodes,
            max_nodes_per_model=max_nodes_per_model,
            poll_interval_s=dispatch_poll_interval,
        ),
        events=events,
        lease_now=_lease_now,
        health_now=_health_now,
    )
    model_discovery = ModelDiscovery(
        registry=registry,
        client_nodes=client_nodes,
        backend_pool=backend_pool,
        router_model_catalog=router_model_catalog,
        health_monitor=health_monitor,
        model_placement=model_placement,
        reader=client_reader,
        health_now=_health_now,
        inventory_ttl_s=model_inventory_ttl_s,
    )
    slots = ModelSlots(registry, client_nodes)
    caches = NodeCaches(
        registry=registry,
        backend_pool=backend_pool,
        external_loads=external_loads,
        router_model_catalog=router_model_catalog,
        client_nodes=client_nodes,
    )
    fleet_probe = FleetProbe(
        registry=registry,
        backend_pool=backend_pool,
        health_monitor=health_monitor,
        health=health,
        lease_book=lease_book,
        router_model_catalog=router_model_catalog,
        external_loads=external_loads,
        external_load_probe=external_load_probe,
        client_sync=client_sync,
        model_discovery=model_discovery,
        slots=slots,
        caches=caches,
        events=events,
        health_now=_health_now,
        lease_now=_lease_now,
    )
    health_poller = HealthPoller(fleet_probe.probe_all)
    dispatch_chat = DispatchChat(
        registry=registry,
        router=router,
        scheduling_queue=scheduling_queue,
        lease_book=lease_book,
        client_nodes=client_nodes,
        router_model_catalog=router_model_catalog,
        health_monitor=health_monitor,
        health=health,
        model_placement=model_placement,
        model_discovery=model_discovery,
        slots=slots,
        chat_nodes=ChatNodes(
            registry=registry,
            backend_pool=backend_pool,
            health_monitor=health_monitor,
            router_model_catalog=router_model_catalog,
            model_placement=model_placement,
            model_discovery=model_discovery,
            node_chats=NodeChatBook(silence_clock or time.monotonic),
            silence_clock=silence_clock or time.monotonic,
            silence_sleep=silence_sleep or asyncio.sleep,
        ),
        events=events,
        settings=DispatchSettings(
            wait_timeout_s=dispatch_wait_timeout, poll_interval_s=dispatch_poll_interval
        ),
        health_now=_health_now,
        lease_now=_lease_now,
    )
    node_leases = NodeLeases(
        registry=registry,
        lease_book=lease_book,
        client_nodes=client_nodes,
        backend_pool=backend_pool,
        health_monitor=health_monitor,
        health=health,
        client_sync=client_sync,
        model_discovery=model_discovery,
        vacate=NodeVacate(
            lease_book=lease_book, client_nodes=client_nodes, backend_pool=backend_pool
        ),
        events=events,
        lease_now=_lease_now,
        health_now=_health_now,
    )
    registration = NodeRegistration(
        registry=registry,
        client_nodes=client_nodes,
        router_model_catalog=router_model_catalog,
        health_monitor=health_monitor,
        client_sync=client_sync,
        caches=caches,
        events=events,
    )
    listing = NodeListing(
        registry=registry,
        backend_pool=backend_pool,
        client_nodes=client_nodes,
        router_model_catalog=router_model_catalog,
        health_monitor=health_monitor,
        completion_log=completion_log,
        external_loads=external_loads,
        lease_book=lease_book,
        model_discovery=model_discovery,
        traffic_log=traffic_log,
        health_now=_health_now,
        lease_now=_lease_now,
    )

    @contextlib.asynccontextmanager
    async def _lifespan(_app: FastAPI) -> AsyncIterator[None]:
        task: asyncio.Task[None] | None = None
        if health_poll_interval is not None:
            task = asyncio.create_task(health_poller.run(health_poll_interval))
        try:
            yield
        finally:
            if task is not None:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            await client_nodes.cancel_switches()
            await router_model_catalog.cancel_reads()
            await registry.flush()
            await router.flush()
            await backend_pool.wait_closed()

    app = FastAPI(lifespan=_lifespan)
    app.state.registry = registry
    app.state.router = router
    app.state.health_monitor = health_monitor
    app.state.scheduling_queue = scheduling_queue
    app.state.auth_enabled = auth_enabled
    app.state.dispatch_wait_timeout = dispatch_wait_timeout
    app.state.external_load_probe = external_load_probe

    # Middleware added later runs outside middleware added earlier, so a request passes the
    # lease path rewrite, the request lifetime, auth, the access log and the body limit in
    # that order: auth answers before the body is read, and a 413 is still logged and counted.
    check_max_body_bytes(max_request_body_bytes)
    app.add_middleware(RequestBodyLimitMiddleware, max_body_bytes=max_request_body_bytes)
    install_request_log(app, metrics_registry)
    install_auth(
        app,
        key_store=key_store,
        auth_enabled=auth_enabled,
        node_token=node_token,
        metrics_token=metrics_token,
    )
    install_error_handlers(app)

    context_routers = (
        node_router(backend_types=backend_factories.keys(), registration=registration),
        lease_router(
            node_leases=node_leases,
            lease_book=lease_book,
            registry=registry,
            client_nodes=client_nodes,
            backend_pool=backend_pool,
            lease_gateway_build=gateway_build(),
            lease_now=_lease_now,
        ),
        observability_router(
            listing=listing,
            registry=registry,
            scheduling_queue=scheduling_queue,
            metrics_registry=metrics_registry,
            alert_evaluator=alert_evaluator,
            activity_log=activity_log,
            traffic_log=traffic_log,
            health_poller=health_poller,
            fleet_probe=fleet_probe,
            health_now=_health_now,
        ),
        chat_router(dispatch_chat=dispatch_chat),
    )
    # include_router in this FastAPI keeps an included router as one nested entry in
    # app.routes, which hides each route's path from the route list and from the path template
    # the request metrics are keyed by. Each context's routes therefore join the app's own
    # route list directly, in this order, which is also the order the OpenAPI document lists
    # their paths in.
    for context_router in context_routers:
        app.router.routes.extend(context_router.routes)

    app.add_middleware(RequestLifetimeMiddleware)
    app.add_middleware(LeasePathMiddleware)
    return app
