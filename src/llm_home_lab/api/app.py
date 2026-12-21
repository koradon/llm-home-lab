import asyncio
import contextlib
import hmac
import json
import logging
import re
import time
import uuid
from collections.abc import (
    AsyncGenerator,
    AsyncIterator,
    Awaitable,
    Callable,
    Collection,
    Mapping,
    Sequence,
)
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Annotated, Any, Literal
from urllib.parse import urlsplit

from fastapi import FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    create_model,
    field_validator,
)
from starlette.routing import BaseRoute, Match
from starlette.types import Receive, Scope

from llm_home_lab.api.body_limit import (
    DEFAULT_MAX_REQUEST_BODY_BYTES,
    RequestBodyLimitMiddleware,
    check_max_body_bytes,
)
from llm_home_lab.api.lease_runtime import (
    CANONICAL_MODEL_ALIASES,
    gateway_build,
    runtime_body,
    splash_runtime_body,
)
from llm_home_lab.api.lifetime import RequestLifetimeMiddleware, SlotStream, SlotStreamingResponse
from llm_home_lab.api.silence_check import (
    NodeChatBook,
    SilenceCheck,
    StatusReadSkipped,
    watch_for_lost_chat,
)
from llm_home_lab.backends.base import (
    BackendChunk,
    BackendConnectionError,
    BackendDeliveryUncertainError,
    BackendError,
    BackendResponse,
    BackendResponseError,
    BackendTimeoutError,
    ChatBackend,
    NodeUnroutableError,
    RouterModelState,
    extract_cached_tokens,
    resend_reason,
)
from llm_home_lab.backends.client import (
    ClientCapabilitiesSnapshot,
    ClientModelEntry,
    ClientStatusSnapshot,
    NodeAuthenticationError,
    NodeClientBackend,
    NodeClientError,
)
from llm_home_lab.backends.http_stream import closing_chunks, collect_completion
from llm_home_lab.backends.llamaserver import LlamaCPPServerBackend, ModelNotResidentError
from llm_home_lab.backends.pool import BackendPool
from llm_home_lab.backends.route_fallback import RouteFallbackBackend
from llm_home_lab.chat.models import ChatCompletionRequest, Message
from llm_home_lab.fleet.node_state import NodeState
from llm_home_lab.health.monitor import HealthMonitor
from llm_home_lab.leases.book import NodeLeaseBook
from llm_home_lab.leases.models import (
    HOLDER_MAX_LENGTH,
    LEASE_HEADER,
    REFUSAL_HELD,
    REFUSAL_SWITCHING,
    LeaseEndedError,
    LeaseInvalidError,
    LeaseNotFoundError,
    LeaseNotHeldError,
    LeaseRefusedError,
    LeaseSettings,
    NodeLease,
    ReservableHost,
)
from llm_home_lab.leases.path import rewrite_lease_path
from llm_home_lab.observability.activity_log import (
    MAX_ACTIVITY_AGE_S,
    ActivityLog,
    ActivityStatus,
    client_label_from_headers,
)
from llm_home_lab.observability.alerts import AlertEvaluator
from llm_home_lab.observability.completion_log import CompletionLog
from llm_home_lab.observability.metrics import MetricsRegistry
from llm_home_lab.placement.router_model import RouterModelStatus
from llm_home_lab.registry.external_load import ExternalLoadProbe, ExternalLoadStatus, LoadProbe
from llm_home_lab.registry.models import (
    AddressOrigin,
    DiscoveryMode,
    HostCapabilities,
    HostCapacity,
    HostInfo,
    HostNotRegisteredError,
    ModelLimits,
    NetworkType,
    NodeAddress,
    SwapMode,
    merge_addresses,
)
from llm_home_lab.registry.registry import HostRegistry
from llm_home_lab.registry.route import (
    NodeRoute,
    ProbeOutcome,
    RouteTarget,
    resolve_endpoints,
)
from llm_home_lab.routing.engine import RoutingEngine
from llm_home_lab.routing.models import NoAvailableBackendError, RoutingCandidate
from llm_home_lab.scheduling.queue import QueueFullError, SchedulingQueue
from llm_home_lab.security.key_store import ApiKeyStore, Authorization

access_logger = logging.getLogger("llm_home_lab.access")
audit_logger = logging.getLogger("llm_home_lab.audit")
health_logger = logging.getLogger("llm_home_lab.health")
api_logger = logging.getLogger("llm_home_lab.api")

# A backend uses these when the request itself is unacceptable. Other 4xx stay
# configuration or catalog failures and keep today's 503 mapping.
_REQUEST_REJECTION_STATUSES = frozenset({400, 413, 422})

# Node vacate refusals that clear by themselves. A node keeps its last holder until its default
# model serves again, and after a lease that lapsed without a release, until that holder's ttl
# runs out, so a vacate in that window meets held_by_other although the gateway lease is free.
_WAITABLE_NODE_VACATE_REFUSALS = {
    "held_by_other": REFUSAL_HELD,
    "transition_in_progress": REFUSAL_SWITCHING,
}

AUTH_EXEMPT_PATHS = {"/health/live", "/health/ready"}

METRICS_PATH = "/metrics"


DEFAULT_MODEL_LOADING_RETRY_AFTER_S = 5
QUEUE_FULL_RETRY_AFTER_S = 5

UNMATCHED_ROUTE = "unmatched"

# The lease state a vacate lease reports while a lost vacate reply is not yet settled by a
# status read; the next heartbeat's read keeps the lease or ends it.
STATE_VACATE_UNCONFIRMED = "vacate_unconfirmed"


def _route_template(routes: Sequence[BaseRoute], scope: Scope) -> str:
    """The path template of the route serving ``scope``, such as ``/v1/nodes/{host_id}``.

    Chosen as Starlette's router chooses: the first full match, else the first match on path
    alone (a 405). Keying request metrics by it keeps one series per route, however many
    node ids or other path values callers send.
    """
    partial: str | None = None
    for route in routes:
        match, _ = route.matches(scope)
        template = getattr(route, "path_format", UNMATCHED_ROUTE)
        if match is Match.FULL:
            return str(template)
        if match is Match.PARTIAL and partial is None:
            partial = str(template)
    return partial or UNMATCHED_ROUTE


class ModelNotAvailableError(Exception):
    """No registered host serves the requested model."""


class ModelCapacityExceededError(Exception):
    """A host could serve the model but loading it now would exceed its memory budget."""


class ModelLoadingError(Exception):
    """The requested model is currently loading on the target router node(s)."""

    def __init__(
        self, message: str, retry_after_s: int = DEFAULT_MODEL_LOADING_RETRY_AFTER_S
    ) -> None:
        super().__init__(message)
        self.retry_after_s = retry_after_s


class ModelLimitsPayload(BaseModel):
    max_concurrent_requests: int | None = Field(default=None, gt=0)
    context_window: int | None = Field(default=None, gt=0)
    autoload: bool = False


_ANNOUNCE_URL_RE = re.compile(
    r"^https?://[A-Za-z0-9.-]+(:(6553[0-5]|655[0-2][0-9]|65[0-4][0-9]{2}|6[0-4][0-9]{3}|[1-5][0-9]{4}|[1-9][0-9]{0,3}|0))?(/\S*)?\Z"
)

_ADDRESS_HOST_RE = re.compile(r"[A-Za-z0-9.-]+\Z")
_BRACKETED_NETLOC_RE = re.compile(r"\[[0-9A-Fa-f:]+\](?::[0-9]+)?\Z")


def _validate_node_address_url(value: str) -> str:
    """Validate a node's ``base_url`` or typed address as a plain http(s) endpoint URL.

    The registry stores addresses verbatim and returns them to every reader of
    ``GET /v1/nodes``, so userinfo, query strings, and fragments are rejected
    before storage: credentials belong in the auth configuration, never in a
    registry address.
    """
    if any(character.isspace() for character in value):
        raise ValueError("url must not contain whitespace")
    try:
        parts = urlsplit(value)
        port = parts.port  # raises ValueError for a malformed or out-of-range port
    except ValueError:
        raise ValueError("url must be a valid http(s) URL") from None
    if parts.scheme not in ("http", "https"):
        raise ValueError("url must be a valid http(s) URL")
    if parts.username is not None or parts.password is not None:
        raise ValueError("url must not contain credentials")
    if parts.query or parts.fragment:
        raise ValueError("url must not contain a query string or fragment")
    if port is not None and not 0 <= port <= 65535:
        raise ValueError("url port must be between 0 and 65535")
    host = parts.hostname or ""
    if not host:
        raise ValueError("url must be a valid http(s) URL")
    if "[" in parts.netloc:
        # urlsplit already rejected a malformed bracketed host literal; the
        # netloc shape check rules out trailing junk after the bracket.
        if not _BRACKETED_NETLOC_RE.match(parts.netloc):
            raise ValueError("url must be a valid http(s) URL")
    elif not _ADDRESS_HOST_RE.match(host):
        raise ValueError("url must be a valid http(s) URL")
    return value


class AddressPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    url: str
    network_type: NetworkType

    @field_validator("url")
    @classmethod
    def validate_url(cls, value: str) -> str:
        return _validate_node_address_url(value)


class NodeAnnounceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    contract_version: Literal["1"]
    node_id: str = Field(min_length=1, pattern=r"\S")
    base_url: str
    catalog_revision: str
    reason: str
    addresses: list[AddressPayload] | None = None

    @field_validator("base_url")
    @classmethod
    def validate_base_url(cls, value: str) -> str:
        if not _ANNOUNCE_URL_RE.match(value):
            raise ValueError("base_url must be a valid http(s) URL")
        return value


@dataclass
class _AutomaticSwitch:
    entry: ClientModelEntry
    ready: bool = False
    last_used: float = 0.0
    task: asyncio.Task[None] | None = None


@dataclass
class _ClientNodeState:
    capabilities: ClientCapabilitiesSnapshot | None = None
    status: ClientStatusSnapshot | None = None
    catalog_stale: bool = True
    last_ready_model: tuple[str, str] | None = None
    changed_at: float | None = None
    automatic: _AutomaticSwitch | None = None
    plain_chat: dict[tuple[str, str, str], bool] = field(default_factory=dict)
    status_lock: asyncio.Lock = field(default_factory=asyncio.Lock)


@dataclass(frozen=True)
class _ModelInventory:
    """The models a static host last reported as servable.

    `source` is the (backend_type, base_url, swap_mode) the read went to; an entry for any
    other source is not this host's inventory any more. `loaded` is None when the host has
    never told. `read_at` is on the gateway's monotonic clock.
    """

    source: tuple[str, str, str]
    loaded: list[str] | None
    read_at: float


class NodeRegistrationRequest(BaseModel):
    host_id: str
    backend_type: str
    context_window: int
    base_url: str
    max_concurrent_requests: int
    allowed_models: list[str] | None = None
    memory_budget_gb: float | None = None
    model_sizes_gb: dict[str, float] | None = None
    model_aliases: dict[str, list[str]] | None = None
    position: int | None = None
    model_limits: dict[str, ModelLimitsPayload] | None = None
    swap_mode: SwapMode = "none"
    discovery: DiscoveryMode = "static"
    addresses: list[AddressPayload] | None = None
    enabled: bool = True

    @field_validator("base_url")
    @classmethod
    def validate_base_url(cls, value: str) -> str:
        return _validate_node_address_url(value)


class NodeLeaseCreateRequest(BaseModel):
    holder: str = Field(max_length=HOLDER_MAX_LENGTH)
    host_id: str | None = None
    model: str | None = None
    ceiling_s: int | None = None
    allow_empty_routing: bool = False
    vacate: bool = False


class NodeLeaseForceReleaseRequest(BaseModel):
    host_id: str


class NodeUpdateRequest(BaseModel):
    backend_type: str | None = None
    context_window: int | None = None
    base_url: str | None = None
    max_concurrent_requests: int | None = None
    allowed_models: list[str] | None = None
    memory_budget_gb: float | None = None
    model_sizes_gb: dict[str, float] | None = None
    model_aliases: dict[str, list[str]] | None = None
    position: int | None = None
    model_limits: dict[str, ModelLimitsPayload] | None = None
    swap_mode: SwapMode | None = None
    discovery: DiscoveryMode | None = None
    addresses: list[AddressPayload] | None = None
    enabled: bool | None = None

    @field_validator("base_url")
    @classmethod
    def validate_base_url(cls, value: str | None) -> str | None:
        return None if value is None else _validate_node_address_url(value)


def _refuse_backend_type(value: str) -> str:
    raise ValueError("this gateway has no backend types")


def _node_request_models(
    backend_types: Collection[str],
) -> tuple[type[NodeRegistrationRequest], type[NodeUpdateRequest]]:
    """The node register and update bodies, with ``backend_type`` limited to ``backend_types``.

    The backend types are the app's backend factory names, known only when the app is built,
    so the ``Literal`` is built here. A node stored with any other type has no backend.
    """
    names = tuple(sorted(backend_types))
    # pydantic cannot build a Literal of no values, so an app without factories refuses every
    # backend_type through a validator instead.
    backend_type: Any = (
        Literal[names] if names else Annotated[str, AfterValidator(_refuse_backend_type)]
    )
    registration = create_model(
        "NodeRegistrationRequest",
        __base__=NodeRegistrationRequest,
        backend_type=(backend_type, ...),
    )
    update = create_model(
        "NodeUpdateRequest",
        __base__=NodeUpdateRequest,
        backend_type=(backend_type | None, None),
    )
    return registration, update


if TYPE_CHECKING:
    # create_app builds the real body models per app, which mypy cannot follow; it checks the
    # endpoints against these base models, which differ only in accepting any backend_type.
    NodeRegistrationBody = NodeRegistrationRequest
    NodeUpdateBody = NodeUpdateRequest


_NODE_CAPABILITY_FIELDS = {
    "backend_type",
    "context_window",
    "base_url",
    "allowed_models",
    "memory_budget_gb",
    "model_sizes_gb",
    "model_aliases",
    "position",
    "model_limits",
    "swap_mode",
    "discovery",
    "enabled",
}
_NODE_CAPACITY_FIELDS = {"max_concurrent_requests"}


def _to_model_limits(
    raw: dict[str, ModelLimitsPayload] | None,
) -> dict[str, ModelLimits] | None:
    if raw is None:
        return None
    return {
        model: ModelLimits(
            max_concurrent_requests=entry.max_concurrent_requests,
            context_window=entry.context_window,
            autoload=entry.autoload,
        )
        for model, entry in raw.items()
    }


def _serialize_model_limits(
    limits: dict[str, ModelLimits] | None,
) -> dict[str, dict[str, int | bool]] | None:
    if limits is None:
        return None
    return {model: entry.to_dict() for model, entry in limits.items()}


def _to_addresses(
    raw: list[AddressPayload] | None, origin: AddressOrigin
) -> list[NodeAddress] | None:
    if not raw:
        return None
    return [
        NodeAddress(url=entry.url, network_type=entry.network_type, origin=origin) for entry in raw
    ]


def _addresses_from(
    addresses: list[NodeAddress] | None, origin: AddressOrigin
) -> list[NodeAddress] | None:
    return [addr for addr in addresses or [] if addr.origin == origin] or None


def _serialize_addresses(
    addresses: list[NodeAddress] | None,
) -> list[dict[str, str]] | None:
    """Serialize node addresses for API response without exposing secrets."""
    if addresses is None:
        return None
    return [
        {
            "url": addr.url,
            "network_type": addr.network_type,
            "origin": addr.origin,
        }
        for addr in addresses
    ]


@dataclass
class _FirstSend:
    """What a chat's second send needs from the first one; empty while the first runs."""

    node: str | None = None
    reason: str = ""
    error: BackendError | None = None
    # A failed failover outcome waits here: the second send records the request's outcome, or
    # the first failure does when no node takes the second send.
    held_failover: list[bool] = field(default_factory=list)


def _hold_activity(
    sink: Callable[[ActivityStatus], None],
) -> tuple[Callable[[ActivityStatus], None], Callable[[], None]]:
    """Hold one attempt's activity statuses until it is known that no second send follows.

    A failed first send must not close the request's single activity record. Its late
    statuses stay held for good when the attempt is dropped.
    """
    held: list[ActivityStatus] = []
    released = False

    def record(status: ActivityStatus) -> None:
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


def _error_response(
    status_code: int, message: str, error_type: str, code: str, **extra: object
) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content={"error": {"message": message, "type": error_type, "code": code, **extra}},
    )


def _request_rejection(exc: BackendError) -> tuple[int, str, str] | None:
    """Return status, message, and backend code when the request itself was refused."""
    if not isinstance(exc, BackendResponseError):
        return None
    if exc.status_code not in _REQUEST_REJECTION_STATUSES:
        return None
    message = exc.body.strip()
    code = "backend_rejected_request"
    try:
        payload = json.loads(exc.body)
    except json.JSONDecodeError:
        payload = None
    error = payload.get("error") if isinstance(payload, dict) else None
    if isinstance(error, dict):
        raw_message = error.get("message")
        raw_code = error.get("code")
        if isinstance(raw_message, str) and raw_message.strip():
            message = raw_message
        if isinstance(raw_code, str) and raw_code.strip():
            code = raw_code
    elif isinstance(error, str) and error.strip():
        message = error
    if not message:
        message = f"backend responded with status {exc.status_code}"
    return exc.status_code, message, code


def _log_backend_request_rejection(request_id: str, node: str, model: str, code: str) -> None:
    api_logger.warning(
        "request_id=%s node=%s model=%s backend_code=%s",
        request_id,
        node,
        model,
        code,
    )


