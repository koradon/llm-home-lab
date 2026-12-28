import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from fastapi.testclient import TestClient
from registry_test_helpers import inert_external_load_probe, new_registry_db_path

from llm_home_lab.api.app import create_app
from llm_home_lab.backends.client import NodeClientBackend
from llm_home_lab.backends.llamaserver import LlamaCPPServerBackend
from llm_home_lab.health.monitor import HealthMonitor
from llm_home_lab.leases.book import NodeLeaseBook
from llm_home_lab.leases.models import LEASE_HEADER_NAME, LeaseSettings, ReservableHost
from llm_home_lab.leases.path import rewrite_lease_path
from llm_home_lab.observability.alerts import AlertEvaluator
from llm_home_lab.observability.metrics import MetricsRegistry
from llm_home_lab.registry.registry import HostRegistry
from llm_home_lab.routing.engine import RoutingEngine
from llm_home_lab.routing.models import RoutingPolicy
from llm_home_lab.scheduling.queue import SchedulingQueue

ROUTES = {
    "e4b": "gemma-4-e4b",
    "gemma26": "gemma-4-26B-A4B-it",
    "hy": "Hy-MT2-30B-A3B",
    "euro": "EuroLLM-22B-Instruct-2512",
}
E4B = ROUTES["e4b"]
RUNTIME = "/v1/lease/runtime"
COUNT = "/v1/lease/input-tokens"
PIN_FIELDS = {"weights", "tokenizer", "chat_template", "launch_config"}
PAYLOAD = {
    "model": E4B,
    "messages": [
        {"role": "system", "content": "Use the supplied text."},
        {"role": "user", "content": "A synthetic Czech or Slovak place."},
    ],
    "temperature": 0,
    "max_tokens": 64,
    "chat_template_kwargs": {"enable_thinking": False},
    "stream": False,
    "seed": 20261202,
}


class FakeRouter:
    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.loaded = E4B
        self.state = "loaded"
        self.props = {"role": "router", "build_info": "b1234-abcdef0", "max_instances": 1}
        self.now = datetime(2026, 12, 3, tzinfo=UTC)
        self.expire_on_render = False
        self.token_result: list[object] = [1, 23, 45, 99]
        self.refuse: str | None = None
        self.child_sleeping = False
        self.evict_on_tokenize = False
        self.model_pins: dict[str, object] = {
            "weights": "a" * 64,
            "launch_config": "/private/config",
        }
        self.child_props_extra: dict[str, object] = {"pins": {"chat_template": "b" * 64}}

    def send(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        assert request.url.host == "router-a.invalid"
        assert LEASE_HEADER_NAME not in request.headers
        route = (request.method, request.url.path)
        query = dict(request.url.params)
        if route == ("GET", "/models"):
            assert not query
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "id": alias,
                            "path": "/private/model.gguf",
                            "status": {"value": self.state if alias == self.loaded else "unloaded"},
                            "pins": self.model_pins,
                        }
                        for alias in ROUTES.values()
                    ]
                },
            )
        if route == ("GET", "/props") and not query:
            return httpx.Response(200, json=self.props | {"connect_code": "private-connect-code"})
        if route == ("GET", "/props"):
            assert query == {"model": self.loaded, "autoload": "false"}
            return httpx.Response(
                200,
                json={
                    "model_alias": self.loaded,
                    "is_sleeping": self.child_sleeping,
                    "chat_template": "private template bytes",
                }
                | self.child_props_extra,
            )
        assert query == {"autoload": "false"}
        body = json.loads(request.content)
        assert body["model"] == self.loaded
        if request.url.path == self.refuse:
            return httpx.Response(502, json={"error": "private upstream path /private/model.gguf"})
        if route == ("POST", "/apply-template"):
            assert body["messages"] == PAYLOAD["messages"]
            if self.loaded == E4B:
                assert body["chat_template_kwargs"] == {"enable_thinking": False}
            else:
                assert body["reasoning_effort"] == "no_think"
            assert "seed" not in body
            if self.expire_on_render:
                self.now += timedelta(minutes=3)
            return httpx.Response(200, json={"prompt": "<bos> synthetic rendered prompt"})
        assert route == ("POST", "/tokenize")
        if self.evict_on_tokenize:
            return httpx.Response(400, json={"error": {"message": "model is not loaded"}})
        assert body == {
            "model": self.loaded,
            "content": "<bos> synthetic rendered prompt",
            "add_special": True,
            "parse_special": True,
        }
        return httpx.Response(200, json={"tokens": self.token_result})


