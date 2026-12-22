# ADR Index

| File | Title | Status |
| --- | --- | --- |
| `0001-python-as-implementation-language.md` | Use Python as the implementation language for the orchestrator | accepted |
| `0002-sqlite-for-session-storage.md` | Use SQLite for session state persistence | accepted |
| `0003-lmstudio-backend-always-streams-internally.md` | LM Studio backend always streams internally; raise default timeouts | accepted |
| `0004-persist-node-registry-no-auto-deregistration.md` | Persist the node registry; stop auto-deregistering unreachable hosts | accepted |
| `0005-lms-cli-for-external-node-load-visibility.md` | Use the `lms` CLI as an optional external-load prober | accepted |
| `0006-background-health-poller.md` | Background health poller, independent of any client | superseded in part by 0032 |
| `0007-llamaserver-backend-shape.md` | Prefer a new backend's native capabilities over replicating another backend's workarounds | accepted |
| `0008-dedicated-capacity-summary-endpoint.md` | Expose a dedicated `GET /v1/capacity` endpoint instead of client-side aggregation | accepted |
| `0009-per-node-throughput-and-token-metrics-design.md` | Cumulative per-host counters, healthy-only inclusion, backend-call latency, and Nodes-table placement for per-node metrics | accepted |
| `0010-unbounded-gap-timeout-by-default-for-lmstudio-and-llamaserver.md` | Unbounded gap timeout by default for LM Studio and llama-server backends | superseded |
| `0011-in-memory-completion-log-for-windowed-throughput.md` | In-memory completion log for windowed tasks-per-hour | accepted |
| `0012-forward-generation-parameters-to-backends.md` | Forward generation parameters to backends | accepted |
| `0013-node-test-lease.md` | Lease a node with a heartbeat and a hard ceiling | accepted |
| [0014-request-lifetimes-and-finite-progress.md](0014-request-lifetimes-and-finite-progress.md) | Own request lifetimes and bound backend silence | accepted |
| [0015-per-model-node-limits.md](0015-per-model-node-limits.md) | Per-model concurrency and context limits on registered nodes | accepted |
| [0016-llamaserver-router-mode-awareness.md](0016-llamaserver-router-mode-awareness.md) | Router-mode awareness and per-(node, model) health for llama-server nodes | accepted |
| [0017-proactive-half-open-model-health-recovery.md](0017-proactive-half-open-model-health-recovery.md) | Proactive half-open per-(node, model) health recovery without traffic | accepted |
| [0018-per-model-observability-and-tui-breakdown.md](0018-per-model-observability-and-tui-breakdown.md) | Per-model observability and TUI breakdown under node status | accepted |
| [0019-request-errors-and-autoload-servability.md](0019-request-errors-and-autoload-servability.md) | Treat request-caused backend 4xx as client errors and require servability evidence before autoload routing | proposed |
| [0020-client-discovery-announce-and-async-lease-switch.md](0020-client-discovery-announce-and-async-lease-switch.md) | Client-backed node discovery, announce endpoint, and async lease switching | accepted |
| [0021-opencode-gateway-provider.md](0021-opencode-gateway-provider.md) | Register the gateway as an OpenCode provider | accepted |
| [0022-on-demand-client-model-switching.md](0022-on-demand-client-model-switching.md) | ADR 0022 — Switch client-backed models on demand | accepted |
| [0023-qwen4-native-context-opencode.md](0023-qwen4-native-context-opencode.md) | Advertise Qwen4's native context in OpenCode | accepted |
| [0024-report-backend-request-errors-before-response-starts.md](0024-report-backend-request-errors-before-response-starts.md) | Report backend request errors before the response starts | accepted |
| [0025-prefix-content-affinity-routing.md](0025-prefix-content-affinity-routing.md) | Prefix-content affinity routing | accepted |
| [0026-never-resend-a-chat-that-may-have-reached-a-node.md](0026-never-resend-a-chat-that-may-have-reached-a-node.md) | Never resend a chat that may have reached a node | superseded in part by 0029 |
| [0027-one-route-decision-per-node.md](0027-one-route-decision-per-node.md) | One route decision per node | accepted |
| [0028-per-lease-opt-in-to-empty-routing.md](0028-per-lease-opt-in-to-empty-routing.md) | Per-lease opt-in to empty routing, and waiting for a held node | accepted |
| [0029-send-a-lost-chat-once-more-to-another-node-first.md](0029-send-a-lost-chat-once-more-to-another-node-first.md) | Send a lost chat once more, to another node first | accepted |
| [0030-lend-a-client-node-with-its-engine-stopped.md](0030-lend-a-client-node-with-its-engine-stopped.md) | Lend a client node with its engine stopped | accepted |
| [0031-chat-and-operator-roles-for-api-keys.md](0031-chat-and-operator-roles-for-api-keys.md) | Chat and operator roles for API keys | accepted |
| [0032-guard-metrics-and-serve-readiness-from-the-poller.md](0032-guard-metrics-and-serve-readiness-from-the-poller.md) | Guard /metrics with a key and serve readiness from the health poller | accepted |
| [0033-per-node-credentials.md](0033-per-node-credentials.md) | Use per-node credentials | proposed |
| [0034-queue-store-writes-off-the-event-loop-and-close-retired-backends.md](0034-queue-store-writes-off-the-event-loop-and-close-retired-backends.md) | Queue store writes off the event loop and close the backends the gateway stops using | accepted |
| [0035-target-contexts-for-the-orchestrator.md](0035-target-contexts-for-the-orchestrator.md) | Target contexts for the orchestrator, and the chat request model outside the API layer | accepted |
| [0036-gateway-clients-read-their-own-key-file.md](0036-gateway-clients-read-their-own-key-file.md) | Gateway clients read their own key file | accepted |
| [0037-test-the-node-client-adapter-against-a-copy-of-the-client-contract.md](0037-test-the-node-client-adapter-against-a-copy-of-the-client-contract.md) | Test the node client adapter against a copy of the client's contract | accepted |
