"""Tests for optional typed addresses per node (registry, register/announce/patch, /v1/nodes)."""

import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import pytest
from test_client_discovery import NODE_TOKEN, FakeNodeClientServer, _make_gateway

from llm_home_lab.registry.models import HostCapabilities, HostCapacity, NodeAddress
from llm_home_lab.registry.registry import HostRegistry
from llm_home_lab.registry.store import HostRegistryStore

_NODE_AUTH = {"Authorization": f"Bearer {NODE_TOKEN}"}
LAN = "http://mini-a.local:8081"
TAILNET = "http://mini-a.tail1234.ts.net:8081"
OTHER_LAN = "http://192.168.1.50:8081"
OTHER_TAILNET = "http://100.64.0.9:8081"


def _announce_body(base_url: str, addresses: list[dict[str, str]] | None = None) -> dict:
    body: dict = {
        "contract_version": "1",
        "node_id": "mini-a",
        "base_url": base_url,
        "catalog_revision": "rev-0001",
        "reason": "startup",
    }
    if addresses is not None:
        body["addresses"] = addresses
    return body


def _register_body(**extra: object) -> dict:
    return {
        "host_id": "mini-a",
        "backend_type": "client",
        "context_window": 8192,
        "base_url": LAN,
        "max_concurrent_requests": 2,
        "discovery": "client",
        **extra,
    }


def _gateway(tmp_path: Path):
    servers = {url: FakeNodeClientServer(node_id="mini-a") for url in (LAN, TAILNET, OTHER_LAN)}
    return _make_gateway(tmp_path, servers, auth_enabled=False)


def _addresses(client) -> list[dict[str, str]] | None:
    nodes = client.get("/v1/nodes").json()["nodes"]
    assert [n["host_id"] for n in nodes] == ["mini-a"]
    return nodes[0]["addresses"]


def test_node_registered_without_addresses_lists_null_and_keeps_base_url(tmp_path):
    client, _ = _gateway(tmp_path)

    client.post("/v1/nodes/register", json=_register_body())

    node = client.get("/v1/nodes").json()["nodes"][0]
    assert node["addresses"] is None
    assert node["base_url"] == LAN


def test_operator_registers_both_addresses_and_nodes_endpoint_lists_them(tmp_path):
    client, _ = _gateway(tmp_path)
    payload = _register_body(
        addresses=[
            {"url": LAN, "network_type": "lan"},
            {"url": TAILNET, "network_type": "tailscale"},
        ]
    )

    response = client.post("/v1/nodes/register", json=payload)

    assert response.status_code == 200
    node = client.get("/v1/nodes").json()["nodes"][0]
    assert node["host_id"] == "mini-a"
    assert node["base_url"] == LAN
    assert node["addresses"] == [
        {"url": LAN, "network_type": "lan", "origin": "operator"},
        {"url": TAILNET, "network_type": "tailscale", "origin": "operator"},
    ]


def test_two_addresses_under_one_id_survive_restart_and_capacity_stays_per_host(tmp_path):
    db_path = str(tmp_path / "registry.db")
    caps = HostCapabilities(
        backend_type="client",
        context_window=8192,
        base_url=LAN,
        addresses=[
            NodeAddress(url=LAN, network_type="lan", origin="announced"),
            NodeAddress(url=TAILNET, network_type="tailscale", origin="announced"),
        ],
    )
    HostRegistry(db_path).register(
        "mini-a", caps, HostCapacity(max_concurrent_requests=2), datetime.now(UTC)
    )

    reloaded = HostRegistry(db_path)

    hosts = reloaded.hosts()
    assert [h.host_id for h in hosts] == ["mini-a"]
    assert hosts[0].capacity.max_concurrent_requests == 2
    assert hosts[0].capabilities.addresses == caps.addresses


def test_legacy_record_without_addresses_loads_as_none(tmp_path):
    db_path = str(tmp_path / "legacy.db")
    HostRegistryStore(db_path)
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "INSERT INTO hosts (host_id, capabilities, capacity, last_seen) VALUES (?, ?, ?, ?)",
            (
                "mini-a",
                json.dumps({"backend_type": "client", "context_window": 8192, "base_url": LAN}),
                json.dumps({"max_concurrent_requests": 2}),
                datetime.now(UTC).isoformat(),
            ),
        )

    host = HostRegistry(db_path).get("mini-a")

    assert host.capabilities.addresses is None
    assert host.capabilities.base_url == LAN


