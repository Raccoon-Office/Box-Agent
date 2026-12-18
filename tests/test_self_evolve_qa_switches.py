"""Per-submission learning, Skill selection and publication through the public entry points."""

import asyncio
import json
import sys
from unittest.mock import AsyncMock

import pytest
import yaml

from box_agent.agent_session import AgentSession
from box_agent.api.input import UserInput
from box_agent.events import DoneEvent, StepStart, StopReason, ToolCallResult
from box_agent.image_store import SessionImageStore
from box_agent.plugins.self_evolve import SelfEvolveConfig, create_runtime, run_qa
from box_agent.plugins.self_evolve import __main__ as cli
from box_agent.plugins.self_evolve.records import LocalRecords
from box_agent.plugins.self_evolve.runtime import ExperienceRuntime
from box_agent.plugins.self_evolve.skill_documents import BEGIN, render_document, skill_version, source_parts
from tests.self_evolve_test_support import fact, observation
from tests.test_self_evolve_skill_delivery import LearningProvider, config_at
from box_agent.session_context import HostBindings, SessionOptions
from box_agent.session_log import SessionLog
from box_agent.tools.skill_tool import GetSkillTool
from tests.test_image_context import image_block
from tests.test_skill_entry_boundaries import CapturingProvider, loader_at


@pytest.mark.parametrize("settings, expected", [
    ({}, (False, False)),
    ({"enabled": True}, (True, True)),
    ({"enabled": True, "learn": False}, (False, True)),
    ({"enabled": True, "use_experience": False}, (True, False)),
    ({"enabled": False, "learn": True}, (True, False)),
    ({"use_experience": True}, (False, True)),
])
def test_legacy_enabled_only_supplies_missing_switches(settings, expected):
    config = SelfEvolveConfig(**settings)
    assert (config.learn, config.use_experience) == expected


async def open_session(app, config, loader, llm, log=None):
    session = await AgentSession.open(
        config=config, runtime=app, options=SessionOptions(workspace_dir=config.agent.workspace_dir),
        host=HostBindings(llm_client=llm, skill_loader=loader, tools=[GetSkillTool(loader)],
                          session_log=log, system_prompt="Read the demo Skill."),
    )
    return session, session.plugin_session.activation.registry.require(ExperienceRuntime)


def seed_experience(runtime, skill):
    head, body = source_parts(skill.skill_path.read_text())
    version = skill_version(skill)
    row = {**fact("seed", "demo", version=version), "status": "active"}
    published = observation("o", [row], "PUBLISHED")
    path = runtime.documents.path(skill, version)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(render_document(head, body, [published]))
    records = LocalRecords(runtime.directory / "records")
    records.save({"skill": "demo", "facts": {"seed": row},
                  "observations": {"o": [{**published, "revision": 1, "content": "PENDING"}]}})
    return path


@pytest.mark.parametrize("learn", [False, True])
@pytest.mark.parametrize("use_experience", [False, True])
async def test_qa_reads_the_selected_document_and_only_learns_when_requested(tmp_path, learn, use_experience):
    config = config_at(tmp_path, enabled=False, learn=learn, use_experience=use_experience)
    loader = loader_at(tmp_path / "skills")
    skill = loader.get_skill("demo")
    original = skill.skill_path.read_bytes()
    llm, app = LearningProvider(), create_runtime()
    log = SessionLog.create(tmp_path / "sessions", session_id="matrix", cwd=tmp_path)
    try:
        session, runtime = await open_session(app, config, loader, llm, log)
        path = seed_experience(runtime, skill)
        before = path.stat().st_mtime_ns
        events = [event async for event in run_qa(session, "Read demo, then try an absent Skill.")]
        assert [e.stop_reason for e in events if isinstance(e, DoneEvent)] == [StopReason.END_TURN]
        read, failed = [e for e in events if isinstance(e, ToolCallResult)]
        assert read.success and not failed.success
        assert "METHOD_BODY" in read.content
        assert (BEGIN in read.content) == use_experience
        if use_experience:
            assert "PUBLISHED" in read.content or (learn and "PENDING" in read.content)
        if learn:
            assert read.raw_output["skill_reference"]["base_revision"] == "_unversioned"
        await session.aclose()
        assert skill.skill_path.read_bytes() == original
        assert len(list(log.events_of_type("experience/subjects"))) == int(learn)
        if learn:
            await asyncio.wait_for(runtime.drain(), 3)
            job, = runtime.store.jobs()
            assert job["state"] == "completed"
            assert llm.learning == ["experience_extract", "experience_consolidate"]
            assert "先核对已安装的名称。" in path.read_text()
        else:
            assert not llm.learning and not (runtime.directory / "local-learning.sqlite3").exists()
            assert path.stat().st_mtime_ns == before and "PUBLISHED" in path.read_text()
    finally:
        await app.aclose()
        log.close()


