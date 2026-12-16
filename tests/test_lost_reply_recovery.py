"""A lost reply to a node switch or release is resolved by reading the node, never by replaying.

Source: issue 137, "after a lost reply, read model status and the reservation holder first" and
"do not replay a started chat, switch or release when delivery is uncertain". The node is the
contract-v1 fake behind HTTPX mock transports; a lost reply is a read timeout raised after the
node did, or did not, act on the request.
"""

from __future__ import annotations

import asyncio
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
from llm_home_lab.leases.runner import run_leased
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

    def lose_reply(self, path: str, *, accepted: bool, times: int = 1) -> None:
        self.lose[path] = _Loss(times, accepted)

    def count(self, path: str) -> int:
        return self.posts.count(path)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.posts.append(path)
        loss = self.lose.get(path)
        if loss is not None and loss.remaining > 0:
            loss.remaining -= 1
            if loss.accepted:
                super()._handle(request)
            elif self.takeover is not None:
                self.holder = self.takeover
            if self.on_loss is not None:
                self.on_loss()
            raise httpx.ReadTimeout("reply lost", request=request)
        if path == STATUS and self.status_unreadable:
            raise httpx.ConnectError("status unreadable", request=request)
        return super()._handle(request)


class Network:
    """One address of a node: all networks of a node share the node's state."""

    def __init__(self, node: FakeNodeClientServer) -> None:
        self.node = node
        self.up = True
        self.requests: list[str] = []

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self._handle)

    async def _handle(self, request: httpx.Request) -> httpx.Response:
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

    async def get_status(self) -> Any:
        status = await super().get_status()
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


def test_a_refused_connection_on_the_switch_is_a_definite_refusal_with_no_status_read(
    fleet: Fleet,
) -> None:
    fleet.node.offline = True
    before = len(fleet.node.posts)

    reply = fleet.lease()

    assert reply.status_code == 409
    assert fleet.node.posts[before:] == [SWITCH]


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


def test_a_lost_switch_reply_is_resolved_over_the_route_in_force_when_the_status_is_read(
    fleet: Fleet,
) -> None:
    fleet.node.lose_reply(SWITCH, accepted=True)
    fleet.node.on_loss = lambda: setattr(fleet.lan, "up", False)

    created = fleet.lease()
    switches_after_create = fleet.node.count(SWITCH)
    fleet.poll()
    heartbeat = fleet.heartbeat(created.json()["token"])

    assert created.json()["state"] == "switch_unconfirmed"
    assert switches_after_create == 1
    assert fleet.node_view()["route"]["active"] == "tailscale"
    assert heartbeat.json()["ready"] is True
    assert fleet.tailnet.requests.index(STATUS) < fleet.tailnet.requests.index(SWITCH)


def test_release_after_the_route_changed_goes_over_the_new_route_once(fleet: Fleet) -> None:
    token = fleet.lease().json()["token"]
    fleet.lan.up = False
    fleet.poll()

    released = fleet.release(token)

    assert fleet.node_view()["route"]["active"] == "tailscale"
    assert released.json()["node_release"] == {"outcome": "released"}
    assert fleet.node.count(RELEASE) == 1
    assert fleet.tailnet.requests.count(RELEASE) == 1
    assert fleet.lan.requests.count(RELEASE) == 0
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


def test_the_runner_prints_a_skipped_node_release_instead_of_released(fleet: Fleet) -> None:
    class _Api:
        def __init__(self, client: TestClient) -> None:
            self.client = client

        def reserve(self, **kwargs: Any) -> dict[str, Any]:
            reply = self.client.post(
                "/v1/node-leases", json={"holder": kwargs["holder"], "host_id": kwargs["host_id"]}
            )
            assert reply.status_code == 201
            return reply.json()  # type: ignore[no-any-return]

        def heartbeat(self, token: str) -> None:
            return None

        def release(self, token: str) -> Any:
            self.client.patch("/v1/nodes/node-a", json={"enabled": False})
            reply = self.client.delete("/v1/node-leases", headers={LEASE_HEADER_NAME: token})
            return reply.json()["node_release"]

    class _Proc:
        def __init__(self, command: list[str], env: dict[str, str]) -> None:
            pass

        def wait(self, timeout: float | None = None) -> int:
            return 0

    lines: list[str] = []

    code = run_leased(
        ["true"],
        _Api(fleet.client),
        base_url="http://orch:8080",
        holder="ada",
        host_id="node-a",
        model=None,
        ceiling_s=None,
        popen=_Proc,  # type: ignore[arg-type]
        stderr=lines.append,
    )

    assert code == 0
    assert "llm-home-lab-run: released node-a" not in lines
    assert any(
        "lease released, node release skipped on node-a" in line and "disabled" in line
        for line in lines
    )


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
