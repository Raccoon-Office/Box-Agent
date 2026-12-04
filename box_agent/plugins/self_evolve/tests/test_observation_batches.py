"""Exercise the model inputs and durable writes of the observation consolidator."""

import asyncio
import json
from copy import copy
from types import SimpleNamespace

import httpx
import pytest

from box_agent.plugins.self_evolve.client import MemSenseClient
from box_agent.plugins.self_evolve.config import SelfEvolveConfig
from box_agent.plugins.self_evolve.consolidator import ObservationConsolidator
from box_agent.plugins.self_evolve.extractor import UtilityModel
from box_agent.plugins.self_evolve.models import EXTRACTOR_VERSION, EvidenceRejected, Scope
from box_agent.plugins.self_evolve.prompts import OPERATION_CONSOLIDATION_PROMPT
from box_agent.plugins.self_evolve.runtime import ExperienceRuntime, fact_write_item
from box_agent.plugins.self_evolve.store import ExperienceStore
from box_agent.schema import LLMResponse
from box_agent.session_context import HostBindings, SessionContext, SessionOptions
from box_agent.session_log import SessionLog
from tests.test_agent_session import session_config


class Memory(MemSenseClient):
    """Use the production client and journal with an in-memory MemSense endpoint."""

    def __init__(self, path):
        self.scope = Scope("tenant", "user")
        self.store = ExperienceStore(path, self.scope)
        self.store.enqueue({"qa_id": "qa"})
        self.facts = {}
        self.observations = {}
        self.receipts = {}
        self.write_keys = []
        self.drop_ack_for = None

    def fact(self, name, skill, *, qa="qa"):
        row = {"fact_id": name, "content": name, "entities": [skill] if skill else [],
               "source_qa_id": qa, "source_refs": [], "occurred_at": "2026-12-02",
               "extractor_version": EXTRACTOR_VERSION, "status": "active", "scope": self.scope.__dict__}
        self.facts[name] = row
        return row

    def observation(self, name, skill):
        source = self.fact("source-" + name, skill, qa="prior-qa")
        row = {"observation_id": name, "memory_type": "operation_experience", "scenario": "opening a file",
               "content": name, "rationale": "fixture", "fact_ids": [source["fact_id"]],
               "entities": source["entities"], "status": "active", "status_reason": None, "superseded_by": None,
               "revision": 1, "scope": self.scope.__dict__}
        self.observations[name] = [row]
        return row

    async def post(self, route, body):
        if route == "facts/save":
            for row in body["items"]:
                self.facts.setdefault(row["fact_id"], {**row, "status": "active", "scope": self.scope.__dict__})
            return {"saved": [{"fact_id": row["fact_id"]} for row in body["items"]]}
        if route == "facts/get":
            # MemSense does not guarantee the order of a read by ID.
            return {"items": [self.facts[fid] for fid in reversed(body["fact_ids"]) if fid in self.facts]}
        if route == "observations/get":
            if "refs" in body:
                rows = [versions[ref.get("revision", len(versions)) - 1] for ref in body["refs"]
                        if (versions := self.observations.get(ref["observation_id"]))]
                return {"items": rows}
            criteria = body["filter"]
            rows = [versions[-1] for versions in self.observations.values()]
            rows = [row for row in rows if row["status"] == criteria["status"]
                    and row["memory_type"] == criteria["memory_type"]
                    and ("entities" not in criteria or set(row["entities"]) & set(criteria["entities"]))]
            offset = int(body.get("cursor", 0))
            return {"items": rows[offset:offset + 2], "has_more": offset + 2 < len(rows),
                    "next_cursor": str(offset + 2)}
        assert route == "observations/save"
        key = body["idempotency_key"]
        self.write_keys.append(key)
        if key not in self.receipts:
            items = []
            for operation in body["operations"]:
                row = operation["record"]
                versions = self.observations.setdefault(row["observation_id"], [])
                assert operation["expected_revision"] == len(versions)
                versions.append({**row, "revision": len(versions) + 1, "scope": self.scope.__dict__,
                                 "change_reason": operation["reason"]})
                items.append({"observation_id": row["observation_id"], "revision": len(versions), "changed": True})
            self.receipts[key] = {"items": items}
            if any(self.drop_ack_for in op["record"]["fact_ids"] for op in body["operations"]):
                raise httpx.ReadTimeout("fixture dropped acknowledgement after save")
        return self.receipts[key]

    async def aclose(self):
        pass


