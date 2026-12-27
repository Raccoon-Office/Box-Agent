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
async def test_legacy_reader_keeps_original_access_hook_for_directory_reads(tmp_path):
    reader = LegacyReader(loader_at(tmp_path / "skills"))
    runtime = LegacyRuntime(reader.skill_loader)
    assert "METHOD_BODY" in (await reader.execute("demo")).model_context
    assert runtime.allows_replay(reader, "demo")
    reader.deny_demo = True
    assert (await reader.execute("demo")).error == "Host denied demo"
    assert reader._read("demo", reader=runtime.read).error == "Host denied demo"
    assert not runtime.allows_replay(reader, "demo")
    runtime.register_reference("memory", "MEMORY_ONLY_BODY")
    assert runtime.allows_replay(reader, "memory")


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
async def test_restoration_without_reader_continues_with_bounded_source_across_runs(tmp_path):
    from box_agent.skill_runtime import SkillRuntime

    loader = loader_at(tmp_path / "skills")
    path = tmp_path / "skills" / "demo" / "SKILL.md"
    path.write_text("---\nname: demo\ndescription: example\n---\nMETHOD_BODY\n" + ("x" * 79 + "\n") * 500)
    provider = CapturingProvider()
    agent = Agent(llm_client=provider, system_prompt="BASE", tools=[], skill_runtime=SkillRuntime(loader),
                  workspace_dir=str(tmp_path), deferred_mcp_loading_enabled=False, token_limit=5000, max_steps=3)
    agent.restore_active_skill_instructions([("demo", "old text", sha256(b"old text").hexdigest(), 1)])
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
        assert json.dumps(str(path), ensure_ascii=False)[1:-1] in request
        assert '"truncated": true' in request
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


class SkillSummaryProvider(CapturingProvider):
    async def generate_stream(self, messages, tools=None, **kwargs):
        if kwargs.get("call_kind") == "context_summary":
            yield StreamEvent(type="text", delta="<summary>Continue the task.</summary>")
            yield StreamEvent(type="finish", finish_reason="stop")
            return
        async for event in super().generate_stream(messages, tools=tools, **kwargs):
            yield event


async def run_with_large_history(agent):
    from box_agent.events import SummarizationEvent
    from box_agent.schema import TokenUsage

    agent.messages.append(Message(role="assistant", content="x" * 60_000,
                                  usage=TokenUsage(prompt_tokens=2000, completion_tokens=10000, total_tokens=12000)))
    agent.add_user_message("continue")
    events = [event async for event in agent.run_events()]
    assert not any(isinstance(event, ErrorEvent) for event in events)
    summary, = [event for event in events if isinstance(event, SummarizationEvent)]
    assert summary.mode == "summary" and summary.summary_calls == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("version", [1, 2, 3])
@pytest.mark.parametrize("restore", [True, False], ids=["no-reader-restore", "reselect-after-tool-read"])
async def test_compaction_delivers_same_revision_exactly_once(tmp_path, version, restore):
    runtime = SkillRuntime(loader_at(tmp_path / "skills"))
    provider = SkillSummaryProvider(request_skill=None if restore else "demo", skill_read_limit=100)
    agent = Agent(llm_client=provider, system_prompt="BASE", skill_runtime=runtime,
                  tools=[] if restore else [GetSkillTool(runtime.loader)], workspace_dir=str(tmp_path),
                  deferred_mcp_loading_enabled=False, token_limit=8000, max_steps=3, tool_interface_version=version)
    body = runtime.resolve_reference("demo").prompt
    if restore:
        agent.restore_active_skill_instructions([("demo", body, sha256(body.encode()).hexdigest(), 1)])
        agent.messages.append(Message(role="user", content="old request"))
    else:
        agent.add_user_message("read demo")
        events = [event async for event in agent.run_events()]
        assert not any(isinstance(event, ErrorEvent) for event in events)
        assert any(m.role == "tool" and body in m.content for m in provider.requests[-1])
        runtime.select(["demo"])
    await run_with_large_history(agent)
    assert len(provider.requests) == (1 if restore else 3)
    assert sum(m.content.count(body) for m in provider.requests[-1] if isinstance(m.content, str)) == 1
    assert str(provider.requests[-1]).count("METHOD_BODY") == 1
    assert not runtime._pending_materialized_messages