@pytest.fixture
def gateway():
    fake = FakeRouter()
    book = NodeLeaseBook(LeaseSettings(ttl=timedelta(seconds=30), max_ceiling=timedelta(hours=4)))
    client = TestClient(
        create_app(
            registry=HostRegistry(new_registry_db_path()),
            router=RoutingEngine(RoutingPolicy(rules=[])),
            health_monitor=HealthMonitor(),
            scheduling_queue=SchedulingQueue(),
            backend_factories={
                "llamaserver": lambda caps: LlamaCPPServerBackend(
                    caps.base_url,
                    timeout=None,
                    transport=httpx.MockTransport(fake.send),
                    swap_mode=caps.swap_mode,
                )
            },
            metrics_registry=MetricsRegistry(),
            alert_evaluator=AlertEvaluator([]),
            external_load_probe=inert_external_load_probe(),
            auth_enabled=False,
            lease_book=book,
            lease_clock=lambda: fake.now,
        )
    )
    for host_id in ("router-a", "router-b"):
        result = client.post(
            "/v1/nodes/register",
            json={
                "host_id": host_id,
                "backend_type": "llamaserver",
                "swap_mode": "router",
                "base_url": f"http://{host_id}.invalid",
                "context_window": 8192,
                "max_concurrent_requests": 4,
                "model_limits": {
                    E4B: {"context_window": 131072, "max_concurrent_requests": 8, "autoload": True},
                    ROUTES["hy"]: {"autoload": True},
                },
            },
        )
        assert result.status_code == 200
    lease = book.reserve(
        holder="fixture",
        host_id="router-a",
        hosts=[ReservableHost(host, "online", True, True) for host in ("router-a", "router-b")],
        model=None,
        ceiling=None,
        now=fake.now,
    )
    return client, fake, lease.token


@pytest.mark.parametrize(("method", "path"), [("GET", RUNTIME), ("POST", COUNT)])
@pytest.mark.parametrize(
    ("lease_state", "status"), [("missing", 403), ("wrong", 403), ("expired", 409)]
)
def test_lease_runtime_requires_a_valid_lease_before_contacting_the_node(
    gateway, method, path, lease_state, status
):
    client, fake, token = gateway
    if lease_state == "wrong":
        path = f"/lease/unknown{path}"
    elif lease_state == "expired":
        path = f"/lease/{token}{path}"
        fake.now += timedelta(seconds=31)

    result = client.request(method, path, json=PAYLOAD if method == "POST" else None)

    assert result.status_code == status
    assert fake.requests == []
    assert token not in result.text


def test_runtime_returns_lab_model_keys_and_only_observed_digests(gateway):
    client, fake, token = gateway

    result = client.get(f"/lease/{token}{RUNTIME}", headers={LEASE_HEADER_NAME: token})

    assert result.status_code == 200
    body = result.json()
    assert body == {
        "schema": "lease-runtime-v1",
        "host_id": "router-a",
        "backend_type": "llamaserver",
        "router_max_resident_models": 1,
        "forwards_seed": False,
        "gateway": body["gateway"],
        "llama_server": "b1234-abcdef0",
        "lease_settings": {"ttl_seconds": 30, "max_ceiling_seconds": 14400, "min_active_nodes": 1},
        "models": body["models"],
    }
    assert body["gateway"].startswith("sha256:") and len(body["gateway"]) == 71
    assert {key: entry["alias"] for key, entry in body["models"].items()} == ROUTES
    assert body["models"]["e4b"] == {
        "alias": E4B,
        "identity": E4B,
        "context": 131072,
        "slot_class": "8x131072",
        "slots": 8,
        "autoload": True,
        "pins": {
            "weights": "a" * 64,
            "chat_template": "b" * 64,
            "tokenizer": None,
            "launch_config": None,
        },
    }
    hy = body["models"]["hy"]
    assert hy["identity"] == "Hy-MT2-30B-A3B Q4_K_M"
    assert hy["pins"] == dict.fromkeys(PIN_FIELDS) | {"weights": "a" * 64}
    assert hy["context"] == 8192 and hy["slots"] == 4 and hy["autoload"] is True
    assert body["models"]["euro"]["autoload"] is False
    assert [request.url.path for request in fake.requests] == ["/props", "/models", "/props"]
    assert result.headers["cache-control"] == "no-store"
    assert all(
        value not in result.text
        for value in (token, "/private/", "private-connect-code", "private template")
    )


