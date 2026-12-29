"""Safe input accounting and bounded Skill recovery at the real loop boundary."""

from dataclasses import replace
import asyncio
import json
from types import SimpleNamespace

import pytest

from box_agent.context_input import DefaultContextEngine
from box_agent.desktop_memory.visibility import DesktopInputGuard
from box_agent.events import DoneEvent, ErrorEvent, StepStart, StopReason, SummarizationEvent
from box_agent.hooks import BaseHook
from box_agent.kernel.context_engine import (
    _fallback_context_estimate, request_input_tokens, skill_reference_budget_chars,
)
from box_agent.memory import MemoryHistory
from box_agent.runtime import run_agent_loop
from box_agent.schema import FunctionCall, LLMResponse, Message, StreamEvent, ToolCall, TokenUsage
from box_agent.session_log import SessionLog
from box_agent.skill_context import SkillReferenceContext
from box_agent.skill_runtime import SkillRuntime
from box_agent.tools.engine.preparation import prepare_tools
from box_agent.tools.engine.engine import DefaultToolEngine
from box_agent.tools.base import Tool, ToolInvocationContext
from box_agent.tools.skill_loader import SkillLoader
from box_agent.tools.skill_tool import GetSkillTool


@pytest.fixture
def runtime(tmp_path):
    path = tmp_path / "skills/demo/SKILL.md"
    path.parent.mkdir(parents=True)
    path.write_text("---\nname: demo\ndescription: example\n---\nEXACT_METHOD_BODY\n" + "method line\n" * 100)
    loader = SkillLoader(sources=[(tmp_path / "skills", "user")], skill_settings_path=tmp_path / "settings.json")
    loader.discover_skills()
    return SkillRuntime(loader)


def test_safe_input_budget_does_not_reserve_model_output_twice():
    # Same observed input pressure as the Web failure, below its derived limit.
    history = [Message(role="assistant", content="previous response",
                       usage=TokenUsage(input_tokens=123183, output_tokens=0))]
    assert skill_reference_budget_chars(history, (), 180129, 64000) == 100_000
    assert skill_reference_budget_chars(history, (), 180129, 64000) == skill_reference_budget_chars(history, (), 180129, 0)


def test_large_base64_image_uses_pixel_budget_and_keeps_provider_payload():
    image_data = "A" * 200_000
    image = {
        "type": "input_image",
        "media_type": "image/png",
        "data": image_data,
        "width": 1000,
        "height": 1000,
    }
    engine = DefaultContextEngine()
    request = engine.prepare_request(
        [Message(role="user", content="inspect this image")],
        prepared_tools=prepare_tools([]),
        token_limit=10_000,
        transient_message=Message(role="user", content=[image]),
    )
    assert request.blocked_reason is None
    assert request.request_only_input_tokens < 2_000
    assert request.messages[-1].content[0]["data"] == image_data


def test_host_and_paged_tool_share_the_safe_input_budget(runtime):
    engine = DefaultContextEngine()
    engine.configure_run(skill_engine=runtime)
    tool = GetSkillTool(runtime.loader)
    history = [Message(role="system", content="BASE"), Message(role="user", content="task"),
               Message(role="assistant", content="previous response", usage=TokenUsage(input_tokens=123183, output_tokens=0))]
    runtime.select(["demo"])
    projection = engine.prepare_request(history, prepared_tools=prepare_tools([tool]), token_limit=180129, output_tokens=64000)
    assert not projection.blocked_reason
    assert "EXACT_METHOD_BODY" in str(projection.messages)
    assert runtime.turn_deliveries == {}
    runtime.select([])
    engine.prepare_request(history, prepared_tools=prepare_tools([tool]), token_limit=180129, output_tokens=64000)
    page = engine.tool_reader("demo", limit=20)
    assert page.success and "EXACT_METHOD_BODY" in page.model_context
    assert page.raw_output["skill_reference"]["has_more"]


