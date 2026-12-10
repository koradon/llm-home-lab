# Register the gateway as an OpenCode provider

## Status

accepted

## Context

The OpenCode splash procedure used an isolated configuration and an explicit node lease. Interactive users and workers need the same gateway provider available from an ordinary OpenCode launch. The live gateway exposes its node catalog through `/v1/nodes`. OpenCode's generic compatible provider takes an explicit model map.

## Decision

Ship one ready-to-use OpenCode provider file with a literal gateway address and explicit model entries. Install it alongside an existing global config using the other filename OpenCode recognizes, or merge the provider entry into the user's config. Keep the gateway responsible for model selection and loading.

## Consequences

Interactive users and workers can share the same OpenCode configuration. Changes to the supported model list or model limits require updating the checked-in file. Qwen completion through the ordinary route requires gateway support for on-demand Splash switching.

## Related

- [OpenCode gateway provider spec](../specs/20261210-opencode-gateway-provider.md)
- [OpenCode provider documentation](https://opencode.ai/docs/providers/)
