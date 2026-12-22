"""What Leasing publishes about the leases it grants."""

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class LeaseGranted:
    """A holder took a lease on a node; a lease the node refused to switch or vacate for is
    given back before this, and never granted."""

    node_id: str
    holder: str
    # The model the lease asked for, or None for whatever the node runs.
    model: str | None
    vacate: bool


@dataclass(frozen=True, slots=True)
class LeaseReleased:
    """A lease's holder gave it back, or an operator ended it with a force release."""

    node_id: str
    holder: str
    forced: bool
