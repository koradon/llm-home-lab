"""One route decision per node: LAN first, Tailscale as the fallback.

Pure state with an injected clock: nothing here opens a connection. The gateway feeds it
probe results and request failures, and asks it which address to use. The decision lives
outside ``HostCapabilities`` so that a route change never looks like a registration change
(which rebuilds backends and drops client state).
"""

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Literal
from urllib.parse import urlparse

from llm_home_lab.registry.models import NodeAddress

RouteKind = Literal["lan", "tailscale"]
ProbeOutcome = Literal["up", "down", "wrong_node", "auth_refused"]
LegStatus = Literal["unknown", "up", "down", "wrong_node"]

RETURN_GOOD_CHECKS = 2
RETURN_STABLE_S = 30.0


def _host_of(url: str) -> str | None:
    hostname = urlparse(url).hostname
    return hostname.lower() if hostname else None


@dataclass(frozen=True)
class RouteEndpoints:
    lan_url: str | None
    tailscale_url: str | None


def resolve_endpoints(base_url: str, addresses: Sequence[NodeAddress] | None) -> RouteEndpoints:
    """The LAN address, else ``base_url``, plus the Tailscale address when one is saved.

    An http and an https URL for the same LAN host are one LAN route of one node: the typed
    LAN address wins and ``base_url`` only stands in when no LAN address is saved. No other
    address is ever derived or guessed.
    """
    lan = next((a.url for a in addresses or () if a.network_type == "lan"), None)
    tailscale = next((a.url for a in addresses or () if a.network_type == "tailscale"), None)
    return RouteEndpoints(lan_url=lan or base_url or None, tailscale_url=tailscale)


@dataclass(frozen=True)
class RouteTarget:
    kind: RouteKind
    url: str


@dataclass(frozen=True)
class ProbeTicket:
    kind: RouteKind
    url: str
    number: int


@dataclass
class _Leg:
    url: str
    status: LegStatus = "unknown"
    # Highest evidence number applied to this leg; anything numbered at or below it is stale.
    applied: int = 0
    auth_refused: bool = False

    def usable(self) -> bool:
        return self.status in ("unknown", "up")


