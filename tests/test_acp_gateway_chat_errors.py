"""Desktop ACP prompt behavior for rate-limited gateway chat requests."""

import json

import httpx
import pytest
from acp import text_block

from box_agent.acp import BoxACPAgent
from box_agent.config import AgentConfig, Config, LLMConfig, ToolsConfig
from box_agent.llm import LLMClient
from box_agent.schema import LLMProvider
from tests.test_acp import DummyConn
from tests.test_unified_thinking import protocol


API_BASE = "https://xiaohuanxiong.com/api/web/llm/v2"


@pytest.mark.asyncio
@pytest.mark.parametrize("code", [200103, 200108, 200109, 200110])
async def test_gateway_429_reaches_chat_chunk_and_prompt_result(tmp_path, monkeypatch, code):
    message = f"服务端给用户的原文，请稍后再试 [{code}]"
    # 2c emits both a gateway error and an OpenAI-compatible error envelope.
    body = (
        {"code": code, "message": "limiter_request_error", "details": message}
        if code in (200103, 200109) else
        {"error": {"type": "rate_limit_error", "code": str(code), "message": message}}
    )
    urls = []

    async def respond(_transport, request):
        urls.append(str(request.url))
        return httpx.Response(429, headers={"retry-after-ms": "1"}, json=body)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", respond)
    llm = LLMClient(provider=LLMProvider.OPENAI, api_key="test-key", api_base=API_BASE, model="test-model")
    config = Config(
        llm=LLMConfig(api_key="test-key", api_base=API_BASE, model="test-model"),
        agent=AgentConfig(max_steps=1, workspace_dir=str(tmp_path)),
        tools=ToolsConfig(enable_sub_agent=False),
    )
    conn = DummyConn()
    agent = BoxACPAgent(conn, config, llm, [], "system")
    monkeypatch.setattr(agent, "_start_session_title", lambda *_: None)
    try:
        session = await agent.new_session(cwd=str(tmp_path), sessionMode="general")
        response = await agent.prompt(session.session_id, [text_block("hello")])
    finally:
        await agent.aclose()
        await llm.aclose()

    assert urls == [API_BASE + "/chat/completions"] * (1 if code == 200109 else 3)
    chunks = [
        item.update.content.text for item in conn.updates
        if item.update.sessionUpdate == "agent_message_chunk"
    ]
    assert chunks == [f"Error: {message}"]
    meta = response.model_dump(by_alias=True)["_meta"]
    assert meta["ok"] is False
    assert meta["error"] == meta["errorDetails"]["message"] == message
    assert meta["errorCode"] == meta["errorDetails"]["code"] == code
    assert meta["errorDetails"]["retryable"] is (code != 200109)


@pytest.mark.asyncio
async def test_second_acp_session_can_stream_after_chat_ban(tmp_path, monkeypatch):
    message = "账号已临时限制使用 [200109]"
    streaming_sessions = []
    allocated = []

    async def respond(_transport, request):
        session_id = request.headers.get("X-RACCOON-Session-ID")
        if not json.loads(request.content).get("stream"):
            return httpx.Response(200, json={
                "id": "judge", "created": 1, "model": "test-model", "object": "chat.completion",
                "choices": [{"index": 0, "finish_reason": "stop",
                             "message": {"role": "assistant", "content": '{"continue":false}'}}],
            })
        streaming_sessions.append(session_id)
        if session_id == allocated[0]:
            return httpx.Response(429, headers={"retry-after-ms": "1"}, json={
                "error": {"code": 200109, "message": message},
            })
        chunk = {
            "id": "chat", "created": 1, "model": "test-model", "object": "chat.completion.chunk",
            "choices": [{"index": 0, "delta": {"content": "Hello!"}, "finish_reason": "stop"}],
        }
        return httpx.Response(200, headers={"content-type": "text/event-stream"},
                              text=f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", respond)
    llm = LLMClient(provider=LLMProvider.OPENAI, api_key="test-key", api_base=API_BASE, model="test-model")
    try:
        async with protocol(tmp_path, llm) as (request, _):
            await request({}, method="initialize")
            outcomes = []
            for name in ("restricted", "independent"):
                session = await request({"sessionMode": "general"})
                session_id = session["result"]["sessionId"]
                allocated.append(session_id)
                reply = await request({}, method="session/prompt", session_id=session_id)
                outcomes.append(reply["result"]["_meta"])
    finally:
        await llm.aclose()

    assert streaming_sessions == allocated and len(set(allocated)) == 2
    failed, successful = outcomes
    assert failed["error"] == message
    assert successful["ok"] is True
    assert successful.get("error") is None
