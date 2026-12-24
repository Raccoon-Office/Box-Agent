"""Main requests compact or stop locally before exceeding their input budget."""

import json
from contextlib import asynccontextmanager, nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from openai import AsyncOpenAI

from box_agent.acp import BoxACPAgent
from box_agent.config import derive_context_token_limit
from box_agent.events import DoneEvent, ErrorEvent, StopReason, SummarizationEvent
from box_agent.kernel.context_engine import (
    REQUEST_INPUT_HEADROOM_TOKENS, _SUMMARY_REQUEST, _fallback_context_estimate, _summary_request,
    capture_request_usage, request_input_tokens,
)
from box_agent.llm import LLMClient, SessionBoundLLM
from box_agent.retry import RetryConfig
from box_agent.runtime import run_agent_loop
from box_agent.schema import FunctionCall, LLMProvider, Message, StreamEvent, TokenUsage, ToolCall
from box_agent.tools.base import Tool, ToolResult


@asynccontextmanager
async def wire_llm(context_window=20_000, *, max_output_tokens=1_000, route_log=None):
    requests = []

    def handle(request):
        if route_log is not None:
            route_log.append(str(request.url))
        payload = json.loads(request.content)
        requests.append(payload)
        if not payload.get("stream"):
            return httpx.Response(200, json={
                "id": "judge", "object": "chat.completion", "created": 0, "model": payload["model"],
                "choices": [{"index": 0, "message": {"role": "assistant", "content": '{"continue":false}'},
                             "finish_reason": "stop"}],
            })
        last_content = payload["messages"][-1]["content"]
        response = ("<summary>kept</summary>"
                    if isinstance(last_content, str) and last_content.startswith(_SUMMARY_REQUEST) else "done")
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, text=(
            'data: {"id":"budget","object":"chat.completion.chunk","created":0,'
            '"model":"budget-model","choices":[{"index":0,"delta":{"content":' + json.dumps(response) + '},'
            '"finish_reason":null}]}\n\n'
            'data: {"id":"budget","object":"chat.completion.chunk","created":0,'
            '"model":"budget-model","choices":[{"index":0,"delta":{},'
            '"finish_reason":"stop"}]}\n\n'
            'data: [DONE]\n\n'
        ))

    llm = LLMClient(
        api_key="test", provider=LLMProvider.OPENAI,
        api_base="https://budget.invalid/v1", model="budget-model",
        max_output_tokens=max_output_tokens, context_window=context_window,
        retry_config=RetryConfig(enabled=False),
    )
    await llm._client.client.close()
    transport = httpx.MockTransport(handle)
    llm._client.client = AsyncOpenAI(
        api_key="test", base_url=llm.api_base, max_retries=0,
        http_client=httpx.AsyncClient(transport=transport),
    )
    try:
        # Profile clients create their own transports. Capture those requests too.
        with (patch.object(httpx.AsyncHTTPTransport, "handle_async_request", transport.handle_async_request)
              if route_log is not None else nullcontext()):
            yield llm, requests
    finally:
        await llm.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("binding_source", ["builtin", "profile", "default"])
