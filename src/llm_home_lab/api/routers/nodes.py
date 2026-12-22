"""The node routes: an operator registering, changing and removing a node, a client node
announcing itself, the node list and the free capacity."""

from collections.abc import Collection
from typing import TYPE_CHECKING

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from llm_home_lab.api.errors import error_response
from llm_home_lab.api.middleware import audit_logger
from llm_home_lab.api.node_listing import NodeListing
from llm_home_lab.api.schemas import (
    NodeAnnounceRequest,
    NodeRegistrationRequest,
    NodeUpdateRequest,
    node_request_models,
    to_addresses,
    to_model_limits,
)
from llm_home_lab.fleet.registration import AnnounceRefusedError, NodeRegistration
from llm_home_lab.leases.models import LEASE_HEADER
from llm_home_lab.registry.models import HostCapabilities, HostCapacity

if TYPE_CHECKING:
    # add_node_routes builds the real body models per app, which mypy cannot follow; it checks the
    # endpoints against these base models, which differ only in accepting any backend_type.
    NodeRegistrationBody = NodeRegistrationRequest
    NodeUpdateBody = NodeUpdateRequest


def add_node_routes(
    router: APIRouter,
    *,
    backend_types: Collection[str],
    registration: NodeRegistration,
) -> None:
    if not TYPE_CHECKING:
        NodeRegistrationBody, NodeUpdateBody = node_request_models(backend_types)

    @router.post("/v1/nodes/register")
    async def register_node(payload: NodeRegistrationBody) -> dict[str, str]:
        await registration.register(
            payload.host_id,
            HostCapabilities(
                backend_type=payload.backend_type,
                context_window=payload.context_window,
                base_url=payload.base_url,
                allowed_models=payload.allowed_models,
                memory_budget_gb=payload.memory_budget_gb,
                model_sizes_gb=payload.model_sizes_gb,
                model_aliases=payload.model_aliases,
                position=payload.position,
                model_limits=to_model_limits(payload.model_limits),
                swap_mode=payload.swap_mode,
                discovery=payload.discovery,
                addresses=to_addresses(payload.addresses, "operator"),
                enabled=payload.enabled,
            ),
            HostCapacity(max_concurrent_requests=payload.max_concurrent_requests),
        )
        return {"status": "registered"}

    @router.post("/v1/nodes/announce", status_code=202, response_model=None)
    async def announce_node(
        payload: NodeAnnounceRequest, request: Request
    ) -> dict[str, str] | JSONResponse:
        try:
            await registration.announce(
                payload.node_id, payload.base_url, to_addresses(payload.addresses, "announced")
            )
        except AnnounceRefusedError as exc:
            audit_logger.info(
                "client_id=%s method=%s path=%s outcome=%s reason=%s node_id=%r",
                getattr(request.state, "audit_client_id", "unknown"),
                request.method,
                request.url.path,
                "blocked",
                "not_client_discovered",
                payload.node_id,
            )
            return error_response(
                409, str(exc), "invalid_request_error", "node_not_client_discovered"
            )
        return {
            "status": "accepted",
            "node_id": payload.node_id,
            "catalog_revision": payload.catalog_revision,
        }

    @router.patch("/v1/nodes/{host_id:path}")
    async def update_node(host_id: str, payload: NodeUpdateBody) -> dict[str, str]:
        fields = payload.model_dump(exclude_unset=True)
        if fields.get("enabled") is None:
            fields.pop("enabled", None)
        await registration.update(host_id, fields, to_addresses(payload.addresses, "operator"))
        return {"status": "updated"}

    @router.post("/v1/nodes/{host_id:path}/heartbeat")
    async def heartbeat_node(host_id: str) -> dict[str, str]:
        registration.heartbeat(host_id)
        return {"status": "ok"}

    @router.delete("/v1/nodes/{host_id:path}")
    async def deregister_node(host_id: str) -> dict[str, str]:
        await registration.deregister(host_id)
        return {"status": "deregistered"}


def add_node_listing_routes(router: APIRouter, *, listing: NodeListing) -> None:
    @router.get("/v1/nodes")
    async def list_nodes() -> dict[str, list[dict[str, object]]]:
        return {"nodes": listing.nodes()}

    @router.get("/v1/capacity")
    async def get_capacity(http_request: Request, model: str | None = None) -> dict[str, int]:
        total = await listing.capacity(model, http_request.headers.get(LEASE_HEADER))
        return {"total_max_concurrent_requests": total}
