"""Resource retention changes history only after compaction has triggered."""
import json
from hashlib import sha256
from threading import get_ident

import pytest

from tests.test_context_compaction_retention import _SummaryProvider

from box_agent.kernel.compact_engine import DefaultCompactEngine
from box_agent.kernel.context_types import CompactionInput
from box_agent.llm.token_estimator import estimate_text_tokens
from box_agent.schema import Message
from box_agent.skill_context import SkillReferenceContext, read_reference, visible_ranges
from box_agent.skill_runtime import SkillRuntime
from box_agent.tools.skill_loader import SkillLoader
from tests.test_stable_tool_exposure import make
from tests.test_mcp_tool_search import FakeMCPTool


def skill_context(tmp_path):
    for name in ('analysis', 'slides'):
        path = tmp_path / 'skills' / name / 'SKILL.md'
        path.parent.mkdir(parents=True)
        path.write_text(f'---\nname: {name}\ndescription: {name} method\n---\n{name.upper()}_BODY\n')
    loader = SkillLoader(sources=[(tmp_path / 'skills', 'user')], skill_settings_path=tmp_path / 'settings.json')
    loader.discover_skills()
    runtime = SkillRuntime(loader, append_only_context=True)
    context = SkillReferenceContext(runtime)
    history = [Message(role='system', content='BASE'), Message(role='user', content='task')]
    runtime.begin_turn()
    return runtime, context, history


def read(context, history, name, **kwargs):
    context.prepare_request(history, budget_chars=50000)
    result = context.read(name, **kwargs)
    assert result.success
    history.append(Message(role='tool', name='get_skill', tool_call_id=f'read-{len(history)}',
                           content=result.model_context))
    return result


def test_new_turn_marks_old_method_without_rewriting_messages(tmp_path):
    runtime, context, history = skill_context(tmp_path)
    read(context, history, 'analysis')
    before = [message.model_dump() for message in history]
    runtime.begin_turn()
    runtime.select(['slides'])
    projected = context.prepare_request(history, budget_chars=50000)
    assert [message.model_dump() for message in history] == before
    assert projected.messages[:len(history)] == history
    assert runtime.reclaimable_after_compaction == {'analysis'}


def test_compaction_retains_delivered_methods_without_replaying_tool_results(tmp_path):
    runtime, context, history = skill_context(tmp_path)
    read(context, history, 'analysis')
    old_result = history[-1]
    runtime.begin_turn()
    read(context, history, 'slides')
    before = [message.model_dump() for message in history]
    compacted = [history[0], Message(role='user', source='runtime', content='summary'), old_result]
    result = context.compact_history(history, compacted)
    text = str(result)
    assert 'ANALYSIS_BODY' in text and 'SLIDES_BODY' in text
    assert result[-1].content.index('SLIDES_BODY') < result[-1].content.index('ANALYSIS_BODY')
    assert result[2].role == 'tool' and result[2].tool_call_id == old_result.tool_call_id
    assert 'ANALYSIS_BODY' not in result[2].content
    assert [message.model_dump() for message in history] == before
    assert 'ANALYSIS_BODY' in str(compacted)
    context.prepare_request(result, budget_chars=50000)
    reread = context.read('analysis')
    assert reread.success and reread.raw_output['skill_reference']['reused']
    assert 'analysis' not in runtime.reclaimable_after_compaction


@pytest.mark.parametrize('new_turn', [False, True])
def test_same_task_or_ambiguous_continuation_keeps_method(tmp_path, new_turn):
    runtime, context, history = skill_context(tmp_path)
    read(context, history, 'analysis')
    if new_turn:
        runtime.begin_turn()
    compacted = [history[0], Message(role='user', content='continue')]
    result = context.compact_history(history, compacted)
    assert 'ANALYSIS_BODY' in str(result)
    with pytest.raises(AssertionError, match="previous Invoked Skills"):
        context.compact_history(history, result)
    context.prepare_request(result, budget_chars=50000)
    assert context.read('analysis').raw_output['skill_reference']['reused']


def test_partial_skill_restoration_does_not_deliver_unread_body(tmp_path):
    _, context, history = skill_context(tmp_path)
    first = read(context, history, 'analysis', limit=1)
    result = context.compact_history(history, history[:2])
    snapshot = context.runtime.resolve_reference('analysis')
    assert read_reference(first.model_context)[1] in result[-1].content
    assert visible_ranges(result, name=snapshot.name, revision=snapshot.revision,
                          lines=snapshot.prompt.splitlines(keepends=True),
                          source=snapshot.source, path=snapshot.path) == {0}
    assert 'ANALYSIS_BODY' not in str(result)


def test_current_method_protects_previously_read_required_skills(tmp_path):
    runtime, context, history = skill_context(tmp_path)
    read(context, history, 'analysis')
    runtime.loader.get_skill('slides').required_skills = ['analysis']
    runtime.begin_turn()
    runtime.select(['slides'])
    assert not runtime.reclaimable_after_compaction
    result = context.compact_history(history, history[:2])
    assert 'ANALYSIS_BODY' in str(result)


@pytest.mark.parametrize("append_only", [False, True])
def test_budget_and_changed_skill_use_reread_notice(tmp_path, append_only):
    from box_agent.tools.skill_tool import GetSkillTool

    runtime, context, history = skill_context(tmp_path)
    runtime.append_only_context = append_only
    read(context, history, 'analysis')
    result = context.compact_history(history, history[:2], budget_tokens=0)
    assert 'ANALYSIS_BODY' not in str(result) and 'Use get_skill' in str(result)
    path = tmp_path / 'skills/analysis/SKILL.md'
    path.write_text(path.read_text().replace('ANALYSIS_BODY', 'NEW_METHOD'))
    runtime.loader.discover_skills()
    runtime.select(["analysis"])
    assert not runtime.materialize_selected_messages(result, reader=GetSkillTool(runtime.loader))
    assert "NEW_METHOD" not in str(context.prepare_request(result, budget_chars=50000).messages)
    result = context.compact_history(history, history[:2])
    assert 'ANALYSIS_BODY' not in str(result) and 'NEW_METHOD' not in str(result)


@pytest.mark.asyncio
async def test_compaction_discards_superseded_skill_bodies_in_history_and_summary():
    runtime = SkillRuntime(None, append_only_context=True)
    context = SkillReferenceContext(runtime)
    history = [Message(role='system', content='BASE'), Message(role='user', content='task')]
    for body in ('OLD_METHOD_BODY\n', 'CURRENT_METHOD_BODY\n'):
        runtime.register_reference('analysis', body)
        projected = context.prepare_request(history, budget_chars=50000)
        history.extend(projected.materialized_messages)
    assert 'OLD_METHOD_BODY' in str(history) and 'CURRENT_METHOD_BODY' in str(history)
    history.append(Message(role='user', content='Continue the analysis'))
    summary_source = context.compaction_source(history)
    assert 'OLD_METHOD_BODY' not in str(summary_source)
    assert 'CURRENT_METHOD_BODY' not in str(summary_source)
    result = await DefaultCompactEngine().compact_if_needed(CompactionInput(
        history=tuple(history), token_limit=10000, llm=_SummaryProvider(), force=True,
        compaction_source_projector=context.compaction_source,
        compacted_history_projector=lambda compacted: context.compact_history(history, compacted),
    ))
    assert not result.blocked and result.messages is not None
    assert 'OLD_METHOD_BODY' not in str(result.messages)
    assert 'CURRENT_METHOD_BODY' in str(result.messages)
    assert 'CURRENT_METHOD_BODY' not in result.messages[1].content


