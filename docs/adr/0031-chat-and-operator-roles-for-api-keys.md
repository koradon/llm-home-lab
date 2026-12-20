# Chat and operator roles for API keys

## Status

accepted

## Context

Authorization was path-prefix only and method-agnostic. A client that both calls models and
reserves nodes needs a prefix such as `/v1/`, which also covers node registration, node removal
and lease force-release. There was no way to give such a client its model routes without the
fleet-changing ones, and existing key files had to keep working unchanged.

## Decision

We will let a key file entry name an optional `role`, checked after `allowed_path_prefixes`:

- `chat` allows exactly the (method, path) pairs in `CHAT_ROUTES` (`security/roles.py`): chat
  completions, capacity, the read-only fleet views, a client's own node lease and the lease
  runtime routes.
- `operator` allows every route.
- No `role` keeps prefix-only authorization, so old key files keep today's meaning.
- An unknown role fails loading the key file rather than being ignored.
- A role refusal is `403` with `error.code` and audit `reason` `role_not_allowed`.

We chose two named roles over a list of allowed methods per prefix: an operator writes one word
per client instead of re-deriving the route table, and the chat route list lives in code next to
the tests that use it. We match exact paths rather than prefixes so a new route stays
operator-only until someone decides a chat client needs it.

## Consequences

- Good, because a key used for chat and node leases can no longer change the fleet once marked
  `chat`, and nothing changes for entries without a role.
- Good, because the audit log tells a role refusal apart from a prefix refusal.
- Bad, because a contributor adding a route a chat client needs must also add it to
  `CHAT_ROUTES`; until then chat keys get `403` on it.
- Bad, because the role does not read request bodies: a chat key can still reserve a node with
  `vacate` or `allow_empty_routing` ([ADR 0028](0028-per-lease-opt-in-to-empty-routing.md),
  [ADR 0030](0030-lend-a-client-node-with-its-engine-stopped.md)).

## Related

- Spec: [security-and-governance-baseline](../specs/20260717-security-and-governance-baseline.md)
- Doc: [security-baseline](../security-baseline.md)
