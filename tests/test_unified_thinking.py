"""Host protocol -> real SDK JSON, including disabled and auxiliary requests."""
import asyncio
import json
from contextlib import asynccontextmanager

import httpx
import pytest
from acp.agent.connection import AgentSideConnection

from box_agent.acp import BoxACPAgent
from box_agent.acp.stdio_compat import StdioTransport
from box_agent.config import AgentConfig, Config, LLMConfig, ToolsConfig
from box_agent.llm import SessionBoundLLM
from box_agent.llm.reasoning import RACCOON_THINKING_LEVELS
from box_agent.kernel.context_engine import _create_summary
from box_agent.schema import Message
from tests.test_acp_org_billing import new, prompt, wire_agent
from tests.test_reasoning_disabled_policy import wire_client
from tests.test_anthropic_image_request_preflight import _client as anthropic_wire

CAPABILITY = {"supported": True, "can_disable": True, "default_level": "off",
              "display_levels": [{"value": "level_1", "label": "Minimal"},
                                 {"value": "level_3", "label": "High"},
                                 {"value": "level_5", "label": "Max"}]}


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
            if method == "session/resume":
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

@pytest.mark.parametrize("auto,fast_window", [(False, 96000), (True, 96000), (True, 48000)])
async def test_cloud_thinking_without_local_catalog(tmp_path, monkeypatch, auto, fast_window):
    monkeypatch.setenv("BOX_AGENT_RUNTIME_LOCATION", "cloud")
    base = "https://code-test.xiaohuanxiong.com/api/web/llm/v2"
    async with wire_agent(tmp_path, api_base=base) as (rpc, host, requests, _):
        binding = {"source": "builtin", "model": "fast", "contextWindow": fast_window, "maxTokens": 4000}
        if auto:
            binding["autoRouting"] = {"models": [
                {"model": "fast", "tags": ["auto", "chat"], "abilityLevel": 1},
                {"model": "advanced", "tags": ["auto", "vision"], "abilityLevel": 3},
            ]}
        routed = {**binding, "model": "advanced", "contextWindow": 96000} if auto else binding
        sid = await new(rpc, tmp_path, llmBinding=binding, raccoonThinkingLevel="level_3")
        for index, level in enumerate(("level_3", "off", "level_5", None)):
            if index:
                meta = {"llmBinding": binding, "raccoonThinkingLevel": level} if level else {}
                await rpc("session/resume", {"sessionId": sid, "cwd": str(tmp_path), "mcpServers": [], "_meta": meta})
            requests.clear()
            # Cloud sends the actual task model on prompt, without repeating the level.
            assert (await prompt(rpc, sid, turnId=f"turn-{index}", llmBinding=routed))["_meta"]["ok"]
            main, = [json.loads(r.content) for r in requests if json.loads(r.content).get("stream")
                     and not r.headers.get("X-RACCOON-Call-Kind")]
            assert main["model"] == routed["model"]
            assert main.get("raccoon_thinking_level") == level
            assert "reasoning_effort" not in main
            if level:
                await host._sessions[sid].session_llm.generate(
                    [Message(role="user", content="title")], thinking_enabled=True, call_kind="utility",
                )
                assert "raccoon_thinking_level" not in json.loads(requests[-1].content)


@pytest.mark.parametrize("selected,after_idle,level", [
    ("advanced", "fast", "level_3"),
    ("manual", "manual", None),
])
async def test_cloud_thinking_scope_survives_idle(tmp_path, monkeypatch, selected, after_idle, level):
    monkeypatch.setenv("BOX_AGENT_RUNTIME_LOCATION", "cloud")
    base = "https://code-test.xiaohuanxiong.com/api/web/llm/v2"
    async with wire_agent(tmp_path, api_base=base) as (rpc, host, requests, _):
        limits = {"contextWindow": 96000, "maxTokens": 4000}
        binding = {**limits, "source": "builtin", "model": "fast", "autoRouting": {"models": [
            {"model": "fast", "tags": ["auto", "chat"], "abilityLevel": 1},
            {"model": "advanced", "tags": ["auto", "vision"], "abilityLevel": 3},
        ]}}
        sid = await new(rpc, tmp_path, llmBinding=binding, raccoonThinkingLevel="level_3")
        for index, model in enumerate((selected, after_idle)):
            if index:
                await host._start_retirement(sid, host._sessions[sid], idle=True)
                assert sid in host._dormant
            requests.clear()
            target = {**limits, "source": "builtin", "model": model}
            result = await prompt(rpc, sid, turnId=f"turn-{index}", llmBinding=target)
            assert result["_meta"]["ok"]
            main, = [json.loads(r.content) for r in requests if json.loads(r.content).get("stream")
                     and not r.headers.get("X-RACCOON-Call-Kind")]
            assert main["model"] == model
            assert main.get("raccoon_thinking_level") == level


