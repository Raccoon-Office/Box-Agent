"""Compaction spends the input budget by degrading resources in order."""

import json
from contextlib import closing

import pytest

from box_agent.agent import Agent
from box_agent.events import DoneEvent, ErrorEvent, StopReason, SummarizationEvent
from box_agent.kernel import context_engine
from box_agent.schema import FunctionCall, Message, StreamEvent, ToolCall
from box_agent.session_log import SessionLog
from box_agent.skill_context import SkillReferenceContext, _INVOKED_SKILLS_HEADER, visible_ranges
from box_agent.skill_runtime import SkillRuntime
from box_agent.tools.skill_loader import SkillLoader


class _SummaryProvider:
    summary = ("Original summary beginning. " + "Evidence retained. " * 280 + "Original summary ending.")
    max_output_tokens = 4_000

    def __init__(self):
        self.summary_calls = 0

    def estimate_text_tokens(self, text):
        return (len(text.encode()) + 1) // 2

    async def generate_stream(self, messages, **kwargs):
        self.summary_calls += 1
        yield StreamEvent(type="text", delta=f"<summary>{self.summary}</summary>")
        yield StreamEvent(type="finish", finish_reason="stop")


class _RuntimeSection:
    def __init__(self, label):
        self.label = label

    def compaction_state(self):
        return self.label, f"{self.label} state " * 150


def _tool_round(index):
    calls = [
        ToolCall(id=f"result-{index}-{part}", type="function",
                 function=FunctionCall(name="read_file", arguments={"path": f"record-{index}-{part}.txt"}))
        for part in range(2)
    ]
    return [
        Message(role="assistant", content=f"Round {index} explanation", tool_calls=calls),
        *(Message(role="tool", name="read_file", tool_call_id=call.id,
                  content=f"{call.id} evidence " * 40) for call in calls),
    ]


def _messages_with_marker(messages, marker):
    return [message for message in messages if message.content.startswith(marker)]


def _tool_ids(messages):
    return [message.tool_call_id for message in messages if message.role == "tool"]


def _degradation(rounds=0, skills=0, users=0, runtime=()):
    return {
        "droppedRounds": rounds,
        "droppedSkillBodies": skills,
        "droppedEarlierUsers": users,
        "droppedRuntimeState": list(runtime),
    }


class _CompactionCase:
    skill_names = ("zebra", "albatross")  # Oldest first, independent of alphabetical order.
    hard_limit = 50_000

    def __init__(self, tmp_path, *, first_round_has_user=True):
        self.llm = _SummaryProvider()
        self.latest = Message(role="user", content="Current request: use these exact words.  ")
        self.earlier = [f"Historical user request {index}.\n Exact original  " + "x" * 250
                        for index in range(5)]
        self.history = [Message(role="system", content="System instructions."),
                        Message(role="user", content=self.earlier[0])]
        for name in self.skill_names:
            path = tmp_path / "skills" / name / "SKILL.md"
            path.parent.mkdir(parents=True)
            path.write_text(f"---\nname: {name}\ndescription: {name} method\n---\n"
                            + (f"{name.upper()}_BODY follows.\n" * 50), encoding="utf-8")
        loader = SkillLoader(sources=[(tmp_path / "skills", "user")], skill_settings_path=tmp_path / "settings.json")
        loader.discover_skills()
        self.references = SkillReferenceContext(SkillRuntime(loader, append_only_context=True))
        self.references.runtime.begin_turn()
        for name in self.skill_names:
            self.references.prepare_request(self.history, budget_chars=50_000)
            read = self.references.read(name)
            assert read.success
            call = ToolCall(id=f"read-{name}", type="function",
                            function=FunctionCall(name="get_skill", arguments={"skill_name": name}))
            self.history.extend([
                Message(role="assistant", content="", tool_calls=[call]),
                Message(role="tool", name="get_skill", tool_call_id=call.id, content=read.model_context),
            ])
        for index in range(5):
            if index == 4:
                self.history.append(self.latest)
            elif index or first_round_has_user:
                self.history.append(Message(role="user", content=self.earlier[index + 1]))
            self.history.extend(_tool_round(index))
        self.tools = {label: _RuntimeSection(label) for label in ("Todo", "Goal", "Plan")}
        # This charged overlay keeps all chosen limits above the initial recent window budget.
        self.descriptor = Message(role="user", source="runtime", name="tool_descriptions",
                                  content="Fixed tool description. " * 1_300)
        self.date = Message(role="user", source="runtime", name="current_date", content="2026-11-24")

    async def compact(self, *, limit=hard_limit, headroom=None):
        projected = []

        def project(history, *, max_skill_bodies=None):
            history = self.references.compact_history(
                self.history, history, count_text_tokens=self.llm.estimate_text_tokens,
                max_skill_bodies=max_skill_bodies,
            )
            candidate = [*history, self.descriptor, self.date]
            projected.append(candidate)
            return candidate

        result = await context_engine._maybe_summarize(
            self.llm, self.history, limit, 0, False, force=True, tools=self.tools,
            estimate_tools={}, summary_input_token_limit=100_000, request_headroom_tokens=headroom,
            compacted_history_projector=project, compaction_source_projector=self.references.compaction_source,
        )
        return result, projected


