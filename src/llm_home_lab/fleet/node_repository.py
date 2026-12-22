"""Where the fleet keeps its node registrations across restarts."""

from datetime import datetime
from typing import Protocol

from llm_home_lab.registry.models import HostCapabilities, HostCapacity, Node


class NodeRepository(Protocol):
    """Each node's registration as last saved; chats in flight are never kept.

    The fleet writes through the repository as it changes and reads it once, when it starts.
    A write may still be on its way to storage when it returns; ``flush`` waits for it.
    """

    def load_hosts(self) -> list[Node]:
        """Every saved node, with no chat in flight."""
        ...

    def upsert(
        self,
        host_id: str,
        capabilities: HostCapabilities,
        capacity: HostCapacity,
        last_seen: datetime,
    ) -> None: ...

    def update_last_seen(self, host_id: str, last_seen: datetime) -> None: ...

    def delete(self, host_id: str) -> None: ...

    async def flush(self) -> None:
        """Wait until every write made so far is in storage."""
        ...
