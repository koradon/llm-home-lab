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

  Scenario Outline: Node failure before any chunk on an LM Studio or llama.cpp node
    Given a non-router LM Studio or llama.cpp node <failure> on a streaming chat completion
    When the client streams that completion
    Then the gateway responds HTTP <status> with error code <code> before any event-stream header

    Examples:
      | failure                    | status | code                |
      | refuses the connection     | 503    | backend_unavailable |
      | times out while connecting | 504    | backend_timeout     |
      | answers HTTP 500           | 503    | backend_unavailable |

  Scenario: Backend 5xx before any chunk on a client node
    Given a client node answers a streaming chat completion with HTTP 500 every time
    When the client streams that completion
    Then the node receives the chat twice
    And the gateway responds HTTP 503 before any event-stream header

  Scenario: Request rejection stays on the chosen node
    Given two nodes can serve the model and the first refuses the prompt
    When the client posts that completion
    Then only the first node receives the prompt

  Scenario: Request rejection is not a health failure
    Given a node answers every chat completion with HTTP 400 context_length_exceeded
    When the client repeats streaming and non-streaming completions
    Then the node and the model stay healthy
    But a node that answers HTTP 500 is marked unhealthy
