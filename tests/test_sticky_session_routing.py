import sqlite3
import threading
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from registry_test_helpers import inert_external_load_probe, new_registry_db_path
from test_client_discovery import FakeNodeClientServer, _announce, _make_gateway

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

AUTH_HEADERS = {"Authorization": "Bearer test-key"}
BASE_PAYLOAD = {"model": "test-model", "messages": [{"role": "user", "content": "hi"}]}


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


class FakeBackend:
    def __init__(self, backend_id: str, healthy: bool = True) -> None:
        self.backend_id = backend_id
        self.healthy = healthy

    async def complete(self, request):
        return BackendResponse(
            model=request.model,
            content=f"hi from {self.backend_id}",
            finish_reason="stop",
            prompt_tokens=1,
            completion_tokens=1,
        )

    async def stream(self, request):
        if False:
            yield request

    async def check_health(self):
        return BackendHealth(healthy=self.healthy, detail="ok" if self.healthy else "down")


def _build_gateway(
    *backends: FakeBackend,
    preferred: list[str],
    sticky_db_path: str | None = None,
    health_monitor: HealthMonitor | None = None,
    health_clock=None,
):
    registry = HostRegistry(new_registry_db_path())
    factories = {}
    for backend in backends:
        registry.register(
            backend.backend_id,
            HostCapabilities(
                backend_type=backend.backend_id, context_window=8192, base_url="unused"
            ),
            HostCapacity(max_concurrent_requests=1000),
            at=datetime.now(UTC),
        )
        factories[backend.backend_id] = (lambda b: lambda caps: b)(backend)

    policy = RoutingPolicy(
        rules=[
            PolicyRule(
                name="prefer-selected",
                score_fn=lambda c, ctx: 10.0 if c.backend.backend_id == preferred[0] else 0.0,
            )
        ]
    )
    return create_app(
        registry=registry,
        router=RoutingEngine(policy, sticky_db_path=sticky_db_path),
        health_monitor=health_monitor or HealthMonitor(failure_threshold=1),
        scheduling_queue=SchedulingQueue(),
        backend_factories=factories,
        metrics_registry=MetricsRegistry(),
        alert_evaluator=AlertEvaluator([]),
        key_store=_permissive_key_store(),
        external_load_probe=inert_external_load_probe(),
        health_clock=health_clock,
    )


def test_x_session_id_header_pins_session_without_body_session_id():
    preferred = ["node-a"]
    app = _build_gateway(FakeBackend("node-a"), FakeBackend("node-b"), preferred=preferred)
    client = TestClient(app, headers=AUTH_HEADERS)
    first = client.post(
        "/v1/chat/completions", json=BASE_PAYLOAD, headers={"X-Session-Id": "opencode-sess-1"}
    )
    assert first.headers["X-Backend-Id"] == "node-a"
    preferred[0] = "node-b"

    second = client.post(
        "/v1/chat/completions", json=BASE_PAYLOAD, headers={"X-Session-Id": "opencode-sess-1"}
    )

    assert second.status_code == 200
    assert second.headers["X-Backend-Id"] == "node-a"
    unpinned = client.post("/v1/chat/completions", json=BASE_PAYLOAD)
    assert unpinned.headers["X-Backend-Id"] == "node-b"


def test_x_session_affinity_header_pins_session_without_body_session_id():
    preferred = ["node-a"]
    app = _build_gateway(FakeBackend("node-a"), FakeBackend("node-b"), preferred=preferred)
    client = TestClient(app, headers=AUTH_HEADERS)
    first = client.post(
        "/v1/chat/completions",
        json=BASE_PAYLOAD,
        headers={"x-session-affinity": "opencode-affinity-1"},
    )
    assert first.headers["X-Backend-Id"] == "node-a"
    preferred[0] = "node-b"

    second = client.post(
        "/v1/chat/completions",
        json=BASE_PAYLOAD,
        headers={"x-session-affinity": "opencode-affinity-1"},
    )

    assert second.status_code == 200
    assert second.headers["X-Backend-Id"] == "node-a"


