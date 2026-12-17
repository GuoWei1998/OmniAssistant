import asyncio
import json

import httpx
import pytest
from helpers import Approval

from omniassistant.bootstrap import build_engine
from omniassistant.contracts.messages import Message, ModelRequest
from omniassistant.contracts.requests import TaskIntent
from omniassistant.contracts.runs import RunConfig
from omniassistant.errors import ModelError
from omniassistant.services.api.deepseek import DeepSeekProvider, retry_delay
from omniassistant.sessions.transcript import Session
from omniassistant.tools import coding_tools


def test_real_adapter_tool_round_trip_with_mock_http(tmp_path):
    (tmp_path / "hello.txt").write_text("hello adapter")
    requests = []

    def handler(request):
        body = json.loads(request.content)
        requests.append(body)
        assert str(request.url) == "https://api.deepseek.com/v1/chat/completions"
        assert request.headers["authorization"] == "Bearer test-key"
        assert body["stream"] is False
        assert body["thinking"] == {"type": "enabled"}
        if len(requests) == 1:
            assert len(body["tools"]) == 4
            message = {
                "role": "assistant",
                "content": None,
                "reasoning_content": "read file",
                "tool_calls": [
                    {
                        "id": "read",
                        "type": "function",
                        "function": {"name": "read_file", "arguments": '{"path":"hello.txt"}'},
                    }
                ],
            }
            finish = "tool_calls"
        else:
            previous = body["messages"][-2]
            assert previous["reasoning_content"] == "read file"
            assert previous["tool_calls"][0]["id"] == "read"
            assert body["messages"][-1]["tool_call_id"] == "read"
            assert "hello adapter" in body["messages"][-1]["content"]
            message, finish = {"role": "assistant", "content": "Read hello adapter."}, "stop"
        return httpx.Response(
            200,
            json={
                "choices": [{"message": message, "finish_reason": finish}],
                "usage": {
                    "prompt_tokens": 100,
                    "completion_tokens": 20,
                    "prompt_cache_hit_tokens": 40,
                },
            },
        )

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            provider = DeepSeekProvider(
                "test-key", "https://api.deepseek.com/v1", client=client, thinking=True
            )
            result = await build_engine(provider, coding_tools(), Approval()).submit(
                Session(tmp_path), TaskIntent("Read hello.txt", RunConfig())
            )
        assert result.status == "completed"
        assert result.usage.input == 200
        assert result.usage.cache_hit == 80
        assert "test-key" not in open(result.log_path).read()

    asyncio.run(scenario())


@pytest.mark.parametrize("status,retryable", [(401, False), (429, True), (503, True), (400, False)])
def test_http_error_classification(status, retryable):
    async def scenario():
        transport = httpx.MockTransport(
            lambda request: httpx.Response(
                status, headers={"Retry-After": "2"}, json={"error": {"message": "private detail"}}
            )
        )
        async with httpx.AsyncClient(transport=transport) as client:
            provider = DeepSeekProvider("key", client=client)
            with pytest.raises(ModelError) as failure:
                await provider.complete(
                    ModelRequest("deepseek-flash", (Message("user", "hi"),), (), 100)
                )
        assert failure.value.retryable is retryable
        assert failure.value.retry_after_s == (0 if status == 401 else 2)
        assert "private detail" not in str(failure.value)
        if status == 401:
            assert failure.value.code == "authentication"
            assert "platform.deepseek.com" in str(failure.value)
            assert "OMNIASSISTANT_API_KEY" in str(failure.value)

    asyncio.run(scenario())


def test_context_error_and_malformed_response():
    async def scenario():
        replies = iter(
            [
                httpx.Response(400, json={"error": {"code": "context_length_exceeded"}}),
                httpx.Response(200, json={"choices": []}),
            ]
        )
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(lambda request: next(replies))
        ) as client:
            provider = DeepSeekProvider("key", client=client)
            for expected in ("context_budget", "protocol"):
                with pytest.raises(ModelError) as failure:
                    await provider.complete(ModelRequest("deepseek-flash", (), (), 100))
                assert failure.value.code == expected

    asyncio.run(scenario())


def test_retry_after_invalid_value_is_ignored():
    assert retry_delay("not-a-date") == 0
    assert retry_delay("-1") == 0


def test_truncated_tool_call_never_needs_valid_arguments():
    parsed = DeepSeekProvider._parse(
        {
            "choices": [
                {
                    "finish_reason": "length",
                    "message": {
                        "role": "assistant",
                        "tool_calls": [{"function": {"arguments": "{"}}],
                    },
                }
            ]
        }
    )
    assert parsed.finish_reason == "length"
    assert parsed.message.tool_calls == ()
