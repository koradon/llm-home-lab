"""A lost reply to a node switch or release is resolved by reading the node, never by replaying.

Source: issue 137, "after a lost reply, read model status and the reservation holder first" and
"do not replay a started chat, switch or release when delivery is uncertain". The node is the
contract-v1 fake behind HTTPX mock transports; a lost reply is a read timeout raised after the
node did, or did not, act on the request.
"""

from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from test_client_discovery import (
    NODE_TOKEN,
    FakeNodeClientServer,
    _announce,
    _chat,
    _make_gateway,
)

from llm_home_lab.api.app import create_app
from llm_home_lab.backends.client import NodeClientBackend
from llm_home_lab.health.monitor import HealthMonitor
from llm_home_lab.leases.models import LEASE_HEADER_NAME
from llm_home_lab.leases.runner import OrchestratorLeaseApi, run_leased
from llm_home_lab.observability.alerts import AlertEvaluator
from llm_home_lab.observability.metrics import MetricsRegistry
from llm_home_lab.registry.models import HostCapabilities
from llm_home_lab.registry.registry import HostRegistry
from llm_home_lab.routing.engine import RoutingEngine
from llm_home_lab.routing.models import PolicyRule, RoutingPolicy
from llm_home_lab.scheduling.queue import SchedulingQueue

LAN = "http://192.168.1.20:8081"
TAILNET = "http://100.64.0.7:8081"
SPARE = "http://192.168.1.30:8081"
SWITCH = "/v1/node/switch"
RELEASE = "/v1/node/release"
STATUS = "/v1/node/status"


@dataclass
class _Loss:
    remaining: int
    accepted: bool
    skip: int = 0


class LossyNode(FakeNodeClientServer):
    """The fake node, whose reply to chosen requests is lost after it did or did not act."""

    def __init__(self, **options: Any) -> None:
        super().__init__(**options)
        self.posts: list[str] = []
        self.lose: dict[str, _Loss] = {}
        self.status_unreadable = False
        # Who holds the reservation when a lost request was not accepted.
        self.takeover: str | None = None
        self.on_loss: Callable[[], None] | None = None
        self.holder_ttl_s = 180
        self._renewals = 0
        # The node acts on a switch and then never answers, until the gateway gives up.
        self.stall_switch_reply = False
        # How long a lost reply takes to time out at the gateway (its node request limit).
        self.loss_delay_s = 0.0

    def lose_reply(self, path: str, *, accepted: bool, times: int = 1, after: int = 0) -> None:
        """Lose the reply to the next ``times`` requests, once ``after`` of them went through."""
        self.lose[path] = _Loss(times, accepted, after)

    def _capabilities_payload(self) -> dict[str, Any]:
        payload = super()._capabilities_payload()
        payload["policy"]["default_holder_ttl_s"] = self.holder_ttl_s
        return payload

    def count(self, path: str) -> int:
        return self.posts.count(path)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.posts.append(path)
        loss = self.lose.get(path)
        if loss is not None and loss.skip > 0:
            loss.skip -= 1
            loss = None
        if loss is not None and loss.remaining > 0:
            loss.remaining -= 1
            if loss.accepted:
                self._process(request)
            elif self.takeover is not None:
                self.holder = self.takeover
            if self.on_loss is not None:
                self.on_loss()
            raise httpx.ReadTimeout("reply lost", request=request)
        if path == STATUS and self.status_unreadable:
            # Connected but never answered: the address stays the route, the status unread.
            raise httpx.ReadTimeout("status unreadable", request=request)
        return self._process(request)

    async def _handle_async(self, request: httpx.Request) -> httpx.Response:
        loss = self.lose.get(request.url.path)
        if self.loss_delay_s and loss is not None and not loss.skip and loss.remaining:
            await asyncio.sleep(self.loss_delay_s)
        reply = await super()._handle_async(request)
        if self.stall_switch_reply and request.url.path == SWITCH:
            await asyncio.sleep(3600)
        return reply

    def _process(self, request: httpx.Request) -> httpx.Response:
        reply = super()._handle(request)
        if request.url.path == SWITCH and self.holder is not None:
            # A processed switch moves the holder's expiry, as the real node's does; the base
            # fake would report the same expiry for every renewal.
            self._renewals += 1
            self.holder_expires_at = f"2026-12-09T19:{5 + self._renewals:02d}:00Z"
        return reply


class Network:
    """One address of a node: all networks of a node share the node's state."""

    def __init__(self, node: FakeNodeClientServer) -> None:
        self.node = node
        self.up = True
        self.requests: list[str] = []
        # Every request sent to this address, including those a down network refused.
        self.attempts: list[str] = []

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self._handle)

    async def _handle(self, request: httpx.Request) -> httpx.Response:
        self.attempts.append(request.url.path)
        if not self.up:
            raise httpx.ConnectError("network is down", request=request)
        self.requests.append(request.url.path)
        return await self.node._handle_async(request)


class Clock:
    def __init__(self) -> None:
        self.now = 5000.0

    def __call__(self) -> float:
        return self.now


class GatedBackend(NodeClientBackend):
    """Holds the first status read, which has already read the node, until the gate opens."""

    gate: asyncio.Event | None = None
    held = False

    async def fetch_status(self) -> Any:
        status = await super().fetch_status()
        gate = GatedBackend.gate
        if gate is not None and not GatedBackend.held:
            GatedBackend.held = True
            await gate.wait()
        return status


def _app(
    tmp_path: Path,
    networks: dict[str, Network],
    clock: Clock,
    backend_class: type[NodeClientBackend] = NodeClientBackend,
) -> tuple[FastAPI, HostRegistry]:
    registry = HostRegistry(str(tmp_path / "registry.db"))

    def make_client_backend(caps: HostCapabilities) -> NodeClientBackend:
        return backend_class(
            base_url=caps.base_url,
            timeout=10.0,
            bearer_token=NODE_TOKEN,
            transport=networks[caps.base_url].transport(),
        )

    app = create_app(
        registry=registry,
        router=RoutingEngine(
            RoutingPolicy(rules=[PolicyRule(name="p", score_fn=lambda c, ctx: -c.latency_ms)])
        ),
        health_monitor=HealthMonitor(),
        scheduling_queue=SchedulingQueue(),
        backend_factories={"client": make_client_backend},
        metrics_registry=MetricsRegistry(),
        alert_evaluator=AlertEvaluator([]),
        key_store=None,
        auth_enabled=False,
        node_token=NODE_TOKEN,
        route_clock=clock,
        dispatch_wait_timeout=0.5,
    )
    return app, registry


