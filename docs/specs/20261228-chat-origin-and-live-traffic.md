# Chat origin and live traffic

## Status

accepted

## Summary

Shows an operator who loads the fleet: which client, from which origin, with which task, on which
node. A client name alone cannot tell production from a test, because tests run the same code.

## Requirements

### Headers

- `X-LLM-Origin` says where a chat comes from, for example `production` or `dev:<branch>`.
  `X-LLM-Task` says what it is for, for example `translate_fact #4812`. Both are optional.
- The gateway drops unprintable characters and keeps at most 128 characters. An empty value counts
  as not sent.
- The values are the sender's own claim. They are for display only: routing, queueing, permissions
  and health never read them, and they are not Prometheus labels, because every branch would add
  new series.

### API

- `GET /v1/traffic` returns `at`, `window_s` (600), `summary`, `active` and `ended`:
  - `summary` has one row per client, origin and model: `in_flight`, `ended` in the window, and
    `oldest_s`, the age of its oldest running chat.
  - `active` and `ended` list single sends: `node`, `slot`, `model`, `client`, `origin`, `task`,
    `started_at`, `ended_at`. `ended_within_s` (0 to 600, default 120) limits `ended`.
  - A chat sent to a second node after the first lost it is two sends.
  - `slot` is the lowest number free on the node when the chat was sent. It is for display and is
    not the backend's own slot number.
  - A `chat` key may read it. It is kept in memory and is empty after a restart.
- `GET /v1/activity` entries carry `origin` and `task`; `GET /v1/nodes` carries
  `in_flight_by_origin` per node.

### Dashboard

- **Traffic** lists the `summary` rows and is hidden while there are none. A chat without an origin
  shows as `undeclared`.
- **Node Load** bars are coloured by origin. Their height is still the load. `production` is always
  green, `undeclared` grey, and `gateway` (the gateway's own model checks) dark grey. Every other
  origin gets one colour on all panels while it is on screen; when the colours run out, the rest
  share one as `other`. `c` switches between origin and load colours.
- `t` replaces the selected node's charts with its **slot timeline** for the last 2 minutes: a row
  per slot, a block per chat with its task, coloured by origin. Traffic then also lists every chat
  running on that node. `t` on the same node brings the charts back.
- A gateway that does not serve `/v1/traffic` costs only these views; the rest keeps working.

## Limits

- One terminal cell shows two colours at most, so in a cell with three parts the largest one wins.
- Load history starts when the dashboard starts, and a chat shorter than the poll interval can be
  missing from the bars. The timeline shows it, because the gateway reports ended chats.

## Acceptance scenarios (BDD)

[features/20261228-chat-origin-and-live-traffic.feature](features/20261228-chat-origin-and-live-traffic.feature)
