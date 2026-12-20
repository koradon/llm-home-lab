# Register the gateway as an OpenCode provider

## Status

accepted

## Context

The OpenCode splash procedure used an isolated configuration and an explicit node lease. Interactive users and workers need the same gateway provider available from an ordinary OpenCode launch. The live gateway exposes its node catalog through `/v1/nodes`. OpenCode's generic compatible provider takes an explicit model map.

## Decision

Ship one ready-to-use OpenCode provider file with a literal gateway address and explicit model entries. Install it alongside an existing global config using the other filename OpenCode recognizes, or merge the provider entry into the user's config. Keep the gateway responsible for model selection and loading.

## Consequences

Interactive users and workers can share the same OpenCode configuration. Changes to the supported model list or model limits require updating the checked-in file. The token-free provider works only with a gateway on the same machine configured with `ORCHESTRATOR_AUTH_ENABLED=false`; an authentication-enabled gateway (the default) returns HTTP 401 for a request without credentials and requires a key set in the provider's `settings.apiKey`. A gateway that other hosts reach while `LLM_HOME_LAB_NODE_TOKEN` is set must keep auth enabled (see the [start-up check](../security-baseline.md#bind-address-and-start-up-check)). See the [README configuration reference](../../README.md#configuration-reference) and [disabling auth](../security-baseline.md#disabling-auth-local-testing-only). Qwen completion through the ordinary route requires gateway support for on-demand Splash switching.

## Related

- [OpenCode gateway provider spec](../specs/20261210-opencode-gateway-provider.md)
- [OpenCode provider documentation](https://opencode.ai/docs/providers/)
