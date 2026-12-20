"""Tests for usage.prompt_tokens_details.cached_tokens observability (LLHL-11)."""

import json
import logging
from datetime import UTC, datetime

import httpx
import pytest
from fastapi.testclient import TestClient
from registry_test_helpers import inert_external_load_probe, new_registry_db_path

from llm_home_lab.api.app import create_app
from llm_home_lab.backends.base import BackendChunk, BackendResponse, extract_cached_tokens
from llm_home_lab.backends.client import NodeClientBackend
from llm_home_lab.backends.llamaserver import LlamaCPPServerBackend
from llm_home_lab.chat.models import ChatCompletionRequest, Message
from llm_home_lab.health.monitor import HealthMonitor
from llm_home_lab.observability.alerts import AlertEvaluator
from llm_home_lab.observability.metrics import MetricsRegistry
from llm_home_lab.registry.models import HostCapabilities, HostCapacity
from llm_home_lab.registry.registry import HostRegistry
from llm_home_lab.routing.engine import RoutingEngine
from llm_home_lab.routing.models import PolicyRule, RoutingPolicy
from llm_home_lab.scheduling.queue import SchedulingQueue
from llm_home_lab.security.key_store import ApiKeyStore
from llm_home_lab.security.models import ApiKey, ClientConfig

AUTH_HEADERS = {"Authorization": "Bearer test-key"}
T0 = datetime(2026, 12, 15, 2, 0, tzinfo=UTC)


def _permissive_key_store() -> ApiKeyStore:
    return ApiKeyStore(
        [
            ClientConfig(
                client_id="test-client",
                allowed_path_prefixes=["/"],
                keys=[ApiKey(key="test-key", expires_at=None)],
            )
        ]
    )


def _sse_body(usage: dict[str, object] | None) -> bytes:
    content_chunk = {
        "id": "chatcmpl-backend",
        "object": "chat.completion.chunk",
        "choices": [{"index": 0, "delta": {"content": "ok"}, "finish_reason": "stop"}],
    }
    lines = [f"data: {json.dumps(content_chunk)}\n\n"]
    if usage is not None:
        usage_chunk = {"id": "chatcmpl-backend", "choices": [], "usage": usage}
        lines.append(f"data: {json.dumps(usage_chunk)}\n\n")
    lines.append("data: [DONE]\n\n")
    return "".join(lines).encode()


def _app_with_backend(backend, *, host_id: str = "mac-mini-1", metrics_registry=None):
    registry = HostRegistry(new_registry_db_path())
    registry.register(
        host_id,
        HostCapabilities(backend_type="fake", context_window=32768, base_url="unused"),
        HostCapacity(max_concurrent_requests=4),
        at=T0,
    )
    policy = RoutingPolicy(rules=[PolicyRule(name="flat", score_fn=lambda c, ctx: 0.0)])
    return create_app(
        registry=registry,
        router=RoutingEngine(policy),
        health_monitor=HealthMonitor(),
        scheduling_queue=SchedulingQueue(),
        backend_factories={"fake": lambda caps: backend},
        key_store=_permissive_key_store(),
        metrics_registry=metrics_registry or MetricsRegistry(),
        alert_evaluator=AlertEvaluator([]),
        external_load_probe=inert_external_load_probe(),
    )


@pytest.mark.parametrize(
    ("usage", "expected"),
    [
        (
            {
                "prompt_tokens": 1200,
                "completion_tokens": 45,
                "prompt_tokens_details": {"cached_tokens": 1024},
            },
            1024,
        ),
        (
            {
                "prompt_tokens": 500,
                "completion_tokens": 20,
                "prompt_tokens_details": {"cached_tokens": 0},
            },
            0,
        ),
        ({"prompt_tokens": 500, "completion_tokens": 20}, None),
        ({"prompt_tokens_details": None}, None),
        ({"prompt_tokens_details": "unexpected"}, None),
        ({"prompt_tokens_details": {}}, None),
        ({"prompt_tokens_details": {"cached_tokens": None}}, None),
        ({"prompt_tokens_details": {"cached_tokens": True}}, None),
        ({"prompt_tokens_details": {"cached_tokens": "1024"}}, None),
        ({"prompt_tokens_details": {"cached_tokens": -5}}, None),
        ({"prompt_tokens": 100, "prompt_tokens_details": {"cached_tokens": 101}}, None),
        (None, None),
    ],
)
def test_extract_cached_tokens_handles_present_zero_missing_and_malformed_values(usage, expected):
    result = extract_cached_tokens(usage)

    assert result == expected


