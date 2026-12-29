import sqlite3
from datetime import UTC, datetime, timedelta

import pytest

from llm_home_lab.chat.models import ChatCompletionRequest, Message
from llm_home_lab.routing.engine import RoutingEngine
from llm_home_lab.routing.models import (
    NoAvailableBackendError,
    PolicyRule,
    RoutingCandidate,
    RoutingPolicy,
)
from llm_home_lab.routing.store import StickySessionStore

T0 = datetime(2026, 1, 1, tzinfo=UTC)


class FakeBackend:
    def __init__(self, backend_id: str) -> None:
        self.backend_id = backend_id


def _request(**overrides: object) -> ChatCompletionRequest:
    defaults: dict[str, object] = {
        "model": "test-model",
        "messages": [Message(role="user", content="hi")],
    }
    defaults.update(overrides)
    return ChatCompletionRequest(**defaults)


def _candidate(
    backend_id: str, latency_ms: float = 0.0, context_window: int = 8192
) -> RoutingCandidate:
    return RoutingCandidate(
        backend=FakeBackend(backend_id),
        latency_ms=latency_ms,
        context_window=context_window,
    )


def _lower_latency_wins_policy() -> RoutingPolicy:
    return RoutingPolicy(
        rules=[
            PolicyRule(
                name="prefer-lower-latency", score_fn=lambda candidate, ctx: -candidate.latency_ms
            )
        ]
    )


def test_latency_preferring_rule_selects_the_fastest_healthy_candidate():
    policy = _lower_latency_wins_policy()
    engine = RoutingEngine(policy)
    candidates = [_candidate("slow", latency_ms=200.0), _candidate("fast", latency_ms=20.0)]

    decision = engine.select_backend(_request(), candidates)

    assert decision.backend_id == "fast"


def test_task_type_rule_contributes_score_for_a_matching_request():
    policy = RoutingPolicy(
        rules=[PolicyRule(name="prefer-code", task_type="code", score_fn=lambda c, ctx: 10.0)]
    )
    engine = RoutingEngine(policy)
    candidates = [_candidate("only-candidate")]

    decision = engine.select_backend(_request(task_type="code"), candidates)

    assert decision.scores["only-candidate"] == 10.0
    assert "prefer-code" in decision.matched_rules["only-candidate"]


def test_task_type_rule_does_not_contribute_for_a_non_matching_request():
    policy = RoutingPolicy(
        rules=[PolicyRule(name="prefer-code", task_type="code", score_fn=lambda c, ctx: 10.0)]
    )
    engine = RoutingEngine(policy)
    candidates = [_candidate("only-candidate")]

    decision = engine.select_backend(_request(task_type="general"), candidates)

    assert decision.scores["only-candidate"] == 0.0
    assert decision.matched_rules["only-candidate"] == []


def test_token_budget_excludes_undersized_backends():
    policy = RoutingPolicy(
        rules=[
            PolicyRule(
                name="always-prefer-undersized",
                score_fn=lambda c, ctx: 100.0 if c.backend.backend_id == "undersized" else 0.0,
            )
        ]
    )
    engine = RoutingEngine(policy)
    long_message = Message(role="user", content="x" * 40)
    candidates = [
        _candidate("undersized", context_window=5),
        _candidate("adequate", context_window=8192),
    ]

    decision = engine.select_backend(_request(messages=[long_message]), candidates)

    assert decision.backend_id == "adequate"
    assert "undersized" not in decision.scores


def test_reasoning_in_the_history_does_not_exclude_a_node_whose_window_fits_the_text():
    """GitHub issue 239: reasoning in the history leaves the choice of node as it was."""
    engine = RoutingEngine(_lower_latency_wins_policy())
    history = [
        {"role": "user", "content": "Weather in Gdansk?"},
        {"role": "assistant", "content": "Rain, 12 C.", "reasoning_content": "Think. " * 100},
        {"role": "user", "content": "Do I need an umbrella?"},
    ]
    candidates = [_candidate("fits-the-text", context_window=30)]

    decision = engine.select_backend(_request(messages=history), candidates)

    assert decision.backend_id == "fits-the-text"


