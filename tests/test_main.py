import hashlib
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from llm_home_lab.chat.models import ChatCompletionRequest, Message
from llm_home_lab.main import BACKEND_FACTORIES, _load_alert_evaluator, create_default_app
from llm_home_lab.registry.models import HostCapabilities, HostCapacity, NodeAddress
from llm_home_lab.registry.registry import HostRegistry
from llm_home_lab.routing.models import RoutingCandidate


@pytest.fixture(autouse=True)
def _isolated_host_registry_db(monkeypatch, tmp_path):
    monkeypatch.setenv("ORCHESTRATOR_HOST_REGISTRY_DB_PATH", str(tmp_path / "host_registry.db"))
    monkeypatch.setenv("ORCHESTRATOR_STICKY_SESSIONS_DB_PATH", str(tmp_path / "sticky_sessions.db"))


def test_default_app_registers_no_host_without_lmstudio_base_url(monkeypatch):
    monkeypatch.delenv("LMSTUDIO_BASE_URL", raising=False)
    monkeypatch.delenv("LMSTUDIO_TIMEOUT", raising=False)
    monkeypatch.delenv("LMSTUDIO_MAX_RETRIES", raising=False)

    app = create_default_app()

    hosts = app.state.registry.hosts()
    assert hosts == []


def test_default_app_respects_lmstudio_env_overrides(monkeypatch):
    monkeypatch.setenv("LMSTUDIO_BASE_URL", "http://gpu-box.home:1234")
    monkeypatch.setenv("LMSTUDIO_TIMEOUT", "45")
    monkeypatch.setenv("LMSTUDIO_MAX_RETRIES", "5")

    app = create_default_app()

    hosts = app.state.registry.hosts()
    assert [host.host_id for host in hosts] == ["http://gpu-box.home:1234"]
    assert hosts[0].capabilities.backend_type == "lmstudio"


@pytest.mark.parametrize("position", [0, 3, None])
def test_default_app_preserves_saved_node_order_on_startup(monkeypatch, tmp_path, position):
    base_url = "http://gpu-box.home:1234"
    monkeypatch.setenv("LMSTUDIO_BASE_URL", base_url)
    monkeypatch.setenv("LMSTUDIO_CONTEXT_WINDOW", "16384")
    monkeypatch.setenv("ORCHESTRATOR_AUTH_ENABLED", "false")
    registry = HostRegistry(str(tmp_path / "host_registry.db"))
    for host_id, saved_position in [(base_url, position), ("other", 4)]:
        registry.register(
            host_id,
            HostCapabilities(
                backend_type="lmstudio",
                context_window=8192,
                base_url=host_id,
                position=saved_position,
            ),
            HostCapacity(max_concurrent_requests=1),
            at=datetime.now(UTC),
        )

    for _ in range(2):
        app = create_default_app()
        host = app.state.registry.get(base_url)
        assert host.capabilities.position == position
        assert host.capabilities.context_window == 16384
        persisted = HostRegistry(str(tmp_path / "host_registry.db"))
        assert persisted.get(base_url).capabilities.position == position
        response = TestClient(app).get("/v1/nodes")
        assert response.status_code == 200
        expected_order = [base_url, "other"] if position is not None else ["other", base_url]
        assert [node["host_id"] for node in response.json()["nodes"]] == expected_order


def test_default_app_startup_keeps_operator_addresses_on_the_configured_node(monkeypatch, tmp_path):
    base_url = "http://gpu-box.home:1234"
    tailscale_url = "http://gpu-box.tail1234.ts.net:1234"
    monkeypatch.setenv("LMSTUDIO_BASE_URL", base_url)
    monkeypatch.setenv("ORCHESTRATOR_AUTH_ENABLED", "false")

    first = TestClient(create_default_app())
    response = first.patch(
        f"/v1/nodes/{base_url}",
        json={"addresses": [{"url": tailscale_url, "network_type": "tailscale"}]},
    )
    assert response.status_code == 200

    # A second startup over the same database must not erase the operator entry.
    app = create_default_app()

    host = app.state.registry.get(base_url)
    assert host.capabilities.addresses == [
        NodeAddress(url=tailscale_url, network_type="tailscale", origin="operator")
    ]
    listing = TestClient(app).get("/v1/nodes").json()["nodes"]
    assert listing[0]["addresses"] == [
        {"url": tailscale_url, "network_type": "tailscale", "origin": "operator"}
    ]
    persisted = HostRegistry(str(tmp_path / "host_registry.db"))
    assert persisted.get(base_url).capabilities.addresses == host.capabilities.addresses


