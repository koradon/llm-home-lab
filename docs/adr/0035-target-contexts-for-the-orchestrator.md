# Target contexts for the orchestrator, and the chat request model outside the API layer

## Status

accepted

## Context and Problem Statement

Most of the orchestrator's rules live in one place: `create_app()` in `api/app.py` is a single
closure of about 3400 lines with 30 parameters and about 140 nested functions. It keeps fleet
state in closure dictionaries and mixes the rules of several areas, from model switching to
lease handling to chat dispatch. Those rules can only be tested through HTTP.

The dependencies also point the wrong way. The chat request model (`ChatCompletionRequest`,
`Message` and the message and tool types beside them) lived in `api/models.py`, so the backend
adapters, the routing engine and context assembly all imported the HTTP layer.

The code is to be moved, step by step and without changing behaviour, towards a structure where
each area owns its rules. That needs an agreed list of areas, a shared vocabulary, and a first
step that breaks the dependency on the HTTP layer.

## Considered Options

- **One package per context, moved in small behaviour-preserving steps (chosen).**
- **A top-level `domain/`, `application/` and `infrastructure/` split.** Rejected: it groups code
  by technical layer, so every change to one area still touches three trees, and it is a large
  move to do at once.
- **Leave the structure as it is and only split `app.py` into smaller files.** Rejected: the
  shared closure state stays, so the rules still cannot be tested without HTTP.

## Decision Outcome

Chosen option: one package per context, reached in small steps.

The target contexts:

| Context | Owns |
| --- | --- |
| Fleet | Nodes, their slots and routes, registration and announce |
| Model Placement | Which model runs where: automatic switch, scale-out, router model states, memory budget |
| Chat Dispatch | Admitting a chat, choosing a node, sending it, and sending a lost chat once more |
| Routing | Scoring candidate nodes, sticky sessions and prefix affinity |
| Leasing | Leases, holders and vacate |
| Health | Node and model health, and the health poller |
| Observability | Metrics, activity, alerts and completion logs |
| Access | API keys, their roles, and node tokens |

The words these contexts use are defined in [`CONTEXT.md`](../../CONTEXT.md).

Design stays pragmatic: use cases, value objects and an aggregate only where a step needs one.
No dependency-injection container, no CQRS, no event sourcing.

Every step keeps behaviour unchanged unless it says otherwise: the existing test suite, which
drives the gateway through `create_app`, passes with no change other than import paths.

The first step moves the chat request model to a new `llm_home_lab.chat` package, because the
backend adapters, the routing engine and context assembly all read it. Only `llm_home_lab.api`
itself and the entry point `llm_home_lab.main` may import from `llm_home_lab.api`.
`tests/test_layer_boundaries.py` checks this by importing every other module in a fresh
interpreter and failing if any of them loads the HTTP layer.

### Consequences

- Good, because the code below the HTTP layer no longer depends on it, and a test keeps it that
  way.
- Good, because later steps have a shared list of contexts and words to move code towards.
- Bad, because the code is in a mixed state until the later steps land: most rules still live
  in `create_app`.
- Bad, because each step moves code out of a file other work also changes, so steps have to
  stay small and be rebased often.

## Update (2026-12-22)

`create_app()` is now a composition root of about 330 lines. It builds each context's objects
and one `APIRouter` per context from `api/routers/` (nodes, leases, observability and chat). A
chat's admission, node choice, queue wait, send and second send live in the `DispatchChat` use
case in `llm_home_lab.dispatch`, which `tests/test_dispatch_chat.py` drives with no HTTP app.
`create_app()` copies each context router's routes into the app's own route list, in order,
instead of calling `include_router`: the FastAPI version in use keeps an included router as one
nested entry in `app.routes`, which hides each route's path from the route list and the request
metrics.

## Update (2026-12-22): a node aggregate, capability ports and a node repository

A node now guards its own slots. `Node` in `registry/models.py` (`HostInfo` is its older name)
reserves a slot only while one is free for the chat's model, and gives back only a slot it
holds; otherwise it raises `NoFreeSlotError` or `NoSlotHeldError`. Every reservation in the
gateway already checks for a free slot just before it, so neither error is raised on any path
that runs today.

`Fleet` in `fleet/fleet.py` keeps the registered nodes in memory and saves their registrations
through the `NodeRepository` port in `fleet/node_repository.py`. `SqliteNodeRepository` in
`registry/store.py` (formerly `HostRegistryStore`) is its SQLite adapter, and `HostRegistry` is
the fleet bound to that adapter, so the gateway and the tests build it as before. The code that
uses the fleet depends on `Fleet`. Every slot still passes through `Fleet.acquire_slot` and
`Fleet.release_slot`, which tests override to act at that moment.

