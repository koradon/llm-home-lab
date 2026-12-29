"""End-to-end and unit tests for client discovery, announce, async lease switch, and usage."""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import threading
import time
from collections.abc import Callable, Mapping
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from registry_test_helpers import inert_external_load_probe

from llm_home_lab.api.app import create_app
from llm_home_lab.backends.base import BackendChunk, BackendHealth, BackendResponse
from llm_home_lab.backends.client import NodeClientBackend
from llm_home_lab.backends.lmstudio import LMStudioBackend
from llm_home_lab.health.monitor import HealthMonitor
from llm_home_lab.leases.models import LEASE_HEADER_NAME
from llm_home_lab.leases.runner import EXIT_REFUSED, OrchestratorLeaseApi, run_leased
from llm_home_lab.observability.alerts import AlertEvaluator
from llm_home_lab.observability.metrics import MetricsRegistry
from llm_home_lab.registry.models import HostCapabilities, HostCapacity
from llm_home_lab.registry.registry import HostRegistry
from llm_home_lab.registry.store import HostRegistryStore
from llm_home_lab.routing.engine import RoutingEngine
from llm_home_lab.routing.models import PolicyRule, RoutingPolicy
from llm_home_lab.scheduling.queue import SchedulingQueue
from llm_home_lab.security.key_store import ApiKeyStore
from llm_home_lab.security.models import ApiKey, ClientConfig
from llm_home_lab.security.roles import ClientRole
from llm_home_lab.tui.app import _DEFAULT_BASE_URLS, _KNOWN_BACKEND_TYPES

NODE_TOKEN = "shared-node-secret"

_CONTEXT_OVERFLOW = {
    "error": {
        "message": (
            "prompt exceeds the context window: 131384 tokens > 131071 maximum input tokens"
        ),
        "type": "invalid_request_error",
        "code": "context_length_exceeded",
    }
}


class _DropAfterFirstChunk(httpx.AsyncByteStream):
    async def __aiter__(self) -> Any:
        payload = {"choices": [{"delta": {"content": "partial"}, "finish_reason": None}]}
        yield f"data: {json.dumps(payload)}\n\n".encode()
        raise httpx.ReadError("connection dropped mid-stream")


class FakeNodeClientServer:
    """In-memory fake of ``llm-home-lab-client`` contract v1 behind an ``httpx.MockTransport``."""

    def __init__(
        self,
        *,
        node_id: str = "node-a",
        token: str = NODE_TOKEN,
        default_slots: int = 8,
        memory_pressure: str = "normal",
        foreign_in_flight: int = 0,
        switch_polls_until_ready: int = 0,
        switch_error: tuple[int, str, str] | None = None,
        switch_ends_in_error: bool = False,
        omit_usage_keys: bool = False,
        default_engine: str = "llama-cpp",
        default_model: str = "gemma-4-e4b",
        active_engine: str | None = None,
        active_model: str | None = None,
        splash_parallel: int = 1,
        hold_user_chats: bool = False,
        chat_http_error: tuple[int, dict[str, Any]] | None = None,
        drop_chat_after_first_chunk: bool = False,
        chat_transport_error: Exception | None = None,
        vacate_supported: bool = True,
        vacate_polls_until_vacant: int = 0,
    ) -> None:
        self.node_id = node_id
        self.token = token
        self.catalog_revision = "rev-0001"
        self.default_slots = default_slots
        self.memory_pressure = memory_pressure
        self.swap_used_mb = 128
        self.foreign_in_flight = foreign_in_flight
        self.switch_polls_until_ready = switch_polls_until_ready
        self.switch_error = switch_error
        self.switch_ends_in_error = switch_ends_in_error
        self.omit_usage_keys = omit_usage_keys
        self.default_engine = default_engine
        self.default_model = default_model
        self.splash_parallel = splash_parallel
        self.hold_user_chats = hold_user_chats
        self.chat_http_error = chat_http_error
        self.drop_chat_after_first_chunk = drop_chat_after_first_chunk
        self.chat_transport_error = chat_transport_error
        self.capabilities_http_status: int | None = None
        self.release_chats = threading.Event()
        self.user_chats_started: list[str] = []
        self.offline = False
        self.drain_timeout_s = 180
        self.cold_warmup_timeout_s = 1200
        self.reject_plain_chat = False
        self.vacate_supported = vacate_supported
        self.vacate_polls_until_vacant = vacate_polls_until_vacant
        self._vacate_polls_left: int | None = None

        self.state = "ready"
        self.ready = True
        self.active_engine: str | None = active_engine or default_engine
        self.active_model: str | None = active_model or default_model
        self.holder: str | None = None
        self.holder_expires_at: str | None = None
        self.transition: dict[str, object] | None = None
        self._pending_target: tuple[str, str] | None = None
        self._remaining_polls = 0
        self._last_ready_model: tuple[str, str] | None = (
            (self.active_engine, self.active_model)
            if self.ready and self.active_engine and self.active_model
            else None
        )

        self.capabilities_calls = 0
        self.status_calls = 0
        self.switch_calls: list[dict[str, Any]] = []
        self.release_calls: list[dict[str, Any]] = []
        self.vacate_calls: list[dict[str, Any]] = []
        self.chat_calls: list[dict[str, Any]] = []
        self.requests: list[str] = []
        self.extra_models: list[dict[str, Any]] = []
        self.model_changed_at: list[float] = []

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self._handle_async)

    def _hold_this_chat(self, request: httpx.Request) -> bool:
        if not self.hold_user_chats or request.url.path != "/v1/chat/completions":
            return False
        body = json.loads(request.content.decode())
        messages = body.get("messages") or []
        if not messages or not isinstance(messages[0], dict):
            return False
        return messages[0].get("content") != "Hello"

    async def _handle_async(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request.url.path)
        if self._hold_this_chat(request):
            body = json.loads(request.content.decode())
            model = body.get("model")
            self.user_chats_started.append(model if isinstance(model, str) else "")
            while not self.release_chats.is_set():
                await asyncio.sleep(0.01)
        return self._handle(request)

    def _capabilities_payload(self) -> dict[str, Any]:
        llama_models: list[dict[str, Any]] = [
            {
                "id": "gemma-4-e4b",
                "presence": "hot" if self.active_model == "gemma-4-e4b" else "cold",
                "weights_present": True,
                "aliases": ["e4b"],
                "context_window": 1048576,
                "parallel": self.default_slots,
                "tool_calling": True,
                "estimated_ram_gb": 5.5,
                "ram_measured": False,
            },
            {
                "id": "missing-weights-model",
                "presence": "cold",
                "weights_present": False,
                "aliases": [],
                "context_window": 32768,
                "parallel": 2,
                "tool_calling": False,
                "estimated_ram_gb": 0.0,
                "ram_measured": False,
            },
            *self.extra_models,
        ]
        splash_models = [
            {
                "id": "qwen4-35b-a3b",
                "presence": "hot" if self.active_model == "qwen4-35b-a3b" else "cold",
                "weights_present": True,
                "aliases": ["qwen4"],
                "context_window": 131072,
                "parallel": self.splash_parallel,
                "tool_calling": True,
                "estimated_ram_gb": 22.0,
                "ram_measured": False,
            }
        ]
        return {
            "contract_version": "1",
            "catalog_revision": self.catalog_revision,
            "node_id": self.node_id,
            "hardware": {
                "os_version": "26.4",
                "chip": "Apple M6",
                "memory_bytes": 34359738368,
                "wired_limit_mb": 29696,
            },
            "policy": {
                "default_engine": self.default_engine,
                "default_model": self.default_model,
                "default_holder_ttl_s": 180,
                "drain_timeout_s": self.drain_timeout_s,
                "warm_switch_timeout_s": 300,
                "cold_warmup_timeout_s": self.cold_warmup_timeout_s,
            },
            "engines": [
                {"name": "llama-cpp", "kind": "managed", "models": llama_models},
                {"name": "splash", "kind": "managed", "models": splash_models},
            ],
        }

    def _status_payload(self) -> dict[str, Any]:
        slots = self.splash_parallel if self.active_engine == "splash" else self.default_slots
        return {
            "contract_version": "1",
            "catalog_revision": self.catalog_revision,
            "state": self.state,
            "ready": self.ready,
            "active_engine": self.active_engine,
            "active_model": self.active_model,
            "engine_total_slots": slots if self.ready else None,
            "lab_in_flight": 0,
            "foreign_in_flight": self.foreign_in_flight,
            "external_load": self.foreign_in_flight > 0,
            "memory_pressure": self.memory_pressure,
            "swap_used_mb": self.swap_used_mb,
            "holder": self.holder,
            "holder_expires_at": self.holder_expires_at,
            "transition": self.transition,
        }

    def _handle(self, request: httpx.Request) -> httpx.Response:
        if self.offline:
            raise httpx.ConnectError("node is offline")

        path = request.url.path
        if path == "/health":
            return httpx.Response(200, json={"status": "ok"})

        auth = request.headers.get("Authorization", "")
        if auth != f"Bearer {self.token}":
            return httpx.Response(
                403,
                json={"error": {"code": "invalid_bearer", "message": "missing or invalid token"}},
            )

        if path == "/v1/node/capabilities":
            self.capabilities_calls += 1
            if self.capabilities_http_status is not None:
                return httpx.Response(
                    self.capabilities_http_status,
                    json={"error": {"code": "refused", "message": "refused"}},
                )
            return httpx.Response(200, json=self._capabilities_payload())

        if path == "/v1/node/status":
            self.status_calls += 1
            if self._vacate_polls_left is not None:
                if self._vacate_polls_left > 0:
                    self._vacate_polls_left -= 1
                else:
                    self._vacate_polls_left = None
                    self._become_vacant()
            if self._pending_target is not None:
                if self._remaining_polls > 0:
                    self._remaining_polls -= 1
                else:
                    engine, model_id = self._pending_target
                    self._pending_target = None
                    if self.switch_ends_in_error:
                        self.state = "error"
                        self.ready = False
                        self.active_engine = None
                        self.active_model = None
                        self.transition = None
                    else:
                        self._become_ready(
                            engine, model_id, holder_expires_at="2026-12-09T19:00:00Z"
                        )
            return httpx.Response(200, json=self._status_payload())

        if path == "/v1/node/switch":
            body = json.loads(request.content.decode())
            self.switch_calls.append(body)
            if self.switch_error is not None:
                status_code, code, message = self.switch_error
                return httpx.Response(
                    status_code, json={"error": {"code": code, "message": message}}
                )
            engine = body["engine"]
            model = body["model"]
            holder = body["holder"]
            refusal = self._refusal_unless_free_for(holder)
            if refusal is not None:
                return refusal
            if self.ready and self.active_engine == engine and self.active_model == model:
                self.holder = holder
                self.holder_expires_at = "2026-12-09T19:05:00Z"
                return httpx.Response(200, json=self._status_payload())
            self.holder = holder
            self.holder_expires_at = None
            if self.switch_polls_until_ready > 0:
                self.state = "switching"
                self.ready = False
                self.active_engine = None
                self.active_model = None
                self.transition = {"stage": "warmup", "elapsed_s": 1.2}
                self._pending_target = (engine, model)
                self._remaining_polls = self.switch_polls_until_ready - 1
                return httpx.Response(202, json=self._status_payload())
            self._become_ready(engine, model, holder_expires_at="2026-12-09T19:05:00Z")
            return httpx.Response(202, json=self._status_payload())

        if path == "/v1/node/vacate" and self.vacate_supported:
            body = json.loads(request.content.decode())
            self.vacate_calls.append(body)
            holder = body["holder"]
            refusal = self._refusal_unless_free_for(holder)
            if refusal is not None:
                return refusal
            if self.state == "vacant":
                return httpx.Response(200, json=self._status_payload())
            self.holder = holder
            self.holder_expires_at = None
            if self.vacate_polls_until_vacant > 0:
                self.state = "draining"
                self.ready = False
                self.transition = {"stage": "drain", "elapsed_s": 0.4}
                self._vacate_polls_left = self.vacate_polls_until_vacant - 1
                return httpx.Response(202, json=self._status_payload())
            self._become_vacant()
            return httpx.Response(202, json=self._status_payload())

        if path == "/v1/node/release":
            body = json.loads(request.content.decode())
            self.release_calls.append(body)
            self._vacate_polls_left = None
            self.holder = None
            self._become_ready(self.default_engine, self.default_model, holder_expires_at=None)
            self._pending_target = None
            return httpx.Response(204)

        if path == "/v1/chat/completions":
            body = json.loads(request.content.decode())
            self.chat_calls.append(body)
            if self.chat_transport_error is not None:
                raise self.chat_transport_error
            if not self.ready:
                return httpx.Response(503)
            if self.reject_plain_chat and self.active_engine == "splash":
                return httpx.Response(422, json={"error": "content must be an array"})
            if self.chat_http_error is not None:
                status_code, error_body = self.chat_http_error
                return httpx.Response(status_code, json=error_body)
            if self.drop_chat_after_first_chunk:
                return httpx.Response(
                    200,
                    stream=_DropAfterFirstChunk(),
                    headers={"content-type": "text/event-stream"},
                )
            usage: dict[str, object] = (
                {"total_tokens": 5}
                if self.omit_usage_keys
                else {"prompt_tokens": 11, "completion_tokens": 7}
            )
            chunk = {
                "choices": [{"delta": {"content": "hello from client"}, "finish_reason": "stop"}],
                "usage": usage,
            }
            sse = f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n"
            return httpx.Response(
                200, content=sse.encode(), headers={"content-type": "text/event-stream"}
            )

        return httpx.Response(404, json={"error": {"code": "not_found", "message": path}})

    def _refusal_unless_free_for(self, holder: str) -> httpx.Response | None:
        """The node program's one guard on a switch and a vacate: another holder, or a move."""
        if self.holder is not None and self.holder != holder:
            return httpx.Response(
                409, json={"error": {"code": "held_by_other", "message": "held by another"}}
            )
        if self.state not in ("ready", "vacant", "error"):
            return httpx.Response(
                409,
                json={
                    "error": {
                        "code": "transition_in_progress",
                        "message": "a transition is in progress",
                    }
                },
            )
        return None

    def _become_ready(self, engine: str, model: str, *, holder_expires_at: str | None) -> None:
        pair = (engine, model)
        if self._last_ready_model is not None and self._last_ready_model != pair:
            self.model_changed_at.append(time.monotonic())
        self._last_ready_model = pair
        self.state = "ready"
        self.ready = True
        self.active_engine = engine
        self.active_model = model
        self.holder_expires_at = holder_expires_at
        self.transition = None

    def _become_vacant(self) -> None:
        self.state = "vacant"
        self.ready = False
        self.active_engine = None
        self.active_model = None
        self.holder_expires_at = "2026-12-09T19:05:00Z"
        self.transition = None