@pytest.mark.parametrize("private", [False, True])
@pytest.mark.parametrize("auto", [False, True])
@pytest.mark.parametrize("level", [None, "off", "level_3"])
async def test_cloud_thinking_child_inherits_task_level(tmp_path, monkeypatch, private, auto, level):
    from box_agent.tools.sub_agent_tool import SubAgentTool

    monkeypatch.setenv("BOX_AGENT_RUNTIME_LOCATION", "cloud")
    base = "https://code-test.xiaohuanxiong.com"
    if private:
        base = "https://office.example"
        monkeypatch.setenv("RACCOON_PRIVATE_DEPLOYMENT", "true")
        monkeypatch.setenv("RACCOON_PRIVATE_OFFICE_URL", base)
    async with wire_agent(tmp_path, api_base=base + "/api/web/llm/v2") as (rpc, host, requests, _):
        model = "gemini-2.5-flash"
        limits = {"contextWindow": 96000, "maxTokens": 4000}
        binding = {**limits, "source": "builtin", "model": model}
        if auto:
            binding["autoRouting"] = {"models": [
                {**limits, "model": model, "tags": ["auto", "chat", "fast"], "abilityLevel": 1},
                {**limits, "model": "advanced", "tags": ["auto", "analysis", "research", "document"], "abilityLevel": 3},
            ]}
        meta = {"raccoonThinkingLevel": level} if level is not None else {}
        sid = await new(rpc, tmp_path, llmBinding=binding, **meta)
        for turn in ("first", "wake"):
            if turn == "wake":
                await host._start_retirement(sid, host._sessions[sid], idle=True)
            requests.clear()
            assert (await prompt(rpc, sid, turnId=turn, llmBinding=binding))["_meta"]["ok"]
            state = host._sessions[sid]
            child = SubAgentTool(llm=state.session_llm, parent_tools={}, workspace_dir=str(tmp_path),
                                 thinking_enabled=state.agent.thinking_enabled)
            assert (await child.execute(task="Analyze and research a complex document with detailed reasoning")).success
            main, delegated = [r for r in requests if json.loads(r.content).get("stream")]
            assert delegated.headers["X-Raccoon-Call-Kind"] == "subagent_step"
            for request, expected in ((main, model), (delegated, "advanced" if auto else model)):
                body = json.loads(request.content)
                assert body["model"] == expected
                assert body.get("raccoon_thinking_level") == level
                if level is not None:
                    assert "reasoning_effort" not in body

        outside = state.session_llm.for_model("outside")
        await outside.generate([Message(role="user", content="task")], thinking_enabled=True, call_kind="subagent_step")
        assert "raccoon_thinking_level" not in json.loads(requests[-1].content)


async def test_cloud_thinking_survives_session_utility(tmp_path, monkeypatch):
    monkeypatch.setenv("BOX_AGENT_RUNTIME_LOCATION", "cloud")
    base = "https://code-test.xiaohuanxiong.com/api/web/llm/v2"
    async with wire_agent(tmp_path, api_base=base) as (rpc, _, requests, _):
        binding = {"source": "builtin", "model": "fast", "contextWindow": 96000, "maxTokens": 4000}
        sid = await new(rpc, tmp_path, llmBinding=binding, raccoonThinkingLevel="level_3")
        for index in range(3):
            if index == 1:
                assert (await rpc("_llm/prompt", {"sessionId": sid, "prompt": "hello"}))["text"] == "ok"
                assert requests[-1].headers["X-Raccoon-Call-Kind"] == "utility"
                assert "raccoon_thinking_level" not in json.loads(requests[-1].content)
            requests.clear()
            assert (await prompt(rpc, sid, turnId=f"turn-{index}", llmBinding=binding))["_meta"]["ok"]
            main, = [r for r in requests if json.loads(r.content).get("stream")]
            assert "X-Raccoon-Call-Kind" not in main.headers
            assert json.loads(main.content)["raccoon_thinking_level"] == "level_3"