@pytest.mark.anyio
async def test_llamaserver_backend_extracts_cached_tokens_from_usage():
    usage = {
        "prompt_tokens": 1024,
        "completion_tokens": 32,
        "prompt_tokens_details": {"cached_tokens": 896},
    }
    transport = httpx.MockTransport(lambda req: httpx.Response(200, content=_sse_body(usage)))
    backend = LlamaCPPServerBackend("http://mac-mini-1:8081", timeout=5.0, transport=transport)
    request = ChatCompletionRequest(
        model="qwen4-35b-a3b", messages=[Message(role="user", content="hi")]
    )

    response = await backend.complete(request)

    assert response.prompt_tokens == 1024
    assert response.completion_tokens == 32
    assert response.cached_tokens == 896


@pytest.mark.anyio
@pytest.mark.parametrize("details", [None, {"cached_tokens": 257}])
async def test_llamaserver_backend_ignores_absent_or_impossible_cached_tokens(details):
    usage = {"prompt_tokens": 256, "completion_tokens": 16}
    if details is not None:
        usage["prompt_tokens_details"] = details
    transport = httpx.MockTransport(lambda req: httpx.Response(200, content=_sse_body(usage)))
    backend = LlamaCPPServerBackend("http://mac-mini-1:8081", timeout=5.0, transport=transport)
    request = ChatCompletionRequest(
        model="qwen4-35b-a3b", messages=[Message(role="user", content="hi")]
    )

    response = await backend.complete(request)

    assert response.content == "ok"
    assert response.cached_tokens is None


@pytest.mark.anyio
async def test_node_client_backend_preserves_cached_tokens_from_splash_usage():
    usage = {
        "prompt_tokens": 2048,
        "completion_tokens": 64,
        "prompt_tokens_details": {"cached_tokens": 1536},
    }
    transport = httpx.MockTransport(lambda req: httpx.Response(200, content=_sse_body(usage)))
    backend = NodeClientBackend("http://mac-mini-2:8090", timeout=5.0, transport=transport)
    request = ChatCompletionRequest(
        model="qwen4-35b-a3b", messages=[Message(role="user", content="hi")]
    )

    response = await backend.complete(request)

    assert response.prompt_tokens == 2048
    assert response.completion_tokens == 64
    assert response.cached_tokens == 1536


@pytest.mark.anyio
@pytest.mark.parametrize("details", [None, {"cached_tokens": 129}])
async def test_node_client_backend_handles_absent_or_impossible_cached_tokens(details):
    usage = {"prompt_tokens": 128, "completion_tokens": 12}
    if details is not None:
        usage["prompt_tokens_details"] = details
    transport = httpx.MockTransport(lambda req: httpx.Response(200, content=_sse_body(usage)))
    backend = NodeClientBackend("http://mac-mini-2:8090", timeout=5.0, transport=transport)
    request = ChatCompletionRequest(
        model="qwen4-35b-a3b", messages=[Message(role="user", content="hi")]
    )

    response = await backend.complete(request)

    assert response.content == "ok"
    assert response.cached_tokens is None


