"""Session-owned configuration and state across the public execution path."""

from tests.acp_helpers import acp_params

import json
import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from box_agent.config import AgentConfig, Config, LLMConfig, ToolsConfig
from box_agent.events import ArtifactEvent, DoneEvent, StepStart, StopReason
from box_agent.schema import FunctionCall, StreamEvent, ToolCall


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path / "home"))


class ToolThenAnswerLLM:
    def __init__(self):
        self.calls = 0

    async def generate_stream(self, messages, tools=None, **kwargs):
        self.calls += 1
        if self.calls == 1:
            yield StreamEvent(
                type="finish",
                finish_reason="tool_use",
                tool_calls=[ToolCall(
                    id="goal-1", type="function",
                    function=FunctionCall(name="goal_read", arguments={}),
                )],
            )
        else:
            yield StreamEvent(type="text", delta="The task is complete.")
            yield StreamEvent(type="finish", finish_reason="stop")


def session_config(tmp_path, *, max_steps=2):
    return Config(
        llm=LLMConfig(api_key="test-key"),
        agent=AgentConfig(
            workspace_dir=str(tmp_path), max_steps=max_steps,
            goal_autopilot_enabled=False, enable_memory_extraction=False,
        ),
        tools=ToolsConfig(
            enable_mcp=False, enable_skills=False, enable_bash=False,
            enable_file_tools=False, enable_todo=False,
            enable_sub_agent=False,
        ),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("profile", ["python", "cli"])
async def test_session_close_stops_jobs_and_releases_unread_spools(tmp_path, profile):
    from box_agent.agent_session import AgentSession
    from box_agent.session_context import HostBindings, SessionOptions

    config = session_config(tmp_path)
    config.tools.enable_bash = True
    session = await AgentSession.open(
        config=config, host=HostBindings(llm_client=ToolThenAnswerLLM(), system_prompt="system"),
        options=SessionOptions(profile=profile, workspace_dir=tmp_path, sandbox_mode=False),
    )
    registry = session.agent.tools["job_list"].job_registry
    job = registry.register_job(kind="bash", label="unread", output_max_memory_bytes=1)
    job.append_output(b"unread")
    registry.settle(job.job_id, status="completed", cause="producer")
    stream = job.output._stream
    active = registry.start_coroutine_job(kind="test", label="live", coro_factory=asyncio.Event().wait)
    await session.aclose()
    assert active.status == "cancelled" and active.cause == "session_end"
    assert stream.closed and not registry.list_jobs()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "max_steps, expected_reason, expected_calls",
    [(1, StopReason.MAX_STEPS, 2), (2, StopReason.END_TURN, 2)],
)
async def test_session_config_controls_actual_loop_step_limit(
    tmp_path, max_steps, expected_reason, expected_calls,
):
    from box_agent.agent_session import AgentSession

    config = session_config(tmp_path, max_steps=max_steps)
    llm = ToolThenAnswerLLM()
    session = AgentSession.create(
        config=config, llm_client=llm, system_prompt="system", tools=[],
    )
    session.agent.add_user_message("Read the current goal and report it.")
    events = [event async for event in session.run_events(
        options=session.build_run_options(logger=None),
    )]

    assert session.config is config
    assert session.run_handle.config is config
    assert llm.calls == expected_calls
    assert [e.stop_reason for e in events if isinstance(e, DoneEvent)] == [expected_reason]


@pytest.mark.asyncio
async def test_session_artifacts_stay_relative_to_session_cwd(tmp_path):
    from box_agent.agent_session import AgentSession
    from box_agent.tools.file_tools import WriteTool

    class WriteArtifactLLM(ToolThenAnswerLLM):
        async def generate_stream(self, **kwargs):
            async for event in super().generate_stream(**kwargs):
                if event.tool_calls:
                    event.tool_calls = [ToolCall(
                        id="write-1", type="function",
                        function=FunctionCall(
                            name="write_file",
                            arguments={"path": "report/summary.md", "content": "Verified result."},
                        ),
                    )]
                yield event

    workspace = tmp_path / "session-cwd"
    legacy_root = tmp_path / "legacy-output"
    session = AgentSession.create(
        config=session_config(tmp_path / "config-workspace"),
        llm_client=WriteArtifactLLM(), system_prompt="system",
        tools=[WriteTool(workspace_dir=str(workspace))],
        workspace_dir=workspace,
    )
    session.agent.add_user_message("Write the verified result to report/summary.md.")
    events = [event async for event in session.run_events(
        options=session.build_run_options(logger=None, artifact_root_dir=legacy_root),
    )]

    assert (workspace / "report" / "summary.md").read_text() == "Verified result."
    assert [event.rel_path for event in events if isinstance(event, ArtifactEvent)] == [
        "report/summary.md",
    ]
    assert session.agent.workspace_dir == workspace
    assert not legacy_root.exists()
    assert not (workspace / "output").exists()


