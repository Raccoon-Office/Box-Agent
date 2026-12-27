"""Public host regressions for source binding, restoration and paging admission."""

from tests.acp_helpers import acp_params, resume_created_session

from hashlib import sha256
from types import SimpleNamespace

import json
import pytest

from box_agent.agent import Agent
from box_agent.events import ErrorEvent
from box_agent.runtime import run_agent_loop
from box_agent.schema import FunctionCall, Message, StreamEvent, ToolCall
from box_agent.session_log import SessionLog
from box_agent.skill_dependencies import SkillDependencyError
from box_agent.skill_runtime import SkillRuntime
from box_agent.tools.base import Tool, ToolResult
from box_agent.tools.skill_loader import SkillLoader
from box_agent.tools.skill_tool import GetSkillTool


class CapturingProvider:
    def estimate_text_tokens(self, text):
        return len(text.encode("utf-8")) // 3

    model = "offline-test"
    max_output_tokens = 1024

    def __init__(self, request_skill=None, skill_read_limit=10):
        self.requests = []
        self.request_skill = request_skill
        self.skill_read_limit = skill_read_limit

    async def generate_stream(self, messages, tools=None, **kwargs):
        self.requests.append([message.model_copy(deep=True) for message in messages])
        if self.request_skill and len(self.requests) == 1:
            yield StreamEvent(type="finish", finish_reason="tool", tool_calls=[ToolCall(
                id="read-selected", type="function", function=FunctionCall(
                    name="get_skill", arguments={"skill_name": self.request_skill, "limit": self.skill_read_limit}))])
            return
        yield StreamEvent(type="text", delta="done")
        yield StreamEvent(type="finish", finish_reason="stop")


def loader_at(path):
    folder = path / "demo"
    folder.mkdir(parents=True)
    (folder / "SKILL.md").write_text("---\nname: demo\ndescription: example\n---\nMETHOD_BODY\n")
    loader = SkillLoader(sources=[(path, "user")], skill_settings_path=path / "settings.json")
    loader.discover_skills()
    return loader


class LegacyReader(GetSkillTool):
    deny_demo = False

    def check_access(self, skill_name, *, catalog=None, refresh=True):
        denied = super().check_access(skill_name, catalog=catalog, refresh=refresh)
        if self.deny_demo and skill_name == "demo":
            return ToolResult(success=False, error="Host denied demo")
        return denied


class LegacyRuntime(SkillRuntime):
    def restore_records(self, records):
        return super().restore_records(records)


@pytest.mark.asyncio
async def test_legacy_reader_keeps_host_policy_for_directory_and_caller(tmp_path):
    reader = LegacyReader(loader_at(tmp_path / "skills"))
    assert "METHOD_BODY" in (await reader.execute("demo")).model_context
    reader.deny_demo = True
    assert (await reader.execute("demo")).error == "Host denied demo"
    provider = CapturingProvider()
    agent = Agent(llm_client=provider, system_prompt="BASE", tools=[reader], workspace_dir=str(tmp_path),
                  tool_interface_version=1, deferred_mcp_loading_enabled=False, max_steps=1)
    runtime = agent.skill_runtime
    runtime.select(["demo"])
    agent.add_user_message("selected directory method")
    assert "METHOD_BODY" not in str(agent.messages)
    runtime.register_reference("demo", "DENIED_CALLER_BODY")
    runtime.register_reference("memory", "MEMORY_ONLY_BODY")
    agent.add_user_message("use caller methods")
    events = [event async for event in agent.run_events()]
    assert not any(isinstance(event, ErrorEvent) for event in events)
    request, = provider.requests
    assert "METHOD_BODY" not in str(request) and "DENIED_CALLER_BODY" not in str(request)
    assert "MEMORY_ONLY_BODY" in str(request)
    assert not runtime.state.reads["demo"].delivered_complete
    assert (await reader._aread("demo", reader=runtime.read)).error == "Host denied demo"


@pytest.mark.parametrize("policy", ["blocked", "allowed", "filter"])
@pytest.mark.asyncio
async def test_legacy_reader_checks_memory_only_caller_scope(tmp_path, policy):
    loader = loader_at(tmp_path / "skills")
    reader = LegacyReader(loader)
    runtime = SkillRuntime(loader)
    runtime.register_reference("memory", "MEMORY_ONLY_BODY")
    reader.allowed_skill_names = frozenset({"memory"})
    reader.skill_access_filter = lambda skill: skill.source == "caller"
    assert runtime.allows_reference(reader, "memory")
    assert "MEMORY_ONLY_BODY" in (await reader._aread("memory", reader=runtime.read)).model_context
    if policy == "blocked":
        reader.blocked_skill_names = {"memory"}
    elif policy == "allowed":
        reader.allowed_skill_names = frozenset()
    else:
        reader.skill_access_filter = lambda skill: False
    assert not runtime.allows_reference(reader, "memory")
    assert not (await reader._aread("memory", reader=runtime.read)).success


def test_legacy_reader_guards_projection_and_paging_without_runtime_policy(tmp_path):
    from box_agent.context_input import DefaultContextEngine
    from box_agent.tools.engine.preparation import prepare_tools

    reader = LegacyReader(loader_at(tmp_path / "skills"))
    reader.deny_demo = True
    runtime = SkillRuntime(reader.skill_loader)
    runtime.allows_reference = None
    runtime.register_reference("demo", "DENIED_CALLER_BODY")
    runtime.register_reference("memory", "MEMORY_ONLY_BODY")
    engine = DefaultContextEngine()
    engine.configure_run(skill_engine=runtime)
    request = engine.prepare_request([Message(role="user", content="task")],
                                     prepared_tools=prepare_tools([reader]), token_limit=20000)
    assert "DENIED_CALLER_BODY" not in str(request.messages)
    assert "MEMORY_ONLY_BODY" in str(request.messages)
    assert not engine._can_page(("demo",))
    assert engine._can_page(("memory",))
    reader.blocked_skill_names = {"memory"}
    assert not engine._can_page(("memory",))


def test_caller_keyword_is_only_sent_for_caller_references(tmp_path):
    class KeywordReader(GetSkillTool):
        def check_access(self, skill_name, **kwargs):
            self.options = kwargs
            return super().check_access(skill_name, **kwargs)

    reader = KeywordReader(loader_at(tmp_path / "skills"))
    runtime = SkillRuntime(reader.skill_loader)
    assert runtime.allows_reference(reader, "demo")
    assert "caller" not in reader.options
    runtime.register_reference("memory", "MEMORY_ONLY_BODY")
    assert runtime.allows_reference(reader, "memory")
    assert reader.options["caller"] is True