class Provider:
    model = "offline"
    max_output_tokens = 1024

    def __init__(self, respond=None):
        self.requests = []
        self.respond = respond

    async def generate(self, messages, *, call_kind):
        assert call_kind == "experience_consolidate" and messages[0].content == OPERATION_CONSOLIDATION_PROMPT
        payload = json.loads(messages[1].content)
        self.requests.append(payload)
        operations = await self.respond(payload) if self.respond else []
        return LLMResponse(content=json.dumps({"operations": operations}), finish_reason="stop")


def create_advice(payload):
    first = payload["new_facts"][0]
    return {"operation": "create", "fact_ids": [first["fact_id"]], "observation_ids": [],
            "reason": "fixture evidence", "memory_type": "operation_experience",
            "scenario": "opening a file", "content": "advice for " + first["content"], "rationale": "fixture"}


def consolidator(memory, provider, **settings):
    config = SelfEvolveConfig(**settings)
    return ObservationConsolidator(memory, UtilityModel(provider, config), memory.store, config, lambda *a, **kw: None)


@pytest.fixture
def memory(tmp_path):
    return Memory(tmp_path / "journal.sqlite")


async def test_skill_batches_overlap_and_the_next_batch_sees_the_previous_write(memory):
    facts = [memory.fact(f"sheet-{i}", "sheets") for i in range(9)]
    facts.insert(1, memory.fact("slides-0", "slides"))
    for name in ("old-1", "old-2", "old-3"):
        memory.observation(name, "sheets")
    memory.observation("slide-advice", "slides")
    ready = {skill: asyncio.Event() for skill in ("sheets", "slides")}

    async def respond(payload):
        owner = payload["new_facts"][0]["skill"]
        ready[owner].set()
        await asyncio.wait_for(ready["slides" if owner == "sheets" else "sheets"].wait(), 3)
        if owner == "slides":
            return []
        advice = create_advice(payload)
        if payload["new_facts"][0]["content"] == "sheet-8":
            prior = next(row for row in payload["related_observations"] if row["content"] == "advice for sheet-0")
            advice.update(operation="update", observation_ids=[prior["observation_id"]],
                          fact_ids=advice["fact_ids"] + prior["fact_ids"])
        return [advice]

    provider = Provider(respond)
    # Exercise the same manifest readback used by the normal QA learning path.
    current = await ExperienceRuntime.check_fact_manifest(
        SimpleNamespace(remote=memory), [fact_write_item(fact) for fact in facts],
    )
    result = await consolidator(memory, provider).process(memory.store.job("qa"), current)
    saved, = result
    assert saved["revision"] == 2 and len(provider.requests) == 3
    assert memory.observations[saved["observation_id"]][-1]["fact_ids"] == ["sheet-8", "sheet-0"]
    by_skill = {skill: [p for p in provider.requests if p["new_facts"][0]["skill"] == skill] for skill in ready}
    first, last = by_skill["sheets"]
    slides, = by_skill["slides"]
    assert [f["content"] for f in first["new_facts"]] == [f"sheet-{i}" for i in range(8)]
    assert [f["content"] for f in last["new_facts"]] == ["sheet-8"]
    assert [f["content"] for f in slides["new_facts"]] == ["slides-0"]
    assert {o["content"] for o in first["related_observations"]} == {"old-1", "old-2", "old-3"}
    assert {o["content"] for o in last["related_observations"]} == {"old-1", "old-2", "old-3", "advice for sheet-0"}
    assert [o["content"] for o in slides["related_observations"]] == ["slide-advice"]
    for owner, inputs in by_skill.items():
        for payload in inputs:
            assert set(payload) == {"new_facts", "related_observations", "supporting_facts", "unavailable_sources"}
            assert all(row["skill"] == owner for field in ("new_facts", "related_observations", "supporting_facts")
                       for row in payload[field])
            assert {fid for o in payload["related_observations"] for fid in o["fact_ids"]} == {
                f["fact_id"] for f in payload["supporting_facts"]
            }