@pytest.mark.asyncio
async def test_session_cancellation_reaches_loop_without_acp(tmp_path):
    from box_agent.agent_session import AgentSession

    llm = ToolThenAnswerLLM()
    session = AgentSession.create(
        config=session_config(tmp_path), llm_client=llm,
        system_prompt="system", tools=[],
    )
    session.run_handle.cancelled = True
    session.agent.add_user_message("This request was cancelled.")
    events = [event async for event in session.run_events(
        options=session.build_run_options(logger=None),
    )]

    assert llm.calls == 0
    assert [e.stop_reason for e in events if isinstance(e, DoneEvent)] == [StopReason.CANCELLED]


def test_sessions_isolate_injection_and_skill_state(tmp_path):
    from box_agent.agent_session import AgentSession

    first = AgentSession.create(
        config=session_config(tmp_path / "one"), llm_client=ToolThenAnswerLLM(),
        system_prompt="system", tools=[],
    )
    second = AgentSession.create(
        config=session_config(tmp_path / "two"), llm_client=ToolThenAnswerLLM(),
        system_prompt="system", tools=[],
    )
    first.run_handle.inject_queue.put_nowait("only first")
    first.preloaded_skill_names.append("skill-one")
    first.explicitly_allowed_skill_names.add("skill-one")
    first.run_handle.cancelled = True

    assert second.inject_queue.empty()
    assert second.preloaded_skill_names == []
    assert second.explicitly_allowed_skill_names == set()
    assert second.cancelled is False
    assert first.build_run_options().inject_queue.get_nowait() == "only first"


@pytest.mark.asyncio
@pytest.mark.parametrize("standalone", [False, True])
async def test_new_run_accepts_same_injection_id_and_drops_unconsumed_tail(tmp_path, standalone):
    from box_agent.agent_session import AgentSession
    from box_agent.events import InjectedMessageEvent
    from box_agent.injections import InjectionStatus

    session = AgentSession.create(
        config=session_config(tmp_path), llm_client=ToolThenAnswerLLM(),
        system_prompt="system", tools=[],
    )
    owner = session.agent if standalone else session
    queue = owner.inject_queue
    for _ in range(2):
        session.agent.add_user_message("Continue the report.")
        queue.put_nowait({"id": "same-id", "content": "Use Chinese."})
        events = []
        async for event in owner.run_events():
            events.append(event)
            if isinstance(event, InjectedMessageEvent):
                assert queue.status("same-id") is InjectionStatus.INJECTED
            if isinstance(event, DoneEvent):
                queue.put_nowait({"id": "tail", "content": "too late"})
        assert len([event for event in events if isinstance(event, InjectedMessageEvent)
                    and event.injection_id == "same-id"]) == 1
        assert queue.empty()
        assert queue.status("tail") is InjectionStatus.DISCARDED


@pytest.mark.asyncio
async def test_continuation_runs_share_injection_deduplication_until_host_turn_ends(tmp_path):
    from box_agent.agent_session import AgentSession
    from box_agent.injections import InjectionManager

    session = AgentSession.create(
        config=session_config(tmp_path), llm_client=ToolThenAnswerLLM(),
        system_prompt="system", tools=[],
    )
    session.agent.add_user_message("Continue the report.")
    session.turn_active = True
    queue = session.inject_queue
    assert isinstance(queue, InjectionManager)
    item = {"id": "same-id", "content": "Use Chinese."}
    queue.submit(item)
    scope = queue.run_id
    for _ in range(2):
        async for _event in session.run_events():
            pass
        assert queue.run_id == scope
        assert not queue.submit(item)
    queue.end_run()
    assert queue.submit(item)


