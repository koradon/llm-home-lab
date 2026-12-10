Feature: Report backend request errors before the response starts
  A node refusal reaches the client with the node's HTTP status and error code.

  # Related spec: docs/specs/20261210-backend-request-error-reporting.md

  Scenario: Streaming refusal before any chunk
    Given a node answers a streaming chat completion with HTTP 400 context_length_exceeded
    When the client streams that completion
    Then the gateway responds HTTP 400 before any event-stream bytes
    And the error code is context_length_exceeded
    And the log contains one warning and no response-already-started traceback

  Scenario: Refusal after the first chunk
    Given a node sends one SSE chunk and then drops the connection
    When the client streams that completion
    Then the gateway responds HTTP 200
    And the body contains the chunk, one error object, and data: [DONE]

  Scenario: Non-streaming refusal
    Given a node answers a non-streaming chat completion with HTTP 400 context_length_exceeded
    When the client posts that completion
    Then the gateway responds HTTP 400 with the same error object

  Scenario: Backend 5xx before any chunk
    Given a non-router node answers a streaming chat completion with HTTP 500
    When the client streams that completion
    Then the gateway still commits the event-stream response before that error

  Scenario: Request rejection stays on the chosen node
    Given two nodes can serve the model and the first refuses the prompt
    When the client posts that completion
    Then only the first node receives the prompt
