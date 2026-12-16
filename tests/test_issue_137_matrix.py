"""The full test list of issue 137, end to end: two HTTPX transports and a controlled clock.

Source: issue 137, "Tests: two HTTPX transports plus a controlled clock covering both up, LAN
only, Tailscale only, both down, LAN return, network change, wrong node ID, disabled node,
auth refusal, concurrent probes, long prefill, lost reply after POST, SSE drop. Counters must
show exactly one generation per request."

Each case builds its own gateway and sends chats; the counters of both networks are summed.
A chat whose reply is lost may be sent to another node once more (the approved retry plan), so
that case allows one extra run; every other case must show exactly one run per request.
"""

from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from test_node_route_gateway import (
    LAN,
    TAILNET,
    Clock,
    CountingServer,
    _both_addresses,
    _chat,
    _gateway,
    _node,
    _poll,
    _register,
)

MAX_RUNS_AFTER_A_LOST_REPLY = 2
CHAT = "/v1/chat/completions"


class _ShortBudgetServer(CountingServer):
    """A node whose switch budgets are one second, so a chat with no way to the node ends soon."""

    def _capabilities_payload(self) -> dict[str, Any]:
        payload = super()._capabilities_payload()
        payload["policy"].update(
            drain_timeout_s=1, warm_switch_timeout_s=1, cold_warmup_timeout_s=1
        )
        return payload


def _runs(servers: dict[str, CountingServer]) -> int:
    return sum(server.generations for server in servers.values())


def _fleet(
    tmp_path: Path, **lan_options: object
) -> tuple[TestClient, dict[str, CountingServer], Clock]:
    servers = {LAN: CountingServer(**lan_options), TAILNET: CountingServer()}
    clock = Clock()
    client, _ = _gateway(tmp_path, servers, clock)
    return client, servers, clock


def test_both_up_serves_every_request_once_over_the_lan(tmp_path: Path) -> None:
    client, servers, _ = _fleet(tmp_path)
    _register(client, addresses=_both_addresses())
    _poll(client)

    replies = [_chat(client) for _ in range(3)]

    assert [r.status_code for r in replies] == [200, 200, 200]
    assert servers[LAN].generations == 3
    assert _runs(servers) == 3


def test_lan_only_serves_every_request_once(tmp_path: Path) -> None:
    client, servers, _ = _fleet(tmp_path)
    _register(client, addresses=[{"url": LAN, "network_type": "lan"}])
    _poll(client)

    replies = [_chat(client) for _ in range(2)]

    assert [r.status_code for r in replies] == [200, 200]
    assert servers[LAN].generations == 2
    assert servers[TAILNET].requests == []


def test_tailscale_only_serves_every_request_once(tmp_path: Path) -> None:
    client, servers, _ = _fleet(tmp_path)
    _register(
        client,
        base_url=TAILNET,
        addresses=[{"url": TAILNET, "network_type": "tailscale"}],
    )
    _poll(client)

    replies = [_chat(client) for _ in range(2)]

    assert [r.status_code for r in replies] == [200, 200]
    assert servers[TAILNET].generations == 2
    assert servers[LAN].requests == []


def test_both_down_runs_nothing_and_does_not_queue_a_replay(tmp_path: Path) -> None:
    servers: dict[str, CountingServer] = {LAN: _ShortBudgetServer(), TAILNET: _ShortBudgetServer()}
    client, _ = _gateway(tmp_path, servers, Clock())
    _register(client, addresses=_both_addresses())
    _poll(client)
    servers[LAN].offline = servers[TAILNET].offline = True
    _poll(client)

    reply = _chat(client)

    servers[LAN].offline = servers[TAILNET].offline = False
    _poll(client)
    assert reply.status_code >= 400
    assert CHAT not in servers[LAN].requests + servers[TAILNET].requests
    assert _runs(servers) == 0


def test_lan_return_moves_traffic_back_only_after_the_window(tmp_path: Path) -> None:
    client, servers, clock = _fleet(tmp_path)
    _register(client, addresses=_both_addresses())
    servers[LAN].offline = True
    _poll(client)
    away = _chat(client)
    servers[LAN].offline = False
    _poll(client)
    _poll(client)
    too_early = _chat(client)
    clock.now += 31
    _poll(client)

    home = _chat(client)

    assert (away.status_code, too_early.status_code, home.status_code) == (200, 200, 200)
    assert servers[TAILNET].generations == 2
    assert servers[LAN].generations == 1
    assert _runs(servers) == 3


