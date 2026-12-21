"""Vacate leases: lend one shared node, engine stopped, to a benchmark that needs the whole machine.

Intent (ADR 0030): a benchmark gets a node with nothing else resident, the other nodes keep
serving ordinary traffic, and the node returns to its default model when the lease ends. A node
that still holds an earlier holder, or is mid-move, refuses a vacate as worth waiting for, so
``llm-home-lab-run --wait`` keeps waiting (node test lease spec, "Lending a node with its engine
stopped").
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from test_client_discovery import (
    NODE_TOKEN,
    FakeNodeClientServer,
    _announce_all,
    _chat,
    _client_nodes,
    _make_gateway,
)

from llm_home_lab.backends.client import ClientStatusSnapshot, NodeClientBackend
from llm_home_lab.leases.models import LEASE_HEADER_NAME
from llm_home_lab.leases.runner import OrchestratorLeaseApi, main, run_leased
from llm_home_lab.registry.models import HostCapabilities

NODE_A = "http://node-a.example:8081"
NODE_B = "http://node-b.example:8081"
VACATE = "/v1/node/vacate"
STATUS = "/v1/node/status"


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


# A lost reply to the node's vacate. Source: the defect where a vacate the node took, whose
# reply never came back, dropped the lease with a 409 and left the node with its engine stopped
# and no lease until its holder ttl ran out. The gateway reads the node's status and holder
# once, never sends the vacate again, and keeps the lease only when the node holds its engine
# stopped, or is stopping it, for the lease's holder.

_UNREADABLE_BODY = "unreadable-body"
_LOST_REPLIES: dict[str, type[httpx.TransportError] | str] = {
    "read-timeout": httpx.ReadTimeout,
    "connection-dropped": httpx.RemoteProtocolError,
    # The node answers 202, so it acted, but the body is not a status.
    "unreadable-body": _UNREADABLE_BODY,
}


class _LossyVacateNode(FakeNodeClientServer):
    """The fake node, whose reply to the next vacate is lost after it did, or did not, act."""

    def __init__(self, **options: Any) -> None:
        super().__init__(**options)
        self.vacate_posts = 0
        self.lost_vacate_reply: type[httpx.TransportError] | str | None = None
        self.acts_before_the_loss = True
        self.after_the_loss: Callable[[], None] | None = None
        self.status_unreadable = False
        self.unreachable: type[httpx.TransportError] | None = None

    def _handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == VACATE:
            self.vacate_posts += 1
        if self.unreachable is not None:
            raise self.unreachable("node unreachable", request=request)
        if path == STATUS and self.status_unreadable:
            raise httpx.ReadTimeout("status unreadable", request=request)
        loss = self.lost_vacate_reply
        if path != VACATE or loss is None:
            return super()._handle(request)
        self.lost_vacate_reply = None
        reply = super()._handle(request) if self.acts_before_the_loss else None
        if self.after_the_loss is not None:
            self.after_the_loss()
        if isinstance(loss, str):
            assert reply is not None
            return httpx.Response(reply.status_code, content=b"<html>upstream reset</html>")
        raise loss("reply lost", request=request)


def _lossy_pair(**node_options: Any) -> tuple[dict[str, FakeNodeClientServer], _LossyVacateNode]:
    borrowed = _LossyVacateNode(node_id="node-b", **node_options)
    return {NODE_A: FakeNodeClientServer(node_id="node-a"), NODE_B: borrowed}, borrowed


def _vacate_lease(client: TestClient) -> httpx.Response:
    return client.post(
        "/v1/node-leases", json={"holder": "bench", "host_id": "node-b", "vacate": True}
    )


def _lease_on_node_b(client: TestClient) -> object:
    nodes = {n["host_id"]: n for n in client.get("/v1/nodes").json()["nodes"]}
    return nodes["node-b"]["lease"]


@pytest.mark.parametrize("loss", list(_LOST_REPLIES.values()), ids=list(_LOST_REPLIES))
def test_a_lost_vacate_reply_after_the_engine_stopped_keeps_the_lease_without_a_resend(
    tmp_path: Path, loss: type[httpx.TransportError] | str
) -> None:
    servers, borrowed = _lossy_pair()
    borrowed.lost_vacate_reply = loss

    with _gateway(tmp_path, servers) as client:
        created = _vacate_lease(client)

        lease = _lease_on_node_b(client)

    assert created.status_code == 201
    assert created.json()["ready"] is True
    assert created.json()["state"] == "vacant"
    assert borrowed.vacate_posts == 1
    assert isinstance(lease, dict)
    assert lease["holder"] == "bench"
    assert (borrowed.state, borrowed.holder) == ("vacant", "bench")


def test_a_lost_vacate_reply_while_the_engine_stops_keeps_the_lease_until_it_is_vacant(
    tmp_path: Path,
) -> None:
    servers, borrowed = _lossy_pair(vacate_polls_until_vacant=2)
    borrowed.lost_vacate_reply = httpx.ReadTimeout

    with _gateway(tmp_path, servers) as client:
        created = _vacate_lease(client)

        beat = client.post(
            "/v1/node-leases/heartbeat", headers={LEASE_HEADER_NAME: created.json()["token"]}
        )

    assert created.status_code == 201
    assert created.json()["ready"] is False
    assert created.json()["state"] == "draining"
    assert beat.json()["ready"] is True
    assert beat.json()["state"] == "vacant"
    assert [call["holder"] for call in borrowed.vacate_calls] == ["bench", "bench"]


def _rotate_the_node_token(node: _LossyVacateNode) -> None:
    node.token = "rotated-node-secret"


@pytest.mark.parametrize(
    "arrange",
    [
        lambda node: None,
        lambda node: setattr(node, "holder", "bench"),
        lambda node: setattr(node, "after_the_loss", lambda: _rotate_the_node_token(node)),
    ],
    ids=["no-holder", "same-holder-name-with-its-model-loaded", "credentials-refused-after"],
)
def test_a_lost_vacate_reply_the_node_never_acted_on_refuses_the_lease_without_a_resend(
    tmp_path: Path, arrange: Callable[[_LossyVacateNode], None]
) -> None:
    servers, borrowed = _lossy_pair()
    borrowed.lost_vacate_reply = httpx.ReadTimeout
    borrowed.acts_before_the_loss = False

    with _gateway(tmp_path, servers) as client:
        arrange(borrowed)

        refused = _vacate_lease(client)

        lease = _lease_on_node_b(client)

    assert refused.status_code == 409
    assert refused.json()["error"]["code"] == "lease_refused"
    assert borrowed.vacate_posts == 1
    assert lease is None
    assert (borrowed.state, borrowed.active_model) == ("ready", "gemma-4-e4b")


@pytest.mark.parametrize("acted", [True, False], ids=["node-acted", "node-never-acted"])
def test_a_lost_vacate_reply_with_an_unreadable_status_keeps_the_lease_until_a_heartbeat_reads_it(
    tmp_path: Path, acted: bool
) -> None:
    servers, borrowed = _lossy_pair()
    borrowed.lost_vacate_reply = httpx.ReadTimeout
    borrowed.acts_before_the_loss = acted
    borrowed.status_unreadable = True

    with _gateway(tmp_path, servers) as client:
        created = _vacate_lease(client)
        posts_before_a_read = borrowed.vacate_posts
        borrowed.status_unreadable = False

        beat = client.post(
            "/v1/node-leases/heartbeat", headers={LEASE_HEADER_NAME: created.json()["token"]}
        )

        lease = _lease_on_node_b(client)

    assert created.status_code == 201
    assert created.json()["ready"] is False
    assert created.json()["state"] == "vacate_unconfirmed"
    assert posts_before_a_read == 1
    if acted:
        assert beat.status_code == 200
        assert beat.json()["ready"] is True
        assert beat.json()["state"] == "vacant"
        assert isinstance(lease, dict)
    else:
        assert beat.status_code == 409
        assert beat.json()["error"]["code"] == "lease_ended"
        assert lease is None
        assert borrowed.active_model == "gemma-4-e4b"


@pytest.mark.parametrize(
    "failure", [httpx.ConnectError, httpx.ConnectTimeout], ids=["refused", "connect-timeout"]
)
def test_a_vacate_that_never_left_the_gateway_is_refused_at_once(
    tmp_path: Path, failure: type[httpx.TransportError]
) -> None:
    servers, borrowed = _lossy_pair()

    with _gateway(tmp_path, servers) as client:
        borrowed.unreachable = failure

        refused = _vacate_lease(client)

        borrowed.unreachable = None
        lease = _lease_on_node_b(client)

    assert refused.status_code == 409
    assert "node vacate refused" in refused.json()["error"]["message"]
    assert lease is None
    assert borrowed.vacate_calls == []


class _StatusGate:
    """Holds one status read of a node, after it has read the node, until the gate opens."""

    def __init__(self) -> None:
        self.armed = False
        self.held = asyncio.Event()
        self.opened = asyncio.Event()

    async def pass_through(self) -> None:
        if self.armed:
            self.armed = False
            self.held.set()
            await self.opened.wait()


class _GatedNodeBackend(NodeClientBackend):
    def __init__(self, *args: Any, gate: _StatusGate, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._gate = gate

    async def get_status(self) -> ClientStatusSnapshot | None:
        status = await super().get_status()
        await self._gate.pass_through()
        return status


@asynccontextmanager
async def _gated_gateway(
    tmp_path: Path, servers: dict[str, FakeNodeClientServer], gate: _StatusGate
) -> AsyncIterator[httpx.AsyncClient]:
    """An in-process gateway whose reads of node-b pass ``gate``, so requests can overlap."""

    def make_backend(caps: HostCapabilities) -> NodeClientBackend:
        options: dict[str, Any] = {
            "timeout": 10.0,
            "bearer_token": NODE_TOKEN,
            "transport": servers[caps.base_url].transport(),
        }
        if caps.base_url == NODE_B:
            return _GatedNodeBackend(caps.base_url, gate=gate, **options)
        return NodeClientBackend(caps.base_url, **options)

    client, _ = _make_gateway(tmp_path, servers, client_backend_factory=make_backend)
    transport = httpx.ASGITransport(app=client.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://gateway") as gateway:
        for url, node in servers.items():
            await gateway.post(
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
        await gateway.get("/health/ready")
        yield gateway


async def _behind_an_older_poll(
    gateway: httpx.AsyncClient,
    gate: _StatusGate,
    between: Callable[[], None],
    send: Callable[[], Any],
) -> httpx.Response:
    """Send ``send`` while a poll that already read node-b holds its result, then let both end.

    ``between`` changes the node after the poll's read, so the request reads a newer status.
    """
    gate.armed = True
    poll = asyncio.create_task(gateway.get("/health/ready"))
    await asyncio.wait_for(gate.held.wait(), timeout=5)
    between()
    request = asyncio.create_task(send())
    await asyncio.sleep(0.2)
    gate.opened.set()
    await poll
    return await request


async def _node_b_seen(gateway: httpx.AsyncClient) -> dict[str, Any]:
    nodes = {n["host_id"]: n for n in (await gateway.get("/v1/nodes")).json()["nodes"]}
    client_state: dict[str, Any] = nodes["node-b"]["client_state"]
    return client_state


async def test_a_vacate_lease_records_its_node_status_only_under_the_status_lock(
    tmp_path: Path,
) -> None:
    """Source: a poll's older read must not overwrite the status the vacate recorded after it."""
    servers, _ = _two_nodes()
    gate = _StatusGate()

    async with _gated_gateway(tmp_path, servers, gate) as gateway:
        created = await _behind_an_older_poll(
            gateway,
            gate,
            between=lambda: None,
            send=lambda: gateway.post(
                "/v1/node-leases", json={"holder": "bench", "host_id": "node-b", "vacate": True}
            ),
        )

        seen = await _node_b_seen(gateway)

    assert created.status_code == 201
    assert (seen["state"], seen["holder"]) == ("vacant", "bench")


async def test_a_vacate_heartbeat_records_its_node_status_only_under_the_status_lock(
    tmp_path: Path,
) -> None:
    """Source: a poll's older read must not overwrite the status a vacate heartbeat read later."""
    servers, borrowed = _two_nodes()
    gate = _StatusGate()

    async with _gated_gateway(tmp_path, servers, gate) as gateway:
        created = await gateway.post(
            "/v1/node-leases", json={"holder": "bench", "host_id": "node-b", "vacate": True}
        )
        headers = {LEASE_HEADER_NAME: created.json()["token"]}

        beat = await _behind_an_older_poll(
            gateway,
            gate,
            between=lambda: setattr(borrowed, "swap_used_mb", 4096),
            send=lambda: gateway.post("/v1/node-leases/heartbeat", headers=headers),
        )

        seen = await _node_b_seen(gateway)

    assert beat.status_code == 200
    assert seen["swap_used_mb"] == 4096


@contextmanager
def _gateway(tmp_path: Path, servers: dict[str, FakeNodeClientServer]) -> Iterator[TestClient]:
    client, _ = _make_gateway(tmp_path, servers)
    with client:
        _announce_all(client, servers)
        client.get("/health/ready")
        yield client
