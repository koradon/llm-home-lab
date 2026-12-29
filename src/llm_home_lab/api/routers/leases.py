"""The lease routes: taking, renewing and giving back a node lease, and the leased node's
runtime and input token count (ADR 0013, ADR 0020, ADR 0030)."""

from collections.abc import Callable
from datetime import datetime

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse
from pydantic import ValidationError

from llm_home_lab.api.errors import error_response
from llm_home_lab.api.lease_runtime import (
    CANONICAL_MODEL_ALIASES,
    may_run_splash_profile,
    resident_splash_model,
    runtime_body,
    splash_runtime_body,
)
from llm_home_lab.api.schemas import NodeLeaseCreateRequest, NodeLeaseForceReleaseRequest
from llm_home_lab.backends.base import BackendError
from llm_home_lab.backends.client import SplashAttestation
from llm_home_lab.backends.llamaserver import ModelNotResidentError
from llm_home_lab.backends.pool import BackendPool
from llm_home_lab.chat.models import ChatCompletionRequest
from llm_home_lab.dispatch.errors import ModelNotAvailableError
from llm_home_lab.fleet.client_nodes import ClientNodeDirectory
from llm_home_lab.fleet.fleet import Fleet
from llm_home_lab.fleet.ports import NodeStatusSource, SplashTokenCounter, TokenCounter
from llm_home_lab.leases.book import NodeLeaseBook
from llm_home_lab.leases.models import LEASE_HEADER, LeaseEndedError, LeaseNotHeldError
from llm_home_lab.leases.node_leases import NodeLeases
from llm_home_lab.placement.model_discovery import router_autoload_models
from llm_home_lab.registry.models import HostInfo


