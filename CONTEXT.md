# llm-home-lab

One OpenAI-compatible gateway in front of a fleet of local model servers. It decides which node
serves each chat, which model runs where, and who may borrow a node for a while.

The words below are the ones the decision records in [`docs/adr/`](docs/adr/INDEX.md) already
use. The target contexts they belong to are recorded in
[ADR 0035](docs/adr/0035-target-contexts-for-the-orchestrator.md).

## Language

### Fleet

**Node**:
One model server the gateway can send chats to, such as a `llama-server`, an LM Studio
instance, or a machine running the node client program. An operator registers a static node;
a client node registers itself by announcing.
_Avoid_: backend, which is the gateway's adapter for talking to a node; server; worker

**Host**:
The machine a node runs on, with its memory and other telemetry. Older code and the API's
fields (`host_id`, `HostInfo`, `HostRegistry`) use host as an older name for the node itself.
_Avoid_: host for the node in new code and prose

**Slot**:
Room for one chat at a time on a node for a given model. A node's slot count for a model comes
from that model's limits, or else from the node's own limit. A node reserves a slot only while
one is free, and gives back only a slot it holds.
_Avoid_: concurrency, capacity unit

**Route**:
The address the gateway currently uses to reach a node: its LAN address, else its base URL,
then its Tailscale address. One chat reads the route once and keeps it.
_Avoid_: route for the choice of node, which is routing

**Announce**:
A client node's own message to the gateway that creates its registration or refreshes it,
after which the gateway reads the node's capabilities and status.
_Avoid_: register, which is the operator's act for a static node

**Node state**:
A client node's own lifecycle state as it reports it: idle, switching, ready, draining,
releasing, vacant or error. A node that is draining, switching or releasing is in transition.
_Avoid_: status, which the gateway's node list uses for a node being online or offline

### Model Placement

**Router model**:
One model in the catalog of a `llama-server` running in router mode, with its own state on
that node: loaded, loading, sleeping, unloaded or failed.
_Avoid_: preset, child model

**Alias**:
Another name a chat may use for a client node's catalog model, beside the model's id. A name
that is one model's id finds that model before any model that has it as an alias.
_Avoid_: alias for a router model's own name, as the lease runtime's model table uses it

**Automatic switch**:
The gateway moving a client node onto another model on its own, to serve a model no ready
node has loaded or to add a node to a model whose slots are all busy. It is not a lease.
_Avoid_: swap, flip, model change

### Leasing

**Lease**:
A short hold on one node, renewed by heartbeats and capped by a hard ceiling, that takes the
node out of ordinary routing for one holder.
_Avoid_: reservation (reserving is taking a lease), lock

**Holder**:
Who a node is held for: the person or agent named on a lease, or the gateway itself while an
automatic switch keeps a model on a client node.
_Avoid_: owner, user

**Vacate**:
A lease that asks a client node to finish its chats and stop its engine, so the whole node is
lent with no model loaded.
_Avoid_: drain, which only finishes chats, and empty lease

### Observability

**Domain event**:
A fact one context publishes once it has happened, named in the past tense, such as a node
announced or a lease granted. Observability records the ones it subscribes to; the publisher
waits for no answer.
_Avoid_: change signal, which only wakes a chat waiting in the queue and carries no fact;
message; notification
