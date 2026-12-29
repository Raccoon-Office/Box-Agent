"""Host protocol -> real SDK JSON, including disabled and auxiliary requests."""
import asyncio
import base64
import json
from contextlib import aclosing, asynccontextmanager

import httpx
import pytest
from acp import RequestError
from acp.agent.connection import AgentSideConnection

from box_agent.acp import BoxACPAgent
from box_agent.acp.stdio_compat import StdioTransport
from box_agent.config import AgentConfig, Config, LLMConfig, ToolsConfig
from box_agent.context_input import DefaultContextEngine, PreparedContext
from box_agent.input_policy import InputPolicy
from box_agent.kernel.context_engine import _create_summary
from box_agent.llm import SessionBoundLLM
from box_agent.llm.openai_client import OpenAIClient
from box_agent.llm.reasoning import RACCOON_THINKING_LEVELS
from box_agent.schema import LLMProvider, Message
from tests.test_acp_history_edit import adapter as history_adapter
from tests.test_acp_org_billing import completion, finish_device_wake, new, pending_device_result, prompt, wire_agent
from tests.test_anthropic_image_request_preflight import _client as anthropic_wire
from tests.test_reasoning_disabled_policy import wire_client

CAPABILITY = {"supported": True, "can_disable": True, "default_level": "off",
              "display_levels": [{"value": "level_1", "label": "Minimal"},
                                 {"value": "level_3", "label": "High"},
                                 {"value": "level_5", "label": "Max"}]}

UNMANAGED = {"managed": False, "supported": False, "can_disable": False, "display_levels": []}


def _stream_bodies(calls):
    bodies = (json.loads(call.content) if isinstance(call, httpx.Request) else call for call in calls)
    return [body for body in bodies if body.get("stream")]


def _stream_body(calls):
    bodies = _stream_bodies(calls)
    assert bodies, "Expected a streaming model request"
    return bodies[0]


def _builtin_binding(model, window=300000, **options):
    return {"source": "builtin", "model": model, "contextWindow": window, **options}


def _window_bindings():
    return _builtin_binding("large", maxTokens=4000), _builtin_binding("small", 48000, maxTokens=4000)


def _profile_binding(model, revision, *, profile_id="host", window=300000, **options):
    return {"source": "profile", "version": 2, "profileId": profile_id, "profileRevision": revision,
            "routingMode": "manual", "model": model, "contextWindow": window, **options}


async def _blocked_preflight(self, messages, **kwargs):
    return PreparedContext(messages, messages, blocked_reason="does not fit")


async def _restore(rpc, workspace, handle, method="session/resume", **meta):
    return await rpc(method, {"sessionId": handle, "cwd": str(workspace), "mcpServers": [], "_meta": meta})


async def _local_reply(rpc, host, handle, **meta):
    host._input_policy = InputPolicy(("blocked",), {"zh": "local"})
    return await rpc("session/prompt", {
        "sessionId": handle, "prompt": [{"type": "text", "text": "blocked"}],
        "_meta": {"turnId": "local", **meta},
    })


def _legacy_handle(handle):
    return "acp-v1-" + base64.urlsafe_b64encode(handle.encode()).decode().rstrip("=")


@asynccontextmanager
async def protocol(tmp_path, llm):
    reader, writes = asyncio.StreamReader(), asyncio.Queue()
    class Writer:
        def write(self, data): writes.put_nowait(json.loads(data))
        async def drain(self): pass
    config = Config(llm=LLMConfig(api_key="test"), agent=AgentConfig(workspace_dir=str(tmp_path)), tools=ToolsConfig())
    adapter = None
    def create(conn):
        nonlocal adapter
        adapter = BoxACPAgent(conn, config, llm, [], "system")
        return adapter
    conn = AgentSideConnection(create, StdioTransport(reader, Writer()), use_unstable_protocol=True)
    seq = 0
    async def request(meta, cwd=None, method="session/new", session_id=None):
        nonlocal seq
        seq += 1
        if method == "initialize":
            params = {"protocolVersion": 1, "clientCapabilities": {}}
        elif method == "session/prompt":
            params = {"sessionId": session_id, "prompt": [{"type": "text", "text": "hello"}], "_meta": meta}
        else:
            params = {"cwd": str(cwd or tmp_path), "mcpServers": [], "_meta": meta}
            if method in ("session/resume", "session/load"):
                params["sessionId"] = session_id
        reader.feed_data((json.dumps({"jsonrpc": "2.0", "id": seq, "method": method, "params": params}) + "\n").encode())
        while True:
            reply = await asyncio.wait_for(writes.get(), 10)
            if reply.get("id") == seq: return reply
    try:
        yield request, lambda reply: adapter._sessions[reply["result"]["sessionId"]]
    finally:
        await adapter.aclose()
        reader.feed_eof()
        await conn.close()


@pytest.mark.parametrize("meta", [
    {"reasoningEffort": bad} for bad in ("ultra", "", None, 1, True, [], {})
] + [{"raccoonThinkingLevel": bad} for bad in ("max", "", None, 1, True, [], {})]
  + [{"reasoningEffort": "max", "raccoonThinkingLevel": "level_5"}])
async def test_invalid_protocol_params_have_no_workspace_side_effect(tmp_path, meta):
    async with wire_client() as (base, calls), protocol(tmp_path, base) as (request, _):
        cwd = tmp_path / "must-not-exist"
        reply = await request(meta, cwd)
        assert reply["error"]["code"] == -32602
        assert not cwd.exists()
        assert calls == []


@pytest.mark.parametrize("old_key, wire_key, value", [
    ("reasoning_effort", "reasoningEffort", "medium"),
    ("raccoon_thinking_level", "raccoonThinkingLevel", "level_3"),
])
async def test_session_new_rejects_old_thinking_fields(tmp_path, old_key, wire_key, value):
    async with wire_client() as (base, _), protocol(tmp_path, base) as (request, _):
        error = (await request({old_key: value}))["error"]
        assert error["code"] == -32602
        assert wire_key in error["message"]


@pytest.mark.parametrize("level", [None, *RACCOON_THINKING_LEVELS])
@pytest.mark.parametrize("stream", [False, True])
async def test_unified_acp_to_top_level_wire(tmp_path, level, stream):
    async with wire_client(model="opaque-business-model-p") as (base, calls):
        base._client.raccoon_thinking_models = {base.model: CAPABILITY}
        async with protocol(tmp_path, base) as (request, state_for):
            reply = await request({} if level is None else {"raccoonThinkingLevel": level})
            state = state_for(reply)
            messages = [Message(role="user", content="hello")]
            if stream:
                _ = [e async for e in state.session_llm.generate_stream(messages, thinking_enabled=state.thinking_enabled)]
            else:
                await state.session_llm.generate(messages, thinking_enabled=state.thinking_enabled)
            body = calls[-1]
            assert body["model"] == "opaque-business-model-p"
            # No host preference means deep think is off: send off explicitly.
            assert body.get("raccoon_thinking_level") == (level or "off")
            assert not ({"reasoning_effort", "thinking", "enable_thinking", "extra_body", "budget_tokens"} & body.keys())
            assert not hasattr(base._client, "raccoon_thinking_level")


@pytest.mark.parametrize("model,unified,expected", [
    ("gpt-4.1", False, None), ("gpt-6-astra", False, None),
    ("sn-sensenova-6-8-flash-lite", False, "none"),
    ("sn-glm-5-2", False, "low"), ("hosted-opaque", True, None),
])
async def test_acp_utility_and_real_context_summary_keep_minimum_policy(tmp_path, monkeypatch, model, unified, expected):
    monkeypatch.setenv("BOX_AGENT_SENSENOVA_MODEL_PREFIXES", "sn-glm-")
    def summary_response(payload):
        body = {"id": "summary", "created": 1, "model": model, "object": "chat.completion.chunk",
                "choices": [{"index": 0, "finish_reason": "stop", "delta": {"content": "<summary>done</summary>"}}]}
        return httpx.Response(200, headers={"content-type": "text/event-stream"},
                              text="data: " + json.dumps(body) + "\n\ndata: [DONE]\n\n")
    async with wire_client(model=model, policy="low" if "glm" in model else None, respond=summary_response) as (base, calls):
        if unified: base._client.raccoon_thinking_models = {model: CAPABILITY}
        choice = {"raccoonThinkingLevel": "level_5"} if unified else {"reasoningEffort": "max"}
        async with protocol(tmp_path, base) as (request, state_for):
            state = state_for(await request({**choice, "utility": True}))
            assert state.thinking_enabled is False
            _ = [e async for e in state.session_llm.generate_stream([Message(role="user", content="title")], thinking_enabled=state.thinking_enabled)]
            # Utility and summary calls never think: hosted models get explicit off.
            unified_off = "off" if unified else None
            assert calls[-1].get("reasoning_effort") == expected
            assert calls[-1].get("raccoon_thinking_level") == unified_off
            main = state_for(await request(choice))
            assert await _create_summary(main.session_llm, [Message(role="user", content="history")], 1) == "done"
            assert calls[-1].get("reasoning_effort") == expected
            assert calls[-1].get("raccoon_thinking_level") == unified_off


@pytest.mark.parametrize("effort", [None, "medium", "high", "max"])
async def test_nonreasoning_native_default_and_explicit_preferences_are_omitted(tmp_path, effort):
    async with wire_client(model="gpt-4.1") as (base, calls), protocol(tmp_path, base) as (request, state_for):
        state = state_for(await request({} if effort is None else {"reasoningEffort": effort}))
        await state.session_llm.generate([Message(role="user", content="hello")], thinking_enabled=state.thinking_enabled)
        assert "reasoning_effort" not in calls[-1]


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("model", ["claude-opus-4-7", "claude-sonnet-4"])
@pytest.mark.parametrize("effort", [None, "fast", "medium", "high", "xhigh", "max"])
async def test_anthropic_model_specific_wire(model, effort, stream):
    captured = []
    client = await anthropic_wire(100_000, captured)
    client.model, client.reasoning_effort = model, effort
    client.max_output_tokens = 8192
    messages = [Message(role="user", content="hello")]
    try:
        if stream:
            _ = [event async for event in client.generate_stream(messages, thinking_enabled=effort is not None)]
        else:
            await client.generate(messages, thinking_enabled=effort is not None)
        body = captured[-1][1]
        if effort in (None, "fast"):
            assert "thinking" not in body
            assert "output_config" not in body
        elif model == "claude-opus-4-7":
            assert body["thinking"] == {"type": "adaptive"}
            assert body["output_config"] == {"effort": effort}
        else:
            assert body["thinking"]["type"] == "enabled"
            assert 1024 <= body["thinking"]["budget_tokens"] <= 6144
    finally:
        await client.client.close()

async def test_new_field_cannot_enable_unified_protocol_on_a_native_profile(tmp_path):
    async with wire_client(model="gpt-4.1") as (base, calls), protocol(tmp_path, base) as (request, _):
        cwd = tmp_path / "native-no-workspace"
        reply = await request({"raccoonThinkingLevel": "level_5"}, cwd)
        assert reply["error"]["code"] == -32602
        assert not cwd.exists()
        assert calls == []


@pytest.mark.parametrize("auth_file", ["", "auth.json"])
async def test_only_native_host_profile_metadata_enables_unified_route(tmp_path, monkeypatch, auth_file):
    from box_agent.llm.model_profiles import client_for_model_profile
    registry = tmp_path / "profiles.json"
    registry.write_text(json.dumps({"version": 1, "profiles": {"revision": {
        "profileId": "profile", "profileRevision": "revision", "provider": "openai",
        "apiBase": "https://inference.example/v1", "apiKey": "test", "authFile": auth_file,
        "defaultModel": "opaque-p", "raccoonThinkingModels": {"opaque-p": CAPABILITY},
    }}}))
    monkeypatch.setenv("BOX_AGENT_MODEL_PROFILES_FILE", str(registry))
    async with wire_client(model="opaque-p") as (fallback, calls):
        client = client_for_model_profile({"profileId": "profile", "profileRevision": "revision", "model": "opaque-p"}, fallback_client=fallback)
        try:
            bound = SessionBoundLLM(client, raccoon_thinking_level="level_4")
            body = bound._delegate._client._request_body_params([], None, max_tokens=8192, thinking_enabled=True, stream=False)
            if auth_file:
                assert body["extra_body"] == {"raccoon_thinking_level": "level_4"}
                assert "reasoning_effort" not in body
                assert bound.for_model("opaque-p")._delegate._client.raccoon_thinking_level == "level_4"
            else:
                assert "extra_body" not in body
            assert not hasattr(client._client, "raccoon_thinking_level")
        finally:
            await client.aclose()


@pytest.mark.parametrize("capability,expected", [
    ({**CAPABILITY, "can_disable": False, "default_level": "level_1"}, "level_1"),
    ({"supported": False, "can_disable": True, "default_level": "off", "display_levels": []}, None),
])
async def test_hosted_off_is_derived_without_mutating_session_preference(tmp_path, capability, expected):
    async with wire_client(model="opaque") as (base, calls), protocol(tmp_path, base) as (request, state_for):
        base._client.raccoon_thinking_models = {"opaque": capability}
        state = state_for(await request({"raccoonThinkingLevel": "off"}))
        await state.session_llm.generate([Message(role="user", content="hello")], thinking_enabled=state.thinking_enabled)
        assert calls[-1].get("raccoon_thinking_level") == expected
        child = state.session_llm.for_model("opaque")
        await child.generate([Message(role="user", content="hello")], thinking_enabled=True)
        assert calls[-1].get("raccoon_thinking_level") == expected
        assert state.raccoon_thinking_level == "off"

async def test_native_main_fast_and_auxiliary_false_are_distinct(tmp_path):
    async with wire_client(model="gpt-6-astra") as (base, calls), protocol(tmp_path, base) as (request, state_for):
        state = state_for(await request({"reasoningEffort": "fast"}))
        messages = [Message(role="user", content="hello")]
        await state.session_llm.generate(messages, thinking_enabled=state.thinking_enabled)
        assert calls[-1]["reasoning_effort"] == "low"
        await state.session_llm.generate(messages, thinking_enabled=False)
        assert "reasoning_effort" not in calls[-1]


async def test_unified_400_is_not_retried_at_another_effort():
    from openai import BadRequestError
    def reject(_):
        return httpx.Response(400, json={"error": {"type": "invalid_request_error", "code": "params_unsupport_error", "param": None, "message": "unsupported"}})
    async with wire_client(model="opaque", respond=reject) as (base, calls):
        base._client.raccoon_thinking_models = {"opaque": CAPABILITY}
        session = SessionBoundLLM(base, raccoon_thinking_level="level_5")
        with pytest.raises(BadRequestError):
            await session.generate([Message(role="user", content="hello")], thinking_enabled=True)
        assert len(calls) == 1
        assert calls[0]["raccoon_thinking_level"] == "level_5"


@pytest.mark.parametrize("parent_cap,preference,parent_expected,child_expected", [
    ({**CAPABILITY, "can_disable": False, "default_level": "level_1"}, "off", "level_1", "off"),
    ({"supported": False, "can_disable": True, "default_level": "off", "display_levels": []},
     "level_5", None, "level_5"),
])
async def test_child_and_rebinding_derive_from_original_preference(
    tmp_path, parent_cap, preference, parent_expected, child_expected,
):
    async with wire_client(model="parent") as (base, calls), protocol(tmp_path, base) as (request, state_for):
        base._client.raccoon_thinking_models = {"parent": parent_cap, "child": CAPABILITY}
        state = state_for(await request({"raccoonThinkingLevel": preference}))
        messages = [Message(role="user", content="hello")]
        await state.session_llm.generate(messages, thinking_enabled=state.thinking_enabled)
        assert calls[-1].get("raccoon_thinking_level") == parent_expected
        state.session_llm.bind(base.for_model("parent"))
        await state.session_llm.generate(messages, thinking_enabled=True)
        assert calls[-1].get("raccoon_thinking_level") == parent_expected
        child = state.session_llm.for_model("child")
        await child.generate(messages, thinking_enabled=state.thinking_enabled)
        assert calls[-1]["raccoon_thinking_level"] == child_expected
        state.session_llm.bind(base.for_model("child"))
        await state.session_llm.generate(messages, thinking_enabled=state.thinking_enabled)
        assert calls[-1]["raccoon_thinking_level"] == child_expected
        assert state.raccoon_thinking_level == preference


async def test_initialize_advertises_unified_thinking_protocol(tmp_path):
    async with wire_client() as (base, _), protocol(tmp_path, base) as (request, _):
        reply = await request({}, method="initialize")
        assert reply["result"]["_meta"]["promptThinking"] == {"protocolVersion": 1}
        assert reply["result"]["_meta"]["raccoonThinking"] == {"protocolVersion": 1}


@pytest.mark.parametrize("level", [None, "level_5"])
async def test_standard_execution_native_default_and_unified_wire(tmp_path, level):
    async with wire_client(model="gpt-5") as (base, calls), protocol(tmp_path, base) as (request, state_for):
        if level:
            base._client.raccoon_thinking_models = {base.model: CAPABILITY}
        meta = {"executionProfile": "standard"}
        meta.update({"raccoonThinkingLevel": level} if level else {"reasoningEffort": "medium"})
        state = state_for(await request(meta))
        await state.session_llm.generate([Message(role="user", content="test")], thinking_enabled=state.thinking_enabled)
        assert state.execution_profile == "standard"
        body = calls[-1]
        assert body.get("reasoning_effort") == (None if level else "medium")
        assert body.get("raccoon_thinking_level") == level
        assert "extra_body" not in body


