# Policy-Based Routing Engine

## Status

draft

## Summary

A pluggable routing layer that picks which configured backend serves each chat completion
request. Selection is driven by declared policy rules over task type, token budget, and
observed latency, with an optional sticky-session mode so a session's requests keep landing on
the backend it started with. Per the [orchestrator concept](../../Local_LLM_Orchestrator_Concept.md),
the orchestrator owns this decision so agents never have to pick a backend themselves.

## User stories

- As the orchestrator, I want to route each request to the backend our policy scores highest,
  so that requests land where they are best served.
- As an operator, I want to declare routing policy rules over task type, token budget, and
  latency, so that I can shape backend selection without code changes to the request path.
- As the orchestrator, I want a session's requests to prefer the backend they started on when
  sticky routing is enabled, so that a conversation's model behavior stays consistent across
  turns.
- As a test author, I want routing decisions to be reproducible given the same request and
  candidate state, so I can assert on routing behavior deterministically.

## Requirements

- Provide a `RoutingEngine` with a synchronous, side-effect-free `select_backend(request,
  candidates, session_id=None) -> RoutingDecision` — a pure function over its inputs (no clock,
  no randomness, no I/O), so identical inputs always produce identical output.
- `candidates` is the set of registered `ChatBackend`s (see
  [`backends/base.py`](../../src/llm_home_lab/backends/base.py)) currently considered healthy,
  together with each one's current latency estimate and advertised context window.
- A `RoutingPolicy` is an ordered list of `PolicyRule`s. Each rule contributes a score to a
  candidate based on one or more of: `task_type` (declared per request, default `"general"`),
  `token_budget` (estimated prompt tokens for the request), and `latency` (the candidate's
  current latency estimate). The candidate with the highest total score wins; ties break
  deterministically by `backend_id` ordering, not by iteration order.
- A candidate whose advertised context window is smaller than the request's estimated
  `token_budget` is excluded from scoring entirely, not merely scored low.
- `RoutingDecision` reports the chosen `backend_id`, every candidate's total score, and which
  rules matched — routing decisions must be self-explaining so they can be logged (M3 exit
  criteria: "decision logs explain model selection for each request").
- Sticky session preference: when sticky routing is enabled and `session_id` is given, the
  engine records the winning backend the first time it routes that session, and returns the
  recorded backend directly (bypassing scoring) on later requests for the same session, as
  long as that backend is still among the healthy `candidates`. A node's cache belongs to one
  model, so a binding is for a pair: the session and the model. A session that uses two models,
  such as a base model and a variant of it, keeps a node for each.
- A model is identified by its canonical ID, so a request by alias and one by full ID share one
  binding and one prefix pin. The canonical ID is the catalog ID the name refers to in the client
  nodes' catalogs (`ClientNodeDirectory.canonical_model`). A name that is some node's model ID is
  its own canonical ID. An alias that nodes give to different IDs resolves to the smallest of
  them, and a name no catalog lists stands for itself.
- Sticky routing is toggleable by configuration (default: enabled), independent of the policy
  rules themselves — disabling it makes every request go through normal scoring regardless of
  `session_id`.
- `create_app` (`src/llm_home_lab/api/app.py`) accepts a `RoutingEngine` and a collection of
  candidate backends in place of today's single `backend: ChatBackend` parameter, and the
  `DispatchChat` use case (`src/llm_home_lab/dispatch/dispatch_chat.py`) calls `select_backend`
  per request instead of always using the one wired-in backend.
- `ChatCompletionRequest` (`src/llm_home_lab/api/models.py`) gains two optional fields,
  `session_id: str | None` and `task_type: str | None`, so callers can supply routing hints
  without breaking OpenAI wire compatibility (both default to `None` and are ignored by clients
  that do not set them).
- When `request.session_id` is absent or blank, the gateway falls back to HTTP headers
  `X-Session-Id` and then `x-session-affinity` (case-insensitive) and passes the resolved
  identifier to `RoutingEngine.select_backend` and the scheduling queue. Body `session_id` wins
  when both body and header are supplied. This gives OpenCode ≥ 2.x and similar clients sticky
  routing without changing OpenAI request bodies.