@pytest.mark.asyncio
@pytest.mark.parametrize("late_followup", [False, True])
async def test_skill_read_uses_guarded_history_and_reserves_late_followup(runtime, late_followup):
    preload = "P" * 15400
    memory = MemoryHistory("desktop", ("authorized",))
    guard = DesktopInputGuard(lambda *_: None, lambda size: preload[:size], history=memory)
    engine = DefaultContextEngine()
    engine.configure_run(skill_engine=runtime)
    engine.bind_memory(SimpleNamespace(model_input_guard=guard, memory_history=memory))
    tool = GetSkillTool(runtime.loader)
    prepared_tools = prepare_tools([tool])
    history = [
        Message(role="system", content="BASE"),
        Message(role="user", content="X" * 93500),
        memory.message(preload),
    ]
    request = engine.prepare_request(history, prepared_tools=prepared_tools, token_limit=90000)

    assert request.blocked_reason is None
    assert request_input_tokens(history, prepared_tools.definitions) > 90000
    assert request_input_tokens(request.messages, prepared_tools.definitions) + 1024 < 90000
    assert preload not in str(request.messages)
    history.append(Message(role="assistant", content="", tool_calls=[ToolCall(
        id="read-demo", type="function",
        function=FunctionCall(name="get_skill", arguments={"skill_name": "demo"}),
    )]))
    if late_followup:
        engine.reserve_followup([{"type": "text", "text": "late input " * 2000}])

    result = await tool.invoke(
        {"skill_name": "demo"}, context=ToolInvocationContext(skill_reader=engine.tool_reader),
    )

    if late_followup:
        assert not result.success
        assert result.raw_output["code"] == "SKILL_CONTEXT_BUDGET"
        assert runtime.turn_deliveries == {}
    else:
        assert result.success, result.error
        assert "EXACT_METHOD_BODY" in result.model_context
        history.append(Message(
            role="tool", name="get_skill", tool_call_id="read-demo", content=result.model_context,
        ))
        next_request = engine.prepare_request(history, prepared_tools=prepared_tools, token_limit=90000)
        assert next_request.blocked_reason is None
        assert request_input_tokens(next_request.messages, prepared_tools.definitions) <= 90000
    # Optional input projection must not rewrite durable history.
    assert preload in history[2].content


def test_near_limit_selected_skill_pages_without_blocking_final_request(runtime):
    llm = SimpleNamespace(estimate_text_tokens=lambda text: len(text.encode("utf-8")))
    engine = DefaultContextEngine(llm=llm)
    engine.configure_run(skill_engine=runtime)
    tool = GetSkillTool(runtime.loader)
    prepared_tools = prepare_tools([tool])
    history = [Message(role="user", content="请继续处理任务。 " * 1000)]
    base_input = request_input_tokens(history, prepared_tools.definitions, llm=llm)
    runtime.select(["demo"])

    blocked = engine.prepare_request(history, prepared_tools=prepared_tools, token_limit=base_input + 1024)
    assert blocked.budget_blocked and blocked.required_reference_tokens > 0
    limit = base_input + 1024 + blocked.required_reference_tokens
    request = engine.prepare_request(history, prepared_tools=prepared_tools, token_limit=limit)

    assert request.blocked_reason is None
    assert "Selected Skills need paged reading" in str(request.messages)
    assert "EXACT_METHOD_BODY" not in str(request.messages)
    assert request_input_tokens(request.messages, prepared_tools.definitions, llm=llm) <= limit


def test_declared_transient_cost_is_reserved_for_projection_and_batch_reads(runtime):
    engine = DefaultContextEngine()
    engine.configure_run(skill_engine=runtime)
    tool = GetSkillTool(runtime.loader)
    history = [Message(role="user", content="task")]
    transient = Message(role="user", content=[{"type": "text", "text": "transient"}])
    request = engine.prepare_request(history, prepared_tools=prepare_tools([tool]), token_limit=5000,
                                     transient_message=transient, transient_tokens=5000)
    assert request.blocked_reason
    assert not engine.tool_reader("demo").success
    assert runtime.turn_deliveries == {}


def test_final_request_checks_extra_material_even_without_selected_skills():
    engine = DefaultContextEngine()
    request = engine.prepare_request([Message(role="system", content="BASE"), Message(role="user", content="task")],
                                     prepared_tools=prepare_tools([]), token_limit=3000,
                                     extra_messages=(Message(role="user", content="extra " * 3000),))
    assert request.blocked_reason


