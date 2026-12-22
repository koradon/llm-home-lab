import ipaddress
import logging
import os
from collections.abc import Callable, Mapping
from copy import deepcopy
from datetime import UTC, datetime, timedelta

from fastapi import FastAPI

from llm_home_lab.api.app import create_app
from llm_home_lab.api.body_limit import DEFAULT_MAX_REQUEST_BODY_BYTES
from llm_home_lab.backends.base import ChatBackend
from llm_home_lab.backends.client import NodeClientBackend
from llm_home_lab.backends.llamaserver import LlamaCPPServerBackend
from llm_home_lab.backends.lmstudio import LMStudioBackend
from llm_home_lab.health.monitor import HealthMonitor
from llm_home_lab.leases.settings import lease_settings_from_env
from llm_home_lab.observability.activity_log import DEFAULT_ACTIVITY_BUFFER_SIZE, ActivityLog
from llm_home_lab.observability.alerts import AlertEvaluator
from llm_home_lab.observability.completion_log import CompletionLog
from llm_home_lab.observability.metrics import MetricsRegistry
from llm_home_lab.registry.external_load import ExternalLoadProbe
from llm_home_lab.registry.llamaserver_load import LlamaCPPServerLoadProbe
from llm_home_lab.registry.models import HostCapabilities, HostCapacity
from llm_home_lab.registry.multi_backend_load_probe import MultiBackendLoadProbe
from llm_home_lab.registry.registry import HostRegistry
from llm_home_lab.routing.engine import (
    DEFAULT_PREFIX_AFFINITY_SLACK,
    DEFAULT_STICKY_SESSION_MAX_ENTRIES,
    DEFAULT_STICKY_SESSION_TTL,
    RoutingEngine,
)
from llm_home_lab.routing.models import PolicyRule, RoutingPolicy
from llm_home_lab.scheduling.queue import DEFAULT_MAX_QUEUE_DEPTH, SchedulingQueue
from llm_home_lab.security.key_store import ApiKeyStore

DEFAULT_API_KEYS_FILE = "./config/api_keys.json"
DEFAULT_ALERT_RULES_FILE = "./config/alert_rules.json"
DEFAULT_HOST_REGISTRY_DB_PATH = "./data/host_registry.db"
DEFAULT_STICKY_SESSIONS_DB_PATH = "./data/sticky_sessions.db"
DEFAULT_BIND_HOST = "127.0.0.1"
MIN_DEFAULT_MODEL_NODES_ENV = "ORCHESTRATOR_MIN_DEFAULT_MODEL_NODES"
LEGACY_MIN_CURATION_NODES_ENV = "ORCHESTRATOR_MIN_CURATION_NODES"

logger = logging.getLogger(__name__)


def _optional_int_env(name: str) -> int | None:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return None
    return int(raw)


def _min_default_model_nodes() -> int:
    # The legacy name is read only when the new one is unset or empty, and it is
    # logged on every start so it can be removed once no deployment sets it.
    legacy_raw = os.environ.get(LEGACY_MIN_CURATION_NODES_ENV)
    if legacy_raw is not None and legacy_raw.strip():
        logger.warning(
            "%s is deprecated and will be removed; rename it to %s (when both are set, %s wins)",
            LEGACY_MIN_CURATION_NODES_ENV,
            MIN_DEFAULT_MODEL_NODES_ENV,
            MIN_DEFAULT_MODEL_NODES_ENV,
        )
    raw = os.environ.get(MIN_DEFAULT_MODEL_NODES_ENV)
    if raw is not None and raw.strip():
        return int(raw)
    if legacy_raw is not None and legacy_raw.strip():
        return int(legacy_raw)
    return 0


def _auth_enabled() -> bool:
    return os.environ.get("ORCHESTRATOR_AUTH_ENABLED", "true").strip().lower() not in (
        "false",
        "0",
        "no",
    )


def _prefix_affinity_enabled() -> bool:
    return os.environ.get("ORCHESTRATOR_PREFIX_AFFINITY_ENABLED", "true").strip().lower() not in (
        "false",
        "0",
        "no",
    )


