"""Desktop ACP prompt behavior for gateway chat errors."""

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
@pytest.mark.parametrize(("status", "code", "marked"), [
    (429, 200103, False), (429, 200108, False), (429, 200109, False), (429, 200110, False),
    (400, 100041, True), (403, 200117, True), (403, 987654, True),
    (429, 200103, True), (429, 200112, True),
])
async def test_gateway_error_reaches_chat_chunk_and_prompt_result(tmp_path, monkeypatch, status, code, marked):
    message = {
        100041: "当前请求触发内容安全限制，请调整内容后新开会话重试 [100041]",
        200117: "当前账号多次触发异常调用限制，已被限制使用模型服务 [200117]",
    }.get(code, f"服务端给用户的原文，请稍后再试 [{code}]")
    api_base = API_BASE if status != 403 else "https://xiaohuanxiong.com/api/desktop/llm/v1"
    # 2c emits both a gateway error and an OpenAI-compatible error envelope.
    body = (
        {"code": code, "message": "limiter_request_error", "details": message}
        if code in (200103, 200109) else
        {"error": {
            "type": "rate_limit_error" if status == 429 else "invalid_request_error",
            "code": str(code),
            "message": message,
        }}
    )
    urls = []

    async def respond(_transport, request):
        urls.append(str(request.url))
        headers = {"retry-after-ms": "1"}
        if marked:
            headers["X-Raccoon-Error-Display"] = "true"
        return httpx.Response(status, headers=headers, json=body)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", respond)
    llm = LLMClient(provider=LLMProvider.OPENAI, api_key="test-key", api_base=api_base, model="test-model")
    config = Config(
        llm=LLMConfig(api_key="test-key", api_base=api_base, model="test-model"),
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

    assert urls == [api_base + "/chat/completions"] * (3 if status == 429 and code != 200109 else 1)
    chunks = [
        item.update.content.text for item in conn.updates
        if item.update.sessionUpdate == "agent_message_chunk"
    ]
    assert chunks == [f"Error: {message}"]
    meta = response.model_dump(by_alias=True)["_meta"]
    assert meta["ok"] is False
    assert meta["error"] == meta["errorDetails"]["message"] == message
    assert meta["errorCode"] == meta["errorDetails"]["code"] == code
    assert meta["errorDetails"]["retryable"] is (status == 429 and code != 200109)
    assert meta["errorDetails"].get("displayOriginal", False) is marked


@pytest.mark.asyncio
@pytest.mark.parametrize("marked", [True, False])
async def test_gateway_content_filter_preserves_public_error_only_when_marked(tmp_path, monkeypatch, marked):
    message = "当前请求触发内容安全限制，请调整内容后新开会话重试 [100041]"

    async def respond(_transport, request):
        headers = {"X-Raccoon-Error-Display": "true"} if marked else {}
        return httpx.Response(400, headers=headers, json={
            "error": {"code": "100041", "type": "content_filter", "message": message},
        })

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", respond)
    llm = LLMClient(provider=LLMProvider.OPENAI, api_key="test-key", api_base=API_BASE, model="test-model")
    try:
        async with protocol(tmp_path, llm) as (request, _):
            await request({}, method="initialize")
            session = await request({"sessionMode": "general"})
            reply = await request({}, method="session/prompt", session_id=session["result"]["sessionId"])
    finally:
        await llm.aclose()

    result = reply["result"]
    meta = result["_meta"]
    if not marked:
        assert result["stopReason"] == "end_turn" and meta["ok"] is True
        assert "errorDetails" not in meta
        return
    assert meta["ok"] is False and meta["runStatus"] == "error"
    assert result["stopReason"] == "refusal"
    assert meta["errorCode"] == meta["errorDetails"]["code"] == 100041
    assert meta["error"] == meta["errorDetails"]["message"] == message
    assert meta["errorDetails"]["displayOriginal"] is True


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


@pytest.mark.parametrize(("url", "method", "flag", "message", "chat"), [
    ("https://example.org/api/web/llm/v2/chat/completions", "POST", "true", "test", True),
    (API_BASE + "/responses", "POST", "true", "test", True),
    (API_BASE + "/chat/completions", "GET", "true", "test", True),
    (API_BASE + "/chat/completions", "POST", "true", "x" * 2049, True),
    (API_BASE + "/chat/completions", "POST", "false", "test", True),
    (API_BASE + "/chat/completions", "POST", "true", "test", False),
    (API_BASE + "/chat/completions", "POST", "true", "  ", True),
    (API_BASE + "/chat/completions", "POST", "true", "bad\ntext", True),
    (API_BASE + "/chat/completions", "POST", "true", {"private": "body"}, True),
])
def test_display_requires_marked_gateway_chat_and_valid_message(url, method, flag, message, chat):
    from openai import BadRequestError

    from box_agent.llm.error_messages import structured_llm_error

    response = httpx.Response(400, request=httpx.Request(method, url), headers={"X-Raccoon-Error-Display": flag})
    error = BadRequestError("private", response=response, body={"error": {"code": 123, "message": message}})
    assert "displayOriginal" not in structured_llm_error(error, main_chat=chat)
