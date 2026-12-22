"""The gateway's error answers, and the HTTP status each domain error maps to."""

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from llm_home_lab.backends.base import (
    BackendDeliveryUncertainError,
    BackendError,
    BackendTimeoutError,
)
from llm_home_lab.dispatch.errors import (
    ModelCapacityExceededError,
    ModelLoadingError,
    ModelNotAvailableError,
)
from llm_home_lab.leases.models import (
    LeaseEndedError,
    LeaseInvalidError,
    LeaseNotFoundError,
    LeaseNotHeldError,
    LeaseRefusedError,
)
from llm_home_lab.registry.models import HostNotRegisteredError
from llm_home_lab.routing.models import NoAvailableBackendError
from llm_home_lab.scheduling.queue import QueueFullError

QUEUE_FULL_RETRY_AFTER_S = 5


def error_response(
    status_code: int, message: str, error_type: str, code: str, **extra: object
) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content={"error": {"message": message, "type": error_type, "code": code, **extra}},
    )


def install_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(RequestValidationError)
    async def on_validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
        # Drop "input" and "ctx": request bodies may carry credentials (for
        # example a typed node address URL), and this response must not echo
        # submitted values back.
        errors = [
            {key: item for key, item in err.items() if key not in ("input", "ctx")}
            for err in exc.errors()
        ]
        return error_response(400, str(errors), "invalid_request_error", "invalid_request")

    @app.exception_handler(BackendTimeoutError)
    async def on_backend_timeout(request: Request, exc: BackendTimeoutError) -> JSONResponse:
        return error_response(504, str(exc), "backend_error", "backend_timeout")

    @app.exception_handler(BackendDeliveryUncertainError)
    async def on_backend_delivery_uncertain(
        request: Request, exc: BackendDeliveryUncertainError
    ) -> JSONResponse:
        return error_response(502, str(exc), "backend_error", "backend_delivery_uncertain")

    @app.exception_handler(BackendError)
    async def on_backend_error(request: Request, exc: BackendError) -> JSONResponse:
        return error_response(503, str(exc), "backend_error", "backend_unavailable")

    @app.exception_handler(NoAvailableBackendError)
    async def on_no_available_backend(
        request: Request, exc: NoAvailableBackendError
    ) -> JSONResponse:
        return error_response(503, str(exc), "backend_error", "no_available_backend")

    @app.exception_handler(HostNotRegisteredError)
    async def on_host_not_registered(request: Request, exc: HostNotRegisteredError) -> JSONResponse:
        return error_response(404, str(exc), "invalid_request_error", "host_not_registered")

    @app.exception_handler(ModelNotAvailableError)
    async def on_model_not_available(request: Request, exc: ModelNotAvailableError) -> JSONResponse:
        return error_response(400, str(exc), "invalid_request_error", "model_not_available")

    @app.exception_handler(ModelCapacityExceededError)
    async def on_model_capacity_exceeded(
        request: Request, exc: ModelCapacityExceededError
    ) -> JSONResponse:
        return error_response(503, str(exc), "backend_error", "model_capacity_exceeded")

    @app.exception_handler(ModelLoadingError)
    async def on_model_loading(request: Request, exc: ModelLoadingError) -> JSONResponse:
        return JSONResponse(
            status_code=503,
            headers={"Retry-After": str(exc.retry_after_s)},
            content={
                "error": {
                    "message": str(exc),
                    "type": "backend_error",
                    "code": "model_loading",
                }
            },
        )

    @app.exception_handler(QueueFullError)
    async def on_queue_full(request: Request, exc: QueueFullError) -> JSONResponse:
        return JSONResponse(
            status_code=429,
            headers={"Retry-After": str(QUEUE_FULL_RETRY_AFTER_S)},
            content={
                "error": {
                    "message": str(exc),
                    "type": "rate_limit_error",
                    "code": "queue_full",
                }
            },
        )

    @app.exception_handler(LeaseRefusedError)
    async def on_lease_refused(request: Request, exc: LeaseRefusedError) -> JSONResponse:
        extra: dict[str, object] = {}
        if exc.reason is not None:
            extra = {"reason": exc.reason, "waitable": exc.waitable}
        return error_response(409, str(exc), "invalid_request_error", "lease_refused", **extra)

    @app.exception_handler(LeaseInvalidError)
    async def on_lease_invalid(request: Request, exc: LeaseInvalidError) -> JSONResponse:
        return error_response(400, str(exc), "invalid_request_error", "lease_invalid")

    @app.exception_handler(LeaseNotHeldError)
    async def on_lease_not_held(request: Request, exc: LeaseNotHeldError) -> JSONResponse:
        return error_response(403, str(exc), "invalid_request_error", "lease_not_held")

    @app.exception_handler(LeaseEndedError)
    async def on_lease_ended(request: Request, exc: LeaseEndedError) -> JSONResponse:
        return error_response(409, str(exc), "invalid_request_error", "lease_ended")

    @app.exception_handler(LeaseNotFoundError)
    async def on_lease_not_found(request: Request, exc: LeaseNotFoundError) -> JSONResponse:
        return error_response(404, str(exc), "invalid_request_error", "lease_not_found")