def test_network_change_sends_each_request_to_one_address_only(tmp_path: Path) -> None:
    other_lan = "http://192.168.7.20:8081"
    servers = {LAN: CountingServer(), TAILNET: CountingServer(), other_lan: CountingServer()}
    client, _ = _gateway(tmp_path, servers, Clock())
    _register(client, addresses=_both_addresses())
    _poll(client)
    before = _chat(client)

    patched = client.patch(
        "/v1/nodes/node-a",
        json={
            "addresses": [
                {"url": other_lan, "network_type": "lan"},
                {"url": TAILNET, "network_type": "tailscale"},
            ]
        },
    )
    _poll(client)
    after = _chat(client)

    assert patched.status_code == 200
    assert (before.status_code, after.status_code) == (200, 200)
    assert servers[LAN].generations == 1
    assert servers[other_lan].generations == 1
    assert servers[TAILNET].generations == 0


def test_wrong_node_id_on_the_lan_sends_nothing_there(tmp_path: Path) -> None:
    client, servers, _ = _fleet(tmp_path, node_id="someone-elses-node")
    _register(client, addresses=_both_addresses())
    _poll(client)

    replies = [_chat(client) for _ in range(2)]

    assert [r.status_code for r in replies] == [200, 200]
    assert servers[LAN].generations == 0
    assert servers[TAILNET].generations == 2


def test_disabled_node_runs_nothing(tmp_path: Path) -> None:
    servers: dict[str, CountingServer] = {LAN: _ShortBudgetServer(), TAILNET: _ShortBudgetServer()}
    client, _ = _gateway(tmp_path, servers, Clock())
    _register(client, addresses=_both_addresses())
    _poll(client)
    assert client.patch("/v1/nodes/node-a", json={"enabled": False}).status_code == 200
    sent_before = len(servers[LAN].requests) + len(servers[TAILNET].requests)
    _poll(client)

    reply = _chat(client)

    assert reply.status_code >= 400
    assert _runs(servers) == 0
    assert len(servers[LAN].requests) + len(servers[TAILNET].requests) == sent_before


def test_auth_refusal_runs_nothing_and_is_not_retried_on_the_other_route(
    tmp_path: Path,
) -> None:
    client, servers, _ = _fleet(tmp_path)
    servers[LAN].token = "rotated-after-registration"
    _register(client, addresses=_both_addresses())
    _poll(client)

    reply = _chat(client)

    assert reply.status_code >= 400
    assert servers[LAN].generations == 0
    assert servers[TAILNET].generations == 0
    assert _node(client)["route"]["active"] == "lan"


def test_concurrent_probes_and_chats_run_each_request_once(tmp_path: Path) -> None:
    client, servers, _ = _fleet(tmp_path)
    _register(client, addresses=_both_addresses())
    _poll(client)

    with ThreadPoolExecutor(max_workers=1) as pool:
        chats = [pool.submit(_chat, client) for _ in range(3)]
        for _ in range(3):
            _poll(client)
        replies = [chat.result(timeout=10) for chat in chats]

    assert [r.status_code for r in replies] == [200, 200, 200]
    assert _runs(servers) == 3


def test_long_prefill_keeps_its_connection_and_runs_once(tmp_path: Path) -> None:
    client, servers, _ = _fleet(tmp_path, hold_user_chats=True)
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
        finally:
            servers[LAN].release_chats.set()
        reply = chat.result(timeout=10)

    assert reply.status_code == 200
    assert servers[LAN].generations == 1
    assert _runs(servers) == 1


@pytest.mark.parametrize("stream", [False, True])
def test_lost_reply_after_the_post_runs_the_chat_at_most_once_more(
    tmp_path: Path, stream: bool
) -> None:
    client, servers, _ = _fleet(tmp_path, chat_transport_error=httpx.ReadError("reset after post"))
    _register(client, addresses=_both_addresses())
    _poll(client)

    _chat(client, stream=stream)

    assert servers[LAN].generations == 1
    assert 1 <= _runs(servers) <= MAX_RUNS_AFTER_A_LOST_REPLY


def test_sse_drop_after_output_runs_the_chat_once(tmp_path: Path) -> None:
    client, servers, _ = _fleet(tmp_path, drop_chat_after_first_chunk=True)
    _register(client, addresses=_both_addresses())
    _poll(client)

    reply = _chat(client, stream=True)

    assert "partial" in reply.text
    assert servers[LAN].generations == 1
    assert _runs(servers) == 1