class _StaticFakeBackend:
    def __init__(self, models: list[str], *, omit_usage_keys: bool = False) -> None:
        self.backend_id = "static"
        self._models = models
        self._omit_usage_keys = omit_usage_keys

    async def check_health(self) -> BackendHealth:
        return BackendHealth(healthy=True, detail="ok")

    async def list_models(self) -> list[str]:
        return list(self._models)

    async def complete(self, request: Any) -> BackendResponse:
        return BackendResponse(
            model=request.model,
            content="hello from static",
            finish_reason="stop",
            prompt_tokens=4,
            completion_tokens=3,
        )

    async def stream(self, request: Any) -> Any:
        usage: dict[str, Any] = (
            {"total_tokens": 9}
            if self._omit_usage_keys
            else {"prompt_tokens": 4, "completion_tokens": 3}
        )
        yield BackendChunk(content="hello from static", finish_reason="stop", usage=usage)


def _make_gateway(
    tmp_path: Path,
    servers: dict[str, FakeNodeClientServer],
    *,
    static_backend: _StaticFakeBackend | None = None,
    auth_enabled: bool = False,
    node_token: str | None = NODE_TOKEN,
    api_key: str = "gw-admin-key",
    api_key_role: ClientRole | None = None,
    api_key_prefixes: tuple[str, ...] = ("/v1/",),
    health_monitor: HealthMonitor | None = None,
    client_backend_factory: Callable[[HostCapabilities], NodeClientBackend] | None = None,
    lmstudio_transport: httpx.AsyncBaseTransport | None = None,
    **app_options: Any,
) -> tuple[TestClient, HostRegistry]:
    db_path = str(tmp_path / "registry.db")
    registry = HostRegistry(db_path)
    policy = RoutingPolicy(
        rules=[PolicyRule(name="prefer-lower-latency", score_fn=lambda c, ctx: -c.latency_ms)]
    )
    key_store = (
        ApiKeyStore(
            [
                ClientConfig(
                    client_id="admin",
                    keys=[ApiKey(key=api_key, expires_at=None)],
                    allowed_path_prefixes=list(api_key_prefixes),
                    role=api_key_role,
                )
            ]
        )
        if auth_enabled
        else None
    )

    def make_client_backend(caps: HostCapabilities) -> NodeClientBackend:
        server = servers[caps.base_url]
        return NodeClientBackend(
            base_url=caps.base_url,
            timeout=10.0,
            bearer_token=node_token,
            transport=server.transport(),
        )

    factories: dict[str, Any] = {
        "client": client_backend_factory or make_client_backend,
        "llamaserver": lambda caps: static_backend or _StaticFakeBackend(["gemma-4-e4b"]),
    }
    if lmstudio_transport is not None:
        factories["lmstudio"] = lambda caps: LMStudioBackend(
            base_url=caps.base_url, timeout=10.0, transport=lmstudio_transport
        )
    app = create_app(
        registry=registry,
        router=RoutingEngine(policy),
        health_monitor=health_monitor or HealthMonitor(),
        scheduling_queue=SchedulingQueue(),
        backend_factories=factories,
        metrics_registry=MetricsRegistry(),
        alert_evaluator=AlertEvaluator([]),
        key_store=key_store,
        auth_enabled=auth_enabled,
        node_token=node_token,
        **app_options,
    )
    return TestClient(app), registry


def test_host_capabilities_defaults_to_static_and_loads_legacy_sqlite_rows(tmp_path: Path) -> None:
    db_path = str(tmp_path / "legacy.db")
    store = HostRegistryStore(db_path)
    legacy_caps = json.dumps(
        {
            "backend_type": "llamaserver",
            "context_window": 32768,
            "base_url": "http://127.0.0.1:8081",
        }
    )
    legacy_cap = json.dumps({"max_concurrent_requests": 4})
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "INSERT INTO hosts (host_id, capabilities, capacity, last_seen) VALUES (?, ?, ?, ?)",
            ("legacy-mini", legacy_caps, legacy_cap, datetime.now(UTC).isoformat()),
        )

    hosts = store.load_hosts()

    assert len(hosts) == 1
    assert hosts[0].host_id == "legacy-mini"
    assert hosts[0].capabilities.discovery == "static"
    assert (
        HostCapabilities(
            backend_type="lmstudio", context_window=8192, base_url="http://x"
        ).discovery
        == "static"
    )


def test_announce_requires_valid_bearer_and_validates_contract_v1(tmp_path: Path) -> None:
    server = FakeNodeClientServer(node_id="mini-1")
    client, _ = _make_gateway(
        tmp_path,
        {"http://mini-1.example:8081": server},
        auth_enabled=True,
        node_token=NODE_TOKEN,
    )
    valid_body = {
        "contract_version": "1",
        "node_id": "mini-1",
        "base_url": "http://mini-1.example:8081",
        "catalog_revision": "rev-0001",
        "reason": "startup",
    }

    missing_auth = client.post("/v1/nodes/announce", json=valid_body)
    bad_auth = client.post(
        "/v1/nodes/announce",
        json=valid_body,
        headers={"Authorization": "Bearer wrong-token"},
    )
    bad_version = client.post(
        "/v1/nodes/announce",
        json={**valid_body, "contract_version": "2"},
        headers={"Authorization": f"Bearer {NODE_TOKEN}"},
    )
    bad_url = client.post(
        "/v1/nodes/announce",
        json={**valid_body, "base_url": "ftp://mini-1.example:8081"},
        headers={"Authorization": f"Bearer {NODE_TOKEN}"},
    )
    accepted = client.post(
        "/v1/nodes/announce",
        json=valid_body,
        headers={"Authorization": f"Bearer {NODE_TOKEN}"},
    )

    assert missing_auth.status_code == 403
    assert bad_auth.status_code == 403
    assert bad_version.status_code == 400
    assert bad_url.status_code == 400
    assert accepted.status_code == 202
    assert accepted.json()["node_id"] == "mini-1"


