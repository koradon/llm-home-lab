"""What a node's backend can do beyond chat, each as a port the use cases check for.

A backend offers a capability when it has every method of the port, whatever its class: the
use cases ask ``isinstance(backend, Port)`` instead of naming a backend class or looking a
method up by name. A method set to ``None`` counts as missing, as it did for those lookups.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Protocol, runtime_checkable

if TYPE_CHECKING:
    from llm_home_lab.backends.base import RouterModelState
    from llm_home_lab.backends.client import (
        ClientCapabilitiesSnapshot,
        ClientStatusSnapshot,
        SplashAttestation,
    )
    from llm_home_lab.backends.llamaserver import RouterAttestation
    from llm_home_lab.chat.models import ChatCompletionRequest


@runtime_checkable
class ModelSwitcher(Protocol):
    """A node that switches its model, stops its engine and gives itself back for a holder."""

    async def switch_model(
        self,
        *,
        engine: str,
        model: str,
        holder: str,
        ttl_s: int | None = None,
        drain_timeout_s: int | None = None,
        warmup_timeout_s: int | None = None,
    ) -> tuple[int, ClientStatusSnapshot]: ...

    async def vacate_node(self, *, holder: str, ttl_s: int) -> tuple[int, ClientStatusSnapshot]: ...

    async def release_holder(
        self, *, holder: str, force: bool = False
    ) -> tuple[int, ClientStatusSnapshot | None]: ...


@runtime_checkable
class NodeStatusSource(Protocol):
    """A node that reports its status and its model catalog."""

    async def get_status(self) -> ClientStatusSnapshot | None: ...

    async def get_capabilities(self) -> ClientCapabilitiesSnapshot | None: ...


@runtime_checkable
class ControlledNode(ModelSwitcher, NodeStatusSource, Protocol):
    """A client node whose holder the gateway switches and releases, and whose status it reads
    to settle a reply that was lost. ``fetch_status`` reads as ``get_status`` does, but raises
    a failed connection instead of reading it as no status, so the route can be told."""

    async def fetch_status(self) -> ClientStatusSnapshot | None: ...


@runtime_checkable
class InventorySource(Protocol):
    """A backend that lists the models it can serve without loading another."""

    async def list_models(self) -> list[str] | None: ...


@runtime_checkable
class RouterModelStateSource(Protocol):
    """A llama-server router, or a node in front of one, that reports each model's state."""

    async def list_model_states(
        self, *, raise_on_timeout: bool = False
    ) -> list[RouterModelState] | None: ...


@runtime_checkable
class TokenCounter(Protocol):
    """A leased llama-server router that attests its runtime and counts a chat's input tokens."""

    async def attest_router(
        self, aliases: set[str], check_lease: Callable[[], None]
    ) -> RouterAttestation: ...

    async def count_input_tokens(
        self, request: ChatCompletionRequest, check_lease: Callable[[], None]
    ) -> int: ...


@runtime_checkable
class SplashTokenCounter(Protocol):
    """A leased node running the Splash engine that attests it and counts input tokens."""

    async def attest_splash(self, check_lease: Callable[[], None]) -> SplashAttestation: ...

    async def count_splash_input_tokens(
        self,
        request: ChatCompletionRequest,
        canonical_model: str,
        check_lease: Callable[[], None],
    ) -> int:
        """The chat's input tokens; the caller has checked that the node runs the model."""
        ...
