"""What the Health context publishes about its probes."""

from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True, slots=True)
class FleetProbed:
    """One probe round of every registered node finished."""

    at: datetime
