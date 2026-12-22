"""The node client adapter against the client's own golden fixtures and contract.

``backends/client.py`` is the gateway's anti-corruption layer for ``llm-home-lab-client``: it
turns the node's JSON into gateway types. ``tests/fixtures/node_client/`` holds a copy of the
client's ``tests/fixtures/node_*.json`` and ``contract/openapi-v1.json``; its ``source.json``
names the client commit the copy came from and each file's SHA-256. ``just client-contract-check``
lists where the copy and the client differ, and ``just client-contract-update`` takes a new copy.

These tests serve each fixture to ``NodeClientBackend`` and compare what the gateway reads, and
the request it sends, with the fixture. They compare the gateway's snapshot types and node states
with the contract's schemas, so a changed fixture or contract field fails a test here.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, fields
from pathlib import Path, PurePosixPath
from typing import Any

import httpx
import pytest

from llm_home_lab.backends.client import (
    CONTRACT_VERSION,
    ClientCapabilitiesSnapshot,
    ClientModelEntry,
    ClientPolicy,
    ClientStatusSnapshot,
    ClientTransition,
    NodeClientBackend,
    NodeClientError,
)
from llm_home_lab.fleet.node_state import NodeState

COPY_DIR = Path(__file__).parent / "fixtures" / "node_client"
SOURCE: dict[str, Any] = json.loads((COPY_DIR / "source.json").read_text())
CONTRACT: dict[str, Any] = json.loads((COPY_DIR / "openapi-v1.json").read_text())
SCHEMAS: dict[str, Any] = CONTRACT["components"]["schemas"]
FIXTURE_PATHS = sorted(COPY_DIR.glob("node_*.json"))
# The gateway always names a holder lifetime on vacate; the contract lets a request leave it out.
VACATE_TTL_S = 600


def _load(path: Path) -> dict[str, Any]:
    fixture: dict[str, Any] = json.loads(path.read_text())
    return fixture


def _status_code(path: Path) -> int:
    return int(_load(path)["status"])


ANSWERS = [path for path in FIXTURE_PATHS if _status_code(path) < 400]
REFUSALS = [path for path in FIXTURE_PATHS if _status_code(path) >= 400]
REQUESTS = [path for path in FIXTURE_PATHS if "request_body" in _load(path)]


def _properties(schema: str) -> set[str]:
    return set(SCHEMAS[schema]["properties"])


def _field_names(cls: type) -> set[str]:
    return {field.name for field in fields(cls)}


def _status(body: dict[str, Any]) -> ClientStatusSnapshot:
    transition = body["transition"]
    return ClientStatusSnapshot(
        **{**body, "transition": None if transition is None else ClientTransition(**transition)}
    )


def _capabilities(body: dict[str, Any]) -> ClientCapabilitiesSnapshot:
    catalog = dict(body)
    engines = catalog.pop("engines")
    models = tuple(
        ClientModelEntry(
            **{**model, "aliases": tuple(model["aliases"])},
            engine=engine["name"],
            engine_kind=engine["kind"],
        )
        for engine in engines
        for model in engine["models"]
    )
    return ClientCapabilitiesSnapshot(
        **{**catalog, "policy": ClientPolicy(**catalog["policy"])}, models=models
    )


@dataclass(frozen=True)
class _Operation:
    """One node operation: how the gateway calls it and what it returns for a node answer."""

    call: Callable[[NodeClientBackend, dict[str, Any]], Awaitable[object]]
    reads: Callable[[int, dict[str, Any] | None], object]


OPERATIONS: dict[tuple[str, str], _Operation] = {
    ("GET", "/v1/node/capabilities"): _Operation(
        call=lambda backend, _: backend.get_capabilities(),
        reads=lambda _, body: _capabilities(body or {}),
    ),
    ("GET", "/v1/node/status"): _Operation(
        call=lambda backend, _: backend.get_status(),
        reads=lambda _, body: _status(body or {}),
    ),
    ("POST", "/v1/node/switch"): _Operation(
        call=lambda backend, request: backend.switch_model(**request),
        reads=lambda status, body: (status, _status(body or {})),
    ),
    ("POST", "/v1/node/vacate"): _Operation(
        call=lambda backend, request: backend.vacate_node(**{"ttl_s": VACATE_TTL_S, **request}),
        reads=lambda status, body: (status, _status(body or {})),
    ),
    ("POST", "/v1/node/release"): _Operation(
        call=lambda backend, request: backend.release_holder(**request),
        reads=lambda status, body: (status, None if body is None else _status(body)),
    ),
}


class _FixtureNode:
    """Answers the fixture's operation with its status and body, and keeps what was sent."""

    def __init__(self, fixture: dict[str, Any]) -> None:
        self.operation = (fixture["operation"]["method"], fixture["operation"]["path"])
        self.status = int(fixture["status"])
        self.body: dict[str, Any] | None = fixture.get("response_body")
        self.sent: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.sent.append(request)
        assert (request.method, request.url.path) == self.operation
        if self.body is None:
            return httpx.Response(self.status)
        return httpx.Response(self.status, json=self.body)