def test_legacy_runtime_retries_explicit_restore_after_timeout(tmp_path):
    from box_agent.tools.skill_loader import SkillValidation

    runtime = LegacyRuntime(loader_at(tmp_path / "skills"))
    agent = Agent(llm_client=CapturingProvider(), system_prompt="BASE", tools=[], skill_runtime=runtime,
                  workspace_dir=str(tmp_path), deferred_mcp_loading_enabled=False)
    timeout = SkillDependencyError("SKILL_VALIDATION_TIMEOUT", "retry")
    with runtime.reference_scope(SkillValidation({"demo": timeout}, None, timed_out=True)):
        agent.restore_active_skill_instructions([("demo", "old", sha256(b"old").hexdigest(), 1)])
        runtime.restore_deferred_records()
    assert not runtime.read_facts
    with runtime.reference_scope(runtime.validate_references(("demo",))):
        runtime.restore_deferred_records()
    assert runtime.explicit_restore_names == {"demo"}
    assert "METHOD_BODY" in runtime.state.reads["demo"].prompt


class OtherTool(Tool):
    def __init__(self, loader):
        self.skill_loader = loader

    @property
    def name(self):
        return "other_tool"

    @property
    def description(self):
        return "Unrelated integration with its own source"

    @property
    def parameters(self):
        return {"type": "object", "properties": {}}

    async def execute(self):
        return ToolResult(success=True, content="ok")


@pytest.mark.asyncio
async def test_public_agent_binds_only_real_skill_tools_before_actual_request(tmp_path):
    loader_a, loader_b = loader_at(tmp_path / "a"), loader_at(tmp_path / "b")
    provider = CapturingProvider()
    agent = Agent(llm_client=provider, system_prompt="BASE",
                  tools=[OtherTool(loader_a), GetSkillTool(loader_b)], workspace_dir=str(tmp_path),
                  deferred_mcp_loading_enabled=False, max_steps=1)
    agent.add_user_message("task")
    _ = [event async for event in agent.run_events()]
    assert len(provider.requests) == 1
    assert agent.skill_runtime.loader is loader_b


def seed_log(root, cwd):
    log = SessionLog.create(root, session_id="restore-skill", cwd=cwd)
    log.append("skill/change", {"skills": [{"name": "demo", "sha256": sha256(b"historical").hexdigest(), "loadOrder": 1}]})
    log.flush()
    path = log.path
    log.close()
    return path


@pytest.mark.asyncio
async def test_agent_without_current_source_blocks_before_provider_and_log_write(tmp_path):
    path = seed_log(tmp_path / "sessions", tmp_path)
    before = path.read_bytes()
    log = SessionLog.open(tmp_path / "sessions", session_id="restore-skill", cwd=tmp_path)
    provider = CapturingProvider()
    try:
        agent = Agent(llm_client=provider, system_prompt="BASE", tools=[], session_log=log,
                      workspace_dir=str(tmp_path), deferred_mcp_loading_enabled=False, max_steps=1)
        agent.add_user_message("continue")
        # Acceptance is durable before a model run; preparation failure must not
        # mutate that accepted input or append runtime/provider history.
        accepted = path.read_bytes()
        assert accepted != before
        with pytest.raises(SkillDependencyError, match="No Skill source"):
            _ = [event async for event in agent.run_events()]
        assert provider.requests == []
        assert path.read_bytes() == accepted
    finally:
        log.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("skills_enabled", [False, True])
async def test_acp_without_loader_continues_without_rewriting_historical_skill_facts(tmp_path, monkeypatch, skills_enabled):
    import box_agent.acp as acp_module
    from box_agent.acp import BoxACPAgent
    from box_agent.config import AgentConfig, Config, LLMConfig, ToolsConfig

    path = seed_log(tmp_path / "sessions", tmp_path)
    before = path.read_bytes()
    monkeypatch.setattr(acp_module, "state_path", lambda name: tmp_path / name)

    class Conn:
        async def session_update(self, session_id, update, **meta):
            pass

    provider = CapturingProvider()
    config = Config(llm=LLMConfig(api_key="offline"), agent=AgentConfig(max_steps=1, workspace_dir=str(tmp_path)),
                    tools=ToolsConfig(enable_skills=skills_enabled, enable_todo=False,
                                      enable_sub_agent=False, enable_mcp=False))
    adapter = BoxACPAgent(Conn(), config, provider, [], "BASE", skill_loader=None)
    try:
        for _ in range(2):
            response = await resume_created_session(adapter, "acp-v1-cmVzdG9yZS1za2lsbA", cwd=str(tmp_path), sessionMode="general")
            state = adapter._sessions[response.sessionId]
            assert state.agent.skill_runtime.active_names == ()
            await adapter.prompt(**acp_params(SimpleNamespace(
                sessionId=response.sessionId, prompt=[{"text": "continue"}], field_meta={},
            )))
            assert provider.requests
            assert "METHOD_BODY" not in str(provider.requests)
            records = [event for event in state.agent.session_log.events if event["type"] == "skill/change"]
            assert len(records) == 1
            assert state.agent.session_log.replay().skills[0]["name"] == "demo"
            assert path.read_bytes().startswith(before)
    finally:
        await adapter.aclose()


@pytest.mark.asyncio
async def test_acp_restore_borrows_real_tool_loader_when_separate_loader_is_omitted(tmp_path, monkeypatch):
    import box_agent.acp as acp_module
    from box_agent.acp import BoxACPAgent
    from box_agent.config import AgentConfig, Config, LLMConfig, ToolsConfig

    seed_log(tmp_path / "sessions", tmp_path)
    monkeypatch.setattr(acp_module, "state_path", lambda name: tmp_path / name)

    class Conn:
        async def session_update(self, session_id, update, **meta):
            pass

    provider = CapturingProvider()
    loader = loader_at(tmp_path / "skills")
    config = Config(llm=LLMConfig(api_key="offline"), agent=AgentConfig(max_steps=1, workspace_dir=str(tmp_path)),
                    tools=ToolsConfig(enable_todo=False, enable_sub_agent=False, enable_mcp=False))
    adapter = BoxACPAgent(Conn(), config, provider, [GetSkillTool(loader)], "BASE", skill_loader=None)
    session = await resume_created_session(adapter, "acp-v1-cmVzdG9yZS1za2lsbA", cwd=str(tmp_path), sessionMode="general")
    try:
        await adapter.prompt(**acp_params(SimpleNamespace(sessionId=session.sessionId, prompt=[{"text": "continue"}], field_meta={})))
        assert adapter._sessions[session.sessionId].agent.skill_runtime.loader is loader
        assert len(provider.requests) == 1
        assert "METHOD_BODY" in str(provider.requests[0])
    finally:
        adapter._sessions[session.sessionId].agent.session_log.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("size,with_reader", [(32000, False), (100, False), (32000, True)])