def test_explicit_read_can_use_remaining_input_beyond_automatic_injection_budget(runtime):
    path = runtime.loader.get_skill("demo").skill_path
    path.write_text(path.read_text() + "method line\n" * 9000 + "LAST_RULE\n")
    runtime.loader.discover_skills()
    engine = DefaultContextEngine()
    engine.configure_run(skill_engine=runtime)
    tool = GetSkillTool(runtime.loader)
    history = [Message(role="user", content="task")]
    engine.prepare_request(history, prepared_tools=prepare_tools([tool]), token_limit=200000)
    result = engine.tool_reader("demo")
    assert result.success and "LAST_RULE" in result.content
    assert result.raw_output["skill_reference"]["complete"]


def test_consecutive_skill_pages_charge_schemas_images_overlays_and_pending_envelopes(runtime):
    runtime.loader.get_skill("demo").skill_path.write_text(
        "---\nname: demo\ndescription: example\n---\n" + ('"\\方法 ' * 10 + '\n') * 3000)
    runtime.loader.discover_skills()
    tool = GetSkillTool(runtime.loader)
    engine = DefaultContextEngine()
    engine.configure_run(skill_engine=runtime)
    history = [Message(role="user", content="task")]
    extra = Message(role="user", content="extra context " * 100)
    transient = Message(role="user", content=[{
        "type":"input_image", "media_type":"image/png", "data":"aGVsbG8=", "width":1, "height":1,
    }])
    engine.prepare_request(history, prepared_tools=prepare_tools([tool]), token_limit=9500, output_tokens=64000,
        extra_messages=(extra,), transient_message=transient, transient_tokens=2500)
    calls = [ToolCall(id=f"read-{index}", type="function", function=FunctionCall(
        name="get_skill", arguments={"skill_name":"demo", "offset":index * 20})) for index in range(3)]
    history.append(Message(role="assistant", content="", tool_calls=calls))
    followup = [{"type":"text", "text":"new transient " * 30}]
    engine.reserve_followup(followup)
    for index, call in enumerate(calls):
        page = engine.tool_reader("demo", offset=index * 20, limit=20 if index < 2 else None)
        assert page.success and not page.raw_output["skill_reference"].get("reused")
        history.append(Message(role="tool", name="get_skill", tool_call_id=call.id, content=page.model_context))
    assert page.raw_output["skill_reference"]["has_more"]
    actual = _fallback_context_estimate([*history, extra, transient, Message(role="user", content=followup)], {tool.name:tool})
    declared_reserve = 2500 - _fallback_context_estimate([transient], {})
    assert actual + declared_reserve + 1024 <= 9500


class Provider:
    max_output_tokens = 64000

    def estimate_text_tokens(self, text):
        return len(text.encode("utf-8")) // 3

    def __init__(self, *, summary_available=True):
        self.requests = []
        self.summary_calls = 0
        self.summary_available = summary_available

    async def generate(self, messages, **kwargs):
        assert kwargs.get("call_kind") == "context_summary"
        self.summary_calls += 1
        if not self.summary_available:
            raise RuntimeError("summary channel unavailable")
        return LLMResponse(content="<summary>Continue the current task.</summary>", finish_reason="stop")

    async def generate_stream(self, messages, **kwargs):
        if kwargs.get("call_kind") == "context_summary":
            response = await self.generate(messages, **kwargs)
            yield StreamEvent(type="text", delta=response.content or "")
            yield StreamEvent(type="finish", finish_reason="stop")
            return
        self.requests.append(list(messages))
        yield StreamEvent(type="text", delta="done")
        yield StreamEvent(type="finish", finish_reason="stop")


class StepHook(BaseHook):
    def __init__(self): self.steps = []
    async def on_step_start(self, *, step, max_steps): self.steps.append(step)


def crowded_history(runtime, *, prior_read=False, summary_fits=False):
    history = [Message(role="system", content="BASE"), Message(role="user", content="old task")]
    if prior_read:
        context = SkillReferenceContext(runtime)
        context.prepare_request([], budget_chars=50000)
        read = context.read("demo")
        history.extend([
            Message(role="assistant", content="", tool_calls=[ToolCall(id="old-read", type="function",
                function=FunctionCall(name="get_skill", arguments={"skill_name":"demo"}))]),
            Message(role="tool", name="get_skill", tool_call_id="old-read", content=read.model_context),
        ])
    history.append(Message(
        role="assistant", content="old execution " * (3000 if summary_fits else 18000),
        # Most of the measured context is the removable assistant output.
        usage=TokenUsage(prompt_tokens=6000, completion_tokens=18000, total_tokens=24000) if summary_fits else None,
    ))
    history.extend(Message(role="assistant", content=f"recent result {index}") for index in range(6))
    history.append(Message(role="user", content="continue the current task"))
    runtime.begin_turn()
    return history