async def test_http_capability_conflict_reaches_acp_with_structured_code_without_retry(tmp_path):
    def reject(_):
        return httpx.Response(400, json={"error": {"type": "invalid_request_error", "code": "params_unsupport_error", "param": None, "message": "opaque failure"}})
    async with wire_client(model="opaque", respond=reject) as (base, calls), protocol(tmp_path, base) as (request, state_for):
        base._client.raccoon_thinking_models = {base.model: CAPABILITY}
        reply = await request({"raccoonThinkingLevel": "level_5", "executionProfile": "standard"})
        state = state_for(reply)
        response = await request({}, method="session/prompt", session_id=reply["result"]["sessionId"])
        assert response["result"]["_meta"]["ok"] is False
        assert response["result"]["_meta"]["errorCode"] == "params_unsupport_error"
        prompt_calls = [call for call in calls if call.get("stream")]
        assert len(prompt_calls) == 1
        assert prompt_calls[0]["raccoon_thinking_level"] == "level_5"
        assert state.raccoon_thinking_level == "level_5"

@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("preference", [None, "level_5", "off"])
async def test_unmanaged_catalog_keeps_existing_native_wire(stream, enabled, preference):
    async with wire_client(model="sn-glm-5-3") as (base, calls):
        async def send(client):
            messages = [Message(role="user", content="hello")]
            if stream:
                _ = [event async for event in client.generate_stream(messages, thinking_enabled=enabled)]
            else:
                await client.generate(messages, thinking_enabled=enabled)
        await send(base)
        previous = calls[-1]
        base._client.raccoon_thinking_models = {base.model: UNMANAGED}
        await send(SessionBoundLLM(base, raccoon_thinking_level=preference))
        assert calls[-1] == previous
        assert "raccoon_thinking_level" not in calls[-1]


@pytest.mark.parametrize("preference", ["level_5", "off"])
@pytest.mark.parametrize("capability,expected", [
    (UNMANAGED, "max"),
    # A hosted catalog marks the gateway, which filters native fields for
    # ordinary models: an unlisted (or malformed) child sends no control.
    (None, None),
    ({"managed": False}, None),
])
async def test_switch_to_native_model_preserves_preference_and_respects_catalog(capability, expected, preference):
    async with wire_client(model="parent") as (base, calls):
        base._client.raccoon_thinking_models = {"parent": CAPABILITY}
        if capability is not None:
            base._client.raccoon_thinking_models["sn-glm-5-3"] = capability
        session = SessionBoundLLM(base, raccoon_thinking_level=preference)
        messages = [Message(role="user", content="hello")]
        child = session.for_model("sn-glm-5-3")
        await child.generate(messages, thinking_enabled=True)
        assert calls[-1].get("reasoning_effort") == expected
        assert "raccoon_thinking_level" not in calls[-1]
        session.bind(base.for_model("sn-glm-5-3"))
        await session.generate(messages, thinking_enabled=True)
        assert calls[-1].get("reasoning_effort") == expected
        assert "raccoon_thinking_level" not in calls[-1]
        session.bind(base.for_model("parent"))
        await session.generate(messages, thinking_enabled=True)
        assert calls[-1]["raccoon_thinking_level"] == preference
        assert "reasoning_effort" not in calls[-1]


@pytest.mark.parametrize("preference_key,initial,next_value", [
    ("raccoon_thinking_level", "level_5", "level_2"),
    ("raccoon_thinking_level", "level_5", None),
    ("reasoning_effort", "max", "medium"),
    ("reasoning_effort", "max", None),
])
async def test_smaller_model_restore_commits_new_preferences_with_binding(
    tmp_path, preference_key, initial, next_value,
):
    async with wire_client(model="gpt-6-astra") as (base, calls):
        if preference_key == "raccoon_thinking_level":
            base._client.raccoon_thinking_models = {
                "gpt-6-astra": CAPABILITY, "gpt-6-small": CAPABILITY,
            }
        async with protocol(tmp_path, base) as (request, state_for):
            wire_key = "raccoonThinkingLevel" if preference_key == "raccoon_thinking_level" else "reasoningEffort"
            created = await request({
                wire_key: initial,
                "llmBinding": _builtin_binding("gpt-6-astra", maxTokens=4000),
            })
            session_id = created["result"]["sessionId"]
            first = state_for(created)
            meta = {"deepThink": True,
                    "llmBinding": _builtin_binding("gpt-6-small", 48000, maxTokens=1000)}
            if next_value is not None:
                meta[wire_key] = next_value
            assert "result" in await request(meta, method="session/resume", session_id=session_id)
            restored = state_for(created)
            assert restored.pending_llm_binding["model"] == "gpt-6-small"
            assert restored.session_llm.model == "gpt-6-astra"
            assert getattr(restored.session_llm, "_" + preference_key) == initial
            assert getattr(first.session_llm, "_" + preference_key) == initial
            # A second restore without an explicit target must retain the pending
            # binding while keeping the newly supplied (or reset) preference.
            meta.pop("llmBinding")
            assert "result" in await request(meta, method="session/resume", session_id=session_id)
            restored = state_for(created)
            assert restored.pending_llm_binding["model"] == "gpt-6-small"
            assert getattr(restored.session_llm, "_" + preference_key) == initial
            messages = [Message(role="user", content="hello")]
            for model in ("gpt-6-astra", "gpt-6-small"):
                if model == "gpt-6-small":
                    result = await request({}, method="session/prompt",
                                           session_id=session_id)
                    assert "error" not in result
                    assert restored.pending_llm_binding is None
                await restored.session_llm.generate(messages, thinking_enabled=True)
                assert calls[-1]["model"] == model
                if model == "gpt-6-astra":
                    assert calls[-1][preference_key] == initial
                    continue
                if preference_key == "raccoon_thinking_level":
                    assert calls[-1].get(preference_key) == next_value
                elif next_value is not None:
                    assert calls[-1]["reasoning_effort"] == "medium"
                else:
                    assert calls[-1].get("reasoning_effort") not in {"max", "xhigh"}


@pytest.mark.parametrize("api_base", [
    "https://xiaohuanxiong.com/api/web/llm/v2",
    "https://code-stage.xiaohuanxiong.com/api/web/llm/v2",
    "https://XiaoHuanXiong.com./api/web/llm/v2",
])
@pytest.mark.parametrize("model", ["sn-deepseek-v4-pro", "deepseek-flash", "sn-glm-5-3",
                                   "sn-kimi-k3", "qwen3", "gemini-2.5-flash", "raccoon-8c4485"])
@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("effort", [None, "max"])
def test_gateway_api_base_without_catalog_sends_no_native_thinking(api_base, model, enabled, effort):
    client = OpenAIClient(api_key="k", api_base=api_base, model=model)
    client.reasoning_effort = effort
    body = client._request_body_params([], None, max_tokens=8192, thinking_enabled=enabled, stream=False)
    assert not ({"reasoning_effort", "thinking", "enable_thinking", "extra_body",
                 "raccoon_thinking_level"} & body.keys())


@pytest.mark.parametrize("api_base", ["https://api.deepseek.com/v1", "https://notxiaohuanxiong.com/v1",
                                      "https://xiaohuanxiong.com.evil.example/v1"])
def test_non_gateway_api_base_keeps_native_thinking(api_base):
    client = OpenAIClient(api_key="k", api_base=api_base, model="deepseek-chat")
    body = client._request_body_params([], None, max_tokens=8192, thinking_enabled=False, stream=False)
    assert body["extra_body"] == {"extra_body": {"thinking": {"type": "disabled"}}}


def test_gateway_api_base_with_catalog_uses_unified_level():
    client = OpenAIClient(api_key="k", api_base="https://xiaohuanxiong.com/api/web/llm/v2", model="m")
    client.raccoon_thinking_models = {"m": CAPABILITY}
    client.raccoon_thinking_level = "level_3"
    body = client._request_body_params([], None, max_tokens=8192, thinking_enabled=True, stream=False)
    assert body["extra_body"] == {"raccoon_thinking_level": "level_3"}
    assert "reasoning_effort" not in body


def test_gateway_unmanaged_catalog_model_keeps_native_wire():
    client = OpenAIClient(api_key="k", api_base="https://xiaohuanxiong.com/api/web/llm/v2", model="sn-glm-5-3")
    client.raccoon_thinking_models = {"sn-glm-5-3": UNMANAGED}
    body = client._request_body_params([], None, max_tokens=8192, thinking_enabled=False, stream=False)
    assert body["reasoning_effort"] == "low"


@pytest.mark.parametrize("window", [48000, 400000])
async def test_prompt_switches_model_and_level_together_without_catalog(tmp_path, window):
    async with wire_client(model="old") as (base, calls), protocol(tmp_path, base) as (request, state_for):
        base._client.raccoon_thinking_models = {}
        created = await request({"executionProfile": "standard"})
        state = state_for(created)
        session_id = created["result"]["sessionId"]
        binding = _builtin_binding("new", window, maxTokens=4000)
        for meta, expected in [
            ({"llmBinding": binding, "raccoonThinkingLevel": "level_4"}, "level_4"),
            ({"raccoonThinkingLevel": "off"}, "off"),
            ({}, "off"),
        ]:
            calls.clear()
            reply = await request(meta, method="session/prompt", session_id=session_id)
            assert "result" in reply, reply
            body = _stream_body(calls)
            assert body["model"] == "new"
            assert body["raccoon_thinking_level"] == expected
            assert "reasoning_effort" not in body
            assert state.raccoon_thinking_level == expected
            assert state.agent.thinking_enabled
            assert state.resume_params.field_meta["raccoon_thinking_level"] == expected
        assert not hasattr(base._client, "raccoon_thinking_level")


def _cloud_auto_binding(model, candidates=("fast", "advanced"), window=1000000):
    return _builtin_binding(model, window, maxTokens=40000, autoRouting={"models": [
        {"model": name, "tags": ["auto", "chat" if name == "fast" else "vision"],
         "abilityLevel": 3, "contextWindow": window, "maxTokens": 40000}
        for name in candidates
    ]})


@pytest.mark.parametrize("level", ["level_3", "off"])
async def test_cloud_auto_level_follows_prompt_candidate_without_catalog(tmp_path, level):
    async with wire_agent(tmp_path) as (rpc, _, requests, _):
        fast = _cloud_auto_binding("fast")
        advanced = _cloud_auto_binding("advanced")
        sid = await new(rpc, tmp_path, llmBinding=fast, raccoonThinkingLevel=level)
        for i, binding in enumerate((fast, advanced, fast)):
            assert (await prompt(rpc, sid, turnId=f"auto-{i}", llmBinding=binding))["_meta"]["ok"]
        assert [(b["model"], b.get("raccoon_thinking_level")) for b in _stream_bodies(requests)] == [
            ("fast", level), ("advanced", level), ("fast", level),
        ]

        # Cloud resets the preference through resume before a manual selection.
        await _restore(rpc, tmp_path, sid)
        requests.clear()
        assert (await prompt(rpc, sid, turnId="manual", llmBinding=_builtin_binding("advanced")))["_meta"]["ok"]
        assert "raccoon_thinking_level" not in _stream_body(requests)


async def test_cloud_auto_resume_level_applies_to_first_routed_prompt(tmp_path):
    async with wire_agent(tmp_path) as (rpc, host, requests, _):
        sid = await new(rpc, tmp_path, llmBinding=_builtin_binding("manual"), raccoonThinkingLevel="level_3")
        # Resume picks the default candidate before the host can route the task.
        await _restore(rpc, tmp_path, sid, llmBinding=_cloud_auto_binding("fast", window=180000),
                       raccoonThinkingLevel="off")
        assert host._sessions[sid].pending_model is not None
        assert (await prompt(rpc, sid, turnId="first",
                             llmBinding=_cloud_auto_binding("advanced", window=180000)))["_meta"]["ok"]
        assert _stream_body(requests).get("raccoon_thinking_level") == "off"


@pytest.mark.parametrize("with_catalog", [False, True])
@pytest.mark.parametrize("reject_default", [False, True])
async def test_cloud_auto_rejected_candidate_preserves_resume_choice_on_retry(
    tmp_path, monkeypatch, with_catalog, reject_default,
):
    async with wire_agent(tmp_path) as (rpc, host, requests, _):
        if with_catalog:
            host._llm._client.raccoon_thinking_models = dict.fromkeys(("manual", "fast", "advanced"), CAPABILITY)
        active = _builtin_binding("manual")
        fast = _cloud_auto_binding("fast", window=180000)
        advanced = _cloud_auto_binding("advanced", window=480000 if reject_default else 180000)
        rejected, retry = (fast, advanced) if reject_default else (advanced, fast)
        sid = await new(rpc, tmp_path, llmBinding=active, raccoonThinkingLevel="level_3")
        await _restore(rpc, tmp_path, sid, llmBinding=fast, raccoonThinkingLevel="off")
        state = host._sessions[sid]
        assert state.pending_llm_binding == fast

        with monkeypatch.context() as patch:
            patch.setattr(DefaultContextEngine, "apreview_request", _blocked_preflight)
            failed = await prompt(rpc, sid, turnId="switch", llmBinding=rejected)
        assert failed["_meta"]["errorCode"] == "MODEL_SWITCH_CONTEXT_PREPARATION_FAILED"
        assert not _stream_bodies(requests)
        assert state.llm_binding == active and state.raccoon_thinking_level == "level_3"
        assert state.pending_llm_binding == (None if reject_default else fast)

        # Cloud retries with just the routed binding, without repeating the level.
        assert (await prompt(rpc, sid, turnId="retry", llmBinding=retry))["_meta"]["ok"]
        body = _stream_body(requests)
        assert (body["model"], body.get("raccoon_thinking_level")) == (retry["model"], "off")
        assert state.pending_model is None


@pytest.mark.parametrize("same_pool", [True, False])
async def test_cloud_auto_rejected_default_requires_explicit_same_pool_retry(tmp_path, monkeypatch, same_pool):
    async with wire_agent(tmp_path) as (rpc, host, requests, _):
        host._llm._client.raccoon_thinking_models = dict.fromkeys(("fast", "advanced"), CAPABILITY)
        active = _cloud_auto_binding("advanced")
        fast = _cloud_auto_binding("fast", window=180000)
        sid = await new(rpc, tmp_path, llmBinding=active, raccoonThinkingLevel="level_3")
        await _restore(rpc, tmp_path, sid, llmBinding=fast, raccoonThinkingLevel="off")
        with monkeypatch.context() as patch:
            patch.setattr(DefaultContextEngine, "apreview_request", _blocked_preflight)
            failed = await prompt(rpc, sid, turnId="reject", llmBinding=fast)
        assert failed["_meta"]["errorCode"] == "MODEL_SWITCH_CONTEXT_PREPARATION_FAILED"

        assert (await prompt(rpc, sid, turnId="implicit"))["_meta"]["ok"]
        retry = active if same_pool else _cloud_auto_binding("advanced", ("advanced", "other"))
        assert (await prompt(rpc, sid, turnId="explicit", llmBinding=retry))["_meta"]["ok"]
        assert [(b["model"], b.get("raccoon_thinking_level")) for b in _stream_bodies(requests)] == [
            ("advanced", "level_3"), ("advanced", "off" if same_pool else "level_3"),
        ]


@pytest.mark.parametrize("target", [
    _builtin_binding("advanced"),
    _cloud_auto_binding("other"),
    _cloud_auto_binding("advanced", ("fast", "advanced", "other")),
])
async def test_cloud_auto_level_does_not_authorize_unrelated_model(tmp_path, target):
    async with wire_agent(tmp_path) as (rpc, _, requests, _):
        sid = await new(rpc, tmp_path, llmBinding=_cloud_auto_binding("fast"), raccoonThinkingLevel="level_3")
        assert (await prompt(rpc, sid, turnId="change", llmBinding=target))["_meta"]["ok"]
        assert "raccoon_thinking_level" not in _stream_body(requests)


@pytest.mark.parametrize("changed_gateway,expected", [(True, None), (False, "level_1")])
async def test_cloud_auto_level_respects_gateway_and_known_capability(tmp_path, changed_gateway, expected):
    async with wire_agent(tmp_path) as (rpc, host, requests, _):
        sid = await new(rpc, tmp_path, llmBinding=_cloud_auto_binding("fast"), raccoonThinkingLevel="off")
        if changed_gateway:
            host._llm.api_base = "https://other.xiaohuanxiong.com/v1"
        else:
            host._llm._client.raccoon_thinking_models = {
                "advanced": {**CAPABILITY, "can_disable": False, "default_level": "level_1"},
            }
        assert (await prompt(rpc, sid, turnId="change", llmBinding=_cloud_auto_binding("advanced")))["_meta"]["ok"]
        assert _stream_body(requests).get("raccoon_thinking_level") == expected


async def test_missing_catalog_new_and_resume_use_explicit_hosted_level(tmp_path):
    async with wire_client(model="opaque") as (base, calls), protocol(tmp_path, base) as (request, state_for):
        base._client.raccoon_thinking_models = {}
        created = await request({"raccoonThinkingLevel": "level_3"})
        for level in ("level_3", "level_5"):
            if level == "level_5":
                reply = await request({"raccoonThinkingLevel": level}, method="session/resume",
                                      session_id=created["result"]["sessionId"])
                assert "result" in reply
            state = state_for(created)
            messages = [Message(role="user", content="hello")]
            await state.session_llm.generate(messages, thinking_enabled=True)
            assert calls[-1]["raccoon_thinking_level"] == level
            await state.session_llm.generate(messages, thinking_enabled=False)
            assert "raccoon_thinking_level" not in calls[-1]


