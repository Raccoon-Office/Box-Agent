"""Native Skill reads from user documents, publication and lifecycle regressions."""

import asyncio
from hashlib import sha256
import json
import os
from pathlib import Path
from threading import Event

import pytest

from box_agent.agent_session import AgentSession
from box_agent.events import DoneEvent, StopReason
from box_agent.plugins.self_evolve import create_runtime, run_qa
from box_agent.plugins.self_evolve.config import SelfEvolveConfig
from box_agent.plugins.self_evolve.models import EvidenceRejected
from box_agent.plugins.self_evolve.runtime import ExperienceRuntime
from box_agent.plugins.self_evolve.skill_documents import BEGIN, END, render_document, source_parts
from box_agent.schema import FunctionCall, LLMResponse, Message, StreamEvent, ToolCall
from box_agent.session_context import HostBindings, SessionContext, SessionOptions
from box_agent.session_log import SessionLog
from box_agent.skill_context import SkillReferenceContext, read_reference
from box_agent.skill_runtime import SkillRuntime
from box_agent.tools.skill_loader import SkillLoader
from box_agent.tools.skill_tool import GetSkillTool
from tests.test_agent_session import session_config
from tests.test_compaction_resource_retention import read
from tests.test_skill_entry_boundaries import CapturingProvider, loader_at

from tests.self_evolve_test_support import fact, observation


class LearningProvider(CapturingProvider):
    api_base = "https://learning.invalid/v1"

    def __init__(self):
        super().__init__()
        self.learning = []

    def for_model(self, *args, **kwargs):
        return self

    async def generate(self, messages, tools=None, *, call_kind="", **kwargs):
        if call_kind == "experience_extract":
            self.learning.append(call_kind)
            value = {"facts": [{"content": "Selected Skill did not exist."}]}
        elif call_kind == "experience_consolidate":
            self.learning.append(call_kind)
            prior = json.loads(messages[1].content)["related_observations"]
            value = {"observations": [{"observation_id": None, "memory_type": "operation_experience",
                                       "scenario": "选择 Skill 时，", "content": "先核对已安装的名称。",
                                       "rationale": "read failed", "fact_refs": ["F1"]}],
                     "retired": {row["observation_id"]: None for row in prior}, "reason": "one failed step"}
        else:
            value = {"continue": False}
        return LLMResponse(content=json.dumps(value), finish_reason="stop")

    async def generate_stream(self, messages, tools=None, **kwargs):
        self.requests.append([m.model_copy(deep=True) for m in messages])
        index = len(self.requests)
        if index in (1, 2):
            yield StreamEvent(type="finish", finish_reason="tool", tool_calls=[ToolCall(
                id=f"read-{index}", type="function", function=FunctionCall(
                    name="get_skill", arguments={"skill_name": "demo" if index == 1 else "absent"}))])
        else:
            yield StreamEvent(type="text", delta="Done.")
            yield StreamEvent(type="finish", finish_reason="stop")


def config_at(tmp_path, **settings):
    config = session_config(tmp_path, max_steps=5)
    config.plugins["self_evolve"] = {"enabled": True, "state_dir": str(tmp_path / "state"), **settings}
    return config


def test_default_skill_sync_interval_is_24_hours():
    assert SelfEvolveConfig(enabled=True).skill_sync_interval_seconds == 24 * 60 * 60


async def test_closed_qa_publishes_local_document_read_by_native_tool_and_restored_session(tmp_path):
    loader = loader_at(tmp_path / "skills")
    source = loader.get_skill("demo").skill_path
    original = source.read_bytes()
    config = config_at(tmp_path)
    llm, app = LearningProvider(), create_runtime()
    log = SessionLog.create(tmp_path / "sessions", session_id="learning", cwd=tmp_path)
    host_tool = GetSkillTool(loader)
    notifications = []
    host = HostBindings(llm_client=llm, system_prompt="Use the Skill.", skill_loader=loader,
                        tools=[host_tool], session_log=log, diagnostics=lambda event, data: notifications.append(event))
    options = SessionOptions(workspace_dir=tmp_path)
    try:
        session = await AgentSession.open(config=config, runtime=app, options=options, host=host)
        experience = session.plugin_session.activation.registry.require(ExperienceRuntime)
        session.agent.add_user_message("Read the demo and try the absent skill.")
        events = [event async for event in session.run_events(options=session.build_run_options(logger=None))]
        assert [event.stop_reason for event in events if isinstance(event, DoneEvent)] == [StopReason.END_TURN]
        await experience.drain()
        job, = experience.store.jobs()
        assert (job["state"], job["error"]) == ("completed", None)
        assert llm.learning == ["experience_extract", "experience_consolidate"]
        doc = json.loads(experience.records.path("demo").read_bytes())
        f, = doc["facts"].values()
        version = "_unversioned"
        assert f["entities"] == ["demo", "revision:" + version]
        history, = doc["observations"].values()
        assert history[0]["fact_ids"] == [f["fact_id"]]

        path = experience.documents.path(loader.get_skill("demo"), version)
        assert path.is_file()
        assert notifications.index("self_evolve.skills_updated") < notifications.index("self_evolve.qa_completed")
        assert source.read_bytes() == original
        assert path.read_text().count("先核对已安装的名称。") == 1
        assert host_tool.skill_loader is loader
        native = session.agent.tools["get_skill"]
        assert type(native) is GetSkillTool
        result = await native.execute("demo")
        meta, body = read_reference(result.content)
        assert body.count("先核对已安装的名称。") == 1 and meta["base_revision"] == version
        assert sha256(body.encode()).hexdigest() == meta["revision"]
        assert not list(log.events_of_type("experience/skill_recall"))
        assert not list(log.events_of_type("experience/operation_context"))
        await session.aclose()

        resumed = await AgentSession.open(config=config, runtime=app, host=host,
                                          options=SessionOptions(workspace_dir=tmp_path, resume_session_log=True))
        assert "先核对已安装的名称。" in resumed.agent.skill_runtime.resolve_reference("demo").prompt
        await resumed.aclose()
    finally:
        await app.aclose()
        log.close()


