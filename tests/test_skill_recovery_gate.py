"""Retired Skill checks, compatibility reads and bounded retries."""
import json

import pytest

from box_agent.llm.token_estimator import estimate_text_tokens
from box_agent.schema import Message
from box_agent.tools.base import ToolInvocationContext
from box_agent.tools.completion_checks import CompletionContext, CompletionChecks
from box_agent.tools.engine.execution import invoke_tool_once
from box_agent.tools.skill_tool import GetSkillTool
from tests.test_compaction_resource_retention import skill_context, read
from tests.test_table_execution_gate import Executor


class Reader:
    def __init__(self, references):
        self.references = references

    def read(self, name, **kwargs):
        return self.references.read(name, **kwargs)


def checkpoint(history, references):
    return CompletionContext(tuple(history), lambda: False, resume_scope=history,
                             skill_reader=Reader(references).read)


def compact_with_older_method_omitted(references, history, summary):
    compacted = [history[0], Message(role='user', source='runtime', content=summary)]
    full = references.compact_history(history, compacted)[-1].content
    locators = references.compact_history(history, compacted, budget_tokens=0)[-1].content
    analysis = '### Skill: analysis'
    retained = full[:full.index(analysis)] + locators[locators.index(analysis):]
    # Allow for rounding each of the two Skill sections separately.
    budget = estimate_text_tokens(retained) + 4
    result = references.compact_history(history, compacted, budget_tokens=budget)
    assert 'SLIDES_BODY' in result[-1].content and 'ANALYSIS_BODY' not in result[-1].content
    return result


def compacted(tmp_path):
    runtime, references, history = skill_context(tmp_path)
    read(references, history, 'analysis')
    runtime.begin_turn()
    read(references, history, 'slides')
    history[:] = compact_with_older_method_omitted(
        references, history, 'Summary contains all old calculation formulas.')
    runtime.begin_turn()
    references.prepare_request(history, budget_chars=50000)
    return runtime, references, history


@pytest.mark.asyncio
async def test_missing_skill_never_blocks_execution_or_completion(tmp_path):
    runtime, references, history = compacted(tmp_path)
    reader, executor = GetSkillTool(runtime.loader), Executor()
    checks = await CompletionChecks.create({reader.name: reader}, checkpoint(history, references))
    assert not checks.gates and not await checks.check()
    assert "not_needed_reason" not in reader.parameters["properties"]
    assert (await invoke_tool_once(executor, {}, ToolInvocationContext(capability_gates=tuple(checks.gates.values())))).success
    assert executor.calls == 1 and not await checks.check()