- `RoutingEngine` accepts an optional `sticky_db_path: str | None` backed by SQLite
  (`StickySessionStore` in `src/llm_home_lab/routing/store.py`, analogous to `HostRegistryStore`).
  When configured (default `./data/sticky_sessions.db` via
  `ORCHESTRATOR_STICKY_SESSIONS_DB_PATH` in `main.py`), sticky assignments are persisted on first
  assignment, written again with a new `updated_at` each time a request uses them (and moved
  to another node when the bound node loses a chat that is sent once more, see
  [ADR 0029](../adr/0029-send-a-lost-chat-once-more-to-another-node-first.md)), and reloaded on
  gateway restart; omitting `sticky_db_path` keeps the engine purely in-memory.
- The store keeps bindings in the table `sticky_model_sessions`. Earlier gateways kept one
  binding per session, without a model, in `sticky_sessions`; that table stays in the database
  with its shape unchanged, so an earlier gateway still starts and routes on it after a rollback.
  A binding read from it applies to any model of its session. The first model that uses it takes
  it over, in one transaction with the new binding. When a session has both kinds after a
  rollback and a second upgrade, the one used later wins.
- Sticky bindings are bounded in time and number, in memory and in the SQLite store alike. A
  binding expires once its `updated_at` is `sticky_session_ttl` old
  (`ORCHESTRATOR_STICKY_SESSION_TTL_S`, default 24 hours); an expired binding no longer routes,
  and the session is scored and bound afresh. A session in use does not expire, since each use
  writes `updated_at`, which also makes the stored order of `updated_at` the order of use. At
  most `sticky_session_max_entries` (`ORCHESTRATOR_STICKY_SESSION_MAX_ENTRIES`, default 10,000)
  bindings are kept; past that the least recently used go first, also after a restart. Expired
  and surplus bindings are deleted when the engine loads the store and on every write, in the
  same transaction as that write. On the event loop that transaction is queued to the store's
  writer thread and memory changes at once, so dispatch never waits for the disk; anywhere else
  memory changes only once the transaction has committed. `flush()` waits for queued writes, and
  the gateway awaits it when it stops.
- Prefix affinity (see [ADR-0025](../adr/0025-prefix-content-affinity-routing.md)): for a request
  with no session identity, `RoutingEngine` hashes the model's canonical ID plus the prompt's
  opening (SHA-256) and prefers the node that last served that hash, so the node's local
  prompt-prefix cache stays warm. The opening is the whole concatenated `system` message text
  and, when that is under 2,000 characters, as much of the first `user` message as fills the
  rest. Affinity applies only when the opening is at least `prefix_affinity_min_chars`
  (default 200) long. The language needs no separate input: callers build a different system
  prompt per language. The warm node is used only while it is still in `candidates` and its
  score is within `prefix_affinity_slack` (default 0.125, policy-score units) of the best
  candidate. The gateway scores a node by the share of its slots in use, from 0 to 1, so the
  default lets the warm node be one slot of eight busier than the best one. Otherwise the best candidate wins
  and the hash is re-pinned to it. Pins live in memory, capped at `prefix_affinity_max_entries`
  (default 1024, least recently used evicted). Configured by
  `ORCHESTRATOR_PREFIX_AFFINITY_ENABLED` (default `true`) and
  `ORCHESTRATOR_PREFIX_AFFINITY_SLACK`.

## Behavior

**Latency-preferring rule picks the fastest healthy candidate**: given two healthy candidates
and a policy rule that scores lower latency higher, the candidate with the lower current latency
estimate is selected.

**Task-type rule narrows selection**: a rule scoped to `task_type="code"` adds score only for
matching requests; a request with a different (or absent) `task_type` does not receive that
rule's contribution and falls through to the remaining rules.

**Token budget exclusion**: a candidate whose context window is smaller than the request's
estimated token budget is dropped from the candidate set before scoring — it cannot win even if
every other rule would favor it.

**No candidates left**: if excluding by token budget (or an empty `candidates` set) leaves
nothing to score, `select_backend` raises `NoAvailableBackendError` rather than silently picking
an unsuitable backend.

**Reproducibility**: calling `select_backend` twice with the same request, the same candidate
set (including the same latency estimates), and the same session state returns the identical
`RoutingDecision` both times.

**Sticky session, first turn**: the first request for a new `session_id`, with sticky routing
enabled, is scored normally; the winning backend is then recorded as that session's sticky
backend.

**Sticky session, later turns**: a later request for the same `session_id` returns the recorded
sticky backend without re-scoring, as long as it is still present and healthy in `candidates`.

**Sticky session, two models**: requests of one session for two models are bound separately. Each
model returns to its own node, whichever name the request uses for it.

**Sticky session, binding from an earlier gateway**: the first request of the session goes to the
node of the stored binding while that node is a candidate, and the binding then belongs to that
request's model. While the node is away, requests are scored normally and the stored binding stays.