def test_published_block_skips_duplicates_and_long_items_without_cutting_instructions():
    def row(content):
        return {"scenario": "在读取时，", "content": content}

    full = [row(str(i) + "字" * 94) for i in range(7)]
    rows = [row("长" * 96), full[0], *full, row("短提示")]
    original = "---\nname: demo\n---\nMETHOD_BODY"
    text = render_document("", original, rows).decode()
    block = text[len(original):]
    assert 700 < len(block) <= 800
    assert block.count("在读取时，0") == 1
    assert "长" not in block and "在读取时，6" not in block
    assert "短提示" in block and block.endswith(END + "\n")
    assert all(len(line[2:]) <= 100 for line in block.splitlines() if line.startswith("- "))
    assert source_parts(text)[1] == "METHOD_BODY"


async def test_only_ten_ranked_experiences_are_saved_without_a_reserve_list(tmp_path):
    loader = loader_at(tmp_path / "skills")
    config = config_at(tmp_path)
    ctx = SessionContext(config, SessionOptions(workspace_dir=tmp_path), HostBindings())
    runtime = ExperienceRuntime(ctx)
    runtime.source_loader = loader
    await runtime.start(LearningProvider())
    await runtime.drain()
    try:
        skill = loader.get_skill("demo")
        ver = "_unversioned"
        same_step = [fact(f"f{i}", "demo", qa="qa-a", step=2, version=ver) for i in range(3)]
        other = fact("other", "demo", qa="qa-b", step=2, version=ver)
        facts = [*same_step, other]
        ops = []
        for i in range(21):
            # Two separate records support the same advice across different QAs.
            sources = [other] if i == 20 else [same_step[1]] if i == 19 else same_step if i == 9 else [facts[0]]
            advice = 20 if i == 19 else i
            rec = observation(f"o{i:02d}", sources, f"advice-{advice:02d}.")
            ops.append({"record": rec, "expected_revision": 0, "reason": "seed"})
        async with runtime.store.user_lock():
            runtime.records.commit("demo", facts, ops, runtime.store)
        assert await runtime.sync_skills() == 1
        path = runtime.documents.path(skill, ver)
        text = path.read_text()
        assert text.count("advice-") == 10
        assert text.count("advice-20.") == 1
        assert text.index("advice-20.") < text.index("advice-00.")
        assert "advice-09." not in text
        mtime = path.stat().st_mtime_ns
        doc = json.loads(runtime.records.path("demo").read_bytes())
        assert len(doc["observations"]) == 10 and "o09" not in doc["observations"]
        assert set(doc["observations"]["o19"][-1]["fact_ids"]) == {"f1", "other"}
        assert "f2" not in doc["facts"]
        assert await runtime.sync_skills() == 0 and path.stat().st_mtime_ns == mtime
        await runtime.disable("o00", "withdrawn", identity="disable")
        assert path.read_text().count("advice-") == 9
        assert "advice-09." not in path.read_text() and "advice-00." not in path.read_text()
        await runtime.invalidate(["f0"], "incorrect", identity="invalid")
        assert path.read_text().count("advice-") == 1 and "advice-20." in path.read_text()
        await runtime.invalidate(["other"], "incorrect", identity="invalid-other")
        assert BEGIN not in path.read_text() and END not in path.read_text()
        assert len(runtime.records.load("demo")["observations"]) <= 10
    finally:
        await runtime.aclose()


def rewrite(path, text):
    """Write a later revision that the catalog can tell apart on every OS.

    The catalog notices changes by size and mtime, and NTFS advances mtime
    only every ~15.6 ms, so a quick same-size rewrite would look unchanged.
    """
    before = path.stat().st_mtime_ns if path.exists() else None
    path.write_text(text)
    if path.stat().st_mtime_ns == before:
        os.utime(path, ns=(before + 1_000_000, before + 1_000_000))