def lease_router(
    *,
    node_leases: NodeLeases,
    lease_book: NodeLeaseBook,
    registry: Fleet,
    client_nodes: ClientNodeDirectory,
    backend_pool: BackendPool,
    lease_gateway_build: str,
    lease_now: Callable[[], datetime],
) -> APIRouter:
    router = APIRouter()

    @router.post("/v1/node-leases", status_code=201)
    async def create_node_lease(payload: NodeLeaseCreateRequest) -> dict[str, object]:
        return await node_leases.create(
            holder=payload.holder,
            host_id=payload.host_id,
            model=payload.model,
            ceiling_s=payload.ceiling_s,
            allow_empty_routing=payload.allow_empty_routing,
            vacate=payload.vacate,
        )

    @router.post("/v1/node-leases/heartbeat")
    async def heartbeat_node_lease(http_request: Request) -> dict[str, object]:
        return await node_leases.heartbeat(http_request.headers.get(LEASE_HEADER, ""))

    @router.delete("/v1/node-leases")
    async def release_node_lease(http_request: Request) -> dict[str, object]:
        outcome = await node_leases.release(http_request.headers.get(LEASE_HEADER, ""))
        return {"status": "released", "node_release": outcome.to_dict()}

    @router.post("/v1/node-leases/force-release")
    async def force_release_node_lease(
        payload: NodeLeaseForceReleaseRequest,
    ) -> dict[str, object]:
        outcome = await node_leases.force_release(payload.host_id)
        return {"status": "force_released", "node_release": outcome.to_dict()}

    def _lease_runtime_leased_host(token: str) -> HostInfo:
        try:
            lease = lease_book.require(token, lease_now())
        except LeaseEndedError:
            raise LeaseEndedError("lease has ended") from None
        return registry.get(lease.host_id)

    def _lease_runtime_client_models(host: HostInfo) -> dict[str, tuple[int, int]] | None:
        if host.capabilities.backend_type != "client":
            return None
        state = client_nodes.get(host.host_id)
        if state is None or state.capabilities is None:
            return {}
        discovered: dict[str, tuple[int, int]] = {}
        for entry in state.capabilities.models:
            if entry.engine != "llama-cpp" or not entry.weights_present:
                continue
            slots = max(1, entry.parallel)
            per_slot_ctx = entry.context_window // slots if entry.context_window > 0 else 0
            discovered[entry.id] = (slots, per_slot_ctx)
        return discovered

    def _lease_runtime_target(
        http_request: Request,
    ) -> tuple[HostInfo, TokenCounter, str, Callable[[], None]]:
        tokens = set(http_request.headers.getlist(LEASE_HEADER))
        if len(tokens) > 1:
            raise LeaseNotHeldError("conflicting lease headers")
        token = next(iter(tokens), "")
        host = _lease_runtime_leased_host(token)
        if host.capabilities.backend_type == "client":
            state = client_nodes.get(host.host_id)
            if (
                state is None
                or state.status is None
                or not state.status.ready
                or state.status.active_engine not in ("llama-cpp", "splash")
            ):
                raise BackendError(
                    "this route requires a leased llama-server router or splash engine"
                )
            active_engine = state.status.active_engine
        elif (
            host.capabilities.backend_type != "llamaserver"
            or host.capabilities.swap_mode != "router"
        ):
            raise BackendError("this route requires a leased llama-server router")
        else:
            active_engine = "llama-cpp"
        backend = backend_pool.backend_for(host.host_id, host.capabilities)
        if not isinstance(backend, TokenCounter):
            raise BackendError("leased backend does not support this route")
        if active_engine == "splash" and not isinstance(backend, SplashTokenCounter):
            raise BackendError("leased backend does not support Splash on this route")

        def check_lease() -> None:
            if _lease_runtime_leased_host(token) is not host:
                raise BackendError("leased node registration changed during the request")

        return host, backend, active_engine, check_lease

    async def _attest_splash(
        host: HostInfo, backend: SplashTokenCounter, check_lease: Callable[[], None]
    ) -> tuple[SplashAttestation, str]:
        """What the leased Splash engine attests, and the id of the model it runs."""
        attestation = await backend.attest_splash(check_lease)
        state = client_nodes.get(host.host_id)
        capabilities = state.capabilities if state is not None else None
        polled = state.status if state is not None else None
        if not may_run_splash_profile(capabilities, polled):
            return attestation, attestation.model_name
        # Read now: the status kept from the last poll may name the model before a switch.
        status = await backend.get_status() if isinstance(backend, NodeStatusSource) else None
        check_lease()
        return attestation, resident_splash_model(capabilities, status, attestation)

    @router.get("/v1/lease/runtime")
    async def lease_runtime(http_request: Request, response: Response) -> dict[str, object]:
        host, backend, active_engine, check_lease = _lease_runtime_target(http_request)
        if active_engine == "splash" and isinstance(backend, SplashTokenCounter):
            splash_attestation, resident = await _attest_splash(host, backend, check_lease)
            state = client_nodes.get(host.host_id)
            entry = (
                state.capabilities.find_engine_model("splash", resident)
                if state is not None and state.capabilities is not None
                else None
            )
            response.headers["Cache-Control"] = "no-store"
            return splash_runtime_body(
                host,
                splash_attestation,
                lease_gateway_build,
                lease_book.settings,
                model=resident,
                aliases=entry.aliases if entry is not None else (),
            )

        client_models = _lease_runtime_client_models(host)
        allowed = host.capabilities.allowed_models
        if client_models is not None:
            aliases = CANONICAL_MODEL_ALIASES.intersection(client_models)
            if allowed is not None:
                aliases = aliases.intersection(allowed)
            autoload_models = set(aliases)
        else:
            aliases = (
                CANONICAL_MODEL_ALIASES
                if allowed is None
                else CANONICAL_MODEL_ALIASES.intersection(allowed)
            )
            autoload_models = router_autoload_models(host)
        attestation = await backend.attest_router(set(aliases), check_lease)
        response.headers["Cache-Control"] = "no-store"
        return runtime_body(
            host,
            attestation,
            lease_gateway_build,
            lease_book.settings,
            autoload_models,
            client_models=client_models,
        )

    @router.post("/v1/lease/input-tokens", response_model=None)
    async def lease_input_tokens(
        http_request: Request, response: Response
    ) -> dict[str, object] | JSONResponse:
        host, backend, active_engine, check_lease = _lease_runtime_target(http_request)
        try:
            payload = ChatCompletionRequest.model_validate_json(await http_request.body())
        except ValidationError:
            return error_response(
                400, "invalid chat completion payload", "invalid_request_error", "invalid_request"
            )
        check_lease()
        allowed = host.capabilities.allowed_models
        if active_engine == "splash" and isinstance(backend, SplashTokenCounter):
            if allowed is not None and payload.model not in allowed:
                raise ModelNotAvailableError(
                    "requested model is not enabled for lease runtime on the leased node"
                )
            state = client_nodes.get(host.host_id)
            entry = (
                state.capabilities.find_model(payload.model)
                if state is not None and state.capabilities is not None
                else None
            )
            if entry is not None and entry.engine == "splash" and entry.weights_present:
                canonical_model = entry.id
            elif (
                state is not None
                and state.status is not None
                and payload.model == state.status.active_model
            ):
                canonical_model = payload.model
            else:
                raise ModelNotAvailableError(
                    "requested model is not enabled for lease runtime on the leased node"
                )
            _, resident = await _attest_splash(host, backend, check_lease)
            if resident not in (canonical_model, payload.model):
                return error_response(
                    409,
                    "requested model is not resident on the leased splash node",
                    "invalid_request_error",
                    "model_not_resident",
                )
            count = await backend.count_splash_input_tokens(payload, canonical_model, check_lease)
            response.headers["Cache-Control"] = "no-store"
            return {"host_id": host.host_id, "model": payload.model, "input_tokens": count}

        client_models = _lease_runtime_client_models(host)
        if (
            payload.model not in CANONICAL_MODEL_ALIASES
            or (allowed is not None and payload.model not in allowed)
            or (client_models is not None and payload.model not in client_models)
        ):
            raise ModelNotAvailableError(
                "requested model is not enabled for lease runtime on the leased node"
            )
        try:
            count = await backend.count_input_tokens(payload, check_lease)
        except ModelNotResidentError as exc:
            return error_response(409, str(exc), "invalid_request_error", "model_not_resident")
        response.headers["Cache-Control"] = "no-store"
        return {"host_id": host.host_id, "model": payload.model, "input_tokens": count}

    return router
