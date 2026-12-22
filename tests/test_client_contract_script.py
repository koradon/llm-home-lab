"""``scripts/client_contract.py``: the drift check and update of the node client contract copy.

A local git repository stands in for the client repository.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "client_contract.py"
GIT_IDENTITY = ("-c", "user.name=Contract Test", "-c", "user.email=contract-test@example.invalid")


class _Client:
    """A throwaway client repository with a contract and fixture files."""

    def __init__(self, root: Path) -> None:
        self.root = root
        root.mkdir()
        self._git("init", "--quiet", "-b", "main")

    def _git(self, *args: str) -> str:
        completed = subprocess.run(
            ["git", *GIT_IDENTITY, *args], cwd=self.root, check=True, capture_output=True
        )
        return completed.stdout.decode().strip()

    def write(self, path: str, content: str) -> None:
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content)

    def remove(self, path: str) -> None:
        (self.root / path).unlink()

    def commit(self) -> str:
        self._git("add", "--all")
        self._git("commit", "--quiet", "-m", "fixtures")
        return self._git("rev-parse", "HEAD")


@pytest.fixture
def client(tmp_path: Path) -> _Client:
    repository = _Client(tmp_path / "client")
    repository.write("contract/openapi-v1.json", '{"openapi": "3.1.0"}\n')
    repository.write("tests/fixtures/node_status.200.json", '{"status": "200"}\n')
    repository.write("tests/fixtures/node_release.204.json", '{"status": "204"}\n')
    repository.write("tests/fixtures/announce.202.json", '{"status": "202"}\n')
    return repository


def _run(command: str, client: _Client, copy: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), command, "--source", str(client.root), "--copy", str(copy)],
        capture_output=True,
        text=True,
    )


def test_update_copies_the_node_fixtures_and_contract_and_records_the_commit(
    client: _Client, tmp_path: Path
) -> None:
    commit = client.commit()
    copy = tmp_path / "copy"

    result = _run("update", client, copy)

    assert result.returncode == 0, result.stderr
    manifest = json.loads((copy / "source.json").read_text())
    assert manifest["commit"] == commit
    assert sorted(manifest["files"]) == [
        "contract/openapi-v1.json",
        "tests/fixtures/node_release.204.json",
        "tests/fixtures/node_status.200.json",
    ]
    assert sorted(path.name for path in copy.iterdir()) == [
        "node_release.204.json",
        "node_status.200.json",
        "openapi-v1.json",
        "source.json",
    ]
    assert manifest["files"]["tests/fixtures/node_status.200.json"] == (
        hashlib.sha256((copy / "node_status.200.json").read_bytes()).hexdigest()
    )


def test_check_passes_while_the_copy_matches_the_client(client: _Client, tmp_path: Path) -> None:
    client.commit()
    copy = tmp_path / "copy"
    _run("update", client, copy)

    result = _run("check", client, copy)

    assert result.returncode == 0, result.stdout + result.stderr
    assert "the copy matches the client" in result.stdout


def test_check_lists_changed_added_and_removed_files(client: _Client, tmp_path: Path) -> None:
    client.commit()
    copy = tmp_path / "copy"
    _run("update", client, copy)
    client.write("tests/fixtures/node_status.200.json", '{"status": "200", "new": true}\n')
    client.write("tests/fixtures/node_switch.202.json", '{"status": "202"}\n')
    client.remove("tests/fixtures/node_release.204.json")
    client.commit()

    result = _run("check", client, copy)

    assert result.returncode == 1
    assert "changed: tests/fixtures/node_status.200.json" in result.stdout
    assert "added in the client: tests/fixtures/node_switch.202.json" in result.stdout
    assert "removed in the client: tests/fixtures/node_release.204.json" in result.stdout


def test_update_drops_files_the_client_removed(client: _Client, tmp_path: Path) -> None:
    client.commit()
    copy = tmp_path / "copy"
    _run("update", client, copy)
    client.remove("tests/fixtures/node_release.204.json")
    commit = client.commit()

    result = _run("update", client, copy)

    assert result.returncode == 0, result.stderr
    manifest = json.loads((copy / "source.json").read_text())
    assert manifest["commit"] == commit
    assert "tests/fixtures/node_release.204.json" not in manifest["files"]
    assert not (copy / "node_release.204.json").exists()
