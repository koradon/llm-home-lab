from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal

SwapMode = Literal["none", "router"]
DiscoveryMode = Literal["static", "client"]
NetworkType = Literal["lan", "tailscale"]
AddressOrigin = Literal["announced", "operator"]


@dataclass
class ModelLimits:
    max_concurrent_requests: int | None = None
    context_window: int | None = None

    autoload: bool = False

    def to_dict(self) -> dict[str, int | bool]:
        result: dict[str, int | bool] = {}
        if self.max_concurrent_requests is not None:
            result["max_concurrent_requests"] = self.max_concurrent_requests
        if self.context_window is not None:
            result["context_window"] = self.context_window
        if self.autoload:
            result["autoload"] = True
        return result


@dataclass
class NodeAddress:
    """One typed address for a node, with its origin (announced or operator)."""

    url: str
    network_type: NetworkType
    origin: AddressOrigin = "operator"


def merge_addresses(
    operator: list[NodeAddress] | None, announced: list[NodeAddress] | None
) -> list[NodeAddress] | None:
    """Combine addresses; an operator entry wins over an announced one of the same type."""
    merged = list(operator or [])
    covered = {addr.network_type for addr in merged}
    merged.extend(addr for addr in announced or [] if addr.network_type not in covered)
    return merged or None


@dataclass
class HostCapabilities:
    backend_type: str
    context_window: int
    base_url: str
    allowed_models: list[str] | None = None
    memory_budget_gb: float | None = None
    model_sizes_gb: dict[str, float] | None = None
    model_aliases: dict[str, list[str]] | None = None
    # Operator-chosen display order; None sorts after positioned nodes, in registration order.
    position: int | None = None
    model_limits: dict[str, ModelLimits] | None = None
    swap_mode: SwapMode = "none"
    discovery: DiscoveryMode = "static"
    addresses: list[NodeAddress] | None = None
    # A disabled node gets no traffic at all, probes included. Saved nodes without the key stay on.
    enabled: bool = True

    def __post_init__(self) -> None:
        if self.enabled is None:
            self.enabled = True
        if self.swap_mode is None:
            self.swap_mode = "none"
        if self.swap_mode not in ("none", "router"):
            raise ValueError(f"unsupported swap_mode: {self.swap_mode!r}")
        if self.discovery is None:
            self.discovery = "static"
        if self.discovery not in ("static", "client"):
            raise ValueError(f"unsupported discovery: {self.discovery!r}")
        if self.model_limits is not None:
            self.model_limits = {
                model: limits if isinstance(limits, ModelLimits) else ModelLimits(**limits)
                for model, limits in self.model_limits.items()
            }
        if self.addresses is not None:
            self.addresses = [
                addr if isinstance(addr, NodeAddress) else NodeAddress(**addr)
                for addr in self.addresses
            ]


@dataclass
class HostCapacity:
    max_concurrent_requests: int


class NoFreeSlotError(Exception):
    """The node already runs as many chats as its slot count for the model allows."""

    def __init__(self, node_id: str, model: str | None, in_use: int) -> None:
        for_model = f" for model {model!r}" if model else ""
        super().__init__(f"node {node_id!r} has no free slot{for_model} ({in_use} in use)")
        self.node_id = node_id
        self.model = model


class NoSlotHeldError(Exception):
    """A slot is given back that the node does not hold."""

    def __init__(self, node_id: str, model: str | None) -> None:
        for_model = f" for model {model!r}" if model else ""
        super().__init__(f"node {node_id!r} holds no slot{for_model} to give back")
        self.node_id = node_id
        self.model = model


@dataclass
class Node:
    """One registered node and the chats it runs: the aggregate that owns the node's slots.

    ``in_flight`` counts every chat the gateway runs on the node, and ``in_flight_by_model``
    the ones that named a model. A slot is reserved only while ``in_flight`` is below the
    slot count for the chat's model, so reserving never takes the node past it. A new
    registration can still lower the slot count below chats already running; those keep
    their slots until they end.
    """

    host_id: str
    capabilities: HostCapabilities
    capacity: HostCapacity
    in_flight: int
    last_seen: datetime
    registration_id: object = field(default_factory=object, repr=False, compare=False)
    in_flight_by_model: dict[str, int] = field(default_factory=dict)
    router_inventory_epoch: object = field(default_factory=object, repr=False, compare=False)

    def has_free_slot(self, model: str | None = None) -> bool:
        return self.in_flight < self.effective_max_concurrent_requests(model)

    def reserve_slot(self, model: str | None = None) -> None:
        """Take one chat's slot, counted for ``model`` when it names one."""
        if not self.has_free_slot(model):
            raise NoFreeSlotError(self.host_id, model, self.in_flight)
        self.in_flight += 1
        if model:
            self.in_flight_by_model[model] = self.in_flight_by_model.get(model, 0) + 1

    def release_slot(self, model: str | None = None) -> None:
        """Give back one chat's slot taken with ``reserve_slot`` for the same model."""
        if self.in_flight <= 0 or (model and self.in_flight_by_model.get(model, 0) <= 0):
            raise NoSlotHeldError(self.host_id, model)
        self.in_flight -= 1
        if model:
            remaining = self.in_flight_by_model[model] - 1
            if remaining > 0:
                self.in_flight_by_model[model] = remaining
            else:
                del self.in_flight_by_model[model]

    def _resolved_model_limits(self, model: str | None = None) -> ModelLimits | None:
        limits = self.capabilities.model_limits
        if not limits:
            return None
        target = model
        if target is None:
            allowed = self.capabilities.allowed_models
            if allowed is not None and len(allowed) == 1:
                target = allowed[0]
        if target is None:
            return None
        return limits.get(target)

    def effective_max_concurrent_requests(self, model: str | None = None) -> int:
        entry = self._resolved_model_limits(model)
        if entry is not None and entry.max_concurrent_requests is not None:
            return entry.max_concurrent_requests
        return self.capacity.max_concurrent_requests

    def effective_context_window(self, model: str | None = None) -> int:
        entry = self._resolved_model_limits(model)
        if entry is not None and entry.context_window is not None:
            return entry.context_window
        return self.capabilities.context_window


# The older name, which most of the code still uses for a node.
HostInfo = Node


class HostNotRegisteredError(Exception):
    """The referenced host_id has no active registration."""


__all__ = [
    "AddressOrigin",
    "DiscoveryMode",
    "HostCapabilities",
    "HostCapacity",
    "HostInfo",
    "HostNotRegisteredError",
    "ModelLimits",
    "NetworkType",
    "NoFreeSlotError",
    "NoSlotHeldError",
    "Node",
    "NodeAddress",
    "SwapMode",
    "merge_addresses",
]
