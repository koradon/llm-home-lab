from dataclasses import dataclass
from datetime import datetime, timedelta

LEASE_HEADER_NAME = "X-LLM-Node-Lease"
# Starlette stores headers lowercase; this is the lookup key.
LEASE_HEADER = "x-llm-node-lease"
# The longest holder an llm-home-lab-client node accepts on a switch, vacate or release
# (contract v1 holder maxLength, counted in characters). A longer holder taken here would
# give a lease that the node then refuses.
HOLDER_MAX_LENGTH = 256


@dataclass(frozen=True)
class LeaseSettings:
    """Server-side lease limits.

    ``ttl`` is the short lease a heartbeat renews. ``default_ceiling`` is the total
    hold applied when a reservation does not ask for one. ``max_ceiling`` is the
    longest total hold a reservation is allowed to request.
    """

    ttl: timedelta = timedelta(minutes=3)
    default_ceiling: timedelta = timedelta(hours=3)
    max_ceiling: timedelta = timedelta(hours=3)
    min_active_nodes: int = 1
    expiring_soon: timedelta = timedelta(seconds=60)

    def __post_init__(self) -> None:
        if self.ttl <= timedelta(0):
            raise ValueError("lease ttl must be positive")
        if self.default_ceiling <= timedelta(0) or self.max_ceiling < self.default_ceiling:
            raise ValueError(
                "lease max ceiling must be greater than or equal to the default ceiling, "
                "and both must be positive"
            )
        if self.min_active_nodes < 0:
            raise ValueError("min active nodes must be >= 0")
        if self.expiring_soon < timedelta(0):
            raise ValueError("expiring soon window must be >= 0")


@dataclass(frozen=True)
class ReservableHost:
    host_id: str
    status: str
    healthy: bool
    serves_requested_model: bool


@dataclass(frozen=True)
class NodeLease:
    host_id: str
    holder: str
    token: str
    expires_at: datetime
    hard_expires_at: datetime
    created_at: datetime
    requested_model: str | None = None
    allow_empty_routing: bool = False
    vacate: bool = False

    def public_dict(self, *, include_token: bool, expiring_soon: bool) -> dict[str, object]:
        body: dict[str, object] = {
            "host_id": self.host_id,
            "holder": self.holder,
            "expires_at": self.expires_at.isoformat(),
            "hard_expires_at": self.hard_expires_at.isoformat(),
            "expiring_soon": expiring_soon,
            "allow_empty_routing": self.allow_empty_routing,
            "vacate": self.vacate,
        }
        if include_token:
            body["token"] = self.token
        return body


class LeaseInvalidError(Exception):
    """The reservation request itself is not acceptable."""


# Why a reservation was refused. Only held and switching are waitable: the same request is
# granted once the holder lets go or the switch ends. A routing minimum can also clear, but only
# when another node recovers or another lease ends, which a caller cannot expect; a node that does
# not serve the model stays that way.
REFUSAL_ROUTING_MINIMUM = "routing_minimum"
REFUSAL_HELD = "held"
REFUSAL_SWITCHING = "switching"
REFUSAL_NOT_SERVING = "not_serving"
WAITABLE_REFUSALS = frozenset({REFUSAL_HELD, REFUSAL_SWITCHING})

# Node switch and vacate refusals that clear by themselves. A node keeps its last holder until its
# default model serves again, and after a lease that lapsed without a release, until that holder's
# ttl runs out, so a lease in that window meets held_by_other although the gateway lease is free.
WAITABLE_NODE_REFUSALS = {
    "held_by_other": REFUSAL_HELD,
    "transition_in_progress": REFUSAL_SWITCHING,
}


class LeaseRefusedError(Exception):
    """A reservation was refused. The message names the current holders."""

    def __init__(self, message: str, *, reason: str | None = None) -> None:
        super().__init__(message)
        self.reason = reason

    @property
    def waitable(self) -> bool:
        return self.reason in WAITABLE_REFUSALS


class LeaseNotHeldError(Exception):
    """The presented token does not match a live lease."""


class LeaseEndedError(Exception):
    """The lease expired or reached its hard ceiling."""


class LeaseNotFoundError(Exception):
    """No live lease exists for this operation."""
