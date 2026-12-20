from datetime import UTC, datetime

from fastapi.testclient import TestClient
from registry_test_helpers import inert_external_load_probe, new_registry_db_path

from llm_home_lab.api.app import create_app
from llm_home_lab.backends.base import BackendChunk, BackendConnectionError, BackendResponse
from llm_home_lab.health.monitor import HealthMonitor
from llm_home_lab.observability.alerts import AlertEvaluator
from llm_home_lab.observability.completion_log import CompletionLog
from llm_home_lab.observability.metrics import MetricsRegistry
from llm_home_lab.registry.models import HostCapabilities, HostCapacity
from llm_home_lab.registry.registry import HostRegistry
from llm_home_lab.routing.engine import RoutingEngine
from llm_home_lab.routing.models import PolicyRule, RoutingPolicy
from llm_home_lab.scheduling.queue import SchedulingQueue
from llm_home_lab.security.key_store import ApiKeyStore
from llm_home_lab.security.models import ApiKey, ClientConfig

AUTH_HEADERS = {"Authorization": "Bearer test-key"}


class FakeBackend:
    backend_id = "host-a"

    async def complete(self, request):
        return BackendResponse(
            model=request.model,
            content="Hello!",
            finish_reason="stop",
            prompt_tokens=10,
            completion_tokens=5,
        )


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


def _app_for(
    registry=None,
    metrics_registry=None,
    alert_evaluator=None,
    backend=None,
    backend_factory=None,
    health_monitor=None,
    extra_hosts=(),
    completion_log=None,
):
    registry = registry or HostRegistry(new_registry_db_path())
    registry.register(
        "host-a",
        HostCapabilities(backend_type="fake", context_window=8192, base_url="unused"),
        HostCapacity(max_concurrent_requests=4),
        at=datetime.now(UTC),
    )
    for host_id in extra_hosts:
        registry.register(
            host_id,
            HostCapabilities(backend_type="fake", context_window=8192, base_url="unused"),
            HostCapacity(max_concurrent_requests=4),
            at=datetime.now(UTC),
        )
    if backend_factory is not None:
        factories = {"fake": lambda caps, f=backend_factory: f()}
    elif backend is not None:
        factories = {"fake": lambda caps, b=backend: b}
    else:
        factories = {}
    policy = RoutingPolicy(rules=[PolicyRule(name="flat", score_fn=lambda c, ctx: 0.0)])
    return create_app(
        registry=registry,
        router=RoutingEngine(policy),
        health_monitor=health_monitor or HealthMonitor(),
        scheduling_queue=SchedulingQueue(),
        backend_factories=factories,
        key_store=_permissive_key_store(),
        metrics_registry=metrics_registry or MetricsRegistry(),
        alert_evaluator=alert_evaluator or AlertEvaluator([]),
        external_load_probe=inert_external_load_probe(),
        completion_log=completion_log,
    )


def test_metrics_endpoint_returns_prometheus_text():
    client = TestClient(_app_for(), headers=AUTH_HEADERS)

    response = client.get("/metrics")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/plain")
    assert "llm_home_lab_availability_ratio 1.0" in response.text


def test_metrics_endpoint_rejects_a_request_without_a_key_while_auth_is_on():
    # docs/adr/0032: /metrics needs a key or the scrape token while auth is on.
    client = TestClient(_app_for())

    response = client.get("/metrics")

    assert response.status_code == 401


def test_a_successful_chat_completion_records_token_usage():
    metrics_registry = MetricsRegistry()
    client = TestClient(
        _app_for(metrics_registry=metrics_registry, backend=FakeBackend()), headers=AUTH_HEADERS
    )
    payload = {
        "model": "test-model",
        "messages": [{"role": "user", "content": "Hi"}],
        "stream": False,
    }

    client.post("/v1/chat/completions", json=payload)
    response = client.get("/metrics")

    assert 'llm_home_lab_token_usage_total{host_id="host-a"} 15' in response.text


def test_a_successful_chat_completion_records_host_completion_stats():
    metrics_registry = MetricsRegistry()
    client = TestClient(
        _app_for(metrics_registry=metrics_registry, backend=FakeBackend()), headers=AUTH_HEADERS
    )
    payload = {
        "model": "test-model",
        "messages": [{"role": "user", "content": "Hi"}],
        "stream": False,
    }

    client.post("/v1/chat/completions", json=payload)
    response = client.get("/metrics")

    assert 'llm_home_lab_host_completions_total{host_id="host-a"} 1' in response.text
    assert 'llm_home_lab_host_prompt_tokens_avg{host_id="host-a"} 10.0' in response.text
    assert 'llm_home_lab_host_completion_tokens_avg{host_id="host-a"} 5.0' in response.text


class StreamingFakeBackendWithUsage:
    backend_id = "host-a"

    async def stream(self, request):
        yield BackendChunk(
            content="Hi", finish_reason="stop", usage={"prompt_tokens": 10, "completion_tokens": 5}
        )


