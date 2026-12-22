"""The events the contexts publish on the gateway's in-process bus (ADR 0035, domain events for
observability): a client node announcing itself, an automatic switch, a lease taken and given
back, a chat a node answered and a chat a node lost before any output. The audit log writes a
line for each announce, switch and lease, as the maintainer chose for this change."""

import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from registry_test_helpers import inert_external_load_probe, new_registry_db_path
from test_chat_resend import MODEL, URLS, _ScriptedNode
from test_client_discovery import NODE_TOKEN
from test_dispatch_chat import PLAIN_MODEL, _bounded, _call, _Fleet, _plain_fleet
from test_model_placement import Fleet as PlacementFleet, ScriptedNode, _process
from test_node_leases import AUTH_HEADERS, RecordingBackend, _key_store, _register, _settings

from llm_home_lab.api.app import create_app
from llm_home_lab.backends.base import ChatBackend
from llm_home_lab.backends.client import NodeClientBackend
from llm_home_lab.dispatch.events import ChatCompleted, ChatLost, TokenUsage
from llm_home_lab.event_bus import EventBus
from llm_home_lab.fleet.events import NodeAnnounced
from llm_home_lab.health.monitor import HealthMonitor
from llm_home_lab.leases.events import LeaseGranted, LeaseReleased
from llm_home_lab.leases.models import LEASE_HEADER_NAME
from llm_home_lab.observability.alerts import AlertEvaluator
from llm_home_lab.observability.metrics import MetricsRegistry
from llm_home_lab.observability.subscriptions import subscribe_audit
from llm_home_lab.placement.events import ModelSwitched
from llm_home_lab.registry.models import HostCapabilities
from llm_home_lab.registry.registry import HostRegistry
from llm_home_lab.routing.engine import RoutingEngine
from llm_home_lab.routing.models import PolicyRule, RoutingPolicy
from llm_home_lab.scheduling.queue import SchedulingQueue


def _recorded(bus: EventBus, *event_types: type) -> list[Any]:
    seen: list[Any] = []
    for event_type in event_types:
        bus.subscribe(event_type, seen.append)
    return seen


def _client_backends(
    nodes: dict[str, _ScriptedNode],
) -> dict[str, Callable[[HostCapabilities], ChatBackend]]:
    return {
        "client": lambda caps: NodeClientBackend(
            base_url=caps.base_url,
            timeout=10.0,
            bearer_token=NODE_TOKEN,
            transport=nodes[caps.base_url].transport(),
        )
    }


def test_publish_hands_an_event_to_its_own_type_subscribers_before_it_returns() -> None:
    # Delivery is synchronous, so what metrics and the activity log record from an event is
    # there by the time the publisher answers, as it was when the use cases called them.
    bus = EventBus()
    seen: list[tuple[str, object]] = []
    bus.subscribe(NodeAnnounced, lambda event: seen.append(("first", event)))
    bus.subscribe(NodeAnnounced, lambda event: seen.append(("second", event)))
    bus.subscribe(LeaseReleased, lambda event: seen.append(("other type", event)))
    announced = NodeAnnounced(node_id="node-a", base_url=URLS["node-a"])

    bus.publish(announced)

    assert seen == [("first", announced), ("second", announced)]


async def test_a_client_node_announce_publishes_node_announced(tmp_path: Path) -> None:
    nodes = {URLS["node-a"]: _ScriptedNode("node-a", "ok")}
    fleet = _Fleet(tmp_path, _client_backends(nodes))
    announced = _recorded(fleet.events, NodeAnnounced)

    await fleet.registration.announce("node-a", URLS["node-a"], None)

    assert announced == [NodeAnnounced(node_id="node-a", base_url=URLS["node-a"])]


async def test_a_chat_a_node_answered_publishes_chat_completed_with_its_usage(
    tmp_path: Path,
) -> None:
    fleet, backends = _plain_fleet(tmp_path, "node-a")
    backends["node-a"].released.set()
    completed = _recorded(fleet.events, ChatCompleted)

    await _bounded(fleet.dispatch_chat(_call()))

    assert [(event.node_id, event.model, event.healthy, event.usage) for event in completed] == [
        ("node-a", PLAIN_MODEL, True, TokenUsage(1, 1, None))
    ]


async def test_a_chat_lost_before_any_output_publishes_chat_lost_naming_the_node_that_lost_it(
    tmp_path: Path,
) -> None:
    nodes = {
        URLS["node-a"]: _ScriptedNode("node-a", "lost"),
        URLS["node-b"]: _ScriptedNode("node-b", "ok"),
    }
    fleet = _Fleet(tmp_path, _client_backends(nodes))
    for url, node in nodes.items():
        await fleet.registration.announce(node.node_id, url, None)
    lost = _recorded(fleet.events, ChatLost)

    await _bounded(fleet.dispatch_chat(_call(MODEL)))

    assert lost == [ChatLost(node_id="node-a", reason="delivery_uncertain")]


async def test_an_automatic_switch_publishes_model_switched_once_the_model_answers(
    tmp_path: Path,
) -> None:
    fleet = PlacementFleet(tmp_path, min_model_dwell_s=0.0, model_idle_timeout_s=0.0)
    fleet.add(ScriptedNode("node-a"))
    switched = _recorded(fleet.events, ModelSwitched)
    process, _ = _process(fleet, "qwen3-8b")

    await process.run()

    assert switched == [ModelSwitched(node_id="node-a", engine="llama-cpp", model="qwen3-8b")]


