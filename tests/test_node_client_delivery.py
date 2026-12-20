"""Delivery guarantees of ``NodeClientBackend`` chats (GitHub issue 137, change 1).

The adapter sends a chat again only when the connection was refused, which proves that no
request byte left the gateway. A connect or pool timeout counts as never sent too, but still
fails at once. Every other failure before the first visible output leaves it unknown whether
the node generated, so the adapter raises it and sends nothing itself. The gateway's one
second send (ADR 0029) is tested in ``test_chat_resend.py``; the 502 tests below see two
sends because of it.
"""

from __future__ import annotations

import json
import socket
import struct
import threading
import time
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from test_client_discovery import (
    NODE_TOKEN,
    _announce,
    _chat,
    _hot_qwen_node,
    _make_gateway,
)

from llm_home_lab.backends.base import (
    BackendConnectionError,
    BackendDeliveryUncertainError,
    BackendTimeoutError,
)
from llm_home_lab.backends.client import NodeAuthenticationError, NodeClientBackend
from llm_home_lab.chat.models import ChatCompletionRequest, Message
from llm_home_lab.health.monitor import HealthMonitor
from llm_home_lab.registry.models import HostCapabilities
from llm_home_lab.registry.registry import HostRegistry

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
    """Counts chat POSTs that reach the transport and records the URL of each."""

    def __init__(self, handler: Callable[[httpx.Request], httpx.Response]) -> None:
        self.posts = 0
        self.urls: list[str] = []
        self._handler = handler

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == "/v1/chat/completions":
            self.posts += 1
            self.urls.append(str(request.url))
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
    assert counter.urls == ["http://node.example:8081/v1/chat/completions"] * 3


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


@pytest.mark.parametrize(
    "timeout", [httpx.ConnectTimeout, httpx.PoolTimeout], ids=["connect-timeout", "pool-timeout"]
)
async def test_timeout_that_proves_nothing_was_sent_fails_at_once_without_a_resend(
    timeout: type[httpx.TimeoutException],
):
    def handler(request: httpx.Request) -> httpx.Response:
        raise timeout("timed out before any byte was written", request=request)

    counter = _Counting(handler)

    with pytest.raises(BackendTimeoutError):
        await _backend(counter, max_retries=2).complete(_request())

    assert counter.posts == 1


class _DropsAfter(httpx.AsyncByteStream):
    def __init__(self, delta: dict[str, object]) -> None:
        self._delta = delta

    async def __aiter__(self) -> AsyncIterator[bytes]:
        payload = {"choices": [{"delta": self._delta, "finish_reason": None}]}
        yield f"data: {json.dumps(payload)}\n\n".encode()
        raise httpx.ReadError("node dropped while thinking")


@pytest.mark.parametrize(
    "delta",
    [{"role": "assistant"}, {"role": "assistant", "content": ""}, {"reasoning_content": "hmm"}],
    ids=["role-only", "empty-content", "reasoning-only"],
)
async def test_drop_after_a_chunk_with_no_visible_output_is_uncertain_and_sent_once(
    delta: dict[str, object],
):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, stream=_DropsAfter(delta), headers={"content-type": "text/event-stream"}
        )

    counter = _Counting(handler)

    with pytest.raises(BackendDeliveryUncertainError):
        async for _ in _backend(counter).stream(_request()):
            pass

    assert counter.posts == 1


class _DropsAfterFirstChunk(httpx.AsyncByteStream):
    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield b'data: {"choices": [{"delta": {"content": "Hi"}, "finish_reason": null}]}\n\n'
        raise httpx.ReadError("stream dropped midway")


@pytest.mark.parametrize(
    "timeout", [httpx.ReadTimeout, httpx.WriteTimeout], ids=["read-timeout", "write-timeout"]
)
async def test_read_or_write_timeout_before_the_first_chunk_is_uncertain_and_sent_once(
    timeout: type[httpx.TimeoutException],
):
    def handler(request: httpx.Request) -> httpx.Response:
        raise timeout("timed out after the request may have left", request=request)

    counter = _Counting(handler)

    with pytest.raises(BackendDeliveryUncertainError):
        await _backend(counter, max_retries=2).complete(_request())

    assert counter.posts == 1