@pytest.mark.parametrize("restore, idle, host_restores", [
    ("resume_session", False, False),
    ("load_session", False, False),
    ("resume_session", True, False),
    ("load_session", True, False),
    ("resume_session", True, True),
    ("load_session", True, True),
])
async def test_smaller_model_restore_uses_previous_summary_only_for_live_sessions(
    tmp_path, monkeypatch, binding_source, restore, idle, host_restores,
):
    from acp import RequestError

    from tests.test_agent_session import session_config
    from tests.test_acp import DummyConn

    config = session_config(tmp_path)
    config.llm.context_window = 256_000
    config.llm.max_output_tokens = 63_999
    target = {"source": "builtin" if binding_source == "default" else binding_source, "model": "small-model",
              "contextWindow": 180_000, "maxTokens": 80_000}
    if binding_source == "profile":
        target.update(version=2, profileId="hosted", profileRevision="target", routingMode="manual")
    target_limit = derive_context_token_limit(180_000, 80_000)
    async with wire_llm(context_window=256_000) as (llm, requests):
        llm.max_output_tokens = 63_999
        monkeypatch.setattr("box_agent.acp.client_for_model_profile", lambda binding, **kwargs:
                            llm.for_model(binding["model"], max_output_tokens=binding["maxTokens"]))
        adapter = BoxACPAgent(DummyConn(), config, llm, [], "system")
        try:
            original_binding = {**target, "model": llm.model, "contextWindow": 256_000, "maxTokens": 63_999}
            if binding_source == "profile":
                original_binding["profileRevision"] = "original"
            initial = {} if binding_source == "default" else {"llmBinding": original_binding}
            created = await adapter.new_session(str(tmp_path), idleSessionResume=host_restores, **initial)
            original = adapter._sessions[created.session_id]
            original.agent.add_user_message("Retain the saved decision.")
            old_detail = "old investigation detail. " * 24_000
            original.agent.messages.append(Message(role="assistant", content=old_detail))
            summary_prompt = _summary_request(8_192)
            summary_estimate = _fallback_context_estimate([
                *original.agent.messages, Message(role="user", content=summary_prompt),
            ], {}, llm=llm)
            assert derive_context_token_limit(180_000, 8_192) < summary_estimate
            assert summary_estimate < derive_context_token_limit(256_000, 8_192)
            log = original.agent.session_log
            log.append_unlogged_messages(original.agent.messages[1:], turn=0, step=None)
            log.flush()

            if idle:
                await adapter._start_retirement(created.session_id, original, idle=True)
                assert created.session_id not in adapter._sessions
            if host_restores:
                assert adapter._dormant[created.session_id].params is None
                with pytest.raises(RequestError) as cold:
                    await adapter.prompt(created.session_id, [{"type": "text", "text": "Continue."}])
                assert cold.value.data["code"] == "SESSION_RESUME_REQUIRED"
            await getattr(adapter, restore)(str(tmp_path), created.session_id, llmBinding=target,
                                            executionProfile="deep", idleSessionResume=host_restores)
            assert requests == []  # Restoring a session must not run the model.
            restored = adapter._sessions[created.session_id]
            if idle:
                assert restored.llm_binding == target and restored.pending_model is None
                assert restored.agent.token_limit == target_limit
            else:
                assert restored.session_llm.model == llm.model
                assert restored.pending_llm_binding == target
            result = await adapter.prompt(created.session_id, [{"type": "text", "text": "Continue."}])

            assert result.field_meta["ok"] is True
            summary_requests = [r for r in requests if r["messages"][-1]["content"] == summary_prompt]
            if idle:
                assert summary_requests and all(r["model"] == "small-model" for r in requests)
            else:
                assert len(summary_requests) == 1
                assert summary_requests[0]["model"] == llm.model
                assert any(m.get("content") == old_detail for m in summary_requests[0]["messages"])
            assert summary_requests[0].get("max_tokens", summary_requests[0].get("max_completion_tokens")) == 8_192
            main_requests = [r for r in requests if r["model"] == "small-model" and r.get("stream")
                             and r not in summary_requests]
            assert len(main_requests) == 1
            assert requests.index(summary_requests[0]) < requests.index(main_requests[0])
            assert any("Summary:" in str(m.get("content")) for m in main_requests[0]["messages"])
            assert not any(m.get("content") == old_detail for m in main_requests[0]["messages"])
            assert llm.estimate_text_tokens(json.dumps(main_requests[0], ensure_ascii=False)) < target_limit
            assert restored.agent.token_limit == target_limit == 128_000
            assert restored.session_llm.model == "small-model"
            assert restored.pending_model is None
        finally:
            await adapter.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("restore,provider,endpoint,window,reuse", [
    ("resume_session", "openai", "https://original.invalid/v1", 48_000, False),
    ("load_session", "openai", "https://original.invalid/v1", 300_000, False),
    ("prompt", "openai", "https://original.invalid/v1/", 300_000, True),
    ("prompt", "openai", "https://other.invalid/v1", 300_000, False),
    ("prompt", "openai", "https://original.invalid/other", 300_000, False),
    ("prompt", "anthropic", "https://original.invalid/v1", 300_000, False),
])
async def test_idle_compaction_checks_recovered_profile_route(tmp_path, monkeypatch, restore, provider, endpoint, window, reuse):
    from acp import RequestError
    from tests.test_acp import DummyConn
    from tests.test_agent_session import session_config

    registry = tmp_path / "profiles.json"
    monkeypatch.setenv("BOX_AGENT_MODEL_PROFILES_FILE", str(registry))
    old = {"source": "profile", "version": 2, "profileId": "large", "profileRevision": "old",
           "routingMode": "manual", "model": "large"}
    target = {"source": "builtin", "model": "small", "contextWindow": 120_000, "maxTokens": 4000}

    def publish(revision, protocol, url):
        profile = {"profileId": "large", "profileRevision": revision, "provider": protocol,
                   "apiBase": url, "apiKey": "test", "defaultModel": "large", "maxTokens": 4000,
                   "contextWindow": 300_000 if revision == "old" else window}
        registry.write_text(json.dumps({"version": 1, "profiles": {revision: profile}}))

    publish("old", "openai", "https://original.invalid/v1")
    urls = []
    async with wire_llm(context_window=256_000, route_log=urls) as (llm, requests):
        adapter = BoxACPAgent(DummyConn(), session_config(tmp_path), llm, [], "system")
        try:
            sid = (await adapter.new_session(str(tmp_path), llmBinding=old,
                                             idleSessionResume=restore != "prompt")).session_id
            state = adapter._sessions[sid]
            state.agent.add_user_message("Retain the saved decision.")
            state.agent.messages.append(Message(role="assistant", content="old investigation detail. " * 24_000))
            log = state.agent.session_log
            log.append_unlogged_messages(state.agent.messages[1:], turn=0, step=None)
            log.flush()
            await adapter._start_retirement(sid, state, idle=True)
            publish("replacement", provider, endpoint)
            if restore != "prompt":
                def unexpected_lookup(*args, **kwargs):
                    pytest.fail("Cold restore must not reopen the old profile for compaction")

                monkeypatch.setattr("box_agent.acp.client_for_model_profile", unexpected_lookup)
                await getattr(adapter, restore)(str(tmp_path), sid, llmBinding=target, idleSessionResume=True)
                assert not urls
                assert adapter._sessions[sid].pending_model is None
                assert adapter._sessions[sid].llm_binding == target
            elif not reuse:
                snapshot = adapter._dormant[sid]
                with pytest.raises(RequestError) as rejected:
                    await adapter.prompt(sid, [{"type": "text", "text": "Continue."}], turnId="retry")
                assert rejected.value.code == -32602 and not urls
                assert sid not in adapter._sessions and adapter._dormant[sid] is snapshot
            meta = {"llmBinding": target} if restore == "prompt" else {}
            result = await adapter.prompt(sid, [{"type": "text", "text": "Continue."}], turnId="retry", **meta)
            assert result.field_meta["ok"]
            summary_url = "https://original.invalid/v1/" if reuse else "https://budget.invalid/v1/"
            assert len(urls) >= 2 and all(url.startswith(summary_url) for url in urls[:-1])
            assert urls[-1].startswith("https://budget.invalid/v1/")
            assert any(r["messages"][-1]["content"].startswith(_SUMMARY_REQUEST) for r in requests)
            assert requests[-1]["model"] == "small"
        finally:
            await adapter.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("restore", ["resume_session", "load_session"])