async def test_prompt_rejection_isolated_and_native_effort_persists(tmp_path):
    async with wire_client(model="gpt-5") as (base, calls), protocol(tmp_path, base) as (request, state_for):
        first = await request({"reasoningEffort": "medium"})
        second = await request({})
        state = state_for(first)
        for invalid in ({"reasoningEffort": None}, {"reasoningEffort": "bad"},
                        {"raccoonThinkingLevel": "level_2", "reasoningEffort": "high"},
                        {"raccoonThinkingLevel": "level_2"}):
            reply = await request({"llmBinding": _builtin_binding("wrong"), **invalid},
                                  method="session/prompt", session_id=first["result"]["sessionId"])
            assert reply["error"]["code"] == -32602, reply
            assert state.session_llm.model == "gpt-5"
            assert state.reasoning_effort == "medium"
        assert not calls
        for session, meta, expected in [(second, {"reasoningEffort": "high"}, "high"),
                                        (first, {}, "medium"), (second, {}, "high")]:
            calls.clear()
            result = await request(meta, method="session/prompt", session_id=session["result"]["sessionId"])
            assert "result" in result, result
            body = _stream_body(calls)
            assert body["reasoning_effort"] == expected
            assert "raccoon_thinking_level" not in body


async def test_prompt_preference_replaces_other_protocol_on_rebind(tmp_path):
    async with wire_client(model="gpt-5") as (base, calls), protocol(tmp_path, base) as (request, state_for):
        base._client.raccoon_thinking_models = {"hosted": CAPABILITY, "gpt-5": UNMANAGED}
        created = await request({"reasoningEffort": "medium"})
        for model, choice, key, value, absent in [
            ("hosted", {"raccoonThinkingLevel": "level_3"}, "raccoon_thinking_level", "level_3", "reasoning_effort"),
            ("gpt-5", {"reasoningEffort": "high"}, "reasoning_effort", "high", "raccoon_thinking_level"),
        ]:
            calls.clear()
            meta = {"llmBinding": _builtin_binding(model), **choice}
            result = await request(meta, method="session/prompt", session_id=created["result"]["sessionId"])
            assert "result" in result
            body = _stream_body(calls)
            assert body[key] == value and absent not in body
            saved = state_for(created).resume_params.field_meta
            assert saved[key] == value and absent not in saved


@pytest.mark.parametrize("preferred,expected", [("off", "level_1"), ("level_4", "level_4")])
async def test_prompt_adapts_preference_without_overwriting_it(tmp_path, preferred, expected):
    async with wire_client(model="original") as (base, calls), protocol(tmp_path, base) as (request, state_for):
        base._client.raccoon_thinking_models = {
            "original": CAPABILITY,
            "required": {**CAPABILITY, "can_disable": False, "default_level": "level_1"},
            "unsupported": {"supported": False, "can_disable": True, "default_level": "off", "display_levels": []},
        }
        created = await request({})
        for model, choice, effective in [
            ("required", {"raccoonThinkingLevel": preferred}, expected),
            ("unsupported", {}, None),
            ("original", {}, preferred),
        ]:
            calls.clear()
            binding = _builtin_binding(model)
            reply = await request({"llmBinding": binding, **choice}, method="session/prompt",
                                  session_id=created["result"]["sessionId"])
            assert reply["result"]["_meta"]["ok"] is True
            body = _stream_body(calls)
            assert body["model"] == model
            assert body.get("raccoon_thinking_level") == effective
            assert "reasoning_effort" not in body
            assert state_for(created).raccoon_thinking_level == preferred


async def test_explicit_level_on_unsupported_managed_model_is_saved_until_supported(tmp_path):
    async with wire_agent(tmp_path) as (rpc, host, requests, _):
        host._llm._client.raccoon_thinking_models = {
            "plain": {"managed": True, "supported": False, "can_disable": True,
                      "default_level": "off", "display_levels": []},
            "supported": CAPABILITY,
        }
        binding = _builtin_binding("plain")
        sid = await new(rpc, tmp_path, llmBinding=binding)
        assert (await prompt(rpc, sid, raccoonThinkingLevel="level_5"))["_meta"]["ok"]
        assert host._sessions[sid].raccoon_thinking_level == "level_5"
        assert (await prompt(rpc, sid, llmBinding={**binding, "model": "supported"}))["_meta"]["ok"]
        first, second = _stream_bodies(requests)
        assert first["model"] == "plain" and "raccoon_thinking_level" not in first
        assert second["model"] == "supported" and second["raccoon_thinking_level"] == "level_5"


@pytest.mark.parametrize("host_restores", [True, False])
@pytest.mark.parametrize("hosted", [True, False])
async def test_preference_only_prompt_preserves_idle_resume_owner(tmp_path, host_restores, hosted):
    async with wire_agent(tmp_path) as (rpc, host, requests, _):
        model = "hosted" if hosted else "gpt-5"
        host._llm._client.raccoon_thinking_models = {
            "hosted": CAPABILITY,
            "gpt-5": UNMANAGED,
        }
        binding = _builtin_binding(model)
        choice = {"raccoonThinkingLevel": "level_5"} if hosted else {"reasoningEffort": "high"}
        key, value = ("raccoon_thinking_level", "level_5") if hosted else ("reasoning_effort", "high")
        sid = await new(rpc, tmp_path, llmBinding=binding, idleSessionResume=host_restores)
        # Some hosts repeat the current model even when only the preference changed.
        meta = {"llmBinding": binding, **choice} if hosted else choice
        assert (await prompt(rpc, sid, **meta))["_meta"]["ok"]
        state = host._sessions[sid]
        assert state.resume_params.field_meta[key] == value
        await host._start_retirement(sid, state, idle=True)
        requests.clear()
        if host_restores:
            with pytest.raises(RequestError) as cold:
                await prompt(rpc, sid, turnId="next")
            assert cold.value.code == -32012 and cold.value.data["code"] == "SESSION_RESUME_REQUIRED"
            assert not requests
            await _restore(rpc, tmp_path, sid, llmBinding=binding, idleSessionResume=True, **choice)
        assert (await prompt(rpc, sid, turnId="next"))["_meta"]["ok"]
        [main] = _stream_bodies(requests)
        assert main["model"] == model and main[key] == value


@pytest.mark.parametrize("window", [300000, 64000])
async def test_replacement_uses_committed_thinking_instead_of_pending_level(tmp_path, window):
    async with wire_agent(tmp_path) as (rpc, host, requests, _):
        host._llm._client.raccoon_thinking_models = dict.fromkeys(("large", "small", "other"), CAPABILITY)
        old, small = _window_bindings()
        sid = await new(rpc, tmp_path, llmBinding=old, raccoonThinkingLevel="off")
        await _restore(rpc, tmp_path, sid, llmBinding=small, raccoonThinkingLevel="level_5")
        state = host._sessions[sid]
        assert state.pending_llm_binding == small and state.raccoon_thinking_level == "off"
        other = _builtin_binding("other", window, maxTokens=4000)
        assert (await prompt(rpc, sid, turnId="switch", llmBinding=other))["_meta"]["ok"]
        assert (await prompt(rpc, sid, turnId="next"))["_meta"]["ok"]
        assert [(b["model"], b["raccoon_thinking_level"]) for b in _stream_bodies(requests)] == [
            ("other", "off"), ("other", "off"),
        ]
        assert state.llm_binding == other and state.pending_model is None


async def test_rejected_replacement_preserves_pending_choice(tmp_path, monkeypatch):
    async with wire_agent(tmp_path) as (rpc, host, requests, _):
        host._llm._client.raccoon_thinking_models = dict.fromkeys(("large", "small", "other"), CAPABILITY)
        old, small = _window_bindings()
        sid = await new(rpc, tmp_path, llmBinding=old, raccoonThinkingLevel="off")
        await _local_reply(rpc, host, sid, llmBinding=small, raccoonThinkingLevel="level_5")
        state = host._sessions[sid]
        assert state.pending_llm_binding == small
        with monkeypatch.context() as patch:
            patch.setattr(DefaultContextEngine, "apreview_request", _blocked_preflight)
            failed = await prompt(rpc, sid, turnId="switch", llmBinding=_builtin_binding("other", 64000))
        assert failed["_meta"]["errorCode"] == "MODEL_SWITCH_CONTEXT_PREPARATION_FAILED"
        assert not _stream_bodies(requests) and state.llm_binding == old and state.raccoon_thinking_level == "off"
        assert state.pending_llm_binding == small
        assert (await prompt(rpc, sid, turnId="next"))["_meta"]["ok"]
        assert [(b["model"], b["raccoon_thinking_level"]) for b in _stream_bodies(requests)] == [("small", "level_5")]
        assert state.pending_model is None


@pytest.mark.parametrize("source,outcome", [
    ("session/resume", "reject"), ("session/load", "reject"), ("local", "reject"),
    ("session/resume", "reselect"), ("session/load", "override"), ("session/load", "cancel"),
])
async def test_uncommitted_switch_preserves_host_resume(tmp_path, monkeypatch, source, outcome):
    async with wire_agent(tmp_path) as (rpc, host, requests, _):
        host._llm._client.raccoon_thinking_models = dict.fromkeys(("large", "small"), CAPABILITY)
        old, small = _window_bindings()
        original = {"llmBinding": old, "raccoonThinkingLevel": "level_2", "idleSessionResume": True}
        choice = {"llmBinding": small, "raccoonThinkingLevel": "off"}
        sid = await new(rpc, tmp_path, **original)
        assert (await prompt(rpc, sid, turnId="first"))["_meta"]["ok"]
        if source == "local":
            await _local_reply(rpc, host, sid, **choice)
        else:
            await _restore(rpc, tmp_path, sid, source, **choice, idleSessionResume=True)
        state = host._sessions[sid]
        assert state.pending_llm_binding == choice["llmBinding"]
        assert state.llm_binding == old and state.resume_params.field_meta["llm_binding"]["model"] == "large"
        assert state.resume_params.field_meta["raccoon_thinking_level"] == "level_2"
        requests.clear()
        if outcome == "cancel":
            await cancel_preflight(rpc, host, sid, monkeypatch, retire=True)
            assert host._dormant[sid].pending_after_cancel.llm_binding == choice["llmBinding"]
        else:
            if outcome == "reject":
                with monkeypatch.context() as patch:
                    patch.setattr(DefaultContextEngine, "apreview_request", _blocked_preflight)
                    failed = await prompt(rpc, sid, turnId="switch")
                assert failed["_meta"]["errorCode"] == "MODEL_SWITCH_CONTEXT_PREPARATION_FAILED"
                assert not requests
            else:
                selection = {"llmBinding": old}
                if outcome == "override":
                    selection["raccoonThinkingLevel"] = "level_4"
                expected = selection.get("raccoonThinkingLevel", "level_2")
                assert (await prompt(rpc, sid, turnId="switch", **selection))["_meta"]["ok"]
                assert (await prompt(rpc, sid, turnId="again"))["_meta"]["ok"]
                assert [b["raccoon_thinking_level"] for b in _stream_bodies(requests)] == [expected, expected]
                requests.clear()
            assert state.pending_model is None and state.llm_binding == old
            await host._start_retirement(sid, state, idle=True)

        with pytest.raises(RequestError) as cold:
            await prompt(rpc, sid, turnId="retry")
        assert cold.value.code == -32012 and cold.value.data["code"] == "SESSION_RESUME_REQUIRED"
        assert not requests
        await _restore(rpc, tmp_path, sid, **original)
        assert (await prompt(rpc, sid, turnId="retry"))["_meta"]["ok"]
        body = _stream_body(requests)
        assert body["model"] == "large" and body["raccoon_thinking_level"] == "level_2"


@pytest.mark.parametrize("target,explicit,expected", [
    ("unknown", False, None),
    ("unknown", True, "level_4"),
    ("required", False, "level_4"),
    ("native", False, None),
])
async def test_idle_wake_retains_preference_and_its_origin(tmp_path, target, explicit, expected):
    async with wire_client(model="original") as (base, calls):
        base._client.raccoon_thinking_models = {
            "original": CAPABILITY,
            "required": {**CAPABILITY, "can_disable": False, "default_level": "level_1"},
            "native": UNMANAGED,
        }
        async with aclosing(history_adapter(tmp_path, base)) as host:
            created = await host.new_session(str(tmp_path), raccoonThinkingLevel="level_4")
            handle = created.session_id
            prompt = [{"type": "text", "text": "hello"}]
            binding = _builtin_binding(target)
            choice = {"raccoonThinkingLevel": "level_4"} if explicit else {}
            for meta in ({"llmBinding": binding, **choice}, {}):
                if not meta:
                    await host._start_retirement(handle, host._sessions[handle], idle=True)
                    assert handle in host._dormant
                calls.clear()
                result = await host.prompt(handle, prompt, **meta)
                assert result.field_meta["ok"] is True
                body = _stream_body(calls)
                assert body["model"] == target
                assert body.get("raccoon_thinking_level") == expected
                assert host._sessions[handle].raccoon_thinking_level == "level_4"
                if target == "native":
                    assert not host._sessions[handle].agent.thinking_enabled
            calls.clear()
            await host.prompt(handle, prompt, llmBinding={**binding, "model": "original"})
            body = _stream_body(calls)
            assert body["raccoon_thinking_level"] == "level_4"


async def test_history_edit_reuses_session_model_and_effort(tmp_path):
    async with wire_client(model="gpt-5") as (base, calls), protocol(tmp_path, base) as (request, state_for):
        created = await request({"reasoningEffort": "medium"})
        session_id = created["result"]["sessionId"]
        await request({"turnId": "original"}, method="session/prompt", session_id=session_id)
        calls.clear()
        reply = await request({
            "turnId": "replacement",
            "historyEdit": {"targetTurnId": "original", "expectedRevisionId": "initial"},
            "llmBinding": _builtin_binding("stale", 200000),
            "raccoonThinkingLevel": "level_5",
        }, method="session/prompt", session_id=session_id)
        assert reply["result"]["_meta"]["historyRevisionId"] == "replacement"
        body = _stream_body(calls)
        assert body["model"] == "gpt-5" and body["reasoning_effort"] == "medium"
        assert state_for(created).reasoning_effort == "medium"


@pytest.mark.parametrize("method", ["session/new", "session/resume", "session/load"])
@pytest.mark.parametrize("managed", [True, False])
async def test_legacy_session_choice_keeps_existing_provider_behavior(tmp_path, method, managed):
    async with wire_client(model="sn-glm-5-3") as (base, calls), protocol(tmp_path, base) as (request, _):
        base._client.raccoon_thinking_models = {base.model: CAPABILITY if managed else UNMANAGED}
        binding = _builtin_binding(base.model)
        legacy = {"reasoningEffort": "medium"} if managed else {"raccoonThinkingLevel": "level_3"}
        handle = None
        if method != "session/new":
            handle = (await request({"llmBinding": binding}))["result"]["sessionId"]
        reply = await request({"llmBinding": binding, **legacy}, method=method, session_id=handle)
        assert "result" in reply, reply
        handle = handle or reply["result"]["sessionId"]
        assert not calls
        # Older hosts repeat the binding on ordinary prompts without a thinking field.
        result = await request({"llmBinding": binding}, method="session/prompt", session_id=handle)
        assert result["result"]["_meta"]["ok"]
        body = _stream_body(calls)
        assert body["model"] == base.model
        assert "raccoon_thinking_level" not in body
        if managed:
            assert "reasoning_effort" not in body
        else:
            assert body["reasoning_effort"] == "max"


@pytest.mark.parametrize("method", ["session/new", "session/resume", "session/load"])
async def test_session_compatibility_does_not_allow_hosted_levels_on_native_endpoint(tmp_path, method):
    async with wire_client(model="gpt-5") as (base, calls), protocol(tmp_path, base) as (request, _):
        handle = None if method == "session/new" else (await request({}))["result"]["sessionId"]
        reply = await request({"raccoonThinkingLevel": "level_3"}, method=method, session_id=handle)
        assert reply["error"]["code"] == -32602
        assert not calls


@pytest.mark.parametrize("route", ["managed", "unmanaged", "native"])
async def test_prompt_protocol_conflict_rejects_before_turn_and_preserves_preferences(tmp_path, route):
    from copy import deepcopy

    model = "gpt-5" if route == "native" else "sn-glm-5-3"
    async with wire_client(model=model) as (base, calls), protocol(tmp_path, base) as (request, state_for):
        managed = route == "managed"
        if route != "native":
            base._client.raccoon_thinking_models = {model: CAPABILITY if managed else UNMANAGED}
        effort = "medium" if route == "native" else "fast"
        original = {"raccoonThinkingLevel": "level_5"} if managed else {"reasoningEffort": effort}
        conflict = {"reasoningEffort": "medium"} if managed else {"raccoonThinkingLevel": "off"}
        created = await request(original)
        state = state_for(created)
        handle = created["result"]["sessionId"]
        saved = deepcopy(state.resume_params.field_meta)
        rejected = await request({
            **conflict, "turnId": "retry-same-id", "selectedConnectorIds": ["review-test"],
        }, method="session/prompt", session_id=handle)
        assert rejected["error"]["code"] == -32602
        assert not calls and not state.source_text and not state.selected_connector_ids
        assert state.resume_params.field_meta == saved
        assert not state.agent.session_log.has_turn_binding("retry-same-id")
        assert state._last_prompt_turn_id == ""
        reply = await request({"turnId": "retry-same-id"}, method="session/prompt", session_id=handle)
        assert reply["result"]["_meta"]["ok"] is True
        body = _stream_body(calls)
        if managed:
            assert body["raccoon_thinking_level"] == "level_5"
        else:
            assert body["reasoning_effort"] == ("medium" if route == "native" else "low")
            assert "raccoon_thinking_level" not in body


