# Test the node client adapter against a copy of the client's contract

## Status

accepted

## Context

`llm-home-lab-client` owns the node contract: its `contract/openapi-v1.json` is the source of
truth, and its `tests/fixtures/node_*.json` are golden examples of each node operation that the
client checks against that contract. The gateway reads the node's answers by hand in
`backends/client.py` (`parse_capabilities`, `parse_status`, the error reader and the switch,
vacate and release calls) and keeps its own node states in `NodeState`. Nothing in the gateway's
tests used the client's fixtures or contract, so a renamed or added field, a new node state or a
new node operation could reach the gateway without a failing test.

## Decision

We will treat the parsing in `backends/client.py` as the gateway's anti-corruption layer for the
node contract and test it against a copy of the client's files:

- `tests/fixtures/node_client/` holds the client's `tests/fixtures/node_*.json` and
  `contract/openapi-v1.json` byte for byte. Its `source.json` names the client repository, the
  commit the copy was taken from and each file's SHA-256, keyed by the file's path in the
  client repository.
- `tests/test_node_client_contract.py` serves each fixture to `NodeClientBackend` at its
  operation and status and compares what the gateway reads, and the request it sends, with the
  fixture. It compares the gateway's snapshot types, node states and node operations with the
  contract's schemas and paths, and each copied file with its recorded checksum.
- `just client-contract-check` lists the files where the copy and the client's main branch
  differ and exits 1 on any difference. `just client-contract-update` takes a new copy and
  records its commit. Both take `--source` (a repository URL or a local checkout) and `--ref`;
  `update` records the source it was given, so a copy to commit comes from the repository URL.

Nobody edits the copy by hand: a change to the contract arrives through
`just client-contract-update`, and the gateway tests that then fail show what the gateway must
change.

## Consequences

- A changed fixture or contract field fails a gateway test, so contract changes are seen at the
  gateway before a node on the new contract answers it.
- The copy can fall behind the client. The drift check is run by hand, not in CI, so a client
  change shows up at the gateway only when someone runs it or updates the copy.
- The client's `announce` and other non-node fixtures are not copied; the gateway's announce
  route keeps its own tests.