def _prefix_affinity_slack() -> float:
    raw = os.environ.get("ORCHESTRATOR_PREFIX_AFFINITY_SLACK")
    return float(raw) if raw else DEFAULT_PREFIX_AFFINITY_SLACK


def _load_key_store() -> ApiKeyStore:
    path = os.environ.get("ORCHESTRATOR_API_KEYS_FILE", DEFAULT_API_KEYS_FILE)
    if not os.path.exists(path):
        # No clients configured yet: every non-exempt request is unauthorized until an
        # operator creates this file (see docs/security-baseline.md), rather than failing
        # to start.
        return ApiKeyStore([])
    return ApiKeyStore.from_file(path)


def _parse_gap_timeout(raw: str | None) -> float | None:
    """First-byte/byte-gap bound; explicit sentinels preserve unbounded reads (ADR-0014)."""
    if raw is None:
        return 1800.0
    if raw.strip().lower() in ("", "0", "none"):
        return None
    return float(raw)


def _load_alert_evaluator() -> AlertEvaluator:
    path = os.environ.get("ORCHESTRATOR_ALERT_RULES_FILE", DEFAULT_ALERT_RULES_FILE)
    if not os.path.exists(path):
        # No alert rules configured yet: /metrics still reports SLIs normally, nothing alerts
        # until an operator adds this file.
        return AlertEvaluator([])
    return AlertEvaluator.from_file(path)


BACKEND_FACTORIES: Mapping[str, Callable[[HostCapabilities], ChatBackend]] = {
    "lmstudio": lambda caps: LMStudioBackend(
        base_url=caps.base_url,
        timeout=_parse_gap_timeout(os.environ.get("LMSTUDIO_TIMEOUT")),
        max_retries=int(os.environ.get("LMSTUDIO_MAX_RETRIES", "2")),
        connect_timeout=float(os.environ.get("LMSTUDIO_CONNECT_TIMEOUT", "10")),
        pool_timeout=float(os.environ.get("LMSTUDIO_POOL_TIMEOUT", "10")),
        write_timeout=float(os.environ.get("LMSTUDIO_WRITE_TIMEOUT", "60")),
        health_timeout=float(os.environ.get("LMSTUDIO_HEALTH_TIMEOUT", "10")),
        model_aliases=caps.model_aliases,
    ),
    "llamaserver": lambda caps: LlamaCPPServerBackend(
        base_url=caps.base_url,
        timeout=_parse_gap_timeout(os.environ.get("LLAMASERVER_TIMEOUT")),
        max_retries=int(os.environ.get("LLAMASERVER_MAX_RETRIES", "2")),
        connect_timeout=float(os.environ.get("LLAMASERVER_CONNECT_TIMEOUT", "10")),
        pool_timeout=float(os.environ.get("LLAMASERVER_POOL_TIMEOUT", "10")),
        write_timeout=float(os.environ.get("LLAMASERVER_WRITE_TIMEOUT", "60")),
        health_timeout=float(os.environ.get("LLAMASERVER_HEALTH_TIMEOUT", "10")),
        swap_mode=caps.swap_mode,
    ),
    "client": lambda caps: NodeClientBackend(
        base_url=caps.base_url,
        bearer_token=os.environ.get("LLM_HOME_LAB_NODE_TOKEN") or None,
        timeout=_parse_gap_timeout(os.environ.get("NODE_CLIENT_TIMEOUT")),
        max_retries=int(os.environ.get("NODE_CLIENT_MAX_RETRIES", "2")),
        connect_timeout=float(os.environ.get("NODE_CLIENT_CONNECT_TIMEOUT", "10")),
        pool_timeout=float(os.environ.get("NODE_CLIENT_POOL_TIMEOUT", "10")),
        write_timeout=float(os.environ.get("NODE_CLIENT_WRITE_TIMEOUT", "60")),
        health_timeout=float(os.environ.get("NODE_CLIENT_HEALTH_TIMEOUT", "10")),
    ),
}


