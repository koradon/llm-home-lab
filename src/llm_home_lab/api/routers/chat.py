"""The chat completions route: it reads the request's lease, session, id and client, hands
the chat to the dispatch use case, and answers with its outcome."""

import time

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse

from llm_home_lab.api.errors import error_response
from llm_home_lab.api.lifetime import SlotStreamingResponse
from llm_home_lab.chat.models import ChatCompletionRequest
from llm_home_lab.dispatch.dispatch_chat import (
    ChatCall,
    CompletedChat,
    DispatchChat,
    RejectedChat,
)
from llm_home_lab.leases.models import LEASE_HEADER
from llm_home_lab.observability.activity_log import client_label_from_headers, declared_label

SESSION_ID_HEADERS: tuple[str, ...] = ("X-Session-Id", "x-session-affinity")


def _resolve_session_id(request: ChatCompletionRequest, http_request: Request) -> str | None:
    if request.session_id is not None and request.session_id.strip():
        return request.session_id.strip()
    for header in SESSION_ID_HEADERS:
        raw = http_request.headers.get(header)
        if raw is not None and raw.strip():
            return raw.strip()
    return None


def _http_request_id(http_request: Request) -> str:
    stored = getattr(http_request.state, "request_id", None)
    if isinstance(stored, str) and stored:
        return stored
    return http_request.headers.get("x-request-id") or ""


def chat_router(*, dispatch_chat: DispatchChat) -> APIRouter:
    router = APIRouter()

    @router.post("/v1/chat/completions", response_model=None)
    async def chat_completions(
        request: ChatCompletionRequest,
        response: Response,
        http_request: Request,
    ) -> StreamingResponse | JSONResponse | dict[str, object]:
        started = time.perf_counter()
        outcome = await dispatch_chat(
            ChatCall(
                request=request,
                lease_token=http_request.headers.get(LEASE_HEADER),
                session_id=_resolve_session_id(request, http_request),
                request_id=_http_request_id(http_request),
                client_label=client_label_from_headers(
                    x_client=http_request.headers.get("X-Client"),
                    user_agent=http_request.headers.get("user-agent"),
                ),
                origin=declared_label(http_request.headers.get("X-LLM-Origin")),
                task=declared_label(http_request.headers.get("X-LLM-Task")),
                started=started,
            )
        )
        if isinstance(outcome, RejectedChat):
            return error_response(
                outcome.status_code, outcome.message, "invalid_request_error", outcome.code
            )
        if isinstance(outcome, CompletedChat):
            response.headers["X-Backend-Id"] = outcome.node_id
            return outcome.body
        return SlotStreamingResponse(
            outcome.chunks,
            media_type="text/event-stream",
            headers={"X-Backend-Id": outcome.node_id},
        )

    return router
