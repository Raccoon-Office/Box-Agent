"""Missing method text requires an explicit decision before side effects."""
import json

import pytest

from box_agent.llm.token_estimator import estimate_text_tokens
from box_agent.schema import Message
from box_agent.tools.base import ToolInvocationContext
from box_agent.tools.completion_checks import CompletionContext, CompletionChecks
from box_agent.tools.engine.execution import invoke_tool_once
from box_agent.tools.skill_recovery import SkillRecoveryGate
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
    context = checkpoint(history, references)
    return runtime, references, history, SkillRecoveryGate.create(context)


@pytest.mark.asyncio
@pytest.mark.parametrize('name', ['execute_code', 'bash', 'write_file', 'sub_agent', 'sales_reference_rates'])
async def test_old_summary_cannot_authorize_execution_without_rereading(tmp_path, name):
    _, references, history, gate = compacted(tmp_path)
    executor = Executor(name)
    invocation = ToolInvocationContext(capability_gates=(gate,))
    result = await invoke_tool_once(executor, {}, invocation)
    assert not result.success and result._invocation_rejected and executor.calls == 0
    assert 'SKILL_RECOVERY_REQUIRED' in result.error
    assert (await gate.check()).code == 'SKILL_RECOVERY_REQUIRED'
    read(references, history, 'analysis')
    assert 'ANALYSIS_BODY' in history[-1].content
    assert (await invoke_tool_once(executor, {}, invocation)).success
    assert executor.calls == 1 and await gate.check() is None


@pytest.mark.asyncio
async def test_new_turn_keeps_visible_methods_and_does_not_require_extra_reads(tmp_path):
    runtime, references, history = skill_context(tmp_path)
    read(references, history, 'analysis')
    before = [message.model_dump() for message in history]
    runtime.begin_turn()
    gate = SkillRecoveryGate.create(checkpoint(history, references))
    assert await gate.check_invocation('execute_code', {}) is None
    assert before == [message.model_dump() for message in history]


@pytest.mark.asyncio
async def test_refused_supplement_does_not_reselect_a_deferred_skill(tmp_path):
    from box_agent.injections import InjectionKind, MessageInjection

    _, _, history, gate = compacted(tmp_path)
    assert gate.defer('analysis', 'Only editing slides').success
    required = gate._required()
    MessageInjection(InjectionKind.USER_SUPPLEMENT, 'blocked phrase: use analysis',
                     input_facts={'policy': {'local_reply': 'Local refusal'}}).apply(history)
    assert gate._required() == required
    assert gate.defer('analysis', 'Only editing slides').success
    assert await gate.check() is None


@pytest.mark.asyncio
async def test_deferral_is_explicit_scoped_to_one_turn_and_not_a_read(tmp_path):
    runtime, references, history, gate = compacted(tmp_path)
    reader = GetSkillTool(runtime.loader)
    before = runtime.log_records()
    invocation = ToolInvocationContext(completion_gate=gate, capability_gates=(gate,),
                                       skill_reader=Reader(references).read)
    result = await reader.invoke({'skill_name': 'analysis', 'not_needed_reason': 'Only editing slides this turn'},
                                 context=invocation)
    assert result.success and 'not loaded' in result.content
    assert 'Deferring a method does not waive source verification' in result.content
    assert 'reopen the relevant source' in result.content
    assert 'before reusing its results' in result.content
    assert 'do not assign a status to each ID' in result.content
    assert before == runtime.log_records()
    assert await gate.check_invocation('write_file', {}) is None
    runtime.begin_turn()
    next_gate = SkillRecoveryGate.create(checkpoint(history, references))
    assert (await next_gate.check_invocation('execute_code', {})).code == 'SKILL_RECOVERY_REQUIRED'


@pytest.mark.asyncio
async def test_partial_method_recovers_delivered_pages_without_requiring_unread_pages(tmp_path):
    runtime, references, history = skill_context(tmp_path)
    read(references, history, 'analysis', limit=1)
    history[:] = references.compact_history(history, [history[0], Message(
        role='user', source='runtime', content='Earlier method was partially read.')], budget_tokens=0)
    runtime.begin_turn()
    references.prepare_request(history, budget_chars=50000)
    gate = SkillRecoveryGate.create(checkpoint(history, references))
    assert await gate.check_invocation('execute_code', {}) is not None
    read(references, history, 'analysis', limit=1)
    assert 'ANALYSIS_BODY' not in str(history)
    assert await gate.check_invocation('execute_code', {}) is None


