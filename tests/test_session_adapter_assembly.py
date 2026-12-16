"""Managed adapter assembly behavior, using deterministic local capabilities."""

from tests.acp_helpers import acp_params, resume_created_session
from types import SimpleNamespace
import pytest
import box_agent.acp as acp
import box_agent.session_assembly as assembly
from box_agent.config import Config, AgentConfig, LLMConfig, ToolsConfig
from tests.test_acp import DummyConn, DoneLLM

@pytest.mark.asyncio
async def test_legacy_positional_session_profile_starts_without_log_restore(tmp_path):
    from box_agent.agent_session import AgentSession
    from box_agent.session_context import HostBindings, SessionOptions

    options = SessionOptions(tmp_path, None, True, "python")
    assert options.profile == "python"
    assert options.resume_session_log is False
    session = await AgentSession.open(
        config=Config(llm=LLMConfig(api_key="test"), agent=AgentConfig(enable_memory=False),
                      tools=ToolsConfig(enable_mcp=False, enable_skills=False)),
        options=options,
        host=HostBindings(llm_client=DoneLLM(), tools=[], system_prompt="system"),
    )
    try:
        assert session.plugin_session is not None
        assert session.plugin_session.resources.context.options.profile == "python"
        assert session.agent.session_log is None
    finally:
        await session.aclose()


@pytest.mark.asyncio
async def test_shared_assembly_passes_session_mode_to_workspace_tools(tmp_path):
    from box_agent.agent_session import AgentSession
    from box_agent.session_context import HostBindings, SessionOptions

    received = []

    def workspace_tools(_tools, _config, _workspace, **kwargs):
        received.append(kwargs)
        return None

    config = Config(
        llm=LLMConfig(api_key="test"),
        agent=AgentConfig(
            workspace_dir=str(tmp_path),
            enable_memory=False,
            enable_memory_extraction=False,
        ),
        tools=ToolsConfig(
            enable_mcp=False,
            enable_skills=False,
            enable_file_tools=False,
            enable_bash=False,
            enable_sub_agent=False,
        ),
    )
    session = await AgentSession.open(
        config=config,
        options=SessionOptions(
            profile="cli",
            workspace_dir=tmp_path,
            session_mode="code_agent",
        ),
        host=HostBindings(
            llm_client=DoneLLM(),
            base_tools=[],
            workspace_tools_factory=workspace_tools,
        ),
    )
    try:
        assert received and received[0]["session_mode"] == "code_agent"
        # Skills are disabled, so the code-engineering method is inlined.
        assert "# 软件工程任务规范" in session.agent.system_prompt
        assert "开放式项目分析" in session.agent.system_prompt
        assert "截断或超时" in session.agent.system_prompt
        assert "使用 Bash 执行" not in session.agent.system_prompt
        assert "没有 shell 时只依据已有上下文和读取工具确认" in session.agent.system_prompt
        assert '`get_skill("code-engineering")`' not in session.agent.system_prompt
    finally:
        await session.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("factory_kind", ["legacy", "positional_only", "opaque"])
async def test_shared_assembly_keeps_legacy_workspace_tools_factories_working(
    tmp_path, factory_kind
):
    from box_agent.agent_session import AgentSession
    from box_agent.session_context import HostBindings, SessionOptions

    calls = []

    def legacy_workspace_tools(
        tools, config, workspace_dir, *, sandbox_mode=None, allow_full_access=False,
        non_interactive=False, output=None, llm=None, permission_engine=None,
        skill_runtime_context=None, skill_loader=None, skill_access_filter=None,
        env_context=None, capability_state_provider=None,
    ):
        calls.append(workspace_dir)
        return None

    def positional_only_workspace_tools(
        tools, config, workspace_dir, session_mode=None, /, *,
        sandbox_mode=None, allow_full_access=False, non_interactive=False,
        output=None, llm=None, permission_engine=None, skill_runtime_context=None,
        skill_loader=None, skill_access_filter=None, env_context=None,
        capability_state_provider=None,
    ):
        calls.append(workspace_dir)
        return None

    factory = (
        positional_only_workspace_tools
        if factory_kind == "positional_only"
        else legacy_workspace_tools
    )
    if factory_kind == "opaque":
        factory.__signature__ = "unavailable"

    config = Config(
        llm=LLMConfig(api_key="test"),
        agent=AgentConfig(
            workspace_dir=str(tmp_path),
            enable_memory=False,
            enable_memory_extraction=False,
        ),
        tools=ToolsConfig(
            enable_mcp=False,
            enable_skills=False,
            enable_file_tools=False,
            enable_bash=False,
            enable_sub_agent=False,
        ),
    )
    session = await AgentSession.open(
        config=config,
        options=SessionOptions(
            profile="cli",
            workspace_dir=tmp_path,
            session_mode="code_agent",
        ),
        host=HostBindings(
            llm_client=DoneLLM(),
            base_tools=[],
            workspace_tools_factory=factory,
        ),
    )
    try:
        assert len(calls) == 1
    finally:
        await session.aclose()