async def test_uncertain_timeout_message_names_the_first_visible_output_and_the_error_type():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("", request=request)

    with pytest.raises(BackendDeliveryUncertainError) as raised:
        await _backend(_Counting(handler)).complete(_request())

    assert "before the first visible output: ReadTimeout" in str(raised.value)


async def test_read_timeout_after_the_first_chunk_stays_a_plain_timeout_and_is_sent_once():
    class _TimesOutAfterFirstChunk(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield b'data: {"choices": [{"delta": {"content": "Hi"}, "finish_reason": null}]}\n\n'
            raise httpx.ReadTimeout("silent after the first chunk")

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, stream=_TimesOutAfterFirstChunk(), headers={"content-type": "text/event-stream"}
        )

    counter = _Counting(handler)

    with pytest.raises(BackendTimeoutError) as raised:
        async for _ in _backend(counter).stream(_request()):
            pass

    assert not isinstance(raised.value, BackendDeliveryUncertainError)
    assert counter.posts == 1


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


class _StandInNode:
    """A local HTTP server that plays a node over a real socket.

    Control calls are answered by ``FakeNodeClientServer``. A chat is counted, then treated
    according to ``chat_mode``: ``close`` accepts it and drops the connection with no reply,
    ``silent`` accepts it and says nothing for ``delay_s``, ``slow`` waits ``delay_s`` and
    then answers like the fake node. ``thinking-drop``, ``thinking-reset`` and
    ``thinking-silent`` start a chunked event stream, send one chunk with no visible output
    (a role-only delta), then close the connection, reset it, or go silent for ``delay_s``.
    """

    def __init__(self, chat_mode: str, delay_s: float = 0.0) -> None:
        self.fake = _hot_qwen_node("mini-1")
        self.chat_mode = chat_mode
        self.delay_s = delay_s
        self.chat_posts = 0
        stand_in = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args: object) -> None:
                pass

            def _send_thinking_chunk(self) -> None:
                chunk = b'data: {"choices": [{"delta": {"role": "assistant"}}]}\n\n'
                self.wfile.write(
                    b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n"
                    b"Transfer-Encoding: chunked\r\n\r\n"
                    + f"{len(chunk):x}\r\n".encode()
                    + chunk
                    + b"\r\n"
                )
                self.wfile.flush()

            def _serve(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else b""
                if self.command == "POST" and self.path == "/v1/chat/completions":
                    stand_in.chat_posts += 1
                    if stand_in.chat_mode == "close":
                        self.connection.shutdown(socket.SHUT_RDWR)
                        self.close_connection = True
                        return
                    if stand_in.chat_mode.startswith("thinking-"):
                        self._send_thinking_chunk()
                        if stand_in.chat_mode == "thinking-silent":
                            time.sleep(stand_in.delay_s)
                        elif stand_in.chat_mode == "thinking-reset":
                            self.connection.setsockopt(
                                socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0)
                            )
                        self.connection.close()
                        self.close_connection = True
                        return
                    time.sleep(stand_in.delay_s)
                    if stand_in.chat_mode == "silent":
                        self.close_connection = True
                        return
                request = httpx.Request(
                    self.command,
                    f"http://stand-in{self.path}",
                    headers=dict(self.headers),
                    content=body,
                )
                reply = stand_in.fake._handle(request)
                payload = reply.content
                self.send_response(reply.status_code)
                self.send_header("Content-Type", reply.headers.get("content-type", ""))
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            do_GET = do_POST = do_DELETE = _serve

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._server.server_port}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def __enter__(self) -> _StandInNode:
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)


