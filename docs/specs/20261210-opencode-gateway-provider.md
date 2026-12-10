# OpenCode gateway provider

## Status

accepted

## Summary

Register the `llm-home-lab` provider once so interactive users and OpenCode workers can pick a gateway model from an ordinary OpenCode launch.

## Requirements

- Supply one ready OpenCode configuration with the default gateway at `http://127.0.0.1:8080/v1`. A deployment changes only the gateway address.
- Keep existing user settings when adding the provider. The default setup uses no token, environment variable, lease, or launch wrapper.
- The token-free provider requires a gateway already configured with `ORCHESTRATOR_AUTH_ENABLED=false`, as intended for the home-network setup. An authentication-enabled gateway is the default, returns HTTP 401 for a request without credentials, and requires a separately configured token. See the [README configuration reference](../../README.md#configuration-reference) and [disabling auth](../security-baseline.md#disabling-auth-local-testing-only) for the local-testing restriction.
- List the gateway's advertised chat models under their supported request IDs. Use a 131072-token context and an 8192-token output limit for `qwen4-35b-a3b`. Splash serves it with reasoning disabled.
- Allow at least 60 seconds for the gateway to switch models and return the first tokens.

## Context limit source

The checked-in `limit.context` values for `gemma-4-e4b`, `gemma-4-26B-A4B-it`, `Hy-MT2-30B-A3B`, `EuroLLM-22B-Instruct-2512` and `qwen4-35b-a3b` were verified on 2026-12-10 against three client nodes. The source is the gateway's `GET /v1/nodes`, at the per-model path `nodes[].models[].context_window`. It is not the host-level `effective_context_window`, which describes a whole host rather than one model. Refresh the checked-in model limits whenever the gateway catalog changes.

## Behavior

OpenCode loads the installed provider as part of its global configuration and sends requests to the configured gateway. The checked-in model map represents the gateway catalog. A catalog entry can require the gateway to load a model before answering. Qwen requires the gateway's on-demand Splash switching support for an ordinary request.

`just opencode-install` selects `opencode.jsonc` before `opencode.json` in the user's XDG OpenCode config directory, creating `opencode.json` on a fresh setup. It makes a timestamped backup of an existing file before adding the provider and preserves its other settings, comments, and formatting. If either file already registers the provider, the command leaves it alone.

Set `ORCHESTRATOR_BASE_URL` to override the default gateway address on first install. The command uses the running OpenCode service to list the provider's models when available. Model listing is informational and does not start a service or require interactive input.

For the local workflow, `just start` starts the gateway with auth disabled unless `ORCHESTRATOR_AUTH_ENABLED` is set. `just tui` connects to the local gateway by default and uses the existing TUI URL and API key environment variables. With auth disabled, the recipe supplies a non-secret placeholder to satisfy the TUI CLI. Both launch recipes disable the LM Studio CLI probe.

## Acceptance scenarios

See [OpenCode gateway provider scenarios](features/20261210-opencode-gateway-provider.feature).

## Related

- [Provider decision](../adr/0021-opencode-gateway-provider.md)
- [Setup and troubleshooting](../runbooks/opencode-qwen4-splash.md)