@pytest.mark.asyncio
async def test_acp_uses_shared_preparation_and_managed_session(tmp_path, monkeypatch):
    config = Config(llm=LLMConfig(api_key="test"), agent=AgentConfig(workspace_dir=str(tmp_path), enable_memory=False), tools=ToolsConfig(enable_mcp=False, enable_skills=False, enable_file_tools=False, enable_bash=False, enable_sub_agent=False))
    calls = []
    original = assembly.prepare_prompt
    async def prompt(resources):
        calls.append(resources.context)
        await original(resources)
        resources.system_prompt += "\nASSEMBLY SENTINEL"
    monkeypatch.setattr(assembly, "prepare_prompt", prompt)
    adapter = acp.BoxACPAgent(DummyConn(), config, DoneLLM(), [], "system")
    result = await adapter.new_session(**acp_params(SimpleNamespace(cwd=None, field_meta={"utility": True})))
    state = adapter._sessions[result.sessionId]
    assert calls and calls[0].config is config
    assert "ASSEMBLY SENTINEL" in state.agent.system_prompt
    assert state.plugin_session is not None
    await adapter.aclose()
    assert state._closed


@pytest.mark.asyncio
@pytest.mark.parametrize("utility,artifact_mode", [(False, "output"), (False, "project"), (True, "output")])
async def test_acp_preparation_preserves_direct_prompt_and_tool_contract(tmp_path, monkeypatch, utility, artifact_mode):
    from box_agent.tools.execution_result_tool import build_execution_result_prompt
    from box_agent.tools.setup import add_workspace_tools, build_image_generation_prompt
    from box_agent.project_context import append_prompt_segment
    config = Config(
        llm=LLMConfig(api_key="test"),
        agent=AgentConfig(workspace_dir=str(tmp_path), enable_memory=False, enable_memory_extraction=False),
        tools=ToolsConfig(enable_mcp=False, enable_skills=False, enable_file_tools=True, enable_bash=False, enable_sub_agent=False),
    )
    class Memory:
        recalls = 0
        def read_core(self):
            return "name: deterministic test user with enough memory"
        def recall(self):
            self.recalls += 1
            return "MEMORY BLOCK"
    memory = Memory()
    recorded = []
    def workspace_tools(tools, cfg, workspace, **kwargs):
        direct = list(tools)
        add_workspace_tools(direct, cfg, workspace, **kwargs)
        scratch = add_workspace_tools(tools, cfg, workspace, **kwargs)
        recorded.append(([tool.to_schema() for tool in direct], [tool.to_schema() for tool in tools]))
        return scratch
    monkeypatch.setattr(acp, "add_workspace_tools", workspace_tools)
    adapter = acp.BoxACPAgent(DummyConn(), config, DoneLLM(), [], "BASE\n{SANDBOX_INFO}\n{FILE_DELIVERY_INFO}", memory_manager=memory)
    result = await adapter.new_session(**acp_params(SimpleNamespace(cwd=None, field_meta={"utility": utility, "artifact_mode": artifact_mode})))
    state = adapter._sessions[result.sessionId]
    resources = state.plugin_session.resources
    options = resources.context.options
    available_tools = frozenset(tool.name for tool in resources.tools)
    # The real Agent adds discovery after resource preparation. Use its actual
    # capability when comparing with the lower-level prompt builder.
    if "tool_search" in state.agent.tools:
        available_tools |= {"tool_search"}
    assert ("tool_search" in state.agent.tools) is (not utility)
    expected = adapter._build_session_prompt(
        options.session_mode, workspace=tmp_path, policy=options.effective_policy,
        env_context=state.env_context, skill_runtime_context=state.skill_runtime_context,
        enable_general_directory_policy=(not utility and options.session_mode in {None, "general"}),
        available_tools=available_tools,
    )
    if not utility:
        expected = append_prompt_segment(expected, "MEMORY BLOCK")
        expected = f"{expected.rstrip()}\n\n{build_image_generation_prompt(config, tools=available_tools)}"
        expected = append_prompt_segment(expected, build_execution_result_prompt(available_tools))
        assert recorded and recorded[0][0] == recorded[0][1]
        # ACP appends the session-owned follow-up tool after shared workspace tools.
        followup_tool = state.agent.tools["mcp_app_followup"]
        assert [tool.to_schema() for tool in resources.tools] == [
            *recorded[0][0], followup_tool.to_schema(),
        ]
    else:
        assert resources.tools == [] and recorded == []
        assert "mcp_app_followup" not in state.agent.tools
    assert resources.system_prompt == expected
    assert memory.recalls == (0 if utility else 1)
    assert state.memory_extractor is None
    await adapter.aclose()