def test_no_eligible_candidates_raises_no_available_backend_error():
    policy = _lower_latency_wins_policy()
    engine = RoutingEngine(policy)
    long_message = Message(role="user", content="x" * 40)
    candidates = [_candidate("undersized", context_window=5)]

    with pytest.raises(NoAvailableBackendError):
        engine.select_backend(_request(messages=[long_message]), candidates)


def test_routing_decisions_are_reproducible_for_identical_inputs():
    policy = _lower_latency_wins_policy()
    engine = RoutingEngine(policy)
    candidates = [_candidate("a", latency_ms=50.0), _candidate("b", latency_ms=10.0)]
    request = _request()

    first = engine.select_backend(request, candidates)
    second = engine.select_backend(request, candidates)

    assert first == second


def test_equal_scores_break_ties_by_backend_id_not_iteration_order():
    policy = RoutingPolicy(rules=[PolicyRule(name="flat", score_fn=lambda c, ctx: 1.0)])
    engine = RoutingEngine(policy)

    decision_ordered_z_then_a = engine.select_backend(
        _request(), [_candidate("zebra"), _candidate("apple")]
    )
    decision_ordered_a_then_z = engine.select_backend(
        _request(), [_candidate("apple"), _candidate("zebra")]
    )

    assert decision_ordered_z_then_a.backend_id == "apple"
    assert decision_ordered_a_then_z.backend_id == "apple"


def test_sticky_routing_records_the_winning_backend_on_first_turn():
    policy = _lower_latency_wins_policy()
    engine = RoutingEngine(policy)
    candidates = [_candidate("slow", latency_ms=200.0), _candidate("fast", latency_ms=20.0)]

    decision = engine.select_backend(_request(), candidates, session_id="session-1")

    assert decision.backend_id == "fast"
    assert engine.sticky_backend_for("session-1", "test-model") == "fast"


def test_sticky_routing_reuses_the_recorded_backend_on_later_turns_without_rescoring():
    policy = _lower_latency_wins_policy()
    engine = RoutingEngine(policy)
    first_turn_candidates = [
        _candidate("slow", latency_ms=200.0),
        _candidate("fast", latency_ms=20.0),
    ]
    engine.select_backend(_request(), first_turn_candidates, session_id="session-1")

    # On the next turn "slow" would now win on latency alone, but stickiness should override that.
    later_turn_candidates = [
        _candidate("slow", latency_ms=1.0),
        _candidate("fast", latency_ms=999.0),
    ]
    decision = engine.select_backend(_request(), later_turn_candidates, session_id="session-1")

    assert decision.backend_id == "fast"


def test_sticky_routing_falls_back_when_recorded_backend_is_no_longer_a_candidate():
    policy = _lower_latency_wins_policy()
    engine = RoutingEngine(policy)
    engine.select_backend(
        _request(),
        [_candidate("slow", latency_ms=200.0), _candidate("fast", latency_ms=20.0)],
        session_id="session-1",
    )

    remaining_candidates = [_candidate("slow", latency_ms=200.0)]
    decision = engine.select_backend(_request(), remaining_candidates, session_id="session-1")

    assert decision.backend_id == "slow"
    # The sticky record is left alone for "fast" to recover, not overwritten to "slow".
    assert engine.sticky_backend_for("session-1", "test-model") == "fast"


def test_sticky_routing_can_be_disabled():
    policy = _lower_latency_wins_policy()
    engine = RoutingEngine(policy, sticky_sessions_enabled=False)
    engine.select_backend(
        _request(),
        [_candidate("slow", latency_ms=200.0), _candidate("fast", latency_ms=20.0)],
        session_id="session-1",
    )

    later_turn_candidates = [
        _candidate("slow", latency_ms=1.0),
        _candidate("fast", latency_ms=999.0),
    ]
    decision = engine.select_backend(_request(), later_turn_candidates, session_id="session-1")

    assert decision.backend_id == "slow"


