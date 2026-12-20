import argparse
import contextlib
import dataclasses
import json
import os
import secrets
import sys
import tempfile
from datetime import UTC, datetime, timedelta

from llm_home_lab.security.models import (
    ApiKey,
    ClientConfig,
    client_config_from_dict,
    client_config_to_dict,
)

DEFAULT_GRACE_PERIOD_HOURS = 24.0


class ClientNotFoundError(Exception):
    """No configured client matches the given client_id."""


def load_clients(path: str) -> list[ClientConfig]:
    with open(path) as f:
        data = json.load(f)
    return [client_config_from_dict(client) for client in data["clients"]]


def save_clients(path: str, clients: list[ClientConfig]) -> None:
    data = {"clients": [client_config_to_dict(client) for client in clients]}
    # os.replace on a symlink would swap the link itself for a plain file, so the temporary file
    # goes beside the file the link points to, and that file is the one replaced.
    target = os.path.realpath(path)
    fd, temp_path = tempfile.mkstemp(
        dir=os.path.dirname(target), prefix=".api_keys-", suffix=".tmp"
    )
    try:
        with os.fdopen(fd, "w") as f:
            os.fchmod(f.fileno(), 0o600)
            json.dump(data, f, indent=2)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp_path, target)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(temp_path)
        raise


def rotate_client_key(
    clients: list[ClientConfig],
    client_id: str,
    new_key: str,
    now: datetime,
    grace_period: timedelta,
) -> list[ClientConfig]:
    found = False
    updated: list[ClientConfig] = []
    for client in clients:
        if client.client_id != client_id:
            updated.append(client)
            continue
        found = True
        expiring_keys = [
            dataclasses.replace(k, expires_at=now + grace_period) if k.expires_at is None else k
            for k in client.keys
        ]
        updated.append(
            dataclasses.replace(
                client, keys=[*expiring_keys, ApiKey.hashed(new_key, expires_at=None)]
            )
        )
    if not found:
        raise ClientNotFoundError(client_id)
    return updated


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Rotate an orchestrator client's API key.")
    parser.add_argument("client_id")
    parser.add_argument("--grace-period-hours", type=float, default=DEFAULT_GRACE_PERIOD_HOURS)
    parser.add_argument(
        "--keys-file",
        default=os.environ.get("ORCHESTRATOR_API_KEYS_FILE", "./config/api_keys.json"),
    )
    args = parser.parse_args(argv)

    clients = load_clients(args.keys_file)
    new_key = secrets.token_urlsafe(32)
    try:
        updated = rotate_client_key(
            clients,
            args.client_id,
            new_key,
            datetime.now(UTC),
            timedelta(hours=args.grace_period_hours),
        )
    except ClientNotFoundError:
        print(f"error: client_id {args.client_id!r} not found in {args.keys_file}", file=sys.stderr)
        return 1

    save_clients(args.keys_file, updated)
    print(new_key)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
