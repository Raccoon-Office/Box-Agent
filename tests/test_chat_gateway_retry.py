"""Count actual OpenAI SDK requests made by the main chat stream."""

import json
from unittest.mock import AsyncMock

import httpx
import pytest
from openai import RateLimitError

from box_agent.llm.openai_client import OpenAIClient
from box_agent.schema import Message


GATEWAY = "https://xiaohuanxiong.com/api/web/llm/v2"
MESSAGES = [Message(role="user", content="hi")]
CHUNK = b'data: {"id":"test","object":"chat.completion.chunk","created":1,"model":"test","choices":[{"index":0,"delta":{"content":"OK"},"finish_reason":"stop"}]}\n\n'
DONE = b"data: [DONE]\n\n"


@pytest.fixture
def wire(monkeypatch):
    requests = []
    responses = []

    async def send(transport, request):
        requests.append(request)
        return responses.pop(0)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)
    return requests, responses


def rejection(body):
    payload = body if isinstance(body, bytes) else json.dumps(body).encode()
    return httpx.Response(
        429, headers={"content-type": "application/json", "retry-after-ms": "1"},
        stream=httpx.ByteStream(payload),
    )


def success():
    return httpx.Response(200, headers={"content-type": "text/event-stream"},
                          stream=httpx.ByteStream(CHUNK + DONE))


async def run_chat(base=GATEWAY, **kwargs):
    client = OpenAIClient(api_key="test", api_base=base, model="test")
    async with client.client:
        return [event async for event in client.generate_stream(MESSAGES, **kwargs)]


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [
    {"code": 200109, "details": "原始限制文案 [200109]", "message": "limiter_request_error"},
    {"error": {"code": "200109", "message": "connection reset [200109]"}},
    {"error": {"code": 200109}},
])
async def test_chat_ban_stops_after_first_http_request(wire, body):
    requests, responses = wire
    responses.extend([rejection(body), success()])
    with pytest.raises(RateLimitError) as caught:
        await run_chat()
    assert caught.value.body == body.get("error", body)
    assert len(requests) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [
    {"code": 200103, "details": "稍后再试"},
    {"error": {"code": "200108", "message": "稍后再试"}},
    {"error": {"code": "200110", "message": "稍后再试"}},
    {"error": {"code": "unknown", "message": "200109"}},
    b"malformed JSON",
])
async def test_transient_or_unrecognized_rate_limit_can_recover(wire, body):
    requests, responses = wire
    responses.extend([rejection(body), success()])
    events = await run_chat()
    assert [event.delta for event in events if event.type == "text"] == ["OK"]
    assert events[-1].type == "finish"
    assert len(requests) == 2


@pytest.mark.asyncio
async def test_chat_stops_on_first_ban_during_an_sdk_retry(wire):
    requests, responses = wire
    responses.extend([rejection({"code": 200110}), rejection({"code": 200109}), success()])
    with pytest.raises(RateLimitError) as caught:
        await run_chat()
    assert caught.value.body == {"code": 200109}
    assert len(requests) == 2


@pytest.mark.asyncio
async def test_hosted_file_auth_does_not_replay_a_chat_ban(wire, tmp_path, monkeypatch):
    requests, responses = wire
    responses.extend([rejection({"code": 200109, "details": "authorization_verify_error [200109]"}), success()])
    auth_file = tmp_path / "auth.json"
    auth_file.write_text(json.dumps({"access_token": "test", "refresh_token": "test-refresh"}))
    refresh = AsyncMock()
    monkeypatch.setattr("box_agent.llm.base.refresh_hosted_auth_token_if_needed", refresh)
    client = OpenAIClient(api_key="box-agent-auth-json", auth_file=str(auth_file), api_base=GATEWAY)
    async with client.client:
        with pytest.raises(RateLimitError):
            _ = [event async for event in client.generate_stream(MESSAGES)]
    assert len(requests) == 1
    refresh.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(("base", "call_kind"), [
    (GATEWAY, "context_summary"), (GATEWAY, "subagent_step"), (GATEWAY, "utility"),
    ("https://external.example/api/web/llm/v2", ""),
])
async def test_other_callers_keep_their_existing_rate_limit_retries(wire, base, call_kind):
    requests, responses = wire
    responses.extend([rejection({"code": 200109}), success()])
    assert (await run_chat(base, call_kind=call_kind))[-1].type == "finish"
    assert len(requests) == 2


@pytest.mark.asyncio
async def test_private_gateway_honors_the_same_chat_ban(wire, monkeypatch):
    requests, responses = wire
    monkeypatch.setenv("RACCOON_PRIVATE_DEPLOYMENT", "true")
    monkeypatch.setenv("RACCOON_PRIVATE_OFFICE_URL", "https://tenant.example/office")
    responses.extend([rejection({"code": 200109}), success()])
    with pytest.raises(RateLimitError):
        await run_chat("https://tenant.example/office/api/web/llm/v2")
    assert len(requests) == 1


@pytest.mark.asyncio
async def test_successful_chat_delivers_text_before_stream_finishes(wire):
    _, responses = wire
    saw_text = False

    async def body():
        yield CHUNK
        assert saw_text, "the client read ahead before delivering the first text delta"
        yield DONE

    responses.append(httpx.Response(200, headers={"content-type": "text/event-stream"}, content=body()))
    client = OpenAIClient(api_key="test", api_base=GATEWAY, model="test")
    async with client.client:
        async for event in client.generate_stream(MESSAGES):
            if event.type == "text":
                saw_text = True
    assert saw_text