def test_default_app_uses_a_120_second_dispatch_wait_timeout_by_default(monkeypatch):
    monkeypatch.delenv("ORCHESTRATOR_DISPATCH_WAIT_TIMEOUT_S", raising=False)

    app = create_default_app()

    assert app.state.dispatch_wait_timeout == 120.0


def test_default_app_respects_dispatch_wait_timeout_env_override(monkeypatch):
    monkeypatch.setenv("ORCHESTRATOR_DISPATCH_WAIT_TIMEOUT_S", "90")

    app = create_default_app()

    assert app.state.dispatch_wait_timeout == 90.0


def test_lmstudio_backend_factory_has_a_generous_finite_gap_timeout_by_default(monkeypatch):
    monkeypatch.delenv("LMSTUDIO_TIMEOUT", raising=False)
    caps = HostCapabilities(backend_type="lmstudio", context_window=8192, base_url="http://x:1234")

    backend = BACKEND_FACTORIES["lmstudio"](caps)

    assert backend.timeout == 1800.0


@pytest.mark.parametrize("sentinel", ["", "0", "none", "NONE"])
def test_lmstudio_backend_factory_treats_zero_and_none_as_unbounded(monkeypatch, sentinel):
    monkeypatch.setenv("LMSTUDIO_TIMEOUT", sentinel)
    caps = HostCapabilities(backend_type="lmstudio", context_window=8192, base_url="http://x:1234")

    backend = BACKEND_FACTORIES["lmstudio"](caps)

    assert backend.timeout is None


def test_lmstudio_backend_factory_respects_gap_timeout_env_override(monkeypatch):
    monkeypatch.setenv("LMSTUDIO_TIMEOUT", "45")
    caps = HostCapabilities(backend_type="lmstudio", context_window=8192, base_url="http://x:1234")

    backend = BACKEND_FACTORIES["lmstudio"](caps)

    assert backend.timeout == 45.0


def test_llamaserver_backend_factory_has_a_generous_finite_gap_timeout_by_default(monkeypatch):
    monkeypatch.delenv("LLAMASERVER_TIMEOUT", raising=False)
    caps = HostCapabilities(
        backend_type="llamaserver", context_window=8192, base_url="http://x:8080"
    )

    backend = BACKEND_FACTORIES["llamaserver"](caps)

    assert backend.timeout == 1800.0


def test_llamaserver_backend_factory_respects_gap_timeout_env_override(monkeypatch):
    monkeypatch.setenv("LLAMASERVER_TIMEOUT", "45")
    caps = HostCapabilities(
        backend_type="llamaserver", context_window=8192, base_url="http://x:8080"
    )

    backend = BACKEND_FACTORIES["llamaserver"](caps)

    assert backend.timeout == 45.0


def test_lmstudio_backend_factory_uses_a_10_second_connect_timeout_by_default(monkeypatch):
    monkeypatch.delenv("LMSTUDIO_CONNECT_TIMEOUT", raising=False)
    caps = HostCapabilities(backend_type="lmstudio", context_window=8192, base_url="http://x:1234")

    backend = BACKEND_FACTORIES["lmstudio"](caps)

    assert backend.connect_timeout == 10.0