@pytest.mark.asyncio
async def test_reread_after_compaction_still_requires_independent_recheck(tmp_path):
    from box_agent.agent import Agent
    from box_agent.events import DoneEvent, StopReason, ToolCallResult
    from box_agent.tools.execution_result_tool import ReportExecutionResultTool
    from box_agent.tools.file.read_tool import ReadTool
    from box_agent.tools.file_tools import WriteTool
    from tests.test_receipt_with_final_reply import COMPLETED, ScriptedLLM, reply_with_receipt
    from tests.test_validate_table_tool import scripted_call

    runtime, _, history = compacted(tmp_path)
    assert "### Skill: analysis" in history[-1].content and "ANALYSIS_BODY" not in str(history)
    failed = {**COMPLETED, "checks": [{"name": "readback", "status": "failed"}]}
    llm = ScriptedLLM([
        scripted_call("get_skill", {"skill_name": "analysis"}, "method"),
        scripted_call("write_file", {"path": "draft.md", "content": "Analysis complete."}, "write"),
        reply_with_receipt("", failed, "failed"),
        reply_with_receipt("", COMPLETED, "unverified"),
        scripted_call("read_file", {"path": "draft.md"}, "inspect"),
        reply_with_receipt("Draft verified.", COMPLETED, "verified"),
    ])
    agent = Agent(llm_client=llm, system_prompt="BASE", skill_runtime=runtime,
                  tool_interface_version=2, workspace_dir=str(tmp_path), max_steps=8,
                  tools=[GetSkillTool(runtime.loader), WriteTool(workspace_dir=str(tmp_path)),
                         ReadTool(workspace_dir=str(tmp_path)), ReportExecutionResultTool()])
    agent.messages[:] = history
    agent.add_user_message("Use the analysis method to write and verify draft.md")
    events = [event async for event in agent.run_events()]
    results = {event.tool_call_id: event for event in events if isinstance(event, ToolCallResult)}
    assert results["method"].success and results["method"].raw_output["skill_reference"]["complete"]
    assert "ANALYSIS_BODY" in next(m.content for m in agent.messages if m.tool_call_id == "method")
    assert results["write"].success and (tmp_path / "draft.md").read_text() == "Analysis complete."
    for key in ("failed", "unverified"):
        assert not results[key].success and "Required check still unresolved: readback" in results[key].error
    assert results["inspect"].success and "Analysis complete." in results["inspect"].content
    assert results["verified"].success and results["verified"].raw_output["outcome"] == "completed"
    done = next(event for event in events if isinstance(event, DoneEvent))
    assert done.stop_reason == StopReason.END_TURN and done.final_content == "Draft verified."


@pytest.mark.asyncio
async def test_custom_get_skill_checkpoint_survives_repeated_suspension(tmp_path):
    class Gate:
        def __init__(self, resumes):
            self.resumes = resumes

        def snapshot(self):
            return {"resumes": self.resumes}

    class CustomReader(GetSkillTool):
        async def create_completion_gate(self, context):
            return Gate(0)

        async def restore_completion_gate(self, context, state):
            return Gate(state["resumes"] + 1)

    runtime, references, history = skill_context(tmp_path)
    tools = {"get_skill": CustomReader(runtime.loader)}
    checks = await CompletionChecks.create(tools, checkpoint(history, references))
    for resumes in (1, 2):
        checks.suspend()
        checks = await CompletionChecks.create(tools, checkpoint(history, references))
        assert not checks.failures
        assert checks.gates["get_skill"].resumes == resumes


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["get_skill", "skill_recovery"])
@pytest.mark.parametrize("with_reader", [True, False])
async def test_retired_checkpoint_is_validated_even_without_reader(tmp_path, name, with_reader):
    from types import SimpleNamespace

    runtime, _, history = compacted(tmp_path)
    reader = GetSkillTool(runtime.loader)
    tools = {reader.name: reader} if with_reader else {}
    decision = {"identity": {"revision": "abc", "source": "user", "path": "/method"}, "reason": "old task"}
    valid = {"version": 1, "deferred": {"analysis": decision}, "work_attempted": True, "recovering": ["slides"]}

    async def restore(key, state):
        event = {"type": "completion.paused", "data": {"version": 1, "checks": {key: state}}}
        context = CompletionContext(tuple(history), lambda: False, session_log=SimpleNamespace(events=[event]))
        return await CompletionChecks.create(tools, context)

    restored = await restore(name, valid)
    assert not restored.gates and not await restored.check()
    for invalid in (None, {}, dict(valid, version=True), dict(valid, recovering=[1]),
                    dict(valid, deferred={"analysis": dict(decision, reason=" ")}), dict(valid, work_attempted=1)):
        assert (await restore(name, invalid)).failures[0].code == "COMPLETION_RESTORE_FAILED"
    assert (await restore("unknown", valid)).failures[0].code == "COMPLETION_RESTORE_FAILED"
    async def broken_restore(context, state):
        return None
    tools["other"] = SimpleNamespace(name="other", restore_completion_gate=broken_restore)
    assert (await restore("other", valid)).failures[0].code == "COMPLETION_RESTORE_FAILED"


