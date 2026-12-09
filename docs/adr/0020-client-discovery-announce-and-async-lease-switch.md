# Client-backed node discovery, announce endpoint, and async lease switching

## Status

accepted

## Context and Problem Statement

`llm-home-lab` previously supported only static node registration (`llamaserver`, `lmstudio`), requiring manual model configuration on the gateway and assuming a single synchronous 10-second HTTP timeout in `llm-home-lab-run` when reserving a node. With the introduction of `llm-home-lab-client` (OpenAPI contract v1) running on each node's unified `:8081` port, nodes can scan their own `llama.cpp` and `splash` model caches, announce themselves dynamically, expose passive host telemetry, and switch engines on demand during a lease.

Existing static nodes must keep operating with zero configuration changes, while client-backed nodes must coexist alongside them, expose all configured slots without client-side capping, keep `memory_pressure` purely passive, honor `weights_present` servability evidence ([ADR-0019](0019-request-errors-and-autoload-servability.md)), and support long-running engine switches (up to 1200 s cold warmup) without breaking `POST /v1/node-leases` or `llm-home-lab-run`.

## Considered Options

- **Option A — Backwards-compatible `discovery: "client"` mode with `POST /v1/nodes/announce`, 5 s status polling, and async lease switch polling (chosen).**
  - Add `discovery: Literal["static", "client"] = "static"` on `HostCapabilities` (existing SQLite rows default to `"static"` without migration) and a `client` backend factory (`NodeClientBackend`) carrying the shared Bearer token (`LLM_HOME_LAB_NODE_TOKEN`).
  - Add `POST /v1/nodes/announce` (202 Accepted, 403 on missing/invalid Bearer, 400 on contract mismatch) that upserts the node in SQLite ([ADR-0004](0004-persist-host-registry-in-sqlite.md)) and immediately pulls `/v1/node/capabilities` and `/v1/node/status`.
  - Extend the 5 s background poller to poll `/v1/node/status`, refresh `/v1/node/capabilities` whenever `catalog_revision` changes or `catalog_stale` is true, expose full `parallel` slots, keep `memory_pressure` passive, and keep offline nodes visible.
  - Extend `POST /v1/node-leases` to initiate `/v1/node/switch` on client-backed hosts and return `ready: false` while switching, with `POST /v1/node-leases/heartbeat` polling status and renewing the node holder TTL, `DELETE /v1/node-leases` triggering `/v1/node/release`, and `llm-home-lab-run --switch-timeout-s` waiting until `ready: true`.
  - Guard `usage.prompt_tokens` and `usage.completion_tokens` with safe `.get()` reads across streaming and non-streaming paths.
- **Option B — Make `POST /v1/node-leases` block synchronously until the node finishes switching.**
  - Rejected: cold engine warmups (e.g., `splash` compiling Metal kernels) can take minutes, exceeding HTTP client and proxy timeouts and starving request workers.
- **Option C — Replace static node discovery globally.**
  - Rejected: breaks the three existing static production Mac Mini nodes before canary rollout (T4–T6).

## Decision Outcome

Chosen option: **Option A**, because it preserves 100% backwards compatibility for static nodes while cleanly integrating the `llm-home-lab-client` v1 contract for dynamic discovery, servability-gated leasing, and asynchronous engine switches.

### Consequences

- Good: static and client-backed nodes run side by side in the same gateway instance with zero disruption to existing nodes.
- Good: offline client nodes remain visible in SQLite (`catalog_stale: true`) and recover automatically when reachable.
- Good: full engine slot capacity (e.g. `8/8`) is exposed without client-side capping, and `memory_pressure` never blocks routing.
- Good: `llm-home-lab-run` waits cleanly through drain and warmup with progress logs and heartbeat renewal instead of timing out at 10 s.
- Bad: requires configuring `LLM_HOME_LAB_NODE_TOKEN` in the gateway environment when client-backed nodes are deployed.

## Related

- [ADR-0004](0004-persist-host-registry-in-sqlite.md)
- [ADR-0013](0013-node-test-lease.md)
- [ADR-0016](0016-llamaserver-router-mode-awareness.md)
- [ADR-0019](0019-request-errors-and-autoload-servability.md)
- Spec: [../specs/20261209-client-discovery-announce-and-async-lease-switch.md](../specs/20261209-client-discovery-announce-and-async-lease-switch.md)