@pytest.mark.asyncio
async def test_acp_sessions_share_runtime_and_rebind_closes_only_old_session(tmp_path, monkeypatch):
    monkeypatch.setattr(acp, "state_path", lambda _name: tmp_path / "sessions")
    config = Config(llm=LLMConfig(api_key="test"), agent=AgentConfig(workspace_dir=str(tmp_path), enable_memory=False), tools=ToolsConfig(enable_mcp=False, enable_skills=False))
    adapter = acp.BoxACPAgent(DummyConn(), config, DoneLLM(), [], "base")
    request = SimpleNamespace(cwd=str(tmp_path), field_meta={"utility": True})
    first = await adapter.new_session(**acp_params(request))
    old = adapter._sessions[first.sessionId]
    second = await resume_created_session(adapter, first.sessionId, **acp_params(request))
    current = adapter._sessions[second.sessionId]
    assert old._closed
    assert not current._closed
    assert old.plugin_session.runtime is current.plugin_session.runtime
    await adapter.aclose()
    assert current._closed


@pytest.mark.asyncio
async def test_managed_session_keeps_connector_skill_grants_for_parent_and_child(tmp_path, monkeypatch):
    from box_agent.tools.skill_loader import SKILL_SLOT_SENTINEL, SkillLoader
    from box_agent.tools.skill_catalog_tool import ListSkillsTool
    from box_agent.tools.skill_tool import GetSkillTool
    from tests.test_connector_skill_source import _write_connector_skill

    connector_root = tmp_path / "connector-skills"
    _write_connector_skill(connector_root)
    loader = SkillLoader(sources=[(connector_root, "connector")])
    loader.discover_skills()
    monkeypatch.setattr(acp, "_connected_connector_ids", lambda selected: frozenset(selected))
    config = Config(
        llm=LLMConfig(api_key="test"),
        agent=AgentConfig(workspace_dir=str(tmp_path), enable_memory=False),
        tools=ToolsConfig(enable_mcp=False, enable_skills=True, enable_sub_agent=True,
                          enable_file_tools=False, enable_bash=False),
    )
    adapter = acp.BoxACPAgent(
        DummyConn(), config, DoneLLM(), [GetSkillTool(loader), ListSkillsTool(loader)],
        f"BASE\n{SKILL_SLOT_SENTINEL}", skill_loader=loader,
    )
    try:
        response = await adapter.new_session(**acp_params(SimpleNamespace(cwd=str(tmp_path), field_meta={})))
        state = adapter._sessions[response.sessionId]
        skill_tool = state.agent.tools["get_skill"]
        catalog_tool = state.agent.tools["list_skills"]
        child_tool = state.agent.tools["sub_agent"]
        assert (await catalog_tool.execute(query="pkulaw")).raw_output["skills"] == []
        denied = await skill_tool.execute(skill_name="pkulaw")
        assert not denied.success and "not enabled" in denied.error
        denied_child = await child_tool.execute(task="Search the law", skills=["pkulaw"], required_tools=[])
        assert not denied_child.success
        catalog_update = state.skill_selector.update("pkulaw")
        assert "pkulaw" not in (catalog_update or "")
        assert "pkulaw" not in state.skill_selector.matched_skill_names

        await adapter.prompt(**acp_params(SimpleNamespace(
            sessionId=response.sessionId, prompt=[{"text": "pkulaw legal search"}],
            field_meta={"selected_connector_ids": ["pkulaw"]},
        )))
        assert state.connector_skill_grants == {"pkulaw"}
        visible = (await catalog_tool.execute(query="pkulaw")).raw_output["skills"]
        assert [row["name"] for row in visible] == ["pkulaw"]
        assert visible[0]["available"] is True
        assert (await skill_tool.execute(skill_name="pkulaw")).success
        allowed_child = await child_tool.execute(task="Search the law", skills=["pkulaw"], required_tools=[])
        assert allowed_child.success
    finally:
        await adapter.aclose()