@pytest.mark.asyncio
async def test_loop_compacts_once_and_reuses_restored_skill_text(runtime, monkeypatch):
    from box_agent.kernel import context_engine

    # Force the summary instruction over budget regardless of the current tool schemas.
    monkeypatch.setattr(context_engine, "_SUMMARY_REQUEST",
                        context_engine._SUMMARY_REQUEST + "\n" + "summary instruction " * 512)
    history = crowded_history(runtime, prior_read=True)
    runtime.select(["demo"])
    tool = GetSkillTool(runtime.loader)
    limit = _fallback_context_estimate(history, {tool.name:tool}) + 100
    provider = Provider()
    hook = StepHook()
    projections = []
    failed_commits = []
    original = DefaultContextEngine.prepare_request

    def prepare(self, *args, **kwargs):
        result = original(self, *args, **kwargs)
        projections.append(result)
        if result.blocked_reason:
            return replace(result, on_committed=lambda: failed_commits.append(True))
        return result

    monkeypatch.setattr(DefaultContextEngine, "prepare_request", prepare)
    events = [event async for event in run_agent_loop(llm=provider, messages=history, tools={tool.name:tool},
        skill_engine=runtime, token_limit=limit, max_steps=1, hooks=[hook])]
    assert len(provider.requests) == 1
    assert projections[0].blocked_reason
    assert not projections[-1].references and not projections[-1].blocked_reason
    assert not failed_commits
    compaction, = [event for event in events if isinstance(event, SummarizationEvent)]
    # The oversized first candidate is trimmed before the sole summary call.
    assert compaction.head_truncated and provider.summary_calls == 1
    assert len([event for event in events if isinstance(event, StepStart)]) == 1 and hook.steps == [1]
    assert not any(isinstance(event, ErrorEvent) for event in events)
    assert "EXACT_METHOD_BODY" in str(provider.requests[0])
    assert not any(message.tool_call_id == "old-read" for message in provider.requests[0])
    assert _fallback_context_estimate(provider.requests[0], {tool.name:tool}) + 1024 <= limit
    assert not runtime.turn_deliveries  # The restored body is not another invocation.


@pytest.mark.asyncio
@pytest.mark.parametrize("summary_available", [True, False])
async def test_selected_skill_is_delivered_after_summary_or_local_recovery(runtime, summary_available):
    runtime.loader.get_skill("demo").skill_path.write_text(
        "---\nname: demo\ndescription: example\n---\nEXACT_METHOD_BODY\n" + "method line\n" * 2500)
    runtime.select(["demo"])
    history = crowded_history(runtime, summary_fits=True)
    provider = Provider(summary_available=summary_available)
    events = [event async for event in run_agent_loop(llm=provider, messages=history, tools={},
        skill_engine=runtime, token_limit=24000, max_steps=1)]
    assert provider.summary_calls == 1
    compactions = [event for event in events if isinstance(event, SummarizationEvent)]
    assert len(provider.requests) == len(compactions) == 1
    assert compactions[0].mode == ("summary" if summary_available else "fallback")
    assert events[-1].stop_reason == StopReason.END_TURN
    if not summary_available:
        assert "summary channel unavailable" in compactions[0].error
    assert "EXACT_METHOD_BODY" in str(provider.requests[0])
    assert _fallback_context_estimate(provider.requests[0], {}) + 1024 <= 24000
    assert runtime.turn_deliveries["demo"]["complete"]