def _log_completion_usage(
    request_id: str,
    node: str,
    model: str,
    prompt_tokens: int,
    completion_tokens: int,
    cached_tokens: int | None,
) -> None:
    if cached_tokens is not None:
        api_logger.info(
            "request_id=%s node=%s model=%s prompt_tokens=%d completion_tokens=%d cached_tokens=%d",
            request_id,
            node,
            model,
            prompt_tokens,
            completion_tokens,
            cached_tokens,
        )
    else:
        api_logger.info(
            "request_id=%s node=%s model=%s prompt_tokens=%d completion_tokens=%d",
            request_id,
            node,
            model,
            prompt_tokens,
            completion_tokens,
        )


SESSION_ID_HEADERS: tuple[str, ...] = ("X-Session-Id", "x-session-affinity")


def _resolve_session_id(request: ChatCompletionRequest, http_request: Request) -> str | None:
    if request.session_id is not None and request.session_id.strip():
        return request.session_id.strip()
    for header in SESSION_ID_HEADERS:
        raw = http_request.headers.get(header)
        if raw is not None and raw.strip():
            return raw.strip()
    return None


def _http_request_id(http_request: Request) -> str:
    stored = getattr(http_request.state, "request_id", None)
    if isinstance(stored, str) and stored:
        return stored
    return http_request.headers.get("x-request-id") or ""


