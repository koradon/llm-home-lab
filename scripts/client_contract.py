"""Compare or replace the gateway's copy of the node client's contract and node fixtures.

The copy lives in tests/fixtures/node_client/. Its source.json names the client repository, the
commit the copy was taken from and the SHA-256 of each file, keyed by the file's path in the
client repository.

    uv run python scripts/client_contract.py check   # list drift; exit 1 when a file differs
    uv run python scripts/client_contract.py update  # take a new copy and record its commit
"""

import argparse
import hashlib
import json
import subprocess
import sys
import tempfile
from fnmatch import fnmatch
from pathlib import Path, PurePosixPath

COPY_DIR = Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "node_client"
MANIFEST = "source.json"
DEFAULT_REPOSITORY = "https://github.com/koradon/llm-home-lab-client.git"
DEFAULT_REF = "main"
CONTRACT = "contract/openapi-v1.json"
FIXTURE_DIR = "tests/fixtures"
FIXTURE_NAMES = "node_*.json"


def sha256(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def copy_name(client_path: str) -> str:
    return PurePosixPath(client_path).name


def _git(cwd: str, *args: str) -> bytes:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True).stdout


def fetch(source: str, ref: str) -> tuple[str, dict[str, bytes]]:
    """Return the commit ``ref`` names in ``source`` and the client files the copy holds."""
    # git ignores --depth for a plain local path; a file:// URL keeps the fetch shallow.
    url = Path(source).resolve().as_uri() if Path(source).is_dir() else source
    with tempfile.TemporaryDirectory() as scratch:
        _git(scratch, "init", "--quiet", "--bare")
        _git(scratch, "fetch", "--quiet", "--depth", "1", url, ref)
        commit = _git(scratch, "rev-parse", "FETCH_HEAD").decode().strip()
        listed = _git(
            scratch, "ls-tree", "--name-only", "FETCH_HEAD", "--", CONTRACT, f"{FIXTURE_DIR}/"
        )
        paths = [
            path
            for path in listed.decode().splitlines()
            if path == CONTRACT
            or (
                str(PurePosixPath(path).parent) == FIXTURE_DIR
                and fnmatch(copy_name(path), FIXTURE_NAMES)
            )
        ]
        files = {path: _git(scratch, "show", f"FETCH_HEAD:{path}") for path in paths}
    return commit, files


def read_manifest(copy_dir: Path) -> dict | None:
    path = copy_dir / MANIFEST
    if not path.exists():
        return None
    manifest: dict = json.loads(path.read_text())
    return manifest


def check(copy_dir: Path, source: str, ref: str) -> int:
    manifest = read_manifest(copy_dir)
    if manifest is None:
        print(f"no copy in {copy_dir}: run update first", file=sys.stderr)
        return 1
    commit, client_files = fetch(source, ref)
    recorded: dict[str, str] = manifest["files"]
    print(f"copy taken at {manifest['commit']}; {ref} in {source} is at {commit}")

    changed = []
    for path in sorted(recorded.keys() & client_files.keys()):
        local = copy_dir / copy_name(path)
        if not local.exists() or sha256(local.read_bytes()) != sha256(client_files[path]):
            changed.append(path)
    added = sorted(client_files.keys() - recorded.keys())
    removed = sorted(recorded.keys() - client_files.keys())
    for label, paths in (
        ("changed", changed),
        ("added in the client", added),
        ("removed in the client", removed),
    ):
        for path in paths:
            print(f"{label}: {path}")

    if changed or added or removed:
        print("the copy differs from the client: run update, then fix the tests that fail")
        return 1
    print("the copy matches the client")
    return 0


def update(copy_dir: Path, source: str, ref: str) -> int:
    commit, client_files = fetch(source, ref)
    if CONTRACT not in client_files:
        print(f"{CONTRACT} is missing at {ref} in {source}", file=sys.stderr)
        return 1
    previous = read_manifest(copy_dir)
    copy_dir.mkdir(parents=True, exist_ok=True)
    for path in (previous or {}).get("files", {}).keys() - client_files.keys():
        (copy_dir / copy_name(path)).unlink(missing_ok=True)
    for path, content in client_files.items():
        (copy_dir / copy_name(path)).write_bytes(content)
    manifest = {
        "repository": source,
        "commit": commit,
        "files": {path: sha256(content) for path, content in sorted(client_files.items())},
    }
    (copy_dir / MANIFEST).write_text(json.dumps(manifest, indent=2) + "\n")
    print(f"copied {len(client_files)} files from {source} at {commit}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("command", choices=("check", "update"))
    parser.add_argument(
        "--source",
        help="client repository URL or local checkout; defaults to the recorded repository",
    )
    parser.add_argument("--ref", default=DEFAULT_REF, help=f"branch or tag (default {DEFAULT_REF})")
    parser.add_argument("--copy", type=Path, default=COPY_DIR, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    manifest = read_manifest(args.copy)
    source = args.source or (manifest or {}).get("repository") or DEFAULT_REPOSITORY
    try:
        if args.command == "check":
            return check(args.copy, source, args.ref)
        return update(args.copy, source, args.ref)
    except subprocess.CalledProcessError as exc:
        print(f"git {' '.join(exc.cmd[1:])} failed: {exc.stderr.decode().strip()}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