def test_lmstudio_backend_factory_respects_connect_timeout_env_override(monkeypatch):
    monkeypatch.setenv("LMSTUDIO_CONNECT_TIMEOUT", "3")
    caps = HostCapabilities(backend_type="lmstudio", context_window=8192, base_url="http://x:1234")

    backend = BACKEND_FACTORIES["lmstudio"](caps)

    assert backend.connect_timeout == 3.0


def test_llamaserver_backend_factory_uses_a_10_second_connect_timeout_by_default(monkeypatch):
    monkeypatch.delenv("LLAMASERVER_CONNECT_TIMEOUT", raising=False)
    caps = HostCapabilities(
        backend_type="llamaserver", context_window=8192, base_url="http://x:8080"
    )

    backend = BACKEND_FACTORIES["llamaserver"](caps)

    assert backend.connect_timeout == 10.0


def test_llamaserver_backend_factory_respects_connect_timeout_env_override(monkeypatch):
    monkeypatch.setenv("LLAMASERVER_CONNECT_TIMEOUT", "3")
    caps = HostCapabilities(
        backend_type="llamaserver", context_window=8192, base_url="http://x:8080"
    )

    backend = BACKEND_FACTORIES["llamaserver"](caps)

    assert backend.connect_timeout == 3.0


def test_lmstudio_backend_factory_uses_a_10_second_health_timeout_by_default(monkeypatch):
    monkeypatch.delenv("LMSTUDIO_HEALTH_TIMEOUT", raising=False)
    caps = HostCapabilities(backend_type="lmstudio", context_window=8192, base_url="http://x:1234")

    backend = BACKEND_FACTORIES["lmstudio"](caps)

    assert backend.health_timeout == 10.0


def test_lmstudio_backend_factory_respects_health_timeout_env_override(monkeypatch):
    monkeypatch.setenv("LMSTUDIO_HEALTH_TIMEOUT", "3")
    caps = HostCapabilities(backend_type="lmstudio", context_window=8192, base_url="http://x:1234")

    backend = BACKEND_FACTORIES["lmstudio"](caps)

    assert backend.health_timeout == 3.0


def test_llamaserver_backend_factory_uses_a_10_second_health_timeout_by_default(monkeypatch):
    monkeypatch.delenv("LLAMASERVER_HEALTH_TIMEOUT", raising=False)
    caps = HostCapabilities(
        backend_type="llamaserver", context_window=8192, base_url="http://x:8080"
    )

    backend = BACKEND_FACTORIES["llamaserver"](caps)

    assert backend.health_timeout == 10.0


def test_llamaserver_backend_factory_respects_health_timeout_env_override(monkeypatch):
    monkeypatch.setenv("LLAMASERVER_HEALTH_TIMEOUT", "3")
    caps = HostCapabilities(
        backend_type="llamaserver", context_window=8192, base_url="http://x:8080"
    )

    backend = BACKEND_FACTORIES["llamaserver"](caps)

    assert backend.health_timeout == 3.0


def test_default_app_uses_lms_binary_by_default(monkeypatch):
    monkeypatch.delenv("ORCHESTRATOR_LMS_BINARY_PATH", raising=False)

    app = create_default_app()

    assert app.state.external_load_probe.probe_for("lmstudio").lms_binary == "lms"


def test_default_app_respects_lms_binary_path_env_override(monkeypatch):
    monkeypatch.setenv("ORCHESTRATOR_LMS_BINARY_PATH", "/opt/lms/lms")

    app = create_default_app()

    assert app.state.external_load_probe.probe_for("lmstudio").lms_binary == "/opt/lms/lms"


# Issue #179: a poll round starts more than one interval after the last, so the `lms ps` result
# must be kept longer than that interval for the next round to reuse it.
def test_default_app_keeps_the_lms_load_for_two_health_poll_intervals(monkeypatch):
    monkeypatch.delenv("ORCHESTRATOR_EXTERNAL_LOAD_PROBE_INTERVAL_S", raising=False)
    monkeypatch.setenv("ORCHESTRATOR_HEALTH_POLL_INTERVAL_S", "7")

    app = create_default_app()

    assert app.state.external_load_probe.probe_for("lmstudio").cache_ttl.total_seconds() == 14.0
    assert app.state.external_load_probe.probe_for("llamaserver").cache_ttl.total_seconds() == 2.0


