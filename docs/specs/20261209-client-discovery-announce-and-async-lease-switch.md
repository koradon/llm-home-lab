# Client discovery, node announce, and async lease switch

## Status

accepted

## Overview

Extends the `llm-home-lab` gateway to discover, monitor, route to, and lease nodes managed by `llm-home-lab-client` (OpenAPI contract version `"1"`), while keeping `discovery: "static"` as the backwards-compatible default for all existing nodes.

## Requirements

1. **Backwards-compatible discovery mode**:
   - `HostCapabilities.discovery` accepts `"static"` (default) and `"client"`.
   - Existing SQLite rows lacking `"discovery"` load as `"static"`.
   - `BACKEND_FACTORIES` registers `"client"` backed by `NodeClientBackend` using `LLM_HOME_LAB_NODE_TOKEN` for `Authorization: Bearer` headers.
   - TUI backend selection includes `"client"` with default base URL `http://localhost:8081`.
2. **Node announcement (`POST /v1/nodes/announce`)**:
   - Validates the contract v1 `Announce` schema (`contract_version == "1"`, non-blank `node_id`, `http(s)://` `base_url`, `catalog_revision`, `reason`, optional typed `addresses` per [the registry spec](20260717-multi-node-registry-and-scheduler.md), no other extra properties); rejects malformed bodies with `400`.
   - Accepts only the node token (`LLM_HOME_LAB_NODE_TOKEN`) as its Bearer token. When authentication or `node_token` is enabled, a missing token, a wrong one, or any API key from the keys file, whatever its `role` or `allowed_path_prefixes`, gets `403` (`invalid_bearer`). With authentication on and no node token, every announce gets that `403`; with authentication off and no node token, announce is open.
   - Rejects with `409` (`node_not_client_discovered`) an announce whose `node_id` is already registered with a `discovery` other than `"client"`, and leaves that node unchanged: an announce only creates a node or refreshes a client-discovered one. An operator who wants such a node to follow its announces sets `discovery: "client"` on it first.
   - Writes one `llm_home_lab.audit` line with `outcome=blocked` for every refused announce: `reason=missing_token` or `invalid_token` for the `403`, or the key's `client_id` with `reason=path_not_allowed` for an API key, and `reason=not_client_discovered` with the `node_id` for the `409` (see [the security baseline](../security-baseline.md#audit-logging)).
   - Upserts the node into SQLite (`discovery="client"`, `backend_type="client"`, preserving operator `position` and `model_limits`), immediately pulls `/v1/node/capabilities` and `/v1/node/status`, and returns `202 Accepted`.