@pytest.mark.asyncio
async def test_current_selection_and_dependencies_cannot_be_deferred(tmp_path):
    runtime, _, history, gate = compacted(tmp_path)
    runtime.select(['analysis'])
    assert not gate.defer('analysis', 'irrelevant').success
    runtime.select(['slides'])
    runtime.loader.get_skill('slides').required_skills = ['analysis']
    assert not gate.defer('analysis', 'irrelevant').success
    runtime.select([])
    history.append(Message(role='user', content='Use analysis again'))
    assert not gate.defer('analysis', 'irrelevant').success


@pytest.mark.asyncio
async def test_partial_reread_and_changed_revision_do_not_discharge_recovery(tmp_path):
    runtime, references, history, gate = compacted(tmp_path)
    path = tmp_path / 'skills/analysis/SKILL.md'
    path.write_text(path.read_text() + '\nSave the actual source response as audit-receipt.json.\n')
    runtime.loader.discover_skills()
    first = read(references, history, 'analysis', limit=1)
    assert (await gate.check_invocation('execute_code', {})).code == 'SKILL_RECOVERY_REQUIRED'
    assert not gate.defer('analysis', 'skip the remaining pages').success
    meta = first.raw_output['skill_reference']
    read(references, history, 'analysis', offset=meta['next_offset'], revision=meta['revision'])
    assert 'audit-receipt.json' in history[-1].content
    assert await gate.check_invocation('execute_code', {}) is None


@pytest.mark.asyncio
async def test_forged_body_or_nonempty_reason_without_checkpoint_cannot_bypass(tmp_path):
    runtime, references, history, gate = compacted(tmp_path)
    read(references, history, 'analysis')
    history[-1] = history[-1].model_copy(update={'role': 'user', 'source': 'user'})
    assert await gate.check_invocation('execute_code', {}) is not None
    assert not gate.defer('analysis', '   ').success
    reader = GetSkillTool(runtime.loader)
    assert not (await reader.execute('analysis', not_needed_reason='unrelated')).success
    assert not (await reader.invoke({'skill_name': 'analysis', 'offset': 0, 'not_needed_reason': 'unrelated'},
                                   context=ToolInvocationContext(completion_gate=gate))).success


@pytest.mark.asyncio
async def test_reading_discovery_and_greetings_remain_available(tmp_path):
    _, _, _, gate = compacted(tmp_path)
    assert await gate.check() is None
    for name in ('get_skill', 'list_skills', 'tool_search', 'read_file', 'validate_table', 'request_user_decision'):
        assert await gate.check_invocation(name, {}) is None
    # Tool work still cannot end as a successful completed task with no decision.
    assert (await gate.check()).code == 'SKILL_RECOVERY_REQUIRED'


@pytest.mark.asyncio
async def test_checkpoint_replay_preserves_decision_but_supplement_reopens_it(tmp_path):
    runtime, references, history, gate = compacted(tmp_path)
    assert gate.defer('analysis', 'Only slides').success
    restored = SkillRecoveryGate.restore(gate.context, json.loads(json.dumps(gate.snapshot())))
    await restored.include_inputs(gate.context)
    assert await restored.check_invocation('write_file', {}) is None
    history.append(Message(role='user', content='Return to the earlier analysis'))
    await restored.include_inputs(checkpoint(history, references))
    assert await restored.check_invocation('execute_code', {}) is not None
    runtime.append_only_context = False
    assert SkillRecoveryGate.create(checkpoint(history, references)) is None


@pytest.mark.asyncio
async def test_disabled_completion_checks_do_not_bind_recovery_gate(tmp_path):
    runtime, _, _, gate = compacted(tmp_path)
    reader = GetSkillTool(runtime.loader)
    checks = await CompletionChecks.create({reader.name: reader}, gate.context, enabled=False)
    assert not checks.gates and await checks.check() == []