def test_default_app_respects_external_load_probe_interval_env_override(monkeypatch):
    monkeypatch.setenv("ORCHESTRATOR_EXTERNAL_LOAD_PROBE_INTERVAL_S", "30")

    app = create_default_app()

    assert app.state.external_load_probe.probe_for("lmstudio").cache_ttl.total_seconds() == 30.0
    assert app.state.external_load_probe.probe_for("llamaserver").cache_ttl.total_seconds() == 30.0


def test_default_app_has_auth_enabled_by_default(monkeypatch):
    monkeypatch.delenv("ORCHESTRATOR_AUTH_ENABLED", raising=False)

    app = create_default_app()

    assert app.state.auth_enabled is True


def test_default_app_disables_auth_when_env_var_is_false(monkeypatch):
    monkeypatch.setenv("ORCHESTRATOR_AUTH_ENABLED", "false")

    app = create_default_app()

    assert app.state.auth_enabled is False


def test_default_app_exposes_gateway_and_health_routes():
    app = create_default_app()

    paths = {route.path for route in app.routes}

    assert "/v1/chat/completions" in paths
    assert "/health/live" in paths
    assert "/health/ready" in paths


def test_default_app_exposes_metrics_and_alerts_routes(monkeypatch):
    monkeypatch.delenv("ORCHESTRATOR_ALERT_RULES_FILE", raising=False)

    app = create_default_app()

    paths = {route.path for route in app.routes}

    assert "/metrics" in paths
    assert "/v1/alerts" in paths


def test_the_committed_default_alert_rules_file_parses_without_error(monkeypatch):
    monkeypatch.delenv("ORCHESTRATOR_ALERT_RULES_FILE", raising=False)

    evaluator = _load_alert_evaluator()

    assert evaluator.current_state() == []


def test_a_missing_alert_rules_file_yields_an_empty_evaluator_not_a_crash(monkeypatch, tmp_path):
    monkeypatch.setenv("ORCHESTRATOR_ALERT_RULES_FILE", str(tmp_path / "does-not-exist.json"))

    evaluator = _load_alert_evaluator()

    assert evaluator.current_state() == []


@pytest.mark.parametrize(
    "backend_type,prefix", [("lmstudio", "LMSTUDIO"), ("llamaserver", "LLAMASERVER")]
)
@pytest.mark.parametrize("sentinel", ["", "0", "none", "NONE"])
def test_explicit_unbounded_read_keeps_other_transport_phases_finite(
    monkeypatch, backend_type, prefix, sentinel
):
    monkeypatch.setenv(f"{prefix}_TIMEOUT", sentinel)
    for phase in ("CONNECT", "POOL", "WRITE"):
        monkeypatch.delenv(f"{prefix}_{phase}_TIMEOUT", raising=False)
    caps = HostCapabilities(backend_type=backend_type, context_window=8192, base_url="http://fake")
    backend = BACKEND_FACTORIES[backend_type](caps)

    timeouts = backend._client.timeout

    assert timeouts.read is None
    assert timeouts.connect == 10
    assert timeouts.pool == 10
    assert timeouts.write == 60


@pytest.mark.parametrize(
    "backend_type,prefix", [("lmstudio", "LMSTUDIO"), ("llamaserver", "LLAMASERVER")]
)
def test_pool_and_write_bounds_can_be_tuned_independently(monkeypatch, backend_type, prefix):
    monkeypatch.setenv(f"{prefix}_TIMEOUT", "1800")
    monkeypatch.setenv(f"{prefix}_POOL_TIMEOUT", "3")
    monkeypatch.setenv(f"{prefix}_WRITE_TIMEOUT", "90")
    caps = HostCapabilities(backend_type=backend_type, context_window=8192, base_url="http://fake")

    backend = BACKEND_FACTORIES[backend_type](caps)

    assert backend._client.timeout.read == 1800
    assert backend._client.timeout.pool == 3
    assert backend._client.timeout.write == 90


