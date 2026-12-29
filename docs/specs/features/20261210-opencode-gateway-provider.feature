Feature: Use the gateway from OpenCode

  Scenario: Install alongside existing OpenCode settings
    Given the user has an OpenCode global config with a provider and comments
    When the user runs just opencode-install
    Then a timestamped backup contains the original configuration
    And the existing provider and comments are preserved
    And qwen4-35b-a3b appears under the llm-home-lab provider
    And selecting the model requires no gateway token from a gateway on the same machine with auth disabled

  Scenario: Repeat installation
    Given llm-home-lab is already registered
    When the user runs just opencode-install again
    Then the command reports that the provider is already installed
    And the config and its backups are unchanged

  Scenario: Ask Qwen a question through the ordinary gateway route
    Given the llm-home-lab provider is installed
    And the configured gateway supports on-demand Splash switching
    When the user selects qwen4-35b-a3b and asks a question
    Then OpenCode displays the model's answer

  Scenario: Ask looped Qwen4 with and without thinking
    Given the llm-home-lab provider is installed
    And a Mini offers qwen4-35b-a3b-loop-t3 but none has it loaded
    When the user selects qwen4-35b-a3b-loop-t3 and asks a question
    Then the gateway switches a Mini to that model
    And a second Mini may switch too, for the session title OpenCode requests at the same time
    And OpenCode displays an answer without thinking
    When the user selects its think variant and asks a question
    Then OpenCode sends reasoning_effort high and displays the model's answer

  Scenario: Ask through a gateway with auth enabled
    Given the gateway has auth enabled
    And the provider's settings.apiKey is "{env:ORCHESTRATOR_API_KEY}"
    When ORCHESTRATOR_API_KEY holds a key whose prefixes cover /v1/chat/completions
    Then the gateway admits OpenCode's chat request
    And without that key the gateway answers 401