def _register(
    client: TestClient, host_id: str, base_url: str, addresses: list[dict[str, str]] | None = None
) -> None:
    body: dict[str, Any] = {
        "host_id": host_id,
        "backend_type": "client",
        "context_window": 4096,
        "base_url": base_url,
        "max_concurrent_requests": 2,
        "discovery": "client",
    }
    if addresses is not None:
        body["addresses"] = addresses
    assert client.post("/v1/nodes/register", json=body).status_code == 200


def _lan_and_tailnet() -> list[dict[str, str]]:
    return [{"url": LAN, "network_type": "lan"}, {"url": TAILNET, "network_type": "tailscale"}]


@dataclass
class Fleet:
    client: TestClient
    node: LossyNode
    lan: Network
    tailnet: Network
    clock: Clock

    def poll(self) -> None:
        self.client.get("/health/ready")

    def lease(self) -> httpx.Response:
        return self.client.post("/v1/node-leases", json={"host_id": "node-a", "holder": "test"})

    def heartbeat(self, token: str) -> httpx.Response:
        return self.client.post("/v1/node-leases/heartbeat", headers={LEASE_HEADER_NAME: token})

    def release(self, token: str) -> httpx.Response:
        return self.client.delete("/v1/node-leases", headers={LEASE_HEADER_NAME: token})

    def node_view(self) -> dict[str, Any]:
        nodes = self.client.get("/v1/nodes").json()["nodes"]
        return next(n for n in nodes if n["host_id"] == "node-a")


@pytest.fixture
def fleet(tmp_path: Path) -> Fleet:
    """node-a on a LAN and a Tailscale address, plus a spare so the lease is allowed."""
    node = LossyNode(node_id="node-a")
    spare = LossyNode(node_id="node-b")
    lan, tailnet = Network(node), Network(node)
    networks = {LAN: lan, TAILNET: tailnet, SPARE: Network(spare)}
    clock = Clock()
    app, _ = _app(tmp_path, networks, clock)
    client = TestClient(app)
    _register(client, "node-a", LAN, _lan_and_tailnet())
    _register(client, "node-b", SPARE)
    client.get("/health/ready")
    return Fleet(client, node, lan, tailnet, clock)


def test_lost_switch_reply_after_acceptance_keeps_the_lease_and_never_resends(
    fleet: Fleet,
) -> None:
    fleet.node.lose_reply(SWITCH, accepted=True)

    reply = fleet.lease()

    assert reply.status_code == 201
    assert reply.json()["ready"] is True
    assert fleet.node.count(SWITCH) == 1
    assert fleet.node.holder == "test"
    assert fleet.node_view()["client_state"]["holder"] == "test"


def test_lost_switch_reply_on_a_switch_the_node_did_not_take_refuses_and_frees_the_node(
    fleet: Fleet,
) -> None:
    fleet.node.lose_reply(SWITCH, accepted=False)

    refused = fleet.lease()
    again = fleet.lease()

    assert refused.status_code == 409
    assert refused.json()["error"]["code"] == "lease_refused"
    assert fleet.node.count(SWITCH) == 2  # the refused request, then the new decision below
    assert fleet.node.count(RELEASE) == 0
    assert again.status_code == 201


def test_a_refused_connection_on_the_switch_is_a_definite_refusal_tried_once_per_route(
    fleet: Fleet,
) -> None:
    fleet.node.offline = True
    before = len(fleet.node.posts)

    reply = fleet.lease()

    assert reply.status_code == 409
    assert fleet.node.posts[before:] == [SWITCH, SWITCH]


def test_lost_switch_reply_with_an_unreadable_status_keeps_the_lease_until_a_read_decides(
    fleet: Fleet,
) -> None:
    fleet.node.lose_reply(SWITCH, accepted=True)
    fleet.node.status_unreadable = True

    created = fleet.lease()
    switches_after_create = fleet.node.count(SWITCH)
    token = created.json()["token"]
    while_unreadable = fleet.heartbeat(token)
    fleet.node.status_unreadable = False
    confirmed = fleet.heartbeat(token)

    assert created.status_code == 201
    assert created.json()["ready"] is False
    assert created.json()["state"] == "switch_unconfirmed"
    assert while_unreadable.json()["state"] == "unreachable"
    assert confirmed.status_code == 200
    assert confirmed.json()["ready"] is True
    assert switches_after_create == 1


def test_an_unconfirmed_lease_ends_when_the_status_shows_the_node_never_took_it(
    fleet: Fleet,
) -> None:
    fleet.node.lose_reply(SWITCH, accepted=False)
    fleet.node.status_unreadable = True
    token = fleet.lease().json()["token"]
    fleet.node.status_unreadable = False

    heartbeat = fleet.heartbeat(token)
    second_heartbeat = fleet.heartbeat(token)

    assert heartbeat.status_code == 409
    assert second_heartbeat.status_code == 403
    assert fleet.node.count(SWITCH) == 1
    assert fleet.node.count(RELEASE) == 0


def test_an_unconfirmed_lease_whose_holder_name_the_node_already_had_is_judged_by_its_model(
    fleet: Fleet,
) -> None:
    """The holder alone does not confirm a switch: an earlier lease left the same name."""
    fleet.node.holder = "test"
    fleet.node.lose_reply(SWITCH, accepted=False)
    fleet.node.status_unreadable = True
    token = _chained_lease(fleet).json()["token"]
    fleet.node.status_unreadable = False

    heartbeat = fleet.heartbeat(token)

    assert heartbeat.status_code == 409
    assert "node release released" in heartbeat.json()["error"]["message"]
    assert fleet.node.count(SWITCH) == 1
    assert fleet.node.count(RELEASE) == 1
    assert fleet.node.holder is None
    assert fleet.node.active_model == "gemma-4-e4b"


def test_an_unconfirmed_chained_lease_the_node_took_is_confirmed_by_the_heartbeat(
    fleet: Fleet,
) -> None:
    fleet.node.holder = "test"
    fleet.node.lose_reply(SWITCH, accepted=True)
    fleet.node.status_unreadable = True
    token = _chained_lease(fleet).json()["token"]
    fleet.node.status_unreadable = False

    heartbeat = fleet.heartbeat(token)

    assert heartbeat.status_code == 200
    assert heartbeat.json()["ready"] is True
    assert fleet.node.count(RELEASE) == 0
    assert fleet.node.active_model == "qwen4-35b-a3b"