async def test_explicit_material_continues_with_bounded_body_or_paging_reader(tmp_path, size, with_reader):
    provider = CapturingProvider(request_skill="first" if with_reader else None)
    root = tmp_path / "skills"
    for name in ("first", "second"):
        folder = root / name
        folder.mkdir(parents=True)
        (folder / "SKILL.md").write_text(
            f"---\nname: {name}\ndescription: example\n---\n{name.upper()}\n"
            + ("x" * 79 + "\n") * (size // 80)
        )
    loader = SkillLoader(sources=[(root, "user")], skill_settings_path=tmp_path / "settings.json")
    loader.discover_skills()
    runtime = SkillRuntime(loader)
    runtime.select(["first", "second"])
    tools = {"get_skill": GetSkillTool(loader)} if with_reader else {}
    events = [event async for event in run_agent_loop(
        llm=provider,
        messages=[Message(role="system", content="BASE"), Message(role="user", content="follow both selected methods")],
        tools=tools,
        skill_engine=runtime,
        token_limit=5000,
        max_steps=3,
    )]
    assert not any(isinstance(event, ErrorEvent) for event in events)
    assert len(provider.requests) == (2 if with_reader else 1)
    text = str(provider.requests[0])
    assert ("get_skill" in text and "paged" in text) if with_reader else ("FIRST" in text and "SECOND" in text)
    if with_reader:
        result = next(message for message in provider.requests[1] if message.role == "tool")
        assert result.tool_call_id == "read-selected"
        assert '"has_more": true' in result.content
    assert ("get_skill" in tools) == with_reader


@pytest.mark.asyncio
@pytest.mark.parametrize("with_loader", [False, True])
@pytest.mark.parametrize("operation", ["clear", "deactivate"])
async def test_explicit_removal_cancels_restoration_before_first_request(tmp_path, with_loader, operation):
    seed_log(tmp_path / "sessions", tmp_path)
    log = SessionLog.open(tmp_path / "sessions", session_id="restore-skill", cwd=tmp_path)
    provider = CapturingProvider()
    tools = [GetSkillTool(loader_at(tmp_path / "skills"))] if with_loader else []
    try:
        agent = Agent(llm_client=provider, system_prompt="BASE", tools=tools, session_log=log,
                      workspace_dir=str(tmp_path), deferred_mcp_loading_enabled=False, max_steps=1)
        if operation == "clear":
            agent.clear_active_skill_instructions()
        else:
            assert agent.deactivate_skill_instructions("demo") is True
            assert agent.deactivate_skill_instructions("demo") is False
        assert log.replay().skills == []
        for _ in range(2):
            agent.add_user_message("continue without the removed method")
            _ = [event async for event in agent.run_events()]
        assert len(provider.requests) == 2
        assert "METHOD_BODY" not in str(provider.requests)
        assert "No Skill source" not in str(provider.requests)
        assert log.replay().skills == []
    finally:
        log.close()


@pytest.mark.asyncio
async def test_removing_one_unresolved_skill_keeps_other_pending_records(tmp_path):
    log = SessionLog.create(tmp_path / "sessions", session_id="two-methods", cwd=tmp_path)
    rows = [{"name": name, "sha256": sha256(name.encode()).hexdigest(), "loadOrder": order}
            for order, name in enumerate(("first", "second"), 1)]
    log.append("skill/change", {"skills": rows})
    log.flush()
    provider = CapturingProvider()
    try:
        agent = Agent(llm_client=provider, system_prompt="BASE", tools=[], session_log=log,
                      workspace_dir=str(tmp_path), deferred_mcp_loading_enabled=False, max_steps=1)
        assert agent.deactivate_skill_instructions("first") is True
        assert log.replay().skills == [rows[1]]
        agent.add_user_message("continue")
        with pytest.raises(SkillDependencyError, match="No Skill source"):
            _ = [event async for event in agent.run_events()]
        assert provider.requests == []
        assert agent.deactivate_skill_instructions("second") is True
        _ = [event async for event in agent.run_events()]
        assert len(provider.requests) == 1
        assert log.replay().skills == []
    finally:
        log.close()


@pytest.mark.asyncio
async def test_registering_current_host_methods_preserves_other_pending_log_records(tmp_path):
    log = SessionLog.create(tmp_path / "sessions", session_id="replace-methods", cwd=tmp_path)
    rows = [{"name": name, "sha256": sha256(name.encode()).hexdigest(), "loadOrder": order}
            for order, name in enumerate(("first", "second"), 1)]
    log.append("skill/change", {"skills": rows})
    log.flush()
    provider = CapturingProvider()
    try:
        agent = Agent(llm_client=provider, system_prompt="BASE", tools=[], session_log=log,
                      workspace_dir=str(tmp_path), deferred_mcp_loading_enabled=False, max_steps=1)
        agent.activate_skill_instructions("first", "REPLACEMENT_FIRST")
        agent.activate_skill_instructions("new-method", "NEW_METHOD")
        records = log.replay().skills
        assert [row["name"] for row in records] == ["second", "first", "new-method"]
        assert records[0] == rows[1]
        assert [row["loadOrder"] for row in records] == [2, 3, 4]
        before = log.path.read_bytes()
        agent.activate_skill_instructions("new-method", "NEW_METHOD")
        assert log.path.read_bytes() == before
        agent.add_user_message("continue with the registered current methods")
        with pytest.raises(SkillDependencyError, match="No Skill source"):
            _ = [event async for event in agent.run_events()]
        assert provider.requests == []
        assert agent.deactivate_skill_instructions("second") is True
        _ = [event async for event in agent.run_events()]
        assert len(provider.requests) == 1
        assert "REPLACEMENT_FIRST" in str(provider.requests)
        assert "NEW_METHOD" in str(provider.requests)
        assert [row["name"] for row in log.replay().skills] == ["first", "new-method"]
    finally:
        log.close()


@pytest.mark.asyncio
async def test_clearing_restored_references_still_strips_verified_legacy_system_suffix(tmp_path):
    from box_agent.tools.skill_preload import build_active_skills_prompt

    provider = CapturingProvider()
    agent = Agent(llm_client=provider, system_prompt="BASE", tools=[], workspace_dir=str(tmp_path),
                  deferred_mcp_loading_enabled=False, max_steps=1)
    body = "LEGACY_METHOD_MUST_NOT_REAPPEAR"
    agent.restore_active_skill_instructions([("demo", body, sha256(body.encode()).hexdigest(), 1)])
    old_system = build_active_skills_prompt("BASE", {"demo": body})
    agent.set_system_prompt(old_system)
    agent.clear_active_skill_instructions()
    agent.add_user_message("continue without the removed method")
    _ = [event async for event in agent.run_events()]
    assert len(provider.requests) == 1
    assert provider.requests[0][0].content == "BASE"
    assert body not in str(provider.requests)
    assert agent.messages[0].content == old_system


@pytest.mark.asyncio
@pytest.mark.parametrize("caller", [False, True])
async def test_restoration_without_reader_continues_with_bounded_source_across_runs(tmp_path, caller):
    from box_agent.skill_runtime import SkillRuntime

    loader = loader_at(tmp_path / "skills")
    path = tmp_path / "skills" / "demo" / "SKILL.md"
    path.write_text("---\nname: demo\ndescription: example\n---\nMETHOD_BODY\n" + ("x" * 79 + "\n") * 500)
    provider = CapturingProvider()
    agent = Agent(llm_client=provider, system_prompt="BASE", tools=[], skill_runtime=SkillRuntime(None if caller else loader),
                  workspace_dir=str(tmp_path), deferred_mcp_loading_enabled=False, token_limit=5000, max_steps=3)
    prompt = path.read_text() if caller else "old text"
    agent.restore_active_skill_instructions([("demo", prompt, sha256(prompt.encode()).hexdigest(), 1)])
    for turn in range(2):
        agent.add_user_message("continue using the restored method")
        events = [event async for event in agent.run_events()]
        assert not any(isinstance(event, ErrorEvent) for event in events)
        assert len(provider.requests) == turn + 1
        request = "\n".join(
            message.content if isinstance(message.content, str) else "\n".join(
                block.get("text", "") for block in message.content
            ) for message in provider.requests[-1]
        )
        assert "METHOD_BODY" in request
        if not caller:
            assert json.dumps(str(path), ensure_ascii=False)[1:-1] in request
        assert '"truncated": true' in request
        assert "unavailable in the current scope" not in request
        assert agent.skill_runtime.turn_deliveries == {}
    assert "get_skill" not in agent.tools
    assert path.read_text().count("x" * 79) == 500


class RecoverableSkillStore:
    """A plugin store that rejects one Skill write, then accepts retries."""

    def __init__(self, log, failure):
        self.log, self.failure, self.armed, self.pending_flush = log, failure, True, False

    def __getattr__(self, name):
        return getattr(self.log, name)

    def append(self, kind, payload, **kwargs):
        if kind == "skill/change" and self.armed:
            self.armed = False
            if self.failure == "append":
                raise OSError("retryable Skill append failure")
            self.pending_flush = True
        return self.log.append(kind, payload, **kwargs)

    def flush(self):
        if self.pending_flush:
            self.pending_flush = False
            raise OSError("retryable Skill flush failure")
        return self.log.flush()


@pytest.mark.parametrize("operation", ["activate", "deactivate", "clear"])
@pytest.mark.parametrize("failure", ["append", "flush"])
def test_public_skill_change_retries_persistence_even_after_in_memory_change(tmp_path, operation, failure):
    seed_log(tmp_path / "sessions", tmp_path)
    log = SessionLog.open(tmp_path / "sessions", session_id="restore-skill", cwd=tmp_path)
    store = RecoverableSkillStore(log, failure)
    try:
        agent = Agent(llm_client=CapturingProvider(), system_prompt="BASE", tools=[], session_log=store,
                      workspace_dir=str(tmp_path), deferred_mcp_loading_enabled=False, max_steps=1)
        actions = {
            "activate": lambda: agent.activate_skill_instructions("demo", "CURRENT_METHOD"),
            "deactivate": lambda: agent.deactivate_skill_instructions("demo"),
            "clear": agent.clear_active_skill_instructions,
        }
        with pytest.raises(OSError, match="retryable Skill"):
            actions[operation]()
        actions[operation]()
        log.flush()
        records = log.replay().skills
        if operation == "activate":
            assert records[0]["sha256"] == sha256(b"CURRENT_METHOD").hexdigest()
        else:
            assert records == []
        before = log.path.read_bytes()
        if operation != "clear":
            actions[operation]()
            assert log.path.read_bytes() == before
    finally:
        log.close()


@pytest.mark.asyncio
async def test_next_run_retries_pending_skill_write_before_requesting_model(tmp_path):
    seed_log(tmp_path / "sessions", tmp_path)
    log = SessionLog.open(tmp_path / "sessions", session_id="restore-skill", cwd=tmp_path)
    store = RecoverableSkillStore(log, "append")
    provider = CapturingProvider()
    try:
        agent = Agent(llm_client=provider, system_prompt="BASE", tools=[], session_log=store,
                      workspace_dir=str(tmp_path), deferred_mcp_loading_enabled=False, max_steps=1)
        with pytest.raises(OSError, match="retryable Skill"):
            agent.clear_active_skill_instructions()
        agent.add_user_message("continue without any restored method")
        store.armed = True
        with pytest.raises(OSError, match="retryable Skill"):
            _ = [event async for event in agent.run_events()]
        assert provider.requests == []
        _ = [event async for event in agent.run_events()]
        assert len(provider.requests) == 1
        assert "METHOD_BODY" not in str(provider.requests)
        assert log.replay().skills == []
    finally:
        log.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("version", [1, 2])
@pytest.mark.parametrize("blocked", [False, True])
async def test_explicit_host_revision_replaces_old_locator_only_when_allowed(tmp_path, version, blocked):
    from box_agent.skill_context import SkillReferenceContext, compacted_skill_locators

    provider = CapturingProvider()
    loader = loader_at(tmp_path / "skills") if blocked else None
    tools = [GetSkillTool(loader)] if blocked else []
    agent = Agent(llm_client=provider, system_prompt="BASE", tools=tools, skill_runtime=SkillRuntime(loader),
                  workspace_dir=str(tmp_path), tool_interface_version=version,
                  deferred_mcp_loading_enabled=False, max_steps=1)
    assert agent.stable_prefix == (version == 2)
    agent.activate_skill_instructions("demo", "FIRST_HOST_BODY")
    agent.add_user_message("first task")
    _ = [event async for event in agent.run_events()]
    assert "FIRST_HOST_BODY" in str(provider.requests[-1])
    context = SkillReferenceContext(agent.skill_runtime)
    agent.messages[:] = context.compact_history(agent.messages, agent.messages[:2], max_skill_bodies=0)
    assert "demo" in compacted_skill_locators(agent.messages)
    assert "FIRST_HOST_BODY" not in str(agent.messages)

    if blocked:
        agent.tools["get_skill"].blocked_skill_names = {"demo"}
    agent.activate_skill_instructions("demo", "SECOND_HOST_BODY")
    agent.add_user_message("new task")
    _ = [event async for event in agent.run_events()]
    assert len(provider.requests) == 2
    assert "FIRST_HOST_BODY" not in str(provider.requests[-1])
    assert str(provider.requests[-1]).count("SECOND_HOST_BODY") == int(not blocked)
    assert agent.skill_runtime.state.reads["demo"].delivered_complete == (not blocked)


@pytest.mark.asyncio
@pytest.mark.parametrize("version", [1, 2])
@pytest.mark.parametrize("runtime_cls", [SkillRuntime, LegacyRuntime])
async def test_explicit_restore_without_reader_upgrades_compacted_skill_across_runs(tmp_path, version, runtime_cls):
    from box_agent.skill_context import SkillReferenceContext, compacted_skill_locators

    loader = loader_at(tmp_path / "skills")
    runtime = runtime_cls(loader)
    provider = CapturingProvider()
    agent = Agent(llm_client=provider, system_prompt="BASE", tools=[], skill_runtime=runtime,
                  workspace_dir=str(tmp_path), tool_interface_version=version,
                  deferred_mcp_loading_enabled=False, token_limit=5000, max_steps=3)
    runtime.select(["demo"])
    agent.add_user_message("first task")
    _ = [event async for event in agent.run_events()]
    assert "METHOD_BODY" in str(provider.requests[-1])
    first = runtime.state.reads["demo"]
    agent.messages[:] = SkillReferenceContext(runtime).compact_history(
        agent.messages, agent.messages[:2], max_skill_bodies=0,
    )
    assert compacted_skill_locators(agent.messages)["demo"]["revision"] == first.revision
    assert "METHOD_BODY" not in str(agent.messages)

    path = tmp_path / "skills" / "demo" / "SKILL.md"
    extra = ("x" * 79 + "\n") * 500 if version == 1 else ""
    path.write_text(path.read_text().replace("METHOD_BODY", "UPGRADED_BODY") + extra + "END_OF_METHOD\n")
    loader.discover_skills()
    agent.restore_active_skill_instructions([("demo", first.prompt, first.revision, first.order)])
    current = runtime.state.reads["demo"]
    assert current.revision != first.revision
    for turn in range(2):
        agent.add_user_message("continue with the restored method")
        events = [event async for event in agent.run_events()]
        assert not any(isinstance(event, ErrorEvent) for event in events)
        assert len(provider.requests) == turn + 2
        request = str(provider.requests[-1])
        assert request.count("UPGRADED_BODY") == 1 and "METHOD_BODY" not in request
        notice = runtime.restore_diagnostics["demo"]
        assert f"historical sha256={first.revision}" in notice and f"current sha256={current.revision}" in notice
        if version == 1:
            assert '"truncated": true' in request and "END_OF_METHOD" not in request
            assert not runtime.state.reads["demo"].delivered_complete
        else:
            assert "END_OF_METHOD" in request and notice in request
            assert runtime.state.reads["demo"].delivered_complete


@pytest.mark.asyncio
@pytest.mark.parametrize("version", [1, 2, 3])
@pytest.mark.parametrize("policy", ["fresh", "same_revision", "reader", "persistent"])
async def test_reselect_after_deactivation_can_replace_old_locator_only_without_reader(tmp_path, version, policy):
    from box_agent.skill_context import SkillReferenceContext, compacted_skill_locators

    loader = loader_at(tmp_path / "skills")
    runtime = SkillRuntime(loader)
    provider = CapturingProvider()
    tools = [GetSkillTool(loader)] if policy == "reader" else []
    agent = Agent(llm_client=provider, system_prompt="BASE", tools=tools, skill_runtime=runtime,
                  workspace_dir=str(tmp_path), tool_interface_version=version,
                  deferred_mcp_loading_enabled=False, max_steps=1)
    runtime.select(["demo"])
    agent.add_user_message("first task")
    _ = [event async for event in agent.run_events()]
    first = runtime.state.reads["demo"]
    agent.messages[:] = SkillReferenceContext(runtime).compact_history(
        agent.messages, agent.messages[:2], max_skill_bodies=0,
    )
    assert compacted_skill_locators(agent.messages)["demo"]["revision"] == first.revision
    path = tmp_path / "skills" / "demo" / "SKILL.md"
    if policy != "same_revision":
        path.write_text(path.read_text().replace("METHOD_BODY", "UPGRADED_BODY"))
        loader.discover_skills()
    if policy != "persistent":
        assert agent.deactivate_skill_instructions("demo")
        assert "demo" not in runtime.state.reads
    runtime.select(["demo"])
    for turn in range(2):
        agent.add_user_message("continue with the selected method")
        events = [event async for event in agent.run_events()]
        assert not any(isinstance(event, ErrorEvent) for event in events)
        assert len(provider.requests) == turn + 2
        request = str(provider.requests[-1])
        assert request.count("METHOD_BODY") == int(policy == "same_revision")
        assert request.count("UPGRADED_BODY") == int(policy == "fresh")


def offline_summary():
    from tests.test_context_compaction_recovery import _Summary

    class OfflineSummary(_Summary):
        context_window = 64000

        async def generate(self, *args, **kwargs):
            pytest.fail("Expected streaming summary")

    return OfflineSummary([ConnectionError("offline")])


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["retained", "cut", "truncated", "paged", "blocked"])
async def test_fallback_delivers_pending_revision_despite_old_locator(tmp_path, case):
    from dataclasses import replace

    from box_agent.events import StopReason, SummarizationEvent
    from box_agent.skill_context import compacted_skill_locators, read_reference

    root = tmp_path / "skills"
    loader = loader_at(root)
    runtime = SkillRuntime(loader)
    provider = CapturingProvider()
    tools = [GetSkillTool(loader)] if case in {"blocked", "paged"} else []
    agent = Agent(llm_client=provider, system_prompt="BASE", tools=tools, skill_runtime=runtime,
                  workspace_dir=str(tmp_path), tool_interface_version=1, token_limit=5000,
                  deferred_mcp_loading_enabled=False, max_steps=1)
    runtime.select(["demo"])
    agent.add_user_message("first task")
    _ = [event async for event in agent.run_events()]
    assert "METHOD_BODY" in str(provider.requests.pop())
    old = runtime.state.reads["demo"]
    assert old.delivered_complete

    path = root / "demo" / "SKILL.md"
    extra = "x" * 10000 if case in {"truncated", "paged"} else ""
    path.write_text(path.read_text().replace("METHOD_BODY", "UPGRADED_BODY") + extra + "END_OF_METHOD\n")
    loader.discover_skills()
    # A large model round after the selection moves the fallback cut past it.
    large_round = Message(role="assistant", content="旧" * 16000)
    retained = case in {"retained", "blocked"}
    if retained:
        agent.messages.append(large_round)
    runtime.select(["demo"])
    agent.add_user_message("continue with the selected method")
    pending, = runtime._pending_materialized_messages.values()
    metadata, upgraded = read_reference(pending.content)
    revision = metadata["revision"]
    assert revision != old.revision and "UPGRADED_BODY" in upgraded
    if not retained:
        agent.messages.append(large_round)
    if case == "blocked":
        agent.tools["get_skill"].blocked_skill_names = {"demo"}

    summary = offline_summary()
    options = replace(agent.default_run_options(), summary_llm=summary)
    modes = []
    async for event in agent.run_events(options=options):
        if isinstance(event, SummarizationEvent):
            modes.append(event.mode)
            assert not provider.requests
            assert runtime.state.reads["demo"].revision == old.revision
            assert compacted_skill_locators(agent.messages)["demo"]["revision"] == old.revision
            assert (pending in agent.messages) == (case == "retained")
    assert summary.requests and modes == ["fallback"] and event.stop_reason == StopReason.END_TURN
    request, = provider.requests
    text = "\n".join(content if isinstance(content, str) else "\n".join(b.get("text", "") for b in content)
                     for content in (message.model_content() for message in request))
    assert f"revision {revision} was read" not in text
    assert not runtime._pending_materialized_messages
    assert text.count("UPGRADED_BODY") == int(case not in {"blocked", "paged"})
    if case in {"blocked", "paged", "truncated"}:
        assert runtime.state.reads["demo"].revision == old.revision
        assert "demo" not in runtime.turn_deliveries
        if case == "paged":
            assert "Selected Skills need paged reading" in text
        if case == "truncated":
            assert '"truncated": true' in text and "END_OF_METHOD" not in text
    else:
        assert upgraded in text
        assert runtime.state.reads["demo"].revision == revision
        assert runtime.state.reads["demo"].delivered_complete
        assert runtime.turn_deliveries["demo"]["revision"] == revision


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [True, False])
async def test_fallback_does_not_acknowledge_reselected_skill_before_delivery(tmp_path, cancel):
    import asyncio
    from dataclasses import replace

    from box_agent.events import StopReason, SummarizationEvent
    from box_agent.skill_context import SkillReferenceContext, compacted_skill_locators, read_reference

    root = tmp_path / "skills"
    loader = loader_at(root)
    (root / "other").mkdir()
    (root / "other" / "SKILL.md").write_text("---\nname: other\ndescription: other\n---\nOTHER_BODY\n")
    loader.discover_skills()
    runtime = SkillRuntime(loader)
    provider = CapturingProvider()
    agent = Agent(llm_client=provider, system_prompt="BASE", tools=[], skill_runtime=runtime,
                  workspace_dir=str(tmp_path), tool_interface_version=1, token_limit=4000,
                  deferred_mcp_loading_enabled=False, max_steps=1)
    runtime.select(["demo", "other"])
    agent.add_user_message("first task")
    _ = [event async for event in agent.run_events()]
    assert len(provider.requests) == 1
    provider.requests.clear()
    old = runtime.state.reads["demo"]
    agent.messages[:] = SkillReferenceContext(runtime).compact_history(
        agent.messages, agent.messages[:2], max_skill_bodies=0,
    )
    assert compacted_skill_locators(agent.messages)["demo"]["revision"] == old.revision
    large_round = Message(role="assistant", content="旧" * 16000)
    if cancel:
        agent.messages.append(large_round)
    path = root / "demo" / "SKILL.md"
    extra = "" if cancel else "x" * 5200
    path.write_text(path.read_text().replace("METHOD_BODY", "UPGRADED_BODY") + extra + "END_OF_METHOD\n")
    loader.discover_skills()
    assert agent.deactivate_skill_instructions("demo")
    assert set(runtime.state.reads) == {"other"}
    runtime.select(["demo"])
    agent.add_user_message("continue with the selected method")
    _, upgraded = read_reference(agent.messages[-1].content)
    assert "UPGRADED_BODY" in upgraded
    if not cancel:
        # Force a cut past the pending input to exercise bounded re-projection.
        agent.messages.append(large_round)

    summary = offline_summary()
    options = replace(agent.default_run_options(), summary_llm=summary)
    stop = asyncio.Event()
    modes = []
    async for event in agent.run_events(stop, options=options):
        if isinstance(event, SummarizationEvent):
            modes.append(event.mode)
            assert not provider.requests
            assert "demo" not in runtime.state.reads
            if cancel:
                stop.set()
    assert summary.requests and modes == ["fallback"]
    assert "demo" not in runtime.state.reads
    if cancel:
        assert event.stop_reason == StopReason.CANCELLED
        assert not provider.requests
        stop.clear()
        events = [event async for event in agent.run_events(stop, options=options)]
        assert events[-1].stop_reason == StopReason.END_TURN
        assert len(provider.requests) == 1
        assert str(provider.requests[0]).count("UPGRADED_BODY") == 1
        assert runtime.state.reads["demo"].delivered_complete
        return

    assert event.stop_reason == StopReason.END_TURN
    assert len(provider.requests) == 1
    block, = [block["text"] for message in provider.requests[0] if isinstance(message.content, list)
              for block in message.content if "UPGRADED_BODY" in block.get("text", "")]
    metadata, body = read_reference(block[block.index("[Skill reference]"):])
    assert metadata["truncated"] and not metadata["complete"]
    assert upgraded.startswith(body) and len(body) < len(upgraded)
    assert "END_OF_METHOD" not in str(provider.requests[0])