def test_announced_addresses_are_listed_as_announced(tmp_path):
    client, _ = _gateway(tmp_path)
    body = _announce_body(
        LAN,
        [{"url": LAN, "network_type": "lan"}, {"url": TAILNET, "network_type": "tailscale"}],
    )

    response = client.post("/v1/nodes/announce", json=body, headers=_NODE_AUTH)

    assert response.status_code == 202
    assert _addresses(client) == [
        {"url": LAN, "network_type": "lan", "origin": "announced"},
        {"url": TAILNET, "network_type": "tailscale", "origin": "announced"},
    ]


def test_operator_address_wins_over_announced_one_of_the_same_type(tmp_path):
    client, _ = _gateway(tmp_path)
    client.post(
        "/v1/nodes/register",
        json=_register_body(addresses=[{"url": OTHER_TAILNET, "network_type": "tailscale"}]),
    )
    body = _announce_body(
        LAN,
        [{"url": LAN, "network_type": "lan"}, {"url": TAILNET, "network_type": "tailscale"}],
    )

    client.post("/v1/nodes/announce", json=body, headers=_NODE_AUTH)

    assert _addresses(client) == [
        {"url": OTHER_TAILNET, "network_type": "tailscale", "origin": "operator"},
        {"url": LAN, "network_type": "lan", "origin": "announced"},
    ]


def test_reannounce_with_new_base_url_replaces_announced_but_keeps_operator(tmp_path):
    client, _ = _gateway(tmp_path)
    client.post(
        "/v1/nodes/register",
        json=_register_body(addresses=[{"url": OTHER_TAILNET, "network_type": "tailscale"}]),
    )
    client.post(
        "/v1/nodes/announce",
        json=_announce_body(LAN, [{"url": LAN, "network_type": "lan"}]),
        headers=_NODE_AUTH,
    )

    client.post("/v1/nodes/announce", json=_announce_body(OTHER_LAN), headers=_NODE_AUTH)

    node = client.get("/v1/nodes").json()["nodes"][0]
    assert node["base_url"] == OTHER_LAN
    assert node["addresses"] == [
        {"url": OTHER_TAILNET, "network_type": "tailscale", "origin": "operator"},
    ]


def test_patch_replaces_operator_addresses_and_keeps_announced_ones(tmp_path):
    client, _ = _gateway(tmp_path)
    client.post(
        "/v1/nodes/announce",
        json=_announce_body(LAN, [{"url": LAN, "network_type": "lan"}]),
        headers=_NODE_AUTH,
    )

    response = client.patch(
        "/v1/nodes/mini-a",
        json={"addresses": [{"url": TAILNET, "network_type": "tailscale"}]},
    )

    assert response.status_code == 200
    assert _addresses(client) == [
        {"url": TAILNET, "network_type": "tailscale", "origin": "operator"},
        {"url": LAN, "network_type": "lan", "origin": "announced"},
    ]


def test_patch_without_addresses_leaves_them_untouched(tmp_path):
    client, _ = _gateway(tmp_path)
    client.post(
        "/v1/nodes/register",
        json=_register_body(addresses=[{"url": LAN, "network_type": "lan"}]),
    )

    client.patch("/v1/nodes/mini-a", json={"context_window": 4096})

    assert _addresses(client) == [{"url": LAN, "network_type": "lan", "origin": "operator"}]


def test_patch_changing_base_url_drops_stale_announced_addresses(tmp_path):
    client, _ = _gateway(tmp_path)
    client.post(
        "/v1/nodes/announce",
        json=_announce_body(LAN, [{"url": LAN, "network_type": "lan"}]),
        headers=_NODE_AUTH,
    )

    client.patch("/v1/nodes/mini-a", json={"base_url": OTHER_LAN})

    node = client.get("/v1/nodes").json()["nodes"][0]
    assert node["base_url"] == OTHER_LAN
    assert node["addresses"] is None


