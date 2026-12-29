Feature: Client-backed node discovery, announce, and async lease switch

  Scenario: Existing static nodes keep discovery static without migration
    Given a legacy host row persisted in SQLite without a discovery field
    When the gateway loads hosts from SQLite
    Then the host loads with discovery set to "static"

  Scenario: Client node announces itself and exposes full engine slots with passive memory pressure
    Given a gateway configured with a shared node bearer token
    And a client-backed node serving gemma-4-e4b with 8 parallel slots and critical memory pressure
    When the node posts a valid contract v1 payload to POST /v1/nodes/announce
    Then the gateway responds 202 Accepted and persists the node in SQLite
    And GET /v1/nodes reports discovery "client", 8 max_concurrent_requests, and memory_pressure "critical"
    And chat completions still route to the node without blocking on memory_pressure

  Scenario: A chat sent by alias counts on its model's row
    Given a client-backed node is serving a model whose catalog entry has an alias
    When a chat that names the model by that alias is running on the node
    Then the model's row in GET /v1/nodes reports in_flight 1, like the node
    And after the chat finishes the row reports tasks_per_hour above 0
    And a name that several catalog models answer to counts on one row only

  Scenario: An announce leaves a node an operator registered as static unchanged
    Given a gateway configured with a shared node bearer token
    And a llamaserver node "mini-1" registered by an operator with discovery "static"
    When a node posts a valid contract v1 announce for node_id "mini-1" with another base_url
    Then the gateway responds 409 with code node_not_client_discovered
    And GET /v1/nodes and SQLite still show "mini-1" as a static llamaserver node at its old base_url
    And the audit log has one blocked line with reason not_client_discovered for "mini-1"

  Scenario: An announce with a missing or wrong bearer token is refused and audited
    Given a gateway configured with a shared node bearer token
    When a node posts an announce without a token, or with a wrong one
    Then the gateway responds 403 with code invalid_bearer
    And the audit log has one blocked line with reason missing_token or invalid_token

  Scenario Outline: An API key from the keys file is not an announce credential
    Given a gateway with auth enabled, <node token>, and a keys file entry <entry>
    When a node posts a valid contract v1 announce with that entry's key
    Then the gateway responds 403 with code invalid_bearer
    And the node is not registered and the gateway sends no request to the announced base_url
    And the audit log has one blocked line with the entry's client_id and reason path_not_allowed

    Examples:
      | entry                                      | node token                 |
      | with role operator                         | a shared node bearer token |
      | without a role, with prefixes ["/v1/"]     | a shared node bearer token |
      | with role chat                             | a shared node bearer token |
      | with role operator                         | no node token              |

  Scenario: Offline client node stays persisted with catalog_stale true
    Given an announced client-backed node becomes unreachable
    When the health poller runs
    Then GET /v1/nodes keeps the node visible with status "offline" and catalog_stale true

  Scenario: Leasing a cold model with weights switches asynchronously and releases on exit
    Given a healthy static node and an announced client-backed node with a cold model whose weights are present
    When llm-home-lab-run reserves the client-backed node for the cold model
    Then POST /v1/node-leases triggers POST /v1/node/switch and returns ready false while warming up
    And llm-home-lab-run polls POST /v1/node-leases/heartbeat until ready becomes true
    And the leased command completes chat requests against the switched model
    And releasing the lease triggers POST /v1/node/release so the node reverts to default

  Scenario: Partial usage payloads without prompt_tokens or completion_tokens succeed
    Given a backend returns a usage object without prompt_tokens or completion_tokens
    When a caller sends a streaming or non-streaming chat completion request
    Then the gateway records 0 for missing token counts and completes without error

  Scenario: A chat whose reply is lost is sent once more, to another node first
    Given two announced client-backed nodes
    And the first accepts a chat request and closes the connection
    When a streaming or non-streaming caller sends a chat completion request
    Then the second node answers and the caller receives 200
    And each node received the chat exactly once

  Scenario: A chat whose reply is lost on the only node is sent to that node again
    Given one announced client-backed node that closes the connection on the first chat only
    When a streaming or non-streaming caller sends a chat completion request
    Then the caller receives 200 and the node received the chat twice

  Scenario: A chat whose reply is lost twice gives the caller the error
    Given an announced client-backed node that accepts every chat request and closes the connection
    When a streaming or non-streaming caller sends a chat completion request
    Then the caller receives 502 with code backend_delivery_uncertain before any stream header
    And the node received the chat exactly twice

  Scenario: A node that stops reporting the chat is noticed in seconds
    Given two announced client-backed nodes
    And the first holds a chat that has shown the caller nothing
    And the first stops answering /v1/node/status or reports fewer chats than the gateway sent
    When three status reads in a row, about 5 seconds apart, do not show the chat
    Then the gateway sends the chat once more to the second node and the caller receives 200

  Scenario: A node that keeps reporting the chat is never cut off
    Given an announced client-backed node that reports a chat it is still reading the prompt of
    When 30 minutes pass without visible output
    Then the gateway does not send the chat again
    And a status read that fails once or twice and then shows the chat starts the count over
    And an authentication refusal on the status read is not a miss

  Scenario: A lost chat is not queued when no node can take the second send
    Given a client node lost the reply of a chat before any visible output
    And no node can take a second send right now
    When the gateway tries to send the chat once more
    Then it does not wait for a node
    And the caller gets the first failure at once
    And no second send is logged or counted

  Scenario: A chat is not sent again after visible output
    Given an announced client-backed node that sends text and then closes the connection
    When a streaming caller sends a chat completion request
    Then the stream ends with an error event
    And no node received the chat a second time

  Scenario: A chat is not sent again after a streaming caller received reasoning
    Given an announced client-backed node that sends reasoning and then closes the connection
    When a streaming caller sends a chat completion request
    Then the caller receives the reasoning and then an error event
    And no node received the chat a second time

  Scenario: Reasoning alone does not stop the second send of a non-streaming chat
    Given an announced client-backed node that sends reasoning and then closes the connection
    And a second node that can answer
    When a non-streaming caller sends a chat completion request
    Then the gateway sends the chat once more and the caller receives 200

  Scenario: A node that refuses the gateway token is reported as refusing, not unreachable
    Given an announced client-backed node that now answers 403 on status
    When GET /health/ready runs
    Then the node detail is "client authentication refused (HTTP 403)"
    And a lease heartbeat for it returns state "authentication_refused"