@pytest.mark.parametrize("change", [
    {"contextWindow": 350000}, {"maxTokens": 8000}, {"contextWindow": 48000},
    {"autoRouting": {"models": [
        {"model": "unknown", "tags": ["general"], "abilityLevel": 1, "contextWindow": 300000},
    ]}},
])
async def test_same_model_budget_change_retains_explicit_level(tmp_path, change):
    async with wire_client(model="unknown") as (base, calls), protocol(tmp_path, base) as (request, state_for):
        base._client.raccoon_thinking_models = {}
        binding = _builtin_binding(base.model, maxTokens=4000)
        created = await request({"llmBinding": binding, "raccoonThinkingLevel": "level_4"})
        for meta in ({"llmBinding": {**binding, **change}}, {}):
            calls.clear()
            result = await request(meta, method="session/prompt", session_id=created["result"]["sessionId"])
            assert result["result"]["_meta"]["ok"] is True
            body = _stream_body(calls)
            assert body["raccoon_thinking_level"] == "level_4"
            assert state_for(created).session_llm._delegate._client.explicit_hosted_level is True
            assert state_for(created).llm_binding == {**binding, **change}


@pytest.mark.parametrize("deferred", [False, True])
async def test_profile_revision_preserves_explicit_level_only_on_same_endpoint(tmp_path, monkeypatch, deferred):
    async with wire_client(model="unknown") as (base, calls), protocol(tmp_path, base) as (request, state_for):
        base._client.raccoon_thinking_models = {}

        def profile(binding, *, fallback_client, allow_revision_recovery=True):
            client = fallback_client.for_model(binding["model"])
            if binding["profileRevision"] == "changed-endpoint":
                client.api_base = "https://other.example/v1"
            elif binding["profileRevision"] == "trailing-slash":
                client.api_base = client._client.api_base = client.api_base.rstrip("/") + "/"
            return client

        monkeypatch.setattr("box_agent.acp.client_for_model_profile", profile)
        binding = _profile_binding(base.model, "initial")
        if deferred:
            created = await request({"llmBinding": {**binding, "profileRevision": "changed-endpoint"}})
            binding = {**binding, "contextWindow": 48000}
            resumed = await request({"llmBinding": binding, "raccoonThinkingLevel": "level_4"},
                                    method="session/resume", session_id=created["result"]["sessionId"])
            assert "result" in resumed and state_for(created).pending_llm_binding
        else:
            created = await request({"llmBinding": binding, "raccoonThinkingLevel": "level_4"})
        for revision, inherited in [("refresh", False), ("trailing-slash", False), ("changed-endpoint", True)]:
            calls.clear()
            result = await request({"llmBinding": {**binding, "profileRevision": revision}},
                                   method="session/prompt", session_id=created["result"]["sessionId"])
            assert result["result"]["_meta"]["ok"] is True
            body = _stream_body(calls)
            assert body.get("raccoon_thinking_level") == (None if inherited else "level_4")
            assert state_for(created).session_llm._delegate._client.explicit_hosted_level is (not inherited)


async def test_prompt_validates_against_new_target_before_switching(tmp_path):
    async with wire_client(model="hosted") as (base, calls), protocol(tmp_path, base) as (request, state_for):
        base._client.raccoon_thinking_models = {
            "hosted": CAPABILITY,
            "native": UNMANAGED,
        }
        created = await request({"raccoonThinkingLevel": "level_3"})
        handle = created["result"]["sessionId"]
        state = state_for(created)
        original = state.llm_binding
        binding = _builtin_binding("native", 48000)
        rejected = await request({"llmBinding": binding, "raccoonThinkingLevel": "off", "turnId": "switch"},
                                 method="session/prompt", session_id=handle)
        assert rejected["error"]["code"] == -32602
        assert not calls and not state.agent.session_log.has_turn_binding("switch")
        assert state.llm_binding == original and state.session_llm.model == "hosted"
        assert state.raccoon_thinking_level == "level_3"
        result = await request({"llmBinding": binding, "reasoningEffort": "medium", "turnId": "switch"},
                               method="session/prompt", session_id=handle)
        assert result["result"]["_meta"]["ok"] is True
        assert state.session_llm.model == "native" and state.reasoning_effort == "medium"


@pytest.mark.parametrize("cancel", [False, True])
async def test_profile_lookup_reserves_only_its_session_until_settled(tmp_path, monkeypatch, cancel):
    from threading import Event


    entered, release = Event(), Event()

    def profile(binding, *, fallback_client, allow_revision_recovery=True):
        entered.set()
        assert release.wait(10)
        return fallback_client.for_model(binding["model"])

    monkeypatch.setattr("box_agent.acp.client_for_model_profile", profile)
    async with wire_agent(tmp_path) as (rpc, host, requests, _):
        binding = _profile_binding("new", "r")
        handle = await new(rpc, tmp_path)
        peer = await new(rpc, tmp_path)
        original = host._sessions[handle]
        restore = {"sessionId": handle, "cwd": str(tmp_path), "mcpServers": []}
        running = asyncio.create_task(prompt(rpc, handle, llmBinding=binding, turnId="switch"))
        try:
            assert await asyncio.to_thread(entered.wait, 3)
            if cancel:
                await rpc("session/cancel", {"sessionId": handle, "_meta": {"turnId": "switch"}}, notify=True)
                assert (await asyncio.wait_for(running, 2))["stopReason"] == "cancelled"
            legacy = _legacy_handle(handle)
            for method in ("session/resume", "session/load"):
                for alias in (handle, legacy):
                    with pytest.raises(RequestError) as busy:
                        await asyncio.wait_for(rpc(method, {**restore, "sessionId": alias}), 2)
                    assert busy.value.code == -32010 and busy.value.data["code"] == "SESSION_BUSY"
            assert host._sessions[handle] is original and not original._closed
            assert (await asyncio.wait_for(prompt(rpc, peer), 3))["_meta"]["ok"]
            release.set()
            if not cancel:
                assert (await asyncio.wait_for(running, 3))["_meta"]["ok"]
            await asyncio.wait_for(asyncio.gather(*tuple(host._session_creation_tasks)), 3)
            assert handle not in host._waking_prompts
            assert original.agent.session_log.has_turn_binding("switch") is (not cancel)
            bodies = [json.loads(request.content) for request in requests]
            assert [body["model"] for body in bodies if body.get("stream")] == (["test"] if cancel else ["test", "new"])
            await rpc("session/resume", {**restore, "sessionId": legacy})
            assert legacy in host._sessions
        finally:
            release.set()
            await asyncio.gather(running, return_exceptions=True)


@pytest.mark.parametrize("implicit,target_model,selection,change,expected", [
    (True, "new", "omit", {}, "level_5"),
    (True, "new", "active", {}, "level_3"),
    (True, "old", "active", {}, "level_3"),
    (True, "old", "active", {"maxTokens": None}, "level_3"),
    (True, "old", "pending", {}, "level_5"),
    (False, "new", "pending", {"contextWindow": 49000}, "level_5"),
    (False, "new", "pending", {"maxTokens": 5000}, "level_5"),
    (False, "new", "active", {"contextWindow": 320000}, None),
    (False, "new", "active", {}, None),
])
async def test_deferred_resume_level_belongs_to_target_across_budget_changes_and_wake(
    tmp_path, implicit, target_model, selection, change, expected,
):
    async with wire_client(model="old") as (base, calls):
        base._client.raccoon_thinking_models = {}
        old = _builtin_binding("old", maxTokens=4000)
        target = _builtin_binding(target_model, 48000, maxTokens=4000)
        async with aclosing(history_adapter(tmp_path, base)) as host:
            initial = {"raccoonThinkingLevel": "level_3"} if implicit else {"llmBinding": old}
            handle = (await host.new_session(str(tmp_path), **initial)).session_id
            if implicit and target_model == "old":
                client = host._sessions[handle].session_llm
                old = _builtin_binding(client.model, client.context_window, maxTokens=client.max_output_tokens)
            await host.resume_session(str(tmp_path), handle, llmBinding=target, raccoonThinkingLevel="level_5")
            assert host._sessions[handle].pending_llm_binding == target
            selected = {**(old if selection == "active" else target), **change}
            if selected["maxTokens"] is None:
                del selected["maxTokens"]
            first = {} if selection == "omit" else {"llmBinding": selected}
            for wake, meta in ((False, first), (True, {})):
                if wake:
                    await host._start_retirement(handle, host._sessions[handle], idle=True)
                calls.clear()
                reply = await host.prompt(handle, [{"type": "text", "text": "hello"}], **meta)
                assert reply.field_meta["ok"]
                body = _stream_body(calls)
                assert body["model"] == selected["model"]
                assert body.get("raccoon_thinking_level") == expected
                state = host._sessions[handle]
                assert state.llm_binding == selected and state.pending_llm_binding is None
                if "maxTokens" not in selected:
                    assert state.session_llm.max_output_tokens == old["maxTokens"]
                assert state.raccoon_thinking_level == expected
                assert getattr(state.session_llm._delegate._client, "explicit_hosted_level", False) is (expected is not None)


@pytest.mark.parametrize("reject_preflight,initial,restore_after_idle", [
    (False, None, False), (True, None, False), (True, "max", False), (False, "max", True),
])
async def test_native_fallback_after_deferred_hosted_off(
    tmp_path, monkeypatch, reject_preflight, initial, restore_after_idle,
):
    async with wire_client(model="sn-glm-5-3") as (base, calls):
        base._client.raccoon_thinking_models = {
            base.model: UNMANAGED,
            "hosted": CAPABILITY,
        }
        old = _builtin_binding(base.model, maxTokens=4000)
        target = {**old, "model": "hosted", "contextWindow": 48000}
        async with aclosing(history_adapter(tmp_path, base)) as host:
            choice = {"reasoningEffort": initial} if initial else {}
            handle = (await host.new_session(str(tmp_path), llmBinding=old, **choice)).session_id
            if restore_after_idle:
                await host._start_retirement(handle, host._sessions[handle], idle=True)
            await host.resume_session(str(tmp_path), handle, llmBinding=target, raccoonThinkingLevel="off")
            prompt = [{"type": "text", "text": "hello"}]
            if restore_after_idle:
                assert host._sessions[handle].pending_model is None and not calls
                assert (await host.prompt(handle, prompt)).field_meta["ok"]
                body = _stream_body(calls)
                assert body["model"] == "hosted" and body["raccoon_thinking_level"] == "off"
                return
            if reject_preflight:
                monkeypatch.setattr(DefaultContextEngine, "apreview_request", _blocked_preflight)
                failed = await host.prompt(handle, prompt)
                assert failed.field_meta["errorCode"] == "MODEL_SWITCH_CONTEXT_PREPARATION_FAILED"
                assert host._sessions[handle].pending_model is None
                assert not any(call.get("stream") for call in calls)
            for wake in (False, True):
                if wake:
                    await host._start_retirement(handle, host._sessions[handle], idle=True)
                calls.clear()
                meta = {} if wake or reject_preflight else {"llmBinding": old}
                await host.prompt(handle, prompt, **meta)
                body = _stream_body(calls)
                assert body["model"] == base.model and body["reasoning_effort"] == (initial or "low")
                assert "raccoon_thinking_level" not in body
                assert host._sessions[handle].agent.thinking_enabled is bool(initial)
                if reject_preflight:
                    assert host._sessions[handle].reasoning_effort == initial
                    assert host._sessions[handle].raccoon_thinking_level is None


@pytest.mark.parametrize("switch", [False, True])
async def test_unknown_gateway_rejects_prompt_effort_without_losing_preference(tmp_path, switch):
    async with wire_client(model="old") as (base, calls), protocol(tmp_path, base) as (request, state_for):
        base._client.raccoon_thinking_models = {"old": CAPABILITY} if switch else {}
        created = await request({"raccoonThinkingLevel": "level_5"})
        handle = created["result"]["sessionId"]
        state = state_for(created)
        meta = {"turnId": "retry", "reasoningEffort": "high"}
        if switch:
            meta["llmBinding"] = _builtin_binding("unknown", 48000)
        rejected = await request(meta, method="session/prompt", session_id=handle)
        assert rejected["error"]["code"] == -32602
        assert not calls and not state.agent.session_log.has_turn_binding("retry")
        assert state.resume_params.field_meta["raccoon_thinking_level"] == "level_5"
        assert state.reasoning_effort is None
        reply = await request({"turnId": "retry"}, method="session/prompt", session_id=handle)
        assert reply["result"]["_meta"]["ok"]
        body = _stream_body(calls)
        assert body["model"] == "old" and body["raccoon_thinking_level"] == "level_5"


async def test_unknown_gateway_keeps_legacy_session_effort(tmp_path):
    async with wire_client(model="unknown") as (base, calls), protocol(tmp_path, base) as (request, state_for):
        base._client.raccoon_thinking_models = {}
        created = await request({"reasoningEffort": "medium"})
        handle = created["result"]["sessionId"]
        assert state_for(created).reasoning_effort == "medium"
        for method in ("session/resume", "session/load"):
            restored = await request({"reasoningEffort": "high"}, method=method, session_id=handle)
            assert "result" in restored and state_for(created).reasoning_effort == "high"
        assert (await request({}, method="session/prompt", session_id=handle))["result"]["_meta"]["ok"]
        body = _stream_body(calls)
        assert "reasoning_effort" not in body and "raccoon_thinking_level" not in body


@pytest.mark.parametrize("file_task", [False, True], ids=["general_loop", "file_task"])
@pytest.mark.parametrize("model,window,auto,parent,child", [
    ("hosted", 48000, False, "level_5", "level_5"),
    ("sn-glm-5-3", 48000, False, "low", "low"),
    ("unknown", 350000, False, "level_5", None),
    ("unknown", 350000, True, "level_5", None),
])
async def test_prompt_delegation_uses_committed_thinking_and_main_only_fallback(
    tmp_path, file_task, model, window, auto, parent, child,
):
    source = tmp_path / "input.txt"
    source.write_text("Revenue is 42.")
    task = {"task": "Summarize the assigned material"}
    if file_task:
        task["task"] = f"Summarize the material in {source}"
    tools = iter([("tool_search", {"tool_names": ["sub_agent"]}), ("sub_agent", task)])
    requests = []

    def respond(payload):
        streaming = payload.get("stream")
        message = {"role": "assistant", "content": "ok"}
        choice = {"index": 0, "finish_reason": "stop"}
        if streaming:
            requests.append(payload)
            tool = next(tools, None)
            if tool:
                name, args = tool
                message = {"role": "assistant", "tool_calls": [{
                    "index": 0, "id": name, "type": "function",
                    "function": {"name": name, "arguments": json.dumps(args)},
                }]}
                choice["finish_reason"] = "tool_calls"
        body = {"id": "reply", "created": 1, "model": model, "choices": [choice]}
        if streaming:
            choice["delta"] = message
            body["object"] = "chat.completion.chunk"
            return httpx.Response(200, headers={"content-type": "text/event-stream"},
                                  text="data: " + json.dumps(body) + "\n\ndata: [DONE]\n\n")
        choice["message"] = message
        return httpx.Response(200, json={**body, "object": "chat.completion"})

    async with wire_client(model="old", respond=respond) as (base, _), protocol(tmp_path, base) as (request, _):
        base._client.raccoon_thinking_models = {
            "old": CAPABILITY, "hosted": CAPABILITY,
            "sn-glm-5-3": UNMANAGED,
        }
        native = model == "sn-glm-5-3"
        old = _builtin_binding("old", maxTokens=4000)
        created = await request({"llmBinding": old, **({"raccoonThinkingLevel": "off"} if native else {})})
        target = {**old, "model": model, "contextWindow": window}
        if auto:
            target["autoRouting"] = {"models": [{
                "model": model, "tags": ["general", "analysis"], "abilityLevel": 5,
                "maxTokens": 4000, "contextWindow": window,
            }]}
        meta = {"llmBinding": target, **({} if native else {"raccoonThinkingLevel": "level_5"})}
        reply = await request(meta, method="session/prompt", session_id=created["result"]["sessionId"])
        assert reply["result"]["_meta"]["ok"]
        assert [body["model"] for body in requests] == [model] * 4
        assert requests[2].get("stream") is True
        key = "reasoning_effort" if native else "raccoon_thinking_level"
        assert [body.get(key) for body in requests] == [parent, parent, child, parent]


async def test_private_deployment_gateway_accepts_explicit_level_without_catalog(tmp_path, monkeypatch):
    monkeypatch.setenv("RACCOON_PRIVATE_DEPLOYMENT", "true")
    monkeypatch.setenv("RACCOON_PRIVATE_OFFICE_URL", "https://office.corp.internal")
    async with wire_client(model="cloud-model") as (base, calls), protocol(tmp_path, base) as (request, _):
        base.api_base = base._client.api_base = "https://office.corp.internal/api/web/llm/v2"
        created = await request({"raccoonThinkingLevel": "level_3"})
        assert "result" in created
        handle = created["result"]["sessionId"]
        reply = await request({
            "llmBinding": _builtin_binding("cloud-next", 200000),
            "raccoonThinkingLevel": "level_5",
        }, method="session/prompt", session_id=handle)
        assert reply["result"]["_meta"]["ok"]
        body = _stream_body(calls)
        assert body["model"] == "cloud-next" and body["raccoon_thinking_level"] == "level_5"


