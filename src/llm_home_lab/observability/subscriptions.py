"""What metrics, the completion log, the activity log and alerts record from the events the
other contexts publish (ADR 0035)."""

from llm_home_lab.dispatch.events import ChatCompleted, ChatEnded, ChatLost, FailoverSettled
from llm_home_lab.event_bus import EventBus
from llm_home_lab.fleet.fleet import Fleet
from llm_home_lab.health.events import FleetProbed
from llm_home_lab.observability.activity_log import ActivityLog
from llm_home_lab.observability.alerts import AlertEvaluator
from llm_home_lab.observability.completion_log import CompletionLog
from llm_home_lab.observability.metrics import MetricsRegistry
from llm_home_lab.scheduling.queue import SchedulingQueue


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
        )

    bus.subscribe(ChatEnded, on_chat_ended)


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
