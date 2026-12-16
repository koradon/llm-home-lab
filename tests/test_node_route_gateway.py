"""Gateway behaviour of the LAN/Tailscale route decision, with two simulated networks.

Each address is its own HTTPX mock transport with request counters, and the route clock is
controlled, so no real network or time passes. Source: issue 137, "one route choice for all
traffic to a node".
"""

from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from test_client_discovery import NODE_TOKEN, FakeNodeClientServer

from llm_home_lab.api.app import create_app
from llm_home_lab.backends.client import NodeClientBackend
from llm_home_lab.health.monitor import HealthMonitor
from llm_home_lab.main import create_default_app
from llm_home_lab.observability.alerts import AlertEvaluator
from llm_home_lab.observability.metrics import MetricsRegistry
from llm_home_lab.registry.models import HostCapabilities
from llm_home_lab.registry.registry import HostRegistry
from llm_home_lab.routing.engine import RoutingEngine
from llm_home_lab.routing.models import PolicyRule, RoutingPolicy
from llm_home_lab.scheduling.queue import SchedulingQueue

LAN = "http://192.168.1.20:8081"
TAILNET = "http://100.64.0.7:8081"
MODEL = "gemma-4-e4b"


class CountingServer(FakeNodeClientServer):
    """The fake node, plus a log of every request that reached it."""

    def __init__(self, **options: Any) -> None:
        super().__init__(**options)
        self.requests: list[str] = []
        # Fails only the control-plane reads, so a chat already in flight is untouched.
        self.probes_fail = False

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request.url.path)
        if self.probes_fail and request.url.path.startswith("/v1/node/"):
            raise httpx.ConnectError("probes fail", request=request)
        return super()._handle(request)

    @property
    def generations(self) -> int:
        return len(self.chat_calls)


class Clock:
    def __init__(self) -> None:
        self.now = 5000.0

    def __call__(self) -> float:
        return self.now


