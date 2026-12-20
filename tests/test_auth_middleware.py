import logging
from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient
from registry_test_helpers import inert_external_load_probe, new_registry_db_path

from llm_home_lab.api.app import create_app
from llm_home_lab.backends.base import BackendHealth, BackendResponse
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
from llm_home_lab.security.roles import ClientRole

T0 = datetime(2026, 1, 1, tzinfo=UTC)


class FakeBackend:
    backend_id = "fake"

    async def complete(self, request):
        return BackendResponse(
            model=request.model,
            content="hi",
            finish_reason="stop",
            prompt_tokens=1,
            completion_tokens=1,
        )

    async def check_health(self):
        return BackendHealth(healthy=True, detail="ok")


def _key_store(clients=None) -> ApiKeyStore:
    return ApiKeyStore(
        clients
        or [
            ClientConfig(
                client_id="chat-client",
                allowed_path_prefixes=["/v1/chat/completions"],
                keys=[ApiKey(key="sk-chat", expires_at=None)],
            )
        ]
    )


def _app(key_store=None, auth_enabled=True, metrics_token=None):
    registry = HostRegistry(new_registry_db_path())
    backend = FakeBackend()
    registry.register(
        backend.backend_id,
        HostCapabilities(backend_type="fake", context_window=8192, base_url="unused"),
        HostCapacity(max_concurrent_requests=1000),
        at=T0,
    )
    policy = RoutingPolicy(rules=[PolicyRule(name="flat", score_fn=lambda c, ctx: 0.0)])
    return create_app(
        registry=registry,
        router=RoutingEngine(policy),
        health_monitor=HealthMonitor(),
        scheduling_queue=SchedulingQueue(),
        backend_factories={"fake": lambda caps: backend},
        metrics_registry=MetricsRegistry(),
        alert_evaluator=AlertEvaluator([]),
        key_store=key_store if key_store is not None else (_key_store() if auth_enabled else None),
        auth_enabled=auth_enabled,
        external_load_probe=inert_external_load_probe(),
        metrics_token=metrics_token,
    )


PAYLOAD = {"model": "test-model", "messages": [{"role": "user", "content": "hi"}]}

# Issue #163: a key with the chat role is refused node registration, node removal and lease
# force-release, even when its path prefix (here `/v1/`) covers them.
AGENT_HEADERS = {"Authorization": "Bearer sk-agent"}
REGISTER_BODY = {
    "host_id": "gpu-box",
    "backend_type": "fake",
    "context_window": 8192,
    "base_url": "http://gpu-box.lan:1234",
    "max_concurrent_requests": 2,
}
NODE_CONTROL_REQUESTS = [
    ("POST", "/v1/nodes/register", REGISTER_BODY, 200),
    ("DELETE", "/v1/nodes/fake", None, 200),
    ("POST", "/v1/node-leases/force-release", {"host_id": "fake"}, 404),
]


def _agent_key_store(role: ClientRole | None) -> ApiKeyStore:
    return ApiKeyStore(
        [
            ClientConfig(
                client_id="opencode-agent",
                allowed_path_prefixes=["/v1/"],
                keys=[ApiKey(key="sk-agent", expires_at=None)],
                role=role,
            )
        ]
    )


def test_a_request_with_no_authorization_header_is_rejected_with_401():
    client = TestClient(_app())

    response = client.post("/v1/chat/completions", json=PAYLOAD)

    assert response.status_code == 401


def test_a_request_with_an_unrecognized_token_is_rejected_with_401():
    client = TestClient(_app())

    response = client.post(
        "/v1/chat/completions", json=PAYLOAD, headers={"Authorization": "Bearer sk-does-not-exist"}
    )

    assert response.status_code == 401


def test_a_valid_token_within_its_allowed_prefix_reaches_the_route_handler():
    client = TestClient(_app())

    response = client.post(
        "/v1/chat/completions", json=PAYLOAD, headers={"Authorization": "Bearer sk-chat"}
    )

    assert response.status_code == 200


def test_a_valid_token_outside_its_allowed_prefix_is_rejected_with_403():
    client = TestClient(_app())

    response = client.get("/v1/nodes", headers={"Authorization": "Bearer sk-chat"})

    assert response.status_code == 403


