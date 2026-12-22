# Guard /metrics with a key and serve readiness from the health poller

## Status

accepted. Supersedes the "`/health/ready` keeps probing on demand" part of
[ADR 0006](0006-background-health-poller.md) while the background poller runs; the poller itself
and the rest of ADR 0006 stand.

## Context and Problem Statement

Two endpoints answered anyone who could reach the gateway, without a key.

`GET /metrics` was on the auth-exempt list next to `/health/live` and `/health/ready`, on the
reasoning that a scrape target holds no client data. Its series name every registered node and
model, with per-node load, throughput and failure counts, so it describes the whole fleet to any
caller. With auth on, every other path that shows this kind of state (`/v1/nodes`, `/v1/alerts`)
already needs a key.

`GET /health/ready` ran a full health round on every call: one health check per registered node,
the external load probe, the router-mode model checks, and an alert evaluation. ADR 0006 kept that
on-demand round beside the background poller so a caller always got a live answer. Since then the
poller runs by default (`ORCHESTRATOR_HEALTH_POLL_INTERVAL_S`, 5 seconds), so it already holds a
round that is at most a few seconds old. Every readiness call still added a round of backend
traffic, and how much traffic the nodes got depended on how often unauthenticated callers asked.

## Considered Options

- **A. `/metrics` takes a client key scoped to it, or a separate scrape token; `/health/ready`
  answers from the poller's latest round while the poller runs, and probes on demand otherwise.**
- **B. Same `/metrics` rule; `/health/ready` keeps probing on every call, rate-limited or cached
  for a fixed window.**
- **C. `/health/ready` becomes a pure read in every case, including with the poller disabled.**
- **D. Any valid key, whatever its prefixes, may read `/metrics`.**

## Decision Outcome

Chosen option: **A**.

For `/metrics`, the per-client key rules stay the single authorization model: a key needs
`/metrics` in its `allowed_path_prefixes`, exactly as `/v1/alerts` needs `/v1/alerts`, and its
role must allow the route. `/metrics` is not one of the chat routes in
[ADR 0031](0031-chat-and-operator-roles-for-api-keys.md), so an `operator` key or a key without a
role can read it and a `chat` key cannot. A Prometheus
scraper should not hold a key that can also reach chat or node management, so
`ORCHESTRATOR_METRICS_TOKEN` adds a token that opens `GET /metrics` and no other path. Option D was
rejected because a chat-only client would then see the whole fleet. With auth off, `/metrics` is
open like every other path, matching the existing all-or-nothing switch.

For `/health/ready`, the poller is already the source of truth for routing health. Answering from
its latest complete round makes a readiness call cost no backend traffic and gives callers the
same state the router acts on. Option B adds a second cache with its own window and still lets
callers drive probes. Option C would leave `/health/ready` with nothing to answer when the poller
is disabled (`health_poll_interval=None`), which tests and some deployments use; there the
on-demand round is the only source.

### Consequences

- Good, because `/metrics` follows the same key scoping as every other operational read, and a
  scraper can hold a token that reaches nothing else.
- Good, because readiness calls no longer add traffic to the nodes or trigger extra alert
  evaluations while the poller runs.
- Bad, because a readiness answer can be up to one poll interval plus one round old, and a node
  registered after the latest round is missing from it until the next round.
- Bad, because an operator with auth on must add `/metrics` to the dashboard's key (or set the
  scrape token for Prometheus) before upgrading, or those reads get `401`/`403`.
- After a round fails, or before the first round finishes, `/health/ready` probes on demand, so
  it never reports a stale healthy state across a failed round.

## Related

- ADR: [0006](0006-background-health-poller.md) (background poller; on-demand readiness kept
  only when the poller has no round)
- Spec: [security and governance baseline](../specs/20260717-security-and-governance-baseline.md)
- Spec: [health and telemetry baseline](../specs/20260711-health-and-telemetry-baseline.md)
- Spec: [monitoring, SLOs and alerting](../specs/20260719-monitoring-slos-and-alerting.md)
- Module: `src/llm_home_lab/api/middleware.py` (`enforce_auth`)
- Module: `src/llm_home_lab/api/routers/observability.py` (`/health/ready`)
- Module: `src/llm_home_lab/health/poller.py` (`HealthPoller`)
- Guide: [security baseline](../security-baseline.md)
