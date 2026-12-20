# Use per-node credentials

## Status

proposed

## Context and Problem Statement

The gateway and client-managed nodes currently share one bearer credential across the two
directions of their integration. Operators need to manage each node's credentials independently
and give announcing a node its own authorization scope.

## Considered Options

- Keep the shared credential. This keeps provisioning simple but does not support independent
  rotation or distinct authorization scopes.
- Issue one credential per `node_id` for both directions. This supports independent rotation
  between nodes but still couples announce and node operations.
- Issue separate credentials for node operations and announce, both scoped to the same `node_id`.
  This supports independent rotation by node and purpose.

## Decision Outcome

Propose the third option. Each pair authorizes one node in two distinct directions. Node identity
is independent of route selection: LAN and Tailscale may reach the same node, but neither an address
nor an announce provisions its identity. Credential scoping does not replace transport protection.
Keep the existing `409` (`node_not_client_discovered`) for a valid announce targeting a static
registration, so `202` always means a client-discovered entry was created or refreshed.

### Consequences

- The gateway and each client-managed node require coordinated configuration and cutover. Nodes that
  have not migrated cannot keep using the shared token under the new contract.
- Both the gateway and the node need authenticated, encrypted transport before sending a bearer
  credential to a remote peer. Plain HTTP on LAN is not sufficient. To keep LAN eligible, operators
  must provision and maintain HTTPS with peer verification or another authenticated, encrypted
  transport; otherwise that path cannot carry credentialed traffic.
- The OpenAI-compatible API and static backends keep their existing authentication behavior.
- Gateway and node-client implementation are separate changes after this decision is accepted.
  This ADR does not change the running system.

## Related

- Proposed contract: [Per-node credentials](../specs/20261220-per-node-credentials.md)
- Existing discovery decision: [ADR 0020](0020-client-discovery-announce-and-async-lease-switch.md)
