from typing import TYPE_CHECKING

from llm_home_lab.registry.models import (
    HostCapabilities,
    HostCapacity,
    HostInfo,
    HostNotRegisteredError,
    Node,
)

if TYPE_CHECKING:
    from llm_home_lab.registry.registry import HostRegistry


def __getattr__(name: str) -> object:
    # HostRegistry is loaded on first use: it is built on the fleet, which imports this package
    # for its models, so loading it here would fail whenever the fleet is imported first.
    if name == "HostRegistry":
        from llm_home_lab.registry.registry import HostRegistry

        return HostRegistry
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = [
    "HostCapabilities",
    "HostCapacity",
    "HostInfo",
    "HostNotRegisteredError",
    "HostRegistry",
    "Node",
]
