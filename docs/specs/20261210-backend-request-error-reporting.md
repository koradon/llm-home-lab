# Backend request error reporting

## Status

accepted

## Summary

When a node refuses a chat completion because of the request, the gateway returns that HTTP status and the node's OpenAI error object. It decides the status before sending response headers. A failure that happens after output has already started ends the SSE stream instead of raising an ASGI exception.

## User stories

- As a client, I want a context overflow reported as HTTP 400 `context_length_exceeded`, so that I can compact the prompt instead of retrying it.
- As an operator, I want one warning for a backend 4xx, so that a refused request is not a traceback.

## Requirements

- `POST /v1/chat/completions` reads the backend status, or the first streamed chunk, before it sends response headers.
- When the backend responds `400`, `413`, or `422` before producing output, the gateway returns that same status. `error.message` and `error.code` are the backend's. `error.type` is `invalid_request_error`.
- Streaming and non-streaming calls use that same error object.
- When a backend error happens after a chunk was already sent, the gateway emits one SSE `data` object in that error shape, then `data: [DONE]`. It does not raise.
- A backend 4xx logs one warning containing the request id, node, model, and backend code, and no traceback.
- A backend `5xx`, connection failure or timeout before any chunk is raised before any response header on every node, so a streaming caller gets the same error as a non-streaming one: `503 backend_unavailable`, or `504 backend_timeout` for a timeout. A router answers a model that is still loading with `503 model_loading`. A client node's failure before any chunk is sent once more ([ADR 0029](../adr/0029-send-a-lost-chat-once-more-to-another-node-first.md)); if the second send fails too, the caller gets `502 backend_delivery_uncertain` for a lost reply ([ADR 0026](../adr/0026-never-resend-a-chat-that-may-have-reached-a-node.md)), `503` or `504` otherwise. After a chunk has been sent, that failure ends the stream with one SSE error and `data: [DONE]`.
- A backend `400`, `413`, or `422` is not recorded as a model or host health failure. A router host's model trial is released without changing health. Backend `5xx`, timeouts, and connection errors are still recorded.
- The gateway does not send a request-caused 4xx to another node, nor a second time. Routing and model switching are otherwise unchanged.

## Behavior

A streaming call no longer returns `StreamingResponse` until `prefetch` has pulled the first SSE chunk or the backend has failed. A request rejection becomes `JSONResponse` from the completion handler. Later failures are consumed inside the SSE generator.

The log line is a warning on `llm_home_lab.api`:

`request_id=<id> node=<host> model=<model> backend_code=<code>`

## Acceptance scenarios (BDD)

See `docs/specs/features/20261210-backend-request-error-reporting.feature`.

## Related

- ADR: [../adr/0024-report-backend-request-errors-before-response-starts.md](../adr/0024-report-backend-request-errors-before-response-starts.md)
- Acceptance: `docs/specs/features/20261210-backend-request-error-reporting.feature`

## OpenCode 2.4.1

One-off manual observation on 2026-12-10, not a checked-in test: a fake gateway on a free port returned the node's HTTP 400 `context_length_exceeded` body for the original user turn, and OpenCode 2.4.1's next completion was the overflow summary prompt (`You MUST summarize the conversation above`), not a retry of the same user turn. The refused prompt was counted by the node as 131384 tokens against a maximum input of 131071. `config/opencode/llm-home-lab.json` sets `qwen4-35b-a3b` to `limit.context` 1048576 and `limit.output` 8192, and this change does not alter the provider file.

## Open Questions

- None.
