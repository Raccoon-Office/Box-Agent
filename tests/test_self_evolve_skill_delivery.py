"""Native Skill reads from user documents, publication and lifecycle regressions."""

import asyncio
from hashlib import sha256
import json
from pathlib import Path
from threading import Event

import pytest

from box_agent.agent_session import AgentSession
from box_agent.events import DoneEvent, StopReason
from box_agent.plugins.self_evolve import create_runtime
from box_agent.plugins.self_evolve.config import SelfEvolveConfig
from box_agent.plugins.self_evolve.models import EvidenceRejected
from box_agent.plugins.self_evolve.runtime import ExperienceRuntime
from box_agent.plugins.self_evolve.skill_documents import BEGIN, END, body_revision, render_document, source_parts
from box_agent.schema import FunctionCall, LLMResponse, Message, StreamEvent, ToolCall
from box_agent.session_context import HostBindings, SessionContext, SessionOptions
from box_agent.session_log import SessionLog
from box_agent.skill_context import SkillReferenceContext, read_reference
from box_agent.skill_runtime import SkillRuntime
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
        version = body_revision(source_parts(source.read_text())[1])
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


async def test_top10_uses_unique_qa_steps_and_promotes_next_after_withdrawal(tmp_path):
    loader = loader_at(tmp_path / "skills")
    config = config_at(tmp_path)
    ctx = SessionContext(config, SessionOptions(workspace_dir=tmp_path), HostBindings())
    runtime = ExperienceRuntime(ctx)
    runtime.source_loader = loader
    await runtime.start(LearningProvider())
    await runtime.drain()
    try:
        skill = loader.get_skill("demo")
        ver = body_revision("METHOD_BODY")
        same_step = [fact(f"f{i}", "demo", qa="qa-a", step=2, version=ver) for i in range(3)]
        other = fact("other", "demo", qa="qa-b", step=2, version=ver)
        facts = [*same_step, other]
        ops = []
        for i in range(21):
            # Two separate records support the same advice across different QAs.
            sources = [other] if i == 20 else same_step if i == 9 else [facts[0]]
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
        doc = runtime.records.load("demo")
        doc["observations"]["o09"][-1]["content"] += " off-page edit"
        runtime.records.save(doc)
        assert await runtime.sync_skills() == 0 and path.stat().st_mtime_ns == mtime
        await runtime.disable("o00", "withdrawn", identity="disable")
        assert "advice-09." in path.read_text() and "advice-00." not in path.read_text()
        await runtime.invalidate(["f0"], "incorrect", identity="invalid")
        assert path.read_text().count("advice-") == 1 and "advice-20." in path.read_text()
        await runtime.invalidate(["other"], "incorrect", identity="invalid-other")
        assert BEGIN not in path.read_text() and END not in path.read_text()
        assert len(runtime.records.load("demo")["observations"]) == 21
    finally:
        await runtime.aclose()


async def test_user_views_isolate_native_pages_host_selection_and_assets(tmp_path, monkeypatch):
    loader = loader_at(tmp_path / "catalog")
    origin = loader.get_skill("demo").skill_path
    asset = origin.parent / "references" / "guide.md"
    asset.parent.mkdir()
    asset.write_text("GUIDE")
    origin.write_text(origin.read_text() + "\n[guide](references/guide.md)\n\n## 操作经验\n\nAuthor note.\n")
    loader.maybe_reload()
    source_text = origin.read_text()
    version = body_revision(source_parts(source_text)[1])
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

        # Check version isolation while the old advice is still active.
        origin.write_text(source_text + "New method.\n")
        upgraded = await reader.execute("demo")
        assert upgraded.raw_output["skill_reference"]["base_revision"] != version and "New method." in upgraded.content
        assert "ALICE_ONLY" not in upgraded.content
        origin.write_text(source_text)
        assert "ALICE_ONLY" in (await reader.execute("demo")).content

        await experience.disable("o", "withdrawn", identity="one")
        assert not (await reader.execute("demo", offset=meta["next_offset"], revision=meta["revision"])).success
        fresh = await reader.execute("demo")
        assert "ALICE_ONLY" not in fresh.content and "Author note." in fresh.content
        assert fresh.raw_output["skill_reference"]["base_revision"] == version
    finally:
        await app.aclose()


