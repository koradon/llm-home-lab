Feature: Use the gateway from OpenCode

  Scenario: Install alongside existing OpenCode settings
    Given the user has an existing OpenCode global config
    When the user adds the llm-home-lab provider and starts OpenCode
    Then the existing settings still apply
    And qwen4-35b-a3b appears under the llm-home-lab provider
    And selecting the model requires no gateway token

  Scenario: Ask Qwen a question through the ordinary gateway route
    Given the llm-home-lab provider is installed
    And the configured gateway supports on-demand Splash switching
    When the user selects qwen4-35b-a3b and asks a question
    Then OpenCode displays the model's answer