@pytest.mark.parametrize("native", [False, True])
async def test_history_edit_preserves_active_model_and_defers_switch_until_normal_prompt(tmp_path, native):
    async with wire_agent(tmp_path) as (rpc, host, requests, _):
        host._llm._client.raccoon_thinking_models = {
            "large": CAPABILITY, "small": CAPABILITY,
            "sn-glm-5-3": UNMANAGED,
        }
        large = _builtin_binding("sn-glm-5-3" if native else "large", maxTokens=4000)
        small = {**large, "model": "small", "contextWindow": 48000}
        preference = {"reasoningEffort": "fast"} if native else {"raccoonThinkingLevel": "level_2"}
        level = "off" if native else "level_5"
        handle = await new(rpc, tmp_path, llmBinding=large, **preference)
        assert (await prompt(rpc, handle, turnId="original"))["_meta"]["ok"]
        await _restore(rpc, tmp_path, handle, llmBinding=small, raccoonThinkingLevel=level)
        requests.clear()
        reply = await prompt(rpc, handle, turnId="replacement",
                             historyEdit={"targetTurnId": "original", "expectedRevisionId": "initial"})
        assert reply["_meta"]["historyRevisionId"] == "replacement"
        body = _stream_body(requests)
        assert body["model"] == large["model"]
        assert body.get("reasoning_effort") == ("low" if native else None)
        assert body.get("raccoon_thinking_level") == (None if native else "level_2")
        assert host._sessions[handle].pending_llm_binding == small
        for wake in (False, True):
            if wake:
                await host._start_retirement(handle, host._sessions[handle], idle=True)
            requests.clear()
            assert (await prompt(rpc, handle))["_meta"]["ok"]
            body = _stream_body(requests)
            assert body["model"] == "small" and body["raccoon_thinking_level"] == level
            assert "reasoning_effort" not in body
            assert host._sessions[handle].pending_llm_binding is None


@pytest.mark.parametrize("gateway,meta", [
    (False, {"raccoonThinkingLevel": "off"}),
    (False, {"llmBinding": _builtin_binding("other"), "raccoonThinkingLevel": "level_1"}),
    (False, {"llmBinding": _builtin_binding("other", -1)}),
    (True, {"reasoningEffort": "medium"}),
])
async def test_legacy_prompt_validates_before_creating_session(tmp_path, monkeypatch, gateway, meta):
    root = tmp_path / "sessions"
    monkeypatch.setattr("box_agent.acp._session_storage_root", lambda _: root)
    options = {} if gateway else {"api_base": "https://inference.example/v1"}
    async with wire_agent(tmp_path, **options) as (rpc, host, requests, _):
        if gateway:
            host._llm._client.raccoon_thinking_models = {}
        peer = await new(rpc, tmp_path)
        before = set(root.iterdir())
        for _ in range(3):
            with pytest.raises(RequestError) as invalid:
                await prompt(rpc, "legacy", turnId="retry", **meta)
            assert invalid.value.code == -32602
            assert set(host._sessions) == {peer}
            assert set(root.iterdir()) == before
        assert not requests
        assert (await prompt(rpc, peer))["_meta"]["ok"]
        requests.clear()
        corrected = ({"raccoonThinkingLevel": "level_3"} if gateway else
                     {"reasoningEffort": "medium", "llmBinding": _builtin_binding("gpt-5")})
        reply = await prompt(rpc, "legacy", turnId="retry", **corrected)
        assert reply["_meta"]["ok"] and len(host._sessions) == 2
        body = _stream_body(requests)
        if gateway:
            assert body["raccoon_thinking_level"] == "level_3"
        else:
            assert body["model"] == "gpt-5" and body["reasoning_effort"] == "medium"


@pytest.mark.parametrize("choice", ["new_small", "update_pending", "replace_pending"])
async def test_local_reply_retains_latest_model_and_level(tmp_path, choice):
    async with wire_agent(tmp_path) as (rpc, host, requests, _):
        host._llm._client.raccoon_thinking_models = dict.fromkeys(("large", "small", "larger"), CAPABILITY)
        old, small = _window_bindings()
        larger = {**old, "model": "larger", "contextWindow": 350000}
        handle = await new(rpc, tmp_path, llmBinding=old, raccoonThinkingLevel="level_2")
        if choice != "new_small":
            await _restore(rpc, tmp_path, handle, llmBinding=small, raccoonThinkingLevel="level_5")
        target = larger if choice == "replace_pending" else small
        meta = {"raccoonThinkingLevel": "off"}
        if choice != "update_pending":
            meta["llmBinding"] = target
        reply = await _local_reply(rpc, host, handle, **meta)
        assert reply["stopReason"] == "end_turn" and not requests
        state = host._sessions[handle]
        if target == small:
            assert state.llm_binding == old and state.raccoon_thinking_level == "level_2"
            assert state.pending_llm_binding == small and state.pending_model.raccoon_thinking_level == "off"
        else:
            assert state.llm_binding == larger and state.pending_model is None
        for wake in (False, True):
            if wake:
                await host._start_retirement(handle, host._sessions[handle], idle=True)
            requests.clear()
            assert (await prompt(rpc, handle))["_meta"]["ok"]
            body = _stream_body(requests)
            assert body["model"] == target["model"] and body["raccoon_thinking_level"] == "off"
            assert host._sessions[handle].pending_model is None


@pytest.mark.parametrize("host_restores", [False, True])
async def test_local_reply_defers_idle_trim_until_model_switch_commits(tmp_path, host_restores):
    async with wire_agent(tmp_path) as (rpc, host, requests, _):
        host._MAX_IDLE_SESSIONS = 1
        host._llm._client.raccoon_thinking_models = {"large": CAPABILITY, "small": CAPABILITY}
        old, small = _window_bindings()
        handle = await new(rpc, tmp_path, llmBinding=old, raccoonThinkingLevel="level_2",
                           idleSessionResume=host_restores)
        state = host._sessions[handle]
        store = state.agent.session_log
        assert (await prompt(rpc, handle, turnId="first"))["_meta"]["ok"]
        await _local_reply(rpc, host, handle, llmBinding=small, raccoonThinkingLevel="off")
        peer = await new(rpc, tmp_path)
        await new(rpc, tmp_path)
        await asyncio.gather(*tuple(host._retirements.values()))
        assert peer in host._dormant
        assert host._sessions.get(handle) is state and not store._closed
        assert state.pending_llm_binding == small
        requests.clear()
        reply = await prompt(rpc, handle, turnId="replacement",
                             historyEdit={"targetTurnId": "first", "expectedRevisionId": "initial"})
        assert reply["_meta"]["historyRevisionId"] == "replacement"
        assert host._sessions[handle].pending_llm_binding == small
        assert (await prompt(rpc, handle))["_meta"]["ok"]
        assert [(b["model"], b["raccoon_thinking_level"]) for b in _stream_bodies(requests)] == [
            ("large", "level_2"), ("small", "off"),
        ]
        assert state.pending_model is None
        await new(rpc, tmp_path)
        await asyncio.gather(*tuple(host._retirements.values()))
        assert handle in host._dormant and store._closed
        assert (await prompt(rpc, handle))["_meta"]["ok"]
        assert host._sessions[handle].llm_binding == small
        assert host._sessions[handle].raccoon_thinking_level == "off"


@pytest.mark.parametrize("method", ["session/resume", "session/load"])
@pytest.mark.parametrize("reverse", [False, True])
async def test_cross_handle_restore_replaces_dormant_alias_only_on_success(tmp_path, method, reverse):
    async with wire_agent(tmp_path) as (rpc, host, requests, _):
        host._llm._client.raccoon_thinking_models = {"large": CAPABILITY, "small": CAPABILITY}
        old, small = _window_bindings()
        handle = await new(rpc, tmp_path, llmBinding=old, raccoonThinkingLevel="level_5")
        alias = _legacy_handle(handle)
        params = {"cwd": str(tmp_path), "mcpServers": []}
        if reverse:
            await _restore(rpc, tmp_path, alias, method, llmBinding=old, raccoonThinkingLevel="level_5")
            handle, alias = alias, handle
        await host._start_retirement(handle, host._sessions[handle], idle=True)
        dormant = host._dormant[handle]
        restore = {**params, "sessionId": alias, "_meta": {
            "llmBinding": small, "raccoonThinkingLevel": "off",
        }}
        with pytest.raises(RequestError):
            await rpc(method, {**restore, "cwd": str(tmp_path / "wrong-workspace")})
        assert host._dormant[handle] is dormant
        await rpc(method, restore)
        state = host._sessions[alias]
        assert (await prompt(rpc, alias))["_meta"]["ok"]
        requests.clear()
        with pytest.raises(RequestError) as stale:
            await prompt(rpc, handle)
        assert stale.value.code == -32012 and not requests
        assert host._sessions[alias] is state and handle not in host._dormant
        assert (await prompt(rpc, alias))["_meta"]["ok"]
        body = _stream_body(requests)
        assert body["model"] == "small" and body["raccoon_thinking_level"] == "off"


# Exercise every choice on both protocols, alternating the restore method.
@pytest.mark.parametrize("method,selection,model", [
    ("session/load", "omitted", "small"),
    ("session/resume", "repeat", "small"),
    ("session/load", "replace", "small"),
    ("session/resume", "omitted", "gpt-5"),
    ("session/load", "repeat", "gpt-5"),
    ("session/resume", "replace", "gpt-5"),
])
async def test_pending_switch_survives_idle_pressure_and_profile_removal(
    tmp_path, monkeypatch, method, selection, model,
):
    from box_agent.llm.model_profiles import ModelProfileUnavailable

    if model == "small":
        preference, expected_key, value = "raccoonThinkingLevel", "raccoon_thinking_level", "level_4"
    else:
        preference, expected_key, value = "reasoningEffort", "reasoning_effort", "medium"
    unavailable = set()

    def profile(binding, *, fallback_client, allow_revision_recovery=True):
        if binding["model"] in unavailable:
            raise ModelProfileUnavailable("profile revision unavailable")
        return fallback_client.for_model(binding["model"], max_output_tokens=binding["maxTokens"])

    monkeypatch.setattr("box_agent.acp.client_for_model_profile", profile)
    async with wire_agent(tmp_path) as (rpc, host, requests, _):
        host._MAX_IDLE_SESSIONS = 1
        host._llm._client.raccoon_thinking_models = {
            "large": CAPABILITY,
            "gpt-5": UNMANAGED,
        }
        old = _profile_binding("large", "old", maxTokens=4000)
        small = {**old, "model": model, "profileRevision": "new", "contextWindow": 48000}
        handle = await new(rpc, tmp_path, llmBinding=old, raccoonThinkingLevel="off", idleSessionResume=True)
        first = await rpc("session/prompt", {"sessionId": handle, "_meta": {"turnId": "first"},
                                             "prompt": [{"type": "text", "text": "Keep this decision."}]})
        assert first["_meta"]["ok"]
        await _restore(rpc, tmp_path, handle, method, llmBinding=small, idleSessionResume=True, **{preference: value})
        state = host._sessions[handle]
        pending = state.pending_model
        assert pending.llm_binding == small
        await new(rpc, tmp_path)
        await asyncio.gather(*tuple(host._retirements.values()))
        assert host._sessions.get(handle) is state and handle not in host._dormant
        requests.clear()
        unavailable.add("large")

        # Reject the wrong protocol without committing the pending model.
        invalid = {"reasoningEffort": "high"} if model == "small" else {"raccoonThinkingLevel": "off"}
        with pytest.raises(RequestError) as rejected:
            await prompt(rpc, handle, turnId="next", **invalid)
        assert rejected.value.code == -32602 and not requests
        assert state.pending_model is pending and state.llm_binding == old
        assert state.raccoon_thinking_level == "off"

        if selection == "replace":
            unavailable.add(model)
            await prompt(rpc, handle, turnId="edit",
                         historyEdit={"targetTurnId": "first", "expectedRevisionId": "initial"})
            assert state.pending_model is pending
            replacement = _builtin_binding("other", 350000, maxTokens=4000)
            assert (await prompt(rpc, handle, turnId="next", llmBinding=replacement))["_meta"]["ok"]
            assert state.llm_binding == replacement and state.pending_model is None
            edit, next_turn = _stream_bodies(requests)
            assert edit["model"] == "large" and edit["raccoon_thinking_level"] == "off"
            assert next_turn["model"] == "other"
            return
        meta = {"llmBinding": small} if selection == "repeat" else {}
        assert (await prompt(rpc, handle, turnId="next", **meta))["_meta"]["ok"]
        assert state.llm_binding == small and state.pending_model is None
        assert state.resume_params.field_meta["llm_binding"] == small
        assert state.hosted_level_target == pending.hosted_level_target
        await host._start_retirement(handle, state, idle=True)
        assert (await prompt(rpc, handle, turnId="again"))["_meta"]["ok"]
        calls = _stream_bodies(requests)
        assert [(b["model"], b[expected_key]) for b in calls] == [(model, value)] * 2
        assert "Keep this decision." in json.dumps(calls[0]["messages"])


@asynccontextmanager
async def profile_agent(tmp_path, monkeypatch):
    registry = tmp_path / "profiles.json"
    monkeypatch.setenv("BOX_AGENT_MODEL_PROFILES_FILE", str(registry))

    def publish(*routes, windows=None, outputs=None, default_model="large"):
        profiles = {rev: {"profileId": key, "profileRevision": rev, "provider": provider,
                          "apiBase": url, "apiKey": "test", "defaultModel": default_model}
                    for key, rev, url, provider in routes}
        for revision, window in (windows or {}).items():
            profiles[revision]["contextWindow"] = window
        for revision, output in (outputs or {}).items():
            profiles[revision]["maxTokens"] = output
        registry.write_text(json.dumps({"version": 1, "profiles": profiles}))

    async with wire_agent(tmp_path) as (rpc, host, requests, _):
        def record(request):
            requests.append(request)
            return completion(request, LLMProvider.OPENAI)

        transport = httpx.MockTransport(record)
        monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", transport.handle_async_request)
        yield rpc, host, requests, publish


@pytest.mark.parametrize("method,idle,failed_replay", [
    *[(method, idle, None) for method in ("session/prompt", "session/resume", "session/load")
      for idle in (False, True)],
    ("session/resume", False, "expired"),
    ("session/resume", True, "expired"),
    ("session/load", True, "cancel"),
    ("session/load", False, "cancel_binding"),
])
async def test_model_change_keeps_profile_route_until_revision_changes(tmp_path, monkeypatch, method, idle, failed_replay):
    async with profile_agent(tmp_path, monkeypatch) as (rpc, host, requests, publish):
        active = _profile_binding("large", "original", profile_id="shared", maxTokens=4000)
        publish(("shared", "original", "https://active.invalid/v1", "openai"))
        sid = await new(rpc, tmp_path, llmBinding=active)
        assert (await prompt(rpc, sid, turnId="first"))["_meta"]["ok"]
        if idle:
            await host._start_retirement(sid, host._sessions[sid], idle=True)
        requests.clear()
        if failed_replay:
            handle = _legacy_handle(sid) if idle or failed_replay == "cancel_binding" else sid
            original = host._dormant.get(sid)
            if failed_replay == "expired":
                with pytest.raises(RequestError) as expired:
                    await _restore(rpc, tmp_path, handle, llmBinding=active, replayFromTurnId="expired")
                assert expired.value.data["code"] == "REPLAY_CURSOR_NOT_FOUND"
            else:
                import box_agent.acp as acp

                entered = asyncio.Event()
                run_io = acp.run_session_io

                async def pause_send(*args, **kwargs):
                    entered.set()
                    await asyncio.Event().wait()

                async def pause_restore(fn, *args, **kwargs):
                    if fn is acp._restored_turn_state:
                        entered.set()
                        await asyncio.Event().wait()
                    return await run_io(fn, *args, **kwargs)

                with monkeypatch.context() as patch:
                    if failed_replay == "cancel_binding":
                        patch.setattr(acp, "run_session_io", pause_restore)
                    else:
                        patch.setattr(host, "_send", pause_send)
                    task = asyncio.create_task(host.load_session(str(tmp_path), handle, llmBinding=active,
                                                                 replayRequestId=42))
                    try:
                        await asyncio.wait_for(entered.wait(), 5)
                        await host.ext_method("cancel_session_replay", {"sessionId": handle, "requestId": 42})
                        with pytest.raises(RequestError) as cancelled:
                            await task
                        assert cancelled.value.data["code"] == "SESSION_REPLAY_CANCELLED"
                    finally:
                        task.cancel()
                        await asyncio.gather(task, return_exceptions=True)
            assert handle not in host._sessions and not requests
            if idle:
                assert host._dormant.get(sid) is original
        publish(("shared", "replacement", "https://other.invalid/v1", "openai"))

        async def switch(binding):
            if method == "session/prompt":
                return await prompt(rpc, sid, turnId="switch", llmBinding=binding)
            return await _restore(rpc, tmp_path, sid, method, llmBinding=binding)

        target = {**active, "model": "small"}
        sessions = host._dormant if idle or failed_replay else host._sessions
        saved = sessions[sid]
        for revision in ("original", "missing"):
            with pytest.raises(RequestError) as rejected:
                await switch({**target, "profileRevision": revision})
            assert rejected.value.code == -32602 and not requests
            assert sessions[sid] is saved and saved.llm_binding == active

        reply = await switch({**target, "profileRevision": "replacement"})
        if method != "session/prompt":
            reply = await prompt(rpc, sid, turnId="switch")
        assert reply["_meta"]["ok"]
        assert [(r.url.host, json.loads(r.content)["model"]) for r in requests] == [("other.invalid", "small")]


