# OpenAI-Compatible API Gateway

## Status

draft

## Summary

A single HTTP endpoint, `/v1/chat/completions`, that is wire-compatible with the OpenAI Chat
Completions API. Agents integrate against this one endpoint and never need to know which local
model backend actually serves the request.

## User stories

- As an agent developer, I want to point my existing OpenAI-compatible client at the
  orchestrator, so that I don't have to write a new integration for local models.
- As an agent developer, I want validation errors in a consistent, machine-readable format, so
  that my client can handle them the same way it handles OpenAI API errors.
- As an orchestrator operator, I want incoming requests validated and normalized before
  dispatch, so that backend adapters only ever see well-formed internal requests.

## Requirements

- Expose `POST /v1/chat/completions` accepting the OpenAI Chat Completions request schema
  (`model`, `messages`, and common sampling parameters such as `temperature`, `max_tokens`,
  `stream`).
- Validate the request body against the schema before dispatching to any backend.
- Refuse a request body larger than the configured limit (`ORCHESTRATOR_MAX_REQUEST_BODY_BYTES`,
  default 64 MiB, at least 1 byte; a smaller value stops the gateway at start-up) with `413` and
  error code `request_body_too_large`, on every route. A declared `Content-Length` over the limit
  is refused before the body is read; every body is also counted as it arrives, whatever its
  `Content-Length` says, and no handler sees any of it unless it fits.
- Map a valid request to the orchestrator's internal request representation (decoupled from the
  wire format so backend adapters do not depend on OpenAI's schema directly).
- Return responses in the OpenAI Chat Completions response shape, including `id`, `object`,
  `created`, `model`, `choices`, and `usage`.
- Return errors in OpenAI's error envelope shape (`error.message`, `error.type`, `error.code`)
  for both validation failures and backend failures.
- Support both streaming (`stream: true`, Server-Sent Events chunks) and non-streaming
  responses.

## Behavior

**Valid request, non-streaming**: client posts a well-formed request; gateway validates it,
forwards to the backend selected for this milestone (single configured LM Studio host — see
[LM Studio backend adapter](../plans/20260711-orchestrator-program.md)), and returns a single JSON
response in OpenAI's response shape.

**Valid request, streaming**: same as above, but the gateway relays backend output as
incremental SSE chunks in OpenAI's streaming delta shape, terminated by `data: [DONE]`.

**Invalid request** (missing `messages`, empty `messages`, unknown `model`, malformed JSON):
gateway returns HTTP 400 with the OpenAI-style error envelope; the request is never forwarded to
a backend.

**Backend failure** (timeout, connection error, backend-reported error): gateway maps the
failure to an appropriate HTTP status (e.g. 502/504) and returns it in the same error envelope
shape, per the backend adapter's error classification.

**Edge cases**:

- Empty `messages` array → validation error, not forwarded.
- `stream` omitted → defaults to non-streaming (`false`), matching OpenAI's default.
- Unsupported/unrecognized top-level fields → ignored rather than rejected, to tolerate
  forward-compatible OpenAI clients. Recognized fields include the
  [generation parameters](20261009-generation-parameter-forwarding.md) and tool fields below.

## Function tool calling

- The gateway forwards OpenAI `tools` function definitions, `tool_choice` (`none`, `auto`,
  `required`, or a named function), and `parallel_tool_calls` when supplied. The backend and
  the model's chat template determine which tool choices and parallel calls they support.
- An assistant message can include `tool_calls`. Each call has an ID, type `function`, a
  function name, and an arguments string. Assistant messages with calls may omit `content` or
  send `null`. A `tool` message carries `content`, a nonblank `tool_call_id`, and an
  optional `name`. `system`, `user`, `assistant` (with or without `tool_calls`), and `tool`
  messages accept text as a string or as a non-empty array of OpenAI `type: "text"` parts,
  forwarded to the backend as supplied. Non-text content parts (such as images or audio) and
  invalid tool messages receive HTTP 400 before dispatch.
- The client executes tools and supplies their results as messages. The gateway forwards
  arguments and results as supplied, including whitespace within strings.
- Streaming responses relay `delta.tool_calls` fragments in backend order with their indices
  and finish reason. Non-streaming responses assemble fragments by index into
  `message.tool_calls`, with `content: null` for tool-only output and the backend's
  `finish_reason` (typically `tool_calls`).
