# ADR 0022 — Switch client-backed models on demand

## Status

accepted

## Context and Problem Statement

A caller selecting a model in an OpenAI-compatible client needs the gateway to serve it even
when none of the nodes in ordinary routing currently has it loaded. The gateway already knows
which client-backed nodes have the weights and can ask the node client to load them. Once one
node has the model, further requests can still wait: a one-slot model serves a single request
at a time, so a growing queue stays on that node unless another idle node is switched onto it.

## Considered Options

- Require callers to acquire a test lease before making a cold request.
- Start a switch on a cold request and return a retryable error immediately.
- Start a switch on a cold request and queue the request within the node's switch budget.
- Leave later requests queued on the one node that already has the model loaded.
- When that model's slots are full and the queue is under pressure, switch another idle node
  onto it.
- For a node that runs another model of the same process-per-model engine, wait until the node has
  gone back to its default, or switch it directly.

## Decision Outcome

Queue cold requests within the drain and load budget. Use the existing node client switch
operation for both kinds of transition. The client directs a same-engine llama.cpp change to
the running router and controls the processes for a change of engine.

Switch a node directly between two models of one engine as well. An engine such as Splash runs one
model per process, and the node client restarts the process for the change, as it does for a change
of engine. The gateway used to refuse this switch, so a chat for one Splash model waited until an
idle node running another had gone back to its default model, and paid for loading both. The
gateway refuses only a switch to the model the node already runs. Running chats, the dwell, leases
and the default-model floor refuse this switch as they do any other.

Keep automatic switches separate from test leases. The gateway holds the node client while
the automatic model is in use, and ordinary requests can use it once ready. The gateway
releases this holder after the idle period. The node client's holder TTL recovers its configured
default even if the gateway exits.

When a model is already loaded and every slot on every node serving it is busy, switch another
ready, unleased client node that has the weights and no work onto that model. Do this only under
queue pressure: more requests are waiting than the slots already committed to the model (unused
slots on nodes serving it, plus the slots of nodes already switching to it). Stop at a configured maximum
number of nodes for that model, which defaults to every eligible node. The minimum number of
nodes kept on their configured defaults still wins. Do not move a node away from a model it is
already serving in order to scale another model out. Each extra node uses the same dwell, idle
return, plain-string check, and lease rules as the first switch. A queued request is dispatched
to whichever matching node is ready first. A model that still has a free slot, including one
with many slots, does not scale out.

### Consequences

- Existing loaded-model routing and the lease API remain available.
- A cold call can occupy a gateway queue entry for the node's switch budget.
- The gateway checks plain-string chat compatibility before admitting requests to a newly
  switched model and remembers the result for that node catalog revision.
- A busy model can occupy more than one node until the extra nodes go idle and return to their
  defaults. The default-model floor can still refuse a scale-out while requests are waiting.
- Callers that alternate between two models of one engine on one node move it back and forth, at
  most once per dwell, and each change loses the engine's in-memory cache.

## Related

- [Node test lease](0013-node-test-lease.md)
- [Client discovery and async lease switching](0020-client-discovery-announce-and-async-lease-switch.md)
- [On-demand model switching spec](../specs/20261210-on-demand-model-switching.md)
- [Tracking issue](https://github.com/koradon/llm-home-lab/issues/118)
- [Scale-out tracking issue](https://github.com/koradon/llm-home-lab/issues/124)
