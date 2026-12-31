"""Exercise the ordinary Box-Agent entry points with local model and ACP fixtures."""

import asyncio
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock

import pytest

from box_agent.acp import BoxACPAgent
from box_agent.api import RunRequest
from box_agent.plugins.self_evolve import run_qa
from box_agent.plugins.self_evolve.runtime import ExperienceRuntime
from box_agent.plugins.self_evolve.skill_documents import BEGIN
from box_agent.schema import FunctionCall, StreamEvent, ToolCall
from tests.self_evolve_test_support import PROGRESS_TIMEOUT
from tests.test_self_evolve_qa_switches import open_session, seed_experience
from tests.test_self_evolve_skill_delivery import LearningProvider, config_at
from box_agent.sdk import AgentClient
from box_agent.session_log import SessionLog
from box_agent.tools.skill_tool import GetSkillTool
from tests.acp_host.probe import AcpHostProbe, RpcError
from tests.test_skill_entry_boundaries import CapturingProvider, loader_at


@pytest.mark.parametrize("mode", ["default", "opt-in", "borrowed"])
async def test_sdk_learning_uses_run_session_even_when_storage_id_differs(tmp_path, mode):
    calls = []

    class Provider(LearningProvider):
        async def generate_stream(self, messages, tools=None, **kwargs):
            calls.append(("chat", kwargs.get("session_id")))
            async for event in super().generate_stream(messages, tools, **kwargs):
                yield event

        async def generate(self, messages, tools=None, *, call_kind="", **kwargs):
            if call_kind.startswith("experience_"):
                calls.append((call_kind, kwargs.get("session_id")))
            return await super().generate(messages, tools, call_kind=call_kind, **kwargs)

    config = config_at(tmp_path, enabled=mode != "opt-in")
    log = SessionLog.create(tmp_path / "logs", session_id="storage", cwd=tmp_path) if mode == "borrowed" else None
    session, runtime = await open_session(None, config, loader_at(tmp_path / "skills"), Provider(), log)
    try:
        metadata = {"self_evolve": {"learn": True}} if mode == "opt-in" else {}
        result = await AgentClient(session).run(RunRequest("run", "upstream", "Read demo", metadata=metadata))
        assert result.stop_reason == "end_turn"
        await runtime.drain()
        job, = runtime.store.jobs()
        assert job["state"] == "completed"
        assert job["locator"]["session_id"] != "upstream"
        await runtime.reextract_facts(job["qa_id"], identity="correction")
        assert ("chat", "upstream") in calls
        assert [kind for kind, _ in calls if kind != "chat"] == [
            "experience_extract", "experience_consolidate", "experience_extract",
        ]
        assert {sid for _, sid in calls} == {"upstream"}
    finally:
        await session.aclose()
        if log is not None:
            log.close()


async def test_default_sdk_session_can_opt_in_later_without_changing_the_host_catalog(tmp_path):
    config = config_at(tmp_path)
    config.plugins.clear()
    loader = loader_at(tmp_path / "skills")
    session, runtime = await open_session(None, config, loader, CapturingProvider())
    try:
        assert session.agent.skill_runtime.loader is loader
        _ = [event async for event in run_qa(session, "Defaults")]
        assert not runtime.directory.exists()
        assert session.agent.session_log is None
        seed_experience(runtime, loader.get_skill("demo"))
        session.agent.skill_runtime.select(["demo"])
        _ = [event async for event in run_qa(session, "Show the method", use_experience=True)]
        assert "PUBLISHED" in session.skill_loader.get_skill("demo").content
        assert "PUBLISHED" in (await session.agent.tools["get_skill"].execute("demo")).content
        assert "PUBLISHED" not in loader.get_skill("demo").content
        _ = [event async for event in run_qa(session, "Defaults again")]
        assert "PUBLISHED" not in (await session.agent.tools["get_skill"].execute("demo")).content
        assert not (runtime.directory / "local-learning.sqlite3").exists()
    finally:
        await session.aclose()