@pytest.mark.parametrize("model_key", ["e4b", "hy"])
def test_token_count_uses_the_held_nodes_rendered_template_and_tokenizer(gateway, model_key):
    client, fake, token = gateway
    fake.loaded = ROUTES[model_key]
    request = PAYLOAD | {"model": fake.loaded}
    if model_key == "hy":
        request.pop("chat_template_kwargs")
        request["reasoning_effort"] = "no_think"

    result = client.post(f"/lease/{token}{COUNT}", json=request)

    assert result.status_code == 200
    assert result.json() == {"host_id": "router-a", "model": fake.loaded, "input_tokens": 4}
    assert [sent.url.path for sent in fake.requests] == [
        "/models",
        "/props",
        "/apply-template",
        "/tokenize",
    ]


@pytest.mark.parametrize("state", ["unloaded", "loading", "sleeping", "failed"])
def test_nonresident_model_is_refused_even_when_autoload_is_enabled(gateway, state):
    client, fake, token = gateway
    fake.state = state

    result = client.post(COUNT, headers={LEASE_HEADER_NAME: token}, json=PAYLOAD)

    assert result.status_code == 409
    assert result.json()["error"]["code"] == "model_not_resident"
    assert [request.url.path for request in fake.requests] == ["/models"]


def test_lease_expiring_during_render_stops_before_tokenization(gateway):
    client, fake, token = gateway
    fake.expire_on_render = True

    result = client.post(f"/lease/{token}{COUNT}", json=PAYLOAD)

    assert result.status_code == 409
    assert result.json()["error"]["code"] == "lease_ended"
    assert [request.url.path for request in fake.requests] == [
        "/models",
        "/props",
        "/apply-template",
    ]


def test_sleeping_child_is_refused_when_router_inventory_still_says_loaded(gateway):
    client, fake, token = gateway
    fake.child_sleeping = True

    result = client.post(f"/lease/{token}{COUNT}", json=PAYLOAD)

    assert result.status_code == 409
    assert result.json()["error"]["code"] == "model_not_resident"
    assert [request.url.path for request in fake.requests] == ["/models", "/props"]


def test_model_eviction_between_render_and_tokenization_is_refused_without_retry(gateway):
    client, fake, token = gateway
    fake.evict_on_tokenize = True

    result = client.post(f"/lease/{token}{COUNT}", json=PAYLOAD)

    assert result.status_code == 409
    assert result.json()["error"]["code"] == "model_not_resident"
    assert [request.url.path for request in fake.requests] == [
        "/models",
        "/props",
        "/apply-template",
        "/tokenize",
    ]


def test_token_count_does_not_echo_payload_validation_or_upstream_errors(gateway):
    client, fake, token = gateway
    fake.refuse = "/tokenize"
    path = f"/lease/{token}{COUNT}"

    malformed = client.post(path, json=PAYLOAD | {"messages": token})
    upstream = client.post(path, json=PAYLOAD)

    assert malformed.status_code == 400
    assert token not in malformed.text
    assert upstream.status_code == 503
    assert "/private/" not in upstream.text


def test_conflicting_path_and_header_do_not_select_another_node(gateway):
    client, fake, token = gateway

    result = client.get(f"/lease/another-token{RUNTIME}", headers={LEASE_HEADER_NAME: token})

    assert result.status_code == 404
    assert fake.requests == []


def test_runtime_ignores_flat_sha256_pin_aliases(gateway):
    client, fake, token = gateway
    fake.child_props_extra = {"chat_template_sha256": "b" * 64}

    result = client.get(f"/lease/{token}{RUNTIME}")

    assert result.status_code == 200
    assert result.json()["models"]["e4b"]["pins"]["chat_template"] is None