@pytest.mark.asyncio
async def test_v1_denied_pending_body_is_omitted_before_request_budgeting(tmp_path):
    from dataclasses import replace
    from box_agent.events import StopReason, SummarizationEvent

    loader = loader_at(tmp_path / "skills")
    path = tmp_path / "skills" / "demo" / "SKILL.md"
    path.write_text(path.read_text() + "x" * 60000)
    loader.discover_skills()
    reader = GetSkillTool(loader)
    provider, summary = CapturingProvider(), offline_summary()
    agent = Agent(llm_client=provider, system_prompt="BASE", tools=[reader], workspace_dir=str(tmp_path),
                  tool_interface_version=1, token_limit=4000, deferred_mcp_loading_enabled=False, max_steps=1)
    agent.skill_runtime.select(["demo"])
    agent.add_user_message("use the selected method")
    body, = [m.content for m in agent.messages if "METHOD_BODY" in str(m.content)]
    assert provider.estimate_text_tokens(body) >= 20000
    reader.blocked_skill_names = {"demo"}
    options = replace(agent.default_run_options(), summary_llm=summary)
    events = [event async for event in agent.run_events(options=options)]
    assert not summary.requests
    assert not any(isinstance(event, (SummarizationEvent, ErrorEvent)) for event in events)
    assert events[-1].stop_reason == StopReason.END_TURN
    request, = provider.requests
    assert "was omitted" in str(request) and "METHOD_BODY" not in str(request)
    assert any(m.content == body for m in agent.messages)
    assert not agent.skill_runtime.read_facts