async def test_idle_restore_can_use_smaller_model_after_old_profile_disappears(tmp_path, monkeypatch, restore):
    from acp import RequestError
    from box_agent.llm.model_profiles import ModelProfileUnavailable
    from tests.test_acp import DummyConn
    from tests.test_agent_session import session_config

    old = {"source": "profile", "version": 2, "profileId": "old", "profileRevision": "original",
           "routingMode": "manual", "model": "large", "contextWindow": 256_000, "maxTokens": 4000}
    target = {"source": "builtin", "model": "gpt-5", "contextWindow": 48_000, "maxTokens": 4000}
    async with wire_llm(context_window=256_000) as (llm, requests):
        adapter = BoxACPAgent(DummyConn(), session_config(tmp_path), llm, [], "system")
        monkeypatch.setattr("box_agent.acp.client_for_model_profile", lambda binding, **kwargs:
                            llm.for_model(binding["model"], max_output_tokens=binding["maxTokens"]))
        try:
            created = await adapter.new_session(str(tmp_path), llmBinding=old, reasoningEffort="high",
                                                idleSessionResume=True)
            handle = created.session_id
            original = adapter._sessions[handle]
            original.agent.add_user_message("Keep this decision.")
            await adapter._start_retirement(handle, original, idle=True)

            def missing_profile(binding, **kwargs):
                raise ModelProfileUnavailable("profile revision unavailable")

            monkeypatch.setattr("box_agent.acp.client_for_model_profile", missing_profile)
            restore_session = getattr(adapter, restore)
            # An invalid target must still fail without consuming the idle snapshot.
            with pytest.raises(RequestError) as rejected:
                await restore_session(str(tmp_path), handle, llmBinding={**old, "profileRevision": "invalid"})
            assert rejected.value.code == -32602 and handle in adapter._dormant and not requests
            await restore_session(str(tmp_path), handle, llmBinding=target, reasoningEffort="medium")
            restored = adapter._sessions[handle]
            assert not requests and restored.pending_model is None
            assert restored.llm_binding == target
            assert restored.agent.token_limit == derive_context_token_limit(48_000, 4000)
            result = await adapter.prompt(handle, [{"type": "text", "text": "Continue."}])
            assert result.field_meta["ok"]
            [main] = [request for request in requests if request.get("stream")]
            assert main["model"] == "gpt-5" and main["reasoning_effort"] == "medium"
            assert any(message.get("content") == "Keep this decision." for message in main["messages"])
        finally:
            await adapter.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("context_window", [None, 80_000])