def test_routing_without_a_session_id_never_applies_sticky_logic():
    policy = _lower_latency_wins_policy()
    engine = RoutingEngine(policy)
    engine.select_backend(
        _request(), [_candidate("slow", latency_ms=200.0), _candidate("fast", latency_ms=20.0)]
    )

    later_turn_candidates = [
        _candidate("slow", latency_ms=1.0),
        _candidate("fast", latency_ms=999.0),
    ]
    decision = engine.select_backend(_request(), later_turn_candidates)

    assert decision.backend_id == "slow"


def test_sticky_assignments_survive_engine_restart_with_sqlite_store(tmp_path):
    db_path = str(tmp_path / "sticky.db")
    policy = _lower_latency_wins_policy()
    first_engine = RoutingEngine(policy, sticky_db_path=db_path)
    first_engine.select_backend(
        _request(),
        [_candidate("slow", latency_ms=200.0), _candidate("fast", latency_ms=20.0)],
        session_id="session-1",
    )
    restarted_engine = RoutingEngine(policy, sticky_db_path=db_path)
    later_turn_candidates = [
        _candidate("slow", latency_ms=1.0),
        _candidate("fast", latency_ms=999.0),
    ]

    decision = restarted_engine.select_backend(
        _request(), later_turn_candidates, session_id="session-1"
    )

    assert decision.backend_id == "fast"
    assert restarted_engine.sticky_backend_for("session-1", "test-model") == "fast"


def test_unhealthy_sticky_backend_falls_back_without_overwriting_persisted_assignment(tmp_path):
    db_path = str(tmp_path / "sticky.db")
    policy = _lower_latency_wins_policy()
    engine = RoutingEngine(policy, sticky_db_path=db_path)
    engine.select_backend(
        _request(),
        [_candidate("slow", latency_ms=200.0), _candidate("fast", latency_ms=20.0)],
        session_id="session-1",
    )

    fallback = engine.select_backend(
        _request(),
        [_candidate("slow", latency_ms=200.0)],
        session_id="session-1",
    )

    assert fallback.backend_id == "slow"
    restarted_engine = RoutingEngine(policy, sticky_db_path=db_path)
    assert restarted_engine.sticky_backend_for("session-1", "test-model") == "fast"


def test_failed_sticky_save_does_not_publish_assignment(tmp_path):
    db_path = str(tmp_path / "sticky.db")
    engine = RoutingEngine(_lower_latency_wins_policy(), sticky_db_path=db_path)
    with sqlite3.connect(db_path) as connection:
        connection.execute(
            "CREATE TRIGGER reject_sticky BEFORE INSERT ON sticky_model_sessions "
            "BEGIN SELECT RAISE(FAIL, 'storage unavailable'); END"
        )

    with pytest.raises(sqlite3.IntegrityError):
        engine.select_backend(
            _request(), [_candidate("fast", latency_ms=20.0)], session_id="session-1"
        )

    assert engine.sticky_backend_for("session-1", "test-model") is None

    with sqlite3.connect(db_path) as connection:
        connection.execute("DROP TRIGGER reject_sticky")
    engine.select_backend(_request(), [_candidate("fast", latency_ms=20.0)], session_id="session-1")
    restarted = RoutingEngine(_lower_latency_wins_policy(), sticky_db_path=db_path)
    assert restarted.sticky_backend_for("session-1", "test-model") == "fast"


def test_sticky_store_is_not_written_when_sticky_sessions_are_disabled(tmp_path):
    db_path = str(tmp_path / "sticky.db")
    policy = _lower_latency_wins_policy()
    disabled_engine = RoutingEngine(policy, sticky_sessions_enabled=False, sticky_db_path=db_path)

    disabled_engine.select_backend(
        _request(),
        [_candidate("slow", latency_ms=200.0), _candidate("fast", latency_ms=20.0)],
        session_id="session-1",
    )

    reloaded_engine = RoutingEngine(policy, sticky_db_path=db_path)
    assert reloaded_engine.sticky_backend_for("session-1", "test-model") is None


class _Clock:
    def __init__(self, at: datetime) -> None:
        self.at = at

    def __call__(self) -> datetime:
        return self.at


