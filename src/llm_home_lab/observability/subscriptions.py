"""What metrics, the completion log, the activity log, alerts and the audit log record from
the events the other contexts publish (ADR 0035)."""

import logging

from llm_home_lab.dispatch.events import (
    ChatCompleted,
    ChatEnded,
    ChatLost,
    ChatSendEnded,
    ChatSent,
    FailoverSettled,
)
from llm_home_lab.event_bus import EventBus
from llm_home_lab.fleet.events import NodeAnnounced
from llm_home_lab.fleet.fleet import Fleet
from llm_home_lab.health.events import FleetProbed
from llm_home_lab.leases.events import LeaseGranted, LeaseReleased
from llm_home_lab.observability.activity_log import ActivityLog
from llm_home_lab.observability.alerts import AlertEvaluator
from llm_home_lab.observability.completion_log import CompletionLog
from llm_home_lab.observability.metrics import MetricsRegistry
from llm_home_lab.observability.traffic_log import TrafficLog
from llm_home_lab.placement.events import ModelSwitched
from llm_home_lab.scheduling.queue import SchedulingQueue

audit_logger = logging.getLogger("llm_home_lab.audit")


def subscribe_metrics(bus: EventBus, metrics: MetricsRegistry) -> None:
    def on_chat_completed(event: ChatCompleted) -> None:
        # Token counts and the per-node completion stats need the node's usage report; a
        # streamed answer without one is counted by the completion log alone.
        if event.usage is None:
            return
        metrics.record_token_usage(
            event.node_id,
            event.usage.prompt_tokens,
            event.usage.completion_tokens,
            event.at,
            model=event.model,
            cached_tokens=event.usage.cached_tokens,
        )
        if event.healthy:
            metrics.record_host_completion(
                event.node_id,
                event.latency_ms,
                event.usage.prompt_tokens,
                event.usage.completion_tokens,
                event.at,
                model=event.model,
            )

    def on_chat_lost(event: ChatLost) -> None:
        metrics.record_chat_resend(event.node_id, event.reason)

    def on_failover_settled(event: FailoverSettled) -> None:
        metrics.record_failover_outcome(event.succeeded, event.at)

    bus.subscribe(ChatCompleted, on_chat_completed)
    bus.subscribe(ChatLost, on_chat_lost)
    bus.subscribe(FailoverSettled, on_failover_settled)


def subscribe_completion_log(bus: EventBus, completion_log: CompletionLog) -> None:
    def on_chat_completed(event: ChatCompleted) -> None:
        if event.healthy:
            completion_log.record(event.node_id, event.at, model=event.model)

    bus.subscribe(ChatCompleted, on_chat_completed)


def subscribe_activity_log(bus: EventBus, activity_log: ActivityLog) -> None:
    def on_chat_ended(event: ChatEnded) -> None:
        activity_log.record(
            at=event.at,
            model=event.model,
            node=event.node,
            duration_ms=event.duration_ms,
            status=event.status,
            client=event.client,
            origin=event.origin,
            task=event.task,
        )

    bus.subscribe(ChatEnded, on_chat_ended)


def subscribe_traffic_log(bus: EventBus, traffic_log: TrafficLog) -> None:
    def on_chat_sent(event: ChatSent) -> None:
        traffic_log.chat_sent(
            event.send_id,
            at=event.at,
            node=event.node_id,
            model=event.model,
            client=event.client,
            origin=event.origin,
            task=event.task,
        )

    def on_send_ended(event: ChatSendEnded) -> None:
        traffic_log.send_ended(event.send_id, at=event.at)

    bus.subscribe(ChatSent, on_chat_sent)
    bus.subscribe(ChatSendEnded, on_send_ended)


def subscribe_alerts(
    bus: EventBus,
    alert_evaluator: AlertEvaluator,
    metrics: MetricsRegistry,
    registry: Fleet,
    scheduling_queue: SchedulingQueue,
) -> None:
    def on_fleet_probed(event: FleetProbed) -> None:
        alert_evaluator.evaluate(metrics.snapshot(event.at, registry, scheduling_queue), event.at)

    bus.subscribe(FleetProbed, on_fleet_probed)


def subscribe_audit(bus: EventBus) -> None:
    # Node ids, holders and models come from callers, so %r keeps each line a single line
    # whatever they contain.
    def on_node_announced(event: NodeAnnounced) -> None:
        audit_logger.info(
            "event=node_announced node_id=%r base_url=%r", event.node_id, event.base_url
        )

    def on_model_switched(event: ModelSwitched) -> None:
        audit_logger.info(
            "event=model_switched node_id=%r engine=%r model=%r",
            event.node_id,
            event.engine,
            event.model,
        )

    def on_lease_granted(event: LeaseGranted) -> None:
        audit_logger.info(
            "event=lease_granted node_id=%r holder=%r model=%r vacate=%s",
            event.node_id,
            event.holder,
            event.model,
            event.vacate,
        )

    def on_lease_released(event: LeaseReleased) -> None:
        audit_logger.info(
            "event=lease_released node_id=%r holder=%r forced=%s",
            event.node_id,
            event.holder,
            event.forced,
        )

    bus.subscribe(NodeAnnounced, on_node_announced)
    bus.subscribe(ModelSwitched, on_model_switched)
    bus.subscribe(LeaseGranted, on_lease_granted)
    bus.subscribe(LeaseReleased, on_lease_released)