async def test_main_request_resizes_openai_output_only_when_the_window_requires_it(context_window):
    original_messages = [Message(role="system", content="system"), Message(role="user", content="中" * 28_000)]
    async with wire_llm(context_window=context_window, max_output_tokens=64_000) as (llm, requests):
        session = SessionBoundLLM(llm)
        estimated_input = request_input_tokens(original_messages, {}, llm=session)
        events = [event async for event in run_agent_loop(
            llm=session, messages=list(original_messages), tools={}, max_steps=1,
        )]
        assert not any(isinstance(event, (SummarizationEvent, ErrorEvent)) for event in events)
        assert len(requests) == 1
        expected = (64_000 if context_window is None
                    else context_window - estimated_input - REQUEST_INPUT_HEADROOM_TOKENS)
        assert requests[0]["max_tokens"] == expected

        await llm.generate([Message(role="user", content="hello")])
        assert requests[1]["max_tokens"] == llm.max_output_tokens == 64_000


@pytest.mark.asyncio
async def test_acp_binding_can_configure_more_output_than_the_window(tmp_path):
    from tests.test_agent_session import session_config
    from tests.test_acp import DummyConn

    async with wire_llm(context_window=180_000, max_output_tokens=64_000) as (llm, requests):
        adapter = BoxACPAgent(DummyConn(), session_config(tmp_path), llm, [], "system")
        try:
            created = await adapter.new_session(str(tmp_path), llmBinding={
                "source": "builtin", "model": llm.model, "contextWindow": 48_000, "maxTokens": 64_000,
            })
            assert adapter._sessions[created.session_id].agent.token_limit == 22_400
            response = await adapter.prompt(created.session_id, [{"type": "text", "text": "Hello."}])
            assert response.field_meta["ok"] is True
            main_request = next(request for request in requests if request.get("stream"))
            assert 20_000 <= main_request["max_tokens"] < 48_000
        finally:
            await adapter.aclose()


