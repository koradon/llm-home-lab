"""Reasoning passes between a caller and a client-managed node (GitHub issue 239).

A caller that asks for reasoning gets the node's ``reasoning_content`` and can send it back in
the history. The replies are recordings of a real llama-server (``fixtures/llama_server``).
When a chat that lost its reply may still be sent again is tested in ``test_chat_resend.py``.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from test_client_discovery import FakeNodeClientServer, _announce_all, _chat, _make_gateway

from llm_home_lab.backends.base import ChatBackend
from llm_home_lab.backends.client import NodeClientBackend
from llm_home_lab.backends.llamaserver import LlamaCPPServerBackend
from llm_home_lab.backends.lmstudio import LMStudioBackend
from llm_home_lab.chat.models import ChatCompletionRequest

URL = "http://node-a.example:8081"
MODEL = "gemma-4-e4b"
RECORDINGS = Path(__file__).parent / "fixtures" / "llama_server"
TOOL_CALL = {
    "id": "call_weather",
    "type": "function",
    "function": {"name": "get_weather", "arguments": '{"city": "Gdansk"}'},
}
HISTORY: list[dict[str, Any]] = [
    {"role": "user", "content": "Weather in Gdansk?"},
    {
        "role": "assistant",
        "content": None,
        "tool_calls": [TOOL_CALL],
        "reasoning_content": "I need the tool.\n",
    },
    {"role": "tool", "content": "12 C, rain", "tool_call_id": "call_weather"},
    {"role": "assistant", "content": "Rain, 12 C.", "reasoning_content": " Read the result."},
    {"role": "user", "content": "Do I need an umbrella?"},
]


class _RecordedNode(FakeNodeClientServer):
    """A client node that answers every chat with a recorded reply."""

    def __init__(self, recording: str) -> None:
        super().__init__()
        self.reply = (RECORDINGS / f"{recording}.sse").read_bytes()

    def _handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/chat/completions":
            return httpx.Response(
                200, content=self.reply, headers={"content-type": "text/event-stream"}
            )
        return super()._handle(request)


def _events(body: str) -> list[dict[str, Any]]:
    return [
        json.loads(line.removeprefix("data: "))
        for line in body.splitlines()
        if line.startswith("data: {")
    ]


def _ask(tmp_path: Path, node: FakeNodeClientServer, body: dict[str, Any]) -> httpx.Response:
    client, _ = _make_gateway(tmp_path, {URL: node})
    with client:
        _announce_all(client, {URL: node})
        return client.post("/v1/chat/completions", json=body)


RECORDED = pytest.mark.parametrize(
    "recording", ["gemma-4-e4b-thinking", "gemma-4-e4b-thinking-tool-call"]
)


@RECORDED
def test_a_streaming_caller_gets_every_reasoning_and_answer_delta_in_node_order(
    tmp_path: Path, recording: str
) -> None:
    node = _RecordedNode(recording)
    sent = [
        (choice["delta"], choice["finish_reason"])
        for event in _events(node.reply.decode())
        for choice in event["choices"]
        if set(choice["delta"]) != {"role", "content"}
    ]

    response = _ask(tmp_path, node, _chat(MODEL, stream=True))

    received = [event["choices"][0] for event in _events(response.text)]
    assert any("reasoning_content" in delta for delta, _ in sent)
    assert [(choice["delta"], choice["finish_reason"]) for choice in received] == [
        ({"role": "assistant", "content": ""} | delta, finish_reason)
        for delta, finish_reason in sent
    ]
    assert response.text.endswith("data: [DONE]\n\n")


def test_a_non_streaming_caller_gets_the_reasoning_beside_an_unchanged_answer(
    tmp_path: Path,
) -> None:
    node = _RecordedNode("gemma-4-e4b-thinking")

    body = _ask(tmp_path, node, _chat(MODEL)).json()

    message = body["choices"][0]["message"]
    reasoning = message.pop("reasoning_content")
    assert reasoning.startswith("1.  **Start time:** 9:40\n2.  **End time:** 12:05\n")
    assert reasoning.endswith("5.  **Format the answer:** One short sentence.")
    assert message == {"role": "assistant", "content": "The trip is 2 hours and 25 minutes long."}
    assert body["choices"][0]["finish_reason"] == "stop"
    assert body["usage"] == {"prompt_tokens": 52, "completion_tokens": 166, "total_tokens": 218}


def test_a_non_streaming_caller_gets_the_reasoning_beside_a_tool_call(tmp_path: Path) -> None:
    node = _RecordedNode("gemma-4-e4b-thinking-tool-call")

    body = _ask(tmp_path, node, _chat(MODEL)).json()

    choice = body["choices"][0]
    assert choice["message"]["reasoning_content"].startswith("1. **Analyze the user's request:**")
    assert choice["message"]["content"] is None
    assert [call["function"] for call in choice["message"]["tool_calls"]] == [
        {"name": "get_weather", "arguments": '{"city":"Gdansk"}'}
    ]
    assert choice["finish_reason"] == "tool_calls"


@pytest.mark.parametrize("stream", [False, True], ids=["non-streaming", "streaming"])
def test_a_reply_without_reasoning_gets_no_new_field(tmp_path: Path, stream: bool) -> None:
    response = _ask(tmp_path, FakeNodeClientServer(), _chat(MODEL, stream=stream))

    body = _events(response.text)[0] if stream else response.json()
    assert body["choices"][0]["delta" if stream else "message"] == {
        "role": "assistant",
        "content": "hello from client",
    }


def test_reasoning_in_the_history_reaches_the_node_as_the_caller_sent_it(tmp_path: Path) -> None:
    node = FakeNodeClientServer()

    response = _ask(tmp_path, node, _chat(MODEL) | {"messages": HISTORY})

    assert response.status_code == 200
    assert node.chat_calls[-1]["messages"] == HISTORY


def test_a_null_reasoning_field_in_the_history_is_not_sent_to_the_node(tmp_path: Path) -> None:
    node = FakeNodeClientServer()
    answer = {"role": "assistant", "content": "Rain, 12 C."}
    question = {"role": "user", "content": "Do I need an umbrella?"}

    _ask(
        tmp_path,
        node,
        _chat(MODEL) | {"messages": [answer | {"reasoning_content": None}, question]},
    )

    assert node.chat_calls[-1]["messages"] == [answer, question]


@pytest.mark.parametrize("backend_type", [LMStudioBackend, LlamaCPPServerBackend])
async def test_other_nodes_get_the_history_without_reasoning(
    backend_type: type[LMStudioBackend] | type[LlamaCPPServerBackend],
) -> None:
    posted: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json={"data": [{"id": MODEL}]})
        posted.append(json.loads(request.content))
        return httpx.Response(200, content=b"data: [DONE]\n\n")

    backend: ChatBackend = backend_type(
        base_url="http://other.example", timeout=5.0, transport=httpx.MockTransport(handler)
    )

    await backend.complete(
        ChatCompletionRequest.model_validate(_chat(MODEL) | {"messages": HISTORY})
    )

    assert posted[-1]["messages"] == [
        {key: value for key, value in message.items() if key != "reasoning_content"}
        for message in HISTORY
    ]


async def test_a_client_nodes_token_count_covers_the_reasoning_the_chat_sends() -> None:
    rendered: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/models":
            return httpx.Response(
                200, json={"data": [{"id": MODEL, "status": {"value": "loaded"}}]}
            )
        if request.url.path == "/props":
            return httpx.Response(200, json={"model_alias": MODEL, "is_sleeping": False})
        if request.url.path == "/apply-template":
            rendered.append(json.loads(request.content))
            return httpx.Response(200, json={"prompt": "<bos>rendered"})
        assert request.url.path == "/tokenize"
        return httpx.Response(200, json={"tokens": [2, 7, 9]})

    backend = NodeClientBackend(base_url=URL, timeout=5.0, transport=httpx.MockTransport(handler))

    await backend.count_input_tokens(
        ChatCompletionRequest.model_validate(_chat(MODEL) | {"messages": HISTORY}), lambda: None
    )

    assert rendered[-1]["messages"] == HISTORY
