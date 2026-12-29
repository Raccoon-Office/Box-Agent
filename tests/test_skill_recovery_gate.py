"""Missing Skill text is available on demand without stopping execution."""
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
@pytest.mark.parametrize('name', ['glob', 'grep', 'execute_code', 'bash', 'write_file', 'sub_agent',
                                  'sales_reference_rates', 'report_execution_result'])
async def test_missing_method_does_not_block_work_or_completion(tmp_path, name):
    runtime, references, history = compacted(tmp_path)
    reader = GetSkillTool(runtime.loader)
    checks = await CompletionChecks.create({reader.name: reader}, checkpoint(history, references))
    assert not checks.gates and not checks.failures
    executor = Executor(name)
    invocation = ToolInvocationContext(capability_gates=tuple(checks.gates.values()))
    assert (await invoke_tool_once(executor, {}, invocation)).success
    assert executor.calls == 1 and await checks.check() == []
    assert 'ANALYSIS_BODY' not in str(history)
    read(references, history, 'analysis')
    assert 'ANALYSIS_BODY' in history[-1].content


@pytest.mark.asyncio
async def test_paused_legacy_recovery_does_not_reopen_after_upgrade(tmp_path):
    runtime, references, history = compacted(tmp_path)
    reader = GetSkillTool(runtime.loader)
    old = {'version': 1, 'deferred': {}, 'work_attempted': True, 'recovering': ['analysis']}
    state = {'version': 1, 'checks': {reader.name: old}}
    reader._pending_completion_states = {id(history): (history, state)}
    tools = {reader.name: reader}
    checks = await CompletionChecks.create(tools, checkpoint(history, references))
    history.append(Message(role='user', content='Return to the earlier analysis'))
    await checks.include_inputs(tools, checkpoint(history, references))
    assert not checks.gates and await checks.check() == []


@pytest.mark.asyncio
async def test_public_agent_writes_after_compaction_and_can_read_on_demand(tmp_path):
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
                     6: ('get_skill', {'skill_name': 'analysis'})}
            if self.step == 7:
                assert any(m.role == 'tool' and m.name == 'get_skill' and
                           'Save the actual source response as audit-receipt.json.' in m.content
                           for m in messages)
            if self.step in calls:
                name, args = calls[self.step]
                if self.step == 6:
                    assert (tmp_path / 'audit-receipt.json').exists()
                    assert 'SKILL_RECOVERY_REQUIRED' not in str(messages)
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
    assert model.step == 7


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
        page_again = await reader.invoke(dict(args, offset=1, revision=revision), context=ctx)
        assert page_again.success and page_again.raw_output['skill_reference']['offset'] == 1
    rest = await reader.invoke(dict(args, offset=1, revision=page['revision'], limit=200), context=ctx)
    assert rest.success and 'ANALYSIS_BODY' in rest.content
    history.append(Message(role='tool', name='get_skill', tool_call_id='next', content=rest.model_context))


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
    assert stale.success and 'ANALYSIS_BODY' in stale.content
    assert (await reader.invoke(dict(skill_name='analysis', revision=''))).success
    assert 'not_needed_reason' not in reader.parameters['properties']


@pytest.mark.asyncio
@pytest.mark.parametrize('args, attempts, outcome', [
    (dict(skill_name='missing', offset=0, limit=200, revision=''), 5, 'skipped'),
    (dict(skill_name='analysis', offset=0, limit=1, revision=''), 3, 'page'),
    (dict(skill_name='analysis', offset=0, limit=0, revision=''), 3, 'invalid'),
])
async def test_skill_retries_leave_reader_available(tmp_path, args, attempts, outcome):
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
    assert 'get_skill' in offers[attempts] and 'execute_code' in offers[attempts]
    assert offers[attempts + 1] == offers[0] and offers[0]['get_skill']['strict'] is False
    assert other.calls == 1 and results['other'].success
    assert results['read'].success and results['read'].raw_output['skill_reference']['complete']
    assert any(isinstance(e, DoneEvent) and e.stop_reason == StopReason.END_TURN for e in events)


@pytest.mark.asyncio
async def test_recovered_discovery_accepts_identical_request_after_three_timeouts(tmp_path, monkeypatch):
    from box_agent.agent import Agent
    from box_agent.events import ToolCallResult
    from box_agent.schema import LLMResponse
    from box_agent.tools.skill_loader import SkillValidation
    from tests.test_validate_table_tool import ScriptedLLM, scripted_call

    runtime, _, _ = skill_context(tmp_path)
    loader = runtime.loader
    original = loader.avalidate_references
    attempts = []

    async def discover(names, **kwargs):
        if names == ('late',):
            attempts.append(names)
            if len(attempts) <= 3:
                return SkillValidation({}, loader._catalog, timed_out=True)
            path = tmp_path / 'skills/late/SKILL.md'
            path.parent.mkdir()
            path.write_text('---\nname: late\ndescription: Example\n---\nREADY')
        return await original(names, **kwargs)

    monkeypatch.setattr(loader, 'avalidate_references', discover)

    def responses():
        for i in range(4):
            yield scripted_call('get_skill', {'skill_name': 'late'}, str(i))
        yield LLMResponse(content='Done', finish_reason='stop')

    agent = Agent(llm_client=ScriptedLLM(responses()), system_prompt='BASE', skill_runtime=runtime,
                  tool_interface_version=2, tools=[GetSkillTool(loader)], workspace_dir=str(tmp_path), max_steps=6)
    agent.add_user_message('Read late')
    results = [event async for event in agent.run_events() if isinstance(event, ToolCallResult)]
    assert len(results) == len(attempts) == 4
    assert all(result.raw_output['code'] == 'SKILL_VALIDATION_TIMEOUT' for result in results[:3])
    assert results[3].success and results[3].raw_output['skill_reference']['complete']
