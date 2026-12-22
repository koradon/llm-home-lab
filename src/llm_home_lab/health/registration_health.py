"""Health results scoped to the node registration they are about."""

from llm_home_lab.health.monitor import HealthMonitor
from llm_home_lab.registry.models import HostInfo, HostNotRegisteredError
from llm_home_lab.registry.registry import HostRegistry


class RegistrationHealth:
    def __init__(self, registry: HostRegistry, health_monitor: HealthMonitor) -> None:
        self._registry = registry
        self._health_monitor = health_monitor

    def of(self, host: HostInfo) -> HealthMonitor:
        """The monitor that takes a result about ``host``, as registered when it was read.

        Once that registration is removed or replaced, the result goes to a throwaway monitor
        instead: a probe or chat that finishes late can neither bring back a removed host's
        health state nor record into, or release a trial of, the registration that followed.
        """
        try:
            current = self._registry.get(host.host_id)
        except HostNotRegisteredError:
            return HealthMonitor()
        if current.registration_id is host.registration_id:
            return self._health_monitor
        return HealthMonitor()
