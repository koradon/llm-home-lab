"""Carry one chat over a second route when the first never opened a connection."""

from collections.abc import AsyncIterator, Callable

from llm_home_lab.backends.base import (
    BackendChunk,
    BackendError,
    BackendHealth,
    BackendResponse,
    ChatBackend,
    is_route_fault,
)
from llm_home_lab.backends.http_stream import closing_chunks
from llm_home_lab.chat.models import ChatCompletionRequest


class RouteFallbackBackend:
    """Sends a chat to ``primary`` and, if no byte ever left, to the route ``fallback`` names.

    ``fallback`` receives the failure and returns the backend for the other route, or
    ``None`` to let the failure stand. It runs at most once per request, and only for a
    failure that proves nothing was sent, so this wrapper never repeats a started chat. The
    gateway's own second send of a lost chat is a separate decision (ADR 0029).
    """

    def __init__(
        self, primary: ChatBackend, fallback: Callable[[BackendError], ChatBackend | None]
    ) -> None:
        self.backend_id = primary.backend_id
        self._primary = primary
        self._fallback = fallback

    def _alternative(self, exc: BackendError) -> ChatBackend | None:
        if not is_route_fault(exc):
            return None
        return self._fallback(exc)

    async def complete(self, request: ChatCompletionRequest) -> BackendResponse:
        try:
            return await self._primary.complete(request)
        except BackendError as exc:
            alternative = self._alternative(exc)
            if alternative is None:
                raise
        return await alternative.complete(request)

    async def stream(self, request: ChatCompletionRequest) -> AsyncIterator[BackendChunk]:
        yielded = False
        alternative: ChatBackend | None = None
        try:
            async with closing_chunks(self._primary.stream(request)) as chunks:
                async for chunk in chunks:
                    yielded = True
                    yield chunk
        except BackendError as exc:
            if yielded:
                raise
            alternative = self._alternative(exc)
            if alternative is None:
                raise
        if alternative is not None:
            async with closing_chunks(alternative.stream(request)) as chunks:
                async for chunk in chunks:
                    yield chunk

    async def check_health(self) -> BackendHealth:
        return await self._primary.check_health()