def test_default_app_refuses_a_body_over_the_configured_limit(monkeypatch):
    monkeypatch.setenv("ORCHESTRATOR_AUTH_ENABLED", "false")
    monkeypatch.setenv("ORCHESTRATOR_MAX_REQUEST_BODY_BYTES", "16")
    client = TestClient(create_default_app())

    at_limit = client.post("/v1/nodes/register", content=b"x" * 16)
    over_limit = client.post("/v1/nodes/register", content=b"x" * 17)

    assert (at_limit.status_code, over_limit.status_code) == (400, 413)


def test_default_app_refuses_a_body_limit_below_one_byte_when_it_is_created(monkeypatch):
    monkeypatch.setenv("ORCHESTRATOR_MAX_REQUEST_BODY_BYTES", "0")

    with pytest.raises(ValueError, match="max_body_bytes"):
        create_default_app()


def test_default_app_persists_sticky_sessions_across_restarts(monkeypatch, tmp_path):
    sticky_db = tmp_path / "custom_sticky.db"
    monkeypatch.setenv("ORCHESTRATOR_STICKY_SESSIONS_DB_PATH", str(sticky_db))
    first_app = create_default_app()
    fake_backend = type("FakeBackend", (), {"backend_id": "node-1"})()
    first_app.state.router.select_backend(
        ChatCompletionRequest(model="test-model", messages=[Message(role="user", content="hi")]),
        [RoutingCandidate(backend=fake_backend, latency_ms=1.0, context_window=8192)],
        session_id="sess-main",
    )

    restarted_app = create_default_app()

    assert restarted_app.state.router.sticky_backend_for("sess-main", "test-model") == "node-1"


@pytest.fixture
def captured_floor(monkeypatch):
    import llm_home_lab.main as main_module

    monkeypatch.setenv("ORCHESTRATOR_AUTH_ENABLED", "true")

    seen: dict[str, int] = {}
    real_create_app = main_module.create_app

    def spy(*args, **kwargs):
        seen["min_default_model_nodes"] = kwargs["min_default_model_nodes"]
        return real_create_app(*args, **kwargs)

    monkeypatch.setattr(main_module, "create_app", spy)
    return seen


def test_legacy_min_curation_nodes_sets_floor_and_warns(monkeypatch, caplog, captured_floor):
    monkeypatch.delenv("ORCHESTRATOR_MIN_DEFAULT_MODEL_NODES", raising=False)
    monkeypatch.setenv("ORCHESTRATOR_MIN_CURATION_NODES", "2")

    with caplog.at_level("WARNING", logger="llm_home_lab.main"):
        create_default_app()

    assert captured_floor["min_default_model_nodes"] == 2
    assert [record.getMessage() for record in caplog.records] == [
        "ORCHESTRATOR_MIN_CURATION_NODES is deprecated and will be removed; rename it to "
        "ORCHESTRATOR_MIN_DEFAULT_MODEL_NODES "
        "(when both are set, ORCHESTRATOR_MIN_DEFAULT_MODEL_NODES wins)"
    ]


def test_new_min_default_model_nodes_sets_floor_without_warning(
    monkeypatch, caplog, captured_floor
):
    monkeypatch.delenv("ORCHESTRATOR_MIN_CURATION_NODES", raising=False)
    monkeypatch.setenv("ORCHESTRATOR_MIN_DEFAULT_MODEL_NODES", "2")

    with caplog.at_level("WARNING", logger="llm_home_lab.main"):
        create_default_app()

    assert captured_floor["min_default_model_nodes"] == 2
    assert not [record for record in caplog.records if record.levelname == "WARNING"]


