Feature: Chat origin and live traffic

  Scenario: A running chat shows who sent it
    Given a client sends a chat with X-LLM-Origin "dev:my-branch" and X-LLM-Task "translate_fact #1"
    When GET /v1/traffic is called while the chat runs
    Then "active" lists it with that origin, that task, its node and slot 1

  Scenario: A chat leaves the running list however it ends
    When a chat completes, fails, or its stream is cut
    Then "active" no longer lists it
    And "ended" does

  Scenario: Charts name the origins and keep the load colours
    Given a node runs chats from "production" and "dev:my-branch"
    When the operator opens the dashboard
    Then the node's label names both with their number of chats
    And the node's bar is coloured by load
