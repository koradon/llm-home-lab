"""The gateway sends a lost client-node chat one more time (ADR 0029).

While the caller has seen no output, a chat that fails on a client node goes out once more:
to another eligible node first, to the same node when it is the only one. The failures that
qualify are a lost reply, a refused connection after the adapter's own tries, a connect
timeout and a 5xx reply. A second failure shows the caller the error it got before this
change. After visible output, or for a 4xx reply, nothing is sent again. Reasoning is visible to
a streaming caller only, because a non-streaming caller waits for the whole reply.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import sqlite3
import time
from collections.abc import AsyncIterator, Callable
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
import uvicorn
from fastapi.testclient import TestClient
from test_client_discovery import (
    NODE_TOKEN,
    FakeNodeClientServer,
    _announce_all,
    _chat,
)

from llm_home_lab.api.app import create_app
from llm_home_lab.backends.base import BackendHealth, BackendResponse, BackendResponseError
from llm_home_lab.backends.client import NodeClientBackend
from llm_home_lab.health.monitor import HealthMonitor
from llm_home_lab.observability.activity_log import ActivityLog
from llm_home_lab.observability.alerts import AlertEvaluator
from llm_home_lab.observability.metrics import MetricsRegistry
from llm_home_lab.registry.models import HostCapabilities, HostCapacity
from llm_home_lab.registry.registry import HostRegistry
from llm_home_lab.routing.engine import RoutingEngine
from llm_home_lab.routing.models import PolicyRule, RoutingPolicy
from llm_home_lab.routing.store import StickySessionStore
from llm_home_lab.scheduling.queue import SchedulingQueue

MODEL = "qwen4-35b-a3b"
URLS = {f"node-{n}": f"http://node-{n}.example:8081" for n in "abc"}


class _ThenDrops(httpx.AsyncByteStream):
    """A chat reply that sends ``delta`` and then loses the connection."""

    def __init__(self, delta: dict[str, object]) -> None:
        self._delta = delta

    async def __aiter__(self) -> AsyncIterator[bytes]:
        payload = {"choices": [{"delta": self._delta, "finish_reason": None}]}
        yield f"data: {json.dumps(payload)}\n\n".encode()
        raise httpx.ReadError("connection dropped mid-stream")


class _ScriptedNode(FakeNodeClientServer):
    """A node whose n-th chat POST behaves as ``script[n]``; the last entry repeats.

    ``posts`` counts every POST that reaches the node, adapter-level retries included.
    """

    def __init__(self, node_id: str, *script: str) -> None:
        super().__init__(node_id=node_id, active_engine="splash", active_model=MODEL)
        self.script = script
        self.posts = 0
        self.on_lost: Callable[[], None] = lambda: None
        self.on_post: Callable[[], None] = lambda: None

    def _handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.path != "/v1/chat/completions":
            return super()._handle(request)
        behaviour = self.script[min(self.posts, len(self.script) - 1)]
        self.posts += 1
        self.on_post()
        if behaviour == "ok":
            return super()._handle(request)
        if behaviour == "lost":
            self.on_lost()
            raise httpx.ReadError("reply lost after POST", request=request)
        if behaviour == "refused":
            raise httpx.ConnectError("connection refused", request=request)
        if behaviour == "connect-timeout":
            raise httpx.ConnectTimeout("connect timed out", request=request)
        if behaviour.startswith("http-"):
            status = int(behaviour.removeprefix("http-"))
            return httpx.Response(status, json={"error": {"message": f"node said {status}"}})
        if behaviour == "reasoning-then-drop":
            stream = _ThenDrops({"reasoning_content": "hmm"})
        elif behaviour == "text-then-drop":
            stream = _ThenDrops({"content": "partial"})
        else:
            raise AssertionError(behaviour)
        return httpx.Response(200, stream=stream, headers={"content-type": "text/event-stream"})


class _Gateway:
    def __init__(
        self,
        tmp_path: Path,
        *nodes: _ScriptedNode,
        failure_threshold: int = 3,
        sticky_db_path: str | None = None,
    ) -> None:
        self.nodes = {URLS[node.node_id]: node for node in nodes}
        self.node_ids = [node.node_id for node in nodes]
        self.registry = HostRegistry(str(tmp_path / "registry.db"))
        self.monitor = HealthMonitor(failure_threshold=failure_threshold)
        self.router = RoutingEngine(
            RoutingPolicy(
                rules=[PolicyRule(name="least-loaded", score_fn=lambda c, ctx: -c.latency_ms)]
            ),
            sticky_db_path=sticky_db_path,
        )
        self.activity = ActivityLog(max_entries=20)
        self.metrics = MetricsRegistry()
        self.queue = SchedulingQueue()

        def factory(caps: HostCapabilities) -> NodeClientBackend:
            return NodeClientBackend(
                base_url=caps.base_url,
                timeout=10.0,
                bearer_token=NODE_TOKEN,
                transport=self.nodes[caps.base_url].transport(),
            )

        self.app = create_app(
            registry=self.registry,
            router=self.router,
            health_monitor=self.monitor,
            scheduling_queue=self.queue,
            backend_factories={"client": factory},
            metrics_registry=self.metrics,
            alert_evaluator=AlertEvaluator([]),
            auth_enabled=False,
            node_token=NODE_TOKEN,
            activity_log=self.activity,
        )

    def client(self) -> TestClient:
        client = TestClient(self.app, raise_server_exceptions=False)
        client.__enter__()
        _announce_all(client, self.nodes)
        return client

    def resend_counts(self, client: TestClient) -> dict[str, str]:
        lines = client.get("/metrics").text.splitlines()
        return {
            line.split(" ")[0]: line.split(" ")[1]
            for line in lines
            if line.startswith("llm_home_lab_chat_resends_total{")
        }


def _post(client: TestClient, *, stream: bool, **extra: object) -> httpx.Response:
    return client.post("/v1/chat/completions", json=_chat(MODEL, stream=stream) | extra)


def _assert_idle(gateway: _Gateway) -> None:
    assert [gateway.registry.get(node_id).in_flight for node_id in gateway.node_ids] == [0] * len(
        gateway.node_ids
    )


STREAMING = pytest.mark.parametrize("stream", [False, True], ids=["non-streaming", "streaming"])


@STREAMING
def test_a_lost_reply_goes_to_the_other_node_and_the_caller_gets_its_answer(
    tmp_path: Path, stream: bool, caplog: pytest.LogCaptureFixture
) -> None:
    node_a, node_b = _ScriptedNode("node-a", "lost"), _ScriptedNode("node-b", "ok")
    gateway = _Gateway(tmp_path, node_a, node_b)
    caplog.set_level("WARNING", logger="llm_home_lab.api")

    with gateway.client() as client:
        response = _post(client, stream=stream)
        counts = gateway.resend_counts(client)

    assert response.status_code == 200
    assert "hello from client" in response.text
    assert (node_a.posts, node_b.posts) == (1, 1)
    _assert_idle(gateway)
    assert gateway.monitor.failure_count("node-a") == 1
    assert counts == {
        'llm_home_lab_chat_resends_total{host_id="node-a",reason="delivery_uncertain"}': "1"
    }
    assert "node=node-a" in caplog.text and "sending it once more to node=node-b" in caplog.text
    assert "x-should-retry" not in response.headers
    [entry] = gateway.activity.recent(limit=5)
    assert (entry.node, entry.status) == ("node-b", "completed")


@STREAMING
def test_a_lost_reply_on_the_only_node_is_sent_to_it_again_even_when_it_just_turned_unhealthy(
    tmp_path: Path, stream: bool
) -> None:
    node = _ScriptedNode("node-a", "lost", "ok")
    gateway = _Gateway(tmp_path, node, failure_threshold=1)

    with gateway.client() as client:
        response = _post(client, stream=stream)

    assert response.status_code == 200
    assert "hello from client" in response.text
    assert node.posts == 2
    _assert_idle(gateway)


@STREAMING
@pytest.mark.parametrize(("fleet", "posts"), [(2, [1, 1]), (1, [2])], ids=["two-nodes", "one-node"])
def test_every_reply_lost_gives_the_502_after_exactly_two_sends(
    tmp_path: Path, stream: bool, fleet: int, posts: list[int]
) -> None:
    nodes = [_ScriptedNode(node_id, "lost") for node_id in list(URLS)[:fleet]]
    gateway = _Gateway(tmp_path, *nodes)

    with gateway.client() as client:
        response = _post(client, stream=stream)

    assert response.status_code == 502
    assert response.json()["error"]["code"] == "backend_delivery_uncertain"
    assert "x-should-retry" not in response.headers
    assert [node.posts for node in nodes] == posts
    _assert_idle(gateway)


@STREAMING
@pytest.mark.parametrize(
    ("behaviour", "posts_on_first"),
    [("refused", 3), ("connect-timeout", 1), ("http-500", 1), ("http-503", 1)],
)
def test_a_refusal_connect_timeout_or_5xx_moves_to_the_other_node(
    tmp_path: Path, stream: bool, behaviour: str, posts_on_first: int
) -> None:
    node_a, node_b = _ScriptedNode("node-a", behaviour), _ScriptedNode("node-b", "ok")
    gateway = _Gateway(tmp_path, node_a, node_b)

    with gateway.client() as client:
        response = _post(client, stream=stream)

    assert response.status_code == 200
    assert "hello from client" in response.text
    assert (node_a.posts, node_b.posts) == (posts_on_first, 1)
    _assert_idle(gateway)


@STREAMING
@pytest.mark.parametrize(
    ("behaviour", "status_when_all_fail"),
    [("refused", 503), ("connect-timeout", 504), ("http-500", 503)],
)
def test_when_both_sends_fail_the_caller_gets_an_error_never_an_empty_200(
    tmp_path: Path, stream: bool, behaviour: str, status_when_all_fail: int
) -> None:
    node_a, node_b = _ScriptedNode("node-a", behaviour), _ScriptedNode("node-b", behaviour)
    gateway = _Gateway(tmp_path, node_a, node_b)

    with gateway.client() as client:
        response = _post(client, stream=stream)

    assert response.status_code == status_when_all_fail
    assert response.headers["content-type"].startswith("application/json")
    assert node_a.posts >= 1 and node_b.posts >= 1
    _assert_idle(gateway)


@STREAMING
def test_a_4xx_reply_is_not_sent_again(tmp_path: Path, stream: bool) -> None:
    node_a, node_b = _ScriptedNode("node-a", "http-429"), _ScriptedNode("node-b", "ok")
    gateway = _Gateway(tmp_path, node_a, node_b)

    with gateway.client() as client:
        response = _post(client, stream=stream)
        counts = gateway.resend_counts(client)

    assert response.status_code == 503
    assert (node_a.posts, node_b.posts) == (1, 0)
    assert counts == {}


def test_a_non_streaming_loss_while_only_reasoning_had_arrived_is_sent_again(
    tmp_path: Path,
) -> None:
    node_a, node_b = _ScriptedNode("node-a", "reasoning-then-drop"), _ScriptedNode("node-b", "ok")
    gateway = _Gateway(tmp_path, node_a, node_b)

    with gateway.client() as client:
        response = _post(client, stream=False)

    assert response.status_code == 200
    assert response.json()["choices"][0]["message"] == {
        "role": "assistant",
        "content": "hello from client",
    }
    assert (node_a.posts, node_b.posts) == (1, 1)


# GitHub issue 239: reasoning a streaming caller has received cannot be taken back.
def test_a_streaming_loss_after_reasoning_ends_the_stream_and_is_not_sent_again(
    tmp_path: Path,
) -> None:
    node_a, node_b = _ScriptedNode("node-a", "reasoning-then-drop"), _ScriptedNode("node-b", "ok")
    gateway = _Gateway(tmp_path, node_a, node_b)

    with gateway.client() as client:
        response = _post(client, stream=True)
        counts = gateway.resend_counts(client)

    assert response.status_code == 200
    assert response.text.index("hmm") < response.text.index("backend_unavailable")
    assert response.text.rstrip().endswith("data: [DONE]")
    assert (node_a.posts, node_b.posts) == (1, 0)
    assert counts == {}
    _assert_idle(gateway)


def test_a_streaming_loss_after_visible_output_ends_the_stream_with_an_error_event(
    tmp_path: Path,
) -> None:
    node_a, node_b = _ScriptedNode("node-a", "text-then-drop"), _ScriptedNode("node-b", "ok")
    gateway = _Gateway(tmp_path, node_a, node_b)

    with gateway.client() as client:
        response = _post(client, stream=True)

    assert response.status_code == 200
    assert response.text.index("partial") < response.text.index("backend_unavailable")
    assert response.text.rstrip().endswith("data: [DONE]")
    _assert_idle(gateway)


def test_a_non_streaming_loss_after_visible_output_is_not_sent_again(tmp_path: Path) -> None:
    node_a, node_b = _ScriptedNode("node-a", "text-then-drop"), _ScriptedNode("node-b", "ok")
    gateway = _Gateway(tmp_path, node_a, node_b)

    with gateway.client() as client:
        response = _post(client, stream=False)

    assert response.status_code == 503
    assert (node_a.posts, node_b.posts) == (1, 0)


def _store_rows(path: Path) -> dict[str, str]:
    with sqlite3.connect(path) as conn:
        return dict(conn.execute("SELECT session_id, backend_id FROM sticky_model_sessions"))


def test_a_session_moves_to_the_node_that_answered_the_second_send(tmp_path: Path) -> None:
    store = tmp_path / "sticky.db"
    node_a, node_b = _ScriptedNode("node-a", "ok", "lost", "ok"), _ScriptedNode("node-b", "ok")
    gateway = _Gateway(tmp_path, node_a, node_b, sticky_db_path=str(store))

    with gateway.client() as client:
        first = _post(client, stream=False, session_id="conv-1")
        moved = _post(client, stream=False, session_id="conv-1")
        after = _post(client, stream=False, session_id="conv-1")

    assert [first.status_code, moved.status_code, after.status_code] == [200, 200, 200]
    assert first.json()["choices"][0]["message"]["content"]
    assert _store_rows(store) == {"conv-1": "node-b"}
    assert gateway.router.sticky_backend_for("conv-1", MODEL) == "node-b"
    assert (node_a.posts, node_b.posts) == (2, 2)


def test_a_session_bound_to_another_node_keeps_its_binding_when_a_different_node_loses_a_chat(
    tmp_path: Path,
) -> None:
    store = tmp_path / "sticky.db"
    StickySessionStore(str(store)).save("conv-1", MODEL, "node-c")
    node_a, node_b = _ScriptedNode("node-a", "lost"), _ScriptedNode("node-b", "ok")
    node_c = _ScriptedNode("node-c", "ok")
    gateway = _Gateway(tmp_path, node_a, node_b, node_c, sticky_db_path=str(store))

    with gateway.client() as client:
        for _ in range(3):
            gateway.monitor.record_probe("node-c", False, datetime.now(UTC))
        response = _post(client, stream=False, session_id="conv-1")

    assert response.status_code == 200
    assert (node_a.posts, node_b.posts, node_c.posts) == (1, 1, 0)
    assert _store_rows(store) == {"conv-1": "node-c"}


def test_one_answered_request_records_one_failover_outcome(tmp_path: Path) -> None:
    node_a, node_b = _ScriptedNode("node-a", "lost"), _ScriptedNode("node-b", "ok")
    node_c = _ScriptedNode("node-c", "ok")
    gateway = _Gateway(tmp_path, node_a, node_b, node_c)

    with gateway.client() as client:
        for _ in range(3):
            gateway.monitor.record_probe("node-c", False, datetime.now(UTC))
        response = _post(client, stream=False)
        metrics = client.get("/metrics").text

    assert response.status_code == 200
    assert "llm_home_lab_failover_success_ratio 1.0" in metrics


def _deregister(gateway: _Gateway) -> None:
    gateway.registry.deregister("node-a")


def _disable(gateway: _Gateway) -> None:
    host = gateway.registry.get("node-a")
    host.capabilities = replace(host.capabilities, enabled=False)


@STREAMING
@pytest.mark.parametrize("remove", [_deregister, _disable], ids=["deregistered", "disabled"])
def test_a_second_send_that_no_node_can_take_gives_the_first_failure_at_once(
    tmp_path: Path, stream: bool, remove: Callable[[_Gateway], None]
) -> None:
    node = _ScriptedNode("node-a", "lost", "ok")
    gateway = _Gateway(tmp_path, node)

    with gateway.client() as client:
        node.on_lost = lambda: remove(gateway)
        started = time.monotonic()
        response = _post(client, stream=stream)
        elapsed = time.monotonic() - started
        counts = gateway.resend_counts(client)

    assert response.status_code == 502
    assert response.json()["error"]["code"] == "backend_delivery_uncertain"
    assert node.posts == 1
    assert elapsed < 5
    assert counts == {}


@STREAMING
def test_a_lost_chat_whose_second_send_finds_no_node_records_one_failed_failover_outcome(
    tmp_path: Path, stream: bool
) -> None:
    node_a, node_c = _ScriptedNode("node-a", "ok", "lost"), _ScriptedNode("node-c", "ok")
    gateway = _Gateway(tmp_path, node_a, node_c)

    with gateway.client() as client:
        for _ in range(3):
            gateway.monitor.record_probe("node-c", False, datetime.now(UTC))
        answered = _post(client, stream=stream)
        node_a.on_lost = lambda: _deregister(gateway)
        response = _post(client, stream=stream)
        metrics = client.get("/metrics").text

    assert answered.status_code == 200
    assert response.status_code == 502
    assert "llm_home_lab_failover_success_ratio 0.5" in metrics


def test_the_resend_is_counted_when_the_second_send_reserves_its_node_not_when_it_ends(
    tmp_path: Path,
) -> None:
    node_a, node_b = _ScriptedNode("node-a", "lost"), _ScriptedNode("node-b", "ok")
    gateway = _Gateway(tmp_path, node_a, node_b)
    seen: list[str] = []
    node_b.on_post = lambda: seen.append(
        gateway.metrics.render_prometheus(datetime.now(UTC), gateway.registry, gateway.queue)
    )

    with gateway.client() as client:
        _post(client, stream=False)

    assert len(seen) == 1
    assert (
        'llm_home_lab_chat_resends_total{host_id="node-a",reason="delivery_uncertain"} 1' in seen[0]
    )


class _StaticHostBackend:
    """A non-client node's backend that always fails the way a client node's can."""

    backend_id = "static-1"

    def __init__(self) -> None:
        self.calls = 0

    async def complete(self, request: Any) -> BackendResponse:
        self.calls += 1
        raise BackendResponseError(500, "node exploded")

    async def stream(self, request: Any) -> AsyncIterator[Any]:
        self.calls += 1
        raise BackendResponseError(500, "node exploded")
        yield

    async def check_health(self) -> BackendHealth:
        return BackendHealth(healthy=True, detail="ok")


def test_a_node_that_is_not_client_managed_keeps_its_own_rule_and_is_not_resent(
    tmp_path: Path,
) -> None:
    registry = HostRegistry(str(tmp_path / "registry.db"))
    registry.register(
        "static-1",
        HostCapabilities(
            backend_type="llamaserver",
            context_window=32768,
            base_url="http://static-1.example:8080",
            allowed_models=["static-model"],
        ),
        HostCapacity(max_concurrent_requests=2),
        datetime.now(UTC),
    )
    backend = _StaticHostBackend()
    health = HealthMonitor()
    health.record_probe("static-1", True, datetime.now(UTC))
    app = create_app(
        registry=registry,
        router=RoutingEngine(
            RoutingPolicy(rules=[PolicyRule(name="flat", score_fn=lambda c, ctx: 0.0)])
        ),
        health_monitor=health,
        scheduling_queue=SchedulingQueue(),
        backend_factories={"llamaserver": lambda caps: backend},
        metrics_registry=MetricsRegistry(),
        alert_evaluator=AlertEvaluator([]),
        auth_enabled=False,
    )

    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.post(
            "/v1/chat/completions",
            json={"model": "static-model", "messages": [{"role": "user", "content": "hi"}]},
        )

    assert response.status_code == 503
    assert backend.calls == 1


class _Lifecycle:
    """The gateway under a real server, with a node whose first chat is held open."""

    def __init__(self, tmp_path: Path) -> None:
        self.first_started = asyncio.Event()
        lifecycle = self

        class _HeldNode(_ScriptedNode):
            async def _handle_async(self, request: httpx.Request) -> httpx.Response:
                if request.url.path == "/v1/chat/completions" and self.posts == 0:
                    lifecycle.first_started.set()
                    self.posts += 1
                    try:
                        await asyncio.sleep(3600)
                    except asyncio.CancelledError:
                        # The reply is lost at the instant the caller leaves.
                        raise httpx.ReadError("reply lost after POST", request=request) from None
                return self._handle(request)

        self.node_a = _HeldNode("node-a", "ok")
        self.node_b = _ScriptedNode("node-b", "ok")
        self.gateway = _Gateway(tmp_path, self.node_a, self.node_b)
        self.server = uvicorn.Server(
            uvicorn.Config(
                self.gateway.app,
                host="127.0.0.1",
                port=0,
                log_level="critical",
                timeout_graceful_shutdown=0.1,
            )
        )
        self.server.capture_signals = contextlib.nullcontext

    async def __aenter__(self) -> _Lifecycle:
        self.task = asyncio.create_task(self.server.serve())
        async with asyncio.timeout(3):
            while not self.server.started:
                await asyncio.sleep(0.005)
        self.port = self.server.servers[0].sockets[0].getsockname()[1]
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{self.port}") as http:
            for url, node in self.gateway.nodes.items():
                reply = await http.post(
                    "/v1/nodes/announce",
                    json={
                        "contract_version": "1",
                        "node_id": node.node_id,
                        "base_url": url,
                        "catalog_revision": "rev-0001",
                        "reason": "startup",
                    },
                    headers={"Authorization": f"Bearer {NODE_TOKEN}"},
                )
                assert reply.status_code == 202
        return self

    async def __aexit__(self, *exc: object) -> None:
        self.server.should_exit = True
        await asyncio.wait_for(self.task, 3)

    async def send_and_leave(self) -> None:
        reader, writer = await asyncio.open_connection("127.0.0.1", self.port)
        body = json.dumps(_chat(MODEL)).encode()
        writer.write(
            b"POST /v1/chat/completions HTTP/1.1\r\nHost: localhost\r\n"
            b"Connection: close\r\nContent-Type: application/json\r\nContent-Length: "
            + str(len(body)).encode()
            + b"\r\n\r\n"
            + body
        )
        await writer.drain()
        async with asyncio.timeout(3):
            await self.first_started.wait()
        writer.close()
        await writer.wait_closed()
        del reader

    async def settle(self) -> None:
        async with asyncio.timeout(3):
            while any(self.gateway.registry.get(n).in_flight for n in self.gateway.node_ids):
                await asyncio.sleep(0.005)
        await asyncio.sleep(0.1)


async def test_a_caller_that_leaves_as_the_first_reply_is_lost_starts_no_second_send(
    tmp_path: Path,
) -> None:
    async with _Lifecycle(tmp_path) as lab:
        await lab.send_and_leave()

        await lab.settle()

        assert lab.node_a.posts == 1
        assert lab.node_b.posts == 0