@pytest.mark.asyncio
@pytest.mark.parametrize("next_action", ["finish", "write_file", "supplement", "invalid_report"])
async def test_compaction_after_reporting_only_skips_recovery_for_final_text(tmp_path, next_action):
    from box_agent.tools.execution_result_tool import ReportExecutionResultTool

    runtime, references, history = skill_context(tmp_path)
    read(references, history, "slides")
    gate = SkillRecoveryGate.create(checkpoint(history, references))
    invocation = ToolInvocationContext(capability_gates=(gate,))
    report = {"outcome": "partial", "summary": "Slides exported",
              "changes": [{"kind": "document", "reference": "deck.pptx", "summary": "Exported slides"}],
              "checks": [{"name": "PPTX export", "status": "passed", "summary": "File written"}],
              "criteria_evaluations": [{"criterion_index": 0, "status": "passed", "summary": "Slides exported",
                                        "evidence": ["deck.pptx"]}],
              "known_limitations": ["Visual review is pending"], "questions": []}
    if next_action == "invalid_report":
        report.pop("known_limitations")
    result = await invoke_tool_once(ReportExecutionResultTool(), report, invocation)
    assert result.success == (next_action != "invalid_report")

    summary = Message(role="user", source="runtime", content="Slides exported.")
    history[:] = references.compact_history(history, [history[0], summary], budget_tokens=0)
    assert "slides" in gate.missing()
    if next_action == "finish":
        assert await gate.check() is None
    else:
        if next_action == "write_file":
            issue = await gate.check_invocation("write_file", {})
            assert issue.code == "SKILL_RECOVERY_REQUIRED"
        if next_action == "supplement":
            history.append(Message(role="user", content="Change the slides"))
            await gate.include_inputs(checkpoint(history, references))
        assert (await gate.check()).code == "SKILL_RECOVERY_REQUIRED"


def execution_report(outcome, status):
    return {"outcome": outcome, "summary": "Slides exported",
            "changes": [{"kind": "document", "reference": "deck.pptx", "summary": "Exported slides"}],
            "checks": [{"name": "Visual review", "status": status, "summary": "Looked at each page"}],
            "criteria_evaluations": [{"criterion_index": 0, "status": "passed", "summary": "Slides exported",
                                      "evidence": ["deck.pptx"]}],
            "known_limitations": ["Visual review failed"] if outcome == "partial" else [], "questions": []}


@pytest.mark.asyncio
async def test_report_rejected_by_the_execution_review_does_not_skip_recovery(tmp_path):
    from box_agent.tools.execution_result_tool import ExecutionReview, ReportExecutionResultTool

    _, references, history = skill_context(tmp_path)
    read(references, history, "slides")
    gate = SkillRecoveryGate.create(checkpoint(history, references))
    invocation = ToolInvocationContext(capability_gates=(gate,), execution_review=ExecutionReview())
    tool = ReportExecutionResultTool()
    assert (await invoke_tool_once(tool, execution_report("partial", "failed"), invocation)).success
    assert (await invoke_tool_once(Executor("write_file"), {}, invocation)).success
    rejected = await invoke_tool_once(tool, execution_report("completed", "passed"), invocation)
    assert not rejected.success and "still unresolved" in rejected.error
    summary = Message(role="user", source="runtime", content="Slides exported.")
    history[:] = references.compact_history(history, [history[0], summary], budget_tokens=0)
    assert (await gate.check()).code == "SKILL_RECOVERY_REQUIRED"


@pytest.mark.asyncio
@pytest.mark.parametrize("name,reopened", [
    ("tool_search", False), ("get_skill", False), ("read_file", False), ("write_file", True), ("bash", True)])
async def test_only_work_that_may_change_the_outcome_reopens_a_reported_result(tmp_path, name, reopened):
    from box_agent.tools.execution_result_tool import ReportExecutionResultTool

    _, references, history = skill_context(tmp_path)
    read(references, history, "slides")
    gate = SkillRecoveryGate.create(checkpoint(history, references))
    invocation = ToolInvocationContext(capability_gates=(gate,))
    assert (await invoke_tool_once(Executor("write_file"), {}, invocation)).success
    assert (await invoke_tool_once(ReportExecutionResultTool(), execution_report("completed", "passed"), invocation)).success
    assert (await invoke_tool_once(Executor(name), {}, invocation)).success
    summary = Message(role="user", source="runtime", content="Slides exported.")
    history[:] = references.compact_history(history, [history[0], summary], budget_tokens=0)
    assert (await gate.check() is not None) is reopened


