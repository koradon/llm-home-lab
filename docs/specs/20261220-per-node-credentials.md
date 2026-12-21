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
  Before sending the node token on any connection, the gateway must verify that the transport
  peer's identity matches the identity provisioned for the intended `node_id`. A saved or announced
  address is a route candidate, not proof of identity. Use the same node token across eligible LAN
  and Tailscale routes for that node.

## Behavior

Keep `Authorization: Bearer` in both directions and keep the announce request and success response
payloads unchanged. An accepted announce returns `202 Accepted` and creates or refreshes a
client-discovered entry. A well-formed announce with missing, invalid, wrong-purpose, or wrong-node
credentials returns `403` (`invalid_bearer`). Gateway API keys are not announce credentials and
receive the same `403`, regardless of their role or path scope. With a valid announce credential,
announcing a `node_id` registered as static returns `409` (`node_not_client_discovered`), as it does
today. Neither refusal changes the registry or triggers an outbound probe.

When gateway auth is disabled and the gateway has any node token or announce credential configured,
it refuses to start on a non-loopback address and still requires a valid announce credential for
`POST /v1/nodes/announce` on loopback.

If the gateway cannot verify the intended peer or establish the required transport protection on a
route, it treats that route as unavailable and sends no node token on it. It uses the next eligible
route, if any, applying the existing LAN-first preference only among eligible routes. An ineligible
explicit LAN address does not rule out an eligible saved `base_url` on the same LAN host. The
gateway never derives a replacement URL. A `401` or `403` from an already verified node does not
by itself trigger a route switch or a retry with a different credential. Credential values never
appear in registry records, announce payloads, logs, or diagnostics.

Before cutover, provision a credential pair and the expected transport peer identity for each
enrolled `node_id` at the gateway. Configure each node with that exact ID, its inbound node token,
and its outbound announce credential. Verify that the gateway accepts the node's announce and that
the node accepts a gateway request over each configured protected route before admitting the node
to routing. Coordinate the gateway and client cutover; keep unverified nodes out of routing. The
new contract has no fallback to the legacy shared token. Rotating or revoking a credential affects
only its node and its purpose.

## Acceptance scenarios

See [per-node credential scenarios](features/20261220-per-node-credentials.feature) for acceptance
criteria for the future gateway and node-client implementations.

## Related

- Decision: [Per-node credentials](../adr/0033-per-node-credentials.md)
- Current contract: [Client discovery, node announce, and async lease switch](20261209-client-discovery-announce-and-async-lease-switch.md)
- Routing: [Route decision](20260717-multi-node-registry-and-scheduler.md#route-decision)

## Open Questions

- The gateway and node implementations must agree on configuration names and secret references,
  the transport setup for each deployment, and the coordinated cutover procedure before rollout.
