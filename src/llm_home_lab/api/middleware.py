"""The gateway's HTTP middleware: the access log and request metrics, API key and node token
checks, and the lease path rewrite."""

import hmac
import logging
import time
import uuid
from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, datetime

from fastapi import FastAPI, Request, Response
from starlette.routing import BaseRoute, Match
from starlette.types import Receive, Scope

from llm_home_lab.api.errors import error_response
from llm_home_lab.leases.path import rewrite_lease_path
from llm_home_lab.observability.metrics import MetricsRegistry
from llm_home_lab.security.key_store import ApiKeyStore, Authorization

access_logger = logging.getLogger("llm_home_lab.access")
audit_logger = logging.getLogger("llm_home_lab.audit")

AUTH_EXEMPT_PATHS = {"/health/live", "/health/ready"}

METRICS_PATH = "/metrics"

UNMATCHED_ROUTE = "unmatched"


def _route_template(routes: Sequence[BaseRoute], scope: Scope) -> str:
    """The path template of the route serving ``scope``, such as ``/v1/nodes/{host_id}``.

    Chosen as Starlette's router chooses: the first full match, else the first match on path
    alone (a 405). Keying request metrics by it keeps one series per route, however many
    node ids or other path values callers send.
    """
    partial: str | None = None
    for route in routes:
        match, _ = route.matches(scope)
        template = getattr(route, "path_format", UNMATCHED_ROUTE)
        if match is Match.FULL:
            return str(template)
        if match is Match.PARTIAL and partial is None:
            partial = str(template)
    return partial or UNMATCHED_ROUTE


def install_request_log(app: FastAPI, metrics_registry: MetricsRegistry) -> None:
    @app.middleware("http")
    async def log_requests(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        request_id = request.headers.get("x-request-id") or uuid.uuid4().hex
        request.state.request_id = request_id
        start = time.perf_counter()

        response = await call_next(request)

        latency_ms = (time.perf_counter() - start) * 1000
        response.headers["X-Request-ID"] = request_id
        access_logger.info(
            "request_id=%s method=%s path=%s status=%d latency_ms=%.2f",
            request_id,
            request.method,
            request.url.path,
            response.status_code,
            latency_ms,
        )
        metrics_registry.record_request(
            _route_template(app.router.routes, request.scope),
            response.status_code,
            latency_ms,
            datetime.now(UTC),
        )
        return response


def install_auth(
    app: FastAPI,
    *,
    key_store: ApiKeyStore | None,
    auth_enabled: bool,
    node_token: str | None,
    metrics_token: str | None,
) -> None:
    @app.middleware("http")
    async def enforce_auth(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        path = request.url.path
        # Only POST: PATCH and DELETE on this path edit or remove a node whose id is "announce"
        # and go through the API-key checks below like any other node.
        if (
            request.method == "POST"
            and path == "/v1/nodes/announce"
            and (auth_enabled or node_token is not None)
        ):
            auth_header = request.headers.get("authorization", "")
            token = (
                auth_header.removeprefix("Bearer ") if auth_header.startswith("Bearer ") else None
            )
            node_ok = (
                token is not None
                and node_token is not None
                and hmac.compare_digest(token.encode(), node_token.encode())
            )
            if node_ok:
                audit_logger.info(
                    "client_id=%s method=%s path=%s outcome=%s reason=%s",
                    "node-client",
                    request.method,
                    path,
                    "allowed",
                    "ok",
                )
                request.state.audit_client_id = "node-client"
                return await call_next(request)
            # An API key is never an announce credential, whatever its role or prefixes. The key
            # store loaded at startup is consulted only to name a recognized key's client in the
            # audit line.
            identity = (
                key_store.authenticate(token, datetime.now(UTC))
                if key_store is not None and token is not None
                else None
            )
            if token is None:
                reason = "missing_token"
            elif identity is None:
                reason = "invalid_token"
            else:
                reason = "path_not_allowed"
            audit_logger.info(
                "client_id=%s method=%s path=%s outcome=%s reason=%s",
                identity.client_id if identity is not None else "unknown",
                request.method,
                path,
                "blocked",
                reason,
            )
            return error_response(
                403,
                "missing or invalid bearer token",
                "invalid_request_error",
                "invalid_bearer",
            )

        if not auth_enabled:
            return await call_next(request)
        assert key_store is not None  # enforced by the create_app entry check

        if path in AUTH_EXEMPT_PATHS:
            return await call_next(request)

        auth_header = request.headers.get("authorization", "")
        token = auth_header.removeprefix("Bearer ") if auth_header.startswith("Bearer ") else None

        if (
            path == METRICS_PATH
            and metrics_token is not None
            and token is not None
            and hmac.compare_digest(token.encode(), metrics_token.encode())
        ):
            audit_logger.info(
                "client_id=%s method=%s path=%s outcome=%s reason=%s",
                "metrics-scraper",
                request.method,
                path,
                "allowed",
                "ok",
            )
            return await call_next(request)

        identity = key_store.authenticate(token, datetime.now(UTC)) if token else None

        if identity is None:
            reason = "missing_token" if token is None else "invalid_token"
            audit_logger.info(
                "client_id=%s method=%s path=%s outcome=%s reason=%s",
                "unknown",
                request.method,
                path,
                "blocked",
                reason,
            )
            return error_response(
                401, "missing or invalid API key", "invalid_request_error", reason
            )

        authorization = key_store.authorize(identity, request.method, path)
        if authorization is not Authorization.ALLOWED:
            audit_logger.info(
                "client_id=%s method=%s path=%s outcome=%s reason=%s",
                identity.client_id,
                request.method,
                path,
                "blocked",
                authorization.value,
            )
            message = (
                "client is not authorized for this path"
                if authorization is Authorization.PATH_NOT_ALLOWED
                else "client role is not authorized for this method and path"
            )
            return error_response(403, message, "invalid_request_error", authorization.value)

        audit_logger.info(
            "client_id=%s method=%s path=%s outcome=%s reason=%s",
            identity.client_id,
            request.method,
            path,
            "allowed",
            "ok",
        )
        return await call_next(request)


class LeasePathMiddleware:
    """Outermost on purpose: auth and routing see the path with the token removed."""

    def __init__(self, app: Callable[..., Awaitable[None]]) -> None:
        self._app = app

    async def __call__(
        self,
        scope: dict[str, object],
        receive: Receive,
        send: Callable[[object], Awaitable[None]],
    ) -> None:
        if scope.get("type") == "http":
            rewrite_lease_path(scope)
            path = scope.get("path")
            if isinstance(path, str) and path.startswith("/lease/"):
                await Response(status_code=404)(scope, receive, send)
                return
        await self._app(scope, receive, send)