@pytest.mark.parametrize("other_qa", ["other QA", "qa"], ids=["different-turn", "same-turn"])
async def test_forgetting_removes_historical_revisions_and_copies_across_installations(tmp_path, other_qa):
    first, second = (loader_at(tmp_path / n) for n in ("install-a", "install-b"))
    cfg = config_at(tmp_path)
    rt = ExperienceRuntime(SessionContext(cfg, SessionOptions(), HostBindings()))
    rt.source_loader = first
    await rt.start(LearningProvider())
    try:
        await rt.drain()
        ver = body_revision("METHOD_BODY")
        f = fact("target", "demo", version=ver)
        keep = fact("other", "demo", version=ver, qa=other_qa, step=2)
        ops = [{"record": observation("withdraw", [f], "EARLIER"), "reason": "first", "expected_revision": 0},
               {"record": observation("withdraw", [f], "LATEST"), "reason": "second", "expected_revision": 1},
               {"record": observation("keep", [keep], "UNRELATED"), "reason": "separate", "expected_revision": 0}]
        rt.records.commit("demo", [f, keep], ops, rt.store)
        rt.store.enqueue({"qa_id": f["source_qa_id"]})
        rt.store.checkpoint(f["source_qa_id"], state="completed")
        await rt.sync_skills()
        rt.source_loader = second
        await rt.sync_skills()
        paths = [rt.documents.path(loader.get_skill("demo"), ver) for loader in (first, second)]
        assert all("LATEST" in path.read_text() for path in paths)
        result = await rt.forget([{"record_type": "fact", "record_id": "target"}], identity="forget-test",
                                 coverage_confirmed=True, source_cleanup=lambda _: {f["source_qa_id"]: True})
        assert result["status"] == "completed"
        assert all("LATEST" not in path.read_text() and "UNRELATED" in path.read_text() for path in paths)
        doc = rt.records.load("demo")
        assert set(doc["facts"]) == {"other"} and set(doc["observations"]) == {"keep"}
        assert rt.store.fact_usable(doc["facts"]["other"])
        assert rt.store.blocked("qa", f["source_qa_id"])
        with pytest.raises(EvidenceRejected, match="correction_source_unavailable"):
            await rt.reextract_facts(f["source_qa_id"], identity="retry")
        with pytest.raises(EvidenceRejected, match="forgotten_source"):
            rt.records.commit("demo", [fact("replay", "demo", version=ver, qa=f["source_qa_id"])], [], rt.store)
    finally:
        await rt.aclose()


@pytest.mark.parametrize("shared_qa, target", [("qa", "fact"), ("independent", "fact"),
                                              ("independent", "observation")])
async def test_forget_keeps_shared_support_and_limits_log_cleanup(tmp_path, shared_qa, target, monkeypatch):
    loader = loader_at(tmp_path / "skills")
    config = config_at(tmp_path, learn=False, use_experience=True)
    rt = ExperienceRuntime(SessionContext(config, SessionOptions(), HostBindings()))
    rt.source_loader = loader
    await rt._management()
    version = body_revision("METHOD_BODY")
    path = rt.documents.path(loader.get_skill("demo"), version)
    first = fact("first-id", "demo", version=version)
    shared = fact("shared-id", "demo", qa=shared_qa, step=2, version=version)
    for qa in {"qa", shared_qa}:
        rt.store.enqueue({"qa_id": qa})
        ids = [row["fact_id"] for row in (first, shared) if row["source_qa_id"] == qa]
        rt.store.checkpoint(qa, state="completed", progress={"fact_ids": ids})
    ops = [{"record": observation("combined-id", [first, shared], "COMBINED"),
            "reason": "combined", "expected_revision": 0},
           {"record": observation("independent-id", [shared], "INDEPENDENT"),
            "reason": "separate", "expected_revision": 0}]
    rt.records.commit("demo", [first, shared], ops, rt.store)
    await rt.sync_skills()
    assert "COMBINED" in path.read_text() and "INDEPENDENT" in path.read_text()
    cleaned = []

    def cleanup(locators):
        cleaned.extend(item["qa_id"] for item in locators)
        return dict.fromkeys(cleaned, True)

    targets = [{"record_type": target, "record_id": "first-id" if target == "fact" else "combined-id"}]
    if target == "fact" and shared_qa != "qa":
        # Restart after removing records but before processing source logs.
        def interrupt(*args, **kwargs):
            raise OSError("interrupted")

        with monkeypatch.context() as patch:
            patch.setattr(rt.store, "scrub", interrupt)
            with pytest.raises(OSError, match="interrupted"):
                await rt.forget(targets, identity="withdraw")
        await rt.aclose()
        rt = ExperienceRuntime(SessionContext(config, SessionOptions(), HostBindings()))
        rt.source_loader = loader
    pending = await rt.forget(targets, identity="withdraw")
    assert pending["status"] == "pending" and pending["local"] == "derived_cleaned_raw_source_pending"
    assert "COMBINED" not in path.read_text() and "INDEPENDENT" in path.read_text()
    receipt = await rt.forget(targets, identity="withdraw", coverage_confirmed=True, source_cleanup=cleanup)
    assert receipt["status"] == "completed"
    expected = ["qa"] if target == "fact" else ["independent", "qa"]
    assert sorted(cleaned) == expected
    assert rt.store.blocked("qa", "qa")
    if target == "fact" and shared_qa != "qa":
        assert not rt.store.blocked("qa", shared_qa)
        assert rt.store.job(shared_qa)["state"] == "completed"
    await rt.aclose()
    reopened = ExperienceRuntime(SessionContext(config, SessionOptions(), HostBindings()))
    reopened.source_loader = loader
    await reopened.forget(targets, identity="withdraw", source_cleanup=cleanup)
    await reopened.sync_skills()
    assert sorted(cleaned) == expected
    assert reopened.store.fact_usable(reopened.records.load("demo")["facts"]["shared-id"])
    assert "INDEPENDENT" in path.read_text()
    await reopened.aclose()


