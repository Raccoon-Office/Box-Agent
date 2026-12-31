"""Durable FIFO ordering across sessions and independent identities."""

import asyncio
import json
from threading import Event

import pytest

from box_agent.plugins.self_evolve.extractor import learning_route
from box_agent.plugins.self_evolve.models import EvidenceRejected
from box_agent.plugins.self_evolve.runtime import ExperienceRuntime
from box_agent.schema import LLMResponse
from box_agent.session_context import HostBindings, SessionContext, SessionOptions
from box_agent.session_log import SessionLog
from box_agent.tools.skill_loader import SkillLoader
from tests.self_evolve_test_support import PROGRESS_TIMEOUT, STALL_TIMEOUT
from tests.test_agent_session import session_config


class QueueModel:
    model = "offline"
    api_base = "https://one.invalid/v1"
    max_output_tokens = 1024

    def __init__(self, *, pause=None):
        self.pause = pause
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.extracted, self.consolidations = [], []
        self.session_ids = []

    def for_model(self, *args, **kwargs):
        return self

    async def generate(self, messages, *, call_kind, session_id=""):
        self.session_ids.append(session_id)
        payload = json.loads(messages[1].content)
        if call_kind == "experience_extract":
            name = payload["failed_round"][0]["tool_name"]
            self.extracted.append(name)
            if name == self.pause:
                self.entered.set()
                await self.release.wait()
            if name == "invalid":
                return LLMResponse(content="{", finish_reason="stop")
            result = {"facts": [{"content": name}]}
        else:
            self.consolidations.append(payload)
            new = payload["new_facts"][0]["content"]
            rows = [{**row, "fact_refs": []} for row in payload["related_observations"]]
            rows.append({"observation_id": None, "scenario": "当出错时，", "content": new,
                         "memory_type": "operation_experience", "rationale": "fixture", "fact_refs": ["F1"]})
            if new == "invalid-ref":
                rows[-1]["fact_refs"] = ["F2"]
            result = {"observations": rows, "reason": "closed QA"}
        return LLMResponse(content=json.dumps(result), finish_reason="stop")


def runtime_at(root, user="user"):
    cfg = session_config(root)
    cfg.plugins["self_evolve"] = {"enabled": True, "state_dir": str(root / "state")}
    return ExperienceRuntime(SessionContext(cfg, SessionOptions(memory_tenant_id="tenant", memory_user_id=user),
                                            HostBindings()))


def close_qa(log, turn, name, scope, *, backend="local-json", model=None, legacy=False, request_session_id=None):
    route = None if legacy else learning_route(model or QueueModel())
    log.append("user/message", {"message": {"role": "user", "content": name or "greeting"}})
    owner = {"scope": scope.__dict__, "turn": turn, "external_qa": True, "backend": backend, "learning_route": route}
    if request_session_id is not None:
        owner["request_session_id"] = request_session_id
    log.append("experience/subjects", owner, ignorable=True)
    log.append("turn/start", {"turn": turn})
    if name:
        call = f"call-{turn}"
        log.append("tool/call", {"turn": turn, "step": 1, "name": name, "callId": call, "arguments": {}})
        log.append("tool/result", {"turn": turn, "step": 1, "result": {"success": False, "content": name},
                                  "message": {"role": "tool", "tool_call_id": call, "content": name}})
    log.append("turn/end", {"turn": turn})
    log.flush()


def close_two_skills(log, scope, model, first="slow"):
    log.append("user/message", {"message": {"role": "user", "content": "update both"}})
    log.append("experience/subjects", {"scope": scope.__dict__, "turn": 1, "external_qa": True,
                                      "backend": "local-json", "learning_route": learning_route(model)}, ignorable=True)
    log.append("turn/start", {"turn": 1})
    for step, name in enumerate(["get_skill", first, "get_skill", "fast"], 1):
        call = f"call-{step}"
        log.append("tool/call", {"turn": 1, "step": step, "name": name, "callId": call, "arguments": {}})
        result = {"success": name == "get_skill", "content": name}
        if result["success"]:
            result["rawOutput"] = {"skill_reference": {"name": "sheets" if step == 1 else "slides",
                                                       "base_revision": "1.0"}}
        log.append("tool/result", {"turn": 1, "step": step, "result": result,
                                   "message": {"role": "tool", "tool_call_id": call, "content": name}})
    log.append("turn/end", {"turn": 1})
    log.flush()