@pytest.mark.asyncio
async def test_compaction_excludes_withdrawn_reference_without_restoring_it():
    runtime = SkillRuntime(None, append_only_context=True)
    context = SkillReferenceContext(runtime)
    history = [Message(role='system', content='BASE'), Message(role='user', content='task')]
    runtime.register_reference('withdrawn', 'WITHDRAWN_METHOD_BODY\n')
    history.extend(context.prepare_request(history, budget_chars=50000).materialized_messages)
    runtime.clear_references()
    context.prepare_request(history, budget_chars=50000)
    assert not runtime.read_facts and 'WITHDRAWN_METHOD_BODY' in str(history)
    source = context.compaction_source(history)
    assert 'WITHDRAWN_METHOD_BODY' not in str(source)
    result = await DefaultCompactEngine().compact_if_needed(CompactionInput(
        history=tuple(history), token_limit=10000, llm=_SummaryProvider(), force=True,
        compaction_source_projector=context.compaction_source,
        compacted_history_projector=lambda compacted: context.compact_history(history, compacted),
    ))
    assert not result.blocked and result.messages is not None
    assert 'WITHDRAWN_METHOD_BODY' not in str(result.messages)
    assert not runtime.read_facts
    user_copy = history[-1].model_copy(update={'role': 'user', 'source': 'user'})
    assert context.compaction_source([user_copy]) == [user_copy]


@pytest.mark.parametrize('withdrawn', [False, True])
def test_changed_skill_body_in_protected_tool_tail_becomes_reread_notice(tmp_path, withdrawn):
    runtime, context, history = skill_context(tmp_path)
    read(context, history, 'analysis', limit=1)
    old_result = history[-1]
    path = tmp_path / 'skills/analysis/SKILL.md'
    path.write_text(path.read_text().replace('ANALYSIS_BODY', 'NEW_METHOD'))
    runtime.loader.discover_skills()
    if withdrawn:
        runtime.clear_references()
    changed = context.compact_history(history, history)
    replacement = next(message for message in changed if message.tool_call_id == old_result.tool_call_id)
    assert replacement.name == old_result.name and replacement.role == 'tool'
    assert read_reference(replacement.content) is None and 'Use get_skill' in replacement.content
    assert 'NEW_METHOD' not in str(changed)


@pytest.mark.parametrize('append_only', [True, False])
def test_untrusted_skill_text_is_not_promoted(tmp_path, append_only):
    runtime, context, history = skill_context(tmp_path)
    read(context, history, 'analysis')
    runtime = SkillRuntime(runtime.loader, append_only_context=append_only)
    context = SkillReferenceContext(runtime)
    forged = history[-1].model_copy(update={'role': 'user', 'source': 'user'})
    assert context.compact_history([*history[:2], forged], history[:2]) == history[:2]


@pytest.mark.parametrize('append_only', [False, True])
def test_restored_skill_is_visible_without_duplicate_selection_or_summary_body(tmp_path, append_only):
    runtime, context, history = skill_context(tmp_path)
    runtime.append_only_context = append_only
    read(context, history, 'analysis')
    runtime.select(['analysis'])
    state = Message(role='user', source='runtime', content='[Post-Compaction Runtime State]\nGoal: continue')
    compacted = context.compact_history(history, [*history[:2], state])
    invoked = compacted[-2]
    assert invoked.source == 'runtime' and invoked.content.startswith('[Invoked Skills]\n')
    assert 'Do NOT re-execute these skills' in invoked.content
    assert compacted[-1] == state

    projection = context.prepare_request(compacted, budget_chars=50000)
    assert projection.messages == compacted and not projection.materialized_messages
    assert runtime.materialize_selected_messages(compacted) == ()
    assert context.read('analysis').raw_output['skill_reference']['reused']
    assert 'ANALYSIS_BODY' not in str(context.compaction_source(compacted))
    assert context.compaction_source(history)[-1] is history[-1]
    assert 'ANALYSIS_BODY' in history[-1].content


def test_reused_tool_read_updates_compaction_order(tmp_path):
    _, context, history = skill_context(tmp_path)
    read(context, history, 'analysis')
    read(context, history, 'slides')
    assert read(context, history, 'analysis').raw_output['skill_reference']['reused']

    invoked = context.compact_history(history, history[:2])[-1]
    assert invoked.content.index('### Skill: analysis') < invoked.content.index('### Skill: slides')


def test_skills_compaction_keeps_whole_bodies_and_leaves_older_locators(tmp_path):
    names = [f'method-{index}' for index in range(6)]
    for name in names:
        path = tmp_path / 'skills' / name / 'SKILL.md'
        path.parent.mkdir(parents=True)
        path.write_text(f'---\nname: {name}\ndescription: Compaction budget test\n---\n'
                        + f'BEGIN_{name}\n' + ('汉' * 1000 + '\n') * 8 + f'TAIL_{name}\n', encoding='utf-8')
    loader = SkillLoader(sources=[(tmp_path / 'skills', 'user')], skill_settings_path=tmp_path / 'settings.json')
    loader.discover_skills()
    runtime = SkillRuntime(loader, append_only_context=True)
    context = SkillReferenceContext(runtime)
    history = [Message(role='system', content='BASE'), Message(role='user', content='task')]
    for name in names:
        assert read(context, history, name).raw_output['skill_reference']['complete']

    compacted = context.compact_history(history, history[:2])
    payload = compacted[-1].content
    sections = payload.split('### Skill: ')[1:]
    assert [section.splitlines()[0] for section in sections] == list(reversed(names))
    assert estimate_text_tokens(payload) <= 25000
    assert estimate_text_tokens(sections[0]) > 5000
    for section in sections:
        assert ("BEGIN_" in section) == ("TAIL_" in section)
    assert 'TAIL_method-5' in sections[0]
    assert 'BEGIN_method-0' not in sections[-1] and 'Use get_skill' in sections[-1]
    assert str(tmp_path / 'skills/method-0/SKILL.md') in sections[-1]

    runtime.begin_turn()
    runtime.select([names[-1], names[0]])
    projection = context.prepare_request(compacted, budget_chars=50000)
    assert 'TAIL_method-0' in str(projection.messages)
    assert context.read(names[-1]).raw_output['skill_reference']['reused']


def test_compaction_does_not_promote_selected_bodies_before_request_delivery(tmp_path):
    runtime, context, history = skill_context(tmp_path)
    runtime.append_only_context = False
    runtime.select(['analysis'])
    (_, content), = runtime.materialize_selected_messages(history)
    pending = Message(role='user', source='runtime', content=content)
    runtime.defer_materialized_acknowledgement([pending])
    assert context.compact_history([*history, pending], history) == history
    retained = [*history, pending]
    assert context.compact_history(retained, retained)[-1] is pending
    denied = context.prepare_request(retained, budget_chars=50000, can_replay=lambda skill: False)
    assert "ANALYSIS_BODY" not in str(denied.messages) and not runtime.read_facts

    runtime.acknowledge_pending_materialized()
    result = context.compact_history([*history, pending], history)
    assert 'ANALYSIS_BODY' in result[-1].content