@pytest.mark.parametrize("source", ["connectors", "delegation", "import"])
async def test_rejected_prompt_keeps_idle_route_before_direct_wake(tmp_path, monkeypatch, source):
    async with profile_agent(tmp_path, monkeypatch) as (rpc, host, requests, publish):
        if source == "delegation":
            await rpc("initialize", {"protocolVersion": 1, "_meta": {"deviceDelegationReceiver": {"version": 1}}})
        publish(("host", "original", "https://active.invalid/v1", "openai"))
        sid = await new(rpc, tmp_path, llmBinding=_profile_binding("large", "original"))
        turn = "retry"
        if source == "import":
            from box_agent.session_import import _write_history

            turn = "8d454820-9fca-4ab2-9534-c754215eddcc"
            _write_history(host._sessions[sid].agent.session_log, [
                {"turnId": turn, "role": "user", "text": "Imported question", "timestamp": 100},
                {"turnId": turn, "role": "assistant", "text": "Imported answer", "timestamp": 101},
            ])
            attempts = [({}, -32603, "TURN_ALREADY_ACCEPTED")]
        elif source == "delegation":
            origin = {"parentSessionId": "cloud", "operationId": "op"}
            assert (await prompt(rpc, sid, turnId="first", deviceDelegation=origin))["_meta"]["ok"]
            stale = {**origin, "continuationOfTurnId": "stale"}
            attempts = [
                ({"deviceDelegation": stale}, -32602, "DEVICE_DELEGATION_CONTINUATION_MISMATCH"),
                ({"deviceDelegation": origin}, -32602, "DEVICE_DELEGATION_TURN_MISMATCH"),
            ]
        else:
            assert (await prompt(rpc, sid, turnId="first"))["_meta"]["ok"]
            attempts = [({field: "invalid"}, -32603, None) for field in
                        ("selectedConnectorIds", "connectorStatuses", "connectorStatusUnavailable")]
        await host._start_retirement(sid, host._sessions[sid], idle=True)
        snapshot = host._dormant[sid]
        requests.clear()
        publish(("host", "updated", "https://target.invalid/v1", "openai"))
        choice = {"llmBinding": _profile_binding("gpt-5", "updated"), "reasoningEffort": "high"}
        for meta, code, reason in attempts:
            with pytest.raises(RequestError) as rejected:
                await prompt(rpc, sid, turnId=turn, **choice, **meta)
            assert rejected.value.code == code
            if reason:
                assert reason in (str(rejected.value) if code == -32602 else rejected.value.data["details"])
            assert not requests and sid not in host._sessions and host._dormant.get(sid) is snapshot

        with pytest.raises(RequestError) as missing:
            await prompt(rpc, sid, turnId="next")
        assert missing.value.code == -32602 and not requests
        peer = await new(rpc, tmp_path, **choice)
        assert (await prompt(rpc, peer, turnId="peer"))["_meta"]["ok"]
        requests.clear()
        if source == "delegation":
            choice["deviceDelegation"] = {**origin, "operationId": "new-op"}
        reply = await prompt(rpc, sid, turnId="retry", **choice, selectedConnectorIds=["calendar"],
                             connectorStatuses=[], connectorStatusUnavailable="ignored")
        assert reply["_meta"]["ok"] and host._sessions[sid].selected_connector_ids == {"calendar"}
        assert [r.url.host for r in requests] == ["target.invalid"]
        assert _stream_body(requests)["reasoning_effort"] == "high"


@pytest.mark.parametrize("device,blocks,error", [
    ("other", 1, "DEVICE_EXPERT_DEVICE_MISMATCH"),
    ("current", 2, "DEVICE_EXPERT_TEXT_ONLY"),
])
async def test_rejected_device_expert_wake_keeps_original_route(tmp_path, monkeypatch, device, blocks, error):
    from unittest.mock import AsyncMock

    from box_agent.device_delegation import DeviceDelegations

    async with profile_agent(tmp_path, monkeypatch) as (rpc, host, requests, publish):
        child = {"deviceId": "current", "sessionId": "child", "turnId": "child-turn"}
        start = AsyncMock(return_value=child)
        monkeypatch.setattr(DeviceDelegations, "start", start)
        monkeypatch.setattr(DeviceDelegations, "query", AsyncMock(return_value={
            "results": [{**child, "status": "succeeded", "summary": "done"}],
        }))
        original = ("host", "original", "https://active.invalid/v1", "openai")
        publish(original)
        sid = await new(rpc, tmp_path, device={"version": 1}, deviceExpert={"id": "expert"},
                        llmBinding=_profile_binding("large", "original"))
        assert (await prompt(rpc, sid, turnId="first", sourceDeviceId="current"))["_meta"]["ok"]
        await host._start_retirement(sid, host._sessions[sid], idle=True)
        snapshot = host._dormant[sid]
        publish(("host", "updated", "https://target.invalid/v1", "openai"))
        with pytest.raises(RequestError, match=error) as rejected:
            await rpc("session/prompt", {
                "sessionId": sid, "prompt": [{"type": "text", "text": "hello"}] * blocks,
                "_meta": {"turnId": "retry", "sourceDeviceId": device,
                          "llmBinding": _profile_binding("gpt-5", "updated"), "reasoningEffort": "high"},
            })
        assert rejected.value.code == -32602 and not requests and start.await_count == 1
        assert sid not in host._sessions and host._dormant.get(sid) is snapshot
        publish(original)
        assert (await prompt(rpc, sid, turnId="retry", sourceDeviceId="current"))["_meta"]["ok"]
        assert start.await_count == 2 and start.await_args.kwargs["session_id"] == "child"
        assert host._sessions[sid].llm_binding == snapshot.llm_binding and not requests
        assert host._sessions[sid].reasoning_effort == snapshot.reasoning_effort


@pytest.mark.parametrize("method,alias", [("load", False), ("load", True), ("resume", True)])
async def test_cancel_at_replay_boundary_keeps_original_route(tmp_path, monkeypatch, method, alias):
    async with profile_agent(tmp_path, monkeypatch) as (rpc, host, requests, publish):
        publish(("host", "original", "https://active.invalid/v1", "openai"),
                ("host", "cancelled", "https://cancelled.invalid/v1", "openai"))
        sid = await new(rpc, tmp_path, llmBinding=_profile_binding("large", "original"))
        assert (await prompt(rpc, sid, turnId="first"))["_meta"]["ok"]
        await host._start_retirement(sid, host._sessions[sid], idle=True)
        snapshot = host._dormant[sid]
        requests.clear()
        handle = _legacy_handle(sid) if alias else sid
        bind = host._new_session_with_binding
        bound = asyncio.Event()

        async def signal_bound(*args, **kwargs):
            result = await bind(*args, **kwargs)
            bound.set()
            return result

        async def cancel_after_binding():
            # Resume directly on the signal, before a separate binding task's waiter could run.
            await bound.wait()
            if method == "load":
                await host.ext_method("cancel_session_replay", {"sessionId": handle, "requestId": 42})
            else:
                task.cancel()

        target = _profile_binding("large", "cancelled")
        with monkeypatch.context() as patch:
            patch.setattr(host, "_new_session_with_binding", signal_bound)
            task = asyncio.create_task(
                host.load_session(str(tmp_path), handle, llmBinding=target, replayRequestId=42)
                if method == "load" else
                host.resume_session(str(tmp_path), handle, llmBinding=target, replayFromTurnId="first")
            )
            try:
                await asyncio.wait_for(cancel_after_binding(), 5)
                if method == "load":
                    with pytest.raises(RequestError) as cancelled:
                        await task
                    assert cancelled.value.data["code"] == "SESSION_REPLAY_CANCELLED"
                else:
                    with pytest.raises(asyncio.CancelledError):
                        await task
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        assert handle not in host._sessions and host._dormant.get(sid) is snapshot
        assert (await prompt(rpc, sid, turnId="next"))["_meta"]["ok"]
        assert [req.url.host for req in requests] == ["active.invalid"]


@pytest.mark.parametrize("source,replace", [
    ("session/resume", False), ("session/load", False), ("local", False),
    ("session/resume", True), ("session/load", True),
])
async def test_reselect_active_binding_after_pending_revision_change(tmp_path, monkeypatch, source, replace):
    async with profile_agent(tmp_path, monkeypatch) as (rpc, host, requests, publish):
        active = _profile_binding("large", "original", profile_id="shared", maxTokens=4000)
        small = {**active, "profileRevision": "replacement", "model": "small", "contextWindow": 48000}
        publish(("shared", "original", "https://active.invalid/v1", "openai"))
        sid = await new(rpc, tmp_path, llmBinding=active)
        assert (await prompt(rpc, sid, turnId="first"))["_meta"]["ok"]
        requests.clear()

        # A live client can remain on its original endpoint while the pending lookup uses another.
        publish(("shared", "replacement", "https://pending.invalid/v1", "openai"))
        if source == "local":
            await _local_reply(rpc, host, sid, llmBinding=small)
        else:
            await _restore(rpc, tmp_path, sid, source, llmBinding=small)
        state = host._sessions[sid]
        assert state.pending_llm_binding == small and not requests
        if replace:
            host._start_cancelled_retirement(sid, state)
            await host._wait_for_retirement(sid)
            if source == "session/resume":
                with pytest.raises(RequestError) as rejected:
                    await prompt(rpc, sid, turnId="reselect", llmBinding=active)
                assert rejected.value.code == -32602 and not requests
                assert sid not in host._sessions and host._dormant[sid].pending_after_cancel.llm_binding == small
            publish(("shared", "renewed", "https://active.invalid/v1", "openai"))
        assert (await prompt(rpc, sid, turnId="reselect", llmBinding=active))["_meta"]["ok"]
        state = host._sessions[sid]
        assert state.pending_model is None and state.llm_binding == active
        assert (await prompt(rpc, sid, turnId="next"))["_meta"]["ok"]
        assert [(req.url.host, json.loads(req.content)["model"]) for req in requests] == [
            ("active.invalid", "large"), ("active.invalid", "large"),
        ]


@pytest.mark.parametrize("switch", [False, True])
async def test_cancel_during_checkpoint_keeps_committed_preferences(tmp_path, monkeypatch, switch):
    import threading

    async with wire_agent(tmp_path) as (rpc, host, requests, _):
        host._llm._client.raccoon_thinking_models = dict.fromkeys(("large", "other"), CAPABILITY)
        active, _ = _window_bindings()
        sid = await new(rpc, tmp_path, llmBinding=active, raccoonThinkingLevel="off")
        state = host._sessions[sid]
        entered, release = asyncio.Event(), threading.Event()
        loop = asyncio.get_running_loop()

        def pause(*args):
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(5)
            return None, None

        with monkeypatch.context() as patch:
            patch.setattr("box_agent.acp.parse_change_checkpoint_target_with_reason", pause)
            meta = {"llmBinding": {**active, "model": "other"}} if switch else {}
            running = asyncio.create_task(prompt(rpc, sid, turnId="stop", raccoonThinkingLevel="level_5", **meta))
            try:
                await asyncio.wait_for(entered.wait(), 5)
                await rpc("session/cancel", {"sessionId": sid, "_meta": {
                    "turnId": "stop", "cancelReason": "user",
                }}, notify=True)
                await asyncio.wait_for(state._prompt_control.wait_cancelled(), 2)
            finally:
                release.set()
            assert (await running)["stopReason"] == "cancelled"
        assert not _stream_bodies(requests)
        assert state.llm_binding == active and state.raccoon_thinking_level == "off"
        assert (await prompt(rpc, sid, turnId="again"))["_meta"]["ok"]
        assert [(b["model"], b["raccoon_thinking_level"]) for b in _stream_bodies(requests)] == [
            ("large", "off"),
        ]


@pytest.mark.parametrize("window", [48000, 96000, 24000])
@pytest.mark.parametrize("old_route,new_route", [
    ("proxy", "vision"), ("text", "vision"), ("proxy", "proxy"), ("proxy", "text"), ("text", "proxy"),
])
async def test_attachment_uses_target_profile_before_switch_commit(
    tmp_path, monkeypatch, window, old_route, new_route,
):
    from PIL import Image

    def binding(profile, size, route):
        limits = {"contextWindow": size, "maxTokens": 4000}
        model = f"vision-{profile}" if route == "vision" else f"text-{profile}"
        result = _profile_binding(model, profile, profile_id=profile, **limits)
        if route == "proxy":
            result.update(routingMode="auto", autoRouting={"models": [
                {"model": model, "abilityLevel": 5, "tags": ["auto", "summary"], **limits},
                {"model": f"vision-{profile}", "abilityLevel": 5, "tags": ["auto", "vision", "analysis"], **limits},
            ]})
        return result

    async with profile_agent(tmp_path, monkeypatch) as (rpc, _, requests, publish):
        active, target = binding("a", 48000, old_route), binding("b", window, new_route)
        publish(("a", "a", "https://a.invalid/v1", "openai"), ("b", "b", "https://b.invalid/v1", "openai"),
                windows={"a": 48000, "b": window}, outputs={"a": 4000, "b": 4000})
        registry = tmp_path / "profiles.json"
        data = json.loads(registry.read_text())
        data["profiles"]["a"].update(defaultModel=active["model"], imageInput=False)
        data["profiles"]["b"].update(defaultModel=target["model"], imageInput=new_route == "vision")
        registry.write_text(json.dumps(data))
        sid = await new(rpc, tmp_path, llmBinding=active, idleSessionResume=True, reasoningEffort="low")
        assert (await prompt(rpc, sid, turnId="previous", llmBinding=active))["_meta"]["ok"]
        image = tmp_path / "sample.png"
        Image.new("RGB", (32, 32), "red").save(image)
        turns = [("switch", {"llmBinding": target})]
        if old_route == "text" and new_route == "proxy":
            turns.extend([("implicit", {}), ("reselect", {"llmBinding": target})])
        for turn, meta in turns:
            requests.clear()
            reply = await rpc("session/prompt", {
                "sessionId": sid,
                "prompt": [{"type": "text", "text": "describe this image"},
                           {"type": "resource_link", "uri": image.as_uri(), "name": image.name, "mimeType": "image/png"}],
                "_meta": {"turnId": turn, **meta},
            })
            assert reply["stopReason"] == "end_turn"
            recipients = [(r.url.host, json.loads(r.content)["model"]) for r in requests if b'"image_url"' in r.content]
            assert recipients == ([] if new_route == "text" else [("b.invalid", "vision-b")])
            assert _stream_body(requests)["model"] == target["model"]


def _mock_hosted_profiles(monkeypatch):
    def profile(binding, *, fallback_client, allow_revision_recovery=True):
        client = fallback_client.for_model(binding["model"], max_output_tokens=binding["maxTokens"])
        url = f"https://{binding['model']}.xiaohuanxiong.com/v1"
        client.api_base = client._client.api_base = url
        client._client.client = client._client.client.with_options(base_url=url)
        return client

    monkeypatch.setattr("box_agent.acp.client_for_model_profile", profile)


@pytest.mark.parametrize("hosted,window", [(True, None), (False, None), (True, 48000), (True, 96000)])
@pytest.mark.parametrize("stage", ["attachment", "kernel", "dispatch"])
async def test_cancel_during_preparation_preserves_model_and_preference(tmp_path, monkeypatch, hosted, window, stage):
    if stage != "attachment":
        _mock_hosted_profiles(monkeypatch)
    async with wire_agent(tmp_path) as (rpc, host, requests, _):
        model = "large" if hosted else "gpt-5"
        host._llm._client.raccoon_thinking_models = {
            model: CAPABILITY if hosted else UNMANAGED, "other": CAPABILITY,
        }
        field = "raccoonThinkingLevel" if hosted else "reasoningEffort"
        key = "raccoon_thinking_level" if hosted else "reasoning_effort"
        old, new_value = ("off", "level_5") if hosted else ("low", "high")
        active = _builtin_binding(model, 48000, maxTokens=4000)
        if stage != "attachment":
            active = _profile_binding(model, "old", window=48000, maxTokens=4000)
        sid = await new(rpc, tmp_path, llmBinding=active, idleSessionResume=True, **{field: old})
        change = {field: new_value}
        if window:
            change["llmBinding"] = (
                _profile_binding("other", "new", profile_id="target", window=window, maxTokens=4000)
                if stage != "attachment" else _builtin_binding("other", window, maxTokens=4000)
            )
        state = host._sessions[sid]
        original_limit = state.agent.token_limit
        resume_binding = state.resume_params.field_meta["llm_binding"].copy()
        entered, release = asyncio.Event(), asyncio.Event()

        async def pause(*args, **kwargs):
            entered.set()
            await release.wait()

        with monkeypatch.context() as patch:
            if stage == "dispatch":
                from box_agent.kernel import loop

                stream_with_activity = loop._kernel_stream_with_activity

                async def wait_before_read(stream, **kwargs):
                    await pause()
                    async for event in stream_with_activity(stream, **kwargs):
                        yield event

                patch.setattr(loop, "_kernel_stream_with_activity", wait_before_read)
            elif stage == "kernel":
                patch.setattr(DefaultContextEngine, "aprepare_request", pause)
            else:
                patch.setattr(host, "_run_image_attachment_tool", pause)
            running = asyncio.create_task(prompt(rpc, sid, turnId="stop", **change))
            try:
                await asyncio.wait_for(entered.wait(), 5)
                await rpc("session/cancel", {"sessionId": sid, "_meta": {
                    "turnId": "stop", "cancelReason": "user",
                }}, notify=True)
                await asyncio.wait_for(state._prompt_control.wait_cancelled(), 2)
            finally:
                release.set()
            assert (await running)["stopReason"] == "cancelled"
        assert not _stream_bodies(requests)
        assert state.llm_binding == active
        assert state.resume_params.field_meta["llm_binding"] == resume_binding
        assert state.host_can_resume and state.resume_params.field_meta["idle_session_resume"]
        assert state.agent.token_limit == original_limit
        assert getattr(state, key) == state.resume_params.field_meta[key] == old
        assert (await prompt(rpc, sid, turnId="again"))["_meta"]["ok"]
        assert (await prompt(rpc, sid, turnId="change", **change))["_meta"]["ok"]
        assert (await prompt(rpc, sid, turnId="inherit"))["_meta"]["ok"]
        target = "other" if window else model
        assert [(body["model"], body[key]) for body in _stream_bodies(requests)] == [
            (model, old), (target, new_value), (target, new_value),
        ]
        if stage != "attachment":
            assert [r.url.host for r in requests if json.loads(r.content).get("stream")] == [
                f"{name}.xiaohuanxiong.com" for name in (model, target, target)
            ]
        assert state.resume_params.field_meta[key] == new_value


