# Node test lease

## Status

accepted

## Summary

A holder can reserve one registered node for a real-LLM check. While the lease is live the node
leaves ordinary routing. Requests that carry the lease are served by that node only, still
through the orchestrator. `llm-home-lab-run` reserves, heartbeats, and releases around one
command. The TUI shows the holder and the hard ceiling.

## User stories

- As an agent, I want to wrap one command so a real model is mine for that command only, so that
  I do not have to switch nodes off by hand.
- As an operator, I want a crashed reservation to end on its own, so that one forgotten test
  cannot starve curation.
- As an operator, I want the dashboard to show who has a node and until when, in a colour that
  is not online or offline.

## Requirements

- A node has at most one lease. A second reservation of that node is refused, including a repeat
  by the same holder.
- Only the lease token can pin traffic to the node or release it. Force-release does not need
  the token.
- Ordinary `/v1/chat/completions` traffic does not select a leased node. In-flight requests
  already on that node finish.
- A request with header `X-LLM-Node-Lease` is routed to the leased node and nowhere else. The
  same pin is a base URL `{origin}/lease/{token}/v1`: a client that only uses that base, and
  sends no lease header, is routed to the leased node. Model matching is the same check the
  gateway already uses. A model the leased node does not serve is rejected rather than sent to
  another node.
- If no node can be reserved without leaving fewer than the configured minimum of healthy,
  unleased nodes in routing, the reservation fails at once, unless the request sets
  `allow_empty_routing` for a named node (a node update, which runs with no traffic). The body lists every node, its
  status, the holder or `holder=free`, and for a hold the lease expiry and the hard ceiling.
- A lease with `vacate` lends a named node run by `llm-home-lab-client` with its engine stopped,
  for a measurement that needs the whole node. The node starts its default model again when the
  lease ends ([ADR 0030](../adr/0030-lend-a-client-node-with-its-engine-stopped.md)).
- Default lease length is 3 minutes. The wrapper renews it every 60 seconds. Default hard
  ceiling is 3 hours. A reservation may set `ceiling_s` up to the server maximum, which defaults
  to 3 hours and is configurable on its own.
- Automated tests of this feature use fake backends. They do not call LM Studio or any live node.

## Behavior

### Reservation

`POST /v1/node-leases` with `{"holder": "...", "host_id": null, "model": null, "ceiling_s": null}`.

`holder` is required, must not be blank, and takes at most 256 characters, the most a node run
by `llm-home-lab-client` accepts. `host_id` reserves that node. Without it, the server
picks the lowest `host_id` among healthy, unleased nodes that serve `model` (or any healthy
unleased node when `model` is omitted). An explicit `host_id` may name an offline node. Auto
selection does not.

Success is `201` and includes `token`, `host_id`, `holder`, `expires_at`, `hard_expires_at`,
`expiring_soon`, `allow_empty_routing` and `vacate`. The token is not repeated on `GET /v1/nodes`.

`expires_at` is one ttl after the lease is recorded, capped by the hard ceiling. The clock is
read after model discovery, immediately before the reservation is stored, so a slow discovery
does not return a token that is already past its ttl. A heartbeat sets `expires_at` forward by
one ttl again, never past the ceiling. When `now` reaches `expires_at` or `hard_expires_at`,
the lease is gone and the node is back in ordinary routing.

Refusal is `409` `lease_refused`. An unknown `host_id` is `404`. A ceiling above the server
maximum, an empty holder, or a holder longer than 256 characters is `400`.

A refusal carries `error.reason` (`routing_minimum`, `held`, `switching` or `not_serving`) and
`error.waitable` (`true` for `held` and `switching`); a refusal the gateway does not classify has
neither. `allow_empty_routing` (default `false`) is accepted only with `host_id`, else `400`; that
one lease skips the routing minimum ([ADR 0028](../adr/0028-per-lease-opt-in-to-empty-routing.md)).

