"""SH DeepSeek output limits at the ACP -> OpenAI SDK HTTP boundary."""

import json

import httpx
import pytest

from box_agent.llm.task_budgets import cap_auxiliary_client
from box_agent.schema import Message
from tests.test_openai_token_limits import TOKEN_ERROR
from tests.test_reasoning_disabled_policy import wire_client
from tests.test_unified_thinking import protocol

MODEL = "deepseek-flash"
BASE = "https://inference.example/v1"


async def send(client, stream, limit=None):
    messages = [Message(role="user", content="hello")]
    if stream:
        events = [event async for event in client.generate_stream(messages, max_output_tokens=limit)]
        assert events[-1].type == "finish"
    else:
        await client.generate(messages, max_output_tokens=limit)


@pytest.mark.parametrize("stream", [False, True])
async def test_private_binding_bounds_only_its_own_model_requests(tmp_path, monkeypatch, stream):
    monkeypatch.setenv("RACCOON_PRIVATE_DEPLOYMENT", "true")
    monkeypatch.setenv("RACCOON_PRIVATE_OFFICE_URL", BASE)
    async with wire_client(model=MODEL) as (base, calls), protocol(tmp_path, base) as (request, state):
        binding = {"source": "builtin", "model": MODEL, "maxTokens": 4096}
        first = state(await request({"llmBinding": binding, "reasoningEffort": "high"})).session_llm
        second = state(await request({"llmBinding": {**binding, "maxTokens": 6144}})).session_llm
        await send(first, stream, 8192)
        await send(first, stream, 512)
        await send(first, stream)
        await send(second, stream, 8192)
        await send(cap_auxiliary_client(first, 1024), stream)
        await send(first.for_model(MODEL, max_output_tokens=8192), stream)
        await send(first.for_model("other", max_output_tokens=8192), stream)
        await send(base, stream, 8192)
        assert [body["max_tokens"] for body in calls] == [4096, 512, 4096, 6144, 1024, 4096, 8192, 8192]


@pytest.mark.parametrize("stream, failure", [
    (False, "parameter"), (True, "parameter"), (False, "502"), (True, "connect"),
])
async def test_retry_keeps_bound_output_limit(tmp_path, monkeypatch, stream, failure):
    monkeypatch.setenv("RACCOON_PRIVATE_DEPLOYMENT", "true")
    monkeypatch.setenv("RACCOON_PRIVATE_OFFICE_URL", BASE)

    def respond(payload):
        if len(calls) == 1:
            if failure == "connect":
                raise httpx.ConnectError("connection reset")
            if failure == "parameter":
                return httpx.Response(400, json={"error": TOKEN_ERROR})
            return httpx.Response(502, json={"error": {"message": "gateway unavailable"}})
        choice = {"index": 0, "finish_reason": "stop"}
        body = {"id": "retry", "created": 1, "model": MODEL, "choices": [choice]}
        if payload.get("stream"):
            choice["delta"] = {"content": "OK"}
            return httpx.Response(200, headers={"content-type": "text/event-stream"},
                                  text=f"data: {json.dumps(body)}\n\ndata: [DONE]\n\n")
        choice["message"] = {"role": "assistant", "content": "OK"}
        return httpx.Response(200, json=body)

    async with wire_client(model=MODEL, respond=respond) as (base, calls), protocol(tmp_path, base) as (request, state):
        binding = {"source": "builtin", "model": MODEL, "maxTokens": 4096}
        client = state(await request({"llmBinding": binding})).session_llm
        await send(client, stream, 8192)
        assert len(calls) == 2
        assert calls[0]["max_tokens"] == 4096
        if failure == "parameter":
            assert "max_tokens" not in calls[1]
            assert calls[1]["max_completion_tokens"] == 4096
        else:
            assert calls[1]["max_tokens"] == 4096


@pytest.mark.parametrize("case", ["public", "other_origin", "other_model", "no_limit", "hosted"])
async def test_other_bindings_keep_request_overrides(tmp_path, monkeypatch, case):
    monkeypatch.setenv("RACCOON_PRIVATE_DEPLOYMENT", "false" if case == "public" else "true")
    monkeypatch.setenv("RACCOON_PRIVATE_OFFICE_URL", "https://other.example" if case == "other_origin" else BASE)
    model = "deepseek-v4-flash" if case == "other_model" else MODEL
    async with wire_client(model=model) as (base, calls), protocol(tmp_path, base) as (request, state):
        if case == "hosted":
            base._client.raccoon_thinking_models = {}
        binding = {"source": "builtin", "model": model}
        if case != "no_limit":
            binding["maxTokens"] = 4096
        client = state(await request({"llmBinding": binding})).session_llm
        await send(client, False, 80000)
        assert calls[-1]["max_tokens"] == 80000