@pytest.mark.asyncio
async def test_loop_final_input_recovery_includes_late_user_material_without_replaying_hook(runtime):
    runtime.select(["demo"])
    history = crowded_history(runtime)
    late_text = "LATEST_USER_MATERIAL\n" + "detail " * 4000
    limit = _fallback_context_estimate(history, {}) + 3000

    class LateHook(StepHook):
        async def on_step_start(self, **kwargs):
            await super().on_step_start(**kwargs)
            history.append(Message(role="user", content=late_text))

    hook = LateHook()
    provider = Provider()
    events = [event async for event in run_agent_loop(llm=provider, messages=history, tools={},
        skill_engine=runtime, token_limit=limit, max_steps=1, hooks=[hook])]
    assert len(provider.requests) == 1 and hook.steps == [1]
    assert len([event for event in events if isinstance(event, SummarizationEvent)]) == 1
    assert late_text in str(provider.requests[-1]).replace("\\n", "\n")
    assert "EXACT_METHOD_BODY" in str(provider.requests[-1])
    assert _fallback_context_estimate(provider.requests[-1], {}) + 1024 <= limit


@pytest.mark.asyncio
async def test_loop_budget_recovery_preserves_summary_cancellation(runtime):
    runtime.loader.get_skill("demo").skill_path.write_text(
        "---\nname: demo\ndescription: example\n---\n" + "method line\n" * 2500)
    runtime.select(["demo"])
    history = crowded_history(runtime, summary_fits=True)

    class CancelledSummary(Provider):
        async def generate(self, messages, **kwargs):
            assert kwargs.get("call_kind") == "context_summary"
            raise asyncio.CancelledError

    provider = CancelledSummary()
    with pytest.raises(asyncio.CancelledError):
        _ = [event async for event in run_agent_loop(llm=provider, messages=history, tools={},
            skill_engine=runtime, token_limit=24000, max_steps=1)]
    assert provider.requests == [] and runtime.turn_deliveries == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_at,history_lines,skill_lines", [
    ("summary_return", 3000, 2500),
    ("summarization_event", 3000, 2500),
    ("step_hook", 1, 2500),
    ("step_hook", 4000, 2500),
    ("step_event", 4000, 2500),
    ("summary_return", 3000, 30000),
    ("summarization_event", 3000, 30000),
])
async def test_loop_cancellation_before_request_commit_never_delivers(
    runtime, tmp_path, cancel_at, history_lines, skill_lines,
):
    runtime.loader.get_skill("demo").skill_path.write_text(
        "---\nname: demo\ndescription: example\n---\nEXACT_METHOD_BODY\n" + "method line\n" * skill_lines)
    runtime.select(["demo"])
    history = crowded_history(runtime, summary_fits=cancel_at in {"summary_return", "summarization_event"})
    history[2].content = "old execution " * history_lines
    cancelled = False

    class CancellingProvider(Provider):
        async def generate(self, messages, **kwargs):
            nonlocal cancelled
            result = await super().generate(messages, **kwargs)
            if kwargs.get("call_kind") == "context_summary" and cancel_at == "summary_return":
                cancelled = True
            return result

    class CancellingHook(StepHook):
        def __init__(self):
            super().__init__()
            self.done = []

        async def on_step_start(self, **kwargs):
            nonlocal cancelled
            await super().on_step_start(**kwargs)
            if cancel_at == "step_hook":
                cancelled = True

        async def on_done(self, *, stop_reason, final_content):
            self.done.append(stop_reason)

    provider = CancellingProvider()
    hook = CancellingHook()
    log = SessionLog.create(tmp_path / "sessions", session_id="cancel-before-commit", cwd=tmp_path)
    events = []
    try:
        async for event in run_agent_loop(llm=provider, messages=history, tools={},
                skill_engine=runtime, token_limit=24000, max_steps=1, hooks=[hook],
                session_log=log, session_turn=1, is_cancelled=lambda: cancelled):
            events.append(event)
            if isinstance(event, SummarizationEvent) and cancel_at == "summarization_event":
                cancelled = True
            if isinstance(event, StepStart) and cancel_at == "step_event":
                cancelled = True
        assert provider.summary_calls == (0 if cancel_at in {"step_hook", "step_event"} else 1)
        published = [event for event in events if isinstance(event, SummarizationEvent)]
        assert len(published) == (0 if cancel_at == "summary_return" else provider.summary_calls)
        if cancel_at == "summary_return":
            assert all(e.get("surfaceOp") in (None, "append") for e in log.events)
            assert next(e for e in log.events if e["type"] == "compaction/end")["data"]["stage"] == "cancelled"
        log.flush()
        records = [json.loads(line) for line in log.path.read_text().splitlines()]
        assert {
            "provider_requests": len(provider.requests),
            "delivered": tuple(runtime.turn_deliveries),
            "read_facts": len(runtime.read_facts),
            "persisted_skills": len(log.replay().skills),
            "request_committed": any(record.get("type") == "request/context" for record in records),
        } == {
            "provider_requests": 0, "delivered": (), "read_facts": 0,
            "persisted_skills": 0, "request_committed": False,
        }
        assert hook.steps == ([] if cancel_at == "step_event" else [1])
        assert hook.done == [StopReason.CANCELLED]
        assert [event.stop_reason for event in events if isinstance(event, DoneEvent)] == [StopReason.CANCELLED]
        assert not any(isinstance(event, ErrorEvent) for event in events)
    finally:
        log.close()


