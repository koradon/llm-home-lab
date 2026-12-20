Feature: Policy-based routing engine
  The orchestrator selects which configured backend serves each chat completion request by
  scoring candidates against declared policy rules, with an optional sticky mode that keeps a
  session on the backend it started with.

  # Related spec: docs/specs/20260717-policy-routing-engine.md

  Scenario: Latency-preferring rule selects the fastest healthy candidate
    Given two healthy backends with different latency estimates
    And a routing policy that scores lower latency higher
    When the engine selects a backend for a request
    Then the backend with the lower latency estimate is chosen

  Scenario: Task-type rule only contributes to matching requests
    Given a routing policy with a rule scoped to task_type "code"
    And a request with task_type "code"
    When the engine selects a backend for that request
    Then the rule's score contributes to the decision

  Scenario: A request without the matching task type does not receive that rule's score
    Given a routing policy with a rule scoped to task_type "code"
    And a request with no task_type declared
    When the engine selects a backend for that request
    Then the rule does not contribute to any candidate's score

  Scenario: Token budget excludes undersized backends
    Given a candidate backend whose context window is smaller than the request's token budget
    When the engine selects a backend for that request
    Then that candidate is excluded from scoring

  Scenario: No candidates left raises an error
    Given every candidate backend is excluded by token budget
    When the engine selects a backend for that request
    Then a NoAvailableBackendError is raised

  Scenario: Routing decisions are reproducible
    Given a fixed request, candidate set, and latency estimates
    When the engine selects a backend for that request twice
    Then both routing decisions are identical

  Scenario: Sticky routing records the winning backend on the first turn
    Given sticky routing is enabled
    And a new session with no prior sticky backend
    When the engine selects a backend for that session's first request
    Then the winning backend is recorded as that session's sticky backend

  Scenario: Sticky routing reuses the recorded backend on later turns
    Given sticky routing is enabled
    And a session with a recorded sticky backend that is still healthy
    When the engine selects a backend for that session's next request
    Then the recorded sticky backend is chosen without re-scoring

  Scenario: Sticky routing falls back when the recorded backend is unhealthy
    Given sticky routing is enabled
    And a session's recorded sticky backend is no longer among the healthy candidates
    When the engine selects a backend for that session's next request
    Then the engine scores among the remaining healthy candidates

  Scenario: Sticky routing can be disabled
    Given sticky routing is disabled
    And a session with a recorded sticky backend
    When the engine selects a backend for that session's next request
    Then the request is scored normally instead of reusing the recorded backend

  Scenario: Routing without a session id never applies sticky logic
    Given sticky routing is enabled
    And a request with no session id
    When the engine selects a backend for that request
    Then the decision is made by policy scoring alone

  Scenario: Gateway resolves session id from headers when body omits session_id
    Given sticky routing is enabled
    And a request has no session_id in its body but carries an X-Session-Id or x-session-affinity header
    When the gateway routes consecutive turns for that header value
    Then both turns land on the same healthy backend

  Scenario: Body session_id takes precedence over session headers
    Given sticky routing is enabled
    And a request carries both a body session_id and X-Session-Id / x-session-affinity headers
    When the gateway routes the request
    Then the body session_id determines the sticky backend

  Scenario: Sticky assignments survive a gateway restart
    Given sticky routing is enabled with a SQLite sticky store
    And a session was pinned to a backend before restart
    When a fresh RoutingEngine starts against the same SQLite database
    Then later turns for that session still route to the pinned backend while it is healthy

  Scenario: A sticky binding idle past its TTL is forgotten
    Given a session was pinned to a backend and has not been routed for the sticky session TTL
    When the routing engine loads its store or writes any binding, a refreshed one included
    Then that session's binding is deleted from memory and from the SQLite store
    And the session's next request is scored afresh and bound again

  Scenario: Sticky bindings over the cap drop the least recently used session
    Given the sticky store already holds its maximum number of bindings
    When a new session is bound
    Then the binding of the session routed least recently is deleted
    And a session routed recently keeps its binding

  Scenario: The least recently used order survives a restart
    Given two sessions were bound and the older one was routed again just before a restart
    And the sticky store holds its maximum number of bindings
    When a fresh RoutingEngine binds a new session
    Then the binding of the session that was not routed again is deleted

  Scenario: Sessionless requests with the same system prompt reuse one node
    Given a request with no session id and a system prompt of at least 200 characters
    And that model and system prompt were routed to a node before
    When another node now scores better but the first node is within the affinity slack
    Then the request goes to the first node

  Scenario: Prefix affinity yields to a much better node
    Given a model and system prompt pinned to a node
    When that node scores worse than the best node by more than the affinity slack
    Then the best node serves the request and the prompt is pinned to it

  Scenario: Different languages are pinned independently
    Given two system prompts, one per language, for the same model
    When each is routed
    Then each prompt keeps its own pinned node

  Scenario: A session identity takes precedence over prefix affinity
    Given a request that carries a session id
    When the engine selects a backend
    Then session stickiness decides and no prefix pin is recorded
