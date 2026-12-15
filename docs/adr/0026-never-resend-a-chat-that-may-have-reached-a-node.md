# Never resend a chat that may have reached a node

## Status

accepted

## Context and Problem Statement

[ADR 0003](0003-lmstudio-backend-always-streams-internally.md) lets an adapter send a chat again after "a connection failure before any chunk has been received". In code that meant every `httpx.TransportError` raised before the first chunk, with `NODE_CLIENT_MAX_RETRIES` (default 2) extra tries.

That rule is unsafe for a client-managed node. `ReadError`, `WriteError` and `RemoteProtocolError` ("server disconnected without sending a response") can happen after the node received the whole request and started generating. Sending the chat again starts a second generation for one request: the first one is wasted, both hold a slot, and the node does the prefill twice. The caller never sees that it happened.

Only a refused connection proves that no request byte left the gateway.

## Considered Options

- **Option A — Resend only after `httpx.ConnectError`; report every other failure before the first chunk as uncertain delivery (chosen).**
- **Option B — Keep resending every pre-chunk transport failure.** Rejected: it duplicates generations, as above.
- **Option C — Never resend, even after a refused connection.** Rejected: a node that is starting up is common, nothing was sent, and the retry is free.
- **Option D — Apply the rule to every backend type.** Deferred: LM Studio and llama.cpp nodes keep the ADR 0003 rule for now. The decision is per node type and can be widened with the same code.

## Decision Outcome

Chosen option: **Option A, for `NodeClientBackend` chats.**

- `httpx.ConnectError`: send again at the same address, up to the configured retries, then raise `BackendConnectionError`.
- `httpx.ConnectTimeout` (and `PoolTimeout`): httpcore raises it before it writes any request byte, so it counts as never sent. It is not resent at the same address: it still raises `BackendTimeoutError` at once, and a later change may give it another route.
- Every other transport failure before the first chunk, including `ReadError`, `WriteError`, `RemoteProtocolError`, `ReadTimeout` and `WriteTimeout`: raise `BackendDeliveryUncertainError` and never resend. Streaming and non-streaming callers both get `502` with code `backend_delivery_uncertain` before any response header, so a caller can tell it from `503 backend_unavailable`. The node is also marked unhealthy, as for other backend errors.
- A failure after the first chunk keeps raising `BackendConnectionError`, and a timeout after the first chunk keeps raising `BackendTimeoutError`. A stream that ends without `[DONE]` is not resent.
- `NodeClientBackend.get_status` and `get_capabilities` raise `NodeAuthenticationError` for HTTP 401 or 403, so a node that refuses the gateway's token no longer looks unreachable. An unreachable node still reads as `None`. A refusal on capabilities alone, with a working status, also marks a ready node unhealthy in the gateway health read. The gateway health read reports `client authentication refused (HTTP n)`, and a lease heartbeat reports state `authentication_refused`.

`MAX_RETRIES` therefore counts only refused connection attempts for client nodes. For LM Studio and llama.cpp it keeps the ADR 0003 meaning.

### Consequences

- Good, because one request yields at most one generation on a client node.
- Good, because callers can see that the outcome is unknown and decide whether to ask again.
- Bad, because a node that drops a connection after accepting it now surfaces as an error where the gateway used to try again quietly.
- Bad, because LM Studio and llama.cpp nodes still repeat a chat quietly until the scope is widened.

## Related

- Amends [ADR 0003](0003-lmstudio-backend-always-streams-internally.md) (the retry rule)
- [ADR 0014](0014-request-lifetimes-and-finite-progress.md)
- [ADR 0020](0020-client-discovery-announce-and-async-lease-switch.md)