@pytest.mark.parametrize(
    "model_pins",
    [
        {"weights": "a" * 64},
        {
            "weights": "a" * 64,
            "tokenizer": "c" * 64,
            "chat_template": "d" * 64,
            "launch_config": "e" * 64,
        },
    ],
)
def test_runtime_rejects_conflicting_pins_between_models_and_props(gateway, model_pins):
    client, fake, token = gateway
    fake.model_pins = model_pins
    fake.child_props_extra = {"pins": {"weights": "f" * 64}}

    result = client.get(f"/lease/{token}{RUNTIME}")

    assert result.status_code == 503
    assert result.json()["error"]["code"] == "backend_unavailable"


@pytest.mark.parametrize(("method", "path"), [("GET", RUNTIME), ("POST", COUNT)])
def test_duplicate_conflicting_lease_headers_are_rejected_on_lease_runtime_routes(
    gateway, method, path
):
    client, fake, token = gateway
    headers = [(LEASE_HEADER_NAME, token), (LEASE_HEADER_NAME, "other-token")]
    kwargs = {"json": PAYLOAD} if method == "POST" else {}

    prefixed = client.request(method, f"/lease/{token}{path}", headers=headers, **kwargs)
    unprefixed = client.request(method, path, headers=headers, **kwargs)

    assert prefixed.status_code == 404
    assert unprefixed.status_code == 403
    assert unprefixed.json()["error"]["code"] == "lease_not_held"
    assert token not in unprefixed.text
    assert fake.requests == []


def test_rewrite_lease_path_ignores_truncated_header_tuple():
    scope: dict[str, object] = {
        "method": "GET",
        "path": f"/lease/tok-a{RUNTIME}",
        "headers": [(b"x-llm-node-lease",)],
    }

    rewrite_lease_path(scope)

    assert scope["path"] == RUNTIME
    assert (b"x-llm-node-lease", b"tok-a") in scope["headers"]


def _build_client_lease_gateway(
    *, active_engine: str = "llama-cpp"
) -> tuple[TestClient, FakeRouter, str]:
    fake = FakeRouter()
    book = NodeLeaseBook(LeaseSettings(ttl=timedelta(seconds=30), max_ceiling=timedelta(hours=4)))

    def client_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/node/capabilities":
            return httpx.Response(
                200,
                json={
                    "contract_version": "1",
                    "catalog_revision": "rev-1",
                    "node_id": "router-a",
                    "hardware": {"os_version": "27.0.1", "chip": "Apple M6"},
                    "policy": {
                        "default_engine": "llama-cpp",
                        "default_model": E4B,
                        "default_holder_ttl_s": 180,
                        "drain_timeout_s": 180,
                        "warm_switch_timeout_s": 300,
                        "cold_warmup_timeout_s": 1200,
                    },
                    "engines": [
                        {
                            "name": "llama-cpp",
                            "kind": "managed",
                            "models": [
                                {
                                    "id": E4B,
                                    "presence": "hot",
                                    "weights_present": True,
                                    "aliases": [],
                                    "context_window": 1048576,
                                    "parallel": 8,
                                    "tool_calling": False,
                                    "estimated_ram_gb": 4.8,
                                    "ram_measured": False,
                                },
                                {
                                    "id": ROUTES["gemma26"],
                                    "presence": "cold",
                                    "weights_present": True,
                                    "aliases": [],
                                    "context_window": 524288,
                                    "parallel": 2,
                                    "tool_calling": False,
                                    "estimated_ram_gb": 15.8,
                                    "ram_measured": False,
                                },
                            ],
                        }
                    ],
                },
            )
        if request.url.path == "/v1/node/status":
            return httpx.Response(
                200,
                json={
                    "contract_version": "1",
                    "catalog_revision": "rev-1",
                    "state": "ready",
                    "ready": True,
                    "active_engine": active_engine,
                    "active_model": E4B,
                    "engine_total_slots": 8,
                    "lab_in_flight": 0,
                    "foreign_in_flight": 0,
                    "external_load": False,
                    "memory_pressure": "normal",
                    "swap_used_mb": 0,
                    "holder": None,
                    "holder_expires_at": None,
                    "transition": None,
                },
            )
        if request.url.path == "/v1/node/switch":
            return httpx.Response(200, json={"state": "ready"})
        if request.url.path == "/v1/node/release":
            return httpx.Response(204)
        return fake.send(request)

    client = TestClient(
        create_app(
            registry=HostRegistry(new_registry_db_path()),
            router=RoutingEngine(RoutingPolicy(rules=[])),
            health_monitor=HealthMonitor(),
            scheduling_queue=SchedulingQueue(),
            backend_factories={
                "client": lambda caps: NodeClientBackend(
                    caps.base_url,
                    timeout=None,
                    transport=httpx.MockTransport(client_handler),
                )
            },
            metrics_registry=MetricsRegistry(),
            alert_evaluator=AlertEvaluator([]),
            external_load_probe=inert_external_load_probe(),
            auth_enabled=False,
            lease_book=book,
            lease_clock=lambda: fake.now,
        )
    )
    for host_id in ("router-a", "router-b"):
        announced = client.post(
            "/v1/nodes/announce",
            json={
                "contract_version": "1",
                "node_id": host_id,
                "base_url": f"http://{host_id}.invalid:8081",
                "catalog_revision": "rev-1",
                "reason": "startup",
            },
        )
        assert announced.status_code == 202
    lease = book.reserve(
        holder="lease-client-test",
        host_id="router-a",
        hosts=[ReservableHost(host, "online", True, True) for host in ("router-a", "router-b")],
        model=None,
        ceiling=None,
        now=fake.now,
    )
    return client, fake, lease.token


