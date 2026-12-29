"""A client node that lost a chat is noticed in seconds, not after the read limit (ADR 0014).

Source: the approved plan "silent-node-check" of the lost-reply comparison. While a chat has
shown the caller nothing, the gateway reads ``/v1/node/status`` about every 5 seconds; three
misses in a row send the chat through the one second send of ADR 0029; a node that keeps
reporting the chat is waited for up to the read limit.

The gateway runs in the test's own event loop behind an in-memory transport, and its check
clock is virtual: ``VirtualTime.advance`` moves it and lets every woken task run, so a
30-minute prompt read costs no real time.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from test_client_discovery import NODE_TOKEN, FakeNodeClientServer

from llm_home_lab.api.app import create_app
from llm_home_lab.backends.base import BackendDeliveryUncertainError
from llm_home_lab.backends.client import (
    ClientStatusSnapshot,
    NodeAuthenticationError,
    NodeClientBackend,
)
from llm_home_lab.dispatch.silence_check import NodeChatBook, SilenceCheck, watch_for_lost_chat
from llm_home_lab.health.monitor import HealthMonitor
from llm_home_lab.observability.alerts import AlertEvaluator
from llm_home_lab.observability.metrics import MetricsRegistry
from llm_home_lab.registry.models import HostCapabilities
from llm_home_lab.registry.registry import HostRegistry
from llm_home_lab.routing.engine import RoutingEngine
from llm_home_lab.routing.models import PolicyRule, RoutingPolicy
from llm_home_lab.scheduling.queue import SchedulingQueue

MODEL = "gemma-4-e4b"
LAN = "http://192.168.1.20:8081"
TAILNET = "http://100.64.0.7:8081"
URLS = {"node-a": "http://node-a.example:8081", "node-b": "http://node-b.example:8081"}


class VirtualTime:
    """A clock and a ``sleep`` that only move when the test advances them."""

    def __init__(self) -> None:
        self.now = 1000.0
        self._sleepers: list[tuple[float, asyncio.Future[None]]] = []

    def clock(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        waiter: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self._sleepers.append((self.now + seconds, waiter))
        await waiter

    @staticmethod
    async def settle() -> None:
        for _ in range(200):
            await asyncio.sleep(0)

    async def advance(self, seconds: float) -> None:
        target = self.now + seconds
        await self.settle()
        while True:
            self._sleepers = [s for s in self._sleepers if not s[1].done()]
            due = [s for s in self._sleepers if s[0] <= target]
            if not due:
                break
            deadline, waiter = min(due, key=lambda s: s[0])
            self.now = max(self.now, deadline)
            waiter.set_result(None)
            await self.settle()
        self.now = target
        await self.settle()


class _OutputThenHold(httpx.AsyncByteStream):
    """A chat reply that sends ``delta``, then keeps the connection open until released."""

    def __init__(self, delta: dict[str, str], release: asyncio.Event) -> None:
        self._delta = delta
        self._release = release

    async def __aiter__(self) -> AsyncIterator[bytes]:
        first = {"choices": [{"delta": self._delta, "finish_reason": None}]}
        yield f"data: {json.dumps(first)}\n\n".encode()
        await self._release.wait()
        done = {"choices": [{"delta": {}, "finish_reason": "stop"}]}
        yield f"data: {json.dumps(done)}\n\ndata: [DONE]\n\n".encode()


class HoldingNode(FakeNodeClientServer):
    """A node that keeps a chat until released, and answers status as the test says.

    ``reported`` overrides ``lab_in_flight``; ``None`` reports the chats it really holds.
    ``status`` is ``ok``, ``down`` (connection refused), ``hang`` (never answers) or ``auth``.
    """

    def __init__(self, node_id: str, *, holds: bool = True) -> None:
        super().__init__(node_id=node_id)
        self.holds = holds
        self.posts = 0
        self.held = 0
        self.status = "ok"
        self.reported: int | None = None
        self.status_reads = 0
        self.release = asyncio.Event()
        self.first_delta: dict[str, str] | None = None

    def _status_payload(self) -> dict[str, Any]:
        payload = super()._status_payload()
        payload["lab_in_flight"] = self.held if self.reported is None else self.reported
        return payload

    async def _handle_async(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/v1/chat/completions":
            self.posts += 1
            if self.first_delta is not None:
                return httpx.Response(
                    200,
                    stream=_OutputThenHold(self.first_delta, self.release),
                    headers={"content-type": "text/event-stream"},
                )
            if self.holds:
                self.held += 1
                try:
                    await self.release.wait()
                finally:
                    self.held -= 1
        elif path == "/v1/node/status":
            self.status_reads += 1
            if self.status == "down":
                raise httpx.ConnectError("node is gone", request=request)
            if self.status == "hang":
                await asyncio.Event().wait()
            if self.status == "auth":
                return httpx.Response(403, json={"error": {"code": "refused", "message": "no"}})
        return self._handle(request)


@dataclass
class Fleet:
    app: Any
    time: VirtualTime
    nodes: dict[str, HoldingNode]
    registry: HostRegistry

    def chat(self, *, stream: bool = False) -> asyncio.Task[httpx.Response]:
        client = httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url="http://t")

        async def send() -> httpx.Response:
            async with client:
                return await client.post(
                    "/v1/chat/completions",
                    json={
                        "model": MODEL,
                        "messages": [{"role": "user", "content": "Answer"}],
                        "stream": stream,
                    },
                )

        return asyncio.ensure_future(send())

    async def api(
        self, method: str, path: str, *, headers: dict[str, str] | None = None, **body: Any
    ) -> httpx.Response:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app), base_url="http://t"
        ) as client:
            return await client.request(method, path, json=body or None, headers=headers)

    def in_flight(self) -> int:
        return sum(self.registry.get(host_id).in_flight for host_id in self.nodes)


def _fleet(
    tmp_path: Path,
    servers: dict[str, HoldingNode],
    *,
    register: dict[str, Any] | None = None,
    announce: set[str] | None = None,
) -> Fleet:
    time = VirtualTime()
    registry = HostRegistry(str(tmp_path / "registry.db"))

    def backend(caps: HostCapabilities) -> NodeClientBackend:
        return NodeClientBackend(
            base_url=caps.base_url,
            timeout=1800.0,
            bearer_token=NODE_TOKEN,
            transport=servers[caps.base_url].transport(),
        )

    app = create_app(
        registry=registry,
        router=RoutingEngine(
            RoutingPolicy(rules=[PolicyRule(name="p", score_fn=lambda c, ctx: -c.latency_ms)])
        ),
        health_monitor=HealthMonitor(failure_threshold=1000),
        scheduling_queue=SchedulingQueue(),
        backend_factories={"client": backend},
        metrics_registry=MetricsRegistry(),
        alert_evaluator=AlertEvaluator([]),
        auth_enabled=False,
        node_token=NODE_TOKEN,
        route_clock=time.clock,
        silence_clock=time.clock,
        silence_sleep=time.sleep,
        dispatch_wait_timeout=0.5,
    )
    with TestClient(app) as setup:
        if register is None:
            for url, node in servers.items():
                if announce is not None and url not in announce:
                    continue
                response = setup.post(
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
                assert response.status_code == 202
        else:
            assert setup.post("/v1/nodes/register", json=register).status_code == 200
            setup.get("/health/ready")
    return Fleet(app, time, {node.node_id: node for node in servers.values()}, registry)


def _pair(
    tmp_path: Path, first: HoldingNode | None = None
) -> tuple[Fleet, HoldingNode, HoldingNode]:
    node_a = first or HoldingNode("node-a")
    node_b = HoldingNode("node-b", holds=False)
    fleet = _fleet(tmp_path, {URLS["node-a"]: node_a, URLS["node-b"]: node_b})
    for node in (node_a, node_b):
        node.status_reads = 0
    return fleet, node_a, node_b


STREAMING = pytest.mark.parametrize("stream", [False, True], ids=["non-streaming", "streaming"])


@STREAMING
async def test_a_node_that_stops_answering_status_loses_the_chat_in_fifteen_seconds(
    tmp_path: Path, stream: bool
) -> None:
    fleet, node_a, node_b = _pair(tmp_path)
    node_a.status = "down"

    reply = fleet.chat(stream=stream)
    await fleet.time.advance(14)

    assert (node_a.posts, node_b.posts, reply.done()) == (1, 0, False)

    await fleet.time.advance(1)
    response = await reply

    assert response.status_code == 200
    assert "hello from client" in response.text
    assert (node_a.posts, node_b.posts) == (1, 1)
    assert fleet.in_flight() == 0


@STREAMING
async def test_a_reachable_node_that_no_longer_has_the_chat_loses_it_in_fifteen_seconds(
    tmp_path: Path, stream: bool
) -> None:
    fleet, node_a, node_b = _pair(tmp_path)
    node_a.reported = 0

    reply = fleet.chat(stream=stream)
    await fleet.time.advance(15)
    response = await reply

    assert response.status_code == 200
    assert (node_a.posts, node_b.posts) == (1, 1)
    assert fleet.in_flight() == 0


async def test_status_reads_that_hang_count_as_misses_after_five_seconds_each(
    tmp_path: Path,
) -> None:
    fleet, node_a, node_b = _pair(tmp_path)
    node_a.status = "hang"

    reply = fleet.chat()
    await fleet.time.advance(29)

    assert (node_b.posts, reply.done()) == (0, False)

    await fleet.time.advance(1)

    assert (await reply).status_code == 200
    assert node_b.posts == 1


async def test_when_both_sends_are_lost_the_caller_gets_the_502_and_nothing_runs_a_third_time(
    tmp_path: Path,
) -> None:
    node = HoldingNode("node-a")
    fleet = _fleet(tmp_path, {URLS["node-a"]: node})
    node.reported = 0

    reply = fleet.chat()
    await fleet.time.advance(15)

    assert node.posts == 2

    await fleet.time.advance(15)
    response = await reply

    assert response.status_code == 502
    assert response.json()["error"]["code"] == "backend_delivery_uncertain"
    assert node.posts == 2
    assert fleet.in_flight() == 0


@pytest.mark.parametrize("miss", ["down", "reported-zero"])
@pytest.mark.parametrize("misses", [1, 2])
async def test_misses_that_are_followed_by_a_read_showing_the_chat_never_resend(
    tmp_path: Path, miss: str, misses: int
) -> None:
    fleet, node_a, node_b = _pair(tmp_path)

    def lose() -> None:
        if miss == "down":
            node_a.status = "down"
        else:
            node_a.reported = 0

    def recover() -> None:
        node_a.status, node_a.reported = "ok", None

    reply = fleet.chat()
    await fleet.time.advance(5)
    for _ in range(3):
        lose()
        await fleet.time.advance(5 * misses)
        recover()
        await fleet.time.advance(5)
    node_a.release.set()
    response = await reply

    assert response.status_code == 200
    assert (node_a.posts, node_b.posts) == (1, 0)


async def test_a_prompt_read_of_thirty_minutes_is_never_cut_while_the_node_reports_the_chat(
    tmp_path: Path,
) -> None:
    fleet, node_a, node_b = _pair(tmp_path)

    reply = fleet.chat()
    for _ in range(360):
        await fleet.time.advance(5)

    assert (node_a.posts, node_b.posts, reply.done()) == (1, 0, False)
    assert node_a.status_reads >= 359

    node_a.release.set()
    response = await reply

    assert response.status_code == 200
    assert (node_a.posts, node_b.posts) == (1, 0)


async def test_a_node_showing_more_chats_than_ours_is_not_a_miss(tmp_path: Path) -> None:
    fleet, node_a, node_b = _pair(tmp_path)
    node_a.reported = 3

    reply = fleet.chat()
    await fleet.time.advance(120)
    node_a.release.set()
    response = await reply

    assert response.status_code == 200
    assert (node_a.posts, node_b.posts) == (1, 0)


async def test_an_authentication_refusal_is_not_a_miss(tmp_path: Path) -> None:
    fleet, node_a, node_b = _pair(tmp_path)
    node_a.status = "auth"

    reply = fleet.chat()
    await fleet.time.advance(120)
    node_a.release.set()
    response = await reply

    assert response.status_code == 200
    assert (node_a.posts, node_b.posts) == (1, 0)
    assert node_a.status_reads >= 20


def _dual_fleet(tmp_path: Path) -> tuple[Fleet, HoldingNode, HoldingNode]:
    lan, tailnet = HoldingNode("node-a"), HoldingNode("node-a", holds=False)
    fleet = _fleet(
        tmp_path,
        {LAN: lan, TAILNET: tailnet},
        register={
            "host_id": "node-a",
            "backend_type": "client",
            "context_window": 4096,
            "base_url": LAN,
            "max_concurrent_requests": 2,
            "discovery": "client",
            "addresses": [
                {"url": LAN, "network_type": "lan"},
                {"url": TAILNET, "network_type": "tailscale"},
            ],
        },
    )
    return fleet, lan, tailnet


async def test_a_node_whose_status_answers_only_on_its_other_address_is_not_silent(
    tmp_path: Path,
) -> None:
    fleet, lan, tailnet = _dual_fleet(tmp_path)
    lan.status = "down"
    tailnet.reported = 1

    reply = fleet.chat()
    await fleet.time.advance(120)
    lan.release.set()
    response = await reply

    assert response.status_code == 200
    assert lan.posts == 1
    assert tailnet.status_reads >= 20


async def test_a_node_silent_on_both_addresses_is_counted_as_silent(tmp_path: Path) -> None:
    fleet, lan, tailnet = _dual_fleet(tmp_path)
    lan.status = "down"
    tailnet.status = "down"

    reply = fleet.chat()
    await fleet.time.advance(15)

    assert lan.posts == 2

    lan.release.set()
    assert (await reply).status_code == 200


async def test_a_caller_that_leaves_during_the_check_stops_chat_and_check(tmp_path: Path) -> None:
    fleet, node_a, node_b = _pair(tmp_path)

    reply = fleet.chat()
    await fleet.time.advance(12)
    reads_before = node_a.status_reads
    reply.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await reply
    await fleet.time.advance(120)

    assert reads_before >= 2
    assert node_a.status_reads == reads_before
    assert (node_a.posts, node_b.posts, node_a.held) == (1, 0, 0)
    assert fleet.in_flight() == 0


@pytest.mark.parametrize(
    ("stream", "delta"),
    [
        (False, {"content": "partial"}),
        (True, {"content": "partial"}),
        (True, {"reasoning_content": "partial"}),
    ],
    ids=["non-streaming", "streaming", "streaming-reasoning"],
)
async def test_a_chat_that_already_showed_output_is_never_resent_whatever_the_status_says(
    tmp_path: Path, stream: bool, delta: dict[str, str]
) -> None:
    fleet, node_a, node_b = _pair(tmp_path)
    node_a.first_delta = delta
    node_a.reported = 0

    reply = fleet.chat(stream=stream)
    await fleet.time.advance(120)

    assert (node_a.posts, node_b.posts, reply.done()) == (1, 0, False)
    assert node_a.status_reads <= 1

    node_a.release.set()
    response = await reply

    assert response.status_code == 200
    assert "partial" in response.text
    assert (node_a.posts, node_b.posts) == (1, 0)


async def test_a_node_disabled_during_a_watched_chat_is_not_read_and_not_cut_off(
    tmp_path: Path,
) -> None:
    fleet, node_a, node_b = _pair(tmp_path)

    reply = fleet.chat()
    await fleet.time.advance(7)
    assert (await fleet.api("PATCH", "/v1/nodes/node-a", enabled=False)).status_code == 200
    node_a.reported = 0
    reads = node_a.status_reads
    await fleet.time.advance(120)

    assert (node_a.status_reads, node_b.posts, reply.done()) == (reads, 0, False)

    node_a.release.set()

    assert (await reply).status_code == 200
    assert (node_a.posts, node_b.posts) == (1, 0)


async def test_a_node_removed_during_a_watched_chat_is_not_read_and_not_cut_off(
    tmp_path: Path,
) -> None:
    fleet, node_a, node_b = _pair(tmp_path)

    reply = fleet.chat()
    await fleet.time.advance(7)
    assert (await fleet.api("DELETE", "/v1/nodes/node-a")).status_code == 200
    node_a.reported = 0
    reads = node_a.status_reads
    await fleet.time.advance(120)

    assert (node_a.status_reads, node_b.posts, reply.done()) == (reads, 0, False)

    node_a.release.set()
    await reply

    assert (node_a.posts, node_b.posts) == (1, 0)


async def test_a_node_removed_and_registered_again_during_a_chat_is_not_read_as_the_old_one(
    tmp_path: Path,
) -> None:
    fleet, node_a, node_b = _pair(tmp_path)

    reply = fleet.chat()
    await fleet.time.advance(7)
    assert (await fleet.api("DELETE", "/v1/nodes/node-a")).status_code == 200
    announced = await fleet.api(
        "POST",
        "/v1/nodes/announce",
        headers={"Authorization": f"Bearer {NODE_TOKEN}"},
        contract_version="1",
        node_id="node-a",
        base_url=URLS["node-a"],
        catalog_revision="rev-0001",
        reason="startup",
    )
    assert announced.status_code == 202
    node_a.reported = 0
    await fleet.time.advance(120)

    assert (node_b.posts, reply.done()) == (0, False)

    node_a.release.set()
    await reply

    assert (node_a.posts, node_b.posts) == (1, 0)


async def test_a_two_address_node_that_goes_offline_is_given_up_even_after_the_health_poll(
    tmp_path: Path,
) -> None:
    fleet, lan, tailnet = _dual_fleet(tmp_path)
    started = fleet.time.now

    reply = fleet.chat()
    await fleet.time.advance(7)
    lan.offline = tailnet.offline = True
    await fleet.api("GET", "/health/ready")
    await fleet.time.advance(13)
    response = await asyncio.wait_for(reply, timeout=5)

    assert response.status_code == 502
    assert response.json()["error"]["code"] == "backend_delivery_uncertain"
    assert fleet.time.now - started == 20
    assert (lan.posts, tailnet.posts) == (1, 0)


async def test_a_node_whose_address_changed_during_a_watched_chat_is_read_at_the_new_one(
    tmp_path: Path,
) -> None:
    moved = HoldingNode("node-a", holds=False)
    moved.reported = 1
    node_a, node_b = HoldingNode("node-a"), HoldingNode("node-b", holds=False)
    new_url = "http://node-a-moved.example:8081"
    fleet = _fleet(
        tmp_path,
        {URLS["node-a"]: node_a, URLS["node-b"]: node_b, new_url: moved},
        announce={URLS["node-a"], URLS["node-b"]},
    )

    reply = fleet.chat()
    await fleet.time.advance(7)
    node_a.reported = 0
    assert (await fleet.api("PATCH", "/v1/nodes/node-a", base_url=new_url)).status_code == 200
    await fleet.api("GET", "/health/ready")
    old_reads = node_a.status_reads
    await fleet.time.advance(120)

    assert (node_a.status_reads, node_b.posts, reply.done()) == (old_reads, 0, False)
    assert moved.status_reads >= 20

    node_a.release.set()

    assert (await reply).status_code == 200


class _Status:
    """A status reader whose answers the test scripts, one per read; the last repeats."""

    def __init__(self, *answers: int | None | Exception) -> None:
        self.answers = list(answers)

    async def __call__(self) -> ClientStatusSnapshot | None:
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(answer, Exception):
            raise answer
        return None if answer is None else _snapshot(answer)


def _snapshot(lab_in_flight: int) -> ClientStatusSnapshot:
    return ClientStatusSnapshot(
        contract_version="1",
        catalog_revision="r",
        state="ready",
        ready=True,
        active_engine="splash",
        active_model=MODEL,
        engine_total_slots=1,
        lab_in_flight=lab_in_flight,
        foreign_in_flight=0,
        external_load=False,
        memory_pressure="normal",
        swap_used_mb=0,
        holder=None,
        holder_expires_at=None,
        transition=None,
    )


async def _seconds_until_lost(
    time: VirtualTime,
    book: NodeChatBook,
    reader: _Status,
    sends: dict[int, Callable[[], object]] | None = None,
) -> int:
    """Run a never-finishing chat under the check; the second at which it is declared lost."""
    check = SilenceCheck("node-a", book, reader, time.clock, time.sleep)
    start = time.now

    async def never() -> None:
        await asyncio.Event().wait()

    watcher = asyncio.ensure_future(watch_for_lost_chat(never(), check))
    for second in range(1, 60):
        await time.advance(1)
        if second in (sends or {}):
            (sends or {})[second]()
        if watcher.done():
            break
    with pytest.raises(BackendDeliveryUncertainError):
        await watcher
    return int(time.now - start)


async def test_a_chat_sent_less_than_one_interval_before_a_read_is_not_expected_in_it() -> None:
    time = VirtualTime()
    book = NodeChatBook(time.clock)
    book.enter("node-a")

    # A second chat is sent at 9 s while the node keeps showing one. Our reads fall at 5, 10,
    # 15, ...: at 10 s the new chat is 1 s old and not expected yet, so the first miss is the
    # read at 15 s and the third, at 25 s, loses the chat.
    lost_at = await _seconds_until_lost(
        time, book, _Status(1), sends={9: lambda: book.enter("node-a")}
    )

    assert lost_at == 25


async def test_an_authentication_refusal_neither_counts_nor_clears_the_misses() -> None:
    time = VirtualTime()
    book = NodeChatBook(time.clock)
    book.enter("node-a")
    refusal = NodeAuthenticationError(403, "refused", "no")

    lost_at = await _seconds_until_lost(time, book, _Status(0, 0, refusal, refusal, 0))

    assert lost_at == 25


async def test_a_read_showing_the_chat_starts_the_count_over() -> None:
    time = VirtualTime()
    book = NodeChatBook(time.clock)
    book.enter("node-a")

    lost_at = await _seconds_until_lost(time, book, _Status(0, 0, 1, 0, 0, 0))

    assert lost_at == 30