def test_a_lost_switch_reply_is_resolved_over_tailscale_when_the_lan_dies_after_the_loss(
    fleet: Fleet,
) -> None:
    fleet.node.lose_reply(SWITCH, accepted=True)
    fleet.node.on_loss = lambda: setattr(fleet.lan, "up", False)

    created = fleet.lease()

    assert created.status_code == 201
    assert created.json()["ready"] is True
    assert fleet.node.count(SWITCH) == 1
    assert fleet.lan.requests.count(SWITCH) == 1
    assert fleet.tailnet.requests.count(SWITCH) == 0
    assert STATUS in fleet.tailnet.requests
    assert fleet.node_view()["route"]["active"] == "tailscale"


def test_release_after_the_route_changed_goes_over_the_new_route_once(fleet: Fleet) -> None:
    token = fleet.lease().json()["token"]
    fleet.lan.up = False
    fleet.poll()

    released = fleet.release(token)

    assert fleet.node_view()["route"]["active"] == "tailscale"
    assert released.json()["node_release"] == {"outcome": "released"}
    assert fleet.node.count(RELEASE) == 1
    assert fleet.tailnet.requests.count(RELEASE) == 1
    assert fleet.lan.attempts.count(RELEASE) == 0
    assert fleet.node.holder is None


def test_lost_release_reply_after_the_node_released_is_confirmed_by_status_not_resent(
    fleet: Fleet,
) -> None:
    token = fleet.lease().json()["token"]
    fleet.node.lose_reply(RELEASE, accepted=True)

    released = fleet.release(token)

    assert released.status_code == 200
    assert released.json()["status"] == "released"
    assert released.json()["node_release"]["outcome"] == "released"
    assert fleet.node.count(RELEASE) == 1


def test_lost_release_reply_on_a_release_not_taken_sends_one_further_release(
    fleet: Fleet,
) -> None:
    token = fleet.lease().json()["token"]
    fleet.node.lose_reply(RELEASE, accepted=False)

    released = fleet.release(token)

    assert released.json()["node_release"]["outcome"] == "released"
    assert fleet.node.count(RELEASE) == 2
    assert fleet.node.holder is None
    assert fleet.node.posts[-3:] == [RELEASE, STATUS, RELEASE]


def test_two_lost_release_replies_stop_after_one_further_release_and_report_failure(
    fleet: Fleet,
) -> None:
    token = fleet.lease().json()["token"]
    fleet.node.lose_reply(RELEASE, accepted=False, times=5)

    released = fleet.release(token)

    node_release = released.json()["node_release"]
    assert released.status_code == 200
    assert released.json()["status"] == "released"
    assert node_release["outcome"] == "failed"
    assert "holder TTL" in node_release["detail"]
    assert fleet.node.count(RELEASE) == 2
    assert fleet.node.holder == "test"


def test_lost_release_reply_with_an_unreadable_status_is_reported_failed_without_a_resend(
    fleet: Fleet,
) -> None:
    token = fleet.lease().json()["token"]
    fleet.node.lose_reply(RELEASE, accepted=False)
    fleet.node.status_unreadable = True

    released = fleet.release(token)

    assert released.json()["node_release"]["outcome"] == "failed"
    assert fleet.node.count(RELEASE) == 1


def test_a_holder_taken_by_someone_else_after_a_lost_release_reply_is_not_released_again(
    fleet: Fleet,
) -> None:
    token = fleet.lease().json()["token"]
    fleet.node.lose_reply(RELEASE, accepted=False)
    fleet.node.takeover = "another-user"

    released = fleet.release(token)

    assert released.json()["node_release"]["outcome"] == "released"
    assert fleet.node.count(RELEASE) == 1
    assert fleet.node.holder == "another-user"


def test_a_force_release_after_a_lost_reply_reads_the_holder_before_sending_another(
    fleet: Fleet,
) -> None:
    fleet.lease()
    fleet.node.lose_reply(RELEASE, accepted=False)

    forced = fleet.client.post("/v1/node-leases/force-release", json={"host_id": "node-a"})

    assert forced.json()["status"] == "force_released"
    assert forced.json()["node_release"]["outcome"] == "released"
    assert fleet.node.release_calls == [
        {"holder": "test", "force": True},
    ]
    assert fleet.node.count(RELEASE) == 2


@pytest.mark.parametrize("path", ["/v1/node-leases", "/v1/node-leases/force-release"])
def test_a_release_on_a_node_that_is_now_disabled_is_reported_skipped(
    fleet: Fleet, path: str
) -> None:
    token = fleet.lease().json()["token"]
    fleet.client.patch("/v1/nodes/node-a", json={"enabled": False})
    before = len(fleet.node.posts)

    if path == "/v1/node-leases":
        reply = fleet.release(token)
    else:
        reply = fleet.client.post(path, json={"host_id": "node-a"})

    node_release = reply.json()["node_release"]
    assert reply.status_code == 200
    assert reply.json()["status"] in ("released", "force_released")
    assert node_release["outcome"] == "skipped"
    assert "disabled" in node_release["detail"]
    assert len(fleet.node.posts) == before
    assert fleet.node.holder == "test"


def test_a_release_on_a_node_deregistered_meanwhile_is_reported_skipped(fleet: Fleet) -> None:
    token = fleet.lease().json()["token"]
    fleet.client.delete("/v1/nodes/node-a")
    before = len(fleet.node.posts)

    reply = fleet.release(token)

    assert reply.status_code == 200
    assert reply.json()["node_release"]["outcome"] == "skipped"
    assert "no longer registered" in reply.json()["node_release"]["detail"]
    assert len(fleet.node.posts) == before


def test_a_release_on_a_node_with_no_route_is_reported_skipped(fleet: Fleet) -> None:
    token = fleet.lease().json()["token"]
    fleet.lan.up = False
    fleet.tailnet.up = False
    fleet.poll()

    reply = fleet.release(token)

    assert reply.json()["node_release"]["outcome"] == "skipped"
    assert fleet.node.count(RELEASE) == 0


def test_a_release_the_node_refuses_is_reported_failed(fleet: Fleet) -> None:
    token = fleet.lease().json()["token"]
    fleet.node.token = "rotated-after-registration"

    reply = fleet.release(token)

    assert reply.status_code == 200
    assert reply.json()["node_release"]["outcome"] == "failed"
    assert fleet.node.holder == "test"