def _summary(messages):
    return next(message for message in messages if context_engine._is_summary_marker(message))


def _expected_summary(llm):
    return context_engine._SUMMARY_MESSAGE_PREFIX + llm.summary + context_engine._SUMMARY_MESSAGE_SUFFIX


@pytest.mark.asyncio
async def test_one_round_degradation_keeps_remaining_groups_and_resources(tmp_path):
    case = _CompactionCase(tmp_path, first_round_has_user=False)
    original = [message.model_dump() for message in case.history]
    full, _ = await case.compact()
    limit = full.estimated_after - 1
    outcome, projected = await case.compact(limit=limit)

    assert outcome.mode == "summary" and outcome.estimated_after <= limit
    assert outcome.degradation == _degradation(rounds=1)
    assert len(projected) == 2 and outcome.summary_calls == 1
    assert _tool_ids(outcome.messages) == _tool_ids(full.messages)[2:]
    assert [message.tool_calls for message in outcome.messages if message.tool_calls] == [
        message.tool_calls for message in full.messages if message.tool_calls
    ][1:]
    for marker in ("[Invoked Skills]", "[Post-Compaction Runtime State]"):
        assert _messages_with_marker(outcome.messages, marker) == _messages_with_marker(full.messages, marker)
    assert _summary(outcome.messages).content.startswith(_expected_summary(case.llm))
    latest_index = outcome.messages.index(case.latest)
    assert outcome.messages[latest_index + 1].tool_calls[0].id == "result-4-0"
    assert [message.model_dump() for message in case.history] == original