@pytest.mark.parametrize('logged', [False, True])
def test_pending_skill_identity_survives_copies_without_masking_equal_history(tmp_path, logged):
    from contextlib import closing
    from box_agent.session_log import SessionLog

    runtime, context, history = skill_context(tmp_path)
    runtime.select(['analysis'])
    (_, content), = runtime.materialize_selected_messages(history)
    pending = Message(role='user', source='runtime', content=content)
    earlier = pending.model_copy(deep=True)
    if logged:
        with closing(SessionLog.create(tmp_path / 'sessions', session_id='pending', cwd=tmp_path)) as log:
            log.append_unlogged_messages([earlier, pending], turn=1, step=None)
            log.flush()
            replayed = log.replay().messages[-1]
    runtime.defer_materialized_acknowledgement([pending])
    copied = pending.model_copy(deep=True)
    assert copied == earlier and copied.model_dump_json() == earlier.model_dump_json()
    assert context.compact_history([*history, copied], history) == history
    if logged:
        context.observe_history([replayed])
    assert not runtime.read_facts
    context.observe_history([earlier])
    assert runtime.state.reads['analysis'].delivered_complete
    runtime.clear_references()
    runtime.acknowledge_pending_materialized()
    assert not runtime.read_facts


@pytest.mark.parametrize('append_only', [False, True])
def test_compaction_includes_updated_restored_reference_after_confirmed_delivery(tmp_path, append_only):
    runtime, context, history = skill_context(tmp_path)
    runtime.append_only_context = append_only
    runtime.restore_records([{'name': 'analysis', 'sha256': sha256(b'original revision').hexdigest(), 'loadOrder': 1}])
    runtime.begin_turn()
    history = context.compact_history(history, history)
    assert 'ANALYSIS_BODY' not in str(history) and 'no longer current' in history[-1].content

    request = context.prepare_request(history, budget_chars=50000, defer_delivery=True)
    assert str(request.messages).count('ANALYSIS_BODY') == 1
    request.on_committed()
    assert not runtime.state.reads['analysis'].delivered_complete
    request.on_response()
    assert runtime.state.reads['analysis'].delivered_complete
    result = context.compact_history(history, history[:2])
    assert 'ANALYSIS_BODY' in result[-1].content


def test_skill_already_in_verified_effective_system_is_not_restored(tmp_path):
    from box_agent.skill_context import project_legacy_system, verified_system_suffixes
    from box_agent.tools.skill_preload import build_active_skills_prompt

    runtime, context, history = skill_context(tmp_path)
    read(context, history, 'analysis')
    runtime.restore_records(runtime.log_records())
    runtime.begin_turn()
    body = runtime.resolve_reference('analysis').prompt
    system = build_active_skills_prompt('BASE', {'analysis': body})
    with_suffix = [Message(role='system', content=system), history[1]]
    assert context.compact_history(history, with_suffix) == with_suffix
    assert context.prepare_request(with_suffix, budget_chars=50000, project_system=False).messages == with_suffix
    assert 'ANALYSIS_BODY' not in str(context.compaction_source(with_suffix))

    stripped = project_legacy_system(with_suffix, verified_system_suffixes(runtime))
    compacted = context.compact_history(history, stripped)
    assert 'ANALYSIS_BODY' in compacted[-1].content


@pytest.mark.asyncio
async def test_compaction_validates_skill_sources_off_the_event_loop(tmp_path, monkeypatch):
    from box_agent.context_input import DefaultContextEngine

    runtime, context, history = skill_context(tmp_path)
    read(context, history, 'analysis')
    validate = runtime.loader.validate_references
    calls = []

    def tracked(names):
        calls.append((get_ident(), names))
        return validate(names)

    monkeypatch.setattr(runtime.loader, 'validate_references', tracked)
    engine = DefaultContextEngine()
    engine.configure_run(skill_engine=runtime)
    from box_agent.tools.skill_tool import GetSkillTool
    engine.bind_skill_reader({"get_skill": GetSkillTool(runtime.loader)})
    result = await engine.acompact_history(history, history[:2])

    (thread, names), = calls
    assert thread != get_ident() and names == ('analysis',)
    assert 'ANALYSIS_BODY' in result[-1].content

    tightened = await engine.acompact_history(history, history[:2], token_limit=900)
    assert 'ANALYSIS_BODY' not in tightened[-1].content and 'Use get_skill' in tightened[-1].content


@pytest.mark.asyncio
async def test_all_discovered_tools_survive_compaction_with_fixed_definitions():
    catalog, manager, search, engine = make()
    catalog.replace_server('crm', [FakeMCPTool(f'lookup_{i}', 'crm', f'method {i}') for i in range(12)])
    definitions = [item.to_schema() for item in engine.prepare_tools().definitions]
    for index, names in enumerate(([f'lookup_{i}' for i in range(10)], ['lookup_10', 'lookup_11'])):
        result = await search.execute(tool_names=names)
        manager.record_search_result(str(index), result.content)
        manager.acknowledge_search_results([Message(role='tool', name='tool_search', tool_call_id=str(index),
                                                   content=result.content)])
    compacted = [Message(role='system', content='BASE'), Message(role='user', content='summary')]
    restored = manager.restore_compacted_descriptions(compacted)
    descriptors = [json.loads(m.content) for m in restored if m.name == 'tool_descriptions']
    assert len(descriptors) == 12
    assert all(item['tool_ref'] and item['input_schema'] for item in descriptors)
    assert manager.restore_compacted_descriptions(restored) == restored
    assert [item.to_schema() for item in engine.prepare_tools().definitions] == definitions
    catalog.replace_server('crm', [FakeMCPTool('lookup_0', 'crm', 'reconnected')])
    assert manager.restore_compacted_descriptions(compacted) == compacted


@pytest.mark.asyncio
async def test_unacknowledged_or_hidden_discovery_is_not_restored():
    _, manager, search, engine = make()
    engine.prepare_tools()
    result = await search.execute(tool_names=['user_browser_read_current_page'])
    assert manager.restore_compacted_descriptions([]) == []
    manager.record_search_result('s', result.content)
    manager.acknowledge_search_results([Message(role='tool', name='tool_search', tool_call_id='s', content=result.content)])
    engine.prepare_tools(is_tool_visible=lambda _: False)
    assert manager.restore_compacted_descriptions([]) == []


@pytest.mark.asyncio
async def test_local_tool_restoration_does_not_require_a_matching_mcp_generation():
    catalog, manager, search, engine = make()
    engine.prepare_tools()
    result = await search.execute(tool_names=['user_browser_read_current_page'])
    item = json.loads(result.content)['activated'][0]
    manager.record_search_result('local', result.content)
    manager.acknowledge_search_results([Message(role='tool', name='tool_search', tool_call_id='local',
                                               content=result.content)])
    assert not catalog.snapshot()
    assert manager._stable_refs[item['tool_ref']][2] == 0
    restored = manager.restore_compacted_descriptions([])
    assert len(restored) == 1
    assert json.loads(restored[0].content) == item
    assert manager.restore_compacted_descriptions(restored) == restored


@pytest.mark.asyncio
@pytest.mark.parametrize('force', [False, True])
async def test_retention_runs_only_after_existing_compaction_decision(force):
    history = (Message(role='system', content='BASE'), Message(role='user', content='task'))
    calls = []
    source_calls = []
    def retain(messages):
        calls.append(True)
        return [*messages, Message(role='user', source='runtime', content='retained-resource')]
    result = await DefaultCompactEngine().compact_if_needed(CompactionInput(
        history=history, token_limit=10000, llm=_SummaryProvider(), force=force,
        compacted_history_projector=retain,
        compaction_source_projector=lambda messages: source_calls.append(True) or messages,
    ))
    assert bool(calls) is force
    assert bool(source_calls) is force
    assert (result.messages is not None) is force
    if force:
        assert result.messages[-1].content == 'retained-resource'
        assert not result.blocked


