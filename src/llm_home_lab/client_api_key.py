"""The API key a gateway client sends: ``ORCHESTRATOR_API_KEY``, else the client's own key file.

Each client reads a file named after its own client id, so tools that run inside one another
(``llm-home-lab-run -- llm-ask``) each send their own key and the audit log tells them apart.
The file needs no environment set up, which agent sessions and MCP hosts often lack.
"""

from collections.abc import Mapping
from pathlib import Path

API_KEY_ENV = "ORCHESTRATOR_API_KEY"


class ClientKeyError(Exception):
    """The client's key file exists but cannot be read."""


def client_key_file(client_id: str, env: Mapping[str, str]) -> Path | None:
    home = env.get("HOME", "").strip()
    if not home:
        return None
    return Path(home) / ".config" / "llm-home-lab" / f"{client_id}.key"


def client_api_key(client_id: str, env: Mapping[str, str]) -> str | None:
    """Return the key to send, or ``None`` to send none, as a gateway with auth off expects."""
    key = env.get(API_KEY_ENV, "").strip()
    if key:
        return key
    path = client_key_file(client_id, env)
    if path is None:
        return None
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError) as error:
        # Sending no key here would turn a broken file into a 401 that names no cause.
        reason = error.strerror if isinstance(error, OSError) and error.strerror else "unreadable"
        raise ClientKeyError(f"cannot read API key file {path}: {reason}") from None
    return text.strip() or None