async def test_a_switch_whose_model_refuses_a_plain_chat_publishes_no_model_switched(
    tmp_path: Path,
) -> None:
    fleet = PlacementFleet(tmp_path)
    fleet.add(ScriptedNode("node-a", rejects_plain_chat=True))
    switched = _recorded(fleet.events, ModelSwitched)
    process, _ = _process(fleet, "qwen4-35b-a3b")

    await process.run()

    assert switched == []


def _gateway(bus: EventBus) -> TestClient:
    app = create_app(
        registry=HostRegistry(new_registry_db_path()),
        router=RoutingEngine(
            RoutingPolicy(rules=[PolicyRule(name="flat", score_fn=lambda c, ctx: 0.0)])
        ),
        health_monitor=HealthMonitor(),
        scheduling_queue=SchedulingQueue(),
        backend_factories={"fake": lambda caps: RecordingBackend()},
        metrics_registry=MetricsRegistry(),
        alert_evaluator=AlertEvaluator([]),
        key_store=_key_store(),
        external_load_probe=inert_external_load_probe(),
        lease_settings=_settings(),
        events=bus,
    )
    client = TestClient(app, headers=AUTH_HEADERS)
    _register(client, "host-a", allowed_models=["gemma"])
    _register(client, "host-b", allowed_models=["gemma"])
    return client


def test_a_lease_taken_and_given_back_publishes_lease_granted_then_lease_released() -> None:
    bus = EventBus()
    client = _gateway(bus)
    leases = _recorded(bus, LeaseGranted, LeaseReleased)
    created = client.post(
        "/v1/node-leases", json={"holder": "ada", "host_id": "host-a", "model": "gemma"}
    )
    token = created.json()["token"]

    released = client.delete("/v1/node-leases", headers={LEASE_HEADER_NAME: token})

    assert (created.status_code, released.status_code) == (201, 200)
    assert leases == [
        LeaseGranted(node_id="host-a", holder="ada", model="gemma", vacate=False),
        LeaseReleased(node_id="host-a", holder="ada", forced=False),
    ]


def test_a_force_release_publishes_a_forced_lease_released() -> None:
    bus = EventBus()
    client = _gateway(bus)
    client.post("/v1/node-leases", json={"holder": "ada", "host_id": "host-a"})
    released = _recorded(bus, LeaseReleased)

    forced = client.post("/v1/node-leases/force-release", json={"host_id": "host-a"})

    assert forced.status_code == 200
    assert released == [LeaseReleased(node_id="host-a", holder="ada", forced=True)]


def _audit_lines(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [record.getMessage() for record in caplog.records if record.name == "llm_home_lab.audit"]


def test_a_lease_taken_and_given_back_writes_an_audit_line_after_each_request_line(
    caplog: pytest.LogCaptureFixture,
) -> None:
    client = _gateway(EventBus())

    with caplog.at_level(logging.INFO, logger="llm_home_lab.audit"):
        created = client.post(
            "/v1/node-leases", json={"holder": "ada", "host_id": "host-a", "model": "gemma"}
        )
        client.delete("/v1/node-leases", headers={LEASE_HEADER_NAME: created.json()["token"]})

    assert _audit_lines(caplog) == [
        "client_id=test-client method=POST path=/v1/node-leases outcome=allowed reason=ok",
        "event=lease_granted node_id='host-a' holder='ada' model='gemma' vacate=False",
        "client_id=test-client method=DELETE path=/v1/node-leases outcome=allowed reason=ok",
        "event=lease_released node_id='host-a' holder='ada' forced=False",
    ]


def test_a_force_release_audit_line_says_the_lease_was_forced(
    caplog: pytest.LogCaptureFixture,
) -> None:
    client = _gateway(EventBus())
    client.post("/v1/node-leases", json={"holder": "ada", "host_id": "host-a"})

    with caplog.at_level(logging.INFO, logger="llm_home_lab.audit"):
        client.post("/v1/node-leases/force-release", json={"host_id": "host-a"})

    assert "event=lease_released node_id='host-a' holder='ada' forced=True" in _audit_lines(caplog)


def test_an_audit_line_stays_one_line_whatever_the_holder_name_holds(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # The security baseline promises single-line key=value audit entries; a holder is any
    # text the caller sends.
    client = _gateway(EventBus())

    with caplog.at_level(logging.INFO, logger="llm_home_lab.audit"):
        client.post("/v1/node-leases", json={"holder": "ada\nclient_id=admin", "host_id": "host-a"})

    assert _audit_lines(caplog)[-1] == (
        "event=lease_granted node_id='host-a' holder='ada\\nclient_id=admin' model=None "
        "vacate=False"
    )


async def test_a_client_node_announce_writes_a_node_announced_audit_line(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    nodes = {URLS["node-a"]: _ScriptedNode("node-a", "ok")}
    fleet = _Fleet(tmp_path, _client_backends(nodes))
    subscribe_audit(fleet.events)

    with caplog.at_level(logging.INFO, logger="llm_home_lab.audit"):
        await fleet.registration.announce("node-a", URLS["node-a"], None)

    assert _audit_lines(caplog) == [
        "event=node_announced node_id='node-a' base_url='http://node-a.example:8081'"
    ]


async def test_an_automatic_switch_writes_a_model_switched_audit_line(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    fleet = PlacementFleet(tmp_path, min_model_dwell_s=0.0, model_idle_timeout_s=0.0)
    fleet.add(ScriptedNode("node-a"))
    subscribe_audit(fleet.events)
    process, _ = _process(fleet, "qwen3-8b")

    with caplog.at_level(logging.INFO, logger="llm_home_lab.audit"):
        await process.run()

    assert _audit_lines(caplog) == [
        "event=model_switched node_id='node-a' engine='llama-cpp' model='qwen3-8b'"
    ]