def test_metrics_registry_exposes_cached_tokens_per_host_and_model():
    metrics = MetricsRegistry()
    registry = HostRegistry(new_registry_db_path())
    queue = SchedulingQueue()

    metrics.record_token_usage(
        "mac-mini-1",
        prompt_tokens=1200,
        completion_tokens=45,
        at=T0,
        model="qwen4-35b-a3b",
        cached_tokens=1024,
    )
    metrics.record_token_usage(
        "mac-mini-1",
        prompt_tokens=1300,
        completion_tokens=50,
        at=T0,
        model="qwen4-35b-a3b",
        cached_tokens=1100,
    )
    metrics.record_token_usage(
        "mac-mini-2",
        prompt_tokens=800,
        completion_tokens=30,
        at=T0,
        model="gemma-4-e4b",
        cached_tokens=0,
    )
    metrics.record_token_usage(
        "mac-mini-3",
        prompt_tokens=400,
        completion_tokens=20,
        at=T0,
        model="gemma-4-e4b",
        cached_tokens=None,
    )
    rendered = metrics.render_prometheus(T0, registry, queue)

    assert 'llm_home_lab_host_cached_tokens_total{host_id="mac-mini-1"} 2124' in rendered
    assert 'llm_home_lab_host_cached_tokens_total{host_id="mac-mini-2"} 0' in rendered
    assert (
        'llm_home_lab_host_model_cached_tokens_total{host_id="mac-mini-1",model="qwen4-35b-a3b"}'
        " 2124" in rendered
    )
    assert (
        'llm_home_lab_host_model_cached_tokens_total{host_id="mac-mini-2",model="gemma-4-e4b"}'
        " 0" in rendered
    )
    assert (
        'llm_home_lab_host_model_prompt_tokens_total{host_id="mac-mini-3",model="gemma-4-e4b"}'
        " 400" in rendered
    )
    assert 'llm_home_lab_host_cached_tokens_total{host_id="mac-mini-3"}' not in rendered


def test_non_streaming_completion_logs_and_exposes_cached_tokens(caplog):
    class CachedBackend:
        backend_id = "mac-mini-1"

        async def complete(self, request):
            return BackendResponse(
                model=request.model,
                content="Hello!",
                finish_reason="stop",
                prompt_tokens=1200,
                completion_tokens=45,
                cached_tokens=1024,
            )

    metrics = MetricsRegistry()
    client = TestClient(
        _app_with_backend(CachedBackend(), host_id="mac-mini-1", metrics_registry=metrics),
        headers=AUTH_HEADERS,
    )
    payload = {
        "model": "qwen4-35b-a3b",
        "messages": [{"role": "user", "content": "Review this diff"}],
        "stream": False,
    }

    with caplog.at_level(logging.INFO, logger="llm_home_lab.api"):
        response = client.post("/v1/chat/completions", json=payload)
    metrics_response = client.get("/metrics")

    assert response.status_code == 200
    body = response.json()
    assert body["usage"] == {"prompt_tokens": 1200, "completion_tokens": 45, "total_tokens": 1245}
    assert any(
        "node=mac-mini-1" in rec.message
        and "model=qwen4-35b-a3b" in rec.message
        and "cached_tokens=1024" in rec.message
        for rec in caplog.records
    )
    assert (
        'llm_home_lab_host_model_cached_tokens_total{host_id="mac-mini-1",model="qwen4-35b-a3b"}'
        " 1024" in metrics_response.text
    )
    assert 'llm_home_lab_host_cached_tokens_total{host_id="mac-mini-1"} 1024' in (
        metrics_response.text
    )
    assert (
        'llm_home_lab_host_model_prompt_tokens_total{host_id="mac-mini-1",model="qwen4-35b-a3b"}'
        " 1200" in metrics_response.text
    )


