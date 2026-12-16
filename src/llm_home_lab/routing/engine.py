import hashlib
from collections import OrderedDict
from collections.abc import Sequence

from llm_home_lab.api.models import ChatCompletionRequest, Message
from llm_home_lab.routing.models import (
    NoAvailableBackendError,
    RoutingCandidate,
    RoutingContext,
    RoutingDecision,
    RoutingPolicy,
)
from llm_home_lab.routing.store import StickySessionStore


def _estimate_token_budget(request: ChatCompletionRequest) -> int:
    total_chars = 0
    for message in request.messages:
        if isinstance(message, Message):
            total_chars += len(message.content)
        else:
            total_chars += len(message.model_dump_json(exclude={"role"}, exclude_unset=True))
    total_chars += sum(
        len(tool.model_dump_json(exclude_unset=True)) for tool in request.tools or ()
    )
    return -(-total_chars // 4)


DEFAULT_PREFIX_AFFINITY_SLACK = 250.0
DEFAULT_PREFIX_AFFINITY_MIN_CHARS = 200
DEFAULT_PREFIX_AFFINITY_MAX_ENTRIES = 1024


def _system_prompt_text(request: ChatCompletionRequest) -> str:
    parts: list[str] = []
    for message in request.messages:
        if message.role != "system":
            continue
        content = message.content
        if isinstance(content, str):
            parts.append(content)
        elif content is not None:
            parts.append("".join(p.text for p in content))
    return "\n".join(parts)


def prefix_affinity_key(request: ChatCompletionRequest, min_chars: int) -> str | None:
    """Hash of model + system prompt, or None when the prompt is too short to be worth a warm node.

    The language is not a separate input: callers such as the facts service build a different
    system prompt per language, so the prompt text already separates them.
    """
    text = _system_prompt_text(request)
    if len(text) < min_chars:
        return None
    digest = hashlib.sha256()
    digest.update(request.model.encode())
    digest.update(b"\0")
    digest.update(text.encode())
    return digest.hexdigest()


def _score_candidates(
    policy: RoutingPolicy, eligible: Sequence[RoutingCandidate], context: RoutingContext
) -> tuple[dict[str, float], dict[str, list[str]]]:
    scores: dict[str, float] = {}
    matched_rules: dict[str, list[str]] = {}
    for candidate in eligible:
        total = 0.0
        matched: list[str] = []
        for rule in policy.rules:
            if rule.applies_to(context.task_type):
                total += rule.score_fn(candidate, context)
                matched.append(rule.name)
        scores[candidate.backend.backend_id] = total
        matched_rules[candidate.backend.backend_id] = matched
    return scores, matched_rules


class RoutingEngine:
    def __init__(
        self,
        policy: RoutingPolicy,
        sticky_sessions_enabled: bool = True,
        sticky_db_path: str | None = None,
        prefix_affinity_enabled: bool = True,
        prefix_affinity_slack: float = DEFAULT_PREFIX_AFFINITY_SLACK,
        prefix_affinity_min_chars: int = DEFAULT_PREFIX_AFFINITY_MIN_CHARS,
        prefix_affinity_max_entries: int = DEFAULT_PREFIX_AFFINITY_MAX_ENTRIES,
    ) -> None:
        self._policy = policy
        self._sticky_sessions_enabled = sticky_sessions_enabled
        self._store = StickySessionStore(sticky_db_path) if sticky_db_path is not None else None
        self._sticky_assignments: dict[str, str] = (
            self._store.load_assignments() if self._store is not None else {}
        )
        self._prefix_affinity_enabled = prefix_affinity_enabled
        self._prefix_affinity_slack = prefix_affinity_slack
        self._prefix_affinity_min_chars = prefix_affinity_min_chars
        self._prefix_affinity_max_entries = prefix_affinity_max_entries
        # In memory only: a node's KV cache does not survive its own restart either, so a
        # forgotten pin costs one cold prefill, not correctness.
        self._prefix_assignments: OrderedDict[str, str] = OrderedDict()

    def prefix_backend_for(self, request: ChatCompletionRequest) -> str | None:
        key = prefix_affinity_key(request, self._prefix_affinity_min_chars)
        return self._prefix_assignments.get(key) if key is not None else None

    def _pin_prefix(self, key: str, backend_id: str) -> None:
        self._prefix_assignments[key] = backend_id
        self._prefix_assignments.move_to_end(key)
        while len(self._prefix_assignments) > self._prefix_affinity_max_entries:
            self._prefix_assignments.popitem(last=False)

    def sticky_backend_for(self, session_id: str) -> str | None:
        return self._sticky_assignments.get(session_id)

    def select_backend(
        self,
        request: ChatCompletionRequest,
        candidates: Sequence[RoutingCandidate],
        session_id: str | None = None,
        rebind_sticky_from: str | None = None,
    ) -> RoutingDecision:
        """Pick a backend. ``rebind_sticky_from`` names the node that lost this chat: a session
        bound to that node moves to the node chosen now, which will hold the conversation's
        cache from here on. A session bound to any other node keeps its binding."""
        token_budget = _estimate_token_budget(request)
        eligible = [c for c in candidates if c.context_window >= token_budget]

        if not eligible:
            raise NoAvailableBackendError(
                f"no candidate backend has a context window >= {token_budget} tokens"
            )

        context = RoutingContext(task_type=request.task_type, token_budget=token_budget)
        scores, matched_rules = _score_candidates(self._policy, eligible, context)

        sticky_backend_id = (
            self._sticky_assignments.get(session_id)
            if session_id is not None and self._sticky_sessions_enabled
            else None
        )

        winner = min(
            eligible,
            key=lambda c: (-scores[c.backend.backend_id], c.backend.backend_id),
        )
        best_backend_id = winner.backend.backend_id
        if sticky_backend_id is not None and sticky_backend_id in scores:
            winner_backend_id = sticky_backend_id
        elif (
            session_id is not None
            and sticky_backend_id is not None
            and sticky_backend_id == rebind_sticky_from
        ):
            winner_backend_id = best_backend_id
            if self._store is not None:
                self._store.save(session_id, winner_backend_id)
            self._sticky_assignments[session_id] = winner_backend_id
        elif session_id is not None and self._sticky_sessions_enabled:
            winner_backend_id = best_backend_id
            if session_id not in self._sticky_assignments:
                if self._store is not None:
                    self._store.save(session_id, winner_backend_id)
                self._sticky_assignments[session_id] = winner_backend_id
        else:
            winner_backend_id = best_backend_id
            prefix_key = (
                prefix_affinity_key(request, self._prefix_affinity_min_chars)
                if self._prefix_affinity_enabled and session_id is None
                else None
            )
            if prefix_key is not None:
                warm_backend_id = self._prefix_assignments.get(prefix_key)
                if (
                    warm_backend_id in scores
                    and scores[best_backend_id] - scores[warm_backend_id]
                    <= self._prefix_affinity_slack
                ):
                    winner_backend_id = warm_backend_id
                self._pin_prefix(prefix_key, winner_backend_id)

        return RoutingDecision(
            backend_id=winner_backend_id,
            scores=scores,
            matched_rules=matched_rules,
        )