async def test_agent_client_applies_request_metadata_before_selection_and_keeps_it_in_the_runner(tmp_path):
    config = config_at(tmp_path, enabled=False)
    loader = loader_at(tmp_path / "skills")
    llm = CapturingProvider()
    session, runtime = await open_session(None, config, loader, llm)
    client = AgentClient(session)
    try:
        seed_experience(runtime, loader.get_skill("demo"))
        session.agent.skill_runtime.select(["demo"])
        switches = {"learn": True, "use_experience": True}
        handle = await client.start(RunRequest("one", "sdk", "Explain", metadata={"self_evolve": switches}))
        switches.update(learn=False, use_experience=False)
        async with handle:
            assert (await handle.result()).stop_reason == "end_turn"
        await runtime.drain()
        assert any(BEGIN in str(m.content) for m in llm.requests[0] if m.source == "runtime")
        assert "PENDING" in (await session.agent.tools["get_skill"].execute("demo")).content
        assert [job["state"] for job in runtime.store.jobs()] == ["completed"]
        assert (await client.run(RunRequest("two", "sdk", "Next"))).stop_reason == "end_turn"
        assert BEGIN not in (await session.agent.tools["get_skill"].execute("demo")).content
        assert len(list(session.agent.session_log.events_of_type("experience/subjects"))) == 1
    finally:
        await session.aclose()


@pytest.mark.parametrize("keep_learning", [True, False])
async def test_acp_can_prompt_and_close_during_extraction_then_publish(tmp_path, monkeypatch, keep_learning):
    config = config_at(tmp_path, learn=True, use_experience=False)
    loader = loader_at(tmp_path / "skills")
    llm = LearningProvider()
    started, release = asyncio.Event(), asyncio.Event()
    generate = llm.generate

    async def delayed_extract(messages, *args, call_kind="", **kwargs):
        if call_kind == "experience_extract":
            started.set()
            await release.wait()
        return await generate(messages, *args, call_kind=call_kind, **kwargs)

    monkeypatch.setattr(llm, "generate", delayed_extract)
    adapter = BoxACPAgent(AsyncMock(), config, llm, [GetSkillTool(loader)], "BASE", skill_loader=loader)
    try:
        capability = (await adapter.initialize(1)).field_meta["selfEvolve"]
        assert capability["defaults"] == {"learn": True, "useExperience": False}
        session = await adapter.new_session(cwd=str(tmp_path), mcp_servers=[], sessionMode="general")
        state = adapter._sessions[session.session_id]
        runtime = state.plugin_session.activation.registry.require(ExperienceRuntime)
        path = seed_experience(runtime, loader.get_skill("demo"))
        await adapter.prompt(session.session_id, [{"type": "text", "text": "Try the method."}])
        await asyncio.wait_for(started.wait(), PROGRESS_TIMEOUT)
        result = await asyncio.wait_for(adapter.prompt(
            session.session_id, [{"type": "text", "text": "Show me the available advice."}],
            selectedSkillNames=["demo"], selfEvolve={"learn": keep_learning, "useExperience": True},
        ), PROGRESS_TIMEOUT)
        assert result.stop_reason == "end_turn"
        assert any("PENDING" in str(m.content) for m in llm.requests[-1] if m.source == "runtime")
        assert len(list(state.agent.session_log.events_of_type("experience/subjects"))) == 1 + keep_learning
        assert config.plugins["self_evolve"]["learn"] is True
        await asyncio.wait_for(adapter.close_session(session.session_id), PROGRESS_TIMEOUT)
        assert session.session_id not in adapter._sessions
        assert not llm.learning
        release.set()
        await asyncio.wait_for(runtime.drain(), PROGRESS_TIMEOUT)
        assert llm.learning == ["experience_extract", "experience_consolidate"]
        assert [job["state"] for job in runtime.store.jobs()] == ["completed"] * (1 + keep_learning)
        assert "先核对已安装的名称。" in path.read_text()
    finally:
        release.set()
        await adapter.aclose()