@pytest.mark.asyncio
async def test_restored_resources_are_charged_to_compaction_budget():
    result = await DefaultCompactEngine().compact_if_needed(CompactionInput(
        history=(Message(role='system', content='BASE'), Message(role='user', content='task')),
        token_limit=1000, llm=_SummaryProvider(), force=True,
        compacted_history_projector=lambda messages: [*messages, Message(role='user', content='x' * 10000)],
    ))
    assert result.blocked and result.estimated_after > 1000


@pytest.mark.asyncio
async def test_agent_new_turn_preserves_prefix_then_compaction_persists_invoked_skills(tmp_path):
    from box_agent.agent import Agent
    from box_agent.events import ErrorEvent, SummarizationEvent
    from box_agent.schema import TokenUsage
    from box_agent.session_log import SessionLog
    from box_agent.tools.skill_tool import GetSkillTool
    from tests.test_context_compaction_e2e import CompactionE2ELLM

    runtime, _, _ = skill_context(tmp_path)
    log = SessionLog.create(tmp_path / 'sessions', session_id='retention', cwd=tmp_path)
    model = CompactionE2ELLM()
    agent = Agent(llm_client=model, tools=[GetSkillTool(runtime.loader)], system_prompt='BASE',
                  session_log=log, workspace_dir=str(tmp_path), token_limit=8000,
                  max_steps=2, tool_interface_version=2)
    try:
        agent.skill_runtime.select(['analysis'])
        agent.add_user_message('analysis task')
        first = [event async for event in agent.run_events()]
        assert not any(isinstance(event, (ErrorEvent, SummarizationEvent)) for event in first)
        prefix = [m.model_dump() for m in model.normal_messages]
        agent.skill_runtime.select(['slides'])
        agent.add_user_message('new slides task')
        second = [event async for event in agent.run_events()]
        assert not any(isinstance(event, (ErrorEvent, SummarizationEvent)) for event in second)
        assert [m.model_dump() for m in model.normal_messages[:len(prefix)]] == prefix
        assert 'ANALYSIS_BODY' in str(model.normal_messages) and 'SLIDES_BODY' in str(model.normal_messages)
        agent.messages.append(Message(role='assistant', content='x' * 60000,
                                      usage=TokenUsage(prompt_tokens=2000, completion_tokens=10000, total_tokens=12000)))
        agent.add_user_message('continue the slides task')
        third = [event async for event in agent.run_events()]
        assert any(isinstance(event, SummarizationEvent) for event in third)
        assert not any(isinstance(event, ErrorEvent) for event in third)
        assert 'ANALYSIS_BODY' not in str(model.normal_messages)
        assert 'SLIDES_BODY' in str(model.normal_messages)
        replayed = log.replay().messages
        assert 'ANALYSIS_BODY' not in str(replayed) and 'SLIDES_BODY' in str(replayed)
        restored_context = SkillReferenceContext(SkillRuntime(runtime.loader, append_only_context=True))
        restored_context.prepare_request(replayed, budget_chars=50000)
        assert 'ANALYSIS_BODY' in restored_context.read('analysis').model_context
        assert restored_context.read('slides').raw_output['skill_reference']['reused']
        assert model.normal_messages[0].content == prefix[0]['content']
    finally:
        log.close()


def test_zero_body_limit_never_renders_and_partial_pages_stay_partial(tmp_path, monkeypatch):
    from box_agent import skill_context as module

    runtime, context, history = skill_context(tmp_path)
    read(context, history, "analysis", limit=1)
    assert "Incomplete Skill" in context.compact_history(history, history[:2])[-1].content
    monkeypatch.setattr(module, "_compacted_skill_body", lambda *args: pytest.fail("unneeded body"))
    for kwargs in ({"max_skill_bodies": 0}, {"budget_tokens": 0}):
        compacted = context.compact_history(history, history[:2], **kwargs)
        assert not context.prepare_request(compacted, budget_chars=50000).materialized_messages
        assert not runtime.read_facts[0].delivered_complete


def test_required_dependency_survives_read_and_independent_invalid_selection(tmp_path):
    runtime, context, history = skill_context(tmp_path)
    read(context, history, "analysis")
    runtime.loader.get_skill("slides").required_skills = ["analysis"]
    runtime.select(["missing", "slides"])
    assert "analysis" in runtime.turn_deliveries
    assert runtime.required_dependency_names == {"analysis"}
    compacted = context.compact_history(history, history[:2], max_skill_bodies=0)
    runtime.begin_turn()
    assert runtime.tier1_names == {"missing", "slides", "analysis"}
    request = context.prepare_request(compacted, budget_chars=50000)
    assert "ANALYSIS_BODY" in str(request.messages) and "SLIDES_BODY" in str(request.messages)
    assert all("missing" not in m.content or "diagnostic" in m.content for m in request.materialized_messages)


def test_explicit_selection_isolates_unrelated_history_even_with_invalid_root(tmp_path):
    runtime, context, history = skill_context(tmp_path)
    read(context, history, "analysis")
    read(context, history, "slides")
    runtime.begin_turn()
    runtime.select(["missing", "slides"])
    assert not context.summary_skill_names(history)
    result = context.compact_history(history, history[:2], active_skills=frozenset({"analysis"}))
    assert "SLIDES_BODY" in result[-1].content and "ANALYSIS_BODY" not in result[-1].content
    runtime.select([])
    again = context.compact_history(result, history[:2])
    assert "ANALYSIS_BODY" not in str(again)
    assert "ANALYSIS_BODY" not in str(context.prepare_request(again, budget_chars=50000).messages)


@pytest.mark.parametrize("policy", ["blocked_dependency", "scope", "grant", "missing_reader", "allowed"])
def test_hidden_reader_does_not_change_replay_authorization(tmp_path, policy):
    from box_agent.context_input import DefaultContextEngine
    from box_agent.tools.engine.preparation import prepare_tools
    from box_agent.tools.skill_tool import GetSkillTool

    runtime, context, history = skill_context(tmp_path)
    runtime.loader.get_skill("slides").required_skills = ["analysis"]
    read(context, history, "slides")
    engine = DefaultContextEngine()
    engine.configure_run(skill_engine=runtime)
    reader = GetSkillTool(runtime.loader,
                          blocked_skill_names={"analysis"} if policy == "blocked_dependency" else set(),
                          allowed_skill_names=frozenset({"slides"}) if policy == "scope" else None,
                          skill_access_filter=lambda skill: policy != "grant")
    engine.bind_skill_reader({} if policy == "missing_reader" else {"get_skill": reader})
    hidden = prepare_tools([])
    engine.prepared_tools = hidden
    assert ("SLIDES_BODY" in str(engine.compact_history(history, history[:2]))) == (policy == "allowed")
    locators = context.compact_history(history, history[:2], max_skill_bodies=0)
    request = engine.prepare_request(locators, prepared_tools=hidden, token_limit=42000)
    assert not request.blocked_reason
    assert ("SLIDES_BODY" in str(request.messages)) == (policy == "allowed")