async def test_unowned_facts_see_all_eligible_unowned_observations(memory):
    for name in ("one", "two", "three", "withdrawn"):
        memory.observation(name, None)
    memory.facts["source-withdrawn"]["status"] = "invalidated"
    memory.observation("named", "sheets")
    provider = Provider()
    await consolidator(memory, provider).process(memory.store.job("qa"), [memory.fact("unowned", None)])
    payload, = provider.requests
    assert [f["skill"] for f in payload["new_facts"]] == [None]
    assert {o["content"] for o in payload["related_observations"]} == {"one", "two", "three"}
    assert {f["content"] for f in payload["supporting_facts"]} == {"source-one", "source-two", "source-three"}


async def test_oversize_skill_retries_with_all_observations_and_skips_completed_sibling(memory):
    facts = [memory.fact("sheet-0", "sheets"), memory.fact("slide-0", "slides")]
    for i in range(4):
        memory.observation(f"old-{i}", "sheets")["content"] = "x" * 1200
    provider = Provider()
    with pytest.raises(EvidenceRejected, match="input_too_large"):
        await consolidator(memory, provider, max_extraction_input_chars=len(OPERATION_CONSOLIDATION_PROMPT) + 3500
                           ).process(memory.store.job("qa"), facts)
    assert [p["new_facts"][0]["skill"] for p in provider.requests] == ["slides"]
    assert memory.write_keys == []
    await consolidator(memory, provider).process(memory.store.job("qa"), facts)
    assert [p["new_facts"][0]["skill"] for p in provider.requests] == ["slides", "sheets"]
    assert len(provider.requests[-1]["related_observations"]) == 4


async def test_restart_reuses_the_pending_write_and_skips_completed_batches(memory):
    facts = [memory.fact(f"sheet-{i}", "sheets") for i in range(9)] + [memory.fact("slide-0", "slides")]
    memory.drop_ack_for = "sheet-8"

    async def respond(payload):
        return [create_advice(payload)]

    provider = Provider(respond)
    with pytest.raises(httpx.ReadTimeout):
        await consolidator(memory, provider).process(memory.store.job("qa"), facts)
    assert len(provider.requests) == 3
    pending, = memory.store.job("qa")["progress"]["pending_observation_batches"].values()
    assert pending["body"]["operations"][0]["record"]["fact_ids"] == ["sheet-8"]

    # A withdrawn Fact in an earlier batch must not move the pending batch boundary.
    facts[2]["status"] = "invalidated"
    saved = await consolidator(memory, provider).process(memory.store.job("qa"), facts)
    assert len(provider.requests) == 3 and len(saved) == 3
    assert len(memory.write_keys) == 4 and len(set(memory.write_keys)) == 3
    assert memory.write_keys[-1] in memory.write_keys[:-1]
    assert all(len(versions) == 1 for versions in memory.observations.values())
    assert not memory.store.job("qa")["progress"]["pending_observation_batches"]


async def test_legacy_deferred_job_reprocesses_only_the_skill_with_outstanding_observations(memory):
    memory.observation("remaining", "sheets")
    memory.observation("saved", "slides")
    facts = [memory.fact("sheet-0", "sheets"), memory.fact("slide-0", "slides")]
    memory.store.checkpoint("qa", progress={"consolidation_started": True,
        "deferred_targets": [{"observation_id": "remaining", "revision": 1}],
        "result_refs": [{"observation_id": "saved", "revision": 1}]})
    provider = Provider()
    result = await consolidator(memory, provider).process(memory.store.job("qa"), facts)
    assert [[f["content"] for f in p["new_facts"]] for p in provider.requests] == [["sheet-0"]]
    assert result == [{"observation_id": "saved", "revision": 1}]


async def test_legacy_unacknowledged_write_keeps_its_original_key(memory):
    fact = memory.fact("sheet-0", "sheets")
    record = {"observation_id": "legacy", "memory_type": "operation_experience", "scenario": "opening a file",
              "content": "read the file first", "rationale": "previous QA", "entities": ["sheets"],
              "fact_ids": [fact["fact_id"]], "status": "active", "status_reason": None, "superseded_by": None}
    body = {"operations": [{"operation": "create", "reason": "fixture", "expected_revision": 0, "record": record}]}
    prepared = {"body": body, "merges": [], "pending_targets": [], "base_refs": [],
                "input_hash": "prior-input", "decision_hash": "prior-decision"}
    memory.store.checkpoint("qa", progress={"observation_commit": prepared, "deferred_targets": []})
    memory.drop_ack_for = fact["fact_id"]
    with pytest.raises(httpx.ReadTimeout):
        await memory.write("observations/save", body, identity="qa:observations")

    provider = Provider()
    result = await consolidator(memory, provider).process(memory.store.job("qa"), [fact])
    assert result == [{"observation_id": "legacy", "revision": 1}]
    assert len(memory.write_keys) == 2 and len(set(memory.write_keys)) == 1
    assert not provider.requests