@pytest.mark.parametrize("catalog_model", [None, "custom", "other"])
async def test_cloud_thinking_idle_profile_then_builtin(tmp_path, monkeypatch, catalog_model):
    from acp import RequestError
    from box_agent.schema import LLMProvider
    from tests.test_acp_org_billing import completion

    monkeypatch.setenv("BOX_AGENT_RUNTIME_LOCATION", "cloud")
    registry = tmp_path / "profiles.json"
    registry.write_text(json.dumps({"version": 1, "profiles": {"revision": {
        "profileId": "profile", "profileRevision": "revision", "provider": "openai",
        "apiBase": "https://inference.example/v1", "apiKey": "test", "defaultModel": "custom",
        "authFile": str(tmp_path / "auth.json") if catalog_model else "",
        "raccoonThinkingModels": {catalog_model: CAPABILITY} if catalog_model else {},
    }}}))
    monkeypatch.setenv("BOX_AGENT_MODEL_PROFILES_FILE", str(registry))
    profile_bodies = []

    async def profile_request(self, request):
        profile_bodies.append(json.loads(request.content))
        return completion(request, LLMProvider.OPENAI)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", profile_request)
    limits = {"contextWindow": 96000, "maxTokens": 4000}
    builtin = {**limits, "source": "builtin", "model": "fast"}
    profile = {**limits, "source": "profile", "model": "custom", "version": 2,
               "profileId": "profile", "profileRevision": "revision", "routingMode": "manual"}
    base = "https://code-test.xiaohuanxiong.com/api/web/llm/v2"
    async with wire_agent(tmp_path, api_base=base) as (rpc, host, requests, _):
        sid = await new(rpc, tmp_path, llmBinding=builtin, raccoonThinkingLevel="level_3")
        assert (await prompt(rpc, sid, turnId="switch", llmBinding=profile))["_meta"]["ok"]
        await host._start_retirement(sid, host._sessions[sid], idle=True)
        if catalog_model != "custom":
            with pytest.raises(RequestError) as exc:
                await rpc("session/resume", {"sessionId": sid, "cwd": str(tmp_path), "mcpServers": [],
                          "_meta": {"llmBinding": profile, "raccoonThinkingLevel": "level_3"}})
            assert exc.value.code == -32602
        profile_bodies.clear()
        assert (await prompt(rpc, sid, turnId="wake"))["_meta"]["ok"]
        assert any(body.get("stream") and body["model"] == "custom" for body in profile_bodies)
        if catalog_model == "custom":
            assert all(body.get("raccoon_thinking_level") == "level_3" for body in profile_bodies if body.get("stream"))
        else:
            assert all("raccoon_thinking_level" not in body for body in profile_bodies)
        await host._start_retirement(sid, host._sessions[sid], idle=True)
        requests.clear()
        assert (await prompt(rpc, sid, turnId="back", llmBinding=builtin))["_meta"]["ok"]
        main, = [json.loads(r.content) for r in requests if json.loads(r.content).get("stream")
                 and not r.headers.get("X-RACCOON-Call-Kind")]
        assert main["model"] == "fast"
        assert main["raccoon_thinking_level"] == "level_3"


@pytest.mark.parametrize("kind,enabled,effort,outside", [
    ("utility", False, "low", False), ("utility", True, "high", False),
    ("utility", False, "low", True), ("utility", True, "high", True),
    ("subagent_step", False, "low", False), ("title_generate", False, "low", False),
    ("context_summary", False, "low", False), ("memory_extract", False, "low", False),
])
async def test_cloud_thinking_private_gateway_native_effort(tmp_path, monkeypatch, kind, enabled, effort, outside):
    monkeypatch.setenv("BOX_AGENT_RUNTIME_LOCATION", "cloud")
    monkeypatch.setenv("RACCOON_PRIVATE_DEPLOYMENT", "true")
    monkeypatch.setenv("RACCOON_PRIVATE_OFFICE_URL", "https://office.example")
    async with wire_agent(tmp_path, api_base="https://office.example/api/web/llm/v2") as (rpc, host, requests, _):
        host._llm._client.reasoning_effort_when_disabled = "low"
        binding = {"source": "builtin", "model": "gemini-2.5-flash", "contextWindow": 96000, "maxTokens": 4000}
        initial = {**binding, "model": "fast"} if outside else binding
        sid = await new(rpc, tmp_path, llmBinding=initial, raccoonThinkingLevel="off" if outside else "level_3")
        if outside:
            assert (await prompt(rpc, sid, turnId="switch", llmBinding=binding))["_meta"]["ok"]
        await host._sessions[sid].session_llm.generate(
            [Message(role="user", content="title")], thinking_enabled=enabled, call_kind=kind,
        )
        body = json.loads(requests[-1].content)
        assert "raccoon_thinking_level" not in body
        assert body["model"] == binding["model"]
        assert body["reasoning_effort"] == effort


@pytest.mark.parametrize("runtime,endpoint", [
    ("local", "https://code-test.xiaohuanxiong.com/api/web/llm/v2"),
    ("cloud", "https://inference.example/api/web/llm/v2"),
])
async def test_cloud_thinking_requires_cloud_gateway(tmp_path, monkeypatch, runtime, endpoint):
    from acp import RequestError

    monkeypatch.setenv("BOX_AGENT_RUNTIME_LOCATION", runtime)
    async with wire_agent(tmp_path, api_base=endpoint) as (rpc, _, requests, _):
        with pytest.raises(RequestError) as exc:
            await new(rpc, tmp_path, llmBinding={"source": "builtin", "model": "fast"},
                      raccoonThinkingLevel="level_3")
        assert exc.value.code == -32602
        assert not requests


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
        base._client.raccoon_thinking_models = {base.model: {
            "managed": False, "supported": False, "can_disable": False, "display_levels": [],
        }}
        await send(SessionBoundLLM(base, raccoon_thinking_level=preference))
        assert calls[-1] == previous
        assert "raccoon_thinking_level" not in calls[-1]