@pytest.mark.asyncio
async def test_long_text_that_fits_the_estimated_window_reaches_provider_without_compaction():
    user_text = "请整理工作计划和待办。\n" * 800
    messages = [Message(role="system", content="system"), Message(role="user", content=user_text)]
    async with wire_llm() as (llm, requests):
        events = [event async for event in run_agent_loop(
            llm=llm, messages=messages, tools={},
            token_limit=derive_context_token_limit(20_000, 1_000), max_steps=1,
        )]
    assert len(requests) == 1
    assert requests[0]["messages"][-1]["content"] == user_text
    assert not any(isinstance(event, (SummarizationEvent, ErrorEvent)) for event in events)


@pytest.mark.asyncio
@pytest.mark.parametrize("change_schema", [False, True])
async def test_provider_usage_guides_next_request_and_charges_changed_tools(change_schema):
    class ReadTool(Tool):
        name = "read_data"
        description = "Read data."
        parameters = {"type": "object", "properties": {}}

        async def execute(self):
            if change_schema:
                self.description = "Extra usage guidance. " * 5_000
            return ToolResult(success=True, content="工具返回的结果。\n" * 650)

    class Provider:
        estimate_text_tokens = LLMClient.estimate_text_tokens

        def __init__(self):
            self.main_requests = []

        async def generate_stream(self, messages, **kwargs):
            if kwargs.get("call_kind") == "context_summary":
                yield StreamEvent(type="text", delta="<summary>Continue.</summary>")
                yield StreamEvent(type="finish", finish_reason="stop")
                return
            self.main_requests.append(list(messages))
            if len(self.main_requests) == 1:
                yield StreamEvent(
                    type="finish", finish_reason="tool_calls",
                    tool_calls=[ToolCall(id="read-1", type="function", function=FunctionCall(
                        name="read_data", arguments={},
                    ))],
                    usage=TokenUsage(prompt_tokens=4_500, completion_tokens=30, total_tokens=4_530),
                )
            else:
                yield StreamEvent(type="text", delta="done")
                yield StreamEvent(type="finish", finish_reason="stop")

    provider = Provider()
    events = [event async for event in run_agent_loop(
        llm=provider,
        messages=[Message(role="system", content="system"),
                  Message(role="user", content="请整理工作计划和待办。\n" * 800)],
        tools={"read_data": ReadTool()}, token_limit=17_100, max_steps=2,
    )]

    assert len(provider.main_requests) == 2
    if change_schema:
        summary, = (event for event in events if isinstance(event, SummarizationEvent))
        assert summary.mode == "fallback" and summary.estimated_after <= 17_100
        assert "请整理工作计划和待办" in provider.main_requests[-1][-1].content
        assert not any(isinstance(event, ErrorEvent) for event in events)
        assert events[-1].stop_reason == StopReason.END_TURN
    else:
        assert any(message.role == "tool" and "工具返回的结果" in message.content
                   for message in provider.main_requests[-1])
        assert not any(isinstance(event, (SummarizationEvent, ErrorEvent)) for event in events)


@pytest.mark.asyncio
@pytest.mark.parametrize("previous_usage", [False, True])
async def test_underestimated_unicode_input_only_sends_bounded_excerpts(previous_usage):
    original = "START " + "龘 " * 17_000 + " END"
    messages = [Message(role="system", content="system")]
    if previous_usage:
        messages.append(Message(role="assistant", content="old answer",
                                usage=TokenUsage(prompt_tokens=1_000, total_tokens=1_000)))
    messages.append(Message(role="user", content=original))
    async with wire_llm() as (llm, requests):
        events = [event async for event in run_agent_loop(
            llm=llm, messages=messages, tools={},
            token_limit=derive_context_token_limit(20_000, 1_000), max_steps=1,
        )]
    request, = requests
    assert any(isinstance(event, SummarizationEvent) and event.mode == "fallback" for event in events)
    assert not any(isinstance(event, ErrorEvent) for event in events)
    assert events[-1].stop_reason == StopReason.END_TURN
    head = messages[1]
    assert head.compaction_node == "fallback_head" and head.earlier_user_messages == [original]
    sent = request["messages"][-1]["content"]
    assert "START " in sent and " END" in sent and "latest request content omitted" in sent
    assert original not in sent
    wire = [Message(role=m["role"], content=m["content"]) for m in request["messages"]]
    assert _fallback_context_estimate(wire, {}, llm=llm) <= derive_context_token_limit(20_000, 1_000)