def test_body_session_id_pins_session_without_headers():
    preferred = ["node-a"]
    app = _build_gateway(FakeBackend("node-a"), FakeBackend("node-b"), preferred=preferred)
    client = TestClient(app, headers=AUTH_HEADERS)
    payload = {**BASE_PAYLOAD, "session_id": "body-sess-1"}
    first = client.post("/v1/chat/completions", json=payload)
    assert first.headers["X-Backend-Id"] == "node-a"
    preferred[0] = "node-b"

    second = client.post("/v1/chat/completions", json=payload)

    assert second.status_code == 200
    assert second.headers["X-Backend-Id"] == "node-a"


def test_body_session_id_wins_over_session_headers_when_both_are_present():
    preferred = ["node-a"]
    app = _build_gateway(FakeBackend("node-a"), FakeBackend("node-b"), preferred=preferred)
    client = TestClient(app, headers=AUTH_HEADERS)
    client.post("/v1/chat/completions", json={**BASE_PAYLOAD, "session_id": "body-sess"})
    preferred[0] = "node-b"
    client.post(
        "/v1/chat/completions",
        json=BASE_PAYLOAD,
        headers={"X-Session-Id": "header-sess", "x-session-affinity": "header-sess"},
    )

    response = client.post(
        "/v1/chat/completions",
        json={**BASE_PAYLOAD, "session_id": "body-sess"},
        headers={"X-Session-Id": "header-sess", "x-session-affinity": "header-sess"},
    )

    assert response.status_code == 200
    assert response.headers["X-Backend-Id"] == "node-a"


def test_sticky_assignment_survives_gateway_restart(tmp_path):
    sticky_db_path = str(tmp_path / "sticky_sessions.db")
    preferred = ["node-a"]
    app_before = _build_gateway(
        FakeBackend("node-a"),
        FakeBackend("node-b"),
        preferred=preferred,
        sticky_db_path=sticky_db_path,
    )
    # Leaving the block stops the first gateway, which writes its queued bindings to disk.
    with TestClient(app_before, headers=AUTH_HEADERS) as client_before:
        first = client_before.post(
            "/v1/chat/completions", json=BASE_PAYLOAD, headers={"X-Session-Id": "restart-sess"}
        )
    assert first.headers["X-Backend-Id"] == "node-a"

    preferred[0] = "node-b"
    app_after = _build_gateway(
        FakeBackend("node-a"),
        FakeBackend("node-b"),
        preferred=preferred,
        sticky_db_path=sticky_db_path,
    )

    second = TestClient(app_after, headers=AUTH_HEADERS).post(
        "/v1/chat/completions", json=BASE_PAYLOAD, headers={"X-Session-Id": "restart-sess"}
    )

    assert second.status_code == 200
    assert second.headers["X-Backend-Id"] == "node-a"


# Issue #179: dispatch never waits for the sticky-session database on the event loop, so a
# chat with a session is answered while another connection holds that database's write lock.
def test_a_session_chat_is_answered_while_the_sticky_database_is_locked(tmp_path):
    sticky_db_path = str(tmp_path / "sticky_sessions.db")
    app = _build_gateway(
        FakeBackend("node-a"),
        FakeBackend("node-b"),
        preferred=["node-a"],
        sticky_db_path=sticky_db_path,
    )
    lock_holder = sqlite3.connect(sticky_db_path, isolation_level=None)
    lock_holder.execute("BEGIN IMMEDIATE")

    try:
        response = TestClient(app, headers=AUTH_HEADERS).post(
            "/v1/chat/completions", json=BASE_PAYLOAD, headers={"X-Session-Id": "locked-sess"}
        )
    finally:
        lock_holder.execute("ROLLBACK")
        lock_holder.close()

    assert response.status_code == 200
    assert response.headers["X-Backend-Id"] == "node-a"