def _fixture_node(
    fixture: dict[str, Any],
) -> tuple[_FixtureNode, Callable[[], Awaitable[object]]]:
    """Return the node that answers with ``fixture`` and the gateway call that reaches it."""
    node = _FixtureNode(fixture)
    backend = NodeClientBackend("http://node.test:8081", 5.0, transport=httpx.MockTransport(node))
    operation = OPERATIONS[node.operation]
    return node, lambda: operation.call(backend, fixture.get("request_body", {}))


@pytest.mark.parametrize("client_path", sorted(SOURCE["files"]))
def test_copied_file_matches_its_recorded_checksum(client_path: str) -> None:
    content = (COPY_DIR / PurePosixPath(client_path).name).read_bytes()

    assert hashlib.sha256(content).hexdigest() == SOURCE["files"][client_path]


def test_copy_holds_exactly_the_recorded_files_and_names_their_commit() -> None:
    recorded = {PurePosixPath(client_path).name for client_path in SOURCE["files"]}

    copied = {path.name for path in COPY_DIR.glob("*.json")} - {"source.json"}

    assert copied == recorded
    assert re.fullmatch(r"[0-9a-f]{40}", SOURCE["commit"])


def test_gateway_calls_every_node_operation_in_the_contract() -> None:
    contract_operations = {
        (method.upper(), path)
        for path, item in CONTRACT["paths"].items()
        if path.startswith("/v1/node/")
        for method in item
    }

    assert contract_operations == set(OPERATIONS)


@pytest.mark.parametrize("fixture_path", ANSWERS, ids=lambda path: path.stem)
async def test_gateway_reads_each_node_answer(fixture_path: Path) -> None:
    fixture = _load(fixture_path)
    node, send = _fixture_node(fixture)
    expected = OPERATIONS[node.operation].reads(node.status, node.body)

    result = await send()

    assert result == expected


@pytest.mark.parametrize("fixture_path", REFUSALS, ids=lambda path: path.stem)
async def test_gateway_reads_each_node_refusal(fixture_path: Path) -> None:
    fixture = _load(fixture_path)
    node, send = _fixture_node(fixture)
    error = fixture["response_body"]["error"]

    with pytest.raises(NodeClientError) as refusal:
        await send()

    assert (refusal.value.status_code, refusal.value.code, refusal.value.message) == (
        node.status,
        error["code"],
        error["message"],
    )


@pytest.mark.parametrize("fixture_path", REQUESTS, ids=lambda path: path.stem)
async def test_gateway_sends_each_fixture_request(fixture_path: Path) -> None:
    fixture = _load(fixture_path)
    node, send = _fixture_node(fixture)
    method, path = node.operation
    schema = CONTRACT["paths"][path][method.lower()]["requestBody"]["content"]["application/json"]
    request_schema = SCHEMAS[schema["schema"]["$ref"].rsplit("/", 1)[1]]

    with contextlib.suppress(NodeClientError):
        await send()

    (request,) = node.sent
    sent = json.loads(request.content)
    assert fixture["request_body"].items() <= sent.items()
    assert set(request_schema["required"]) <= set(sent) <= set(request_schema["properties"])


def test_status_fields_match_the_contract() -> None:
    assert _field_names(ClientStatusSnapshot) == _properties("Status")
    assert _field_names(ClientTransition) == _properties("Transition")


def test_node_states_match_the_contract() -> None:
    contract_states = set(SCHEMAS["Status"]["properties"]["state"]["enum"])

    assert {state.value for state in NodeState} == contract_states


def test_catalog_fields_match_the_contract() -> None:
    # The gateway flattens the engines into one model list; each entry keeps its engine's name
    # and kind.
    assert _properties("Engine") == {"name", "kind", "models"}
    assert _field_names(ClientModelEntry) == _properties("Model") | {"engine", "engine_kind"}
    assert _field_names(ClientPolicy) == _properties("Policy")
    assert _field_names(ClientCapabilitiesSnapshot) == (
        _properties("Capabilities") - {"engines"} | {"models"}
    )


def test_contract_version_matches_the_contract() -> None:
    assert SCHEMAS["ContractVersion"]["const"] == CONTRACT_VERSION
