"""Prefix affinity: sessionless requests sharing model + system prompt reuse one node.

Source: LLHL-11 (Qwen4 cache routing) - spreading identical system prompts over nodes loses each
node's local prefix cache; the facts service sends thousands of such sessionless calls.
"""

from llm_home_lab.chat.models import ChatCompletionRequest, Message, TextPart, TextPartsMessage
from llm_home_lab.routing.engine import RoutingEngine, prefix_affinity_key
from llm_home_lab.routing.models import PolicyRule, RoutingCandidate, RoutingPolicy

CURATION_PROMPT_PL = "Jesteś redaktorem faktów o miejscach. Oceń fakt i odpowiedz w JSON. " * 5
CURATION_PROMPT_EN = "You are a place-facts editor. Judge each fact and answer in JSON only. " * 5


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
    engine = _engine()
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


def test_short_system_prompt_is_not_pinned():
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
