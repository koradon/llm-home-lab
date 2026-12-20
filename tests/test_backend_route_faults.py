"""Which transport failures prove no chat byte left, so another route may carry the chat.

Source: issue 137, "ConnectError or ConnectTimeout on LAN falls back; PoolTimeout does not".
"""

from __future__ import annotations

from collections.abc import Callable

import httpx
import pytest

from llm_home_lab.backends.base import (
    BackendConnectTimeoutError,
    BackendError,
    BackendTimeoutError,
    BackendUnreachableError,
    is_route_fault,
)
from llm_home_lab.backends.client import NodeClientBackend
from llm_home_lab.backends.llamaserver import LlamaCPPServerBackend
from llm_home_lab.backends.lmstudio import LMStudioBackend
from llm_home_lab.chat.models import ChatCompletionRequest, Message

URL = "http://192.168.1.20:8081"


def _request() -> ChatCompletionRequest:
    return ChatCompletionRequest(model="m", messages=[Message(role="user", content="Hi")])


def _backends(transport: httpx.MockTransport) -> list[object]:
    return [
        NodeClientBackend(URL, timeout=5.0, transport=transport),
        LMStudioBackend(URL, timeout=5.0, transport=transport),
        LlamaCPPServerBackend(URL, timeout=5.0, transport=transport),
    ]


def _raising(error: Callable[[httpx.Request], Exception]) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        raise error(request)

    return httpx.MockTransport(handler)


async def _failure_of(transport: httpx.MockTransport) -> list[BackendError]:
    failures = []
    for backend in _backends(transport):
        with pytest.raises(BackendError) as caught:
            await backend.complete(_request())  # type: ignore[attr-defined]
        failures.append(caught.value)
    return failures


async def test_refused_connections_are_a_route_fault_on_every_adapter() -> None:
    transport = _raising(lambda r: httpx.ConnectError("refused", request=r))

    failures = await _failure_of(transport)

    assert all(isinstance(f, BackendUnreachableError) for f in failures)
    assert all(is_route_fault(f) for f in failures)


async def test_connect_timeouts_are_a_route_fault_on_every_adapter() -> None:
    transport = _raising(lambda r: httpx.ConnectTimeout("slow", request=r))

    failures = await _failure_of(transport)

    assert all(isinstance(f, BackendConnectTimeoutError) for f in failures)
    assert all(is_route_fault(f) for f in failures)


async def test_a_pool_timeout_is_not_a_route_fault_on_any_adapter() -> None:
    transport = _raising(lambda r: httpx.PoolTimeout("no free connection", request=r))

    failures = await _failure_of(transport)

    assert all(isinstance(f, BackendTimeoutError) for f in failures)
    assert not any(is_route_fault(f) for f in failures)


async def test_a_failure_after_the_connection_opened_is_not_a_route_fault() -> None:
    transport = _raising(lambda r: httpx.ReadError("reset", request=r))

    failures = await _failure_of(transport)

    assert not any(is_route_fault(f) for f in failures)


async def test_a_connect_timeout_after_an_attempt_that_connected_is_not_a_route_fault() -> None:
    attempts = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise httpx.ReadError("reset after the request was sent", request=request)
        raise httpx.ConnectTimeout("slow", request=request)

    transport = httpx.MockTransport(handler)
    failures = []
    for backend in (
        LMStudioBackend(URL, timeout=5.0, transport=transport),
        LlamaCPPServerBackend(URL, timeout=5.0, transport=transport),
    ):
        attempts["n"] = 0
        with pytest.raises(BackendError) as caught:
            await backend.complete(_request())
        failures.append(caught.value)

    assert not any(is_route_fault(f) for f in failures)