@pytest.mark.asyncio
async def test_cli_shared_prompt_controls_model_and_session_closes(tmp_path, monkeypatch):
    import sys

    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("BOX_AGENT_HOME", raising=False)
    import box_agent.cli as cli
    # Simulate the CLI's Python 3.10 API without changing the stdlib's sys module.
    monkeypatch.setattr(cli, "sys", SimpleNamespace(**{
        key: value for key, value in vars(sys).items() if key != "exception"
    }))
    from tests.test_cli_runtime import _CaptureStreamLLM
    from box_agent.events import DoneEvent, StopReason
    config_path = tmp_path / "config.yaml"
    config_path.write_text("api_key: test\n")
    config = Config(llm=LLMConfig(api_key="test"), agent=AgentConfig(workspace_dir=str(tmp_path), enable_memory=False), tools=ToolsConfig(enable_mcp=False, enable_skills=False))
    monkeypatch.setattr(cli.Config, "get_default_config_path", staticmethod(lambda: config_path))
    monkeypatch.setattr(cli.Config, "from_yaml", staticmethod(lambda _path: config))
    monkeypatch.setattr(cli, "LLMClient", _CaptureStreamLLM)
    async def base(*args, **kwargs):
        return [], None, None, None
    monkeypatch.setattr(cli, "initialize_base_tools", base)
    monkeypatch.setattr(cli, "add_workspace_tools", lambda *args, **kwargs: None)
    original = assembly.prepare_prompt
    sessions = []
    async def prompt(resources):
        await original(resources)
        resources.system_prompt += "\nCLI SHARED MARKER"
    original_finish = assembly.finish_session
    async def finish(session, resources):
        sessions.append(session)
        await original_finish(session, resources)
    async def run(agent, **kwargs):
        assert "CLI SHARED MARKER" in agent.system_prompt
        assert kwargs["options"].kernel_services is not None
        yield DoneEvent(stop_reason=StopReason.END_TURN, final_content="done")
    monkeypatch.setattr(assembly, "prepare_prompt", prompt)
    monkeypatch.setattr(assembly, "finish_session", finish)
    monkeypatch.setattr(cli.Agent, "run_events", run)
    assert await cli.run_agent(tmp_path, task="hello", verify_api=False, sandbox_mode=False, goal_autopilot_enabled=False) == 0
    assert len(sessions) == 1 and sessions[0]._closed

@pytest.mark.asyncio
async def test_acp_unavailable_skill_state_does_not_block_managed_session(tmp_path, monkeypatch):
    config = Config(llm=LLMConfig(api_key="test"), agent=AgentConfig(workspace_dir=str(tmp_path), enable_memory=False), tools=ToolsConfig(enable_mcp=False, enable_skills=False))
    original_factory = acp.Agent
    closed = []
    original_tools = assembly.prepare_tools
    async def tools(resources):
        await original_tools(resources)
        resources.cleanup.callback(closed.append, resources.context.session_key)
    def agent_factory(**kwargs):
        agent = original_factory(**kwargs)
        agent.restored_skills = [{"name": "missing", "sha256": "hash", "loadOrder": 0}]
        return agent
    monkeypatch.setattr(acp, "Agent", agent_factory)
    monkeypatch.setattr(assembly, "prepare_tools", tools)
    adapter = acp.BoxACPAgent(DummyConn(), config, DoneLLM(), [], "system")
    result = await adapter.new_session(**acp_params(SimpleNamespace(cwd=None, field_meta={"utility": True})))
    assert adapter._sessions[result.sessionId].plugin_session is not None
    assert closed == []
    await adapter.aclose()
    assert len(closed) == 1
    assert adapter._plugin_runtime._sessions == {}