@pytest.mark.asyncio
async def test_reported_result_does_not_survive_a_paused_turn(tmp_path):
    from box_agent.tools.execution_result_tool import ReportExecutionResultTool

    _, references, history = skill_context(tmp_path)
    read(references, history, "slides")
    gate = SkillRecoveryGate.create(checkpoint(history, references))
    invocation = ToolInvocationContext(capability_gates=(gate,))
    assert (await invoke_tool_once(ReportExecutionResultTool(), execution_report("completed", "passed"), invocation)).success
    assert (await invoke_tool_once(Executor("request_user_decision"), {}, invocation)).success
    state = json.loads(json.dumps(gate.snapshot()))
    summary = Message(role="user", source="runtime", content="Slides exported.")
    history[:] = references.compact_history(history, [history[0], summary], budget_tokens=0)
    history.append(Message(role="user", content="Change the slides"))
    restored = SkillRecoveryGate.restore(checkpoint(history, references), state)
    assert (await restored.check()).code == "SKILL_RECOVERY_REQUIRED"


@pytest.mark.asyncio
async def test_completion_requests_all_missing_skills_in_one_response(tmp_path):
    from box_agent.agent import Agent
    from box_agent.schema import FunctionCall, LLMResponse, ToolCall
    from tests.test_validate_table_tool import ScriptedLLM, scripted_call

    runtime, references, history = skill_context(tmp_path)
    names = ('analysis', 'slides')
    for name in names:
        read(references, history, name)
    summary = Message(role='user', source='runtime', content='Use the earlier methods.')
    compacted_history = references.compact_history(history, [history[0], summary], budget_tokens=0)

    done = LLMResponse(content='Done', finish_reason='stop')
    recovery = LLMResponse(content='', finish_reason='tool_calls', tool_calls=[
        ToolCall(id=name, type='function', function=FunctionCall(name='get_skill', arguments={'skill_name': name}))
        for name in names
    ])
    model = ScriptedLLM([scripted_call('list_directory', {}, 'inspect'), done, recovery, done])
    agent = Agent(llm_client=model, system_prompt='BASE', skill_runtime=runtime, tool_interface_version=2,
                  tools=[Executor('list_directory'), GetSkillTool(runtime.loader)], workspace_dir=str(tmp_path))
    agent.messages[:] = compacted_history
    agent.add_user_message('Finish the task')
    _ = [event async for event in agent.run_events()]

    notices = [m.content for m in agent.messages if m.role == 'user' and 'SKILL_RECOVERY_REQUIRED' in m.content]
    assert len(notices) == 1
    assert 'analysis, slides' in notices[0] and 'same response' in notices[0]
    results = {m.tool_call_id: m.content for m in agent.messages if m.role == 'tool'}
    for name in names:
        assert f'{name.upper()}_BODY' in results[name]
    assert agent.messages[-1].content == 'Done'


@pytest.mark.asyncio
async def test_batched_skill_recovery_continues_after_shared_budget_exhaustion(tmp_path, monkeypatch):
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
        yield scripted_call('write_file', {}, 'before-recovery')
        first = scripted_call('get_skill', {'skill_name': 'analysis'}, 'first-page')
        slides = scripted_call('get_skill', {'skill_name': 'slides'}, 'no-room')
        yield LLMResponse(content='', finish_reason='tool_calls', tool_calls=first.tool_calls + slides.tool_calls)
        yield scripted_call('get_skill', {'skill_name': 'slides'}, 'retry-slides')
        yield scripted_call('write_file', {}, 'while-analysis-incomplete')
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
    assert 'SKILL_RECOVERY_REQUIRED' in results['while-analysis-incomplete'].error
    pages = [event.raw_output['skill_reference'] for key, event in results.items() if key.startswith('analysis-')]
    assert pages and pages[-1]['complete']
    notice = results['before-recovery'].error
    assert 'SKILL_RECOVERY_REQUIRED' in notice and 'same response' in notice
    assert results['after-recovery'].success and writer.calls == 1
    assert any(isinstance(event, DoneEvent) and event.stop_reason == StopReason.END_TURN for event in events)