@pytest.mark.asyncio
async def test_caller_read_with_unrelated_block_and_no_local_definition(tmp_path):
    from box_agent.tools.skill_tool import GetSkillTool
    from box_agent.tools.base import ToolInvocationContext

    runtime, context, _ = skill_context(tmp_path)
    runtime.register_reference("custom", "CALLER_METHOD")
    invocation = ToolInvocationContext(skill_reader=context.read)
    for blocked, allowed in [({"unrelated"}, True), ({"custom"}, False)]:
        reader = GetSkillTool(runtime.loader, blocked_skill_names=blocked)
        result = await reader.invoke({"skill_name": "custom"}, context=invocation)
        assert result.success == allowed
        if allowed:
            assert "CALLER_METHOD" in result.content


@pytest.mark.parametrize("value,expected", [
    ("xlsx, data-analysis-workflow, xlsx", frozenset({"xlsx"})),
    ("docx", None),
    ("none", frozenset()),
])
def test_active_skills_intersects_candidates_without_clearing_on_no_match(value, expected):
    from box_agent.kernel.context_engine import _extract_active_skills

    summary = "<summary>Continue.</summary>"
    reply = f"{summary}\n<active_skills>{value}</active_skills>"
    assert _extract_active_skills(reply, ("xlsx",)) == (summary, expected)


def summary_history(tmp_path, names):
    from box_agent.schema import FunctionCall, ToolCall

    runtime, context, history = skill_context(tmp_path)
    for name in names:
        runtime.begin_turn()
        call = ToolCall(id=f"read-{len(history)+1}", type="function",
                        function=FunctionCall(name="get_skill", arguments={"skill_name": name}))
        history.append(Message(role="assistant", content="", tool_calls=[call]))
        read(context, history, name)
    return runtime, context, history


def test_summary_candidates_for_port_without_tier1_names(tmp_path):
    from types import SimpleNamespace

    runtime, _, history = summary_history(tmp_path, ("analysis", "slides"))
    port = SimpleNamespace(read_facts=runtime.read_facts, selected_names=(), restoring_names=(),
                           turn_deliveries=runtime.turn_deliveries)
    assert SkillReferenceContext(port).summary_skill_names(history) == ("analysis",)


@pytest.mark.asyncio
@pytest.mark.parametrize("earlier", [False, True])
async def test_summary_prompt_only_nominates_tier_two(tmp_path, earlier):
    from tests.test_context_compaction_recovery import _Summary

    names = ("analysis", "slides") if earlier else ("slides",)
    _, context, history = summary_history(tmp_path, names)
    assert context.summary_skill_names(history) == (("analysis",) if earlier else ())
    provider = _Summary()
    result = await DefaultCompactEngine().compact_if_needed(CompactionInput(
        history=tuple(history), force=True, token_limit=42000, llm=provider,
        summary_skill_names=context.summary_skill_names,
    ))
    assert result.mode == "summary"
    request, = provider.requests
    prompt = request[-1].content
    assert ("<active_skills>" in prompt) == earlier
    if earlier:
        assert prompt.endswith('Choose from ["analysis"]')


@pytest.mark.asyncio
@pytest.mark.parametrize("tag,keep_history", [
    ("", True), ("<active_skills></active_skills>", True), ("<active_skills>slides", True),
    ("<active_skill>docx</active_skill>", True), ("<active_skill>slides", True),
    ("<active_skills>none</active_skill>", True), ("<active_skill", True),
    ("<active_skills><skill>docx</skill></active_skills>", True),
    ("<active_skills><skill>slides</skill></active_skills>\n<active_skill>none</active_skill>", True),
    ("```xml\n<active_skills><skill>slides</skill></active_skills>\n```", True),
    ("<active_skills>slides, unknown</active_skills>", False),
    ("<active_skills>unknown</active_skills>", True),
    ("~~~xml\n<active_skills>none</active_skills>\n~~~", True),
    ("<active_skills>\nnone\n</active_skills>", True),
    ("<active_skills>\nnone\nextra", True),
    ("<active_skills>none</active_skills>\n<active_skills>slides</active_skills>", True),
    ("<active_skills>analysis</active_skills>", True),
    ("<active_skills>slides</active_skills>", False), ("<active_skills>none</active_skills>", False),
])
async def test_summary_hint_only_filters_visible_tier_two_without_retry(tmp_path, tag, keep_history):
    from box_agent.schema import StreamEvent

    runtime, context, history = summary_history(tmp_path, ("analysis", "slides"))
    runtime.begin_turn()
    history.append(Message(role="user", content="continue"))

    class Provider(_SummaryProvider):
        async def generate_stream(self, messages, **kwargs):
            assert messages[:-1] == history
            assert '["analysis", "slides"]' in messages[-1].content
            yield StreamEvent(type="text", delta="<summary>Continue.</summary>\n" + tag)
            yield StreamEvent(type="finish", finish_reason="stop")

    def project(messages, *, active_skills=None):
        return context.compact_history(history, messages, active_skills=active_skills)

    result = await DefaultCompactEngine().compact_if_needed(CompactionInput(
        history=tuple(history), force=True, token_limit=42000, llm=Provider(),
        summary_skill_names=context.summary_skill_names, compaction_source_projector=context.compaction_source,
        compacted_history_projector=project,
    ))
    assert result.summary_calls == 1 and not result.summary_retries and result.mode == "summary"
    assert result.messages[1].summary_body == "Continue." and "active_skills" not in str(result.messages)
    assert ("SLIDES_BODY" in str(result.messages)) == (tag not in {
        "<active_skills>analysis</active_skills>", "<active_skills>none</active_skills>",
    })
    assert ("ANALYSIS_BODY" in str(result.messages)) == keep_history


def test_real_ppt_four_methods_replay_only_inside_safe_watermark(tmp_path):
    from pathlib import Path
    from box_agent.context_input import DefaultContextEngine
    from box_agent.tools.engine.preparation import prepare_tools
    from box_agent.tools.skill_tool import GetSkillTool

    loader = SkillLoader(Path(__file__).parents[1] / "box_agent/skills", skill_settings_path=tmp_path / "settings.json")
    loader.discover_skills()
    runtime = SkillRuntime(loader, append_only_context=True)
    engine = DefaultContextEngine()
    engine.configure_run(skill_engine=runtime)
    engine.bind_skill_reader({"get_skill": GetSkillTool(loader)})
    history = [Message(role="system", content="BASE"), Message(role="user", content="制作 PPT")]
    names = ["pptx", "sn-ppt-design-entry", "sn-ppt-design-story", "sn-ppt-dsl"]
    for name in names:
        engine.references.prepare_request(history, budget_chars=200000)
        result = engine.references.read(name)
        assert result.success and result.raw_output["skill_reference"]["complete"]
        history.append(Message(role="tool", name="get_skill", tool_call_id=name, content=result.model_context))
    small = engine.compact_history(history, history[:2], token_limit=42000)
    assert estimate_text_tokens(small[-1].content) <= 12600
    compacted = engine.compact_history(history, history[:2], token_limit=113400)
    assert 22000 < estimate_text_tokens(compacted[-1].content) <= 25000
    assert [entry["name"] for entry in compacted[-1].skill_compaction_ranges if not entry["has_body"]] == ["pptx"]

    def prepare(limit):
        return engine.prepare_request(compacted, prepared_tools=prepare_tools([]), token_limit=limit)

    roomy = prepare(113400)
    assert not roomy.blocked_reason and len(roomy.materialized_skill_messages) == 1
    assert all(any(record.prompt in m.content for m in roomy.messages) for record in runtime.read_facts)
    boundary = roomy.total_input_tokens + 8000
    for _ in range(2):
        constrained = prepare(boundary)
        assert not constrained.blocked_reason and not constrained.materialized_skill_messages
        assert constrained.total_input_tokens < boundary - 8000
    runtime.begin_turn()
    assert not prepare(113400).materialized_skill_messages
    continued = engine.compact_history(compacted, history[:2], active_skills=frozenset(names))
    assert [e["name"] for e in continued[-1].skill_compaction_ranges if e["has_body"]] == list(reversed(names[1:]))