@pytest.mark.parametrize("window", [160_000, 64_000])
async def test_acp_learning_uses_the_selected_endpoint_even_on_a_deferred_switch(tmp_path, monkeypatch, window):
    config = config_at(tmp_path)
    config.llm.context_window = 100_000
    loader = loader_at(tmp_path / "skills")
    sessions = []

    class RecordingProvider(LearningProvider):
        async def generate(self, messages, *args, call_kind="", **kwargs):
            if call_kind in ("experience_extract", "experience_consolidate"):
                sessions.append(kwargs.get("session_id"))
            return await super().generate(messages, *args, call_kind=call_kind, **kwargs)

    original, selected = RecordingProvider(), RecordingProvider()
    original.api_base, selected.api_base = "https://one.invalid/v1", "https://two.invalid/v1"
    adapter = BoxACPAgent(AsyncMock(), config, original, [GetSkillTool(loader)], "BASE", skill_loader=loader)
    try:
        session = await adapter.new_session(cwd=str(tmp_path), mcp_servers=[], sessionMode="general")
        state = adapter._sessions[session.session_id]
        runtime = state.plugin_session.activation.registry.require(ExperienceRuntime)
        monkeypatch.setattr(adapter, "_llm_for_binding", lambda binding: selected)
        reply = await adapter.prompt(session.session_id, [{"type": "text", "text": "Change service."}],
                                     llmBinding={"source": "builtin", "model": "alternate",
                                                 "contextWindow": window, "maxTokens": 1024})
        assert reply.stop_reason == "end_turn" and selected.requests
        await runtime.drain()
        assert original.learning == []
        assert selected.learning == ["experience_extract", "experience_consolidate"]
        first, = runtime.store.jobs()
        monkeypatch.setattr(adapter, "_llm_for_binding", lambda binding: original)
        await adapter.prompt(session.session_id, [{"type": "text", "text": "Switch back."}],
                             llmBinding={"source": "builtin", "model": "original",
                                         "contextWindow": 100_000, "maxTokens": 1024})
        await runtime.drain()
        assert original.learning == selected.learning == ["experience_extract", "experience_consolidate"]
        assert state.upstream_session_id and sessions == [state.upstream_session_id] * 4
        second = runtime.store.jobs()[-1]
        assert first["locator"]["learning_route"] != second["locator"]["learning_route"]
        assert ".invalid" not in json.dumps([first["locator"], second["locator"]])
    finally:
        await adapter.aclose()


async def test_acp_autopilot_learns_one_prompt_including_the_successful_retry(tmp_path):
    class RetryProvider(LearningProvider):
        async def generate_stream(self, messages, tools=None, **kwargs):
            if len(self.requests) == 3:
                # The first run read demo, failed to read absent, then ended.
                await runtime.drain()
                during.extend(runtime.store.jobs())
                self.requests.append([])
                yield StreamEvent(type="finish", finish_reason="tool", tool_calls=[ToolCall(
                    id="read-2", type="function", function=FunctionCall(
                        name="get_skill", arguments={"skill_name": "demo"}))])
            else:
                async for event in super().generate_stream(messages, tools=tools, **kwargs):
                    yield event

        async def generate(self, messages, *args, call_kind="", **kwargs):
            if call_kind == "experience_extract":
                windows.append(json.loads(messages[1].content))
            return await super().generate(messages, *args, call_kind=call_kind, **kwargs)

    config = config_at(tmp_path, learn=True, use_experience=False)
    config.agent.goal_autopilot_enabled = True
    config.agent.goal_autopilot_max_turns = 1
    loader = loader_at(tmp_path / "skills")
    during, windows = [], []
    adapter = BoxACPAgent(AsyncMock(), config, RetryProvider(), [GetSkillTool(loader)], "BASE", skill_loader=loader)
    try:
        session = await adapter.new_session(cwd=str(tmp_path), mcp_servers=[], sessionMode="general",
                                            goal={"objective": "finish this", "status": "active"})
        state = adapter._sessions[session.session_id]
        runtime = state.plugin_session.activation.registry.require(ExperienceRuntime)
        result = await adapter.prompt(session.session_id, [{"type": "text", "text": "Try the method."}])
        assert result.field_meta["goalAutopilot"]["continuations"] == 1
        await runtime.drain()
        assert not during
        job, = runtime.store.jobs()
        assert job["state"] == "completed"
        window, = windows
        assert window["failed_round"][0]["result"]["success"] is False
        assert window["following_rounds"][0][0]["result"]["success"] is True
        assert window["following_rounds"][0][0]["arguments"] == {"skill_name": "demo"}
        assert len(runtime.records.load("demo")["observations"]) == 1
        assert runtime.reader.read_job(job["locator"]).job["qa_id"] == job["qa_id"]
    finally:
        await adapter.aclose()


async def test_invalid_optional_config_leaves_acp_chat_available_without_advertising_learning(tmp_path):
    config = config_at(tmp_path, learn="invalid")
    adapter = BoxACPAgent(AsyncMock(), config, CapturingProvider(), [], "BASE")
    try:
        assert "selfEvolve" not in (await adapter.initialize(1)).field_meta
        response = await adapter.new_session(cwd=str(tmp_path), mcp_servers=[])
        result = await adapter.prompt(response.session_id, [{"type": "text", "text": "Hello"}])
        assert result.stop_reason == "end_turn"
        assert config.plugins["self_evolve"]["learn"] == "invalid"
        assert not (tmp_path / "state").exists()
    finally:
        await adapter.aclose()


