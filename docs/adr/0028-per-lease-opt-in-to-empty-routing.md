# Per-lease opt-in to empty routing, and waiting for a held node

## Status

accepted

## Context and Problem Statement

[ADR 0013](0013-node-test-lease.md) refuses a lease that would leave fewer than `ORCHESTRATOR_LEASE_MIN_ACTIVE_NODES` (default 1) nodes in routing, and refuses at once when the node is held. Node updates run with no traffic, so the minimum has no one to protect, yet it refused the update of a lone node. Back-to-back updates of several nodes also failed: the gateway counts a node active again only about 36 s after it is ready, so the next lease found it still offline.

## Considered Options

- **Option A — A lease may opt out of the minimum, only for a named node (chosen).** `allow_empty_routing` is accepted only together with `host_id`.
- **Option B — Default the minimum to 0 for every lease.** Rejected: agents' test leases would then be able to take the last node under live traffic.
- **Option C — Shorten the health recovery window.** Rejected: it trades failover stability for a deploy convenience.
- **Option D — Queue leases in the gateway.** Rejected: a held lease can last hours, and the client already knows how long it will wait.

## Decision Outcome

Chosen option: **Option A, plus client-side waiting.**

- `POST /v1/node-leases` accepts `allow_empty_routing` (default `false`). With `true` and no `host_id` it answers HTTP 400. The lease skips the minimum, and the lease view shows the flag. The minimum and its default of 1 are unchanged for every other lease.
- While such a lease holds the only serving node, chat requests still get an immediate 503, worded as maintenance.
- A refusal stays HTTP 409 `lease_refused` and gains `error.reason` (`routing_minimum`, `held`, `switching`, `not_serving`) and `error.waitable` (`true` for `held` and `switching`). A refusal the gateway does not classify has neither.
- `llm-home-lab-run --wait SECONDS` retries only refusals with `error.waitable` true, every 5 s until granted or the deadline. A 409 without `error.reason` exits 2 at once.
- `llm-home-lab-run --allow-empty-routing` sends the flag and needs `--node`. The `real-llm-node-lease` skill tells agents never to pass it.

### Consequences

- Good, because node updates work on a lone node and need no downtime question.
- Good, because agents keep the minimum without any new setting.
- Bad, because the opt-in is trust-based: any caller of the lease API can send the flag. The API key and the skill are the only gates.
