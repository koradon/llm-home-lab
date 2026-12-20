"""A router model's status on a llama-server node, read through ``RouterModelStatus``.

Intent (issue #185): router model statuses are compared through an enum with named
predicates instead of string literals, and the wire format does not change.
"""

from fastapi.testclient import TestClient
from test_router_mode import AUTH_HEADERS, _build_llamaserver_app, _FakeRouterServer, _node_payload

from llm_home_lab.placement.router_model import RouterModelStatus


def test_a_router_model_can_take_a_chat_only_while_loaded_or_sleeping() -> None:
    # The statuses a llama-server router reports for its models on GET /models.
    statuses = ["loaded", "loading", "sleeping", "unloaded", "failed"]

    servable = [value for value in statuses if RouterModelStatus(value).is_servable]

    assert servable == ["loaded", "sleeping"]


def test_a_status_outside_the_known_ones_reaches_the_node_list_unchanged() -> None:
    # A newer llama-server may report a status this gateway does not know yet. The gateway has
    # always shown such text as the router sent it.
    with _FakeRouterServer(
        models={"hy-mt2": {"value": "loaded"}, "tgemma": {"value": "unloading"}},
        slots_by_model={"hy-mt2": [{"id": 0, "is_processing": False}]},
    ) as router:
        client = TestClient(_build_llamaserver_app(), headers=AUTH_HEADERS)
        client.post(
            "/v1/nodes/register",
            json=_node_payload(
                "mini-1", router.base_url, swap_mode="router", allowed_models=["hy-mt2", "tgemma"]
            ),
        )
        client.get("/health/ready")

        node = client.get("/v1/nodes").json()["nodes"][0]

    assert {model["id"]: model["state"] for model in node["models"]} == {
        "hy-mt2": "loaded",
        "tgemma": "unloading",
    }
