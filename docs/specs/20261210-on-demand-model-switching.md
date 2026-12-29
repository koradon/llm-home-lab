# On-demand model switching

## Status

accepted

## Summary

A chat completion can name a model ID or alias from a client-backed node's catalog. The gateway
can load the model on a free node when ordinary routing has no loaded match.

## Requirements

- Enable automatic switching for client-backed nodes. Keep loaded-model routing and pinned
  test requests on their existing paths.
- Select a ready, unleased node with matching, present weights on a managed engine. The
  node must have no gateway requests or reported external work and no other holder.
- Switch a node that runs another model of the same engine directly to the requested model, under
  the same conditions as any other switch. A chat for one Splash model does not wait until a node
  running another Splash model has gone back to its default. A node that already runs the
  requested model on a process-per-model engine such as Splash is not switched.
- Submit one switch for concurrent requests for the same model. Wait for the client's ready
  status for the requested engine and model before dispatching queued requests.
- Check plain-string chat compatibility with a minimal completion when first switching to a
  model on a node. Skip a model on that node when the check rejects the request with a
  validation error. Reconsider it when the catalog revision changes.
- Hold cold requests in the gateway's dispatch queue for up to the advertised drain timeout
  plus load timeout. Use the warm load timeout for a hot catalog entry and the cold warmup
  timeout otherwise. Use the longest applicable budget when multiple nodes match. Return HTTP
  503 with `error.code = "model_loading"` and `Retry-After` on expiry. This applies before
  headers are sent for both streaming and non-streaming requests.
- Track the minimum dwell following a successful model change. Return to the client policy's
  default model once both dwell and idle have elapsed and no queued or in-flight work uses
  the automatic model. The lab's default is `gemma-4-e4b`. When another cold model needs the
  same node, the gateway can reuse its holder after dwell if the current model has no work.
- Preserve a configurable minimum of ready, unleased client nodes serving their configured
  defaults in ordinary routing before automatically moving another node away from its default.
- When every slot on every node already serving a model is busy, and requests for that model
  are waiting, switch another ready, unleased client node with matching weights and no work
  onto the model. Repeat until the configured maximum number of nodes for that model is
  reached. An unset maximum means every eligible node. The default-model floor still wins.
- Switch another node only when more requests are waiting than the slots already committed to
  the model, so one waiting request never pulls a second node while a switch is in progress.
  Committed free slots are unused slots on nodes serving the model plus the slot count of
  nodes already switching to it. Do not scale out while any node serving the model has a free
  slot. A model with several slots stays on the nodes already serving it until those slots
  are full.
- Do not move a node off a model it is already serving in order to scale out a different
  model. Each additional node follows the same dwell, idle return, plain-string check, and
  lease rules as the first switch.
- Dispatch a queued request to whichever matching node becomes ready first.
- When deciding whether to switch a node, do not count an offline static node whose model list
  the gateway cannot read, such as a closed LM Studio registered without `allowed_models`. Wait
  for that node only when no client node can switch to the model. A static node that is online,
  or whose `allowed_models` or last read model list includes the model, still counts as serving
  it.
- After a lost reply to a switch, renewal or release (the request may have reached the node),
  read the node status and holder over the node's current route before deciding anything.
  Never send the switch or release again while delivery is uncertain. A holder that is the
  gateway's own continues the switch when the node is also ready on, or switching to, the
  target model; a renewal counts only if the holder's expiry moved. A renewal not shown to land
  stays due, and a new one goes out only after the next status read succeeds. A chained switch
  the node did not take releases the gateway's holder. Any other holder, or none, ends the
  operation without a release, so the gateway never releases a reservation that is someone
  else's. A switch cancelled while the node may have accepted it reads the status and releases
  only a holder that is the gateway's. An unreadable status leaves the holder to its node-side
  TTL. A lost release reply is settled by the status:
  one further release is sent only when the holder is still the gateway's, once. A failed or
  skipped release is logged and the holder TTL is the last recovery; automatic switching and
  scale-out stay as they are.

## Gateway settings

| Environment variable | Default | Meaning |
| --- | --- | --- |
| `ORCHESTRATOR_MIN_MODEL_DWELL_S` | `30` | Minimum time before changing a model again |
| `ORCHESTRATOR_MODEL_IDLE_TIMEOUT_S` | `60` | Inactivity before releasing the automatic holder |
| `ORCHESTRATOR_MIN_DEFAULT_MODEL_NODES` | `0` | Ready client nodes to keep on their configured default model |
| `ORCHESTRATOR_MAX_NODES_PER_MODEL` | unset | Maximum nodes switched onto one model. Unset means every eligible node |

`ORCHESTRATOR_MIN_CURATION_NODES` is the deprecated name of `ORCHESTRATOR_MIN_DEFAULT_MODEL_NODES`. It still works and logs a deprecation warning at startup. When both are set, the new name wins.

## Acceptance scenarios

See [on-demand switching scenarios](features/20261210-on-demand-model-switching.feature).

## Related

- [ADR 0022](../adr/0022-on-demand-client-model-switching.md)
- [Scale-out tracking issue](https://github.com/koradon/llm-home-lab/issues/124)
- [Node test lease](20261025-node-test-lease.md)
- [Client discovery and async lease switch](20261209-client-discovery-announce-and-async-lease-switch.md)
