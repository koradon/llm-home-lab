from dataclasses import dataclass
from datetime import datetime
from typing import Any

from llm_home_lab.security.roles import ClientRole, parse_role


@dataclass
class ApiKey:
    key: str
    expires_at: datetime | None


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
    return {
        "key": api_key.key,
        "expires_at": api_key.expires_at.isoformat() if api_key.expires_at else None,
    }


def api_key_from_dict(data: dict[str, Any]) -> ApiKey:
    expires_at = data.get("expires_at")
    return ApiKey(
        key=str(data["key"]),
        expires_at=datetime.fromisoformat(str(expires_at)) if expires_at else None,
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
    return ClientConfig(
        client_id=client_id,
        allowed_path_prefixes=list(data["allowed_path_prefixes"]),
        keys=[api_key_from_dict(key) for key in data["keys"]],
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
]