The capability ports in `fleet/ports.py` (`ModelSwitcher`, `NodeStatusSource`,
`ControlledNode`, `InventorySource`, `RouterModelStateSource`, `TokenCounter` and
`SplashTokenCounter`) name what a backend can do beyond chat. The use cases ask `isinstance(backend, Port)` instead of naming a
backend class or looking a method up by name, so `llm_home_lab.api` names no backend class. A
backend offers a port when it has all of the port's methods; `tests/test_capability_ports.py`
records which adapter offers which.

A chat waiting in the queue no longer only sleeps for the poll interval between looks for a
node. It waits on the change signals of the fleet and the queue (`fleet/changes.py`): a freed
slot, a node registering or leaving, and another chat leaving the queue wake it at once. The
dispatch poll interval stays as the longest wait between looks, because health, model loads,
switches and lease ends do not signal a change. A waiting chat can start sooner than before,
never later.

## Update (2026-12-22): domain events for observability

The use cases no longer call the metrics registry, the completion log, the activity log or the
alert evaluator. Each context publishes what happened as a domain event on one in-process
`EventBus` (`event_bus.py`), from an `events.py` module of its own, and
`observability/subscriptions.py` subscribes the observability objects to the events they
record. `create_app()` builds the bus and the subscriptions; a caller that passes its own bus as
`events` can subscribe beside them.

| Event | Published by | Recorded by |
| --- | --- | --- |
| `NodeAnnounced` | Fleet, once a client node's announce is saved | audit log |
| `ModelSwitched` | Model Placement, once an automatic switch's model answers a plain chat | audit log |
| `LeaseGranted` | Leasing, when a lease is taken | audit log |
| `LeaseReleased` | Leasing, when its holder gives it back or an operator forces it free | audit log |
| `ChatCompleted` | Chat Dispatch, for each send a node answered | metrics, completion log |
| `ChatLost` | Chat Dispatch, for a send lost before any output and sent once more | metrics |
| `FailoverSettled` | Chat Dispatch, when a chat admitted beside an unhealthy node ends | metrics |
| `ChatEnded` | Chat Dispatch, once per chat request | activity log |
| `FleetProbed` | Health, after each probe of every node | alert evaluator |

Delivery is synchronous: `publish` returns once every subscriber has run, in the order they
subscribed, and a subscriber's exception reaches the publisher. Each event is published where
the direct call it replaces used to be, so the records keep their order and their values; the
token usage, host completion and completion log records of one answered send now share one
timestamp. `FailoverSettled`, `ChatEnded` and `FleetProbed` exist only so that the
failover ratio, the activity list and the alerts keep reading what they read today.

This step changes one behaviour on purpose: the audit log writes a line for each
`NodeAnnounced`, `ModelSwitched`, `LeaseGranted` and `LeaseReleased`, after the request line of
the call that caused it. Before, it held only the request lines, a refused announce and tool
state, so it showed who called a lease route but not which node the lease took or that it was
granted. The line formats are in the [security baseline](../security-baseline.md#audit-logging).
A lease that expires, and a vacate lease the gateway ends itself, publish no `LeaseReleased` and
write no line.

The HTTP middleware still records the request metrics itself, as part of the API layer.
`tests/test_layer_boundaries.py` also imports each use case package (dispatch, fleet,
placement, leases and health) in a fresh interpreter and fails if one loads
`llm_home_lab.observability`. `tests/test_domain_events.py` checks when each event is published
and the audit line each lifecycle event writes.

## Related

- Glossary: [`CONTEXT.md`](../../CONTEXT.md)
- Issue: https://github.com/koradon/llm-home-lab/issues/182
- Module: `src/llm_home_lab/chat/models.py`, `src/llm_home_lab/dispatch/dispatch_chat.py`,
  `src/llm_home_lab/api/routers/`, `src/llm_home_lab/fleet/fleet.py`,
  `src/llm_home_lab/fleet/ports.py`, `src/llm_home_lab/fleet/changes.py`,
  `src/llm_home_lab/event_bus.py`, `src/llm_home_lab/observability/subscriptions.py`
- Test: `tests/test_layer_boundaries.py`, `tests/test_dispatch_chat.py`,
  `tests/test_node_aggregate.py`, `tests/test_capability_ports.py`, `tests/test_queue_wakeup.py`,
  `tests/test_domain_events.py`