@pytest.mark.asyncio
async def test_acp_finish_failure_releases_unpublished_session(tmp_path, monkeypatch):
    config = Config(llm=LLMConfig(api_key="test"), agent=AgentConfig(workspace_dir=str(tmp_path), enable_memory=False), tools=ToolsConfig(enable_mcp=False, enable_skills=False))
    closed = []
    original_tools = assembly.prepare_tools

    async def tools(resources):
        await original_tools(resources)
        resources.cleanup.callback(closed.append, resources.context.session_key)

    async def finish(session, resources):
        raise ValueError("session finalization failed")

    monkeypatch.setattr(assembly, "prepare_tools", tools)
    monkeypatch.setattr(assembly, "finish_session", finish)
    adapter = acp.BoxACPAgent(DummyConn(), config, DoneLLM(), [], "system")
    with pytest.raises(ValueError, match="session finalization failed"):
        await adapter.new_session(**acp_params(SimpleNamespace(cwd=None, field_meta={"utility": True})))
    assert len(closed) == 1
    assert adapter._sessions == {}
    assert adapter._plugin_runtime._sessions == {}
    await adapter.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("existing", [False, True])
@pytest.mark.parametrize("failure", ["trace", "cancelled", "response"])
async def test_acp_late_initialization_failure_releases_resources_and_allows_retry(
    tmp_path, monkeypatch, existing, failure,
):
    import asyncio
    from box_agent.session_log import SessionLog

    profile = tmp_path / "profile"
    workspace = profile / "workspace"
    monkeypatch.setenv("BOX_AGENT_HOME", str(profile))
    config = Config(
        llm=LLMConfig(api_key="test"),
        agent=AgentConfig(workspace_dir=str(workspace), enable_memory=False, max_steps=1),
        tools=ToolsConfig(enable_mcp=False, enable_skills=False, enable_sub_agent=False),
    )
    closed = []
    original_tools = assembly.prepare_tools

    async def tools(resources):
        await original_tools(resources)
        resources.cleanup.callback(closed.append, resources.context.session_key)

    monkeypatch.setattr(assembly, "prepare_tools", tools)
    adapter = acp.BoxACPAgent(DummyConn(), config, DoneLLM(), [], "system")
    request = {"cwd": str(workspace)}
    allocated = acp.uuid7()
    try:
        if existing:
            session = await adapter.new_session(**request)
            await adapter.prompt(session.session_id, [{"type": "text", "text": "kept history"}])

        with monkeypatch.context() as failing:
            if not existing:
                failing.setattr(acp, "uuid7", lambda: allocated)
            expected_error = asyncio.CancelledError if failure == "cancelled" else ValueError
            expected_message = "late initialization failed"

            def fail(*args, **kwargs):
                raise expected_error(expected_message)

            failing.setattr(acp, "NewSessionResponse" if failure == "response" else "SessionTraceWriter", fail)
            # Python 3.10 can drop a cancelled child task's exception message.
            match = None if failure == "cancelled" else expected_message
            with pytest.raises(expected_error, match=match):
                if existing:
                    await adapter.resume_session(session_id=session.session_id, **request)
                else:
                    await adapter.new_session(**request)

        assert len(closed) == 1 + existing
        assert adapter._sessions == {}
        assert adapter._plugin_runtime._sessions == {}
        assert adapter._session_bindings_in_progress == {}
        restored = SessionLog.open(profile / "sessions", session_id=session.session_id if existing else str(allocated), cwd=workspace)
        try:
            if existing:
                assert any(message.content == "kept history" for message in restored.replay().messages)
        finally:
            restored.close()

        session = (await resume_created_session(adapter, session.session_id, **request) if existing
                   else await adapter.new_session(**request))
        state = adapter._sessions[session.session_id]
        if existing:
            assert any(message.content == "kept history" for message in state.agent.messages)
        result = await adapter.prompt(session.session_id, [{"type": "text", "text": "retry succeeded"}])
        assert result.stop_reason == "end_turn"
    finally:
        # Also release leaked locks when running the regression against the baseline.
        logs = [session.owner.agent.session_log for session in adapter._plugin_runtime._sessions.values()
                if session.owner is not None and session.owner.agent.session_log is not None]
        await adapter.aclose()
        for session_log in logs:
            session_log.close()


