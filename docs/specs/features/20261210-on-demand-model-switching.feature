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

  Scenario: The default-model floor prevents a switch
    Given switching a node would take ordinary routing below the configured default-model floor
    When a request names a cold model
    Then the gateway leaves the default models loaded

  Scenario: An automatically loaded model rejects a plain string
    Given an automatically loaded model rejects a minimal plain-string chat request
    When the gateway checks compatibility after loading
    Then it skips the model on that node