**Sticky session, recorded backend now unhealthy**: if the sticky backend is no longer in
`candidates`, that request falls back to normal scoring among the remaining candidates for that
one request (whether the sticky record itself is updated is an interaction with backend health
policy — see Open Questions). The one exception is the second send of a chat lost on the bound
node ([ADR 0029](../adr/0029-send-a-lost-chat-once-more-to-another-node-first.md)): the session is then bound to the node chosen for that send.

**Sticky routing disabled**: with sticky routing off, repeated requests for the same
`session_id` are scored independently every time; no sticky record is read or written.

**Header session identity and precedence**: a request without `session_id` in its JSON body uses
`X-Session-Id` (or `x-session-affinity` if `X-Session-Id` is absent) as the session identifier;
when both body `session_id` and session headers are present, body `session_id` wins.

**Sticky persistence across restarts**: when `sticky_db_path` is configured, a sticky assignment
recorded before a gateway restart is reloaded on startup and continues routing that session to the
same healthy backend; per-request failover when the sticky node is unhealthy does not overwrite the
persisted assignment, except for a session whose bound node lost a chat that was sent once more
([ADR 0029](../adr/0029-send-a-lost-chat-once-more-to-another-node-first.md)).

**Prefix affinity, repeat prompt**: a sessionless request whose model and prompt opening were
routed before goes to the recorded node, even when another node now scores better, as long as the
recorded node is a candidate and scores within the slack of the best.

**Prefix affinity, warm node overloaded or gone**: if the recorded node is not a candidate, or its
score trails the best by more than the slack, the request is scored normally and the hash is
pinned to the winner.

**Prefix affinity scope**: a request with a session identity uses session stickiness only and
records no prefix pin; a short opening, a different model, or a different
opening (for example another language, or another source text after a short system prompt) is not affected by other prompts' pins; with affinity
disabled every sessionless request is scored independently.

**Edge cases**:

- Body `session_id` and both session headers omitted → sticky logic never applies; the request is scored normally.
- An unrecognized `task_type` value is not an error — it simply matches no task-type rule.
- Zero healthy candidates → `NoAvailableBackendError`, distinguishable from a backend runtime
  failure (`BackendError` and subclasses in `backends/base.py`).

## Acceptance scenarios (BDD)

Keep scenarios in a sibling Gherkin file: `docs/specs/features/20260717-policy-routing-engine.feature`.

## Related

- Plan: [policy-routing-engine](../plans/20260717-policy-routing-engine.md)
- Plan: [orchestrator-program](../plans/20260711-orchestrator-program.md) (M3 — policy-based routing
  engine)
- Spec: [session-manager-core](20260717-session-manager-core.md) (the `session_id` sticky routing keys
  off)
- Module: [`backends/base.py`](../../src/llm_home_lab/backends/base.py) (the `ChatBackend`
  protocol routing selects among)
- Issue: `.plan/milestones/m3-routing-and-reliability/issues/issue-001-policy-routing-engine.md`
  (#6)
- Acceptance: `docs/specs/features/20260717-policy-routing-engine.feature`
- ADR: [0025-prefix-content-affinity-routing](../adr/0025-prefix-content-affinity-routing.md)

## Open Questions

- Prefix pins are not persisted across gateway restarts. Persisting them is worth it only if
  `cached_tokens` metrics show cold prefills after restarts.

- How a sticky record interacts with backend health policy (#8) once the sticky backend goes
  unhealthy — whether routing should permanently reassign the session to a new sticky backend,
  or only fall back per-request until the original recovers — is deferred to the failover
  design.
- Where per-backend latency estimates come from at this stage: #8 introduces a proper
  health-score model with probe history; until then this engine needs some minimal injected
  latency input (e.g., a rolling average the caller supplies) rather than owning probing itself.
  Resolved for now: `dispatch/chat_nodes.py` injects each host's current `in_flight / max_concurrent_requests`
  ratio as the `latency_ms` input, so the `prefer-lower-latency` default policy behaves as
  least-connections load balancing instead of always tie-breaking to the alphabetically-first
  backend_id. A real probed latency estimate can replace this later without changing the engine.
- Whether routing policy is defined in code at startup (assumed for the initial implementation)
  or becomes hot-reloadable configuration is an open question from the program plan; not
  blocking this spec.
- Whether `task_type` should instead be inferred from the request rather than caller-declared is
  left for a later iteration if declared values prove unreliable in practice.