@pytest.mark.parametrize("action", ["disable", "correct", "forget"])
async def test_read_only_session_manages_experience_without_starting_learning(tmp_path, action):
    loader = loader_at(tmp_path / "skills")
    ctx = SessionContext(config_at(tmp_path), SessionOptions(), HostBindings())
    writer = ExperienceRuntime(ctx)
    writer.source_loader = loader
    await writer.start(LearningProvider())
    await writer.drain()
    try:
        version = body_revision("METHOD_BODY")
        f = fact("f", "demo", version=version)
        writer.records.commit("demo", [f], [{"record": observation("o", [f], "REMOVE_ME"),
                                            "reason": "prior", "expected_revision": 0}], writer.store)
        await writer.sync_skills()
        path = writer.documents.path(loader.get_skill("demo"), version)
        assert "REMOVE_ME" in path.read_text()
    finally:
        await writer.aclose()
        await writer.drain()
    read = ExperienceRuntime(SessionContext(config_at(tmp_path, learn=False, use_experience=True),
                                            SessionOptions(), HostBindings()))
    read.source_loader = loader
    assert read.store is None
    with pytest.raises(EvidenceRejected, match="learning_unavailable"):
        await read.reextract_facts(f["source_qa_id"], identity="review")
    assert read.store is None
    if action == "disable":
        await read.disable("o", "incorrect", identity="review")
    elif action == "correct":
        await read.correct_fact("f", reason="withdrawn", identity="review")
    else:
        await read.forget([{"record_type": "fact", "record_id": "f"}], identity="review")
    assert "REMOVE_ME" not in path.read_text()
    assert not read.learning and not read.store.jobs() and read.model is None
    await read.aclose()


@pytest.mark.parametrize("stage", ["read", "refresh", "sync"])
async def test_stalled_experience_copy_falls_back_to_native_skill_and_recovers(tmp_path, monkeypatch, stage):
    from tests.test_self_evolve_qa_switches import open_session, seed_experience

    loader, app = loader_at(tmp_path / "skills"), create_runtime()
    loader.validation_timeout_seconds = 0.1
    session, rt = await open_session(app, config_at(tmp_path, learn=False), loader, LearningProvider())
    path = seed_experience(rt, loader.get_skill("demo"))
    tool = session.agent.tools["get_skill"]
    started, release, finished = Event(), Event(), Event()
    original = Path.read_text
    reads = []

    def stall(file, *args, **kwargs):
        data = original(file, *args, **kwargs)
        if file == path and not release.is_set():
            reads.append(file)
            started.set()
            release.wait(4)
            finished.set()
        return data

    try:
        assert "PUBLISHED" in (await tool.execute("demo")).content
        monkeypatch.setattr(Path, "read_text", stall)
        if stage == "read":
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
            if stage == "read":
                result = task.result()
                assert result.success and "METHOD_BODY" in result.content and "PUBLISHED" not in result.content
                assert result.raw_output["skill_reference"]["base_revision"] == body_revision("METHOD_BODY")
            elif stage == "sync":
                snapshot = task.result().references["demo"]
                assert "METHOD_BODY" in snapshot.prompt and "PUBLISHED" not in snapshot.prompt
                assert json.loads(snapshot.metadata_json)["base_revision"] == body_revision("METHOD_BODY")
            assert "PUBLISHED" not in session.skill_loader.get_skill("demo").content
            again = await asyncio.wait_for(tool.execute("demo"), 0.7)
            assert again.success and "PUBLISHED" not in again.content and len(reads) == 1
            path.write_text(original(path).replace("PUBLISHED", "CURRENT"))
        finally:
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
    version = body_revision("METHOD_BODY")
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
