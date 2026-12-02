"""OpenAI-compatible provider cache usage parsing."""

import json

import httpx
import pytest

from box_agent.llm import OpenAIClient
from box_agent.llm.openai_client import _token_usage_from_openai
from box_agent.schema import Message


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_openai_cache_reads_are_reported_without_increasing_prompt_total(stream):
    usage = {
        "prompt_tokens": 1200,
        "completion_tokens": 30,
        "total_tokens": 1230,
        "prompt_tokens_details": {"cached_tokens": 896},
        "completion_tokens_details": {"reasoning_tokens": 12},
    }

    def handler(_request):
        if stream:
            chunks = [
                {
                    "id": "response-1", "object": "chat.completion.chunk",
                    "created": 0, "model": "test-model",
                    "choices": [{"index": 0, "delta": {"content": "ok"}, "finish_reason": "stop"}],
                },
                {
                    "id": "response-1", "object": "chat.completion.chunk",
                    "created": 0, "model": "test-model", "choices": [], "usage": usage,
                },
            ]
            body = "".join(f"data: {json.dumps(chunk)}\n\n" for chunk in chunks)
            return httpx.Response(200, headers={"content-type": "text/event-stream"},
                                  text=body + "data: [DONE]\n\n")
        return httpx.Response(200, json={
            "id": "response-1", "object": "chat.completion", "created": 0,
            "model": "test-model",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"},
                         "finish_reason": "stop"}],
            "usage": usage,
        })

    client = OpenAIClient(api_key="test", api_base="https://example.com/v1", model="test-model")
    await client.client.close()
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
        client.client = client.client.with_options(http_client=http_client)
        messages = [Message(role="user", content="hello")]
        if stream:
            events = [event async for event in client.generate_stream(messages)]
            result_usage = events[-1].usage
        else:
            result_usage = (await client.generate(messages)).usage

    assert result_usage.prompt_tokens == 1200
    assert result_usage.total_tokens == 1230
    assert result_usage.input_tokens == 304
    assert result_usage.cache_read_input_tokens == 896
    assert result_usage.context_tokens == 1230
    assert result_usage.reported_usage()["cached_tokens"] == 896
    assert result_usage.reasoning_tokens == 12
    assert "reasoning_tokens" not in result_usage.model_dump()
    assert "reasoning_tokens" not in result_usage.reported_usage()


@pytest.mark.parametrize("reasoning_tokens", [None, -1, True, "12", 0])
def test_openai_reasoning_details_preserve_unknown_without_changing_totals(reasoning_tokens):
    usage = _token_usage_from_openai({
        "prompt_tokens": 1200, "completion_tokens": 30, "total_tokens": 1230,
        "completion_tokens_details": {"reasoning_tokens": reasoning_tokens},
    })
    assert usage.reasoning_tokens == (0 if reasoning_tokens == 0 else None)
    assert usage.context_tokens == 1230


@pytest.mark.parametrize("details", [None, {"cached_tokens": 1201}, {"cached_tokens": "896"}])
def test_openai_missing_or_invalid_cache_details_remain_unknown(details):
    provider_usage = {
        "prompt_tokens": 1200, "completion_tokens": 30, "total_tokens": 1230,
    }
    if details is not None:
        provider_usage["prompt_tokens_details"] = details
    usage = _token_usage_from_openai(provider_usage)

    assert usage.context_tokens == 1230
    assert "cached_tokens" not in usage.reported_usage()


def test_openai_explicit_zero_cache_read_is_reported():
    usage = _token_usage_from_openai({
        "prompt_tokens": 1200, "completion_tokens": 30, "total_tokens": 1230,
        "prompt_tokens_details": {"cached_tokens": 0},
    })

    assert usage.reported_usage()["cached_tokens"] == 0


@pytest.mark.parametrize(("fields", "expected"), [
    ({"total_tokens": 900, "prompt_tokens": 30, "completion_tokens": 4}, (30, 4, 900)),
    ({"total_tokens": 900, "completion_tokens": 4}, (896, 4, 900)),
    ({"total_tokens": 900, "prompt_tokens": 30}, (30, 870, 900)),
    ({"total_tokens": 900}, (0, 0, 900)),
    ({"prompt_tokens": 30, "completion_tokens": 4}, (30, 4, 34)),
    ({"input_tokens": 30, "output_tokens": 4}, (30, 4, 34)),
    ({"prompt_tokens": "30", "completion_tokens": "4"}, (30, 4, 34)),
    ({"prompt_tokens": 30, "completion_tokens": 4, "total_tokens": -1}, (30, 4, 34)),
    ({"total_tokens": 0, "prompt_tokens": 0, "completion_tokens": 0}, (0, 0, 0)),
])
def test_openai_context_and_meter_prefer_the_reported_total(fields, expected):
    from box_agent.kernel.context_engine import reported_input_tokens
    from box_agent.llm.token_meter import TokenAccumulator

    usage = _token_usage_from_openai(fields)
    meter = TokenAccumulator()
    meter.add(usage)
    assert (reported_input_tokens(usage), usage.completion_tokens, usage.context_tokens) == expected
    assert (meter.prompt_tokens, meter.completion_tokens, meter.total_tokens) == expected
