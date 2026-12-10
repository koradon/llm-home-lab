# ADR 0022 — Switch client-backed models on demand

## Status

accepted

## Context and Problem Statement

A caller selecting a model in an OpenAI-compatible client needs the gateway to serve it even
when none of the nodes in ordinary routing currently has it loaded. The gateway already knows
which client-backed nodes have the weights and can ask the node client to load them.

## Considered Options

- Require callers to acquire a test lease before making a cold request.
- Start a switch on a cold request and return a retryable error immediately.
- Start a switch on a cold request and queue the request within the node's switch budget.

## Decision Outcome

Queue cold requests within the drain and load budget. Use the existing node client switch
operation for both kinds of transition. The client directs a same-engine llama.cpp change to
the running router and controls the processes for a change of engine.

Keep automatic switches separate from test leases. The gateway holds the node client while
the automatic model is in use, and ordinary requests can use it once ready. The gateway
releases this holder after the idle period. The node client's holder TTL recovers its configured
default even if the gateway exits.

### Consequences

- Existing loaded-model routing and the lease API remain available.
- A cold call can occupy a gateway queue entry for the node's switch budget.
- The gateway checks plain-string chat compatibility before admitting requests to a newly
  switched model and remembers the result for that node catalog revision.

## Related

- [Node test lease](0013-node-test-lease.md)
- [Client discovery and async lease switching](0020-client-discovery-announce-and-async-lease-switch.md)
- [On-demand model switching spec](../specs/20261210-on-demand-model-switching.md)
- [Tracking issue](https://github.com/koradon/llm-home-lab/issues/118)