@pytest.mark.parametrize(("new", "legacy", "expected"), [("2", "0", 2), ("0", "3", 0)])
def test_new_name_wins_when_both_are_set(
    monkeypatch, caplog, captured_floor, new, legacy, expected
):
    monkeypatch.setenv("ORCHESTRATOR_MIN_DEFAULT_MODEL_NODES", new)
    monkeypatch.setenv("ORCHESTRATOR_MIN_CURATION_NODES", legacy)

    with caplog.at_level("WARNING", logger="llm_home_lab.main"):
        create_default_app()

    assert captured_floor["min_default_model_nodes"] == expected
    assert any(
        "ORCHESTRATOR_MIN_CURATION_NODES is deprecated" in r.getMessage() for r in caplog.records
    )


@pytest.fixture
def served(monkeypatch):
    """The keyword arguments run() passes to uvicorn.run, recorded instead of serving."""
    import uvicorn

    calls: list[dict[str, object]] = []
    monkeypatch.setattr(uvicorn, "run", lambda app, **kwargs: calls.append(kwargs))
    return calls


def _start_settings(monkeypatch, *, auth: str, host: str | None, node_token: str | None) -> None:
    monkeypatch.setenv("ORCHESTRATOR_AUTH_ENABLED", auth)
    if host is None:
        monkeypatch.delenv("ORCHESTRATOR_HOST", raising=False)
    else:
        monkeypatch.setenv("ORCHESTRATOR_HOST", host)
    if node_token is None:
        monkeypatch.delenv("LLM_HOME_LAB_NODE_TOKEN", raising=False)
    else:
        monkeypatch.setenv("LLM_HOME_LAB_NODE_TOKEN", node_token)


def test_gateway_listens_on_loopback_when_orchestrator_host_is_unset(monkeypatch, served):
    from llm_home_lab.main import run

    _start_settings(monkeypatch, auth="false", host=None, node_token="node-token")

    run()

    assert [call["host"] for call in served] == ["127.0.0.1"]


@pytest.mark.parametrize("host", ["0.0.0.0", "192.168.1.20", "::", "gateway.home"])
def test_gateway_refuses_to_start_with_auth_off_a_non_loopback_host_and_a_node_token(
    monkeypatch, served, host
):
    from llm_home_lab.main import run

    _start_settings(monkeypatch, auth="false", host=host, node_token="node-token")

    with pytest.raises(SystemExit) as refused:
        run()

    message = str(refused.value.code)
    assert "ORCHESTRATOR_AUTH_ENABLED" in message
    assert f"ORCHESTRATOR_HOST={host}" in message
    assert "LLM_HOME_LAB_NODE_TOKEN" in message
    assert served == []


@pytest.mark.parametrize(
    ("auth", "host", "node_token", "bound"),
    [
        ("false", "127.0.0.1", "node-token", "127.0.0.1"),
        ("false", "localhost", "node-token", "127.0.0.1"),
        ("true", "localhost", "node-token", "localhost"),
        ("false", "localhost", None, "localhost"),
        ("false", "::1", "node-token", "::1"),
        ("true", "0.0.0.0", "node-token", "0.0.0.0"),
        ("false", "0.0.0.0", None, "0.0.0.0"),
    ],
)
def test_gateway_starts_on_orchestrator_host_unless_all_three_settings_are_unsafe(
    monkeypatch, served, auth, host, node_token, bound
):
    from llm_home_lab.main import run

    _start_settings(monkeypatch, auth=auth, host=host, node_token=node_token)

    run()

    assert [call["host"] for call in served] == [bound]