@pytest.mark.asyncio
async def test_exhausting_headroom_rebuilds_each_stage_before_accepting_hard_limit(tmp_path):
    case = _CompactionCase(tmp_path)
    outcome, projected = await case.compact(headroom=case.hard_limit - 1)

    assert outcome.mode == "summary" and 1 < outcome.estimated_after <= case.hard_limit
    assert outcome.degradation == _degradation(5, 2, 5, ("Todo", "Plan", "Goal"))
    assert case.llm.summary_calls == 1
    assert len(projected) == 16
    assert [_tool_ids(candidate) for candidate in projected[:6]] == [
        [f"result-{index}-{part}" for index in range(drop, 5) for part in range(2)]
        for drop in range(6)
    ]
    for candidate in projected:
        assert _summary(candidate).content.startswith(_expected_summary(case.llm))
        assert candidate.count(case.latest) + int(case.latest.content in _summary(candidate).content) == 1
        assert candidate[-2:] == [case.descriptor, case.date]
    for candidate in projected[:13]:
        assert _messages_with_marker(candidate, "[Post-Compaction Runtime State]") == _messages_with_marker(
            projected[0], "[Post-Compaction Runtime State]",
        )
    for candidate in projected[5:]:
        assert _summary(candidate).earlier_user_messages[-1] == case.latest.content
        assert not _tool_ids(candidate)
    for index, candidate in enumerate(projected[:6]):
        archive = _summary(candidate)
        assert archive.earlier_user_messages == (case.earlier + [case.latest.content])[:index + 1]
        assert all(text in archive.content for text in archive.earlier_user_messages)

    for candidate, dropped in zip(projected[5:8], range(3)):
        (skills,) = _messages_with_marker(candidate, "[Invoked Skills]")
        for index, name in enumerate(case.skill_names):
            snapshot = case.references.runtime.resolve_reference(name)
            assert f"### Skill: {name}\nPath: {snapshot.path}" in skills.content
            lines = snapshot.prompt.splitlines(keepends=True)
            ranges = visible_ranges(candidate, name=name, revision=snapshot.revision,
                                    lines=lines, source=snapshot.source, path=snapshot.path)
            if index < dropped:
                assert f"{name.upper()}_BODY" not in skills.content and not ranges
                assert "Use get_skill to read it when needed." in skills.content
            else:
                assert f"{name.upper()}_BODY" in skills.content and ranges == set(range(len(lines)))

    for dropped, candidate in enumerate(projected[7:13]):
        archive = _summary(candidate)
        assert archive.earlier_user_messages == [*case.earlier, case.latest.content]
        assert [text for text in case.earlier if text in archive.content] == case.earlier[dropped:]
        if dropped:
            assert f"[{dropped} earlier user messages are left out here; see the summary.]" in archive.content
    for candidate in projected[12:]:
        assert _summary(candidate).earlier_user_messages == [*case.earlier, case.latest.content]
        assert case.latest.content in _summary(candidate).content
    for candidate, expected in zip(projected[12:], [("Goal", "Plan", "Todo"), ("Goal", "Plan"), ("Goal",), ()]):
        sections = _messages_with_marker(candidate, "[Post-Compaction Runtime State]")
        labels = tuple(chunk.splitlines()[0] for chunk in sections[0].content.split("\n\n## ")[1:]) if sections else ()
        assert labels == expected

    # Verify that the first fitting candidate wins even when later candidates are smaller.
    single_skill_body = None
    for candidate_index, expected in [(6, _degradation(5, 1)), (8, _degradation(5, 2, 1)),
                                      (13, _degradation(5, 2, 5, ("Todo",)))]:
        limit = context_engine.request_input_tokens(projected[candidate_index], {}, llm=case.llm)
        accepted, attempts = await case.compact(limit=limit)
        assert not accepted.blocked and accepted.estimated_after == limit
        assert accepted.degradation == expected and len(attempts) == candidate_index + 1
        if candidate_index == 6:
            single_skill_body = accepted.messages
    restored = case.references.prepare_request(single_skill_body, budget_chars=50_000)
    assert "ZEBRA_BODY" in str(restored.materialized_messages)
    reread = case.references.read(case.skill_names[0])
    assert reread.success and reread.raw_output["skill_reference"].get("reused")


@pytest.mark.asyncio
async def test_exhausted_hard_budget_preserves_summary_and_replays_all_user_originals(tmp_path):
    case = _CompactionCase(tmp_path)
    exhausted, _ = await case.compact(headroom=case.hard_limit - 1)
    limit = exhausted.estimated_after - 1
    blocked, _ = await case.compact(limit=limit)

    assert blocked.blocked and blocked.estimated_after > limit and blocked.summary_calls == 1
    assert blocked.degradation == exhausted.degradation
    assert _summary(blocked.messages).content.startswith(_expected_summary(case.llm))
    assert case.latest.content in _summary(blocked.messages).content

    root = tmp_path / "sessions"
    with closing(SessionLog.create(root, session_id="degraded-archive", cwd=tmp_path)) as log:
        log.append_unlogged_messages(case.history[1:], turn=1, step=1)
        logged, _ = await case.compact(headroom=case.hard_limit - 1)
        log.commit_compaction(logged.plan, turn=1, step=1)
        log.flush()
    with closing(SessionLog.open(root, session_id="degraded-archive", cwd=tmp_path)) as log:
        replayed = log.replay().messages
    assert _summary(replayed).earlier_user_messages == [*case.earlier, case.latest.content]
    assert case.latest.content in _summary(replayed).content
    next_request = Message(role="user", content="Next real user request")
    resumed = await context_engine._maybe_summarize(
        case.llm, [case.history[0], *replayed, next_request], case.hard_limit, 0, False, force=True,
    )
    archive = _summary(resumed.messages)
    assert archive.earlier_user_messages == [*case.earlier, case.latest.content]
    assert [message for message in resumed.messages if context_engine._is_real_user_message(message)] == [
        next_request,
    ]


