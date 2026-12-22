"""The request bodies of the node and lease routes, and how node fields are read from and
written to them."""

import re
from collections.abc import Collection
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, create_model, field_validator

from llm_home_lab.leases.models import HOLDER_MAX_LENGTH
from llm_home_lab.registry.models import (
    AddressOrigin,
    DiscoveryMode,
    ModelLimits,
    NetworkType,
    NodeAddress,
    SwapMode,
)


class ModelLimitsPayload(BaseModel):
    max_concurrent_requests: int | None = Field(default=None, gt=0)
    context_window: int | None = Field(default=None, gt=0)
    autoload: bool = False


_ANNOUNCE_URL_RE = re.compile(
    r"^https?://[A-Za-z0-9.-]+(:(6553[0-5]|655[0-2][0-9]|65[0-4][0-9]{2}|6[0-4][0-9]{3}|[1-5][0-9]{4}|[1-9][0-9]{0,3}|0))?(/\S*)?\Z"
)

_ADDRESS_HOST_RE = re.compile(r"[A-Za-z0-9.-]+\Z")
_BRACKETED_NETLOC_RE = re.compile(r"\[[0-9A-Fa-f:]+\](?::[0-9]+)?\Z")


def _validate_node_address_url(value: str) -> str:
    """Validate a node's ``base_url`` or typed address as a plain http(s) endpoint URL.

    The registry stores addresses verbatim and returns them to every reader of
    ``GET /v1/nodes``, so userinfo, query strings, and fragments are rejected
    before storage: credentials belong in the auth configuration, never in a
    registry address.
    """
    if any(character.isspace() for character in value):
        raise ValueError("url must not contain whitespace")
    try:
        parts = urlsplit(value)
        port = parts.port  # raises ValueError for a malformed or out-of-range port
    except ValueError:
        raise ValueError("url must be a valid http(s) URL") from None
    if parts.scheme not in ("http", "https"):
        raise ValueError("url must be a valid http(s) URL")
    if parts.username is not None or parts.password is not None:
        raise ValueError("url must not contain credentials")
    if parts.query or parts.fragment:
        raise ValueError("url must not contain a query string or fragment")
    if port is not None and not 0 <= port <= 65535:
        raise ValueError("url port must be between 0 and 65535")
    host = parts.hostname or ""
    if not host:
        raise ValueError("url must be a valid http(s) URL")
    if "[" in parts.netloc:
        # urlsplit already rejected a malformed bracketed host literal; the
        # netloc shape check rules out trailing junk after the bracket.
        if not _BRACKETED_NETLOC_RE.match(parts.netloc):
            raise ValueError("url must be a valid http(s) URL")
    elif not _ADDRESS_HOST_RE.match(host):
        raise ValueError("url must be a valid http(s) URL")
    return value


class AddressPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    url: str
    network_type: NetworkType

    @field_validator("url")
    @classmethod
    def validate_url(cls, value: str) -> str:
        return _validate_node_address_url(value)


class NodeAnnounceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    contract_version: Literal["1"]
    node_id: str = Field(min_length=1, pattern=r"\S")
    base_url: str
    catalog_revision: str
    reason: str
    addresses: list[AddressPayload] | None = None

    @field_validator("base_url")
    @classmethod
    def validate_base_url(cls, value: str) -> str:
        if not _ANNOUNCE_URL_RE.match(value):
            raise ValueError("base_url must be a valid http(s) URL")
        return value


class NodeRegistrationRequest(BaseModel):
    host_id: str
    backend_type: str
    context_window: int
    base_url: str
    max_concurrent_requests: int
    allowed_models: list[str] | None = None
    memory_budget_gb: float | None = None
    model_sizes_gb: dict[str, float] | None = None
    model_aliases: dict[str, list[str]] | None = None
    position: int | None = None
    model_limits: dict[str, ModelLimitsPayload] | None = None
    swap_mode: SwapMode = "none"
    discovery: DiscoveryMode = "static"
    addresses: list[AddressPayload] | None = None
    enabled: bool = True

    @field_validator("base_url")
    @classmethod
    def validate_base_url(cls, value: str) -> str:
        return _validate_node_address_url(value)


class NodeLeaseCreateRequest(BaseModel):
    holder: str = Field(max_length=HOLDER_MAX_LENGTH)
    host_id: str | None = None
    model: str | None = None
    ceiling_s: int | None = None
    allow_empty_routing: bool = False
    vacate: bool = False


class NodeLeaseForceReleaseRequest(BaseModel):
    host_id: str


class NodeUpdateRequest(BaseModel):
    backend_type: str | None = None
    context_window: int | None = None
    base_url: str | None = None
    max_concurrent_requests: int | None = None
    allowed_models: list[str] | None = None
    memory_budget_gb: float | None = None
    model_sizes_gb: dict[str, float] | None = None
    model_aliases: dict[str, list[str]] | None = None
    position: int | None = None
    model_limits: dict[str, ModelLimitsPayload] | None = None
    swap_mode: SwapMode | None = None
    discovery: DiscoveryMode | None = None
    addresses: list[AddressPayload] | None = None
    enabled: bool | None = None

    @field_validator("base_url")
    @classmethod
    def validate_base_url(cls, value: str | None) -> str | None:
        return None if value is None else _validate_node_address_url(value)


def _refuse_backend_type(value: str) -> str:
    raise ValueError("this gateway has no backend types")


def node_request_models(
    backend_types: Collection[str],
) -> tuple[type[NodeRegistrationRequest], type[NodeUpdateRequest]]:
    """The node register and update bodies, with ``backend_type`` limited to ``backend_types``.

    The backend types are the app's backend factory names, known only when the app is built,
    so the ``Literal`` is built here. A node stored with any other type has no backend.
    """
    names = tuple(sorted(backend_types))
    # pydantic cannot build a Literal of no values, so an app without factories refuses every
    # backend_type through a validator instead.
    backend_type: Any = (
        Literal[names] if names else Annotated[str, AfterValidator(_refuse_backend_type)]
    )
    registration = create_model(
        "NodeRegistrationRequest",
        __base__=NodeRegistrationRequest,
        backend_type=(backend_type, ...),
    )
    update = create_model(
        "NodeUpdateRequest",
        __base__=NodeUpdateRequest,
        backend_type=(backend_type | None, None),
    )
    return registration, update


def to_model_limits(
    raw: dict[str, ModelLimitsPayload] | None,
) -> dict[str, ModelLimits] | None:
    if raw is None:
        return None
    return {
        model: ModelLimits(
            max_concurrent_requests=entry.max_concurrent_requests,
            context_window=entry.context_window,
            autoload=entry.autoload,
        )
        for model, entry in raw.items()
    }


def serialize_model_limits(
    limits: dict[str, ModelLimits] | None,
) -> dict[str, dict[str, int | bool]] | None:
    if limits is None:
        return None
    return {model: entry.to_dict() for model, entry in limits.items()}


def to_addresses(
    raw: list[AddressPayload] | None, origin: AddressOrigin
) -> list[NodeAddress] | None:
    if not raw:
        return None
    return [
        NodeAddress(url=entry.url, network_type=entry.network_type, origin=origin) for entry in raw
    ]


def serialize_addresses(
    addresses: list[NodeAddress] | None,
) -> list[dict[str, str]] | None:
    """Serialize node addresses for API response without exposing secrets."""
    if addresses is None:
        return None
    return [
        {
            "url": addr.url,
            "network_type": addr.network_type,
            "origin": addr.origin,
        }
        for addr in addresses
    ]