@pytest.mark.parametrize("learn", [False, True])
@pytest.mark.parametrize("use_experience", [False, True])
async def test_acp_switches_apply_before_host_skill_selection_and_to_learning(tmp_path, learn, use_experience):
    config = config_at(tmp_path, learn=not learn, use_experience=not use_experience)
    loader = loader_at(tmp_path / "skills")
    original_tool = GetSkillTool(loader)
    llm = CapturingProvider()
    adapter = BoxACPAgent(AsyncMock(), config, llm, [original_tool], "BASE", skill_loader=loader)
    try:
        response = await adapter.new_session(cwd=str(tmp_path), mcp_servers=[], sessionMode="general")
        session = adapter._sessions[response.session_id]
        runtime = session.plugin_session.activation.registry.require(ExperienceRuntime)
        seed_experience(runtime, loader.get_skill("demo"))
        result = await adapter.prompt(
            response.session_id, [{"type": "text", "text": "Explain this method."}],
            selectedSkillNames=["demo"],
            selfEvolve={"learn": learn, "useExperience": use_experience},
        )
        assert result.stop_reason == "end_turn"
        supplied = [m.content for m in llm.requests[0] if m.source == "runtime" and "METHOD_BODY" in m.content]
        assert len(supplied) == 1
        assert (BEGIN in supplied[0]) == use_experience
        read = await session.agent.tools["get_skill"].execute("demo")
        assert (BEGIN in read.content) == use_experience
        if use_experience and not learn:
            assert "PUBLISHED" in supplied[0] and "PUBLISHED" in read.content
        assert original_tool.skill_loader is loader and BEGIN not in loader.get_skill("demo").content
        await runtime.drain()
        assert len(list(session.agent.session_log.events_of_type("experience/subjects"))) == int(learn)
        if learn:
            assert [job["state"] for job in runtime.store.jobs()] == ["completed"]
        else:
            assert not (runtime.directory / "local-learning.sqlite3").exists()
        await adapter.prompt(response.session_id, [{"type": "text", "text": "Next turn"}],
                             selfEvolve={"useExperience": False})
        assert BEGIN not in (await session.agent.tools["get_skill"].execute("demo")).content
        assert len(list(session.agent.session_log.events_of_type("experience/subjects"))) == 1
    finally:
        await adapter.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("user_id", ["alice", "a" * 257], ids=["ordinary", "long-user-id"])
async def test_experience_overrides_are_scoped_to_one_acp_prompt_and_bad_metadata_leaves_peer_usable(user_id):
    repository = Path(__file__).resolve().parents[1]
    workspace = repository / "workspace"
    workspace.mkdir(exist_ok=True)
    with TemporaryDirectory(prefix="experience-sdk-", dir=workspace) as directory:
        root = Path(directory)
        probe = AcpHostProbe(command=[sys.executable, "-m", "tests.desktop_runtime_fixture"], cwd=repository,
                             env={"BOX_AGENT_DESKTOP_TEST_ROOT": str(root)}, timeout_s=30)
        await probe.start()
        try:
            initialized = await probe.initialize()
            assert initialized["_meta"]["selfEvolve"] == {
                "protocolVersion": 1, "defaults": {"learn": False, "useExperience": False},
            }
            identity = {"tenantId": "team", "userId": user_id}
            first = await probe.session_new(cwd=directory, meta={"memory": identity})
            peer = await probe.session_new(cwd=directory)
            for invalid in (["learn"], {"learn": "false"}, {"useExperience": 1}):
                with pytest.raises(RpcError) as error:
                    await probe.session_prompt(first, "bad", meta={"turnId": "one", "selfEvolve": invalid})
                assert error.value.code == -32602
                assert error.value.data["code"] == "INVALID_SELF_EVOLVE"
            result = await probe.session_prompt(peer, "peer")
            assert result["stopReason"] == "end_turn"
            result = await probe.session_prompt(first, "learn", meta={
                "turnId": "one", "selfEvolve": {"learn": True, "useExperience": False, "future": {}},
            })
            assert result["stopReason"] == "end_turn"
            await probe.session_prompt(first, "default")
            await probe.session_prompt(peer, "read only", meta={"selfEvolve": {"useExperience": True}})
        finally:
            await probe.stop()
        owners = [record["data"] for path in (root / "profile/sessions").rglob("*.jsonl")
                  for line in path.read_text().splitlines()
                  if (record := json.loads(line)).get("type") == "experience/subjects"]
        assert [(item["turn"], item["scope"]) for item in owners] == [(1, {"tenant": "team", "user": user_id})]
