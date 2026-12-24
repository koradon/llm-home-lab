"""Run the justfile's ``start`` recipe with trial secrets and a stand-in for ``uv``.

The maintainer asked for ``just start`` to pick up the node token and the API keys on its own
when their files exist, and to start as before when they do not. The security spec
(``docs/specs/20260717-security-and-governance-baseline.md``) records the rules. ``uv`` is the
recipe's boundary: the stand-in writes down the arguments and environment it is started with.
"""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
JUST = shutil.which("just")
pytestmark = pytest.mark.skipif(JUST is None, reason="just is needed to exercise recipes")
# The shape `just node-token` writes: 64 hexadecimal characters and a newline.
TOKEN = "5f1c0e9a7b3d4c2e8f6a1b0d9c8e7f6a5b4c3d2e1f0a9b8c7d6e5f4a3b2c1d0e"
SETTINGS = (
    "ORCHESTRATOR_AUTH_ENABLED",
    "ORCHESTRATOR_HOST",
    "LLM_HOME_LAB_NODE_TOKEN",
)


class Checkout:
    """A copy of the justfile, so a developer's own config/api_keys.json is never seen."""

    def __init__(self, root: Path) -> None:
        self.root = root / "checkout"
        self.home = root / "home"
        self.bin = root / "bin"
        self.seen = root / "seen.json"
        for folder in (self.root, self.home, self.bin):
            folder.mkdir()
        shutil.copy(ROOT / "justfile", self.root)
        uv = self.bin / "uv"
        # A shebang cannot name an interpreter whose path holds a space, so sh starts Python.
        uv.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$0.py" "$@"\n', encoding="utf-8")
        (self.bin / "uv.py").write_text(
            "import json, os, sys\n"
            f"with open({str(self.seen)!r}, 'w') as out:\n"
            "    json.dump({'args': sys.argv[1:], 'env': dict(os.environ)}, out)\n",
            encoding="utf-8",
        )
        uv.chmod(0o700)

    def add_token(self, text: str = f"{TOKEN}\n") -> Path:
        path = self.home / ".config/llm-home-lab/node.token"
        path.parent.mkdir(parents=True)
        path.write_text(text, encoding="utf-8")
        path.chmod(0o600)
        return path

    def add_keys(self) -> None:
        path = self.root / "config/api_keys.json"
        path.parent.mkdir()
        path.write_text('{"clients": []}', encoding="utf-8")

    def start(self, **env: str) -> subprocess.CompletedProcess[str]:
        assert JUST is not None
        return subprocess.run(
            [JUST, "start"],
            cwd=self.root,
            env={
                "PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}",
                "HOME": str(self.home),
                **env,
            },
            stdin=subprocess.DEVNULL,
            text=True,
            capture_output=True,
            timeout=30,
        )

    def settings(self) -> tuple[str | None, ...]:
        env = json.loads(self.seen.read_text(encoding="utf-8"))["env"]
        return tuple(env.get(name) for name in SETTINGS)


@pytest.fixture
def checkout(tmp_path: Path) -> Checkout:
    return Checkout(tmp_path)


@pytest.mark.parametrize(
    ("token", "keys", "expected"),
    [
        pytest.param(False, False, ("false", None, None), id="no-files"),
        pytest.param(True, True, ("true", "0.0.0.0", TOKEN), id="token-and-keys"),
        pytest.param(False, True, ("true", None, None), id="keys-only"),
        pytest.param(True, False, ("false", None, TOKEN), id="token-only"),
    ],
)
def test_start_uses_the_files_that_exist(
    checkout: Checkout, token: bool, keys: bool, expected: tuple[str | None, ...]
) -> None:
    if token:
        checkout.add_token()
    if keys:
        checkout.add_keys()

    result = checkout.start()

    assert result.returncode == 0, result.stderr
    assert checkout.settings() == expected


def test_start_never_shows_the_token_or_passes_it_as_an_argument(checkout: Checkout) -> None:
    checkout.add_token()
    checkout.add_keys()

    result = checkout.start()

    assert result.returncode == 0, result.stderr
    assert TOKEN not in result.stdout + result.stderr
    assert json.loads(checkout.seen.read_text(encoding="utf-8"))["args"] == ["run", "llm-home-lab"]


@pytest.mark.parametrize(
    ("env", "expected"),
    [
        pytest.param({"ORCHESTRATOR_AUTH_ENABLED": "false"}, ("false", None, TOKEN), id="auth-off"),
        pytest.param(
            {"ORCHESTRATOR_HOST": "127.0.0.1"}, ("true", "127.0.0.1", TOKEN), id="loopback"
        ),
        pytest.param(
            {"LLM_HOME_LAB_NODE_TOKEN": "exported"}, ("true", "0.0.0.0", "exported"), id="token"
        ),
        pytest.param({"LLM_HOME_LAB_NODE_TOKEN": ""}, ("true", None, ""), id="no-token"),
    ],
)
def test_an_exported_setting_wins_over_the_files(
    checkout: Checkout, env: dict[str, str], expected: tuple[str | None, ...]
) -> None:
    checkout.add_token()
    checkout.add_keys()

    result = checkout.start(**env)

    assert result.returncode == 0, result.stderr
    assert checkout.settings() == expected


def test_start_reads_keys_from_the_configured_file(checkout: Checkout, tmp_path: Path) -> None:
    keys = tmp_path / "keys.json"
    keys.write_text('{"clients": []}', encoding="utf-8")

    result = checkout.start(ORCHESTRATOR_API_KEYS_FILE=str(keys))

    assert result.returncode == 0, result.stderr
    assert checkout.settings() == ("true", None, None)


def test_start_stops_when_the_token_file_holds_no_token(checkout: Checkout) -> None:
    path = checkout.add_token("\n")

    result = checkout.start()

    assert result.returncode == 1
    assert not checkout.seen.exists()
    assert f"{path} holds no token; gateway not started" in result.stderr


def test_start_stops_when_the_token_file_cannot_be_read(checkout: Checkout) -> None:
    path = checkout.add_token()
    path.chmod(0)
    if os.access(path, os.R_OK):
        pytest.skip("this user reads files of any mode")

    result = checkout.start()

    assert result.returncode != 0
    assert not checkout.seen.exists()