@pytest.mark.parametrize("change", ["same", "removed", "duplicate", "text", "role", "image"])
def test_measured_request_prices_net_changes_to_appended_content(change):
    llm = SimpleNamespace(
        model="model", provider="openai", api_base="https://budget.invalid/v1",
        estimate_text_tokens=lambda text: (len(text.encode("utf-8")) + 1) // 2,
    )
    history = [Message(role="system", content="system"), Message(role="user", content="task")]
    overlay = Message(role="user", source="runtime", content="memory " * 100)
    if change == "image":
        overlay.content = [{"type": "input_image", "data": "AAAA", "width": 64, "height": 64}]
    usage = TokenUsage(prompt_tokens=1_000, completion_tokens=10, total_tokens=1_010)
    usage._request_snapshot = capture_request_usage([*history, overlay], len(history), [], llm)
    response = Message(role="assistant", content="answer", usage=usage)
    current = [overlay.model_copy(deep=True)]
    if change == "removed":
        current = []
    elif change == "duplicate":
        current.append(overlay.model_copy(deep=True))
    elif change == "text":
        current[0].content = "changed memory " * 100
    elif change == "role":
        current[0].role = "system"
    elif change == "image":
        current[0].content[0]["data"] = "BBBB"

    estimate = request_input_tokens([*history, response, *current], {}, llm=llm)
    before = _fallback_context_estimate([*history, overlay], {}, llm=llm)
    after = _fallback_context_estimate([*history, *current], {}, llm=llm)
    assert estimate == 1_010 + after - before


@pytest.mark.parametrize("snapshot_mode", ["missing", "different-route"])
def test_only_a_route_mismatch_replaces_the_provider_usage_anchor(snapshot_mode):
    llm = SimpleNamespace(
        model="model", provider="openai", api_base="https://budget.invalid/v1",
        estimate_text_tokens=lambda text: (len(text.encode("utf-8")) + 1) // 2,
    )
    history = [Message(role="system", content="system"), Message(role="user", content="龘 " * 5_000)]
    overlay = Message(role="user", source="runtime", content="memory " * 100)
    usage = TokenUsage(prompt_tokens=1_000, completion_tokens=10, total_tokens=1_010)
    if snapshot_mode == "different-route":
        usage._request_snapshot = capture_request_usage([*history, overlay], len(history), [], llm)
        llm.model = "other-model"
    messages = [*history, Message(role="assistant", content="answer", usage=usage), overlay]

    estimate = request_input_tokens(messages, {}, llm=llm)
    if snapshot_mode == "different-route":
        assert estimate == _fallback_context_estimate(messages, {}, llm=llm)
        assert estimate > 10_000
    else:
        assert estimate == 1_010 + _fallback_context_estimate([overlay], {}, llm=llm)


