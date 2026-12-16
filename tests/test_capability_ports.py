"""Each backend adapter offers the capability ports its node can serve, and only those."""

import pytest

from llm_home_lab.backends.client import NodeClientBackend
from llm_home_lab.backends.llamaserver import LlamaCPPServerBackend
from llm_home_lab.backends.lmstudio import LMStudioBackend
from llm_home_lab.fleet.ports import (
    ControlledNode,
    InventorySource,
    ModelSwitcher,
    NodeStatusSource,
    RouterModelStateSource,
    SplashTokenCounter,
    TokenCounter,
)

PORTS = (
    ModelSwitcher,
    NodeStatusSource,
    ControlledNode,
    InventorySource,
    RouterModelStateSource,
    TokenCounter,
    SplashTokenCounter,
)


def _offered(backend: object) -> set[str]:
    return {port.__name__ for port in PORTS if isinstance(backend, port)}


@pytest.mark.parametrize(
    ("make_backend", "ports"),
    [
        (
            lambda: LlamaCPPServerBackend("http://node.example:8080", 10.0, swap_mode="router"),
            {"InventorySource", "RouterModelStateSource", "TokenCounter"},
        ),
        (lambda: LMStudioBackend("http://node.example:1234", 10.0), {"InventorySource"}),
        (
            lambda: NodeClientBackend("http://node.example:7070", 10.0, bearer_token="token"),
            {
                "ModelSwitcher",
                "NodeStatusSource",
                "ControlledNode",
                "InventorySource",
                "TokenCounter",
                "SplashTokenCounter",
            },
        ),
    ],
    ids=["llama-server", "lm-studio", "node-client"],
)
async def test_a_backend_offers_the_ports_its_node_can_serve(make_backend, ports) -> None:
    backend = make_backend()

    offered = _offered(backend)

    await backend.aclose()
    assert offered == ports


def test_a_backend_missing_one_method_of_a_port_does_not_offer_it() -> None:
    class StatusOnly:
        async def get_status(self) -> None:
            return None

    assert _offered(StatusOnly()) == set()


def test_a_method_set_to_none_counts_as_missing() -> None:
    class Disabled:
        get_status = None
        get_capabilities = None

        async def list_models(self) -> list[str]:
            return []

    assert _offered(Disabled()) == {"InventorySource"}