@pytest.mark.asyncio
@pytest.mark.parametrize("selected", [False, True])
async def test_acp_creates_configured_session_and_runs_through_it(tmp_path, monkeypatch, selected):
    import box_agent.acp as acp_module
    from box_agent.agent_session import AgentSession
    from tests.test_acp import DoneLLM, DummyConn
    from box_agent.tools.skill_loader import SkillLoader

    config = session_config(tmp_path)
    config.tools.enable_skills = True
    config.tool_limits.web_search.deep_research_total_calls = 7
    method = tmp_path / "skills" / "research-synthesis" / "SKILL.md"
    method.parent.mkdir(parents=True)
    method.write_text("---\nname: research-synthesis\ndescription: Evidence analysis\n---\nMETHOD_BODY\n")
    loader = SkillLoader(method.parent.parent)
    loader.discover_skills()
    adapter = acp_module.BoxACPAgent(DummyConn(), config, DoneLLM(), [], "system", skill_loader=loader)
    response = await adapter.new_session(**acp_params(SimpleNamespace(
        cwd=None, field_meta={"session_mode": "general"},
    )))
    session = adapter._sessions[response.sessionId]
    # Historical compatibility views cannot select methods or raise quotas.
    session.preloaded_skill_names.append("research-synthesis")
    seen = []
    original = AgentSession.run_events

    async def tracked_run(self, *, options=None):
        seen.append((self.config, options.web_search_total_limit))
        async for event in original(self, options=options):
            yield event

    monkeypatch.setattr(AgentSession, "run_events", tracked_run)
    # A new adapter default must not replace an existing session's config.
    adapter._config = config.model_copy(deep=True)
    adapter._config.tool_limits.web_search.deep_research_total_calls = 1
    result = await adapter.prompt(**acp_params(SimpleNamespace(
        sessionId=response.sessionId, prompt=[{"text": "hello"}],
        field_meta={"selected_skill_names": ["research-synthesis"]} if selected else {},
    )))

    assert isinstance(session, AgentSession)
    assert session.config is config
    assert result.stopReason == "end_turn"
    assert seen == [(config, 7 if selected else None)]