def _lms_probe_ttl(health_poll_interval: float) -> timedelta:
    configured = os.environ.get("ORCHESTRATOR_EXTERNAL_LOAD_PROBE_INTERVAL_S")
    if configured is not None:
        return timedelta(seconds=int(configured))
    # Each poll round asks for the load once, and rounds start a full interval plus the
    # round's own run time apart, so a TTL of one interval would never be hit. Two
    # intervals run the `lms ps` subprocess every other round.
    return timedelta(seconds=2 * health_poll_interval)


def create_default_app() -> FastAPI:
    registry = HostRegistry(
        os.environ.get("ORCHESTRATOR_HOST_REGISTRY_DB_PATH", DEFAULT_HOST_REGISTRY_DB_PATH)
    )
    base_url = os.environ.get("LMSTUDIO_BASE_URL")
    if base_url is not None:
        position = next(
            (host.capabilities.position for host in registry.hosts() if host.host_id == base_url),
            None,
        )
        # Carry forward saved addresses the way position is carried: the
        # startup re-registration must not erase operator-entered addresses.
        addresses = next(
            (host.capabilities.addresses for host in registry.hosts() if host.host_id == base_url),
            None,
        )
        enabled = next(
            (host.capabilities.enabled for host in registry.hosts() if host.host_id == base_url),
            True,
        )
        registry.register(
            base_url,
            HostCapabilities(
                backend_type="lmstudio",
                context_window=int(os.environ.get("LMSTUDIO_CONTEXT_WINDOW", "131072")),
                base_url=base_url,
                position=position,
                addresses=addresses,
                enabled=enabled,
            ),
            HostCapacity(
                max_concurrent_requests=int(os.environ.get("LMSTUDIO_MAX_CONCURRENT_REQUESTS", "1"))
            ),
            at=datetime.now(UTC),
        )
    policy = RoutingPolicy(
        rules=[PolicyRule(name="prefer-lower-latency", score_fn=lambda c, ctx: -c.latency_ms)]
    )
    router = RoutingEngine(
        policy,
        sticky_db_path=os.environ.get(
            "ORCHESTRATOR_STICKY_SESSIONS_DB_PATH", DEFAULT_STICKY_SESSIONS_DB_PATH
        ),
        prefix_affinity_enabled=_prefix_affinity_enabled(),
        prefix_affinity_slack=_prefix_affinity_slack(),
        sticky_session_ttl=timedelta(
            seconds=float(
                os.environ.get(
                    "ORCHESTRATOR_STICKY_SESSION_TTL_S",
                    str(DEFAULT_STICKY_SESSION_TTL.total_seconds()),
                )
            )
        ),
        sticky_session_max_entries=int(
            os.environ.get(
                "ORCHESTRATOR_STICKY_SESSION_MAX_ENTRIES", str(DEFAULT_STICKY_SESSION_MAX_ENTRIES)
            )
        ),
    )
    health_monitor = HealthMonitor()
    health_poll_interval = float(os.environ.get("ORCHESTRATOR_HEALTH_POLL_INTERVAL_S", "5"))
    auth_enabled = _auth_enabled()
    if not auth_enabled:
        logger.warning(
            "ORCHESTRATOR_AUTH_ENABLED=false: authentication is disabled, every request is "
            "admitted unchecked. Do not use this in production."
        )
    return create_app(
        registry=registry,
        router=router,
        health_monitor=health_monitor,
        scheduling_queue=SchedulingQueue(
            max_depth=int(
                os.environ.get("ORCHESTRATOR_MAX_QUEUE_DEPTH", str(DEFAULT_MAX_QUEUE_DEPTH))
            )
        ),
        backend_factories=BACKEND_FACTORIES,
        metrics_registry=MetricsRegistry(),
        alert_evaluator=_load_alert_evaluator(),
        key_store=_load_key_store() if auth_enabled else None,
        auth_enabled=auth_enabled,
        dispatch_wait_timeout=float(os.environ.get("ORCHESTRATOR_DISPATCH_WAIT_TIMEOUT_S", "120")),
        external_load_probe=MultiBackendLoadProbe(
            registry=registry,
            probes_by_backend_type={
                "lmstudio": ExternalLoadProbe(
                    lms_binary=os.environ.get("ORCHESTRATOR_LMS_BINARY_PATH", "lms"),
                    cache_ttl=_lms_probe_ttl(health_poll_interval),
                ),
                "llamaserver": LlamaCPPServerLoadProbe(
                    cache_ttl=timedelta(
                        seconds=int(
                            os.environ.get("ORCHESTRATOR_EXTERNAL_LOAD_PROBE_INTERVAL_S", "2")
                        )
                    ),
                ),
            },
        ),
        health_poll_interval=health_poll_interval,
        completion_log=CompletionLog(
            window=timedelta(
                seconds=float(os.environ.get("ORCHESTRATOR_THROUGHPUT_WINDOW_S", "3600"))
            ),
        ),
        activity_log=ActivityLog(
            max_entries=int(
                os.environ.get(
                    "ORCHESTRATOR_ACTIVITY_BUFFER_SIZE",
                    str(DEFAULT_ACTIVITY_BUFFER_SIZE),
                )
            )
        ),
        lease_settings=lease_settings_from_env(),
        node_token=os.environ.get("LLM_HOME_LAB_NODE_TOKEN") or None,
        metrics_token=os.environ.get("ORCHESTRATOR_METRICS_TOKEN") or None,
        min_model_dwell_s=float(os.environ.get("ORCHESTRATOR_MIN_MODEL_DWELL_S", "30")),
        model_idle_timeout_s=float(os.environ.get("ORCHESTRATOR_MODEL_IDLE_TIMEOUT_S", "60")),
        min_default_model_nodes=_min_default_model_nodes(),
        max_nodes_per_model=_optional_int_env("ORCHESTRATOR_MAX_NODES_PER_MODEL"),
        max_request_body_bytes=int(
            os.environ.get(
                "ORCHESTRATOR_MAX_REQUEST_BODY_BYTES", str(DEFAULT_MAX_REQUEST_BODY_BYTES)
            )
        ),
    )


