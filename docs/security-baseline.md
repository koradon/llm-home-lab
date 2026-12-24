# Security Baseline

How authentication, authorization, secrets, and audit logging work in this orchestrator. See
[the spec](specs/20260717-security-and-governance-baseline.md) for the full behavioral contract; this doc
is the practical how-to for operators and contributors.

## Authentication

Every HTTP request except `GET /health/live` and `GET /health/ready` must carry
`Authorization: Bearer <key>`, `GET /metrics` included (see [Metrics scraping](#metrics-scraping)).
`POST /v1/nodes/announce` is the exception: it takes the node token, never a key (see
[Node announce](#node-announce)).
The orchestrator loads clients and their keys once at startup from a JSON file
(`ApiKeyStore.from_file`, `src/llm_home_lab/security/key_store.py`), whose path comes from the
`ORCHESTRATOR_API_KEYS_FILE` env var (default `./config/api_keys.json`). If that file doesn't
exist, the orchestrator starts anyway with zero configured clients — every non-exempt request that
needs an API key is `401` until you create the file. `POST /v1/nodes/announce` does not depend on
the file: the node token decides it.

**This file is never picked up without a restart.** Editing it (by hand or via the rotation
script below) has no effect until the orchestrator process restarts, exactly like every other
env-var-driven config value in this codebase (`LMSTUDIO_BASE_URL`, etc.).

## Adding a client

Edit (or create) the keys file:

```json
{
  "clients": [
    {
      "client_id": "agents",
      "role": "chat",
      "allowed_path_prefixes": ["/v1/"],
      "keys": [{"key_sha256": "<64 hex characters>", "expires_at": null}]
    },
    {
      "client_id": "operator",
      "role": "operator",
      "allowed_path_prefixes": ["/"],
      "keys": [{"key_sha256": "<64 hex characters>", "expires_at": null}]
    }
  ]
}
```

- Each key entry holds either `key_sha256`, the SHA-256 digest of the key as 64 hex characters,
  or `key`, the key itself. Prefer `key_sha256`: a digest is not a key, so presenting it gets
  `401`, and for a randomly generated key (as below) it does not reveal the key. An entry
  with a plain `key` still works, but the orchestrator logs a warning at startup naming every
  client that still has one (never the key). An entry with both fields, neither, or a
  `key_sha256` that is not 64 hex characters stops the orchestrator at startup with an error
  that names the client.
- Generate a key and its digest yourself when adding a brand-new client by hand:

  ```
  python -c "import hashlib, secrets; k = secrets.token_urlsafe(32); print(k); print(hashlib.sha256(k.encode()).hexdigest())"
  ```

  The first line is the key to give the client; the second goes into `key_sha256`. To hash a key
  you already have without leaving it in your shell history, run
  `python -c "import getpass, hashlib; print(hashlib.sha256(getpass.getpass('key: ').encode()).hexdigest())"`
  and paste the key at the prompt.
  For an *existing* client, prefer the rotation script below over hand-editing — it never wipes
  an old key out from under an in-flight client.
- `allowed_path_prefixes` is a list of path prefixes this client may reach, matched with a plain
  `path.startswith(prefix)`.
- `role` is optional: `"chat"` or `"operator"`. A request must pass both the client's prefixes
  and its role. See [Roles](#roles) below. An entry without `role` is authorized by its prefixes
  alone, for every HTTP method, exactly as key files worked before roles existed: a client
  scoped to `/v1/nodes` can hit every `/v1/nodes/*` endpoint (register, heartbeat, deregister,
  list).
- `expires_at` is `null` for a key with no planned expiry, or an ISO-8601 timestamp string. A key
  past its `expires_at` is treated exactly like an unrecognized key: `401`.

The orchestrator hashes each presented key with SHA-256 and compares that digest with each
configured key's digest using `hmac.compare_digest` (a plain `key` is hashed when the file
loads), so the comparison takes the same time however much of a key matches.

Keep the file readable by its owner only (`chmod 600`). The orchestrator logs a warning at
startup when the file's mode gives its group or other users any access.

Restart the orchestrator after editing the file.

## Roles

A role limits a client to a fixed set of routes, matched on the HTTP method and the exact path.
The orchestrator checks it after the path prefixes.

- **`operator`** reaches every route its prefixes allow, except `POST /v1/nodes/announce`, which
  accepts no key from the keys file.
- **`chat`** reaches only the routes a model-using client needs:

  | Method and path | What it is for |
  | --- | --- |
  | `POST /v1/chat/completions` | Chat completions, streaming or not |
  | `GET /v1/capacity` | Capacity, overall or for one model |
  | `GET /v1/nodes`, `GET /v1/alerts`, `GET /v1/activity` | Read-only fleet views |
  | `POST /v1/node-leases`, `POST /v1/node-leases/heartbeat`, `DELETE /v1/node-leases` | Reserve a node, keep the reservation alive and release it (`llm-home-lab-run`) |
  | `GET /v1/lease/runtime`, `POST /v1/lease/input-tokens` | Runtime details of a reserved node |

  A chat key gets `403` on everything else, including `POST /v1/nodes/register`,
  `PATCH /v1/nodes/{host_id}`, `POST /v1/nodes/{host_id}/heartbeat`,
  `DELETE /v1/nodes/{host_id}`, `POST /v1/nodes/announce` and
  `POST /v1/node-leases/force-release`. A route added to the orchestrator later stays
  operator-only until it is added to `CHAT_ROUTES` in `src/llm_home_lab/security/roles.py`.
  A leased base URL (`/lease/{token}/v1/...`) is checked as the path without the prefix.

Any other `role` value stops the orchestrator at startup with an error that names the client, so a
misspelt role never leaves a client unrestricted.

A request the role refuses is `403` with `error.code` `role_not_allowed`. A request outside the
prefixes stays `403` with `error.code` `path_not_allowed`. `POST /v1/nodes/announce` takes no key
from the keys file, whatever its `role` or `allowed_path_prefixes`; see
[Node announce](#node-announce).

The role checks the method and the path, not the request body: a chat key may still ask for
`vacate` or `allow_empty_routing` when it reserves a node.

### Recommended split

| Client | `role` | `allowed_path_prefixes` |
| --- | --- | --- |
| Agents and apps that call models: OpenCode, `llm-ask`, `llm-home-lab-run`, the fleet view MCP server | `chat` | `["/v1/"]` |
| The operator: the TUI dashboard, registering, editing and removing nodes, force-releasing a lease, node updates | `operator` | `["/"]` |

Give each agent or app its own `chat` client entry, so the audit log names who sent a request and
one key can be rotated without touching the others. `llm-home-lab-client` nodes announce
themselves with the shared node token (`LLM_HOME_LAB_NODE_TOKEN`); the gateway refuses a key from
the keys file there.

## Where a client finds its key

`llm-ask`, `llm-home-lab-run` and the fleet view MCP server (`llm-home-lab-mcp`) each look for
their key in this order:

1. `ORCHESTRATOR_API_KEY`, when it is set and not empty (for `llm-home-lab-run`, `--api-key`
   comes before it);
2. their own key file, `~/.config/llm-home-lab/<client>.key`, where `<client>` is `llm-ask`,
   `llm-home-lab-run` or `llm-home-lab-mcp`;
3. no key, which a gateway with auth off accepts.

A key file holds one key; surrounding whitespace and the trailing newline are ignored. A key file
that exists but cannot be read stops the client with an error that names the file and never shows
its content. Name the client entry in the keys file after the same client, so the audit log and
the file agree.

The file needs nothing in the environment, so the tools find their keys in agent sessions and
when an MCP host starts the server, and no key appears on a command line or in an MCP
configuration. Each tool sends only its own key: inside `llm-home-lab-run -- llm-ask`, the lease
requests carry the `llm-home-lab-run` key and the chat carries the `llm-ask` key.
`ORCHESTRATOR_API_KEY` overrides the files for every tool started from that environment,
including the command the wrapper runs.

`just tui` gives the terminal dashboard its key in the same order, with the file
`~/.config/llm-home-lab/tui.key`; with neither, it sends a placeholder that only a gateway with
auth off accepts. It prints the file's path, never the key, and does not open the dashboard when
the file is empty or cannot be read. The dashboard started another way reads only
`ORCHESTRATOR_API_KEY` or `--api-key`. Its key needs the
[dashboard's permissions](../README.md#terminal-dashboard-tui), not the `chat` entry below.

To give a tool its key, generate one as [Adding a client](#adding-a-client) shows, put its
`key_sha256` in a `chat` entry with `["/v1/"]`, and write the key to its file with no other
reader:

```
umask 077 && mkdir -p ~/.config/llm-home-lab
read -rs KEY && printf '%s\n' "$KEY" > ~/.config/llm-home-lab/llm-ask.key && unset KEY
```

## Node announce

`POST /v1/nodes/announce` takes the node token (`LLM_HOME_LAB_NODE_TOKEN`), never a key from the
keys file:

| Gateway settings | Accepted | Refused with `403` `invalid_bearer` |
| --- | --- | --- |
| Auth on, node token set | The node token | Any other bearer, a key of any role included, or none |
| Auth on, no node token | Nothing | Every announce |
| Auth off, node token set (loopback only) | The node token | Any other bearer, or none |
| Auth off, no node token | Every announce, with or without a bearer | Nothing |

A valid announce returns `202 Accepted` when it creates or refreshes a client-discovered entry.
An announce with a valid node token for an operator-managed static entry returns `409` with
`error.code=node_not_client_discovered` and leaves that entry unchanged. The
[per-node credential specification](specs/20261220-per-node-credentials.md) proposes replacing the
shared node token; it does not change the current configuration.

`PATCH` and `DELETE` on `/v1/nodes/announce` edit or remove a node whose id is `announce`, and
take a key like every other node route.

### The node token file

`just node-token` writes the node token to `~/.config/llm-home-lab/node.token` with mode 600. It
prints the file's path, never the token. When the file is already there, it fails and leaves the
file as it is, because nodes that hold the token would stop matching a new one.

The gateway and every node share one token. When this machine also holds a node client's token
in `~/.config/llm-home-lab-client/node.token`, the file the node client's own `just node-token`
writes, the recipe takes that value instead of generating another, and fails with nothing
written when that file holds no token. Otherwise it generates a random token; give every node
that same value, since a token generated separately on a node does not match.

The gateway reads the token only from its environment. `just start` puts the file's value there,
unless `LLM_HOME_LAB_NODE_TOKEN` is already set; set it to an empty value to start without the
file's token. The recipe never prints the token or passes it as an argument, and it does not
start the gateway when the file is empty or cannot be read. Started another way, the gateway
needs `LLM_HOME_LAB_NODE_TOKEN` exported.

## Metrics scraping

`GET /metrics` lists every registered node and model with its load and failure counts, so it is
not exempt. With auth on it admits either of:

- a client key whose `allowed_path_prefixes` include `/metrics` and whose role allows it: an
  `operator` key, or an entry without a role. `/metrics` is not a `chat` route, so a `chat` key
  gets `403` `role_not_allowed`. The terminal dashboard's `operator` key with `["/"]` covers it;
  an entry without a role needs `["/v1/nodes", "/metrics"]`;
- the scrape token from the `ORCHESTRATOR_METRICS_TOKEN` env var, sent as
  `Authorization: Bearer <token>`. It opens `GET /metrics` only; on any other path it is an
  unrecognized token (`401`). Audit lines for it carry `client_id=metrics-scraper`.

No token, or one that matches neither, is `401`; a key not scoped to `/metrics` is `403`
`path_not_allowed`. A Prometheus scrape job sets the token with
`authorization: {credentials_file: ...}`. Like the keys file, the token is read once at startup.
With `ORCHESTRATOR_AUTH_ENABLED=false`, `/metrics` is open like every other path.

`GET /health/ready` stays exempt. While the background health poller runs it answers from the
poller's latest round and calls no node, so readiness checks add no traffic to the nodes.

## Bind address and start-up check

`llm-home-lab` listens on `127.0.0.1` unless `ORCHESTRATOR_HOST` names another address. Set
`ORCHESTRATOR_HOST=0.0.0.0` (or the machine's LAN address) only when other hosts, such as client
nodes that announce themselves, must reach the gateway, and keep auth enabled then.

`just start` does both by itself when the API keys file and a node token are present: it turns
auth on and listens on `0.0.0.0`. With the keys file alone it turns auth on and stays on
`127.0.0.1`; without the keys file auth is off and it stays on `127.0.0.1`. An exported
`ORCHESTRATOR_AUTH_ENABLED` or `ORCHESTRATOR_HOST` wins, and with `ORCHESTRATOR_AUTH_ENABLED`
exported the recipe leaves the address to `ORCHESTRATOR_HOST`.

Each client then sends its own key from the keys file: `just tui`, `llm-ask`, `llm-home-lab-run`
and the fleet view MCP server read `ORCHESTRATOR_API_KEY` or their own key file (see
[Where a client finds its key](#where-a-client-finds-its-key)), and OpenCode reads it as the
[OpenCode runbook](runbooks/opencode-qwen4-splash.md#one-time-setup) describes. `curl` can read
the header from standard input, which keeps the key out of the process list:

```
printf 'Authorization: Bearer %s\n' "$ORCHESTRATOR_API_KEY" | curl -fsS -H @- "$ORCHESTRATOR_BASE_URL/v1/nodes"
```

The gateway refuses to start when all three of these hold:

- `ORCHESTRATOR_AUTH_ENABLED` is `false`;
- `ORCHESTRATOR_HOST` is not a loopback address (`127.0.0.0/8`, `::1` or `localhost`; any other
  host name counts as non-loopback);
- `LLM_HOME_LAB_NODE_TOKEN` is set.

With auth disabled and the node token set, `localhost` is bound as `127.0.0.1`, the address the
check accepted. Otherwise `ORCHESTRATOR_HOST=localhost` reaches the listener unchanged.

It exits with an error naming those three settings before it opens a database or a socket. Set
`ORCHESTRATOR_AUTH_ENABLED=true` to serve other hosts, or set `ORCHESTRATOR_HOST` to a loopback
address to keep the gateway on this machine.

## Disabling auth (local testing only)

Set `ORCHESTRATOR_AUTH_ENABLED=false` to turn authentication off entirely — every request is
admitted with no key required, and no `config/api_keys.json` needed; while
`LLM_HOME_LAB_NODE_TOKEN` is set, `POST /v1/nodes/announce` still needs the node token (see
[Node announce](#node-announce)). Useful for quickly testing
the orchestrator locally. The orchestrator logs a warning on startup whenever this is set. Do not
use this on anything reachable beyond your own machine. With the default bind address the
gateway is reachable only from this machine; see the start-up check above for a non-loopback
`ORCHESTRATOR_HOST`.

In Docker two settings decide who reaches the gateway. The image sets `ORCHESTRATOR_HOST=0.0.0.0`,
the address inside the container, so a published port can reach it. The published port decides
which host interfaces lead in: `docker-compose.yml` publishes `"8080:8080"`, on every host
interface, while `"127.0.0.1:8080:8080"` keeps the container on this machine. Compose passes the
container only the variables listed under `environment` in `docker-compose.yml`, not your shell's:
add `ORCHESTRATOR_AUTH_ENABLED` or `LLM_HOME_LAB_NODE_TOKEN` there to set them. A container with
auth disabled and a node token refuses to start, because `0.0.0.0` is not a loopback address.
With auth enabled, mount the keys file read-only at `/app/config/api_keys.json`, as the README's
Docker option shows; the image holds no keys file.

## Rotating a key

```
llm-home-lab-rotate-key <client_id> [--grace-period-hours 24] [--keys-file PATH]
```

This generates a new key for `client_id`, appends its SHA-256 digest as a `key_sha256` entry
(the key itself is never written to the file and never shown again after this run — copy it
now), and stamps that client's other non-expiring keys with `expires_at = now + grace period`
(default 24h) so they keep working until you've redistributed the new key and restarted every
consumer. Keys that were already set to expire are left alone, and every other entry keeps its
form (`key` or `key_sha256`). The client's `role` and `allowed_path_prefixes` stay as they were.
Exits non-zero with a message on stderr if `client_id` isn't in the file.

The script writes the whole file to a temporary file in the same directory, with mode `0600`, and
then moves it over the old file with `os.replace`, so a reader never sees a half-written file and
the result is readable by its owner only, whatever the old file's mode was. The new file belongs
to the user who ran the script: run it as the user the orchestrator runs as. A keys-file path
that is a symlink stays a symlink; the file it points to is the one replaced.

The new key is printed to **stdout only** — it is never written to a log file, including the
audit log described below.

## Audit logging

Every authentication/authorization decision on a non-exempt path is logged via a dedicated
`llm_home_lab.audit` logger, one line per request:

```
client_id=<id-or-"unknown"> method=<METHOD> path=<path> outcome=<allowed|blocked> reason=<ok|missing_token|invalid_token|path_not_allowed|role_not_allowed>
```

`POST /v1/nodes/announce` follows the same line format with its own checks: a missing or wrong
node token is `outcome=blocked` with `reason=missing_token` or `invalid_token`, a key from the
keys file is `outcome=blocked` with its `client_id` and `reason=path_not_allowed`, and an announce
for a node registered with a `discovery` other than `"client"` is refused with `409` and logged as
`outcome=blocked reason=not_client_discovered node_id=<quoted id>`, after the `allowed` line for
its token.

`ToolStateManager.record_terminal_invocation`/`record_filesystem_invocation` calls also log one
`llm_home_lab.audit` line each (`client_id`, `session_id`, `tool_id`, `action=recorded`) — the
caller-supplied `client_id` is a required argument on both methods; there is no "unknown" case
here since these are trusted Python calls, not untrusted network requests.

The gateway also writes one `llm_home_lab.audit` line when a node, a model or a lease changes
hands, after the request line of the call that caused it:

```
event=node_announced node_id=<quoted> base_url=<quoted>
event=model_switched node_id=<quoted> engine=<quoted> model=<quoted>
event=lease_granted node_id=<quoted> holder=<quoted> model=<quoted|None> vacate=<True|False>
event=lease_released node_id=<quoted> holder=<quoted> forced=<True|False>
```

`node_announced` follows an accepted announce. `model_switched` follows an automatic switch once
its model answers a plain chat; it has no request line of its own. `lease_granted` follows a
lease the gateway granted, and `lease_released` follows a holder giving a lease back
(`forced=False`) or an operator's force release (`forced=True`). A lease that expires, and a
vacate lease the gateway ends itself, write no line. Each value is quoted as a Python string
literal, so a line stays one line whatever a node id, holder or model name contains. These lines
are written whether authentication is on or off.

A gateway started with `llm-home-lab` writes these lines at `INFO` to standard error, through the
same handler and `INFO:` prefix as uvicorn's own startup lines, so they land wherever its output
goes (a terminal, a service log, `docker logs`). Code that builds the app itself and sets up its
own logging must give the `llm_home_lab.audit` logger a handler at `INFO`: without one, Python's
default `WARNING` level drops every audit line.

## Secret hygiene

- Never commit `config/api_keys.json` (or wherever `ORCHESTRATOR_API_KEYS_FILE` points) — it's in
  `.gitignore`. If you think a key leaked into git history, rotate it immediately and scrub the
  history.
- Store keys as `key_sha256` digests of randomly generated keys: a digest is not itself a key
  the orchestrator accepts, but a guessable key can be recovered from its digest. Filesystem
  permissions on the file are still your responsibility: restrict it to the user the
  orchestrator runs as (`chmod 600`). The orchestrator warns at startup when it is not, and the
  rotation script always leaves it that way.
- Don't log a raw key anywhere. The rotation script prints a new key to stdout exactly once by
  design; don't pipe that output somewhere it gets persisted in plaintext (shell history,
  unencrypted notes, chat logs).