def test_real_analysis_to_docx_switch_with_and_without_hint(tmp_path):
    from pathlib import Path

    loader = SkillLoader(Path(__file__).parents[1] / "box_agent/skills", skill_settings_path=tmp_path / "settings.json")
    loader.discover_skills()
    runtime = SkillRuntime(loader, append_only_context=True)
    context = SkillReferenceContext(runtime)
    history = [Message(role="system", content="BASE"), Message(role="user", content="核对数据")]
    for name in ("data-analysis-workflow", "docx"):
        runtime.begin_turn()
        assert read(context, history, name).raw_output["skill_reference"]["complete"]
    both = context.compact_history(history, history[:2])[-1]
    switched = context.compact_history(history, history[:2], active_skills=frozenset({"docx"}))[-1]
    assert all(record.prompt in both.content for record in runtime.read_facts)
    assert [e["name"] for e in switched.skill_compaction_ranges if e["has_body"]] == ["docx"]
    assert 5500 < estimate_text_tokens(both.content) - estimate_text_tokens(switched.content) < 6500


@pytest.mark.asyncio
@pytest.mark.parametrize("candidates", [(), ("analysis",)])
@pytest.mark.parametrize("literal", ["<active_skills>none</active_skills>", "<active_skills>bad and further prose"])
async def test_summary_metadata_is_optional_even_on_strict_retry(candidates, literal):
    from box_agent.kernel.context_engine import _create_summary
    from box_agent.schema import StreamEvent

    class Provider(_SummaryProvider):
        async def generate_stream(self, messages, **kwargs):
            assert ("outside the summary" in messages[-1].content) == bool(candidates)
            yield StreamEvent(type="text", delta=f"<summary>Continue.\n{literal}</summary>")
            yield StreamEvent(type="finish", finish_reason="stop")

    hints = []
    summary = await _create_summary(Provider(), [Message(role="user", content="continue")], 2,
                                    strict_format=True, skill_names=candidates, on_active_skills=hints.append)
    assert summary == f"Continue.\n{literal}" and hints == [None]


def test_replayed_locator_can_be_confirmed_on_retry_without_duplicate_body(tmp_path):
    runtime, context, history = skill_context(tmp_path)
    read(context, history, "slides")
    runtime.restore_records(runtime.log_records())
    runtime.begin_turn()
    compacted = context.compact_history(history, history[:2], max_skill_bodies=0)
    first = context.prepare_request(compacted, budget_chars=50000, defer_delivery=True)
    assert len(first.materialized_messages) == 1
    first.on_committed()
    compacted.extend(first.materialized_messages)
    # No response was received. A retry sees the durable tail and must
    # confirm it, even though the preceding attachment still has a locator.
    retry = context.prepare_request(compacted, budget_chars=50000, defer_delivery=True)
    assert not retry.materialized_messages
    retry.on_committed()
    retry.on_response()
    runtime.begin_turn()
    assert not runtime.restoring_names


@pytest.mark.asyncio
@pytest.mark.parametrize("policy", ["blocked", "scope", "grant", "unrelated", "host"])
async def test_caller_access_is_consistent_for_paging_replay_and_selection(tmp_path, policy):
    from box_agent.context_input import DefaultContextEngine
    from box_agent.tools.base import ToolInvocationContext
    from box_agent.tools.engine.preparation import prepare_tools
    from box_agent.tools.skill_tool import GetSkillTool

    runtime, context, history = skill_context(tmp_path)
    runtime.register_reference("custom", "CALLER_METHOD")
    runtime.select([])
    read(context, history, "custom")
    runtime.select(["custom"])
    reader = GetSkillTool(runtime.loader,
                          blocked_skill_names={"custom"} if policy == "blocked" else {"other"},
                          allowed_skill_names=frozenset({"other"}) if policy == "scope" else None,
                          skill_access_filter=lambda skill: policy != "grant" and skill.source == "caller")
    tools = {} if policy == "host" else {reader.name: reader}
    engine = DefaultContextEngine()
    engine.configure_run(skill_engine=runtime)
    engine.bind_skill_reader(tools)
    engine.prepared_tools = prepare_tools(list(tools.values()))
    allowed = policy in {"host", "unrelated"}
    if tools:
        invocation = ToolInvocationContext(skill_reader=context.read)
        result = await reader.invoke({"skill_name": "custom"}, context=invocation)
        assert result.success == allowed
    assert engine._can_page(("custom",)) == (allowed and bool(tools))
    assert ("CALLER_METHOD" in str(engine.compact_history(history, history[:2]))) == allowed
    locators = context.compact_history(history, history[:2], max_skill_bodies=0)
    assert "CALLER_METHOD" not in str(locators)
    for messages in (locators, history[:2]):
        request = engine.prepare_request(messages, prepared_tools=prepare_tools([]), token_limit=42000)
        assert ("CALLER_METHOD" in str(request.messages)) == allowed
    assert ("CALLER_METHOD" in str(runtime.materialize_selected_messages(history[:2], reader=tools.get("get_skill")))) == allowed


@pytest.mark.parametrize("selection", ["selected", "restoring"])
@pytest.mark.parametrize("policy", ["disabled", "scope", "grant", "host"])
def test_no_locator_does_not_bypass_local_replay_scope(tmp_path, selection, policy):
    from box_agent.context_input import DefaultContextEngine
    from box_agent.tools.engine.preparation import prepare_tools
    from box_agent.tools.skill_tool import GetSkillTool

    runtime, context, history = skill_context(tmp_path)
    read(context, history, "analysis")
    if selection == "selected":
        runtime.select(["analysis"])
    else:
        runtime.restore_records(runtime.log_records())
        runtime.begin_turn()
    reader = GetSkillTool(runtime.loader,
                          blocked_skill_names={"analysis"} if policy == "disabled" else set(),
                          allowed_skill_names=frozenset({"slides"}) if policy == "scope" else None,
                          skill_access_filter=lambda skill: policy != "grant")
    engine = DefaultContextEngine()
    engine.configure_run(skill_engine=runtime)
    engine.bind_skill_reader({} if policy == "host" else {reader.name: reader})
    tiny = engine.compact_history(history, history[:2], token_limit=1)
    assert not any(message.skill_compaction_ranges for message in tiny)
    request = engine.prepare_request(tiny, prepared_tools=prepare_tools([]), token_limit=42000)
    assert ("ANALYSIS_BODY" in str(request.messages)) == (policy == "host")


