"""The observability routes: the node list, the free capacity, alerts, recent activity,
Prometheus metrics and the health checks."""

from collections.abc import Callable
from datetime import UTC, datetime, timedelta

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse

from llm_home_lab.api.errors import error_response
from llm_home_lab.api.middleware import METRICS_PATH
from llm_home_lab.api.node_listing import NodeListing
from llm_home_lab.health.fleet_probe import FleetProbe
from llm_home_lab.health.poller import HealthPoller
from llm_home_lab.leases.models import LEASE_HEADER
from llm_home_lab.observability.activity_log import MAX_ACTIVITY_AGE_S, ActivityLog
from llm_home_lab.observability.alerts import AlertEvaluator
from llm_home_lab.observability.metrics import MetricsRegistry
from llm_home_lab.registry.registry import HostRegistry
from llm_home_lab.scheduling.queue import SchedulingQueue


def observability_router(
    *,
    listing: NodeListing,
    registry: HostRegistry,
    scheduling_queue: SchedulingQueue,
    metrics_registry: MetricsRegistry,
    alert_evaluator: AlertEvaluator,
    activity_log: ActivityLog,
    health_poller: HealthPoller,
    fleet_probe: FleetProbe,
    health_now: Callable[[], datetime],
) -> APIRouter:
    router = APIRouter()

    @router.get("/v1/nodes")
    async def list_nodes() -> dict[str, list[dict[str, object]]]:
        return {"nodes": listing.nodes()}

    @router.get("/v1/capacity")
    async def get_capacity(http_request: Request, model: str | None = None) -> dict[str, int]:
        total = await listing.capacity(model, http_request.headers.get(LEASE_HEADER))
        return {"total_max_concurrent_requests": total}

    @router.get("/v1/alerts")
    async def list_alerts() -> dict[str, list[dict[str, object]]]:
        return {
            "alerts": [
                {
                    "rule_name": event.rule_name,
                    "severity": event.severity,
                    "state": event.state,
                    "value": event.value,
                    "threshold_value": event.threshold_value,
                    "runbook_url": event.runbook_url,
                    "at": event.at.isoformat(),
                }
                for event in alert_evaluator.current_state()
            ]
        }

    @router.get("/v1/activity", response_model=None)
    async def list_activity(
        limit: int = 50,
        model: str | None = None,
        client: str | None = None,
        max_age_s: int | None = None,
    ) -> JSONResponse | dict[str, object]:
        if limit < 1:
            return error_response(
                400, "limit must be >= 1", "invalid_request_error", "invalid_request"
            )
        if limit > activity_log.max_entries:
            limit = activity_log.max_entries
        if max_age_s is not None and not 1 <= max_age_s <= MAX_ACTIVITY_AGE_S:
            return error_response(
                400,
                f"max_age_s must be between 1 and {MAX_ACTIVITY_AGE_S}",
                "invalid_request_error",
                "invalid_request",
            )
        max_age = None if max_age_s is None else timedelta(seconds=max_age_s)
        at = health_now()
        records = activity_log.recent(
            limit=limit,
            model=model,
            client=client,
            max_age=max_age,
            at=at,
        )
        return {
            "activity": [entry.to_dict() for entry in records],
            "limit": limit,
            "buffer_max": activity_log.max_entries,
        }

    @router.get(METRICS_PATH)
    async def metrics() -> Response:
        body = metrics_registry.render_prometheus(datetime.now(UTC), registry, scheduling_queue)
        return Response(content=body, media_type="text/plain; version=0.0.4")

    @router.get("/health/live")
    async def health_live() -> dict[str, str]:
        return {"status": "ok"}

    @router.get("/health/ready")
    async def health_ready() -> JSONResponse:
        reports = health_poller.latest
        if reports is None:
            reports = await fleet_probe.probe_all()
        all_healthy = all(report["healthy"] for report in reports)
        return JSONResponse(
            status_code=200 if all_healthy else 503,
            content={
                "status": "ok" if all_healthy else "unavailable",
                "backends": reports,
            },
        )

    return router