@pytest.mark.asyncio
async def test_acp_initialization_error_keeps_primary_error_and_unlocks_when_cleanup_fails(
    tmp_path, monkeypatch,
):
    from box_agent.plugins.host import PluginCleanupError
    from box_agent.session_log import SessionLog
    from box_agent.user_paths import state_path

    config = Config(
        llm=LLMConfig(api_key="test"),
        agent=AgentConfig(workspace_dir=str(tmp_path), enable_memory=False),
        tools=ToolsConfig(enable_mcp=False, enable_skills=False, enable_sub_agent=False),
    )
    original_tools = assembly.prepare_tools
    primary_error = ValueError("trace initialization failed")
    cleanup_error = RuntimeError("resource cleanup failed")
    closed = []

    def close():
        closed.append(True)
        if len(closed) == 1:
            raise cleanup_error

    async def tools(resources):
        await original_tools(resources)
        resources.cleanup.callback(close)

    def fail_trace(**kwargs):
        raise primary_error

    monkeypatch.setattr(assembly, "prepare_tools", tools)
    adapter = acp.BoxACPAgent(DummyConn(), config, DoneLLM(), [], "system")
    request = {"cwd": str(tmp_path)}
    allocated = acp.uuid7()
    try:
        with monkeypatch.context() as failing:
            failing.setattr(acp, "uuid7", lambda: allocated)
            failing.setattr(acp, "SessionTraceWriter", fail_trace)
            with pytest.raises(ValueError, match="trace initialization failed") as caught:
                await adapter.new_session(**request)
        assert caught.value is primary_error
        assert isinstance(primary_error.__cause__, PluginCleanupError)
        assert primary_error.__cause__.errors == (cleanup_error,)
        assert closed == [True]
        assert adapter._sessions == {}
        restored = SessionLog.open(state_path("sessions"), session_id=str(allocated), cwd=tmp_path)
        restored.close()
        await adapter.new_session(**request)
    finally:
        logs = [session.owner.agent.session_log for session in adapter._plugin_runtime._sessions.values()
                if session.owner is not None and session.owner.agent.session_log is not None]
        await adapter.aclose()
        for session_log in logs:
            session_log.close()


@pytest.mark.asyncio
async def test_owned_client_cleanup_preserves_primary_error_without_python311_api(monkeypatch):
    import sys

    monkeypatch.delattr(sys, "exception", raising=False)
    closed = []

    class PrimaryError(ValueError):
        add_note = None

    class Client:
        async def aclose(self):
            closed.append(self)
            raise RuntimeError("cleanup failed")

    client = Client()
    with pytest.raises(PrimaryError, match="task failed") as caught:
        try:
            raise PrimaryError("task failed")
        finally:
            await assembly.close_owned_clients([client, client])
    assert closed == [client]
    assert isinstance(caught.value.__cause__, RuntimeError)


