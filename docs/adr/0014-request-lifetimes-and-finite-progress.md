# Own request lifetimes and bound backend silence

## Status

accepted — supersedes [ADR-0010](0010-unbounded-gap-timeout-by-default-for-lmstudio-and-llamaserver.md)

Amended by [ADR 0026](0026-never-resend-a-chat-that-may-have-reached-a-node.md): for client-managed nodes a lost reply or a read or write timeout before the first visible output is `502 backend_delivery_uncertain` before any header, after the gateway sent the chat once more ([ADR 0029](0029-send-a-lost-chat-once-more-to-another-node-first.md)).

Amended by the silent-node check below: for client-managed nodes, a chat that has shown the caller nothing is checked against the node's status every 5 seconds, so a node that lost it is noticed in seconds, not after the 1800-second read silence.

## Context and Problem Statement

On 2026-11-01 a shared LAN interruption was followed by three Mini nodes retaining all eight
orchestrator slots despite healthy control endpoints and zero reported processing slots. Offline
FastAPI/Uvicorn/HTTPX reproduction confirmed that non-streaming requests survived inbound client
disconnects. Their backend awaits never finished, so their slot-release `finally` never ran.

ADR-0010 correctly identified legitimate prefill exceeding 120 seconds, but assumed health checks
could detect hanging inference exchanges. Health is independent of progress on another socket;
marking a node unhealthy also does not cancel admitted calls. Its HTTPX timeout configuration
unintentionally left write and connection-pool waits unbounded alongside reads. Streaming had a
second ownership gap: closing a body iterator before its first iteration never entered its
slot-release `finally`.

## Considered Options

- Keep unbounded reads and cancel disconnected callers only. Connected callers could still
  exhaust all capacity indefinitely.
- Reinstate a short total request timeout. This would regress legitimate long prefill and long,
  progressing generations described by ADR-0010.
- Own the inbound request lifetime and use independent transport-phase bounds with a generous
  configurable first-byte/byte-gap ceiling. This preserves long generations while bounding
  silent exchanges.
- Reset `in_flight` from `/slots`. Rejected: processing slots omit backend HTTP queues and other
  admitted work. Resetting counters while calls survive causes oversubscription and late decrements.

## Decision Outcome

Use explicit request ownership and independent transport-phase bounds:

- A dedicated ASGI middleware is the sole raw receive owner for chat-completion requests. It
  forwards body messages with backpressure, observes disconnect, then cancels and awaits the
  request task, including its nested backend work. Existing queue `finally` cleanup removes a
  cancelled waiter. Lease-path rewriting runs outside this middleware.
- Non-streaming admission retains its `finally` release. Backend response cleanup completes
  before it runs. Streaming hands the acquired slot to an explicitly closeable iterator and a
  response that closes it even if sending headers fails before iteration. Closing twice is safe.
- Both adapters explicitly close nested iterators and shield HTTP response closure from AnyIO
  cancellation before returning capacity. Neither health results nor `/slots` decrement counters.
- `LMSTUDIO_TIMEOUT` and `LLAMASERVER_TIMEOUT` default to **1800 seconds of read silence**. This
  bounds waiting for the first response bytes and each subsequent byte gap; it is not a total
  inference deadline or semantic token-progress check. Thirty minutes deliberately permits
  multi-minute prefill; operators should tune it to their slowest legitimate workload.
- Explicit empty string, `0`, or `none` (case-insensitive) preserves unbounded reads. Unset now
  means 1800 seconds. Continuous bytes may sustain a response indefinitely by design.
- Independently configurable `*_CONNECT_TIMEOUT`, `*_POOL_TIMEOUT` and `*_WRITE_TIMEOUT` default
  to 10, 10 and 60 seconds, respectively. Health retains its independent 10-second bound. These
  phase bounds remain finite when reads are explicitly unbounded.
- Transport timeouts raise `BackendTimeoutError` immediately without retries. Before response
  headers the gateway returns HTTP 504 with `error.code=backend_timeout`; after streaming headers
  it closes the stream, retaining the existing streaming error contract.

### Consequences

- Disconnected callers no longer retain admission slots or response sockets; connected silent
  exchanges recover capacity within a finite configured gap budget.
- Long responses that keep delivering bytes can exceed 1800 seconds in total. Very large prefill
  exceeding 30 minutes needs a larger configured budget or an explicit unbounded opt-out.
- A healthy control endpoint remains useful for routing, but cannot prove an admitted request is
  making progress. Saturation alone is not proof of a stall.