def _gateway_to(
    stand_in: _StandInNode, tmp_path: Path, *, timeout: float
) -> tuple[TestClient, HostRegistry, HealthMonitor]:
    def factory(caps: HostCapabilities) -> NodeClientBackend:
        return NodeClientBackend(
            base_url=caps.base_url,
            timeout=timeout,
            bearer_token=NODE_TOKEN,
            max_retries=2,
            health_timeout=2.0,
        )

    monitor = HealthMonitor(failure_threshold=1)
    gateway, registry = _make_gateway(
        tmp_path,
        {stand_in.url: stand_in.fake},
        client_backend_factory=factory,
        health_monitor=monitor,
    )
    return TestClient(gateway.app, raise_server_exceptions=False), registry, monitor


def _assert_slot_freed_and_node_unhealthy(
    registry: HostRegistry, monitor: HealthMonitor, host_id: str
) -> None:
    assert registry.get(host_id).in_flight == 0
    assert not monitor.is_healthy(host_id, datetime.now(UTC))


@pytest.mark.parametrize("stream", [False, True], ids=["non-streaming", "streaming"])
def test_gateway_answers_502_when_the_node_accepts_a_chat_and_closes(
    tmp_path: Path, stream: bool
) -> None:
    with _StandInNode("close") as node:
        client, registry, monitor = _gateway_to(node, tmp_path, timeout=5.0)
        with client:
            _announce(client, node.fake.node_id, node.url)

            response = client.post(
                "/v1/chat/completions", json=_chat("qwen4-35b-a3b", stream=stream)
            )

    assert response.status_code == 502
    assert response.json()["error"]["code"] == "backend_delivery_uncertain"
    assert node.chat_posts == 2
    _assert_slot_freed_and_node_unhealthy(registry, monitor, node.fake.node_id)


@pytest.mark.parametrize("stream", [False, True], ids=["non-streaming", "streaming"])
def test_gateway_answers_502_when_the_node_is_silent_past_the_read_timeout(
    tmp_path: Path, stream: bool
) -> None:
    with _StandInNode("silent", delay_s=1.0) as node:
        client, registry, monitor = _gateway_to(node, tmp_path, timeout=0.3)
        with client:
            _announce(client, node.fake.node_id, node.url)

            response = client.post(
                "/v1/chat/completions", json=_chat("qwen4-35b-a3b", stream=stream)
            )

    assert response.status_code == 502
    assert response.json()["error"]["code"] == "backend_delivery_uncertain"
    assert node.chat_posts == 2
    _assert_slot_freed_and_node_unhealthy(registry, monitor, node.fake.node_id)


def test_gateway_waits_through_a_silent_prefill_shorter_than_the_read_timeout(
    tmp_path: Path,
) -> None:
    with _StandInNode("slow", delay_s=0.5) as node:
        client, _, _ = _gateway_to(node, tmp_path, timeout=3.0)
        with client:
            _announce(client, node.fake.node_id, node.url)

            response = client.post("/v1/chat/completions", json=_chat("qwen4-35b-a3b"))

    assert response.status_code == 200
    assert response.json()["choices"][0]["message"]["content"]
    assert node.chat_posts == 1


@pytest.mark.parametrize("stream", [False, True], ids=["non-streaming", "streaming"])
@pytest.mark.parametrize(
    ("mode", "timeout"),
    [("thinking-drop", 5.0), ("thinking-reset", 5.0), ("thinking-silent", 0.3)],
    ids=["drop", "reset", "silent"],
)
def test_gateway_answers_502_when_the_node_fails_after_a_thinking_only_chunk(
    tmp_path: Path, stream: bool, mode: str, timeout: float
) -> None:
    with _StandInNode(mode, delay_s=1.0) as node:
        client, registry, monitor = _gateway_to(node, tmp_path, timeout=timeout)
        with client:
            _announce(client, node.fake.node_id, node.url)

            response = client.post(
                "/v1/chat/completions", json=_chat("qwen4-35b-a3b", stream=stream)
            )

    assert response.status_code == 502
    assert response.json()["error"]["code"] == "backend_delivery_uncertain"
    assert node.chat_posts == 2
    _assert_slot_freed_and_node_unhealthy(registry, monitor, node.fake.node_id)
