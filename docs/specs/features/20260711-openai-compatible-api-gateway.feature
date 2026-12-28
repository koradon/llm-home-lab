Feature: OpenAI-compatible chat completions gateway
  Agents call one stable endpoint and get OpenAI-shaped responses regardless of the backend.

  # Related spec: docs/specs/20260711-openai-compatible-api-gateway.md

  Scenario: Valid non-streaming request is served
    Given a configured LM Studio backend is healthy
    When a client posts a valid chat completion request with "stream" false
    Then the response has HTTP status 200
    And the response body matches the OpenAI chat completion response shape

  Scenario: Valid streaming request is served
    Given a configured LM Studio backend is healthy
    When a client posts a valid chat completion request with "stream" true
    Then the response is delivered as a sequence of server-sent event chunks
    And the stream ends with a "[DONE]" marker

  Scenario: Missing messages field is rejected
    When a client posts a chat completion request with no "messages" field
    Then the response has HTTP status 400
    And the response body matches the OpenAI error envelope shape
    And no request is forwarded to any backend

  Scenario: Empty messages array is rejected
    When a client posts a chat completion request with an empty "messages" array
    Then the response has HTTP status 400
    And the response body matches the OpenAI error envelope shape

  Scenario: Malformed JSON body is rejected
    When a client posts a request body that is not valid JSON
    Then the response has HTTP status 400
    And the response body matches the OpenAI error envelope shape

  Scenario: Backend timeout is surfaced as a gateway error
    Given the configured LM Studio backend does not respond within the timeout
    When a client posts a valid chat completion request
    Then the response has an HTTP 5xx status
    And the response body matches the OpenAI error envelope shape

  Scenario: Unrecognized top-level fields are tolerated
    When a client posts a valid chat completion request with an extra unknown field
    Then the response has HTTP status 200

  Scenario: Eight disconnected callers return all admitted slots
    Given a healthy fake backend accepts eight silent inference exchanges
    And all eight node slots are occupied
    When all eight inbound clients disconnect or reach their client timeout
    Then all backend requests and response sockets stop
    And the node in-flight count returns to zero with one release per admission

  Scenario: Connected silent inference has a finite bound
    Given a client stays connected to a silent backend with a configured read-gap ceiling
    When the ceiling expires before response headers
    Then the gateway returns 504 with error code "backend_timeout"
    And the backend response closes before its slot is released

  Scenario: Slow progressing inference outlasts its gap budget
    Given the backend emits bytes more often than the configured gap ceiling
    When the total response duration exceeds the ceiling
    Then the response succeeds with its full content and usage

  Scenario: A streaming response is closed before iteration starts
    Given a streaming request has acquired a host slot
    When its body iterator is closed before the first iteration
    Then the host slot is released exactly once
    And closing the body iterator again does not decrement capacity

  Scenario: A disconnected queue waiter is removed
    Given all host slots are occupied and another request is queued
    When that queued caller disconnects
    Then its queue entry is removed without acquiring a host slot

  Scenario: A client continues a conversation with a tool result
    Given a fake llama-server backend that returns interleaved tool-call fragments
    When the client submits function tools, tool choice, and a parallel-call preference
    And its history includes an assistant tool call with null content and a tool result
    Then the backend receives the tool fields and messages as supplied
    And the non-streaming response assembles each call into "message.tool_calls"
    And the response has null assistant content and "tool_calls" as its finish reason
    And the gateway records one completion

  Scenario: Streaming forwards tool calls in order
    Given a fake llama-server backend that returns tool-call fragments without text
    When the client requests a streaming completion
    Then each "delta.tool_calls" fragment retains its index and arrives in backend order
    And the response relays a "tool_calls" finish reason before "[DONE]"

  Scenario: A malformed tool result is rejected
    When the client posts a "tool" message without a "tool_call_id"
    Then the response has HTTP status 400
    And the response body matches the OpenAI error envelope shape
    And no request is forwarded to any backend

  Scenario: OpenAI text-part arrays are forwarded for chat and tool roles
    Given a fake llama-server backend
    When the client posts "system", "user", "assistant", and "tool" messages with text-part arrays
    Then the response has HTTP status 200
    And the backend receives each text-part array as supplied

  Scenario: Non-text content parts are rejected
    When the client posts a message with an image or audio content part
    Then the response has HTTP status 400
    And the response body matches the OpenAI error envelope shape
    And no request is forwarded to any backend

  Scenario: A text-only request retains the existing wire format
    Given a fake llama-server backend
    When the client posts a text request with generation controls omitted
    Then the backend receives the original text payload byte for byte
    And the response uses the existing text format

  Scenario: A request body over the size limit is refused
    Given the gateway's request body limit is 64 MiB
    When the client posts a body one byte larger than 64 MiB, with or without Content-Length
    Then the response is 413 with error code request_body_too_large
    And a body exactly at the limit still reaches the handler

  Scenario: A streaming caller receives a client node's reasoning
    Given a client-managed node whose reply holds reasoning and then an answer
    When the client posts a streaming request
    Then each reasoning fragment arrives as "delta.reasoning_content" in backend order
    And the answer, finish reason and "data: [DONE]" follow as before

  Scenario: A non-streaming caller receives a client node's reasoning
    Given a client-managed node whose reply holds reasoning and then an answer
    When the client posts a non-streaming request
    Then "message.reasoning_content" holds the joined reasoning
    And "content", "usage" and "finish_reason" are the same as without it

  Scenario: A reply without reasoning gets no new field
    Given a client-managed node whose reply holds no reasoning
    When the client posts a request
    Then the response has no "reasoning_content" key

  Scenario: Reasoning in the history reaches a client node
    When the client posts assistant messages with "reasoning_content", with and without "tool_calls"
    Then a client-managed node receives them as supplied
    And an LM Studio or a llama.cpp node that is not client-managed receives them without "reasoning_content"
