"""Host reasoning choices reach provider requests without cross-session leaks."""
import json
from types import SimpleNamespace

import httpx
import pytest
from openai import AsyncOpenAI

from box_agent.acp import BoxACPAgent
from box_agent.config import AgentConfig, Config, LLMConfig, ToolsConfig
from box_agent.llm import LLMClient, SessionBoundLLM
from box_agent.llm.anthropic_client import AnthropicClient
from box_agent.llm.openai_client import _apply_thinking_params
from box_agent.llm.reasoning import parse_reasoning_effort
from box_agent.schema import LLMProvider
from tests.acp_helpers import acp_params

EFFORTS = ("fast", "low", "medium", "high", "xhigh", "max")


@pytest.mark.asyncio
@pytest.mark.parametrize("effort", EFFORTS)
async def test_acp_choice_reaches_sdk_http_body_without_mutating_default(tmp_path, effort):
    captured = []

    async def handler(request):
        captured.append(json.loads(request.content))
        return httpx.Response(200, json={
            "id": "reply", "object": "chat.completion", "created": 0,
            "model": "sn-sensenova-6-8-flash-lite",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
        })

    class Conn:
        async def session_update(self, *args, **kwargs):
            pass

    base = LLMClient(api_key="k", provider=LLMProvider.OPENAI, model="sn-sensenova-6-8-flash-lite", api_base="https://example.test/v1")
    await base._client.client.close()
    base._client.client = AsyncOpenAI(api_key="k", base_url="https://example.test/v1", http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    config = Config(llm=LLMConfig(api_key="k"), agent=AgentConfig(workspace_dir=str(tmp_path)), tools=ToolsConfig())
    adapter = BoxACPAgent(Conn(), config, base, [], "base")
    try:
        result = await adapter.new_session(**acp_params(SimpleNamespace(cwd=str(tmp_path), field_meta={"reasoning_effort": effort, "deep_think": effort == "fast"})))
        state = adapter._sessions[result.sessionId]
        assert state.reasoning_effort == effort
        # Explicit effort is handled by the adapter; False is reserved for auxiliary calls.
        assert state.agent.thinking_enabled is True
        provider = state.session_llm._delegate._client
        await provider._make_api_request(api_messages=[{"role": "user", "content": "go"}], tools=None, thinking_enabled=state.agent.thinking_enabled)
        assert captured[-1]["reasoning_effort"] == ("none" if effort == "fast" else effort)
        # Streaming and image preflight use the same body builder.
        stream_body = provider._request_body_params([{"role": "user", "content": "go"}], None, max_tokens=64000, thinking_enabled=state.agent.thinking_enabled, stream=True)
        assert stream_body["reasoning_effort"] == captured[-1]["reasoning_effort"]
        assert not hasattr(base._client, "reasoning_effort")
        await provider._make_api_request(api_messages=[{"role": "user", "content": "utility"}], tools=None, thinking_enabled=False)
        assert captured[-1]["reasoning_effort"] == "none"
    finally:
        await base.aclose()


@pytest.mark.asyncio
async def test_rebinding_and_child_models_keep_effort_isolated():
    base = LLMClient(api_key="k", provider=LLMProvider.OPENAI, model="gpt-6-astra", api_base="https://example.test/v1")
    try:
        base._client._ephemeral_max_output_tokens = 99999
        medium = SessionBoundLLM(base, reasoning_effort="medium")
        assert medium._delegate._client._ephemeral_max_output_tokens is None
        assert base._client._ephemeral_max_output_tokens == 99999
        maximum = SessionBoundLLM(base, reasoning_effort="max")
        child = maximum.for_model("gpt-6.1-sol")
        maximum.bind(base.for_model("gpt-6.1-terra"))
        for client, effort in ((medium, "medium"), (maximum, "max"), (child, "max")):
            assert client._delegate._client.reasoning_effort == effort
        assert not hasattr(base._client, "reasoning_effort")
    finally:
        await base.aclose()


@pytest.mark.parametrize("bad", ["", "ultra", 3, True, {}, []])
def test_unknown_effort_is_rejected(bad):
    with pytest.raises(ValueError, match="reasoning_effort"):
        parse_reasoning_effort(bad)


@pytest.mark.parametrize("effort,budget", [
    ("fast", None), ("low", 2000), ("medium", 4000), ("high", 8000), ("xhigh", 16000), ("max", 32000),
])
def test_anthropic_uses_native_budget(effort, budget):
    client = AnthropicClient.__new__(AnthropicClient)
    client.model = "claude-sonnet-4"
    client.max_output_tokens = 64000
    client.reasoning_effort = effort
    body = client._request_body_params(None, [], None, thinking_enabled=True)
    assert body.get("thinking", {}).get("budget_tokens") == budget


@pytest.mark.parametrize("limit", [1024, 64000])
def test_adaptive_anthropic_enables_thinking_at_low_effort(limit):
    client = AnthropicClient.__new__(AnthropicClient)
    client.model = "claude-opus-4-8"
    client.max_output_tokens = limit
    client.reasoning_effort = "low"
    body = client._request_body_params(None, [], None, thinking_enabled=True)
    assert body["thinking"] == {"type": "adaptive"}
    assert body["extra_body"]["output_config"] == {"effort": "low"}


@pytest.mark.parametrize("model,native_controls", [
    ("kimi-k3", None),
    ("glm-5.3", None),
    ("gemini-3-flash", None),
    ("qwen3", {"enable_thinking": True}),
    ("deepseek-v4-pro", {"extra_body": {"thinking": {"type": "enabled"}}}),
    ("doubao-seed", {"extra_body": {"thinking": {"type": "enabled"}}}),
])
def test_explicit_low_keeps_native_thinking_enabled(model, native_controls):
    body = {}
    _apply_thinking_params(body, model=model, thinking_enabled=True, reasoning_effort="low")
    assert body["reasoning_effort"] == "low"
    assert body.get("extra_body") == native_controls


@pytest.mark.parametrize("model,effort,expected", [
    ("kimi-k3", "medium", "high"), ("kimi-k3", "xhigh", "max"),
    ("deepseek-v4-pro", "medium", "high"), ("deepseek-v4-pro", "xhigh", "high"),
    ("sensenova-flash-763b-v55-all-step1400-deepseek-v41-flash", "medium", "medium"),
    ("sensenova-flash-763b-v55-all-step1400-deepseek-v41-flash", "xhigh", "xhigh"),
    ("glm-5.3", "medium", "high"), ("glm-5.3", "xhigh", "max"),
    ("kimi-k3.1-pro", "fast", "low"),
    ("gemini-2.5-pro", "xhigh", "high"), ("gpt-6-astra", "fast", "low"),
])
def test_known_dialects_keep_supported_values(model, effort, expected):
    body = {}
    _apply_thinking_params(body, model=model, thinking_enabled=True, reasoning_effort=effort)
    assert body["reasoning_effort"] == expected
    if model.startswith("sensenova-"):
        assert "extra_body" not in body


@pytest.mark.parametrize("effort", [None, *EFFORTS[1:]])
@pytest.mark.parametrize("limit,max_thinking", [
    (1025, 1024), (1651, 1024), (2047, 1024), (2048, 1024),
    (4096, 3072), (8192, 6144), (8193, 6144), (12288, 9216),
])
def test_anthropic_thinking_leaves_room_for_response(effort, limit, max_thinking):
    client = AnthropicClient.__new__(AnthropicClient)
    client.model = "claude-sonnet-4"
    client.max_output_tokens = limit
    client.reasoning_effort = effort
    body = client._request_body_params(None, [], None, thinking_enabled=True)
    assert body["max_tokens"] == limit
    budget = body["thinking"]["budget_tokens"]
    assert 1024 <= budget <= max_thinking
    if effort in ("xhigh", "max"):
        assert budget == max_thinking


@pytest.mark.parametrize("effort", [None, *EFFORTS[1:]])
@pytest.mark.parametrize("limit", [1, 128, 1024])
def test_anthropic_omits_manual_thinking_when_budget_cannot_fit(effort, limit):
    client = AnthropicClient.__new__(AnthropicClient)
    client.model = "claude-sonnet-4"
    client.max_output_tokens = limit
    client.reasoning_effort = effort
    body = client._request_body_params(None, [], None, thinking_enabled=True)
    assert body["max_tokens"] == limit
    assert "thinking" not in body


@pytest.mark.parametrize("effort,enabled", [
    ("fast", True), *[(effort, False) for effort in (None, *EFFORTS)],
])
def test_anthropic_fast_and_utilities_do_not_reserve_thinking_budget(effort, enabled):
    client = AnthropicClient.__new__(AnthropicClient)
    client.model = "claude-sonnet-4"
    client.max_output_tokens = 128
    client.reasoning_effort = effort
    body = client._request_body_params(None, [], None, thinking_enabled=enabled)
    assert body["max_tokens"] == 128
    assert "thinking" not in body
