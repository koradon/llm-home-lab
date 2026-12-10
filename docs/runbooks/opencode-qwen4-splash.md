# Use llm-home-lab models in OpenCode

## Status

active

## One-time setup

Use OpenCode v2.4.1 or later and a gateway with on-demand model switching enabled for Qwen. The [ready-to-use provider file](../../config/opencode/llm-home-lab.json) points to `http://127.0.0.1:8080/v1`.

The token-free provider requires a gateway already configured with `ORCHESTRATOR_AUTH_ENABLED=false`, as intended for the home-network setup. An authentication-enabled gateway is the default, returns HTTP 401 for a request without credentials, and requires a separately configured token. See the [README configuration reference](../../README.md#configuration-reference) and [disabling auth](../security-baseline.md#disabling-auth-local-testing-only) for the local-testing restriction.

For the home-network setup, `just start` starts the gateway on all interfaces (`0.0.0.0`) with
auth disabled by default, so the Minis can connect over the LAN.
Run `just tui` in a separate terminal to open the dashboard. It uses
`ORCHESTRATOR_BASE_URL` when set and otherwise connects to `http://127.0.0.1:8080`.
Set `ORCHESTRATOR_API_KEY` for the TUI if you enable gateway authentication.

Before installing or upgrading the provider, configure each Mini eligible to serve
Qwen to use `--max-context 1024K` in its Splash command. Splash interprets `K` as
1024 and `1M` as 1000000. Apply the change in each node's configuration.
Query `GET /v1/nodes` on the gateway you will use and confirm that
`nodes[].models[].context_window` is `1048576` for `qwen4-35b-a3b` on every
eligible Mini. An unupgraded Mini still reports `131072`. Wait for all eligible
Minis to report the target before rolling out the provider or sending a prompt
above `131072` tokens.

From the repository root, use `just` and `uv` to install the provider with the project's Python 3.12 or later.

```sh
just opencode-install
```

The installer adds the provider to the existing OpenCode config and saves a timestamped backup
beside it. To use a different gateway address, edit the provider's `settings.baseURL`.
If the installer reports “Already installed”, edit the file named in that message
(`opencode.jsonc` or `opencode.json`). Under the existing `llm-home-lab` entry in
`providers` or `provider`, update these values:

- Set `models["qwen4-35b-a3b"].limit.context` to `1048576`.
- Set `settings.headerTimeout` and `settings.chunkTimeout` to `1800000` ms.
- Set `settings.timeout` to `3600000` ms.

For a running OpenCode service, run `opencode reload` after the install or edit, then run `opencode models`.

## Start OpenCode

Run `opencode`, open the model picker with `/models`, and select **Qwen4 35B A3B** under **llm-home-lab Gateway**. Send a prompt. A cold switch plus the first Metal shader compilation can take about a minute. The provider allows 30 minutes for headers and 30 minutes between chunks, with a 60-minute total request limit. Splash serves Qwen with reasoning disabled and a 1048576-token context. On Splash 1.8.0 on a 32 GB Mac Mini, a 128K prompt took about 88 seconds. A prompt of 1048469 tokens took about 22 minutes to the first token (prefill about 793 tokens per second) and recalled a fact from the start of the prompt exactly, with swap unchanged and memory pressure normal. The measured completion used 10 tokens. To reserve the full 8192-token output budget, keep total input at or below 1040384 tokens. Ordinary sessions stay far below that full-window time because compaction and prompt caching keep the prompt well under the native window.

OpenCode workers (`opc`) use the same installed provider under their launch account. Apply the install or upgrade steps above to that account’s configuration. Choose `llm-home-lab/qwen4-35b-a3b` in a worker's model setting or pass it to the native `opencode run --model` option.

Use `opencode models` to confirm registration. This lists the models from the installed provider file. The gateway's `GET /v1/nodes` shows the live catalog and which models are loaded. The checked-in context limits for models other than Qwen were verified on 2026-12-10 from each model's `context_window` in `GET /v1/nodes` (`nodes[].models[].context_window`, not the host-level `effective_context_window`). Use the live catalog check under One-time setup to confirm Qwen's serving capacity. Refresh the checked-in limits when the catalog changes. On gateways that predate on-demand Splash switching, Qwen can appear in the picker before it can answer ordinary requests.

## Advanced appendix: isolated node lease

Use a lease for a diagnostic that needs a specific Mini. Lease one Mini at a time through the gateway. The runner switches that node to Splash, renews the lease during the OpenCode run, and releases it on exit. The other Minis remain available for production. Before sending a prompt above 131072 tokens through the lease, apply the Splash setting and verify the per-model context window as described above for the leased Mini.

Run from the repository root. Replace the gateway address and node name as needed. This short smoke test uses a 600-second lease ceiling and asks OpenCode to reply with READY. It creates an isolated configuration from the same provider file and uses the leased gateway URL provided by the runner.

```sh
run_dir="$(mktemp -d)"
jq '.providers["llm-home-lab"].settings.baseURL = "{env:ORCHESTRATOR_BASE_URL}"
    | .plugins = ["-opencode.provider.ollama", "-opencode.provider.lmstudio",
                  "-opencode.provider.vllm"]' \
  config/opencode/llm-home-lab.json > "$run_dir/opencode.jsonc"

ORCHESTRATOR_LMS_BINARY_PATH=/nonexistent \
uv run llm-home-lab-run \
  --base-url http://127.0.0.1:8080 \
  --node MacMiniM632GB1 \
  --model qwen4-35b-a3b \
  --holder opencode-qwen4 \
  --ceiling-seconds 600 -- env \
    XDG_CONFIG_HOME="$run_dir/config" \
    XDG_DATA_HOME="$run_dir/data" \
    XDG_STATE_HOME="$run_dir/state" \
    XDG_CACHE_HOME="$run_dir/cache" \
    OPENCODE_TEST_HOME="$run_dir/home" \
    OPENCODE_CONFIG="$run_dir/opencode.jsonc" \
    OPENCODE_DISABLE_PROJECT_CONFIG=1 \
    OPENCODE_DISABLE_AUTOUPDATE=1 \
    OPENCODE_DISABLE_FREE_MODELS=1 \
    OPENCODE_DISABLE_CLAUDE_CODE_PROMPT=1 \
    OPENCODE_DISABLE_CLAUDE_CODE_SKILLS=1 \
    opencode run --standalone --model llm-home-lab/qwen4-35b-a3b \
      "Reply with READY." < /dev/null
```

Verify the answer, then confirm the leased Mini returned to `gemma-4-e4b` with eight slots and a null holder through the gateway:

```sh
curl -fsS http://127.0.0.1:8080/v1/nodes |
  jq '.nodes[] | select(.host_id == "MacMiniM632GB1") | .client_state
      | {state, active_engine, active_model, engine_total_slots, holder}'
```

For a full-window diagnostic, set `--ceiling-seconds` to cover model switching,
prefill, and generation. The measured 1048469-token prompt took about 22 minutes
(1321 seconds) to the first token. Heartbeats renew the lease only up to the
hard ceiling. Check the gateway's configured `ORCHESTRATOR_LEASE_MAX_CEILING_S`
(default `10800` seconds) and choose a ceiling within that maximum. If the
diagnostic needs more time than the gateway permits, use a shorter prompt.

The leased OpenCode path was exercised on Splash 1.8.0 with a six-test bug-fix task. Measured cold switching took 19–22 seconds, first completions took 37–45 seconds, and release back to Gemma took 5–6 seconds.

## Related

- [OpenCode gateway provider spec](../specs/20261210-opencode-gateway-provider.md)
- [Qwen4 native context](../adr/0023-qwen4-native-context-opencode.md)
- [Node test lease](../specs/20261025-node-test-lease.md)
- [OpenCode provider configuration](https://opencode.ai/docs/providers/)