# Only the node token is an announce credential; a key from the keys file is not, whatever
# its role or prefixes (docs/specs/20261209-client-discovery-announce-and-async-lease-switch.md).
@pytest.mark.parametrize(
    ("api_key_role", "api_key_prefixes", "node_token"),
    [
        pytest.param(ClientRole.OPERATOR, ("/",), NODE_TOKEN, id="operator-key"),
        pytest.param(None, ("/v1/",), NODE_TOKEN, id="no-role-key"),
        pytest.param(ClientRole.CHAT, ("/v1/",), NODE_TOKEN, id="chat-key"),
        pytest.param(ClientRole.OPERATOR, ("/",), None, id="operator-key-without-node-token"),
    ],
)
def test_an_api_key_from_the_keys_file_is_refused_on_announce_and_registers_nothing(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    api_key_role: ClientRole | None,
    api_key_prefixes: tuple[str, ...],
    node_token: str | None,
) -> None:
    server = FakeNodeClientServer(node_id="mini-1")
    client, registry = _make_gateway(
        tmp_path,
        {"http://mini-1.example:8081": server},
        auth_enabled=True,
        node_token=node_token,
        api_key="gw-operator-key",
        api_key_role=api_key_role,
        api_key_prefixes=api_key_prefixes,
    )
    body = {
        "contract_version": "1",
        "node_id": "mini-1",
        "base_url": "http://mini-1.example:8081",
        "catalog_revision": "rev-0001",
        "reason": "startup",
    }

    with caplog.at_level(logging.INFO, logger="llm_home_lab.audit"):
        response = client.post(
            "/v1/nodes/announce", json=body, headers={"Authorization": "Bearer gw-operator-key"}
        )

    assert response.status_code == 403
    assert response.json()["error"]["code"] == "invalid_bearer"
    assert registry.hosts() == []
    assert server.requests == []
    assert [
        record.getMessage() for record in caplog.records if record.name == "llm_home_lab.audit"
    ] == [
        "client_id=admin method=POST path=/v1/nodes/announce outcome=blocked "
        "reason=path_not_allowed"
    ]


def test_an_operator_key_edits_and_removes_a_node_whose_id_is_announce(tmp_path: Path) -> None:
    client, registry = _make_gateway(
        tmp_path,
        {},
        auth_enabled=True,
        api_key="gw-operator-key",
        api_key_role=ClientRole.OPERATOR,
        api_key_prefixes=("/",),
    )
    operator = {"Authorization": "Bearer gw-operator-key"}
    registered = client.post(
        "/v1/nodes/register",
        json={
            "host_id": "announce",
            "backend_type": "llamaserver",
            "context_window": 32768,
            "base_url": _STATIC_NODE_URL,
            "max_concurrent_requests": 4,
        },
        headers=operator,
    )
    assert registered.status_code == 200

    updated = client.patch(
        "/v1/nodes/announce", json={"max_concurrent_requests": 2}, headers=operator
    )
    capacity_after_update = registry.get("announce").capacity.max_concurrent_requests
    removed = client.delete("/v1/nodes/announce", headers=operator)

    assert (updated.status_code, capacity_after_update) == (200, 2)
    assert removed.status_code == 200
    assert registry.hosts() == []


_STATIC_NODE_URL = "http://mini-1.example:8080"
_ANNOUNCED_NODE_URL = "http://mini-1.example:8081"


def _gateway_with_a_static_llamaserver_node(tmp_path: Path) -> tuple[TestClient, HostRegistry]:
    client, registry = _make_gateway(
        tmp_path, {_ANNOUNCED_NODE_URL: FakeNodeClientServer(node_id="mini-1")}
    )
    registered = client.post(
        "/v1/nodes/register",
        json={
            "host_id": "mini-1",
            "backend_type": "llamaserver",
            "context_window": 32768,
            "base_url": _STATIC_NODE_URL,
            "max_concurrent_requests": 4,
        },
    )
    assert registered.status_code == 200
    return client, registry


def _announce_mini_1(client: TestClient, headers: dict[str, str]) -> httpx.Response:
    return client.post(
        "/v1/nodes/announce",
        json={
            "contract_version": "1",
            "node_id": "mini-1",
            "base_url": _ANNOUNCED_NODE_URL,
            "catalog_revision": "rev-0001",
            "reason": "startup",
        },
        headers=headers,
    )


def test_announce_for_an_operator_registered_static_node_is_refused_and_changes_nothing(
    tmp_path: Path,
) -> None:
    client, _ = _gateway_with_a_static_llamaserver_node(tmp_path)

    response = _announce_mini_1(client, {"Authorization": f"Bearer {NODE_TOKEN}"})

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "node_not_client_discovered"
    node = client.get("/v1/nodes").json()["nodes"][0]
    assert (node["backend_type"], node["base_url"], node["discovery"]) == (
        "llamaserver",
        _STATIC_NODE_URL,
        "static",
    )
    stored = HostRegistry(str(tmp_path / "registry.db")).get("mini-1").capabilities
    assert (stored.backend_type, stored.base_url, stored.discovery) == (
        "llamaserver",
        _STATIC_NODE_URL,
        "static",
    )


@pytest.mark.parametrize(
    ("headers", "expected_status", "expected_audit_line"),
    [
        (
            {},
            403,
            "client_id=unknown method=POST path=/v1/nodes/announce "
            "outcome=blocked reason=missing_token",
        ),
        (
            {"Authorization": "Bearer wrong-token"},
            403,
            "client_id=unknown method=POST path=/v1/nodes/announce "
            "outcome=blocked reason=invalid_token",
        ),
        (
            {"Authorization": f"Bearer {NODE_TOKEN}"},
            409,
            "client_id=node-client method=POST path=/v1/nodes/announce "
            "outcome=blocked reason=not_client_discovered node_id='mini-1'",
        ),
    ],
)
def test_a_refused_announce_writes_one_blocked_audit_line_naming_why(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    headers: dict[str, str],
    expected_status: int,
    expected_audit_line: str,
) -> None:
    client, _ = _gateway_with_a_static_llamaserver_node(tmp_path)

    with caplog.at_level(logging.INFO, logger="llm_home_lab.audit"):
        response = _announce_mini_1(client, headers)

    assert response.status_code == expected_status
    blocked = [
        record.getMessage()
        for record in caplog.records
        if record.name == "llm_home_lab.audit" and "outcome=blocked" in record.getMessage()
    ]
    assert blocked == [expected_audit_line]


def test_announce_persists_offline_node_exposes_all_slots_and_keeps_memory_pressure_passive(
    tmp_path: Path,
) -> None:
    server = FakeNodeClientServer(
        node_id="mini-1",
        default_slots=8,
        memory_pressure="critical",
        foreign_in_flight=2,
    )
    url = "http://mini-1.example:8081"
    client, registry = _make_gateway(tmp_path, {url: server})

    announce_resp = client.post(
        "/v1/nodes/announce",
        json={
            "contract_version": "1",
            "node_id": "mini-1",
            "base_url": url,
            "catalog_revision": "rev-0001",
            "reason": "startup",
        },
        headers={"Authorization": f"Bearer {NODE_TOKEN}"},
    )
    nodes_online = client.get("/v1/nodes").json()["nodes"]
    chat_resp = client.post(
        "/v1/chat/completions",
        json={"model": "gemma-4-e4b", "messages": [{"role": "user", "content": "hi"}]},
    )

    assert announce_resp.status_code == 202
    assert len(nodes_online) == 1
    node = nodes_online[0]
    assert node["discovery"] == "client"
    assert node["max_concurrent_requests"] == 8
    assert node["effective_max_concurrent_requests"] == 8
    assert node["client_state"]["memory_pressure"] == "critical"
    assert node["external_load"]["available"] is True
    assert node["external_load"]["queued"] == 2
    assert node["external_load"]["total_slots"] == 8
    assert chat_resp.status_code == 200
    assert chat_resp.json()["choices"][0]["message"]["content"] == "hello from client"

    # Catalog revision change triggers a fresh /v1/node/capabilities pull.
    before_caps = server.capabilities_calls
    server.catalog_revision = "rev-0002"
    client.get("/health/ready")
    assert server.capabilities_calls == before_caps + 1

    # Going offline keeps the node visible in SQLite (ADR-0004) with catalog_stale=True.
    server.offline = True
    for _ in range(3):
        ready_offline = client.get("/health/ready")
    nodes_offline = client.get("/v1/nodes").json()["nodes"]
    reloaded = HostRegistryStore(str(tmp_path / "registry.db")).load_hosts()

    assert ready_offline.status_code == 503
    assert len(nodes_offline) == 1
    assert nodes_offline[0]["status"] == "offline"
    assert nodes_offline[0]["client_state"]["catalog_stale"] is True
    assert [h.host_id for h in reloaded] == ["mini-1"]
    assert registry.get("mini-1").capabilities.discovery == "client"


def test_client_state_exposes_the_policy_default_engine_and_model(tmp_path: Path) -> None:
    server = FakeNodeClientServer(
        node_id="mini-1", default_engine="splash", default_model="qwen4-35b-a3b"
    )
    url = "http://mini-1.example:8081"
    client, _registry = _make_gateway(tmp_path, {url: server})

    announce_resp = client.post(
        "/v1/nodes/announce",
        json={
            "contract_version": "1",
            "node_id": "mini-1",
            "base_url": url,
            "catalog_revision": "rev-0001",
            "reason": "startup",
        },
        headers={"Authorization": f"Bearer {NODE_TOKEN}"},
    )

    assert announce_resp.status_code == 202
    node = client.get("/v1/nodes").json()["nodes"][0]
    assert node["client_state"]["default_engine"] == "splash"
    assert node["client_state"]["default_model"] == "qwen4-35b-a3b"


def test_static_and_client_nodes_coexist_and_missing_weights_cannot_be_leased(
    tmp_path: Path,
) -> None:
    server = FakeNodeClientServer(node_id="mini-client", default_slots=8)
    url = "http://mini-client.example:8081"
    client, registry = _make_gateway(
        tmp_path,
        {url: server},
        static_backend=_StaticFakeBackend(["gemma-4-e4b"]),
    )
    registry.register(
        "mini-static",
        HostCapabilities(
            backend_type="llamaserver",
            context_window=32768,
            base_url="http://mini-static.example:8081",
            allowed_models=["gemma-4-e4b"],
            discovery="static",
        ),
        HostCapacity(max_concurrent_requests=4),
        at=datetime.now(UTC),
    )
    client.post(
        "/v1/nodes/announce",
        json={
            "contract_version": "1",
            "node_id": "mini-client",
            "base_url": url,
            "catalog_revision": "rev-0001",
            "reason": "startup",
        },
        headers={"Authorization": f"Bearer {NODE_TOKEN}"},
    )
    client.get("/health/ready")

    nodes = {n["host_id"]: n for n in client.get("/v1/nodes").json()["nodes"]}
    capacity = client.get("/v1/capacity", params={"model": "gemma-4-e4b"}).json()
    refused_missing_weights = client.post(
        "/v1/node-leases",
        json={"holder": "tester", "host_id": "mini-client", "model": "missing-weights-model"},
    )

    assert nodes["mini-static"]["discovery"] == "static"
    assert nodes["mini-client"]["discovery"] == "client"
    assert capacity["total_max_concurrent_requests"] == 12
    assert refused_missing_weights.status_code == 409


