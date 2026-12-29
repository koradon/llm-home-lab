"""Prefix affinity: sessionless requests sharing model + system prompt reuse one node.

Source: LLHL-11 (Qwen4 cache routing) - spreading identical system prompts over nodes loses each
node's local prefix cache; the facts service sends thousands of such sessionless calls.
"""

from llm_home_lab.chat.models import ChatCompletionRequest, Message, TextPart, TextPartsMessage
from llm_home_lab.routing.engine import RoutingEngine, prefix_affinity_key
from llm_home_lab.routing.models import PolicyRule, RoutingCandidate, RoutingPolicy

# Long enough to fill the affinity head alone, so the user message is not part of the key.
CURATION_PROMPT_PL = "Jesteś redaktorem faktów o miejscach. Oceń fakt i odpowiedz w JSON. " * 40
CURATION_PROMPT_EN = "You are a place-facts editor. Judge each fact and answer in JSON only. " * 40
# Short, as a judge's is: most of what its calls share is the source text in the user message.
JUDGE_PROMPT = "You are a strict fact-checker. Decide whether the source supports the fact. " * 4
CASTLE_SOURCE = "The castle on the hill was first mentioned in 1294. " * 60
MILL_SOURCE = "The mill by the river ground grain until the flood of 1903. " * 60


class FakeBackend:
    def __init__(self, backend_id: str) -> None:
        self.backend_id = backend_id


def _request(system: str = CURATION_PROMPT_PL, user: str = "fakt 1", **kw: object):
    messages = [Message(role="system", content=system), Message(role="user", content=user)]
    return ChatCompletionRequest(model=str(kw.pop("model", "qwen4")), messages=messages, **kw)


def _nodes(**latencies: float) -> list[RoutingCandidate]:
    return [
        RoutingCandidate(backend=FakeBackend(name), latency_ms=ms, context_window=32768)
        for name, ms in latencies.items()
    ]


def _engine(**kw: object) -> RoutingEngine:
    policy = RoutingPolicy(rules=[PolicyRule(name="lat", score_fn=lambda c, ctx: -c.latency_ms)])
    return RoutingEngine(policy, **kw)  # type: ignore[arg-type]


def _loads(**busy_of_8: int) -> list[RoutingCandidate]:
    """Nodes scored as the gateway scores them: by the share of their 8 slots in use."""
    return _nodes(**{name: busy / 8 for name, busy in busy_of_8.items()})


def _judge(source: str, fact: str = "fact 1") -> ChatCompletionRequest:
    return _request(JUDGE_PROMPT, f"SOURCE:\n{source}\n\nFACT:\n{fact}")


def test_the_warm_node_keeps_a_prompt_while_it_is_one_slot_busier():
    engine = _engine()
    engine.select_backend(_request(), _loads(a=0, b=0))

    decision = engine.select_backend(_request(), _loads(a=1, b=0))

    assert decision.backend_id == "a"


def test_a_prompt_moves_to_an_idle_node_when_the_warm_one_is_two_slots_busier():
    engine = _engine()
    engine.select_backend(_request(), _loads(a=0, b=0))

    decision = engine.select_backend(_request(), _loads(a=2, b=0))

    assert decision.backend_id == "b"
    assert engine.prefix_backend_for(_request()) == "b"


def test_calls_about_one_source_share_a_node_and_another_source_goes_to_the_idle_one():
    engine = _engine()
    engine.select_backend(_judge(CASTLE_SOURCE), _loads(a=0, b=0))

    same_source = engine.select_backend(_judge(CASTLE_SOURCE, "fact 2"), _loads(a=1, b=0))
    other_source = engine.select_backend(_judge(MILL_SOURCE), _loads(a=1, b=0))

    assert same_source.backend_id == "a"
    assert other_source.backend_id == "b"


def test_a_long_system_prompt_is_the_whole_key():
    first, second = _request(user=CASTLE_SOURCE), _request(user=MILL_SOURCE)

    keys = {prefix_affinity_key(request, 200) for request in (first, second)}

    assert len(keys) == 1
    assert None not in keys


def test_text_moved_from_the_system_to_the_user_message_changes_the_key():
    first = _request(system="x" * 300, user="y" * 100)
    second = _request(system="x" * 300 + "y" * 50, user="y" * 50)

    assert prefix_affinity_key(first, 200) != prefix_affinity_key(second, 200)


