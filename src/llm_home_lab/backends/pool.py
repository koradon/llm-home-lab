"""Keep each node's route and one backend per node route, and close each backend the gateway
stops using."""

import asyncio
import logging
import time
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Collection,
    Iterator,
    Mapping,
    Sequence,
)
from contextlib import contextmanager
from dataclasses import replace

from llm_home_lab.backends.base import (
    BackendChunk,
    BackendHealth,
    BackendResponse,
    ChatBackend,
    NodeUnroutableError,
)
from llm_home_lab.backends.http_stream import closing_chunks
from llm_home_lab.chat.models import ChatCompletionRequest
from llm_home_lab.registry.models import HostCapabilities, HostInfo
from llm_home_lab.registry.route import NodeRoute, RouteTarget, resolve_endpoints

logger = logging.getLogger(__name__)

BackendFactory = Callable[[HostCapabilities], ChatBackend]


def _build_fields(capabilities: HostCapabilities) -> tuple[object, ...]:
    # The fields a backend factory reads, besides the URL the pool keys on: an LM Studio
    # backend resolves model aliases itself and a llama-server backend runs in its swap
    # mode. A client node does both on its own side, and its aliases come from its catalog
    # reads. Every other field (context window, model sizes, limits) changes with a model
    # switch and is read from the registry, so a change there keeps the backend and its
    # open connections.
    if capabilities.backend_type == "client":
        return (capabilities.backend_type,)
    return (capabilities.backend_type, capabilities.swap_mode, capabilities.model_aliases)


