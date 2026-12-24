import asyncio
import io
import json
import sys
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Lock, Thread

import pytest

from llm_home_lab import ask
from llm_home_lab.client_api_key import ClientKeyError, client_api_key
from llm_home_lab.leases import runner
from llm_home_lab.mcp.gateway_client import GatewayClient
from llm_home_lab.tui import app as dashboard

LEASE_TOKEN = "tok-1"


def _write_key(home: Path, client_id: str, key: str) -> None:
    folder = home / ".config" / "llm-home-lab"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{client_id}.key").write_text(key)


class _Gateway:
    """A gateway on loopback that records the bearer each request carries."""

    def __init__(self) -> None:
        self.seen: list[tuple[str, str, str | None]] = []
        lock = Lock()
        gateway = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: object) -> None:
                pass

            def _answer(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                self.rfile.read(length)
                with lock:
                    gateway.seen.append(
                        (self.command, self.path, self.headers.get("Authorization"))
                    )
                body = gateway.reply(self.command, self.path)
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps(body).encode())

            do_GET = do_POST = do_DELETE = _answer

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.origin = f"http://127.0.0.1:{self._server.server_port}"
        self._thread = Thread(target=self._server.serve_forever, daemon=True)

    def reply(self, method: str, path: str) -> dict[str, object]:
        if (method, path) == ("POST", "/v1/node-leases"):
            return {
                "host_id": "mini-1",
                "holder": "ada",
                "token": LEASE_TOKEN,
                "expires_at": "2026-12-22T10:03:00+00:00",
                "hard_expires_at": "2026-12-22T13:00:00+00:00",
            }
        if path.endswith("/chat/completions"):
            return {"choices": [{"message": {"content": "pong"}}]}
        if path == "/v1/nodes":
            return {"nodes": []}
        return {}

    def bearer_by_request(self) -> dict[tuple[str, str], str | None]:
        return {(method, path): bearer for method, path, bearer in self.seen}

    def __enter__(self) -> "_Gateway":
        self._thread.start()
        return self

    def __exit__(self, *args: object) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join()


@pytest.fixture
def gateway() -> Iterator[_Gateway]:
    with _Gateway() as running:
        yield running


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("ORCHESTRATOR_API_KEY", raising=False)
    monkeypatch.delenv("ORCHESTRATOR_BASE_URL", raising=False)
    return tmp_path


def test_the_environment_key_wins_over_the_key_file(tmp_path):
    _write_key(tmp_path, "llm-ask", "from-file")
    env = {"HOME": str(tmp_path), "ORCHESTRATOR_API_KEY": "from-env"}

    assert client_api_key("llm-ask", env) == "from-env"


def test_the_key_file_is_read_without_its_trailing_newline(tmp_path):
    _write_key(tmp_path, "llm-ask", "from-file\n")

    assert client_api_key("llm-ask", {"HOME": str(tmp_path)}) == "from-file"


def test_each_client_reads_only_the_file_named_after_it(tmp_path):
    _write_key(tmp_path, "llm-home-lab-run", "run-key")

    assert client_api_key("llm-ask", {"HOME": str(tmp_path)}) is None


@pytest.mark.parametrize("content", ["", " \n"])
def test_an_empty_key_file_sends_no_key(tmp_path, content):
    _write_key(tmp_path, "llm-ask", content)

    assert client_api_key("llm-ask", {"HOME": str(tmp_path)}) is None


def test_no_home_and_no_environment_key_sends_no_key():
    assert client_api_key("llm-ask", {}) is None


def test_a_key_file_that_is_not_text_fails_without_quoting_it(tmp_path):
    folder = tmp_path / ".config" / "llm-home-lab"
    folder.mkdir(parents=True)
    (folder / "llm-ask.key").write_bytes(b"secret-\xff-key")

    with pytest.raises(ClientKeyError) as error:
        client_api_key("llm-ask", {"HOME": str(tmp_path)})

    assert str(folder / "llm-ask.key") in str(error.value)
    assert "secret" not in str(error.value)


def test_lease_wrapper_and_wrapped_llm_ask_each_send_their_own_key(gateway, home):
    _write_key(home, "llm-home-lab-run", "run-key")
    _write_key(home, "llm-ask", "ask-key")
    wrapped = [sys.executable, "-c", "from llm_home_lab.ask import main; main()", "ping"]

    code = runner.main(["--base-url", gateway.origin, "--node", "mini-1", "--", *wrapped])

    assert code == 0
    assert gateway.bearer_by_request() == {
        ("POST", "/v1/node-leases"): "Bearer run-key",
        ("POST", f"/lease/{LEASE_TOKEN}/v1/chat/completions"): "Bearer ask-key",
        ("DELETE", "/v1/node-leases"): "Bearer run-key",
    }