async def test_preference_only_local_reply_commits_after_write(tmp_path):
    async with wire_agent(tmp_path) as (rpc, host, requests, _):
        host._llm._client.raccoon_thinking_models = {"large": CAPABILITY}
        sid = await new(rpc, tmp_path, llmBinding=_builtin_binding("large"), raccoonThinkingLevel="off")
        reply = await _local_reply(rpc, host, sid, raccoonThinkingLevel="level_5")
        assert reply["stopReason"] == "end_turn" and not requests
        assert host._sessions[sid].resume_params.field_meta["raccoon_thinking_level"] == "level_5"
        assert (await prompt(rpc, sid, turnId="again"))["_meta"]["ok"]
        assert _stream_body(requests)["raccoon_thinking_level"] == "level_5"


@pytest.mark.parametrize("window", [None, 48000, 300000, 400000])
async def test_cancel_during_local_reply_write_does_not_stage_new_choice(tmp_path, monkeypatch, window):
    import box_agent.acp as acp

    async with wire_agent(tmp_path) as (rpc, host, requests, _):
        host._llm._client.raccoon_thinking_models = dict.fromkeys(("large", "small"), CAPABILITY)
        active, _ = _window_bindings()
        sid = await new(rpc, tmp_path, llmBinding=active, raccoonThinkingLevel="off")
        state = host._sessions[sid]
        write = acp.run_session_write

        async def stop_after_write(store, callback, *args, **kwargs):
            result = await write(store, callback, *args, **kwargs)
            if callback is acp.record_input_reply:
                state._prompt_control.request_cancel()
            return result

        monkeypatch.setattr(acp, "run_session_write", stop_after_write)
        meta = {"llmBinding": _builtin_binding("small", window, maxTokens=4000)} if window else {}
        reply = await _local_reply(rpc, host, sid, raccoonThinkingLevel="level_5", **meta)
        assert reply["stopReason"] == "cancelled" and state.pending_model is None
        assert not requests
        assert (await prompt(rpc, sid, turnId="again"))["_meta"]["ok"]
        body = _stream_body(requests)
        assert (body["model"], body["raccoon_thinking_level"]) == ("large", "off")


@pytest.mark.parametrize("saved_output", [None, 8192, 2000])
async def test_rotated_profile_caps_stale_summary_output_before_selection(tmp_path, monkeypatch, saved_output):
    async with profile_agent(tmp_path, monkeypatch) as (rpc, host, requests, publish):
        endpoint = "https://target.invalid/v1"
        publish(("target", "old", endpoint, "openai"), windows={"old": 48000}, outputs={"old": 8192})
        active = _builtin_binding("original", maxTokens=4000)
        target = _profile_binding("large", "old", profile_id="target", window=48000, routingMode="auto",
                                  autoRouting={"models": [{
                                      "model": "large", "contextWindow": 48000, "maxTokens": 8192,
                                      "abilityLevel": 5, "tags": ["summary"],
                                  }]})
        if saved_output is not None:
            target["maxTokens"] = saved_output
        sid = await new(rpc, tmp_path, llmBinding=active)
        await _local_reply(rpc, host, sid, llmBinding=target)
        state = host._sessions[sid]
        assert state.pending_llm_binding == target
        publish(("target", "new", endpoint, "openai"), windows={"new": 24000}, outputs={"new": 4000})
        expected = min(saved_output or 4000, 4000)
        for turn in ("switch", "again"):
            requests.clear()
            assert (await prompt(rpc, sid, turnId=turn))["_meta"]["ok"]
            body = _stream_body(requests)
            assert body["model"] == "large" and body["max_tokens"] == expected
            assert state.agent.token_limit == int((24000 - expected) * 0.8)
            assert state.summary_llm.context_window == 24000
            assert state.summary_llm.max_output_tokens == expected
            assert state.llm_binding == target and state.pending_model is None
            assert target["autoRouting"]["models"][0]["maxTokens"] == 8192


@pytest.mark.parametrize("previous_window", [18000, 48000])
async def test_summary_rejection_precedes_turn_and_connector_updates(tmp_path, monkeypatch, previous_window):
    from copy import deepcopy

    async with profile_agent(tmp_path, monkeypatch) as (rpc, host, requests, publish):
        publish(("target", "rev", "https://target.invalid/v1", "openai"),
                windows={"rev": 24000}, outputs={"rev": 4000})
        active = _builtin_binding("original", previous_window, maxTokens=4000)
        sid = await new(rpc, tmp_path, llmBinding=active, selectedConnectorIds=["alpha"], idleSessionResume=True)
        state = host._sessions[sid]
        original = deepcopy(state.resume_params.field_meta)
        assert state.host_can_resume and state.selected_connector_ids == {"alpha"}
        target = _profile_binding("large", "rev", profile_id="target", window=24000, maxTokens=4000)
        invalid = {**target, "routingMode": "auto", "autoRouting": {"models": [{
            "model": "tiny", "contextWindow": 8000, "maxTokens": 4000,
            "abilityLevel": 5, "tags": ["summary"],
        }]}}
        with pytest.raises(RequestError) as rejected:
            await prompt(rpc, sid, turnId="retry", llmBinding=invalid, selectedConnectorIds=["beta"])
        assert rejected.value.code == -32602 and not requests
        assert not state.agent.session_log.has_turn_binding("retry")
        assert state.selected_connector_ids == {"alpha"} and state.host_can_resume
        assert state.resume_params.field_meta == original and not state.source_text
        assert state.llm_binding == active and state.turn_counter == 0

        summaries = []
        resolve = host._summary_llm_for_session

        def capture(**kwargs):
            summary = resolve(**kwargs)
            if summary.model == "large":
                assert not state.agent.session_log.has_turn_binding("retry")
                summaries.append(summary)
            return summary

        monkeypatch.setattr(host, "_summary_llm_for_session", capture)
        assert (await prompt(rpc, sid, turnId="retry", llmBinding=target))["_meta"]["ok"]
        assert state.selected_connector_ids == {"alpha"} and state.source_text == "hello"
        assert state.agent.session_log.has_turn_binding("retry")
        assert summaries == [state.summary_llm]
        assert [body["model"] for body in _stream_bodies(requests)] == ["large"]


async def test_summary_rejection_does_not_create_implicit_session(tmp_path):
    async with wire_agent(tmp_path) as (rpc, host, requests, _):
        invalid = _builtin_binding("other", 24000, maxTokens=4000, autoRouting={"models": [{
            "model": "tiny", "contextWindow": 8000, "maxTokens": 4000,
            "abilityLevel": 5, "tags": ["summary"],
        }]})
        with pytest.raises(RequestError) as rejected:
            await prompt(rpc, "legacy", turnId="retry", llmBinding=invalid)
        assert rejected.value.code == -32602 and not requests
        assert not host._sessions


async def test_failed_replacement_route_preserves_previous_pending_model(tmp_path):
    async with wire_agent(tmp_path) as (rpc, host, requests, _):
        host._llm._client.raccoon_thinking_models = dict.fromkeys(("large", "small", "other"), CAPABILITY)
        active, small = _window_bindings()
        sid = await new(rpc, tmp_path, llmBinding=active, raccoonThinkingLevel="off")
        await _local_reply(rpc, host, sid, llmBinding=small, raccoonThinkingLevel="level_5")
        state = host._sessions[sid]
        pending = state.pending_model
        invalid = _builtin_binding("other", maxTokens=4000, autoRouting={"models": [{
            "model": "insufficient", "contextWindow": 8000, "maxTokens": 4000,
            "abilityLevel": 5, "tags": ["summary"],
        }]})
        with pytest.raises(RequestError) as rejected:
            await prompt(rpc, sid, turnId="bad", llmBinding=invalid)
        assert rejected.value.code == -32602 and not requests
        assert state.pending_model is pending and state.llm_binding == active
        assert (await prompt(rpc, sid, turnId="again"))["_meta"]["ok"]
        body = _stream_body(requests)
        assert (body["model"], body["raccoon_thinking_level"]) == ("small", "level_5")


@pytest.mark.parametrize("previous_window", [18000, 24000, 48000])
async def test_summary_route_failure_preserves_active_model_and_level(tmp_path, previous_window):
    async with wire_agent(tmp_path) as (rpc, host, requests, _):
        host._llm._client.raccoon_thinking_models = dict.fromkeys(("large", "other"), CAPABILITY)
        active = _builtin_binding("large", previous_window, maxTokens=4000)
        sid = await new(rpc, tmp_path, llmBinding=active, raccoonThinkingLevel="off")
        state = host._sessions[sid]
        original_limit, original_summary = state.agent.token_limit, state.summary_llm
        target = _builtin_binding("other", 24000, maxTokens=4000)
        invalid = {**target, "autoRouting": {"models": [{
            "model": "insufficient", "contextWindow": 8000, "maxTokens": 4000,
            "abilityLevel": 5, "tags": ["summary"],
        }]}}
        with pytest.raises(RequestError) as rejected:
            await prompt(rpc, sid, turnId="bad", llmBinding=invalid, raccoonThinkingLevel="level_5")
        assert rejected.value.code == -32602
        assert "AUTO_MODEL_CONTEXT_CAPACITY_EXCEEDED" in rejected.value.data["detail"]
        assert not requests and state.llm_binding == active and state.pending_model is None
        assert state.agent.token_limit == original_limit and state.summary_llm is original_summary
        assert state.raccoon_thinking_level == "off" and not state.session_llm.auto_model_candidates
        assert (await prompt(rpc, sid, turnId="again"))["_meta"]["ok"]
        assert (await prompt(rpc, sid, turnId="fixed", llmBinding=target, raccoonThinkingLevel="level_5"))["_meta"]["ok"]
        assert [(b["model"], b["raccoon_thinking_level"]) for b in _stream_bodies(requests)] == [
            ("large", "off"), ("other", "level_5"),
        ]


@pytest.mark.parametrize("rotate", [False, True])
async def test_summary_respects_pending_and_committed_profile_window(tmp_path, monkeypatch, rotate):
    from box_agent.kernel.context_engine import _SummaryInputBudgetExceeded

    async with profile_agent(tmp_path, monkeypatch) as (rpc, host, requests, publish):
        endpoint = "https://target.invalid/v1"
        publish(("target", "old", endpoint, "openai"), windows={"old": 48000 if rotate else 24000})
        target = _profile_binding("large", "old", profile_id="target", window=48000, maxTokens=4000,
                                  routingMode="auto", autoRouting={"models": [{
                                      "model": "large", "contextWindow": 48000, "maxTokens": 4000,
                                      "abilityLevel": 5, "tags": ["summary"],
                                  }]})
        if not rotate:
            del target["contextWindow"]
        active = _builtin_binding("original", maxTokens=4000)
        sid = await new(rpc, tmp_path, llmBinding=active)
        await _local_reply(rpc, host, sid, llmBinding=target)
        state = host._sessions[sid]
        assert state.pending_llm_binding == target
        if rotate:
            publish(("target", "new", endpoint, "openai"), windows={"new": 24000})

        observed = []
        resolve = host._summary_llm_for_session

        def capture(**kwargs):
            client = resolve(**kwargs)
            if client.model == "large":
                observed.append((state.llm_binding, client.context_window))
            return client

        monkeypatch.setattr(host, "_summary_llm_for_session", capture)
        for turn in ("switch", "again"):
            assert (await prompt(rpc, sid, turnId=turn))["_meta"]["ok"]
            assert state.llm_binding == target and state.agent.token_limit == 16000
            requests.clear()
            with pytest.raises(_SummaryInputBudgetExceeded):
                await _create_summary(state.summary_llm, [Message(role="user", content=" word" * 26000)],
                                      1, input_token_limit=state.agent.token_limit)
            assert not requests
        assert observed == [(active, 24000), (target, 24000)]