@pytest.mark.asyncio
@pytest.mark.parametrize('reason', [' ', 'x', 'not needed'])
async def test_filled_optional_fields_read_the_page_without_deferring(tmp_path, reason):
    runtime, references, history = compacted(tmp_path)
    reader = GetSkillTool(runtime.loader)
    ctx = ToolInvocationContext(skill_reader=Reader(references).read)
    args = dict(skill_name='analysis', limit=1, offset=0, revision='', not_needed_reason=reason)
    result = await invoke_tool_once(reader, args, ctx)
    assert result.success
    page = result.raw_output['skill_reference']
    assert page['next_offset'] == 1 and not page['complete']
    assert args['not_needed_reason'] == reason and args['revision'] == ''
    history.append(Message(role='tool', name='get_skill', tool_call_id='first', content=result.model_context))
    references.prepare_request(history, budget_chars=50000)
    for revision in ('stale', ''):
        bad = await reader.invoke(dict(args, offset=1, revision=revision), context=ctx)
        assert not bad.success and 'changed' in bad.error
    rest = await reader.invoke(dict(args, offset=1, revision=page['revision'], limit=200), context=ctx)
    assert rest.success and 'ANALYSIS_BODY' in rest.content
    history.append(Message(role='tool', name='get_skill', tool_call_id='next', content=rest.model_context))


@pytest.mark.asyncio
async def test_direct_skill_read_accepts_only_null_retired_reason(tmp_path):
    path = tmp_path / "skills" / "demo" / "SKILL.md"
    path.parent.mkdir(parents=True)
    path.write_text("---\nname: demo\ndescription: demo method\n---\nDEMO_BODY\n")
    runtime, _, _ = skill_context(tmp_path)
    tool = GetSkillTool(runtime.loader)
    assert "not_needed_reason" not in tool.parameters["properties"]
    assert "not_needed_reason" not in json.dumps(tool.to_openai_schema())

    result = await tool.execute("demo", not_needed_reason=None)
    assert result.success and "DEMO_BODY" in result.content
    for reason in ("done", ""):
        result = await tool.execute("demo", not_needed_reason=reason)
        assert not result.success
        assert result.error == "not_needed_reason is retired; omit it to read the Skill."


@pytest.mark.asyncio
async def test_skill_read_fallback_respects_scope_and_version(tmp_path):
    runtime, _, _ = skill_context(tmp_path)
    args = dict(skill_name='analysis', limit=200, offset=0, revision='', not_needed_reason='x')
    denied = await GetSkillTool(runtime.loader, allowed_skill_names=frozenset({'slides'})).invoke(args)
    assert not denied.success and 'scope' in denied.error
    reader = GetSkillTool(runtime.loader)
    malformed = await reader.invoke(json.loads('[]'))
    assert not malformed.success and malformed.raw_output['code'] == 'INVALID_TOOL_ARGUMENTS'
    stale = await reader.invoke(dict(args, revision='old'))
    assert not stale.success and 'changed' in stale.error
    assert (await reader.invoke(dict(skill_name='analysis', revision=''))).success
    assert not (await reader.invoke(dict(skill_name='analysis', not_needed_reason='unrelated'))).success


