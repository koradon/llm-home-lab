# OpenCode gateway provider

## Status

accepted

## Summary

Register the `llm-home-lab` provider once so interactive users and OpenCode workers can pick a gateway model from an ordinary OpenCode launch.

## Requirements

- Supply one ready OpenCode configuration with the default gateway at `http://127.0.0.1:8080/v1`. A deployment changes only the gateway address.
- Keep existing user settings when adding the provider. The default setup uses no token, environment variable, lease, or launch wrapper.
- The token-free provider works only with a gateway on the same machine configured with `ORCHESTRATOR_AUTH_ENABLED=false`. An authentication-enabled gateway is the default and returns HTTP 401 for a request without credentials; OpenCode reaches it when the provider's `settings.apiKey` is set, for example to `{env:ORCHESTRATOR_API_KEY}`, with a key whose prefixes cover `/v1/chat/completions`. A gateway that other hosts reach while `LLM_HOME_LAB_NODE_TOKEN` is set must keep auth enabled. The installer still adds the provider without a key. See the [README configuration reference](../../README.md#configuration-reference) and [disabling auth](../security-baseline.md#disabling-auth-local-testing-only) for the local-testing restriction.
- List the gateway's advertised chat models under their supported request IDs. Use a 1048576-token total context window and an 8192-token output limit for `qwen4-35b-a3b`. Reserving all 8192 output tokens leaves at most 1040384 tokens for total input. Splash serves it with reasoning disabled.
- List `qwen4-35b-a3b-loop-t3` as a model of its own with an 855232-token total context window and a 10240-token output limit shared by thinking and answer. Its launch profile allows up to 2048 tokens of thinking, which then leaves 8192 for the answer. Reserving all 10240 leaves at most 844992 tokens for total input. It answers without thinking unless the `think` variant is chosen, which sends `reasoning_effort: high`.
- Allow at least 60 seconds for the gateway to switch models and return the first tokens.
- Allow 1800000 ms for response headers and between chunks, and 3600000 ms for the whole request. See the [timeout rationale](../adr/0023-qwen4-native-context-opencode.md#decision).

## Context limit source

The checked-in `limit.context` values for `gemma-4-e4b`, `gemma-4-26B-A4B-it`, `Hy-MT2-30B-A3B` and `EuroLLM-22B-Instruct-2512` were verified on 2026-12-10 against three client nodes. The source is the gateway's `GET /v1/nodes`, at the per-model path `nodes[].models[].context_window`. It is not the host-level `effective_context_window`, which describes a whole host rather than one model. The checked-in context for `qwen4-35b-a3b` targets the native window of 1048576 tokens measured on Splash 1.8.0.

Each Mini eligible to serve Qwen must use `--max-context 1024K` in its Splash command (`K` is 1024 and `1M` is 1000000). An unupgraded Mini still reports 131072. Before provider rollout or any prompt above 131072 tokens, verify that `GET /v1/nodes` reports `nodes[].models[].context_window` of 1048576 for `qwen4-35b-a3b` on every eligible Mini.

`qwen4-35b-a3b-loop-t3` has a fixed window of 855232 tokens, the largest Splash accepts for it with a 16 GiB prompt cache. Only a Mini whose [launch profile is turned on](../runbooks/opencode-qwen4-splash.md#the-looped-qwen4-t3-model) lists it; check its `context_window` in `GET /v1/nodes` the same way.

Refresh the checked-in model limits whenever the gateway catalog changes.

## Behavior

OpenCode loads the installed provider as part of its global configuration and sends requests to the configured gateway. The checked-in model map represents the gateway catalog but is a fixed list: the installer does not read the live catalog, so a fresh install shows `qwen4-35b-a3b-loop-t3` even when no Mini has its launch profile turned on, and the model then cannot answer. A catalog entry can require the gateway to load a model before answering. Qwen requires the gateway's on-demand Splash switching support for an ordinary request.

Complete the context window prerequisite above before installing or upgrading the provider for interactive users or worker launch accounts. `qwen4-35b-a3b-loop-t3` is optional: the provider and its other models work without it. Before using that model, or adding it to an existing config, check that a Mini lists it.

`just opencode-install` selects `opencode.jsonc` before `opencode.json` in the user's XDG OpenCode config directory, creating `opencode.json` on a fresh setup. It makes a timestamped backup of an existing file before adding the provider and preserves its other settings, comments, and formatting. If either file already registers the provider, the command leaves it alone.

The command installs the checked-in provider with its default gateway address; edit `settings.baseURL` to use another gateway. It reports whether the provider was installed or already present, then tells the user to run `opencode reload` and `opencode models` for a running OpenCode service. For an older registration, follow the [manual upgrade steps](../runbooks/opencode-qwen4-splash.md#one-time-setup) before reloading.

For the local workflow, `just start` starts the gateway with auth disabled on `127.0.0.1` when there is no API keys file. With the keys file and the node token file it turns auth on and listens on `0.0.0.0`, so the Minis can connect over the home LAN; exported `ORCHESTRATOR_AUTH_ENABLED` and `ORCHESTRATOR_HOST` win (see the [security baseline](20260717-security-and-governance-baseline.md)). With `LLM_HOME_LAB_NODE_TOKEN` set it refuses to start on such an address with auth disabled (see the [start-up check](../security-baseline.md#bind-address-and-start-up-check)). It disables the LM Studio CLI probe unless `ORCHESTRATOR_LMS_BINARY_PATH` is exported. `just tui` connects to the local gateway by default and uses the existing TUI URL environment variable. It takes the dashboard's key from an exported `ORCHESTRATOR_API_KEY`, else from `~/.config/llm-home-lab/tui.key`; with neither it supplies a non-secret placeholder, which only a gateway with auth disabled accepts.

## Acceptance scenarios

See [OpenCode gateway provider scenarios](features/20261210-opencode-gateway-provider.feature).

## Related

- [Provider decision](../adr/0021-opencode-gateway-provider.md)
- [Qwen4 native context](../adr/0023-qwen4-native-context-opencode.md)
- [Setup and troubleshooting](../runbooks/opencode-qwen4-splash.md)
