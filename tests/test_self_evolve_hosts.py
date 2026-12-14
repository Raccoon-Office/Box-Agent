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
from tests.test_self_evolve_qa_switches import open_session, seed_experience
from tests.test_self_evolve_skill_delivery import LearningProvider, config_at
from box_agent.sdk import AgentClient
from box_agent.tools.skill_tool import GetSkillTool
from tests.acp_host.probe import AcpHostProbe, RpcError
from tests.test_skill_entry_boundaries import CapturingProvider, loader_at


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
        capability = (await adapter.initialize(1)).field_meta["self_evolve"]
        assert capability["defaults"] == {"learn": True, "use_experience": False}
        session = await adapter.new_session(cwd=str(tmp_path), mcp_servers=[], session_mode="general")
        state = adapter._sessions[session.session_id]
        runtime = state.plugin_session.activation.registry.require(ExperienceRuntime)
        path = seed_experience(runtime, loader.get_skill("demo"))
        await adapter.prompt(session.session_id, [{"type": "text", "text": "Try the method."}])
        await asyncio.wait_for(started.wait(), 3)
        result = await asyncio.wait_for(adapter.prompt(
            session.session_id, [{"type": "text", "text": "Show me the available advice."}],
            selected_skill_names=["demo"], self_evolve={"learn": keep_learning, "use_experience": True},
        ), 2)
        assert result.stop_reason == "end_turn"
        assert any("PENDING" in str(m.content) for m in llm.requests[-1] if m.source == "runtime")
        assert len(list(state.agent.session_log.events_of_type("experience/subjects"))) == 1 + keep_learning
        assert config.plugins["self_evolve"]["learn"] is True
        await asyncio.wait_for(adapter.close_session(session.session_id), 2)
        assert session.session_id not in adapter._sessions
        assert not llm.learning
        release.set()
        await asyncio.wait_for(runtime.drain(), 3)
        assert llm.learning == ["experience_extract", "experience_consolidate"]
        assert [job["state"] for job in runtime.store.jobs()] == ["completed"] * (1 + keep_learning)
        assert "先核对已安装的名称。" in path.read_text()
    finally:
        release.set()
        await adapter.aclose()


async def test_invalid_optional_config_leaves_acp_chat_available_without_advertising_learning(tmp_path):
    config = config_at(tmp_path, learn="invalid")
    adapter = BoxACPAgent(AsyncMock(), config, CapturingProvider(), [], "BASE")
    try:
        assert "self_evolve" not in (await adapter.initialize(1)).field_meta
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
        response = await adapter.new_session(cwd=str(tmp_path), mcp_servers=[], session_mode="general")
        session = adapter._sessions[response.session_id]
        runtime = session.plugin_session.activation.registry.require(ExperienceRuntime)
        seed_experience(runtime, loader.get_skill("demo"))
        result = await adapter.prompt(
            response.session_id, [{"type": "text", "text": "Explain this method."}],
            selected_skill_names=["demo"],
            self_evolve={"learn": learn, "use_experience": use_experience},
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
                             self_evolve={"use_experience": False})
        assert BEGIN not in (await session.agent.tools["get_skill"].execute("demo")).content
        assert len(list(session.agent.session_log.events_of_type("experience/subjects"))) == 1
    finally:
        await adapter.aclose()


@pytest.mark.asyncio
async def test_experience_overrides_are_scoped_to_one_acp_prompt_and_bad_metadata_leaves_peer_usable():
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
            assert initialized["_meta"]["self_evolve"] == {
                "protocol_version": 1, "defaults": {"learn": False, "use_experience": False},
            }
            identity = {"tenant_id": "team", "user_id": "alice"}
            first = await probe.session_new(cwd=directory, meta={"memory": identity})
            peer = await probe.session_new(cwd=directory)
            for invalid in (["learn"], {"learn": "false"}, {"use_experience": 1}):
                with pytest.raises(RpcError) as error:
                    await probe.session_prompt(first, "bad", meta={"turn_id": "one", "self_evolve": invalid})
                assert error.value.code == -32602
                assert error.value.data["code"] == "INVALID_SELF_EVOLVE"
            result = await probe.session_prompt(peer, "peer")
            assert result["stopReason"] == "end_turn"
            result = await probe.session_prompt(first, "learn", meta={
                "turn_id": "one", "self_evolve": {"learn": True, "use_experience": False, "future": {}},
            })
            assert result["stopReason"] == "end_turn"
            await probe.session_prompt(first, "default")
            await probe.session_prompt(peer, "read only", meta={"self_evolve": {"use_experience": True}})
        finally:
            await probe.stop()
        owners = [record["data"] for path in (root / "profile/sessions").rglob("*.jsonl")
                  for line in path.read_text().splitlines()
                  if (record := json.loads(line)).get("type") == "experience/subjects"]
        assert [(item["turn"], item["scope"]) for item in owners] == [(1, {"tenant": "team", "user": "alice"})]