def test_a_release_on_a_static_node_has_nothing_to_release(tmp_path: Path) -> None:
    from test_client_discovery import _StaticFakeBackend

    node = LossyNode(node_id="node-a")
    client, registry = _make_gateway(
        tmp_path,
        {"http://node-a.example:8081": node},
        static_backend=_StaticFakeBackend(["gemma-4-e4b"]),
    )
    from datetime import UTC, datetime

    from llm_home_lab.registry.models import HostCapacity

    for host_id in ("static-a", "static-b"):
        registry.register(
            host_id,
            HostCapabilities(
                backend_type="llamaserver",
                context_window=32768,
                base_url=f"http://{host_id}.example:8081",
                allowed_models=["gemma-4-e4b"],
            ),
            HostCapacity(max_concurrent_requests=4),
            at=datetime.now(UTC),
        )
    token = client.post("/v1/node-leases", json={"host_id": "static-a", "holder": "t"}).json()[
        "token"
    ]

    reply = client.delete("/v1/node-leases", headers={LEASE_HEADER_NAME: token})

    assert reply.json() == {"status": "released", "node_release": {"outcome": "not_applicable"}}


class _ForwardToGateway(httpx.BaseTransport):
    """Carries the runner's real HTTP requests to the in-process gateway."""

    def __init__(self, client: TestClient) -> None:
        self.client = client
        self.timeouts: dict[tuple[str, str], dict[str, float | None]] = {}

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        self.timeouts[(request.method, request.url.path)] = dict(request.extensions["timeout"])
        reply = self.client.request(
            request.method,
            request.url.path,
            headers=dict(request.headers),
            content=request.content,
        )
        return httpx.Response(reply.status_code, json=reply.json())


class _Proc:
    def __init__(self, command: list[str], env: dict[str, str], on_wait: Callable[[], None]):
        self.on_wait = on_wait

    def wait(self, timeout: float | None = None) -> int:
        self.on_wait()
        return 0


def _run_wrapper(fleet: Fleet, on_wait: Callable[[], None]) -> tuple[int, list[str]]:
    transport = _ForwardToGateway(fleet.client)
    api = OrchestratorLeaseApi("http://orch:8080", None, transport=transport)
    lines: list[str] = []

    code = run_leased(
        ["true"],
        api,
        base_url="http://orch:8080",
        holder="ada",
        host_id="node-a",
        model=None,
        ceiling_s=None,
        popen=lambda command, env: _Proc(command, env, on_wait),  # type: ignore[arg-type,return-value]
        stderr=lines.append,
    )

    api.close()
    return code, lines


def test_the_runner_prints_a_skipped_node_release_instead_of_released(fleet: Fleet) -> None:
    code, lines = _run_wrapper(
        fleet, lambda: fleet.client.patch("/v1/nodes/node-a", json={"enabled": False})
    )

    assert code == 0
    assert "llm-home-lab-run: released node-a" not in lines
    assert any(
        "lease released, node release skipped on node-a" in line and "disabled" in line
        for line in lines
    )


def test_the_runner_prints_a_failed_node_release_the_gateway_reports(fleet: Fleet) -> None:
    fleet.node.lose_reply(RELEASE, accepted=False, times=5)

    code, lines = _run_wrapper(fleet, lambda: None)

    assert code == 0
    assert any("node release failed on node-a" in line for line in lines)


def test_the_runner_prints_released_when_the_node_release_was_confirmed(fleet: Fleet) -> None:
    fleet.node.lose_reply(RELEASE, accepted=True)

    code, lines = _run_wrapper(fleet, lambda: None)

    assert code == 0
    assert "llm-home-lab-run: released node-a" in lines


def test_the_runner_waits_out_a_recovery_but_not_an_unreachable_gateway(fleet: Fleet) -> None:
    """A recovery sends and reads several times at the node limit (10 s) each; connecting to
    the gateway keeps the runner's earlier 10 s limit."""
    transport = _ForwardToGateway(fleet.client)
    api = OrchestratorLeaseApi("http://orch:8080", None, transport=transport)

    lease = api.reserve(holder="ada", host_id="node-a", model=None, ceiling_s=None)
    api.heartbeat(str(lease["token"]))
    api.release(str(lease["token"]))
    api.close()

    node_limit_s = 10.0
    assert set(transport.timeouts) == {
        ("POST", "/v1/node-leases"),
        ("POST", "/v1/node-leases/heartbeat"),
        ("DELETE", "/v1/node-leases"),
    }
    for timeouts in transport.timeouts.values():
        assert timeouts["read"] > 3 * node_limit_s  # type: ignore[operator]
        assert timeouts["connect"] == 10.0


def test_the_wrapper_over_real_http_waits_for_a_slow_recovery_and_leaves_no_lease(
    tmp_path: Path,
) -> None:
    """Real gateway socket and runner client; each lost node reply takes a node limit to end.

    Time is scaled down: a lost reply takes 1.5 s here instead of the 10 s node limit, so a
    wrapper whose timeout matched the gateway's node limit would give up the same way.
    """
    import socket

    import uvicorn

    node = LossyNode(node_id="node-a")
    spare = LossyNode(node_id="node-b")
    node.lose_reply(SWITCH, accepted=True)
    node.lose_reply(RELEASE, accepted=True)
    node.loss_delay_s = 1.5
    networks = {LAN: Network(node), SPARE: Network(spare)}
    app, _ = _app(tmp_path, networks, Clock())
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    assert _wait_until(lambda: server.started)
    base = f"http://127.0.0.1:{port}"
    try:
        httpx.post(
            f"{base}/v1/nodes/register",
            json={
                "host_id": "node-a",
                "backend_type": "client",
                "context_window": 4096,
                "base_url": LAN,
                "max_concurrent_requests": 2,
                "discovery": "client",
            },
        )
        httpx.post(
            f"{base}/v1/nodes/register",
            json={
                "host_id": "node-b",
                "backend_type": "client",
                "context_window": 4096,
                "base_url": SPARE,
                "max_concurrent_requests": 2,
                "discovery": "client",
            },
        )
        httpx.get(f"{base}/health/ready")
        api = OrchestratorLeaseApi(base, None)
        lines: list[str] = []

        code = run_leased(
            ["true"],
            api,
            base_url=base,
            holder="ada",
            host_id="node-a",
            model=None,
            ceiling_s=None,
            stderr=lines.append,
        )

        api.close()
        again = httpx.post(f"{base}/v1/node-leases", json={"host_id": "node-a", "holder": "next"})
    finally:
        server.should_exit = True
        thread.join(timeout=10)

    assert code == 0, lines
    assert "llm-home-lab-run: released node-a" in lines
    assert node.count(RELEASE) == 1
    assert node.holder == "next"
    assert again.status_code == 201