def test_refused_start_exits_before_opening_any_database(tmp_path):
    env = {
        **os.environ,
        "ORCHESTRATOR_AUTH_ENABLED": "false",
        "ORCHESTRATOR_HOST": "0.0.0.0",
        "LLM_HOME_LAB_NODE_TOKEN": "node-token",
        "ORCHESTRATOR_HOST_REGISTRY_DB_PATH": str(tmp_path / "host_registry.db"),
        "ORCHESTRATOR_STICKY_SESSIONS_DB_PATH": str(tmp_path / "sticky_sessions.db"),
        # An unusable port makes a start that slips past the check fail before it listens.
        "ORCHESTRATOR_PORT": "not-a-port",
    }

    result = subprocess.run(
        [sys.executable, "-m", "llm_home_lab.main"],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert result.returncode == 1
    assert "Refusing to start" in result.stderr
    assert list(tmp_path.iterdir()) == []


@contextmanager
def _started_gateway(cwd: Path, env: dict[str, str]) -> Iterator[tuple[str, list[str]]]:
    """The gateway run as `python -m llm_home_lab.main`, its base URL and its output lines.

    Stdout and stderr arrive together in the list, which is complete once the block exits.
    """
    process = subprocess.Popen(
        [sys.executable, "-m", "llm_home_lab.main"],
        cwd=cwd,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    lines: list[str] = []
    ports: list[int] = []
    listening = threading.Event()

    def read() -> None:
        assert process.stdout is not None
        for line in process.stdout:
            lines.append(line)
            # Started on port 0, the gateway listens on a free port that uvicorn names here.
            started = re.search(r"Uvicorn running on http://127\.0\.0\.1:(\d+)", line)
            if started:
                ports.append(int(started.group(1)))
                listening.set()
        listening.set()

    reader = threading.Thread(target=read, daemon=True)
    reader.start()
    try:
        listening.wait(timeout=60)
        assert ports, "the gateway did not start:\n" + "".join(lines)
        yield f"http://127.0.0.1:{ports[0]}", lines
    finally:
        process.terminate()
        try:
            process.wait(timeout=30)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
        reader.join(timeout=30)


def _gateway_env(tmp_path: Path, settings: dict[str, str]) -> dict[str, str]:
    """The environment for `_started_gateway`: ``settings`` on 127.0.0.1, port 0 and databases
    under ``tmp_path``. Gateway settings in the caller's own environment are left out, so a
    developer's shell cannot change what the started gateway does."""
    env = {
        name: value
        for name, value in os.environ.items()
        if not name.startswith(("ORCHESTRATOR_", "LMSTUDIO_", "LLM_HOME_LAB_"))
    }
    env.update(
        {
            "ORCHESTRATOR_HOST": "127.0.0.1",
            "ORCHESTRATOR_PORT": "0",
            "ORCHESTRATOR_HOST_REGISTRY_DB_PATH": str(tmp_path / "host_registry.db"),
            "ORCHESTRATOR_STICKY_SESSIONS_DB_PATH": str(tmp_path / "sticky_sessions.db"),
            **settings,
        }
    )
    return env


def _wait_for_line(output: list[str], pattern: str, timeout: float = 30) -> str:
    """The first line of a started gateway's output that matches ``pattern``, waiting for it.

    Lines written by background work, such as the health poller, arrive after the request
    that caused them has already been answered.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        for line in list(output):
            if re.search(pattern, line):
                return line.rstrip()
        time.sleep(0.05)
    raise AssertionError(f"no line matching {pattern!r} in:\n" + "".join(output))


def test_started_gateway_writes_audit_lines_for_allowed_and_refused_requests(tmp_path):
    # docs/security-baseline.md#audit-logging: each authorization decision is one
    # llm_home_lab.audit line in the output of a gateway started by `llm-home-lab`.
    chat_key = "chat-key-of-the-audit-output-test"
    keys_file = tmp_path / "api_keys.json"
    keys_file.write_text(
        json.dumps(
            {
                "clients": [
                    {
                        "client_id": "agents",
                        "role": "chat",
                        "allowed_path_prefixes": ["/v1/"],
                        "keys": [
                            {
                                "key_sha256": hashlib.sha256(chat_key.encode()).hexdigest(),
                                "expires_at": None,
                            }
                        ],
                    }
                ]
            }
        )
    )
    keys_file.chmod(0o600)
    env = _gateway_env(
        tmp_path,
        {"ORCHESTRATOR_AUTH_ENABLED": "true", "ORCHESTRATOR_API_KEYS_FILE": str(keys_file)},
    )

    with _started_gateway(tmp_path, env) as (base_url, output):
        httpx.get(f"{base_url}/v1/nodes", headers={"Authorization": f"Bearer {chat_key}"})
        httpx.get(f"{base_url}/v1/nodes")

    audit_lines = [line.rstrip() for line in output if " outcome=" in line]
    assert len(audit_lines) == 2, "".join(output)
    assert audit_lines[0].endswith(
        "client_id=agents method=GET path=/v1/nodes outcome=allowed reason=ok"
    )
    assert audit_lines[1].endswith(
        "client_id=unknown method=GET path=/v1/nodes outcome=blocked reason=missing_token"
    )


def test_started_gateway_writes_one_request_line_per_request(tmp_path):
    # docs/specs/20260711-health-and-telemetry-baseline.md, "Request logging": every request,
    # health checks included, is one llm_home_lab.access line carrying its request id, method,
    # path, status and latency.
    env = _gateway_env(tmp_path, {"ORCHESTRATOR_AUTH_ENABLED": "true"})

    with _started_gateway(tmp_path, env) as (base_url, output):
        httpx.get(f"{base_url}/health/live", headers={"X-Request-ID": "request-line-test"})

    request_lines = [line.rstrip() for line in output if "request_id=request-line-test " in line]
    assert len(request_lines) == 1, "".join(output)
    assert re.search(
        r"request_id=request-line-test method=GET path=/health/live status=200 "
        r"latency_ms=\d+\.\d{2}$",
        request_lines[0],
    )


def test_started_gateway_writes_health_and_alert_transition_lines(tmp_path):
    # docs/specs/20260717-failover-and-health-policy.md, "Failover events": each health
    # transition is one llm_home_lab.health line. docs/specs/20260719-monitoring-slos-and-
    # alerting.md: each alert firing or resolving is one llm_home_lab.alerts line.
    committed_alert_rules = Path(__file__).resolve().parent.parent / "config" / "alert_rules.json"
    availability_rule = next(
        rule
        for rule in json.loads(committed_alert_rules.read_text())["rules"]
        if rule["metric"] == "availability"
    )
    # A port released before the gateway starts refuses connections at once. One still held
    # without listening would not do: macOS drops connections to it until the connect times
    # out, about 8 s per health probe.
    with socket.socket() as released:
        released.bind(("127.0.0.1", 0))
        lmstudio_url = f"http://127.0.0.1:{released.getsockname()[1]}"
    env = _gateway_env(
        tmp_path,
        {
            "ORCHESTRATOR_AUTH_ENABLED": "true",
            "LMSTUDIO_BASE_URL": lmstudio_url,
            # A path with no program behind it, so the load probe never starts LM Studio's own
            # `lms` command on a machine that has it.
            "ORCHESTRATOR_LMS_BINARY_PATH": str(tmp_path / "lms-not-installed"),
            "ORCHESTRATOR_HEALTH_POLL_INTERVAL_S": "0.2",
            "ORCHESTRATOR_ALERT_RULES_FILE": str(committed_alert_rules),
        },
    )

    # The poller marks the unreachable host unhealthy, the 503 readiness answer that follows
    # is the only request, and the next poll round finds availability at zero.
    with _started_gateway(tmp_path, env) as (base_url, output):
        health_line = _wait_for_line(output, r"backend_id=\S+ from_healthy=")
        httpx.get(f"{base_url}/health/ready")
        alert_line = _wait_for_line(output, r"rule=\S+ severity=")

    assert re.search(
        rf"backend_id={re.escape(lmstudio_url)} from_healthy=True to_healthy=False at=\S+$",
        health_line,
    )
    assert alert_line.endswith(
        f"rule={availability_rule['name']} severity={availability_rule['severity']} "
        f"state=firing value=0.00 threshold={availability_rule['threshold_value']:.2f} "
        f"runbook={availability_rule['runbook_url']}"
    )