def test_async_lease_switch_e2e_with_runner_heartbeat_and_release(tmp_path: Path) -> None:
    server = FakeNodeClientServer(
        node_id="mini-client",
        default_slots=8,
        switch_polls_until_ready=2,
    )
    url = "http://mini-client.example:8081"
    client, registry = _make_gateway(
        tmp_path,
        {url: server},
        static_backend=_StaticFakeBackend(["gemma-4-e4b"]),
    )
    # Keep one extra healthy static node so min_active_nodes=1 allows reserving mini-client.
    registry.register(
        "mini-static",
        HostCapabilities(
            backend_type="llamaserver",
            context_window=32768,
            base_url="http://mini-static.example:8081",
            allowed_models=["gemma-4-e4b"],
        ),
        HostCapacity(max_concurrent_requests=4),
        at=datetime.now(UTC),
    )
    client.post(
        "/v1/nodes/announce",
        json={
            "contract_version": "1",
            "node_id": "mini-client",
            "base_url": url,
            "catalog_revision": "rev-0001",
            "reason": "startup",
        },
        headers={"Authorization": f"Bearer {NODE_TOKEN}"},
    )
    client.get("/health/ready")

    class _TestClientLeaseApi:
        def reserve(
            self,
            *,
            holder: str,
            host_id: str | None,
            model: str | None,
            ceiling_s: int | None,
            allow_empty_routing: bool = False,
            vacate: bool = False,
        ) -> Mapping[str, object]:
            body: dict[str, object] = {"holder": holder}
            if host_id is not None:
                body["host_id"] = host_id
            if model is not None:
                body["model"] = model
            if ceiling_s is not None:
                body["ceiling_s"] = ceiling_s
            resp = client.post("/v1/node-leases", json=body)
            assert resp.status_code == 201, resp.text
            return resp.json()

        def heartbeat(self, token: str) -> Mapping[str, object]:
            resp = client.post("/v1/node-leases/heartbeat", headers={LEASE_HEADER_NAME: token})
            assert resp.status_code == 200, resp.text
            return resp.json()

        def release(self, token: str) -> None:
            resp = client.delete("/v1/node-leases", headers={LEASE_HEADER_NAME: token})
            assert resp.status_code == 200, resp.text

    logs: list[str] = []
    chat_results: list[int] = []

    class _FakeProc:
        def __init__(self, command: list[str], env: dict[str, str]) -> None:
            token = env["LLM_HOME_LAB_NODE_LEASE"]
            chat = client.post(
                f"/lease/{token}/v1/chat/completions",
                json={"model": "qwen4-35b-a3b", "messages": [{"role": "user", "content": "hi"}]},
            )
            chat_results.append(chat.status_code)

        def wait(self, timeout: float | None = None) -> int:
            return 0

        def terminate(self) -> None:
            pass

    exit_code = run_leased(
        ["echo", "ok"],
        _TestClientLeaseApi(),
        base_url="http://localhost:8080",
        holder="architect-test",
        host_id="mini-client",
        model="qwen4-35b-a3b",
        ceiling_s=600,
        switch_timeout_s=10.0,
        switch_poll_s=0.01,
        popen=_FakeProc,  # type: ignore[arg-type]
        stderr=logs.append,
    )

    assert exit_code == 0
    assert chat_results == [200]
    assert any("waiting for mini-client switch" in line for line in logs)
    assert server.switch_calls[0]["engine"] == "splash"
    assert server.switch_calls[0]["model"] == "qwen4-35b-a3b"
    assert len(server.release_calls) == 1
    assert server.release_calls[0] == {"holder": "architect-test", "force": False}
    assert server.active_model == "gemma-4-e4b"


def test_failed_node_switch_rolls_back_gateway_lease_and_runner_handles_error_state(
    tmp_path: Path,
) -> None:
    server = FakeNodeClientServer(
        node_id="mini-client",
        switch_error=(409, "held_by_other", "node is held by someone else"),
    )
    url = "http://mini-client.example:8081"
    client, registry = _make_gateway(tmp_path, {url: server})
    registry.register(
        "mini-static",
        HostCapabilities(
            backend_type="llamaserver",
            context_window=32768,
            base_url="http://mini-static.example:8081",
            allowed_models=["gemma-4-e4b"],
        ),
        HostCapacity(max_concurrent_requests=4),
        at=datetime.now(UTC),
    )
    client.post(
        "/v1/nodes/announce",
        json={
            "contract_version": "1",
            "node_id": "mini-client",
            "base_url": url,
            "catalog_revision": "rev-0001",
            "reason": "startup",
        },
        headers={"Authorization": f"Bearer {NODE_TOKEN}"},
    )
    client.get("/health/ready")

    refused = client.post(
        "/v1/node-leases",
        json={"holder": "tester", "host_id": "mini-client", "model": "qwen4-35b-a3b"},
    )
    nodes = {n["host_id"]: n for n in client.get("/v1/nodes").json()["nodes"]}

    assert refused.status_code == 409
    assert nodes["mini-client"]["lease"] is None

    # Runner exits with EXIT_REFUSED and releases the lease when node switch enters error state.
    released_tokens: list[str] = []

    class _ErrorSwitchApi:
        def reserve(self, **kwargs: Any) -> Mapping[str, object]:
            return {
                "token": "tok-err",
                "host_id": "mini-client",
                "holder": "tester",
                "expires_at": "2026-12-09T19:00:00Z",
                "hard_expires_at": "2026-12-09T21:00:00Z",
                "ready": False,
                "state": "switching",
                "transition": {"stage": "warmup", "elapsed_s": 0.5},
            }

        def heartbeat(self, token: str) -> Mapping[str, object]:
            return {"ready": False, "state": "error", "transition": None}

        def release(self, token: str) -> None:
            released_tokens.append(token)

    code = run_leased(
        ["echo", "should-not-run"],
        _ErrorSwitchApi(),
        base_url="http://localhost:8080",
        holder="tester",
        host_id="mini-client",
        model="qwen4-35b-a3b",
        ceiling_s=600,
        switch_timeout_s=5.0,
        switch_poll_s=0.01,
        stderr=lambda _: None,
    )

    assert code == EXIT_REFUSED
    assert released_tokens == ["tok-err"]


def test_partial_usage_without_prompt_or_completion_tokens_does_not_crash_stream_or_complete(
    tmp_path: Path,
) -> None:
    server = FakeNodeClientServer(node_id="mini-client", omit_usage_keys=True)
    url = "http://mini-client.example:8081"
    client, _ = _make_gateway(
        tmp_path,
        {url: server},
        static_backend=_StaticFakeBackend(["gemma-4-e4b"], omit_usage_keys=True),
    )
    client.post(
        "/v1/nodes/announce",
        json={
            "contract_version": "1",
            "node_id": "mini-client",
            "base_url": url,
            "catalog_revision": "rev-0001",
            "reason": "startup",
        },
        headers={"Authorization": f"Bearer {NODE_TOKEN}"},
    )

    non_stream = client.post(
        "/v1/chat/completions",
        json={
            "model": "gemma-4-e4b",
            "messages": [{"role": "user", "content": "hi"}],
            "stream": False,
        },
    )
    streamed = client.post(
        "/v1/chat/completions",
        json={
            "model": "gemma-4-e4b",
            "messages": [{"role": "user", "content": "hi"}],
            "stream": True,
        },
    )

    assert non_stream.status_code == 200
    assert non_stream.json()["usage"] == {
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "total_tokens": 0,
    }
    assert streamed.status_code == 200
    assert "data: [DONE]" in streamed.text


def test_tui_lists_client_backend_type_with_default_port() -> None:
    assert "client" in _KNOWN_BACKEND_TYPES
    assert _DEFAULT_BASE_URLS["client"] == "http://localhost:8081"


def _announce(client: TestClient, node_id: str, url: str) -> None:
    response = client.post(
        "/v1/nodes/announce",
        json={
            "contract_version": "1",
            "node_id": node_id,
            "base_url": url,
            "catalog_revision": "rev-0001",
            "reason": "startup",
        },
        headers={"Authorization": f"Bearer {NODE_TOKEN}"},
    )

    assert response.status_code == 202


def _chat(model: str = "qwen4", *, stream: bool = False) -> dict[str, object]:
    return {"model": model, "messages": [{"role": "user", "content": "Answer"}], "stream": stream}


def test_cold_alias_and_canonical_requests_share_switch_and_dispatch(tmp_path: Path) -> None:
    node = FakeNodeClientServer(switch_polls_until_ready=5)
    url = "http://node-a.example:8081"
    client, _ = _make_gateway(tmp_path, {url: node}, dispatch_poll_interval=0.01)

    with client, ThreadPoolExecutor(max_workers=2) as pool:
        _announce(client, node.node_id, url)
        plain = pool.submit(client.post, "/v1/chat/completions", json=_chat())
        streamed = pool.submit(
            client.post, "/v1/chat/completions", json=_chat("qwen4-35b-a3b", stream=True)
        )

        response = plain.result(timeout=5)
        stream = streamed.result(timeout=5)

        assert response.status_code == stream.status_code == 200
        assert response.json()["choices"][0]["message"]["content"] == "hello from client"
        assert response.json()["model"] == "qwen4"
        assert stream.headers["content-type"].startswith("text/event-stream")
        assert "hello from client" in stream.text and "data: [DONE]" in stream.text
        assert len(node.switch_calls) == 1
        assert node.switch_calls[0]["engine"] == "splash"
        assert [chat["model"] for chat in node.chat_calls] == ["qwen4-35b-a3b"] * 3


def test_a_lease_during_an_automatic_switch_is_refused_as_switching_and_waitable(
    tmp_path: Path,
) -> None:
    node = FakeNodeClientServer(switch_polls_until_ready=10_000)
    node.drain_timeout_s = node.cold_warmup_timeout_s = 2
    url = "http://node-a.example:8081"
    client, _ = _make_gateway(tmp_path, {url: node}, dispatch_poll_interval=0.01)

    with client, ThreadPoolExecutor(max_workers=1) as pool:
        _announce(client, node.node_id, url)
        pool.submit(client.post, "/v1/chat/completions", json=_chat())
        deadline = time.monotonic() + 3
        refusal = None
        while time.monotonic() < deadline:
            attempt = client.post(
                "/v1/node-leases", json={"holder": "ada", "host_id": node.node_id}
            )
            if attempt.status_code == 409 and attempt.json()["error"].get("reason") == "switching":
                refusal = attempt.json()["error"]
                break
            time.sleep(0.02)

        assert refusal is not None
        assert refusal["waitable"] is True