- Routing, model swaps, node leases, and slot ownership apply as they do to text requests.
  The context estimate includes tool definitions and tool history. A tool-call completion
  counts once regardless of how many calls it contains. Activity records contain request
  metadata without tool arguments or message content. Text-only payloads retain their
  existing shape and omit unused tool fields.

See the [llama-server node runbook](../runbooks/llamaserver-node-tool-calling.md) for template requirements.

## Reasoning content

For chats to client-managed nodes the gateway carries the engine's `reasoning_content` both ways:

- A streaming response relays it as `delta.reasoning_content`, in backend order, with
  `content: ""` beside it when the backend sent no text in that chunk. A non-streaming response joins the
  fragments into `message.reasoning_content`.
- An assistant message in the request may carry `reasoning_content` (a string), with or without
  `tool_calls`. The node receives it as supplied, and a leased node's input-token count includes
  it. A `null` value is omitted, and any other type receives HTTP 400.
- The field is additional. `content`, `tool_calls`, `usage` and `finish_reason` are the same as
  without it, and a reply without reasoning has no `reasoning_content` key. A client that does not
  know the field can ignore it.
- Reasoning in the history does not count towards the token estimate that skips nodes with too
  small a context window. A client-managed node checks the full prompt itself.
- A reply that holds only reasoning still counts as a failed completion in node health.
- The gateway does not limit reasoning or map a budget. A client asks for reasoning with
  `reasoning_effort` or `chat_template_kwargs`, and the engine's launch settings bound it.
- LM Studio nodes and llama.cpp nodes that are not client-managed neither receive nor return the
  field through the gateway.

Reasoning that a streaming caller has received counts as visible output, so a chat lost after it is
not sent again ([ADR 0029](../adr/0029-send-a-lost-chat-once-more-to-another-node-first.md)).

## Request lifetime

For admitted non-streaming calls, inbound disconnect cancels and awaits backend work before
releasing the host slot exactly once. A sole ASGI receive owner forwards the body and observes
disconnect; downstream middleware does not compete for the raw receive channel. A disconnected
queue waiter is removed without acquiring a slot.

Streaming owns its slot from admission through body closure, including closure before the first
iteration and failure sending response headers. Backend HTTP responses close before capacity is
released; repeated closure cannot decrement twice.

A connected caller with silent inference is bounded by the adapter's configured first-byte /
byte-gap timeout (see the [configuration reference](../../README.md#configuration-reference)).
A timeout before headers returns HTTP 504 with the
OpenAI envelope and `error.code=backend_timeout`, except a client node's read or write timeout before its first visible output, which returns HTTP 502 `backend_delivery_uncertain` once the gateway's second send has failed too ([ADR 0026](../adr/0026-never-resend-a-chat-that-may-have-reached-a-node.md), [ADR 0029](../adr/0029-send-a-lost-chat-once-more-to-another-node-first.md)). After streaming headers are sent, errors close
the stream. A response making byte progress can exceed the gap budget in total duration.
For a client node, a chat that has shown the caller nothing is also checked against the node's
`/v1/node/status` about every 5 seconds: three misses in a row (a failed or slow read, or a
`lab_in_flight` below the chats this gateway sent at least 5 seconds earlier) count as a lost
reply and take the second send of ADR 0029, while a node that keeps reporting the chat is waited
for up to the gap budget. An authentication refusal is not a miss.
See [ADR-0014](../adr/0014-request-lifetimes-and-finite-progress.md).

## Acceptance scenarios (BDD)

Keep scenarios in a sibling Gherkin file: `docs/specs/features/20260711-openai-compatible-api-gateway.feature`.

## Related

- Plan: [orchestrator-program](../plans/20260711-orchestrator-program.md) (M1 — OpenAI-compatible API
  gateway)
- ADR: [0001-python-as-implementation-language](../adr/0001-python-as-implementation-language.md)
- Acceptance: `docs/specs/features/20260711-openai-compatible-api-gateway.feature`
- Issue: [Reasoning passthrough](https://github.com/koradon/llm-home-lab/issues/239)
- Issue: [Gateway tool passthrough](https://github.com/koradon/llm-home-lab/issues/103)

## Open Questions

- Exact HTTP status code mapping for each backend failure classification (depends on the LM
  Studio adapter's error taxonomy, not yet defined).
