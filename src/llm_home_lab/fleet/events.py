"""What the Fleet context publishes about its nodes."""

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class NodeAnnounced:
    """A client node's announce created or refreshed its registration."""

    node_id: str
    base_url: str
