# Queue store writes off the event loop and close the backends the gateway stops using

## Status

accepted

## Context and Problem Statement

The gateway serves every request from one event loop, and two kinds of work on that loop waited
for things they did not need.

Each SQLite store opened a new connection for every call, switched it to WAL and committed with a
full fsync, all on the loop. The registry wrote `last_seen` on every node heartbeat (every few
seconds per client node), and the sticky-session store wrote a binding during every dispatch of a
chat with a session. A slow disk, or another process holding the database's write lock, stalled
every request for up to the 5-second busy timeout and could turn a heartbeat into a 500.

The backend cache rebuilt a node's backend whenever any `HostCapabilities` field differed, so the
`context_window` change that comes with a model switch built a new `httpx.AsyncClient`. Neither a
replaced backend nor the backend of a removed node was ever closed, and a client node's router
reads and token counts built a throwaway client per call.

## Considered Options

- **A. Each store keeps one connection (WAL, `synchronous=NORMAL`) and its own single writer
  thread. A write made on the loop is queued and returns; a write made anywhere else waits for
  its result. `flush()` waits for the queue.**
- **B. One connection per store; writes go through `asyncio.to_thread` as fire-and-forget tasks.**
- **C. Make every store method `async` and have callers await the write.**

For backends:

- **D. Key the cache on node and URL, rebuild only when a field the factory reads changes, and
  close a retired backend once no chat is using it.**
- **E. Close a retired backend at once.**

## Decision Outcome

Chosen options: **A** and **D**.

Option B uses the shared default thread pool, which runs writes in any order and drops a queued
task when its loop ends (each `TestClient` request without a lifespan runs in its own loop). Two
writes to one sticky session could then land in the wrong order. Option C would make
`HostRegistry.register`, `heartbeat` and `deregister` and `RoutingEngine.select_backend` async;
they are called from synchronous helpers in the gateway and from about a hundred test call sites. Option A
keeps those signatures. Off the loop (start-up, tests, scripts) a write still raises its own
error, and memory changes only after the sticky-session commit.

`last_seen` is displayed and never drives routing or removal
([ADR 0004](0004-persist-node-registry-no-auto-deregistration.md)), so memory always holds the
newest value and the stored row is rewritten only when the stored value is a minute old.

The operator endpoints that register, announce, update or remove a node await `flush()` before
they answer, so their result is on disk when the caller sees it. Heartbeats, polls and chats do
not wait, and gateway shutdown awaits `flush()` for every store.

For backends, option E would cut off running chats, because `httpx` closes in-flight connections
too. A chat outliving its node's removal is supported elsewhere in the gateway, so the pool counts
the chats using each backend and closes a retired one when the last of them ends. The fields that
rebuild a backend are the ones its factory reads: `backend_type`, LM Studio's `model_aliases` and
llama-server's `swap_mode`. A client node keeps its backend through catalog and model changes. A
backend whose URL is no longer one of its node's addresses is retired at the next health round. A
client node's router reads and token counts now run on that node's own client.

### Consequences

- Good, because a heartbeat, poll round or chat no longer waits for the disk or another process's
  write lock, and a commit no longer waits for an fsync.
- Good, because a model switch keeps the node's connections, and a replaced or removed backend
  releases its connections.
- Bad, because a power loss or OS crash can lose the newest commits, and a gateway killed without
  shutdown can lose queued writes and up to a minute of `last_seen`. Both leave the file
  consistent, and every store holds data the gateway can rebuild: a lost sticky binding costs one
  cold cache on the next chat of that session.
- Bad, because a write made on the loop that fails is logged, not raised to the request that made
  it.
- Bad, because a non-chat operation still holding a backend that has just been retired (a health
  check, an inventory read) can fail once; the next call uses the new backend.

## Related

- ADR: [0004](0004-persist-node-registry-no-auto-deregistration.md) (registry persistence)
- ADR: [0027](0027-one-route-decision-per-node.md) (a node's LAN and Tailscale routes)
- Spec: [multi-node registry and scheduler](../specs/20260717-multi-node-registry-and-scheduler.md)
- Spec: [policy routing engine](../specs/20260717-policy-routing-engine.md)
- Spec: [external node load visibility](../specs/20260720-external-node-load-visibility.md)
- Module: `src/llm_home_lab/state/sqlite_base.py` (`SqliteStore._write`, `flush`)
- Module: `src/llm_home_lab/backends/pool.py` (`BackendPool`)