class NodeRoute:
    """Which address carries a node's traffic right now."""

    def __init__(
        self,
        clock: Callable[[], float],
        *,
        good_checks: int = RETURN_GOOD_CHECKS,
        stable_for_s: float = RETURN_STABLE_S,
    ) -> None:
        self._clock = clock
        self._good_checks = good_checks
        self._stable_for_s = stable_for_s
        self._legs: dict[RouteKind, _Leg] = {}
        self._active: RouteKind | None = None
        self._enabled = True
        self._configured = False
        self._seq = 0
        self._lan_good_streak = 0
        # When the LAN last failed or changed; the 30 s of stability count from here.
        self._lan_unstable_since: float | None = None

    @property
    def enabled(self) -> bool:
        return self._enabled

    def configure(self, endpoints: RouteEndpoints, *, enabled: bool) -> None:
        """Apply the node's saved addresses and flag; idempotent for an unchanged node."""
        was_enabled = self._enabled
        self._enabled = enabled
        wanted: dict[RouteKind, str | None] = {
            "lan": endpoints.lan_url,
            "tailscale": endpoints.tailscale_url,
        }
        for kind, url in wanted.items():
            leg = self._legs.get(kind)
            if url is None:
                self._legs.pop(kind, None)
            elif leg is None:
                self._legs[kind] = _Leg(url)
                if kind == "lan" and self._configured:
                    self._mark_lan_unstable()
            elif leg.url != url:
                if _host_of(leg.url) == _host_of(url):
                    # Same host over another scheme or port: still the same route, but
                    # replies from the old URL are no longer evidence about the new one.
                    leg.url = url
                    leg.applied = self._next()
                else:
                    self._legs[kind] = _Leg(url, applied=self._next())
                    if kind == "lan":
                        self._mark_lan_unstable()
        if enabled and not was_enabled and self._configured:
            for leg in self._legs.values():
                leg.status = "unknown"
                leg.auth_refused = False
            self._active = None
            self._mark_lan_unstable()
        first = not self._configured
        self._configured = True
        if first:
            self._active = self._preferred_usable()
        else:
            self._evaluate()

    def target(self) -> RouteTarget | None:
        """The address new operations use, ``None`` when no traffic may be sent."""
        if not self._enabled or self._active is None:
            return None
        leg = self._legs.get(self._active)
        return None if leg is None else RouteTarget(self._active, leg.url)

    def endpoint(self, kind: RouteKind) -> RouteTarget | None:
        leg = self._legs.get(kind)
        return None if leg is None else RouteTarget(kind, leg.url)

    def read_targets(self) -> list[RouteTarget]:
        """Addresses a read-only question may try, current target first.

        The other address is included while it has not failed or answered as another node, so
        a node reachable only there is not mistaken for a silent one. When every address has
        failed there is no current target, and each address that did not answer as another node
        is still worth asking: a failed health probe does not prove the node dropped a chat.
        """
        if not self._enabled:
            return []
        current = self.target()
        if current is None:
            return [
                RouteTarget(kind, leg.url)
                for kind, leg in self._legs.items()
                if leg.status != "wrong_node"
            ]
        others = [
            RouteTarget(kind, leg.url)
            for kind, leg in self._legs.items()
            if kind != current.kind and leg.usable()
        ]
        return [current, *others]

    def probe_targets(self) -> list[RouteTarget]:
        """Addresses worth probing; empty for a disabled node, which gets no probes."""
        if not self._enabled:
            return []
        return [RouteTarget(kind, leg.url) for kind, leg in self._legs.items()]

    def needs_probe(self) -> bool:
        """Two addresses always need checking; a lone one only while it has no target.

        A lone address that is trusted has nothing to decide, but one that failed or answered
        as another node must be probed or the node could never recover.
        """
        return self._enabled and (len(self._legs) >= 2 or self.target() is None)

    def begin_probe(self, kind: RouteKind) -> ProbeTicket | None:
        leg = self._legs.get(kind)
        if not self._enabled or leg is None:
            return None
        return ProbeTicket(kind, leg.url, self._next())

    def finish_probe(self, ticket: ProbeTicket, outcome: ProbeOutcome) -> bool:
        """Apply a probe result unless a newer result or decision already covers it."""
        leg = self._legs.get(ticket.kind)
        if (
            not self._enabled
            or leg is None
            or leg.url != ticket.url
            or ticket.number <= leg.applied
        ):
            return False
        leg.applied = ticket.number
        self._apply(ticket.kind, leg, outcome)
        return True

    def report_fault(
        self, kind: RouteKind, url: str, outcome: Literal["down", "wrong_node"] = "down"
    ) -> RouteTarget | None:
        """Record evidence from live traffic and return the target to use next.

        Evidence gets a fresh number, so a probe that started earlier cannot overrule it.
        """
        leg = self._legs.get(kind)
        if self._enabled and leg is not None and leg.url == url:
            leg.applied = self._next()
            self._apply(kind, leg, outcome)
        return self.target()

    def snapshot(self) -> dict[str, object]:
        return {
            "enabled": self._enabled,
            "active": self._active if self._enabled else None,
            "routes": {
                kind: {
                    "url": leg.url,
                    "status": leg.status,
                    "auth_refused": leg.auth_refused,
                }
                for kind, leg in self._legs.items()
            },
        }

    def _next(self) -> int:
        self._seq += 1
        return self._seq

    def _mark_lan_unstable(self) -> None:
        self._lan_good_streak = 0
        self._lan_unstable_since = self._clock()

    def _apply(self, kind: RouteKind, leg: _Leg, outcome: ProbeOutcome) -> None:
        if outcome == "auth_refused":
            # Reachable and answering: a credential problem is not a route problem.
            leg.auth_refused = True
            return
        leg.auth_refused = False
        if outcome == "up":
            leg.status = "up"
            if kind == "lan":
                self._lan_good_streak += 1
        else:
            leg.status = outcome
            if kind == "lan":
                self._mark_lan_unstable()
        self._evaluate()

    def _lan_stable(self) -> bool:
        if self._lan_good_streak < self._good_checks:
            return False
        since = self._lan_unstable_since
        return since is None or self._clock() - since >= self._stable_for_s

    def _preferred_usable(self) -> RouteKind | None:
        for kind in ("lan", "tailscale"):
            leg = self._legs.get(kind)
            if leg is not None and leg.usable():
                return kind
        return None

    def _evaluate(self) -> None:
        lan = self._legs.get("lan")
        tailscale = self._legs.get("tailscale")
        lan_usable = lan is not None and lan.usable()
        tailscale_usable = tailscale is not None and tailscale.usable()
        if self._active == "lan" and lan_usable:
            return
        if self._active == "tailscale" and tailscale_usable:
            if lan is not None and lan.status == "up" and self._lan_stable():
                self._active = "lan"
            return
        if self._active == "tailscale":
            # Tailscale failed or was removed: any usable LAN is the only alternative left,
            # and waiting out the stability window would only mean no traffic at all.
            self._active = None
        if lan is not None and tailscale is not None and lan_usable and tailscale_usable:
            # Both answered, but the LAN has not earned its way back yet.
            lan_must_wait = lan.status == "up" and tailscale.status == "up"
            self._active = "tailscale" if lan_must_wait and not self._lan_stable() else "lan"
        elif lan_usable:
            self._active = "lan"
        elif tailscale_usable:
            self._active = "tailscale"
        else:
            self._active = None
