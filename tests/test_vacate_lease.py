"""Vacate leases: lend one shared node, engine stopped, to a benchmark that needs the whole machine.

Intent (ADR 0030): a benchmark gets a node with nothing else resident, the other nodes keep
serving ordinary traffic, and the node returns to its default model when the lease ends. A node
that still holds an earlier holder, or is mid-move, refuses a vacate as worth waiting for, so
``llm-home-lab-run --wait`` keeps waiting (node test lease spec, "Lending a node with its engine
stopped").
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from test_client_discovery import (
    FakeNodeClientServer,
    _announce_all,
    _chat,
    _client_nodes,
    _make_gateway,
)

from llm_home_lab.leases.models import LEASE_HEADER_NAME
from llm_home_lab.leases.runner import OrchestratorLeaseApi, main, run_leased


def _through(client: TestClient) -> httpx.MockTransport:
    """Send the wrapper's real HTTP calls into the in-process gateway."""

    def handler(request: httpx.Request) -> httpx.Response:
        headers = {k: v for k, v in request.headers.items() if k.lower() != "host"}
        response = client.request(
            request.method, request.url.path, content=request.content, headers=headers
        )
        return httpx.Response(
            response.status_code, content=response.content, headers=response.headers
        )

    return httpx.MockTransport(handler)


def _two_nodes(**node_options: Any) -> tuple[dict[str, FakeNodeClientServer], FakeNodeClientServer]:
    servers = _client_nodes("node-a", "node-b", **node_options)
    return servers, servers["http://node-b.example:8081"]


def test_the_command_runs_only_once_the_engine_stops_and_the_node_comes_back_after(
    tmp_path: Path,
) -> None:
    servers, borrowed = _two_nodes(vacate_polls_until_vacant=2)
    logs: list[str] = []
    seen_by_command: dict[str, Any] = {}

    with _gateway(tmp_path, servers) as client:
        api = OrchestratorLeaseApi("http://testserver", None, transport=_through(client))

        class _Benchmark:
            def __init__(self, command: list[str], env: dict[str, str]) -> None:
                nodes = {n["host_id"]: n for n in client.get("/v1/nodes").json()["nodes"]}
                ordinary = client.post("/v1/chat/completions", json=_chat("gemma-4-e4b"))
                seen_by_command.update(
                    node_id=env["LLM_HOME_LAB_NODE_ID"],
                    state=borrowed.state,
                    active_model=borrowed.active_model,
                    lease=nodes["node-b"]["lease"],
                    ordinary_status=ordinary.status_code,
                    ordinary_node=ordinary.headers.get("x-backend-id"),
                )

            def wait(self, timeout: float | None = None) -> int:
                return 0

            def terminate(self) -> None:
                pass

        exit_code = run_leased(
            ["benchmark"],
            api,
            base_url="http://testserver",
            holder="isolated-benchmark",
            host_id="node-b",
            model=None,
            ceiling_s=600,
            vacate=True,
            switch_timeout_s=10.0,
            switch_poll_s=0.01,
            popen=_Benchmark,  # type: ignore[arg-type]
            stderr=logs.append,
        )

    assert exit_code == 0
    assert any("waiting for node-b to stop its engine" in line for line in logs)
    assert seen_by_command["node_id"] == "node-b"
    assert seen_by_command["state"] == "vacant"
    assert seen_by_command["active_model"] is None
    assert seen_by_command["lease"]["holder"] == "isolated-benchmark"
    assert seen_by_command["lease"]["vacate"] is True
    assert seen_by_command["ordinary_status"] == 200
    assert seen_by_command["ordinary_node"] == "node-a"
    assert borrowed.vacate_calls[0]["holder"] == "isolated-benchmark"
    assert borrowed.release_calls == [{"holder": "isolated-benchmark", "force": False}]
    assert borrowed.active_model == "gemma-4-e4b"