def test_streaming_completion_logs_and_exposes_cached_tokens(caplog):
    class CachedStreamBackend:
        backend_id = "mac-mini-1"

        async def stream(self, request):
            yield BackendChunk(content="Hello", finish_reason=None)
            yield BackendChunk(content="!", finish_reason="stop")
            yield BackendChunk(
                content="",
                finish_reason=None,
                usage={
                    "prompt_tokens": 600,
                    "completion_tokens": 20,
                    "prompt_tokens_details": {"cached_tokens": 512},
                },
            )

    metrics = MetricsRegistry()
    client = TestClient(
        _app_with_backend(CachedStreamBackend(), host_id="mac-mini-1", metrics_registry=metrics),
        headers=AUTH_HEADERS,
    )
    payload = {
        "model": "qwen4-35b-a3b",
        "messages": [{"role": "user", "content": "Stream reply"}],
        "stream": True,
    }

    with caplog.at_level(logging.INFO, logger="llm_home_lab.api"):
        response = client.post("/v1/chat/completions", json=payload)
    metrics_response = client.get("/metrics")

    assert response.status_code == 200
    assert "data: [DONE]" in response.text
    assert any(
        "node=mac-mini-1" in rec.message
        and "model=qwen4-35b-a3b" in rec.message
        and "cached_tokens=512" in rec.message
        for rec in caplog.records
    )
    assert (
        'llm_home_lab_host_model_cached_tokens_total{host_id="mac-mini-1",model="qwen4-35b-a3b"}'
        " 512" in metrics_response.text
    )


def test_non_streaming_completion_without_cached_tokens_succeeds_cleanly(caplog):
    class PlainBackend:
        backend_id = "mac-mini-1"

        async def complete(self, request):
            return BackendResponse(
                model=request.model,
                content="Hello!",
                finish_reason="stop",
                prompt_tokens=300,
                completion_tokens=15,
            )

    metrics = MetricsRegistry()
    client = TestClient(
        _app_with_backend(PlainBackend(), host_id="mac-mini-1", metrics_registry=metrics),
        headers=AUTH_HEADERS,
    )
    payload = {
        "model": "qwen4-35b-a3b",
        "messages": [{"role": "user", "content": "Plain reply"}],
        "stream": False,
    }

    with caplog.at_level(logging.INFO, logger="llm_home_lab.api"):
        response = client.post("/v1/chat/completions", json=payload)
    metrics_response = client.get("/metrics")

    assert response.status_code == 200
    body = response.json()
    assert body["choices"][0]["message"]["content"] == "Hello!"
    assert "prompt_tokens_details" not in body["usage"]
    assert any(
        "node=mac-mini-1" in rec.message
        and "prompt_tokens=300" in rec.message
        and "cached_tokens=" not in rec.message
        for rec in caplog.records
    )
    assert "llm_home_lab_host_model_cached_tokens_total" not in metrics_response.text


@pytest.mark.parametrize("details", ["not-a-dict", {"cached_tokens": 151}])
def test_streaming_completion_with_invalid_details_succeeds_cleanly(caplog, details):
    class MalformedDetailsStreamBackend:
        backend_id = "mac-mini-1"

        async def stream(self, request):
            yield BackendChunk(content="Still works", finish_reason="stop")
            yield BackendChunk(
                content="",
                finish_reason=None,
                usage={
                    "prompt_tokens": 150,
                    "completion_tokens": 10,
                    "prompt_tokens_details": details,
                },
            )

    metrics = MetricsRegistry()
    client = TestClient(
        _app_with_backend(
            MalformedDetailsStreamBackend(), host_id="mac-mini-1", metrics_registry=metrics
        ),
        headers=AUTH_HEADERS,
    )
    payload = {
        "model": "qwen4-35b-a3b",
        "messages": [{"role": "user", "content": "Stream plain"}],
        "stream": True,
    }

    with caplog.at_level(logging.INFO, logger="llm_home_lab.api"):
        response = client.post("/v1/chat/completions", json=payload)
    metrics_response = client.get("/metrics")

    assert response.status_code == 200
    assert "Still works" in response.text
    assert "data: [DONE]" in response.text
    assert any(
        "node=mac-mini-1" in rec.message
        and "prompt_tokens=150" in rec.message
        and "cached_tokens=" not in rec.message
        for rec in caplog.records
    )
    assert "llm_home_lab_host_model_cached_tokens_total" not in metrics_response.text
