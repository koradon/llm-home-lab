Feature: Node test lease
  A holder can take one node out of ordinary routing for a real LLM check, and pin traffic to
  it through the orchestrator, without a forgotten hold lasting longer than one short lease.

  # Related spec: docs/specs/20261025-node-test-lease.md

  Scenario: Reserving the last active node is refused and names the roster
    Given two registered nodes and a minimum of 1 active node
    And one of those nodes is offline
    When a holder reserves without naming a node
    Then the reservation is refused
    And the message lists both nodes, who holds each, and that the minimum would be broken

  Scenario: A second reservation of the same node is refused
    Given host-a is already reserved by ada
    When bea reserves host-a
    Then the reservation is refused
    And the message names ada and the time the lease runs until

  Scenario: An unmodified client using only the leased base URL lands on the reserved node
    Given host-a is reserved and host-b is free
    When a completion is posted to the exported base URL with an API key and no lease header
    Then the orchestrator routes it to host-a
    And a streamed completion on that base is served by host-a
    And capacity is readable under that base
    And the same completion without an API key is rejected
    And a completion on the ordinary URL with no lease header does not select host-a

  Scenario: Ordinary traffic skips a leased node and the lease token pins it
    Given host-a and host-b both serve gemma and host-a is reserved
    When a completion for gemma has no lease header
    Then the orchestrator routes it to host-b
    When a completion for gemma carries host-a's lease token
    Then the orchestrator routes it to host-a and not to host-b

  Scenario: A leased request for a model the node does not serve stays on that node
    Given host-a is reserved and does not serve the requested model
    When a completion carries host-a's lease token
    Then the orchestrator rejects the request
    And it does not route the request to another node

  Scenario: Lease holder reads only the held router's runtime evidence
    Given host-a is a leased llama-server router with a canonical model
    When the lease holder reads /v1/lease/runtime
    Then the attestation identifies host-a and its configured model and lease settings
    And unavailable model digests are null
    And the response omits backend paths and credentials

  Scenario: Lease holder counts rendered prompt tokens without loading a model
    Given a canonical model on host-a has gateway autoload enabled
    When the lease holder requests an input-token count while the model is unloaded
    Then the gateway rejects the request before rendering or tokenization
    When the lease holder requests the count while the model is resident
    Then the gateway returns the tokenizer's exact rendered prompt count
    And the template and tokenizer calls both disable autoload

  Scenario: Lease runtime names the Splash launch profile the node runs
    Given a leased client node runs a Splash launch profile of a base model it also lists
    And Splash's own status names the base model
    When the lease holder reads the runtime
    Then the runtime names the profile as the model and the base as its base_model
    When the lease holder requests an input-token count for the profile
    Then the gateway returns Splash's count
    When the lease holder requests an input-token count for the base model
    Then the gateway refuses it with 409 model_not_resident

  Scenario: A base model the node does not list is refused
    Given a leased client node reports a Splash launch profile as its active model
    And Splash's own status names a model the node's catalog does not list
    When the lease holder reads the runtime or requests an input-token count for the profile
    Then the gateway answers 503 and requests no count

  Scenario Outline: A profile the node does not confirm is not shown as its base
    Given a leased client node runs a Splash launch profile
    And <gap>
    When the lease holder reads the runtime or requests an input-token count for the profile
    Then the gateway answers 503 and requests no count

    Examples:
      | gap                                                        |
      | the node's status names no active model                    |
      | the gateway has not read the node's catalog                |
      | the catalog the gateway read does not list the profile yet |

  Scenario: An in-flight request finishes after its node is reserved
    Given a completion is in flight on host-a
    When ada reserves host-a before that completion returns
    Then the in-flight completion still finishes on host-a
    And a later completion without the lease does not select host-a

  Scenario: A missed heartbeat frees the node within one lease
    Given a lease whose ttl is 30 seconds
    When no heartbeat arrives before the expiry
    Then the node is no longer held

  Scenario: The hard ceiling stops a heartbeat from extending the hold
    Given a reservation whose ceiling is shorter than two ttls
    When a heartbeat arrives at the ceiling
    Then the lease has ended

  Scenario: The wrapper returns the command status and always releases
    Given the orchestrator grants a lease
    When llm-home-lab-run runs a command that exits 7
    Then the process exits 7
    And the lease is released
    And the child environment contains the orchestrator base URL and the lease token

  Scenario: A refused reservation does not start the command
    When llm-home-lab-run is refused
    Then the process exits 2
    And the command is not started
    And stderr includes the refusal roster

  Scenario: An unreachable orchestrator is a distinct failure
    When llm-home-lab-run cannot contact the orchestrator
    Then the process exits 3
    And the command is not started

  Scenario: The node view shows every lease colour at once
    Given the node list contains an online node, a reserved node, an expiring node, an offline node, and a reserved node that is offline
    When the dashboard refreshes
    Then each state is visible in the Nodes table
    And the exported screenshot contains distinct colours for reserved, expiring, online, and offline

  Scenario: A node update takes the last serving node
    Given one registered node and a minimum of 1 active node
    When a holder reserves that node with allow_empty_routing
    Then the lease is granted and its view shows allow_empty_routing
    And a chat request is refused at once as maintenance
    And a reservation that names no node with allow_empty_routing is rejected as invalid

  Scenario: A refusal says whether waiting can help
    Given host-a is reserved by ada
    When bea reserves host-a
    Then the refusal has reason held and waitable true
    And a refusal for the routing minimum has waitable false

  Scenario: The runner waits for a held node
    Given host-a is reserved by ada
    When llm-home-lab-run --wait 60 reserves host-a
    Then it retries every 5 seconds and exits 2 with the last refusal at the deadline
    And a refusal without a reason is not retried

  Scenario: A client node not yet free refuses a model lease as worth waiting for
    Given node-b still holds an earlier holder while it reverts, or is starting its default model
    When a holder reserves node-b for a model
    Then the refusal has reason held or switching and waitable true
    And node-b has no lease

  Scenario: A node switch refusal that cannot clear is not worth waiting for
    Given node-b refuses the switch because the model's weights are missing
    When a holder reserves node-b for that model
    Then the refusal is not waitable

  Scenario: The runner waits while the node still holds an earlier model lease
    Given an earlier model lease on node-b was released and node-b still holds that holder
    When llm-home-lab-run --node node-b --model qwen4-35b-a3b --wait 60 runs a command
    Then it retries while node-b refuses with held_by_other
    And the command runs once node-b serves the model for the new holder

  Scenario: Ctrl-C while waiting reserves nothing
    Given llm-home-lab-run is waiting for a held node
    When the holder presses Ctrl-C
    Then the wrapper exits 130 and no lease was granted

  Scenario: A measurement borrows a node with its engine stopped
    Given two client nodes, node-a and node-b, serving gemma-4-e4b
    When llm-home-lab-run --node node-b --vacate runs a command
    Then the command starts only after node-b reports state vacant for the holder
    And an ordinary chat is served by node-a while the command runs
    And node-b shows as reserved, not offline, while the command runs
    And node-b is released and loads its default model again when the command ends

  Scenario: A vacate lease keeps the routing minimum
    Given one client node and a minimum of 1 active node
    When a holder reserves that node with vacate
    Then the reservation is refused with reason routing_minimum
    And the node keeps its model

  Scenario: A node program without vacate refuses the lease
    Given node-b runs a node program that has no vacate operation
    When a holder reserves node-b with vacate
    Then the reservation is refused with a hint to update the node program
    And the refusal is not waitable
    And node-b has no lease

  Scenario: A node not yet free refuses a vacate lease as worth waiting for
    Given node-b still holds an earlier holder while it reverts, or is starting its default model
    When a holder reserves node-b with vacate
    Then the refusal has reason held or switching and waitable true
    And node-b has no lease

  Scenario: The runner waits while the node still holds an earlier vacate
    Given an earlier vacate lease on node-b lapsed and node-b still holds that holder
    When llm-home-lab-run --node node-b --vacate --wait 60 runs a command
    Then it retries while node-b refuses with held_by_other
    And the command runs once node-b is vacant for the new holder

  Scenario: A vacate lease needs a named node and no model
    When a holder reserves with vacate and no node, with a model, or with allow_empty_routing
    Then the reservation is rejected as invalid

  Scenario: A lost vacate reply is settled by the node's status, not by a second vacate
    Given node-b stops its engine for the holder and its reply to the vacate is lost
    When a holder reserves node-b with vacate
    Then the gateway sends no second vacate
    And the lease is granted because node-b reports state vacant for the holder

  Scenario: A lost vacate reply on a vacate node-b never took refuses the lease
    Given the reply to the vacate is lost before node-b acts on it
    When a holder reserves node-b with vacate
    Then the reservation is refused and node-b has no lease
    And node-b keeps its model

  Scenario: A lost vacate reply with an unreadable status is settled by the next heartbeat
    Given the reply to the vacate is lost and node-b's status cannot be read
    When a holder reserves node-b with vacate
    Then the lease is granted with ready false and state vacate_unconfirmed
    And the next heartbeat keeps the lease when node-b is vacant for the holder
    And otherwise answers lease_ended

  Scenario: A borrowed node that starts its model again ends the lease
    Given node-b is lent with its engine stopped
    When node-b forgets the holder and starts its default model
    Then the next heartbeat answers lease_ended
    And the wrapper stops the command and exits 4

  Scenario: The wrapper and the command it runs each send their own key
    Given ORCHESTRATOR_API_KEY is not set
    And key files exist for llm-home-lab-run and llm-ask
    When llm-home-lab-run runs llm-ask on a reserved node
    Then the reservation and the release carry the llm-home-lab-run key
    And the chat on the leased base carries the llm-ask key