def test_a_streaming_chat_completion_records_host_completion_stats():
    metrics_registry = MetricsRegistry()
    client = TestClient(
        _app_for(metrics_registry=metrics_registry, backend=StreamingFakeBackendWithUsage()),
        headers=AUTH_HEADERS,
    )
    payload = {
        "model": "test-model",
        "messages": [{"role": "user", "content": "Hi"}],
        "stream": True,
    }

    client.post("/v1/chat/completions", json=payload)
    response = client.get("/metrics")

    assert 'llm_home_lab_host_completions_total{host_id="host-a"} 1' in response.text
    assert 'llm_home_lab_host_prompt_tokens_avg{host_id="host-a"} 10.0' in response.text
    assert 'llm_home_lab_host_completion_tokens_avg{host_id="host-a"} 5.0' in response.text


def test_a_degenerate_completion_does_not_record_host_completion_stats():
    class EmptyContentBackend:
        backend_id = "host-a"

        async def complete(self, request):
            return BackendResponse(
                model=request.model,
                content="",
                finish_reason="stop",
                prompt_tokens=10,
                completion_tokens=0,
            )

    metrics_registry = MetricsRegistry()
    client = TestClient(
        _app_for(metrics_registry=metrics_registry, backend=EmptyContentBackend()),
        headers=AUTH_HEADERS,
    )
    payload = {
        "model": "test-model",
        "messages": [{"role": "user", "content": "Hi"}],
        "stream": False,
    }

    client.post("/v1/chat/completions", json=payload)
    response = client.get("/metrics")

    assert "llm_home_lab_host_completions_total" not in response.text


def test_a_backend_error_does_not_record_host_completion_stats():
    class UnreachableBackend:
        backend_id = "host-a"

        async def complete(self, request):
            raise BackendConnectionError("All connection attempts failed")

    metrics_registry = MetricsRegistry()
    client = TestClient(
        _app_for(metrics_registry=metrics_registry, backend=UnreachableBackend()),
        headers=AUTH_HEADERS,
    )
    payload = {
        "model": "test-model",
        "messages": [{"role": "user", "content": "Hi"}],
        "stream": False,
    }

    client.post("/v1/chat/completions", json=payload)
    response = client.get("/metrics")

    assert "llm_home_lab_host_completions_total" not in response.text


def test_a_streaming_chat_completion_records_token_usage_when_the_backend_reports_it():
    metrics_registry = MetricsRegistry()
    client = TestClient(
        _app_for(metrics_registry=metrics_registry, backend=StreamingFakeBackendWithUsage()),
        headers=AUTH_HEADERS,
    )
    payload = {
        "model": "test-model",
        "messages": [{"role": "user", "content": "Hi"}],
        "stream": True,
    }

    client.post("/v1/chat/completions", json=payload)
    response = client.get("/metrics")

    assert 'llm_home_lab_token_usage_total{host_id="host-a"} 15' in response.text


def test_a_failed_request_lowers_the_availability_reported_by_metrics():
    class UnreachableBackend:
        backend_id = "host-a"

        async def complete(self, request):
            raise BackendConnectionError("All connection attempts failed")

    metrics_registry = MetricsRegistry()
    client = TestClient(
        _app_for(metrics_registry=metrics_registry, backend=UnreachableBackend()),
        headers=AUTH_HEADERS,
    )
    payload = {
        "model": "test-model",
        "messages": [{"role": "user", "content": "Hi"}],
        "stream": False,
    }

    client.post("/v1/chat/completions", json=payload)
    response = client.get("/metrics")

    assert "llm_home_lab_availability_ratio 0.0" in response.text


def test_a_request_served_despite_an_unhealthy_candidate_counts_as_a_failover_success():
    health_monitor = HealthMonitor(failure_threshold=1)
    health_monitor.record_probe("host-a", healthy=False, at=datetime.now(UTC))
    metrics_registry = MetricsRegistry()
    client = TestClient(
        _app_for(
            metrics_registry=metrics_registry,
            backend_factory=FakeBackend,
            health_monitor=health_monitor,
            extra_hosts=["host-b"],
        ),
        headers=AUTH_HEADERS,
    )
    payload = {
        "model": "test-model",
        "messages": [{"role": "user", "content": "Hi"}],
        "stream": False,
    }

    client.post("/v1/chat/completions", json=payload)
    response = client.get("/metrics")

    assert "llm_home_lab_failover_success_ratio 1.0" in response.text


class StreamingFakeBackend:
    async def stream(self, request):
        from llm_home_lab.backends.base import BackendChunk

        yield BackendChunk(content="Hi", finish_reason="stop")


def test_a_streaming_request_served_despite_an_unhealthy_candidate_records_failover_success():
    health_monitor = HealthMonitor(failure_threshold=1)
    health_monitor.record_probe("host-a", healthy=False, at=datetime.now(UTC))
    metrics_registry = MetricsRegistry()
    client = TestClient(
        _app_for(
            metrics_registry=metrics_registry,
            backend_factory=StreamingFakeBackend,
            health_monitor=health_monitor,
            extra_hosts=["host-b"],
        ),
        headers=AUTH_HEADERS,
    )
    payload = {
        "model": "test-model",
        "messages": [{"role": "user", "content": "Hi"}],
        "stream": True,
    }

    client.post("/v1/chat/completions", json=payload)
    response = client.get("/metrics")

    assert "llm_home_lab_failover_success_ratio 1.0" in response.text