@pytest.mark.parametrize("window,expected_limit", [(8000, 3200), (24000, 16000), (96000, 35200)])
async def test_rotated_pending_profile_preflights_before_commit(tmp_path, monkeypatch, window, expected_limit):
    async with profile_agent(tmp_path, monkeypatch) as (rpc, host, requests, publish):
        endpoint = "https://target.invalid/v1"
        publish(("target", "old", endpoint, "openai"), windows={"old": 48000})
        active = _builtin_binding("original", maxTokens=4000)
        target = _profile_binding("large", "old", profile_id="target", window=48000, maxTokens=4000)
        sid = await new(rpc, tmp_path, llmBinding=active)
        await _local_reply(rpc, host, sid, llmBinding=target)
        state = host._sessions[sid]
        assert state.pending_llm_binding == target and not requests
        publish(("target", "new", endpoint, "openai"), windows={"new": window})

        previews = []
        preview = DefaultContextEngine.apreview_request

        async def observe(self, *args, **kwargs):
            previews.append((state.llm_binding, kwargs["token_limit"]))
            return await preview(self, *args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(DefaultContextEngine, "apreview_request", observe)
            reply = await rpc("session/prompt", {
                "sessionId": sid, "prompt": [{"type": "text", "text": " word" * 5000}],
                "_meta": {"turnId": "switch"},
            })
        assert previews and previews[0] == (active, expected_limit)
        if window == 8000:
            assert reply["_meta"]["errorCode"] == "MODEL_SWITCH_CONTEXT_PREPARATION_FAILED"
            assert state.llm_binding == active and state.pending_model is None
            assert not _stream_bodies(requests)
            expected_model = "original"
        else:
            assert reply["_meta"]["ok"] and state.llm_binding == target
            assert state.agent.token_limit == expected_limit
            assert state.session_llm.context_window == min(48000, window)
            # Preflight may stream a summary on the previous route before the main request.
            main_requests = [r for r in requests if r.headers.get("X-RACCOON-Call-Kind") != "context_summary"]
            assert _stream_body(main_requests)["model"] == "large"
            expected_model = "large"
        requests.clear()
        assert (await prompt(rpc, sid, turnId="again"))["_meta"]["ok"]
        assert _stream_body(requests)["model"] == expected_model


@pytest.mark.parametrize("default_model,windows", [("large", {}), ("other", {"new": 8000})])
async def test_rotated_pending_profile_requires_known_model_window(tmp_path, monkeypatch, default_model, windows):
    async with profile_agent(tmp_path, monkeypatch) as (rpc, host, requests, publish):
        endpoint = "https://target.invalid/v1"
        publish(("target", "old", endpoint, "openai"), windows={"old": 48000})
        active = _builtin_binding("original", maxTokens=4000)
        target = _profile_binding("large", "old", profile_id="target", window=48000, maxTokens=4000)
        sid = await new(rpc, tmp_path, llmBinding=active)
        await _local_reply(rpc, host, sid, llmBinding=target)
        publish(("target", "new", endpoint, "openai"), windows=windows, default_model=default_model)
        with pytest.raises(RequestError) as rejected:
            await prompt(rpc, sid, turnId="retry")
        assert rejected.value.code == -32602 and "profileRevision" in rejected.value.data["detail"]
        state = host._sessions[sid]
        assert not requests and state.llm_binding == active and state.pending_llm_binding == target
        updated = {**target, "profileRevision": "new"}
        assert (await prompt(rpc, sid, turnId="retry", llmBinding=updated))["_meta"]["ok"]
        assert state.llm_binding == updated and _stream_body(requests)["model"] == "large"


@pytest.mark.parametrize("source,attempt,change", [
    ("session/resume", "omitted", "endpoint"),
    ("session/load", "repeat", "endpoint"),
    ("local", "budget", "endpoint"),
    ("local", "omitted", "provider"),
    ("session/load", "session/resume", "endpoint"),
    ("session/resume", "session/load", "endpoint"),
    ("session/resume", "omitted", "same_route"),
    ("session/resume", "failed_replay", "same_route"),
])
async def test_pending_profile_rechecks_target_before_sending_history(tmp_path, monkeypatch, source, attempt, change):
    original = "https://target.invalid/v1"
    other = "https://other.invalid/v1"
    async with profile_agent(tmp_path, monkeypatch) as (rpc, host, requests, publish):
        publish(("target", "chosen", original, "openai"))
        old = _builtin_binding("large", maxTokens=4000)
        small = _profile_binding("gpt-5", "chosen", profile_id="target", window=48000, maxTokens=4000)
        sid = await new(rpc, tmp_path, llmBinding=old)
        assert (await prompt(rpc, sid, turnId="first"))["_meta"]["ok"]
        requests.clear()
        restore = {"sessionId": sid, "cwd": str(tmp_path), "mcpServers": []}
        choice = {"llmBinding": small, "reasoningEffort": "high"}
        if source == "local":
            await _local_reply(rpc, host, sid, **choice)
        else:
            await rpc(source, {**restore, "_meta": choice})
        state = host._sessions[sid]
        pending = state.pending_model
        assert pending is not None and pending.llm_binding == small and not requests

        if attempt == "failed_replay":
            with pytest.raises(RequestError) as expired:
                await _restore(rpc, tmp_path, sid, replayFromTurnId="expired")
            assert expired.value.data["code"] == "REPLAY_CURSOR_NOT_FOUND"
            publish(("target", "rotated", other, "openai"))
            with pytest.raises(RequestError) as rejected:
                await _restore(rpc, tmp_path, sid)
            assert rejected.value.code == -32602 and not requests

        retry = {}
        if change == "same_route":
            publish(
                ("target", "rotated", original + "/", "openai"),
                windows={"rotated": 48000}, default_model="gpt-5",
            )
            if attempt == "failed_replay":
                await _restore(rpc, tmp_path, sid, reasoningEffort="high")
                state = host._sessions[sid]
                assert state.pending_model.llm_binding == small
        else:
            if change == "provider":
                publish(("target", "rotated", original, "anthropic"))
            else:
                publish(("target", "rotated", other, "openai"))
            with pytest.raises(RequestError) as error:
                if attempt.startswith("session/"):
                    await rpc(attempt, {**restore, "_meta": {} if attempt == "session/resume" else choice})
                else:
                    meta = {"repeat": choice, "budget": {"llmBinding": {**small, "maxTokens": 4096}}}
                    await prompt(rpc, sid, turnId="retry", **meta.get(attempt, {}))
            assert error.value.code == -32602 and "route" in error.value.data["detail"]
            assert not requests and host._sessions[sid] is state and state.pending_model is pending
            assert state.llm_binding == old and not state.agent.session_log.has_turn_binding("retry")
            publish(("target", "updated", other, "openai"))
            retry = {"llmBinding": {**small, "profileRevision": "updated"}}

        assert (await prompt(rpc, sid, turnId="retry", **retry))["_meta"]["ok"]
        [main] = [r for r in requests if json.loads(r.content).get("stream")]
        assert main.url.host == ("target.invalid" if change == "same_route" else "other.invalid")
        assert json.loads(main.content)["reasoning_effort"] == "high"
        assert state.pending_model is None


async def cancel_preflight(rpc, host, handle, monkeypatch, *, retire, **meta):
    entered, release = asyncio.Event(), asyncio.Event()
    preview = DefaultContextEngine.apreview_request

    async def pause_preflight(self, *args, **kwargs):
        entered.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            if retire:
                # Simulate cleanup outliving the ACP cancellation grace period.
                await release.wait()
            raise
        return await preview(self, *args, **kwargs)

    state = host._sessions[handle]
    if retire:
        host._CANCEL_REPLY_GRACE_SECONDS = 0.1
    monkeypatch.setattr(DefaultContextEngine, "apreview_request", pause_preflight)
    running = asyncio.create_task(prompt(rpc, handle, turnId="switch", **meta))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        control = state._prompt_control
        await rpc("session/cancel", {"sessionId": handle, "_meta": {
            "turnId": "switch", "cancelReason": "user",
        }}, notify=True)
        await asyncio.wait_for(control.wait_cancelled(), 5)
        if not retire:
            release.set()
        assert (await running)["stopReason"] == "cancelled"
    finally:
        release.set()
    await host._wait_for_retirement(handle)
    assert state._retired_after_cancel is retire


@pytest.fixture
async def cancelled_profile(tmp_path, monkeypatch, request):
    async with profile_agent(tmp_path, monkeypatch) as (rpc, host, requests, publish):
        active = _profile_binding("large", "original", profile_id="large", maxTokens=4000)
        if not getattr(request, "param", False):
            del active["contextWindow"]
        small = {**active, "profileId": "small", "profileRevision": "chosen", "model": "gpt-5", "contextWindow": 48000}
        target = ("small", "chosen", "https://chosen.invalid/v1", "openai")

        def rotate(endpoint, revision="replacement", window=300_000):
            routes = [target]
            if endpoint:
                routes.append(("large", revision, f"https://{endpoint}.invalid/v1", "openai"))
            publish(*routes, windows={revision: window} if endpoint else None)

        rotate("active", "original")
        sid = await new(rpc, tmp_path, llmBinding=active)
        for turn in ("first", "second"):
            assert (await prompt(rpc, sid, turnId=turn))["_meta"]["ok"]
        await _restore(rpc, tmp_path, sid, llmBinding=small, reasoningEffort="high")
        await cancel_preflight(rpc, host, sid, monkeypatch, retire=True)
        assert host._dormant[sid].pending_after_cancel.llm_binding == small
        requests.clear()
        rotate("drift")
        yield rpc, host, requests, sid, active, small, rotate


@pytest.mark.parametrize("edit", [True, False])
async def test_cancelled_wake_validates_route_before_binding(cancelled_profile, edit):
    rpc, host, requests, sid, active, small, rotate = cancelled_profile
    snapshot = host._dormant[sid]

    async def reject(turn="retry", **meta):
        with pytest.raises(RequestError) as error:
            await prompt(rpc, sid, turnId=turn, **meta)
        if turn == "retry":
            assert error.value.code == -32602
        assert not requests and sid not in host._sessions and host._dormant[sid] is snapshot

    if edit:
        meta = {"historyEdit": {"targetTurnId": "second", "expectedRevisionId": "initial"}}
        await reject(**meta)
        # The rejected edit must not have advanced the history revision or consumed its turn ID.
        rotate("active")
        reply = await prompt(rpc, sid, turnId="retry", **meta)
        assert reply["_meta"]["historyRevisionId"] == "retry"
        assert host._sessions[sid].pending_llm_binding == small
        assert [req.url.host for req in requests] == ["active.invalid"]
        requests.clear()
        assert (await prompt(rpc, sid, turnId="next"))["_meta"]["ok"]
        assert [req.url.host for req in requests] == ["chosen.invalid"]
    else:
        # Each rejected attempt must leave the same snapshot and turn ID available.
        await reject(llmBinding={**active, "maxTokens": 4096})
        await reject(llmBinding=active)
        await reject(llmBinding={**active, "profileRevision": "missing"})
        await reject(llmBinding=small, raccoonThinkingLevel="off")
        await reject("second")
        rotate("confirmed", "updated")
        updated = {**active, "profileRevision": "updated"}
        assert (await prompt(rpc, sid, turnId="retry", llmBinding=updated))["_meta"]["ok"]
        assert host._sessions[sid].llm_binding == updated
        assert host._sessions[sid].reasoning_effort is None
        assert [req.url.host for req in requests] == ["confirmed.invalid"]
    assert host._sessions[sid].pending_model is None


@pytest.mark.parametrize("restore", ["session/prompt", "session/resume"])
@pytest.mark.parametrize("cancelled_profile", [False, True], indirect=True, ids=["implicit", "explicit"])
async def test_cancelled_switch_uses_verified_target_when_previous_budget_shrinks(
    tmp_path, cancelled_profile, restore,
):
    rpc, host, requests, sid, _, small, rotate = cancelled_profile
    snapshot = host._dormant[sid]
    rotate("active", window=32_000)  # Same endpoint, now smaller than the pending 48k target.
    if restore == "session/prompt":
        with pytest.raises(RequestError):
            await prompt(rpc, sid, turnId="second")
        assert host._dormant[sid] is snapshot and sid not in host._sessions
    else:
        await _restore(rpc, tmp_path, sid, restore, llmBinding=small, reasoningEffort="high")
        assert host._sessions[sid].pending_model is None and host._sessions[sid].llm_binding == small
    assert not requests
    assert (await prompt(rpc, sid, turnId="retry"))["_meta"]["ok"]
    assert [r.url.host for r in requests] == ["chosen.invalid"]
    assert _stream_body(requests)["reasoning_effort"] == "high"


@pytest.mark.parametrize("endpoint", ["active", "drift", None])
async def test_cancelled_wake_uses_verified_target(cancelled_profile, endpoint):
    rpc, host, requests, sid, active, small, rotate = cancelled_profile
    if endpoint is None:
        snapshot = host._dormant[sid]
        updated = {**active, "profileRevision": "replacement"}
        with pytest.raises(RequestError) as rejected:
            await prompt(rpc, sid, turnId="retry", llmBinding=updated, reasoningEffort="low",
                         selectedConnectorIds="invalid")
        assert rejected.value.code == -32603
        assert not requests and sid not in host._sessions and host._dormant.get(sid) is snapshot
    rotate(endpoint)
    meta = {"llmBinding": active} if endpoint == "active" else {}
    for turn in ("retry", "again"):
        assert (await prompt(rpc, sid, turnId=turn, **meta))["_meta"]["ok"]
        meta = {}
    state = host._sessions[sid]
    assert state.pending_model is None
    assert state.llm_binding == (active if endpoint == "active" else small)
    expected = "active.invalid" if endpoint == "active" else "chosen.invalid"
    assert [req.url.host for req in requests] == [expected, expected]
    calls = [json.loads(req.content) for req in requests]
    assert all(body["model"] == state.llm_binding["model"] for body in calls)
    if endpoint != "active":
        assert all(body["reasoning_effort"] == "high" for body in calls)


async def test_cancel_during_wake_target_lookup_preserves_snapshot(cancelled_profile, monkeypatch):
    rpc, host, requests, sid, _, small, _ = cancelled_profile
    snapshot = host._dormant[sid]
    entered, release = asyncio.Event(), asyncio.Event()
    resolve = host._resolve_session_client

    async def gated(binding, **kwargs):
        if binding == small:
            entered.set()
            await release.wait()
        return await resolve(binding, **kwargs)

    monkeypatch.setattr(host, "_resolve_session_client", gated)
    running = asyncio.create_task(prompt(rpc, sid, turnId="wake"))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        await rpc("session/cancel", {"sessionId": sid, "_meta": {"turnId": "wake"}}, notify=True)
        assert (await running)["stopReason"] == "cancelled"
    finally:
        release.set()
        await asyncio.gather(*tuple(host._session_creation_tasks), return_exceptions=True)
    assert not requests and sid not in host._sessions and host._dormant[sid] is snapshot
    assert (await prompt(rpc, sid, turnId="next"))["_meta"]["ok"]
    assert [req.url.host for req in requests] == ["chosen.invalid"]


@pytest.mark.parametrize("source,retire", [
    ("local", False), ("local", True), ("session/resume", False), ("session/load", False),
    ("current_prompt", False),
])
async def test_cancel_during_preflight_keeps_only_previously_accepted_choice(tmp_path, monkeypatch, source, retire):
    _mock_hosted_profiles(monkeypatch)
    async with wire_agent(tmp_path) as (rpc, host, requests, _):
        host._llm._client.raccoon_thinking_models = dict.fromkeys(("large", "small"), CAPABILITY)
        old = _profile_binding("large", "old", maxTokens=4000)
        small = {**old, "model": "small", "profileRevision": "new", "contextWindow": 48000}
        choice = {"llmBinding": small, "raccoonThinkingLevel": "off"}
        handle = await new(rpc, tmp_path, llmBinding=old, raccoonThinkingLevel="level_2")
        assert (await prompt(rpc, handle, turnId="first"))["_meta"]["ok"]
        if source == "local":
            await _local_reply(rpc, host, handle, **choice)
        elif source != "current_prompt":
            await _restore(rpc, tmp_path, handle, source, **choice, idleSessionResume=True)

        requests.clear()
        meta = choice if source == "current_prompt" else {}
        await cancel_preflight(rpc, host, handle, monkeypatch, retire=retire, **meta)
        assert not _stream_bodies(requests)
        if source in ("session/resume", "session/load"):
            assert host._sessions[handle].host_can_resume
            assert host._sessions[handle].resume_params.field_meta["idle_session_resume"] is True

        assert (await prompt(rpc, handle, turnId="next"))["_meta"]["ok"]
        model, level = ("large", "level_2") if source == "current_prompt" else ("small", "off")
        calls = [(req.url.host, body["model"], body["raccoon_thinking_level"])
                 for req in requests if (body := json.loads(req.content)).get("stream")]
        assert calls == [(f"{model}.xiaohuanxiong.com", model, level)]
        assert host._sessions[handle].pending_model is None


async def test_device_wake_applies_pending_choice_before_next_user_prompt(tmp_path):
    async with wire_agent(tmp_path) as (rpc, host, requests, _):
        host._llm._client.raccoon_thinking_models = dict.fromkeys(("large", "small"), CAPABILITY)
        old, small = _window_bindings()
        handle = await new(rpc, tmp_path, device={"version": 1}, llmBinding=old, raccoonThinkingLevel="level_2")
        assert (await prompt(rpc, handle, turnId="parent"))["_meta"]["ok"]
        requests.clear()
        await _local_reply(rpc, host, handle, llmBinding=small, raccoonThinkingLevel="off")
        assert not requests and host._sessions[handle].pending_llm_binding == small
        await rpc("_device/event", pending_device_result(host, handle))
        await finish_device_wake(host, handle)
        assert [(b["model"], b["raccoon_thinking_level"]) for b in _stream_bodies(requests)] == [("small", "off")]
        assert host._sessions[handle].pending_model is None


@pytest.mark.parametrize("method,target", [
    ("session/resume", "omitted"),
    ("session/load", "repeat"),
    ("session/resume", "replace"),
    ("session/load", "alternate_handle"),
    ("session/resume", "internal"),
])
async def test_cancelled_runtime_replacement_keeps_pending_model_preflight(tmp_path, method, target):
    async with wire_agent(tmp_path) as (rpc, host, requests, _):
        host._llm._client.raccoon_thinking_models = dict.fromkeys(("large", "small", "larger"), CAPABILITY)
        old, small = _window_bindings()
        larger = {**old, "model": "larger", "contextWindow": 350000}
        handle = await new(rpc, tmp_path, llmBinding=old, raccoonThinkingLevel="level_2")
        assert (await prompt(rpc, handle, turnId="first"))["_meta"]["ok"]
        await _restore(rpc, tmp_path, handle, method, llmBinding=small, raccoonThinkingLevel="off")
        host._start_cancelled_retirement(handle, host._sessions[handle])
        await host._wait_for_retirement(handle)
        assert handle in host._dormant
        requests.clear()
        if target == "internal":
            assert (await prompt(rpc, handle, turnId="next"))["_meta"]["ok"]
            body = _stream_body(requests)
            assert body["model"] == "small" and body["raccoon_thinking_level"] == "off"
            assert host._sessions[handle].pending_model is None
            return

        meta = {"raccoonThinkingLevel": "level_3"}
        if target == "alternate_handle":
            handle = _legacy_handle(handle)
        elif target == "repeat":
            meta["llmBinding"] = small
        elif target == "replace":
            meta["llmBinding"] = larger
        await _restore(rpc, tmp_path, handle, method, **meta)
        state = host._sessions[handle]
        if target == "replace":
            assert state.llm_binding == larger and state.pending_model is None
        else:
            assert state.llm_binding == old and state.pending_llm_binding == small
            await prompt(rpc, handle, turnId="edited",
                         historyEdit={"targetTurnId": "first", "expectedRevisionId": "initial"})
            assert state.pending_llm_binding == small
        assert (await prompt(rpc, handle, turnId="next"))["_meta"]["ok"]
        expected = [("larger", "level_3")] if target == "replace" else [("large", "level_2"), ("small", "level_3")]
        assert [(b["model"], b["raccoon_thinking_level"]) for b in _stream_bodies(requests)] == expected
        assert state.pending_model is None


@pytest.mark.parametrize("method", ["session/resume", "session/load"])
async def test_cross_handle_restore_keeps_pending_target_and_accepts_new_preference(tmp_path, method):
    async with wire_agent(tmp_path) as (rpc, host, requests, _):
        host._llm._client.raccoon_thinking_models = {"large": CAPABILITY, "small": CAPABILITY}
        old, small = _window_bindings()
        handle = await new(rpc, tmp_path, llmBinding=old, raccoonThinkingLevel="level_2")
        legacy = _legacy_handle(handle)
        for alias, meta in (
            (legacy, {"llmBinding": small, "raccoonThinkingLevel": "level_5"}),
            (handle, {"raccoonThinkingLevel": "level_3"}),
        ):
            await _restore(rpc, tmp_path, alias, method, **meta)
            state = host._sessions[alias]
            assert state.llm_binding == old and state.raccoon_thinking_level == "level_2"
            assert state.pending_llm_binding == small
        assert (await prompt(rpc, handle))["_meta"]["ok"]
        body = _stream_body(requests)
        assert body["model"] == "small" and body["raccoon_thinking_level"] == "level_3"


@pytest.mark.parametrize("target", ["omitted", "default", "other"])
async def test_implicit_session_resolves_each_profile_once_off_loop(tmp_path, monkeypatch, target):
    from threading import get_ident

    loop_thread = get_ident()
    reads = []

    def profile(binding, *, fallback_client, allow_revision_recovery=True):
        reads.append((binding["profileRevision"], get_ident() == loop_thread))
        return fallback_client.for_model(binding["model"])

    monkeypatch.setattr("box_agent.acp.client_for_model_profile", profile)
    async with wire_agent(tmp_path) as (rpc, host, requests, _):
        default = _profile_binding("default", "r1")
        host._default_llm_binding = default
        meta = {"raccoonThinkingLevel": "level_3", "org": "team"}
        if target == "default":
            meta["llmBinding"] = default
        elif target == "other":
            meta["llmBinding"] = {**default, "model": "other", "profileRevision": "r2"}
        assert (await prompt(rpc, "legacy", **meta))["_meta"]["ok"]
        assert reads == ([("r2", False), ("r1", False)] if target == "other" else [("r1", False)])
        req = next(req for req in requests if json.loads(req.content).get("stream"))
        body = json.loads(req.content)
        assert body["model"] == ("other" if target == "other" else "default")
        assert body["raccoon_thinking_level"] == "level_3"
        assert req.headers["X-Org-Code"] == "team"


@pytest.mark.parametrize("implicit", [True, False])
async def test_slow_profile_does_not_block_unrelated_session_creation(tmp_path, monkeypatch, implicit):
    from threading import Event

    entered, release = Event(), Event()

    def profile(binding, *, fallback_client, allow_revision_recovery=True):
        entered.set()
        assert release.wait(8)
        return fallback_client.for_model(binding["model"])

    monkeypatch.setattr("box_agent.acp.client_for_model_profile", profile)
    async with wire_agent(tmp_path) as (rpc, host, _, _):
        binding = _profile_binding("slow", "r1")
        action = (prompt(rpc, "legacy", llmBinding=binding) if implicit
                  else new(rpc, tmp_path, llmBinding=binding))
        running = asyncio.create_task(action)
        try:
            assert await asyncio.to_thread(entered.wait, 3)
            if implicit:
                assert "legacy" in host._waking_prompts
            peer = await asyncio.wait_for(new(rpc, tmp_path), 3)
            assert (await asyncio.wait_for(prompt(rpc, peer), 3))["_meta"]["ok"]
            assert not running.done()
        finally:
            release.set()
            await asyncio.gather(running, return_exceptions=True)
        assert running.result()
