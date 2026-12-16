"""Route decision for one node: issue 137's preference, hysteresis and stale-probe rules."""

from llm_home_lab.registry.models import NodeAddress
from llm_home_lab.registry.route import NodeRoute, RouteEndpoints, resolve_endpoints

LAN = "http://192.168.1.20:8081"
TAILNET = "http://100.64.0.7:8081"


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _route(clock: Clock, *, lan: str | None = LAN, tailscale: str | None = TAILNET) -> NodeRoute:
    route = NodeRoute(clock)
    route.configure(RouteEndpoints(lan, tailscale), enabled=True)
    return route


def _check(route: NodeRoute, kind: str, outcome: str) -> None:
    ticket = route.begin_probe(kind)  # type: ignore[arg-type]
    assert ticket is not None
    route.finish_probe(ticket, outcome)  # type: ignore[arg-type]


def _kind(route: NodeRoute) -> str | None:
    target = route.target()
    return None if target is None else target.kind


def test_lan_is_preferred_when_both_addresses_are_up() -> None:
    clock = Clock()
    route = _route(clock)

    _check(route, "lan", "up")
    _check(route, "tailscale", "up")

    assert _kind(route) == "lan"


def test_lan_failure_moves_traffic_to_tailscale() -> None:
    clock = Clock()
    route = _route(clock)

    _check(route, "lan", "down")

    assert _kind(route) == "tailscale"


def test_return_to_lan_needs_two_good_checks_and_thirty_seconds_of_stability() -> None:
    clock = Clock()
    route = _route(clock)
    _check(route, "lan", "down")
    _check(route, "tailscale", "up")

    _check(route, "lan", "up")
    clock.now += 10
    _check(route, "lan", "up")
    after_two_checks_at_ten_seconds = _kind(route)
    clock.now += 19.9
    _check(route, "lan", "up")
    just_before_thirty = _kind(route)
    clock.now += 0.2
    _check(route, "lan", "up")

    assert after_two_checks_at_ten_seconds == "tailscale"
    assert just_before_thirty == "tailscale"
    assert _kind(route) == "lan"


def test_one_good_check_after_a_long_time_is_not_enough() -> None:
    clock = Clock()
    route = _route(clock)
    _check(route, "lan", "down")
    _check(route, "tailscale", "up")

    clock.now += 120
    _check(route, "lan", "up")

    assert _kind(route) == "tailscale"


def test_a_lan_failure_between_good_checks_restarts_the_count_and_the_window() -> None:
    clock = Clock()
    route = _route(clock)
    _check(route, "lan", "down")
    _check(route, "tailscale", "up")
    _check(route, "lan", "up")
    clock.now += 25
    _check(route, "lan", "down")

    clock.now += 10
    _check(route, "lan", "up")
    clock.now += 15
    _check(route, "lan", "up")
    before_window_ends = _kind(route)
    clock.now += 10
    _check(route, "lan", "up")

    assert before_window_ends == "tailscale"
    assert _kind(route) == "lan"


def test_a_late_good_reply_cannot_undo_a_newer_failure() -> None:
    clock = Clock()
    route = _route(clock)
    slow_good = route.begin_probe("lan")
    fast_bad = route.begin_probe("lan")
    assert slow_good is not None and fast_bad is not None

    route.finish_probe(fast_bad, "down")
    applied = route.finish_probe(slow_good, "up")

    assert applied is False
    assert _kind(route) == "tailscale"


def test_a_probe_started_before_a_traffic_failure_cannot_overrule_it() -> None:
    clock = Clock()
    route = _route(clock)
    early_probe = route.begin_probe("lan")
    assert early_probe is not None

    route.report_fault("lan", LAN)
    applied = route.finish_probe(early_probe, "up")

    assert applied is False
    assert _kind(route) == "tailscale"


def test_a_probe_of_a_replaced_address_is_ignored() -> None:
    clock = Clock()
    route = _route(clock)
    old_probe = route.begin_probe("lan")
    assert old_probe is not None

    route.configure(RouteEndpoints("http://192.168.1.99:8081", TAILNET), enabled=True)
    applied = route.finish_probe(old_probe, "down")

    assert applied is False
    assert route.target() is not None and route.target().kind == "lan"  # type: ignore[union-attr]