@pytest.mark.parametrize(
    "address",
    [
        {"url": "not-a-url", "network_type": "lan"},
        {"url": LAN, "network_type": "carrier-pigeon"},
        {"url": LAN, "network_type": "lan", "token": "s3cret"},
    ],
)
def test_invalid_addresses_are_rejected_on_register(tmp_path, address):
    client, _ = _gateway(tmp_path)

    response = client.post("/v1/nodes/register", json=_register_body(addresses=[address]))

    assert response.status_code == 400
    assert client.get("/v1/nodes").json()["nodes"] == []


_CREDENTIAL_MARKER = "synthetic-credential-marker"


@pytest.mark.parametrize(
    "url",
    [
        f"https://mini-a.local:8081/v1?api_key={_CREDENTIAL_MARKER}",
        f"https://mini-a.local:8081/v1#{_CREDENTIAL_MARKER}",
        f"https://user:{_CREDENTIAL_MARKER}@mini-a.local:8081/v1",
        "https://user@mini-a.local:8081/v1",
    ],
)
def test_address_urls_with_credentials_query_or_fragment_are_rejected(tmp_path, url):
    client, _ = _gateway(tmp_path)

    response = client.post(
        "/v1/nodes/register", json=_register_body(addresses=[{"url": url, "network_type": "lan"}])
    )

    assert response.status_code == 400
    # The error response must not echo the submitted URL back.
    assert _CREDENTIAL_MARKER not in response.text
    # Nothing is stored: the raw registry row and the listing stay clean.
    with sqlite3.connect(tmp_path / "registry.db") as conn:
        assert conn.execute("SELECT capabilities FROM hosts").fetchall() == []
    assert client.get("/v1/nodes").json()["nodes"] == []


@pytest.mark.parametrize(
    "url",
    [
        "http://[fd00::10]:8081",
        "http://[fd00::10]:8081/v1",
        "http://[2001:db8::1]:8081",
        "http://192.168.1.50:8081",
        "http://mini-a.local:8081",
        "https://mini-a.local:8443",
    ],
)
def test_typed_addresses_accept_bracketed_ipv6_ipv4_and_hostname_urls(tmp_path, url):
    client, _ = _gateway(tmp_path)

    response = client.post(
        "/v1/nodes/register",
        json=_register_body(addresses=[{"url": url, "network_type": "lan"}]),
    )

    assert response.status_code == 200
    node = client.get("/v1/nodes").json()["nodes"][0]
    assert node["addresses"] == [{"url": url, "network_type": "lan", "origin": "operator"}]
    reloaded = HostRegistry(str(tmp_path / "registry.db")).get("mini-a")
    assert [addr.url for addr in reloaded.capabilities.addresses or []] == [url]


def test_announce_accepts_a_bracketed_ipv6_typed_address(tmp_path):
    client, _ = _gateway(tmp_path)

    response = client.post(
        "/v1/nodes/announce",
        json=_announce_body(LAN, [{"url": "http://[fd00::10]:8081", "network_type": "tailscale"}]),
        headers=_NODE_AUTH,
    )

    assert response.status_code == 202
    assert _addresses(client) == [
        {"url": "http://[fd00::10]:8081", "network_type": "tailscale", "origin": "announced"}
    ]


@pytest.mark.parametrize(
    "url",
    [
        "http://[fd00::10]x:8081",
        "http://[not-an-ip]:8081",
        "http://[fd00::10]:99999",
        "http://host:99999",
        "http://host:notaport",
    ],
)
def test_typed_addresses_reject_malformed_hosts_and_ports(tmp_path, url):
    client, _ = _gateway(tmp_path)

    response = client.post(
        "/v1/nodes/register", json=_register_body(addresses=[{"url": url, "network_type": "lan"}])
    )

    assert response.status_code == 400


def test_nodes_endpoint_exposes_only_url_type_and_origin_per_address(tmp_path):
    client, _ = _gateway(tmp_path)
    client.post(
        "/v1/nodes/register",
        json=_register_body(addresses=[{"url": LAN, "network_type": "lan"}]),
    )

    addresses = _addresses(client)

    assert addresses is not None
    assert [set(entry) for entry in addresses] == [{"url", "network_type", "origin"}]


