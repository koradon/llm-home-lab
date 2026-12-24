# Use llm-home-lab models in OpenCode

## Status

active

## One-time setup

Use OpenCode v2.4.1 or later and a gateway with on-demand model switching enabled for Qwen. The [ready-to-use provider file](../../config/opencode/llm-home-lab.json) points to `http://127.0.0.1:8080/v1`.

The token-free provider works only with a gateway on the same machine that runs with `ORCHESTRATOR_AUTH_ENABLED=false`, such as `just start` without an API keys file. An authentication-enabled gateway is the default and returns HTTP 401 for a request without credentials. A gateway that other hosts reach while `LLM_HOME_LAB_NODE_TOKEN` is set must keep auth enabled. For an authenticated gateway, add a client for OpenCode to the [keys file](../security-baseline.md#adding-a-client) whose `allowed_path_prefixes` cover `/v1/chat/completions`, export its key as `ORCHESTRATOR_API_KEY` where OpenCode runs, and give the provider that key as described after the installer below. See the [README configuration reference](../../README.md#configuration-reference) and [disabling auth](../security-baseline.md#disabling-auth-local-testing-only) for the local-testing restriction.

Without an API keys file, `just start` starts the gateway with auth disabled on `127.0.0.1`.
For the Minis to connect over the LAN, create the
[keys file](../security-baseline.md#adding-a-client) and the
[node token file](../security-baseline.md#the-node-token-file): with both, `just start` turns auth
on and listens on `0.0.0.0`.

With `LLM_HOME_LAB_NODE_TOKEN` set, the gateway refuses to start on a LAN-facing address with
auth disabled; see the [start-up check](../security-baseline.md#bind-address-and-start-up-check).
Export the gateway's address as `ORCHESTRATOR_BASE_URL`: `http://127.0.0.1:8080` with the
default bind or `0.0.0.0`, or `http://<LAN address>:8080` when `ORCHESTRATOR_HOST` names the LAN
address only, which `127.0.0.1` does not reach. The TUI, the lease runner and the commands below
read it; OpenCode's `settings.baseURL` takes the same address with `/v1` appended.
Run `just tui` in a separate terminal to open the dashboard.
With gateway authentication enabled, it needs a key with the
[dashboard's permissions](../../README.md#terminal-dashboard-tui), in
`~/.config/llm-home-lab/tui.key` or exported as `ORCHESTRATOR_API_KEY`. The `curl` commands below
send that variable through standard input, which keeps the key out of the process list; leave it
empty for a gateway with auth disabled.

Before installing or upgrading the provider, configure each Mini eligible to serve
Qwen to use `--max-context 1024K` in its Splash command. Splash interprets `K` as
1024 and `1M` as 1000000. Apply the change in each node's configuration.
Query `GET /v1/nodes` on the gateway you will use:

```sh
printf 'Authorization: Bearer %s\n' "$ORCHESTRATOR_API_KEY" |
  curl -fsS -H @- "$ORCHESTRATOR_BASE_URL/v1/nodes"
```

Confirm that `nodes[].models[].context_window` is `1048576` for `qwen4-35b-a3b` on every
eligible Mini. On an authenticated gateway the key's prefixes must cover `/v1/nodes`. An
unupgraded Mini still reports `131072`. Wait for all eligible Minis to report the target before
rolling out the provider or sending a prompt above `131072` tokens.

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

The installer adds the provider without a key. For an authenticated gateway, add
`"apiKey": "{env:ORCHESTRATOR_API_KEY}"` to the provider's `settings`; OpenCode then sends the
value of `ORCHESTRATOR_API_KEY` as the Bearer token on each request.

For a running OpenCode service, run `opencode reload` after the install or edit, then run `opencode models`.

## Start OpenCode

Run `opencode`, open the model picker with `/models`, and select **Qwen4 35B A3B** under **llm-home-lab Gateway**. Send a prompt. A cold switch plus the first Metal shader compilation can take about a minute. Splash serves Qwen with reasoning disabled.

The provider's context window is shared by input and output. For the input
budget when reserving the full output allowance, see the
[provider limits](../specs/20261210-opencode-gateway-provider.md#requirements).
A prompt near the window limit can take about 22 minutes to return the first
token. See the [Qwen4 benchmark](../adr/0023-qwen4-native-context-opencode.md#context).

OpenCode workers (`opc`) use the same installed provider under their launch account. Apply the install or upgrade steps above to that account’s configuration. Choose `llm-home-lab/qwen4-35b-a3b` in a worker's model setting or pass it to the native `opencode run --model` option.

Use `opencode models` to confirm registration. This lists the models from the installed provider file. The gateway's `GET /v1/nodes` shows the live catalog and which models are loaded. See the [context limit source](../specs/20261210-opencode-gateway-provider.md#context-limit-source) for how the other models' limits were verified. Use the live catalog check under One-time setup to confirm Qwen's serving capacity. Refresh the checked-in limits when the catalog changes. On gateways that predate on-demand Splash switching, Qwen can appear in the picker before it can answer ordinary requests.

## Advanced appendix: isolated node lease

Use a lease for a diagnostic that needs a specific Mini. Lease one Mini at a time through the gateway. The runner switches that node to Splash, renews the lease during the OpenCode run, and releases it on exit. The other Minis remain available for production. Before sending a prompt above 131072 tokens through the lease, apply the Splash setting and verify the per-model context window as described above for the leased Mini.

Run from the repository root with `ORCHESTRATOR_BASE_URL` set as above. Replace the node name as needed. On an authenticated gateway, export `ORCHESTRATOR_API_KEY` first: the runner and the isolated OpenCode configuration send it, so the key's prefixes must cover `/v1/node-leases`, `/v1/chat/completions` and `/v1/nodes`. This short smoke test uses a 600-second lease ceiling and asks OpenCode to reply with READY. It creates an isolated configuration from the same provider file and uses the leased gateway URL provided by the runner.

```sh
run_dir="$(mktemp -d)"
jq '.providers["llm-home-lab"].settings.baseURL = "{env:ORCHESTRATOR_BASE_URL}"
    | .providers["llm-home-lab"].settings.apiKey = "{env:ORCHESTRATOR_API_KEY}"
    | .plugins = ["-opencode.provider.ollama", "-opencode.provider.lmstudio",
                  "-opencode.provider.vllm"]' \
  config/opencode/llm-home-lab.json > "$run_dir/opencode.jsonc"

ORCHESTRATOR_LMS_BINARY_PATH=/nonexistent \
uv run llm-home-lab-run \
  --base-url "$ORCHESTRATOR_BASE_URL" \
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
printf 'Authorization: Bearer %s\n' "$ORCHESTRATOR_API_KEY" |
  curl -fsS -H @- "$ORCHESTRATOR_BASE_URL/v1/nodes" |
  jq '.nodes[] | select(.host_id == "MacMiniM632GB1") | .client_state
      | {state, active_engine, active_model, engine_total_slots, holder}'
```

For a full-window diagnostic, set `--ceiling-seconds` to cover model switching,
prefill, and generation. Use the Qwen4 benchmark above to estimate prefill time.
Heartbeats renew the lease only up to the
hard ceiling. Check the gateway's configured `ORCHESTRATOR_LEASE_MAX_CEILING_S`
(default `10800` seconds) and choose a ceiling within that maximum. If the
diagnostic needs more time than the gateway permits, use a shorter prompt.

The leased OpenCode path was exercised on Splash 1.8.0 with a six-test bug-fix task. Measured cold switching took 19–22 seconds, first completions took 37–45 seconds, and release back to Gemma took 5–6 seconds.

## Related

- [OpenCode gateway provider spec](../specs/20261210-opencode-gateway-provider.md)
- [Qwen4 native context](../adr/0023-qwen4-native-context-opencode.md)
- [Node test lease](../specs/20261025-node-test-lease.md)
- [OpenCode provider configuration](https://opencode.ai/docs/providers/)