@pytest.mark.parametrize("source", ["implicit", "configured-empty", "configured-root", "host-root"])
def test_session_permission_policy_fills_only_missing_workspace_root(tmp_path, source):
    from box_agent.config import FilesystemPermissions, Officev3Config, Officev3Paths, Officev3Permissions

    workspace = tmp_path / "workspace"
    declared = tmp_path / "declared-root"
    allowed = tmp_path / "allowed"
    config = Config(llm=LLMConfig(api_key="test"), agent=AgentConfig(), tools=ToolsConfig())
    expected_root = str(workspace)
    expected_scope = "session_workspace"
    expected_allowed = ()
    filesystem_policy = None
    if source.startswith("configured"):
        officev3 = Officev3Config(
            permissions=Officev3Permissions(filesystem=FilesystemPermissions(
                scope="custom", allowed_directories=[str(allowed)],
            )),
            paths=Officev3Paths(session_workspace_root=str(declared) if source == "configured-root" else ""),
        )
        officev3._present = True
        config.officev3 = officev3
        expected_scope = "custom"
        expected_allowed = (str(allowed),)
        if source == "configured-root":
            expected_root = str(declared)
    elif source == "host-root":
        filesystem_policy = {"session_workspace_root": str(declared), "allowed_directories": [str(allowed)]}
        expected_root = str(declared)
        expected_allowed = (str(allowed),)
    policy = assembly.build_session_permission_policy(config, workspace, None, filesystem_policy)
    assert policy.session_workspace_root == expected_root
    assert policy.filesystem_scope == expected_scope
    assert policy.allowed_directories == expected_allowed


@pytest.mark.asyncio
@pytest.mark.parametrize("auto_resolve", [True, False])
async def test_shared_assembly_wires_unattended_decision_resolution(tmp_path, auto_resolve):
    from box_agent.agent_session import AgentSession
    from box_agent.session_context import HostBindings, SessionOptions
    from box_agent.tools.request_user_decision_tool import RequestUserDecisionTool

    config = Config(
        llm=LLMConfig(api_key="test"),
        agent=AgentConfig(workspace_dir=str(tmp_path), enable_memory=False, enable_memory_extraction=False),
        tools=ToolsConfig(enable_mcp=False, enable_skills=False, enable_file_tools=False,
                          enable_bash=False, enable_sub_agent=False),
    )
    session = await AgentSession.open(
        config=config,
        options=SessionOptions(profile="cli", workspace_dir=tmp_path,
                               auto_resolve_decisions=auto_resolve),
        host=HostBindings(llm_client=DoneLLM(), base_tools=[]),
    )
    try:
        tools = session.agent.tools
        decision = tools["request_user_decision"] if isinstance(tools, dict) else next(
            tool for tool in tools if tool.name == "request_user_decision"
        )
        assert isinstance(decision, RequestUserDecisionTool)
        assert decision._auto_resolve_defaults is auto_resolve
    finally:
        await session.aclose()


@pytest.mark.parametrize("profile,expected", [("cli", "cli"), ("acp", None), ("python", None)])
async def test_shared_assembly_marks_only_cli_skill_entry(tmp_path, monkeypatch, profile, expected):
    """Skill scripts skip the client's export choice card only in CLI sessions."""
    from box_agent.agent_session import AgentSession
    from box_agent.session_context import HostBindings, SessionOptions
    from box_agent.tools.bash_tool import BashTool

    monkeypatch.delenv("BOX_AGENT_SKILL_ENTRY", raising=False)
    config = Config(
        llm=LLMConfig(api_key="test"),
        agent=AgentConfig(workspace_dir=str(tmp_path), enable_memory=False, enable_memory_extraction=False),
        tools=ToolsConfig(enable_mcp=False, enable_skills=False, enable_file_tools=False,
                          enable_bash=True, enable_sub_agent=False),
    )
    session = await AgentSession.open(
        config=config,
        options=SessionOptions(profile=profile, workspace_dir=tmp_path),
        host=HostBindings(llm_client=DoneLLM(), base_tools=[]),
    )
    try:
        tools = session.agent.tools
        bash = next(t for t in (tools.values() if isinstance(tools, dict) else tools)
                    if isinstance(t, BashTool))
        assert (bash._subprocess_env or {}).get("BOX_AGENT_SKILL_ENTRY") == expected
    finally:
        await session.aclose()


def test_session_options_keep_legacy_positional_order():
    from box_agent.session_context import SessionOptions

    options = SessionOptions(
        "/tmp/work", None, False, "python", False, True, "code_agent", False, "default",
    )
    assert options.session_mode == "code_agent"
    assert options.allow_full_access is False
    assert options.permission_mode == "default"
    assert options.sandbox_mode is False
    assert options.non_interactive is True
    assert options.auto_resolve_decisions is False