@pytest.mark.asyncio
@pytest.mark.parametrize("version", [1, 2, 3])
@pytest.mark.parametrize("denied", [True, False])
async def test_legacy_reader_controls_caller_read_retention_and_replay(tmp_path, version, denied):
    from box_agent.context_input import DefaultContextEngine
    from box_agent.skill_context import SkillReferenceContext

    runtime = SkillRuntime(loader_at(tmp_path / "skills"))
    runtime.register_reference("demo", "CALLER_BODY")
    reader = LegacyReader(runtime.loader)
    provider = CapturingProvider()
    agent = Agent(llm_client=provider, system_prompt="BASE", skill_runtime=runtime, tools=[reader],
                  workspace_dir=str(tmp_path), deferred_mcp_loading_enabled=False, tool_interface_version=version)
    result = await reader._aread("demo", reader=runtime.read)
    assert result.success and "CALLER_BODY" in result.model_context
    reader.deny_demo = denied
    assert (await reader._aread("demo", reader=runtime.read)).success == (not denied)
    history = [*agent.messages, Message(role="user", content="read"),
               Message(role="tool", name="get_skill", tool_call_id="read", content=result.model_context)]
    engine = DefaultContextEngine()
    engine.configure_run(skill_engine=runtime)
    engine.bind_skill_reader(agent.tools)
    assert ("CALLER_BODY" in str(engine.compact_history(history, history[:2]))) == (not denied)
    agent.messages[:] = SkillReferenceContext(runtime).compact_history(history, history[:2], max_skill_bodies=0)
    agent.add_user_message("continue")
    events = [event async for event in agent.run_events()]
    assert not any(isinstance(event, ErrorEvent) for event in events)
    request, = provider.requests
    assert ("CALLER_BODY" in str(request)) == (not denied)


@pytest.mark.asyncio
async def test_directory_filter_failure_isolated_through_compaction_and_replay(tmp_path):
    from box_agent.context_input import DefaultContextEngine
    from box_agent.tools.engine.preparation import prepare_tools

    path = tmp_path / "skills"
    (path / "safe").mkdir(parents=True)
    (path / "safe/SKILL.md").write_text("---\nname: safe\ndescription: safe\n---\nSAFE_BODY\n")
    runtime = SkillRuntime(loader_at(path))
    seen = []

    def access(skill):
        seen.append(skill.name)
        if skill.name == "demo":
            raise RuntimeError("host policy failed")
        return True

    reader = GetSkillTool(runtime.loader, skill_access_filter=access)
    provider = SkillSummaryProvider()
    agent = Agent(llm_client=provider, system_prompt="BASE", skill_runtime=runtime, tools=[reader],
                  workspace_dir=str(tmp_path), deferred_mcp_loading_enabled=False, token_limit=8000,
                  tool_interface_version=2)
    agent.messages.append(Message(role="user", content="old request"))
    for name in ("demo", "safe"):
        result = runtime.read(name)
        assert result.success
        call = ToolCall(id=name, type="function", function=FunctionCall(name="get_skill", arguments={"skill_name": name}))
        agent.messages.append(Message(role="assistant", content="", tool_calls=[call]))
        agent.messages.append(Message(role="tool", name="get_skill", tool_call_id=name, content=result.model_context))
    runtime.select(["demo", "safe"])
    engine = DefaultContextEngine()
    engine.configure_run(skill_engine=runtime)
    engine.bind_skill_reader(agent.tools)
    kept = engine.compact_history(agent.messages, agent.messages[:2])
    assert "METHOD_BODY" not in str(kept) and "SAFE_BODY" in str(kept)
    locators = engine.compact_history(agent.messages, agent.messages[:2], max_skill_bodies=0)
    request = engine.prepare_request(locators, prepared_tools=prepare_tools([reader]), token_limit=42000)
    assert not request.blocked_reason and "METHOD_BODY" not in str(request.messages) and "SAFE_BODY" in str(request.messages)
    seen.clear()
    await run_with_large_history(agent)
    assert "demo" in seen and "safe" in seen
    request, = provider.requests
    assert "METHOD_BODY" not in str(request) and "SAFE_BODY" in str(request)
