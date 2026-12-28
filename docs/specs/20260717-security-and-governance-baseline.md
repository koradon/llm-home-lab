# Security and Governance Baseline

## Status

draft

## Summary

Static Bearer API-key authentication and path-prefix authorization for the orchestrator's HTTP
surface, plus a dedicated `llm_home_lab.audit` logger that records every authorization decision
and every `ToolStateManager` invocation with the resolved client identity attached. Rejected
JWT/OAuth as unjustified complexity for a single-process home-lab orchestrator with no external
identity provider — the actual pain point (key management) is solved by a rotation script (see
Related), not by a different auth scheme.

## User stories

- As an operator, I want every request to require a valid API key, so that only clients I've
  explicitly provisioned can reach the orchestrator.
- As an operator, I want a client's key scoped to the endpoints it actually needs (e.g. a chat
  client can't register nodes), so that a leaked key's blast radius is limited to what that
  client was meant to do.
- As an operator, I want to mark an agent's key as a chat key once, instead of listing safe
  prefixes, so that a key covering `/v1/` for chat and node leases still cannot change the
  fleet.
- As an operator, I want every blocked request logged with whatever identity it presented (or
  "unknown" if none), so that I can see attempted unauthorized access without reproducing it.
- As an operator, I want a `ToolStateManager` invocation's audit entry to show which client
  reported it, so that tool-state history is traceable to a caller, not anonymous.
- As an operator, I want the audit log to show who held which node, and when the gateway moved a
  node onto another model on its own, so that a node's history does not depend on reading request
  paths.
- As an operator, I want to rotate a client's key without an access gap, so that redistributing a
  new key doesn't require perfectly synchronized timing with a restart.
- As an operator, I want the key file to hold digests of the keys rather than the keys, so that
  what the file holds is not itself a key the orchestrator accepts.
- As an agent running `llm-ask`, `llm-home-lab-run` or the fleet view MCP server, I want each
  tool to find its own key without it on a command line or in my environment, so that it works
  in any session and the audit log tells the tools apart.
- As a contributor, I want a single baseline document describing how auth/authorization/secrets
  work here, so that I don't have to reverse-engineer the convention from code.

## Requirements

- Provide an `ApiKeyStore` loaded once at startup from a JSON file (path via
  `ORCHESTRATOR_API_KEYS_FILE` env var, matching this codebase's existing
  read-env-var-at-startup convention — see `main.py`). No hot-reload: a rotated key file requires
  a restart to take effect, exactly like every other config value in this codebase
  (`LMSTUDIO_BASE_URL`, etc.).