# Issue #202: the node program keeps a holder until its default model serves again, and after a
# lease that ended without a release, until that holder's ttl runs out. A model lease in that
# window is free on the gateway but refused by the node, and --wait must keep waiting through it.
@pytest.mark.parametrize(
    ("node_holder", "node_state", "reason"),
    [
        ("earlier-tester", "releasing", "held"),
        (None, "switching", "switching"),
    ],
    ids=["reverting-for-an-earlier-holder", "starting-its-default-model"],
)
def test_a_node_that_is_not_free_yet_refuses_a_model_lease_as_worth_waiting_for(
    tmp_path: Path, node_holder: str | None, node_state: str, reason: str
) -> None:
    servers = _client_nodes("node-a", "node-b")
    borrowed = servers["http://node-b.example:8081"]
    client, _ = _make_gateway(tmp_path, servers)

    with client:
        _announce_all(client, servers)
        client.get("/health/ready")
        borrowed.holder = node_holder
        borrowed.state = node_state
        borrowed.ready = False

        refused = client.post(
            "/v1/node-leases",
            json={"holder": "tester", "host_id": "node-b", "model": "qwen4-35b-a3b"},
        )

        nodes = {n["host_id"]: n for n in client.get("/v1/nodes").json()["nodes"]}

    assert refused.status_code == 409
    assert refused.json()["error"]["reason"] == reason
    assert refused.json()["error"]["waitable"] is True
    assert nodes["node-b"]["lease"] is None
    assert borrowed.holder == node_holder


def test_a_node_switch_refusal_that_cannot_clear_is_not_worth_waiting_for(tmp_path: Path) -> None:
    servers = _client_nodes("node-a", "node-b")
    servers["http://node-b.example:8081"].switch_error = (
        412,
        "weights_missing",
        "weights for 'qwen4-35b-a3b' are not present",
    )
    client, _ = _make_gateway(tmp_path, servers)

    with client:
        _announce_all(client, servers)
        client.get("/health/ready")

        refused = client.post(
            "/v1/node-leases",
            json={"holder": "tester", "host_id": "node-b", "model": "qwen4-35b-a3b"},
        )

    assert refused.status_code == 409
    assert "weights_missing" in refused.json()["error"]["message"]
    assert "waitable" not in refused.json()["error"]


def test_the_wrapper_waits_while_the_node_still_holds_an_earlier_model_lease(
    tmp_path: Path,
) -> None:
    servers = _client_nodes("node-a", "node-b")
    borrowed = servers["http://node-b.example:8081"]
    client, _ = _make_gateway(tmp_path, servers)
    logs: list[str] = []
    seen_by_command: dict[str, Any] = {}

    def node_lets_go_between_attempts(seconds: float) -> None:
        # The node finishes its revert for the earlier holder and serves its default model again.
        if borrowed.holder == "earlier-tester":
            borrowed.holder = None
            borrowed.state = "ready"
            borrowed.ready = True
            borrowed.active_engine = borrowed.default_engine
            borrowed.active_model = borrowed.default_model

    with client:
        _announce_all(client, servers)
        client.get("/health/ready")
        # An earlier model lease was released: the gateway lease is gone, while the node keeps
        # that holder as it reverts to its default model.
        borrowed.holder = "earlier-tester"
        borrowed.state = "releasing"
        borrowed.ready = False
        api = OrchestratorLeaseApi("http://testserver", None, transport=_through(client))

        class _Command:
            def __init__(self, command: list[str], env: dict[str, str]) -> None:
                seen_by_command.update(
                    holder=borrowed.holder,
                    active_model=borrowed.active_model,
                    node_id=env["LLM_HOME_LAB_NODE_ID"],
                )

            def wait(self, timeout: float | None = None) -> int:
                return 0

            def terminate(self) -> None:
                pass

        exit_code = run_leased(
            ["opencode", "run"],
            api,
            base_url="http://testserver",
            holder="tester",
            host_id="node-b",
            model="qwen4-35b-a3b",
            ceiling_s=600,
            wait_s=60.0,
            switch_timeout_s=10.0,
            switch_poll_s=0.01,
            sleep=node_lets_go_between_attempts,
            popen=_Command,  # type: ignore[arg-type]
            stderr=logs.append,
        )

    assert exit_code == 0
    assert any("waiting (held)" in line for line in logs)
    assert seen_by_command == {
        "holder": "tester",
        "active_model": "qwen4-35b-a3b",
        "node_id": "node-b",
    }


def test_cold_request_waits_for_drain_and_load_budget_before_503(tmp_path: Path) -> None:
    node = FakeNodeClientServer(switch_polls_until_ready=10_000)
    node.drain_timeout_s = node.cold_warmup_timeout_s = 1
    url = "http://node-a.example:8081"
    client, _ = _make_gateway(tmp_path, {url: node}, dispatch_poll_interval=0.01)

    with client:
        _announce(client, node.node_id, url)
        started = time.monotonic()

        response = client.post("/v1/chat/completions", json=_chat(stream=True))
        elapsed = time.monotonic() - started

        assert response.status_code == 503
        assert response.json()["error"]["code"] == "model_loading"
        assert int(response.headers["retry-after"]) > 0
        assert 1.9 <= elapsed < 4
        assert len(node.switch_calls) == 1
        assert not node.chat_calls
        assert client.app.state.scheduling_queue.depth() == 0  # type: ignore[attr-defined]


def test_automatic_switch_respects_dwell_and_releases_after_idle(tmp_path: Path) -> None:
    node = FakeNodeClientServer()
    url = "http://node-a.example:8081"
    client, _ = _make_gateway(
        tmp_path,
        {url: node},
        min_model_dwell_s=0.3,
        model_idle_timeout_s=0.01,
        dispatch_poll_interval=0.01,
    )

    with client:
        _announce(client, node.node_id, url)
        response = client.post("/v1/chat/completions", json=_chat())

        assert response.status_code == 200
        assert node.active_model == "qwen4-35b-a3b"
        assert not node.release_calls

        default = client.post("/v1/chat/completions", json=_chat("gemma-4-e4b"))

        assert default.status_code == 200
        assert node.active_model == "gemma-4-e4b"
        assert node.holder is None
        assert len(node.switch_calls) == len(node.release_calls) == 1


def test_automatic_switch_skips_a_test_lease(tmp_path: Path) -> None:
    leased = FakeNodeClientServer(node_id="node-a")
    free = FakeNodeClientServer(node_id="node-b")
    servers = {f"http://{node.node_id}.example:8081": node for node in (leased, free)}
    client, _ = _make_gateway(tmp_path, servers, dispatch_poll_interval=0.01)

    with client:
        for url, node in servers.items():
            _announce(client, node.node_id, url)
        lease = client.post("/v1/node-leases", json={"host_id": "node-a", "holder": "test"})
        lease_token = lease.json()["token"]

        response = client.post("/v1/chat/completions", json=_chat())
        mismatch = client.post(f"/lease/{lease_token}/v1/chat/completions", json=_chat())
        pinned = client.post(f"/lease/{lease_token}/v1/chat/completions", json=_chat("gemma-4-e4b"))

        assert response.status_code == 200
        assert response.headers["x-backend-id"] == "node-b"
        assert mismatch.status_code == 400
        assert pinned.status_code == 200
        assert pinned.headers["x-backend-id"] == "node-a"
        assert leased.active_model == "gemma-4-e4b"
        assert [call["holder"] for call in leased.switch_calls] == ["test"]


def test_default_model_floor_queues_cold_request_without_switching(tmp_path: Path) -> None:
    node = FakeNodeClientServer()
    node.drain_timeout_s = node.cold_warmup_timeout_s = 1
    url = "http://node-a.example:8081"
    client, _ = _make_gateway(
        tmp_path, {url: node}, min_default_model_nodes=1, dispatch_poll_interval=0.01
    )

    with client:
        _announce(client, node.node_id, url)

        response = client.post("/v1/chat/completions", json=_chat())

        assert response.status_code == 503
        assert response.json()["error"]["code"] == "model_loading"
        assert not node.switch_calls
        assert node.active_model == "gemma-4-e4b"


def test_plain_chat_rejection_skips_node_and_tries_another(tmp_path: Path) -> None:
    bad = FakeNodeClientServer(node_id="node-a")
    bad.reject_plain_chat = True
    good = FakeNodeClientServer(node_id="node-b")
    servers = {f"http://{node.node_id}.example:8081": node for node in (bad, good)}
    client, _ = _make_gateway(tmp_path, servers, dispatch_poll_interval=0.01)

    with client:
        for url, node in servers.items():
            _announce(client, node.node_id, url)

        response = client.post("/v1/chat/completions", json=_chat())

        assert response.status_code == 200
        assert response.headers["x-backend-id"] == "node-b"
        assert bad.active_model == "gemma-4-e4b"
        assert len(bad.chat_calls) == 1
        assert bad.chat_calls[0]["messages"] == [{"role": "user", "content": "Hello"}]
        assert len(bad.release_calls) == 1


def test_idle_node_can_switch_to_another_model_after_dwell(tmp_path: Path) -> None:
    # Issue #243: the gateway counts dwell from the node's model change, so a slow first
    # chat reply must not shorten the measured interval.
    dwell_s = 0.25
    node = FakeNodeClientServer()
    node.extra_models = [
        {
            **node._capabilities_payload()["engines"][0]["models"][0],
            "id": "second-llama",
            "presence": "cold",
            "aliases": [],
        }
    ]
    url = "http://node-a.example:8081"
    client, _ = _make_gateway(
        tmp_path,
        {url: node},
        min_model_dwell_s=dwell_s,
        model_idle_timeout_s=60,
        dispatch_poll_interval=0.01,
    )

    with client:
        _announce(client, node.node_id, url)

        first = client.post("/v1/chat/completions", json=_chat())
        second = client.post("/v1/chat/completions", json=_chat("second-llama"))

        assert first.status_code == second.status_code == 200
        assert len(node.model_changed_at) == 2
        assert node.model_changed_at[1] - node.model_changed_at[0] >= dwell_s
        assert node.active_model == "second-llama"
        assert not node.release_calls
        assert [(call["engine"], call["model"]) for call in node.switch_calls] == [
            ("splash", "qwen4-35b-a3b"),
            ("llama-cpp", "second-llama"),
        ]
        assert node.switch_calls[0]["holder"] == node.switch_calls[1]["holder"]


def _in_flight_by_row(client: TestClient) -> dict[str, int]:
    models = client.get("/v1/nodes").json()["nodes"][0]["models"]
    return {model["id"]: model["in_flight"] for model in models}


def _qwen_row(client: TestClient) -> dict[str, Any]:
    models = client.get("/v1/nodes").json()["nodes"][0]["models"]
    return next(model for model in models if model["id"] == "qwen4-35b-a3b")


def test_a_chat_that_names_a_model_by_its_alias_counts_on_that_models_row(tmp_path: Path) -> None:
    # Issue #225: a chat sent by alias shows on the model's row while it runs, and in the row's
    # throughput once it has finished.
    node = _hot_qwen_node("node-a", hold_user_chats=True)
    url = "http://node-a.example:8081"
    client, _ = _make_gateway(tmp_path, {url: node}, dispatch_poll_interval=0.01)

    with client, ThreadPoolExecutor(max_workers=1) as pool:
        _announce(client, node.node_id, url)
        chat = pool.submit(client.post, "/v1/chat/completions", json=_chat("qwen4"))
        try:
            _wait_until(lambda: len(node.user_chats_started) == 1)

            running = _qwen_row(client)
        finally:
            node.release_chats.set()
        response = chat.result(timeout=8)

        finished = _qwen_row(client)

    assert response.status_code == 200
    assert running["in_flight"] == 1
    assert finished["in_flight"] == 0
    assert finished["throughput"]["tasks_per_hour"] > 0
    assert finished["throughput"]["tasks_per_hour_per_slot"] > 0