def test_only_the_first_user_message_is_part_of_the_key():
    opening = _judge(CASTLE_SOURCE[:300])
    later = opening.model_copy(
        update={
            "messages": [
                *opening.messages,
                Message(role="assistant", content="supported"),
                Message(role="user", content="And the next fact?"),
            ]
        }
    )

    assert prefix_affinity_key(later, 200) == prefix_affinity_key(opening, 200)


def test_same_system_prompt_stays_on_first_node_when_another_becomes_faster_within_slack():
    engine = _engine(prefix_affinity_slack=100.0)
    engine.select_backend(_request(), _nodes(a=10.0, b=50.0, c=60.0))

    decision = engine.select_backend(_request(user="fakt 2"), _nodes(a=90.0, b=20.0, c=60.0))

    assert decision.backend_id == "a"


def test_affinity_is_dropped_when_warm_node_is_slower_than_best_by_more_than_slack():
    engine = _engine(prefix_affinity_slack=100.0)
    engine.select_backend(_request(), _nodes(a=10.0, b=50.0))

    decision = engine.select_backend(_request(), _nodes(a=500.0, b=20.0))

    assert decision.backend_id == "b"
    assert engine.prefix_backend_for(_request()) == "b"


def test_affinity_falls_back_to_scoring_when_warm_node_left_the_candidates():
    engine = _engine()
    engine.select_backend(_request(), _nodes(a=10.0, b=50.0))

    decision = engine.select_backend(_request(), _nodes(b=50.0, c=70.0))

    assert decision.backend_id == "b"


def test_different_language_prompts_are_pinned_independently():
    engine = _engine()
    engine.select_backend(_request(CURATION_PROMPT_PL), _nodes(a=10.0, b=50.0))

    decision = engine.select_backend(_request(CURATION_PROMPT_EN), _nodes(a=200.0, b=50.0))

    assert decision.backend_id == "b"
    assert engine.prefix_backend_for(_request(CURATION_PROMPT_PL)) == "a"


def test_same_prompt_on_another_model_does_not_share_a_pin():
    engine = _engine()
    engine.select_backend(_request(model="qwen4"), _nodes(a=10.0, b=50.0))

    assert engine.prefix_backend_for(_request(model="gemma")) is None


# LLHL-161 plan: an alias must not make a second pin for a model.
def test_an_alias_and_the_full_id_share_one_pin():
    engine = _engine(prefix_affinity_slack=100.0)
    full_id = "unsloth/Qwen4-35B-A3B-GGUF:UD-Q4_K_M"
    by_alias, by_id = _request(model="qwen4-35b-a3b"), _request(model=full_id)
    engine.select_backend(by_alias, _nodes(a=10.0, b=50.0), canonical_model=full_id)

    decision = engine.select_backend(by_id, _nodes(a=50.0, b=10.0), canonical_model=full_id)

    assert decision.backend_id == "a"
    assert engine.prefix_backend_for(by_alias, full_id) == "a"


def test_session_identity_takes_precedence_and_creates_no_prefix_pin():
    engine = _engine()
    engine.select_backend(_request(), _nodes(a=10.0, b=50.0), session_id="s1")

    assert engine.prefix_backend_for(_request()) is None
    assert engine.sticky_backend_for("s1", "qwen4") == "a"


def test_a_short_opening_is_not_pinned():
    engine = _engine()
    request = _request(system="Be brief.")

    engine.select_backend(request, _nodes(a=10.0, b=50.0))

    assert prefix_affinity_key(request, 200) is None
    assert engine.prefix_backend_for(request) is None


def test_disabled_affinity_scores_every_request_independently():
    engine = _engine(prefix_affinity_enabled=False)
    engine.select_backend(_request(), _nodes(a=10.0, b=50.0))

    decision = engine.select_backend(_request(), _nodes(a=90.0, b=20.0))

    assert decision.backend_id == "b"


def test_oldest_prefix_pin_is_evicted_beyond_the_cap():
    engine = _engine(prefix_affinity_max_entries=2)
    prompts = [f"prompt {i} " + "x" * 300 for i in range(3)]
    for prompt in prompts:
        engine.select_backend(_request(prompt), _nodes(a=10.0))

    assert engine.prefix_backend_for(_request(prompts[0])) is None
    assert engine.prefix_backend_for(_request(prompts[2])) == "a"


def test_text_part_system_message_hashes_like_the_same_plain_string():
    plain = _request()
    parts = ChatCompletionRequest(
        model="qwen4",
        messages=[
            TextPartsMessage(
                role="system", content=[TextPart(type="text", text=CURATION_PROMPT_PL)]
            ),
            Message(role="user", content="x"),
        ],
    )

    assert prefix_affinity_key(parts, 200) == prefix_affinity_key(plain, 200)