@pytest.mark.parametrize("payload", [{"addresses": None}, {"addresses": []}])
def test_patch_clearing_operator_addresses_keeps_nonconflicting_announced(tmp_path, payload):
    client, _ = _gateway(tmp_path)
    client.post(
        "/v1/nodes/announce",
        json=_announce_body(LAN, [{"url": TAILNET, "network_type": "tailscale"}]),
        headers=_NODE_AUTH,
    )
    client.patch("/v1/nodes/mini-a", json={"addresses": [{"url": LAN, "network_type": "lan"}]})

    response = client.patch("/v1/nodes/mini-a", json=payload)

    assert response.status_code == 200
    assert _addresses(client) == [
        {"url": TAILNET, "network_type": "tailscale", "origin": "announced"}
    ]


def test_reannounce_without_addresses_clears_announced_entries(tmp_path):
    client, _ = _gateway(tmp_path)
    client.post(
        "/v1/nodes/announce",
        json=_announce_body(LAN, [{"url": LAN, "network_type": "lan"}]),
        headers=_NODE_AUTH,
    )

    response = client.post("/v1/nodes/announce", json=_announce_body(LAN), headers=_NODE_AUTH)

    assert response.status_code == 202
    assert _addresses(client) is None


def test_full_reregistration_without_addresses_resets_both_origins(tmp_path):
    client, _ = _gateway(tmp_path)
    client.post(
        "/v1/nodes/register",
        json=_register_body(addresses=[{"url": LAN, "network_type": "lan"}]),
    )
    client.post(
        "/v1/nodes/announce",
        json=_announce_body(LAN, [{"url": TAILNET, "network_type": "tailscale"}]),
        headers=_NODE_AUTH,
    )

    response = client.post("/v1/nodes/register", json=_register_body())

    assert response.status_code == 200
    assert _addresses(client) is None


def test_two_operator_entries_of_the_same_network_type_are_kept_as_given(tmp_path):
    client, _ = _gateway(tmp_path)

    response = client.post(
        "/v1/nodes/register",
        json=_register_body(
            addresses=[
                {"url": LAN, "network_type": "lan"},
                {"url": OTHER_LAN, "network_type": "lan"},
            ]
        ),
    )

    assert response.status_code == 200
    assert _addresses(client) == [
        {"url": LAN, "network_type": "lan", "origin": "operator"},
        {"url": OTHER_LAN, "network_type": "lan", "origin": "operator"},
    ]


def test_reannounce_with_two_addresses_and_new_base_url_keeps_one_row_and_live_reservation(
    tmp_path,
):
    # The node reports the same slot count the host was registered with, so
    # capacity must come through the re-announce unchanged and undoubled.
    servers = {
        url: FakeNodeClientServer(node_id="mini-a", default_slots=2)
        for url in (LAN, TAILNET, OTHER_LAN)
    }
    client, registry = _make_gateway(tmp_path, servers, auth_enabled=False)
    client.post("/v1/nodes/register", json=_register_body())
    before = registry.get("mini-a")
    registry.acquire_slot_for_model("mini-a", "gemma-4-e4b")

    response = client.post(
        "/v1/nodes/announce",
        json=_announce_body(
            OTHER_LAN,
            [{"url": LAN, "network_type": "lan"}, {"url": TAILNET, "network_type": "tailscale"}],
        ),
        headers=_NODE_AUTH,
    )

    assert response.status_code == 202
    with sqlite3.connect(tmp_path / "registry.db") as conn:
        rows = conn.execute("SELECT host_id FROM hosts").fetchall()
    assert rows == [("mini-a",)]
    after = registry.get("mini-a")
    assert after.registration_id is before.registration_id
    assert after.capacity.max_concurrent_requests == before.capacity.max_concurrent_requests
    assert after.in_flight == 1
    assert after.in_flight_by_model == {"gemma-4-e4b": 1}
    assert after.capabilities.base_url == OTHER_LAN
    assert _addresses(client) == [
        {"url": LAN, "network_type": "lan", "origin": "announced"},
        {"url": TAILNET, "network_type": "tailscale", "origin": "announced"},
    ]

    registry.release_owned_slot("mini-a", before.registration_id, "gemma-4-e4b")
    assert registry.get("mini-a").in_flight == 0
    assert registry.get("mini-a").in_flight_by_model == {}