def _llama_model(node: FakeNodeClientServer, model_id: str, alias: str) -> dict[str, Any]:
    gemma = node._capabilities_payload()["engines"][0]["models"][0]
    return {**gemma, "id": model_id, "presence": "cold", "aliases": [alias]}


def _rows_while_one_chat_runs(
    tmp_path: Path, node: FakeNodeClientServer, model: str
) -> dict[str, int]:
    url = "http://node-a.example:8081"
    client, _ = _make_gateway(tmp_path, {url: node}, dispatch_poll_interval=0.01)
    with client, ThreadPoolExecutor(max_workers=1) as pool:
        _announce(client, node.node_id, url)
        chat = pool.submit(client.post, "/v1/chat/completions", json=_chat(model))
        try:
            _wait_until(lambda: len(node.user_chats_started) == 1)
            rows = _in_flight_by_row(client)
        finally:
            node.release_chats.set()
        chat.result(timeout=8)
    return rows


def test_a_name_that_is_one_models_id_and_anothers_alias_counts_on_the_id(tmp_path: Path) -> None:
    # Issue #225: an alias that is also another catalog model's id stays with that model.
    node = FakeNodeClientServer(hold_user_chats=True)
    node.extra_models = [_llama_model(node, "gemma-4-e4b-it-Q8_0", alias="gemma-4-e4b")]

    rows = _rows_while_one_chat_runs(tmp_path, node, "gemma-4-e4b")

    assert rows["gemma-4-e4b"] == 1
    assert rows["gemma-4-e4b-it-Q8_0"] == 0


def test_an_alias_two_models_share_counts_on_the_loaded_one_only(tmp_path: Path) -> None:
    # Issue #225's fix: a chat by an alias two catalog models share runs on the loaded one, so
    # only that model's row counts it.
    node = _hot_qwen_node("node-a", hold_user_chats=True)
    node.extra_models = [_llama_model(node, "Qwen4-35B-A3B-UD-Q4_K_M", alias="qwen4")]

    rows = _rows_while_one_chat_runs(tmp_path, node, "qwen4")

    assert rows["qwen4-35b-a3b"] == 1
    assert rows["Qwen4-35B-A3B-UD-Q4_K_M"] == 0


def _client_nodes(*names: str, **node_options: Any) -> dict[str, FakeNodeClientServer]:
    nodes = [FakeNodeClientServer(node_id=name, **node_options) for name in names]
    return {f"http://{node.node_id}.example:8081": node for node in nodes}


def _announce_all(client: TestClient, servers: Mapping[str, FakeNodeClientServer]) -> None:
    for url, node in servers.items():
        _announce(client, node.node_id, url)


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


def _wait_until(predicate: Callable[[], bool], timeout: float = 8.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.02)
    raise AssertionError("timed out waiting for condition")


def _release_chats(nodes: list[FakeNodeClientServer], futures: list[Future[Any]]) -> list[Any]:
    for node in nodes:
        node.release_chats.set()
    return [future.result(timeout=8) for future in futures]


def test_saturated_one_slot_model_spreads_across_idle_nodes(tmp_path: Path) -> None:
    servers = _client_nodes("node-a", "node-b", "node-c", hold_user_chats=True)
    nodes = list(servers.values())
    client, _ = _make_gateway(
        tmp_path,
        servers,
        dispatch_poll_interval=0.01,
        min_model_dwell_s=0,
    )

    with client, ThreadPoolExecutor(max_workers=3) as pool:
        _announce_all(client, servers)
        futures = [pool.submit(client.post, "/v1/chat/completions", json=_chat()) for _ in range(3)]
        try:
            _wait_until(
                lambda: (
                    all(node.active_model == "qwen4-35b-a3b" for node in nodes)
                    and sum(len(node.user_chats_started) for node in nodes) == 3
                )
            )

            responses = _release_chats(nodes, futures)
        finally:
            for node in nodes:
                node.release_chats.set()

    assert [response.status_code for response in responses] == [200, 200, 200]
    assert {response.headers["x-backend-id"] for response in responses} == {
        "node-a",
        "node-b",
        "node-c",
    }


def test_one_request_switches_a_single_node(tmp_path: Path) -> None:
    servers = _client_nodes("node-a", "node-b", "node-c")
    client, _ = _make_gateway(tmp_path, servers, dispatch_poll_interval=0.01, min_model_dwell_s=0)

    with client:
        _announce_all(client, servers)

        response = client.post("/v1/chat/completions", json=_chat())

        assert response.status_code == 200
        switched = [node for node in servers.values() if node.switch_calls]
        assert len(switched) == 1
        assert switched[0].node_id == response.headers["x-backend-id"]
        assert all(
            node.active_model == "gemma-4-e4b" for node in servers.values() if not node.switch_calls
        )


def test_an_offline_lm_studio_without_a_model_list_does_not_block_a_switch(
    tmp_path: Path,
) -> None:
    """Bug fix: a closed LM Studio, registered the way LMSTUDIO_BASE_URL registers it, kept every
    on-demand request waiting for it until a 503 instead of switching an idle node."""

    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("[Errno 61] Connection refused", request=request)

    lmstudio_url = "http://localhost:1234"
    servers = _client_nodes("node-a", "node-b")
    for node in servers.values():
        # A switch that never starts then fails in seconds, not after the default budget.
        node.drain_timeout_s = node.cold_warmup_timeout_s = 2
    client, registry = _make_gateway(
        tmp_path,
        servers,
        lmstudio_transport=httpx.MockTransport(refuse),
        health_monitor=HealthMonitor(failure_threshold=1),
        health_poll_interval=0.05,
        external_load_probe=inert_external_load_probe(),
        dispatch_poll_interval=0.01,
        dispatch_wait_timeout=2,
        min_model_dwell_s=0,
    )
    with client:
        _announce_all(client, servers)
        registry.register(
            lmstudio_url,
            HostCapabilities(backend_type="lmstudio", context_window=131072, base_url=lmstudio_url),
            HostCapacity(max_concurrent_requests=1),
            at=datetime.now(UTC),
        )
        health = client.app.state.health_monitor
        _wait_until(lambda: not health.is_healthy(lmstudio_url, datetime.now(UTC)))

        response = client.post("/v1/chat/completions", json=_chat())

        assert response.status_code == 200
        switched = [node.node_id for node in servers.values() if node.switch_calls]
        assert switched == [response.headers["x-backend-id"]]


def _recording_factory(
    servers: Mapping[str, FakeNodeClientServer], built: list[NodeClientBackend]
) -> Callable[[HostCapabilities], NodeClientBackend]:
    def build(caps: HostCapabilities) -> NodeClientBackend:
        backend = NodeClientBackend(
            base_url=caps.base_url,
            timeout=10.0,
            bearer_token=NODE_TOKEN,
            transport=servers[caps.base_url].transport(),
        )
        built.append(backend)
        return backend

    return build


# Issue #179: a model switch changes the node's context window, and the gateway keeps the
# backend it built for the node, with its open connections, instead of building another.
def test_a_model_switch_keeps_the_nodes_backend(tmp_path: Path) -> None:
    servers = _client_nodes("node-a")
    built: list[NodeClientBackend] = []
    client, registry = _make_gateway(
        tmp_path,
        servers,
        client_backend_factory=_recording_factory(servers, built),
        dispatch_poll_interval=0.01,
        min_model_dwell_s=0,
    )

    with client:
        _announce_all(client, servers)
        window_before = registry.get("node-a").capabilities.context_window
        backend_before = built[-1]

        response = client.post("/v1/chat/completions", json=_chat())

        switched_to = servers["http://node-a.example:8081"].active_model
        window_after = registry.get("node-a").capabilities.context_window

    assert response.status_code == 200
    assert switched_to == "qwen4-35b-a3b"
    assert (window_before, window_after) == (1048576, 131072)
    assert built[-1] is backend_before


# Issue #179: removing a node closes the HTTP client of its backend.
def test_removing_a_node_closes_its_backend(tmp_path: Path) -> None:
    servers = _client_nodes("node-a")
    built: list[NodeClientBackend] = []
    client, _ = _make_gateway(
        tmp_path, servers, client_backend_factory=_recording_factory(servers, built)
    )

    with client:
        _announce_all(client, servers)
        answered = client.post("/v1/chat/completions", json=_chat("gemma-4-e4b"))

        removed = client.delete("/v1/nodes/node-a")

    assert answered.status_code == 200
    assert removed.status_code == 200
    assert built[-1]._client.is_closed is True


# Issue #179: closing a client also closes its in-flight connections, so a node removed while
# a chat runs on it keeps its backend open until that chat has ended.
def test_a_node_removed_during_a_chat_closes_its_backend_after_the_chat(tmp_path: Path) -> None:
    servers = _client_nodes("node-a", hold_user_chats=True)
    node = servers["http://node-a.example:8081"]
    built: list[NodeClientBackend] = []
    client, _ = _make_gateway(
        tmp_path, servers, client_backend_factory=_recording_factory(servers, built)
    )

    with client, ThreadPoolExecutor(max_workers=1) as pool:
        _announce_all(client, servers)
        running = pool.submit(client.post, "/v1/chat/completions", json=_chat("gemma-4-e4b"))
        try:
            _wait_until(lambda: bool(node.user_chats_started))

            removed = client.delete("/v1/nodes/node-a")

            listed = client.get("/v1/nodes")
            closed_during_chat = built[-1]._client.is_closed
        finally:
            node.release_chats.set()
        answered = running.result(timeout=8)

    assert (removed.status_code, listed.status_code) == (200, 200)
    assert closed_during_chat is False
    assert answered.status_code == 200
    assert built[-1]._client.is_closed is True


def test_scale_out_stops_at_the_configured_maximum(tmp_path: Path) -> None:
    servers = _client_nodes("node-a", "node-b", "node-c", hold_user_chats=True)
    nodes = list(servers.values())
    client, _ = _make_gateway(
        tmp_path,
        servers,
        dispatch_poll_interval=0.01,
        min_model_dwell_s=0,
        max_nodes_per_model=2,
    )

    with client, ThreadPoolExecutor(max_workers=3) as pool:
        _announce_all(client, servers)
        futures = [pool.submit(client.post, "/v1/chat/completions", json=_chat()) for _ in range(3)]
        try:
            _wait_until(lambda: sum(len(node.switch_calls) for node in nodes) == 2)
            time.sleep(0.4)

            assert sum(len(node.switch_calls) for node in nodes) == 2
            assert nodes[2].switch_calls == []
            assert nodes[2].active_model == "gemma-4-e4b"

            responses = _release_chats(nodes, futures)
        finally:
            for node in nodes:
                node.release_chats.set()

    assert [response.status_code for response in responses] == [200, 200, 200]
    assert {response.headers["x-backend-id"] for response in responses} <= {"node-a", "node-b"}
    assert nodes[2].switch_calls == []


