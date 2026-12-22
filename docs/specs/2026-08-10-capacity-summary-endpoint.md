# Capacity Summary Endpoint

## Status

accepted

## Summary

A new `GET /v1/capacity` endpoint that returns a single number: the total request concurrency
currently available across every *online* registered host. It exists so that external consumers
— today, `facts-service`'s Procrastinate curation worker — can size their own concurrency to
match this orchestrator's actual live capacity instead of a value a human computed and hardcoded
once.

## User stories

- As the operator of `facts-service`'s curation worker, I want the worker to size its own
  concurrency from live orchestrator capacity, so that I no longer manually compute and set
  `CURATION_WORKER_CONCURRENCY` every time a host is added, removed, or goes offline.
- As an operator of this orchestrator, I want "online capacity" to mean the same thing everywhere
  it's reported, so that `/v1/capacity` and `/v1/nodes` can never disagree about which hosts
  count.

## Requirements

- New route `GET /v1/capacity` in `src/llm_home_lab/api/routers/observability.py`, alongside
  the existing `/v1/nodes` route; both read `src/llm_home_lab/api/node_listing.py`.
- No request body. For the optional model filter, see [per-model limits](../adr/0015-per-model-node-limits.md).
- Response body: `{"total_max_concurrent_requests": <int>}`.
- Without a model filter, the total is computed as the sum of `host.capacity.max_concurrent_requests` over every host in
  `registry.hosts()` for which `node_status(..., host.host_id, at) == "online"`, evaluated at a single
  `at = datetime.now(UTC)` timestamp for the whole request (the same pattern `GET /v1/nodes`
  already uses).
- This reuses the existing `node_status` helper directly — it must not re-implement or
  approximate the online/offline/unknown determination. See
  [ADR-0008](../adr/0008-dedicated-capacity-summary-endpoint.md) for why a shared helper (not
  parallel logic) is required.
- Hosts with `status` `"offline"` or `"unknown"` contribute nothing to the total, regardless of
  their registered `max_concurrent_requests`.
- No new authentication/authorization requirements beyond whatever already applies to
  `GET /v1/nodes` — this endpoint exposes strictly less information (an aggregate, not per-host
  detail).

## Behavior

**Zero online hosts is not an error.** If the registry is empty, or every registered host is
`"offline"`/`"unknown"`, the endpoint returns `HTTP 200` with
`{"total_max_concurrent_requests": 0}` — an empty sum, not a 4xx/5xx. A consumer autoscaling on
this value should treat `0` as "no capacity available right now," not as a signal to retry
differently.

**A host with `max_concurrent_requests=0` contributes exactly `0`** to the sum whether it is
online or not — there is nothing special-cased about a zero-capacity host; it is included in the
"online" filter like any other host and simply adds nothing.

**The unfiltered request is read-only and has no side effects.** `GET /v1/capacity` without a model filter does not probe hosts itself; it
reads whatever health state the background poller ([ADR-0006](../adr/0006-background-health-poller.md))
has already recorded, exactly as `GET /v1/nodes` does. It performs no I/O beyond reading
in-memory/registry state.

**Consistency with `/v1/nodes`.** For an unfiltered request at the same instant, summing `max_concurrent_requests` over
the hosts `GET /v1/nodes` reports with `"status": "online"` must equal
`total_max_concurrent_requests` from `GET /v1/capacity` — both derive from the same
`node_status` calls.

**A model-filtered request counts the caller's own live lease.** A model-filtered
`GET /v1/capacity?model=<name>` excludes any host held by a lease ([per-model
limits](../adr/0015-per-model-node-limits.md), [node test lease](../adr/0013-node-test-lease.md))
— except the one lease the caller itself presents. The caller names its lease the same way
`POST /v1/chat/completions` does: the `X-LLM-Node-Lease` header, or the `/lease/{token}` path
prefix `leases/path.py` rewrites for it (`rewrite_lease_path`). When that lease is live, the host
it names is included in the sum — using `effective_max_concurrent_requests` for the model, like
any other counted host — if it is online and the model is healthy on it; a host leased by anyone
else still contributes nothing. A token that is unknown, expired, or released is not an error
here: the request gets the same 200 unleased count it would get with no lease token. The caller's
lease is re-checked after the model inventory lookup, so a lease that expires or is taken over
while that lookup runs does not keep counting. This exists because a caller can hold the only host serving a
model — the common case for a routed pilot checking its own leased specialist — and without this,
`/v1/capacity?model=` would report `0` for a model it can serve right now.

## Acceptance scenarios (BDD)

Keep scenarios in a sibling Gherkin file:
`docs/specs/features/2026-08-10-capacity-summary-endpoint.feature`.

## Related

- ADR: [0008-dedicated-capacity-summary-endpoint](../adr/0008-dedicated-capacity-summary-endpoint.md)
  — why a dedicated endpoint was chosen over client-side aggregation of `/v1/nodes`
- Spec: [20260717-multi-node-registry-and-scheduler](20260717-multi-node-registry-and-scheduler.md)
  — `GET /v1/nodes`, host registry, `node_status`
- Spec: [20260717-failover-and-health-policy](20260717-failover-and-health-policy.md) — the
  online/offline/unknown health model `node_status` reports
- ADR: [0013-node-test-lease](../adr/0013-node-test-lease.md) — node leasing, `X-LLM-Node-Lease`,
  `lease_book.is_held`
- Module: `src/llm_home_lab/leases/path.py` (`rewrite_lease_path`) — the `/lease/{token}` path
  prefix a caller may use instead of the header
- Consumer (cross-repo, not in this repository): `facts-service`'s Procrastinate curation worker,
  tracked at `tripper/facts-service/.plan/issues/20260810-curation-worker-autoscale-concurrency.md`
- Issue: `.plan/milestones/m4-production-hardening-and-multi-node-operations/issues/20260810-add-capacity-summary-endpoint.md`
- Acceptance: `docs/specs/features/2026-08-10-capacity-summary-endpoint.feature`

## Open Questions

- Whether a future consumer needs a breakdown by backend type or per-host capacity alongside the
  total — out of scope for now; `GET /v1/nodes` already covers per-host detail if a consumer needs
  it.
- Whether `/v1/capacity` should be cached like `/v1/nodes`' external-load probe — not needed here
  since this endpoint does no I/O of its own; deferred if that changes.
