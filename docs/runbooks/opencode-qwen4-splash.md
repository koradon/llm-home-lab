# Running OpenCode with Qwen4-35B-A3B on Splash

## Status

active

## Purpose

Run OpenCode (`v2.4.1+`) against `unsloth/Qwen4-35B-A3B-GGUF:UD-Q4_K_M` served by `splash 1.8.0` on a leased 32 GB Mac Mini through the `llm-home-lab` gateway, with full XDG/home isolation and automatic return to production `gemma-4-e4b` (`8/8` slots) when the lease ends.

## Prerequisites

- Gateway `llm-home-lab` running with `discovery: client` support ([ADR-0020](../adr/0020-client-discovery-announce-and-async-lease-switch.md)).
- Target Mac Mini running `llm-home-lab-client` (`>= 9b3b139`) with `splash 1.8.0` installed and `unsloth/Qwen4-35B-A3B-GGUF:UD-Q4_K_M` (`--language-only` + `incoai/Qwen4-35B-A3B-DFlash2` draft) prepared.
- Confirm the gateway dynamically advertises `unsloth/Qwen4-35B-A3B-GGUF:UD-Q4_K_M` on the target node (`MacMiniM632GB1`, `MacMiniM632GB2`, or `MacMiniM632GB3`):

```sh
curl -fsS http://127.0.0.1:8080/v1/nodes |
  jq -r '.nodes[] | select(.backend_type == "client") | [.host_id, (.models | map(.id) | index("unsloth/Qwen4-35B-A3B-GGUF:UD-Q4_K_M") != null)] | @tsv'
```

- OpenCode CLI installed locally (`opencode --version`, verified on `v2.4.1`).

## Measured 32 GB Mac Mini Envelope (T5 & T6)

All numbers below were measured on headless 32 GB Apple M6 Mac Minis (`macOS 27.0.1`, `iogpu.wired_limit_mb=29696`) running `splash 1.8.0` with:

```text
splash serve --model {model} --served-model-name {model} --announce-served-name \
  --language-only --host 127.0.0.1 --port 18000 --allowed-host 127.0.0.1 --no-webui \
  --max-memory 26G --max-context 128K --max-concurrent-requests 1 \
  --reasoning-effort none --idle-release off --kv-format int8 --max-cache-disk 16G
```

| Metric | Measured Value | Notes |
| --- | --- | --- |
| Effective context limit (`maximum_context_tokens`) | **`131072`** (`128K`) | Backed by `kv_capacity_tokens = 163840` (`int8` KV); set `limit.context: 131072` in OpenCode |
| Physical memory footprint | **`24 GB`** (`top MEM`) | `target_weights = 23.06 GB`, `draft_weights = 0.41 GB`, `fixed_runtime = 25.93 GB`, `hard_budget = 27.92 GB` |
| Host memory pressure & swap delta | **`normal`**, **`+0 MB` swap** | Zero swap growth across cold switch, inference, warm switch, and release on all 3 Minis |
| Cold switch (`llama-cpp -> splash`) to `/ready` | **`19–22 s`** | `21 s` (`mini-1`), `21.92 s` (`mini-2`), `19.20 s` (`mini-3`) |
| Cold first completion (Metal shader compile) | **`36.7–44.8 s`** | One-time per host after Splash install/upgrade; warm shader cache persists |
| Warm switch (`llama-cpp -> splash`) to `/ready` | **`13–14 s`** | `14 s` (T5 `mini-1`), `12.94 s` (T7 live smoke on `mini-1`) |
| Warm inference throughput | **TTFT `0.460 s`**, **`~210 tok/s`** | `128` output tokens in `1.067 s` through gateway with DFlash2 speculative decoding |
| Reasoning suppression (`--reasoning-effort none`) | **`reasoning_tokens: 0`** | Prevents empty-content / open-think stalls in OpenCode tool calls |
| Release back to `llama-cpp / gemma-4-e4b` (`8/8`) | **`5–6 s`** | `5 s` (`mini-1`), `5.78 s` (`mini-2`), `5.35 s` (`mini-3`); `0` leaked processes |
| Simulated gateway death (`180 s` holder TTL) | **auto-reverts in `5 s` after expiry** | Kills Splash process group cleanly (`0` leaks) and restores `gemma-4-e4b` (`8/8` slots) |

## Isolated OpenCode Configuration

Save an isolated config file (for example `$RUN_DIR/opencode.jsonc`) so the user's `~/.config/opencode/` and background OpenCode sessions remain untouched:

```jsonc
{
  "$schema": "https://opencode.ai/config.json",
  "model": "llm-home-lab/qwen4-35b-a3b",
  "default_agent": "build",
  "update": "disable",
  "snapshots": false,
  "plugins": [
    "-opencode.provider.ollama",
    "-opencode.provider.lmstudio",
    "-opencode.provider.vllm"
  ],
  "policies": [
    { "action": "provider.use", "resource": "*", "effect": "deny" },
    { "action": "provider.use", "resource": "llm-home-lab", "effect": "allow" },
    { "action": "mcp.use", "resource": "*", "effect": "deny" },
    { "action": "websearch.use", "resource": "*", "effect": "deny" }
  ],
  "agents": {
    "build": {
      "steps": 12,
      "permissions": [
        { "action": "subagent", "resource": "*", "effect": "deny" },
        { "action": "webfetch", "resource": "*", "effect": "deny" },
        { "action": "websearch", "resource": "*", "effect": "deny" },
        { "action": "question", "resource": "*", "effect": "deny" }
      ]
    },
    "title": { "disabled": true },
    "summary": { "disabled": true }
  },
  "providers": {
    "llm-home-lab": {
      "name": "llm-home-lab Gateway",
      "package": "@opencode/ai/providers/openai-compatible",
      "env": ["ORCHESTRATOR_API_KEY"],
      "settings": {
        "baseURL": "{env:ORCHESTRATOR_BASE_URL}",
        "headerTimeout": 300000,
        "chunkTimeout": 300000,
        "timeout": 600000
      },
      "models": {
        "qwen4-35b-a3b": {
          "modelID": "qwen4-35b-a3b",
          "name": "Qwen4 35B A3B (Splash 1.8.0)",
          "capabilities": {
            "tools": true,
            "input": ["text"],
            "output": ["text"]
          },
          "compatibility": {
            "maxTokensField": "max_tokens",
            "reasoningField": "reasoning_content"
          },
          "limit": {
            "context": 131072,
            "output": 8192
          }
        }
      }
    }
  }
}
```

Key configuration choices:

- `limit.context: 131072` matches Splash's verified `/status` `maximum_context_tokens` on 32 GB Minis so OpenCode compacts before hitting the KV ceiling.
- `modelID: "qwen4-35b-a3b"` works directly because `llm-home-lab-client` maps the family alias `qwen4-35b-a3b` to the active `unsloth/Qwen4-35B-A3B-GGUF:UD-Q4_K_M` assembly on `/v1/chat/completions`.
- No `chat_template_kwargs` override is required in `opencode.jsonc` because Splash runs with `--reasoning-effort none`.
- `headerTimeout` and `chunkTimeout` are set to `300000` ms (`5 min`) to tolerate first-boot Metal shader compilation (`~40 s`) without timing out.

## Procedure

1. Take a node lease on one Mini with `llm-home-lab-run` (leaving the other two Minis on production `gemma-4-e4b` `8/8` slots). `llm-home-lab-run` reserves the node, triggers the `llama-cpp -> splash` switch, exports `ORCHESTRATOR_BASE_URL` pointing to the leased node through the gateway, renews the lease heartbeat while OpenCode runs, and automatically releases the node back to `gemma-4-e4b` on exit:

```sh
RUN_DIR="$(mktemp -d)"
ISO="$RUN_DIR/iso"
mkdir -p "$ISO"/{config,data,state,cache,home}
# Place opencode.jsonc at "$RUN_DIR/opencode.jsonc"

ORCHESTRATOR_LMS_BINARY_PATH=/nonexistent \
uv run llm-home-lab-run \
  --base-url http://127.0.0.1:8080 \
  --node MacMiniM632GB1 \
  --model qwen4-35b-a3b \
  --holder opencode-qwen4 \
  --ceiling-seconds 600 -- bash -lc '
    set -euo pipefail
    cd /path/to/target-repo
    PWD=/path/to/target-repo \
    XDG_CONFIG_HOME="'"$ISO"'/config" \
    XDG_DATA_HOME="'"$ISO"'/data" \
    XDG_STATE_HOME="'"$ISO"'/state" \
    XDG_CACHE_HOME="'"$ISO"'/cache" \
    OPENCODE_TEST_HOME="'"$ISO"'/home" \
    OPENCODE_CONFIG="'"$RUN_DIR"'/opencode.jsonc" \
    OPENCODE_DISABLE_PROJECT_CONFIG=1 \
    OPENCODE_DISABLE_AUTOUPDATE=1 \
    OPENCODE_DISABLE_FREE_MODELS=1 \
    OPENCODE_DISABLE_CLAUDE_CODE_PROMPT=1 \
    OPENCODE_DISABLE_CLAUDE_CODE_SKILLS=1 \
    ORCHESTRATOR_API_KEY="${ORCHESTRATOR_API_KEY:-none}" \
    ORCHESTRATOR_LMS_BINARY_PATH=/nonexistent \
    opencode run --standalone --agent build --model llm-home-lab/qwen4-35b-a3b \
      --title bugfix --format json --auto \
      "Fix the bug in <file> so all tests pass. Change only <file>." < /dev/null
  '
```