@pytest.mark.asyncio
@pytest.mark.parametrize("policy", ["blocked", "allowed", "filter"])
async def test_denied_materialized_skill_stays_unread_across_requests_and_reload(tmp_path, policy):
    from contextlib import closing
    from box_agent.events import StopReason
    from box_agent.skill_context import SkillReferenceContext

    loader = loader_at(tmp_path / "skills")
    provider = CapturingProvider()
    reader = GetSkillTool(loader)

    def deny(denied):
        if policy == "blocked":
            reader.blocked_skill_names = {"demo"} if denied else set()
        elif policy == "allowed":
            reader.allowed_skill_names = frozenset() if denied else None
        else:
            reader.skill_access_filter = lambda skill: not denied

    def host(log):
        return Agent(llm_client=provider, system_prompt="BASE", tools=[reader], session_log=log,
                     workspace_dir=str(tmp_path), tool_interface_version=1,
                     deferred_mcp_loading_enabled=False, max_steps=1)

    async def run(agent, *, visible):
        count = len(provider.requests)
        events = [event async for event in agent.run_events()]
        assert events[-1].stop_reason == StopReason.END_TURN
        assert len(provider.requests) == count + 1
        text = str(provider.requests[-1])
        assert text.count("METHOD_BODY") == int(visible)
        if visible:
            assert agent.skill_runtime.state.reads["demo"].delivered_complete
        else:
            assert "was omitted" in text
            assert not agent.skill_runtime.state.reads and not agent.session_log.replay().skills

    root = tmp_path / "sessions"
    with closing(SessionLog.create(root, session_id="pending", cwd=tmp_path)) as log:
        agent = host(log)
        agent.skill_runtime.select(["demo"])
        agent.add_user_message("use the selected method")
        assert "METHOD_BODY" in str(log.replay().messages)
        deny(True)
        await run(agent, visible=False)
        agent.add_user_message("continue")
        await run(agent, visible=False)
        agent.clear_active_skill_instructions()
        agent.add_user_message("continue after clear")
        await run(agent, visible=False)
        assert len(agent.skill_runtime._pending_materialized_messages) == 1

    with closing(SessionLog.open(root, session_id="pending", cwd=tmp_path)) as log:
        agent = host(log)
        assert "METHOD_BODY" in str(agent.messages)
        agent.add_user_message("continue after reload")
        await run(agent, visible=False)
        # A preview can be abandoned before the request commits. Granting
        # access briefly must not turn the durable input into a read fact.
        preview = SkillReferenceContext(agent.skill_runtime).prepare_request(
            agent.messages, budget_chars=50000, can_replay=lambda record: True, defer_delivery=True,
        )
        assert "METHOD_BODY" in str(preview.messages) and not agent.skill_runtime.state.reads
        await run(agent, visible=False)
        deny(False)
        agent.add_user_message("permission restored")
        await run(agent, visible=True)
        assert not agent.skill_runtime._pending_materialized_messages
        deny(True)
        agent.add_user_message("retain previously delivered history")
        await run(agent, visible=True)