def test_scale_out_never_uses_a_leased_node(tmp_path: Path) -> None:
    servers = _client_nodes("node-a", "node-b", "node-c", hold_user_chats=True)
    nodes = list(servers.values())
    client, _ = _make_gateway(tmp_path, servers, dispatch_poll_interval=0.01, min_model_dwell_s=0)

    with client, ThreadPoolExecutor(max_workers=3) as pool:
        _announce_all(client, servers)
        lease = client.post("/v1/node-leases", json={"host_id": "node-c", "holder": "test"})

        assert lease.status_code == 201
        futures = [pool.submit(client.post, "/v1/chat/completions", json=_chat()) for _ in range(3)]
        try:
            _wait_until(
                lambda: sum(node.active_model == "qwen4-35b-a3b" for node in nodes[:2]) == 2
            )
            time.sleep(0.4)

            assert nodes[2].active_model == "gemma-4-e4b"
            assert all(call["model"] != "qwen4-35b-a3b" for call in nodes[2].switch_calls)

            responses = _release_chats(nodes, futures)
        finally:
            for node in nodes:
                node.release_chats.set()

    assert [response.status_code for response in responses] == [200, 200, 200]
    assert all(response.headers["x-backend-id"] != "node-c" for response in responses)


def test_default_model_floor_wins_over_scale_out(tmp_path: Path) -> None:
    servers = _client_nodes("node-a", "node-b", "node-c", hold_user_chats=True)
    nodes = list(servers.values())
    client, _ = _make_gateway(
        tmp_path,
        servers,
        dispatch_poll_interval=0.01,
        min_model_dwell_s=0,
        min_default_model_nodes=2,
    )

    with client, ThreadPoolExecutor(max_workers=3) as pool:
        _announce_all(client, servers)
        futures = [pool.submit(client.post, "/v1/chat/completions", json=_chat()) for _ in range(3)]
        try:
            _wait_until(lambda: sum(len(node.switch_calls) for node in nodes) == 1)
            time.sleep(0.4)

            assert sum(len(node.switch_calls) for node in nodes) == 1
            assert sum(node.active_model == "gemma-4-e4b" for node in nodes) == 2

            responses = _release_chats(nodes, futures)
        finally:
            for node in nodes:
                node.release_chats.set()

    assert [response.status_code for response in responses] == [200, 200, 200]


def test_wide_model_does_not_scale_out_while_slots_remain(tmp_path: Path) -> None:
    gemma = FakeNodeClientServer(node_id="node-gemma", hold_user_chats=True)
    other = FakeNodeClientServer(
        node_id="node-other",
        default_engine="splash",
        default_model="qwen4-35b-a3b",
        hold_user_chats=True,
    )
    servers = {
        "http://node-gemma.example:8081": gemma,
        "http://node-other.example:8081": other,
    }
    client, _ = _make_gateway(tmp_path, servers, dispatch_poll_interval=0.01, min_model_dwell_s=0)

    with client, ThreadPoolExecutor(max_workers=3) as pool:
        _announce_all(client, servers)
        futures = [
            pool.submit(client.post, "/v1/chat/completions", json=_chat("gemma-4-e4b"))
            for _ in range(3)
        ]
        try:
            _wait_until(lambda: len(gemma.user_chats_started) == 3)
            time.sleep(0.4)

            assert other.switch_calls == []
            assert other.active_model == "qwen4-35b-a3b"
            assert gemma.user_chats_started == ["gemma-4-e4b"] * 3

            responses = _release_chats([gemma, other], futures)
        finally:
            gemma.release_chats.set()
            other.release_chats.set()

    assert [response.status_code for response in responses] == [200, 200, 200]
    assert {response.headers["x-backend-id"] for response in responses} == {"node-gemma"}


def test_two_slots_hold_two_requests_on_one_node(tmp_path: Path) -> None:
    servers = _client_nodes("node-a", "node-b", hold_user_chats=True, splash_parallel=2)
    nodes = list(servers.values())
    client, _ = _make_gateway(tmp_path, servers, dispatch_poll_interval=0.01, min_model_dwell_s=0)

    with client, ThreadPoolExecutor(max_workers=2) as pool:
        _announce_all(client, servers)
        futures = [pool.submit(client.post, "/v1/chat/completions", json=_chat()) for _ in range(2)]
        try:
            _wait_until(lambda: sum(len(node.user_chats_started) for node in nodes) == 2)
            time.sleep(0.4)

            assert sum(len(node.switch_calls) for node in nodes) == 1
            assert sorted(len(node.user_chats_started) for node in nodes) == [0, 2]

            responses = _release_chats(nodes, futures)
        finally:
            for node in nodes:
                node.release_chats.set()

    assert [response.status_code for response in responses] == [200, 200]


def test_scale_out_starts_when_the_queue_exceeds_incoming_slots(tmp_path: Path) -> None:
    servers = _client_nodes("node-a", "node-b", "node-c", hold_user_chats=True)
    servers["http://node-b.example:8081"].switch_polls_until_ready = 10_000
    nodes = list(servers.values())
    client, _ = _make_gateway(
        tmp_path,
        servers,
        dispatch_poll_interval=0.01,
        min_model_dwell_s=0,
    )

    with client, ThreadPoolExecutor(max_workers=3) as pool:
        _announce_all(client, servers)
        futures = [pool.submit(client.post, "/v1/chat/completions", json=_chat()) for _ in range(3)]
        try:
            _wait_until(lambda: len(nodes[2].switch_calls) == 1, timeout=4)

            assert len(nodes[0].switch_calls) == 1
            assert len(nodes[1].switch_calls) == 1
            assert nodes[1].active_model != "qwen4-35b-a3b"

            responses = _release_chats(nodes, futures)
        finally:
            for node in nodes:
                node.release_chats.set()

    assert [response.status_code for response in responses] == [200, 200, 200]


def test_one_waiting_request_does_not_pull_more_nodes_while_a_switch_is_in_progress(
    tmp_path: Path,
) -> None:
    servers = _client_nodes("node-a", "node-b", "node-c", "node-d", "node-e", hold_user_chats=True)
    servers["http://node-b.example:8081"].switch_polls_until_ready = 10_000
    nodes = list(servers.values())
    client, _ = _make_gateway(
        tmp_path,
        servers,
        dispatch_poll_interval=0.01,
        min_model_dwell_s=0,
    )

    with client, ThreadPoolExecutor(max_workers=2) as pool:
        _announce_all(client, servers)
        futures = [pool.submit(client.post, "/v1/chat/completions", json=_chat()) for _ in range(2)]
        try:
            _wait_until(lambda: len(nodes[1].switch_calls) == 1, timeout=4)
            time.sleep(0.5)

            assert [len(node.switch_calls) for node in nodes] == [1, 1, 0, 0, 0]

            responses = _release_chats(nodes, futures)
        finally:
            for node in nodes:
                node.release_chats.set()

    assert [response.status_code for response in responses] == [200, 200]


def test_three_waiting_requests_switch_exactly_three_nodes(tmp_path: Path) -> None:
    servers = _client_nodes("node-a", "node-b", "node-c", "node-d", "node-e", hold_user_chats=True)
    nodes = list(servers.values())
    client, _ = _make_gateway(
        tmp_path,
        servers,
        dispatch_poll_interval=0.01,
        min_model_dwell_s=0,
    )

    with client, ThreadPoolExecutor(max_workers=3) as pool:
        _announce_all(client, servers)
        futures = [pool.submit(client.post, "/v1/chat/completions", json=_chat()) for _ in range(3)]
        try:
            _wait_until(lambda: sum(len(node.user_chats_started) for node in nodes) == 3)
            time.sleep(0.5)

            assert sum(len(node.switch_calls) for node in nodes) == 3

            responses = _release_chats(nodes, futures)
        finally:
            for node in nodes:
                node.release_chats.set()

    assert [response.status_code for response in responses] == [200, 200, 200]


def test_scale_out_does_not_move_a_node_serving_another_model(tmp_path: Path) -> None:
    servers = _client_nodes("node-a", "node-b", "node-c", hold_user_chats=True)
    for node in servers.values():
        node.extra_models = [
            {
                "id": "second-llama",
                "presence": "cold",
                "weights_present": True,
                "aliases": [],
                "context_window": 8192,
                "parallel": 1,
                "tool_calling": False,
                "estimated_ram_gb": 4.0,
                "ram_measured": False,
            }
        ]
    nodes = list(servers.values())
    client, _ = _make_gateway(tmp_path, servers, dispatch_poll_interval=0.01, min_model_dwell_s=0)

    with client, ThreadPoolExecutor(max_workers=3) as pool:
        _announce_all(client, servers)
        busy = pool.submit(client.post, "/v1/chat/completions", json=_chat("second-llama"))
        try:
            _wait_until(
                lambda: (
                    nodes[0].active_model == "second-llama"
                    and len(nodes[0].user_chats_started) == 1
                )
            )
            futures = [
                pool.submit(client.post, "/v1/chat/completions", json=_chat()) for _ in range(2)
            ]
            _wait_until(
                lambda: (
                    nodes[1].active_model == "qwen4-35b-a3b"
                    and nodes[2].active_model == "qwen4-35b-a3b"
                )
            )
            time.sleep(0.3)

            assert nodes[0].active_model == "second-llama"
            assert all(call["model"] != "qwen4-35b-a3b" for call in nodes[0].switch_calls)

            responses = _release_chats(nodes, [busy, *futures])
        finally:
            for node in nodes:
                node.release_chats.set()

    assert [response.status_code for response in responses] == [200, 200, 200]
    assert responses[0].headers["x-backend-id"] == "node-a"


def test_scaled_out_nodes_return_to_their_defaults_when_idle(tmp_path: Path) -> None:
    servers = _client_nodes("node-a", "node-b", "node-c", hold_user_chats=True)
    nodes = list(servers.values())
    client, _ = _make_gateway(
        tmp_path,
        servers,
        dispatch_poll_interval=0.01,
        min_model_dwell_s=0.15,
        model_idle_timeout_s=0.05,
    )

    with client, ThreadPoolExecutor(max_workers=3) as pool:
        _announce_all(client, servers)
        futures = [pool.submit(client.post, "/v1/chat/completions", json=_chat()) for _ in range(3)]
        try:
            _wait_until(lambda: all(node.active_model == "qwen4-35b-a3b" for node in nodes))

            responses = _release_chats(nodes, futures)
        finally:
            for node in nodes:
                node.release_chats.set()

        assert [response.status_code for response in responses] == [200, 200, 200]

        _wait_until(
            lambda: all(
                node.active_model == "gemma-4-e4b" and node.holder is None for node in nodes
            )
        )

    assert all(node.release_calls for node in nodes)