def test_lease_runtime_runtime_and_input_tokens_work_on_leased_client_node_running_llama_cpp():
    client, _fake, token = _build_client_lease_gateway(active_engine="llama-cpp")

    runtime_res = client.get(f"/lease/{token}{RUNTIME}")
    count_res = client.post(f"/lease/{token}{COUNT}", json=PAYLOAD)

    assert runtime_res.status_code == 200
    body = runtime_res.json()
    assert body["backend_type"] == "client"
    assert body["models"]["e4b"]["slot_class"] == "8x131072"
    assert body["models"]["gemma26"]["slot_class"] == "2x262144"
    assert body["models"]["e4b"]["autoload"] is True
    assert count_res.status_code == 200
    assert count_res.json()["input_tokens"] == 4


# Issue #179: router reads and token counts on a client node run over the node backend's own
# HTTP client, so they open no client of their own.
def test_runtime_and_token_count_on_a_client_node_open_no_new_http_client(monkeypatch):
    client, _fake, token = _build_client_lease_gateway(active_engine="llama-cpp")
    created: list[httpx.AsyncClient] = []
    init = httpx.AsyncClient.__init__

    def recording_init(self, *args, **kwargs):
        created.append(self)
        init(self, *args, **kwargs)

    monkeypatch.setattr(httpx.AsyncClient, "__init__", recording_init)

    runtime_res = client.get(f"/lease/{token}{RUNTIME}")
    count_res = client.post(f"/lease/{token}{COUNT}", json=PAYLOAD)

    assert (runtime_res.status_code, count_res.status_code) == (200, 200)
    assert created == []


def test_lease_runtime_runtime_refuses_leased_client_node_when_active_engine_is_not_supported():
    client, _fake, token = _build_client_lease_gateway(active_engine="ollama")

    result = client.get(f"/lease/{token}{RUNTIME}")

    assert result.status_code == 503
    assert result.json()["error"]["code"] == "backend_unavailable"


SPLASH_CANONICAL = "unsloth/Qwen4-35B-A3B-GGUF:UD-Q4_K_M"
SPLASH_ALIAS = "qwen4-35b-a3b"
SPLASH_OTHER = "unsloth/Other-Model:Q4_K_M"
SPLASH_T3 = "qwen4-35b-a3b-loop-t3"