def test_health_probes_bypass_authentication():
    client = TestClient(_app())

    live = client.get("/health/live")
    ready = client.get("/health/ready")

    assert live.status_code == 200
    assert ready.status_code in (200, 503)


# docs/adr/0032: /metrics takes either a client key scoped to it or the separate scrape token.


def test_a_key_scoped_to_metrics_can_read_metrics():
    scraper = ClientConfig(
        client_id="dashboard",
        allowed_path_prefixes=["/v1/nodes", "/metrics"],
        keys=[ApiKey(key="sk-dashboard", expires_at=None)],
    )
    client = TestClient(_app(key_store=_key_store([scraper])))

    response = client.get("/metrics", headers={"Authorization": "Bearer sk-dashboard"})

    assert response.status_code == 200


def test_the_scrape_token_can_read_metrics():
    client = TestClient(_app(metrics_token="scrape-secret"))

    response = client.get("/metrics", headers={"Authorization": "Bearer scrape-secret"})

    assert response.status_code == 200


def test_the_scrape_token_opens_no_other_path():
    client = TestClient(_app(metrics_token="scrape-secret"))

    response = client.get("/v1/nodes", headers={"Authorization": "Bearer scrape-secret"})

    assert response.status_code == 401


def test_auth_disabled_allows_a_request_with_no_authorization_header():
    client = TestClient(_app(auth_enabled=False))

    response = client.post("/v1/chat/completions", json=PAYLOAD)

    assert response.status_code == 200


def test_create_app_requires_a_key_store_when_auth_is_enabled():
    registry = HostRegistry(new_registry_db_path())
    policy = RoutingPolicy(rules=[PolicyRule(name="flat", score_fn=lambda c, ctx: 0.0)])

    with pytest.raises(ValueError):
        create_app(
            registry=registry,
            router=RoutingEngine(policy),
            health_monitor=HealthMonitor(),
            scheduling_queue=SchedulingQueue(),
            backend_factories={},
            metrics_registry=MetricsRegistry(),
            alert_evaluator=AlertEvaluator([]),
            key_store=None,
            auth_enabled=True,
        )


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        *[(method, path, body) for method, path, body, _ in NODE_CONTROL_REQUESTS],
        (
            "POST",
            "/v1/nodes/announce",
            {
                "contract_version": "1",
                "node_id": "mini-1",
                "base_url": "http://mini-1.lan:8081",
                "catalog_revision": "rev-0001",
                "reason": "startup",
            },
        ),
    ],
)
def test_a_chat_role_key_is_forbidden_from_node_and_lease_control_routes(method, path, body):
    client = TestClient(_app(key_store=_agent_key_store(ClientRole.CHAT)))

    response = client.request(method, path, json=body, headers=AGENT_HEADERS)

    assert response.status_code == 403


def test_a_chat_role_refusal_names_the_role_and_is_audited(caplog):
    client = TestClient(_app(key_store=_agent_key_store(ClientRole.CHAT)))

    with caplog.at_level(logging.INFO, logger="llm_home_lab.audit"):
        response = client.delete("/v1/nodes/fake", headers=AGENT_HEADERS)

    assert response.json()["error"]["code"] == "role_not_allowed"
    assert (
        "client_id=opencode-agent method=DELETE path=/v1/nodes/fake outcome=blocked "
        "reason=role_not_allowed"
    ) in caplog.messages


def test_a_chat_role_key_reaches_chat_completions():
    client = TestClient(_app(key_store=_agent_key_store(ClientRole.CHAT)))

    response = client.post("/v1/chat/completions", json=PAYLOAD, headers=AGENT_HEADERS)

    assert response.status_code == 200


@pytest.mark.parametrize("role", [None, ClientRole.OPERATOR])
@pytest.mark.parametrize(("method", "path", "body", "expected_status"), NODE_CONTROL_REQUESTS)
def test_a_key_with_no_role_or_the_operator_role_reaches_node_and_lease_control_routes(
    role, method, path, body, expected_status
):
    client = TestClient(_app(key_store=_agent_key_store(role)))

    response = client.request(method, path, json=body, headers=AGENT_HEADERS)

    assert response.status_code == expected_status
