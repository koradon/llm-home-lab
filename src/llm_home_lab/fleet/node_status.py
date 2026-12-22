"""A node's status in the gateway's node list: disabled, unknown, online or offline."""

from datetime import datetime

from llm_home_lab.health.monitor import HealthMonitor
from llm_home_lab.registry.registry import HostRegistry


def node_enabled(registry: HostRegistry, host_id: str) -> bool:
    return any(host.host_id == host_id and host.capabilities.enabled for host in registry.hosts())


def node_status(
    registry: HostRegistry, health_monitor: HealthMonitor, host_id: str, at: datetime
) -> str:
    if not node_enabled(registry, host_id):
        return "disabled"
    if not health_monitor.has_probe_history(host_id):
        return "unknown"
    return "online" if health_monitor.is_healthy(host_id, at) else "offline"