def _wait_until(predicate: Any, *, seconds: float = 5.0) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()  # type: ignore[no-any-return]


def _auto_gateway(tmp_path: Path, node: LossyNode, *, dwell_s: float = 0.05) -> TestClient:
    # A long dwell keeps the gateway from deciding on a second switch while a test watches
    # what follows the lost reply; the short cold budget ends a chat nobody could serve.
    node.drain_timeout_s = node.cold_warmup_timeout_s = 1
    url = "http://node-a.example:8081"
    client, _ = _make_gateway(
        tmp_path,
        {url: node},
        min_model_dwell_s=dwell_s,
        model_idle_timeout_s=0.05,
        dispatch_poll_interval=0.01,
        dispatch_wait_timeout=1.0,
    )
    return client


def test_automatic_switch_lost_reply_after_acceptance_reads_status_before_any_release(
    tmp_path: Path,
) -> None:
    node = LossyNode()
    node.lose_reply(SWITCH, accepted=True)
    client = _auto_gateway(tmp_path, node)

    with client:
        _announce(client, node.node_id, "http://node-a.example:8081")
        reply = client.post("/v1/chat/completions", json=_chat())
        released = _wait_until(lambda: node.count(RELEASE) == 1)

    after_switch = node.posts[node.posts.index(SWITCH) + 1 :]
    assert reply.status_code == 200
    assert node.count(SWITCH) == 1
    assert released
    assert after_switch.index(STATUS) < after_switch.index(RELEASE)


def test_automatic_switch_lost_reply_on_a_switch_not_taken_releases_nothing(
    tmp_path: Path,
) -> None:
    node = LossyNode()
    node.lose_reply(SWITCH, accepted=False)
    client = _auto_gateway(tmp_path, node, dwell_s=60)

    with client:
        _announce(client, node.node_id, "http://node-a.example:8081")
        reply = client.post("/v1/chat/completions", json=_chat())

    assert reply.status_code == 503
    assert node.count(SWITCH) == 1
    assert node.count(RELEASE) == 0
    assert not node.chat_calls


def test_automatic_switch_lost_reply_with_the_holder_taken_by_someone_else_never_releases_it(
    tmp_path: Path,
) -> None:
    node = LossyNode()
    node.lose_reply(SWITCH, accepted=False)
    node.takeover = "someone-else"
    client = _auto_gateway(tmp_path, node, dwell_s=60)

    with client:
        _announce(client, node.node_id, "http://node-a.example:8081")
        reply = client.post("/v1/chat/completions", json=_chat())

    assert reply.status_code == 503
    assert node.count(SWITCH) == 1
    assert node.count(RELEASE) == 0
    assert node.holder == "someone-else"


def test_automatic_switch_lost_reply_with_an_unreadable_status_leaves_the_holder_to_its_ttl(
    tmp_path: Path,
) -> None:
    node = LossyNode()
    node.lose_reply(SWITCH, accepted=True)
    node.on_loss = lambda: setattr(node, "status_unreadable", True)
    client = _auto_gateway(tmp_path, node, dwell_s=60)

    with client:
        _announce(client, node.node_id, "http://node-a.example:8081")
        reply = client.post("/v1/chat/completions", json=_chat())

    assert reply.status_code == 503
    assert node.count(SWITCH) == 1
    assert node.count(RELEASE) == 0
    assert node.holder is not None


def _chained_lease(fleet: Fleet) -> httpx.Response:
    return fleet.client.post(
        "/v1/node-leases",
        json={"host_id": "node-a", "holder": "test", "model": "qwen4-35b-a3b"},
    )


def test_lost_reply_on_a_chained_switch_the_node_never_took_frees_the_holder_it_still_has(
    fleet: Fleet,
) -> None:
    """The holder is already ours, so 'holder ours' alone does not show the model switched."""
    fleet.node.holder = "test"
    fleet.node.lose_reply(SWITCH, accepted=False)

    reply = _chained_lease(fleet)

    assert reply.status_code == 409
    assert "node release released" in reply.json()["error"]["message"]
    assert fleet.node.count(SWITCH) == 1
    assert fleet.node.count(RELEASE) == 1
    assert fleet.node.holder is None
    assert fleet.node.active_model == "gemma-4-e4b"


def test_a_lost_switch_reply_while_the_node_releases_the_same_holder_name_is_not_taken(
    fleet: Fleet,
) -> None:
    """An earlier lease under this holder name was released while its switch still ran: the
    node keeps the holder until it is back on its default, and refuses a new switch meanwhile."""
    fleet.node.holder = "test"
    fleet.node.state = "releasing"
    fleet.node.ready = False
    fleet.node.transition = {"stage": "drain", "elapsed_s": 0.2}
    fleet.node.lose_reply(SWITCH, accepted=False)

    reply = _chained_lease(fleet)

    assert reply.status_code == 409
    assert "was not taken" in reply.json()["error"]["message"]
    assert fleet.node.count(SWITCH) == 1


def test_a_refused_chained_lease_whose_node_release_failed_reports_and_logs_it(
    fleet: Fleet, caplog: pytest.LogCaptureFixture
) -> None:
    fleet.node.holder = "test"
    fleet.node.lose_reply(SWITCH, accepted=False)
    fleet.node.lose_reply(RELEASE, accepted=False, times=5)

    with caplog.at_level("WARNING", logger="llm_home_lab.health"):
        reply = _chained_lease(fleet)

    assert reply.status_code == 409
    assert "node release failed" in reply.json()["error"]["message"]
    assert any("client holder release failed on node-a" in r.getMessage() for r in caplog.records)
    assert fleet.node.count(RELEASE) == 2
    assert fleet.node.holder == "test"


def test_lost_reply_on_a_chained_switch_the_node_took_keeps_the_lease_and_sends_no_release(
    fleet: Fleet,
) -> None:
    fleet.node.holder = "test"
    fleet.node.lose_reply(SWITCH, accepted=True)

    reply = _chained_lease(fleet)

    assert reply.status_code == 201
    assert reply.json()["ready"] is True
    assert fleet.node.active_model == "qwen4-35b-a3b"
    assert fleet.node.count(SWITCH) == 1
    assert fleet.node.count(RELEASE) == 0


def _renewal_warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if "renewal" in r.getMessage()]


