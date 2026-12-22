"""How a chat's backend answer is judged and logged."""

import json
import logging

from llm_home_lab.backends.base import BackendError, BackendResponseError

# The gateway's log setup sends the "llm_home_lab.api" logger to its own handler at INFO, so the
# chat's request and usage lines keep that name after leaving the HTTP layer.
api_logger = logging.getLogger("llm_home_lab.api")

# A backend uses these when the request itself is unacceptable. Other 4xx stay
# configuration or catalog failures and keep today's 503 mapping.
_REQUEST_REJECTION_STATUSES = frozenset({400, 413, 422})


def request_rejection(exc: BackendError) -> tuple[int, str, str] | None:
    """Return status, message, and backend code when the request itself was refused."""
    if not isinstance(exc, BackendResponseError):
        return None
    if exc.status_code not in _REQUEST_REJECTION_STATUSES:
        return None
    message = exc.body.strip()
    code = "backend_rejected_request"
    try:
        payload = json.loads(exc.body)
    except json.JSONDecodeError:
        payload = None
    error = payload.get("error") if isinstance(payload, dict) else None
    if isinstance(error, dict):
        raw_message = error.get("message")
        raw_code = error.get("code")
        if isinstance(raw_message, str) and raw_message.strip():
            message = raw_message
        if isinstance(raw_code, str) and raw_code.strip():
            code = raw_code
    elif isinstance(error, str) and error.strip():
        message = error
    if not message:
        message = f"backend responded with status {exc.status_code}"
    return exc.status_code, message, code


def log_backend_request_rejection(request_id: str, node: str, model: str, code: str) -> None:
    api_logger.warning(
        "request_id=%s node=%s model=%s backend_code=%s",
        request_id,
        node,
        model,
        code,
    )


def log_completion_usage(
    request_id: str,
    node: str,
    model: str,
    prompt_tokens: int,
    completion_tokens: int,
    cached_tokens: int | None,
) -> None:
    if cached_tokens is not None:
        api_logger.info(
            "request_id=%s node=%s model=%s prompt_tokens=%d completion_tokens=%d cached_tokens=%d",
            request_id,
            node,
            model,
            prompt_tokens,
            completion_tokens,
            cached_tokens,
        )
    else:
        api_logger.info(
            "request_id=%s node=%s model=%s prompt_tokens=%d completion_tokens=%d",
            request_id,
            node,
            model,
            prompt_tokens,
            completion_tokens,
        )


def completion_is_healthy(
    saw_content: bool, saw_tool_calls: bool, finish_reason: str | None
) -> bool:
    return (saw_content and finish_reason == "stop") or (
        saw_tool_calls and finish_reason == "tool_calls"
    )
