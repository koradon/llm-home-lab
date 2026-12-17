# Lend a client node with its engine stopped

## Status

accepted

## Context and Problem Statement

Some measurements need a whole 32 GiB node with nothing else resident, for example two models
loaded side by side in one private `llama-server`. Every such node in the fleet is shared: each
runs `llm-home-lab-client` with its default model loaded. A lease ([ADR 0013](0013-node-test-lease.md))
takes a node out of routing, but on a client node it always switches to some model
([ADR 0020](0020-client-discovery-announce-and-async-lease-switch.md)), so a model stays in memory.
The node program had no operation that stops its engine, and stopping the program itself needs
administrator rights on the node.

## Considered Options

- **Option A — A lease that asks the node program to stop its engine (chosen).** The node is lent
  with no model loaded and starts its default model again when the lease ends.
- **Option B — A dedicated machine for measurements.** Nothing shared changes, but it costs a
  machine. Still possible later; this decision does not rule it out.
- **Option C — Stop the node program by hand with administrator rights.** Works today, but needs a
  person at a terminal for every measurement and a manual restore afterwards.
- **Option D — Run the measurement next to the leased node's model, on another port.** Rejected:
  the resident model takes most of the memory, so the measurement is not isolated.

## Decision Outcome

Chosen option: **Option A.**

- `POST /v1/node-leases` accepts `vacate` (default `false`). It needs `host_id`, takes no `model`
  and cannot be combined with `allow_empty_routing`; otherwise HTTP 400. The routing minimum
  applies as for any lease, so one node can be lent only while another keeps serving.
- The gateway calls the node's `POST /v1/node/vacate` with the lease holder and the lease ttl.
  The node finishes its chats, stops its engine and reports state `vacant`. The lease is ready when
  the node is `vacant` for that holder. Each heartbeat after that calls vacate again to renew the
  node's holder.
- If the node drops the holder while the lease lives (an abandoned drain, the holder's ttl running
  out, or a restarted node program), it starts its default model again. The next heartbeat then
  ends the lease with HTTP 409 `lease_ended`, so the wrapper stops the command (exit 4) instead of
  letting the measurement run beside a loaded model.
- Release and force-release call the node's release, as for any lease. The node program starts
  its default model again on release, and also on its own when the holder's ttl runs out.
- A node whose program has no vacate operation (HTTP 404) refuses the lease with HTTP 409 and a
  hint to update the node program; the lease is dropped. A node not run by `llm-home-lab-client`
  is refused the same way. The node contract stays version `"1"`: the operation is optional.
- While a node is lent with its engine stopped, the gateway does not count its health probes as
  failures, so the node shows as reserved, not offline. Ordinary chats skip it as they skip every
  leased node, and a chat pinned to the lease is refused as a model the node does not serve.
- `llm-home-lab-run --vacate` (needs `--node`) waits until the engine has stopped, up to
  `--switch-timeout-s`, before it starts the command, and releases the lease when the command ends.

### Consequences

- Good, because a measurement gets a whole node without buying one and without administrator rights.
- Good, because the node returns to routing with its default model on its own when the lease ends
  or is lost.
- Bad, because shared traffic has one node fewer for up to the hard ceiling (3 hours by default);
  a longer measurement is split across several leases.
- Bad, because the idle node program stays on the node, so the node is isolated from other models
  but not empty.
- Bad, because every node program must be updated before its node can be lent; an older one refuses.
