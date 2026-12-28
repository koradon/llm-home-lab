# Send a lost chat once more, to another node first

## Status

accepted. Supersedes the never-resend rule of [ADR 0026](0026-never-resend-a-chat-that-may-have-reached-a-node.md); the rest of ADR 0026 stands. Amended on 2026-12-28: reasoning counts as output for a streaming caller (see the amendment below).

## Context and Problem Statement

[ADR 0026](0026-never-resend-a-chat-that-may-have-reached-a-node.md) chose never to send a chat again once it may have reached a client node, so one request yields one generation. That is the rule of a general HTTP proxy, which must not repeat a request that may have side effects (RFC 9110, section 9.2.2). A chat completion has none: a repeated prompt only costs node time.

Routers built for LLM nodes send the chat again. SGLang's router sends a failed request to a worker it has not tried, and Olla sends the prompt to the next node by default. LiteLLM retries twice, each time possibly on another deployment. Under the send-once rule, a lost reply became a `502` that every app had to recover from, and a streaming caller whose node refused the chat or answered 5xx got an empty `200`.

## Considered Options

- **Option A, send once more while the caller has seen nothing, to another node first (chosen).**
- **Option B, keep ADR 0026.** Rejected: the caller sees errors the gateway could have hidden, and the cost of the second run is one extra generation per lost reply.
- **Option C, send up to the old three times.** Rejected: three runs of one long prompt can hold a node for an hour, and ADR 0026 removed them for that reason.
- **Option D, idempotency keys.** Rejected: the node cannot recognise a repeat, and no LLM router uses them for this.

## Decision Outcome

Chosen option: **Option A, for chats to client-managed nodes.**

- While no output has reached the caller, a failed chat is sent one more time. The failures are a lost reply (`BackendDeliveryUncertainError`, including a read or write timeout and, for a non-streaming caller, a loss while only reasoning had arrived), a refused connection that survived the adapter's own tries at the same address (`BackendUnreachableError`), a connect timeout (`BackendConnectTimeoutError`) and a 5xx reply. `resend_reason` in `backends/base.py` is the one list.
- A 4xx reply is never sent again: the request itself is wrong. A pool timeout is not sent again either, and neither is any failure after the first visible output. The visible-output boundary is the first chunk with content, a tool call or a finish reason, and for a streaming caller also the first chunk with reasoning.
- The second send is a new dispatch of the whole request. It goes to another eligible node when one can take it, and to the same node when it is the only one. A node that just lost the chat counts as healthy for this one choice, so a node whose failure tripped the health monitor still receives the second send when it is alone.
- One request makes at most two sends that may run. The route fallback of [ADR 0027](0027-one-route-decision-per-node.md) stays inside one send and only follows a failure that proved nothing was sent.
- The first send ends completely before the second begins: its slot is released, its failure is recorded in node health, and its activity status and failover outcome are dropped so the request keeps a single outcome.
- A caller that has left cancels the whole request, so no second send starts.
- The second send never waits. If no node can take it (the node was removed or disabled, no node serves the model any more, or a model switch would be needed), the caller gets the first failure at once.
- After the second failure the caller gets the error that the second send produced: `502 backend_delivery_uncertain`, `503` or `504`. A streaming caller gets that status before any header. It never gets an empty `200`.
- A session bound to the node that lost the chat is bound to the node that takes the second send, because that node now holds the conversation's cache. A session bound to any other node, or to none, keeps its binding.
- Each second send that reaches a node is logged with the request id, node and reason, and counted in `llm_home_lab_chat_resends_total{host_id,reason}`, where `host_id` is the node that lost the chat.
- LM Studio and llama.cpp nodes keep ADR 0003's rule. Switch and release requests are never replayed. The gateway sets no `x-should-retry` header: an app may still retry after the final error.

### Consequences

- Good, because a lost reply, a refused connection and a node's 5xx are answered from another node without the app noticing.
- Good, because a streaming caller learns of a failed chat through its status code.
- Bad, because a lost reply can cost one extra generation, up to two runs for one request.
- Bad, because a chat that fails twice reaches the caller later than before: both sends take their full time.
- Bad, because an app that retries on its own can still add a third and fourth send after the final `502`.

## Amendment: reasoning a streaming caller has received ends the right to a second send

The gateway now relays a client node's `reasoning_content` ([gateway spec](../specs/20260711-openai-compatible-api-gateway.md#reasoning-content)). Before that it dropped the field, so a chat lost while the model was thinking had shown the caller nothing and could go out once more.

- **Streaming caller.** The first reasoning delta is visible output. The response headers and that delta have left the gateway, so a later loss ends the stream with an error event and `data: [DONE]`, as after text. A second send would put a second line of thought behind the first in one reply.
- **Non-streaming caller.** Nothing changes: this caller gets one body at the end, so a chat lost while only reasoning had arrived is still sent once more, and the reasoning of the lost send is discarded.
- The silent-node check of [ADR 0014](0014-request-lifetimes-and-finite-progress.md) follows the same boundary, so it stops for a streaming caller at the first reasoning delta.
- Rejected: holding reasoning back until the answer starts, which would keep the second send but show the caller nothing for the whole thinking phase.
- Bad, because a streaming chat with thinking on that is lost while the model thinks now ends with an error event under status `200`, where it used to be answered by another node.

## Related

- Supersedes the never-resend part of [ADR 0026](0026-never-resend-a-chat-that-may-have-reached-a-node.md)
- Amends [ADR 0003](0003-lmstudio-backend-always-streams-internally.md), [ADR 0014](0014-request-lifetimes-and-finite-progress.md), [ADR 0024](0024-report-backend-request-errors-before-response-starts.md) and [ADR 0027](0027-one-route-decision-per-node.md) for client-managed nodes
- [ADR 0014](0014-request-lifetimes-and-finite-progress.md) adds the silent-node check: a node that stops showing the chat in its status counts as a lost reply after three misses
- [ADR 0025](0025-prefix-content-affinity-routing.md) (sticky sessions)