async def test_switches_are_frozen_at_submission_and_later_selections_see_publication(tmp_path):
    config = config_at(tmp_path, learn=True, use_experience=False)
    loader = loader_at(tmp_path / "skills")
    llm, app = LearningProvider(), create_runtime()
    try:
        session, runtime = await open_session(app, config, loader, llm)
        path = seed_experience(runtime, loader.get_skill("demo"))
        first = run_qa(session, "Learn without using prior experience.")
        config.plugins["self_evolve"]["use_experience"] = True
        async for event in first:
            if isinstance(event, StepStart):
                config.plugins["self_evolve"]["learn"] = False
            if isinstance(event, ToolCallResult) and event.success:
                assert "METHOD_BODY" in event.content and BEGIN not in event.content
        _ = [e async for e in run_qa(session, "Stop learning.")]
        await asyncio.wait_for(runtime.drain(), 3)
        session.agent.skill_runtime.select(["demo"])
        _ = [e async for e in run_qa(session, "Use the newly published advice.")]
        assert llm.learning == ["experience_extract", "experience_consolidate"]
        assert "先核对已安装的名称。" in path.read_text()
        assert any("先核对已安装的名称。" in m.content for m in llm.requests[-1] if m.source == "runtime")
        assert "先核对已安装的名称。" in (await session.agent.tools["get_skill"].execute("demo")).content

        _ = [e async for e in run_qa(session, "Learn again.", learn=True, use_experience=False)]
        await runtime.drain()
        assert [job["locator"]["turn"] for job in runtime.store.jobs()] == [1, 4]
        assert BEGIN not in (await session.agent.tools["get_skill"].execute("demo")).content
        assert BEGIN not in session.skill_loader.get_skill("demo").content
    finally:
        await app.aclose()


async def test_read_only_falls_back_to_original_then_learning_can_be_enabled_without_a_host_log(tmp_path):
    config = config_at(tmp_path, enabled=False)
    loader = loader_at(tmp_path / "skills")
    llm, app = LearningProvider(), create_runtime()
    try:
        session, runtime = await open_session(app, config, loader, llm)
        events = [e async for e in run_qa(session, "Read only.", use_experience=True)]
        read = next(e for e in events if isinstance(e, ToolCallResult))
        assert "METHOD_BODY" in read.content and BEGIN not in read.content
        assert not runtime.directory.exists() and not llm.learning
        _ = [e async for e in run_qa(session, "Start learning.", learn=True)]
        await runtime.drain()
        job, = runtime.store.jobs()
        assert job["state"] == "completed" and not job["progress"]["fact_ids"]
        assert not llm.learning
    finally:
        await app.aclose()


async def test_enabling_learning_on_an_existing_sdk_session_preserves_native_image_history(tmp_path):
    config = config_at(tmp_path, enabled=False)
    loader = loader_at(tmp_path / "skills")
    llm, app = CapturingProvider(), create_runtime()
    llm.capabilities = {"image_input": True}
    try:
        session, runtime = await open_session(app, config, loader, llm)
        image = image_block()
        prompt = UserInput(({"type": "image", "mimeType": image["media_type"], "data": image["data"]},))
        _ = [e async for e in run_qa(session, prompt)]
        config.plugins["self_evolve"]["learn"] = True
        session.agent.add_user_message("Start learning now.")
        _ = [e async for e in session.run_events()]
        await runtime.drain()
        job, = runtime.store.jobs()
        assert job["state"] == "completed"
        log = session.agent.session_log
        ref, = log.replay().images
        assert SessionImageStore(log.path.parent / "images").load_block(ref)["data"] == image["data"]
    finally:
        await app.aclose()


