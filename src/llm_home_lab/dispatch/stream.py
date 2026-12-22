"""The tail of a streamed chat: the backend's chunks as server-sent events, and what the chat's
end records about its node."""

import asyncio
import json
import time
import uuid
from collections.abc import AsyncGenerator, AsyncIterator, Callable
from datetime import UTC, datetime
from typing import Any

from llm_home_lab.backends.base import (
    BackendChunk,
    BackendConnectionError,
    BackendError,
    ChatBackend,
    extract_cached_tokens,
    is_loading_response_error,
)
from llm_home_lab.backends.http_stream import closing_chunks
from llm_home_lab.chat.models import ChatCompletionRequest
from llm_home_lab.dispatch.outcomes import (
    completion_is_healthy,
    log_backend_request_rejection,
    log_completion_usage,
    request_rejection,
)
from llm_home_lab.health.monitor import HealthMonitor
from llm_home_lab.observability.activity_log import ActivityStatus
from llm_home_lab.observability.completion_log import CompletionLog
from llm_home_lab.observability.metrics import MetricsRegistry


async def noting_first_output(
    chunks: AsyncIterator[BackendChunk], output_seen: asyncio.Event
) -> AsyncIterator[BackendChunk]:
    """Pass chunks through and set ``output_seen`` at the first one a caller would see."""
    async with closing_chunks(chunks) as inner:
        async for chunk in inner:
            if chunk.content or chunk.tool_calls or chunk.finish_reason is not None:
                output_seen.set()
            yield chunk


async def stream_chunks(
    backend: ChatBackend,
    request: ChatCompletionRequest,
    metrics_registry: MetricsRegistry,
    completion_log: CompletionLog,
    health_of: Callable[[], HealthMonitor],
    backend_id: str,
    *,
    router_mode: bool = False,
    backend_model: str | None = None,
    health_clock: Callable[[], datetime] | None = None,
    on_activity_finish: Callable[[ActivityStatus], None] | None = None,
    request_id: str = "",
) -> AsyncGenerator[str, None]:
    def _health_now() -> datetime:
        if health_clock is None:
            return datetime.now(UTC)
        return health_clock()

    completion_id = f"chatcmpl-{uuid.uuid4().hex}"
    created = int(time.time())
    usage: dict[str, Any] | None = None
    saw_content = False
    saw_tool_calls = False
    last_finish_reason: str | None = None
    emitted = False

    def _finish_activity(status: ActivityStatus) -> None:
        if on_activity_finish is not None:
            on_activity_finish(status)

    stream_start = time.perf_counter()
    try:
        try:
            backend_request = (
                request
                if backend_model is None
                else request.model_copy(update={"model": backend_model})
            )
            async with closing_chunks(backend.stream(backend_request)) as chunks:
                async for chunk in chunks:
                    if chunk.usage is not None:
                        usage = chunk.usage
                    if chunk.content and chunk.content.strip():
                        saw_content = True
                    if chunk.tool_calls:
                        saw_tool_calls = True
                    if chunk.finish_reason is not None:
                        last_finish_reason = chunk.finish_reason
                    if not (chunk.content or chunk.tool_calls) and chunk.finish_reason is None:
                        # Usage-only chunks update metrics without producing a client delta.
                        continue

                    delta: dict[str, object] = {"role": "assistant", "content": chunk.content}
                    if chunk.tool_calls:
                        delta["tool_calls"] = chunk.tool_calls
                    payload = {
                        "id": completion_id,
                        "object": "chat.completion.chunk",
                        "created": created,
                        "model": request.model,
                        "choices": [
                            {
                                "index": 0,
                                "delta": delta,
                                "finish_reason": chunk.finish_reason,
                            }
                        ],
                    }
                    yield f"data: {json.dumps(payload)}\n\n"
                    emitted = True
        except BackendError as exc:
            if router_mode:
                if is_loading_response_error(exc):
                    health_of().release_model_trial(backend_id, request.model)
                elif isinstance(exc, BackendConnectionError):
                    if health_of().has_model_trial(backend_id, request.model):
                        health_of().record_model_probe(
                            backend_id, request.model, healthy=False, at=_health_now()
                        )
                    else:
                        health_of().release_model_trial(backend_id, request.model)
                        health_of().record_probe(backend_id, healthy=False, at=_health_now())
                elif request_rejection(exc) is None:
                    health_of().record_model_probe(
                        backend_id, request.model, healthy=False, at=_health_now()
                    )
            if emitted:
                rejection = request_rejection(exc)
                if rejection is not None:
                    _, message, code = rejection
                    error_type = "invalid_request_error"
                    log_backend_request_rejection(request_id, backend_id, request.model, code)
                else:
                    message = str(exc)
                    code = "backend_unavailable"
                    error_type = "backend_error"
                _finish_activity("failed")
                error_payload = {"error": {"message": message, "type": error_type, "code": code}}
                yield f"data: {json.dumps(error_payload)}\n\n"
                yield "data: [DONE]\n\n"
                return
            _finish_activity(
                "loading" if router_mode and is_loading_response_error(exc) else "failed"
            )
            raise

        stream_latency_ms = (time.perf_counter() - stream_start) * 1000
        is_healthy_completion = completion_is_healthy(
            saw_content, saw_tool_calls, last_finish_reason
        )
        if usage is not None:
            prompt_tokens = int(usage.get("prompt_tokens") or 0)
            completion_tokens = int(usage.get("completion_tokens") or 0)
            cached_tokens = extract_cached_tokens(usage)
            metrics_registry.record_token_usage(
                backend_id,
                prompt_tokens,
                completion_tokens,
                datetime.now(UTC),
                model=request.model,
                cached_tokens=cached_tokens,
            )
            log_completion_usage(
                request_id,
                backend_id,
                request.model,
                prompt_tokens,
                completion_tokens,
                cached_tokens,
            )
            if is_healthy_completion:
                metrics_registry.record_host_completion(
                    backend_id,
                    stream_latency_ms,
                    prompt_tokens,
                    completion_tokens,
                    datetime.now(UTC),
                    model=request.model,
                )
        if is_healthy_completion:
            completion_log.record(backend_id, datetime.now(UTC), model=request.model)
        if router_mode:
            health_of().record_model_probe(
                backend_id, request.model, healthy=is_healthy_completion, at=_health_now()
            )
        else:
            health_of().record_probe(backend_id, healthy=is_healthy_completion, at=_health_now())

        _finish_activity("completed" if is_healthy_completion else "failed")
        yield "data: [DONE]\n\n"
    finally:
        if router_mode and health_of().has_model_trial(backend_id, request.model):
            health_of().release_model_trial(backend_id, request.model)