async def test_withdrawn_evidence_is_left_out_when_retrying_an_unsent_batch(memory):
    facts = [memory.fact("sheet-0", "sheets"), memory.fact("sheet-1", "sheets")]

    async def respond(payload):
        memory.facts["sheet-0"]["status"] = "invalidated"
        return [create_advice(payload)]

    provider = Provider(respond)
    with pytest.raises(EvidenceRejected, match="evidence_changed_before_commit"):
        await consolidator(memory, provider).process(memory.store.job("qa"), facts)
    assert not memory.write_keys
    result = await consolidator(memory, provider).process(memory.store.job("qa"), facts)
    assert len(result) == 1
    assert [f["content"] for f in provider.requests[-1]["new_facts"]] == ["sheet-1"]


async def test_closed_qa_resumes_after_second_batch_write_without_relearning(memory, tmp_path, monkeypatch):
    config = session_config(tmp_path)
    config.plugins["self_evolve"] = {"enabled": True, "state_dir": str(tmp_path / "state")}
    options = SessionOptions(memory_tenant_id=memory.scope.tenant, memory_user_id=memory.scope.user)
    context = SessionContext(config, options, HostBindings())

    def connect(config, scope, store, **kwargs):
        assert scope == memory.scope
        memory.store = store
        return memory

    monkeypatch.setattr("box_agent.plugins.self_evolve.runtime.MemSenseClient", connect)
    log = SessionLog.create(tmp_path / "sessions", session_id="learn", cwd=tmp_path)
    try:
        log.append("user/message", {"message": {"role": "user", "content": "Read the file."}})
        log.append("turn/start", {"turn": 1})
        log.append("experience/subjects", {"scope": memory.scope.__dict__, "turn": 1, "external_qa": True},
                   ignorable=True)
        log.append("tool/call", {"turn": 1, "step": 1, "name": "read_file", "callId": "read", "arguments": {}})
        log.append("tool/result", {"turn": 1, "step": 1, "result": {"success": False, "content": "File is absent"},
                                  "message": {"role": "tool", "tool_call_id": "read", "content": "File is absent"}})
        log.append("turn/end", {"turn": 1})
    finally:
        log.close()

    output_limits = []

    class LearningProvider(Provider):
        max_output_tokens = 65_536

        def for_model(self, model, *, max_output_tokens):
            client = copy(self)
            client.max_output_tokens = max_output_tokens
            return client

        async def generate(self, messages, *, call_kind):
            output_limits.append((call_kind, self.max_output_tokens))
            if call_kind == "experience_extract":
                ref = json.loads(messages[1].content)["failed_round"][0]["evidence_id"]
                facts = [{"content": f"fact-{i}", "evidence_ids": [ref], "entities": []} for i in range(9)]
                return LLMResponse(content=json.dumps({"facts": facts}), finish_reason="stop")
            return await super().generate(messages, call_kind=call_kind)

    async def respond(payload):
        if payload["new_facts"][0]["content"] == "fact-8":
            memory.drop_ack_for = next(fid for fid, row in memory.facts.items() if row["content"] == "fact-8")
        return [create_advice(payload)]

    provider = LearningProvider(respond)
    runtime = ExperienceRuntime(context)
    await runtime.start(provider)
    try:
        await runtime.process(log.path)
        job, = runtime.store.jobs()
        assert (job["state"], job["error"]) == ("pending", "ReadTimeout")
        assert len(job["progress"]["result_refs"]) == 1
    finally:
        await runtime.aclose()

    restarted = ExperienceRuntime(context)
    await restarted.start(provider)
    try:
        await restarted.recover()
        job, = restarted.store.jobs()
        assert (job["state"], job["progress"]["observations_saved"]) == ("completed", 2)
    finally:
        await restarted.aclose()
    assert output_limits == [
        ("experience_extract", 32_768),
        ("experience_consolidate", 32_768),
        ("experience_consolidate", 32_768),
    ]
    assert [len(payload["new_facts"]) for payload in provider.requests] == [8, 1]
    assert all(len(versions) == 1 for versions in memory.observations.values())
