from collections import deque

from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

DEFAULT_MAX_REQUEST_BODY_BYTES = 64 * 1024 * 1024


def check_max_body_bytes(max_body_bytes: int) -> None:
    """Raise ValueError for a limit no request body could meet.

    Starlette builds its middleware on the first request, so an app checks its limit with this
    when it is created; otherwise a bad setting would surface only as a 500 on every request.
    """
    if max_body_bytes < 1:
        raise ValueError("max_body_bytes must be at least 1")


def _declared_length(scope: Scope) -> int | None:
    for name, value in scope["headers"]:
        if name == b"content-length":
            try:
                length = int(value)
            except ValueError:
                return None
            return length if length >= 0 else None
    return None


class RequestBodyLimitMiddleware:
    """Answer 413 to a request whose body is larger than ``max_body_bytes``.

    A declared Content-Length over the limit is refused before anything is read. Every other
    body is read here first into one buffer, counting the bytes that actually arrive rather
    than trusting the header, and handed to the app as a single message only once it fits,
    so no handler ever holds part of an oversized body.
    """

    def __init__(self, app: ASGIApp, max_body_bytes: int) -> None:
        check_max_body_bytes(max_body_bytes)
        self._app = app
        self._max_body_bytes = max_body_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return

        declared = _declared_length(scope)
        if declared is not None and declared > self._max_body_bytes:
            await self._refuse(scope, receive, send)
            return

        body = bytearray()
        complete = False
        interruption: Message | None = None
        while not complete:
            message = await receive()
            if message["type"] != "http.request":
                interruption = message
                break
            body += message.get("body", b"")
            if len(body) > self._max_body_bytes:
                await self._refuse(scope, receive, send)
                return
            complete = not message.get("more_body", False)

        # A client that goes away mid-body leaves more_body set and its disconnect after it,
        # so the app sees the same unfinished upload it would have seen without this buffer.
        pending: deque[Message] = deque(
            [{"type": "http.request", "body": bytes(body), "more_body": not complete}]
        )
        body.clear()
        if interruption is not None:
            pending.append(interruption)

        async def replay() -> Message:
            if pending:
                return pending.popleft()
            return await receive()

        await self._app(scope, replay, send)

    async def _refuse(self, scope: Scope, receive: Receive, send: Send) -> None:
        response = JSONResponse(
            status_code=413,
            content={
                "error": {
                    "message": f"request body is larger than {self._max_body_bytes} bytes",
                    "type": "invalid_request_error",
                    "code": "request_body_too_large",
                }
            },
        )
        await response(scope, receive, send)