async def test_user_views_isolate_native_pages_host_selection_and_assets(tmp_path, monkeypatch):
    loader = loader_at(tmp_path / "catalog")
    origin = loader.get_skill("demo").skill_path
    asset = origin.parent / "references" / "guide.md"
    asset.parent.mkdir()
    asset.write_text("GUIDE")
    origin.write_text(origin.read_text().replace("name: demo", "name: demo\nversion: 1.0.0")
                      + "\n[guide](references/guide.md)\n\n## 操作经验\n\nAuthor note.\n")
    loader.maybe_reload()
    source_text = origin.read_text()
    version = "1.0.0"
    config = config_at(tmp_path)
    host = HostBindings(llm_client=LearningProvider(), tools=[GetSkillTool(loader)],
                        skill_loader=loader, system_prompt="Read the skill.")
    app = create_runtime()
    try:
        async def open_session(user, enabled=True):
            cfg = config if enabled else config_at(tmp_path, enabled=False)
            return await AgentSession.open(config=cfg, runtime=app, host=host,
                                           options=SessionOptions(workspace_dir=tmp_path, memory_user_id=user))

        alice = await open_session("alice")
        bob = await open_session("bob")
        off = await open_session("alice", False)
        experience = alice.plugin_session.activation.registry.require(ExperienceRuntime)
        assert alice.agent.session_log is not None
        assert host.session_log is None and host.tools[0].skill_loader is loader
        row = fact("f", "demo", version=version)
        async with experience.store.user_lock():
            experience.records.commit("demo", [row], [{"record": observation("o", [row], "ALICE_ONLY"),
                                       "expected_revision": 0, "reason": "seed"}], experience.store)
        assert await experience.sync_skills() == 1

        # A native read remains possible even if the JSON store is unavailable between ticks.
        def fail_read(*args, **kwargs):
            raise AssertionError("Skill read queried the JSON store")
        monkeypatch.setattr(experience.records, "load", fail_read)
        monkeypatch.setattr(experience.records, "documents", fail_read)
        reader = alice.agent.tools["get_skill"]
        first = await reader.execute("demo", limit=2)
        meta, _ = read_reference(first.content)
        last = await reader.execute("demo", revision=meta["revision"], offset=meta["next_offset"])
        assert "ALICE_ONLY" in last.content
        assert "Author note." in last.content and str(asset) in last.content
        assert "ALICE_ONLY" not in (await bob.agent.tools["get_skill"].execute("demo")).content
        assert "ALICE_ONLY" not in (await off.agent.tools["get_skill"].execute("demo")).content

        compaction_runtime = SkillRuntime(reader.skill_loader, append_only_context=True)
        references = SkillReferenceContext(compaction_runtime)
        history = [Message(role="system", content="BASE"), Message(role="user", content="task")]
        compaction_runtime.begin_turn()
        read(references, history, "demo")
        compacted = references.compact_history(history, [history[0], Message(role="user", content="continue")])
        assert sum(m.content.count("ALICE_ONLY") for m in compacted) == 1
        references.prepare_request(compacted, budget_chars=50000)
        assert references.read("demo").raw_output["skill_reference"]["reused"]

        native = alice.agent.skill_runtime
        native.select(["demo"])
        selected, = native.materialize_selected_messages([])
        assert selected[1].count("ALICE_ONLY") == 1
        monkeypatch.undo()

        # Only a declared version change retires the previous Skill's records.
        rewrite(origin, source_text + "New method.\n")
        edited = await reader.execute("demo")
        assert "New method." in edited.content and "ALICE_ONLY" in edited.content
        assert edited.raw_output["skill_reference"]["base_revision"] == version
        rewrite(origin, source_text.replace("1.0.0", "2.0.0") + "New method.\n")
        upgraded = await reader.execute("demo")
        assert upgraded.raw_output["skill_reference"]["base_revision"] == "2.0.0"
        assert "New method." in upgraded.content
        assert "ALICE_ONLY" not in upgraded.content
        assert not experience.records.load("demo")["facts"]
        assert not experience.records.load("demo")["observations"]
        assert not experience.documents.path(loader.get_skill("demo"), version).exists()
        rewrite(origin, source_text)
        assert "ALICE_ONLY" not in (await reader.execute("demo")).content
        page = await reader.execute("demo", offset=meta["next_offset"], revision=meta["revision"])
        assert page.success and "ALICE_ONLY" not in page.content
        fresh = await reader.execute("demo")
        assert "ALICE_ONLY" not in fresh.content and "Author note." in fresh.content
        assert fresh.raw_output["skill_reference"]["base_revision"] == version
    finally:
        await app.aclose()


async def test_unversioned_skill_keeps_experience_across_body_edits(tmp_path):
    from tests.test_self_evolve_qa_switches import open_session, seed_experience

    app, loader = create_runtime(), loader_at(tmp_path / "skills")
    try:
        session, rt = await open_session(app, config_at(tmp_path, learn=False), loader, LearningProvider())
        skill = loader.get_skill("demo")
        copy = seed_experience(rt, skill)
        skill.skill_path.write_text(skill.skill_path.read_text().replace("METHOD_BODY", "REVISED_BODY"))
        result = await session.agent.tools["get_skill"].execute("demo")
        assert "REVISED_BODY" in result.content and "PUBLISHED" in result.content
        assert copy.exists()
    finally:
        await app.aclose()


async def test_missing_version_keeps_reading_and_learning_on_the_last_known_version(tmp_path):
    from tests.test_self_evolve_qa_switches import open_session, seed_experience

    app, loader = create_runtime(), loader_at(tmp_path / "skills")
    source = loader.get_skill("demo").skill_path
    plain = source.read_text()
    source.write_text(plain.replace("name: demo", "name: demo\nversion: release-a"))
    loader.discover_skills()
    try:
        session, rt = await open_session(app, config_at(tmp_path), loader, LearningProvider())
        await rt.drain()
        copy = seed_experience(rt, loader.get_skill("demo"))
        await rt.sync_skills()
        source.write_text(plain)
        loader.discover_skills()
        tool = session.agent.tools["get_skill"]
        read = await tool.execute("demo")
        assert read.raw_output["skill_reference"]["base_revision"] == "release-a"
        assert "PENDING" in read.content
        await rt.skill_loader.refresh()
        assert "PENDING" in rt.skill_loader.get_skill("demo").content
        _ = [event async for event in run_qa(session, "Try demo again.")]
        await rt.drain()
        assert "先核对已安装的名称。" in copy.read_text()
        assert "先核对已安装的名称。" in (await tool.execute("demo")).content
        source.write_text(plain.replace("name: demo", "name: demo\nversion: release-b"))
        assert BEGIN not in (await tool.execute("demo")).content
        assert not copy.exists() and not rt.records.load("demo")["facts"]
    finally:
        await app.aclose()


async def test_same_stamp_skill_upgrade_refreshes_before_using_experience(tmp_path):
    from tests.test_self_evolve_qa_switches import open_session, seed_experience

    app, loader = create_runtime(), loader_at(tmp_path / "skills")
    source = loader.get_skill("demo").skill_path
    text = source.read_text().replace("name: demo", "name: demo\nversion: 1.0.0")
    source.write_text(text)
    loader.discover_skills()
    try:
        session, rt = await open_session(app, config_at(tmp_path, learn=False), loader, LearningProvider())
        copy = seed_experience(rt, loader.get_skill("demo"))
        tool = session.agent.tools["get_skill"]
        first = await tool.execute("demo")
        assert "PUBLISHED" in first.content
        before = source.stat()
        source.write_text(text.replace("1.0.0", "2.0.0"))
        os.utime(source, ns=(before.st_atime_ns, before.st_mtime_ns))
        result = await tool.execute("demo")
        assert result.success, result.error
        assert result.raw_output["skill_reference"]["base_revision"] == "2.0.0"
        assert "PUBLISHED" not in result.content and not copy.exists()
        page = await tool.execute("demo", revision=first.raw_output["skill_reference"]["revision"])
        assert page.success and "PUBLISHED" not in page.content
    finally:
        await app.aclose()