def _stored_sessions(db_path: str) -> dict[str, str]:
    with sqlite3.connect(db_path) as connection:
        return dict(connection.execute("SELECT session_id, backend_id FROM sticky_model_sessions"))


def _route(engine: RoutingEngine, session_id: str, winner: str = "fast") -> str:
    loser = "slow" if winner == "fast" else "fast"
    candidates = [_candidate(winner, latency_ms=1.0), _candidate(loser, latency_ms=100.0)]
    return engine.select_backend(_request(), candidates, session_id=session_id).backend_id


def test_a_binding_idle_past_the_ttl_is_dropped_when_the_engine_loads(tmp_path):
    db_path = str(tmp_path / "sticky.db")
    clock = _Clock(T0)
    ttl = timedelta(hours=1)
    engine = RoutingEngine(
        _lower_latency_wins_policy(), sticky_db_path=db_path, sticky_session_ttl=ttl, clock=clock
    )
    _route(engine, "idle")
    clock.at = T0 + timedelta(minutes=30)
    _route(engine, "recent")

    restarted = RoutingEngine(
        _lower_latency_wins_policy(),
        sticky_db_path=db_path,
        sticky_session_ttl=ttl,
        clock=_Clock(T0 + ttl),
    )

    assert (
        restarted.sticky_backend_for("idle", "test-model"),
        restarted.sticky_backend_for("recent", "test-model"),
    ) == (
        None,
        "fast",
    )
    assert _stored_sessions(db_path) == {"recent": "fast"}


def test_rows_over_the_cap_are_dropped_oldest_first_when_the_engine_loads(tmp_path):
    db_path = str(tmp_path / "sticky.db")
    store = StickySessionStore(db_path)
    for minute, session_id in enumerate(["oldest", "middle", "newest"]):
        store.save(session_id, "test-model", "fast", updated_at=T0 + timedelta(minutes=minute))

    restarted = RoutingEngine(
        _lower_latency_wins_policy(),
        sticky_db_path=db_path,
        sticky_session_max_entries=2,
        clock=_Clock(T0 + timedelta(minutes=3)),
    )

    assert restarted.sticky_backend_for("oldest", "test-model") is None
    assert _stored_sessions(db_path) == {"middle": "fast", "newest": "fast"}


def test_a_session_idle_past_the_ttl_is_routed_afresh_and_bound_again(tmp_path):
    db_path = str(tmp_path / "sticky.db")
    clock = _Clock(T0)
    ttl = timedelta(hours=1)
    engine = RoutingEngine(
        _lower_latency_wins_policy(), sticky_db_path=db_path, sticky_session_ttl=ttl, clock=clock
    )
    _route(engine, "session-1", winner="fast")
    clock.at = T0 + ttl

    chosen = _route(engine, "session-1", winner="slow")

    assert chosen == "slow"
    assert _stored_sessions(db_path) == {"session-1": "slow"}


def test_a_new_binding_drops_bindings_idle_past_the_ttl(tmp_path):
    db_path = str(tmp_path / "sticky.db")
    clock = _Clock(T0)
    ttl = timedelta(hours=1)
    engine = RoutingEngine(
        _lower_latency_wins_policy(), sticky_db_path=db_path, sticky_session_ttl=ttl, clock=clock
    )
    _route(engine, "idle")
    clock.at = T0 + ttl

    _route(engine, "new")

    assert _stored_sessions(db_path) == {"new": "fast"}


def test_a_new_binding_over_the_cap_drops_the_least_recently_used_session(tmp_path):
    db_path = str(tmp_path / "sticky.db")
    clock = _Clock(T0)
    engine = RoutingEngine(
        _lower_latency_wins_policy(),
        sticky_db_path=db_path,
        sticky_session_max_entries=2,
        clock=clock,
    )
    _route(engine, "first")
    clock.at = T0 + timedelta(seconds=1)
    _route(engine, "second")
    clock.at = T0 + timedelta(seconds=2)
    _route(engine, "first")
    clock.at = T0 + timedelta(seconds=3)

    _route(engine, "third")

    assert engine.sticky_backend_for("second", "test-model") is None
    assert _stored_sessions(db_path) == {"first": "fast", "third": "fast"}


