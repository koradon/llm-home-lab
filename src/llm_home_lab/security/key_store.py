import hmac
import json
import logging
import os
import stat
from collections.abc import Sequence
from datetime import datetime
from enum import StrEnum

from llm_home_lab.security.models import (
    ClientConfig,
    ClientIdentity,
    client_config_from_dict,
    key_digest,
)
from llm_home_lab.security.roles import role_allows

logger = logging.getLogger(__name__)


class Authorization(StrEnum):
    """Outcome of an authorization check; the value is the audit log's `reason`."""

    ALLOWED = "ok"
    PATH_NOT_ALLOWED = "path_not_allowed"
    ROLE_NOT_ALLOWED = "role_not_allowed"


class ApiKeyStore:
    def __init__(self, clients: Sequence[ClientConfig]) -> None:
        self._clients = list(clients)

    @classmethod
    def from_file(cls, path: str) -> "ApiKeyStore":
        with open(path) as f:
            _warn_if_open_to_others(path, os.fstat(f.fileno()).st_mode)
            data = json.load(f)
        clients = [client_config_from_dict(client) for client in data["clients"]]
        _warn_about_plain_keys(path, clients)
        return cls(clients)

    def authenticate(self, bearer_token: str, at: datetime) -> ClientIdentity | None:
        presented = key_digest(bearer_token)
        for client in self._clients:
            for api_key in client.keys:
                if not hmac.compare_digest(api_key.digest, presented):
                    continue
                if api_key.expires_at is not None and api_key.expires_at <= at:
                    continue
                return ClientIdentity(
                    client_id=client.client_id,
                    allowed_path_prefixes=client.allowed_path_prefixes,
                    role=client.role,
                )
        return None

    def authorize(self, identity: ClientIdentity, method: str, path: str) -> Authorization:
        if not any(path.startswith(prefix) for prefix in identity.allowed_path_prefixes):
            return Authorization.PATH_NOT_ALLOWED
        if identity.role is not None and not role_allows(identity.role, method, path):
            return Authorization.ROLE_NOT_ALLOWED
        return Authorization.ALLOWED


def _warn_if_open_to_others(path: str, st_mode: int) -> None:
    mode = stat.S_IMODE(st_mode)
    if mode & 0o077:
        logger.warning(
            "API key file %s has mode %04o, which gives its group or other users permissions "
            "on it; restrict it to its owner with chmod 600",
            path,
            mode,
        )


def _warn_about_plain_keys(path: str, clients: Sequence[ClientConfig]) -> None:
    client_ids = [
        client.client_id for client in clients if any(key.key is not None for key in client.keys)
    ]
    if client_ids:
        logger.warning(
            "API key file %s holds plain keys for %s; store each key's SHA-256 digest as "
            "key_sha256 instead (see docs/security-baseline.md)",
            path,
            ", ".join(repr(client_id) for client_id in client_ids),
        )