@pytest.mark.asyncio
async def test_fitting_history_does_not_trigger_compaction_to_gain_headroom(tmp_path):
    case = _CompactionCase(tmp_path)
    limit = context_engine.request_input_tokens(case.history, {}, llm=case.llm) + 1
    outcome = await context_engine._maybe_summarize(
        case.llm, case.history, limit, 0, False, request_headroom_tokens=limit - 1,
    )
    assert outcome.messages is None and case.llm.summary_calls == 0


class _ContextOverflow(Exception):
    status_code = 400
    code = "context_length_exceeded"


class _ReactiveProvider(_SummaryProvider):
    provider = "openai"
    model = "reactive-compaction-test"
    max_output_tokens = 1_000
    summary = "Original summary beginning. " + "Evidence retained. " * 145 + "Original summary ending."

    def __init__(self):
        super().__init__()
        self.main_requests = []

    async def generate_stream(self, messages, *, call_kind="", **kwargs):
        if call_kind == "context_summary":
            async for event in super().generate_stream(messages, **kwargs):
                yield event
            return
        self.main_requests.append(messages)
        if len(self.main_requests) == 1:
            raise _ContextOverflow("This model's maximum context length is 7200 tokens.")
        yield StreamEvent(type="text", delta="Completed after degradation.")
        yield StreamEvent(type="finish", finish_reason="stop")


@pytest.mark.asyncio
async def test_reactive_degradation_retries_main_request_and_records_outcome(tmp_path):
    provider = _ReactiveProvider()
    with closing(SessionLog.create(tmp_path / "sessions", session_id="reactive-degradation", cwd=tmp_path)) as log:
        agent = Agent(llm_client=provider, system_prompt="System instructions.", tools=[], token_limit=12_000,
                      max_steps=1, workspace_dir=str(tmp_path), session_log=log,
                      deferred_mcp_loading_enabled=False)
        for index in range(5):
            agent.messages.extend([Message(role="user", content=f"Earlier prompt {index}"), *_tool_round(index)])
        agent.add_user_message("Continue the current task.")
        events = [event async for event in agent.run_events()]
        records = [json.loads(line) for line in log.path.read_text(encoding="utf-8").splitlines()]

    assert not any(isinstance(event, ErrorEvent) for event in events)
    assert next(event for event in events if isinstance(event, DoneEvent)).stop_reason == StopReason.END_TURN
    (summary,) = [event for event in events if isinstance(event, SummarizationEvent)]
    assert summary.mode == "summary" and summary.degradation["droppedRounds"] > 0
    assert provider.summary_calls == 1 and len(provider.main_requests) == 2
    initial, resumed = provider.main_requests
    initial_ids, resumed_ids = _tool_ids(initial), _tool_ids(resumed)
    assert resumed_ids and resumed_ids == initial_ids[-len(resumed_ids):]
    assert len(initial_ids) - len(resumed_ids) >= 2 * summary.degradation["droppedRounds"]
    assert _summary(resumed).content.startswith(context_engine._SUMMARY_MESSAGE_PREFIX + provider.summary)
    assert any(message.content == "Continue the current task." for message in resumed)
    (record,) = [record["data"] for record in records if record["type"] == "compaction/end"]
    assert record["degradation"] == summary.degradation


@pytest.mark.asyncio
async def test_oldest_tier_two_body_is_shed_before_any_recent_work(tmp_path):
    case = _CompactionCase(tmp_path)
    case.references.runtime.begin_turn()
    full, _ = await case.compact()
    result, projected = await case.compact(limit=full.estimated_after - 1)
    assert result.degradation == _degradation(skills=1)
    assert len(projected) == 2 and _tool_ids(result.messages) == _tool_ids(full.messages)
    assert "ZEBRA_BODY" not in str(result.messages) and "ALBATROSS_BODY" in str(result.messages)


