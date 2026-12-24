Feature: Security and governance baseline
  Every non-exempt request except a node announce must present a valid, scoped API key; every
  authorization decision and every tool-state invocation is recorded in the audit log with its
  resolved client identity.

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

  Scenario: A key whose SHA-256 digest is in the key file authenticates
    Given a key file entry whose key_sha256 is the SHA-256 digest of a key
    When that key is presented
    Then it resolves to that entry's client identity
    And presenting the digest itself is rejected as an unrecognized token

  Scenario: A plain key entry keeps working and is warned about at startup
    Given a key file entry with a plain key
    When the key file is loaded
    Then a warning names that entry's client and not the key
    And presenting that key resolves to that entry's client identity

  Scenario: A key file readable by group or others is warned about at startup
    Given a key file whose mode gives its group or other users access
    When the key file is loaded
    Then a warning names the file and its mode

  Scenario: A key entry that is not one key or one SHA-256 digest stops the key file from loading
    Given a key file entry with both key and key_sha256, or a key_sha256 that is not 64 hex characters
    When the key file is loaded
    Then loading fails with an error naming the client and quoting neither value

  Scenario: Rotation stores the new key as a digest in an owner-only file
    Given a key file readable by group or others
    When a client's key is rotated
    Then the new key is stored only as its SHA-256 digest
    And the rewritten key file has mode 0600 and no temporary file remains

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

  Scenario: Node, switch and lease changes are written to the audit trail
    Given a client node announces itself, the gateway switches a node's model on its own, or a holder takes or gives back a lease
    When the change has happened
    Then one audit entry names the event, the node, and the holder or model it concerns
    And a lease's release entry says whether an operator forced it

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

  Scenario: The node token recipe writes a private token file without printing the token
    Given ~/.config/llm-home-lab/node.token does not exist
    And ~/.config/llm-home-lab-client/node.token does not exist
    When the operator runs just node-token
    Then ~/.config/llm-home-lab/node.token holds a random token and has mode 600
    And the recipe prints the file's path and not the token

  Scenario: The node token recipe takes a node client's token on the same machine
    Given ~/.config/llm-home-lab/node.token does not exist
    And ~/.config/llm-home-lab-client/node.token holds a token
    When the operator runs just node-token
    Then ~/.config/llm-home-lab/node.token holds that same token and has mode 600
    And the recipe prints both files' paths and not the token

  Scenario: The node token recipe writes nothing when the node client's token file holds no token
    Given ~/.config/llm-home-lab/node.token does not exist
    And ~/.config/llm-home-lab-client/node.token holds no token
    When the operator runs just node-token
    Then it fails
    And ~/.config/llm-home-lab/node.token does not exist

  Scenario: The node token recipe leaves an existing token file as it is
    Given ~/.config/llm-home-lab/node.token already exists
    When the operator runs just node-token
    Then it fails
    And the file's content and mode are unchanged

  Scenario: The start recipe uses the node token and API keys files
    Given ~/.config/llm-home-lab/node.token holds a token
    And config/api_keys.json exists
    When the operator runs just start
    Then the gateway starts with that node token and auth enabled, and listens on 0.0.0.0
    And neither the token nor a key is printed or passed as an argument

  Scenario: The start recipe without the files keeps the gateway on this machine
    Given ~/.config/llm-home-lab/node.token does not exist
    And config/api_keys.json does not exist
    When the operator runs just start
    Then the gateway starts with auth disabled and listens on 127.0.0.1

  Scenario: An exported setting wins over the files
    Given ~/.config/llm-home-lab/node.token holds a token
    And config/api_keys.json exists
    And ORCHESTRATOR_AUTH_ENABLED is false
    When the operator runs just start
    Then the gateway starts with auth disabled and listens on 127.0.0.1

  Scenario: The start recipe stops on a token file without a token
    Given ~/.config/llm-home-lab/node.token is empty
    When the operator runs just start
    Then it fails and the gateway does not start

  Scenario: The dashboard recipe uses its key file
    Given ORCHESTRATOR_API_KEY is not set
    And ~/.config/llm-home-lab/tui.key holds a key
    When the operator runs just tui
    Then the dashboard sends that key
    And the key is not printed or passed as an argument

  Scenario: An exported key wins over the dashboard's key file
    Given ORCHESTRATOR_API_KEY is set
    And ~/.config/llm-home-lab/tui.key holds another key
    When the operator runs just tui
    Then the dashboard sends the ORCHESTRATOR_API_KEY key

  Scenario: The dashboard recipe stops on a key file without a key
    Given ORCHESTRATOR_API_KEY is not set
    And ~/.config/llm-home-lab/tui.key is empty
    When the operator runs just tui
    Then it fails and the dashboard does not open

  Scenario: A client sends the environment key before its own key file
    Given ORCHESTRATOR_API_KEY is set
    And ~/.config/llm-home-lab/llm-ask.key holds another key
    When llm-ask sends a chat
    Then the request carries the ORCHESTRATOR_API_KEY key

  Scenario: A client with an unreadable key file stops before calling the gateway
    Given ORCHESTRATOR_API_KEY is not set
    And ~/.config/llm-home-lab/llm-ask.key cannot be read
    When llm-ask is run
    Then it exits 1 with one stderr line naming the key file
    And the gateway receives no request