- TCP keepalive, richer request logging, transport metrics and mismatch watchdogs remain follow-up
  work. This change does not alter production settings or reconcile counters from external load.

## Amendment: notice a silent client node in seconds

The 1800-second limit still decides how long a node that keeps the chat may stay silent. It was also the only way to learn that a node had restarted or dropped the chat: the caller waited the full read silence, up to 30 minutes, for a reply that might never come. Three 30-minute silences were seen on 2026-12-15; whether those nodes still held the chat was not established, so the check is not shown to have saved them.

For a chat on a client-managed node that has produced no visible output (no content, tool call or finish reason; reasoning counts as output for a streaming caller only, see [ADR 0029](0029-send-a-lost-chat-once-more-to-another-node-first.md)), the gateway reads the node's `/v1/node/status` reply about every 5 seconds. The node program is unchanged: `lab_in_flight` already says how many gateway chats it holds.

- A read is a **miss** when it fails, answers badly, takes more than 5 seconds, or reports a `lab_in_flight` lower than the number of chats this gateway has on that node. **Three misses in a row** count as a lost reply: the chat is cancelled and goes through the one second send of [ADR 0029](0029-send-a-lost-chat-once-more-to-another-node-first.md) as a `BackendDeliveryUncertainError`, with the same reason label, health record and error after a second failure. A node whose status reads fail at once is noticed after about 15 seconds; reads that hang for their full 5 seconds make it about 30.
- A read that shows the chat starts the count over. While the node reports the chat the gateway keeps waiting up to the read limit, so a prompt read of 30 minutes is never cut.
- An authentication refusal (`401` or `403`) proves the node answered and says nothing about the chat: it is neither a miss nor a reset, and the read limit stays the backstop.
- The read uses the node's current route ([ADR 0027](0027-one-route-decision-per-node.md)). When that address fails, the other address is tried in the same read unless it failed or answered as another node. The whole read has one 5-second limit, so this only helps when the first address fails fast (a refused connection); an address that hangs uses the whole limit and the read is a miss. A node reachable only on its other address is therefore spared by a fast refusal or once the route has moved, not when the first address swallows the packets.
- **Counting our chats.** The gateway keeps the time each chat was sent to each node. A read expects every chat sent at least one interval (5 seconds) before the read began, because a status composed before a chat arrived cannot show it. A chat sent a moment ago is never a miss.
- **Other gateways and leases.** A chat from another gateway or from a lease holder also raises `lab_in_flight`, and the gateway cannot tell it apart. The check therefore only ever misses a chat when the node shows fewer chats than this gateway sent. A foreign chat can hide a lost one; the read limit then catches it as before. This errs towards waiting, never towards sending a chat that is still running.
- The check stops when the first visible output arrives, when the chat ends or when the caller leaves; a caller that leaves cancels the check and the chat and starts no second send. Only client-managed chats that can be sent once more are checked; LM Studio and llama.cpp nodes keep the read limit alone.
- A node that is removed, replaced or disabled while a chat runs is not read, because no traffic goes to it. Such a read is neither a miss nor a reset, and the chat waits for the read limit. A node whose addresses have all failed is still asked on each address that did not answer as another node, and a read where every address fails is a miss. Each read starts from the registry's current record, so an address change is followed.
- The interval, read timeout and number of misses are constants in `dispatch/silence_check.py`; tests drive them with a controlled clock.

### Consequences of the amendment

- Good, because a lost reply that used to cost up to 1800 seconds now reaches the other node in about 15 seconds when the node refuses the status reads and about 30 seconds when they hang.
- Good, because a slow prompt read is not cut while the node reports it.
- Bad, because a node that is slow to answer status reads while busy can be mistaken for silent; three consecutive 5-second misses are required.
- Bad, because the check compares one count with every watched chat on the node: when the node shows one chat fewer than this gateway sent, all of those chats miss together, and after three reads every one of them is cancelled and sent again, including the chats the node is still running. A node that lost one chat among several costs one extra run for each.
- Bad, because an extra status read per watched chat every 5 seconds loads each node a little.

## Related

- Issue: [retained request lifetimes](https://github.com/koradon/llm-home-lab/issues/84)
- Spec: [API gateway](../specs/20260711-openai-compatible-api-gateway.md)
- Spec: [LM Studio adapter](../specs/20260711-lmstudio-backend-adapter.md)
- Spec: [llama-server adapter](../specs/20260804-llamaserver-backend-adapter.md)
- Runbook: [host saturation](../runbooks/host-saturation-threshold.md)
- Regression: `tests/test_request_lifetime.py`