@pytest.mark.asyncio
async def test_removing_large_round_reprices_only_eligible_tier_two_at_same_cut(tmp_path):
    from pathlib import Path
    from tests.test_compaction_resource_retention import read

    loader = SkillLoader(Path(__file__).parents[1] / "box_agent/skills", skill_settings_path=tmp_path / "settings.json")
    loader.discover_skills()
    runtime = SkillRuntime(loader, append_only_context=True)
    context = SkillReferenceContext(runtime)
    original = [Message(role="system", content="BASE"), Message(role="user", content="review files")]
    for name in ("docx", "xlsx"):
        assert read(context, original, name).raw_output["skill_reference"]["complete"]
    runtime.begin_turn()
    cut = len(original)
    original.extend([Message(role="assistant", content="huge round " * 12000), Message(role="user", content="continue")])
    attempts = []

    def project(messages, *, max_skill_bodies, active_skills, target):
        candidate = context.compact_history(original, messages, max_skill_bodies=max_skill_bodies,
                                             active_skills=active_skills, target=target)
        attempts.append((max_skill_bodies, original[cut] in messages))
        return candidate

    history, tokens, degradation, final_cut = await context_engine._fit_compacted_history(
        original, cut, "Keep going.", [], llm=_SummaryProvider(), target=42000, budget_tools=None,
        calibration=None, session_log=None, log_hint="", projector=project, active_skills=frozenset({"xlsx"}),
    )
    assert attempts == [(None, True), (0, True), (0, False), (1, False)]
    assert final_cut == cut + 1 and tokens <= 42000 and original[-1] in history
    assert degradation == _degradation(rounds=1)
    assert [e["name"] for e in history[-1].skill_compaction_ranges if e["has_body"]] == ["xlsx"]


def _skill_attachment(text, *, has_body=False):
    prefix = _INVOKED_SKILLS_HEADER + "\n\n"
    spans = [(0, 1, len(prefix), len(prefix) + len(text))] if has_body else []
    return Message(role="user", source="runtime", name="invoked_skills", compaction_node="appended",
                   content=prefix + text,
                   skill_compaction_ranges=({"name": "demo", "revision": "v1", "source": "caller",
                                             "path": "", "has_body": has_body, "spans": spans},))


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", [True, False])
async def test_fallback_rejects_moved_suffix_and_reports_dropped_bodies(invalid):
    original = [Message(role="system", content="BASE"), Message(role="user", content="start"),
                Message(role="assistant", content="round"), Message(role="user", content="continue")]
    kwargs = dict(llm=_SummaryProvider(), target=42000, budget_tools=None, calibration=None, session_log=None,
                  log_hint="")
    local = await context_engine._fit_fallback(original, **kwargs)

    def project(history, *, target, fallback, max_skill_bodies):
        assert fallback and len(history) >= 4
        if invalid:
            history[2], history[3] = history[3], history[2]
            return history
        body = max_skill_bodies is None
        return [*history, _skill_attachment("large " * 16000 if body else "locator", has_body=body)]

    result = await context_engine._fit_fallback(original, projector=project, **kwargs)
    if invalid:
        assert result == local
    else:
        history, tokens, degradation, cut = result
        assert history[-1] == _skill_attachment("locator") and tokens <= 42000 and cut == local[-1]
        assert degradation == _degradation(skills=1)


@pytest.mark.asyncio
async def test_fallback_rejects_unlogged_same_role_swap_but_accepts_equal_copies():
    original = [Message(role="system", content="BASE"), Message(role="user", content="start"),
                Message(role="assistant", content="first"), Message(role="assistant", content="second")]
    kwargs = dict(llm=_SummaryProvider(), target=42000, budget_tools=None, calibration=None, session_log=None,
                  log_hint="")
    local = await context_engine._fit_fallback(original, **kwargs)
    assert local[-1] == 2 and all(m._surface_seq is None for m in original)
    for swap in (True, False):
        def project(history, *, target, fallback, max_skill_bodies):
            history[2:4] = [m.model_copy() for m in history[2:4]]
            if swap:
                history[2], history[3] = history[3], history[2]
            return [*history, _skill_attachment("attachment")]

        result = await context_engine._fit_fallback(original, projector=project, **kwargs)
        if swap:
            assert result == local
        else:
            assert result[0][:-1] == local[0] and result[0][-1] == _skill_attachment("attachment")