def test_using_a_session_drops_bindings_idle_past_the_ttl(tmp_path):
    db_path = str(tmp_path / "sticky.db")
    clock = _Clock(T0)
    ttl = timedelta(hours=1)
    engine = RoutingEngine(
        _lower_latency_wins_policy(), sticky_db_path=db_path, sticky_session_ttl=ttl, clock=clock
    )
    _route(engine, "idle")
    clock.at = T0 + timedelta(minutes=30)
    _route(engine, "busy")
    clock.at = T0 + ttl

    _route(engine, "busy")

    assert _stored_sessions(db_path) == {"busy": "fast"}


def test_a_restart_keeps_the_most_recently_used_session_when_a_new_one_goes_over_the_cap(
    tmp_path,
):
    db_path = str(tmp_path / "sticky.db")
    clock = _Clock(T0)
    engine = RoutingEngine(
        _lower_latency_wins_policy(),
        sticky_db_path=db_path,
        sticky_session_max_entries=2,
        clock=clock,
    )
    _route(engine, "first")
    clock.at = T0 + timedelta(seconds=1)
    _route(engine, "second")
    clock.at = T0 + timedelta(seconds=2)
    _route(engine, "first")
    restarted = RoutingEngine(
        _lower_latency_wins_policy(),
        sticky_db_path=db_path,
        sticky_session_max_entries=2,
        clock=_Clock(T0 + timedelta(seconds=3)),
    )

    _route(restarted, "third")

    assert _stored_sessions(db_path) == {"first": "fast", "third": "fast"}


def test_a_session_in_use_keeps_its_binding_past_the_ttl_and_across_a_restart(tmp_path):
    db_path = str(tmp_path / "sticky.db")
    clock = _Clock(T0)
    ttl = timedelta(hours=1)
    engine = RoutingEngine(
        _lower_latency_wins_policy(), sticky_db_path=db_path, sticky_session_ttl=ttl, clock=clock
    )
    _route(engine, "busy", winner="fast")
    clock.at = T0 + timedelta(minutes=50)
    _route(engine, "busy", winner="slow")
    clock.at = T0 + timedelta(minutes=90)

    chosen = _route(engine, "busy", winner="slow")
    restarted = RoutingEngine(
        _lower_latency_wins_policy(),
        sticky_db_path=db_path,
        sticky_session_ttl=ttl,
        clock=_Clock(T0 + timedelta(minutes=90)),
    )

    assert chosen == "fast"
    assert restarted.sticky_backend_for("busy", "test-model") == "fast"


# LLHL-161 plan: ordinary Qwen4 and its T3 variant are two models, each with its own cache.
QWEN4 = "unsloth/Qwen4-35B-A3B-GGUF:UD-Q4_K_M"
QWEN4_ALIAS = "qwen4-35b-a3b"
QWEN4_T3 = "qwen4-35b-a3b-loop-t3"


def _route_model(
    engine: RoutingEngine, canonical_model: str, winner: str, *, name: str | None = None, **kw: str
) -> str:
    """Route a chat of session-1 naming the model ``name``, with ``winner`` ahead on latency."""
    loser = "slow" if winner == "fast" else "fast"
    return engine.select_backend(
        _request(model=name or canonical_model),
        [_candidate(winner, latency_ms=1.0), _candidate(loser, latency_ms=100.0)],
        session_id="session-1",
        canonical_model=canonical_model,
        **kw,
    ).backend_id


def _write_as_the_previous_gateway(db_path: str, backend_id: str, at: datetime) -> None:
    """The statements of the gateway before per-model bindings, at its start and on a chat."""
    with sqlite3.connect(db_path) as connection:
        connection.execute(
            "CREATE TABLE IF NOT EXISTS sticky_sessions (session_id TEXT PRIMARY KEY, "
            "backend_id TEXT NOT NULL, updated_at TEXT NOT NULL)"
        )
        connection.execute("SELECT session_id, backend_id, updated_at FROM sticky_sessions")
        connection.execute(
            "INSERT INTO sticky_sessions (session_id, backend_id, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT(session_id) DO UPDATE SET backend_id = excluded.backend_id, "
            "updated_at = excluded.updated_at",
            ("session-1", backend_id, at.isoformat()),
        )