@pytest.mark.asyncio
async def test_model_switch_keeps_explicit_session_budget_after_default_changes(tmp_path):
    from box_agent.acp import BoxACPAgent
    from tests.test_lite_llm_routing import _DummyConn, _DummyLLM

    config = session_config(tmp_path)
    config.llm.context_window = 100_000
    config.llm.max_output_tokens = 20_000
    adapter = BoxACPAgent(_DummyConn(), config, _DummyLLM("main"), [], "system")
    response = await adapter.new_session(**acp_params(SimpleNamespace(cwd=str(tmp_path))))
    session = adapter._sessions[response.sessionId]
    adapter._config = config.model_copy(deep=True)
    adapter._config.llm.context_window = 200_000

    result = await adapter.prompt(**acp_params(SimpleNamespace(
        sessionId=response.sessionId, prompt=[{"text": "hello"}],
        field_meta={"llm_binding": {"source": "builtin", "model": "another-model",
                                    "contextWindow": 100_000, "maxTokens": 20_000}},
    )))

    assert result.stopReason == "end_turn"
    assert session.agent.llm.model == "another-model"
    assert session.agent.token_limit == 64_000


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["fits", "compacts", "recheck_rejects"])
@pytest.mark.parametrize("entrypoint", ["prompt", "resume", "resume_twice", "load"])
async def test_acp_narrower_model_commits_only_after_the_complete_request_fits(tmp_path, case, entrypoint):
    from box_agent.acp import BoxACPAgent
    from box_agent.schema import Message
    from tests.test_image_context import image_block
    from tests.test_lite_llm_routing import _DummyConn, _DummyLLM

    calls = []
    prepared = []

    class RecordingLLM(_DummyLLM):
        def for_model(self, model, *, max_output_tokens=None):
            client = RecordingLLM(model)
            client.model = model
            client.context_window = self.context_window
            client.capabilities = {"image_input": model == "model-main"}
            if max_output_tokens is not None:
                client.max_output_tokens = max_output_tokens
            return client

        def preflight_image_request(self, messages, tools, **kwargs):
            if self.model == "small":
                prepared.append((session.agent.llm.model, [msg.content for msg in messages]))
                if case == "recheck_rejects":
                    return {"fits": not any("Continue with the saved decision." in str(msg.content)
                                            for msg in messages)}
            return {"fits": True}

        async def generate_stream(self, messages, tools=None, **kwargs):
            kind = kwargs.get("call_kind", "")
            calls.append((self.model, kind, session.agent.llm.model, [msg.content for msg in messages]))
            text = "<summary>Continue with the saved decision.</summary>" if kind == "context_summary" else "Done."
            yield StreamEvent(type="text", delta=text)
            yield StreamEvent(type="finish", finish_reason="stop")

    config = session_config(tmp_path)
    config.llm.context_window = 300_000
    config.llm.max_output_tokens = 4_000
    main = RecordingLLM("main")
    main.context_window = config.llm.context_window
    main.max_output_tokens = 4_000
    main.capabilities = {"image_input": True}
    adapter = BoxACPAgent(_DummyConn(), config, main, [], "system")
    response = await adapter.new_session(**acp_params(SimpleNamespace(
        cwd=str(tmp_path), field_meta={"session_id": "context-transition-test"},
    )))
    session = adapter._sessions[response.sessionId]
    original_limit = session.agent.token_limit
    old_output = "Old detail. " * 9_000
    if case != "fits":
        session.agent.add_user_message("Decide what to do next.")
        session.agent.messages.append(Message(role="assistant", content=old_output))

    target_binding = {"source": "builtin", "model": "small",
                      "contextWindow": 48_000, "maxTokens": 1_000}
    if entrypoint != "prompt":
        session.agent.session_log.append_unlogged_messages(session.agent.messages[1:], turn=0, step=None)
        session.agent.session_log.flush()
        restore = adapter.resume_session if entrypoint.startswith("resume") else adapter.load_session
        await restore(cwd=str(tmp_path), session_id=response.sessionId,
                      llmBinding=target_binding, executionProfile="deep")
        if entrypoint == "resume_twice":
            await restore(cwd=str(tmp_path), session_id=response.sessionId, executionProfile="deep")
        session = adapter._sessions[response.sessionId]

    prompt = [{"type": "text", "text": "Keep this pending message."}]
    if case == "recheck_rejects":
        prompt.append({"type": "image", "mimeType": "image/png", "data": image_block()["data"]})
    result = await adapter.prompt(**acp_params(SimpleNamespace(
        sessionId=response.sessionId, prompt=prompt,
        # Resume/load carry the selected model themselves; the next prompt
        # need not repeat that binding to receive the same transition guard.
        field_meta={"llm_binding": target_binding} if entrypoint == "prompt" else {},
    )))

    assert prepared and all(model == "model-main" for model, _ in prepared)
    assert any("Keep this pending message." in str(content) for _, contents in prepared for content in contents)
    summaries = [call for call in calls if call[1] == "context_summary"]
    main_calls = [call for call in calls if not call[1]]
    if case == "fits":
        assert not summaries
    else:
        assert len(summaries) == 1
        assert summaries[0][:3] == ("model-main", "context_summary", "model-main")
        assert old_output in summaries[0][3]
        assert any("Continue with the saved decision." in str(content)
                   for _, contents in prepared for content in contents)

    if case == "recheck_rejects":
        assert result.field_meta["ok"] is False
        assert result.field_meta["errorCode"] == "MODEL_SWITCH_CONTEXT_PREPARATION_FAILED"
        assert not main_calls
        assert session.llm_binding is None
        assert session.agent.llm.model == "model-main"
        assert session.agent.token_limit == original_limit
        restored = session.agent.session_log.replay()
        assert any(msg.content == old_output for msg in restored.messages)
        assert any(str(msg.content).startswith("Keep this pending message.") for msg in restored.messages)
        assert len(restored.images) == 1 and restored.images[0]["active"]
        assert session.agent.image_context.images[0]["active"]
        retry = await adapter.prompt(**acp_params(SimpleNamespace(
            sessionId=response.sessionId, prompt=[{"text": "Continue the saved request."}],
        )))
        assert retry.field_meta["ok"] is True
        _, _, model, contents = next(call for call in calls if not call[1])
        assert model == "model-main"
        assert any("Keep this pending message." in str(content) for content in contents)
        assert any(isinstance(content, list) and any(block.get("type") == "input_image" for block in content)
                   for content in contents)
    else:
        assert result.field_meta["ok"] is True
        assert len(main_calls) == 1 and main_calls[0][:3] == ("small", "", "small")
        assert old_output not in main_calls[0][3]
        assert session.llm_binding["model"] == "small"
        assert session.agent.llm.model == "small"
        assert session.agent.token_limit == 37_600