@pytest.mark.asyncio
async def test_v1_retry_after_skill_input_flush_failure_rechecks_permission(tmp_path, monkeypatch):
    from contextlib import closing

    provider = CapturingProvider()
    reader = GetSkillTool(loader_at(tmp_path / "skills"))
    with closing(SessionLog.create(tmp_path / "sessions", session_id="retry", cwd=tmp_path)) as log:
        agent = Agent(llm_client=provider, system_prompt="BASE", tools=[reader], session_log=log,
                      workspace_dir=str(tmp_path), tool_interface_version=1,
                      deferred_mcp_loading_enabled=False, max_steps=1)
        agent.skill_runtime.select(["demo"])
        flush = log.flush

        def fail_after_skill_append():
            if "METHOD_BODY" in str(log.replay().messages):
                raise OSError("interrupted Skill flush")
            flush()

        with monkeypatch.context() as patch:
            patch.setattr(log, "flush", fail_after_skill_append)
            with pytest.raises(OSError, match="interrupted Skill flush"):
                agent.add_user_message("use the selected method")
        reader.blocked_skill_names = {"demo"}
        _ = [event async for event in agent.run_events()]
        request, = provider.requests
        assert "was omitted" in str(request) and "METHOD_BODY" not in str(request)
        assert not agent.skill_runtime.state.reads and not log.replay().skills


