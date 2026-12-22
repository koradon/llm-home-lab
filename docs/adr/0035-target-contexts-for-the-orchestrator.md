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

## Related

- Glossary: [`CONTEXT.md`](../../CONTEXT.md)
- Issue: https://github.com/koradon/llm-home-lab/issues/182
- Module: `src/llm_home_lab/chat/models.py`, `src/llm_home_lab/dispatch/dispatch_chat.py`,
  `src/llm_home_lab/api/routers/`
- Test: `tests/test_layer_boundaries.py`, `tests/test_dispatch_chat.py`
