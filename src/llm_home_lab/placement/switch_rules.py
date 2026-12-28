"""The conditions a client node must meet before the gateway switches it to another model, each
named by the reason it gives when the node fails it (ADR 0022)."""

from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum

from llm_home_lab.backends.client import ClientModelEntry, ClientStatusSnapshot
from llm_home_lab.fleet.client_nodes import ClientNodeState
from llm_home_lab.registry.models import HostInfo


class SwitchRefusal(StrEnum):
    """Why the gateway does not start an automatic switch on a client node now."""

    # The gateway has no status reading of the node.
    NO_STATUS = "no_status"
    NOT_READY = "not_ready"
    # Another holder has the node; or, when the switch would take over the gateway's own
    # holder, the gateway does not hold the node.
    HOLDER_MISMATCH = "holder_mismatch"
    CATALOG_STALE = "catalog_stale"
    # Chats the gateway sent to the node are still running, as the gateway counts them.
    GATEWAY_CHATS = "gateway_chats"
    # What the node itself reports running: chats it counts as the gateway's, chats from other
    # clients, and other load on its engine.
    LAB_CHATS = "lab_chats"
    FOREIGN_CHATS = "foreign_chats"
    EXTERNAL_LOAD = "external_load"
    UNHEALTHY = "unhealthy"
    LEASED = "leased"
    # The node's model changed less than the minimum dwell ago.
    DWELL = "dwell"
    # The node already runs the target model on its engine. A llama.cpp node is never refused
    # for this: its router loads a model without a new process.
    SAME_MODEL = "same_model"
    # Moving the node off its default model would leave fewer nodes on their defaults than
    # the configured minimum.
    DEFAULT_MODEL_FLOOR = "default_model_floor"
    # The node has no route the gateway can reach it on.
    UNROUTABLE = "unroutable"
    # The node's backend is not a node client, which alone takes a switch request.
    NOT_A_NODE_CLIENT = "not_a_node_client"


@dataclass(frozen=True)
class SwitchCandidate:
    """What the switch rules read about one client node and the model it would switch to.

    Each callable is asked only when every rule before its own passes. Which rules get read
    matters: reading a lease drops it once it has expired.
    """

    host: HostInfo
    state: ClientNodeState
    status: ClientStatusSnapshot
    entry: ClientModelEntry
    # The holder the node must have: none, or the gateway's when the switch takes it over.
    expected_holder: str | None
    is_healthy: Callable[[], bool]
    is_leased: Callable[[], bool]
    dwell_over: Callable[[], bool]
    # The minimum number of client nodes to keep on their default models, and how many other
    # nodes would stay on theirs.
    min_default_nodes: int
    other_default_nodes: Callable[[], int]


@dataclass(frozen=True)
class SwitchRule:
    """One named condition a node must meet, and the reason it gives when the node fails it."""

    refusal: SwitchRefusal
    met: Callable[[SwitchCandidate], bool]


def dwell_over(changed_at: float | None, now: float, min_dwell_s: float) -> bool:
    """Whether a node whose model last changed at ``changed_at`` may change it again at ``now``.

    Both are ``time.monotonic`` readings; a node whose model never changed has no dwell.
    """
    return changed_at is None or now - changed_at >= min_dwell_s


# Read in this order, and only up to the first one a node fails.
SWITCH_RULES: tuple[SwitchRule, ...] = (
    SwitchRule(SwitchRefusal.NOT_READY, lambda c: c.status.ready),
    SwitchRule(SwitchRefusal.HOLDER_MISMATCH, lambda c: c.status.holder == c.expected_holder),
    SwitchRule(SwitchRefusal.CATALOG_STALE, lambda c: not c.state.catalog_stale),
    SwitchRule(SwitchRefusal.GATEWAY_CHATS, lambda c: not c.host.in_flight),
    SwitchRule(SwitchRefusal.LAB_CHATS, lambda c: not c.status.lab_in_flight),
    SwitchRule(SwitchRefusal.FOREIGN_CHATS, lambda c: not c.status.foreign_in_flight),
    SwitchRule(SwitchRefusal.EXTERNAL_LOAD, lambda c: not c.status.external_load),
    SwitchRule(SwitchRefusal.UNHEALTHY, lambda c: c.is_healthy()),
    SwitchRule(SwitchRefusal.LEASED, lambda c: not c.is_leased()),
    SwitchRule(SwitchRefusal.DWELL, lambda c: c.dwell_over()),
    SwitchRule(
        SwitchRefusal.SAME_MODEL,
        lambda c: (
            c.entry.engine == "llama-cpp"
            or (c.status.active_engine, c.status.active_model) != (c.entry.engine, c.entry.id)
        ),
    ),
    SwitchRule(
        SwitchRefusal.DEFAULT_MODEL_FLOOR,
        lambda c: (
            not c.min_default_nodes
            or not c.state.at_default()
            or c.other_default_nodes() >= c.min_default_nodes
        ),
    ),
)


def first_refusal(candidate: SwitchCandidate) -> SwitchRefusal | None:
    """The reason of the first rule ``candidate`` fails, or ``None`` when it meets them all."""
    for rule in SWITCH_RULES:
        if not rule.met(candidate):
            return rule.refusal
    return None
