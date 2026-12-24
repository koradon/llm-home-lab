# Gateway clients read their own key file

## Status

accepted

## Context

`llm-ask`, `llm-home-lab-run` and the fleet view MCP server read their API key only from
`ORCHESTRATOR_API_KEY`. With authentication on, a client without that variable gets `401`.
Agent sessions and MCP hosts start these tools in environments the user's shell profile does
not set up, and passing `--api-key` leaves the key in the process list. One shared variable also
gives every tool the same key: `llm-home-lab-run -- llm-ask` sends the same key for the lease and
for the chat, so the audit log cannot tell them apart and the key cannot be rotated for one tool
alone.

## Decision

We will let each client find its key in this order:

1. `ORCHESTRATOR_API_KEY`, when it is set and not empty; for `llm-home-lab-run`, `--api-key`
   comes first;
2. the client's own key file, `~/.config/llm-home-lab/<client id>.key`, with surrounding
   whitespace removed;
3. no key, for a gateway with authentication off.

The client ids are `llm-ask`, `llm-home-lab-run` and `llm-home-lab-mcp`, the same names the
keys file gives these clients. The terminal dashboard follows the same order with the id `tui`,
but needs a key and stops without one. A key file that exists but cannot be read stops the client with
an error naming the file, never the key. `llm-home-lab-run` keeps its key to itself: the
wrapped command finds its own.

We chose a file named after each client over one variable set in a shell profile, which every
tool would share and which apps started outside a login shell never read. We chose a fixed path
over a second variable naming the file, which agent sessions would lack in the same way.
Other programs that call the gateway, such as content services, can follow the same layout
with a file of their own.

## Consequences

- Good, because a tool works in any session of the user who owns the file, with nothing on its
  command line or in its configuration.
- Good, because each tool sends its own key, so the audit log names it and its key rotates alone.
- Bad, because the key sits in a plain file; it must stay readable by its owner only
  (`chmod 600`), as the keys file must.
- Bad, because a variable set for one tool still reaches every tool started from that shell,
  including the command `llm-home-lab-run` wraps.

## Related

- ADR: [0031 Chat and operator roles for API keys](0031-chat-and-operator-roles-for-api-keys.md)
- Doc: [security-baseline](../security-baseline.md#where-a-client-finds-its-key)
- Spec: [node test lease](../specs/20261025-node-test-lease.md)
- Spec: [fleet view MCP](../specs/20261203-fleet-view-mcp.md)