def test_a_heartbeat_renewal_whose_reply_was_lost_and_never_landed_is_not_called_renewed(
    fleet: Fleet, caplog: pytest.LogCaptureFixture
) -> None:
    token = fleet.lease().json()["token"]
    expiry_before = fleet.node.holder_expires_at
    fleet.node.lose_reply(SWITCH, accepted=False)

    with caplog.at_level("WARNING", logger="llm_home_lab.health"):
        beat = fleet.heartbeat(token)

    assert beat.status_code == 200
    assert fleet.node.count(SWITCH) == 2
    assert fleet.node.holder_expires_at == expiry_before
    assert any("not taken" in line for line in _renewal_warnings(caplog))


def test_a_heartbeat_renewal_whose_reply_was_lost_after_it_landed_is_confirmed_by_the_expiry(
    fleet: Fleet, caplog: pytest.LogCaptureFixture
) -> None:
    token = fleet.lease().json()["token"]
    expiry_before = fleet.node.holder_expires_at
    fleet.node.lose_reply(SWITCH, accepted=True)

    with caplog.at_level("WARNING", logger="llm_home_lab.health"):
        beat = fleet.heartbeat(token)

    assert beat.status_code == 200
    assert fleet.node.count(SWITCH) == 2
    assert fleet.node.holder_expires_at != expiry_before
    assert _renewal_warnings(caplog) == []


def test_a_lost_heartbeat_renewal_with_the_holder_gone_to_someone_else_is_not_called_renewed(
    fleet: Fleet, caplog: pytest.LogCaptureFixture
) -> None:
    token = fleet.lease().json()["token"]
    fleet.node.lose_reply(SWITCH, accepted=False)
    fleet.node.takeover = "another-user"

    with caplog.at_level("WARNING", logger="llm_home_lab.health"):
        beat = fleet.heartbeat(token)

    assert beat.status_code == 200
    assert fleet.node.count(SWITCH) == 2
    assert fleet.node.holder == "another-user"
    assert any("not taken" in line for line in _renewal_warnings(caplog))


def test_the_lan_dying_after_a_lost_release_reply_is_read_over_tailscale_not_resent(
    fleet: Fleet,
) -> None:
    token = fleet.lease().json()["token"]
    fleet.node.lose_reply(RELEASE, accepted=True)
    fleet.node.on_loss = lambda: setattr(fleet.lan, "up", False)

    released = fleet.release(token)

    assert released.json()["node_release"]["outcome"] == "released"
    assert fleet.node.count(RELEASE) == 1
    assert fleet.tailnet.requests.count(STATUS) >= 1
    assert fleet.tailnet.requests.count(RELEASE) == 0
    assert fleet.node.holder is None


def test_a_release_sent_after_the_lan_died_unseen_goes_over_tailscale(fleet: Fleet) -> None:
    token = fleet.lease().json()["token"]
    fleet.lan.up = False

    released = fleet.release(token)

    assert released.json()["node_release"] == {"outcome": "released"}
    assert fleet.tailnet.requests.count(RELEASE) == 1
    assert fleet.lan.requests.count(RELEASE) == 0
    assert fleet.node.holder is None


def test_a_switch_sent_after_the_lan_died_unseen_goes_over_tailscale_once(fleet: Fleet) -> None:
    fleet.lan.up = False

    created = fleet.lease()

    assert created.status_code == 201
    assert fleet.tailnet.requests.count(SWITCH) == 1
    assert fleet.lan.requests.count(SWITCH) == 0
    assert fleet.node.holder == "test"


def test_a_heartbeat_after_the_lan_died_unseen_reads_and_renews_over_tailscale(
    fleet: Fleet,
) -> None:
    token = fleet.lease().json()["token"]
    fleet.lan.up = False

    beat = fleet.heartbeat(token)

    assert beat.json()["ready"] is True
    assert fleet.tailnet.requests.count(STATUS) >= 1
    assert fleet.tailnet.requests.count(SWITCH) == 1


def test_a_cancelled_switch_the_node_accepted_is_released_once_the_status_shows_it_ours(
    tmp_path: Path,
) -> None:
    node = LossyNode()
    node.stall_switch_reply = True
    client = _auto_gateway(tmp_path, node, dwell_s=60)

    with client:
        _announce(client, node.node_id, "http://node-a.example:8081")
        reply = client.post("/v1/chat/completions", json=_chat())
        released = _wait_until(lambda: node.count(RELEASE) == 1)

    assert reply.status_code == 503
    assert released
    assert node.count(SWITCH) == 1
    assert node.count(RELEASE) == 1
    assert node.holder is None
    after_switch = node.posts[node.posts.index(SWITCH) + 1 :]
    assert after_switch.index(STATUS) < after_switch.index(RELEASE)