def test_unchanged_broken_desktop_manifest_is_only_parsed_once(tmp_path, monkeypatch):
    manifest = tmp_path / "_manifest.json"
    data = json.dumps({"skills": [], "packages": [{"directory": "demo", "install": {"versionId": "v1"}}]})
    manifest.write_text(data)
    stamp = manifest.stat().st_mtime_ns
    loader = SkillLoader(sources=[(tmp_path, "builtin")])
    loader.discover_skills()
    reloads = []
    original = loader.discover_skills

    def discover():
        reloads.append(True)
        return original()

    monkeypatch.setattr(loader, "discover_skills", discover)
    manifest.write_text("!" + data[1:])
    os.utime(manifest, ns=(stamp, stamp))
    for _ in range(3):
        with loader.source_transaction():
            assert loader._sources[0].package_versions[tmp_path / "demo"] == "v1"
    assert len(reloads) == 1
    manifest.write_text(data.replace("v1", "v2"))
    os.utime(manifest, ns=(stamp, stamp))
    with loader.source_transaction():
        assert loader._sources[0].package_versions[tmp_path / "demo"] == "v2"
    assert len(reloads) == 2


@pytest.mark.parametrize("same_mtime", [False, True])
async def test_desktop_version_of_the_owning_package_controls_nested_skill(tmp_path, same_mtime):
    from tests.test_self_evolve_qa_switches import open_session, seed_experience

    root = tmp_path / "skills"
    source = root / "snapshot/office/child/SKILL.md"
    source.parent.mkdir(parents=True)
    source.write_text("---\nname: demo\ndescription: example\nmetadata:\n  version: 1.0.0\n---\nBODY")
    manifest = root / "_manifest.json"

    def publish(version, other):
        rewrite(manifest, json.dumps({
            "desktopManaged": True, "skills": [{"name": "demo", "path": "snapshot/office/child/SKILL.md"}],
            "packages": [{"directory": "snapshot/other", "install": {"versionId": other}},
                         {"directory": "snapshot/office", "install": {"versionId": version}}],
        }))

    publish("v1", "other")
    loader, app = SkillLoader(sources=[(root, "builtin")]), create_runtime()
    loader.discover_skills()
    try:
        session, rt = await open_session(app, config_at(tmp_path, learn=False), loader, LearningProvider())
        copy = seed_experience(rt, loader.get_skill("demo"))
        tool = session.agent.tools["get_skill"]
        publish("v1", "other-v2")
        same = await tool.execute("demo")
        assert "PUBLISHED" in same.content and same.raw_output["skill_reference"]["base_revision"] == "v1"
        before = manifest.stat()
        publish("v2", "other-v2")
        if same_mtime:
            os.utime(manifest, ns=(before.st_atime_ns, before.st_mtime_ns))
            assert manifest.stat().st_size == before.st_size
        changed = await tool.execute("demo")
        assert "PUBLISHED" not in changed.content and changed.raw_output["skill_reference"]["base_revision"] == "v2"
        assert not copy.exists()
    finally:
        await app.aclose()


@pytest.mark.parametrize("learn,use", [(True, False), (False, True), (True, True)])
async def test_version_change_clears_only_that_skill_even_after_rollback(tmp_path, learn, use):
    from tests.test_self_evolve_qa_switches import open_session, seed_experience
    from box_agent.plugins.self_evolve.records import LocalRecords

    app, loader = create_runtime(), loader_at(tmp_path / "skills")
    marker = loader.get_skill("demo").skill_path.parent / ".skill-installation.json"
    marker.write_text(json.dumps({"source": "hub", "schemaVersion": 1, "versionId": "release-a"}))
    loader.discover_skills()
    original = loader.get_skill("demo")
    source = original.skill_path
    old_text = source.read_text()
    cfg = config_at(tmp_path, learn=learn, use_experience=use)
    try:
        session, rt = await open_session(app, cfg, loader, LearningProvider())
        old_copy = seed_experience(rt, original)
        records = LocalRecords(rt.directory / "records")
        other = {"skill": "other", "facts": {"keep": fact("keep", "other")}, "observations": {}}
        records.save(other)
        tool = session.agent.tools["get_skill"]
        assert ("PUBLISHED" in (await tool.execute("demo")).content) == use
        source.write_text(old_text.replace("METHOD_BODY", "EDITED").replace("name: demo", "name: demo\nversion: 9"))
        same = await tool.execute("demo")
        assert "EDITED" in same.content and ("PUBLISHED" in same.content) == use
        assert same.raw_output["skill_reference"]["base_revision"] == "release-a"
        assert "seed" in records.load("demo")["facts"]
        marker.write_text(json.dumps({"source": "hub", "schemaVersion": 1, "versionId": "release-b"}))
        upgraded = await tool.execute("demo")
        assert upgraded.raw_output["skill_reference"]["base_revision"] == "release-b"
        assert "EDITED" in upgraded.content and "PUBLISHED" not in upgraded.content
        assert not old_copy.exists()
        assert not records.load("demo")["observations"] and not records.load("demo")["facts"]
        assert records.load("other") == other
        await session.aclose()
        marker.write_text(json.dumps({"source": "hub", "schemaVersion": 1, "versionId": "release-a"}))
        source.write_text(old_text)
        session, rt = await open_session(app, cfg, loader, LearningProvider())
        result = await session.agent.tools["get_skill"].execute("demo")
        assert "METHOD_BODY" in result.content and "PUBLISHED" not in result.content
        assert records.load("other") == other
        if not learn:
            assert not (rt.directory / "local-learning.sqlite3").exists()
    finally:
        await app.aclose()