@pytest.mark.asyncio
@pytest.mark.parametrize("large_result", [False, True])
async def test_repeated_memory_does_not_compact_fitting_requests_but_new_overflow_does(large_result):
    class ReadTool(Tool):
        name = "read_data"
        description = "Read data."
        parameters = {"type": "object", "properties": {"page": {"type": "integer"}}, "required": ["page"]}

        async def execute(self, page):
            return ToolResult(success=True, content="龘 " * 5_000 if large_result else "read complete")

    class Provider:
        estimate_text_tokens = LLMClient.estimate_text_tokens

        def __init__(self):
            self.main_requests = []

        async def generate_stream(self, messages, **kwargs):
            if kwargs.get("call_kind") == "context_summary":
                yield StreamEvent(type="text", delta="<summary>Continue the task.</summary>")
                yield StreamEvent(type="finish", finish_reason="stop")
                return
            self.main_requests.append(list(messages))
            if len(self.main_requests) < 3:
                yield StreamEvent(
                    type="finish", finish_reason="tool_calls",
                    tool_calls=[ToolCall(id=f"read-{len(self.main_requests)}", type="function",
                                         function=FunctionCall(name="read_data", arguments={"page": len(self.main_requests)}))],
                    usage=TokenUsage(prompt_tokens=2_300, completion_tokens=30, total_tokens=2_330),
                )
            else:
                yield StreamEvent(type="text", delta="done")
                yield StreamEvent(type="finish", finish_reason="stop")

    provider = Provider()
    memory_text = "saved memory " * 230
    memory = SimpleNamespace(auto_match_context=lambda query: [{"text": memory_text}])
    events = [event async for event in run_agent_loop(
        llm=provider, tools={"read_data": ReadTool()}, memory_manager=memory,
        messages=[Message(role="system", content="system"), Message(role="user", content="task")],
        token_limit=3_000, max_steps=3,
    )]
    if large_result:
        assert any(isinstance(event, SummarizationEvent) for event in events)
        assert not any("龘 " * 5_000 in str(message.content)
                       for request in provider.main_requests[1:] for message in request)
    else:
        assert len(provider.main_requests) == 3, [
            event for event in events if isinstance(event, (ErrorEvent, DoneEvent))
        ]
        assert all(sum(memory_text in str(message.content) for message in request) == 1
                   for request in provider.main_requests)
        assert not any(isinstance(event, (SummarizationEvent, ErrorEvent)) for event in events)


@pytest.mark.asyncio
async def test_larger_run_budget_is_clamped_to_model_before_compacting_and_sending():
    messages = [
        Message(role="system", content="system"),
        Message(role="user", content="old request"),
        Message(role="assistant", content="龘 " * 20_000),
        *(Message(role="assistant", content=f"recent result {index}") for index in range(6)),
        Message(role="user", content="continue"),
    ]
    async with wire_llm() as (llm, requests):
        events = [event async for event in run_agent_loop(
            llm=llm, messages=messages, tools={}, token_limit=35_100, max_steps=1,
        )]
    compaction = next(event for event in events if isinstance(event, SummarizationEvent))
    assert compaction.token_limit == derive_context_token_limit(20_000, 1_000)
    assert compaction.mode == "summary" and compaction.summary_calls == 1
    assert compaction.head_truncated and compaction.summary_retries == 1
    assert len(requests) == 2
    sent = [Message(role=message["role"], content=message["content"]) for message in requests[-1]["messages"]]
    assert _fallback_context_estimate(sent, None, llm=llm) <= compaction.token_limit
    assert requests[-1]["messages"][-1]["content"] == "continue"
    assert not [event for event in events if isinstance(event, ErrorEvent)]


class LargeSchemaTool(Tool):
    name = "large_tool"
    parameters = {"type": "object", "properties": {}}

    def __init__(self, size: int) -> None:
        self._size = size

    @property
    def description(self) -> str:
        return "schema " * self._size

    async def execute(self):
        pytest.fail("Budget validation must not execute tools")


@pytest.mark.asyncio
async def test_new_tool_schema_exceeding_main_budget_stops_before_summary():
    messages = [
        Message(role="system", content="system"),
        Message(role="user", content="before tool activation"),
        Message(role="assistant", content="old answer",
                usage=TokenUsage(prompt_tokens=1_000, total_tokens=1_000)),
        Message(role="user", content="continue"),
    ]
    async with wire_llm() as (llm, requests):
        events = [event async for event in run_agent_loop(
            llm=llm, messages=messages, tools={"large_tool": LargeSchemaTool(25_000)},
            token_limit=17_100, max_steps=1,
        )]
    assert requests == []
    assert not any(isinstance(event, SummarizationEvent) for event in events)
    error = next(event for event in events if isinstance(event, ErrorEvent))
    assert error.error_code == "CONTEXT_INPUT_BUDGET_EXCEEDED"
    assert events[-1].stop_reason == StopReason.ERROR
    assert [m.content for m in messages] == ["system", "before tool activation", "old answer", "continue"]