def two_skill_runtime(tmp_path):
    rt = runtime_at(tmp_path)
    for name in ("sheets", "slides"):
        folder = tmp_path / "skills" / name
        folder.mkdir(parents=True)
        (folder / "SKILL.md").write_text(f"---\nname: {name}\ndescription: example\nversion: 1.0\n---\nBODY")
    rt.source_loader = SkillLoader(sources=[(tmp_path / "skills", "user")])
    rt.source_loader.discover_skills()
    return rt


@pytest.mark.parametrize("stage", ["experience_extract", "experience_consolidate", "save", "publish"])
async def test_one_slow_skill_does_not_delay_another_skills_publication(tmp_path, monkeypatch, stage):
    model, rt = QueueModel(), two_skill_runtime(tmp_path)
    log = SessionLog.create(tmp_path / "logs", session_id="two-skills", cwd=tmp_path)
    started, release, resumed, published = Event(), Event(), Event(), Event()
    generate, sync = model.generate, rt.documents.sync

    def stall():
        started.set()
        release.wait(STALL_TIMEOUT)
        resumed.set()

    async def delayed(messages, *, call_kind):
        if call_kind == stage:
            payload = json.loads(messages[1].content)
            name = (payload["failed_round"][0]["tool_name"] if stage == "experience_extract"
                    else payload["new_facts"][0]["content"])
            if name == "slow":
                await asyncio.to_thread(stall)
        return await generate(messages, call_kind=call_kind)

    try:
        monkeypatch.setattr(model, "generate", delayed)
        await rt.start(model, log)
        await rt.drain()
        save = rt.records.save

        def slow_save(doc):
            if stage == "save" and doc["skill"] == "sheets":
                stall()
            return save(doc)

        def slow_sync(loader, records, store, skills, *args):
            if stage == "publish" and skills and "sheets" in skills:
                stall()
            result = sync(loader, records, store, skills, *args)
            if skills and "slides" in skills:
                published.set()
            return result

        monkeypatch.setattr(rt.records, "save", slow_save)
        monkeypatch.setattr(rt.documents, "sync", slow_sync)
        close_two_skills(log, rt.scope, model)
        await rt.enqueue_closed(log.path)
        assert await asyncio.to_thread(started.wait, PROGRESS_TIMEOUT)
        assert await asyncio.to_thread(published.wait, PROGRESS_TIMEOUT)
        assert not resumed.is_set()
        path = rt.documents.path(rt.source_loader.get_skill("slides"), "1.0")
        assert path.exists() and "fast" in path.read_text()
        assert len(rt.records.load("slides")["observations"]) == 1
        assert not rt.documents.path(rt.source_loader.get_skill("sheets"), "1.0").exists()
        release.set()
        await asyncio.wait_for(rt.drain(), PROGRESS_TIMEOUT)
        assert rt.store.jobs()[0]["state"] == "completed"
        assert len(rt.store.jobs()[0]["progress"]["result_refs"]) == 2
        assert "slow" in rt.documents.path(rt.source_loader.get_skill("sheets"), "1.0").read_text()
    finally:
        release.set()
        await rt.aclose()
        await rt.drain()
        log.close()


@pytest.mark.parametrize("first", ["invalid", "invalid-ref"])
async def test_failed_skill_is_skipped_once_and_the_next_qa_still_runs(tmp_path, first):
    model, rt = QueueModel(), two_skill_runtime(tmp_path)
    log = SessionLog.create(tmp_path / "logs", session_id="failed-skill", cwd=tmp_path)
    try:
        await rt.start(model, log)
        close_two_skills(log, rt.scope, model, first)
        close_qa(log, 2, "later", rt.scope, model=model)
        await rt.enqueue_closed(log.path)
        await rt.drain()
        failed, later = rt.store.jobs()
        assert (failed["state"], failed["attempts"], later["state"]) == ("failed", 1, "completed")
        assert failed["snapshot"] is None and len(failed["progress"]["result_refs"]) == 1
        assert model.extracted.count(first) == 1
        assert model.extracted.count("fast") == 1
        calls = [p["new_facts"][0]["content"] for p in model.consolidations]
        assert calls.count(first) == (0 if first == "invalid" else 1)
        assert calls.count("fast") == 1 and calls[-1] == "later"
        assert not rt.records.path("sheets").exists()
        assert rt.documents.path(rt.source_loader.get_skill("slides"), "1.0").read_text().count("fast") == 1
    finally:
        await rt.aclose()
        await rt.drain()
        log.close()