async def test_switching_off_does_not_cancel_or_wait_for_queued_learning(tmp_path, monkeypatch):
    config = config_at(tmp_path)
    loader = loader_at(tmp_path / "skills")
    llm, app = LearningProvider(), create_runtime()
    started, release = asyncio.Event(), asyncio.Event()
    generate = llm.generate

    async def delayed_extract(messages, *, call_kind):
        if call_kind == "experience_extract":
            started.set()
            await release.wait()
        return await generate(messages, call_kind=call_kind)

    monkeypatch.setattr(llm, "generate", delayed_extract)
    try:
        session, runtime = await open_session(app, config, loader, llm)
        _ = [e async for e in run_qa(session, "Learn from demo.")]
        await asyncio.wait_for(started.wait(), 3)
        async def pause():
            return [e async for e in run_qa(session, "Pause learning.", learn=False)]

        await asyncio.wait_for(pause(), 2)
        running, = runtime.store.jobs()
        assert running["state"] == "running" and running["attempts"] == 1 and not llm.learning
        release.set()
        await asyncio.wait_for(runtime.drain(), 3)
        assert runtime.store.jobs()[0]["state"] == "completed"
        _ = [e async for e in run_qa(session, "Resume learning.")]
        await asyncio.wait_for(runtime.drain(), 3)
        assert [(j["locator"]["turn"], j["state"]) for j in runtime.store.jobs()] == [
            (1, "completed"), (3, "completed"),
        ]
        assert llm.learning == ["experience_extract", "experience_consolidate"]
    finally:
        release.set()
        await app.aclose()


async def test_read_only_session_limits_legacy_experience_without_rewriting_it(tmp_path):
    loader = loader_at(tmp_path / "skills")
    app = create_runtime()
    try:
        session, runtime = await open_session(app, config_at(tmp_path, learn=False), loader, LearningProvider())
        path = seed_experience(runtime, loader.get_skill("demo"))
        legacy = path.read_text().replace("PUBLISHED", "x" * 101 + "".join(
            f"\n- advice-{i:02d}" for i in range(20)
        ))
        path.write_text(legacy)
        result = await session.agent.tools["get_skill"].execute("demo")
        assert result.success and "METHOD_BODY" in result.content
        assert result.content.count("advice-") == 10 and "x" * 101 not in result.content
        assert "advice-09" in result.content and "advice-10" not in result.content
        assert path.read_text() == legacy
    finally:
        await app.aclose()


async def test_learning_publishes_to_open_sessions_across_models_before_close(tmp_path):
    loader = loader_at(tmp_path / "skills")
    llm, app = LearningProvider(), create_runtime()
    try:
        session, runtime = await open_session(app, config_at(tmp_path), loader, llm)
        path = seed_experience(runtime, loader.get_skill("demo"))
        other_model = LearningProvider()
        other_model.model = "another-model"
        reader, other = await open_session(app, config_at(tmp_path, learn=False), loader, other_model)
        assert other.directory == runtime.directory
        tool = reader.agent.tools["get_skill"]
        assert "PUBLISHED" in (await tool.execute("demo")).content
        _ = [e async for e in run_qa(session, "Learn from an error.", use_experience=False)]
        await asyncio.wait_for(runtime.drain(), 3)
        advice = "先核对已安装的名称。"
        assert advice in path.read_text() and "PENDING" not in path.read_text()
        assert advice in (await tool.execute("demo")).content
        assert not other_model.learning
        session.agent.skill_runtime.select(["demo"])
        _ = [e async for e in run_qa(session, "Continue learning.", use_experience=True)]
        assert advice in session.skill_loader.get_skill("demo").content
        assert any(advice in m.content for m in llm.requests[-1] if m.source == "runtime")
        assert llm.learning == ["experience_extract", "experience_consolidate"]
        await reader.aclose()
        await session.aclose()
        await asyncio.wait_for(runtime.drain(), 3)
        assert advice in path.read_text()
    finally:
        await app.aclose()


@pytest.mark.parametrize("settings, flags, expected", [
    ({}, [], (True, True)),
    ({"learn": False, "use_experience": False}, ["--learn"], (True, False)),
    ({"learn": True, "use_experience": False}, ["--no-learn", "--use-experience"], (False, True)),
    ({"learn": False}, ["--no-use-experience"], (False, False)),
])
def test_cli_flags_override_only_the_corresponding_config_value(tmp_path, monkeypatch, settings, flags, expected):
    config = config_at(tmp_path, enabled=False, **settings)
    config.agent.enable_memory = False
    config_path = tmp_path / "config.yaml"
    config_path.write_text(yaml.safe_dump({
        "api_key": "offline", "agent": config.agent.model_dump(mode="json"),
        "tools": config.tools.model_dump(mode="json"), "plugins": config.plugins,
    }))
    provider = CapturingProvider()
    provider.aclose = AsyncMock()
    monkeypatch.setattr("box_agent.agent_runtime.build_llm_client", lambda **kwargs: provider)
    directory = tmp_path / "trajectory"
    monkeypatch.setattr(sys, "argv", [
        "self_evolve", "--config", str(config_path), "--record-dir", str(directory), *flags, "Hello",
    ])
    assert cli.main() == 0
    summary = json.loads((directory / "cli-summary.json").read_text())
    assert (summary["learn"], summary["use_experience"]) == expected
    assert summary.get("learning_job_count", 0) == int(expected[0])
