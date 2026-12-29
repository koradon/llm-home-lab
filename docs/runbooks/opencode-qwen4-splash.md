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

The provider file is a fixed list. The installer does not read the gateway's catalog, so a fresh
install also shows `qwen4-35b-a3b-loop-t3`, and that model answers only when at least one Mini has its
profile turned on. The other models work without it, so this does not hold up the install. Before using
the model, check the catalog as described under
[the looped Qwen4 T3 model](#the-looped-qwen4-t3-model). If no Mini lists it, you can delete its entry
from the installed config.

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

## The looped Qwen4 T3 model

`qwen4-35b-a3b-loop-t3` runs Qwen4's weights with an adapter that passes the middle layers three
times per token. It is a model of its own beside `qwen4-35b-a3b`: decoding is slower, its window is
smaller, and it can think when a request asks for it. Each keeps a prompt cache of its own on the
Mini's disk. The first switch to the other model inside a conversation therefore prefills the whole
history again. Switching back on the same Mini can reuse what the first model still has cached, and
then prefills only the turns added since.

### Turn the profile on or off

A Mini offers the model only after its profile was turned on for that Mini, from a checkout of
[mac-bootstrap](https://github.com/koradon/mac-bootstrap). Before running the recipe, with `on` or
`off`:

- Pull the checkout to the latest `main` and make sure `git status` is clean. The recipe copies the
  checkout to the Mini as it is, uncommitted changes included.
- Pick a time with no batch work running through the gateway.
- In `GET /v1/nodes`, check that the other Minis are `online`, ready and without a lease. The recipe
  takes its lease with `--allow-empty-routing`, so it takes a Mini even when no other one can serve.

Then change one Mini at a time, and start the next only once the previous one is `online` again:

```sh
SPLASH_LOOP_T3=on just install-client 3
```

Without the variable the recipe keeps each Mini's last choice, which is off on a new one.

The profile needs 42 GiB of room: the free disk space plus what the two Splash caches already hold,
each counted up to 16 GiB. With less, the update prints a warning, leaves the profile out and still
finishes successfully, also on a Mini that had it before. So confirm the result in the catalog: before
adding the model to a client, query `GET /v1/nodes` as above. On every Mini meant to serve it,
`nodes[].models[]` must list `qwen4-35b-a3b-loop-t3` with `context_window` `855232` and
`weights_present` `true`, and `qwen4-35b-a3b` still with `1048576`.

### Client limits

| Limit | Tokens |
| --- | --- |
| Context, input and output together | 855232 |
| Output, thinking and answer together | 10240 |
| Input when the full output is reserved | 844992 |

Thinking takes up to 2048 of the output tokens, which then leaves 8192 for the answer. An answer
without thinking may use all 10240.

**OpenCode.** The provider file has the entry with these limits and a `think` variant that sends
`reasoning_effort: high`. `just opencode-install` leaves an existing `llm-home-lab` provider alone,
so on such an account copy `models["qwen4-35b-a3b-loop-t3"]` from the
[provider file](../../config/opencode/llm-home-lab.json) by hand, then run `opencode reload`.
Choose `llm-home-lab/qwen4-35b-a3b-loop-t3` for answers without thinking, or
`llm-home-lab/qwen4-35b-a3b-loop-t3#think` for thinking. A Mini serves both
without restarting the model. The first message of a session also asks the model for a title, so the
gateway can load the model on two Minis at once. Both return to the default model when idle.

**Infinitary.** On a gateway with auth enabled, first give Infinitary a client of its own in the
[keys file](../security-baseline.md#adding-a-client). Saving asks for `/v1/models` first and stops on
the `403` that a `chat` key gets there; the `404` of a key that may ask is fine. Use the `operator`
role, which the two prefixes limit to chat and that one question:

```json
{
  "client_id": "infinitary",
  "role": "operator",
  "allowed_path_prefixes": ["/v1/chat/completions", "/v1/models"],
  "keys": [{"key_sha256": "<64 hex characters>", "expires_at": null}]
}
```

Then, in the gateway's custom API connection, choose **Add by hand** and enter the model ID
`qwen4-35b-a3b-loop-t3`, Context `855232` and Output `10240`. The gateway has no `/v1/models` list to
fetch the limits from. Saving sends the model a test request, so a Mini loads it.

### Roll back

1. Remove `qwen4-35b-a3b-loop-t3` from the clients: its entry in the OpenCode config, followed by
   `opencode reload`, and its line in the Infinitary connection.
2. Turn the profile off on each Mini, under the same conditions as
   [turning it on](#turn-the-profile-on-or-off). The model leaves the gateway's catalog, and
   ordinary Qwen4 and the default model stay as they are:

   ```sh
   SPLASH_LOOP_T3=off just install-client 3
   ```

3. To free the disk, delete the adapter and T3's cache as the mac-bootstrap README describes under
   "The looped Qwen4 T3 model". Ordinary Qwen4's cache is in another folder.

To take T3 off one Mini only, run step 2 for that Mini and keep the client entries.

## Start OpenCode

Run `opencode`, open the model picker with `/models`, and select **Qwen4 35B A3B** under **llm-home-lab Gateway**. Send a prompt. A cold switch plus the first Metal shader compilation can take about a minute. Splash serves `qwen4-35b-a3b` with reasoning disabled.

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