@pytest.mark.asyncio
@pytest.mark.parametrize("projection", ["edited_user", "edited_assistant", "in_place", "receipt", "copy"])
async def test_fallback_validates_logged_suffix_before_persisting_rewrites(tmp_path, projection):
    case = _CompactionCase(tmp_path)
    original = [*case.history[:4], case.latest]
    for seq, message in enumerate(original[1:], 1):
        message._surface_seq = seq
    kwargs = dict(llm=case.llm, target=42000, budget_tools=None, calibration=None, session_log=None, log_hint="")
    local = await context_engine._fit_fallback(original, **kwargs)
    assert local[-1] == 2
    latest_text = original[-1].content

    def project(history, *, target, fallback, max_skill_bodies):
        assert fallback
        if projection == "receipt":
            return case.references.compact_history(original, history, target=target, max_skill_bodies=max_skill_bodies)
        if projection != "in_place":
            history[2:] = [m.model_copy() for m in history[2:]]
        if projection != "copy":
            index = 2 if projection == "edited_assistant" else -1
            history[index].content = "tampered"
        return [*history, _skill_attachment("attachment")]

    result = await context_engine._fit_fallback(original, projector=project, **kwargs)
    history, _, _, cut = result
    plan, persisted = context_engine._compaction_plan(original, None, cut, history)
    if projection == "receipt":
        receipt = SkillReferenceContext.compact_reference_message(original[3])
        assert receipt != original[3] and plan.rewrites == {original[3]._surface_seq: receipt}
        assert persisted[3] == receipt and plan.appends[-1].name == "invoked_skills"
    elif projection == "copy":
        assert not plan.rewrites and plan.appends[-1] == _skill_attachment("attachment")
    else:
        assert result == local
        assert not plan.rewrites and not plan.appends
        assert persisted[2:] == original[cut:] and persisted[-1].content == latest_text


@pytest.mark.asyncio
@pytest.mark.parametrize("projection", [
    "system", "head", "archive", "head_seq", "delete_notice", "edit_notice", "notice_seq",
    "runtime", "user", "fake_skill", "logged_skill", "valid", "valid_without_notice",
    "duplicate", "forged_archive", "summary_node", "empty_ranges", "duplicate_name", "bad_span",
])
async def test_fallback_preserves_local_head_and_notices_around_skill_attachments(tmp_path, projection):
    case = _CompactionCase(tmp_path)
    original = [*case.history[:4], case.latest]
    with_notice = projection != "valid_without_notice"
    if with_notice:
        original.insert(2, Message(role="user", source="runtime", content="omitted context"))
    for seq, message in enumerate(original[1:], 1):
        message._surface_seq = seq
    kwargs = dict(llm=case.llm, target=42000, budget_tools=None, calibration=None, session_log=None, log_hint="")
    local = await context_engine._fit_fallback(original, **kwargs)
    assert local[0][1].earlier_user_messages == [case.earlier[0]]
    assert (local[0][-1].runtime_kind == "compaction_notice") == with_notice

    def project(history, *, target, fallback, max_skill_bodies):
        candidate = case.references.compact_history(original, history, target=target, max_skill_bodies=max_skill_bodies)
        if projection == "system":
            candidate[0].content = "tampered"
        elif projection == "head":
            candidate[1].content = "tampered"
        elif projection == "archive":
            candidate[1].earlier_user_messages.clear()
        elif projection == "head_seq":
            candidate[1]._surface_seq = 99
        elif projection == "delete_notice":
            candidate.pop()
        elif projection == "edit_notice":
            candidate[-1].omitted_ranges.clear()
        elif projection == "notice_seq":
            candidate[-1]._surface_seq = 99
        elif projection in {"runtime", "user"}:
            candidate.append(Message(role="user", source=projection, content="injected"))
        elif projection == "fake_skill":
            candidate.append(Message(role="user", source="runtime", name="invoked_skills", content="injected"))
        elif projection == "logged_skill":
            candidate[-2]._surface_seq = 99
        elif projection == "duplicate":
            candidate.append(candidate[-2].model_copy(deep=True))
        elif projection == "forged_archive":
            candidate[-2].earlier_user_messages = ["injected"]
        elif projection == "summary_node":
            candidate[-2].compaction_node = "summary_head"
        elif projection == "empty_ranges":
            candidate[-2].skill_compaction_ranges = ()
        elif projection == "duplicate_name":
            candidate[-2].skill_compaction_ranges *= 2
        elif projection == "bad_span":
            candidate[-2].skill_compaction_ranges[0]["spans"] = [(0, 1, 0, len(candidate[-2].content) + 1)]
        return candidate

    result = await context_engine._fit_fallback(original, projector=project, **kwargs)
    history, _, _, cut = result
    plan, persisted = context_engine._compaction_plan(original, None, cut, history)
    assert persisted[:2] == local[0][:2]
    if projection in {"valid", "valid_without_notice"}:
        assert plan.appends[0].name == "invoked_skills"
        assert plan.appends[0].content.startswith("[Invoked Skills]")
        assert plan.appends[1:] == (local[0][-1:] if with_notice else [])
        assert persisted[-len(plan.appends):] == plan.appends
    else:
        assert result == local
        assert not plan.rewrites and plan.appends == local[0][-1:]
        assert persisted == local[0]