def test_a_heartbeat_renews_the_node_holder_once_the_engine_has_stopped(tmp_path: Path) -> None:
    servers, borrowed = _two_nodes()

    with _gateway(tmp_path, servers) as client:
        lease = client.post(
            "/v1/node-leases", json={"holder": "bench", "host_id": "node-b", "vacate": True}
        ).json()

        beat = client.post("/v1/node-leases/heartbeat", headers={LEASE_HEADER_NAME: lease["token"]})

    assert lease["ready"] is True
    assert beat.json()["ready"] is True
    assert beat.json()["state"] == "vacant"
    assert [call["holder"] for call in borrowed.vacate_calls] == ["bench", "bench"]


def test_the_lease_ends_when_the_node_stops_holding_its_engine_off(tmp_path: Path) -> None:
    servers, borrowed = _two_nodes()

    with _gateway(tmp_path, servers) as client:
        lease = client.post(
            "/v1/node-leases", json={"holder": "bench", "host_id": "node-b", "vacate": True}
        ).json()
        # A restarted node program forgets its holder and boots its default model.
        borrowed.holder = None
        borrowed.state = "ready"
        borrowed.ready = True
        borrowed.active_engine = borrowed.default_engine
        borrowed.active_model = "gemma-4-e4b"

        beat = client.post("/v1/node-leases/heartbeat", headers={LEASE_HEADER_NAME: lease["token"]})

        nodes = {n["host_id"]: n for n in client.get("/v1/nodes").json()["nodes"]}

    assert beat.status_code == 409
    assert beat.json()["error"]["code"] == "lease_ended"
    assert "state=ready" in beat.json()["error"]["message"]
    assert nodes["node-b"]["lease"] is None


def test_a_lent_node_with_its_engine_stopped_stays_reserved_not_offline(tmp_path: Path) -> None:
    servers, _ = _two_nodes()

    with _gateway(tmp_path, servers) as client:
        client.post(
            "/v1/node-leases", json={"holder": "bench", "host_id": "node-b", "vacate": True}
        )
        for _ in range(3):
            client.get("/health/ready")
        nodes = {n["host_id"]: n for n in client.get("/v1/nodes").json()["nodes"]}

    assert nodes["node-b"]["status"] == "online"
    assert nodes["node-b"]["lease"]["holder"] == "bench"


def test_a_vacate_lease_keeps_the_routing_minimum(tmp_path: Path) -> None:
    servers = _client_nodes("node-a")
    lone = servers["http://node-a.example:8081"]

    with _gateway(tmp_path, servers) as client:
        refused = client.post(
            "/v1/node-leases", json={"holder": "bench", "host_id": "node-a", "vacate": True}
        )

    assert refused.status_code == 409
    assert refused.json()["error"]["reason"] == "routing_minimum"
    assert lone.vacate_calls == []
    assert lone.active_model == "gemma-4-e4b"


def test_a_node_program_without_vacate_is_refused_with_an_update_hint(tmp_path: Path) -> None:
    servers, old_node = _two_nodes(vacate_supported=False)

    with _gateway(tmp_path, servers) as client:
        refused = client.post(
            "/v1/node-leases", json={"holder": "bench", "host_id": "node-b", "vacate": True}
        )
        nodes = {n["host_id"]: n for n in client.get("/v1/nodes").json()["nodes"]}

    assert refused.status_code == 409
    assert "update the node program" in refused.json()["error"]["message"]
    assert "waitable" not in refused.json()["error"]
    assert nodes["node-b"]["lease"] is None
    assert old_node.active_model == "gemma-4-e4b"


@pytest.mark.parametrize(
    ("node_holder", "node_state", "reason"),
    [
        ("earlier-bench", "releasing", "held"),
        (None, "switching", "switching"),
    ],
    ids=["reverting-for-an-earlier-holder", "starting-its-default-model"],
)
def test_a_node_that_is_not_free_yet_refuses_a_vacate_lease_as_worth_waiting_for(
    tmp_path: Path, node_holder: str | None, node_state: str, reason: str
) -> None:
    servers, borrowed = _two_nodes()

    with _gateway(tmp_path, servers) as client:
        borrowed.holder = node_holder
        borrowed.state = node_state
        borrowed.ready = False

        refused = client.post(
            "/v1/node-leases", json={"holder": "bench", "host_id": "node-b", "vacate": True}
        )

        nodes = {n["host_id"]: n for n in client.get("/v1/nodes").json()["nodes"]}

    assert refused.status_code == 409
    assert refused.json()["error"]["reason"] == reason
    assert refused.json()["error"]["waitable"] is True
    assert nodes["node-b"]["lease"] is None
    assert borrowed.holder == node_holder