def test_an_api_key_flag_still_wins_over_the_lease_wrapper_key_file(gateway, home):
    _write_key(home, "llm-home-lab-run", "run-key")
    argv = ["--base-url", gateway.origin, "--api-key", "flag-key", "--", "true"]

    runner.main(argv)

    assert gateway.bearer_by_request()[("POST", "/v1/node-leases")] == "Bearer flag-key"


def test_lease_wrapper_with_an_unreadable_key_file_stops_before_the_gateway(gateway, home, capsys):
    (home / ".config" / "llm-home-lab" / "llm-home-lab-run.key").mkdir(parents=True)

    with pytest.raises(SystemExit) as stopped:
        runner.main(["--base-url", gateway.origin, "--", "true"])

    assert stopped.value.code == 2
    assert "llm-home-lab-run.key" in capsys.readouterr().err
    assert gateway.seen == []


def test_llm_ask_with_an_unreadable_key_file_reports_one_line(gateway, tmp_path):
    (tmp_path / ".config" / "llm-home-lab" / "llm-ask.key").mkdir(parents=True)
    out, err = io.StringIO(), io.StringIO()
    env = {"HOME": str(tmp_path), "ORCHESTRATOR_BASE_URL": gateway.origin}

    code = ask.run(["ping"], env=env, stdin=io.StringIO(), stdout=out, stderr=err)

    assert code == ask.EXIT_ERROR
    assert err.getvalue().startswith("llm-ask: cannot read API key file ")
    assert err.getvalue().count("\n") == 1
    assert gateway.seen == []


def test_fleet_view_mcp_sends_its_own_key(gateway, tmp_path):
    _write_key(tmp_path, "llm-home-lab-mcp", "mcp-key")
    env = {"HOME": str(tmp_path), "ORCHESTRATOR_BASE_URL": gateway.origin}

    with GatewayClient(env=env) as client:
        client.nodes()

    assert gateway.bearer_by_request() == {("GET", "/v1/nodes"): "Bearer mcp-key"}


# The maintainer asked for the dashboard to take its key from its file, with a key given by hand
# still winning and the key never shown.
@pytest.fixture
def one_poll(monkeypatch, gateway):
    """Run the real dashboard without a terminal and close it after its first request."""

    async def close_after_a_request(pilot):
        async with asyncio.timeout(10):
            while not gateway.seen:
                await pilot.pause(0.01)
        pilot.app.exit()

    run = dashboard.DashboardApp.run
    monkeypatch.setattr(
        dashboard.DashboardApp,
        "run",
        lambda self: run(self, headless=True, auto_pilot=close_after_a_request),
    )


@pytest.mark.parametrize(
    ("env_key", "flags", "sent"),
    [
        pytest.param(None, [], "file-key", id="file"),
        pytest.param("", [], "file-key", id="empty-variable"),
        pytest.param("env-key", [], "env-key", id="variable-wins"),
        pytest.param("env-key", ["--api-key", "flag-key"], "flag-key", id="flag-wins"),
    ],
)
def test_dashboard_finds_its_key(gateway, home, one_poll, monkeypatch, env_key, flags, sent):
    _write_key(home, "tui", "file-key\r\n")
    if env_key is not None:
        monkeypatch.setenv("ORCHESTRATOR_API_KEY", env_key)

    dashboard.run(["--base-url", gateway.origin, *flags])

    assert {bearer for _, _, bearer in gateway.seen} == {f"Bearer {sent}"}


def test_dashboard_with_an_empty_key_file_names_it_and_does_not_open(gateway, home, capsys):
    _write_key(home, "tui", "\n")

    with pytest.raises(SystemExit) as stopped:
        dashboard.run(["--base-url", gateway.origin])

    assert stopped.value.code == 1
    assert "~/.config/llm-home-lab/tui.key" in capsys.readouterr().err
    assert gateway.seen == []


def test_dashboard_with_an_unreadable_key_file_names_it_and_does_not_open(gateway, home, capsys):
    path = home / ".config" / "llm-home-lab" / "tui.key"
    path.mkdir(parents=True)

    with pytest.raises(SystemExit) as stopped:
        dashboard.run(["--base-url", gateway.origin])

    assert stopped.value.code == 1
    assert f"cannot read API key file {path}" in capsys.readouterr().err
    assert gateway.seen == []
