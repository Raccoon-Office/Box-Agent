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


def test_budget_and_changed_skill_use_reread_notice(tmp_path):
    runtime, context, history = skill_context(tmp_path)
    read(context, history, 'analysis')
    result = context.compact_history(history, history[:2], budget_tokens=0)
    assert 'ANALYSIS_BODY' not in str(result) and 'Use get_skill' in str(result)
    path = tmp_path / 'skills/analysis/SKILL.md'
    path.write_text(path.read_text().replace('ANALYSIS_BODY', 'NEW_METHOD'))
    runtime.loader.discover_skills()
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
    projection = context.prepare_request(compacted, budget_chars=50000, can_replay=lambda _: True)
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
    request = context.prepare_request(retained, budget_chars=50000, can_replay=lambda skill: False)
    assert "ANALYSIS_BODY" in str(request.messages) and not runtime.read_facts

    runtime.acknowledge_pending_materialized()
    result = context.compact_history([*history, pending], history)
    assert 'ANALYSIS_BODY' in result[-1].content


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
    runtime.begin_turn()
    assert context.summary_skill_names(history) == ("analysis",)
    assert context.summary_skill_names([*with_suffix, history[-1]]) == ()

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
        assert not context.prepare_request(compacted, budget_chars=50000, can_replay=lambda _: True).materialized_messages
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
    request = context.prepare_request(compacted, budget_chars=50000, can_replay=lambda _: True)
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
    assert "ANALYSIS_BODY" not in str(context.prepare_request(again, budget_chars=50000, can_replay=lambda _: True).messages)


def test_host_dependency_replay_requires_a_selected_or_restoring_loader_root(tmp_path):
    runtime, context, history = skill_context(tmp_path)
    runtime.loader.get_skill("slides").required_skills = ["analysis"]
    read(context, history, "slides")
    assert runtime.required_dependency_names == {"analysis"}
    assert not runtime.allows_replay(None, "analysis")
    runtime.restore_records(runtime.log_records())
    runtime.begin_turn()
    assert runtime.restoring_names == ("slides",)
    assert runtime.allows_replay(None, "analysis")
    runtime.register_reference("slides", "CALLER_METHOD")
    assert not runtime.allows_replay(None, "analysis")


@pytest.mark.parametrize("policy", ["selected", "blocked", "unrelated", "timeout", "invalid"])
def test_host_dependency_retention_without_an_offered_reader(tmp_path, policy):
    from pathlib import Path
    from box_agent.context_input import DefaultContextEngine
    from box_agent.skill_dependencies import SkillDependencyError
    from box_agent.tools.engine.preparation import prepare_tools
    from box_agent.tools.skill_loader import SkillValidation
    from box_agent.tools.skill_tool import GetSkillTool

    loader = SkillLoader(Path(__file__).parents[1] / "box_agent/skills", skill_settings_path=tmp_path / "settings.json")
    loader.discover_skills()
    runtime = SkillRuntime(loader, append_only_context=True)
    engine = DefaultContextEngine()
    engine.configure_run(skill_engine=runtime)
    history = [Message(role="system", content="BASE"), Message(role="user", content="Inspect desktop")]
    runtime.begin_turn()
    runtime.select(["computer-use"])
    delivered = engine.references.prepare_request(history, budget_chars=200000)
    body = runtime.state.reads["computer-use"].prompt
    assert any(body in m.content for m in delivered.messages)

    runtime.begin_turn()
    root = "docx" if policy == "unrelated" else "office-gui-basics"
    runtime.select([root])
    if policy == "blocked":
        engine.bind_skill_reader({"get_skill": GetSkillTool(loader, blocked_skill_names={"computer-use"})})
    engine.prepared_tools = prepare_tools([])
    validation = runtime.validate_references((root, "computer-use"))
    if policy == "invalid":
        # The catalog still resolves this root, but its source validation failed.
        validation.references[root] = SkillDependencyError("SKILL_SOURCE_UNAVAILABLE", "Unavailable")
    if policy == "timeout":
        validation = SkillValidation(validation.references, validation.catalog, timed_out=True)
    with runtime.reference_scope(validation):
        compacted = engine.compact_history(delivered.messages, history, token_limit=42000)
        entry, = compacted[-1].skill_compaction_ranges
        allowed = policy == "selected"
        assert entry["name"] == "computer-use"
        assert entry["tier"] == (3 if policy in {"unrelated", "invalid"} else 1)
        assert entry["has_body"] is allowed
        assert sum(m.content.count(body) for m in compacted) == int(allowed)
        request = engine.prepare_request(compacted, prepared_tools=engine.prepared_tools, token_limit=42000)
        assert not request.blocked_reason
        assert sum(m.content.count(body) for m in request.messages) == int(allowed)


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


