from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any, Protocol

from llm_home_lab.chat.models import ChatCompletionRequest
from llm_home_lab.placement.router_model import RouterModelStatus


class BackendError(Exception):
    """Base class for backend-reported failures."""


class BackendTimeoutError(BackendError):
    """The backend did not respond within its configured timeout."""


class BackendConnectionError(BackendError):
    """The backend could not be reached."""


class BackendUnreachableError(BackendConnectionError):
    """Every connection attempt was refused: no request byte reached the backend."""


class BackendConnectTimeoutError(BackendTimeoutError):
    """The connection did not open in time: no request byte reached the backend."""


class NodeUnroutableError(BackendConnectionError):
    """The node has no address to send traffic to: it is disabled or no route is verified."""


def is_route_fault(exc: BaseException) -> bool:
    """True when the failure proves nothing was sent, so another route may carry the request.

    A pool timeout is excluded on purpose: it means this gateway ran out of connections,
    which says nothing about the network path.
    """
    return isinstance(exc, BackendUnreachableError | BackendConnectTimeoutError)


class BackendDeliveryUncertainError(BackendError):
    """A request may have reached the backend, and the reply was lost.

    For a chat, the backend may have started, or finished, a generation. The backend adapter
    never sends the chat again itself; the gateway sends it once more while the caller has seen
    nothing (ADR 0029, see ``resend_reason``). For a node switch, release or vacate, the node
    may have acted on it, and the gateway never sends it again: it reads the node's status
    first.
    """


class BackendResponseError(BackendError):
    """The backend responded with a non-2xx status."""

    def __init__(self, status_code: int, body: str) -> None:
        super().__init__(f"backend responded with status {status_code}: {body}")
        self.status_code = status_code
        self.body = body


def resend_reason(exc: BaseException) -> str | None:
    """Why the gateway may send this chat once more, or ``None`` when it must not.

    Resendable failures all happen before the caller saw any output: a lost reply, a
    connection refused on every try, a connect timeout and a 5xx reply. A 4xx reply means the
    request itself is wrong, and a failure after visible output arrives as another error type.
    Reasoning is visible output for a streaming caller only.
    The value is the ``reason`` label of the resend counter.
    """
    if isinstance(exc, BackendDeliveryUncertainError):
        return "delivery_uncertain"
    if isinstance(exc, BackendUnreachableError):
        return "connection_refused"
    if isinstance(exc, BackendConnectTimeoutError):
        return "connect_timeout"
    if isinstance(exc, BackendResponseError) and exc.status_code >= 500:
        return "server_error"
    return None


def is_loading_response_error(exc: BackendError) -> bool:
    """True when a router node answered that the requested model is still loading."""
    return (
        isinstance(exc, BackendResponseError)
        and exc.status_code == 503
        and "loading" in exc.body.lower()
    )


@dataclass
class BackendResponse:
    model: str
    content: str | None
    finish_reason: str
    prompt_tokens: int
    completion_tokens: int
    tool_calls: list[dict[str, Any]] | None = None
    cached_tokens: int | None = None
    reasoning_content: str | None = None


@dataclass
class BackendChunk:
    content: str | None
    finish_reason: str | None
    usage: dict[str, Any] | None = None
    tool_calls: list[dict[str, Any]] | None = None
    reasoning_content: str | None = None


def extract_cached_tokens(usage: object) -> int | None:
    """Extract non-negative integer usage.prompt_tokens_details.cached_tokens if present."""
    if not isinstance(usage, dict):
        return None
    details = usage.get("prompt_tokens_details")
    if not isinstance(details, dict):
        return None
    raw = details.get("cached_tokens")
    prompt = usage.get("prompt_tokens")
    if (
        isinstance(raw, int)
        and not isinstance(raw, bool)
        and isinstance(prompt, int)
        and not isinstance(prompt, bool)
        and 0 <= raw <= prompt
    ):
        return raw
    return None


@dataclass
class BackendHealth:
    healthy: bool
    detail: str


@dataclass
class RouterModelState:
    id: str
    state: RouterModelStatus
    failed: bool = False
    exit_code: int | None = None

    def __post_init__(self) -> None:
        # Callers may pass the wire text; the field always holds the enum so its predicates work.
        self.state = RouterModelStatus(self.state)


class ChatBackend(Protocol):
    backend_id: str

    async def complete(self, request: ChatCompletionRequest) -> BackendResponse: ...

    def stream(self, request: ChatCompletionRequest) -> AsyncIterator[BackendChunk]: ...

    async def check_health(self) -> BackendHealth: ...