def _previous_gateway_rows(db_path: str) -> list[tuple[str, str]]:
    with sqlite3.connect(db_path) as connection:
        return connection.execute("SELECT session_id, backend_id FROM sticky_sessions").fetchall()


def _engine_at(db_path: str, at: datetime) -> RoutingEngine:
    return RoutingEngine(_lower_latency_wins_policy(), sticky_db_path=db_path, clock=_Clock(at))


def test_a_session_keeps_a_node_for_each_of_its_models_across_a_restart(tmp_path):
    db_path = str(tmp_path / "sticky.db")
    engine = _engine_at(db_path, T0)
    _route_model(engine, QWEN4, winner="fast")
    _route_model(engine, QWEN4_T3, winner="slow")
    restarted = _engine_at(db_path, T0)

    chosen = [
        _route_model(restarted, QWEN4, winner="slow"),
        _route_model(restarted, QWEN4_T3, winner="fast"),
    ]

    assert chosen == ["fast", "slow"]


def test_a_model_keeps_its_node_when_the_session_names_it_by_alias_or_id():
    engine = RoutingEngine(_lower_latency_wins_policy())
    _route_model(engine, QWEN4, winner="fast", name=QWEN4_ALIAS)

    chosen = _route_model(engine, QWEN4, winner="slow", name=QWEN4)

    assert chosen == "fast"
    assert engine.sticky_backend_for("session-1", QWEN4_ALIAS) is None


# LLHL-161 plan: the rows stored before the upgrade survive it.
def test_a_binding_stored_without_a_model_goes_to_the_first_model_that_uses_it(tmp_path):
    db_path = str(tmp_path / "sticky.db")
    _write_as_the_previous_gateway(db_path, "fast", T0)
    engine = _engine_at(db_path, T0 + timedelta(minutes=1))

    first_model = _route_model(engine, QWEN4, winner="slow")
    second_model = _route_model(engine, QWEN4_T3, winner="slow")

    assert (first_model, second_model) == ("fast", "slow")
    assert _previous_gateway_rows(db_path) == []


def test_a_binding_stored_without_a_model_waits_while_its_node_is_away(tmp_path):
    db_path = str(tmp_path / "sticky.db")
    _write_as_the_previous_gateway(db_path, "fast", T0)
    engine = _engine_at(db_path, T0 + timedelta(minutes=1))
    away = engine.select_backend(
        _request(model=QWEN4), [_candidate("slow")], session_id="session-1"
    ).backend_id

    back = _route_model(engine, QWEN4, winner="slow")

    assert (away, back) == ("slow", "fast")


def test_a_lost_chat_moves_a_binding_stored_without_a_model(tmp_path):
    db_path = str(tmp_path / "sticky.db")
    _write_as_the_previous_gateway(db_path, "fast", T0)
    engine = _engine_at(db_path, T0 + timedelta(minutes=1))

    engine.select_backend(
        _request(model=QWEN4),
        [_candidate("slow")],
        session_id="session-1",
        rebind_sticky_from="fast",
    )

    assert engine.sticky_backend_for("session-1", QWEN4) == "slow"
    assert _previous_gateway_rows(db_path) == []


# LLHL-161 plan: going back to the previous gateway must not break its start.
def test_the_previous_gateway_can_use_the_database_and_its_later_binding_wins(tmp_path):
    db_path = str(tmp_path / "sticky.db")
    engine = _engine_at(db_path, T0)
    _route_model(engine, QWEN4, winner="fast")
    _route_model(engine, QWEN4_T3, winner="fast")

    _write_as_the_previous_gateway(db_path, "slow", T0 + timedelta(minutes=5))
    upgraded_again = _engine_at(db_path, T0 + timedelta(minutes=6))

    assert _route_model(upgraded_again, QWEN4, winner="fast") == "slow"