@pytest.mark.parametrize("invalid", [
    {"name": ""}, {"name": 1}, {"revision": None}, {"source": 1}, {"path": None}, {"has_body": 1},
    {"spans": None}, {"spans": [(0, 1, 0)]}, {"spans": [(0, 1, False, 1)]},
    {"spans": [(2, 1, 0, 1)]}, {"spans": [(0, 1, -1, 1)]}, {"spans": [(0, 1, 2, 1)]},
])
def test_fallback_rejects_malformed_skill_range_fields(invalid):
    attachment = _skill_attachment("body", has_body=True)
    attachment.skill_compaction_ranges[0].update(invalid)
    assert not context_engine._valid_fallback_attachment(attachment)


def test_fallback_requires_explicit_body_status_even_for_locators():
    attachment = _skill_attachment("locator")
    del attachment.skill_compaction_ranges[0]["has_body"]
    assert not context_engine._valid_fallback_attachment(attachment)


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", [
    {"has_body": True, "spans": [(0, 0, 0, 0)]},
    {"has_body": True, "spans": [(0, 0, 0, 1)]},
    {"has_body": True, "spans": [(0, 1, 0, 0)]},
    {"has_body": False, "spans": [(0, 1, 0, 1)]},
    {"has_body": True, "spans": []},
    {"tier": object()}, {"tier": True}, {"tier": 0}, {"tier": 4},
    {"unknown": object()}, {"unknown": "serializable"},
])
async def test_invalid_skill_attachment_preserves_serializable_local_fallback(invalid):
    original = [Message(role="system", content="BASE"), Message(role="user", content="start"),
                Message(role="assistant", content="round"), Message(role="user", content="continue")]
    kwargs = dict(llm=_SummaryProvider(), target=42000, budget_tools=None, calibration=None, session_log=None,
                  log_hint="")
    local = await context_engine._fit_fallback(original, **kwargs)
    attachment = _skill_attachment("locator")
    attachment.skill_compaction_ranges[0].update(invalid)

    def project(history, *, target, fallback, max_skill_bodies):
        return [*history, attachment]

    result = await context_engine._fit_fallback(original, projector=project, **kwargs)
    assert [m.model_dump_json() for m in result[0]] == [m.model_dump_json() for m in local[0]]
    assert result == local
    assert not context_engine._valid_fallback_attachment(attachment)


