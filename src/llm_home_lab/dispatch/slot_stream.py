"""A streamed chat's slot, held from admission until its stream is closed."""

from collections.abc import AsyncGenerator, AsyncIterator, Callable

import anyio


class SlotStream(AsyncIterator[str]):
    """Own a slot even before the underlying async generator has started."""

    def __init__(self, chunks: AsyncGenerator[str, None], release: Callable[[], None]) -> None:
        self._chunks = chunks
        self._release = release
        self._closed = False
        self._prefetched: str | None = None
        self._pending_error: Exception | None = None

    async def prefetch(self) -> None:
        """Pull the first chunk or the failure that happens before it.

        A failure is kept on the stream. The caller either discards it and
        answers with an HTTP error, or leaves it so the first body read raises
        after response headers have been sent.
        """
        if self._closed or self._prefetched is not None or self._pending_error is not None:
            return
        try:
            self._prefetched = await anext(self._chunks)
        except StopAsyncIteration:
            pass
        except Exception as exc:
            self._pending_error = exc

    def pending_error(self) -> Exception | None:
        return self._pending_error

    def discard_pending_error(self) -> None:
        self._pending_error = None

    def __aiter__(self) -> "SlotStream":
        return self

    async def __anext__(self) -> str:
        if self._closed:
            raise StopAsyncIteration
        if self._pending_error is not None:
            exc = self._pending_error
            self._pending_error = None
            await self.aclose()
            raise exc
        if self._prefetched is not None:
            chunk, self._prefetched = self._prefetched, None
            return chunk
        try:
            return await anext(self._chunks)
        except BaseException:
            await self.aclose()
            raise

    async def aclose(self) -> None:
        if self._closed:
            return
        with anyio.CancelScope(shield=True):
            try:
                await self._chunks.aclose()
            finally:
                self._closed = True
                self._release()
