"""A client node's lifecycle state, read through ``NodeState``.

Intent (issue #185): node states are compared through an enum with named predicates
instead of string literals, and the wire format does not change.
"""

from pathlib import Path

from test_client_discovery import FakeNodeClientServer, _announce, _make_gateway

from llm_home_lab.fleet.node_state import NodeState


def test_a_node_is_in_transition_only_while_draining_switching_or_releasing() -> None:
    # Every state the node client contract (openapi-v1.json) lists, in its own order.
    contract_states = ["idle", "switching", "ready", "draining", "releasing", "vacant", "error"]

    in_transition = [value for value in contract_states if NodeState(value).is_in_transition]

    assert in_transition == ["switching", "draining", "releasing"]


def test_a_state_outside_the_contract_reaches_the_node_list_unchanged(tmp_path: Path) -> None:
    # A newer node program may report a state this gateway does not know yet. The gateway has
    # always shown such text as the node sent it.
    server = FakeNodeClientServer(node_id="mini-1")
    server.state = "warming"
    url = "http://mini-1.example:8081"
    client, _registry = _make_gateway(tmp_path, {url: server})

    _announce(client, "mini-1", url)

    node = client.get("/v1/nodes").json()["nodes"][0]
    assert node["client_state"]["state"] == "warming"