@pytest.mark.parametrize("other_qa", ["other QA", "qa"], ids=["different-turn", "same-turn"])
async def test_correction_retains_history_and_shared_evidence_across_installations(tmp_path, other_qa):
    first, second = (loader_at(tmp_path / n) for n in ("install-a", "install-b"))
    cfg = config_at(tmp_path)
    rt = ExperienceRuntime(SessionContext(cfg, SessionOptions(), HostBindings()))
    rt.source_loader = first
    await rt.start(LearningProvider())
    try:
        await rt.drain()
        ver = "_unversioned"
        f = fact("target", "demo", version=ver)
        keep = fact("other", "demo", version=ver, qa=other_qa, step=2)
        ops = [{"record": observation("withdraw", [f], "EARLIER"), "reason": "first", "expected_revision": 0},
               {"record": observation("withdraw", [f, keep], "LATEST"), "reason": "second", "expected_revision": 1},
               {"record": observation("keep", [keep], "UNRELATED"), "reason": "separate", "expected_revision": 0}]
        rt.records.commit("demo", [f, keep], ops, rt.store)
        rt.store.enqueue({"qa_id": f["source_qa_id"]})
        rt.store.checkpoint(f["source_qa_id"], state="completed", progress={"fact_ids": ["target"]})
        original_job = rt.store.job(f["source_qa_id"])
        await rt.sync_skills()
        rt.source_loader = second
        await rt.sync_skills()
        paths = [rt.documents.path(loader.get_skill("demo"), ver) for loader in (first, second)]
        assert all("LATEST" in path.read_text() for path in paths)
        result = await rt.correct_fact("target", reason="wrong source", identity="review")
        assert result["status"] == "completed" and result["affected"] == ["withdraw"]
        assert all("LATEST" not in path.read_text() and "UNRELATED" in path.read_text() for path in paths)
        doc = rt.records.load("demo")
        assert doc["facts"]["target"]["status"] == "invalidated"
        assert doc["facts"]["other"]["status"] == "active"
        assert doc["observations"]["keep"][-1]["status"] == "active"
        history = doc["observations"]["withdraw"]
        assert [row["content"] for row in history] == ["EARLIER", "LATEST", "LATEST"]
        assert history[-1]["status"] == "pending_review"
        assert history[-1]["fact_ids"] == ["target", "other"]
        assert rt.store.job(f["source_qa_id"]) == original_job
        source = second.get_skill("demo").skill_path
        source.write_text(source.read_text().replace("name: demo", "name: demo\nmetadata:\n  version: 2.0.0"))
        second.maybe_reload()
        await rt.sync_skills()
        assert all(not path.exists() for path in paths)
        assert not rt.records.load("demo")["facts"] and not rt.records.load("demo")["observations"]
        assert rt.store.job(f["source_qa_id"]) == original_job
    finally:
        await rt.aclose()


@pytest.mark.parametrize("action", ["disable", "correct"])
@pytest.mark.parametrize("market", [False, True])
async def test_read_only_session_manages_experience_without_starting_learning(tmp_path, action, market):
    loader = loader_at(tmp_path / "skills")
    version = "release-a" if market else "_unversioned"
    if market:
        source = loader.get_skill("demo").skill_path
        source.write_text(source.read_text().replace("name: demo", "name: demo\nversion: 1.0"))
        marker = source.parent / ".skill-installation.json"
        installed = json.dumps({"source": "hub", "versionId": version})
        marker.write_text(installed)
        loader.discover_skills()
    ctx = SessionContext(config_at(tmp_path), SessionOptions(), HostBindings())
    writer = ExperienceRuntime(ctx)
    writer.source_loader = loader
    await writer.start(LearningProvider())
    await writer.drain()
    try:
        f = fact("f", "demo", version=version)
        writer.records.commit("demo", [f], [{"record": observation("o", [f], "REMOVE_ME"),
                                            "reason": "prior", "expected_revision": 0}], writer.store)
        await writer.sync_skills()
        path = writer.documents.path(loader.get_skill("demo"), version)
        assert "REMOVE_ME" in path.read_text()
    finally:
        await writer.aclose()
        await writer.drain()
    if market:
        marker.unlink()
    read = ExperienceRuntime(SessionContext(config_at(tmp_path, learn=False, use_experience=True),
                                            SessionOptions(), HostBindings()))
    read.source_loader = loader
    assert read.store is None
    with pytest.raises(EvidenceRejected, match="learning_unavailable"):
        await read.reextract_facts(f["source_qa_id"], identity="review")
    assert read.store is None
    if action == "disable":
        await read.disable("o", "incorrect", identity="review")
    else:
        await read.correct_fact("f", reason="withdrawn", identity="review")
    doc = read.records.load("demo")
    assert doc["observations"]["o"][0]["content"] == "REMOVE_ME"
    assert doc["observations"]["o"][-1]["status"] == ("disabled" if action == "disable" else "pending_review")
    assert "f" in doc["facts"]
    assert "REMOVE_ME" not in path.read_text()
    assert not read.learning and not read.store.jobs() and read.model is None
    await read.aclose()
    if market:
        from tests.test_self_evolve_qa_switches import open_session

        marker.write_text(installed)
        app = create_runtime()
        try:
            cfg = config_at(tmp_path, learn=False, use_experience=True)
            session, _ = await open_session(app, cfg, loader, LearningProvider())
            result = await session.agent.tools["get_skill"].execute("demo")
            assert result.raw_output["skill_reference"]["base_revision"] == version
            assert result.success and "REMOVE_ME" not in result.content
        finally:
            await app.aclose()


