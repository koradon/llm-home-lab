"""Delivery guarantees of ``NodeClientBackend`` chats (GitHub issue 137, change 1).

A chat is sent again only when the connection was refused, which proves that no request
byte left the gateway. Every other failure before the first chunk leaves it unknown
whether the node generated, so the gateway reports it and never resends.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Callable

import httpx
import pytest

from llm_home_lab.api.models import ChatCompletionRequest, Message
from llm_home_lab.backends.base import (
    BackendConnectionError,
    BackendDeliveryUncertainError,
    BackendTimeoutError,
)
from llm_home_lab.backends.client import NodeAuthenticationError, NodeClientBackend

_GENERATION = (
    '{"choices": [{"delta": {"content": "Hello!"}, "finish_reason": null}]}',
    '{"choices": [{"delta": {}, "finish_reason": "stop"}]}',
    '{"choices": [], "usage": {"prompt_tokens": 5, "completion_tokens": 2}}',
)


def _request() -> ChatCompletionRequest:
    return ChatCompletionRequest(model="qwen4", messages=[Message(role="user", content="Hi")])


def _sse(*lines: str, done: bool = True) -> httpx.Response:
    body = "".join(f"data: {line}\n\n" for line in lines) + ("data: [DONE]\n\n" if done else "")
    return httpx.Response(200, content=body.encode(), headers={"content-type": "text/event-stream"})


class _Counting:
    """Counts requests that reach the transport, per path."""

    def __init__(self, handler: Callable[[httpx.Request], httpx.Response]) -> None:
        self.posts = 0
        self._handler = handler

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == "/v1/chat/completions":
            self.posts += 1
        return self._handler(request)


def _backend(counter: _Counting, *, max_retries: int = 2) -> NodeClientBackend:
    return NodeClientBackend(
        base_url="http://node.example:8081",
        timeout=5.0,
        max_retries=max_retries,
        transport=httpx.MockTransport(counter),
    )


async def test_refused_connection_is_resent_at_the_same_address_until_it_connects():
    def handler(request: httpx.Request) -> httpx.Response:
        if counter.posts < 3:
            raise httpx.ConnectError("connection refused", request=request)
        return _sse(*_GENERATION)

    counter = _Counting(handler)

    result = await _backend(counter).complete(_request())

    assert result.content == "Hello!"
    assert counter.posts == 3


async def test_connection_refused_on_every_attempt_raises_a_connection_error():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    counter = _Counting(handler)

    with pytest.raises(BackendConnectionError):
        await _backend(counter, max_retries=2).complete(_request())

    assert counter.posts == 3


@pytest.mark.parametrize(
    "failure",
    [
        httpx.ReadError("reply lost after POST"),
        httpx.WriteError("write failed after some bytes left"),
        httpx.RemoteProtocolError("Server disconnected without sending a response."),
    ],
    ids=["read-error", "write-error", "server-disconnect"],
)
async def test_failure_before_the_first_chunk_raises_delivery_uncertain_and_is_sent_once(
    failure: httpx.TransportError,
):
    def handler(request: httpx.Request) -> httpx.Response:
        raise failure

    counter = _Counting(handler)

    with pytest.raises(BackendDeliveryUncertainError):
        await _backend(counter, max_retries=2).complete(_request())

    assert counter.posts == 1


async def test_delivery_uncertain_is_raised_by_the_streaming_path_too():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadError("reply lost after POST")

    counter = _Counting(handler)

    with pytest.raises(BackendDeliveryUncertainError):
        async for _ in _backend(counter).stream(_request()):
            pass

    assert counter.posts == 1


async def test_connect_timeout_fails_at_once_without_a_resend():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("connect timed out", request=request)

    counter = _Counting(handler)

    with pytest.raises(BackendTimeoutError):
        await _backend(counter, max_retries=2).complete(_request())

    assert counter.posts == 1


class _DropsAfterFirstChunk(httpx.AsyncByteStream):
    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield b'data: {"choices": [{"delta": {"content": "Hi"}, "finish_reason": null}]}\n\n'
        raise httpx.ReadError("stream dropped midway")


async def test_stream_dropped_midway_raises_a_connection_error_and_is_not_resent():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, stream=_DropsAfterFirstChunk(), headers={"content-type": "text/event-stream"}
        )

    counter = _Counting(handler)
    received: list[str | None] = []

    with pytest.raises(BackendConnectionError) as raised:
        async for chunk in _backend(counter).stream(_request()):
            received.append(chunk.content)

    assert received == ["Hi"]
    assert not isinstance(raised.value, BackendDeliveryUncertainError)
    assert counter.posts == 1


async def test_stream_that_ends_without_done_is_not_resent():
    def handler(request: httpx.Request) -> httpx.Response:
        return _sse(_GENERATION[0], done=False)

    counter = _Counting(handler)

    result = await _backend(counter).complete(_request())

    assert result.content == "Hello!"
    assert counter.posts == 1


async def test_long_silent_prefill_before_the_first_chunk_is_one_generation():
    class _SilentThenAnswer(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            await asyncio.sleep(0.3)
            for line in _GENERATION:
                yield f"data: {line}\n\n".encode()
            yield b"data: [DONE]\n\n"

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, stream=_SilentThenAnswer(), headers={"content-type": "text/event-stream"}
        )

    counter = _Counting(handler)

    result = await _backend(counter).complete(_request())

    assert result.content == "Hello!"
    assert counter.posts == 1


@pytest.mark.parametrize("status", [401, 403])
async def test_status_and_capabilities_report_an_authentication_refusal(status: int):
    body = {"error": {"code": "invalid_bearer", "message": "missing or invalid token"}}
    counter = _Counting(lambda request: httpx.Response(status, json=body))
    backend = _backend(counter)

    with pytest.raises(NodeAuthenticationError) as status_error:
        await backend.get_status()
    with pytest.raises(NodeAuthenticationError) as capabilities_error:
        await backend.get_capabilities()

    assert status_error.value.status_code == status
    assert capabilities_error.value.status_code == status
    assert status_error.value.code == "invalid_bearer"


async def test_unreachable_node_still_reads_as_none_not_as_an_authentication_refusal():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    backend = _backend(_Counting(handler))

    assert await backend.get_status() is None
    assert await backend.get_capabilities() is None


async def test_chat_body_is_not_altered_by_the_delivery_rule():
    seen: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return _sse(*_GENERATION)

    counter = _Counting(handler)

    await _backend(counter).complete(_request())

    assert seen[0]["stream"] is True
    assert counter.posts == 1
