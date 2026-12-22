Feature: Health endpoints and telemetry baseline
  Operators can check orchestrator liveness/readiness and trace requests via structured logs.

  # Related spec: docs/specs/20260711-health-and-telemetry-baseline.md

  Scenario: Liveness always succeeds
    When a client calls GET /health/live
    Then the response has HTTP status 200
    And the response body reports status "ok"

  Scenario: Readiness reports a healthy backend
    Given the configured backend reports itself healthy
    When a client calls GET /health/ready
    Then the response has HTTP status 200
    And the response body lists the backend as healthy

  Scenario: Readiness reports an unhealthy backend
    Given the configured backend reports itself unhealthy
    When a client calls GET /health/ready
    Then the response has HTTP status 503
    And the response body lists the backend as unhealthy with a detail message

  Scenario: Readiness answers from the background poller's latest round
    Given the background health poller has finished a round
    When a client calls GET /health/ready
    Then the response reports that round's per-backend health
    And no backend health check is called for the request

  Scenario: Readiness probes on demand until the poller has a round
    Given the background health poller has not finished a round
    When a client calls GET /health/ready
    Then the backend health checks are called for the request

  Scenario: Every request produces one structured log line
    When a client calls any endpoint
    Then exactly one structured log line is emitted for that request
    And the log line includes a request id, method, path, status code, and latency

  Scenario: A gateway started with llm-home-lab writes its request lines to standard error
    Given the gateway was started with the "llm-home-lab" command
    When a client calls GET /health/live with an "X-Request-ID" header
    Then the gateway's standard error holds exactly one request log line with that request id

  Scenario: Inbound request id is reused
    When a client calls an endpoint with an "X-Request-ID" header
    Then the response's "X-Request-ID" header matches the inbound value
    And the structured log line uses that same request id

  Scenario: Request id is generated when absent
    When a client calls an endpoint without an "X-Request-ID" header
    Then the response includes a generated "X-Request-ID" header