def create_app(
    registry: HostRegistry,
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
) -> FastAPI:
    if auth_enabled and key_store is None:
        raise ValueError("key_store is required when auth_enabled is True")
    if not TYPE_CHECKING:
        NodeRegistrationBody, NodeUpdateBody = _node_request_models(backend_factories.keys())

    external_load_probe = external_load_probe or ExternalLoadProbe()
    completion_log = completion_log or CompletionLog()
    activity_log = activity_log or ActivityLog()
    lease_book = lease_book or NodeLeaseBook(lease_settings)
    lease_gateway_build = gateway_build()

    def _lease_now() -> datetime:
        if lease_clock is None:
            return datetime.now(UTC)
        return lease_clock()

    def _health_now() -> datetime:
        if health_clock is None:
            return datetime.now(UTC)
        return health_clock()

    # The backend of each node's current route, for identity checks by long-running probes.
    backends_by_id: dict[str, ChatBackend] = {}
    # Every node and URL keeps its own backend, so a route change never closes or rebuilds
    # the backend of an operation that is still using the other one.
    backend_pool = BackendPool(backend_factories)
    routes: dict[str, NodeRoute] = {}
    route_now = route_clock or time.monotonic
    silence_now = silence_clock or time.monotonic
    silence_wait = silence_sleep or asyncio.sleep
    node_chats = NodeChatBook(silence_now)

    def _route_for(host_id: str, capabilities: HostCapabilities) -> NodeRoute:
        route = routes.get(host_id)
        if route is None:
            route = routes[host_id] = NodeRoute(route_now)
        route.configure(
            resolve_endpoints(capabilities.base_url, capabilities.addresses),
            enabled=capabilities.enabled,
        )
        return route

    def _backend_at(host_id: str, capabilities: HostCapabilities, url: str) -> ChatBackend:
        return backend_pool.get(host_id, capabilities, url)

    def _backend_and_target(
        host_id: str, capabilities: HostCapabilities
    ) -> tuple[ChatBackend, RouteTarget]:
        target = _route_for(host_id, capabilities).target()
        if target is None:
            reason = "is disabled" if not capabilities.enabled else "has no verified route"
            raise NodeUnroutableError(f"node {host_id} {reason}; no traffic is sent to it")
        backend = _backend_at(host_id, capabilities, target.url)
        backends_by_id[host_id] = backend
        return backend, target

    def _backend_for(host_id: str, capabilities: HostCapabilities) -> ChatBackend:
        return _backend_and_target(host_id, capabilities)[0]

    def _routable(host: HostInfo) -> bool:
        return _route_for(host.host_id, host.capabilities).target() is not None

    def _chat_backend(host: HostInfo) -> ChatBackend:
        """The backend one chat uses from start to end, with its one LAN-to-Tailscale fallback.

        The route is read once here: a route change after this point never moves a chat that
        has started. The fallback runs only for a failure proving no byte was sent.
        """
        capabilities = host.capabilities
        backend, target = _backend_and_target(host.host_id, capabilities)
        route = _route_for(host.host_id, capabilities)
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
            return backend_pool.for_chat(_backend_at(host.host_id, capabilities, after.url))

        return RouteFallbackBackend(backend_pool.for_chat(backend), fall_back)

    def _node_enabled(host_id: str) -> bool:
        return any(
            host.host_id == host_id and host.capabilities.enabled for host in registry.hosts()
        )

    def _answers_as_node(host: HostInfo, capabilities: ClientCapabilitiesSnapshot) -> bool:
        # An announced node's id is its host_id; a hand-registered client keeps any label.
        return host.capabilities.discovery != "client" or capabilities.node_id == host.host_id

    def _prune_backend_cache() -> None:
        live_ids = {host.host_id for host in registry.hosts()}
        for stale_id in set(backends_by_id) - live_ids:
            del backends_by_id[stale_id]
        live_routes: set[tuple[str, str]] = set()
        for host in registry.hosts():
            endpoints = resolve_endpoints(host.capabilities.base_url, host.capabilities.addresses)
            for url in (endpoints.lan_url, endpoints.tailscale_url):
                if url is not None:
                    live_routes.add((host.host_id, url))
        backend_pool.keep_routes(live_routes)
        for stale_id in set(routes) - live_ids:
            del routes[stale_id]
        for stale_id in set(external_loads) - live_ids:
            del external_loads[stale_id]
        for stale_id in set(router_models) - live_ids:
            del router_models[stale_id]
        for stale_id in set(client_states) - live_ids:
            del client_states[stale_id]
        for stale_id in set(model_inventories) - live_ids:
            del model_inventories[stale_id]
        router_models_available.intersection_update(live_ids)

    router_models: dict[str, list[RouterModelState]] = {}
    router_models_available: set[str] = set()
    model_inventories: dict[str, _ModelInventory] = {}
    model_inventory_reads: dict[str, asyncio.Task[None]] = {}
    client_states: dict[str, _ClientNodeState] = {}
    automatic_tasks: set[asyncio.Task[None]] = set()
    automatic_holder = f"gateway-autoswap-{uuid.uuid4().hex}"

    def _is_client_host(host: HostInfo) -> bool:
        return host.capabilities.discovery == "client" or host.capabilities.backend_type == "client"

    def _client_model_entry(host: HostInfo, model: str) -> ClientModelEntry | None:
        state = client_states.get(host.host_id)
        if state is None or state.capabilities is None:
            return None
        return state.capabilities.find_model(model)

    def _record_client_status(state: _ClientNodeState, status: ClientStatusSnapshot | None) -> None:
        state.status = status
        if status is not None and status.ready and status.active_engine and status.active_model:
            pair = (status.active_engine, status.active_model)
            if state.last_ready_model is not None and state.last_ready_model != pair:
                state.changed_at = time.monotonic()
            state.last_ready_model = pair

    def _vacated_for(status: ClientStatusSnapshot, holder: str) -> bool:
        return status.state == NodeState.VACANT and status.holder == holder

    def _lent_with_engine_stopped(host_id: str, status: ClientStatusSnapshot) -> bool:
        lease = lease_book.view(host_id, _lease_now())
        return (
            lease is not None
            and lease.get("vacate") is True
            and _vacated_for(status, str(lease.get("holder")))
        )

    def _client_serves(host: HostInfo, model: str) -> bool:
        if not host.capabilities.enabled:
            return False
        state = client_states.get(host.host_id)
        if state is None or state.status is None or not state.status.ready:
            return False
        status = state.status
        allowed = host.capabilities.allowed_models
        if allowed is not None and model not in allowed:
            return False
        if state.automatic is not None or status.holder == automatic_holder:
            if (
                state.automatic is None
                or not state.automatic.ready
                or status.holder != automatic_holder
            ):
                return False
        if status.holder is not None and status.holder != automatic_holder:
            if not lease_book.is_held(host.host_id, _lease_now()):
                return False
        if state.capabilities is not None and status.active_engine and status.active_model:
            entry = state.capabilities.find_engine_model(status.active_engine, status.active_model)
            if entry is not None:
                return entry.weights_present and entry.ref.matches(model)
        return status.active_model == model

    def _auto_target(host: HostInfo, model: str) -> tuple[ClientModelEntry, int, int] | None:
        state = client_states.get(host.host_id)
        if not _is_client_host(host) or state is None or state.capabilities is None:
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

    def _at_client_default(state: _ClientNodeState) -> bool:
        if state.status is None or state.capabilities is None or not state.status.ready:
            return False
        policy = state.capabilities.policy
        return (state.status.active_engine, state.status.active_model) == (
            policy.default_engine,
            policy.default_model,
        )

    def _can_switch_client(
        host: HostInfo,
        state: _ClientNodeState,
        entry: ClientModelEntry,
        *,
        reuse_holder: bool = False,
    ) -> bool:
        status = state.status
        at = _lease_now()
        if (
            status is None
            or not status.ready
            or status.holder != (automatic_holder if reuse_holder else None)
            or state.catalog_stale
            or host.in_flight
            or status.lab_in_flight
            or status.foreign_in_flight
            or status.external_load
            or not health_monitor.is_healthy(host.host_id, _health_now())
            or lease_book.is_held(host.host_id, at)
            or (
                state.changed_at is not None
                and time.monotonic() - state.changed_at < min_model_dwell_s
            )
            or (status.active_engine == entry.engine and entry.engine != "llama-cpp")
        ):
            return False
        if not min_default_model_nodes or not _at_client_default(state):
            return True
        remaining_defaults = sum(
            1
            for other in registry.hosts()
            if other.host_id != host.host_id
            and _is_client_host(other)
            and (other_state := client_states.get(other.host_id)) is not None
            and other_state.automatic is None
            and other_state.status is not None
            and other_state.status.holder is None
            and not other_state.catalog_stale
            and _at_client_default(other_state)
            and health_monitor.is_healthy(other.host_id, _health_now())
            and not lease_book.is_held(other.host_id, at)
        )
        return remaining_defaults >= min_default_model_nodes

    async def _run_client_switch(
        host: HostInfo,
        state: _ClientNodeState,
        backend: NodeClientBackend,
        operation: _AutomaticSwitch,
        drain_s: int,
        load_s: int,
        *,
        reuse_holder: bool,
    ) -> None:
        entry = operation.entry
        poll_s = min(1.0, max(0.05, dispatch_poll_interval))
        claimed = reuse_holder
        try:
            async with asyncio.timeout(drain_s + load_s):
                async with state.status_lock:
                    await _read_client_host(host, state)
                    if not _same_client(host, state):
                        return
                    current = registry.get(host.host_id)
                    target = _auto_target(current, entry.id)
                    if target is None or target[0].engine != entry.engine:
                        return
                    if state.status is not None and (
                        state.status.active_engine,
                        state.status.active_model,
                    ) == (entry.engine, entry.id):
                        return
                    if not _can_switch_client(current, state, entry, reuse_holder=reuse_holder):
                        return
                    assert state.capabilities is not None
                    ttl_s = max(1, state.capabilities.policy.default_holder_ttl_s)
                    state.changed_at = time.monotonic()
                    claimed = True  # A transport error can hide a switch accepted by the node.
                    _, accepted = await backend.switch_model(
                        engine=entry.engine,
                        model=entry.id,
                        holder=automatic_holder,
                        ttl_s=ttl_s,
                        drain_timeout_s=drain_s,
                        warmup_timeout_s=load_s,
                    )
                    _record_client_status(state, accepted)
                while _same_client(host, state):
                    await _sync_client_host(registry.get(host.host_id))
                    status = state.status
                    if status is not None:
                        if status.holder != automatic_holder or status.state == NodeState.ERROR:
                            return
                        if status.ready and (status.active_engine, status.active_model) == (
                            entry.engine,
                            entry.id,
                        ):
                            break
                    await asyncio.sleep(poll_s)
                else:
                    return

                assert status is not None
                renew_at = time.monotonic() + ttl_s / 2
                check_key = (status.catalog_revision, entry.engine, entry.id)
                if check_key not in state.plain_chat:
                    try:
                        async with asyncio.timeout(ttl_s / 2):
                            await backend.complete(
                                ChatCompletionRequest(
                                    model=entry.id,
                                    messages=[Message(role="user", content="Hello")],
                                    max_tokens=1,
                                )
                            )
                    except BackendResponseError as exc:
                        if exc.status_code in (400, 422):
                            state.plain_chat[check_key] = False
                        raise
                    state.plain_chat[check_key] = True
                if not state.plain_chat[check_key]:
                    return
                operation.last_used = time.monotonic()
                operation.ready = True

            model_names = entry.ref.names
            while _same_client(host, state):
                now = time.monotonic()
                status = state.status
                if status is not None and status.holder != automatic_holder:
                    break
                if (
                    status is not None
                    and status.ready
                    and not status.lab_in_flight
                    and not status.foreign_in_flight
                    and not status.external_load
                    and not registry.in_flight(host.host_id)
                    and not scheduling_queue.has_waiters_for(model_names)
                    and now - operation.last_used >= model_idle_timeout_s
                    and (state.changed_at is None or now - state.changed_at >= min_model_dwell_s)
                ):
                    break
                if now >= renew_at and status is not None and status.ready:
                    async with state.status_lock:
                        status = state.status
                        if (
                            status is None
                            or not status.ready
                            or status.holder != automatic_holder
                            or (status.active_engine, status.active_model)
                            != (entry.engine, entry.id)
                        ):
                            break
                        _, renewed = await backend.switch_model(
                            engine=entry.engine,
                            model=entry.id,
                            holder=automatic_holder,
                            ttl_s=ttl_s,
                        )
                        _record_client_status(state, renewed)
                    renew_at = time.monotonic() + ttl_s / 2
                await asyncio.sleep(min(poll_s, ttl_s / 4))
                if _same_client(host, state):
                    await _sync_client_host(registry.get(host.host_id))
        except (BackendError, TimeoutError) as exc:
            health_logger.warning("automatic model switch on %s failed: %s", host.host_id, exc)
        finally:
            operation.ready = False
            if state.automatic is operation:  # A newer switch can take ownership of the holder.
                try:
                    if claimed and _node_enabled(host.host_id):
                        async with state.status_lock:
                            try:
                                _, status = await backend.release_holder(holder=automatic_holder)
                                _record_client_status(state, status)
                            except BackendError as exc:
                                health_logger.warning(
                                    "automatic holder release on %s failed: %s", host.host_id, exc
                                )
                            if _same_client(host, state):
                                await _read_client_host(registry.get(host.host_id), state)
                finally:
                    state.automatic = None

    def _begin_automatic_switch(
        host: HostInfo,
        entry: ClientModelEntry,
        drain_s: int,
        load_s: int,
        *,
        reuse_holder: bool,
    ) -> bool:
        state = client_states[host.host_id]
        if not _can_switch_client(host, state, entry, reuse_holder=reuse_holder):
            return False
        try:
            backend = _backend_for(host.host_id, host.capabilities)
        except NodeUnroutableError:
            return False
        if not isinstance(backend, NodeClientBackend):
            return False
        operation = _AutomaticSwitch(entry)
        previous = state.automatic
        state.automatic = operation
        if previous is not None and previous.task is not None:
            previous.task.cancel()
        task = asyncio.create_task(
            _run_client_switch(
                host, state, backend, operation, drain_s, load_s, reuse_holder=reuse_holder
            )
        )
        operation.task = task
        automatic_tasks.add(task)
        task.add_done_callback(automatic_tasks.discard)
        return True

    def _start_client_switch(model: str, attempted: set[str]) -> None:
        pending = {
            host_id
            for host_id, state in client_states.items()
            if state.automatic is not None and state.automatic.entry.ref.matches(model)
        }
        attempted.update(pending)
        if pending:
            return
        hosts = sorted(
            registry.hosts(), key=lambda host: (_client_switch_held(host.host_id), host.host_id)
        )
        for host in hosts:
            target = _auto_target(host, model)
            if target is None or host.host_id in attempted:
                continue
            state = client_states[host.host_id]
            entry, drain_s, load_s = target
            previous = state.automatic
            assert state.capabilities is not None
            policy = state.capabilities.policy
            if previous is not None and (
                not previous.ready
                or scheduling_queue.has_waiters_for(previous.entry.ref.names)
                or (entry.engine, entry.id) == (policy.default_engine, policy.default_model)
            ):
                continue
            if _begin_automatic_switch(
                host, entry, drain_s, load_s, reuse_holder=previous is not None
            ):
                attempted.add(host.host_id)
                return

    def _names_for_model(model: str) -> set[str]:
        names = {model}
        for state in client_states.values():
            if state.capabilities is None:
                continue
            entry = state.capabilities.find_model(model)
            if entry is not None:
                names |= entry.ref.names
        return names

    def _nodes_committed_to(model: str) -> int:
        count = 0
        for host in registry.hosts():
            state = client_states.get(host.host_id)
            operation = None if state is None else state.automatic
            if operation is not None and operation.entry.ref.matches(model):
                count += 1
            elif _client_serves(host, model):
                count += 1
        return count

    def _incoming_slots(model: str) -> int:
        slots = 0
        for state in client_states.values():
            operation = state.automatic
            if operation is None or operation.ready or not operation.entry.ref.matches(model):
                continue
            slots += max(1, operation.entry.parallel)
        return slots

    def _maybe_scale_out(model: str) -> None:
        """Switch one more idle node onto a model whose serving slots are all busy."""
        serving = [host for host in registry.hosts() if _client_serves(host, model)]
        if not serving:
            return
        free = sum(
            max(0, host.effective_max_concurrent_requests(model) - host.in_flight)
            for host in serving
        )
        if free > 0:
            return
        waiters = scheduling_queue.waiting_for(_names_for_model(model))
        if not waiters:
            return
        if len(waiters) <= _incoming_slots(model):
            return
        if max_nodes_per_model is not None and _nodes_committed_to(model) >= max_nodes_per_model:
            return
        for host in sorted(registry.hosts(), key=lambda item: item.host_id):
            state = client_states.get(host.host_id)
            if (
                state is None
                or state.automatic is not None
                or not _at_client_default(state)
                or _client_serves(host, model)
            ):
                continue
            target = _auto_target(host, model)
            if target is None:
                continue
            entry, drain_s, load_s = target
            if _begin_automatic_switch(host, entry, drain_s, load_s, reuse_holder=False):
                return

    def _apply_client_capabilities(
        host_id: str,
        capabilities: ClientCapabilitiesSnapshot,
        status: ClientStatusSnapshot | None,
        at: datetime,
    ) -> HostInfo:
        existing = registry.get(host_id)
        active_entry: ClientModelEntry | None = None
        if status is not None and status.active_engine and status.active_model:
            active_entry = capabilities.find_engine_model(status.active_engine, status.active_model)
        if active_entry is None:
            active_entry = capabilities.find_engine_model(
                capabilities.policy.default_engine, capabilities.policy.default_model
            )
        if active_entry is None and capabilities.models:
            active_entry = capabilities.models[0]

        slots = existing.capacity.max_concurrent_requests
        if status is not None and status.engine_total_slots and status.engine_total_slots > 0:
            slots = status.engine_total_slots
        elif active_entry is not None and active_entry.parallel > 0:
            slots = active_entry.parallel

        context_window = existing.capabilities.context_window
        if active_entry is not None and active_entry.context_window > 0:
            context_window = active_entry.context_window
        elif capabilities.models:
            context_window = max(m.context_window for m in capabilities.models)

        aliases = {m.id: list(m.aliases) for m in capabilities.models if m.aliases}
        new_caps = replace(
            existing.capabilities,
            context_window=context_window,
            model_aliases=aliases or None,
            discovery="client",
        )
        new_capacity = HostCapacity(max_concurrent_requests=max(1, slots))
        if existing.capabilities == new_caps and existing.capacity == new_capacity:
            registry.heartbeat(host_id, at=at)
        else:
            registry.register(host_id, new_caps, new_capacity, at=at)
        return registry.get(host_id)

    async def _sync_client_host(
        host: HostInfo, *, force_capabilities: bool = False
    ) -> dict[str, object]:
        state = client_states.setdefault(host.host_id, _ClientNodeState())
        async with state.status_lock:
            return await _read_client_host(host, state, force_capabilities=force_capabilities)

    def _health_of(host: HostInfo) -> HealthMonitor:
        """The monitor that takes a result about ``host``, as registered when it was read.

        Once that registration is removed or replaced, the result goes to a throwaway monitor
        instead: a probe or chat that finishes late can neither bring back a removed host's
        health state nor record into, or release a trial of, the registration that followed.
        """
        try:
            current = registry.get(host.host_id)
        except HostNotRegisteredError:
            return HealthMonitor()
        if current.registration_id is host.registration_id:
            return health_monitor
        return HealthMonitor()

    def _same_client(host: HostInfo, state: _ClientNodeState) -> bool:
        return client_states.get(host.host_id) is state and any(
            current.host_id == host.host_id
            and current.registration_id is host.registration_id
            and current.capabilities.base_url == host.capabilities.base_url
            and current.capabilities.enabled
            and _is_client_host(current)
            for current in registry.hosts()
        )

    async def _read_client_host(
        host: HostInfo, state: _ClientNodeState, *, force_capabilities: bool = False
    ) -> dict[str, object]:
        if not host.capabilities.enabled:
            return {"id": host.host_id, "healthy": False, "detail": "node disabled"}
        if not _same_client(host, state):
            return {"id": host.host_id, "healthy": False, "detail": "client registration changed"}
        try:
            backend, route_target = _backend_and_target(host.host_id, host.capabilities)
        except NodeUnroutableError as exc:
            now = _health_now()
            state.status = None
            state.catalog_stale = True
            _health_of(host).record_probe(host.host_id, False, now)
            external_loads[host.host_id] = ExternalLoadStatus(
                available=False, status=None, queued=None, checked_at=now
            )
            return {"id": host.host_id, "healthy": False, "detail": str(exc)}
        get_status = getattr(backend, "get_status", None)
        get_capabilities = getattr(backend, "get_capabilities", None)
        if get_status is None or get_capabilities is None:
            health = await backend.check_health()
            now = _health_now()
            _health_of(host).record_probe(host.host_id, health.healthy, now)
            return {"id": host.host_id, "healthy": health.healthy, "detail": health.detail}

        try:
            status: ClientStatusSnapshot | None = await get_status()
        except NodeAuthenticationError as exc:
            if not _same_client(host, state):
                return {
                    "id": host.host_id,
                    "healthy": False,
                    "detail": "client registration changed",
                }
            state.status = None
            state.catalog_stale = True
            now = _health_now()
            _health_of(host).record_probe(host.host_id, False, now)
            external_loads[host.host_id] = ExternalLoadStatus(
                available=False, status=None, queued=None, checked_at=now
            )
            return {
                "id": host.host_id,
                "healthy": False,
                "detail": f"client authentication refused (HTTP {exc.status_code})",
            }
        if not _same_client(host, state):
            return {"id": host.host_id, "healthy": False, "detail": "client registration changed"}
        now = _health_now()
        if status is None:
            state.status = None
            state.catalog_stale = True
            _health_of(host).record_probe(host.host_id, False, now)
            external_loads[host.host_id] = ExternalLoadStatus(
                available=False, status=None, queued=None, checked_at=now
            )
            return {"id": host.host_id, "healthy": False, "detail": "client status unreachable"}

        _record_client_status(state, status)
        needs_caps = (
            force_capabilities
            or state.capabilities is None
            or state.catalog_stale
            or state.capabilities.catalog_revision != status.catalog_revision
        )
        if needs_caps:
            try:
                caps: ClientCapabilitiesSnapshot | None = await get_capabilities()
            except NodeAuthenticationError as exc:
                if _same_client(host, state):
                    state.catalog_stale = True
                    _health_of(host).record_probe(host.host_id, False, now)
                return {
                    "id": host.host_id,
                    "healthy": False,
                    "detail": f"client authentication refused (HTTP {exc.status_code})",
                }
            if not _same_client(host, state):
                return {
                    "id": host.host_id,
                    "healthy": False,
                    "detail": "client registration changed",
                }
            if caps is not None and not _answers_as_node(host, caps):
                _route_for(host.host_id, host.capabilities).report_fault(
                    route_target.kind, route_target.url, "wrong_node"
                )
                state.catalog_stale = True
                _health_of(host).record_probe(host.host_id, False, now)
                return {
                    "id": host.host_id,
                    "healthy": False,
                    "detail": f"address answers as node {caps.node_id!r}, not {host.host_id!r}",
                }
            if caps is not None:
                if (
                    state.capabilities is None
                    or state.capabilities.catalog_revision != caps.catalog_revision
                ):
                    state.plain_chat.clear()
                state.capabilities = caps
                state.catalog_stale = caps.catalog_revision != status.catalog_revision
            else:
                state.catalog_stale = True

        if state.capabilities is not None:
            _apply_client_capabilities(host.host_id, state.capabilities, status, now)
        else:
            registry.heartbeat(host.host_id, at=now)

        external_loads[host.host_id] = ExternalLoadStatus(
            available=True,
            status="busy" if status.external_load else "idle",
            queued=status.foreign_in_flight,
            checked_at=now,
            total_slots=status.engine_total_slots,
            busy_slots=status.lab_in_flight + status.foreign_in_flight,
        )
        # A node lent with its engine stopped cannot serve, but it is not a fault: recording it
        # unhealthy would show the borrowed node as offline for the whole lease.
        switching = state.automatic is not None and status.state.is_in_transition
        if not switching and not _lent_with_engine_stopped(host.host_id, status):
            _health_of(host).record_probe(host.host_id, status.ready, now)
        return {"id": host.host_id, "healthy": status.ready, "detail": status.state}

    def _serialize_client_models(host: HostInfo, at: datetime) -> list[dict[str, object]] | None:
        state = client_states.get(host.host_id)
        if state is None or state.capabilities is None:
            return None
        active_engine = state.status.active_engine if state.status is not None else None
        active_model = state.status.active_model if state.status is not None else None
        items: list[dict[str, object]] = []
        for entry in state.capabilities.models:
            is_active = active_engine == entry.engine and active_model == entry.id
            presence = "hot" if is_active else entry.presence
            items.append(
                {
                    "id": entry.id,
                    "engine": entry.engine,
                    "presence": presence,
                    "weights_present": entry.weights_present,
                    "aliases": list(entry.aliases),
                    "context_window": entry.context_window,
                    "parallel": entry.parallel,
                    "tool_calling": entry.tool_calling,
                    "estimated_ram_gb": entry.estimated_ram_gb,
                    "ram_measured": entry.ram_measured,
                    "state": (
                        RouterModelStatus.LOADED if is_active else RouterModelStatus.UNLOADED
                    ),
                    "healthy": _is_host_model_healthy(host, entry.id, at),
                    "in_flight": host.in_flight_by_model.get(entry.id, 0),
                    "max_concurrent_requests": host.effective_max_concurrent_requests(entry.id),
                    "throughput": _model_throughput_dict(host, entry.id, at),
                }
            )
        return items

    def _serialize_client_state(host: HostInfo) -> dict[str, object] | None:
        if not _is_client_host(host):
            return None
        state = client_states.get(host.host_id)
        if state is None:
            return {"catalog_stale": True}
        status = state.status
        policy = state.capabilities.policy if state.capabilities is not None else None
        return {
            "catalog_revision": (
                status.catalog_revision
                if status is not None
                else (state.capabilities.catalog_revision if state.capabilities else None)
            ),
            "catalog_stale": state.catalog_stale,
            "state": status.state if status is not None else "unknown",
            "ready": status.ready if status is not None else False,
            "active_engine": status.active_engine if status is not None else None,
            "active_model": status.active_model if status is not None else None,
            # The client policy's default model, so consumers can tell which model a node falls
            # back to once its lease is released; additive, alongside the active model above.
            "default_engine": policy.default_engine if policy is not None else None,
            "default_model": policy.default_model if policy is not None else None,
            "engine_total_slots": status.engine_total_slots if status is not None else None,
            "lab_in_flight": status.lab_in_flight if status is not None else 0,
            "foreign_in_flight": status.foreign_in_flight if status is not None else 0,
            "memory_pressure": status.memory_pressure if status is not None else "normal",
            "swap_used_mb": status.swap_used_mb if status is not None else 0,
            "holder": status.holder if status is not None else None,
            "holder_expires_at": status.holder_expires_at if status is not None else None,
            "transition": (
                status.transition.to_dict()
                if status is not None and status.transition is not None
                else None
            ),
        }

    def _router_model_map(host_id: str) -> dict[str, RouterModelState]:
        return {entry.id: entry for entry in router_models.get(host_id, ())}

    def _is_router_model_failed(host: HostInfo, model: str) -> bool:
        if host.capabilities.swap_mode != "router":
            return False
        entry = _router_model_map(host.host_id).get(model)
        return entry is not None and (entry.failed or entry.state == RouterModelStatus.FAILED)

    def _is_router_model_loading(host: HostInfo, model: str) -> bool:
        if host.capabilities.swap_mode != "router":
            return False
        entry = _router_model_map(host.host_id).get(model)
        return entry is not None and entry.state == RouterModelStatus.LOADING

    def _is_host_model_healthy(host: HostInfo, model: str | None, at: datetime) -> bool:
        if model is None or host.capabilities.swap_mode != "router":
            return True
        return health_monitor.is_model_healthy(host.host_id, model, at) and not (
            _is_router_model_failed(host, model)
        )

    def _host_model_may_admit(host: HostInfo, model: str | None, at: datetime) -> bool:
        if model is None or host.capabilities.swap_mode != "router":
            return True
        if _is_router_model_failed(host, model):
            return False
        return health_monitor.may_admit_model(host.host_id, model, at)

    def _sync_router_models(host: HostInfo, states: list[RouterModelState] | None) -> None:
        if states is None:
            router_models_available.discard(host.host_id)
        else:
            router_models[host.host_id] = states
            router_models_available.add(host.host_id)

    def _model_throughput_dict(host: HostInfo, model_id: str, at: datetime) -> dict[str, object]:
        slots = host.effective_max_concurrent_requests(model_id)
        return {
            "window_s": completion_log.window.total_seconds(),
            "tasks_per_hour": completion_log.tasks_per_hour_for_model(host.host_id, model_id, at),
            "tasks_per_hour_per_slot": completion_log.tasks_per_hour_per_slot_for_model(
                host.host_id, model_id, at, slots
            ),
        }

    def _serialize_node_models(host: HostInfo, at: datetime) -> list[dict[str, object]] | None:
        if _is_client_host(host):
            return _serialize_client_models(host, at)
        if host.capabilities.swap_mode != "router" or host.host_id not in router_models_available:
            return None
        seen: set[str] = set()
        items: list[dict[str, object]] = []
        for entry in router_models.get(host.host_id, ()):
            seen.add(entry.id)
            items.append(
                {
                    "id": entry.id,
                    "state": entry.state,
                    "healthy": _is_host_model_healthy(host, entry.id, at),
                    "recent_failures": health_monitor.model_failure_count(host.host_id, entry.id),
                    "in_flight": host.in_flight_by_model.get(entry.id, 0),
                    "max_concurrent_requests": host.effective_max_concurrent_requests(entry.id),
                    "throughput": _model_throughput_dict(host, entry.id, at),
                }
            )
        for tracked_model in health_monitor.tracked_models(host.host_id):
            if tracked_model in seen:
                continue
            items.append(
                {
                    "id": tracked_model,
                    "state": "unknown",
                    "healthy": _is_host_model_healthy(host, tracked_model, at),
                    "recent_failures": health_monitor.model_failure_count(
                        host.host_id, tracked_model
                    ),
                    "in_flight": host.in_flight_by_model.get(tracked_model, 0),
                    "max_concurrent_requests": host.effective_max_concurrent_requests(
                        tracked_model
                    ),
                    "throughput": _model_throughput_dict(host, tracked_model, at),
                }
            )
        return items

    def _serialize_model_throughput(host: HostInfo, at: datetime) -> dict[str, dict[str, object]]:
        models: set[str] = set(host.in_flight_by_model) | set(
            completion_log.tracked_models(host.host_id)
        )
        if host.capabilities.model_limits:
            models.update(host.capabilities.model_limits)
        return {model_id: _model_throughput_dict(host, model_id, at) for model_id in sorted(models)}

    def _any_loading_router_host(hosts: Sequence[HostInfo], model: str, at: datetime) -> bool:
        return any(
            host.capabilities.swap_mode == "router"
            and health_monitor.is_healthy(host.host_id, at)
            and _host_model_may_admit(host, model, at)
            and (
                host.capabilities.allowed_models is None
                or model in host.capabilities.allowed_models
            )
            and _is_router_model_loading(host, model)
            for host in hosts
        )

    def _fits_in_budget(host: HostInfo, model: str, loaded: list[str]) -> bool:
        budget = host.capabilities.memory_budget_gb
        if budget is None:
            return False  # no on-demand-loading budget configured: strict default applies

        sizes = host.capabilities.model_sizes_gb or {}
        requested_size = sizes.get(model)
        if requested_size is None:
            return False  # can't verify it fits: fail closed

        current_usage = 0.0
        for loaded_model in loaded:
            size = sizes.get(loaded_model)
            if size is None:
                return False  # can't verify current headroom: fail closed
            current_usage += size

        return current_usage + requested_size <= budget

    def _router_autoload_models(host: HostInfo) -> set[str]:
        caps = host.capabilities
        if (
            caps.swap_mode != "router"
            or caps.allowed_models is not None
            or caps.memory_budget_gb is not None
        ):
            return set()
        return {model for model, limits in (caps.model_limits or {}).items() if limits.autoload}

    def _reserve_model_slot(host: HostInfo, model: str) -> None:
        if model in _router_autoload_models(host) and model not in host.in_flight_by_model:
            host.router_inventory_epoch = object()
        registry.acquire_slot_for_model(host.host_id, model=model)
        state = client_states.get(host.host_id)
        if state is not None and state.automatic is not None:
            state.automatic.last_used = time.monotonic()

    def _release_model_slot(host: HostInfo, model: str) -> None:
        try:
            current = registry.get(host.host_id)
        except HostNotRegisteredError:
            return
        if current.registration_id is not host.registration_id:
            return
        if current.in_flight_by_model.get(model) == 1 and (
            model in _router_autoload_models(host) or model in _router_autoload_models(current)
        ):
            current.router_inventory_epoch = object()
        registry.release_owned_slot(host.host_id, host.registration_id, model=model)
        state = client_states.get(host.host_id)
        if state is not None and state.automatic is not None:
            state.automatic.last_used = time.monotonic()

    def _inventory_source(capabilities: HostCapabilities) -> tuple[str, str, str]:
        return (capabilities.backend_type, capabilities.base_url, capabilities.swap_mode)

    def _servable_models(states: list[RouterModelState]) -> list[str]:
        return [entry.id for entry in states if not entry.failed and entry.state.is_servable]

    def _inventory_readers(host: HostInfo, backend: ChatBackend) -> tuple[Any, Any]:
        """The backend's router-state and model-list reads; either is None when absent."""
        list_states = (
            getattr(backend, "list_model_states", None)
            if host.capabilities.swap_mode == "router"
            else None
        )
        return list_states, getattr(backend, "list_models", None)

    def _remember_model_inventory(host: HostInfo, loaded: list[str] | None) -> None:
        source = _inventory_source(host.capabilities)
        previous = model_inventories.get(host.host_id)
        if loaded is None and previous is not None and previous.source == source:
            # A failed read says nothing about what is loaded. The last answer stays, still
            # stale, so the next chat starts another read.
            return
        model_inventories[host.host_id] = _ModelInventory(source, loaded, time.monotonic())

    async def _read_model_inventory(host: HostInfo, backend: ChatBackend) -> list[str] | None:
        timeout = getattr(backend, "health_timeout", 10.0)
        list_states, list_models = _inventory_readers(host, backend)
        epoch = host.router_inventory_epoch
        try:
            if list_states is not None:
                states = await asyncio.wait_for(list_states(raise_on_timeout=True), timeout=timeout)
                if host.router_inventory_epoch is epoch:
                    _sync_router_models(host, states)
                return None if states is None else _servable_models(states)
            if list_models is None:
                return None
            loaded: list[str] | None = await asyncio.wait_for(list_models(), timeout=timeout)
            return loaded
        except (TimeoutError, BackendTimeoutError):
            if list_states is not None and host.router_inventory_epoch is epoch:
                _sync_router_models(host, None)
            return None
        except Exception:
            # A failed read counts as an unknown inventory, as a transport error does. The read
            # may run as a background task nobody awaits, where an error raised here would only
            # surface when the task is garbage-collected.
            health_logger.exception("Model inventory read failed for host %s", host.host_id)
            return None

    def _refresh_model_inventory(host: HostInfo, backend: ChatBackend) -> asyncio.Task[None]:
        """Start one read of the host's inventory, or join the read already running."""
        loop = asyncio.get_running_loop()
        running = model_inventory_reads.get(host.host_id)
        # A read started on another event loop (each request of a test client without a
        # lifespan runs on its own loop) can never finish on this one.
        if running is not None and not running.done() and running.get_loop() is loop:
            return running

        async def refresh() -> None:
            _remember_model_inventory(host, await _read_model_inventory(host, backend))

        task = loop.create_task(refresh())
        model_inventory_reads[host.host_id] = task

        def forget(done: asyncio.Task[None]) -> None:
            if model_inventory_reads.get(host.host_id) is done:
                del model_inventory_reads[host.host_id]

        task.add_done_callback(forget)
        return task

    async def _cached_model_inventory(host: HostInfo, backend: ChatBackend) -> list[str] | None:
        """What a static host serves, as a chat sees it, without waiting on a silent host.

        The health poller keeps each healthy host's inventory read. A chat answers from that
        record; one older than `model_inventory_ttl_s` is refreshed in the background. A host
        the monitor marks unhealthy is never read for a chat. A healthy host with no record
        yet is read inside the chat, bounded by the host's health timeout, so cancelling the
        chat's discovery cancels that read as it always has.
        """
        if _inventory_readers(host, backend) == (None, None):
            return None
        source = _inventory_source(host.capabilities)
        entry = model_inventories.get(host.host_id)
        if entry is not None and entry.source != source:
            entry = None
        if not health_monitor.is_healthy(host.host_id, _health_now()):
            return None if entry is None else entry.loaded
        if entry is None:
            loaded = await _read_model_inventory(host, backend)
            _remember_model_inventory(host, loaded)
            return loaded
        if time.monotonic() - entry.read_at >= model_inventory_ttl_s:
            _refresh_model_inventory(host, backend)
        return entry.loaded

    async def _model_capable_hosts(
        model: str,
        hosts: Sequence[HostInfo] | None = None,
        *,
        require_known: bool = False,
        observations: dict[str, object] | None = None,
        cached_inventory: bool = False,
        unverified: set[str] | None = None,
    ) -> tuple[list[HostInfo], bool]:
        """Return the hosts that may serve ``model`` and whether a memory budget excluded one.

        ``unverified`` receives the id of each host counted only because its model inventory
        could not be read, and loses the ids of the other hosts this call checks.
        """
        observed = {} if observations is None else observations
        checked = registry.hosts() if hosts is None else hosts
        if unverified is not None:
            unverified.difference_update(host.host_id for host in checked)

        async def discover(host: HostInfo) -> tuple[HostInfo | None, bool]:
            if not host.capabilities.enabled:
                return None, False
            if _is_client_host(host):
                state = client_states.get(host.host_id)
                if state is None or state.status is None:
                    await _sync_client_host(host)
                current = next((h for h in registry.hosts() if h.host_id == host.host_id), None)
                return (
                    current if current is not None and _client_serves(current, model) else None
                ), False
            epoch = host.router_inventory_epoch
            conflicting_work = _router_has_conflicting_work(host, model)
            loaded = None
            known_unloaded = False
            if host.capabilities.allowed_models is None:
                try:
                    backend = _backend_for(host.host_id, host.capabilities)
                except NodeUnroutableError:
                    return None, False
                list_states, list_models = _inventory_readers(host, backend)
                inventory_timeout = getattr(backend, "health_timeout", 10.0)
                if cached_inventory and not _router_autoload_models(host):
                    loaded = await _cached_model_inventory(host, backend)
                elif list_states is not None:
                    try:
                        states = await asyncio.wait_for(
                            list_states(raise_on_timeout=True), timeout=inventory_timeout
                        )
                    except (TimeoutError, BackendTimeoutError):
                        if not conflicting_work and host.router_inventory_epoch is epoch:
                            _sync_router_models(host, None)
                        if require_known:
                            health_logger.warning(
                                "Model inventory timed out for host %s", host.host_id
                            )
                            return None, False
                    else:
                        if not conflicting_work and host.router_inventory_epoch is epoch:
                            _sync_router_models(host, states)
                        if states is not None:
                            loaded = _servable_models(states)
                            known_unloaded = any(
                                entry.id == model
                                and entry.state == RouterModelStatus.UNLOADED
                                and not entry.failed
                                for entry in states
                            )
                elif list_models is not None:
                    try:
                        loaded = await asyncio.wait_for(list_models(), timeout=inventory_timeout)
                    except (TimeoutError, BackendTimeoutError):
                        if require_known:
                            health_logger.warning(
                                "Model inventory timed out for host %s", host.host_id
                            )
                            return None, False
            current = next((h for h in registry.hosts() if h.host_id == host.host_id), None)
            if current is None:
                return None, False
            allowed = current.capabilities.allowed_models
            if allowed is not None:
                return (current if model in allowed else None), False
            if (current.capabilities.backend_type, current.capabilities.base_url) != (
                host.capabilities.backend_type,
                host.capabilities.base_url,
            ) or host.capabilities.allowed_models is not None:
                return await discover(current)
            autoload_models = _router_autoload_models(current)
            if autoload_models and current is not host:
                return await discover(current)
            if autoload_models:
                observed[host.host_id] = (
                    object() if conflicting_work and observations is not None else epoch
                )
            if loaded is None:
                if require_known or autoload_models:
                    return None, False
                if unverified is not None:
                    unverified.add(current.host_id)
                return current, False
            if known_unloaded and model in autoload_models:
                return current, False
            if model in loaded or _fits_in_budget(current, model, loaded):
                return current, False
            return None, current.capabilities.memory_budget_gb is not None

        tasks = [asyncio.create_task(discover(host)) for host in checked]
        if not tasks:
            return [], False
        try:
            done, _ = await asyncio.wait(tasks)
            results = [task.result() for task in done]
            matching = [
                host
                for host, _ in results
                if host is not None
                and (
                    observations is not None
                    or observed.get(host.host_id, host.router_inventory_epoch)
                    is host.router_inventory_epoch
                )
            ]
            return matching, any(blocked for _, blocked in results)
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    def _node_status(host_id: str, at: datetime) -> str:
        if not _node_enabled(host_id):
            return "disabled"
        if not health_monitor.has_probe_history(host_id):
            return "unknown"
        return "online" if health_monitor.is_healthy(host_id, at) else "offline"

    def _node_health(host_id: str) -> dict[str, int]:
        return {"recent_failures": health_monitor.failure_count(host_id)}

    def _router_has_conflicting_work(host: HostInfo, model: str) -> bool:
        autoload_models = _router_autoload_models(host)
        return host.in_flight > host.in_flight_by_model.get(model, 0) and (
            model in autoload_models
            or any(active in autoload_models for active in host.in_flight_by_model)
        )

    def _other_autoload_model_is_loading(host: HostInfo, model: str) -> bool:
        autoload_models = _router_autoload_models(host)
        return any(
            entry.id != model
            and entry.id in autoload_models
            and entry.state == RouterModelStatus.LOADING
            and not entry.failed
            for entry in router_models.get(host.host_id, ())
        )

    def _router_swap_blocks(host: HostInfo, model: str) -> bool:
        return _router_has_conflicting_work(host, model) or _other_autoload_model_is_loading(
            host, model
        )

    def _eligible_candidates(
        hosts: list[HostInfo],
        at: datetime,
        model: str | None = None,
        *,
        retry_host: str | None = None,
    ) -> list[RoutingCandidate]:
        candidates = []
        for host in hosts:
            if not _routable(host):
                continue
            # A node that just lost this chat was healthy when the chat went to it. Its own
            # failure may have tripped the monitor, which must not leave a single-node fleet
            # with nowhere to send the second try.
            if host.host_id != retry_host and not health_monitor.is_healthy(host.host_id, at):
                continue
            if not _host_model_may_admit(host, model, at):
                continue
            if model is not None and _is_client_host(host) and not _client_serves(host, model):
                continue
            if model is not None and _is_router_model_loading(host, model):
                continue
            if model is not None and _router_swap_blocks(host, model):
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
                    backend=_backend_for(host.host_id, host.capabilities),
                    latency_ms=load_ratio,
                    context_window=host.effective_context_window(model),
                )
            )
        return candidates

    async def _reservable_hosts(model: str | None) -> list[ReservableHost]:
        static_hosts = [host for host in registry.hosts() if not _is_client_host(host)]
        client_hosts = [host for host in registry.hosts() if _is_client_host(host)]
        capable_ids: set[str] | None
        if model is None:
            capable_ids = None
        else:
            capable, _budget_blocked = await _model_capable_hosts(model, hosts=static_hosts)
            capable_ids = {host.host_id for host in capable}
            for host in client_hosts:
                state = client_states.get(host.host_id)
                if state is None or state.capabilities is None:
                    await _sync_client_host(host, force_capabilities=True)
                    state = client_states.get(host.host_id)
                entry = (
                    state.capabilities.find_model(model)
                    if state is not None and state.capabilities is not None
                    else None
                )
                if entry is not None and entry.weights_present:
                    capable_ids.add(host.host_id)
        now = _lease_now()
        return [
            ReservableHost(
                host_id=host.host_id,
                status=_node_status(host.host_id, now),
                healthy=host.capabilities.enabled
                and health_monitor.is_healthy(host.host_id, now)
                and not _client_switch_held(host.host_id),
                serves_requested_model=capable_ids is None or host.host_id in capable_ids,
            )
            for host in registry.hosts()
        ]

    def _client_switch_held(host_id: str) -> bool:
        state = client_states.get(host_id)
        return state is not None and state.automatic is not None

    # Last external-load result per host, written only by _probe_all_hosts. /v1/nodes serves
    # this instead of probing inline so a slow host (`lms ps --host` can take its full timeout)
    # never delays the dashboard's request; a host not probed yet reports "unavailable".
    external_loads: dict[str, ExternalLoadStatus] = {}

    async def _probe_unhealthy_router_models(
        host: HostInfo,
        backend: ChatBackend,
        states: Sequence[RouterModelState],
        epoch: object,
    ) -> None:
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
                or backends_by_id.get(host.host_id) is not backend
            ):
                return
            allowed = current.capabilities.allowed_models
            if allowed is not None and entry.id not in allowed:
                continue
            if lease_book.is_held(host.host_id, _lease_now()):
                return
            probe_now = _health_now()
            if not health_monitor.is_healthy(host.host_id, probe_now):
                return
            if current.in_flight >= current.effective_max_concurrent_requests(entry.id):
                continue

            trial_owned = False
            reserved_host: HostInfo | None = None
            try:
                if not _health_of(host).claim_unhealthy_model_trial(
                    host.host_id, entry.id, probe_now
                ):
                    continue
                trial_owned = True

                live = next((h for h in registry.hosts() if h.host_id == host.host_id), None)
                if (
                    live is None
                    or live is not current
                    or _router_swap_blocks(live, entry.id)
                    or live.capabilities.swap_mode != "router"
                    or backends_by_id.get(host.host_id) is not backend
                    or lease_book.is_held(host.host_id, _lease_now())
                ):
                    continue
                try:
                    _reserve_model_slot(live, entry.id)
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
                    probe_outcome = "loading" if _is_loading_response_error(exc) else "failure"
                except TimeoutError:
                    probe_outcome = "failure"
                except Exception:
                    probe_outcome = "failure"
                else:
                    probe_outcome = "success" if _is_healthy_probe_completion(result) else "failure"

                after = next((h for h in registry.hosts() if h.host_id == host.host_id), None)
                if (
                    after is None
                    or after is not reserved_host
                    or after.capabilities.swap_mode != "router"
                    or backends_by_id.get(host.host_id) is not backend
                    or lease_book.is_held(host.host_id, _lease_now())
                ):
                    _health_of(host).release_model_trial(host.host_id, entry.id)
                    trial_owned = False
                    return

                if probe_outcome == "loading":
                    _health_of(host).release_model_trial(host.host_id, entry.id)
                else:
                    _health_of(host).record_model_probe(
                        host.host_id,
                        entry.id,
                        healthy=probe_outcome == "success",
                        at=_health_now(),
                    )
                trial_owned = False
            finally:
                if reserved_host is not None:
                    _release_model_slot(reserved_host, entry.id)
                if trial_owned:
                    _health_of(host).release_model_trial(host.host_id, entry.id)

    def _silence_check(host: HostInfo) -> SilenceCheck | None:
        """The check for a chat on this client node, or ``None`` when it has no status to read."""
        targets = _route_for(host.host_id, host.capabilities).read_targets()
        if not targets or not hasattr(
            _backend_at(host.host_id, host.capabilities, targets[0].url), "get_status"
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
            route = routes.get(host.host_id)
            # No address left to try means every one failed: that is a miss, not a skip.
            targets = [] if route is None else route.read_targets()
            for target in targets:
                get_status = getattr(
                    _backend_at(host.host_id, current.capabilities, target.url),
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
            book=node_chats,
            read_status=read_status,
            clock=silence_now,
            sleep=silence_wait,
        )

    async def _check_route_leg(host: HostInfo, backend: ChatBackend) -> ProbeOutcome:
        get_capabilities = getattr(backend, "get_capabilities", None)
        try:
            if get_capabilities is not None:
                snapshot = await get_capabilities()
                if snapshot is None:
                    return "down"
                return "up" if _answers_as_node(host, snapshot) else "wrong_node"
            health = await backend.check_health()
        except NodeAuthenticationError:
            return "auth_refused"
        except BackendError:
            return "down"
        return "up" if health.healthy else "down"

    async def _probe_node_routes(host: HostInfo) -> None:
        """Check each address of a node, so the route can fall back and come back.

        A node with one trusted address has nothing to decide; one without a target is probed
        so it can be trusted again once it answers correctly.
        """
        route = _route_for(host.host_id, host.capabilities)
        if not route.needs_probe():
            return
        legs = route.probe_targets()

        async def probe_leg(kind: Literal["lan", "tailscale"]) -> None:
            ticket = route.begin_probe(kind)
            if ticket is None:
                return
            backend = _backend_at(host.host_id, host.capabilities, ticket.url)
            outcome = await _check_route_leg(host, backend)
            if not route.finish_probe(ticket, outcome):
                health_logger.debug(
                    "ignored stale %s route probe %d for %s", kind, ticket.number, host.host_id
                )

        await asyncio.gather(*(probe_leg(leg.kind) for leg in legs))

    async def _probe_one_host(host: HostInfo) -> dict[str, object]:
        if not host.capabilities.enabled:
            return {"id": host.host_id, "healthy": False, "detail": "node disabled"}
        await _probe_node_routes(host)
        if _is_client_host(host):
            return await _sync_client_host(host)
        try:
            backend, route_target = _backend_and_target(host.host_id, host.capabilities)
        except NodeUnroutableError as exc:
            now = _health_now()
            _health_of(host).record_probe(host.host_id, False, now)
            external_loads[host.host_id] = ExternalLoadStatus(
                available=False, status=None, queued=None, checked_at=now
            )
            return {"id": host.host_id, "healthy": False, "detail": str(exc)}
        health = await backend.check_health()
        now = _health_now()
        _health_of(host).record_probe(host.host_id, health.healthy, now)
        if host.capabilities.swap_mode == "router":
            list_states = getattr(backend, "list_model_states", None)
            epoch = (
                object()
                if _router_autoload_models(host).intersection(host.in_flight_by_model)
                else host.router_inventory_epoch
            )
            states = await list_states() if list_states is not None else None
            if host.router_inventory_epoch is epoch:
                _sync_router_models(host, states)
            if list_states is not None and host.capabilities.allowed_models is None:
                _remember_model_inventory(
                    host, None if states is None else _servable_models(states)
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
            probe_models_fn = getattr(external_load_probe, "probe_models", None)
            if probe_models_fn is not None:
                external_loads[host.host_id] = await probe_models_fn(
                    host.host_id, route_target.url, slot_models, now
                )
            else:
                external_loads[host.host_id] = ExternalLoadStatus(
                    available=False, status=None, queued=None, checked_at=now
                )
            if (
                health.healthy
                and health_monitor.is_healthy(host.host_id, now)
                and states is not None
            ):
                await _probe_unhealthy_router_models(host, backend, states, epoch)
        else:
            router_models.pop(host.host_id, None)
            router_models_available.discard(host.host_id)
            external_loads[host.host_id] = await external_load_probe.probe(
                host.host_id, route_target.url, now
            )
            if (
                health.healthy
                and host.capabilities.allowed_models is None
                and _inventory_readers(host, backend) != (None, None)
            ):
                # Not awaited: /health/ready answers on health alone, and a host whose inventory
                # stalls must not hold the poll tick of every other host.
                _refresh_model_inventory(host, backend)
        return {"id": host.host_id, "healthy": health.healthy, "detail": health.detail}

    async def _probe_all_hosts() -> list[dict[str, object]]:
        """Probe every registered host once, recording results into health_monitor and
        external_load_probe. Shared by the background poll loop below (continuous) and
        /health/ready (on demand, only while the poller has no complete round to serve) so
        health state never depends on which of the two — or whether either — happens to run
        (see docs/adr/0006-background-health-poller.md and
        docs/adr/0032-guard-metrics-and-serve-readiness-from-the-poller.md).

        Hosts are probed concurrently, not sequentially: each backend's check_health() is
        already individually bounded (see health_timeout in llamaserver.py/lmstudio.py), but
        one dead-on-arrival host still shouldn't delay every other host's probe behind it —
        with N unreachable hosts, a sequential loop pays N times the per-host timeout instead
        of paying it once.
        """
        _prune_backend_cache()
        reports = list(await asyncio.gather(*(_probe_one_host(host) for host in registry.hosts())))
        alert_now = datetime.now(UTC)
        alert_evaluator.evaluate(
            metrics_registry.snapshot(alert_now, registry, scheduling_queue), alert_now
        )
        return reports

    # The background poller's newest complete round, served by /health/ready so a
    # readiness check sends no traffic to the backends (ADR 0032). None until the first
    # round finishes, after a round fails, and whenever the poller is not running:
    # /health/ready then probes on demand.
    latest_poll_reports: list[dict[str, object]] | None = None

    async def _health_poll_loop(interval: float) -> None:
        nonlocal latest_poll_reports
        try:
            while True:
                try:
                    latest_poll_reports = await _probe_all_hosts()
                except Exception:
                    # One bad tick (a host timing out, an unexpected error) must not kill the
                    # loop — that would silently reintroduce the exact bug this poller fixes.
                    latest_poll_reports = None
                    health_logger.exception("background health poll tick failed; retrying")
                await asyncio.sleep(interval)
        finally:
            latest_poll_reports = None

    @contextlib.asynccontextmanager
    async def _lifespan(_app: FastAPI) -> AsyncIterator[None]:
        task: asyncio.Task[None] | None = None
        if health_poll_interval is not None:
            task = asyncio.create_task(_health_poll_loop(health_poll_interval))
        try:
            yield
        finally:
            if task is not None:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            switches = list(automatic_tasks)
            for switch in switches:
                switch.cancel()
            await asyncio.gather(*switches, return_exceptions=True)
            reads = [
                read
                for read in model_inventory_reads.values()
                if read.get_loop() is asyncio.get_running_loop()
            ]
            for read in reads:
                read.cancel()
            await asyncio.gather(*reads, return_exceptions=True)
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

    check_max_body_bytes(max_request_body_bytes)
    # Added before the two middlewares below, so it runs inside them: auth answers first,
    # and a 413 is still logged and counted.
    app.add_middleware(RequestBodyLimitMiddleware, max_body_bytes=max_request_body_bytes)

    @app.middleware("http")
    async def log_requests(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        request_id = request.headers.get("x-request-id") or uuid.uuid4().hex
        request.state.request_id = request_id
        start = time.perf_counter()

        response = await call_next(request)

        latency_ms = (time.perf_counter() - start) * 1000
        response.headers["X-Request-ID"] = request_id
        access_logger.info(
            "request_id=%s method=%s path=%s status=%d latency_ms=%.2f",
            request_id,
            request.method,
            request.url.path,
            response.status_code,
            latency_ms,
        )
        metrics_registry.record_request(
            _route_template(app.router.routes, request.scope),
            response.status_code,
            latency_ms,
            datetime.now(UTC),
        )
        return response

    @app.middleware("http")
    async def enforce_auth(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        path = request.url.path
        if path == "/v1/nodes/announce" and (auth_enabled or node_token is not None):
            auth_header = request.headers.get("authorization", "")
            token = (
                auth_header.removeprefix("Bearer ") if auth_header.startswith("Bearer ") else None
            )
            node_ok = (
                token is not None
                and node_token is not None
                and hmac.compare_digest(token.encode(), node_token.encode())
            )
            if node_ok:
                audit_logger.info(
                    "client_id=%s method=%s path=%s outcome=%s reason=%s",
                    "node-client",
                    request.method,
                    path,
                    "allowed",
                    "ok",
                )
                request.state.audit_client_id = "node-client"
                return await call_next(request)
            identity = None
            if key_store is not None and token is not None:
                identity = key_store.authenticate(token, datetime.now(UTC))
                if (
                    identity is not None
                    and key_store.authorize(identity, request.method, path) is Authorization.ALLOWED
                ):
                    audit_logger.info(
                        "client_id=%s method=%s path=%s outcome=%s reason=%s",
                        identity.client_id,
                        request.method,
                        path,
                        "allowed",
                        "ok",
                    )
                    request.state.audit_client_id = identity.client_id
                    return await call_next(request)
            if token is None:
                reason = "missing_token"
            elif identity is None:
                reason = "invalid_token"
            else:
                reason = "path_not_allowed"
            audit_logger.info(
                "client_id=%s method=%s path=%s outcome=%s reason=%s",
                identity.client_id if identity is not None else "unknown",
                request.method,
                path,
                "blocked",
                reason,
            )
            return _error_response(
                403,
                "missing or invalid bearer token",
                "invalid_request_error",
                "invalid_bearer",
            )

        if not auth_enabled:
            return await call_next(request)
        assert key_store is not None  # enforced by the create_app entry check above

        if path in AUTH_EXEMPT_PATHS:
            return await call_next(request)

        auth_header = request.headers.get("authorization", "")
        token = auth_header.removeprefix("Bearer ") if auth_header.startswith("Bearer ") else None

        if (
            path == METRICS_PATH
            and metrics_token is not None
            and token is not None
            and hmac.compare_digest(token.encode(), metrics_token.encode())
        ):
            audit_logger.info(
                "client_id=%s method=%s path=%s outcome=%s reason=%s",
                "metrics-scraper",
                request.method,
                path,
                "allowed",
                "ok",
            )
            return await call_next(request)

        identity = key_store.authenticate(token, datetime.now(UTC)) if token else None

        if identity is None:
            reason = "missing_token" if token is None else "invalid_token"
            audit_logger.info(
                "client_id=%s method=%s path=%s outcome=%s reason=%s",
                "unknown",
                request.method,
                path,
                "blocked",
                reason,
            )
            return _error_response(
                401, "missing or invalid API key", "invalid_request_error", reason
            )

        authorization = key_store.authorize(identity, request.method, path)
        if authorization is not Authorization.ALLOWED:
            audit_logger.info(
                "client_id=%s method=%s path=%s outcome=%s reason=%s",
                identity.client_id,
                request.method,
                path,
                "blocked",
                authorization.value,
            )
            message = (
                "client is not authorized for this path"
                if authorization is Authorization.PATH_NOT_ALLOWED
                else "client role is not authorized for this method and path"
            )
            return _error_response(403, message, "invalid_request_error", authorization.value)

        audit_logger.info(
            "client_id=%s method=%s path=%s outcome=%s reason=%s",
            identity.client_id,
            request.method,
            path,
            "allowed",
            "ok",
        )
        return await call_next(request)

    @app.exception_handler(RequestValidationError)
    async def on_validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
        # Drop "input" and "ctx": request bodies may carry credentials (for
        # example a typed node address URL), and this response must not echo
        # submitted values back.
        errors = [
            {key: item for key, item in err.items() if key not in ("input", "ctx")}
            for err in exc.errors()
        ]
        return _error_response(400, str(errors), "invalid_request_error", "invalid_request")

    @app.exception_handler(BackendTimeoutError)
    async def on_backend_timeout(request: Request, exc: BackendTimeoutError) -> JSONResponse:
        return _error_response(504, str(exc), "backend_error", "backend_timeout")

    @app.exception_handler(BackendDeliveryUncertainError)
    async def on_backend_delivery_uncertain(
        request: Request, exc: BackendDeliveryUncertainError
    ) -> JSONResponse:
        return _error_response(502, str(exc), "backend_error", "backend_delivery_uncertain")

    @app.exception_handler(BackendError)
    async def on_backend_error(request: Request, exc: BackendError) -> JSONResponse:
        return _error_response(503, str(exc), "backend_error", "backend_unavailable")

    @app.exception_handler(NoAvailableBackendError)
    async def on_no_available_backend(
        request: Request, exc: NoAvailableBackendError
    ) -> JSONResponse:
        return _error_response(503, str(exc), "backend_error", "no_available_backend")

    @app.exception_handler(HostNotRegisteredError)
    async def on_host_not_registered(request: Request, exc: HostNotRegisteredError) -> JSONResponse:
        return _error_response(404, str(exc), "invalid_request_error", "host_not_registered")

    @app.exception_handler(ModelNotAvailableError)
    async def on_model_not_available(request: Request, exc: ModelNotAvailableError) -> JSONResponse:
        return _error_response(400, str(exc), "invalid_request_error", "model_not_available")

    @app.exception_handler(ModelCapacityExceededError)
    async def on_model_capacity_exceeded(
        request: Request, exc: ModelCapacityExceededError
    ) -> JSONResponse:
        return _error_response(503, str(exc), "backend_error", "model_capacity_exceeded")

    @app.exception_handler(ModelLoadingError)
    async def on_model_loading(request: Request, exc: ModelLoadingError) -> JSONResponse:
        return JSONResponse(
            status_code=503,
            headers={"Retry-After": str(exc.retry_after_s)},
            content={
                "error": {
                    "message": str(exc),
                    "type": "backend_error",
                    "code": "model_loading",
                }
            },
        )

    @app.exception_handler(QueueFullError)
    async def on_queue_full(request: Request, exc: QueueFullError) -> JSONResponse:
        return JSONResponse(
            status_code=429,
            headers={"Retry-After": str(QUEUE_FULL_RETRY_AFTER_S)},
            content={
                "error": {
                    "message": str(exc),
                    "type": "rate_limit_error",
                    "code": "queue_full",
                }
            },
        )

    @app.exception_handler(LeaseRefusedError)
    async def on_lease_refused(request: Request, exc: LeaseRefusedError) -> JSONResponse:
        extra: dict[str, object] = {}
        if exc.reason is not None:
            extra = {"reason": exc.reason, "waitable": exc.waitable}
        return _error_response(409, str(exc), "invalid_request_error", "lease_refused", **extra)

    @app.exception_handler(LeaseInvalidError)
    async def on_lease_invalid(request: Request, exc: LeaseInvalidError) -> JSONResponse:
        return _error_response(400, str(exc), "invalid_request_error", "lease_invalid")

    @app.exception_handler(LeaseNotHeldError)
    async def on_lease_not_held(request: Request, exc: LeaseNotHeldError) -> JSONResponse:
        return _error_response(403, str(exc), "invalid_request_error", "lease_not_held")

    @app.exception_handler(LeaseEndedError)
    async def on_lease_ended(request: Request, exc: LeaseEndedError) -> JSONResponse:
        return _error_response(409, str(exc), "invalid_request_error", "lease_ended")

    @app.exception_handler(LeaseNotFoundError)
    async def on_lease_not_found(request: Request, exc: LeaseNotFoundError) -> JSONResponse:
        return _error_response(404, str(exc), "invalid_request_error", "lease_not_found")

    @app.post("/v1/nodes/register")
    async def register_node(payload: NodeRegistrationBody) -> dict[str, str]:
        registry.register(
            payload.host_id,
            HostCapabilities(
                backend_type=payload.backend_type,
                context_window=payload.context_window,
                base_url=payload.base_url,
                allowed_models=payload.allowed_models,
                memory_budget_gb=payload.memory_budget_gb,
                model_sizes_gb=payload.model_sizes_gb,
                model_aliases=payload.model_aliases,
                position=payload.position,
                model_limits=_to_model_limits(payload.model_limits),
                swap_mode=payload.swap_mode,
                discovery=payload.discovery,
                addresses=_to_addresses(payload.addresses, "operator"),
                enabled=payload.enabled,
            ),
            HostCapacity(max_concurrent_requests=payload.max_concurrent_requests),
            at=datetime.now(UTC),
        )
        if payload.swap_mode != "router":
            router_models.pop(payload.host_id, None)
            router_models_available.discard(payload.host_id)
        # An operator's change is answered only once it is on disk; heartbeats and poll
        # rounds never wait for the disk.
        await registry.flush()
        return {"status": "registered"}

    @app.post("/v1/nodes/announce", status_code=202, response_model=None)
    async def announce_node(
        payload: NodeAnnounceRequest, request: Request
    ) -> dict[str, str] | JSONResponse:
        now = datetime.now(UTC)
        try:
            existing = registry.get(payload.node_id)
        except HostNotRegisteredError:
            existing = None
        if existing is not None and existing.capabilities.discovery != "client":
            # A node the operator registered keeps its backend and address until the operator
            # changes them; an announce may only create or refresh a client-discovered node.
            audit_logger.info(
                "client_id=%s method=%s path=%s outcome=%s reason=%s node_id=%r",
                getattr(request.state, "audit_client_id", "unknown"),
                request.method,
                request.url.path,
                "blocked",
                "not_client_discovered",
                payload.node_id,
            )
            return _error_response(
                409,
                f"node {payload.node_id!r} is registered with discovery "
                f'"{existing.capabilities.discovery}"; only a node with discovery "client" '
                "accepts an announce",
                "invalid_request_error",
                "node_not_client_discovered",
            )

        operator_addresses = (
            _addresses_from(existing.capabilities.addresses, "operator")
            if existing is not None
            else None
        )
        addresses = merge_addresses(
            operator_addresses, _to_addresses(payload.addresses, "announced")
        )
        capabilities = (
            replace(
                existing.capabilities,
                backend_type="client",
                base_url=payload.base_url,
                discovery="client",
                addresses=addresses,
            )
            if existing is not None
            else HostCapabilities(
                backend_type="client",
                context_window=4096,
                base_url=payload.base_url,
                discovery="client",
                addresses=addresses,
            )
        )
        capacity = (
            existing.capacity if existing is not None else HostCapacity(max_concurrent_requests=1)
        )
        if existing is not None and existing.capabilities.base_url != payload.base_url:
            client_states.pop(payload.node_id, None)
        registry.register(payload.node_id, capabilities, capacity, at=now)
        host = registry.get(payload.node_id)
        await _sync_client_host(host, force_capabilities=True)
        await registry.flush()
        return {
            "status": "accepted",
            "node_id": payload.node_id,
            "catalog_revision": payload.catalog_revision,
        }

    @app.patch("/v1/nodes/{host_id:path}")
    async def update_node(host_id: str, payload: NodeUpdateBody) -> dict[str, str]:
        existing = registry.get(host_id)
        fields = payload.model_dump(exclude_unset=True)
        if fields.get("enabled") is None:
            fields.pop("enabled", None)
        operator_addresses = (
            _to_addresses(payload.addresses, "operator")
            if "addresses" in fields
            else _addresses_from(existing.capabilities.addresses, "operator")
        )
        base_url_changed = fields.get("base_url", existing.capabilities.base_url) != (
            existing.capabilities.base_url
        )
        announced_addresses = (
            None
            if base_url_changed
            else _addresses_from(existing.capabilities.addresses, "announced")
        )
        capabilities = replace(
            existing.capabilities,
            **{k: v for k, v in fields.items() if k in _NODE_CAPABILITY_FIELDS},
            addresses=merge_addresses(operator_addresses, announced_addresses),
        )
        capacity = replace(
            existing.capacity,
            **{k: v for k, v in fields.items() if k in _NODE_CAPACITY_FIELDS},
        )
        registry.register(host_id, capabilities, capacity, at=datetime.now(UTC))
        if capabilities.swap_mode != "router":
            router_models.pop(host_id, None)
            router_models_available.discard(host_id)
        await registry.flush()
        return {"status": "updated"}

    @app.post("/v1/nodes/{host_id:path}/heartbeat")
    async def heartbeat_node(host_id: str) -> dict[str, str]:
        registry.heartbeat(host_id, at=datetime.now(UTC))
        return {"status": "ok"}

    @app.delete("/v1/nodes/{host_id:path}")
    async def deregister_node(host_id: str) -> dict[str, str]:
        registry.deregister(host_id)
        _prune_backend_cache()
        health_monitor.forget(host_id)
        await registry.flush()
        return {"status": "deregistered"}

    def _lease_body(
        lease: NodeLease,
        now: datetime,
        *,
        include_token: bool,
        ready: bool = True,
        state: str | None = None,
        transition: dict[str, object] | None = None,
    ) -> dict[str, object]:
        remaining = min(lease.expires_at, lease.hard_expires_at) - now
        body = lease.public_dict(
            include_token=include_token,
            expiring_soon=remaining <= lease_book.settings.expiring_soon,
        )
        body["ready"] = ready
        if state is not None:
            body["state"] = state
        if transition is not None:
            body["transition"] = transition
        return body

    def _resolve_client_switch_target(
        host: HostInfo, requested_model: str | None
    ) -> tuple[str, str] | None:
        state = client_states.get(host.host_id)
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

    async def _start_vacate(lease: NodeLease, host: HostInfo, now: datetime) -> dict[str, object]:
        """Ask a client node to stop its engine for this lease, or drop the lease and refuse."""
        if not _is_client_host(host):
            lease_book.release(lease.token, now)
            raise LeaseRefusedError(
                f"{host.host_id} cannot stop its engine: only nodes run by "
                "llm-home-lab-client can be vacated"
            )
        try:
            backend = _backend_for(host.host_id, host.capabilities)
        except NodeUnroutableError as exc:
            lease_book.release(lease.token, now)
            raise LeaseRefusedError(f"{host.host_id} cannot be reached: {exc}") from exc
        vacate_fn = getattr(backend, "vacate_node", None)
        if vacate_fn is None:
            lease_book.release(lease.token, now)
            raise LeaseRefusedError(f"{host.host_id} cannot stop its engine")
        ttl_s = max(1, int(lease_book.settings.ttl.total_seconds()))
        node_state = client_states.setdefault(host.host_id, _ClientNodeState())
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
                    reason=_WAITABLE_NODE_VACATE_REFUSALS.get(exc.code),
                ) from exc
            except BackendDeliveryUncertainError as exc:
                return await _settle_lost_vacate(lease, host, now, backend, node_state, exc)
            except BackendError as exc:
                lease_book.release(lease.token, now)
                raise LeaseRefusedError(f"node vacate refused on {host.host_id}: {exc}") from exc
            _record_client_status(node_state, client_status)
        return _vacate_lease_body(lease, now, client_status)

    def _vacate_lease_body(
        lease: NodeLease, now: datetime, client_status: ClientStatusSnapshot
    ) -> dict[str, object]:
        return _lease_body(
            lease,
            now,
            include_token=True,
            ready=_vacated_for(client_status, lease.holder),
            state=client_status.state,
            transition=client_status.transition.to_dict() if client_status.transition else None,
        )

    async def _settle_lost_vacate(
        lease: NodeLease,
        host: HostInfo,
        now: datetime,
        backend: ChatBackend,
        node_state: _ClientNodeState,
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
            lease_book.release(lease.token, now)
            raise LeaseRefusedError(
                f"node vacate reply lost on {host.host_id}, and the node refused its status "
                f"read: {exc}"
            ) from exc
        if seen is None:
            health_logger.warning(
                "node vacate reply lost on %s and status unreadable; lease kept unconfirmed",
                host.host_id,
            )
            return _lease_body(
                lease, now, include_token=True, ready=False, state=STATE_VACATE_UNCONFIRMED
            )
        _record_client_status(node_state, seen)
        if seen.holder == lease.holder and seen.state in (NodeState.VACANT, NodeState.DRAINING):
            return _vacate_lease_body(lease, now, seen)
        lease_book.release(lease.token, now)
        raise LeaseRefusedError(
            f"node vacate on {host.host_id} was not taken: its reply was lost and the node "
            f"reports state={seen.state} holder={seen.holder}"
        ) from lost

    async def _vacate_heartbeat(
        lease: NodeLease, now: datetime, backend: ChatBackend, node_state: _ClientNodeState
    ) -> dict[str, object]:
        """Report whether the engine has stopped, and renew the node's holder once it has.

        The caller holds the node's status lock from the read to the renewal, so neither status
        recorded here is older than one a poll recorded meanwhile.
        """
        get_status = getattr(backend, "get_status", None)
        if get_status is None:
            return _lease_body(lease, now, include_token=False, ready=True)
        try:
            client_status: ClientStatusSnapshot | None = await get_status()
        except NodeAuthenticationError:
            return _lease_body(
                lease, now, include_token=False, ready=False, state="authentication_refused"
            )
        if client_status is None:
            return _lease_body(lease, now, include_token=False, ready=False, state="unreachable")
        _record_client_status(node_state, client_status)
        if client_status.holder != lease.holder:
            # The node dropped the holder (abandoned drain, expiry or a restarted node program)
            # and is starting its default model, so the borrowed machine is no longer empty;
            # or it never took a vacate whose reply was lost. Ending the lease stops the
            # wrapped command instead of letting it run beside a model.
            lease_book.release(lease.token, now)
            raise LeaseEndedError(
                f"{lease.host_id} does not hold its engine stopped for {lease.holder} "
                f"(state={client_status.state})"
            )
        is_vacant = _vacated_for(client_status, lease.holder)
        vacate_fn = getattr(backend, "vacate_node", None)
        if is_vacant and vacate_fn is not None:
            ttl_s = max(1, int(lease_book.settings.ttl.total_seconds()))
            try:
                _, renewed = await vacate_fn(holder=lease.holder, ttl_s=ttl_s)
                _record_client_status(node_state, renewed)
                client_status = renewed
            except BackendError as exc:
                health_logger.warning("client vacate renewal failed on %s: %s", lease.host_id, exc)
        return _lease_body(
            lease,
            now,
            include_token=False,
            ready=is_vacant,
            state=client_status.state,
            transition=client_status.transition.to_dict() if client_status.transition else None,
        )

    @app.post("/v1/node-leases", status_code=201)
    async def create_node_lease(payload: NodeLeaseCreateRequest) -> dict[str, object]:
        hosts = await _reservable_hosts(payload.model)
        if payload.host_id is not None and _client_switch_held(payload.host_id):
            raise LeaseRefusedError(
                f"{payload.host_id} is serving an automatic model switch", reason=REFUSAL_SWITCHING
            )
        now = _lease_now()
        ceiling = None if payload.ceiling_s is None else timedelta(seconds=payload.ceiling_s)
        lease = lease_book.reserve(
            holder=payload.holder,
            hosts=hosts,
            host_id=payload.host_id,
            model=payload.model,
            ceiling=ceiling,
            now=now,
            allow_empty_routing=payload.allow_empty_routing,
            vacate=payload.vacate,
        )
        host = registry.get(lease.host_id)
        if lease.vacate:
            return await _start_vacate(lease, host, now)
        if not _is_client_host(host):
            return _lease_body(lease, now, include_token=True, ready=True)

        target = _resolve_client_switch_target(host, payload.model)
        if target is None:
            lease_book.release(lease.token, now)
            raise LeaseRefusedError(
                f"{host.host_id} has no servable model matching {payload.model!r}"
            )
        engine, model_id = target
        try:
            backend = _backend_for(host.host_id, host.capabilities)
        except NodeUnroutableError as exc:
            lease_book.release(lease.token, now)
            raise LeaseRefusedError(f"{host.host_id} cannot be reached: {exc}") from exc
        switch_fn = getattr(backend, "switch_model", None)
        if switch_fn is None:
            return _lease_body(lease, now, include_token=True, ready=True)
        ttl_s = max(1, int(lease_book.settings.ttl.total_seconds()))
        try:
            _, client_status = await switch_fn(
                engine=engine, model=model_id, holder=lease.holder, ttl_s=ttl_s
            )
        except BackendError as exc:
            lease_book.release(lease.token, now)
            raise LeaseRefusedError(f"node switch refused on {host.host_id}: {exc}") from exc

        node_state = client_states.setdefault(host.host_id, _ClientNodeState())
        _record_client_status(node_state, client_status)
        _health_of(host).record_probe(host.host_id, client_status.ready, _health_now())
        is_ready = client_status.ready and client_status.active_model == model_id
        if is_ready and node_state.capabilities is not None:
            _apply_client_capabilities(host.host_id, node_state.capabilities, client_status, now)
        return _lease_body(
            lease,
            now,
            include_token=True,
            ready=is_ready,
            state=client_status.state,
            transition=client_status.transition.to_dict() if client_status.transition else None,
        )

    @app.post("/v1/node-leases/heartbeat")
    async def heartbeat_node_lease(http_request: Request) -> dict[str, object]:
        now = _lease_now()
        lease = lease_book.heartbeat(http_request.headers.get(LEASE_HEADER, ""), now)
        try:
            host = registry.get(lease.host_id)
        except HostNotRegisteredError:
            return _lease_body(lease, now, include_token=False, ready=True)
        if not _is_client_host(host):
            return _lease_body(lease, now, include_token=False, ready=True)

        try:
            backend = _backend_for(host.host_id, host.capabilities)
        except NodeUnroutableError:
            return _lease_body(lease, now, include_token=False, ready=False, state="unreachable")
        node_state = client_states.setdefault(host.host_id, _ClientNodeState())
        if lease.vacate:
            async with node_state.status_lock:
                return await _vacate_heartbeat(lease, now, backend, node_state)
        get_status = getattr(backend, "get_status", None)
        if get_status is None:
            return _lease_body(lease, now, include_token=False, ready=True)
        try:
            client_status: ClientStatusSnapshot | None = await get_status()
        except NodeAuthenticationError:
            return _lease_body(
                lease, now, include_token=False, ready=False, state="authentication_refused"
            )
        if client_status is None:
            return _lease_body(lease, now, include_token=False, ready=False, state="unreachable")
        _record_client_status(node_state, client_status)
        target = _resolve_client_switch_target(host, lease.requested_model)
        target_model = target[1] if target is not None else lease.requested_model
        is_ready = client_status.ready and (
            target_model is None or client_status.active_model == target_model
        )
        if is_ready:
            _health_of(host).record_probe(host.host_id, True, _health_now())
            if node_state.capabilities is not None:
                _apply_client_capabilities(
                    host.host_id, node_state.capabilities, client_status, now
                )
            switch_fn = getattr(backend, "switch_model", None)
            if (
                switch_fn is not None
                and client_status.active_engine
                and client_status.active_model
                and client_status.holder == lease.holder
            ):
                ttl_s = max(1, int(lease_book.settings.ttl.total_seconds()))
                try:
                    _, renewed = await switch_fn(
                        engine=client_status.active_engine,
                        model=client_status.active_model,
                        holder=lease.holder,
                        ttl_s=ttl_s,
                    )
                    _record_client_status(node_state, renewed)
                    client_status = renewed
                except BackendError as exc:
                    health_logger.warning("client TTL renewal failed on %s: %s", host.host_id, exc)
        return _lease_body(
            lease,
            now,
            include_token=False,
            ready=is_ready,
            state=client_status.state,
            transition=client_status.transition.to_dict() if client_status.transition else None,
        )

    async def _release_client_holder(host_id: str, holder: str, *, force: bool) -> None:
        try:
            host = registry.get(host_id)
        except HostNotRegisteredError:
            return
        if not _is_client_host(host):
            return
        try:
            backend = _backend_for(host.host_id, host.capabilities)
        except NodeUnroutableError as exc:
            health_logger.warning("client holder release skipped on %s: %s", host_id, exc)
            return
        release_fn = getattr(backend, "release_holder", None)
        if release_fn is None:
            return
        try:
            await release_fn(holder=holder, force=force)
        except BackendError as exc:
            health_logger.warning("client holder release failed on %s: %s", host_id, exc)

    @app.delete("/v1/node-leases")
    async def release_node_lease(http_request: Request) -> dict[str, str]:
        lease = lease_book.release(http_request.headers.get(LEASE_HEADER, ""), _lease_now())
        await _release_client_holder(lease.host_id, lease.holder, force=False)
        return {"status": "released"}

    @app.post("/v1/node-leases/force-release")
    async def force_release_node_lease(payload: NodeLeaseForceReleaseRequest) -> dict[str, str]:
        lease = lease_book.force_release(payload.host_id, _lease_now())
        await _release_client_holder(lease.host_id, lease.holder, force=True)
        return {"status": "force_released"}

    def _lease_runtime_leased_host(token: str) -> HostInfo:
        try:
            lease = lease_book.require(token, _lease_now())
        except LeaseEndedError:
            raise LeaseEndedError("lease has ended") from None
        return registry.get(lease.host_id)

    def _lease_runtime_client_models(host: HostInfo) -> dict[str, tuple[int, int]] | None:
        if host.capabilities.backend_type != "client":
            return None
        state = client_states.get(host.host_id)
        if state is None or state.capabilities is None:
            return {}
        discovered: dict[str, tuple[int, int]] = {}
        for entry in state.capabilities.models:
            if entry.engine != "llama-cpp" or not entry.weights_present:
                continue
            slots = max(1, entry.parallel)
            per_slot_ctx = entry.context_window // slots if entry.context_window > 0 else 0
            discovered[entry.id] = (slots, per_slot_ctx)
        return discovered

    def _lease_runtime_target(
        http_request: Request,
    ) -> tuple[HostInfo, LlamaCPPServerBackend | NodeClientBackend, str, Callable[[], None]]:
        tokens = set(http_request.headers.getlist(LEASE_HEADER))
        if len(tokens) > 1:
            raise LeaseNotHeldError("conflicting lease headers")
        token = next(iter(tokens), "")
        host = _lease_runtime_leased_host(token)
        if host.capabilities.backend_type == "client":
            state = client_states.get(host.host_id)
            if (
                state is None
                or state.status is None
                or not state.status.ready
                or state.status.active_engine not in ("llama-cpp", "splash")
            ):
                raise BackendError(
                    "this route requires a leased llama-server router or splash engine"
                )
            active_engine = state.status.active_engine
        elif (
            host.capabilities.backend_type != "llamaserver"
            or host.capabilities.swap_mode != "router"
        ):
            raise BackendError("this route requires a leased llama-server router")
        else:
            active_engine = "llama-cpp"
        backend = _backend_for(host.host_id, host.capabilities)
        if not isinstance(backend, LlamaCPPServerBackend | NodeClientBackend):
            raise BackendError("leased backend does not support this route")
        if active_engine == "splash" and not isinstance(backend, NodeClientBackend):
            raise BackendError("leased backend does not support Splash on this route")

        def check_lease() -> None:
            if _lease_runtime_leased_host(token) is not host:
                raise BackendError("leased node registration changed during the request")

        return host, backend, active_engine, check_lease

    @app.get("/v1/lease/runtime")
    async def lease_runtime(http_request: Request, response: Response) -> dict[str, object]:
        host, backend, active_engine, check_lease = _lease_runtime_target(http_request)
        if active_engine == "splash" and isinstance(backend, NodeClientBackend):
            splash_attestation = await backend.attest_splash(check_lease)
            state = client_states.get(host.host_id)
            entry = (
                state.capabilities.find_engine_model("splash", splash_attestation.model_name)
                if state is not None and state.capabilities is not None
                else None
            )
            response.headers["Cache-Control"] = "no-store"
            return splash_runtime_body(
                host,
                splash_attestation,
                lease_gateway_build,
                lease_book.settings,
                aliases=entry.aliases if entry is not None else (),
            )

        client_models = _lease_runtime_client_models(host)
        allowed = host.capabilities.allowed_models
        if client_models is not None:
            aliases = CANONICAL_MODEL_ALIASES.intersection(client_models)
            if allowed is not None:
                aliases = aliases.intersection(allowed)
            autoload_models = set(aliases)
        else:
            aliases = (
                CANONICAL_MODEL_ALIASES
                if allowed is None
                else CANONICAL_MODEL_ALIASES.intersection(allowed)
            )
            autoload_models = _router_autoload_models(host)
        attestation = await backend.attest_router(set(aliases), check_lease)
        response.headers["Cache-Control"] = "no-store"
        return runtime_body(
            host,
            attestation,
            lease_gateway_build,
            lease_book.settings,
            autoload_models,
            client_models=client_models,
        )

    @app.post("/v1/lease/input-tokens", response_model=None)
    async def lease_input_tokens(
        http_request: Request, response: Response
    ) -> dict[str, object] | JSONResponse:
        host, backend, active_engine, check_lease = _lease_runtime_target(http_request)
        try:
            payload = ChatCompletionRequest.model_validate_json(await http_request.body())
        except ValidationError:
            return _error_response(
                400, "invalid chat completion payload", "invalid_request_error", "invalid_request"
            )
        check_lease()
        allowed = host.capabilities.allowed_models
        if active_engine == "splash" and isinstance(backend, NodeClientBackend):
            if allowed is not None and payload.model not in allowed:
                raise ModelNotAvailableError(
                    "requested model is not enabled for lease runtime on the leased node"
                )
            state = client_states.get(host.host_id)
            entry = (
                state.capabilities.find_model(payload.model)
                if state is not None and state.capabilities is not None
                else None
            )
            if entry is not None and entry.engine == "splash" and entry.weights_present:
                canonical_model = entry.id
            elif (
                state is not None
                and state.status is not None
                and payload.model == state.status.active_model
            ):
                canonical_model = payload.model
            else:
                raise ModelNotAvailableError(
                    "requested model is not enabled for lease runtime on the leased node"
                )
            try:
                count = await backend.count_splash_input_tokens(
                    payload, canonical_model, check_lease
                )
            except ModelNotResidentError as exc:
                return _error_response(409, str(exc), "invalid_request_error", "model_not_resident")
            response.headers["Cache-Control"] = "no-store"
            return {"host_id": host.host_id, "model": payload.model, "input_tokens": count}

        client_models = _lease_runtime_client_models(host)
        if (
            payload.model not in CANONICAL_MODEL_ALIASES
            or (allowed is not None and payload.model not in allowed)
            or (client_models is not None and payload.model not in client_models)
        ):
            raise ModelNotAvailableError(
                "requested model is not enabled for lease runtime on the leased node"
            )
        try:
            count = await backend.count_input_tokens(payload, check_lease)
        except ModelNotResidentError as exc:
            return _error_response(409, str(exc), "invalid_request_error", "model_not_resident")
        response.headers["Cache-Control"] = "no-store"
        return {"host_id": host.host_id, "model": payload.model, "input_tokens": count}

    @app.get("/v1/nodes")
    async def list_nodes() -> dict[str, list[dict[str, object]]]:
        at = _health_now()
        lease_at = _lease_now()
        # sorted() is stable, so unpositioned nodes keep registration order after positioned ones.
        hosts = sorted(
            registry.hosts(),
            key=lambda h: (h.capabilities.position is None, h.capabilities.position or 0),
        )
        unprobed = ExternalLoadStatus(available=False, status=None, queued=None, checked_at=at)
        return {
            "nodes": [
                {
                    "host_id": host.host_id,
                    "backend_type": host.capabilities.backend_type,
                    "context_window": host.capabilities.context_window,
                    "effective_context_window": host.effective_context_window(),
                    "base_url": host.capabilities.base_url,
                    "addresses": _serialize_addresses(host.capabilities.addresses),
                    "allowed_models": host.capabilities.allowed_models,
                    "memory_budget_gb": host.capabilities.memory_budget_gb,
                    "model_sizes_gb": host.capabilities.model_sizes_gb,
                    "model_aliases": host.capabilities.model_aliases,
                    "model_limits": _serialize_model_limits(host.capabilities.model_limits),
                    "swap_mode": host.capabilities.swap_mode,
                    "discovery": host.capabilities.discovery,
                    "enabled": host.capabilities.enabled,
                    "route": _route_for(host.host_id, host.capabilities).snapshot(),
                    "client_state": _serialize_client_state(host),
                    "models": _serialize_node_models(host, at),
                    "position": host.capabilities.position,
                    "max_concurrent_requests": host.capacity.max_concurrent_requests,
                    "effective_max_concurrent_requests": host.effective_max_concurrent_requests(),
                    "in_flight": host.in_flight,
                    "in_flight_by_model": dict(host.in_flight_by_model),
                    "model_throughput": _serialize_model_throughput(host, at),
                    "last_seen": host.last_seen.isoformat(),
                    "status": _node_status(host.host_id, at),
                    "health": _node_health(host.host_id),
                    "external_load": {
                        "available": load.available,
                        "status": load.status,
                        "queued": load.queued,
                        "total_slots": load.total_slots,
                        "busy_slots": load.busy_slots,
                    },
                    "throughput": {
                        "window_s": completion_log.window.total_seconds(),
                        "tasks_per_hour": completion_log.tasks_per_hour(host.host_id, at),
                        "tasks_per_hour_per_slot": completion_log.tasks_per_hour_per_slot(
                            host.host_id, at, load.total_slots
                        ),
                    },
                    "lease": lease_book.view(host.host_id, lease_at),
                }
                for host in hosts
                for load in [external_loads.get(host.host_id, unprobed)]
            ]
        }

    @app.get("/v1/capacity")
    async def get_capacity(http_request: Request, model: str | None = None) -> dict[str, int]:
        at = _health_now()
        if model is None:
            total = sum(
                host.capacity.max_concurrent_requests
                for host in registry.hosts()
                if _node_status(host.host_id, at) == "online"
            )
            return {"total_max_concurrent_requests": total}

        token = http_request.headers.get(LEASE_HEADER)

        def _live_own_lease(now: datetime) -> NodeLease | None:
            if not token:
                return None
            try:
                return lease_book.require(token, now)
            except (LeaseNotHeldError, LeaseEndedError):
                return None

        def _counts_for_caller(host_id: str, now: datetime, own_lease: NodeLease | None) -> bool:
            if own_lease is not None and own_lease.host_id == host_id:
                return True
            return not lease_book.is_held(host_id, now)

        lease_at = _lease_now()
        own_lease = _live_own_lease(lease_at)
        online_eligible = [
            host
            for host in registry.hosts()
            if _node_status(host.host_id, at) == "online"
            and _counts_for_caller(host.host_id, lease_at, own_lease)
            and _is_host_model_healthy(host, model, at)
        ]
        capable, _budget_blocked = await _model_capable_hosts(
            model, hosts=online_eligible, require_known=True
        )
        at = _health_now()
        lease_at = _lease_now()
        own_lease = _live_own_lease(lease_at)
        current_hosts = registry.hosts()
        total = sum(
            host.effective_max_concurrent_requests(model)
            for host in capable
            if any(host is current for current in current_hosts)
            and _node_status(host.host_id, at) == "online"
            and _counts_for_caller(host.host_id, lease_at, own_lease)
            and _is_host_model_healthy(host, model, at)
        )
        return {"total_max_concurrent_requests": total}

    @app.get("/v1/alerts")
    async def list_alerts() -> dict[str, list[dict[str, object]]]:
        return {
            "alerts": [
                {
                    "rule_name": event.rule_name,
                    "severity": event.severity,
                    "state": event.state,
                    "value": event.value,
                    "threshold_value": event.threshold_value,
                    "runbook_url": event.runbook_url,
                    "at": event.at.isoformat(),
                }
                for event in alert_evaluator.current_state()
            ]
        }

    @app.get("/v1/activity", response_model=None)
    async def list_activity(
        limit: int = 50,
        model: str | None = None,
        client: str | None = None,
        max_age_s: int | None = None,
    ) -> JSONResponse | dict[str, object]:
        if limit < 1:
            return _error_response(
                400, "limit must be >= 1", "invalid_request_error", "invalid_request"
            )
        if limit > activity_log.max_entries:
            limit = activity_log.max_entries
        if max_age_s is not None and not 1 <= max_age_s <= MAX_ACTIVITY_AGE_S:
            return _error_response(
                400,
                f"max_age_s must be between 1 and {MAX_ACTIVITY_AGE_S}",
                "invalid_request_error",
                "invalid_request",
            )
        max_age = None if max_age_s is None else timedelta(seconds=max_age_s)
        at = _health_now()
        records = activity_log.recent(
            limit=limit,
            model=model,
            client=client,
            max_age=max_age,
            at=at,
        )
        return {
            "activity": [entry.to_dict() for entry in records],
            "limit": limit,
            "buffer_max": activity_log.max_entries,
        }

    @app.get(METRICS_PATH)
    async def metrics() -> Response:
        body = metrics_registry.render_prometheus(datetime.now(UTC), registry, scheduling_queue)
        return Response(content=body, media_type="text/plain; version=0.0.4")

    @app.get("/health/live")
    async def health_live() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/health/ready")
    async def health_ready() -> JSONResponse:
        reports = latest_poll_reports
        if reports is None:
            reports = await _probe_all_hosts()
        all_healthy = all(report["healthy"] for report in reports)
        return JSONResponse(
            status_code=200 if all_healthy else 503,
            content={
                "status": "ok" if all_healthy else "unavailable",
                "backends": reports,
            },
        )

    @app.post("/v1/chat/completions", response_model=None)
    async def chat_completions(
        request: ChatCompletionRequest,
        response: Response,
        http_request: Request,
    ) -> StreamingResponse | JSONResponse | dict[str, object]:
        started = time.perf_counter()
        client_label = client_label_from_headers(
            x_client=http_request.headers.get("X-Client"),
            user_agent=http_request.headers.get("user-agent"),
        )

        activity_recorded = False

        def _record_activity(status: ActivityStatus, *, node: str | None) -> None:
            nonlocal activity_recorded
            if activity_recorded:
                return
            activity_recorded = True
            activity_log.record(
                at=datetime.now(UTC),
                model=request.model,
                node=node,
                duration_ms=(time.perf_counter() - started) * 1000,
                status=status,
                client=client_label,
            )

        activity_node_holder: dict[str, str | None] = {"node": None, "resendable": None}
        first = _FirstSend()
        try:
            while True:
                record, release = _hold_activity(
                    lambda status: _record_activity(status, node=activity_node_holder["node"])
                )
                try:
                    result = await _chat_completions_inner(
                        request, response, http_request, activity_node_holder, record, first
                    )
                except Exception as exc:
                    if first.error is not None:
                        if activity_node_holder["node"] is None:
                            # No node took the second send, so the first failure is the answer.
                            activity_node_holder["node"] = first.node
                            for succeeded in first.held_failover:
                                metrics_registry.record_failover_outcome(
                                    succeeded, datetime.now(UTC)
                                )
                            raise first.error from None
                        release()
                        raise
                    node = activity_node_holder["node"]
                    reason = resend_reason(exc)
                    if (
                        not isinstance(exc, BackendError)
                        or reason is None
                        or node is None
                        or activity_node_holder["resendable"] is None
                    ):
                        release()
                        raise
                    first.node, first.reason, first.error = node, reason, exc
                    activity_node_holder["node"] = None
                    continue
                except BaseException:
                    release()
                    raise
                release()
                return result
        except ModelLoadingError:
            _record_activity("loading", node=activity_node_holder["node"])
            raise
        except BaseException:
            _record_activity("failed", node=activity_node_holder["node"])
            raise

    async def _chat_completions_inner(
        request: ChatCompletionRequest,
        response: Response,
        http_request: Request,
        activity_node_holder: dict[str, str | None],
        record_activity: Callable[[ActivityStatus], None],
        first: _FirstSend,
    ) -> StreamingResponse | JSONResponse | dict[str, object]:
        lost_node = first.node

        def _set_activity_node(node_id: str) -> None:
            activity_node_holder["node"] = node_id

        now = _health_now()
        lease_now = _lease_now()
        resolved_session_id = _resolve_session_id(request, http_request)
        token = http_request.headers.get(LEASE_HEADER)
        pinned = lease_book.require(token, lease_now) if token else None
        cold_budget: int | None = None
        probed_hosts = {host.host_id: host for host in registry.hosts()}
        observations: dict[str, object] = {}
        unverified: set[str] = set()
        model_hosts, budget_blocked = await _model_capable_hosts(
            request.model, observations=observations, cached_inventory=True, unverified=unverified
        )
        lease_now = _lease_now()
        pinned = lease_book.require(token, lease_now) if token else None
        known_model_hosts = {host.host_id: host for host in model_hosts}

        def offline_and_unverified(host: HostInfo) -> bool:
            return host.host_id in unverified and not health_monitor.is_healthy(
                host.host_id, _health_now()
            )

        if pinned is not None:
            # A leased request stays on that one node. Model matching is unchanged,
            # and a miss does not fall through to any other host.
            model_hosts = [host for host in model_hosts if host.host_id == pinned.host_id]
            if not model_hosts:
                pinned_hosts = [h for h in registry.hosts() if h.host_id == pinned.host_id]
                if _any_loading_router_host(pinned_hosts, request.model, now):
                    raise ModelLoadingError(
                        f"model {request.model!r} is currently loading; retry shortly"
                    )
                for ph in pinned_hosts:
                    if _is_client_host(ph):
                        cstate = client_states.get(ph.host_id)
                        if (
                            cstate is not None
                            and cstate.status is not None
                            and cstate.status.state.is_in_transition
                        ):
                            raise ModelLoadingError(
                                f"model {request.model!r} is switching on {ph.host_id}; "
                                "retry shortly"
                            )
                raise ModelNotAvailableError(
                    f"leased node {pinned.host_id!r} does not serve model {request.model!r}"
                )
        else:

            def switch_budget() -> int | None:
                targets = [
                    drain_s + load_s
                    for host in registry.hosts()
                    if (target := _auto_target(host, request.model)) is not None
                    for _, drain_s, load_s in (target,)
                ]
                return max(targets, default=None)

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
                    h for h in registry.hosts() if not lease_book.is_held(h.host_id, lease_now)
                ]
                cold_budget = switch_budget()
                if cold_budget is None:
                    if _any_loading_router_host(unleased_hosts, request.model, now):
                        raise ModelLoadingError(
                            f"model {request.model!r} is currently loading; retry shortly"
                        )
                    if budget_blocked:
                        raise ModelCapacityExceededError(
                            f"model {request.model!r} would exceed a host's memory budget right now"
                        )
                    raise ModelNotAvailableError(
                        f"no registered host serves model {request.model!r}"
                    )
            elif not leased_any and all(offline_and_unverified(host) for host in open_hosts):
                # An offline host whose model inventory could not be read gives no sign that it
                # has this model, so it must not keep a client node from switching to it. With
                # no node to switch, the chat waits for that host.
                cold_budget = switch_budget()
            model_hosts = open_hosts

        failover_in_play = any(
            not health_monitor.is_healthy(host.host_id, now)
            or not _is_host_model_healthy(host, request.model, now)
            for host in model_hosts
        )

        def catalog_is_current(host: HostInfo) -> bool:
            autoload_models = _router_autoload_models(host)
            return (
                not autoload_models or observations.get(host.host_id) is host.router_inventory_epoch
            )

        def lease_eligible_hosts() -> list[HostInfo]:
            at = _lease_now()
            live = lease_book.require(token, at) if token else None
            return [
                host
                for host in registry.hosts()
                if (
                    host.host_id == live.host_id
                    if live
                    else not lease_book.is_held(host.host_id, at)
                )
            ]

        def current_matching_hosts() -> list[HostInfo]:
            def matches(host: HostInfo) -> bool:
                if _is_client_host(host):
                    return _client_serves(host, request.model)
                if host.capabilities.allowed_models is not None:
                    return request.model in host.capabilities.allowed_models
                return known_model_hosts.get(host.host_id) is host and catalog_is_current(host)

            return [host for host in lease_eligible_hosts() if matches(host)]

        def current_candidates() -> list[RoutingCandidate]:
            found = _eligible_candidates(
                current_matching_hosts(),
                _health_now(),
                model=request.model,
                retry_host=lost_node,
            )
            # The second send goes to another node when one can take it, else back to the same.
            others = [c for c in found if c.backend.backend_id != lost_node]
            return others or found

        def queued_host_ids() -> set[str]:
            try:
                return {candidate.backend.backend_id for candidate in current_candidates()}
            except (LeaseEndedError, LeaseNotHeldError):
                return set()

        candidates = current_candidates()
        if lost_node is not None and (not candidates or cold_budget is not None):
            # A second send never waits for a model switch or a free node; the caller gets
            # the first failure instead.
            raise NoAvailableBackendError("no node can take the second send")
        if not candidates or cold_budget is not None:
            check_now = _health_now()
            matching_now = current_matching_hosts()
            healthy_matching = [
                host
                for host in matching_now
                if health_monitor.is_healthy(host.host_id, check_now)
                and _host_model_may_admit(host, request.model, check_now)
            ]
            if (
                cold_budget is None
                and healthy_matching
                and all(_is_router_model_loading(host, request.model) for host in healthy_matching)
            ):
                raise ModelLoadingError(
                    f"model {request.model!r} is currently loading; retry shortly"
                )
            request_id = uuid.uuid4().hex
            queue_session_id = resolved_session_id or request_id
            deadline = time.monotonic() + (
                cold_budget if cold_budget is not None else dispatch_wait_timeout
            )
            scheduling_queue.enqueue(
                request_id,
                session_id=queue_session_id,
                priority=0,
                at=now,
                eligible_host_ids=queued_host_ids,
                model=request.model,
            )
            discovery_tasks: dict[
                str, tuple[HostInfo, asyncio.Task[tuple[list[HostInfo], bool]]]
            ] = {}
            decision = None
            reserved_host = None
            attempted: set[str] = set()
            try:
                while (remaining := deadline - time.monotonic()) > 0:
                    if cold_budget is not None and all(
                        offline_and_unverified(host) for host in current_matching_hosts()
                    ):
                        _start_client_switch(request.model, attempted)
                    _maybe_scale_out(request.model)
                    await asyncio.sleep(min(dispatch_poll_interval, remaining))
                    for host_id, (probed_host, task) in list(discovery_tasks.items()):
                        if task.done():
                            refreshed_hosts, _ = task.result()
                            if not refreshed_hosts and _router_autoload_models(probed_host):
                                probed_hosts.pop(host_id, None)
                            else:
                                probed_hosts[host_id] = probed_host
                            known_model_hosts.pop(host_id, None)
                            known_model_hosts.update(
                                {host.host_id: host for host in refreshed_hosts}
                            )
                            del discovery_tasks[host_id]
                    for host in registry.hosts():
                        if (
                            not _is_client_host(host)
                            and host.capabilities.allowed_models is None
                            and (
                                probed_hosts.get(host.host_id) is not host
                                or not catalog_is_current(host)
                                or _other_autoload_model_is_loading(host, request.model)
                            )
                            and host.host_id not in discovery_tasks
                            and not _router_has_conflicting_work(host, request.model)
                        ):
                            known_model_hosts.pop(host.host_id, None)
                            discovery_tasks[host.host_id] = (
                                host,
                                asyncio.create_task(
                                    _model_capable_hosts(
                                        request.model,
                                        hosts=[host],
                                        observations=observations,
                                        cached_inventory=True,
                                        unverified=unverified,
                                    )
                                ),
                            )
                    candidates = current_candidates()
                    if (
                        time.monotonic() <= deadline
                        and candidates
                        and scheduling_queue.dispatch(
                            registry,
                            datetime.now(UTC),
                            available_host_ids={c.backend.backend_id for c in candidates},
                            request_id=request_id,
                            model=request.model,
                        )
                        == request_id
                    ):
                        break
                else:
                    timeout_now = _health_now()
                    if cold_budget is not None or _any_loading_router_host(
                        lease_eligible_hosts(), request.model, timeout_now
                    ):
                        raise ModelLoadingError(
                            f"model {request.model!r} is currently loading; retry shortly"
                        )
                    if failover_in_play:
                        metrics_registry.record_failover_outcome(False, timeout_now)
                    raise NoAvailableBackendError(
                        "no host became available before the dispatch timeout"
                    )
                decision = router.select_backend(
                    request, candidates, session_id=resolved_session_id
                )
                reserved_host = registry.get(decision.backend_id)
                _reserve_model_slot(reserved_host, request.model)
                observations[decision.backend_id] = reserved_host.router_inventory_epoch
            finally:
                for _, task in discovery_tasks.values():
                    task.cancel()
                scheduling_queue.cancel(request_id, session_id=queue_session_id, priority=0)
                try:
                    await asyncio.gather(
                        *(task for _, task in discovery_tasks.values()), return_exceptions=True
                    )
                except BaseException:
                    if decision is not None and reserved_host is not None:
                        _release_model_slot(reserved_host, request.model)
                    raise
            assert reserved_host is not None
            try:
                current = next(
                    (h for h in registry.hosts() if h.host_id == decision.backend_id), None
                )
                at = _lease_now()
                live = lease_book.require(token, at) if token else None
                revalidate_now = _health_now()
                if (
                    current is not reserved_host
                    or not health_monitor.is_healthy(decision.backend_id, revalidate_now)
                    or not _host_model_may_admit(current, request.model, revalidate_now)
                    or _is_router_model_loading(current, request.model)
                    or not catalog_is_current(current)
                    or _router_swap_blocks(current, request.model)
                    or (_is_client_host(current) and not _client_serves(current, request.model))
                    or (live is not None and live.host_id != decision.backend_id)
                    or (live is None and lease_book.is_held(decision.backend_id, at))
                ):
                    raise NoAvailableBackendError("reserved host changed before dispatch")
            except BaseException:
                _release_model_slot(reserved_host, request.model)
                raise
        else:
            decision = router.select_backend(
                request,
                candidates,
                session_id=resolved_session_id,
                rebind_sticky_from=lost_node,
            )
            reserved_host = registry.get(decision.backend_id)
            _reserve_model_slot(reserved_host, request.model)

        try:
            backend = _chat_backend(reserved_host)
        except NodeUnroutableError as exc:
            _release_model_slot(reserved_host, request.model)
            raise NoAvailableBackendError("the reserved node has no route left") from exc
        client_state = client_states.get(decision.backend_id)
        backend_model = (
            client_state.automatic.entry.id
            if client_state is not None and client_state.automatic is not None
            else None
        )
        _set_activity_node(decision.backend_id)
        if first.error is not None:
            metrics_registry.record_chat_resend(lost_node or "", first.reason)
            api_logger.warning(
                "request_id=%s node=%s model=%s chat lost before any output (%s); "
                "sending it once more to node=%s",
                _http_request_id(http_request),
                lost_node,
                request.model,
                first.reason,
                decision.backend_id,
            )
        is_router_host = reserved_host.capabilities.swap_mode == "router"
        # Read from the host this chat reserved, so a node removed while it runs still counts.
        resendable = _is_client_host(reserved_host) and not is_router_host
        activity_node_holder["resendable"] = "yes" if resendable else None
        silence = _silence_check(reserved_host) if resendable else None
        leave_book = node_chats.enter(decision.backend_id) if resendable else (lambda: None)

        def _record_failover_failure(exc: BaseException) -> None:
            if not failover_in_play:
                return
            if resendable and lost_node is None and resend_reason(exc) is not None:
                first.held_failover.append(False)
            else:
                metrics_registry.record_failover_outcome(False, datetime.now(UTC))

        if is_router_host and not _health_of(reserved_host).claim_model_trial(
            decision.backend_id, request.model, _health_now()
        ):
            _release_model_slot(reserved_host, request.model)
            raise NoAvailableBackendError("no healthy backend available for model trial")

        if request.stream:

            def _release_stream_slot() -> None:
                leave_book()
                _release_model_slot(reserved_host, request.model)
                record_activity("failed")

            chunks = SlotStream(
                _stream_chunks(
                    backend,
                    request,
                    metrics_registry,
                    completion_log,
                    lambda: _health_of(reserved_host),
                    decision.backend_id,
                    router_mode=is_router_host,
                    backend_model=backend_model,
                    health_clock=health_clock,
                    on_activity_finish=record_activity,
                    request_id=_http_request_id(http_request),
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
                    _health_of(reserved_host).release_model_trial(
                        decision.backend_id, request.model
                    )
                if silence is not None and isinstance(exc, BackendDeliveryUncertainError):
                    _health_of(reserved_host).record_probe(
                        decision.backend_id, healthy=False, at=_health_now()
                    )
                    _record_failover_failure(exc)
                raise
            pending = chunks.pending_error()
            if isinstance(pending, BackendError):
                rejection = _request_rejection(pending)
                if rejection is not None:
                    chunks.discard_pending_error()
                    await chunks.aclose()
                    status_code, error_message, code = rejection
                    _log_backend_request_rejection(
                        _http_request_id(http_request),
                        decision.backend_id,
                        request.model,
                        code,
                    )
                    return _error_response(
                        status_code, error_message, "invalid_request_error", code
                    )
                if not is_router_host and (
                    isinstance(pending, BackendDeliveryUncertainError)
                    or _is_client_host(reserved_host)
                ):
                    # Headers are not sent yet, so the caller gets the error instead of a
                    # 200 whose stream breaks on the first read, and a second send can still
                    # follow.
                    chunks.discard_pending_error()
                    await chunks.aclose()
                    _health_of(reserved_host).record_probe(
                        decision.backend_id, healthy=False, at=_health_now()
                    )
                    _record_failover_failure(pending)
                    raise pending
                if is_router_host:
                    chunks.discard_pending_error()
                    await chunks.aclose()
                    if _is_loading_response_error(pending):
                        _health_of(reserved_host).release_model_trial(
                            decision.backend_id, request.model
                        )
                        raise ModelLoadingError(
                            f"model {request.model!r} is currently loading; retry shortly"
                        ) from pending
                    if isinstance(pending, BackendConnectionError):
                        if _health_of(reserved_host).has_model_trial(
                            decision.backend_id, request.model
                        ):
                            _health_of(reserved_host).record_model_probe(
                                decision.backend_id,
                                request.model,
                                healthy=False,
                                at=_health_now(),
                            )
                        else:
                            _health_of(reserved_host).release_model_trial(
                                decision.backend_id, request.model
                            )
                    if failover_in_play:
                        metrics_registry.record_failover_outcome(False, datetime.now(UTC))
                    raise pending
            elif pending is not None and is_router_host:
                chunks.discard_pending_error()
                await chunks.aclose()
                _health_of(reserved_host).release_model_trial(decision.backend_id, request.model)
                raise pending
            if failover_in_play:
                metrics_registry.record_failover_outcome(True, datetime.now(UTC))
            return SlotStreamingResponse(
                chunks,
                media_type="text/event-stream",
                headers={"X-Backend-Id": decision.backend_id},
            )

        backend_call_start = time.perf_counter()
        try:
            try:
                backend_request = (
                    request
                    if backend_model is None
                    else request.model_copy(update={"model": backend_model})
                )
                if silence is None:
                    result = await backend.complete(backend_request)
                else:
                    # The adapter's own complete() hides the first chunk; collecting the
                    # stream here shows when the first visible output arrives, which ends
                    # the check because a chat with output is never sent again.
                    output_seen = asyncio.Event()
                    result = await watch_for_lost_chat(
                        collect_completion(
                            _noting_first_output(backend.stream(backend_request), output_seen),
                            model=backend_request.model,
                            backend_id=decision.backend_id,
                            logger=api_logger,
                        ),
                        silence,
                        output_seen,
                    )
            except BackendError as exc:
                if is_router_host and _is_loading_response_error(exc):
                    _health_of(reserved_host).release_model_trial(
                        decision.backend_id, request.model
                    )
                    raise ModelLoadingError(
                        f"model {request.model!r} is currently loading; retry shortly"
                    ) from exc
                _record_failover_failure(exc)
                rejection = _request_rejection(exc)
                if rejection is not None:
                    if is_router_host:
                        _health_of(reserved_host).release_model_trial(
                            decision.backend_id, request.model
                        )
                elif is_router_host and (
                    not isinstance(exc, BackendConnectionError)
                    or _health_of(reserved_host).has_model_trial(decision.backend_id, request.model)
                ):
                    _health_of(reserved_host).record_model_probe(
                        decision.backend_id, request.model, healthy=False, at=_health_now()
                    )
                else:
                    if is_router_host:
                        _health_of(reserved_host).release_model_trial(
                            decision.backend_id, request.model
                        )
                    _health_of(reserved_host).record_probe(
                        decision.backend_id, healthy=False, at=_health_now()
                    )
                if rejection is not None:
                    status_code, error_message, code = rejection
                    _log_backend_request_rejection(
                        _http_request_id(http_request),
                        decision.backend_id,
                        request.model,
                        code,
                    )
                    record_activity("failed")
                    return _error_response(
                        status_code, error_message, "invalid_request_error", code
                    )
                raise
            finally:
                leave_book()
                _release_model_slot(reserved_host, request.model)
            backend_call_latency_ms = (time.perf_counter() - backend_call_start) * 1000

            if failover_in_play:
                metrics_registry.record_failover_outcome(True, datetime.now(UTC))
            metrics_registry.record_token_usage(
                decision.backend_id,
                result.prompt_tokens,
                result.completion_tokens,
                datetime.now(UTC),
                model=request.model,
                cached_tokens=result.cached_tokens,
            )
            _log_completion_usage(
                _http_request_id(http_request),
                decision.backend_id,
                request.model,
                result.prompt_tokens,
                result.completion_tokens,
                result.cached_tokens,
            )
            is_healthy_completion = _completion_is_healthy(
                bool(result.content and result.content.strip()),
                bool(result.tool_calls),
                result.finish_reason,
            )
            if is_healthy_completion:
                metrics_registry.record_host_completion(
                    decision.backend_id,
                    backend_call_latency_ms,
                    result.prompt_tokens,
                    result.completion_tokens,
                    datetime.now(UTC),
                    model=request.model,
                )
                completion_log.record(decision.backend_id, datetime.now(UTC), model=request.model)
            if is_router_host:
                _health_of(reserved_host).record_model_probe(
                    decision.backend_id,
                    request.model,
                    healthy=is_healthy_completion,
                    at=_health_now(),
                )
            else:
                _health_of(reserved_host).record_probe(
                    decision.backend_id, healthy=is_healthy_completion, at=_health_now()
                )

            response.headers["X-Backend-Id"] = decision.backend_id
            record_activity("completed" if is_healthy_completion else "failed")
            message: dict[str, object] = {"role": "assistant", "content": result.content}
            if result.tool_calls:
                message["tool_calls"] = result.tool_calls
            usage_payload: dict[str, object] = {
                "prompt_tokens": result.prompt_tokens,
                "completion_tokens": result.completion_tokens,
                "total_tokens": result.prompt_tokens + result.completion_tokens,
            }
            return {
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
            }
        finally:
            if is_router_host and _health_of(reserved_host).has_model_trial(
                decision.backend_id, request.model
            ):
                _health_of(reserved_host).release_model_trial(decision.backend_id, request.model)

    class _LeasePathMiddleware:
        """Outermost on purpose: auth and routing see the path with the token removed."""

        def __init__(self, app: Callable[..., Awaitable[None]]) -> None:
            self._app = app

        async def __call__(
            self,
            scope: dict[str, object],
            receive: Receive,
            send: Callable[[object], Awaitable[None]],
        ) -> None:
            if scope.get("type") == "http":
                rewrite_lease_path(scope)
                path = scope.get("path")
                if isinstance(path, str) and path.startswith("/lease/"):
                    await Response(status_code=404)(scope, receive, send)
                    return
            await self._app(scope, receive, send)

    app.add_middleware(RequestLifetimeMiddleware)
    app.add_middleware(_LeasePathMiddleware)
    return app


def _completion_is_healthy(
    saw_content: bool, saw_tool_calls: bool, finish_reason: str | None
) -> bool:
    return (saw_content and finish_reason == "stop") or (
        saw_tool_calls and finish_reason == "tool_calls"
    )


def _is_healthy_probe_completion(result: BackendResponse) -> bool:
    saw_content = bool(result.content and result.content.strip())
    if result.finish_reason == "stop":
        return saw_content
    if result.finish_reason == "length":
        return saw_content or result.completion_tokens > 0
    return False


def _is_loading_response_error(exc: BackendError) -> bool:
    return (
        isinstance(exc, BackendResponseError)
        and exc.status_code == 503
        and "loading" in exc.body.lower()
    )


async def _noting_first_output(
    chunks: AsyncIterator[BackendChunk], output_seen: asyncio.Event
) -> AsyncIterator[BackendChunk]:
    """Pass chunks through and set ``output_seen`` at the first one a caller would see."""
    async with closing_chunks(chunks) as inner:
        async for chunk in inner:
            if chunk.content or chunk.tool_calls or chunk.finish_reason is not None:
                output_seen.set()
            yield chunk


async def _stream_chunks(
    backend: ChatBackend,
    request: ChatCompletionRequest,
    metrics_registry: MetricsRegistry,
    completion_log: CompletionLog,
    health_of: Callable[[], HealthMonitor],
    backend_id: str,
    *,
    router_mode: bool = False,
    backend_model: str | None = None,
    health_clock: Callable[[], datetime] | None = None,
    on_activity_finish: Callable[[ActivityStatus], None] | None = None,
    request_id: str = "",
) -> AsyncGenerator[str, None]:
    def _health_now() -> datetime:
        if health_clock is None:
            return datetime.now(UTC)
        return health_clock()

    completion_id = f"chatcmpl-{uuid.uuid4().hex}"
    created = int(time.time())
    usage: dict[str, Any] | None = None
    saw_content = False
    saw_tool_calls = False
    last_finish_reason: str | None = None
    emitted = False

    def _finish_activity(status: ActivityStatus) -> None:
        if on_activity_finish is not None:
            on_activity_finish(status)

    stream_start = time.perf_counter()
    try:
        try:
            backend_request = (
                request
                if backend_model is None
                else request.model_copy(update={"model": backend_model})
            )
            async with closing_chunks(backend.stream(backend_request)) as chunks:
                async for chunk in chunks:
                    if chunk.usage is not None:
                        usage = chunk.usage
                    if chunk.content and chunk.content.strip():
                        saw_content = True
                    if chunk.tool_calls:
                        saw_tool_calls = True
                    if chunk.finish_reason is not None:
                        last_finish_reason = chunk.finish_reason
                    if not (chunk.content or chunk.tool_calls) and chunk.finish_reason is None:
                        # Usage-only chunks update metrics without producing a client delta.
                        continue

                    delta: dict[str, object] = {"role": "assistant", "content": chunk.content}
                    if chunk.tool_calls:
                        delta["tool_calls"] = chunk.tool_calls
                    payload = {
                        "id": completion_id,
                        "object": "chat.completion.chunk",
                        "created": created,
                        "model": request.model,
                        "choices": [
                            {
                                "index": 0,
                                "delta": delta,
                                "finish_reason": chunk.finish_reason,
                            }
                        ],
                    }
                    yield f"data: {json.dumps(payload)}\n\n"
                    emitted = True
        except BackendError as exc:
            if router_mode:
                if _is_loading_response_error(exc):
                    health_of().release_model_trial(backend_id, request.model)
                elif isinstance(exc, BackendConnectionError):
                    if health_of().has_model_trial(backend_id, request.model):
                        health_of().record_model_probe(
                            backend_id, request.model, healthy=False, at=_health_now()
                        )
                    else:
                        health_of().release_model_trial(backend_id, request.model)
                        health_of().record_probe(backend_id, healthy=False, at=_health_now())
                elif _request_rejection(exc) is None:
                    health_of().record_model_probe(
                        backend_id, request.model, healthy=False, at=_health_now()
                    )
            if emitted:
                rejection = _request_rejection(exc)
                if rejection is not None:
                    _, message, code = rejection
                    error_type = "invalid_request_error"
                    _log_backend_request_rejection(request_id, backend_id, request.model, code)
                else:
                    message = str(exc)
                    code = "backend_unavailable"
                    error_type = "backend_error"
                _finish_activity("failed")
                error_payload = {"error": {"message": message, "type": error_type, "code": code}}
                yield f"data: {json.dumps(error_payload)}\n\n"
                yield "data: [DONE]\n\n"
                return
            _finish_activity(
                "loading" if router_mode and _is_loading_response_error(exc) else "failed"
            )
            raise

        stream_latency_ms = (time.perf_counter() - stream_start) * 1000
        is_healthy_completion = _completion_is_healthy(
            saw_content, saw_tool_calls, last_finish_reason
        )
        if usage is not None:
            prompt_tokens = int(usage.get("prompt_tokens") or 0)
            completion_tokens = int(usage.get("completion_tokens") or 0)
            cached_tokens = extract_cached_tokens(usage)
            metrics_registry.record_token_usage(
                backend_id,
                prompt_tokens,
                completion_tokens,
                datetime.now(UTC),
                model=request.model,
                cached_tokens=cached_tokens,
            )
            _log_completion_usage(
                request_id,
                backend_id,
                request.model,
                prompt_tokens,
                completion_tokens,
                cached_tokens,
            )
            if is_healthy_completion:
                metrics_registry.record_host_completion(
                    backend_id,
                    stream_latency_ms,
                    prompt_tokens,
                    completion_tokens,
                    datetime.now(UTC),
                    model=request.model,
                )
        if is_healthy_completion:
            completion_log.record(backend_id, datetime.now(UTC), model=request.model)
        if router_mode:
            health_of().record_model_probe(
                backend_id, request.model, healthy=is_healthy_completion, at=_health_now()
            )
        else:
            health_of().record_probe(backend_id, healthy=is_healthy_completion, at=_health_now())

        _finish_activity("completed" if is_healthy_completion else "failed")
        yield "data: [DONE]\n\n"
    finally:
        if router_mode and health_of().has_model_trial(backend_id, request.model):
            health_of().release_model_trial(backend_id, request.model)