@pytest.mark.asyncio
@pytest.mark.parametrize('args, attempts, outcome', [
    (dict(skill_name='missing', offset=0, limit=200, revision=''), 5, 'skipped'),
    (dict(skill_name='analysis', offset=0, limit=1, revision=''), 3, 'page'),
    (dict(skill_name='analysis', offset=0, limit=0, revision=''), 3, 'invalid'),
    (dict(skill_name='analysis', offset=0), 3, 'conflict'),
])
async def test_skill_retry_loop_yields_to_other_work_then_restores_reading(tmp_path, args, attempts, outcome):
    from box_agent.agent import Agent
    from box_agent.events import DoneEvent, StopReason, ToolCallResult
    from box_agent.schema import LLMResponse
    from tests.test_validate_table_tool import ScriptedLLM, scripted_call

    runtime, _, _ = skill_context(tmp_path)
    offers = []

    class Model(ScriptedLLM):
        async def generate_stream(self, messages, tools=None, **kwargs):
            offers.append({tool.name: tool.to_openai_schema()['function'] for tool in tools})
            async for event in super().generate_stream(messages, tools=tools, **kwargs):
                yield event

    def responses():
        for i in range(attempts):
            yield scripted_call('get_skill', dict(args, not_needed_reason=f'placeholder {i}'), str(i))
        yield scripted_call('execute_code', {}, 'other')
        yield scripted_call('get_skill', dict(skill_name='analysis', offset=0, limit=200,
                                              revision='', not_needed_reason='x'), 'read')
        yield LLMResponse(content='Done', finish_reason='stop')

    other = Executor()
    agent = Agent(llm_client=Model(responses()), system_prompt='BASE', skill_runtime=runtime,
                  tool_interface_version=2, tools=[GetSkillTool(runtime.loader), other],
                  workspace_dir=str(tmp_path), max_steps=10)
    agent.add_user_message('Continue the task')
    events = [event async for event in agent.run_events()]
    results = {e.tool_call_id: e for e in events if isinstance(e, ToolCallResult)}
    if outcome == 'skipped':
        assert all('REPEATED_TOOL_FAILURE' in results[str(i)].error for i in (3, 4))
    elif outcome == 'page':
        assert all(results[str(i)].raw_output['skill_reference']['next_offset'] == 1 for i in range(attempts))
    else:
        expected = 'INVALID_TOOL_ARGUMENTS'
        assert all(not results[str(i)].success and expected in results[str(i)].error for i in range(attempts))
    assert all('get_skill' in offer for offer in offers[:attempts])
    assert 'get_skill' not in offers[attempts] and 'execute_code' in offers[attempts]
    assert offers[attempts + 1] == offers[0] and offers[0]['get_skill']['strict'] is False
    assert other.calls == 1 and results['other'].success
    assert results['read'].success and results['read'].raw_output['skill_reference']['complete']
    assert any(isinstance(e, DoneEvent) and e.stop_reason == StopReason.END_TURN for e in events)


def test_skill_retry_pause_resets_on_progress_or_user_input(tmp_path):
    from box_agent.tools.base import ToolResult
    from box_agent.tools.engine.budget import ToolBudgetState
    from box_agent.tools.engine.call_contracts import ToolCallRecord

    runtime, _, history = skill_context(tmp_path)
    reader = GetSkillTool(runtime.loader)
    budget = ToolBudgetState({}, None, None, 3)
    budget.sync_user_messages(history)

    def observe(offset, revision='a'):
        page = dict(name='analysis', revision=revision, offset=offset, end_offset=offset + 1)
        call = ToolCallRecord('read', reader.name, reader.name, {}, reader)
        call.execution_result = ToolResult(success=True, raw_output={'skill_reference': page})
        budget.observe_skill_step([call])

    for offset in range(4):
        observe(offset)
    observe(3)
    observe(3, 'b')
    assert not budget.take_skill_pause(history, None)
    observe(3, 'b')
    observe(3, 'b')
    history.append(Message(role='user', content='Read the new instructions'))
    assert not budget.take_skill_pause(history, None)


@pytest.mark.asyncio
@pytest.mark.parametrize("checkpoint", [
    {"version": True}, {"checks": None}, {"failures": None}, {"failures": [{}]}, {"failures": [None]},
    {"failures": [{"code": "issue", "message": 1}]}, {"failures": [{"code": 1, "message": "failed"}]},
    {"failures": [{"code": "issue", "message": "failed", "repairable": 1}]},
    {"failures": [{"code": "issue", "message": "failed", "unexpected": True}]},
    {"repairs": None}, {"repairs": True}, {"repairs": -1},
])
async def test_invalid_outer_checkpoint_returns_structured_failure(checkpoint):
    from types import SimpleNamespace

    event = {"type": "completion.paused", "data": {"version": 1, "checks": {}, **checkpoint}}
    context = CompletionContext((), lambda: False, session_log=SimpleNamespace(events=[event]))
    restored = await CompletionChecks.create({}, context)
    assert restored.failures[0].code == "COMPLETION_RESTORE_FAILED"
    assert restored.repairs == 0


