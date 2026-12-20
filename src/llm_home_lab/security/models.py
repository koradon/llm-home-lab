import hashlib
import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from llm_home_lab.security.roles import ClientRole, parse_role

_SHA256_HEX = re.compile(r"[0-9a-fA-F]{64}")
_ONE_OF_KEY_OR_DIGEST = "a key entry needs exactly one of 'key' or 'key_sha256'"
_NOT_A_SHA256_DIGEST = "'key_sha256' must be a SHA-256 digest in 64 hex characters"


def key_digest(key: str) -> bytes:
    return hashlib.sha256(key.encode("utf-8")).digest()


@dataclass
class ApiKey:
    """One accepted key, held either as the key itself or as its SHA-256 hex digest."""

    key: str | None
    expires_at: datetime | None
    key_sha256: str | None = None
    digest: bytes = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        # The messages never quote either value: a key pasted into `key_sha256` by mistake
        # must not end up in a start-up error.
        if self.key is not None and self.key_sha256 is None:
            self.digest = key_digest(self.key)
        elif self.key is None and self.key_sha256 is not None:
            if not _SHA256_HEX.fullmatch(self.key_sha256):
                raise ValueError(_NOT_A_SHA256_DIGEST)
            self.digest = bytes.fromhex(self.key_sha256)
        else:
            raise ValueError(_ONE_OF_KEY_OR_DIGEST)

    @classmethod
    def hashed(cls, key: str, expires_at: datetime | None) -> "ApiKey":
        return cls(key=None, expires_at=expires_at, key_sha256=key_digest(key).hex())


@dataclass
class ClientConfig:
    client_id: str
    allowed_path_prefixes: list[str]
    keys: list[ApiKey]
    role: ClientRole | None = None


@dataclass
class ClientIdentity:
    client_id: str
    allowed_path_prefixes: list[str]
    role: ClientRole | None = None


def api_key_to_dict(api_key: ApiKey) -> dict[str, object]:
    data: dict[str, object] = (
        {"key": api_key.key} if api_key.key is not None else {"key_sha256": api_key.key_sha256}
    )
    data["expires_at"] = api_key.expires_at.isoformat() if api_key.expires_at else None
    return data


def api_key_from_dict(data: dict[str, Any]) -> ApiKey:
    # Checked on the raw entry: a null second field still means the entry names both, and an
    # unquoted number would otherwise turn into digest text.
    if "key" in data and "key_sha256" in data:
        raise ValueError(_ONE_OF_KEY_OR_DIGEST)
    key = data.get("key")
    key_sha256 = data.get("key_sha256")
    if key_sha256 is not None and not isinstance(key_sha256, str):
        raise ValueError(_NOT_A_SHA256_DIGEST)
    expires_at = data.get("expires_at")
    return ApiKey(
        key=None if key is None else str(key),
        expires_at=datetime.fromisoformat(str(expires_at)) if expires_at else None,
        key_sha256=key_sha256,
    )


def client_config_to_dict(client: ClientConfig) -> dict[str, object]:
    data: dict[str, object] = {"client_id": client.client_id}
    if client.role is not None:
        data["role"] = client.role.value
    data["allowed_path_prefixes"] = client.allowed_path_prefixes
    data["keys"] = [api_key_to_dict(key) for key in client.keys]
    return data


def client_config_from_dict(data: dict[str, Any]) -> ClientConfig:
    client_id = str(data["client_id"])
    try:
        keys = [api_key_from_dict(key) for key in data["keys"]]
    except ValueError as error:
        raise ValueError(f"client {client_id!r} has an invalid key entry: {error}") from None
    return ClientConfig(
        client_id=client_id,
        allowed_path_prefixes=list(data["allowed_path_prefixes"]),
        keys=keys,
        role=parse_role(data.get("role"), client_id),
    )


__all__ = [
    "ApiKey",
    "ClientConfig",
    "ClientIdentity",
    "api_key_from_dict",
    "api_key_to_dict",
    "client_config_from_dict",
    "client_config_to_dict",
    "key_digest",
]
