"""Run the justfile's ``node-token`` recipe against a temporary home folder.

Issue #224 asks for the recipe: the gateway's node token lands in
``~/.config/llm-home-lab/node.token`` with mode 600 and its value is never printed. The security
spec (``docs/specs/20260717-security-and-governance-baseline.md``) records the rest: a token
that is already there stays, and because the gateway and every node share one token, a node
client's token on the same machine (``~/.config/llm-home-lab-client/node.token``) is taken as
it is rather than a second one generated.
"""

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
JUST = shutil.which("just")
pytestmark = pytest.mark.skipif(JUST is None, reason="just is needed to exercise recipes")
TOKEN_FILE = Path(".config/llm-home-lab/node.token")
CLIENT_TOKEN_FILE = Path(".config/llm-home-lab-client/node.token")
# The shape the node client's own recipe writes: 64 hexadecimal characters and a newline.
CLIENT_TOKEN = "5f1c0e9a7b3d4c2e8f6a1b0d9c8e7f6a5b4c3d2e1f0a9b8c7d6e5f4a3b2c1d0e\n"


def _node_token(home: Path) -> subprocess.CompletedProcess[str]:
    assert JUST is not None
    return subprocess.run(
        [JUST, "node-token"],
        cwd=ROOT,
        env={"PATH": os.environ["PATH"], "HOME": str(home)},
        stdin=subprocess.DEVNULL,
        # The usual umask, under which a plain redirect would leave the file readable by everyone.
        umask=0o022,
        text=True,
        capture_output=True,
        timeout=30,
    )


def _own_error(result: subprocess.CompletedProcess[str]) -> str:
    # just adds a line of its own after a failing recipe's output; its wording is just's to change.
    return result.stderr.splitlines()[0]


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True)
    path.write_text(text, encoding="utf-8")


def test_node_token_writes_a_private_file_and_prints_only_its_path(tmp_path: Path) -> None:
    result = _node_token(tmp_path)

    assert result.returncode == 0, result.stderr
    path = tmp_path / TOKEN_FILE
    assert re.fullmatch(r"[0-9a-f]{64}\n", path.read_text(encoding="utf-8"))
    assert path.stat().st_mode & 0o777 == 0o600
    assert result.stdout == f"Wrote {path}\n"
    assert result.stderr == ""


def test_node_token_is_different_in_each_home_folder(tmp_path: Path) -> None:
    first = _node_token(tmp_path / "first")
    second = _node_token(tmp_path / "second")

    assert (first.returncode, second.returncode) == (0, 0), first.stderr + second.stderr
    tokens = {
        (tmp_path / home / TOKEN_FILE).read_text(encoding="utf-8") for home in ("first", "second")
    }
    assert len(tokens) == 2


@pytest.mark.parametrize("client_token", [None, CLIENT_TOKEN], ids=["alone", "beside-client-token"])
def test_node_token_keeps_a_token_that_is_already_there(
    tmp_path: Path, client_token: str | None
) -> None:
    path = tmp_path / TOKEN_FILE
    _write(path, "token-in-use\n")
    path.chmod(0o640)
    if client_token is not None:
        _write(tmp_path / CLIENT_TOKEN_FILE, client_token)

    result = _node_token(tmp_path)

    assert result.returncode == 1
    assert path.read_text(encoding="utf-8") == "token-in-use\n"
    assert path.stat().st_mode & 0o777 == 0o640
    assert result.stdout == ""
    assert _own_error(result) == f"{path} is already there; left as it is"
    assert "token-in-use" not in result.stderr


def test_node_token_takes_the_node_clients_token_instead_of_a_new_one(tmp_path: Path) -> None:
    client_path = tmp_path / CLIENT_TOKEN_FILE
    _write(client_path, CLIENT_TOKEN)

    result = _node_token(tmp_path)

    assert result.returncode == 0, result.stderr
    path = tmp_path / TOKEN_FILE
    assert path.read_text(encoding="utf-8") == CLIENT_TOKEN
    assert path.stat().st_mode & 0o777 == 0o600
    assert client_path.read_text(encoding="utf-8") == CLIENT_TOKEN
    assert result.stdout == f"Wrote {path} with the node client's token from {client_path}\n"
    assert result.stderr == ""


def test_node_token_writes_nothing_when_the_node_clients_token_is_empty(tmp_path: Path) -> None:
    client_path = tmp_path / CLIENT_TOKEN_FILE
    _write(client_path, "\n")

    result = _node_token(tmp_path)

    assert result.returncode == 1
    assert not (tmp_path / TOKEN_FILE).exists()
    assert result.stdout == ""
    assert _own_error(result) == f"{client_path} holds no token; nothing written"
