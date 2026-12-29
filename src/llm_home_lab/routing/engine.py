import hashlib
from collections import OrderedDict
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from llm_home_lab.chat.models import ChatCompletionRequest, Message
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
            # Only client nodes receive reasoning, and they refuse an oversized chat themselves.
            # Counting it here would refuse chats that fit every other node.
            counted = message.model_dump_json(
                exclude={"role", "reasoning_content"}, exclude_unset=True
            )
            total_chars += len(counted)
    total_chars += sum(
        len(tool.model_dump_json(exclude_unset=True)) for tool in request.tools or ()
    )
    return -(-total_chars // 4)


DEFAULT_PREFIX_AFFINITY_SLACK = 250.0
DEFAULT_PREFIX_AFFINITY_MIN_CHARS = 200
DEFAULT_PREFIX_AFFINITY_MAX_ENTRIES = 1024
DEFAULT_STICKY_SESSION_TTL = timedelta(hours=24)
DEFAULT_STICKY_SESSION_MAX_ENTRIES = 10_000


@dataclass(frozen=True)
class _StickyBinding:
    backend_id: str
    updated_at: datetime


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
        sticky_session_ttl: timedelta = DEFAULT_STICKY_SESSION_TTL,
        sticky_session_max_entries: int = DEFAULT_STICKY_SESSION_MAX_ENTRIES,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        if sticky_session_ttl <= timedelta(0):
            raise ValueError("sticky_session_ttl must be positive")
        if sticky_session_max_entries < 1:
            raise ValueError("sticky_session_max_entries must be at least 1")
        self._policy = policy
        self._sticky_sessions_enabled = sticky_sessions_enabled
        self._sticky_ttl = sticky_session_ttl
        self._sticky_max_entries = sticky_session_max_entries
        self._now = clock or (lambda: datetime.now(UTC))
        self._store = StickySessionStore(sticky_db_path) if sticky_db_path is not None else None
        # Least recently used first; every entry is also a row in the store, when there is one.
        self._sticky_bindings: OrderedDict[str, _StickyBinding] = OrderedDict()
        if self._store is not None:
            self._load_sticky_bindings(self._store)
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
        binding = self._live_sticky_binding(session_id, self._now())
        return binding.backend_id if binding is not None else None

    def _is_expired(self, binding: _StickyBinding, now: datetime) -> bool:
        return now - binding.updated_at >= self._sticky_ttl

    def _live_sticky_binding(self, session_id: str, now: datetime) -> _StickyBinding | None:
        binding = self._sticky_bindings.get(session_id)
        if binding is None or self._is_expired(binding, now):
            return None
        return binding

    def _load_sticky_bindings(self, store: StickySessionStore) -> None:
        now = self._now()
        stale: list[str] = []
        live: list[tuple[str, _StickyBinding]] = []
        for session_id, backend_id, updated_at in store.load_assignments():
            binding = _StickyBinding(backend_id, updated_at) if updated_at is not None else None
            if binding is None or self._is_expired(binding, now):
                stale.append(session_id)
            else:
                live.append((session_id, binding))
        live.sort(key=lambda item: item[1].updated_at)
        overflow = max(0, len(live) - self._sticky_max_entries)
        stale.extend(session_id for session_id, _ in live[:overflow])
        store.delete_many(stale)
        self._sticky_bindings = OrderedDict(live[overflow:])

    def _write_sticky(self, session_id: str, backend_id: str, now: datetime) -> None:
        """Bind or refresh a session as the most recently used, dropping what that pushes out.

        Every use is written, so the store's updated_at order is the use order an engine
        restores when it loads, and that order also runs oldest to newest updated_at: expired
        and over-cap bindings are all at the least recently used end. The row and the drops
        go in one transaction. Called on the event loop, the transaction is queued and memory
        changes at once, so a dispatch never waits for the disk; called anywhere else, memory
        changes only once the transaction has committed.
        """
        dropping: list[str] = []
        remaining = len(self._sticky_bindings) + (session_id not in self._sticky_bindings)
        for other_id, binding in self._sticky_bindings.items():
            if other_id == session_id:
                continue
            if remaining <= self._sticky_max_entries and not self._is_expired(binding, now):
                break
            dropping.append(other_id)
            remaining -= 1
        if self._store is not None:
            self._store.save(session_id, backend_id, updated_at=now, dropping=dropping)
        for other_id in dropping:
            del self._sticky_bindings[other_id]
        self._sticky_bindings[session_id] = _StickyBinding(backend_id, now)
        self._sticky_bindings.move_to_end(session_id)

    async def flush(self) -> None:
        """Wait until every sticky-session write made so far is on disk."""
        if self._store is not None:
            await self._store.flush()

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

        now = self._now()
        sticky_binding = (
            self._live_sticky_binding(session_id, now)
            if session_id is not None and self._sticky_sessions_enabled
            else None
        )
        sticky_backend_id = sticky_binding.backend_id if sticky_binding is not None else None

        winner = min(
            eligible,
            key=lambda c: (-scores[c.backend.backend_id], c.backend.backend_id),
        )
        best_backend_id = winner.backend.backend_id
        if (
            session_id is not None
            and sticky_binding is not None
            and sticky_binding.backend_id in scores
        ):
            winner_backend_id = sticky_binding.backend_id
            self._write_sticky(session_id, winner_backend_id, now)
        elif (
            session_id is not None
            and sticky_backend_id is not None
            and sticky_backend_id == rebind_sticky_from
        ):
            winner_backend_id = best_backend_id
            self._write_sticky(session_id, winner_backend_id, now)
        elif session_id is not None and self._sticky_sessions_enabled:
            winner_backend_id = best_backend_id
            if sticky_binding is None:
                self._write_sticky(session_id, winner_backend_id, now)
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
