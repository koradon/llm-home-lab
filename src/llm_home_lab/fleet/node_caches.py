"""The per-node state the gateway keeps beside the registry."""

from dataclasses import dataclass

from llm_home_lab.backends.pool import BackendPool
from llm_home_lab.fleet.client_nodes import ClientNodeDirectory
from llm_home_lab.placement.router_model_catalog import RouterModelCatalog
from llm_home_lab.registry.external_load import ExternalLoadBook
from llm_home_lab.registry.registry import HostRegistry


@dataclass(frozen=True)
class NodeCaches:
    registry: HostRegistry
    backend_pool: BackendPool
    external_loads: ExternalLoadBook
    router_model_catalog: RouterModelCatalog
    client_nodes: ClientNodeDirectory

    def prune(self) -> None:
        """Drop what is kept for nodes that are no longer registered."""
        hosts = self.registry.hosts()
        live_ids = {host.host_id for host in hosts}
        self.backend_pool.keep_nodes(hosts)
        self.external_loads.keep(live_ids)
        self.router_model_catalog.keep(live_ids)
        self.client_nodes.keep(live_ids)
