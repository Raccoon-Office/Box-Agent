"""Durable FIFO ordering across sessions and independent identities."""

import asyncio
import json

import pytest

from box_agent.plugins.self_evolve.runtime import ExperienceRuntime
from box_agent.schema import LLMResponse
from box_agent.session_context import HostBindings, SessionContext, SessionOptions
from box_agent.session_log import SessionLog
from tests.test_agent_session import session_config


class QueueModel:
    model = "offline"
    max_output_tokens = 1024

    def __init__(self, *, pause=None):
        self.pause = pause
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.extracted, self.consolidations = [], []

    def for_model(self, *args, **kwargs):
        return self

    async def generate(self, messages, *, call_kind):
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


def close_qa(log, turn, name, scope, *, backend="local-json"):
    log.append("user/message", {"message": {"role": "user", "content": name or "greeting"}})
    log.append("experience/subjects", {"scope": scope.__dict__, "turn": turn, "external_qa": True,
                                      "backend": backend}, ignorable=True)
    log.append("turn/start", {"turn": turn})
    if name:
        call = f"call-{turn}"
        log.append("tool/call", {"turn": turn, "step": 1, "name": name, "callId": call, "arguments": {}})
        log.append("tool/result", {"turn": turn, "step": 1, "result": {"success": False, "content": name},
                                  "message": {"role": "tool", "tool_call_id": call, "content": name}})
    log.append("turn/end", {"turn": turn})
    log.flush()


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
    ("invalid", "invalid_model_json", 3, 0),
    ("invalid-ref", "invalid_observation_fact_refs", 1, 3),
])
async def test_restart_enqueues_missing_closures_skips_remote_history_and_advances_after_three_failures(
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
            assert [(j["state"], j["attempts"]) for j in jobs] == [("failed", 3), ("completed", 1), ("completed", 1)]
            assert jobs[0]["error"] == error
            assert jobs[1]["progress"]["fact_ids"] == []
            assert len(rt.records.load(None)["facts"]) == 1
        finally:
            await rt.aclose()
    assert model.extracted == [failure] * extractions + ["next"]
    assert [p["new_facts"][0]["content"] for p in model.consolidations] == [failure] * consolidations + ["next"]


async def test_prepared_write_resumes_before_next_qa_and_correction_reads_local_facts(tmp_path, monkeypatch):
    model = QueueModel()
    rt = runtime_at(tmp_path)
    log = SessionLog.create(tmp_path / "logs", session_id="partial-write", cwd=tmp_path)
    try:
        await rt.start(model, log)
        await rt.drain()
        write = rt.records.save

        def interrupted(doc):
            write(doc)
            raise OSError("rename completed before acknowledgement")

        monkeypatch.setattr(rt.records, "save", interrupted)
        close_qa(log, 1, "first", rt.scope)
        close_qa(log, 2, "second", rt.scope)
        await rt.enqueue_closed(log.path)
        await rt.drain()
        assert [j["state"] for j in rt.store.jobs()] == ["committing", "pending"]
    finally:
        await rt.aclose()
        log.close()

    resumed = runtime_at(tmp_path)
    try:
        await resumed.start(model)
        await resumed.drain()
        first, second = resumed.store.jobs()
        assert first["state"] == second["state"] == "completed"
        assert model.extracted == ["first", "second"] and len(model.consolidations) == 2
        fid, = first["progress"]["fact_ids"]
        oid = first["progress"]["result_refs"][0]["observation_id"]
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
