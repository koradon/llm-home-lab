"""Keep one backend per node route, and close each backend the gateway stops using."""

import asyncio
import logging
from collections.abc import AsyncIterator, Awaitable, Callable, Collection, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import replace

from llm_home_lab.backends.base import BackendChunk, BackendHealth, BackendResponse, ChatBackend
from llm_home_lab.backends.http_stream import closing_chunks
from llm_home_lab.chat.models import ChatCompletionRequest
from llm_home_lab.registry.models import HostCapabilities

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
    """The backend for each (node, URL) pair, built once and reused while it still fits.

    A backend leaves the pool when its node is removed or no longer has its URL, or when a
    field its factory reads changes. It is closed then, unless a chat is still using it: httpx
    closes in-flight connections too, so such a backend is closed when its last chat ends.
    """

    def __init__(self, factories: Mapping[str, BackendFactory]) -> None:
        self._factories = factories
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