A node run by `llm-home-lab-client` can itself refuse the switch or vacate a lease asks for, and
the lease is then dropped. Such a node keeps its last holder until its default model serves
again, and after a lease that ended without a release, until that holder's ttl runs out. A lease
in that window is refused by the node with `held_by_other`, which the gateway passes on with
reason `held`; a node in the middle of a move answers `transition_in_progress`, passed on as
`switching`. Both are waitable, so `llm-home-lab-run --wait` keeps retrying. Other node refusals,
such as a model whose weights are missing, carry no reason.

`POST /v1/node-leases/heartbeat` and `DELETE /v1/node-leases` require `X-LLM-Node-Lease`. A
wrong or unknown token is `403`. An ended lease is `409` `lease_ended` on heartbeat and on
release, and that call drops it.

`POST /v1/node-leases/force-release` with `{"host_id": "..."}` drops a live lease without the
token. A host with no live lease is `404`. This is the human override. It still requires an API
key allowed on `/v1/node-leases`, like every other lease route, and a key with a role needs the
`operator` role: a `chat` key gets `403` `role_not_allowed`.

### Node reservation holder: lost replies and release outcome

On a client-managed node the lease also owns the node's reservation holder. The gateway never
sends a node switch or release again while it cannot tell whether the node already acted on it.
A refused connection, a connect timeout and a pool timeout are definite failures (nothing was
sent). A refused connection or a connect timeout is also reported to the node's route, and when
the route changes the request is tried once on the new route; a pool timeout is this gateway's
own limit and never changes the route. Any other failure of the request, such as a read timeout
or a reset, is a lost reply, as is a `200`/`202` answer to a *switch* with an unreadable body
(an unreadable body on a `202` *release* is treated as released). After a lost reply the
gateway reads the node status and holder over the node's current route (which may differ from
the route the request used; a refused status read there is retried once on the new route)
before it decides anything. The holder alone does not settle a switch whose holder was already
ours (a chained switch or a renewal), so the status is judged as well:

- Reserving (`POST /v1/node-leases`): if the holder is the lease holder and the node is ready
  on the requested model, or is switching, the switch was taken and the lease continues with
  that status. If the holder is anyone else, or ours with the requested model not loaded or
  loading, the node did not take it: the lease is dropped, the node's holder is released when
  it is still ours, and the reservation is refused (`409`); the refusal's message names that
  release's outcome, and a skipped or failed one is logged. If the status cannot be read
  either, the lease is kept and the response has `ready: false` and `state:
  "switch_unconfirmed"`. The next heartbeat that reads the status judges it the same way: a
  taken switch confirms the lease, anything else ends it with `409` `lease_refused` and
  releases a holder that is still ours. The node's holder TTL is the last recovery. A node that
  reports `releasing` (returning to its default under this holder name) did not take the switch.
  Once that return runs, the node reports `draining` or `switching` as it does for a switch, and
  its status does not name the target model; a lost reply then reads as taken, and
  `llm-home-lab-run` waits until its switch timeout. This needs a holder name reused while its
  earlier lease is still being released, and a lost reply.
- Renewing (heartbeat): a renewal whose reply was lost counts as renewed only when the node's
  `holder_expires_at` moved; otherwise it is logged as not renewed and stays due. The heartbeat
  takes the node's status lock once, from the lease check to the renewal, so a release or a
  poll cannot land between them.
- Releasing: if the holder is gone or is someone else's, the release counts as done. If it is
  still ours, one further release is sent as a new decision. After a second lost reply the
  status is read again: a holder that is gone or someone else's counts as `released`. An
  unreadable status, or a holder still ours, is reported as `failed`; no third release is
  sent.

`llm-home-lab-run` waits longer than the gateway's node request limit for reserve, heartbeat
and release replies (120 s, 60 s and 180 s), so it does not give up while the gateway is still
recovering and leave a lease nobody owns. Connecting to the gateway still has a 10 s limit, so
an unreachable gateway is reported as quickly as before.

`DELETE /v1/node-leases` and `POST /v1/node-leases/force-release` keep their `status` field
(`released`, `force_released`: the gateway lease is gone) and add `node_release`, an object
with `outcome` and, unless it is `released`, a `detail`:

