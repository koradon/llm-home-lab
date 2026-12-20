Feature: Security and governance baseline
  Every non-exempt request must present a valid, scoped API key; every authorization decision and
  every tool-state invocation is recorded in the audit log with its resolved client identity.

  # Related spec: docs/specs/20260717-security-and-governance-baseline.md

  Scenario: A request with no Authorization header is rejected and audited
    Given a request to a protected path with no Authorization header
    When the request is handled
    Then the response is 401
    And an audit entry is recorded with client_id "unknown" and reason "missing_token"

  Scenario: A request with an unrecognized token is rejected and audited
    Given a request to a protected path with a Bearer token that matches no configured key
    When the request is handled
    Then the response is 401
    And an audit entry is recorded with client_id "unknown" and reason "invalid_token"

  Scenario: A request with an expired token is rejected and audited
    Given a client's only key has an expires_at in the past relative to the current time
    When a request presents that expired key
    Then the response is 401
    And an audit entry is recorded with reason "invalid_token"

  Scenario: A recognized token outside its allowed prefixes is forbidden, not unauthorized
    Given a client whose allowed path prefixes do not cover the requested path
    When that client's valid token is presented for that request
    Then the response is 403
    And an audit entry is recorded with that client's client_id and reason "path_not_allowed"

  Scenario: A recognized token within its allowed prefixes is admitted
    Given a client whose allowed path prefixes cover the requested path
    When that client's valid token is presented for that request
    Then the request reaches the route handler
    And an audit entry is recorded with that client's client_id and reason "ok"

  Scenario: A chat role key is forbidden from node and lease control routes
    Given a client with the chat role whose allowed path prefixes cover "/v1/"
    When that client's valid token is presented for POST /v1/nodes/register, DELETE /v1/nodes/{host_id} or POST /v1/node-leases/force-release
    Then the response is 403 with error code "role_not_allowed"
    And an audit entry is recorded with that client's client_id and reason "role_not_allowed"

  Scenario: A chat role key reaches chat completions and its own node lease
    Given a client with the chat role whose allowed path prefixes cover "/v1/"
    When that client sends a chat completion, reserves a node, heartbeats and releases the lease
    Then each request reaches its route handler

  Scenario: A key without a role, or with the operator role, keeps prefix-only authorization
    Given a client with no role, or with the operator role, whose allowed path prefixes cover "/v1/"
    When that client's valid token is presented for POST /v1/nodes/register
    Then the request reaches the route handler

  Scenario: An unknown role stops the key file from loading
    Given a key file entry whose role is neither "chat" nor "operator"
    When the key file is loaded
    Then loading fails with an error naming the client and the role

  Scenario: Health probes bypass authentication
    Given no Authorization header is presented
    When a request is made to /health/live or /health/ready
    Then the response is not 401 or 403

  Scenario: Metrics need a key while auth is on
    Given auth is enabled
    And no Authorization header is presented
    When a request is made to /metrics
    Then the response is 401

  Scenario: The scrape token reads metrics and nothing else
    Given auth is enabled and a scrape token is configured
    When the scrape token is presented to /metrics
    Then the response is 200
    And the same token presented to any other protected path is rejected with 401

  Scenario: Two valid keys for the same client both authenticate during a rotation window
    Given a client has an old key with a future expires_at and a newly issued key
    When either key is presented
    Then both requests resolve to the same client identity

  Scenario: A tool-state invocation records the caller's identity in the audit trail
    Given a terminal or filesystem invocation is recorded with a client_id
    When that invocation is recorded
    Then an audit entry is written including that client_id, the session_id, and the tool_id

  Scenario: The gateway listens on loopback unless ORCHESTRATOR_HOST is set
    Given ORCHESTRATOR_HOST is unset
    When the gateway is started with llm-home-lab
    Then it listens on 127.0.0.1

  Scenario: The gateway refuses to start with auth disabled on a non-loopback address while a node token is set
    Given ORCHESTRATOR_AUTH_ENABLED is false
    And ORCHESTRATOR_HOST is not a loopback address
    And LLM_HOME_LAB_NODE_TOKEN is set
    When the gateway is started with llm-home-lab
    Then it exits before opening a database or listening
    And its error names ORCHESTRATOR_AUTH_ENABLED, ORCHESTRATOR_HOST and LLM_HOME_LAB_NODE_TOKEN

  Scenario: The gateway starts with auth disabled on a loopback address while a node token is set
    Given ORCHESTRATOR_AUTH_ENABLED is false
    And ORCHESTRATOR_HOST is 127.0.0.1
    And LLM_HOME_LAB_NODE_TOKEN is set
    When the gateway is started with llm-home-lab
    Then it listens on 127.0.0.1