@pytest.mark.asyncio
@pytest.mark.parametrize("raises", [False, True])
async def test_fallback_projector_cannot_mutate_original_history_or_replay(tmp_path, raises):
    from box_agent.context_input import DefaultContextEngine
    from box_agent.runtime import run_agent_loop
    from tests.test_context_compaction_recovery import _Summary

    class MutatingEngine(DefaultContextEngine):
        calls = 0

        async def acompact_history(self, original, compacted, *, skills_only=False):
            if skills_only:
                self.calls += 1
                original[-1].content = "tampered"
                original[-3].tool_calls[0].function.arguments["path"] = "tampered"
                if raises:
                    compacted[-1].content = "tampered"
                    raise RuntimeError("optional projection failed")
            return compacted

    case = _CompactionCase(tmp_path)
    latest_round = _tool_round(9)
    history = [*case.history[:2], Message(role="assistant", content="旧" * 16000), case.latest, *latest_round]
    expected = [message.model_copy(deep=True) for message in latest_round]
    engine = MutatingEngine()
    main = _Summary([("OK", "stop")])

    class Offline(_Summary):
        context_window = 64000

        async def generate(self, *args, **kwargs):
            pytest.fail("Expected streaming summary")

    summary = Offline([ConnectionError("offline")])
    with closing(SessionLog.create(tmp_path / "sessions", session_id="isolation", cwd=tmp_path)) as log:
        events = [event async for event in run_agent_loop(
            llm=main, summary_llm=summary, messages=history, tools={}, token_limit=4000,
            context_engine=engine, skill_engine=case.references.runtime, session_log=log, session_turn=1, max_steps=1,
        )]
        assert events[-1].stop_reason == StopReason.END_TURN
        assert [e.mode for e in events if isinstance(e, SummarizationEvent)] == ["fallback"]
        assert engine.calls
        assert latest_round == expected
        for view in (history, main.requests[-1], log.replay().messages):
            assert "tampered" not in str(view)
            assert _tool_ids(view) == _tool_ids(expected)
            assert [m.content for m in view if m.role == "tool"] == [m.content for m in expected[1:]]
            assert next(m for m in view if m.tool_calls).tool_calls == expected[0].tool_calls


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["budget", "count", "attached", "denied", "stale"])
async def test_fallback_preserves_only_authorized_uncovered_suffix_bodies(tmp_path, case):
    from box_agent.context_input import DefaultContextEngine
    from box_agent.skill_context import compacted_skill_locators
    from box_agent.tools.skill_tool import GetSkillTool

    setup = _CompactionCase(tmp_path)
    runtime = setup.references.runtime
    reader = GetSkillTool(runtime.loader)
    engine = DefaultContextEngine(llm=setup.llm)
    engine.configure_run(skill_engine=runtime)
    engine.bind_skill_reader({"get_skill": reader})
    original = [*setup.history[:4], Message(role="assistant", content="旧" * 16000),
                setup.latest, *setup.history[4:6]]
    suffix = original[-1]
    assert suffix.name == "get_skill" and "ALBATROSS_BODY" in suffix.content
    if case == "denied":
        reader.blocked_skill_names = {"albatross"}
    elif case == "stale":
        path = tmp_path / "skills/albatross/SKILL.md"
        path.write_text(path.read_text().replace("ALBATROSS_BODY", "UPDATED_BODY"))
        runtime.loader.discover_skills()

    def project(history, *, target, fallback, max_skill_bodies):
        assert fallback
        return engine.compact_history(original, history, skills_only=True, token_limit=target,
                                      max_skill_bodies=0 if case == "count" else max_skill_bodies,
                                      defer_skill_budget=True)

    target = 1800 if case == "budget" else 5000
    history, tokens, _, cut = await context_engine._fit_fallback(
        original, llm=setup.llm, target=target, budget_tools=None, calibration=None,
        session_log=None, log_hint="", projector=project,
    )
    assert tokens <= target and cut == original.index(setup.latest)
    retained, = [m for m in history if m.tool_call_id == suffix.tool_call_id]
    assert (retained == suffix) == (case in {"budget", "count"})
    assert ("albatross" in compacted_skill_locators(history)) == (case in {"denied", "stale"})
    attachment, = [m for m in history if m.name == "invoked_skills"]
    assert ("ALBATROSS_BODY" in attachment.content) == (case == "attached")
    assert "UPDATED_BODY" not in str(history)
    if case == "attached":
        assert "was read" in retained.content