3. **Background polling, full slots, and passive telemetry**:
   - Every 5 s poll tick calls `GET /v1/node/status` for client-backed nodes, and refreshes `GET /v1/node/capabilities` whenever `catalog_revision` changes or `catalog_stale` is true. A node with both a LAN and a Tailscale address also has its capabilities fetched from each address every tick, to verify `node_id` for the [route decision](20260717-multi-node-registry-and-scheduler.md#route-decision).
   - Exposes all discovered `parallel` slots (`max_concurrent_requests` matches the active/default engine slot count; no client-side capping).
   - Surfaces `memory_pressure` and `swap_used_mb` passively in `GET /v1/nodes` (`client_state`); never blocks routing or zeroes slots based on `memory_pressure`.
   - Each `models[]` row of a client node in `GET /v1/nodes` counts, in `in_flight` and `throughput`, the chats that named the model by its id or by one of its aliases. No chat counts on two rows: a name that is a catalog model's id counts on that model, and an alias several catalog models share counts on the loaded model, or else on the first model that has it.
   - A node answering `401` or `403` on status or capabilities is unhealthy with detail `client authentication refused (HTTP n)` in `GET /health/ready`, separate from `client status unreachable`.
   - Offline client nodes remain persisted in SQLite with `status: "offline"` and `catalog_stale: true`.
4. **Servability-gated async lease switching**:
   - Client-backed nodes can be leased for any discovered model (`hot` or `cold`) only when `weights_present` is `true`.
   - `POST /v1/node-leases` initiates `POST /v1/node/switch` on the client node and returns `201` with `ready: false`, `state`, and `transition` while switching; a node refusal rolls back the gateway lease immediately and returns `409`. A node that still holds an earlier holder answers `held_by_other`, passed on with reason `held`, and a node in the middle of a move answers `transition_in_progress`, passed on as `switching`; both are waitable ([node test lease spec](20261025-node-test-lease.md#reservation)). Other node refusals carry no reason.
   - `POST /v1/node-leases/heartbeat` polls `/v1/node/status`, renews the node holder TTL when ready, and returns updated `ready`, `state`, and `transition`. State is `unreachable` when the node does not answer and `authentication_refused` when it answers `401` or `403`.
   - `DELETE /v1/node-leases` and `POST /v1/node-leases/force-release` call `POST /v1/node/release` on the client node.
   - A lease with `vacate` calls `POST /v1/node/vacate` instead of switch: the node stops its engine and reports state `vacant` until release or its holder ttl ends ([ADR 0030](../adr/0030-lend-a-client-node-with-its-engine-stopped.md)). A node program without the operation answers `404` and the lease is refused.
   - `llm-home-lab-run` accepts `--switch-timeout-s` (default `1200`) and polls heartbeat with progress logging until `ready: true`, releasing the lease cleanly on switch error or timeout.
5. **Chat delivery** ([ADR 0026](../adr/0026-never-resend-a-chat-that-may-have-reached-a-node.md)):
   - The adapter sends a chat again, at the same address, only after a refused connection (`ConnectError`), up to `NODE_CLIENT_MAX_RETRIES` extra tries. A connect timeout counts as never sent but is not retried at that address.
   - The gateway then sends a failed chat one more time ([ADR 0029](../adr/0029-send-a-lost-chat-once-more-to-another-node-first.md)) while no visible output has reached the caller, meaning the first chunk with content, a tool call or a finish reason, and for a streaming caller also the first chunk with reasoning. The failures are a lost reply (read error, write error, server disconnect, read or write timeout, a loss while only reasoning arrived for a non-streaming caller), a refused connection after its own tries, a connect timeout and a `5xx` reply. The second send goes to another eligible node first and to the same node when it is the only one; the first send's slot is released and its failure stays in node health first.
   - A `4xx` reply, a pool timeout, a failure after the first visible output and a caller that has left are not sent again. A session bound to the node that lost the chat moves to the node that takes the second send.
   - After the second failure the caller gets that error before any response header: `502` with code `backend_delivery_uncertain` for a lost reply, `503 backend_unavailable` or `504 backend_timeout` otherwise, for streaming and non-streaming callers alike.
   - The second send never waits for a busy or cold node: when no other node can take it at once and the first node cannot either, the caller gets the first failure immediately.
   - While a chat has shown the caller nothing, the gateway reads the node's `/v1/node/status` about every 5 seconds over the node's current route, trying the other address when the first fails within the 5-second read limit; a removed, replaced or disabled node is not read and is left to the read limit ([ADR 0014](../adr/0014-request-lifetimes-and-finite-progress.md)). A read is a miss when it fails, answers badly, takes more than 5 seconds, or shows a `lab_in_flight` lower than the number of chats this gateway sent to the node at least one interval before the read began. Three misses in a row count as a lost reply and take the second send; a read that shows the chat resets the count, and an authentication refusal neither counts nor resets. A chat from another gateway or a lease can hide a lost chat, never create a miss; the read limit stays the backstop. A node that shows one chat fewer than this gateway sent counts a miss for every watched chat on it, so after three reads all of them are sent again, including chats the node is still running. A removed, replaced or disabled node is not read, and its chat waits for the read limit. When every address of a node has failed, the read is a miss. The node program is unchanged.
   - Only a second send that reaches a node is logged and counted in `llm_home_lab_chat_resends_total{host_id,reason}`; an unplaced second send is neither.
6. **Safe `usage` token accounting**:
   - Both streaming (`stream_chunks`) and non-streaming (`collect_completion`) safely default missing or null `prompt_tokens` / `completion_tokens` to `0`.

## Acceptance Scenarios

See [features/20261209-client-discovery-announce-and-async-lease-switch.feature](features/20261209-client-discovery-announce-and-async-lease-switch.feature).

## Related

- ADR: [../adr/0020-client-discovery-announce-and-async-lease-switch.md](../adr/0020-client-discovery-announce-and-async-lease-switch.md)
- [20261025-node-test-lease.md](20261025-node-test-lease.md)
- [20261205-request-errors-and-autoload-servability.md](20261205-request-errors-and-autoload-servability.md)
