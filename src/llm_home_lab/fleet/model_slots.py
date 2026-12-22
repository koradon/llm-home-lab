"""Taking and giving back one chat's slot on a node for a model."""

from llm_home_lab.fleet.client_nodes import ClientNodeDirectory
from llm_home_lab.placement.model_discovery import router_autoload_models
from llm_home_lab.registry.models import HostInfo, HostNotRegisteredError
from llm_home_lab.registry.registry import HostRegistry


class ModelSlots:
    def __init__(self, registry: HostRegistry, client_nodes: ClientNodeDirectory) -> None:
        self._registry = registry
        self._client_nodes = client_nodes

    def reserve(self, host: HostInfo, model: str) -> None:
        if model in router_autoload_models(host) and model not in host.in_flight_by_model:
            host.router_inventory_epoch = object()
        self._registry.acquire_slot_for_model(host.host_id, model=model)
        self._client_nodes.note_switch_used(host.host_id)

    def release(self, host: HostInfo, model: str) -> None:
        """Give back a slot taken on ``host``; a slot of a removed or replaced registration
        stays with it."""
        try:
            current = self._registry.get(host.host_id)
        except HostNotRegisteredError:
            return
        if current.registration_id is not host.registration_id:
            return
        if current.in_flight_by_model.get(model) == 1 and (
            model in router_autoload_models(host) or model in router_autoload_models(current)
        ):
            current.router_inventory_epoch = object()
        self._registry.release_owned_slot(host.host_id, host.registration_id, model=model)
        self._client_nodes.note_switch_used(host.host_id)