@pytest.mark.asyncio
@pytest.mark.parametrize("override_at", ["resume", "prompt"])
async def test_pending_smaller_model_can_be_replaced_before_the_next_prompt(tmp_path, override_at):
    from box_agent.acp import BoxACPAgent
    from tests.test_lite_llm_routing import _DummyConn, _DummyLLM

    config = session_config(tmp_path)
    config.llm.context_window = 300_000
    main = _DummyLLM("main")
    main.context_window = 300_000
    adapter = BoxACPAgent(_DummyConn(), config, main, [], "system")
    try:
        created = await adapter.new_session(str(tmp_path))
        target = {"source": "builtin", "model": "small", "contextWindow": 48_000, "maxTokens": 1_000}
        await adapter.resume_session(str(tmp_path), created.session_id, llmBinding=target)
        state = adapter._sessions[created.session_id]
        assert state.session_llm.model == "model-main"
        assert state.pending_llm_binding["model"] == "small"
        replacement = {"source": "builtin", "model": "replacement",
                       "contextWindow": 300_000, "maxTokens": 80_000}
        if override_at == "resume":
            await adapter.resume_session(str(tmp_path), created.session_id, llmBinding=replacement)
        result = await adapter.prompt(
            created.session_id, [{"type": "text", "text": "Continue."}],
            **({"llmBinding": replacement} if override_at == "prompt" else {}),
        )
        state = adapter._sessions[created.session_id]
        assert result.field_meta["ok"] is True
        assert state.session_llm.model == "replacement"
        assert state.llm_binding["model"] == "replacement"
        assert state.pending_llm_binding is None
    finally:
        await adapter.aclose()


@pytest.mark.parametrize("restore", ["sdk", "resume_session", "load_session"])
async def test_restored_child_cannot_delegate_but_can_continue(tmp_path, restore):
    import base64
    from contextlib import aclosing, closing

    from box_agent.acp import BoxACPAgent
    from box_agent.agent_session import AgentSession
    from box_agent.events import ToolCallResult
    from box_agent.session_context import HostBindings, SessionOptions
    from box_agent.session_log import SessionLog
    from box_agent.user_paths import state_path
    from tests.test_acp import DummyConn

    config = session_config(tmp_path)
    config.tools.enable_sub_agent = True
    child_id = "subagent-restored"
    root = state_path("sessions")
    SessionLog.create(root, session_id=child_id, cwd=tmp_path, parent_session="parent",
                      origin="subagent", delegation_depth=1).close()
    llm = ToolThenAnswerLLM()
    if restore == "sdk":
        with closing(SessionLog.open(root, session_id=child_id, cwd=tmp_path)) as log:
            session = await AgentSession.open(
                config=config, host=HostBindings(llm_client=llm, system_prompt="system", session_log=log),
                options=SessionOptions(workspace_dir=tmp_path, resume_session_log=True, sandbox_mode=False),
            )
            async with aclosing(session):
                assert {"sub_agent", "plugin_delegate"}.isdisjoint(session.agent.tools)
                session.agent.restore_goal({"objective": "child objective", "status": "active"})
                session.agent.add_user_message("Read the current goal.")
                events = [event async for event in session.run_events(options=session.build_run_options(logger=None))]
                goal = next(e for e in events if isinstance(e, ToolCallResult) and e.tool_name == "goal_read")
                assert goal.success and "child objective" in goal.content, goal.error
                assert events[-1].final_content == "The task is complete."
    else:
        handle = "acp-v1-" + base64.urlsafe_b64encode(child_id.encode()).decode().rstrip("=")
        async with aclosing(BoxACPAgent(DummyConn(), config, llm, [], "system")) as adapter:
            await getattr(adapter, restore)(str(tmp_path), handle, sessionMode="general")
            assert {"sub_agent", "plugin_delegate"}.isdisjoint(adapter._sessions[handle].agent.tools)
            result = await adapter.prompt(handle, [{"type": "text", "text": "Read the current goal."}])
            assert result.stopReason == "end_turn"
    assert llm.calls == 2