@pytest.mark.parametrize("with_reader", [False, True])
def test_validation_timeout_prevents_selected_and_restored_loader_replay(tmp_path, with_reader):
    from dataclasses import replace
    from box_agent.tools.skill_tool import GetSkillTool

    runtime, context, history = skill_context(tmp_path)
    read(context, history, "analysis")
    runtime.restore_records(runtime.log_records())
    runtime.begin_turn()
    reader = GetSkillTool(runtime.loader) if with_reader else None
    runtime.select(["slides"])
    validation = runtime.validate_references(("analysis", "slides"))
    with runtime.reference_scope(replace(validation, timed_out=True)):
        assert not runtime.allows_reference(reader, "analysis")
        assert runtime.allows_reference(reader, "slides")
        if with_reader:
            blocked = GetSkillTool(runtime.loader, blocked_skill_names={"slides"})
            assert not runtime.allows_reference(blocked, "slides")
    read(context, history, "slides")
    with runtime.reference_scope(replace(validation, timed_out=True)):
        assert not runtime.allows_reference(reader, "slides")


@pytest.mark.asyncio
async def test_reloading_a_demoted_locator_does_not_create_a_pending_delivery(tmp_path):
    from pathlib import Path

    loader = SkillLoader(Path(__file__).parents[1] / "box_agent/skills", skill_settings_path=tmp_path / "settings.json")
    loader.discover_skills()
    runtime = SkillRuntime(loader, append_only_context=True)
    context = SkillReferenceContext(runtime)
    history = [Message(role="system", content="BASE"), Message(role="user", content="check tables")]
    for name in ("xlsx", "docx"):
        runtime.begin_turn()
        assert read(context, history, name).raw_output["skill_reference"]["complete"]
    runtime.select(["docx"])
    compacted = context.compact_history(history, history[:2])
    assert [entry["name"] for entry in compacted[-1].skill_compaction_ranges if not entry["has_body"]] == ["xlsx"]
    reloaded = SkillRuntime(loader, append_only_context=True)
    await reloaded.arestore_records(runtime.log_records())
    context = SkillReferenceContext(reloaded)
    for _ in range(2):
        reloaded.begin_turn()
        projection = context.prepare_request(compacted, budget_chars=200000)
        assert "xlsx" not in reloaded.tier1_names
        assert reloaded.state.reads["xlsx"].prompt not in str(projection.messages).replace("\\n", "\n")
        assert not projection.materialized_messages
    reloaded.select(["xlsx"])
    projection = context.prepare_request(compacted, budget_chars=200000)
    assert any(reloaded.state.reads["xlsx"].prompt in m.content for m in projection.materialized_messages)


def upgraded_locator_request(tmp_path, policy, *, explicit=False, extra=""):
    from box_agent.context_input import DefaultContextEngine
    from box_agent.tools.engine.preparation import prepare_tools
    from box_agent.tools.skill_tool import GetSkillTool

    runtime, context, history = skill_context(tmp_path)
    read(context, history, "analysis")
    records = runtime.log_records()
    compacted = context.compact_history(history, history[:2], max_skill_bodies=0)
    path = tmp_path / "skills" / "analysis" / "SKILL.md"
    path.write_text(path.read_text().replace("ANALYSIS_BODY", "UPGRADED_BODY" + extra))
    runtime.loader.discover_skills()
    runtime.restore_records(records, explicit=explicit)
    runtime.begin_turn()
    reader = GetSkillTool(runtime.loader,
                          blocked_skill_names={"analysis"} if policy == "blocked" else set(),
                          allowed_skill_names=frozenset({"slides"}) if policy == "scope" else None,
                          skill_access_filter=lambda skill: policy != "grant")
    engine = DefaultContextEngine()
    engine.configure_run(skill_engine=runtime)
    if policy != "prepared":
        engine.bind_skill_reader({} if policy == "no_reader" else {reader.name: reader})
    offered = prepare_tools([reader] if policy == "prepared" else [])
    request = engine.prepare_request(compacted, prepared_tools=offered, token_limit=42000)
    assert runtime.restoring_names == ("analysis",)
    assert not request.blocked_reason
    assert "ANALYSIS_BODY" not in str(request.messages)
    return runtime, request


@pytest.mark.parametrize("policy", ["hidden", "blocked", "scope", "grant", "prepared", "no_reader"])
@pytest.mark.parametrize("explicit", [False, True])
def test_upgraded_locator_respects_session_reader_on_restore(tmp_path, policy, explicit):
    _, request = upgraded_locator_request(tmp_path, policy, explicit=explicit)
    assert ("UPGRADED_BODY" in str(request.messages)) == (policy in {"hidden", "prepared", "no_reader"})


@pytest.mark.parametrize("policy", ["prepared", "hidden"])
def test_oversized_upgraded_locator_only_offers_available_reader(tmp_path, policy):
    runtime, request = upgraded_locator_request(tmp_path, policy, extra="x" * 110_000 + "END_OF_METHOD")
    text = str(request.messages)
    assert ("Call get_skill by name" in text) == (policy == "prepared")
    assert ("UPGRADED_BODY" in text) == (policy == "hidden")
    assert "END_OF_METHOD" not in text
    if policy == "hidden":
        meta, body = next(read_reference(m.content) for m in request.messages if "UPGRADED_BODY" in m.content)
        assert meta["truncated"] and not meta["complete"]
        assert runtime.state.reads["analysis"].prompt.startswith(body)
    if request.on_committed:
        request.on_committed()
    request.on_response()
    runtime.begin_turn()
    assert runtime.restoring_names == ("analysis",)
    assert not runtime.state.reads["analysis"].delivered_complete


def test_explicit_same_version_locator_retries_until_confirmed_without_reader(tmp_path):
    runtime, context, history = skill_context(tmp_path)
    read(context, history, "analysis")
    compacted = context.compact_history(history, history[:2], max_skill_bodies=0)
    runtime.restore_records(runtime.log_records(), explicit=True)
    for _ in range(2):
        runtime.begin_turn()
        # Required delivery must not depend on the optional replay watermark.
        request = context.prepare_request(compacted, budget_chars=50000, has_reader=False, defer_delivery=True,
                                          replay_fits=lambda messages, tokens: False)
        assert str(request.messages).count("ANALYSIS_BODY") == 1
        request.on_committed()
    request.on_response()
    runtime.begin_turn()
    assert not runtime.restoring_names
    assert not runtime.explicit_restore_names


@pytest.mark.parametrize("difference", ["revision", "source", "path", "partial"])
def test_reloading_only_demotes_complete_reads_with_matching_locator(tmp_path, difference):
    runtime, context, history = skill_context(tmp_path)
    read(context, history, "analysis", limit=1 if difference == "partial" else None)
    compacted = context.compact_history(history, history[:2], max_skill_bodies=0)
    if difference != "partial":
        compacted[-1].skill_compaction_ranges[0][difference] = "previous"
    runtime.restore_records(runtime.log_records())
    runtime.begin_turn()
    runtime.reconcile_restored_history(compacted)
    assert runtime.restoring_names == ("analysis",)
    runtime.begin_turn()
    assert runtime.restoring_names == ("analysis",)


