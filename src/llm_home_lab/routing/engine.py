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
from llm_home_lab.routing.store import StickyKey, StickySessionStore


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


# In policy-score units. The gateway scores a node by the share of its slots in use (0 to 1), so
# this is one slot of eight: a slack of 1 or more would never let a prompt leave a busy node.
DEFAULT_PREFIX_AFFINITY_SLACK = 0.125
DEFAULT_PREFIX_AFFINITY_MIN_CHARS = 200
DEFAULT_PREFIX_AFFINITY_MAX_ENTRIES = 1024
# How much of a prompt's opening identifies it, about 500 tokens.
PREFIX_AFFINITY_HEAD_CHARS = 2000
DEFAULT_STICKY_SESSION_TTL = timedelta(hours=24)
DEFAULT_STICKY_SESSION_MAX_ENTRIES = 10_000


@dataclass(frozen=True)
class _StickyBinding:
    backend_id: str
    updated_at: datetime


def _role_texts(request: ChatCompletionRequest, role: str) -> list[str]:
    texts: list[str] = []
    for message in request.messages:
        if message.role != role:
            continue
        content = message.content
        if isinstance(content, str):
            texts.append(content)
        elif content is not None:
            texts.append("".join(p.text for p in content))
    return texts


def prefix_affinity_key(
    request: ChatCompletionRequest, min_chars: int, canonical_model: str | None = None
) -> str | None:
    """Hash of model + prompt opening, or None when that is too short to be worth a warm node.

    The opening is the whole system prompt and, when that is shorter than
    ``PREFIX_AFFINITY_HEAD_CHARS``, as much of the first user message as fills the rest. A judge
    call has a short system prompt and a long source text in the user message: calls about one
    source share a cache worth keeping, calls about different sources do not.

    ``canonical_model`` is the id of the model the request names, when it may name it by an
    alias; every name of one model must give one key, since they share the node's cache.
    The language is not a separate input: callers such as the facts service build a different
    system prompt per language, so the prompt text already separates them.
    """
    system = "\n".join(_role_texts(request, "system"))
    first_user = next(iter(_role_texts(request, "user")), "")
    user_head = first_user[: max(0, PREFIX_AFFINITY_HEAD_CHARS - len(system))]
    if len(system) + len(user_head) < min_chars:
        return None
    digest = hashlib.sha256()
    digest.update((canonical_model or request.model).encode())
    digest.update(b"\0")
    digest.update(system.encode())
    digest.update(b"\0")
    digest.update(user_head.encode())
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
        self._sticky_bindings: OrderedDict[StickyKey, _StickyBinding] = OrderedDict()
        if self._store is not None:
            self._load_sticky_bindings(self._store)
        self._prefix_affinity_enabled = prefix_affinity_enabled
        self._prefix_affinity_slack = prefix_affinity_slack
        self._prefix_affinity_min_chars = prefix_affinity_min_chars
        self._prefix_affinity_max_entries = prefix_affinity_max_entries
        # In memory only: a node's KV cache does not survive its own restart either, so a
        # forgotten pin costs one cold prefill, not correctness.
        self._prefix_assignments: OrderedDict[str, str] = OrderedDict()

    def prefix_backend_for(
        self, request: ChatCompletionRequest, canonical_model: str | None = None
    ) -> str | None:
        key = prefix_affinity_key(request, self._prefix_affinity_min_chars, canonical_model)
        return self._prefix_assignments.get(key) if key is not None else None

    def _pin_prefix(self, key: str, backend_id: str) -> None:
        self._prefix_assignments[key] = backend_id
        self._prefix_assignments.move_to_end(key)
        while len(self._prefix_assignments) > self._prefix_affinity_max_entries:
            self._prefix_assignments.popitem(last=False)

    def sticky_backend_for(self, session_id: str, canonical_model: str) -> str | None:
        """The node that holds the session's cache for the model, or ``None`` when unknown."""
        binding = self._live_sticky_binding(session_id, canonical_model, self._now())
        return binding.backend_id if binding is not None else None

    def _is_expired(self, binding: _StickyBinding, now: datetime) -> bool:
        return now - binding.updated_at >= self._sticky_ttl

    def _live_sticky_binding(
        self, session_id: str, model: str, now: datetime
    ) -> _StickyBinding | None:
        """The session's binding for the model, or the one an older gateway stored without a
        model: that gateway sent every model of the session there, so any of them may be the one
        whose cache the node holds. Both exist only after a rollback, when the later one says
        where the session last ran."""
        bindings = [
            binding
            for key in (StickyKey(session_id, model), StickyKey(session_id, None))
            if (binding := self._sticky_bindings.get(key)) is not None
            and not self._is_expired(binding, now)
        ]
        return max(bindings, key=lambda binding: binding.updated_at, default=None)

    def _load_sticky_bindings(self, store: StickySessionStore) -> None:
        now = self._now()
        stale: list[StickyKey] = []
        live: list[tuple[StickyKey, _StickyBinding]] = []
        for key, backend_id, updated_at in store.load_assignments():
            binding = _StickyBinding(backend_id, updated_at) if updated_at is not None else None
            if binding is None or self._is_expired(binding, now):
                stale.append(key)
            else:
                live.append((key, binding))
        live.sort(key=lambda item: item[1].updated_at)
        overflow = max(0, len(live) - self._sticky_max_entries)
        stale.extend(key for key, _ in live[:overflow])
        store.delete_many(stale)
        self._sticky_bindings = OrderedDict(live[overflow:])

    def _write_sticky(self, session_id: str, model: str, backend_id: str, now: datetime) -> None:
        """Bind or refresh a session's model as the most recently used, dropping what that
        pushes out and the session's binding without a model, which this one replaces.

        Every use is written, so the store's updated_at order is the use order an engine
        restores when it loads, and that order also runs oldest to newest updated_at: expired
        and over-cap bindings are all at the least recently used end. The row and the drops
        go in one transaction. Called on the event loop, the transaction is queued and memory
        changes at once, so a dispatch never waits for the disk; called anywhere else, memory
        changes only once the transaction has committed.
        """
        key = StickyKey(session_id, model)
        without_model = StickyKey(session_id, None)
        dropping = [without_model] if without_model in self._sticky_bindings else []
        remaining = len(self._sticky_bindings) + (key not in self._sticky_bindings) - len(dropping)
        for other, binding in self._sticky_bindings.items():
            if other in (key, without_model):
                continue
            if remaining <= self._sticky_max_entries and not self._is_expired(binding, now):
                break
            dropping.append(other)
            remaining -= 1
        if self._store is not None:
            self._store.save(session_id, model, backend_id, updated_at=now, dropping=dropping)
        for other in dropping:
            del self._sticky_bindings[other]
        self._sticky_bindings[key] = _StickyBinding(backend_id, now)
        self._sticky_bindings.move_to_end(key)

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
        canonical_model: str | None = None,
    ) -> RoutingDecision:
        """Pick a backend. ``rebind_sticky_from`` names the node that lost this chat: a session
        whose binding for this model is to that node moves to the node chosen now, which will
        hold the conversation's cache from here on. A binding to any other node stays.

        ``canonical_model`` is the id of the model the request names, when it may name it by an
        alias. A node's cache belongs to one model, so bindings and prefix pins are kept per
        canonical id."""
        model = canonical_model or request.model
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
            self._live_sticky_binding(session_id, model, now)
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
            self._write_sticky(session_id, model, winner_backend_id, now)
        elif (
            session_id is not None
            and sticky_backend_id is not None
            and sticky_backend_id == rebind_sticky_from
        ):
            winner_backend_id = best_backend_id
            self._write_sticky(session_id, model, winner_backend_id, now)
        elif session_id is not None and self._sticky_sessions_enabled:
            winner_backend_id = best_backend_id
            if sticky_binding is None:
                self._write_sticky(session_id, model, winner_backend_id, now)
        else:
            winner_backend_id = best_backend_id
            prefix_key = (
                prefix_affinity_key(request, self._prefix_affinity_min_chars, model)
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