def test_the_wrapper_waits_while_the_node_still_holds_an_earlier_vacate(tmp_path: Path) -> None:
    servers, borrowed = _two_nodes()
    logs: list[str] = []
    seen_by_command: dict[str, Any] = {}

    def node_lets_go_between_attempts(seconds: float) -> None:
        # The earlier holder's ttl runs out and the node serves its default model again.
        if borrowed.holder == "earlier-bench":
            borrowed.holder = None
            borrowed.state = "ready"
            borrowed.ready = True
            borrowed.active_engine = borrowed.default_engine
            borrowed.active_model = borrowed.default_model

    with _gateway(tmp_path, servers) as client:
        # An earlier vacate lease lapsed at its ceiling: the gateway lease is gone, while the node
        # keeps that holder with its engine stopped until the holder's ttl runs out.
        borrowed.holder = "earlier-bench"
        borrowed.state = "vacant"
        borrowed.ready = False
        borrowed.active_engine = None
        borrowed.active_model = None
        api = OrchestratorLeaseApi("http://testserver", None, transport=_through(client))

        class _Benchmark:
            def __init__(self, command: list[str], env: dict[str, str]) -> None:
                seen_by_command.update(state=borrowed.state, holder=borrowed.holder)

            def wait(self, timeout: float | None = None) -> int:
                return 0

            def terminate(self) -> None:
                pass

        exit_code = run_leased(
            ["benchmark"],
            api,
            base_url="http://testserver",
            holder="bench",
            host_id="node-b",
            model=None,
            ceiling_s=600,
            vacate=True,
            wait_s=60.0,
            switch_timeout_s=10.0,
            switch_poll_s=0.01,
            sleep=node_lets_go_between_attempts,
            popen=_Benchmark,  # type: ignore[arg-type]
            stderr=logs.append,
        )

    assert exit_code == 0
    assert any("waiting (held)" in line for line in logs)
    assert seen_by_command == {"state": "vacant", "holder": "bench"}


@pytest.mark.parametrize(
    "extra",
    [
        {"host_id": None},
        {"model": "gemma-4-e4b"},
        {"allow_empty_routing": True},
    ],
    ids=["no-named-node", "with-a-model", "skipping-the-routing-minimum"],
)
def test_a_vacate_lease_needs_a_named_node_no_model_and_the_routing_minimum(
    tmp_path: Path, extra: dict[str, object]
) -> None:
    servers, borrowed = _two_nodes()
    body: dict[str, object] = {"holder": "bench", "host_id": "node-b", "vacate": True, **extra}

    with _gateway(tmp_path, servers) as client:
        response = client.post("/v1/node-leases", json=body)

    assert response.status_code == 400
    assert borrowed.vacate_calls == []


@pytest.mark.parametrize(
    "flags",
    [
        ["--vacate"],
        ["--vacate", "--node", "node-b", "--model", "gemma-4-e4b"],
        ["--vacate", "--node", "node-b", "--allow-empty-routing"],
    ],
    ids=["no-node", "with-a-model", "skipping-the-routing-minimum"],
)
def test_the_wrapper_rejects_a_vacate_it_could_not_honour(flags: list[str]) -> None:
    with pytest.raises(SystemExit) as raised:
        main([*flags, "--", "true"])

    assert raised.value.code == 2


@contextmanager
def _gateway(tmp_path: Path, servers: dict[str, FakeNodeClientServer]) -> Iterator[TestClient]:
    client, _ = _make_gateway(tmp_path, servers)
    with client:
        _announce_all(client, servers)
        client.get("/health/ready")
        yield client
