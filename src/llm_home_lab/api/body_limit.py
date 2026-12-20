from collections import deque

from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

DEFAULT_MAX_REQUEST_BODY_BYTES = 64 * 1024 * 1024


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

    A declared Content-Length is checked before anything is read; the server never delivers
    more bytes than that header declares, so such a body passes through unread. A body with
    no Content-Length (a chunked upload) is read here first, counting, and replayed to the
    app only once it is known to fit, so no handler ever holds part of an oversized one.
    """

    def __init__(self, app: ASGIApp, max_body_bytes: int) -> None:
        if max_body_bytes < 1:
            raise ValueError("max_body_bytes must be at least 1")
        self._app = app
        self._max_body_bytes = max_body_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return

        declared = _declared_length(scope)
        if declared is not None:
            if declared > self._max_body_bytes:
                await self._refuse(scope, receive, send)
                return
            await self._app(scope, receive, send)
            return

        buffered: deque[Message] = deque()
        received = 0
        while True:
            message = await receive()
            buffered.append(message)
            if message["type"] != "http.request":
                break
            received += len(message.get("body", b""))
            if received > self._max_body_bytes:
                await self._refuse(scope, receive, send)
                return
            if not message.get("more_body", False):
                break

        async def replay() -> Message:
            if buffered:
                return buffered.popleft()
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