@pytest.mark.asyncio
async def test_closing_session_stream_persists_interrupted_turn(tmp_path):
    from box_agent.agent_session import AgentSession
    from box_agent.session_log import SessionLog

    session_log = SessionLog.create(
        tmp_path / "logs", session_id="stream-close", cwd=tmp_path,
    )
    try:
        session = AgentSession.create(
            config=session_config(tmp_path), llm_client=ToolThenAnswerLLM(),
            system_prompt="system", tools=[], session_log=session_log,
        )
        session.agent.add_user_message("Start a task.")
        stream = session.run_events(options=session.build_run_options(logger=None))
        try:
            async for event in stream:
                if isinstance(event, StepStart):
                    break
        finally:
            await stream.aclose()

        durable_events = [
            json.loads(line) for line in session_log.path.read_bytes().splitlines()
        ]
        turn_ends = [e for e in durable_events if e["type"] == "turn/end"]
        assert len(turn_ends) == 1
        assert turn_ends[0]["data"]["reason"] == {"kind": "interrupted"}
    finally:
        session_log.close()


@pytest.mark.asyncio
async def test_acp_legacy_state_without_config_runs_with_adapter_defaults(tmp_path):
    from box_agent.acp import BoxACPAgent, SessionState
    from box_agent.agent import Agent
    from tests.test_acp import DoneLLM, DummyConn

    config = session_config(tmp_path)
    llm = DoneLLM()
    adapter = BoxACPAgent(DummyConn(), config, llm, [], "system")
    state = SessionState(agent=Agent(
        llm_client=llm, system_prompt="system", tools=[],
        workspace_dir=str(tmp_path), deferred_mcp_loading_enabled=False,
    ))
    state.agent.add_user_message("hello")

    result = await adapter._run_turn(state, "legacy-session")

    assert result == "end_turn"
    assert state.config is config


@pytest.mark.asyncio
async def test_session_stream_owns_active_state_and_cancellation(tmp_path):
    from box_agent.agent_session import AgentSession

    session = AgentSession.create(
        config=session_config(tmp_path), llm_client=ToolThenAnswerLLM(),
        system_prompt="system", tools=[],
    )
    session.agent.add_user_message("Read the goal.")
    stream = session.run_events()
    try:
        await anext(stream)
        assert session.turn_active is True
        session.request_cancel()
        events = [event async for event in stream]
    finally:
        await stream.aclose()

    assert session.turn_active is False
    assert session.agent.last_stop_reason == "cancelled"
    assert [e.stop_reason for e in events if isinstance(e, DoneEvent)] == [StopReason.CANCELLED]


@pytest.mark.asyncio
async def test_session_stream_does_not_end_enclosing_host_turn(tmp_path):
    from box_agent.agent_session import AgentSession

    session = AgentSession.create(
        config=session_config(tmp_path), llm_client=ToolThenAnswerLLM(),
        system_prompt="system", tools=[],
    )
    session.turn_active = True
    stream = session.run_events(options=session.build_run_options(logger=None))
    await anext(stream)
    await stream.aclose()

    assert session.turn_active is True


@pytest.mark.asyncio
async def test_acp_closes_session_stream_before_returning_prompt(tmp_path):
    from box_agent.acp import BoxACPAgent
    from tests.test_lite_llm_routing import _DummyConn, _DummyLLM

    adapter = BoxACPAgent(
        _DummyConn(), session_config(tmp_path), _DummyLLM("main"), [], "system",
    )
    response = await adapter.new_session(**acp_params(SimpleNamespace(cwd=str(tmp_path))))
    state = adapter._sessions[response.sessionId]
    first = await adapter.prompt(**acp_params(SimpleNamespace(
        sessionId=response.sessionId, prompt=[{"text": "first"}],
    )))
    assert first.stopReason == "end_turn"
    # Finalizers must not reactivate a prompt after ACP reports completion.
    for _ in range(3):
        await asyncio.sleep(0)
    assert state.turn_active is False
    assert await adapter.ext_method("inject", {
        "sessionId": response.sessionId, "text": "too late", "injectionId": "late",
    }) == {"error": "no_active_turn", "injectionId": "late"}
    second = await adapter.prompt(**acp_params(SimpleNamespace(
        sessionId=response.sessionId, prompt=[{"text": "second"}],
        field_meta={"llm_binding": {"source": "builtin", "model": "next-model"}},
    )))
    assert second.stopReason == "end_turn"
    assert state.agent.llm.model == "next-model"