class BackendPool:
    """Each node's route, and the backend for each (node, URL) pair, built once and reused
    while it still fits.

    A backend leaves the pool when its node is removed or no longer has its URL, or when a
    field its factory reads changes. It is closed then, unless a chat is still using it: httpx
    closes in-flight connections too, so such a backend is closed when its last chat ends.
    Every node and URL keeps its own backend, so a route change never closes or rebuilds the
    backend of an operation that is still using the other one.
    """

    def __init__(
        self,
        factories: Mapping[str, BackendFactory],
        route_clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._factories = factories
        self._route_clock = route_clock
        self._routes: dict[str, NodeRoute] = {}
        # The backend of each node's current route, for identity checks by long-running probes.
        self._current: dict[str, ChatBackend] = {}
        self._entries: dict[tuple[str, str], tuple[tuple[object, ...], ChatBackend]] = {}
        # Keyed by id(), since backends need not be hashable. Each id stays valid while a
        # chat holds its backend, and _retired holds every retired backend it lists.
        self._chats: dict[int, int] = {}
        self._retired: dict[int, ChatBackend] = {}
        self._closing: set[asyncio.Task[None]] = set()

    def get(self, host_id: str, capabilities: HostCapabilities, url: str) -> ChatBackend:
        key = (host_id, url)
        fields = _build_fields(capabilities)
        cached = self._entries.get(key)
        if cached is not None and cached[0] == fields:
            return cached[1]
        # The factory reads the address from base_url, so it gets a copy that carries the
        # route's URL. The registry's own record is never rewritten.
        backend = self._factories[capabilities.backend_type](replace(capabilities, base_url=url))
        # The registry's host_id, not whatever the factory assigned, is the identifier
        # routing/health/scheduling key on everywhere else.
        backend.backend_id = host_id
        self._entries[key] = (fields, backend)
        self._retired.pop(id(backend), None)
        if cached is not None:
            self._retire(cached[1])
        return backend

    def keep_routes(self, routes: Collection[tuple[str, str]]) -> None:
        """Retire every backend whose (node, URL) pair is not in ``routes``."""
        for key in [key for key in self._entries if key not in routes]:
            _, backend = self._entries.pop(key)
            self._retire(backend)

    def keep_nodes(self, hosts: Sequence[HostInfo]) -> None:
        """Forget every node not in ``hosts``, and retire each backend for a URL none of them
        has."""
        live_ids = {host.host_id for host in hosts}
        for stale_id in set(self._current) - live_ids:
            del self._current[stale_id]
        live_routes: set[tuple[str, str]] = set()
        for host in hosts:
            endpoints = resolve_endpoints(host.capabilities.base_url, host.capabilities.addresses)
            for url in (endpoints.lan_url, endpoints.tailscale_url):
                if url is not None:
                    live_routes.add((host.host_id, url))
        self.keep_routes(live_routes)
        for stale_id in set(self._routes) - live_ids:
            del self._routes[stale_id]

    def route_for(self, host_id: str, capabilities: HostCapabilities) -> NodeRoute:
        """The node's route, set to the addresses and the enabled flag in ``capabilities``."""
        route = self._routes.get(host_id)
        if route is None:
            route = self._routes[host_id] = NodeRoute(self._route_clock)
        route.configure(
            resolve_endpoints(capabilities.base_url, capabilities.addresses),
            enabled=capabilities.enabled,
        )
        return route

    def route(self, host_id: str) -> NodeRoute | None:
        """The node's route as it was last set, without setting it again."""
        return self._routes.get(host_id)

    def backend_and_target(
        self, host_id: str, capabilities: HostCapabilities
    ) -> tuple[ChatBackend, RouteTarget]:
        target = self.route_for(host_id, capabilities).target()
        if target is None:
            reason = "is disabled" if not capabilities.enabled else "has no verified route"
            raise NodeUnroutableError(f"node {host_id} {reason}; no traffic is sent to it")
        backend = self.get(host_id, capabilities, target.url)
        self._current[host_id] = backend
        return backend, target

    def backend_for(self, host_id: str, capabilities: HostCapabilities) -> ChatBackend:
        return self.backend_and_target(host_id, capabilities)[0]

    def routable(self, host_id: str, capabilities: HostCapabilities) -> bool:
        return self.route_for(host_id, capabilities).target() is not None

    def current_backend(self, host_id: str) -> ChatBackend | None:
        """The backend of the node's route when it was last resolved."""
        return self._current.get(host_id)

    def for_chat(self, backend: ChatBackend) -> ChatBackend:
        """``backend`` for one chat, which keeps it open until the chat's reply has ended."""
        return _ChatUse(self, backend)

    async def wait_closed(self) -> None:
        """Wait for the closes started on this event loop."""
        loop = asyncio.get_running_loop()
        pending = [task for task in self._closing if task.get_loop() is loop]
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

    @contextmanager
    def _chat_using(self, backend: ChatBackend) -> Iterator[None]:
        key = id(backend)
        self._chats[key] = self._chats.get(key, 0) + 1
        try:
            yield
        finally:
            remaining = self._chats[key] - 1
            if remaining:
                self._chats[key] = remaining
            else:
                del self._chats[key]
                retired = self._retired.pop(key, None)
                if retired is not None:
                    self._close(retired)

    def _retire(self, backend: ChatBackend) -> None:
        # A factory may hand the same object to several routes; it stays open while any
        # route still holds it.
        if any(entry is backend for _, entry in self._entries.values()):
            return
        if self._chats.get(id(backend)):
            self._retired[id(backend)] = backend
            return
        self._close(backend)

    def _close(self, backend: ChatBackend) -> None:
        aclose: Callable[[], Awaitable[None]] | None = getattr(backend, "aclose", None)
        if aclose is None:
            return
        task = asyncio.get_running_loop().create_task(self._run_close(backend, aclose))
        self._closing.add(task)
        task.add_done_callback(self._closing.discard)

    async def _run_close(self, backend: ChatBackend, aclose: Callable[[], Awaitable[None]]) -> None:
        try:
            await aclose()
        except Exception:
            logger.warning(
                "closing the backend of node %s failed", backend.backend_id, exc_info=True
            )


class _ChatUse:
    def __init__(self, pool: BackendPool, backend: ChatBackend) -> None:
        self.backend_id = backend.backend_id
        self._pool = pool
        self._backend = backend

    async def complete(self, request: ChatCompletionRequest) -> BackendResponse:
        with self._pool._chat_using(self._backend):
            return await self._backend.complete(request)

    async def stream(self, request: ChatCompletionRequest) -> AsyncIterator[BackendChunk]:
        with self._pool._chat_using(self._backend):
            async with closing_chunks(self._backend.stream(request)) as chunks:
                async for chunk in chunks:
                    yield chunk

    async def check_health(self) -> BackendHealth:
        return await self._backend.check_health()