def test_an_automatic_release_the_gateway_cannot_send_is_logged_as_skipped(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    node = LossyNode()
    url = "http://node-a.example:8081"
    node.drain_timeout_s = node.cold_warmup_timeout_s = 1
    client, _ = _make_gateway(
        tmp_path,
        {url: node},
        min_model_dwell_s=0.05,
        model_idle_timeout_s=1.5,
        dispatch_poll_interval=0.01,
        dispatch_wait_timeout=1.0,
    )

    with caplog.at_level("WARNING", logger="llm_home_lab.health"), client:
        _announce(client, node.node_id, url)
        reply = client.post("/v1/chat/completions", json=_chat())
        client.patch(f"/v1/nodes/{node.node_id}", json={"enabled": False})
        logged = _wait_until(
            lambda: any(
                "automatic holder release" in r.getMessage() and "skipped" in r.getMessage()
                for r in caplog.records
            ),
            seconds=8,
        )

    assert reply.status_code == 200
    assert logged
    assert node.count(RELEASE) == 0


def test_an_automatic_renewal_whose_reply_was_lost_and_never_landed_is_sent_again_as_new(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    node = LossyNode()
    node.holder_ttl_s = 2
    node.lose_reply(SWITCH, accepted=False, after=1)
    url = "http://node-a.example:8081"
    node.drain_timeout_s = node.cold_warmup_timeout_s = 1
    client, _ = _make_gateway(
        tmp_path,
        {url: node},
        min_model_dwell_s=0.05,
        model_idle_timeout_s=6,
        dispatch_poll_interval=0.01,
        dispatch_wait_timeout=1.0,
    )

    with caplog.at_level("WARNING", logger="llm_home_lab.health"), client:
        _announce(client, node.node_id, url)
        client.post("/v1/chat/completions", json=_chat())
        renewed_again = _wait_until(lambda: node.count(SWITCH) >= 3, seconds=8)

    assert renewed_again
    assert any("not taken" in line for line in _renewal_warnings(caplog))


def test_an_automatic_renewal_lost_with_the_status_unreadable_is_not_sent_again(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    node = LossyNode()
    node.holder_ttl_s = 2
    node.lose_reply(SWITCH, accepted=False, after=1)
    node.on_loss = lambda: setattr(node, "status_unreadable", True)
    url = "http://node-a.example:8081"
    node.drain_timeout_s = node.cold_warmup_timeout_s = 1
    client, _ = _make_gateway(
        tmp_path,
        {url: node},
        min_model_dwell_s=0.05,
        model_idle_timeout_s=6,
        dispatch_poll_interval=0.01,
        dispatch_wait_timeout=1.0,
    )

    with caplog.at_level("WARNING", logger="llm_home_lab.health"), client:
        _announce(client, node.node_id, url)
        client.post("/v1/chat/completions", json=_chat())
        lost = _wait_until(lambda: node.count(SWITCH) >= 2, seconds=8)
        resent = _wait_until(lambda: node.count(SWITCH) >= 3, seconds=3)

    assert lost
    assert not resent
    assert any("not confirmed" in line for line in _renewal_warnings(caplog))


def test_an_automatic_renewal_whose_reply_was_lost_after_it_landed_waits_for_the_next_half_ttl(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    node = LossyNode()
    node.holder_ttl_s = 2
    node.lose_reply(SWITCH, accepted=True, after=1)
    url = "http://node-a.example:8081"
    node.drain_timeout_s = node.cold_warmup_timeout_s = 1
    client, _ = _make_gateway(
        tmp_path,
        {url: node},
        min_model_dwell_s=0.05,
        model_idle_timeout_s=6,
        dispatch_poll_interval=0.01,
        dispatch_wait_timeout=1.0,
    )

    with caplog.at_level("WARNING", logger="llm_home_lab.health"), client:
        _announce(client, node.node_id, url)
        client.post("/v1/chat/completions", json=_chat())
        lost = _wait_until(lambda: node.count(SWITCH) >= 2, seconds=8)
        # Half the holder TTL is 1 s; the next renewal is due that long after the lost one.
        resent_early = _wait_until(lambda: node.count(SWITCH) >= 3, seconds=0.5)
        renewed_on_time = _wait_until(lambda: node.count(SWITCH) >= 3, seconds=8)

    assert lost
    assert not resent_early
    assert renewed_on_time
    assert _renewal_warnings(caplog) == []


def test_an_automatic_renewal_lost_while_another_holder_took_the_node_ends_without_a_release(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    node = LossyNode()
    node.holder_ttl_s = 2
    node.lose_reply(SWITCH, accepted=False, after=1)
    node.takeover = "someone-else"
    url = "http://node-a.example:8081"
    node.drain_timeout_s = node.cold_warmup_timeout_s = 1
    client, _ = _make_gateway(
        tmp_path,
        {url: node},
        min_model_dwell_s=0.05,
        model_idle_timeout_s=6,
        dispatch_poll_interval=0.01,
        dispatch_wait_timeout=1.0,
    )

    with caplog.at_level("WARNING", logger="llm_home_lab.health"), client:
        _announce(client, node.node_id, url)
        client.post("/v1/chat/completions", json=_chat())
        ended = _wait_until(
            lambda: any("no longer ours" in line for line in _renewal_warnings(caplog)),
            seconds=8,
        )
        released = _wait_until(lambda: node.count(RELEASE) >= 1, seconds=1)

    assert ended
    assert not released
    assert node.count(SWITCH) == 2
    assert node.holder == "someone-else"


def test_a_lost_reply_on_a_chained_automatic_switch_not_taken_releases_the_holder_it_kept(
    tmp_path: Path,
) -> None:
    """The second model reuses the gateway's holder, so 'holder ours' alone shows nothing."""
    node = LossyNode()
    node.extra_models = [
        {
            **node._capabilities_payload()["engines"][0]["models"][0],
            "id": "second-llama",
            "presence": "cold",
            "aliases": [],
        }
    ]
    node.drain_timeout_s = node.cold_warmup_timeout_s = 1
    url = "http://node-a.example:8081"
    client, _ = _make_gateway(
        tmp_path,
        {url: node},
        min_model_dwell_s=0.05,
        model_idle_timeout_s=60,
        dispatch_poll_interval=0.01,
        dispatch_wait_timeout=1.0,
    )

    with client:
        _announce(client, node.node_id, url)
        first = client.post("/v1/chat/completions", json=_chat())
        automatic_holder = node.holder
        node.lose_reply(SWITCH, accepted=False)
        client.post("/v1/chat/completions", json=_chat("second-llama"))
        released = _wait_until(lambda: node.count(RELEASE) >= 1)

    after_lost = node.posts[_nth(node.posts, SWITCH, 2) + 1 :]
    assert first.status_code == 200
    assert automatic_holder is not None
    assert released
    assert node.release_calls[0]["holder"] == automatic_holder
    assert after_lost.index(STATUS) < after_lost.index(RELEASE)
    assert SWITCH not in after_lost[: after_lost.index(RELEASE)]


def _nth(items: list[str], item: str, n: int) -> int:
    """Index of the n-th (1-based) occurrence of ``item``."""
    return [i for i, value in enumerate(items) if value == item][n - 1]


async def _register_pair(gateway: httpx.AsyncClient) -> None:
    for host_id, url in (("node-a", LAN), ("node-b", SPARE)):
        await gateway.post(
            "/v1/nodes/register",
            json={
                "host_id": host_id,
                "backend_type": "client",
                "context_window": 4096,
                "base_url": url,
                "max_concurrent_requests": 2,
                "discovery": "client",
            },
        )
    await gateway.get("/health/ready")


async def test_lease_endpoints_write_client_status_only_under_the_status_lock(
    tmp_path: Path,
) -> None:
    """A status read that began earlier must not overwrite a status written after it."""
    node = LossyNode(node_id="node-a")
    spare = LossyNode(node_id="node-b")
    networks = {LAN: Network(node), SPARE: Network(spare)}
    app, _ = _app(tmp_path, networks, Clock(), GatedBackend)
    transport = httpx.ASGITransport(app=app)

    async with httpx.AsyncClient(transport=transport, base_url="http://gateway") as gateway:
        await _register_pair(gateway)

        async def holder() -> str | None:
            nodes = (await gateway.get("/v1/nodes")).json()["nodes"]
            return next(n for n in nodes if n["host_id"] == "node-a")["client_state"]["holder"]

        # The poll reads "no holder", then waits at the gate while it owns the lock.
        GatedBackend.gate, GatedBackend.held = asyncio.Event(), False
        poll = asyncio.create_task(gateway.get("/health/ready"))
        while not GatedBackend.held:
            await asyncio.sleep(0.01)
        lease = asyncio.create_task(
            gateway.post("/v1/node-leases", json={"host_id": "node-a", "holder": "test"})
        )
        await asyncio.sleep(0.2)
        GatedBackend.gate.set()
        await poll
        created = await lease

        assert created.status_code == 201
        assert await holder() == "test"

        # The same for a heartbeat: its read is newer than the poll's and must win. Another
        # holder keeps the heartbeat from renewing, which would write the status once more.
        token = created.json()["token"]
        node.holder = None
        GatedBackend.gate, GatedBackend.held = asyncio.Event(), False
        poll = asyncio.create_task(gateway.get("/health/ready"))
        while not GatedBackend.held:
            await asyncio.sleep(0.01)
        node.holder = "another-user"
        heartbeat = asyncio.create_task(
            gateway.post("/v1/node-leases/heartbeat", headers={LEASE_HEADER_NAME: token})
        )
        await asyncio.sleep(0.2)
        GatedBackend.gate.set()
        await poll
        beat = await heartbeat

        assert beat.status_code == 200
        assert await holder() == "another-user"
    GatedBackend.gate = None


async def test_a_release_cannot_land_between_a_heartbeats_read_and_its_renewal(
    tmp_path: Path,
) -> None:
    """The heartbeat holds the lock from its read to its renewal, so the release waits for both."""
    node = LossyNode(node_id="node-a")
    spare = LossyNode(node_id="node-b")
    networks = {LAN: Network(node), SPARE: Network(spare)}
    app, _ = _app(tmp_path, networks, Clock(), GatedBackend)
    transport = httpx.ASGITransport(app=app)

    async with httpx.AsyncClient(transport=transport, base_url="http://gateway") as gateway:
        await _register_pair(gateway)
        created = await gateway.post("/v1/node-leases", json={"host_id": "node-a", "holder": "t"})
        token = created.json()["token"]
        headers = {LEASE_HEADER_NAME: token}

        GatedBackend.gate, GatedBackend.held = asyncio.Event(), False
        heartbeat = asyncio.create_task(gateway.post("/v1/node-leases/heartbeat", headers=headers))
        while not GatedBackend.held:
            await asyncio.sleep(0.01)
        release = asyncio.create_task(gateway.delete("/v1/node-leases", headers=headers))
        await asyncio.sleep(0.2)
        GatedBackend.gate.set()
        beat = await heartbeat
        released = await release

    GatedBackend.gate = None
    assert beat.status_code == 200
    assert released.json()["node_release"]["outcome"] == "released"
    assert node.posts[-2:] == [SWITCH, RELEASE]
    assert node.holder is None


async def test_a_heartbeat_queued_before_a_release_does_not_renew_the_ended_lease(
    tmp_path: Path,
) -> None:
    """A heartbeat that passed the lease check before a release ended the lease, and then waited
    for the status lock, checks the lease again and sends no renewal for it."""
    node = LossyNode(node_id="node-a")
    spare = LossyNode(node_id="node-b")
    networks = {LAN: Network(node), SPARE: Network(spare)}
    app, _ = _app(tmp_path, networks, Clock(), GatedBackend)
    transport = httpx.ASGITransport(app=app)

    async with httpx.AsyncClient(transport=transport, base_url="http://gateway") as gateway:
        await _register_pair(gateway)
        created = await gateway.post("/v1/node-leases", json={"host_id": "node-a", "holder": "t"})
        headers = {LEASE_HEADER_NAME: created.json()["token"]}
        before = len(node.posts)
        GatedBackend.gate, GatedBackend.held = asyncio.Event(), False
        first = asyncio.create_task(gateway.post("/v1/node-leases/heartbeat", headers=headers))
        while not GatedBackend.held:
            await asyncio.sleep(0.01)
        second = asyncio.create_task(gateway.post("/v1/node-leases/heartbeat", headers=headers))
        await asyncio.sleep(0.2)
        release = asyncio.create_task(gateway.delete("/v1/node-leases", headers=headers))
        await asyncio.sleep(0.2)

        GatedBackend.gate.set()
        first_beat = await first
        second_beat = await second
        released = await release

    GatedBackend.gate = None
    assert first_beat.status_code == 200
    assert second_beat.status_code == 403
    assert released.json()["node_release"]["outcome"] == "released"
    assert node.posts[before:].count(SWITCH) == 1
    assert node.holder is None


async def test_a_heartbeats_older_read_never_overwrites_a_newer_poll(tmp_path: Path) -> None:
    """A poll that starts while a heartbeat holds its read waits, so its newer read wins."""
    node = LossyNode(node_id="node-a")
    spare = LossyNode(node_id="node-b")
    networks = {LAN: Network(node), SPARE: Network(spare)}
    app, _ = _app(tmp_path, networks, Clock(), GatedBackend)
    transport = httpx.ASGITransport(app=app)

    async with httpx.AsyncClient(transport=transport, base_url="http://gateway") as gateway:
        await _register_pair(gateway)
        created = await gateway.post("/v1/node-leases", json={"host_id": "node-a", "holder": "t"})
        # Another holder keeps the heartbeat from renewing, whose reply would carry a new read.
        node.holder = "another-user"
        GatedBackend.gate, GatedBackend.held = asyncio.Event(), False
        heartbeat = asyncio.create_task(
            gateway.post(
                "/v1/node-leases/heartbeat", headers={LEASE_HEADER_NAME: created.json()["token"]}
            )
        )
        while not GatedBackend.held:
            await asyncio.sleep(0.01)
        node.swap_used_mb = 4096
        poll = asyncio.create_task(gateway.get("/health/ready"))
        await asyncio.sleep(0.2)
        GatedBackend.gate.set()
        await heartbeat
        await poll
        nodes = (await gateway.get("/v1/nodes")).json()["nodes"]

    GatedBackend.gate = None
    seen = next(n for n in nodes if n["host_id"] == "node-a")["client_state"]
    assert seen["swap_used_mb"] == 4096