def _gateway(
    tmp_path: Path, servers: dict[str, CountingServer], clock: Clock
) -> tuple[TestClient, HostRegistry]:
    registry = HostRegistry(str(tmp_path / "registry.db"))

    def make_client_backend(caps: HostCapabilities) -> NodeClientBackend:
        return NodeClientBackend(
            base_url=caps.base_url,
            timeout=10.0,
            bearer_token=NODE_TOKEN,
            transport=servers[caps.base_url].transport(),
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
    return TestClient(app), registry


def _register(
    client: TestClient,
    *,
    base_url: str = LAN,
    addresses: list[dict[str, str]] | None = None,
    **extra: Any,
) -> None:
    body: dict[str, Any] = {
        "host_id": "node-a",
        "backend_type": "client",
        "context_window": 4096,
        "base_url": base_url,
        "max_concurrent_requests": 2,
        "discovery": "client",
    }
    if addresses is not None:
        body["addresses"] = addresses
    response = client.post("/v1/nodes/register", json=body | extra)
    assert response.status_code == 200


def _both_addresses() -> list[dict[str, str]]:
    return [
        {"url": LAN, "network_type": "lan"},
        {"url": TAILNET, "network_type": "tailscale"},
    ]


def _chat(client: TestClient, *, stream: bool = False) -> httpx.Response:
    return client.post(
        "/v1/chat/completions",
        json={
            "model": MODEL,
            "messages": [{"role": "user", "content": "Answer"}],
            "stream": stream,
        },
    )


def _node(client: TestClient) -> dict[str, Any]:
    (node,) = client.get("/v1/nodes").json()["nodes"]
    return node


def _two_networks(**lan_options: Any) -> dict[str, CountingServer]:
    return {LAN: CountingServer(**lan_options), TAILNET: CountingServer()}


def _poll(client: TestClient) -> None:
    client.get("/health/ready")


def test_chat_uses_the_lan_while_tailscale_only_answers_probes(tmp_path: Path) -> None:
    servers = _two_networks()
    client, _ = _gateway(tmp_path, servers, Clock())
    _register(client, addresses=_both_addresses())
    _poll(client)

    reply = _chat(client)

    assert reply.status_code == 200
    assert servers[LAN].generations == 1
    assert servers[TAILNET].generations == 0
    assert set(servers[TAILNET].requests) <= {"/v1/node/capabilities"}
    assert _node(client)["route"]["active"] == "lan"


@pytest.mark.parametrize("fault", [httpx.ConnectError("refused"), httpx.ConnectTimeout("slow")])
def test_connect_failure_on_lan_sends_the_same_chat_over_tailscale_once(
    tmp_path: Path, fault: httpx.TransportError
) -> None:
    servers = _two_networks(chat_transport_error=fault)
    client, _ = _gateway(tmp_path, servers, Clock())
    _register(client, addresses=_both_addresses())
    _poll(client)

    reply = _chat(client)

    assert reply.status_code == 200
    assert servers[TAILNET].generations == 1
    assert _node(client)["in_flight"] == 0
    assert _node(client)["route"]["active"] == "tailscale"


def test_streamed_chat_also_falls_back_when_the_lan_never_connects(tmp_path: Path) -> None:
    servers = _two_networks(chat_transport_error=httpx.ConnectError("refused"))
    client, _ = _gateway(tmp_path, servers, Clock())
    _register(client, addresses=_both_addresses())
    _poll(client)

    reply = _chat(client, stream=True)

    assert reply.status_code == 200
    assert "hello from client" in reply.text
    assert servers[TAILNET].generations == 1


def test_pool_timeout_on_lan_does_not_try_tailscale(tmp_path: Path) -> None:
    servers = _two_networks(chat_transport_error=httpx.PoolTimeout("no free connection"))
    client, _ = _gateway(tmp_path, servers, Clock())
    _register(client, addresses=_both_addresses())
    _poll(client)

    reply = _chat(client)

    assert reply.status_code >= 500
    assert servers[TAILNET].generations == 0
    assert _node(client)["route"]["active"] == "lan"
    assert _node(client)["in_flight"] == 0


def test_a_reply_lost_after_the_post_is_sent_again_on_the_same_route_never_the_other(
    tmp_path: Path,
) -> None:
    servers = _two_networks(chat_transport_error=httpx.ReadError("reset after post"))
    client, _ = _gateway(tmp_path, servers, Clock())
    _register(client, addresses=_both_addresses())
    _poll(client)

    reply = _chat(client)

    assert reply.status_code == 502
    assert servers[LAN].generations == 2
    assert servers[TAILNET].generations == 0


def test_a_stream_dropped_after_output_is_not_replayed_on_the_other_route(
    tmp_path: Path,
) -> None:
    servers = _two_networks(drop_chat_after_first_chunk=True)
    client, _ = _gateway(tmp_path, servers, Clock())
    _register(client, addresses=_both_addresses())
    _poll(client)

    reply = _chat(client, stream=True)

    assert "partial" in reply.text
    assert servers[LAN].generations == 1
    assert servers[TAILNET].generations == 0


def test_lan_down_at_probe_time_moves_all_traffic_and_lan_returns_after_the_window(
    tmp_path: Path,
) -> None:
    servers = _two_networks()
    clock = Clock()
    client, _ = _gateway(tmp_path, servers, clock)
    _register(client, addresses=_both_addresses())
    servers[LAN].offline = True
    _poll(client)

    served_while_away = _chat(client)
    servers[LAN].offline = False
    _poll(client)
    still_away = _node(client)["route"]["active"]
    clock.now += 31
    _poll(client)

    assert served_while_away.status_code == 200
    assert servers[TAILNET].generations == 1
    assert still_away == "tailscale"
    assert _node(client)["route"]["active"] == "lan"


def test_an_address_answering_as_another_node_receives_no_traffic(tmp_path: Path) -> None:
    servers = {LAN: CountingServer(node_id="someone-else"), TAILNET: CountingServer()}
    client, _ = _gateway(tmp_path, servers, Clock())
    _register(client, addresses=_both_addresses())

    _poll(client)
    reply = _chat(client)

    assert reply.status_code == 200
    assert servers[LAN].generations == 0
    assert servers[TAILNET].generations == 1
    assert _node(client)["route"]["routes"]["lan"]["status"] == "wrong_node"


def test_base_url_only_node_answering_as_another_node_gets_no_traffic_and_no_guess(
    tmp_path: Path,
) -> None:
    servers = {LAN: CountingServer(node_id="someone-else"), TAILNET: CountingServer()}
    client, _ = _gateway(tmp_path, servers, Clock())
    _register(client)

    _poll(client)
    reply = _chat(client)

    assert reply.status_code >= 400
    assert servers[LAN].generations == 0
    assert servers[TAILNET].requests == []


def test_base_url_only_node_that_is_unreachable_gets_no_traffic_elsewhere(
    tmp_path: Path,
) -> None:
    servers = _two_networks()
    servers[LAN].offline = True
    client, _ = _gateway(tmp_path, servers, Clock())
    _register(client)

    _poll(client)
    reply = _chat(client)

    assert reply.status_code >= 400
    assert servers[TAILNET].requests == []


def test_base_url_only_node_is_served_through_that_url(tmp_path: Path) -> None:
    servers = _two_networks()
    client, _ = _gateway(tmp_path, servers, Clock())
    _register(client)
    _poll(client)

    reply = _chat(client)

    assert reply.status_code == 200
    assert servers[LAN].generations == 1


def test_an_authentication_refusal_leaves_the_route_where_it_was(tmp_path: Path) -> None:
    servers = _two_networks()
    servers[LAN].token = "a-different-token"
    client, _ = _gateway(tmp_path, servers, Clock())
    _register(client, addresses=_both_addresses())

    _poll(client)

    route = _node(client)["route"]
    assert route["active"] == "lan"
    assert route["routes"]["lan"]["auth_refused"] is True
    assert route["routes"]["lan"]["status"] == "unknown"
    assert servers[TAILNET].generations == 0


def test_a_disabled_node_gets_no_traffic_of_any_kind(tmp_path: Path) -> None:
    servers = _two_networks()
    client, _ = _gateway(tmp_path, servers, Clock())
    _register(client, addresses=_both_addresses(), enabled=False)

    _poll(client)
    reply = _chat(client)
    lease = client.post("/v1/node-leases", json={"holder": "me", "host_id": "node-a"})

    assert reply.status_code >= 400
    assert lease.status_code >= 400
    assert servers[LAN].requests == []
    assert servers[TAILNET].requests == []
    assert _node(client)["enabled"] is False
    assert _node(client)["status"] == "disabled"


def test_enabling_a_node_brings_it_into_service(tmp_path: Path) -> None:
    servers = _two_networks()
    client, _ = _gateway(tmp_path, servers, Clock())
    _register(client, addresses=_both_addresses(), enabled=False)
    _poll(client)

    assert client.patch("/v1/nodes/node-a", json={"enabled": True}).status_code == 200
    _poll(client)
    reply = _chat(client)

    assert reply.status_code == 200
    assert servers[LAN].generations == 1


def test_a_node_registered_without_the_flag_is_enabled(tmp_path: Path) -> None:
    servers = _two_networks()
    client, _ = _gateway(tmp_path, servers, Clock())

    _register(client)

    assert _node(client)["enabled"] is True


def test_changing_the_route_does_not_rewrite_the_saved_base_url(tmp_path: Path) -> None:
    servers = _two_networks()
    client, registry = _gateway(tmp_path, servers, Clock())
    _register(client, addresses=_both_addresses())
    servers[LAN].offline = True
    _poll(client)

    reply = _chat(client)

    assert reply.status_code == 200
    assert registry.get("node-a").capabilities.base_url == LAN


def test_a_long_prefill_keeps_its_lan_connection_while_the_route_moves_to_tailscale(
    tmp_path: Path,
) -> None:
    servers = _two_networks(hold_user_chats=True)
    client, _ = _gateway(tmp_path, servers, Clock())
    _register(client, addresses=_both_addresses())
    _poll(client)

    with ThreadPoolExecutor(max_workers=1) as pool:
        chat = pool.submit(_chat, client)
        try:
            deadline = time.monotonic() + 5
            while not servers[LAN].user_chats_started and time.monotonic() < deadline:
                time.sleep(0.01)
            servers[LAN].probes_fail = True
            _poll(client)
            route_during_prefill = _node(client)["route"]["active"]
        finally:
            # The fake node releases a held chat only through this event, so a failure above
            # must still set it or the pool would wait on the chat forever.
            servers[LAN].release_chats.set()
        reply = chat.result(timeout=10)

    assert route_during_prefill == "tailscale"
    assert reply.status_code == 200
    assert servers[LAN].generations == 1
    assert servers[TAILNET].generations == 0


def test_both_addresses_down_send_nothing_and_the_lan_recovers_when_it_answers(
    tmp_path: Path,
) -> None:
    servers = _two_networks()
    client, _ = _gateway(tmp_path, servers, Clock())
    _register(client, addresses=_both_addresses())
    servers[LAN].offline = True
    servers[TAILNET].offline = True
    _poll(client)

    reply = _chat(client)
    none_active = _node(client)["route"]["active"]
    servers[LAN].offline = False
    _poll(client)

    assert reply.status_code >= 400
    assert none_active is None
    assert servers[LAN].generations == 0
    assert servers[TAILNET].generations == 0
    assert "/v1/chat/completions" not in servers[LAN].requests
    assert "/v1/chat/completions" not in servers[TAILNET].requests
    assert _node(client)["route"]["active"] == "lan"
    assert _chat(client).status_code == 200


def test_removing_the_tailscale_address_while_on_it_lets_the_lan_come_back(
    tmp_path: Path,
) -> None:
    servers = _two_networks()
    client, _ = _gateway(tmp_path, servers, Clock())
    _register(client, addresses=_both_addresses())
    servers[LAN].offline = True
    _poll(client)
    assert _node(client)["route"]["active"] == "tailscale"

    patched = client.patch(
        "/v1/nodes/node-a", json={"addresses": [{"url": LAN, "network_type": "lan"}]}
    )
    servers[LAN].offline = False
    _poll(client)
    _poll(client)

    assert patched.status_code == 200
    assert _node(client)["route"]["active"] == "lan"
    assert _chat(client).status_code == 200
    assert servers[LAN].generations == 1


def test_disabled_flag_survives_a_gateway_restart_of_the_environment_node(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = str(tmp_path / "env-registry.db")
    monkeypatch.setenv("ORCHESTRATOR_HOST_REGISTRY_DB_PATH", db)
    monkeypatch.setenv("ORCHESTRATOR_STICKY_SESSIONS_DB_PATH", str(tmp_path / "sticky.db"))
    monkeypatch.setenv("ORCHESTRATOR_AUTH_ENABLED", "false")
    monkeypatch.setenv("LMSTUDIO_BASE_URL", "http://lms.local:1234")
    create_default_app()
    registry = HostRegistry(db)
    saved = registry.get("http://lms.local:1234")
    registry.register(
        saved.host_id,
        replace(saved.capabilities, enabled=False),
        saved.capacity,
        at=saved.last_seen,
    )

    create_default_app()

    assert HostRegistry(db).get("http://lms.local:1234").capabilities.enabled is False
