# One route decision per node

## Status

accepted

## Context and Problem Statement

[PR #131](https://github.com/koradon/llm-home-lab/pull/131) stores a `lan` and a `tailscale` address per node, but every request still used `base_url`. A device that leaves home then stays unreachable, and rewriting `base_url` to follow it would rebuild backends, stop an automatic model switch and drop client state (`app.py` compares `base_url` to detect a changed registration).

## Considered Options

- **Option A, a pure route object per node outside `HostCapabilities` (chosen).**
- **Option B, rewrite `base_url` on a failover.** Rejected: it looks like a re-registration and breaks running work.
- **Option C, retry every failed chat on the other address.** Rejected: a route fallback is allowed only for a failure that proves no byte was sent, see [ADR 0026](0026-never-resend-a-chat-that-may-have-reached-a-node.md). A chat that may have reached the node is sent once more by the gateway as a whole request instead ([ADR 0029](0029-send-a-lost-chat-once-more-to-another-node-first.md)).

## Decision Outcome

Chosen option: **Option A.** `registry/route.py` holds the state (LAN, else `base_url`, then Tailscale), with an injected clock. Details are in the registry spec, "Route decision". Decisions that are easy to get wrong:

- Return to LAN needs 2 good checks and 30 s since the last LAN failure.
- A probe is numbered; a late result cannot undo a newer decision.
- Traffic failures only count when they prove nothing was sent: `BackendUnreachableError` (every attempt refused) and `BackendConnectTimeoutError`. A pool timeout is this gateway's own limit, so it never changes the route.
- One chat reads the route once and keeps that backend. Its single fallback runs before the first byte of output and holds the same slot.
- An authentication refusal never changes the route.
- A node switch or release, or the status read that settles a lost reply, that fails before sending reports the fault to the route and goes once to the new target, as a chat's fallback does.
- After a lost reply to a node switch or release, the gateway reads status and holder over the route decided at that moment, and sends a further release only when the holder is still ours. A skipped or failed release is reported as such, never as released. Details are in the node test lease spec.
- `enabled` defaults to true so saved nodes keep working; a disabled node gets no traffic, probes included.
- A node saved with only `base_url` has one candidate. If it is unreachable or answers as another node, no traffic is sent and no address is guessed.

### Consequences

- Good, because a node that leaves home keeps serving through Tailscale with no registration change.
- Good, because one request yields at most two sends that may run ([ADR 0029](0029-send-a-lost-chat-once-more-to-another-node-first.md)); the route fallback never adds one.
- Bad, because a chat already running when the LAN disappears cannot move and keeps waiting under [ADR 0014](0014-request-lifetimes-and-finite-progress.md).
- Bad, because static (non-client) nodes report no node id, so their addresses are trusted as operator-entered.

## Related

- Amends [ADR 0026](0026-never-resend-a-chat-that-may-have-reached-a-node.md): a connect timeout now falls back to the other route instead of failing at once.
- Amends [ADR 0014](0014-request-lifetimes-and-finite-progress.md): a connect timeout may try the other route.