async def test_restart_skips_claimed_work_and_processes_only_new_queued_learning(tmp_path):
    model, rt = QueueModel(), runtime_at(tmp_path)
    log = SessionLog.create(tmp_path / "logs", session_id="interrupted", cwd=tmp_path)
    await rt.start(model, log)
    await rt.aclose()
    await rt.drain()
    for turn in range(1, 6):
        close_qa(log, turn, f"qa-{turn}", rt.scope)
    log.close()
    rt.reader.collect(str(log.path), rt.store)
    claimed = rt.store.claim_next(learning_route(model))
    assert claimed["state"] == "running" and claimed["attempts"] == 1
    # Simulate a crash after dispatch and three unfinished jobs from an old queue.
    for job, state in zip(rt.store.jobs()[1:4], ["extracting", "committing", "pending"]):
        rt.store.checkpoint(job["qa_id"], state=state, attempts=1)
    resumed = runtime_at(tmp_path)
    try:
        await resumed.start(model)
        await resumed.drain()
        assert model.extracted == ["qa-5"] and len(model.consolidations) == 1
        assert [job["state"] for job in resumed.store.jobs()] == ["failed"] * 4 + ["completed"]
    finally:
        await resumed.aclose()
        await resumed.drain()


async def test_recovery_and_correction_never_borrow_a_different_endpoint(tmp_path):
    log = SessionLog.create(tmp_path / "logs", session_id="routes", cwd=tmp_path)
    first, second = QueueModel(), QueueModel()
    second.api_base = "https://two.invalid/v1"
    rt = runtime_at(tmp_path)
    await rt.start(first, log)
    await rt.aclose()
    await rt.drain()
    close_qa(log, 1, "legacy", rt.scope, legacy=True)
    close_qa(log, 2, "private-a", rt.scope, model=first)
    close_qa(log, 3, "private-b", rt.scope, model=second)
    log.close()

    resumed = runtime_at(tmp_path)
    try:
        await resumed.start(second)
        await resumed.drain()
        assert second.extracted == ["private-b"]
        legacy, pending, done = resumed.store.jobs()
        assert [j["state"] for j in (legacy, pending, done)] == ["pending", "pending", "completed"]
        for source in (legacy, pending):
            with pytest.raises(EvidenceRejected, match="learning_route_unavailable"):
                await resumed.reextract_facts(source["qa_id"], identity="correction")
        assert second.extracted == ["private-b"]
        await resumed.start(first)
        await resumed.drain()
        assert first.extracted == ["private-a"]
        assert [j["state"] for j in resumed.store.jobs()] == ["pending", "completed", "completed"]
    finally:
        await resumed.aclose()
        await resumed.drain()


async def test_same_user_sessions_are_fifo_and_other_user_can_finish_while_head_is_busy(tmp_path):
    one, two, other = runtime_at(tmp_path), runtime_at(tmp_path), runtime_at(tmp_path, "other")
    logs = [SessionLog.create(tmp_path / "logs", session_id=n, cwd=tmp_path) for n in ("one", "two", "other")]
    model, other_model = QueueModel(pause="first"), QueueModel()
    try:
        for rt, llm, log in zip((one, two, other), (model, model, other_model), logs):
            await rt.start(llm, log)
            await rt.drain()
        close_qa(logs[0], 1, "first", one.scope)
        await one.enqueue_closed(logs[0].path)
        await asyncio.wait_for(model.entered.wait(), 3)
        close_qa(logs[1], 1, "second", two.scope)
        close_qa(logs[1], 2, "third", two.scope)
        await two.enqueue_closed(logs[1].path)
        await two.enqueue_closed(logs[1].path)
        close_qa(logs[2], 1, "independent", other.scope)
        await other.enqueue_closed(logs[2].path)
        await asyncio.wait_for(other.drain(), 3)
        assert model.extracted == ["first"]
        assert other_model.extracted == ["independent"]

        model.release.set()
        await asyncio.gather(one.drain(), two.drain())
        assert model.extracted == ["first", "second", "third"]
        assert model.session_ids == ["one", "one", "two", "two", "two", "two"]
        assert other_model.session_ids == ["other", "other"]
        assert [len(p["related_observations"]) for p in model.consolidations] == [0, 1, 2]
        assert [j["state"] for j in one.store.jobs()] == ["completed"] * 3
        assert len(one.records.load(None)["facts"]) == 3
        assert len(other.records.load(None)["facts"]) == 1
    finally:
        model.release.set()
        await asyncio.gather(one.aclose(), two.aclose(), other.aclose())
        for log in logs:
            log.close()