@pytest.mark.parametrize("value,expected", [
    ("xlsx, data-analysis-workflow, xlsx", frozenset({"xlsx"})),
    ("docx", None),
    ("xlsx,", None), (",xlsx", None), ("xlsx, ,xlsx", None), ("xlsx,,xlsx", None),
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


@pytest.mark.asyncio
async def test_tier_two_refill_skips_oversized_newer_body_after_one_round():
    from box_agent.kernel.context_engine import _fit_compacted_history

    runtime = SkillRuntime(None, append_only_context=True)
    context = SkillReferenceContext(runtime)
    original = [Message(role="system", content="BASE"), Message(role="user", content="task")]
    runtime.register_reference("short", "SHORT_BODY" * 20)
    runtime.register_reference("long", "LONG_BODY" * 450)
    original.extend(context.prepare_request(original, budget_chars=50000).materialized_messages)
    runtime.select([])
    runtime.begin_turn()
    cut = len(original)
    original.extend([
        Message(role="assistant", content="drop" * 1000),
        Message(role="assistant", content="keep"),
        Message(role="user", content="continue " + "x" * 16500),
    ])
    target = 20000
    llm = _SummaryProvider()
    llm.estimate_text_tokens = len

    def project(messages, *, max_skill_bodies, active_skills, target):
        return context.compact_history(original, messages, count_text_tokens=len, target=target,
                                       max_skill_bodies=max_skill_bodies, active_skills=active_skills)

    history, tokens, degradation, final_cut = await _fit_compacted_history(
        original, cut, "Continue.", [], llm=llm, target=target, budget_tools=None,
        calibration=None, session_log=None, log_hint="", projector=project,
    )
    assert final_cut == cut + 1 and original[cut + 1] in history
    assert tokens <= target and degradation["droppedRounds"] == 1
    assert degradation["droppedSkillBodies"] == 1
    invoked = history[-1]
    assert {e["name"]: e["has_body"] for e in invoked.skill_compaction_ranges} == {"long": False, "short": True}
    assert "### Skill: long" in invoked.content and "LONG_BODY" not in invoked.content
    assert "SHORT_BODY" * 20 in invoked.content


@pytest.mark.asyncio
async def test_summary_validates_only_when_tier_two_is_possible(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock
    from box_agent.context_input import DefaultContextEngine
    from box_agent.tools.skill_tool import GetSkillTool

    runtime, _, history = summary_history(tmp_path, ("analysis",))
    engine = DefaultContextEngine()
    engine.configure_run(skill_engine=runtime)
    engine.bind_skill_reader({"get_skill": GetSkillTool(runtime.loader)})
    validate = AsyncMock(wraps=runtime.avalidate_references)
    monkeypatch.setattr(runtime, "avalidate_references", validate)

    assert await engine.asummary_skill_names(history) == ()
    runtime.begin_turn()
    runtime.select(["slides"])
    assert await engine.asummary_skill_names(history) == ()
    validate.assert_not_called()

    runtime.select([])
    assert await engine.asummary_skill_names(history) == ("analysis",)
    validate.assert_awaited_once_with(("analysis",))


@pytest.mark.asyncio
async def test_summary_candidate_reads_stay_off_event_loop(tmp_path, monkeypatch):
    from pathlib import Path

    from box_agent.context_input import DefaultContextEngine
    from box_agent.schema import FunctionCall, ToolCall
    from box_agent.tools.skill_tool import GetSkillTool
    from tests.test_context_compaction_recovery import _Summary

    loader = SkillLoader(Path(__file__).parents[1] / "box_agent/skills", skill_settings_path=tmp_path / "settings.json")
    loader.discover_skills()
    runtime = SkillRuntime(loader, append_only_context=True)
    engine = DefaultContextEngine()
    engine.configure_run(skill_engine=runtime)
    engine.bind_skill_reader({"get_skill": GetSkillTool(loader)})
    history = [Message(role="system", content="BASE"), Message(role="user", content="task")]
    runtime.begin_turn()
    call = ToolCall(id="read-3", type="function",
                    function=FunctionCall(name="get_skill", arguments={"skill_name": "docx"}))
    history.append(Message(role="assistant", content="", tool_calls=[call]))
    read(engine.references, history, "docx")
    runtime.begin_turn()
    threads = []
    original = loader.read_skill_bytes

    def tracked(path):
        threads.append(get_ident())
        return original(path)

    monkeypatch.setattr(loader, "read_skill_bytes", tracked)
    provider = _Summary()
    result = await DefaultCompactEngine().compact_if_needed(CompactionInput(
        history=tuple(history), force=True, token_limit=42000, llm=provider,
        summary_skill_names=engine.asummary_skill_names,
    ))
    assert threads and threads.count(get_ident()) == 0
    assert result.mode == "summary"
    request, = provider.requests
    assert request[-1].content.endswith('Choose from ["docx"]')


def test_summary_candidates_for_port_without_tier1_names(tmp_path):
    from types import SimpleNamespace

    runtime, _, history = summary_history(tmp_path, ("analysis", "slides"))
    port = SimpleNamespace(read_facts=runtime.read_facts, selected_names=(), restoring_names=(),
                           turn_deliveries=runtime.turn_deliveries, legacy_system_suffix="")
    assert SkillReferenceContext(port).summary_skill_names(history) == ()
    port.resolve_reference = runtime.resolve_reference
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
    ("<active-skills>demo</active-skills>", True), ("<active_skils>demo</active_skils>", True),
    ("<active_skills><skill>demo</skill>", True), ("<active_skills>slides,</active_skills>", True),
    ("<active_skill>docx</active_skill>", True), ("<active_skill>slides", True),
    ("<active_skills>none</active_skill>", True), ("<active_skill", True),
    ("<active", True), ("<active_", True), ("<active_ski", True), ("<active-ski", True),
    ("</active_ski", True), ("</ACTIVE-SKI", True), ("```xml\n<active_ski", True),
    ("<active_skills><skill>docx</skill></active_skills>", True),
    ("<active_skills><skill>slides</skill></active_skills>\n<active_skill>none</active_skill>", True),
    ("```xml\n<active_skills><skill>slides</skill></active_skills>\n```", True),
    ("<active_skills>slides, unknown</active_skills>", False),
    ("<active_skills>unknown</active_skills>", True),
    ("~~~xml\n<active_skills>none</active_skills>\n~~~", True),
    ("```xml\n<active_skills>docx</active_skills>", True),
    ("```\n<active_skills>docx", True),
    ("~~~\n<active_skills>none</active_skills>", True),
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
    runtime.begin_turn()
    assert context.summary_skill_names(history) == ("data-analysis-workflow", "docx")
    both = context.compact_history(history, history[:2])[-1]
    switched = context.compact_history(history, history[:2], active_skills=frozenset({"docx"}))[-1]
    assert all(record.prompt in both.content for record in runtime.read_facts)
    assert [(e["name"], e["has_body"]) for e in switched.skill_compaction_ranges] == [
        ("docx", True), ("data-analysis-workflow", False),
    ]
    analysis = runtime.state.reads["data-analysis-workflow"].prompt
    assert runtime.state.reads["docx"].prompt in switched.content and analysis not in switched.content
    # Only a short reread instruction should offset the savings from dropping the current body.
    saved = estimate_text_tokens(both.content) - estimate_text_tokens(switched.content)
    assert estimate_text_tokens(analysis) - 64 <= saved <= estimate_text_tokens(analysis)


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
    first = context.prepare_request(compacted, budget_chars=50000, defer_delivery=True, can_replay=lambda _: True)
    assert len(first.materialized_messages) == 1
    first.on_committed()
    compacted.extend(first.materialized_messages)
    # No response was received. A retry sees the durable tail and must
    # confirm it, even though the preceding attachment still has a locator.
    retry = context.prepare_request(compacted, budget_chars=50000, defer_delivery=True, can_replay=lambda _: True)
    assert not retry.materialized_messages
    retry.on_committed()
    retry.on_response()
    runtime.begin_turn()
    assert not runtime.restoring_names


@pytest.mark.parametrize("policy", ["blocked", "scope", "grant", "unrelated", "host"])
def test_caller_policy_applies_to_body_retention_and_locator_replay(tmp_path, policy):
    from box_agent.context_input import DefaultContextEngine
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
    assert ("CALLER_METHOD" in str(engine.compact_history(history, history[:2]))) == allowed
    locators = context.compact_history(history, history[:2], max_skill_bodies=0)
    assert "CALLER_METHOD" not in str(locators)
    request = engine.prepare_request(locators, prepared_tools=prepare_tools([]), token_limit=42000)
    assert ("CALLER_METHOD" in str(request.messages)) == allowed


def test_local_replay_requires_reader_and_completed_validation(tmp_path):
    from box_agent.tools.skill_loader import SkillValidation
    from box_agent.tools.skill_tool import GetSkillTool

    runtime, context, history = skill_context(tmp_path)
    read(context, history, "analysis")
    reader = GetSkillTool(runtime.loader)
    assert not runtime.allows_replay(None, "analysis")
    assert runtime.allows_replay(reader, "analysis")
    runtime.select(["analysis"])
    assert runtime.allows_replay(None, "analysis")
    with runtime.reference_scope(SkillValidation({}, None, timed_out=True)):
        assert not runtime.allows_replay(reader, "analysis")
        assert not runtime.allows_replay(None, "analysis")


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
        projection = context.prepare_request(compacted, budget_chars=200000, can_replay=lambda _: True)
        assert "xlsx" not in reloaded.tier1_names
        assert reloaded.state.reads["xlsx"].prompt not in str(projection.messages).replace("\\n", "\n")
        assert not projection.materialized_messages
    reloaded.select(["xlsx"])
    projection = context.prepare_request(compacted, budget_chars=200000, can_replay=lambda _: True)
    assert any(reloaded.state.reads["xlsx"].prompt in m.content for m in projection.materialized_messages)


@pytest.mark.asyncio
@pytest.mark.parametrize("selected", ["xlsx", "data-analysis-workflow", "docx"])
async def test_reloading_renamed_skill_keeps_only_the_active_locator(tmp_path, selected):
    from pathlib import Path

    loader = SkillLoader(Path(__file__).parents[1] / "box_agent/skills", skill_settings_path=tmp_path / "settings.json")
    loader.discover_skills()
    runtime = SkillRuntime(loader, append_only_context=True)
    context = SkillReferenceContext(runtime)
    history = [Message(role="user", content="check tables")]
    for name in ("data-analysis-workflow", "xlsx"):
        runtime.begin_turn()
        read(context, history, name)
    runtime.begin_turn()
    runtime.select([selected])
    compacted = context.compact_history(history, history[:1], max_skill_bodies=0)
    restored = SkillRuntime(loader, append_only_context=True)
    await restored.arestore_records(runtime.log_records())
    restored.begin_turn()
    batch = SkillReferenceContext(restored).prepare_request(
        compacted, budget_chars=50000, defer_delivery=True,
        can_replay=lambda skill: restored.allows_replay(None, skill.name),
    )
    expected = () if selected == "docx" else (selected,)
    assert restored.restoring_names == expected
    assert tuple(read_reference(m.content)[0]["name"] for m in batch.materialized_messages) == expected
    if expected:
        batch.on_committed()
        restored.begin_turn()
        assert restored.restoring_names == expected
        batch.on_response()
        restored.begin_turn()
        assert not restored.restoring_names


@pytest.mark.parametrize("policy", ["no_reader", "available", "blocked"])
def test_explicit_locator_above_replay_watermark(tmp_path, policy):
    from box_agent.context_input import DefaultContextEngine
    from box_agent.tools.engine.preparation import prepare_tools
    from box_agent.tools.skill_tool import GetSkillTool

    runtime, context, history = skill_context(tmp_path)
    path = tmp_path / "skills/analysis/SKILL.md"
    path.write_text(path.read_text() + "方法" * 6580 + "END_OF_METHOD")
    runtime.loader.discover_skills()
    runtime.select(["analysis"])
    body = runtime.resolve_reference("analysis").prompt
    assert estimate_text_tokens(body) > 4800
    delivered = context.prepare_request(history, budget_chars=80000)
    assert any(body in m.content for m in delivered.messages)
    engine = DefaultContextEngine()
    engine.configure_run(skill_engine=runtime)
    reader = GetSkillTool(runtime.loader, blocked_skill_names={"analysis"} if policy == "blocked" else set())
    tools = prepare_tools([] if policy == "no_reader" else [reader])
    engine.bind_skill_reader(tools.targets)
    compacted = engine.compact_history(delivered.messages, history, token_limit=16000)
    locator, = compacted[-1].skill_compaction_ranges
    assert locator["name"] == "analysis" and not locator["has_body"]
    if policy != "blocked":
        assert locator["tier"] == 1
    request = engine.prepare_request(compacted, prepared_tools=tools, token_limit=16000)
    assert not request.blocked_reason
    text = "".join(m.content for m in request.messages)
    if policy == "no_reader":
        assert text.count(body) == text.count("ANALYSIS_BODY") == 1
        assert 14500 < request.total_input_tokens <= 16000
    else:
        assert "ANALYSIS_BODY" not in text


def upgraded_locator_request(tmp_path, policy, *, extra=""):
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
    runtime.restore_records(records)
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
def test_upgraded_locator_does_not_clear_required_restore(tmp_path, policy):
    _, request = upgraded_locator_request(tmp_path, policy)
    assert str(request.messages).count("UPGRADED_BODY") == 1


@pytest.mark.parametrize("locator", [False, True])
@pytest.mark.parametrize("broken_reader", [False, True])
def test_restored_skill_projection_on_reader_policy_failure(tmp_path, monkeypatch, locator, broken_reader):
    from box_agent.context_input import DefaultContextEngine
    from box_agent.tools.engine.preparation import prepare_tools
    from box_agent.tools.skill_tool import GetSkillTool

    runtime, context, history = skill_context(tmp_path)
    if locator:
        read(context, history, "analysis")
        history = context.compact_history(history, history[:2], max_skill_bodies=0)
        entry, = history[-1].skill_compaction_ranges
        assert entry["tier"] == 1 and not entry["has_body"]
    else:
        path = tmp_path / "skills/analysis/SKILL.md"
        path.write_text(path.read_text() + "x" * 110_000 + "END_OF_METHOD")
        runtime.loader.discover_skills()
        context.prepare_request(history, budget_chars=500_000)
        assert context.read("analysis").raw_output["skill_reference"]["complete"]
    runtime.restore_records(runtime.log_records())
    runtime.begin_turn()
    engine = DefaultContextEngine()
    engine.configure_run(skill_engine=runtime)

    def broken_filter(skill):
        raise RuntimeError("filter unavailable")

    if broken_reader:
        tools = prepare_tools([GetSkillTool(runtime.loader, skill_access_filter=broken_filter)])
        monkeypatch.setattr(engine.references, "_truncate_selected_reference",
                            lambda *a, **kw: pytest.fail("policy failure must not enable truncation"))
        if not locator:
            with pytest.raises(RuntimeError, match="filter unavailable"):
                engine.prepare_request(history, prepared_tools=tools, token_limit=42000)
            assert "ANALYSIS_BODY" not in str(history)
            assert not runtime.turn_deliveries
            return
    else:
        tools = prepare_tools([])
    request = engine.prepare_request(history, prepared_tools=tools, token_limit=42000)
    assert not request.blocked_reason
    text = str(request.messages)
    assert text.count("ANALYSIS_BODY") == int(not broken_reader)
    if not broken_reader:
        meta, body = next(read_reference(m.content) for m in request.messages if "ANALYSIS_BODY" in m.content)
        assert meta["complete"] == locator
        assert runtime.state.reads["analysis"].prompt.startswith(body)
        if not locator:
            assert meta["truncated"] and "END_OF_METHOD" not in text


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


def _commit_locator(log, original, compacted):
    from box_agent.kernel.context_engine import _compaction_plan

    plan, _ = _compaction_plan(original, None, len(original) - 1, compacted)
    log.append("compaction/start", {"format": 2, "turn": 1, "step": 1})
    log.commit_compaction(plan, turn=1, step=1)
    log.append("compaction/end", {"format": 2, "turn": 1, "step": 1, "mode": "summary"})


@pytest.mark.parametrize("tier,policy", [
    (3, "allowed"), (3, "blocked"), (3, "filter"), (3, "no_reader"), (2, "no_reader"),
])
def test_session_keeps_over_budget_locators_demoted(tmp_path, tier, policy):
    from contextlib import closing
    from box_agent.context_input import DefaultContextEngine
    from box_agent.session_log import SessionLog
    from box_agent.skill_context import compacted_skill_locators
    from box_agent.tools.engine.preparation import prepare_tools
    from box_agent.tools.skill_tool import GetSkillTool

    names = [f"historical-method-v1-for-v2-task-in-v3-project-{i:02}" for i in range(20)]
    for name in names:
        path = tmp_path / "skills" / name / "SKILL.md"
        path.parent.mkdir(parents=True)
        path.write_text(f"---\nname: {name}\ndescription: Previous method\n---\n"
                        f"HISTORY_BODY_{name}\n" + "method " * 290, encoding="utf-8")
    runtime, context, history = skill_context(tmp_path)
    root = tmp_path / "sessions"
    with closing(SessionLog.create(root, session_id="overflow", cwd=tmp_path)) as log:
        runtime.session_log = log
        runtime.select(names)
        original = context.prepare_request(history, budget_chars=100_000).messages
        assert len(runtime.read_facts) == len(names) and all(r.delivered_complete for r in runtime.read_facts)
        original.append(Message(role="user", content="Continue"))
        log.append_unlogged_messages(original[1:], turn=1, step=1)
        runtime.begin_turn()
        runtime.select([])
        head = Message(role="user", source="runtime", content="Summary", compaction_node="summary_head")
        compacted = context.compact_history(original, [original[0], head, original[-1]], target=8000,
                                            active_skills=frozenset() if tier == 3 else None, max_skill_bodies=0)
        attachment = compacted[-1]
        assert estimate_text_tokens(attachment.content) <= 2400
        visible = {name for name in names if name in attachment.content}
        omitted = set(names) - visible
        assert visible and len(omitted) >= 2
        orphan_context = SkillReferenceContext(SkillRuntime(runtime.loader))
        assert set(orphan_context.source_names(compacted)) == visible
        summary = orphan_context.compaction_source(compacted)[-1].content
        assert {name for name in names if name in summary} == visible
        _commit_locator(log, original, compacted)

    reader = GetSkillTool(runtime.loader, blocked_skill_names=omitted if policy == "blocked" else set(),
                          skill_access_filter=(lambda skill: skill.name not in omitted) if policy == "filter" else None)
    tools = prepare_tools([] if policy == "no_reader" else [reader])
    limit = 8000 if policy == "allowed" else 128_000
    for round_index in range(2):
        with closing(SessionLog.open(root, session_id="overflow", cwd=tmp_path)) as log:
            saved = log.replay()
            messages = [history[0], *saved.messages]
            restored = SkillRuntime(runtime.loader, session_log=log, append_only_context=True)
            restored.restore_records(saved.skills)
            restored.begin_turn()
            assert set(restored.restoring_names) == set(names)
            engine = DefaultContextEngine()
            engine.configure_run(skill_engine=restored, session_store=log)
            request = engine.prepare_request(messages, prepared_tools=tools, token_limit=limit)
            assert not request.blocked_reason
            text = "".join(m.content for m in request.messages)
            assert "Selected Skills need paged reading" not in text
            assert "HISTORY_BODY_" not in text
            assert restored._restore_pending == restored.restoring_names == ()
            locators = compacted_skill_locators(messages, include_omitted=True)
            assert set(locators) == set(names)
            assert set(compacted_skill_locators(messages)) == visible
            for name in omitted:
                entry = locators[name]
                assert entry["tier"] == (tier if round_index == 0 else 3)
                assert entry["omitted"] and not entry["has_body"] and not entry["spans"]
            if round_index == 0:
                messages.append(Message(role="user", content="Continue again"))
                log.append_unlogged_messages(messages[1:], turn=2, step=1)
                head = Message(role="user", source="runtime", content="New summary", compaction_node="summary_head")
                compacted = engine.references.compact_history(messages, [messages[0], head, messages[-1]], target=8000)
                _commit_locator(log, messages, compacted)
            elif policy in {"allowed", "no_reader"}:
                name = min(omitted)
                restored.select([name])
                body = restored.state.reads[name].prompt
                materialized, = restored.materialize_selected_messages(messages)
                assert read_reference(materialized[1])[1] == body
                selected = engine.prepare_request(messages, prepared_tools=tools, token_limit=limit)
                assert not selected.blocked_reason
                assert "".join(m.content for m in selected.messages).count(body) == 1


def test_omitted_skill_stays_out_of_status_until_reselected(tmp_path):
    runtime, context, history = skill_context(tmp_path)
    read(context, history, "analysis")
    runtime.begin_turn()
    head = Message(role="user", source="runtime", content="Summary", compaction_node="summary_head")
    compacted = context.compact_history(history, [history[0], head, history[1]], target=100, active_skills=frozenset())
    entry, = compacted[1].skill_compaction_ranges
    assert entry["tier"] == 3 and entry["omitted"]

    def request_text(messages):
        request = context.prepare_request(messages, budget_chars=50000,
                                          can_replay=lambda skill: runtime.allows_replay(None, skill.name))
        assert not request.blocked_reason
        return "".join(m.content for m in request.messages)

    text = request_text(compacted)
    assert "analysis" not in text and "Skill Root Directory" not in text and "is outside the current input" not in text
    missing = request_text(history[:2])
    assert "Previously read Skill 'analysis'" in missing and "is outside the current input" in missing
    assert f"Skill Root Directory is `{tmp_path / 'skills' / 'analysis'}`" in missing and "Use get_skill" in missing
    runtime.select(["analysis"])
    assert request_text(compacted).count(runtime.state.reads["analysis"].prompt) == 1


async def _local_fallback(messages, log, provider_error):
    from box_agent.kernel.context_engine import recover_compaction
    from tests.test_context_compaction_recovery import _Summary, _fallback

    if not provider_error:
        return await _fallback(messages, log=log)
    inputs = CompactionInput(history=tuple(messages), token_limit=42000, force=True,
                             llm=_Summary([RuntimeError("unavailable")]), session_log=log)
    failed = await DefaultCompactEngine().compact_if_needed(inputs)
    assert failed.mode == "error"
    return await recover_compaction(inputs, failed)


@pytest.mark.asyncio
@pytest.mark.parametrize("provider_error", [False, True])
@pytest.mark.parametrize("source", ["summary_locator", "summary_body", "get_skill", "runtime"])
@pytest.mark.parametrize("policy", ["blocked", "filter", "exception"])
async def test_fallback_rechecks_restore_policy_before_and_after_reopen(tmp_path, provider_error, source, policy):
    from contextlib import closing
    from box_agent.context_input import DefaultContextEngine
    from box_agent.schema import FunctionCall, ToolCall
    from box_agent.session_log import SessionLog
    from box_agent.tools.engine.preparation import prepare_tools
    from box_agent.tools.skill_tool import GetSkillTool

    def access(skill):
        if policy == "exception":
            raise RuntimeError("filter unavailable")
        return policy != "filter"

    runtime, context, history = skill_context(tmp_path)
    denied = prepare_tools([GetSkillTool(runtime.loader, skill_access_filter=access,
                                         blocked_skill_names={"analysis"} if policy == "blocked" else set())])
    allowed = prepare_tools([GetSkillTool(runtime.loader)])

    def check_restore(engine, current, messages):
        assert "ANALYSIS_BODY" not in str(messages)
        for tools, copies in ((denied, 0), (allowed, 1)):
            engine.bind_skill_reader(tools.targets)
            request = engine.prepare_request(messages, prepared_tools=tools, token_limit=42000)
            assert not request.blocked_reason
            text = "".join(m.content for m in request.messages)
            assert text.count(body) == text.count("ANALYSIS_BODY") == copies
            request.on_committed()
            assert current._restore_pending == ("analysis",)
            request.on_response()
            assert current._restore_pending == (() if copies else ("analysis",))
            current.begin_turn()

    root = tmp_path / "sessions"
    with closing(SessionLog.create(root, session_id="policy", cwd=tmp_path)) as log:
        runtime.session_log = log
        if source == "get_skill":
            call = ToolCall(id="read-3", type="function",
                            function=FunctionCall(name="get_skill", arguments={"skill_name": "analysis"}))
            history.append(Message(role="assistant", content="", tool_calls=[call]))
            read(context, history, "analysis")
        else:
            runtime.select(["analysis"])
            history = context.prepare_request(history, budget_chars=50000).messages
        body = runtime.state.reads["analysis"].prompt
        history.append(Message(role="user", content="Continue"))
        log.append_unlogged_messages(history[1:], turn=1, step=1)
        runtime.restore_records(log.replay().skills)
        runtime.begin_turn()
        engine = DefaultContextEngine()
        engine.configure_run(skill_engine=runtime, session_store=log)
        if source.startswith("summary"):
            with_body = source == "summary_body"
            engine.bind_skill_reader((allowed if with_body else denied).targets)
            summary = await DefaultCompactEngine().compact_if_needed(CompactionInput(
                history=tuple(history), token_limit=42000, force=True, llm=_SummaryProvider(), session_log=log,
                compacted_history_projector=lambda messages: engine.compact_history(history, messages, token_limit=42000),
            ))
            assert summary.mode == "summary"
            entry, = [e for m in summary.messages for e in m.skill_compaction_ranges or ()]
            assert entry["tier"] == 1 and entry["has_body"] is with_body
            log.commit_compaction(summary.plan, turn=1, step=1)
        engine.bind_skill_reader(denied.targets)
        messages = [history[0], *log.replay().messages, Message(role="user", content="Continue again")]
        log.append_unlogged_messages(messages[1:], turn=2, step=1)
        fallback = await _local_fallback(messages, log, provider_error)
        assert fallback.mode == "fallback" and fallback.summary_calls > 0
        log.commit_compaction(fallback.plan, turn=2, step=1)
        check_restore(engine, runtime, list(fallback.messages))

    with closing(SessionLog.open(root, session_id="policy", cwd=tmp_path)) as log:
        saved = log.replay()
        restored = SkillRuntime(runtime.loader, session_log=log, append_only_context=True)
        restored.restore_records(saved.skills)
        restored.begin_turn()
        engine = DefaultContextEngine()
        engine.configure_run(skill_engine=restored, session_store=log)
        check_restore(engine, restored, [history[0], *saved.messages])


@pytest.mark.asyncio
@pytest.mark.parametrize("provider_error", [False, True])
@pytest.mark.parametrize("policy", ["blocked", "scope", "filter", "exception"])
@pytest.mark.parametrize("control_tier", [2, 3])
@pytest.mark.parametrize("with_reader", [False, True])
async def test_fallback_rechecks_tier2_body_after_reopen(tmp_path, provider_error, policy, control_tier, with_reader):
    from contextlib import closing
    from box_agent.context_input import DefaultContextEngine
    from box_agent.session_log import SessionLog
    from box_agent.tools.engine.preparation import prepare_tools
    from box_agent.tools.skill_tool import GetSkillTool

    runtime, context, history = skill_context(tmp_path)
    root = tmp_path / "sessions"
    with closing(SessionLog.create(root, session_id="tier2", cwd=tmp_path)) as log:
        runtime.session_log = log
        runtime.select(["slides", "analysis"])
        original = context.prepare_request(history, budget_chars=50000).messages
        body = runtime.state.reads["analysis"].prompt
        original.append(Message(role="user", content="Continue"))
        log.append_unlogged_messages(original[1:], turn=1, step=1)
        runtime.begin_turn()
        runtime.select([])
        summary = await DefaultCompactEngine().compact_if_needed(CompactionInput(
            history=tuple(original), token_limit=42000, force=True, llm=_SummaryProvider(), session_log=log,
            compacted_history_projector=lambda messages: context.compact_history(
                original, messages, max_skill_bodies=1,
                active_skills=frozenset({"analysis"}) if control_tier == 3 else None,
            ),
        ))
        assert summary.mode == "summary"
        attachment, = [m for m in summary.messages if m.name == "invoked_skills"]
        entries = {e["name"]: e for e in attachment.skill_compaction_ranges}
        assert entries["analysis"]["tier"] == 2 and entries["analysis"]["has_body"]
        assert entries["slides"]["tier"] == control_tier and not entries["slides"]["has_body"]
        for name, entry in entries.items():
            record = runtime.state.reads[name]
            assert all(entry[key] == getattr(record, key) for key in ("revision", "source", "path", "order"))
        assert "ANALYSIS_BODY" in attachment.content and "SLIDES_BODY" not in attachment.content
        log.commit_compaction(summary.plan, turn=1, step=1)
        messages = [history[0], *log.replay().messages, Message(role="user", content="Continue again")]
        log.append_unlogged_messages(messages[1:], turn=2, step=1)
        fallback = await _local_fallback(messages, log, provider_error)
        assert fallback.mode == "fallback" and fallback.summary_calls > 0
        log.commit_compaction(fallback.plan, turn=2, step=1)

    def access(skill):
        if policy == "exception":
            raise RuntimeError("filter unavailable")
        return policy != "filter"

    with closing(SessionLog.open(root, session_id="tier2", cwd=tmp_path)) as log:
        saved = log.replay()
        restored = SkillRuntime(runtime.loader, session_log=log, append_only_context=True)
        restored.restore_records(saved.skills)
        restored.begin_turn()
        assert set(restored.restoring_names) == {"analysis", "slides"}
        engine = DefaultContextEngine()
        engine.configure_run(skill_engine=restored, session_store=log)
        denied = GetSkillTool(runtime.loader, blocked_skill_names={"analysis"} if policy == "blocked" else set(),
                              allowed_skill_names=frozenset({"slides"}) if policy == "scope" else None,
                              skill_access_filter=access)
        readers = [GetSkillTool(runtime.loader)] if with_reader else []
        for copies, tools in ((0, prepare_tools([denied])), (1, prepare_tools(readers))):
            engine.bind_skill_reader(tools.targets)
            request = engine.prepare_request([history[0], *saved.messages], prepared_tools=tools, token_limit=42000)
            assert not request.blocked_reason
            text = "".join(m.content for m in request.messages)
            assert text.count(body) == text.count("ANALYSIS_BODY") == copies
            assert "SLIDES_BODY" not in text
            request.on_committed()
            assert restored._restore_pending == restored.restoring_names == ("analysis",)
            request.on_response()
            restored.begin_turn()
            assert restored._restore_pending == restored.restoring_names == (() if copies else ("analysis",))

        head = saved.messages[0]
        assert head.compaction_node == "fallback_head"
        assert {e["name"]: e for e in head.skill_compaction_ranges} == {
            name: {**entry, "tier": 1 if name == "analysis" else control_tier,
                   "has_body": False, "omitted": True, "spans": []}
            for name, entry in entries.items()
        }


@pytest.mark.asyncio
@pytest.mark.parametrize("omitted", [False, True])
@pytest.mark.parametrize("provider_error", [False, True])
async def test_session_keeps_demoted_skills_after_repeated_fallback(tmp_path, omitted, provider_error):
    from contextlib import closing
    from box_agent.context_input import DefaultContextEngine
    from box_agent.session_log import SessionLog
    from box_agent.tools.engine.preparation import prepare_tools

    runtime, context, history = skill_context(tmp_path)
    root = tmp_path / "sessions"
    with closing(SessionLog.create(root, session_id="fallback", cwd=tmp_path)) as log:
        runtime.session_log = log
        runtime.select(["analysis", "slides"])
        original = context.prepare_request(history, budget_chars=50000).messages
        original.append(Message(role="user", content="Continue with slides"))
        log.append_unlogged_messages(original[1:], turn=1, step=1)
        runtime.begin_turn()
        runtime.select(["slides"])
        summary = await DefaultCompactEngine().compact_if_needed(CompactionInput(
            history=tuple(original), token_limit=42000, force=True, llm=_SummaryProvider(), session_log=log,
            compacted_history_projector=lambda messages: context.compact_history(
                original, messages, target=100 if omitted else 42000,
            ),
        ))
        assert summary.mode == "summary"
        source, = [m for m in summary.messages if m.skill_compaction_ranges]
        if omitted:
            assert source.compaction_node == "summary_head"
        else:
            assert source.name == "invoked_skills"
        entries = {e["name"]: e for e in source.skill_compaction_ranges}
        assert entries["analysis"]["tier"] == 3 and not entries["analysis"]["has_body"]
        assert entries["analysis"].get("omitted", False) is omitted
        assert entries["slides"]["tier"] == 1 and entries["slides"]["has_body"] is not omitted
        log.commit_compaction(summary.plan, turn=1, step=1)

    for turn in (2, 3):
        with closing(SessionLog.open(root, session_id="fallback", cwd=tmp_path)) as log:
            messages = [history[0], *log.replay().messages, Message(role="user", content="Continue")]
            log.append_unlogged_messages(messages[1:], turn=turn, step=1)
            fallback = await _local_fallback(messages, log, provider_error)
            assert fallback.mode == "fallback" and fallback.summary_calls > 0
            log.commit_compaction(fallback.plan, turn=turn, step=1)

        with closing(SessionLog.open(root, session_id="fallback", cwd=tmp_path)) as log:
            saved = log.replay()
            messages = [history[0], *saved.messages]
            restored = SkillRuntime(runtime.loader, session_log=log, append_only_context=True)
            restored.restore_records(saved.skills)
            restored.begin_turn()
            assert set(restored.restoring_names) == {"analysis", "slides"}
            engine = DefaultContextEngine()
            engine.configure_run(skill_engine=restored, session_store=log)
            tools = prepare_tools([])
            request = engine.prepare_request(messages, prepared_tools=tools, token_limit=42000)
            assert not request.blocked_reason
            assert restored._restore_pending == restored.restoring_names == ("slides",)
            text = "".join(m.content for m in request.messages)
            assert "ANALYSIS_BODY" not in text and text.count("SLIDES_BODY") == 1
            head = saved.messages[0]
            assert head.compaction_node == "fallback_head"
            assert {e["name"]: e for e in head.skill_compaction_ranges} == {
                name: {**entry, "has_body": False, "omitted": True, "spans": []} for name, entry in entries.items()
            }
            if turn == 3:
                restored.select(["analysis"])
                selected = engine.prepare_request(messages, prepared_tools=tools, token_limit=42000)
                assert not selected.blocked_reason
                assert "".join(m.content for m in selected.messages).count("ANALYSIS_BODY") == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("append_only", [False, True])
@pytest.mark.parametrize("omitted", [False, True])
async def test_reselected_skill_survives_fallback_and_reopen(tmp_path, append_only, omitted):
    from contextlib import closing
    from box_agent.context_input import DefaultContextEngine
    from box_agent.schema import FunctionCall, ToolCall
    from box_agent.session_log import SessionLog
    from box_agent.tools.engine.preparation import prepare_tools
    from box_agent.tools.skill_tool import GetSkillTool
    from tests.test_context_compaction_recovery import _fallback

    def text(messages):
        return "".join(m.content if isinstance(m.content, str) else "".join(b["text"] for b in m.content)
                       for m in messages)

    runtime, context, history = skill_context(tmp_path)
    runtime.append_only_context = append_only
    tools = prepare_tools([])
    root = tmp_path / "sessions"
    with closing(SessionLog.create(root, session_id="reselect", cwd=tmp_path)) as log:
        runtime.session_log = log
        for name in ("analysis", "slides"):
            call = ToolCall(id=f"read-{len(history) + 1}", type="function",
                            function=FunctionCall(name="get_skill", arguments={"skill_name": name}))
            history.append(Message(role="assistant", content="", tool_calls=[call]))
            read(context, history, name)
        body = runtime.state.reads["analysis"].prompt
        orders = {r.name: r.order for r in runtime.read_facts}
        history.append(Message(role="user", content="Continue"))
        log.append_unlogged_messages(history[1:], turn=1, step=1)
        runtime.begin_turn()
        summary = await DefaultCompactEngine().compact_if_needed(CompactionInput(
            history=tuple(history), token_limit=42000, force=True, llm=_SummaryProvider(), session_log=log,
            compacted_history_projector=lambda messages: context.compact_history(
                history, messages, target=100 if omitted else 42000, active_skills=frozenset(),
            ),
        ))
        assert summary.mode == "summary"
        entries = {e["name"]: e for m in summary.messages for e in m.skill_compaction_ranges or ()}
        assert set(entries) == {"analysis", "slides"}
        assert all(e["tier"] == 3 and not e["has_body"] and e.get("omitted", False) is omitted
                   for e in entries.values())
        log.commit_compaction(summary.plan, turn=1, step=1)

        messages = [history[0], *log.replay().messages, Message(role="user", content="Use analysis again")]
        runtime.select(["analysis"])
        if not append_only:
            materialized = [Message(role="user", source="runtime", content=content)
                            for _, content in runtime.materialize_selected_messages(messages)]
            assert bool(materialized) is omitted
            messages.extend(materialized)
            runtime.defer_materialized_acknowledgement(materialized)
        engine = DefaultContextEngine()
        engine.configure_run(skill_engine=runtime, session_store=log)
        selected = engine.prepare_request(messages, prepared_tools=tools, token_limit=42000)
        assert not selected.blocked_reason and text(selected.messages).count(body) == 1
        messages.extend(selected.materialized_skill_messages)
        log.append_unlogged_messages(messages[1:], turn=2, step=1)
        selected.on_committed()
        selected.on_response()
        messages.append(Message(role="user", content="Continue again"))
        log.append_unlogged_messages(messages[1:], turn=3, step=1)
        fallback = await _fallback(messages, log=log)
        assert fallback.mode == "fallback" and fallback.summary_calls > 0
        log.commit_compaction(fallback.plan, turn=3, step=1)

    with closing(SessionLog.open(root, session_id="reselect", cwd=tmp_path)) as log:
        saved = log.replay()
        assert "ANALYSIS_BODY" not in text(saved.messages) and "SLIDES_BODY" not in text(saved.messages)
        restored = SkillRuntime(runtime.loader, session_log=log, append_only_context=append_only)
        restored.restore_records(saved.skills)
        restored.begin_turn()
        engine = DefaultContextEngine()
        engine.configure_run(skill_engine=restored, session_store=log)
        messages = [history[0], *saved.messages]
        denied = prepare_tools([GetSkillTool(runtime.loader, blocked_skill_names={"analysis"})])
        engine.bind_skill_reader(denied.targets)
        blocked = engine.prepare_request(messages, prepared_tools=denied, token_limit=42000)
        assert not blocked.blocked_reason and "ANALYSIS_BODY" not in text(blocked.messages)
        blocked.on_committed()
        blocked.on_response()
        assert restored._restore_pending == ("analysis",)
        engine.bind_skill_reader(tools.targets)
        request = engine.prepare_request(messages, prepared_tools=tools, token_limit=42000)
        assert not request.blocked_reason
        assert restored._restore_pending == restored.restoring_names == ("analysis",)
        assert text(request.messages).count(body) == 1 and "SLIDES_BODY" not in text(request.messages)
        request.on_committed()
        assert restored._restore_pending == ("analysis",)
        request.on_response()
        restored.begin_turn()
        assert restored._restore_pending == restored.restoring_names == ()
        assert {name: e["order"] for name, e in entries.items()} == orders
        records = {r["name"]: r for r in saved.skills}
        assert records["slides"]["loadOrder"] == orders["slides"]
        assert records["analysis"]["loadOrder"] == max(orders.values()) + 1
        assert records["analysis"]["reason"] == "explicit"
        # Only request projections without a durable reference need the order check on reopen.
        carried = {e["name"]: e["tier"] for e in saved.messages[0].skill_compaction_ranges}
        assert carried == {"slides": 3, "analysis": 1 if append_only or omitted else 3}


@pytest.mark.parametrize("order,demoted", [("legacy", True), (True, False), (1.0, False), (None, False),
                                          (0, False), (1, True), (2, True)])
def test_demotion_requires_an_applicable_delivery_order(tmp_path, order, demoted):
    runtime, context, history = skill_context(tmp_path)
    read(context, history, "analysis")
    runtime.begin_turn()
    compacted = context.compact_history(history, history[:2], active_skills=frozenset())
    entry, = compacted[-1].skill_compaction_ranges
    assert entry["tier"] == 3 and entry.pop("order") == 1
    if order != "legacy":
        entry["order"] = order
    runtime.restore_records(runtime.log_records())
    runtime.begin_turn()
    runtime.reconcile_restored_history(compacted)
    assert runtime._restore_pending == runtime.restoring_names == (() if demoted else ("analysis",))


@pytest.mark.parametrize("retained", [False, True])
def test_fallback_supersedes_only_prior_demotions_for_trusted_deliveries(retained):
    from box_agent.kernel.context_engine import _carry_skill_demotions
    from box_agent.skill_context import render_reference

    def reference(name, **extra):
        return render_reference({"name": name, "revision": "v1", "kind": "runtime_skill_instructions", **extra}, "body")

    names = ("get_skill", "skill_view", "runtime", "user", "diagnostic", "no_id", "invalid", "bad_revision", "before")
    entries = tuple({"name": name, "tier": 3, "has_body": False} for name in names)
    system = Message(role="system", content="BASE")
    history = [
        system,
        Message(role="user", source="runtime", content=reference("before")),
        Message(role="user", source="runtime", content="Summary", compaction_node="summary_head",
                skill_compaction_ranges=entries),
        Message(role="tool", name="get_skill", tool_call_id="a", content=reference("get_skill")),
        Message(role="tool", name="skill_view", tool_call_id="b", content=reference("skill_view")),
        Message(role="user", source="runtime", content=reference("runtime")),
        Message(role="user", content=reference("user")),
        Message(role="user", source="runtime", content=reference("diagnostic", kind="runtime_skill_diagnostic")),
        Message(role="tool", name="get_skill", content=reference("no_id")),
        Message(role="user", source="runtime", content=reference("invalid").replace("{", "{!")),
        Message(role="user", source="runtime", content=reference("bad_revision", revision=1)),
    ]
    result = [system, Message(role="user", source="runtime", content="Fallback", compaction_node="fallback_head")]
    _carry_skill_demotions(history, 3 if retained else len(history), result)
    carried = {e["name"]: e for e in result[1].skill_compaction_ranges}
    assert set(carried) == set(names[3:] if retained else names)
    assert all(carried[name]["tier"] == 3 for name in names[3:])
    if not retained:
        for name in names[:3]:
            assert carried[name] == {"name": name, "revision": "v1", "source": "", "path": "",
                                     "tier": 1, "has_body": False, "omitted": True, "spans": ()}


@pytest.mark.asyncio
async def test_fallback_only_carries_latest_runtime_demotions_without_model_text():
    from tests.test_context_compaction_recovery import _fallback

    old = {"name": "analysis", "tier": 3, "has_body": False}
    latest = {**old, "tier": 2, "revision": "current"}
    history = [
        Message(role="system", content="BASE"),
        Message(role="user", source="runtime", content="Summary", compaction_node="summary_head",
                skill_compaction_ranges=({**old, "omitted": True}, {**old, "name": "active", "omitted": True})),
        Message(role="user", name="invoked_skills", content="User",
                skill_compaction_ranges=({**old, "name": "user"},)),
        Message(role="user", source="runtime", content="Other",
                skill_compaction_ranges=({**old, "name": "other"},)),
        Message(role="user", source="runtime", name="invoked_skills", content="Skills", compaction_node="appended",
                skill_compaction_ranges=(latest, {**old, "name": "active", "tier": 1},
                                         {**old, "name": "body", "has_body": True, "tier": 2},
                                         {"name": "legacy_body", "spans": [(0, 1)]},
                                         {"name": "legacy_locator", "spans": []},
                                         {**old, "name": "invalid", "tier": 2.0})),
        Message(role="user", content="Continue"),
    ]
    result = await _fallback(history)
    baseline = await _fallback([m.model_copy(update={"skill_compaction_ranges": None}) for m in history])
    assert result.mode == baseline.mode == "fallback"
    assert result.plan.head.skill_compaction_ranges == (
        {**latest, "omitted": True, "spans": ()},
        {**old, "name": "active", "tier": 1, "omitted": True, "spans": ()},
        {**old, "name": "body", "tier": 1, "omitted": True, "spans": ()},
        {**old, "name": "legacy_body", "tier": 1, "omitted": True, "spans": ()},
        {**old, "name": "legacy_locator", "tier": None, "omitted": True, "spans": ()},
        {**old, "name": "invalid", "tier": 2.0, "omitted": True, "spans": ()},
    )
    assert [m.model_content() for m in result.messages] == [m.model_content() for m in baseline.messages]
    assert result.estimated_after == baseline.estimated_after


@pytest.mark.parametrize("legacy", [False, True])
def test_session_keeps_required_restore_when_every_locator_is_omitted(tmp_path, legacy):
    from contextlib import closing
    from box_agent.session_log import SessionLog
    from box_agent.skill_context import compacted_skill_locators

    runtime, context, history = skill_context(tmp_path)
    root = tmp_path / "sessions"
    with closing(SessionLog.create(root, session_id="omitted", cwd=tmp_path)) as log:
        runtime.session_log = log
        runtime.select(["analysis", "slides"])
        original = context.prepare_request(history, budget_chars=50000).messages
        original.append(Message(role="user", content="Continue"))
        log.append_unlogged_messages(original[1:], turn=1, step=1)
        runtime.begin_turn()
        runtime.select([] if legacy else ["analysis"])
        head = Message(role="user", source="runtime", content="Summary", compaction_node="summary_head")
        base = [original[0], head, original[-1]]
        compacted = context.compact_history(original, base, target=100, active_skills=frozenset())
        assert [m.content for m in compacted] == [m.content for m in base]
        assert not compacted_skill_locators(compacted)
        locators = compacted_skill_locators(compacted, include_omitted=True)
        assert locators["slides"]["tier"] == 3
        if legacy:
            del locators["analysis"]["tier"]
        else:
            assert locators["analysis"]["tier"] == 1
        _commit_locator(log, original, compacted)

    with closing(SessionLog.open(root, session_id="omitted", cwd=tmp_path)) as log:
        saved = log.replay()
        restored = SkillRuntime(runtime.loader, session_log=log, append_only_context=True)
        restored.restore_records(saved.skills)
        restored.begin_turn()
        request = SkillReferenceContext(restored).prepare_request(
            [history[0], *saved.messages], budget_chars=50000, can_page=lambda _: True, defer_delivery=True,
            can_replay=lambda skill: restored.allows_replay(None, skill.name),
        )
        assert restored._restore_pending == restored.restoring_names == ("analysis",)
        text = "".join(m.content for m in request.messages)
        assert restored.state.reads["analysis"].prompt in text and "SLIDES_BODY" not in text


@pytest.mark.parametrize("omitted", [False, True])
@pytest.mark.parametrize("policy", ["blocked", "scope", "filter", "exception"])
@pytest.mark.parametrize("with_reader", [False, True])
def test_restored_skill_rechecks_policy_even_when_locator_is_omitted(tmp_path, omitted, policy, with_reader):
    from box_agent.context_input import DefaultContextEngine
    from box_agent.tools.engine.preparation import prepare_tools
    from box_agent.tools.skill_tool import GetSkillTool

    runtime, context, history = skill_context(tmp_path)
    read(context, history, "analysis")
    body = runtime.state.reads["analysis"].prompt
    head = Message(role="user", source="runtime", content="Summary", compaction_node="summary_head")
    compacted = context.compact_history(
        history, [history[0], head, history[1]], max_skill_bodies=0, target=100 if omitted else 42000,
    )
    entry, = [e for m in compacted for e in m.skill_compaction_ranges or ()]
    assert entry["tier"] == 1 and not entry["has_body"]
    assert entry.get("omitted", False) is omitted
    assert any("### Skill: analysis" in m.content for m in compacted) is not omitted
    runtime.restore_records(runtime.log_records())
    runtime.begin_turn()
    engine = DefaultContextEngine()
    engine.configure_run(skill_engine=runtime)

    def access(skill):
        if policy == "exception":
            raise RuntimeError("filter unavailable")
        return policy != "filter"

    denied = GetSkillTool(runtime.loader, blocked_skill_names={"analysis"} if policy == "blocked" else set(),
                          allowed_skill_names=frozenset({"slides"}) if policy == "scope" else None,
                          skill_access_filter=access)
    readers = [GetSkillTool(runtime.loader)] if with_reader else []
    for allowed, tools in ((False, prepare_tools([denied])), (True, prepare_tools(readers))):
        engine.bind_skill_reader(tools.targets)
        request = engine.prepare_request(compacted, prepared_tools=tools, token_limit=42000)
        assert not request.blocked_reason
        text = "".join(m.content for m in request.messages)
        assert text.count(body) == text.count("ANALYSIS_BODY") == int(allowed)
        request.on_committed()
        assert runtime._restore_pending == runtime.restoring_names == ("analysis",)
        request.on_response()
        runtime.begin_turn()
        assert runtime._restore_pending == runtime.restoring_names == (() if allowed else ("analysis",))


@pytest.mark.parametrize("failure", ["exception", "denied"])
@pytest.mark.parametrize("reopen", ["reader", "no_reader", "still_blocked"])
def test_session_retries_restore_after_compaction_policy_failure(tmp_path, failure, reopen):
    from contextlib import closing
    from box_agent.context_input import DefaultContextEngine
    from box_agent.session_log import SessionLog
    from box_agent.tools.engine.preparation import prepare_tools
    from box_agent.tools.skill_tool import GetSkillTool

    def unavailable(skill):
        if failure == "exception":
            raise RuntimeError("filter unavailable")
        return False

    runtime, context, history = skill_context(tmp_path)
    root = tmp_path / "sessions"
    denied = GetSkillTool(runtime.loader, skill_access_filter=unavailable)
    with closing(SessionLog.create(root, session_id="retry", cwd=tmp_path)) as log:
        runtime.session_log = log
        runtime.select(["analysis"])
        original = context.prepare_request(history, budget_chars=50000).messages
        body = runtime.state.reads["analysis"].prompt
        original.append(Message(role="user", content="Continue"))
        log.append_unlogged_messages(original[1:], turn=1, step=1)
        runtime.restore_records(log.replay().skills)
        runtime.begin_turn()
        assert runtime._restore_pending == runtime.restoring_names == ("analysis",)
        engine = DefaultContextEngine()
        engine.configure_run(skill_engine=runtime, session_store=log)
        engine.bind_skill_reader({denied.name: denied})
        head = Message(role="user", source="runtime", content="Summary", compaction_node="summary_head")
        compacted = engine.compact_history(original, [original[0], head, original[-1]], token_limit=42000)
        assert "ANALYSIS_BODY" not in str(compacted)
        _commit_locator(log, original, compacted)

    with closing(SessionLog.open(root, session_id="retry", cwd=tmp_path)) as log:
        saved = log.replay()
        entry, = [e for m in saved.messages for e in m.skill_compaction_ranges or ()]
        assert entry["tier"] == 1 and entry["has_body"] is False
        assert "ANALYSIS_BODY" not in str(saved.messages)
        restored = SkillRuntime(runtime.loader, session_log=log, append_only_context=True)
        restored.restore_records(saved.skills)
        restored.begin_turn()
        engine = DefaultContextEngine()
        engine.configure_run(skill_engine=restored, session_store=log)
        reader = denied if reopen == "still_blocked" else GetSkillTool(runtime.loader)
        tools = prepare_tools([] if reopen == "no_reader" else [reader])
        request = engine.prepare_request([history[0], *saved.messages], prepared_tools=tools, token_limit=42000)
        assert not request.blocked_reason
        text = "".join(m.content for m in request.messages)
        assert text.count(body) == text.count("ANALYSIS_BODY") == int(reopen != "still_blocked")
        assert restored._restore_pending == restored.restoring_names == ("analysis",)
        request.on_committed()
        assert restored._restore_pending == restored.restoring_names == ("analysis",)
        request.on_response()
        expected = ("analysis",) if reopen == "still_blocked" else ()
        assert restored._restore_pending == expected
        restored.begin_turn()
        assert restored.restoring_names == expected


@pytest.mark.parametrize("partial", [False, True])
@pytest.mark.parametrize("tier,append_only,blocked", [
    (1, False, False), (1, True, False), (1, True, True),
    (2, True, False), (3, True, False), (True, True, False), (2.0, True, False),
    (4, True, False), (None, True, False), ("missing", True, False),
])
def test_session_reopens_committed_locator_before_response(tmp_path, tier, append_only, blocked, partial):
    from contextlib import closing
    from box_agent.context_input import DefaultContextEngine
    from box_agent.session_log import SessionLog
    from box_agent.tools.engine.preparation import prepare_tools
    from box_agent.tools.skill_tool import GetSkillTool

    runtime, context, history = skill_context(tmp_path)
    root = tmp_path / "sessions"
    with closing(SessionLog.create(root, session_id="locator", cwd=tmp_path)) as log:
        runtime.session_log = log
        if partial:
            from box_agent.schema import FunctionCall, ToolCall

            context.prepare_request(history, budget_chars=50000)
            first = context.read("analysis", limit=1)
            assert first.success and "ANALYSIS_BODY" not in first.model_context
            assert not runtime.state.reads["analysis"].delivered_complete
            call = ToolCall(id="page", type="function",
                            function=FunctionCall(name="get_skill", arguments={"skill_name": "analysis", "limit": 1}))
            original = [*history, Message(role="assistant", content="", tool_calls=[call]),
                        Message(role="tool", name="get_skill", tool_call_id=call.id, content=first.model_context)]
        else:
            runtime.select(["analysis"])
            original = context.prepare_request(history, budget_chars=50000).messages
        body = runtime.state.reads["analysis"].prompt
        runtime.begin_turn()
        known_tier = type(tier) is int and tier in (1, 2, 3)
        if known_tier and tier in (2, 3):
            runtime.select([] if tier == 2 else ["slides"])
        else:
            runtime.select(["analysis"])
        original.append(Message(role="user", content="Continue"))
        log.append_unlogged_messages(original[1:], turn=1, step=1)
        head = Message(role="user", source="runtime", content="Summary", compaction_node="summary_head")
        compacted = context.compact_history(original, [original[0], head, original[-1]], max_skill_bodies=0)
        entry, = compacted[-1].skill_compaction_ranges
        assert not entry["has_body"]
        if tier == "missing":
            del entry["tier"]
        elif not known_tier:
            entry["tier"] = tier
        else:
            assert entry["tier"] == tier
        _commit_locator(log, original, compacted)

    with closing(SessionLog.open(root, session_id="locator", cwd=tmp_path)) as log:
        saved = log.replay()
        restored = SkillRuntime(runtime.loader, session_log=log, append_only_context=append_only)
        restored.restore_records(saved.skills)
        restored.begin_turn()
        engine = DefaultContextEngine()
        engine.configure_run(skill_engine=restored, session_store=log)
        if blocked:
            engine.bind_skill_reader({"get_skill": GetSkillTool(runtime.loader, blocked_skill_names={"analysis"})})
        request = engine.prepare_request([history[0], *saved.messages], prepared_tools=prepare_tools([]),
                                         token_limit=42000)
        assert not request.blocked_reason
        expect_restore = not (known_tier and tier in (2, 3))
        pending = ("analysis",) if expect_restore else ()
        assert restored._restore_pending == restored.restoring_names == pending
        text = "".join(m.content if isinstance(m.content, str) else "".join(b["text"] for b in m.content)
                       for m in request.messages)
        assert text.count(body) == text.count("ANALYSIS_BODY") == int(bool(pending) and not blocked)
        if request.on_committed:
            request.on_committed()
        assert restored._restore_pending == pending
        request.on_response()
        restored.begin_turn()
        assert restored._restore_pending == restored.restoring_names == (pending if blocked else ())
        if partial and not expect_restore:
            assert not restored.state.reads["analysis"].delivered_complete
            locator, = [entry for m in request.messages for entry in m.skill_compaction_ranges or ()]
            assert locator["tier"] == tier and not locator["has_body"]
            restored.select(["analysis"])
            selected = engine.prepare_request([history[0], *saved.messages], prepared_tools=prepare_tools([]),
                                              token_limit=42000)
            assert not selected.blocked_reason
            assert any(body in m.content for m in selected.messages)


@pytest.mark.parametrize("partial", [False, True])
@pytest.mark.parametrize("difference", ["revision", "source", "path"])
def test_reloading_does_not_demote_mismatched_locators(tmp_path, difference, partial):
    runtime, context, history = skill_context(tmp_path)
    read(context, history, "analysis", limit=1 if partial else None)
    compacted = context.compact_history(history, history[:2], max_skill_bodies=0)
    entry, = compacted[-1].skill_compaction_ranges
    entry["tier"] = 3
    current = entry[difference]
    entry[difference] = "previous"
    records = runtime.log_records()
    runtime.restore_records(records)
    runtime.begin_turn()
    runtime.reconcile_restored_history(compacted)
    assert runtime._restore_pending == runtime.restoring_names == ("analysis",)
    # Only a new restore may reconsider the locator, even across turns.
    entry[difference] = current
    runtime.begin_turn()
    runtime.reconcile_restored_history(compacted)
    assert runtime._restore_pending == runtime.restoring_names == ("analysis",)
    runtime.restore_records(records)
    runtime.begin_turn()
    runtime.reconcile_restored_history([])
    runtime.reconcile_restored_history(compacted)
    assert runtime._restore_pending == runtime.restoring_names == ()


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


@pytest.mark.parametrize("fails", [False, True])
def test_caller_replay_filter_receives_skill_and_isolates_failure(tmp_path, fails):
    from box_agent.tools.skill_loader import Skill
    from box_agent.tools.skill_tool import GetSkillTool

    runtime, context, history = skill_context(tmp_path)
    runtime.register_reference("custom", "CALLER_METHOD")
    seen = []

    def access(skill):
        seen.append(skill)
        if fails:
            raise RuntimeError("private filter detail")
        return skill.owner_id is None

    reader = GetSkillTool(runtime.loader, skill_access_filter=access)
    assert runtime.allows_replay(reader, "custom") == (not fails)
    caller, = seen
    assert isinstance(caller, Skill) and caller.source == "caller"
    assert caller.skill_path is None and not caller.disabled and caller.required_skills is None


@pytest.mark.asyncio
@pytest.mark.parametrize("suffix", [
    "<summary>Another block</summary>", "Here is some extra prose",
    "<activ", "<active_ski\nMore prose", "<active_ski extra", "<active_ski>prose",
    "<active_ski\n<summary>Another block</summary>", "```xml\n<active_ski\n```\nMore prose",
    "<active_skills/>\nextra prose", "<active_skills>demo</active_skills >\nextra prose",
    "<active-skills>docx</active-skills>\nMore prose",
    "<active_skills><skill>docx</skill>\n<summary>Another block</summary>",
    "Here is some extra prose about active_skills", "<active_skill>none</active_skill>\nMore prose",
    "<active_skills><skill>docx</skill></active_skills>\nMore prose",
    "<active_skills><skill>docx</skill></active_skills>\nMore prose<active_skills>none</active_skills>",
    "<active_skills><skill>docx</skill></active_skills>\n<summary>Another block</summary>",
    "More prose\n<active_skills><skill>docx</skill></active_skills>",
    "```xml\n<active_skills><skill>docx</skill></active_skills>\n```\nMore prose",
    "```xml\n<active_skills>docx</active_skills>\nMore prose", "```xml\nMore prose",
    "```xml\n<active_skills>docx</active_skills>\n<summary>Another block</summary>",
    "```xml\n<active_skills>docx\n```\nMore prose", "```xml\n```", "```xml\n",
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


@pytest.mark.parametrize("bound", ["unbound", "deny", "allow"])
def test_replay_requires_both_session_and_offered_readers(tmp_path, bound):
    from box_agent.context_input import DefaultContextEngine
    from box_agent.tools.engine.preparation import prepare_tools
    from box_agent.tools.skill_tool import GetSkillTool

    runtime, context, history = skill_context(tmp_path)
    read(context, history, "analysis")
    runtime.select(["analysis"])
    locators = context.compact_history(history, history[:2], max_skill_bodies=0)
    engine = DefaultContextEngine()
    engine.configure_run(skill_engine=runtime)
    allow = GetSkillTool(runtime.loader)
    deny = GetSkillTool(runtime.loader, blocked_skill_names={"analysis"})
    if bound == "unbound":
        # Observe a policy even if the first request has nothing to replay.
        engine.prepare_request(history[:2], prepared_tools=prepare_tools([deny]), token_limit=42000)
        requests = ([], [deny], [])
    else:
        engine.bind_skill_reader({"get_skill": allow if bound == "allow" else deny})
        requests = ([deny if bound == "allow" else allow],)
    for tools in requests:
        request = engine.prepare_request(locators, prepared_tools=prepare_tools(tools), token_limit=42000)
        assert not request.blocked_reason and "ANALYSIS_BODY" not in str(request.messages)
        assert "ANALYSIS_BODY" not in str(engine.compact_history(history, history[:2]))
    engine.configure_run(skill_engine=runtime)
    request = engine.prepare_request(locators, prepared_tools=prepare_tools([allow]), token_limit=42000)
    assert "ANALYSIS_BODY" in str(request.messages)


@pytest.mark.parametrize("restoring", [False, True])
@pytest.mark.parametrize("policy", ["allowed", "blocked", "filter"])
@pytest.mark.parametrize("hidden", [False, True])
def test_original_reference_overrides_do_not_opt_in_to_locator_replay(tmp_path, restoring, policy, hidden):
    from box_agent.context_input import DefaultContextEngine
    from box_agent.skill_context import _COMPACTED_SKILLS_TOKEN_LIMIT
    from box_agent.tools.engine.preparation import prepare_tools
    from box_agent.tools.skill_tool import GetSkillTool

    class LegacyReferences(SkillReferenceContext):
        def compact_history(self, original, compacted, *, budget_tokens=_COMPACTED_SKILLS_TOKEN_LIMIT,
                            count_text_tokens=estimate_text_tokens, max_skill_bodies=None):
            return super().compact_history(original, compacted, budget_tokens=budget_tokens,
                                           count_text_tokens=count_text_tokens, max_skill_bodies=max_skill_bodies)

        def prepare_request(self, messages, *, budget_chars, can_page=None, defer_delivery=False,
                            count_text_tokens=None, project_system=True):
            return super().prepare_request(messages, budget_chars=budget_chars, can_page=can_page,
                                           defer_delivery=defer_delivery, count_text_tokens=count_text_tokens,
                                           project_system=project_system)

    runtime, context, history = skill_context(tmp_path)
    read(context, history, "analysis")
    runtime.select(["analysis"])
    engine = DefaultContextEngine()
    engine.configure_run(skill_engine=runtime)
    engine.references = LegacyReferences(runtime)
    locators = engine.compact_history(history, history[:2], max_skill_bodies=0, active_skills=frozenset())
    entry, = locators[-1].skill_compaction_ranges
    assert entry["tier"] == 1 and not entry["has_body"]
    if restoring:
        runtime.select([])
        runtime.restore_records(runtime.log_records())
        runtime.begin_turn()
        assert runtime.restoring_names == ("analysis",)
    reader = GetSkillTool(runtime.loader, blocked_skill_names={"analysis"} if policy == "blocked" else set(),
                          skill_access_filter=lambda skill: policy != "filter")
    engine.bind_skill_reader({reader.name: reader})
    tools = prepare_tools([] if hidden else [reader])
    request = engine.prepare_request(locators, prepared_tools=tools, token_limit=42000)
    assert not request.blocked_reason and "ANALYSIS_BODY" not in str(request.messages)
    assert any("### Skill: analysis" in m.content for m in request.messages)
    if restoring:
        request.on_response()
        runtime.begin_turn()
        assert runtime.restoring_names == ("analysis",)


@pytest.mark.parametrize("policy", ["blocked", "changed", "exception"])
def test_invalid_nomination_does_not_clear_remaining_tier_two(tmp_path, policy):
    from box_agent.context_input import DefaultContextEngine
    from box_agent.tools.skill_tool import GetSkillTool

    runtime, _, history = summary_history(tmp_path, ("analysis", "slides"))
    runtime.begin_turn()
    engine = DefaultContextEngine()
    engine.configure_run(skill_engine=runtime)

    def access(skill):
        if policy == "exception" and skill.name == "analysis":
            raise RuntimeError("host filter failed")
        return True

    reader = GetSkillTool(runtime.loader, skill_access_filter=access)
    engine.bind_skill_reader({reader.name: reader})
    if policy != "exception":
        assert engine.summary_skill_names(history) == ("analysis", "slides")
    if policy == "blocked":
        reader.blocked_skill_names = {"analysis"}
    elif policy == "changed":
        path = tmp_path / "skills/analysis/SKILL.md"
        path.write_text(path.read_text().replace("ANALYSIS_BODY", "CHANGED_BODY"))
        runtime.loader.discover_skills()
    assert engine.summary_skill_names(history) == ("slides",)
    for hints in (frozenset({"analysis"}), frozenset()):
        result = engine.compact_history(history, history[:2], active_skills=hints)
        assert "ANALYSIS_BODY" not in str(result) and "CHANGED_BODY" not in str(result)
        assert ("SLIDES_BODY" in str(result)) == bool(hints)
