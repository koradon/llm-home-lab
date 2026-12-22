# Report backend request errors before the response starts

## Status

accepted

Amended by [ADR 0026](0026-never-resend-a-chat-that-may-have-reached-a-node.md): for client-managed nodes a lost reply or a read or write timeout before the first visible output is `502 backend_delivery_uncertain` before any header, after the gateway sent the chat once more ([ADR 0029](0029-send-a-lost-chat-once-more-to-another-node-first.md)).

Amended by the [backend request error reporting spec](../specs/20261210-backend-request-error-reporting.md): an LM Studio or llama.cpp node's `5xx`, connection failure or timeout before the first chunk is also raised before any header. Committing the event-stream headers first, as Option A below kept, gave a streaming caller an HTTP 200 with an empty body, which OpenAI clients read as a successful empty answer.

## Context and Problem Statement

A streaming chat completion can be rejected by the node before it produces any tokens. Splash answered HTTP 400 with `error.code` `context_length_exceeded` when a prompt was larger than its maximum input. The gateway had already started an HTTP 200 SSE response, then raised `BackendResponseError` from the stream. ASGI turned that into `RuntimeError: Caught handled exception, but response already started`. The caller saw a dropped stream and retried the same prompt.

The same rejection on a non-streaming call was mapped to HTTP 503 `backend_unavailable`, so the backend status and code never reached the client. [ADR-0019](0019-request-errors-and-autoload-servability.md) proposes returning request-caused 4xx, but it rewrites every such code to `backend_rejected_request` and is not implemented. Clients that compact on `context_length_exceeded` need the backend's own code.

## Considered Options

- **Option A — Read the backend status or first chunk before sending response headers, and pass through the backend code on request rejections (chosen).**
  - Before any client bytes, HTTP 400, 413, and 422 are returned with that status, the backend message, `error.type` `invalid_request_error`, and the backend `error.code`.
  - After output has started, a later backend failure becomes one SSE object in that error shape, then `data: [DONE]`. The ASGI app does not raise.
  - A backend 4xx is one warning line (request id, node, model, backend code). Other backend failures keep today's handling, including a non-streaming 5xx as 503 `backend_unavailable` and a non-router stream that fails before any chunk after the event-stream headers are sent.
- **Option B — Keep starting the SSE response immediately and only catch the exception inside the stream.** Rejected: the client would still see HTTP 200 for a request the node refused, and a pre-stream 400 would not be a real HTTP error.
- **Option C — Rewrite every request rejection to `backend_rejected_request`.** Rejected: that hides the code a caller uses to tell a context overflow from any other bad request.

## Decision Outcome

Chosen option: **Option A**, because the caller can act on the node's refusal only when the status and code survive the gateway, and an in-progress stream has to end as SSE rather than an ASGI crash.

Routing, retries, and model switching are unchanged. A request-caused 4xx is not dispatched to another node. A request rejection (HTTP 400, 413, or 422) is not recorded as a model or host health failure, so a client that keeps retrying an oversized prompt cannot get a healthy node ejected from routing. The model trial is released without changing health. Real backend failures (5xx, timeouts, connection errors) are still recorded.

### Consequences

- Good, because a context overflow is an HTTP 400 with `context_length_exceeded` before any SSE bytes, for both streaming and non-streaming calls.
- Good, because a failure after the first chunk no longer crashes the worker.
- Bad, because response headers for a successful stream wait until the first backend chunk, so time-to-headers includes prefill.
- Good, because a request rejection leaves model and host health unchanged, which is the health exemption ADR-0019 proposes, without its rewrite of the error code.

## Related

- [ADR-0019](0019-request-errors-and-autoload-servability.md)
- Spec: [../specs/20261210-backend-request-error-reporting.md](../specs/20261210-backend-request-error-reporting.md)
