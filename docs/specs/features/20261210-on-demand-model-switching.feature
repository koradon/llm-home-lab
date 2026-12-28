Feature: Load a client-backed model on demand
  # Decision documented in ../../adr/0022-on-demand-client-model-switching.md.

  Scenario Outline: A cold request waits for the selected node
    Given a free client-backed node has weights for a cold model
    When a <mode> chat request names that model
    Then the gateway queues the request until the node serves the model
    And the request receives a completion after one switch

    Examples:
      | mode          |
      | streaming     |
      | non-streaming |

  Scenario: An offline server with an unreadable model list does not block a switch
    Given a static server registered without an allowed-model list is offline
    And a free client-backed node has weights for a cold model
    When a chat request names that model
    Then the gateway switches one node to the model
    And the request receives a completion

  Scenario: The cold model misses the queue deadline
    Given an installed model does not become ready within the drain and load budget
    When a chat request waits through that budget
    Then it receives 503 with code "model_loading" and a Retry-After header

  Scenario: An idle node returns to its configured default
    Given a node has automatically switched to a model for a request
    When the model has no pending or in-flight work and its dwell and idle periods elapse
    Then the node returns to its configured default

  Scenario: Dwell and live leases prevent automatic switches
    Given a client-backed node is held by a live lease or is within its minimum dwell period
    When an ordinary request names another model
    Then the gateway leaves that node unchanged

  Scenario: An idle node changes between two models of one engine
    Given the only client node runs one Splash model and has no work
    When a caller requests another Splash model the node has weights for
    Then the gateway switches the node directly to the requested model
    And the node does not load its default model in between

  Scenario Outline: A change between two models of one engine keeps the other conditions
    Given the only client node runs one Splash model
    And <condition>
    When a caller requests another Splash model the node has weights for
    Then the gateway does not switch the node

    Examples:
      | condition                                          |
      | a chat is running on the node                      |
      | the node changed its model less than the dwell ago |
      | the node is leased                                 |
      | the default-model floor needs the node             |

  Scenario: The default-model floor prevents a switch
    Given switching a node would take ordinary routing below the configured default-model floor
    When a request names a cold model
    Then the gateway leaves the default models loaded

  Scenario: An automatically loaded model rejects a plain string
    Given an automatically loaded model rejects a minimal plain-string chat request
    When the gateway checks compatibility after loading
    Then it skips the model on that node

  Scenario: A full one-slot model spreads across idle nodes
    Given three ready client nodes can load a one-slot model and two of them are idle on their defaults
    When three requests for that model are in flight together
    Then each request is served by a different node

  Scenario: A single request uses one node
    Given several idle client nodes can load a model
    When one request names that model
    Then the gateway switches only one node

  Scenario: Scale-out stops at the configured maximum
    Given the maximum number of nodes for a model is two
    When more requests are waiting than those two nodes can serve
    Then the gateway does not switch a third node onto the model

  Scenario: A leased node is never used for scale-out
    Given one eligible node is held by a live lease
    When other requests need more nodes for a full model
    Then the leased node stays on its current model

  Scenario: The default-model floor wins over scale-out
    Given switching another node would drop ordinary routing below the default-model floor
    When a full model's queue is under pressure
    Then the gateway leaves the remaining default models loaded

  Scenario: A model with free slots does not scale out
    Given a node serving a model still has free slots
    When several requests for that model are in flight
    Then the gateway does not switch another node onto it

  Scenario: Idle scale-out nodes return to their defaults
    Given scale-out has switched several nodes onto a model
    When that model has no pending or in-flight work and dwell and idle have elapsed
    Then every switched node returns to its configured default