@pytest.mark.asyncio
async def test_public_agent_recovers_complete_method_before_writing_receipt(tmp_path, monkeypatch):
    from box_agent.agent import Agent
    from box_agent.schema import FunctionCall, StreamEvent, ToolCall
    from box_agent.skill_context import SkillReferenceContext
    from box_agent.tools.file_tools import WriteTool

    runtime, _, _ = skill_context(tmp_path)
    path = tmp_path / 'skills/analysis/SKILL.md'
    path.write_text(path.read_text() + '\nSave the actual source response as audit-receipt.json.\n')
    runtime.loader.discover_skills()

    class Model:
        model = 'offline-skill-recovery'
        max_output_tokens = 512
        requests = []
        step = 0

        def estimate_text_tokens(self, text):
            return len(text.encode()) // 3

        async def generate_stream(self, messages, tools=None, **kwargs):
            self.requests.append(([m.model_copy(deep=True) for m in messages], list(tools or [])))
            self.step += 1
            calls = {1: ('get_skill', {'skill_name': 'analysis'}),
                     3: ('get_skill', {'skill_name': 'slides'}),
                     5: ('write_file', {'path': 'audit-receipt.json', 'content': '{"source":"actual"}'}),
                     6: ('get_skill', {'skill_name': 'analysis'}),
                     7: ('write_file', {'path': 'audit-receipt.json', 'content': '{"source":"actual"}'})}
            if self.step in calls:
                name, args = calls[self.step]
                if self.step == 6:
                    assert not (tmp_path / 'audit-receipt.json').exists()
                    assert 'SKILL_RECOVERY_REQUIRED' in str(messages[-1].content)
                if self.step == 7:
                    assert any(m.role == 'tool' and m.name == 'get_skill' and
                               'Save the actual source response as audit-receipt.json.' in m.content
                               for m in messages)
                yield StreamEvent(type='finish', finish_reason='tool_use', tool_calls=[ToolCall(
                    id=str(self.step), type='function', function=FunctionCall(name=name, arguments=args))])
            else:
                yield StreamEvent(type='text', delta='done')
                yield StreamEvent(type='finish', finish_reason='stop')

    model = Model()
    agent = Agent(llm_client=model, system_prompt='BASE', skill_runtime=runtime,
                  tools=[GetSkillTool(runtime.loader), WriteTool(workspace_dir=str(tmp_path))],
                  workspace_dir=str(tmp_path), tool_interface_version=2, max_steps=8)
    for query in ('Analyze first', 'Now edit slides'):
        agent.add_user_message(query)
        _ = [event async for event in agent.run_events()]
    context = SkillReferenceContext(runtime)
    agent.messages[:] = compact_with_older_method_omitted(
        context, agent.messages, 'Summary: calculation formulas survived, receipt requirement omitted.')
    assert 'ANALYSIS_BODY' not in str(agent.messages)
    agent.add_user_message('Return to the earlier method')
    _ = [event async for event in agent.run_events()]
    assert json.loads((tmp_path / 'audit-receipt.json').read_text()) == {'source': 'actual'}
    # The recovery is ordinary history; all requests keep system and tool definitions stable.
    assert len({json.dumps((m[0].content, t), sort_keys=True, default=str) for m, t in model.requests}) == 1
    assert model.step == 8


@pytest.mark.asyncio
@pytest.mark.parametrize('reason', [' ', 'x', 'not needed'])
async def test_filled_optional_fields_read_the_page_without_deferring(tmp_path, reason):
    runtime, references, history, gate = compacted(tmp_path)
    reader = GetSkillTool(runtime.loader)
    ctx = ToolInvocationContext(completion_gate=gate, skill_reader=Reader(references).read)
    args = dict(skill_name='analysis', limit=1, offset=0, revision='', not_needed_reason=reason)
    result = await invoke_tool_once(reader, args, ctx)
    assert result.success and not gate.deferred
    page = result.raw_output['skill_reference']
    assert page['next_offset'] == 1 and not page['complete']
    assert args['not_needed_reason'] == reason and args['revision'] == ''
    history.append(Message(role='tool', name='get_skill', tool_call_id='first', content=result.model_context))
    references.prepare_request(history, budget_chars=50000)
    assert await gate.check_invocation('execute_code', {}) is not None
    for revision in ('stale', ''):
        bad = await reader.invoke(dict(args, offset=1, revision=revision), context=ctx)
        assert not bad.success and 'changed' in bad.error
    rest = await reader.invoke(dict(args, offset=1, revision=page['revision'], limit=200), context=ctx)
    assert rest.success and 'ANALYSIS_BODY' in rest.content
    history.append(Message(role='tool', name='get_skill', tool_call_id='next', content=rest.model_context))
    assert await gate.check_invocation('execute_code', {}) is None and not gate.deferred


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
        expected = 'INVALID_TOOL_ARGUMENTS' if outcome == 'invalid' else 'skill_name alone'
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