@pytest.mark.parametrize("stage", ["read", "refresh", "sync", "marker"])
async def test_stalled_experience_copy_falls_back_to_native_skill_and_recovers(tmp_path, monkeypatch, stage):
    from tests.test_self_evolve_qa_switches import open_session, seed_experience

    loader, app = loader_at(tmp_path / "skills"), create_runtime()
    normal_timeout = loader.validation_timeout_seconds
    marker = loader.get_skill("demo").skill_path.parent / ".skill-installation.json"
    if stage == "marker":
        marker.write_text(json.dumps({"source": "hub", "versionId": "release-a"}))
    session, rt = await open_session(app, config_at(tmp_path, learn=False), loader, LearningProvider())
    path = seed_experience(rt, loader.get_skill("demo"))
    tool = session.agent.tools["get_skill"]
    started, release, finished = Event(), Event(), Event()
    original = Path.read_text
    reads = []

    def stall(file, *args, **kwargs):
        data = original(file, *args, **kwargs)
        if file == (marker if stage == "marker" else path) and not release.is_set():
            reads.append(file)
            started.set()
            release.wait(4)
            finished.set()
        return data

    try:
        assert "PUBLISHED" in (await tool.execute("demo")).content
        # Only the injected stall should use the short validation budget.
        loader.validation_timeout_seconds = 0.1
        monkeypatch.setattr(Path, "read_text", stall)
        if stage in ("read", "marker"):
            operation = tool.execute("demo")
        elif stage == "sync":
            operation = asyncio.to_thread(session.skill_loader.validate_references, ("demo",))
        else:
            operation = rt.begin_qa(session.agent, session.agent.llm, rt.qa_settings())
        task = asyncio.create_task(operation)
        try:
            assert await asyncio.to_thread(started.wait, 1)
            done, _ = await asyncio.wait([task], timeout=0.7)
            assert task in done, "optional experience read blocked the native Skill"
            if stage in ("read", "marker"):
                result = task.result()
                assert result.success and "METHOD_BODY" in result.content and "PUBLISHED" not in result.content
                assert result.raw_output["skill_reference"]["base_revision"] == "_unversioned"
            elif stage == "sync":
                snapshot = task.result().references["demo"]
                assert "METHOD_BODY" in snapshot.prompt and "PUBLISHED" not in snapshot.prompt
                assert json.loads(snapshot.metadata_json)["base_revision"] == "_unversioned"
            assert "PUBLISHED" not in session.skill_loader.get_skill("demo").content
            again = await asyncio.wait_for(tool.execute("demo"), 0.7)
            assert again.success and "PUBLISHED" not in again.content and len(reads) == 1
            path.write_text(original(path).replace("PUBLISHED", "CURRENT"))
        finally:
            loader.validation_timeout_seconds = normal_timeout
            release.set()
            await task
        assert await asyncio.to_thread(finished.wait, 1)
        assert "PUBLISHED" not in session.skill_loader.get_skill("demo").content

        async def refreshed():
            while "CURRENT" not in (await tool.execute("demo")).content:
                await asyncio.sleep(0.01)

        await asyncio.wait_for(refreshed(), 2)
    finally:
        release.set()
        await app.aclose()


async def test_publication_and_rendering_never_reopen_a_validated_source(tmp_path, monkeypatch):
    from box_agent.plugins.self_evolve.skill_documents import UserSkillLoader

    loader = loader_at(tmp_path / "skills")
    original = loader.get_skill("demo")
    version = "_unversioned"
    ctx = SessionContext(config_at(tmp_path), SessionOptions(), HostBindings())
    rt = ExperienceRuntime(ctx)
    rt.source_loader = loader
    await rt.start(LearningProvider())
    try:
        await rt.drain()
        f = fact("f", "demo", version=version)
        rt.records.commit("demo", [f], [{"record": observation("o", [f], "FROM_HISTORY"),
                                       "reason": "prior", "expected_revision": 0}], rt.store)
        native = loader.validate_references(["demo"])
        view = UserSkillLoader(loader, rt.documents, rt.qa_settings)
        published = rt.documents.path(original, version)
        other = tmp_path / "other.md"
        other.write_text("---\nname: demo\ndescription: other\n---\nOTHER_OWNER")
        original.skill_path.replace(tmp_path / "source.md")
        original.skill_path.symlink_to(other)
        # Simulate a projection swapped after the native catalog has checked it.
        monkeypatch.setattr(loader, "_process_skill_paths", lambda *_: pytest.fail("second source expansion"))
        for operation in ("read_text", "read_bytes", "resolve"):
            method = getattr(type(original.skill_path), operation)

            def guarded(path, *args, _original=method, **kwargs):
                if path == original.skill_path:
                    pytest.fail("unbounded source access after validation")
                return _original(path, *args, **kwargs)

            monkeypatch.setattr(type(original.skill_path), operation, guarded)
        assert await rt._worker.queue.sync_skills() == 1
        assert "OTHER_OWNER" not in published.read_text()
        rendered = view._with_documents(native).references["demo"].prompt
        assert "METHOD_BODY" in rendered and "FROM_HISTORY" in rendered and "OTHER_OWNER" not in rendered
    finally:
        monkeypatch.undo()
        await rt.aclose()
        await rt.drain()