@pytest.mark.asyncio
@pytest.mark.parametrize("evidence,visible", [
    ("partial", False), ("source", False), ("path", False), ("complete", True),
    ("legacy", True), ("source_only", True), ("wrong_source_only", False),
])
async def test_v1_reload_requires_full_delivery_of_same_skill_after_denial(tmp_path, evidence, visible):
    from contextlib import closing

    loader = loader_at(tmp_path / "skills")
    reader = GetSkillTool(loader)
    provider = CapturingProvider()

    def host(log):
        return Agent(llm_client=provider, system_prompt="BASE", tools=[reader], session_log=log,
                     workspace_dir=str(tmp_path), tool_interface_version=1,
                     deferred_mcp_loading_enabled=False, max_steps=1)

    root = tmp_path / "sessions"
    with closing(SessionLog.create(root, session_id="proof", cwd=tmp_path)) as log:
        agent = host(log)
        prior = SkillRuntime(loader)
        assert prior.read("demo", limit=1 if evidence == "partial" else None).success
        record, = prior.log_records()
        if evidence == "partial":
            assert not record["deliveredComplete"] and record["deliveredRanges"] == [[0, 1]]
        elif evidence in {"source", "path"}:
            record[evidence] = "elsewhere"
        elif evidence == "legacy":
            record = {key: record[key] for key in ("name", "sha256", "loadOrder")}
        elif evidence in {"source_only", "wrong_source_only"}:
            del record["path"]
            if evidence == "wrong_source_only":
                record["source"] = "elsewhere"
        log.append("skill/change", {"skills": [record]})
        agent.skill_runtime.select(["demo"])
        agent.add_user_message("use the selected method")
        assert "METHOD_BODY" in str(log.replay().messages)
        assert not provider.requests

    reader.blocked_skill_names = {"demo"}
    with closing(SessionLog.open(root, session_id="proof", cwd=tmp_path)) as log:
        agent = host(log)
        before = log.replay().delivered_skill_revisions
        if evidence == "complete":
            agent.clear_active_skill_instructions()
            assert not log.replay().skills
        _ = [event async for event in agent.run_events()]
        request, = provider.requests
        assert ("METHOD_BODY" in str(request)) == visible
        assert ("was omitted" in str(request)) == (not visible)
        if not visible:
            assert not agent.skill_runtime.state.reads["demo"].delivered_complete
            assert log.replay().delivered_skill_revisions == before