def _hot_qwen_node(node_id: str, **options: Any) -> FakeNodeClientServer:
    return FakeNodeClientServer(
        node_id=node_id,
        active_engine="splash",
        active_model="qwen4-35b-a3b",
        **options,
    )


def _user_prompts(node: FakeNodeClientServer) -> list[str]:
    prompts: list[str] = []
    for call in node.chat_calls:
        messages = call.get("messages")
        if not isinstance(messages, list):
            continue
        for message in messages:
            if isinstance(message, dict) and message.get("content") == "Answer":
                prompts.append("Answer")
    return prompts


def test_streaming_context_overflow_is_returned_before_response_headers(
    tmp_path: Path, caplog: Any
) -> None:
    server = _hot_qwen_node("mini-1", chat_http_error=(400, _CONTEXT_OVERFLOW))
    url = "http://mini-1.example:8081"
    client, _ = _make_gateway(tmp_path, {url: server})

    with caplog.at_level("WARNING", logger="llm_home_lab.api"), client:
        _announce(client, server.node_id, url)

        response = client.post(
            "/v1/chat/completions",
            json=_chat("qwen4-35b-a3b", stream=True),
            headers={"X-Request-ID": "req-overflow"},
        )

    assert response.status_code == 400
    assert response.headers["content-type"].startswith("application/json")
    assert response.json()["error"] == _CONTEXT_OVERFLOW["error"]
    warnings = [
        record
        for record in caplog.records
        if record.name == "llm_home_lab.api" and record.levelname == "WARNING"
    ]
    assert len(warnings) == 1
    assert warnings[0].exc_info is None
    assert "request_id=req-overflow" in warnings[0].message
    assert "node=mini-1" in warnings[0].message
    assert "model=qwen4-35b-a3b" in warnings[0].message
    assert "backend_code=context_length_exceeded" in warnings[0].message
    assert "response already started" not in caplog.text
    assert "Traceback" not in caplog.text


def test_non_streaming_context_overflow_keeps_backend_status_and_code(
    tmp_path: Path, caplog: Any
) -> None:
    server = _hot_qwen_node("mini-1", chat_http_error=(400, _CONTEXT_OVERFLOW))
    url = "http://mini-1.example:8081"
    client, _ = _make_gateway(tmp_path, {url: server})

    with caplog.at_level("WARNING", logger="llm_home_lab.api"), client:
        _announce(client, server.node_id, url)

        response = client.post(
            "/v1/chat/completions",
            json=_chat("qwen4-35b-a3b"),
            headers={"X-Request-ID": "req-overflow"},
        )

    assert response.status_code == 400
    assert response.json()["error"] == _CONTEXT_OVERFLOW["error"]
    assert "response already started" not in caplog.text


def test_streaming_error_after_first_chunk_ends_with_sse_error_and_done(
    tmp_path: Path, caplog: Any
) -> None:
    server = _hot_qwen_node("mini-1", drop_chat_after_first_chunk=True)
    url = "http://mini-1.example:8081"
    client, _ = _make_gateway(tmp_path, {url: server})

    with caplog.at_level("DEBUG"), client:
        _announce(client, server.node_id, url)

        response = client.post(
            "/v1/chat/completions",
            json=_chat("qwen4-35b-a3b", stream=True),
        )

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    body = response.text
    error_at = body.index('"code": "backend_unavailable"')
    assert body.index("partial") < error_at < body.index("data: [DONE]")
    assert "response already started" not in caplog.text
    assert "Traceback" not in caplog.text


def test_streaming_backend_5xx_before_a_chunk_is_a_503_after_the_second_send(
    tmp_path: Path,
) -> None:
    server = _hot_qwen_node(
        "mini-1",
        chat_http_error=(
            500,
            {"error": {"message": "backend exploded", "type": "server_error", "code": "internal"}},
        ),
    )
    url = "http://mini-1.example:8081"
    gateway, _ = _make_gateway(tmp_path, {url: server})
    client = TestClient(gateway.app, raise_server_exceptions=False)

    with client:
        _announce(client, server.node_id, url)

        response = client.post(
            "/v1/chat/completions",
            json=_chat("qwen4-35b-a3b", stream=True),
        )

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "backend_unavailable"
    assert len(server.chat_calls) == 2


def test_context_overflow_is_not_sent_to_another_node(tmp_path: Path) -> None:
    bad = _hot_qwen_node("node-a", chat_http_error=(400, _CONTEXT_OVERFLOW))
    good = _hot_qwen_node("node-b")
    servers = {
        "http://node-a.example:8081": bad,
        "http://node-b.example:8081": good,
    }
    client, _ = _make_gateway(tmp_path, servers)

    with client:
        _announce_all(client, servers)

        streamed = client.post("/v1/chat/completions", json=_chat("qwen4-35b-a3b", stream=True))
        plain = client.post("/v1/chat/completions", json=_chat("qwen4-35b-a3b"))

    assert streamed.status_code == plain.status_code == 400
    assert streamed.json()["error"]["code"] == "context_length_exceeded"
    assert plain.json()["error"]["code"] == "context_length_exceeded"
    assert _user_prompts(bad) == ["Answer", "Answer"]
    assert _user_prompts(good) == []


def test_repeated_context_overflow_does_not_mark_the_node_unhealthy(tmp_path: Path) -> None:
    server = _hot_qwen_node("mini-1", chat_http_error=(400, _CONTEXT_OVERFLOW))
    url = "http://mini-1.example:8081"
    monitor = HealthMonitor(failure_threshold=1)
    client, _ = _make_gateway(tmp_path, {url: server}, health_monitor=monitor)

    with client:
        _announce(client, server.node_id, url)

        responses = [
            client.post("/v1/chat/completions", json=_chat("qwen4-35b-a3b", stream=stream))
            for stream in (False, True, False, True)
        ]

    assert [response.status_code for response in responses] == [400, 400, 400, 400]
    assert monitor.failure_count("mini-1") == 0
    assert monitor.is_healthy("mini-1", datetime.now(UTC))
    assert monitor.is_model_healthy("mini-1", "qwen4-35b-a3b", datetime.now(UTC))


def test_backend_5xx_still_marks_the_node_unhealthy(tmp_path: Path) -> None:
    server = _hot_qwen_node(
        "mini-1",
        chat_http_error=(
            500,
            {"error": {"message": "backend exploded", "type": "server_error", "code": "internal"}},
        ),
    )
    url = "http://mini-1.example:8081"
    monitor = HealthMonitor(failure_threshold=1)
    gateway, _ = _make_gateway(tmp_path, {url: server}, health_monitor=monitor)
    client = TestClient(gateway.app, raise_server_exceptions=False)

    with client:
        _announce(client, server.node_id, url)

        response = client.post("/v1/chat/completions", json=_chat("qwen4-35b-a3b"))

    assert response.status_code >= 500
    assert not monitor.is_healthy("mini-1", datetime.now(UTC))


def test_lost_reply_to_a_non_streaming_chat_is_502_after_the_chat_was_sent_twice(
    tmp_path: Path,
) -> None:
    node = _hot_qwen_node("mini-1", chat_transport_error=httpx.ReadError("reply lost after POST"))
    url = "http://mini-1.example:8081"
    gateway, _ = _make_gateway(tmp_path, {url: node})
    client = TestClient(gateway.app, raise_server_exceptions=False)

    with client:
        _announce(client, node.node_id, url)

        response = client.post("/v1/chat/completions", json=_chat("qwen4-35b-a3b"))

    assert response.status_code == 502
    assert response.json()["error"]["code"] == "backend_delivery_uncertain"
    assert len(node.chat_calls) == 2


def test_lease_heartbeat_reports_authentication_refused_when_the_node_refuses_the_token(
    tmp_path: Path,
) -> None:
    node = FakeNodeClientServer(node_id="node-a")
    spare = FakeNodeClientServer(node_id="node-b")
    servers = {f"http://{n.node_id}.example:8081": n for n in (node, spare)}
    gateway, _ = _make_gateway(tmp_path, servers)
    client = TestClient(gateway.app, raise_server_exceptions=False)

    with client:
        _announce_all(client, servers)
        lease = client.post("/v1/node-leases", json={"host_id": "node-a", "holder": "test"})
        token = lease.json()["token"]
        node.token = "rotated-after-registration"

        heartbeat = client.post("/v1/node-leases/heartbeat", headers={LEASE_HEADER_NAME: token})

    assert heartbeat.status_code == 200
    assert heartbeat.json()["state"] == "authentication_refused"


def _ready_detail(client: TestClient, host_id: str) -> tuple[int, str]:
    response = client.get("/health/ready")
    report = next(item for item in response.json()["backends"] if item["id"] == host_id)
    return response.status_code, report["detail"]


def test_health_read_says_authentication_refused_when_status_answers_403(tmp_path: Path) -> None:
    node = FakeNodeClientServer(node_id="node-a")
    url = "http://node-a.example:8081"
    client, _ = _make_gateway(tmp_path, {url: node})

    with client:
        _announce(client, node.node_id, url)
        node.token = "rotated-after-registration"

        status_code, detail = _ready_detail(client, "node-a")

    assert status_code == 503
    assert detail == "client authentication refused (HTTP 403)"


def test_health_read_keeps_unreachable_detail_for_an_offline_node(tmp_path: Path) -> None:
    node = FakeNodeClientServer(node_id="node-a")
    url = "http://node-a.example:8081"
    client, _ = _make_gateway(tmp_path, {url: node})

    with client:
        _announce(client, node.node_id, url)
        node.offline = True

        status_code, detail = _ready_detail(client, "node-a")

    assert status_code == 503
    assert detail == "client status unreachable"


def test_capabilities_refusal_alone_marks_a_ready_node_unhealthy(tmp_path: Path) -> None:
    node = FakeNodeClientServer(node_id="node-a")
    url = "http://node-a.example:8081"
    monitor = HealthMonitor(failure_threshold=1)
    client, _ = _make_gateway(tmp_path, {url: node}, health_monitor=monitor)

    with client:
        _announce(client, node.node_id, url)
        node.catalog_revision = "rev-0002"
        node.capabilities_http_status = 401

        status_code, detail = _ready_detail(client, "node-a")

    assert status_code == 503
    assert detail == "client authentication refused (HTTP 401)"
    assert not monitor.is_healthy("node-a", datetime.now(UTC))