@pytest.mark.parametrize("blocked", [False, True])
def test_direct_engine_uses_prepared_reader_for_locator_and_compaction(tmp_path, blocked):
    from box_agent.context_input import DefaultContextEngine
    from box_agent.tools.engine.preparation import prepare_tools
    from box_agent.tools.skill_tool import GetSkillTool

    runtime, context, history = skill_context(tmp_path)
    read(context, history, "analysis")
    runtime.select(["analysis"])
    compacted = context.compact_history(history, history[:2], max_skill_bodies=0)
    engine = DefaultContextEngine()
    engine.configure_run(skill_engine=runtime)
    reader = GetSkillTool(runtime.loader, blocked_skill_names={"analysis"} if blocked else set())
    request = engine.prepare_request(compacted, prepared_tools=prepare_tools([reader]), token_limit=42000)
    assert not request.blocked_reason
    assert ("ANALYSIS_BODY" in str(request.messages)) == (not blocked)
    assert ("ANALYSIS_BODY" in str(engine.compact_history(history, history[:2]))) == (not blocked)


@pytest.mark.parametrize("version", [1, 2, 3])
def test_required_restore_is_not_replayed_when_watermark_allows_it(tmp_path, version):
    from box_agent.agent import Agent
    from tests.test_skill_entry_boundaries import CapturingProvider

    runtime, context, history = skill_context(tmp_path)
    agent = Agent(llm_client=CapturingProvider(), system_prompt="BASE", tools=[], skill_runtime=runtime,
                  workspace_dir=str(tmp_path), tool_interface_version=version, deferred_mcp_loading_enabled=False)
    assert runtime.append_only_context == agent.stable_prefix
    read(context, history, "analysis")
    compacted = context.compact_history(history, history[:2], max_skill_bodies=0)
    runtime.restore_records(runtime.log_records(), explicit=True)
    runtime.begin_turn()
    projection = context.prepare_request([*compacted, Message(role="user", content="continue")],
                                         budget_chars=50000, has_reader=False, replay_fits=lambda *_: True)
    assert str(projection.messages).count("ANALYSIS_BODY") == 1
    if version >= 2:
        assert len(projection.materialized_messages) == 1 and not projection.references
    else:
        assert len(projection.references) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("version", [1, 2, 3])
@pytest.mark.parametrize("fails", [False, True])
async def test_caller_filter_receives_skill_and_isolates_failure(tmp_path, version, fails):
    from box_agent.agent import Agent
    from box_agent.tools.base import ToolInvocationContext
    from box_agent.tools.skill_loader import Skill
    from box_agent.tools.skill_tool import GetSkillTool
    from tests.test_skill_entry_boundaries import CapturingProvider

    runtime, context, history = skill_context(tmp_path)
    seen = []

    def access(skill):
        seen.append(skill)
        if fails and skill.name == "custom":
            raise RuntimeError("private filter detail")
        return skill.owner_id is None

    reader = GetSkillTool(runtime.loader, skill_access_filter=access)
    provider = CapturingProvider()
    agent = Agent(llm_client=provider, system_prompt="BASE", tools=[reader], skill_runtime=runtime,
                  workspace_dir=str(tmp_path), tool_interface_version=version,
                  deferred_mcp_loading_enabled=False, max_steps=1)
    agent.activate_skill_instructions("custom", "CALLER_METHOD")
    runtime.select(["custom", "analysis"])
    context.prepare_request(history, budget_chars=50000, can_replay=lambda _: False)
    result = await reader.invoke({"skill_name": "custom"}, context=ToolInvocationContext(skill_reader=context.read))
    assert result.success == (not fails)
    caller = next(skill for skill in seen if skill.name == "custom")
    assert isinstance(caller, Skill) and caller.source == "caller"
    assert caller.skill_path is None and not caller.disabled and caller.required_skills is None
    if fails:
        assert "not enabled" in result.error and "private filter detail" not in result.error
    agent.add_user_message("use the available methods")
    _ = [event async for event in agent.run_events()]
    request, = provider.requests
    assert ("CALLER_METHOD" in str(request)) == (not fails)
    assert "ANALYSIS_BODY" in str(request)


@pytest.mark.asyncio
@pytest.mark.parametrize("suffix", [
    "<summary>Another block</summary>", "Here is some extra prose",
    "Here is some extra prose about active_skills", "<active_skill>none</active_skill>\nMore prose",
    "<active_skills><skill>docx</skill></active_skills>\nMore prose",
    "<active_skills><skill>docx</skill></active_skills>\nMore prose<active_skills>none</active_skills>",
    "<active_skills><skill>docx</skill></active_skills>\n<summary>Another block</summary>",
    "More prose\n<active_skills><skill>docx</skill></active_skills>",
    "```xml\n<active_skills><skill>docx</skill></active_skills>\n```\nMore prose",
])
async def test_summary_rejects_extra_blocks_or_prose_after_metadata(suffix):
    from box_agent.kernel.context_engine import _create_summary, _SummaryOutputInvalid
    from box_agent.schema import StreamEvent

    class Provider(_SummaryProvider):
        async def generate_stream(self, messages, **kwargs):
            yield StreamEvent(type="text", delta=f"<summary>Continue.</summary>\n{suffix}")
            yield StreamEvent(type="finish", finish_reason="stop")

    with pytest.raises(_SummaryOutputInvalid):
        await _create_summary(Provider(), [Message(role="user", content="task")], 1, skill_names=("docx",))


def test_compaction_rechecks_unconfirmed_runtime_input_before_observation(tmp_path):
    runtime, context, history = skill_context(tmp_path)
    runtime.append_only_context = False
    runtime.select(["analysis"])
    (_, content), = runtime.materialize_selected_messages(history)
    history.append(Message(role="user", source="runtime", content=content))
    runtime.defer_materialized_acknowledgement([history[-1]])
    result = context.compact_history(history, history, can_replay=lambda record: False)
    assert "was omitted" in str(result) and "ANALYSIS_BODY" not in str(result)
    assert not runtime.state.reads


def test_malformed_materialized_origin_cannot_match_legacy_delivery(tmp_path):
    from box_agent.skill_context import render_reference

    runtime, context, history = skill_context(tmp_path)
    runtime.append_only_context = False
    runtime.select(["analysis"])
    (_, content), = runtime.materialize_selected_messages(history)
    meta, body = read_reference(content)
    meta["path"] = []
    history.append(Message(role="user", source="runtime", content=render_reference(meta, body)))
    runtime.restore_materialized_inputs(history, frozenset({("analysis", meta["revision"], None, None)}))
    request = context.prepare_request(history, budget_chars=50000, can_replay=lambda record: False)
    assert "was omitted" in str(request.messages) and "ANALYSIS_BODY" not in str(request.messages)


def test_mixed_materialized_batch_only_acknowledges_sent_bodies(tmp_path):
    runtime, context, history = skill_context(tmp_path)
    runtime.append_only_context = False
    runtime.select(["analysis", "slides"])
    inputs = [Message(role="user", source="runtime", content=text)
              for _, text in runtime.materialize_selected_messages(history)]
    runtime.defer_materialized_acknowledgement(inputs)
    history.extend(inputs)
    request = context.prepare_request(history, budget_chars=50000, can_replay=lambda r: r.name == "analysis")
    runtime.acknowledge_pending_materialized(request_messages=request.messages, history_messages=history)
    assert set(runtime.state.reads) == {"analysis"}
    assert list(runtime._pending_materialized_messages.values()) == [inputs[1]]
    retry = context.prepare_request(history, budget_chars=50000, can_replay=lambda r: True)
    assert str(retry.messages).count("SLIDES_BODY") == 1
    assert "slides" not in runtime.state.reads
    runtime.acknowledge_pending_materialized(request_messages=retry.messages, history_messages=history)
    assert runtime.state.reads["slides"].delivered_complete and not runtime._pending_materialized_messages