@pytest.mark.parametrize(("failure", "error", "extractions", "consolidations"), [
    ("invalid", "invalid_model_json", 1, 0),
    ("invalid-ref", "invalid_observation_fact_refs", 1, 1),
])
async def test_restart_enqueues_missing_closures_skips_remote_history_and_never_retries_failure(
    tmp_path, failure, error, extractions, consolidations,
):
    log = SessionLog.create(tmp_path / "logs", session_id="recover", cwd=tmp_path)
    first = runtime_at(tmp_path)
    await first.start(QueueModel(), log)
    await first.aclose()
    await first.drain()
    # Simulate a process which flushed turn/end but died before cursor advancement.
    for turn, name, backend in [(1, "historical", "memsense"), (2, failure, "local-json"),
                                (3, None, "local-json"), (4, "next", "local-json")]:
        close_qa(log, turn, name, first.scope, backend=backend)
    log.close()
    model = QueueModel()
    for _ in range(2):
        rt = runtime_at(tmp_path)
        try:
            await rt.start(model)
            await rt.drain()
            jobs = rt.store.jobs()
            assert [(j["state"], j["attempts"]) for j in jobs] == [("failed", 1), ("completed", 1), ("completed", 1)]
            assert jobs[0]["error"] == error
            assert jobs[1]["progress"]["fact_ids"] == []
            assert len(rt.records.load(None)["facts"]) == 1
        finally:
            await rt.aclose()
    assert model.extracted == [failure] * extractions + ["next"]
    assert [p["new_facts"][0]["content"] for p in model.consolidations] == [failure] * consolidations + ["next"]


@pytest.mark.parametrize("switch_endpoint", [False, True])
async def test_interrupted_write_is_not_replayed_and_correction_reads_saved_facts(tmp_path, monkeypatch,
                                                                                   switch_endpoint):
    model = QueueModel()
    rt = runtime_at(tmp_path)
    log = SessionLog.create(tmp_path / "logs", session_id="partial-write", cwd=tmp_path)
    try:
        await rt.start(model, log)
        await rt.drain()
        write = rt.records.save

        def interrupted(doc):
            saved = write(doc)
            if len(doc["facts"]) == 1:
                raise OSError("rename completed before acknowledgement")
            return saved

        monkeypatch.setattr(rt.records, "save", interrupted)
        close_qa(log, 1, "first", rt.scope)
        close_qa(log, 2, "second", rt.scope)
        await rt.enqueue_closed(log.path)
        await rt.drain()
        assert [j["state"] for j in rt.store.jobs()] == ["failed", "completed"]
    finally:
        await rt.aclose()
        log.close()

    resumed = runtime_at(tmp_path)
    try:
        if switch_endpoint:
            other = QueueModel()
            other.api_base = "https://other.invalid/v1"
            await resumed.start(other)
            await resumed.drain()
            assert not other.extracted and not other.consolidations
            assert [j["state"] for j in resumed.store.jobs()] == ["failed", "completed"]
        await resumed.start(model)
        await resumed.drain()
        first, second = resumed.store.jobs()
        assert (first["state"], second["state"]) == ("failed", "completed")
        assert model.extracted == ["first", "second"] and len(model.consolidations) == 2
        saved = resumed.records.load(None)
        assert len(saved["observations"]) == 2 and all(len(h) == 1 for h in saved["observations"].values())
        oid, = [key for key, h in saved["observations"].items() if h[-1]["content"] == "first"]
        fid, = saved["observations"][oid][-1]["fact_ids"]
        replacements = await resumed.reextract_facts(first["qa_id"], identity="review")
        assert replacements == await resumed.reextract_facts(first["qa_id"], identity="review")
        assert len(model.extracted) == 3
        replacement = replacements[0]["fact_id"]
        assert replacement != fid
        await resumed.correct_fact(fid, reason="reviewed", identity="correction", replacement_fact_ids=[replacement])
        doc = resumed.records.load(None)
        assert doc["facts"][replacement]["status"] == "active"
        assert doc["facts"][fid]["status"] == "invalidated"
        assert doc["observations"][oid][-1]["status"] == "pending_review"
    finally:
        await resumed.aclose()