@pytest.mark.asyncio
async def test_schema_that_only_exceeds_summary_budget_still_allows_independent_summary():
    messages = [
        Message(role="system", content="system"),
        Message(role="user", content="old request"),
        Message(role="assistant", content="龘 " * 20_000),
        Message(role="user", content="continue"),
    ]
    async with wire_llm() as (llm, requests), wire_llm(context_window=6_000) as (summary, summaries):
        events = [event async for event in run_agent_loop(
            llm=llm, summary_llm=summary, messages=messages, tools={"large_tool": LargeSchemaTool(4_000)},
            token_limit=17_100, max_steps=1,
        )]
    assert not any(isinstance(event, ErrorEvent) for event in events)
    assert any(isinstance(event, SummarizationEvent) and event.summary_path == "independent" for event in events)
    assert len(summaries) == 1 and not summaries[0].get("tools")
    assert summaries[0]["messages"][-1]["content"].startswith(_SUMMARY_REQUEST)
    assert len(requests) == 1 and requests[0]["tools"][0]["function"]["name"] == "large_tool"


@pytest.mark.parametrize("binding,client_window,expected", [
    ({"source": "builtin", "model": "other", "contextWindow": 40_000}, 8_000, 40_000),
    ({"source": "builtin", "model": "configured", "contextWindow": 80_000}, 40_000, 80_000),
    ({"source": "profile", "model": "other"}, 8_000, 8_000),
    ({"source": "builtin", "model": "other", "autoRouting": {"models": [
        {"model": "other", "contextWindow": 8_000},
    ]}}, None, 8_000),
    (None, None, 40_000),
    (None, 80_000, 40_000),
])
def test_acp_prefers_explicit_model_window_and_falls_back_to_known_capacity(binding, client_window, expected):
    host = SimpleNamespace(
        _config=SimpleNamespace(llm=SimpleNamespace(model="configured", context_window=40_000,
                                                   max_output_tokens=1_000)),
        _llm=SimpleNamespace(model="configured"),
    )
    window, output = BoxACPAgent._context_capabilities_for_binding(
        host, binding, llm=SimpleNamespace(context_window=client_window, max_output_tokens=2_000),
    )
    assert (window, output) == (expected, 2_000)


def test_switching_to_model_without_known_capacity_fails_locally():
    host = SimpleNamespace(
        _config=SimpleNamespace(llm=SimpleNamespace(model="configured", context_window=40_000,
                                                   max_output_tokens=1_000)),
        _llm=SimpleNamespace(model="configured"),
    )
    with pytest.raises(ValueError, match="contextWindow is required"):
        BoxACPAgent._context_capabilities_for_binding(
            host, {"source": "builtin", "model": "unknown-window"},
        )


@pytest.mark.asyncio
async def test_same_model_child_keeps_session_capacity_but_new_model_drops_it():
    async with wire_llm() as (llm, _requests):
        bound = SessionBoundLLM(llm)
        bound.context_window = 8_000
        child = bound.for_model(llm.model)
        changed = bound.for_model("another-model")
        assert child.context_window == 8_000
        assert changed.context_window is None
        assert llm.context_window == 20_000


@pytest.mark.asyncio
async def test_async_text_counter_uses_local_bound_instead_of_bypassing_budget():
    class Provider:
        estimate_text_tokens = AsyncMock()

        async def generate_stream(self, messages, **kwargs):
            assert _fallback_context_estimate(messages, {}, llm=self) <= 1_000
            assert "latest request content omitted" in messages[-1].content
            yield StreamEvent(type="text", delta="done")
            yield StreamEvent(type="finish", finish_reason="stop")

    provider = Provider()
    events = [event async for event in run_agent_loop(
        llm=provider, tools={}, token_limit=1_000, max_steps=1,
        messages=[Message(role="system", content="system"), Message(role="user", content="龘" * 1_000)],
    )]
    provider.estimate_text_tokens.assert_not_called()
    assert not any(isinstance(event, ErrorEvent) for event in events)
    assert events[-1].stop_reason == StopReason.END_TURN
