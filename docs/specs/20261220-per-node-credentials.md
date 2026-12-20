# Per-node credentials

## Status

draft

## Summary

Define the credential contract between the gateway and each node managed by `llm-home-lab-client`.
This proposal changes neither the OpenAI-compatible API nor credentials for static backends.

## User stories

- As an operator, I want to provision, rotate, or revoke one node's credentials without changing
  another node's configuration.

## Requirements

Each provisioned `node_id` has two distinct bearer credentials, neither reused for any other node or purpose:

| Credential | Sender → verifier | Scope |
| --- | --- | --- |
| Node token | Gateway → node | Authenticated operations on that node, including probes, inference, and lease control |
| Announce credential | Node → gateway | `POST /v1/nodes/announce` for that node only |

- The gateway selects the node token by the intended `node_id`, not by URL, route kind, or a request
  header. The node accepts only the node token provisioned for its own configured `node_id`.
- The gateway validates the announce credential against the payload's `node_id` before changing the
  registry or probing an address. A valid announce can create or refresh a client-discovered entry;
  it does not provision credentials or change an operator-managed static entry.
- Require authenticated, encrypted transport before sending a bearer credential to a remote peer.
  Use the same node token across eligible LAN and Tailscale routes for that node. The existing
  route preference applies only among eligible routes.

## Behavior

Keep `Authorization: Bearer` in both directions. Keep the announce payload and the `202` success
response unchanged. A well-formed announce with missing, invalid, wrong-purpose, or wrong-node
credentials returns `403` (`invalid_bearer`), with no registry change or outbound probe. A node
refusing authentication is distinct from an unreachable node: an auth refusal alone does not
trigger a route switch or retry with another credential. Credential values never appear in
registry records, announce payloads, logs, or diagnostics.

Before cutover, provision a credential pair at the gateway for each enrolled `node_id`. Configure
each node with that exact ID, its inbound node token, and its outbound announce credential. Verify
that the gateway accepts the node's announce and that the node accepts a gateway request over each
configured protected route before admitting the node to routing. Coordinate the gateway and client
cutover; keep unverified nodes out of routing. The new contract has no fallback to the legacy
shared token. Rotating or revoking a credential affects only its node and its purpose.

## Acceptance scenarios

Implementation must cover a successful announce and node request for each of two distinct node IDs,
refusal across node IDs and credential purposes, unchanged registry on a refused announce, and
independent rotation. It must also show that a route change retains the correct node token and that
an unverified node does not use a shared-token fallback.

## Related

- Decision: [Per-node credentials](../adr/0033-per-node-credentials.md)
- Current contract: [Client discovery, node announce, and async lease switch](20261209-client-discovery-announce-and-async-lease-switch.md)
- Routing: [Route decision](20260717-multi-node-registry-and-scheduler.md#route-decision)

## Open Questions

- The gateway and node implementations must agree on configuration names and secret references,
  the transport setup for each deployment, and the coordinated cutover procedure before rollout.
