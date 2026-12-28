import pytest
from test_activity_endpoint import FakeBackend, _client_for

from llm_home_lab.backends.base import BackendChunk, BackendConnectionError

HEADERS = {
    "X-Client": "facts-service",
    "X-LLM-Origin": "dev:my-branch",
    "X-LLM-Task": "translate_fact #1",
}


def _chat(client, *, stream=False, headers=HEADERS):
    return client.post(
        "/v1/chat/completions",
        json={"model": "m", "messages": [{"role": "user", "content": "x"}], "stream": stream},
        headers=headers,
    )


@pytest.mark.parametrize("stream", [False, True])
def test_a_running_chat_is_listed_with_its_sender_and_leaves_when_it_ends(stream):
    seen = {}

    class LookingBackend(FakeBackend):
        def _look(self):
            seen["traffic"] = client.get("/v1/traffic").json()
            seen["node"] = client.get("/v1/nodes").json()["nodes"][0]

        async def complete(self, request):
            import anyio

            await anyio.to_thread.run_sync(self._look)
            return await super().complete(request)

        async def stream(self, request):
            import anyio

            await anyio.to_thread.run_sync(self._look)
            yield BackendChunk(content="Hi", finish_reason="stop")

    client = _client_for(LookingBackend())

    response = _chat(client, stream=stream)

    assert response.status_code == 200
    [active] = seen["traffic"]["active"]
    assert active["client"] == "facts-service"
    assert active["origin"] == "dev:my-branch"
    assert active["task"] == "translate_fact #1"
    assert (active["node"], active["slot"], active["ended_at"]) == ("fake-backend", 1, None)
    assert seen["node"]["in_flight_by_origin"] == [
        {"client": "facts-service", "origin": "dev:my-branch", "model": "m", "in_flight": 1}
    ]
    after = client.get("/v1/traffic").json()
    assert after["active"] == []
    assert [entry["task"] for entry in after["ended"]] == ["translate_fact #1"]
    [activity] = client.get("/v1/activity").json()["activity"]
    assert (activity["origin"], activity["task"]) == ("dev:my-branch", "translate_fact #1")


@pytest.mark.parametrize("stream", [False, True])
def test_a_failed_chat_leaves_the_running_list(stream):
    class FailingBackend(FakeBackend):
        async def complete(self, request):
            raise BackendConnectionError("refused")

        async def stream(self, request):
            raise BackendConnectionError("refused")
            yield BackendChunk(content="", finish_reason=None)

    client = _client_for(FailingBackend())

    _chat(client, stream=stream)

    traffic = client.get("/v1/traffic").json()
    assert traffic["active"] == []
    assert len(traffic["ended"]) == 1


def test_a_chat_without_the_headers_has_no_origin_or_task():
    client = _client_for(FakeBackend())

    _chat(client, headers={})

    [entry] = client.get("/v1/traffic").json()["ended"]
    assert (entry["origin"], entry["task"]) == (None, None)


@pytest.mark.parametrize("ended_within_s", [-1, 601])
def test_traffic_rejects_an_out_of_range_window(ended_within_s):
    client = _client_for(FakeBackend())

    response = client.get("/v1/traffic", params={"ended_within_s": ended_within_s})

    assert response.status_code == 400