@pytest.mark.parametrize("preference", ["level_5", "off"])
@pytest.mark.parametrize("capability,expected", [
    ({"managed": False, "supported": False, "can_disable": False, "display_levels": []}, "max"),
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
async def test_smaller_model_restore_uses_new_preferences_before_and_after_binding(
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
                "llmBinding": {"source": "builtin", "model": "gpt-6-astra",
                                "contextWindow": 300000, "maxTokens": 4000},
            })
            session_id = created["result"]["sessionId"]
            first = state_for(created)
            meta = {"deepThink": True,
                    "llmBinding": {"source": "builtin", "model": "gpt-6-small",
                                    "contextWindow": 48000, "maxTokens": 1000}}
            if next_value is not None:
                meta[wire_key] = next_value
            assert "result" in await request(meta, method="session/resume", session_id=session_id)
            restored = state_for(created)
            assert restored.pending_llm_binding["model"] == "gpt-6-small"
            assert restored.session_llm.model == "gpt-6-astra"
            assert getattr(restored.session_llm, "_" + preference_key) == next_value
            assert getattr(first.session_llm, "_" + preference_key) == initial
            # A second restore without an explicit target must retain the pending
            # binding while keeping the newly supplied (or reset) preference.
            meta.pop("llmBinding")
            assert "result" in await request(meta, method="session/resume", session_id=session_id)
            restored = state_for(created)
            assert restored.pending_llm_binding["model"] == "gpt-6-small"
            assert getattr(restored.session_llm, "_" + preference_key) == next_value
            messages = [Message(role="user", content="hello")]
            for model in ("gpt-6-astra", "gpt-6-small"):
                if model == "gpt-6-small":
                    result = await request({}, method="session/prompt",
                                           session_id=session_id)
                    assert "error" not in result
                    assert restored.pending_llm_binding is None
                await restored.session_llm.generate(messages, thinking_enabled=True)
                assert calls[-1]["model"] == model
                if preference_key == "raccoon_thinking_level":
                    assert calls[-1].get(preference_key) == next_value
                elif next_value is not None:
                    assert calls[-1]["reasoning_effort"] == "medium"
                else:
                    assert calls[-1].get("reasoning_effort") != "xhigh"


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
    from box_agent.llm.openai_client import OpenAIClient
    client = OpenAIClient(api_key="k", api_base=api_base, model=model)
    client.reasoning_effort = effort
    body = client._request_body_params([], None, max_tokens=8192, thinking_enabled=enabled, stream=False)
    assert not ({"reasoning_effort", "thinking", "enable_thinking", "extra_body",
                 "raccoon_thinking_level"} & body.keys())


@pytest.mark.parametrize("api_base", ["https://api.deepseek.com/v1", "https://notxiaohuanxiong.com/v1",
                                      "https://xiaohuanxiong.com.evil.example/v1"])
def test_non_gateway_api_base_keeps_native_thinking(api_base):
    from box_agent.llm.openai_client import OpenAIClient
    client = OpenAIClient(api_key="k", api_base=api_base, model="deepseek-chat")
    body = client._request_body_params([], None, max_tokens=8192, thinking_enabled=False, stream=False)
    assert body["extra_body"] == {"extra_body": {"thinking": {"type": "disabled"}}}


def test_gateway_api_base_with_catalog_uses_unified_level():
    from box_agent.llm.openai_client import OpenAIClient
    client = OpenAIClient(api_key="k", api_base="https://xiaohuanxiong.com/api/web/llm/v2", model="m")
    client.raccoon_thinking_models = {"m": CAPABILITY}
    client.raccoon_thinking_level = "level_3"
    body = client._request_body_params([], None, max_tokens=8192, thinking_enabled=True, stream=False)
    assert body["extra_body"] == {"raccoon_thinking_level": "level_3"}
    assert "reasoning_effort" not in body


def test_gateway_unmanaged_catalog_model_keeps_native_wire():
    from box_agent.llm.openai_client import OpenAIClient
    client = OpenAIClient(api_key="k", api_base="https://xiaohuanxiong.com/api/web/llm/v2", model="sn-glm-5-3")
    client.raccoon_thinking_models = {"sn-glm-5-3": {
        "managed": False, "supported": False, "can_disable": False, "display_levels": []}}
    body = client._request_body_params([], None, max_tokens=8192, thinking_enabled=False, stream=False)
    assert body["reasoning_effort"] == "low"