@pytest.mark.asyncio
async def test_v1_reload_after_clear_keeps_only_delivered_revision_visible(tmp_path):
    from contextlib import closing

    loader = loader_at(tmp_path / "skills")
    provider = CapturingProvider()
    reader = GetSkillTool(loader)

    def host(log):
        return Agent(llm_client=provider, system_prompt="BASE", tools=[reader], session_log=log,
                     workspace_dir=str(tmp_path), tool_interface_version=1,
                     deferred_mcp_loading_enabled=False, max_steps=1)

    root = tmp_path / "sessions"
    with closing(SessionLog.create(root, session_id="revisions", cwd=tmp_path)) as log:
        agent = host(log)
        agent.skill_runtime.select(["demo"])
        agent.add_user_message("use the original method")
        _ = [event async for event in agent.run_events()]
        assert "METHOD_BODY" in str(provider.requests.pop())
        assert log.replay().skills[0]["deliveredComplete"]

        path = tmp_path / "skills" / "demo" / "SKILL.md"
        path.write_text(path.read_text().replace("METHOD_BODY", "DENIED_REVISION"))
        loader.discover_skills()
        agent.skill_runtime.select(["demo"])
        agent.add_user_message("use the updated method")
        reader.blocked_skill_names = {"demo"}
        _ = [event async for event in agent.run_events()]
        assert "DENIED_REVISION" not in str(provider.requests.pop())
        agent.clear_active_skill_instructions()
        assert not log.replay().skills

    with closing(SessionLog.open(root, session_id="revisions", cwd=tmp_path)) as log:
        agent = host(log)
        assert "DENIED_REVISION" in str(agent.messages)
        agent.add_user_message("continue after reload")
        _ = [event async for event in agent.run_events()]
        request, = provider.requests
        assert str(request).count("METHOD_BODY") == 1
        assert "DENIED_REVISION" not in str(request)
        assert "was omitted" in str(request)
        assert not agent.skill_runtime.state.reads and not log.replay().skills


@pytest.mark.asyncio
async def test_offline_summary_keeps_large_explicit_suffix_without_reader(tmp_path):
    from dataclasses import replace
    from box_agent.events import StopReason, SummarizationEvent
    from box_agent.skill_context import compacted_skill_locators, read_reference

    root = tmp_path / "skills"
    loader = loader_at(root)
    path = root / "demo" / "SKILL.md"
    path.write_text(path.read_text() + "x" * 6465 + "\nEND_OF_METHOD\n")
    (root / "small").mkdir()
    (root / "small" / "SKILL.md").write_text("---\nname: small\ndescription: small\n---\nSMALL_BODY\n")
    loader.discover_skills()
    runtime = SkillRuntime(loader)
    provider = CapturingProvider()
    agent = Agent(llm_client=provider, system_prompt="BASE", tools=[], skill_runtime=runtime,
                  workspace_dir=str(tmp_path), tool_interface_version=1, token_limit=5000,
                  deferred_mcp_loading_enabled=False, max_steps=1)
    agent.set_system_prompt("BASE")
    runtime.select(["small"])
    agent.add_user_message("earlier task")
    _ = [event async for event in agent.run_events()]
    assert "SMALL_BODY" in str(provider.requests.pop())
    runtime.select(["small", "demo"])
    agent.add_user_message("use both methods")
    _ = [event async for event in agent.run_events()]
    body = runtime.state.reads["demo"].prompt
    assert 2000 < provider.estimate_text_tokens(body) < 2500
    assert any(body in m.content for m in provider.requests.pop())
    # Resume at the last dispatched input, with a large earlier round that
    # forces the local cut between the two selections.
    assert agent.messages.pop().role == "assistant"
    next(m for m in agent.messages if m.role == "assistant").content = "旧" * 16000

    summary = offline_summary()
    options = replace(agent.default_run_options(), summary_llm=summary)
    events = [event async for event in agent.run_events(options=options)]
    compacted, = [event for event in events if isinstance(event, SummarizationEvent)]
    assert summary.requests and compacted.mode == "fallback"
    assert 2500 < compacted.estimated_after <= 5000
    assert events[-1].stop_reason == StopReason.END_TURN
    request, = provider.requests
    assert str(request).count("METHOD_BODY") == str(request).count("END_OF_METHOD") == 1
    assert "demo" not in compacted_skill_locators(request)
    assert any(isinstance(m.content, str) and (ref := read_reference(m.content)) and ref[1] == body
               for m in request)
    attachment, = [m for m in request if m.name == "invoked_skills"]
    assert "SMALL_BODY" in attachment.content and "METHOD_BODY" not in attachment.content