| `outcome` | Meaning |
| --- | --- |
| `released` | The node confirmed it, or its status shows the holder gone after a lost reply. |
| `skipped` | No release was sent: the node is disabled, has no verified route, or is no longer registered. The node may still hold the reservation until its holder TTL. |
| `failed` | The node may still hold the reservation: the release was refused, failed before it reached the node, or its reply was lost and the status could not settle it, or the holder was still ours after the one further release. |
| `not_applicable` | The host has no reservation holder (not a client-managed node). |

A skipped or failed node release is never reported as `released`. Callers that ignore the
response body are unaffected. Client status is written only while holding the node's status
lock, in these endpoints as everywhere else.

`GET /v1/nodes` adds `lease` on each node: `null`, or `holder`, `expires_at`,
`hard_expires_at`, `expiring_soon`, `allow_empty_routing` and `vacate`. `expiring_soon` is true when the sooner of the two
timestamps is within 60 seconds. The response never includes the token.

A key whose `allowed_path_prefixes` is only `/v1/chat/completions` can send a leased completion
but cannot reserve. A prefix of `/v1/` covers both. A `chat` role on top of `/v1/` keeps
reserving, heartbeating, releasing and the lease runtime routes, and drops force-release and the
node routes ([security baseline](../security-baseline.md#roles)).

### Lending a node with its engine stopped

`"vacate": true` lends one node with no model loaded, for a measurement that starts its own
server on the node ([ADR 0030](../adr/0030-lend-a-client-node-with-its-engine-stopped.md)).
It needs `host_id`, takes no `model` and cannot be combined with `allow_empty_routing`;
otherwise `400`. The routing minimum applies as for any lease.

The gateway calls the node's `POST /v1/node/vacate` with `{"holder": <holder>, "ttl_s": <lease
ttl>}`. The node finishes its chats, stops its engine and reports state `vacant` with that holder.
The `201` answer carries `ready`, `state` and `transition`, as a client lease switch does; `ready`
is true once the node is `vacant` for the holder. A heartbeat reads the node's status, and once it
is `vacant` calls vacate again to renew the node's holder. When the node no longer names the
lease's holder (its drain was abandoned, the holder's ttl ran out, or the node program
restarted), it is starting its default model; the heartbeat drops the lease and answers `409`
`lease_ended`, and the wrapper stops the command with exit 4.

The lease is refused with `409` and dropped when the node is not run by `llm-home-lab-client`,
cannot be reached, or refuses. A node program without the operation answers `404`, and the
refusal says to update the node program. A node that still holds an earlier holder, or is in
the middle of a move, refuses with reason `held` or `switching` as under
[Reservation](#reservation), and `llm-home-lab-run --wait` keeps retrying. A refused connection, a
connect timeout and a pool timeout prove the vacate was never sent, so they refuse the lease at
once.

Any other failure of the vacate, such as a read timeout or a dropped connection, or a `200`/`202`
answer whose body is not a status, is a lost reply: the node may have stopped its engine. The
gateway never sends the vacate again. It reads the node's status once and decides from it:

- `vacant` or `draining` for the lease's holder: the node took the vacate. The lease stays, and
  the `201` answer carries that status as above.
- Any other status, including the same holder name with an engine running (left from an earlier
  lease): the node did not take it. The lease is dropped and refused with `409`, naming the
  state and holder the node reports.
- The status cannot be read either: the lease stays with `ready: false` and `state:
  "vacate_unconfirmed"`. The next heartbeat that reads the node keeps it when the node holds
  the lease's holder, and otherwise ends it with `409` `lease_ended`.

The vacate, the read that settles a lost reply, and each heartbeat of a vacate lease, from its
read to its renewal, record the node's status only while holding the node's status lock, so a
poll that read the node earlier never overwrites the status they recorded.

Release and force-release call the node's release, as for any client lease. The node program
starts its default model again on release, and on its own when the holder's ttl runs out.

While the node is `vacant` for a live vacate lease, its health probes are not counted, so the
node shows as reserved rather than offline. Ordinary chats skip it as they skip every leased node.
A chat pinned to the lease gets `400` `model_not_available`, because no model is loaded.

### Completions

Without a lease header or leased URL, candidate hosts are the usual model matches minus leased
hosts. If that set is empty because every match is leased, the gateway returns `503` and does not queue.
Otherwise an ordinary request still waits for capacity, but only on hosts it is allowed to use.
A free slot on a leased node does not unblock it.

With the header, or with the token carried in `/lease/{token}/...`, the only candidate is that
node, and only if it serves the model. Capacity and health waits apply to that node alone.
The prefix is not an API key. A missing or invalid key is still rejected, and a key allowed
only on `/v1/chat/completions` can complete through the leased base but cannot reserve.
`/lease/{token}/v1/chat/completions` accepts POST, and
`/lease/{token}/v1/capacity` and `/lease/{token}/capacity` accept GET. The lease runtime routes below
also accept the prefix. Other paths or methods under `/lease/{token}/` return 404 before
routing. Streaming uses the same response as the unprefixed route.

Allowed hosts are read again when the request is admitted and takes a slot. An ordinary request
that waited is not sent to a host reserved during the wait. A pinned request does not start
after its lease has expired or been force-released, including when another holder has reserved
that node. A queue poll admits only its own waiter; an earlier waiter stays queued.

### Lease runtime attestation and input-token counts

Both operations require a current lease and use only the leased node. The node is either a
`llama-server` router, or a client node that is `ready` and whose active engine is `llama-cpp`
or `splash`. Any other node is refused. Use the leased base or send `X-LLM-Node-Lease` on the
unprefixed route. When both forms are present, their tokens must match. API-key authorization
uses the unprefixed paths.

- `GET /v1/lease/runtime` returns `lease-runtime-v1` in `schema`, the leased `host_id`,
  `backend_type`, the router's `router_max_resident_models`, `forwards_seed`, `gateway` and
  `llama_server` builds, and `lease_settings` with integer `ttl_seconds`,
  `max_ceiling_seconds` and `min_active_nodes`. The builds identify the installed gateway
  source and the running router's reported build. The current gateway reports
  `forwards_seed: false`.
- `models` uses the protocol keys `e4b`, `gemma26`, `hy`, and `euro` for the
  corresponding configured routes. Each record includes `identity`, `alias`, effective
  gateway `context` and `slots`, a `slot_class` of `<slots>x<context>`, gateway
  `autoload` eligibility, and `pins`. The `weights`, `tokenizer`, `chat_template` and
  `launch_config` pins carry node-supplied SHA-256 digests from the nested `pins` object
  in the model inventory or the matching resident model's properties; conflicting digests
  across those responses are rejected with `503`. The gateway reports only node-supplied
  digests, leaving unavailable digests as JSON `null`. Stock llama-server metadata can
  omit these digests, and the lab obtains missing digests from a separate read-only
  source.
- On a Splash client node, `active_engine` is `splash`, `backend_type` is `client` and
  `llama_server` is `null`. A `splash` object reports the Splash build, maximum context
  tokens, KV capacity and format, batch width, memory budget and pressure, and thermal
  state. `models` has one entry for the Splash alias, with `identity` set to the Splash model
  name and the model's `pins` from the node.
- Splash's own status names the base model for every launch profile, so a variant such as a base
  model with an adapter looks like the base there. When the node's catalog lists a Splash launch
  profile, or the node's last status names one, the gateway reads the node's status at the time of the request and takes the resident
  model from its `active_model`. For a profile, `identity`, `alias` and the key in `models` are the
  profile's catalog ID, and `base_model` names the model Splash reports. That base must be a
  Splash model of the same node's catalog. Both operations return `503` when it is not, when the
  node names no active model, and when the gateway has not read the profile in the node's catalog. A profile is a Splash catalog entry whose ID has no
  `OWNER/` part, since the node contract does not mark profiles or name their base. Nodes without
  a profile are answered from Splash's status alone, and their response has no `base_model`.
- `POST /v1/lease/input-tokens` accepts the text chat-completion payload. On a llama-server
  router, it renders with the model's installed chat template and tokenizes the full prompt
  using the completion path's special-token settings. Rendering and tokenization run with
  router autoload disabled and without inference. On a Splash node, the count is Splash's own
  native token count for the requested alias, and it does not load a model or run inference.
  Either way it returns `host_id`, `model` and integer `input_tokens`, and takes no generation
  slot.
- The gateway returns `409 model_not_resident` for a model that is unloaded, loading, failed
  or sleeping on a router, or for a model that is not the resident Splash model. A profile and its
  base count as different models. It returns
  `400 model_not_available` for a model the leased node does not enable.
- A lease that ends before the upstream count returns `409 lease_ended`, and the count is not
  sent.

Missing or invalid lease tokens return 403. A lease that expires during a request returns
409 and stops further backend calls. The responses omit upstream paths, raw metadata and
credentials.

### Wrapper

`llm-home-lab-run` is the agent entry point.

```bash
uv run llm-home-lab-run --node gpu-box -- uv run pytest tests/test_live_model.py
uv run llm-home-lab-run --model google/gemma-4-e4b -- python check.py
```

Flags: `--base-url` / `ORCHESTRATOR_BASE_URL`, `--api-key` / `ORCHESTRATOR_API_KEY` /
`~/.config/llm-home-lab/llm-home-lab-run.key`,
`--holder` / `LLM_HOME_LAB_HOLDER` (default `pid-<pid>`), `--node`, `--model`,
`--ceiling-seconds`, `--heartbeat-seconds` (default 60), `--wait SECONDS` (default 0) and
`--allow-empty-routing` (needs `--node`; for node updates, never for agents), `--vacate`
(needs `--node`, takes no `--model` and no `--allow-empty-routing`) and `--switch-timeout-s`
(default 1200). With `--vacate` the wrapper waits until the engine has stopped, printing
`llm-home-lab-run: waiting for <host> to stop its engine (state=...)`, before it starts the
command; a node in state `error`, or no stop within `--switch-timeout-s`, exits 2 and releases
the lease. With `--wait`, a
refusal whose `error.waitable` is true is retried every 5 seconds until the lease is granted or
the deadline passes, and one line is printed when the reason or a node's status or holder
changes. The command follows `--`.

On reserve, stderr prints
`llm-home-lab-run: reserved <host> holder=<holder> until <expires_at> ceiling <hard_expires_at>`.
On release, stderr prints `llm-home-lab-run: released <host>`. When the gateway reports the node
release as skipped or failed, it prints
`llm-home-lab-run: lease released, node release <outcome> on <host>: <detail>` instead, because
the node may still be reserved until its holder TTL. Stdout is the command's own.

The wrapper sends its key only on its own lease requests and adds no key to the child
environment. A child without `ORCHESTRATOR_API_KEY` finds its own key, such as `llm-ask` in
`~/.config/llm-home-lab/llm-ask.key`
([where a client finds its key](../security-baseline.md#where-a-client-finds-its-key)).

The child environment is the parent environment plus:

| Variable | Value |
| --- | --- |
| `ORCHESTRATOR_BASE_URL` | `{origin}/lease/{token}/v1` |
| `OPENAI_BASE_URL` | the same leased base |
| `LLM_HOME_LAB_NODE_LEASE` | lease token |
| `LLM_HOME_LAB_LEASE_HEADER` | `X-LLM-Node-Lease` |
| `LLM_HOME_LAB_NODE_ID` | reserved `host_id` |

The child uses `ORCHESTRATOR_BASE_URL` or `OPENAI_BASE_URL` as its base and does not append
another `/v1`. A client that posts to `{base}/chat/completions` and reads `{base}/capacity`
lands on the reserved node without sending `X-LLM-Node-Lease`. A client that does send that
header to the normal origin still pins. The wrapper does not intercept the child's sockets.
`--base-url` accepts the orchestrator origin or a base that already ends in `/v1`.

From another repository, without a global install:

```bash
uv run --project "$LLM_HOME_LAB_REPO" -- llm-home-lab-run --node "$NODE" -- <command>
```

`LLM_HOME_LAB_REPO` is the llm-home-lab checkout. The wrapper reads `ORCHESTRATOR_BASE_URL`
and `ORCHESTRATOR_API_KEY` from the environment it inherits, and without that key its own key
file. Do not install it with `uv tool` or `pipx`.

Exit codes:

| Code | Meaning |
| --- | --- |
| command's own code | the command ran to completion, including failure |
| 2 | reservation refused (also when the `--wait` deadline passes), missing command, or argparse usage. The command did not start. Stderr starts with `llm-home-lab-run: refused:` for a refusal. |
| 3 | orchestrator unreachable, or another error that is not a refusal, before the command starts |
| 4 | the lease ended or was rejected while the command was running. The command is terminated, then the lease is released. |
| 130 | Ctrl-C before the command started: between wait attempts nothing is reserved; during a reservation request a granted lease frees the node when it expires; during a switch the lease is released |
| 127 | the command could not be started. The lease is still released. |

Release runs on success, failure, a lost lease, and interrupt. A command interrupted with
SIGINT is signalled, and the wrapper returns the child's code (130 when the child exits on
that signal).

### TUI

The Nodes status cell:

| Situation | Plain text | Colour |
| --- | --- | --- |
| online, no lease | `online <in_flight>/<capacity>` | status word bold green, as before |
| reserved, online | `reserved <holder> until <hard ceiling> <in_flight>/<capacity>` | `reserved` is `#c000ff` |
| expiring, online | `expiring <holder> until <hard ceiling> ...` | `expiring` is `#ff8800` |
| offline, no lease | `offline <in_flight>/<capacity>` | bold red, as before |
| reserved and offline | `offline reserved <holder> until <hard ceiling> ...` | `offline` stays red and `reserved` stays `#c000ff` |

`until` is the hard ceiling, the latest the hold can last. `expiring` means the short lease or
the ceiling has 60 seconds or less left, which is what a missed heartbeat looks like before the
node returns to routing.

A colour export of all five states is in
[node-lease-states.svg](assets/node-lease-states.svg).

### Configuration

| Variable | Default | Meaning |
| --- | --- | --- |
| `ORCHESTRATOR_LEASE_TTL_S` | `180` | short lease, renewed by heartbeat |
| `ORCHESTRATOR_LEASE_CEILING_S` | `10800` | hard ceiling when the reservation omits `ceiling_s` |
| `ORCHESTRATOR_LEASE_MAX_CEILING_S` | `10800` | longest `ceiling_s` a reservation may request. Must be >= the default ceiling. |
| `ORCHESTRATOR_LEASE_MIN_ACTIVE_NODES` | `1` | healthy unleased nodes that must remain in ordinary routing. A lease with `allow_empty_routing` skips it; a `vacate` lease does not |

## Acceptance scenarios (BDD)

See `docs/specs/features/20261025-node-test-lease.feature`.

## Related

- ADR: [0013-node-test-lease](../adr/0013-node-test-lease.md)
- ADR: [0030-lend-a-client-node-with-its-engine-stopped](../adr/0030-lend-a-client-node-with-its-engine-stopped.md)
- ADR: [0036-gateway-clients-read-their-own-key-file](../adr/0036-gateway-clients-read-their-own-key-file.md)
- Spec: [TUI operator dashboard](20260719-tui-operator-dashboard.md)
- Issue: https://github.com/koradon/llm-home-lab/issues/82
- Lease runtime attestation: [Issue 100](https://github.com/koradon/llm-home-lab/issues/100)
- Acceptance: `docs/specs/features/20261025-node-test-lease.feature`

## Open Questions

- None. Tests talk to the orchestrator, not to the node.
