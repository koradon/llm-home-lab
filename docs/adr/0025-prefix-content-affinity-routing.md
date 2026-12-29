# Prefix-content affinity routing

## Status

accepted

## Context and Problem Statement

A model such as Qwen4 can be served by several nodes. Each node keeps its prompt-prefix (KV) cache locally; nodes do not share it. A node that has not seen a prefix prefills it again. Measurements published for other gateways show the cost: round-robin over replicas gave a first-token latency p50 of 847 ms against 229 ms with prefix-aware routing (llm-router), and 4.4 s against 92 ms at 16K tokens (loxilb-inference-gateway).

Session stickiness (`X-Session-Id`, persisted) covers long conversations. It does nothing for the facts service: it sends thousands of short, sessionless curation, translation and judging calls that repeat one system prompt per language. The gateway scored each call from scratch and spread them over the nodes, so every node paid the system-prompt prefill.

## Considered Options

- **Option A — Hash model + system prompt and prefer the node that served it last, within a score slack (chosen).** Needs no client change.
- **Option B — Pin the model, or the caller, to one node.** Rejected: it gives up the other nodes' capacity and breaks when that node is unhealthy or switches models.
- **Option C — Hard hash routing (consistent hashing) with no load check.** Rejected: one popular prompt would saturate one node while others idle.
- **Option D — Ask the facts service to send a session header.** Rejected as the only fix: its calls are independent, so a session id would pin unrelated work to one node by accident, and it would not help other sessionless callers.

## Decision Outcome

Chosen option: **Option A**. The affinity key is SHA-256 of the model's canonical ID and the prompt's opening: the whole `system` message text and, when that is under 2,000 characters, as much of the first `user` message as fills the rest. Openings shorter than 200 characters get no affinity, as there is little prefix worth keeping warm. The language is part of the prompt text, so it needs no separate key.

The warm node wins when it is still a candidate and its score is within a slack (default 0.125 policy-score units, one slot of eight) of the best node. Otherwise the best node wins and the key moves to it, because that node holds the warm prefix after the request. A request with a session identity uses session stickiness only. Pins are in memory and capped (1024, least recently used evicted); a lost pin costs one cold prefill. Both the feature and the slack are configurable.

A node's cache belongs to one model, not to a session or a prompt alone. The canonical ID is the model's catalog ID, so an alias and the full ID share a pin, while a base model and a variant of it, such as one with an adapter, never do. Session stickiness follows the same rule: a session is bound to a node per model. Before, it had one binding for all its models, so its second model ran without a binding of its own and its cache was spread over the nodes.

The per-model bindings live in a table of their own beside the old one, which keeps its shape. Adding the model to the old table's key would have been one table fewer, but an earlier gateway writes to that table with one row per session and would fail after a rollback.

### Consequences

- Good, because repeated curation calls land on the node that already holds the system-prompt prefix, with no client change.
- Good, because an overloaded or unavailable warm node does not hold requests back: the slack and the candidate check bound the cost.
- Good, because a session that alternates between two models finds a warm cache for each.
- Bad, because it only helps prompts that repeat exactly; a prompt that embeds changing data before the shared part gets no benefit.
- Bad, because the pin is lost on gateway restart, and a model switch that clears a node's cache is not noticed until the node leaves the candidates.
- Bad, because a short text after a short system prompt puts the part that differs into the key, so such calls are not kept together; little is lost, as they share under 2,000 characters.
- Neutral, because the slack is in policy-score units, so it must be reset if the policy stops scoring by slot use; the effect is measured through the cached prompt token metrics.

### Amendment, 2026-12-29

The first version used the system prompt alone as the key and a slack of 250, meant as milliseconds. Two things were wrong:

- The gateway has no latency measurement and scores a node by the share of its slots in use, from 0 to 1. Scores never differ by more than 1, so a slack of 250 never released a prompt: it stayed on its node until every slot was taken while other nodes idled. That is Option C, which this ADR rejects.
- A judge call has a system prompt of about 100 tokens and a source text of thousands in the user message. With the system prompt as the key, all judge calls shared one pin, although only calls about the same source share a cache worth keeping.

## Related

- Spec: [../specs/20260717-policy-routing-engine.md](../specs/20260717-policy-routing-engine.md)
- [ADR-0022](0022-on-demand-client-model-switching.md) (a model switch clears a node's RAM cache)
