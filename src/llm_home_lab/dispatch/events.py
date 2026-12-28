"""What Chat Dispatch publishes about the chats it sends."""

from dataclasses import dataclass
from datetime import datetime
from typing import Literal

# How a chat request ended for its caller: answered, failed, or refused while its model loads.
ChatEndStatus = Literal["completed", "failed", "loading"]


@dataclass(frozen=True, slots=True)
class TokenUsage:
    prompt_tokens: int
    completion_tokens: int
    # None when the node did not report cached prompt tokens.
    cached_tokens: int | None


@dataclass(frozen=True, slots=True)
class ChatCompleted:
    """A node finished answering one send of a chat."""

    node_id: str
    model: str
    at: datetime
    # From the send to the node until its whole answer was read.
    latency_ms: float
    # The answer has content or tool calls and ended as a finished answer.
    healthy: bool
    # None when a streamed answer carried no usage chunk.
    usage: TokenUsage | None


@dataclass(frozen=True, slots=True)
class ChatLost:
    """A client node lost a chat before any output, and the chat went out once more."""

    node_id: str
    # Why the chat could go out once more: delivery_uncertain, connection_refused,
    # connect_timeout or server_error.
    reason: str


@dataclass(frozen=True, slots=True)
class FailoverSettled:
    """A chat admitted while some node for its model was unhealthy reached its outcome."""

    succeeded: bool
    at: datetime


@dataclass(frozen=True, slots=True)
class ChatEnded:
    """The gateway is done with one chat request; published once per request."""

    at: datetime
    model: str
    # The node that served the chat's last send, or None when no node took it.
    node: str | None
    # From the chat reaching the gateway until it ended.
    duration_ms: float
    status: ChatEndStatus
    # Who sent the chat, from its X-Client or User-Agent header.
    client: str
    # What the sender declared in X-LLM-Origin and X-LLM-Task, or None.
    origin: str | None = None
    task: str | None = None


@dataclass(frozen=True, slots=True)
class ChatSent:
    """A chat took a slot on a node and goes out to it; a chat sent twice has two of these."""

    send_id: str
    at: datetime
    node_id: str
    model: str
    client: str
    origin: str | None
    task: str | None


@dataclass(frozen=True, slots=True)
class ChatSendEnded:
    """The slot of one ``ChatSent`` was given back, however the send ended."""

    send_id: str
    at: datetime