- File schema: a list of clients, each with a `client_id`, one or more `keys`,
  `allowed_path_prefixes` (a list of path prefixes this client's requests may reach), and an
  optional `role` (`"chat"` or `"operator"`). An entry without `role` keeps prefix-only
  authorization. Any other `role` value makes loading the file fail with a `ValueError` naming
  the client.
- Each key entry has an optional `expires_at` timestamp and exactly one of `key_sha256` (the
  SHA-256 digest of the key, 64 hex characters) or `key` (the key itself, an opaque string). An
  entry with both, neither, or a `key_sha256` that is not 64 hex characters makes loading the
  file fail with a `ValueError` naming the client and quoting neither value.
- `ApiKeyStore.from_file` logs one warning on the `llm_home_lab.security.key_store` logger naming
  the clients that have a plain `key` entry (never the key), and one warning naming the file and
  its mode when the mode gives its group or other users any access (`mode & 0o077`).
- The `chat` role allows exactly the (method, path) pairs in `CHAT_ROUTES`
  (`security/roles.py`): `POST /v1/chat/completions`, `GET /v1/capacity`, `GET /v1/nodes`,
  `GET /v1/alerts`, `GET /v1/activity`, `GET /v1/traffic`, `POST /v1/node-leases`,
  `POST /v1/node-leases/heartbeat`, `DELETE /v1/node-leases`, `GET /v1/lease/runtime` and
  `POST /v1/lease/input-tokens`. The `operator` role allows every route. `POST /v1/nodes/announce`
  is outside API-key authorization (see the node announce behavior below).
- `ApiKeyStore.authenticate(bearer_token, at) -> ClientIdentity | None` — resolves a presented
  token to the `ClientIdentity` (`client_id`, `allowed_path_prefixes`, `role`) owning it, or `None` if no
  non-expired key matches. `at` is caller-supplied (no internal wall-clock read), matching
  `HealthMonitor`'s determinism convention, so expiry behavior is deterministic in tests. The
  token's SHA-256 digest is compared with each key's digest by `hmac.compare_digest`; a plain
  `key` is hashed when the store is built.
- The rotation script (`llm-home-lab-rotate-key`) appends the new key as a `key_sha256` entry and
  writes the file through a temporary file in the same directory with mode `0600`, then
  `os.replace`; a symlinked keys-file path keeps its link and the file it points to is replaced.
- `ApiKeyStore.authorize(identity, method, path) -> Authorization` — `PATH_NOT_ALLOWED` if
  `path` starts with none of the identity's `allowed_path_prefixes`, else `ROLE_NOT_ALLOWED` if
  the identity has a role that does not allow `(method, path)`, else `ALLOWED`. Each value's
  string is the audit `reason`: `path_not_allowed`, `role_not_allowed`, `ok`.
- `create_app` gains an `auth_enabled: bool = True` parameter and a `key_store: ApiKeyStore | None
  = None` parameter — auth is on by default (not silently permissive), but can be explicitly
  turned off (e.g. `ORCHESTRATOR_AUTH_ENABLED=false`) for fast local testing or deployments that
  don't need it. `create_app` raises `ValueError` if `auth_enabled=True` and `key_store=None` —
  there is no silent "forgot to configure" fallback; disabling auth is only ever the result of an
  explicit, visible choice (`main.py` also logs a warning when it does so).
- The `llm-home-lab` entry point listens on `127.0.0.1` unless `ORCHESTRATOR_HOST` names another
  address. It refuses to start, before opening a database or a socket, when
  `ORCHESTRATOR_AUTH_ENABLED` is false, `ORCHESTRATOR_HOST` is not a loopback address
  (`127.0.0.0/8`, `::1` or `localhost`; any other host name counts as non-loopback) and
  `LLM_HOME_LAB_NODE_TOKEN` is set. Its error names those three settings and points to enabling
  auth or a loopback address. With auth disabled and the node token set, `localhost` is bound as
  `127.0.0.1`; otherwise it reaches the listener unchanged.
- Every request except `/health/live` and `/health/ready` (exempt — standard liveness/readiness
  probe convention, and these reveal no client-specific data) is authenticated: missing or
  unrecognized `Authorization: Bearer <token>` → `401`; a recognized token whose identity's
  `allowed_path_prefixes` doesn't cover the request path → `403` `path_not_allowed`; a
  recognized token within its prefixes whose role does not allow the method and path → `403`
  `role_not_allowed`. `GET /metrics` is not exempt: it names every node and model, so it takes a
  client key whose prefixes cover `/metrics` and whose role allows it (`operator`, or no role;
  it is not a `chat` route), or the separate scrape token below
  ([ADR 0032](../adr/0032-guard-metrics-and-serve-readiness-from-the-poller.md)).
  `POST /v1/nodes/announce` is outside these rules: it takes the node token, never a key.
- `create_app` takes an optional `metrics_token: str | None` (`ORCHESTRATOR_METRICS_TOKEN` in
  `main.py`). When set and auth is on, `Authorization: Bearer <metrics_token>` admits
  `GET /metrics` and nothing else, compared in constant time, audited as
  `client_id="metrics-scraper"`. Any other path presented with it is an unrecognized token (`401`).
- Every authorization decision on a non-exempt path — allowed or blocked — is logged via a
  dedicated `llm_home_lab.audit` logger, `%s`-formatted single-line `key=value` entries mirroring
  `access_logger` (`api/middleware.py`) and `health_logger` (`health/monitor.py`): `client_id=%s
  method=%s path=%s outcome=%s reason=%s` (`client_id="unknown"` when no valid identity was
  resolved; `reason` e.g. `"missing_token"`, `"invalid_token"`, `"path_not_allowed"`,
  `"role_not_allowed"`, `"ok"`).
- `ToolStateManager.record_terminal_invocation` and `record_filesystem_invocation` gain a
  required `client_id: str` parameter (breaking change to their signatures — both are still
  unwired from HTTP per the M2 decision, so this only affects direct Python callers) and each
  call logs one `llm_home_lab.audit` entry: `client_id=%s session_id=%s tool_id=%s action=%s`.
- An accepted announce, an automatic switch whose model answers a plain chat, a granted lease and
  a lease its holder gives back or an operator forces free each log one `llm_home_lab.audit`
  entry from the domain event the change publishes (ADR 0035): `event=node_announced`,
  `model_switched`, `lease_granted` or `lease_released`, with the node id and the holder or model
  as `%r`-quoted values, and `forced=` on a release. A lease that expires, and a vacate lease the
  gateway ends itself, log no entry.
- `llm-ask`, `llm-home-lab-run` and `llm-home-lab-mcp` send `ORCHESTRATOR_API_KEY` when it is
  set and not empty (`llm-home-lab-run`'s `--api-key` first), else the stripped content of
  `$HOME/.config/llm-home-lab/<client id>.key` with their own client id, else no key
  (`client_api_key.py`, [ADR 0036](../adr/0036-gateway-clients-read-their-own-key-file.md)). A
  key file that exists but cannot be read stops the client before any request, with an error
  naming the file and quoting none of its content. The terminal dashboard looks in the same
  order, `--api-key` first, with the client id `tui`; it needs a key and stops with an error
  without one. `llm-home-lab-run` puts no key in the wrapped command's environment.

## Behavior

**No token is a 401, logged as such**: a request to a non-exempt path with no `Authorization`
header (or a malformed one) is rejected with `401` before reaching the route handler, and audited
with `client_id="unknown"` and `reason="missing_token"`.

**An unrecognized or expired token is also a 401**: a `Bearer` token that matches no configured
key, or matches a key whose `expires_at` has passed as of `at`, is treated the same as no token —
`401`, audited with `reason="invalid_token"`.

**A recognized token outside its allowed prefixes is a 403, not a 401**: the identity is known
(and logged by `client_id`, not `"unknown"`) but the request is still blocked, distinguishing "who
are you" failures from "you can't do that" failures in the audit trail.

**A role narrows what the prefixes allow**: a `chat` key whose prefixes cover `/v1/` is still
`403` `role_not_allowed` on `POST /v1/nodes/register`, `DELETE /v1/nodes/{host_id}`,
`POST /v1/node-leases/force-release` and every other route outside `CHAT_ROUTES`, and is audited
with its `client_id`. The match is exact, so a route added later is operator-only until listed.
A leased base URL is checked after its `/lease/{token}` prefix is removed.

**A recognized token within its allowed prefixes, and its role if it has one, proceeds normally**: the route handler runs
exactly as it did before this issue; the only observable difference is one additional audit log
line with `reason="ok"`.

**Node announce takes the node token, never a key**: while auth is on or `LLM_HOME_LAB_NODE_TOKEN`
is set, `POST /v1/nodes/announce` accepts only that token. Any other bearer, a recognized key of
any role or prefixes included, and a request with none are `403` `invalid_bearer`. With auth on
and no node token, every announce is that `403`. A recognized key is audited with its
`client_id` and `reason=path_not_allowed`; otherwise `client_id="unknown"` with
`missing_token` or `invalid_token`. With auth off and no node token, announce is open like every
other route. `PATCH` and `DELETE` on the same path edit or remove a node whose id is `announce`
and follow the key rules above
([client discovery spec](20261209-client-discovery-announce-and-async-lease-switch.md)).

**Health probes are never authenticated**: `/health/live` and `/health/ready` remain reachable
without a token and are not audited by this mechanism (they still emit their existing
`access_logger` line from the request-logging middleware).

**Metrics need a key or the scrape token**: with auth on, `GET /metrics` without a token, or with
one that matches neither a key nor the scrape token, is `401`; a key whose prefixes don't cover
`/metrics` is `403`. With auth off, `/metrics` is open like every other path.

**A `ToolStateManager` call without a resolvable identity is a caller bug, not a runtime
fallback**: `client_id` is a required parameter with no default — there is no "unknown" case for
tool-state audit entries the way there is for HTTP requests, because the caller is trusted Python
code, not an untrusted network client.

**Auth disabled means every request is admitted unchecked, with no audit trail for it**: when
`auth_enabled=False`, the middleware short-circuits before touching `key_store` or the audit
logger — this is a deliberate, all-or-nothing escape hatch for local testing, not a per-path
exemption mechanism. The one exception is `POST /v1/nodes/announce` while
`LLM_HOME_LAB_NODE_TOKEN` is set: it still needs the node token and is audited.

**With auth disabled, a node token keeps the gateway on loopback**: with auth disabled, the
gateway starts on a loopback address whatever `LLM_HOME_LAB_NODE_TOKEN` holds, and on any other
address only while `LLM_HOME_LAB_NODE_TOKEN` is unset. Otherwise it exits with an error naming
`ORCHESTRATOR_AUTH_ENABLED`, `ORCHESTRATOR_HOST` and `LLM_HOME_LAB_NODE_TOKEN`.

**`just node-token` makes the node token file once**: it writes a random token to
`~/.config/llm-home-lab/node.token` with mode 600 and prints the file's path, never the token.
The gateway and every node share one token, so with a node client's token in
`~/.config/llm-home-lab-client/node.token` it writes that value instead of a new one, and fails
with nothing written when that file holds no token. A token file that is already there stays as
it is, and the recipe fails.

**`just start` uses the node token and API keys that exist**: when
`~/.config/llm-home-lab/node.token` exists and `LLM_HOME_LAB_NODE_TOKEN` is unset, the recipe
gives the gateway the file's token through its environment. When the API keys file
(`ORCHESTRATOR_API_KEYS_FILE`, default `./config/api_keys.json`) exists and
`ORCHESTRATOR_AUTH_ENABLED` is unset or empty, it turns auth on, and with a node token as well it
listens on `0.0.0.0` unless `ORCHESTRATOR_HOST` is set. Without the keys file auth is off and the
address stays the gateway's default. The recipe prints the paths it used, never a token or key,
and does not start the gateway when the token file is empty or cannot be read.

**`just tui` leaves the key to the dashboard**: the dashboard finds its key as the other clients
do. When `ORCHESTRATOR_API_KEY` is unset or empty and `~/.config/llm-home-lab/tui.key` does not
exist, the recipe supplies a placeholder that only a gateway with auth off accepts. When the file
exists it prints the file's path, never the key.

**A digest entry accepts its key, not the digest**: a `key_sha256` entry authenticates the key
whose SHA-256 digest it holds. Presenting the digest itself is an unrecognized token: `401`.

**A plain key still works, with a startup warning**: a `key` entry authenticates exactly as
before; the warning names its client so the operator can replace it with `key_sha256`.

**Two valid keys for one client during a rotation window both authenticate successfully**: while
an old key's `expires_at` is still in the future (the rotation grace period), both it and the
newly issued key resolve to the same `ClientIdentity` — rotation does not require synchronized
cutover.

## Acceptance scenarios (BDD)

Keep scenarios in a sibling Gherkin file: `docs/specs/features/20260717-security-and-governance-baseline.feature`.

## Related

- Module: [`api/middleware.py`](../../src/llm_home_lab/api/middleware.py) — `access_logger` pattern this spec's
  `audit_logger` mirrors; the five existing endpoints (`/v1/chat/completions`, `/v1/nodes/*`) this
  spec brings under auth.
- Module: [`health/monitor.py`](../../src/llm_home_lab/health/monitor.py) — `health_logger`
  pattern and the caller-supplied-`at` determinism convention `ApiKeyStore.authenticate` follows.
- Module: [`state/tool_state_manager.py`](../../src/llm_home_lab/state/tool_state_manager.py) —
  `record_terminal_invocation`/`record_filesystem_invocation`, gaining the required `client_id`
  parameter.
- Spec: [tool-state-abstraction](20260717-tool-state-abstraction.md) — confirms `ToolStateManager` stays
  unwired from HTTP; this spec does not change that.
- Spec: [multi-node-registry-and-scheduler](20260717-multi-node-registry-and-scheduler.md) — the
  `/v1/nodes/*` endpoints this spec authorizes.
- Plan: (to be written) `docs/plans/20260717-security-and-governance-baseline.md` — will scope the
  rotation script's exact CLI shape and the `docs/security-baseline.md` contributor document.
- Issue: `.plan/milestones/m4-production-hardening/issues/issue-003-security-and-governance-baseline.md`
  (#11)
- Issue: #163 — chat and operator roles for API keys.
- Issue: #171 — hashed API keys and constant-time comparison.
- ADR: [0031-chat-and-operator-roles-for-api-keys](../adr/0031-chat-and-operator-roles-for-api-keys.md)
- Acceptance: `docs/specs/features/20260717-security-and-governance-baseline.feature`

## Open Questions

- Method-specific rules per prefix were not added: the `chat` and `operator` roles cover the
  need for a client that may `GET /v1/nodes` but not `DELETE /v1/nodes/{id}`. See
  [ADR 0031](../adr/0031-chat-and-operator-roles-for-api-keys.md).
- The `chat` role checks method and path only, not the body: a chat key can still reserve a node
  with `vacate` or `allow_empty_routing`.
- Whether the key file needs encryption at rest is deferred: `key_sha256` entries keep keys out
  of the file, and filesystem permissions remain the operator's responsibility (warned about at
  startup, `0600` after rotation).
- Hot-reloading the key file (avoiding a restart on rotation) is deferred; the grace-period design
  already absorbs the "have I redistributed and restarted yet" gap, so a restart-free reload is a
  nice-to-have, not required by this issue's acceptance criteria.
