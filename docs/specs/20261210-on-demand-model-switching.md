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

## Gateway settings

| Environment variable | Default | Meaning |
| --- | --- | --- |
| `ORCHESTRATOR_MIN_MODEL_DWELL_S` | `30` | Minimum time before changing a model again |
| `ORCHESTRATOR_MODEL_IDLE_TIMEOUT_S` | `60` | Inactivity before releasing the automatic holder |
| `ORCHESTRATOR_MIN_CURATION_NODES` | `0` | Ready client nodes to keep on their configured defaults |

## Acceptance scenarios

See [on-demand switching scenarios](features/20261210-on-demand-model-switching.feature).

## Related

- [Switch client-backed models on demand](../adr/0021-on-demand-client-model-switching.md)
- [Node test lease](20261025-node-test-lease.md)
- [Client discovery and async lease switch](20261209-client-discovery-announce-and-async-lease-switch.md)