@pytest.mark.asyncio
async def test_loop_compaction_counts_only_the_final_offered_schemas(monkeypatch):
    class HiddenTool(Tool):
        name = "hidden_tool"
        description = "hidden schema " * 10000
        parameters = {"type":"object", "properties":{}}
        async def execute(self, **kwargs): raise AssertionError("Tool was not offered")

    prepared = prepare_tools([])
    calls = []

    def prepare(self, **kwargs):
        calls.append(True)
        return prepared

    monkeypatch.setattr(DefaultToolEngine, "prepare_tools", prepare)
    provider = Provider()
    events = [event async for event in run_agent_loop(llm=provider,
        messages=[Message(role="system", content="BASE"), Message(role="user", content="task")],
        tools={"hidden_tool":HiddenTool()}, token_limit=4000, max_steps=1)]
    assert len(provider.requests) == 1
    assert calls == [True]
    assert not any(isinstance(event, SummarizationEvent) for event in events)


@pytest.mark.asyncio
async def test_loop_unrecoverable_selection_compacts_at_most_once_and_never_delivers(runtime):
    runtime.loader.get_skill("demo").skill_path.write_text("---\nname: demo\ndescription: example\n---\n" + "oversized method\n" * 30000)
    runtime.loader.discover_skills()
    runtime.select(["demo"])
    provider = Provider()
    hook = StepHook()
    events = [event async for event in run_agent_loop(llm=provider,
        messages=[Message(role="system", content="BASE"), Message(role="user", content="task")],
        tools={}, skill_engine=runtime, token_limit=4000, max_steps=1, hooks=[hook])]
    assert len(provider.requests) == 1
    assert len([event for event in events if isinstance(event, SummarizationEvent)]) == 0
    assert provider.summary_calls == 0 and hook.steps == [1]
    assert not any(isinstance(event, ErrorEvent) for event in events)
    assert any(isinstance(event, DoneEvent) and event.stop_reason == StopReason.END_TURN for event in events)
    assert "SKILL.md" in str(provider.requests[0])
    assert runtime.turn_deliveries == {} and runtime.read_facts == ()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["compaction/end", "compaction/flush", "request/context", "request/flush"])
async def test_loop_recovery_write_failure_propagates_without_skill_delivery(runtime, tmp_path, failure):
    history = crowded_history(runtime)
    runtime.select(["demo"])
    tool = GetSkillTool(runtime.loader)
    limit = _fallback_context_estimate(history, {tool.name:tool}) + 100
    provider = Provider()
    log = SessionLog.create(tmp_path / "sessions", session_id="budget-recovery", cwd=tmp_path)

    class FailingStore:
        pending_flush = False
        def __getattr__(self, name): return getattr(log, name)
        def append(self, kind, data, **kwargs):
            if kind == failure: raise OSError("recovery write failed")
            if ((failure == "compaction/flush" and kind == "compaction/end")
                    or (failure == "request/flush" and kind == "request/context")):
                self.pending_flush = True
            return log.append(kind, data, **kwargs)
        def flush(self):
            if self.pending_flush: raise OSError("recovery write failed")
            return log.flush()

    try:
        with pytest.raises(OSError, match="recovery write failed"):
            _ = [event async for event in run_agent_loop(llm=provider, messages=history, tools={tool.name:tool},
                skill_engine=runtime, token_limit=limit, max_steps=1, session_log=FailingStore(), session_turn=1)]
        assert provider.requests == []
        assert runtime.turn_deliveries == {} and runtime.read_facts == ()
        assert log.replay().skills == []
    finally:
        log.close()
