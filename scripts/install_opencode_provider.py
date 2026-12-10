"""Add the gateway provider to an OpenCode global config without reserializing it."""

import fcntl
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from textwrap import indent
from urllib.parse import urlsplit

PROVIDER_ID = "llm-home-lab"
TEMPLATE = Path(__file__).resolve().parents[1] / "config/opencode/llm-home-lab.json"
JSON_STRING = r'"(?:\\.|[^"\\])*"'
JSONC_COMMENTS = re.compile(rf"({JSON_STRING})|//[^\r\n]*|/\*[\s\S]*?\*/")
TRAILING_COMMAS = re.compile(rf"({JSON_STRING})|,(?=[ \t\r\n]*[}}\]])")
WHITESPACE = re.compile(r"[ \t\r\n]*")


def jsonc_as_json(source: str) -> str:
    # Mask JSONC syntax without moving offsets or touching strings.
    source = JSONC_COMMENTS.sub(lambda match: match[1] or re.sub(r"[^\r\n]", " ", match[0]), source)
    return TRAILING_COMMAS.sub(lambda match: match[1] or " ", source)


def config_object(source: str) -> tuple[str, dict]:
    json_source = jsonc_as_json(source)
    document = json.loads(json_source) if json_source.strip() else {}
    if not isinstance(document, dict):
        raise ValueError("the OpenCode config must be an object")
    return json_source, document


def add_provider(source: str, providers: dict) -> str:
    json_source, document = config_object(source)
    newline = "\r\n" if "\r\n" in source else "\n"
    if not json_source.strip():
        separator = newline if source and not source.endswith(("\r", "\n")) else ""
        return (
            source
            + separator
            + json.dumps({"providers": providers}, indent=2).replace("\n", newline)
            + newline
        )

    root = WHITESPACE.match(json_source).end()
    opening = root
    entries = {"providers": providers}
    populated = bool(document)
    depth = 1
    if "providers" in document:
        # Locate the top-level value in the original text, including escaped keys.
        decoder = json.JSONDecoder()
        cursor = WHITESPACE.match(json_source, root + 1).end()
        while json_source[cursor] != "}":
            key, end = decoder.raw_decode(json_source, cursor)
            colon = WHITESPACE.match(json_source, end).end()
            value_start = WHITESPACE.match(json_source, colon + 1).end()
            _, end = decoder.raw_decode(json_source, value_start)
            if key == "providers":
                opening = value_start
            cursor = WHITESPACE.match(json_source, end).end()
            if json_source[cursor] == ",":
                cursor = WHITESPACE.match(json_source, cursor + 1).end()
        if not isinstance(document["providers"], dict):
            raise ValueError("the OpenCode providers setting must be an object")
        entries = providers
        populated = bool(document["providers"])
        depth = 2

    body = newline.join(json.dumps(entries, indent=2).splitlines()[1:-1])
    addition = indent(body, "  " * (depth - 1))
    following = source[opening + 1 :]
    comma = "," if populated else ""
    separator = "" if following.lstrip(" \t").startswith(("\r", "\n")) else newline
    return source[: opening + 1] + newline + addition + comma + separator + following


def gateway_provider() -> dict:
    providers = json.loads(TEMPLATE.read_text(encoding="utf-8"))["providers"]
    if address := os.environ.get("ORCHESTRATOR_BASE_URL"):
        address = address.rstrip("/")
        url = urlsplit(address)
        if (
            url.scheme not in ("http", "https")
            or not url.hostname
            or url.username is not None
            or url.query
            or url.fragment
        ):
            raise ValueError("ORCHESTRATOR_BASE_URL must be an HTTP(S) gateway address")
        providers[PROVIDER_ID]["settings"]["baseURL"] = address if url.path else address + "/v1"
    return providers


def install(config_dir: Path) -> str:
    files = [config_dir / "opencode.jsonc", config_dir / "opencode.json"]
    existing = {}
    for path in files:
        if path.exists() or path.is_symlink():
            original = path.read_bytes()
            source = original.decode("utf-8-sig")
            _, document = config_object(source)
            if any(
                PROVIDER_ID in document[key]
                for key in ("providers", "provider")
                if isinstance(document.get(key), dict)
            ):
                return f"Already installed in {path}."
            existing[path] = (original, source)

    path = next(iter(existing), files[-1])
    original, source = existing.get(path, (b"", ""))
    updated = add_provider(source, gateway_provider())
    encoding = "utf-8-sig" if original.startswith(b"\xef\xbb\xbf") else "utf-8"
    target = path.resolve()
    with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as pending:
        temporary = Path(pending.name)
    try:
        temporary.write_bytes(updated.encode(encoding))
        if path in existing:
            temporary.chmod(stat.S_IMODE(path.stat().st_mode))
            stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S.%fZ")
            backup = path.with_name(f"{path.name}.{stamp}.bak")
            fd = os.open(backup, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as stream:
                stream.write(original)
        temporary.replace(target)
    finally:
        temporary.unlink(missing_ok=True)
    return f"Installed in {path}."


def opencode(*args: str, env: dict[str, str] | None = None) -> str:
    return subprocess.run(
        ["opencode", *args],
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=True,
        timeout=15,
    ).stdout.strip()


def list_models() -> None:
    try:
        endpoint = opencode("service", "status")
        if not endpoint or endpoint == "stopped":
            print("Model listing unavailable. The OpenCode service is stopped.")
            return
        password = opencode("service", "get", "password")
        # An explicit server prevents the models command from starting a service.
        models = opencode(
            "models", "--server", endpoint, env={**os.environ, "OPENCODE_PASSWORD": password}
        )
    except (OSError, subprocess.SubprocessError):
        print("Model listing unavailable from the running OpenCode service.")
        return
    matches = [line for line in models.splitlines() if line.startswith(f"{PROVIDER_ID}/")]
    print(
        "\n".join(matches) if matches else "No llm-home-lab models listed by the running service."
    )


def main() -> None:
    config_dir = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "opencode"
    try:
        config_dir.mkdir(parents=True, exist_ok=True)
        fd = os.open(config_dir, os.O_RDONLY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            result = install(config_dir)
        finally:
            os.close(fd)
    except (OSError, ValueError) as error:
        sys.exit(f"OpenCode provider install failed: {error}")
    print(result, flush=True)
    list_models()


if __name__ == "__main__":
    main()
