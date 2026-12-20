Feature: Per-node credentials
  Proposed acceptance criteria for gateway and node-client implementation.

  # Related spec: docs/specs/20261220-per-node-credentials.md

  Scenario Outline: An enrolled node announces and accepts its gateway's request
    Given the gateway and two client-managed nodes have distinct credential pairs
    When enrolled node "<node_id>" announces with its own announce credential
    Then the gateway returns 202 and creates or refreshes that node's client-discovered entry
    And a gateway status request reaches that node using its node token

    Examples:
      | node_id |
      | node-a  |
      | node-b  |

  Scenario: An authenticated announce cannot replace a static registration
    Given a node ID has a static registration and a provisioned announce credential
    When the gateway receives a valid announce for that node ID
    Then the gateway returns 409 with code node_not_client_discovered
    And leaves the static registration unchanged without probing the announced address

  Scenario Outline: An announce requires the correct credential for its node ID
    Given two client-managed nodes have distinct credential pairs
    When the gateway receives a well-formed announce with <credential>
    Then the gateway returns 403 with code invalid_bearer
    And neither changes the registry nor probes the announced address

    Examples:
      | credential                                |
      | no announce credential                    |
      | an unrecognized credential                |
      | the other node's announce credential      |
      | the announcing node's inbound node token  |

  Scenario Outline: Node operations require the correct node token
    Given a node is configured with a node token and a separate announce credential
    When the node receives a status request with <credential>
    Then the node refuses authentication

    Examples:
      | credential                           |
      | the node's announce credential       |
      | a token provisioned for another node |

  Scenario: Changing route does not change the node token
    Given a node has authenticated, encrypted LAN and Tailscale routes
    When the gateway makes a status request after switching from LAN to Tailscale
    Then the gateway uses the same node token for the same node ID

  Scenario Outline: An authentication refusal does not trigger a route or credential change
    Given a node uses a protected LAN route and has an eligible Tailscale route
    When the node refuses authentication with HTTP <status> on a gateway status request over LAN
    Then the active route stays on LAN
    And the gateway does not retry the request using a different credential

    Examples:
      | status |
      | 401    |
      | 403    |

  Scenario: A remote LAN route cannot carry a bearer without transport protection
    Given a node has a LAN route without authenticated encryption and a protected Tailscale route
    When the gateway makes a status request to that node
    Then the gateway sends the request over the protected route
    And does not send the node token on the LAN route

  Scenario: Rotating an announce credential does not change other credentials
    Given two client-managed nodes have distinct credential pairs
    When the operator replaces the announce credential for the first node
    Then the gateway accepts that node's new announce credential and refuses the retired one
    And both node tokens and the other node's announce credential remain valid

  Scenario: Incomplete configuration does not fall back to the shared token
    Given the gateway has no node token for an otherwise enrolled client-managed node
    When the gateway selects an eligible node for a request
    Then the incompletely configured node is ineligible
    And the gateway does not send it the legacy shared token