@pytest.mark.parametrize("pause", ["before_validation_returns", "before_sync"])
async def test_stale_background_catalog_never_rolls_back_a_newer_version(tmp_path, monkeypatch, pause):
    """A catalog read before an upgrade must not clear the newer version after the upgrade."""
    from time import time_ns

    from tests.test_self_evolve_qa_switches import open_session, seed_experience
    from box_agent.plugins.self_evolve.records import LocalRecords

    app, loader = create_runtime(), loader_at(tmp_path / "skills")
    # The frontmatter version comes from the catalog snapshot (unlike a market marker read live).
    source = loader.get_skill("demo").skill_path
    original = source.read_text()
    source.write_text(original.replace("name: demo", "name: demo\nversion: release-a"))
    loader.discover_skills()
    try:
        session, rt = await open_session(app, config_at(tmp_path, learn=True, use_experience=True),
                                          loader, LearningProvider())
        tool = session.agent.tools["get_skill"]
        seed_experience(rt, loader.get_skill("demo"))
        assert "PUBLISHED" in (await tool.execute("demo")).content
        records = LocalRecords(rt.directory / "records")

        # Delay an already captured A either inside validation or just before commit.
        paused, release = Event(), Event()
        if pause == "before_validation_returns":
            validate = rt.source_loader.avalidate_references

            async def blocked_validation(names, **kwargs):
                result = await validate(names, **kwargs)
                if not names:
                    paused.set()
                    assert await asyncio.to_thread(release.wait, 8)
                return result

            monkeypatch.setattr(rt.source_loader, "avalidate_references", blocked_validation)
        else:
            sync = rt.documents.sync

            def blocked_sync(*args):
                paused.set()
                assert release.wait(8)
                return sync(*args)

            monkeypatch.setattr(rt.documents, "sync", blocked_sync)
        background = asyncio.create_task(rt.sync_skills())
        assert await asyncio.to_thread(paused.wait, 5)

        # Meanwhile the Skill is upgraded, the foreground confirms it and learns on it.
        source.write_text(original.replace("name: demo", "name: demo\nversion: release-b"))
        upgraded = await tool.execute("demo")
        assert upgraded.raw_output["skill_reference"]["base_revision"] == "release-b"
        assert "PUBLISHED" not in upgraded.content
        new = {**fact("new", "demo", version="release-b"), "occurred_at": time_ns() // 1_000_000 + 1}
        op = {"record": observation("fresh", [new], "LEARNED_ON_B"), "reason": "new", "expected_revision": 0}
        assert records.commit("demo", [new], [op], rt.store)
        skill = loader.get_skill("demo")
        copy = rt.documents.path(skill, "release-b")
        head, body = source_parts(skill.skill_path.read_text())
        copy.parent.mkdir(parents=True, exist_ok=True)
        copy.write_bytes(render_document(head, body, [records.load("demo")["observations"]["fresh"][-1]]))

        release.set()
        await background
        doc = records.load("demo")
        assert doc["base_revision"] == "release-b"
        assert set(doc["facts"]) == {"new"} and set(doc["observations"]) == {"fresh"}
        assert copy.exists() and "LEARNED_ON_B" in copy.read_text()
        assert "LEARNED_ON_B" in (await tool.execute("demo")).content
    finally:
        release.set()
        await app.aclose()


def test_pending_save_preserves_version_confirmation_and_allows_later_rollback(tmp_path):
    from box_agent.plugins.self_evolve.records import LocalRecords

    records = LocalRecords(tmp_path / "records")
    doc = records.load("demo")
    records.select_version(doc, "B", set(), (10, 20))
    pending = records.load("demo")
    records.select_version(doc, "B", set(), (30, 50))
    assert records.save(pending)
    current = records.load("demo")
    # An old source captured during the confirmation is ambiguous, even
    # when its call started later. A subsequent independent read can roll back.
    records.select_version(current, "A", set(), (40, 60))
    assert records.load("demo")["base_revision"] == "B"
    records.select_version(current, "A", set(), (61, 70))
    assert records.load("demo")["base_revision"] == "A"


def test_selected_version_drops_every_other_versions_experience(tmp_path):
    from box_agent.plugins.self_evolve.records import LocalRecords

    records = LocalRecords(tmp_path / "records")
    old, cur = fact("old", "demo", version="1"), fact("cur", "demo", version="2")
    doc = {"skill": "demo", "base_revision": "2", "facts": {"old": old, "cur": cur},
           "observations": {"o1": [{**observation("o1", [old]), "revision": 1}],
                            "o2": [{**observation("o2", [cur]), "revision": 1}]}}
    origin = tmp_path / "published" / "demo" / ("0" * 64)
    copies = {origin / "v-1" / "SKILL.md", origin / "v-2" / "SKILL.md"}
    for path in copies:
        path.parent.mkdir(parents=True)
        path.write_text("x")
    assert records.select_version(doc, "2", copies) == "2"
    saved = records.load("demo")
    assert set(saved["facts"]) == {"cur"} and set(saved["observations"]) == {"o2"}
    assert copies == {origin / "v-2" / "SKILL.md"} and not (origin / "v-1" / "SKILL.md").exists()


def test_reading_published_version_fences_late_catalog_but_allows_rollback(tmp_path):
    from box_agent.plugins.self_evolve.skill_documents import SkillDocuments

    skill = loader_at(tmp_path / "skills").get_skill("demo")
    documents = SkillDocuments(tmp_path / "copies")
    records = documents.records
    documents.select_version(skill, "B", learn=True, sampled=(10, 20))
    copy = documents.path(skill, "B")
    copy.parent.mkdir(parents=True, exist_ok=True)
    copy.write_text("ON_B")
    doc = records.load("demo")
    row = fact("current", "demo", version="B")
    doc["facts"] = {"current": row}
    doc["observations"] = {"advice": [{**observation("advice", [row]), "revision": 1}]}
    assert records.save(doc)

    documents.select_version(skill, "B", learn=False, sampled=(40, 50))
    # A different runtime has no access to in-memory confirmation state.
    delayed = SkillDocuments(documents.root)
    delayed.select_version(skill, "A", learn=True, sampled=(25, 35))
    current = records.load("demo")
    assert current["base_revision"] == "B" and copy.read_text() == "ON_B"
    assert current["facts"] and current["observations"]
    documents.select_version(skill, "A", learn=True, sampled=(60, 70))
    assert records.load("demo")["base_revision"] == "A" and not copy.exists()


@pytest.mark.parametrize("background", [False, True])
async def test_market_upgrade_after_validation_never_labels_old_body_with_new_version(
    tmp_path, monkeypatch, background,
):
    from tests.test_self_evolve_qa_switches import open_session, seed_experience

    loader, app = loader_at(tmp_path / "skills"), create_runtime()
    path = loader.get_skill("demo").skill_path
    marker = path.parent / ".skill-installation.json"
    marker.write_text(json.dumps({"source": "hub", "versionId": "A"}))
    loader.discover_skills()
    try:
        session, rt = await open_session(app, config_at(tmp_path), loader, LearningProvider())
        await rt.drain()
        tool = session.agent.tools["get_skill"]
        published = seed_experience(rt, loader.get_skill("demo"))
        assert (await tool.execute("demo")).raw_output["skill_reference"]["base_revision"] == "A"
        validate = rt.source_loader.avalidate_references

        async def upgrade_after_read(*args, **kwargs):
            native = await validate(*args, **kwargs)
            import os

            mtime = marker.stat().st_mtime_ns
            path.write_text(path.read_text().replace("METHOD_BODY", "UPDATED_BODY"))
            marker.write_text(json.dumps({"source": "hub", "versionId": "B"}))
            # Installed files may preserve archive timestamps. The marker's
            # timestamp alone cannot prove the body belongs to this version.
            os.utime(marker, ns=(mtime, mtime))
            return native

        with monkeypatch.context() as patch:
            patch.setattr(rt.source_loader, "avalidate_references", upgrade_after_read)
            if background:
                await rt.sync_skills()
            else:
                result = await tool.execute("demo")
                assert result.success and "METHOD_BODY" in result.content
                assert "PUBLISHED" not in result.content
                assert not result.raw_output["skill_reference"].get("base_revision")
        assert published.exists() and rt.documents.records.load("demo")["facts"]
        fresh = await tool.execute("demo")
        assert "UPDATED_BODY" in fresh.content and "PUBLISHED" not in fresh.content
        assert fresh.raw_output["skill_reference"]["base_revision"] == "B"
        assert not published.exists()
    finally:
        await app.aclose()


@pytest.mark.parametrize("background", [False, True])
async def test_missing_market_marker_never_promotes_the_frontmatter_version(tmp_path, background):
    from tests.test_self_evolve_qa_switches import open_session, seed_experience

    loader, app = loader_at(tmp_path / "skills"), create_runtime()
    path = loader.get_skill("demo").skill_path
    path.write_text(path.read_text().replace("name: demo", "name: demo\nversion: 1.0"))
    marker = path.parent / ".skill-installation.json"
    installed = json.dumps({"source": "hub", "versionId": "release-a"})
    marker.write_text(installed)
    loader.discover_skills()
    try:
        session, rt = await open_session(app, config_at(tmp_path), loader, LearningProvider())
        await rt.drain()
        published = seed_experience(rt, loader.get_skill("demo"))
        tool = session.agent.tools["get_skill"]
        assert (await tool.execute("demo")).raw_output["skill_reference"]["base_revision"] == "release-a"

        await session.aclose()
        marker.unlink()
        # A new session must not mistake the gap for a local installation.
        session, rt = await open_session(app, config_at(tmp_path), loader, LearningProvider())
        await rt.drain()
        tool = session.agent.tools["get_skill"]
        if background:
            await rt.sync_skills()
        else:
            read = await tool.execute("demo")
            assert read.success and "METHOD_BODY" in read.content
            assert read.raw_output["skill_reference"].get("base_revision") != "1.0"
        saved = rt.documents.records.load("demo")
        assert saved["facts"] and saved["observations"] and published.exists()

        marker.write_text(installed)
        restored = await tool.execute("demo")
        assert restored.raw_output["skill_reference"]["base_revision"] == "release-a"
        assert BEGIN in restored.content
        marker.write_text(json.dumps({"source": "hub", "versionId": "release-b"}))
        assert (await tool.execute("demo")).raw_output["skill_reference"]["base_revision"] == "release-b"
        assert not published.exists() and not rt.documents.records.load("demo")["facts"]
    finally:
        await app.aclose()


async def test_busy_optional_reader_cannot_confirm_a_market_version_from_frontmatter(tmp_path, monkeypatch):
    from tests.test_self_evolve_qa_switches import open_session, seed_experience

    loader, app = loader_at(tmp_path / "skills"), create_runtime()
    path = loader.get_skill("demo").skill_path
    path.write_text(path.read_text().replace("name: demo", "name: demo\nversion: 1.0"))
    marker = path.parent / ".skill-installation.json"
    marker.write_text(json.dumps({"source": "hub", "versionId": "release-a"}))
    loader.discover_skills()
    try:
        session, rt = await open_session(app, config_at(tmp_path), loader, LearningProvider())
        await rt.drain()
        published = seed_experience(rt, loader.get_skill("demo"))
        tool = session.agent.tools["get_skill"]
        assert (await tool.execute("demo")).raw_output["skill_reference"]["base_revision"] == "release-a"
        monkeypatch.setattr(rt.skill_loader, "_start_read", lambda *_: None)
        read = await tool.execute("demo")
        assert read.success and "METHOD_BODY" in read.content and BEGIN not in read.content
        assert not read.raw_output["skill_reference"].get("base_revision")
        assert read.raw_output["skill_reference"]["base_generation"] is None
        assert published.exists()
        _ = [event async for event in run_qa(session, "Read demo and try an absent Skill.")]
        await asyncio.wait_for(rt.drain(), 3)
        job, = rt.store.jobs()
        window, = job["progress"]["error_windows"].values()
        assert window["skipped"] == "unconfirmed_version" and not window["fact_ids"]
        assert not job["progress"]["result_refs"]
    finally:
        await app.aclose()


async def test_long_market_version_can_publish_read_and_clear(tmp_path):
    from tests.test_self_evolve_qa_switches import open_session, seed_experience

    loader, app = loader_at(tmp_path / "skills"), create_runtime()
    skill = loader.get_skill("demo")
    marker = skill.skill_path.parent / ".skill-installation.json"
    version = "版" * 32
    marker.write_text(json.dumps({"source": "hub", "versionId": version}))
    try:
        session, rt = await open_session(app, config_at(tmp_path), loader, LearningProvider())
        await rt.drain()
        copy = seed_experience(rt, skill)
        await rt.sync_skills()
        tool = session.agent.tools["get_skill"]
        read = await tool.execute("demo")
        assert BEGIN in read.content and read.raw_output["skill_reference"]["base_revision"] == version
        marker.write_text(json.dumps({"source": "hub", "versionId": "other"}))
        assert BEGIN not in (await tool.execute("demo")).content
        assert not copy.exists()
    finally:
        await app.aclose()