def test_a_backend_error_despite_an_unhealthy_candidate_records_failover_failure():
    class FailingBackend:
        async def complete(self, request):
            raise BackendConnectionError("All connection attempts failed")

    health_monitor = HealthMonitor(failure_threshold=1)
    health_monitor.record_probe("host-a", healthy=False, at=datetime.now(UTC))
    metrics_registry = MetricsRegistry()
    client = TestClient(
        _app_for(
            metrics_registry=metrics_registry,
            backend_factory=FailingBackend,
            health_monitor=health_monitor,
            extra_hosts=["host-b"],
        ),
        headers=AUTH_HEADERS,
    )
    payload = {
        "model": "test-model",
        "messages": [{"role": "user", "content": "Hi"}],
        "stream": False,
    }

    client.post("/v1/chat/completions", json=payload)
    response = client.get("/metrics")

    assert "llm_home_lab_failover_success_ratio 0.0" in response.text


class StubBackend:
    pass


def test_a_dispatch_timeout_with_an_unhealthy_candidate_records_failover_failure():
    registry = HostRegistry(new_registry_db_path())
    for host_id in ("host-a", "host-b"):
        registry.register(
            host_id,
            HostCapabilities(backend_type="fake", context_window=8192, base_url="unused"),
            HostCapacity(max_concurrent_requests=1),
            at=datetime.now(UTC),
        )
        registry.acquire_slot(host_id)
    health_monitor = HealthMonitor(failure_threshold=1)
    health_monitor.record_probe("host-a", healthy=False, at=datetime.now(UTC))
    metrics_registry = MetricsRegistry()
    policy = RoutingPolicy(rules=[PolicyRule(name="flat", score_fn=lambda c, ctx: 0.0)])
    app = create_app(
        registry=registry,
        router=RoutingEngine(policy),
        health_monitor=health_monitor,
        scheduling_queue=SchedulingQueue(),
        backend_factories={"fake": lambda caps: StubBackend()},
        metrics_registry=metrics_registry,
        alert_evaluator=AlertEvaluator([]),
        key_store=_permissive_key_store(),
        dispatch_wait_timeout=0.05,
        dispatch_poll_interval=0.01,
        external_load_probe=inert_external_load_probe(),
    )
    client = TestClient(app, headers=AUTH_HEADERS)
    payload = {
        "model": "test-model",
        "messages": [{"role": "user", "content": "Hi"}],
        "stream": False,
    }

    response = client.post("/v1/chat/completions", json=payload)
    metrics_response = client.get("/metrics")

    assert response.status_code == 503
    assert "llm_home_lab_failover_success_ratio 0.0" in metrics_response.text


_CHAT_PAYLOAD = {"model": "test-model", "messages": [{"role": "user", "content": "Hi"}]}


def _tasks_in_window(completion_log):
    return completion_log.count("host-a", datetime.now(UTC))


def test_a_healthy_completion_is_recorded_in_the_completion_log():
    completion_log = CompletionLog()
    client = TestClient(
        _app_for(backend=FakeBackend(), completion_log=completion_log), headers=AUTH_HEADERS
    )

    client.post("/v1/chat/completions", json={**_CHAT_PAYLOAD, "stream": False})

    assert _tasks_in_window(completion_log) == 1


def test_a_healthy_stream_is_recorded_in_the_completion_log_even_without_usage():
    class StreamWithoutUsage:
        backend_id = "host-a"

        async def stream(self, request):
            yield BackendChunk(content="Hi", finish_reason="stop")

    completion_log = CompletionLog()
    client = TestClient(
        _app_for(backend=StreamWithoutUsage(), completion_log=completion_log),
        headers=AUTH_HEADERS,
    )

    client.post("/v1/chat/completions", json={**_CHAT_PAYLOAD, "stream": True})

    assert _tasks_in_window(completion_log) == 1


def test_a_degenerate_completion_is_not_recorded_in_the_completion_log():
    class EmptyContentBackend:
        backend_id = "host-a"

        async def complete(self, request):
            return BackendResponse(
                model=request.model,
                content="",
                finish_reason="stop",
                prompt_tokens=10,
                completion_tokens=0,
            )

    completion_log = CompletionLog()
    client = TestClient(
        _app_for(backend=EmptyContentBackend(), completion_log=completion_log),
        headers=AUTH_HEADERS,
    )

    client.post("/v1/chat/completions", json={**_CHAT_PAYLOAD, "stream": False})

    assert _tasks_in_window(completion_log) == 0


def test_a_backend_error_is_not_recorded_in_the_completion_log():
    class UnreachableBackend:
        backend_id = "host-a"

        async def complete(self, request):
            raise BackendConnectionError("All connection attempts failed")

    completion_log = CompletionLog()
    client = TestClient(
        _app_for(backend=UnreachableBackend(), completion_log=completion_log),
        headers=AUTH_HEADERS,
    )

    client.post("/v1/chat/completions", json={**_CHAT_PAYLOAD, "stream": False})

    assert _tasks_in_window(completion_log) == 0