def test_an_authentication_refusal_never_changes_the_route() -> None:
    clock = Clock()
    route = _route(clock)

    _check(route, "lan", "auth_refused")
    on_lan = _kind(route)
    _check(route, "lan", "down")
    _check(route, "tailscale", "auth_refused")

    assert on_lan == "lan"
    assert _kind(route) == "tailscale"
    assert route.snapshot()["routes"]["tailscale"]["status"] == "unknown"  # type: ignore[index]


def test_an_address_answering_as_another_node_gets_no_traffic() -> None:
    clock = Clock()
    route = _route(clock, tailscale=None)

    _check(route, "lan", "wrong_node")

    assert route.target() is None


def test_a_disabled_node_has_no_target_and_no_probes() -> None:
    clock = Clock()
    route = NodeRoute(clock)

    route.configure(RouteEndpoints(LAN, TAILNET), enabled=False)

    assert route.target() is None
    assert route.probe_targets() == []
    assert route.begin_probe("lan") is None


def test_re_enabling_starts_from_unknown_and_prefers_lan() -> None:
    clock = Clock()
    route = _route(clock)
    _check(route, "lan", "down")
    route.configure(RouteEndpoints(LAN, TAILNET), enabled=False)

    route.configure(RouteEndpoints(LAN, TAILNET), enabled=True)

    assert _kind(route) == "lan"


def test_a_node_with_only_base_url_routes_through_it_and_guesses_nothing() -> None:
    endpoints = resolve_endpoints("http://nas.local:8081", None)
    route = NodeRoute(Clock())
    route.configure(endpoints, enabled=True)

    _check(route, "lan", "down")

    assert endpoints.tailscale_url is None
    assert route.target() is None


def test_lan_address_wins_over_base_url_and_scheme_variants_stay_one_route() -> None:
    addresses = [NodeAddress(url="https://nas.local:8081", network_type="lan")]

    endpoints = resolve_endpoints("http://nas.local:8081", addresses)

    assert endpoints == RouteEndpoints("https://nas.local:8081", None)


def test_changing_the_lan_scheme_keeps_the_same_route_without_a_new_window() -> None:
    clock = Clock()
    route = NodeRoute(clock)
    route.configure(RouteEndpoints("http://nas.local:8081", TAILNET), enabled=True)
    _check(route, "lan", "up")

    route.configure(RouteEndpoints("https://nas.local:8081", TAILNET), enabled=True)

    assert route.target() is not None
    assert route.target().url == "https://nas.local:8081"  # type: ignore[union-attr]


def test_a_read_may_try_the_other_address_until_it_fails_or_answers_as_another_node() -> None:
    clock = Clock()
    route = _route(clock)
    _check(route, "lan", "up")
    _check(route, "tailscale", "up")

    both = [(t.kind, t.url) for t in route.read_targets()]
    _check(route, "tailscale", "wrong_node")
    only_lan = [(t.kind, t.url) for t in route.read_targets()]

    assert both == [("lan", LAN), ("tailscale", TAILNET)]
    assert only_lan == [("lan", LAN)]


def test_a_read_has_no_address_for_a_disabled_node() -> None:
    route = NodeRoute(Clock())
    route.configure(RouteEndpoints(LAN, TAILNET), enabled=False)

    assert route.read_targets() == []


def test_a_read_still_tries_every_address_that_did_not_answer_as_another_node_when_all_failed() -> (
    None
):
    route = _route(Clock())
    _check(route, "lan", "down")
    _check(route, "tailscale", "down")

    assert route.target() is None
    assert [(t.kind, t.url) for t in route.read_targets()] == [("lan", LAN), ("tailscale", TAILNET)]

    _check(route, "tailscale", "wrong_node")

    assert [(t.kind, t.url) for t in route.read_targets()] == [("lan", LAN)]