def _build_splash_lease_gateway(
    *,
    resident_model: str = SPLASH_CANONICAL,
    expire_on_status: bool = False,
    t3_in_catalog: bool = False,
    polled_model: str | None = None,
    attested_model: str | None = None,
    catalog_readable: bool = True,
    names_its_model: bool = True,
) -> tuple[TestClient, list[httpx.Request], str]:
    """A leased Splash node whose status names ``resident_model``, or ``polled_model`` until the
    lease is taken. Splash's own /status reports ``attested_model``, the resident one if unset.
    Without ``names_its_model`` the node's status has a null active_model from then on."""
    now = [datetime(2026, 12, 10, tzinfo=UTC)]
    requests: list[httpx.Request] = []
    book = NodeLeaseBook(LeaseSettings(ttl=timedelta(seconds=30), max_ceiling=timedelta(hours=4)))
    active_model: list[str | None] = [polled_model or resident_model]
    t3_models = [
        {
            "id": SPLASH_T3,
            "presence": "cold",
            "weights_present": True,
            "aliases": [],
            "context_window": 855232,
            "parallel": 1,
            "tool_calling": True,
            "estimated_ram_gb": 32.77,
            "ram_measured": False,
        }
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        assert LEASE_HEADER_NAME not in request.headers
        if request.url.path == "/v1/node/capabilities" and not catalog_readable:
            return httpx.Response(503)
        if request.url.path == "/v1/node/capabilities":
            return httpx.Response(
                200,
                json={
                    "contract_version": "1",
                    "catalog_revision": "rev-splash-1",
                    "node_id": "router-a",
                    "hardware": {"os_version": "27.0.1", "chip": "Apple M6"},
                    "policy": {
                        "default_engine": "llama-cpp",
                        "default_model": E4B,
                        "default_holder_ttl_s": 180,
                        "drain_timeout_s": 180,
                        "warm_switch_timeout_s": 300,
                        "cold_warmup_timeout_s": 1200,
                    },
                    "engines": [
                        {
                            "name": "splash",
                            "kind": "managed",
                            "models": [
                                {
                                    "id": SPLASH_CANONICAL,
                                    "presence": "hot",
                                    "weights_present": True,
                                    "aliases": [SPLASH_ALIAS, "Qwen4-35B-A3B"],
                                    "context_window": 131072,
                                    "parallel": 1,
                                    "tool_calling": True,
                                    "estimated_ram_gb": 32.77,
                                    "ram_measured": False,
                                },
                                {
                                    "id": SPLASH_OTHER,
                                    "presence": "cold",
                                    "weights_present": True,
                                    "aliases": ["other-splash"],
                                    "context_window": 131072,
                                    "parallel": 1,
                                    "tool_calling": True,
                                    "estimated_ram_gb": 10.0,
                                    "ram_measured": False,
                                },
                                *(t3_models if t3_in_catalog else []),
                            ],
                        }
                    ],
                },
            )
        if request.url.path == "/v1/node/status":
            return httpx.Response(
                200,
                json={
                    "contract_version": "1",
                    "catalog_revision": "rev-splash-1",
                    "state": "ready",
                    "ready": True,
                    "active_engine": "splash",
                    "active_model": active_model[0],
                    "engine_total_slots": 1,
                    "lab_in_flight": 0,
                    "foreign_in_flight": 0,
                    "external_load": False,
                    "memory_pressure": "normal",
                    "swap_used_mb": 94,
                    "holder": "lease-splash-test",
                    "holder_expires_at": "2026-12-10T00:05:00Z",
                    "transition": None,
                },
            )
        if request.url.path == "/status":
            if expire_on_status:
                now[0] += timedelta(minutes=3)
            return httpx.Response(
                200,
                json={
                    "schema_version": 8,
                    "ready": True,
                    "maximum_context_tokens": 131072,
                    "memory_pressure": "normal",
                    "thermal_state": "nominal",
                    "identity": {
                        "cache": {
                            "build_id": "src-f614a88df512",
                            "loaded_model_layout_sha256": "5" * 64,
                        },
                        "kv": {
                            "target_model_sha256": "e" * 64,
                            "format": "int8",
                        },
                    },
                    "memory_plan": {
                        "valid": True,
                        "maximum_context_tokens": 865195,
                        "model": {
                            "model_name": attested_model or resident_model,
                            "maximum_context_tokens": 1048576,
                            "kv_format": "int8",
                        },
                        "budget": {
                            "hard_budget_bytes": 27917287424,
                            "fixed_runtime_bytes": 25926566912,
                            "dynamic_budget_bytes": 1990720512,
                            "target_weights_bytes": 23055303680,
                            "draft_weights_bytes": 406208512,
                            "maximum_batch_width": 1,
                            "kv_capacity_tokens": 163840,
                        },
                    },
                    "instance": {"model": attested_model or resident_model},
                },
            )
        if request.url.path == "/v1/chat/completions/count_tokens":
            body = json.loads(request.content)
            assert body["model"] == resident_model
            assert "seed" not in body
            return httpx.Response(200, json={"input_tokens": 33})
        if request.url.path == "/v1/node/switch":
            return httpx.Response(200, json={"state": "ready"})
        if request.url.path == "/v1/node/release":
            return httpx.Response(204)
        return httpx.Response(404)

    client = TestClient(
        create_app(
            registry=HostRegistry(new_registry_db_path()),
            router=RoutingEngine(RoutingPolicy(rules=[])),
            health_monitor=HealthMonitor(),
            scheduling_queue=SchedulingQueue(),
            backend_factories={
                "client": lambda caps: NodeClientBackend(
                    caps.base_url,
                    timeout=None,
                    transport=httpx.MockTransport(handler),
                )
            },
            metrics_registry=MetricsRegistry(),
            alert_evaluator=AlertEvaluator([]),
            external_load_probe=inert_external_load_probe(),
            auth_enabled=False,
            lease_book=book,
            lease_clock=lambda: now[0],
        )
    )
    for host_id in ("router-a", "router-b"):
        announced = client.post(
            "/v1/nodes/announce",
            json={
                "contract_version": "1",
                "node_id": host_id,
                "base_url": f"http://{host_id}.invalid:8081",
                "catalog_revision": "rev-splash-1",
                "reason": "startup",
            },
        )
        assert announced.status_code == 202
    lease = book.reserve(
        holder="lease-splash-test",
        host_id="router-a",
        hosts=[ReservableHost(host, "online", True, True) for host in ("router-a", "router-b")],
        model=None,
        ceiling=None,
        now=now[0],
    )
    active_model[0] = resident_model if names_its_model else None
    return client, requests, lease.token


def test_lease_runtime_runtime_and_input_tokens_work_on_leased_client_node_running_splash():
    client, _requests, token = _build_splash_lease_gateway()
    splash_payload = {**PAYLOAD, "model": SPLASH_ALIAS}

    runtime_res = client.get(f"/lease/{token}{RUNTIME}")
    count_res = client.post(f"/lease/{token}{COUNT}", json=splash_payload)

    assert runtime_res.status_code == 200
    body = runtime_res.json()
    assert body["schema"] == "lease-runtime-v1"
    assert body["backend_type"] == "client"
    assert body["active_engine"] == "splash"
    assert body["llama_server"] is None
    assert body["splash"]["maximum_context_tokens"] == 131072
    assert body["splash"]["kv_capacity_tokens"] == 163840
    assert body["splash"]["hard_budget_bytes"] == 27917287424
    model_entry = body["models"][SPLASH_ALIAS]
    assert model_entry["identity"] == SPLASH_CANONICAL
    assert model_entry["slot_class"] == "1x131072"
    assert model_entry["slots"] == 1
    assert model_entry["context"] == 131072
    assert model_entry["pins"]["weights"] == "e" * 64
    assert model_entry["pins"]["launch_config"] == "5" * 64
    assert count_res.status_code == 200
    assert count_res.json() == {"host_id": "router-a", "model": SPLASH_ALIAS, "input_tokens": 33}


def test_lease_runtime_input_tokens_returns_409_when_splash_model_is_not_resident():
    client, _requests, token = _build_splash_lease_gateway(resident_model=SPLASH_CANONICAL)

    res = client.post(f"/lease/{token}{COUNT}", json={**PAYLOAD, "model": "other-splash"})

    assert res.status_code == 409
    assert res.json()["error"]["code"] == "model_not_resident"


def test_lease_runtime_splash_input_tokens_stops_before_counting_when_lease_expires_on_status():
    client, requests, token = _build_splash_lease_gateway(expire_on_status=True)

    res = client.post(f"/lease/{token}{COUNT}", json={**PAYLOAD, "model": SPLASH_ALIAS})

    assert res.status_code == 409
    assert res.json()["error"]["code"] == "lease_ended"
    assert all(req.url.path != "/v1/chat/completions/count_tokens" for req in requests)


# LLHL-161 plan: Splash's /status names the base model for T3 too, so the lease takes the model
# from the node. The status the gateway polled before the lease may still name ordinary Qwen4.
@pytest.mark.parametrize("polled", [SPLASH_T3, SPLASH_CANONICAL])
def test_lease_runtime_names_the_variant_the_node_runs_and_counts_for_it_only(polled):
    client, _requests, token = _build_splash_lease_gateway(
        resident_model=SPLASH_T3,
        polled_model=polled,
        attested_model=SPLASH_CANONICAL,
        t3_in_catalog=True,
    )

    runtime = client.get(f"/lease/{token}{RUNTIME}")
    count = client.post(f"/lease/{token}{COUNT}", json={**PAYLOAD, "model": SPLASH_T3})
    plain_count = client.post(f"/lease/{token}{COUNT}", json={**PAYLOAD, "model": SPLASH_ALIAS})

    assert runtime.status_code == 200
    assert list(runtime.json()["models"]) == [SPLASH_T3]
    variant = runtime.json()["models"][SPLASH_T3]
    assert (variant["identity"], variant["alias"]) == (SPLASH_T3, SPLASH_T3)
    assert (variant["aliases"], variant["base_model"]) == ([], SPLASH_CANONICAL)
    assert count.json() == {"host_id": "router-a", "model": SPLASH_T3, "input_tokens": 33}
    assert plain_count.status_code == 409
    assert plain_count.json()["error"]["code"] == "model_not_resident"


# LLHL-161 plan: the base /status reports is checked against the profile the node names.
def test_lease_runtime_refuses_a_variant_whose_base_the_node_does_not_list():
    client, requests, token = _build_splash_lease_gateway(
        resident_model=SPLASH_T3, attested_model="unsloth/Unlisted:Q4_K_M", t3_in_catalog=True
    )

    runtime = client.get(f"/lease/{token}{RUNTIME}")
    count = client.post(f"/lease/{token}{COUNT}", json={**PAYLOAD, "model": SPLASH_T3})

    assert (runtime.status_code, count.status_code) == (503, 503)
    assert all(req.url.path != "/v1/chat/completions/count_tokens" for req in requests)


# LLHL-161 plan: the model comes from the node's active_model. A node that names none, or names a
# profile the gateway has not seen in its catalog, must not pass for ordinary Qwen4.
@pytest.mark.parametrize(
    "node",
    [
        {"t3_in_catalog": True, "names_its_model": False},
        {"t3_in_catalog": True, "catalog_readable": False},
        {"t3_in_catalog": False},
    ],
    ids=["names-no-model", "unread-catalog", "catalog-older-than-the-profile"],
)
def test_lease_runtime_never_passes_an_unconfirmed_variant_for_its_base(node):
    client, requests, token = _build_splash_lease_gateway(
        resident_model=SPLASH_T3, attested_model=SPLASH_CANONICAL, **node
    )

    runtime = client.get(f"/lease/{token}{RUNTIME}")
    count = client.post(f"/lease/{token}{COUNT}", json={**PAYLOAD, "model": SPLASH_T3})

    assert (runtime.status_code, count.status_code) == (503, 503)
    assert all(req.url.path != "/v1/chat/completions/count_tokens" for req in requests)


# LLHL-161 plan: ordinary Qwen4 behaves as before, also while its node's catalog is unread.
def test_lease_runtime_names_the_base_model_while_the_catalog_is_unread():
    client, _requests, token = _build_splash_lease_gateway(catalog_readable=False)

    runtime = client.get(f"/lease/{token}{RUNTIME}")
    count = client.post(f"/lease/{token}{COUNT}", json={**PAYLOAD, "model": SPLASH_CANONICAL})

    assert list(runtime.json()["models"]) == [SPLASH_CANONICAL]
    assert count.json()["input_tokens"] == 33


# LLHL-161 plan: ordinary Qwen4 keeps its lease runtime, whether or not T3 is on offer.
def test_lease_runtime_of_the_base_model_is_the_same_beside_a_variant():
    answers = []

    for t3_in_catalog in (False, True):
        client, _requests, token = _build_splash_lease_gateway(t3_in_catalog=t3_in_catalog)
        runtime = client.get(f"/lease/{token}{RUNTIME}")
        t3_count = client.post(f"/lease/{token}{COUNT}", json={**PAYLOAD, "model": SPLASH_T3})
        answers.append((runtime.json(), t3_count.status_code))

    (without, unknown), (beside, not_resident) = answers
    assert without == beside
    assert list(without["models"]) == [SPLASH_ALIAS]
    assert "base_model" not in without["models"][SPLASH_ALIAS]
    assert (unknown, not_resident) == (400, 409)