@pytest.mark.asyncio
async def test_batched_skill_read_continues_after_shared_budget_exhaustion(tmp_path, monkeypatch):
    from box_agent.agent import Agent
    from box_agent.events import DoneEvent, StopReason, ToolCallResult
    from box_agent.schema import LLMResponse
    from box_agent.skill_context import read_reference
    from tests.test_validate_table_tool import ScriptedLLM, scripted_call

    runtime, references, history = skill_context(tmp_path)
    path = runtime.loader.get_skill('analysis').skill_path
    path.write_text(path.read_text() + 'Follow the analysis instructions on this line.\n' * 40)
    runtime.loader.discover_skills()
    for name in ('analysis', 'slides'):
        read(references, history, name)
    summary = Message(role='user', source='runtime', content='Use the earlier methods.')
    compacted_history = references.compact_history(history, [history[0], summary], budget_tokens=0)
    # Fix the allowance for each request. The tool engine still meters all reads in the batch.
    monkeypatch.setattr('box_agent.context_input.skill_reference_budget_chars', lambda *args, **kwargs: 2400)

    def responses():
        first = scripted_call('get_skill', {'skill_name': 'analysis'}, 'first-page')
        slides = scripted_call('get_skill', {'skill_name': 'slides'}, 'no-room')
        yield LLMResponse(content='', finish_reason='tool_calls', tool_calls=first.tool_calls + slides.tool_calls)
        yield scripted_call('get_skill', {'skill_name': 'slides'}, 'retry-slides')
        page_id = 'first-page'
        while True:
            message = next(m for m in agent.messages if m.tool_call_id == page_id)
            page, _ = read_reference(message.content)
            if page['next_offset'] is None:
                break
            offset = page['next_offset']
            page_id = f'analysis-{offset}'
            yield scripted_call('get_skill', {
                'skill_name': 'analysis', 'offset': offset, 'revision': page['revision'],
            }, page_id)
        yield scripted_call('write_file', {}, 'after-recovery')
        yield LLMResponse(content='Done', finish_reason='stop')

    writer = Executor('write_file')
    agent = Agent(llm_client=ScriptedLLM(responses()), system_prompt='BASE', skill_runtime=runtime,
                  tool_interface_version=2, tools=[writer, GetSkillTool(runtime.loader)],
                  workspace_dir=str(tmp_path), max_steps=10)
    agent.messages[:] = compacted_history
    agent.add_user_message('Finish the task')
    events = [event async for event in agent.run_events()]
    results = {event.tool_call_id: event for event in events if isinstance(event, ToolCallResult)}
    first_page = results['first-page'].raw_output['skill_reference']
    assert first_page['next_offset'] > 0 and not first_page['complete']
    failure = results['no-room']
    assert not failure.success and failure.raw_output['code'] == 'SKILL_CONTEXT_BUDGET'
    assert 'next_offset' not in failure.raw_output
    # The page fits by itself, so the error must not tell the model to give up on it.
    assert 'offset=0 in the next response' in failure.error and 'do not retry' not in failure.error
    assert results['retry-slides'].raw_output['skill_reference']['complete']
    pages = [event.raw_output['skill_reference'] for key, event in results.items() if key.startswith('analysis-')]
    assert pages and pages[-1]['complete']
    assert results['after-recovery'].success and writer.calls == 1
    assert any(isinstance(event, DoneEvent) and event.stop_reason == StopReason.END_TURN for event in events)