# Issue #179: session bindings are written after the reply, so a stopping gateway waits for
# the ones still queued; here the write waits for a lock released only after stopping began.
def test_a_stopping_gateway_waits_for_its_queued_session_writes(tmp_path):
    sticky_db_path = str(tmp_path / "sticky_sessions.db")
    app = _build_gateway(
        FakeBackend("node-a"),
        FakeBackend("node-b"),
        preferred=["node-a"],
        sticky_db_path=sticky_db_path,
    )
    lock_holder = sqlite3.connect(sticky_db_path, isolation_level=None, check_same_thread=False)
    lock_holder.execute("BEGIN IMMEDIATE")
    release = threading.Timer(0.3, lock_holder.execute, args=("ROLLBACK",))

    try:
        with TestClient(app, headers=AUTH_HEADERS) as client:
            response = client.post(
                "/v1/chat/completions", json=BASE_PAYLOAD, headers={"X-Session-Id": "stop-sess"}
            )
            release.start()
        with sqlite3.connect(sticky_db_path) as conn:
            rows = conn.execute(
                "SELECT session_id, backend_id FROM sticky_model_sessions"
            ).fetchall()
    finally:
        release.join()
        lock_holder.close()

    assert response.status_code == 200
    assert rows == [("stop-sess", "node-a")]


def test_unhealthy_sticky_node_falls_back_and_recovers_per_failover_spec(tmp_path):
    sticky_db_path = str(tmp_path / "sticky_sessions.db")
    now = [datetime(2026, 12, 15, 0, 0, tzinfo=UTC)]
    preferred = ["node-a"]
    node_a = FakeBackend("node-a", healthy=True)
    node_b = FakeBackend("node-b", healthy=True)
    monitor = HealthMonitor(
        failure_threshold=1, cooldown=timedelta(seconds=30), recovery_threshold=1
    )
    app = _build_gateway(
        node_a,
        node_b,
        preferred=preferred,
        sticky_db_path=sticky_db_path,
        health_monitor=monitor,
        health_clock=lambda: now[0],
    )
    client = TestClient(app, headers=AUTH_HEADERS)
    headers = {"X-Session-Id": "failover-sess"}
    first = client.post("/v1/chat/completions", json=BASE_PAYLOAD, headers=headers)
    assert first.headers["X-Backend-Id"] == "node-a"

    node_a.healthy = False
    client.get("/health/ready")

    fallback = client.post("/v1/chat/completions", json=BASE_PAYLOAD, headers=headers)

    assert fallback.status_code == 200
    assert fallback.headers["X-Backend-Id"] == "node-b"
    assert app.state.router.sticky_backend_for("failover-sess", "test-model") == "node-a"

    preferred[0] = "node-b"
    node_a.healthy = True
    now[0] += timedelta(seconds=31)
    client.get("/health/ready")

    recovered = client.post("/v1/chat/completions", json=BASE_PAYLOAD, headers=headers)

    assert recovered.status_code == 200
    assert recovered.headers["X-Backend-Id"] == "node-a"


# LLHL-161 plan: an alias and the full id are one model, for a session and for a shared prompt.
@pytest.mark.parametrize("session", [{"session_id": "alias-sess"}, {}], ids=["session", "prompt"])
def test_a_chat_by_full_id_follows_the_node_that_served_the_alias(tmp_path, session):
    nodes = {
        f"http://{node_id}.example:8081": FakeNodeClientServer(
            node_id=node_id, active_engine="splash", active_model="qwen4-35b-a3b"
        )
        for node_id in ("node-a", "node-b")
    }
    prompt = {"role": "system", "content": "Judge each place fact and answer in JSON only. " * 6}
    messages = [prompt, {"role": "user", "content": "fact 1"}]
    client, _ = _make_gateway(tmp_path, nodes)

    def served_by(model: str, extra: dict[str, str]) -> str:
        chat = {"model": model, "messages": messages, **extra}
        return client.post("/v1/chat/completions", json=chat).headers["X-Backend-Id"]

    with client:
        # node-b is alone for the first chat; node-a wins every tie once it has joined.
        _announce(client, "node-b", "http://node-b.example:8081")
        by_alias = served_by("qwen4", session)
        _announce(client, "node-a", "http://node-a.example:8081")
        by_full_id = served_by("qwen4-35b-a3b", session)
        unrelated = served_by("qwen4-35b-a3b", {"session_id": "another-sess"})

    assert (by_alias, by_full_id, unrelated) == ("node-b", "node-b", "node-a")