def _is_loopback_address(host: str) -> bool:
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        # Host names are not resolved here, so they count as non-loopback: the start-up
        # check errs towards refusing.
        return False


def _checked_bind_host() -> str:
    host = os.environ.get("ORCHESTRATOR_HOST", DEFAULT_BIND_HOST)
    if _auth_enabled() or not os.environ.get("LLM_HOME_LAB_NODE_TOKEN"):
        return host
    if host.lower() == "localhost":
        # With auth off and a node token set the listener must stay on loopback, and a hosts
        # file can point the name localhost somewhere else, so it is bound as 127.0.0.1.
        # Elsewhere localhost is passed on unchanged, keeping its IPv6 loopback listener.
        return DEFAULT_BIND_HOST
    if not _is_loopback_address(host):
        raise SystemExit(
            "Refusing to start: ORCHESTRATOR_AUTH_ENABLED is false, "
            f"ORCHESTRATOR_HOST={host} is not a loopback address, and "
            "LLM_HOME_LAB_NODE_TOKEN is set. Set ORCHESTRATOR_AUTH_ENABLED=true to serve "
            "other hosts, or set ORCHESTRATOR_HOST to a loopback address such as "
            f"{DEFAULT_BIND_HOST} to keep the gateway on this machine."
        )
    return host


def run() -> None:
    import uvicorn

    # Checked before the app is built, so a refused start opens no database and
    # registers no host.
    host = _checked_bind_host()
    app = create_default_app()

    # uvicorn configures only its own loggers. A logger left out here has no handler and
    # inherits the root logger's WARNING level, so its INFO lines are dropped.
    log_config = deepcopy(uvicorn.config.LOGGING_CONFIG)
    for logger_name in (
        "llm_home_lab.access",
        "llm_home_lab.alerts",
        "llm_home_lab.api",
        "llm_home_lab.audit",
        "llm_home_lab.health",
    ):
        log_config["loggers"][logger_name] = {
            "handlers": ["default"],
            "level": "INFO",
            "propagate": False,
        }
    uvicorn.run(
        app,
        host=host,
        port=int(os.environ.get("ORCHESTRATOR_PORT", "8080")),
        log_config=log_config,
    )


if __name__ == "__main__":
    run()