2. Verify the outcome independently outside OpenCode — never treat bare exit code `0` as success:
   - Run the project test suite directly and confirm all tests pass.
   - Review `git status --short` and `git diff` to confirm only the intended file(s) changed and the fix is semantically correct.
3. Confirm the leased Mini returned to `gemma-4-e4b` (`8/8` slots) with zero leaked Splash processes:

```sh
curl -fsS http://MacMiniM632GB1.local:8081/v1/node/status |
  jq '{state, active_engine, active_model, engine_total_slots, holder, swap_used_mb}'
```

## Live Smoke Verification (T7)

Verified on `2026-12-10` against `MacMiniM632GB1` via the live gateway (`http://127.0.0.1:8080`) using `opencode v2.4.1`, `splash 1.8.0`, and `llm-home-lab-client` (`9b3b139`):

- **Task**: fix `interval_merge.py` (inverted-interval validation, non-mutating sort, touching-endpoint merge `<=`, contained-interval `max(prev_end, end)`) against a 6-test `unittest` suite starting with `5/6` failing.
- **Timing**: `12.94 s` lease + warm switch (`llama-cpp -> splash`), `12.94 s` end-to-end OpenCode wall time across `5` tool steps (`read`, `read`, `edit`, `shell`, `shell`).
- **Independent verification**: `Ran 6 tests in 0.000s — OK`; `git diff` confirmed only `interval_merge.py` was modified (`test_interval_merge.py` untouched) with a minimal, semantically exact fix.
- **Post-release node state**: `MacMiniM632GB1` automatically returned to `llama-cpp` / `gemma-4-e4b` (`8/8` slots, `holder: null`, `pgrep -fl splash` = `NONE`, `swap = 94.06 MB`, `+0 MB` delta).

## Troubleshooting & Operational Notes

- **Isolated XDG hides GitHub CLI credentials**: if an OpenCode worker needs `gh` / `gh-axi` inside isolated XDG dirs, pass `GH_CONFIG_DIR="$HOME/.config/gh"` in the launch environment.
- **Explicit `PWD` and `< /dev/null`**: pass `PWD="$TARGET_REPO"` alongside `cd "$TARGET_REPO"` and redirect `< /dev/null` on non-interactive `opencode run` calls so OpenCode resolves the workspace root cleanly and never hangs waiting on stdin.
- **Interactive TUI vs `opencode run`**: `opencode v2.4.1` TUI mode has no `--model` flag and reads the top-level `"model"` from `OPENCODE_CONFIG`; non-interactive `opencode run` accepts `--model llm-home-lab/qwen4-35b-a3b`.
- **Gateway streaming `usage` chunk**: non-streaming requests through the gateway and direct Splash streaming return full `usage.prompt_tokens` / `completion_tokens`; gateway streaming currently drops the trailing usage-only SSE chunk, so OpenCode per-step token counters may read `0` during streaming even though gateway `/metrics` records traffic.
- **Test safety**: keep `ORCHESTRATOR_LMS_BINARY_PATH=/nonexistent` set whenever invoking `llm-home-lab` tests or local helpers so LM Studio on the host is never touched.
- **Production curation protection**: lease only one Mini at a time; never bypass `llm-home-lab-run` or talk directly to `:8081` on a Mini serving `gemma-4-e4b`.

## Related

- [ADR-0013: Node Test Lease](../adr/0013-node-test-lease.md)
- [ADR-0020: Client-backed node discovery, announce endpoint, and async lease switching](../adr/0020-client-discovery-announce-and-async-lease-switch.md)
- [Node Test Lease Spec](../specs/20261025-node-test-lease.md)
- [Client Discovery and Async Lease Switch Spec](../specs/20261209-client-discovery-announce-and-async-lease-switch.md)
- [Tool calling on a llama-server node](llamaserver-node-tool-calling.md)
