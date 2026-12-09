"""Learning, evidence and crash recovery against real per-Skill JSON files."""

import asyncio
import json

import pytest

from box_agent.plugins.self_evolve.config import SelfEvolveConfig
from box_agent.plugins.self_evolve.consolidator import ObservationConsolidator
from box_agent.plugins.self_evolve.extractor import UtilityModel
from box_agent.plugins.self_evolve.models import EvidenceRejected, Scope
from box_agent.plugins.self_evolve.prompts import OPERATION_CONSOLIDATION_PROMPT
from box_agent.plugins.self_evolve.records import LocalRecords
from box_agent.plugins.self_evolve.store import ExperienceStore
from box_agent.plugins.self_evolve.tests.support import fact, observation
from box_agent.schema import LLMResponse


class Provider:
    model = "offline"
    max_output_tokens = 1024

    def __init__(self, respond=None):
        self.requests = []
        self.respond = respond

    def for_model(self, *args, **kwargs):
        return self

    async def generate(self, messages, *, call_kind):
        assert call_kind == "experience_consolidate"
        assert messages[0].content == OPERATION_CONSOLIDATION_PROMPT
        payload = json.loads(messages[1].content)
        self.requests.append(payload)
        rows = list(payload["related_observations"])
        if self.respond:
            rows = await self.respond(payload)
        else:
            rows.append({"observation_id": None, "memory_type": "operation_experience", "scenario": "打开文件时，",
                         "content": "建议 " + payload["new_facts"][0]["content"], "rationale": "fixture"})
        return LLMResponse(content=json.dumps({"observations": rows, "reason": "evidence"}), finish_reason="stop")


@pytest.fixture
def memory(tmp_path):
    store = ExperienceStore(tmp_path / "journal.sqlite", Scope("tenant", "user"))
    store.enqueue({"qa_id": "qa"})
    return LocalRecords(tmp_path / "records"), store


async def consolidate(memory, facts, provider, **settings):
    records, store = memory
    model = UtilityModel(provider, SelfEvolveConfig(**settings))
    return await ObservationConsolidator(records, model, store).process(store.job("qa"), facts)


def seed(memory, row, obs):
    records, store = memory
    records.commit(row["entities"][0] if row["entities"] else None, [row],
                   [{"record": obs, "expected_revision": 0, "reason": "prior QA"}], store)


async def test_skill_batches_overlap_and_later_batches_see_earlier_decisions(memory):
    ready = {name: asyncio.Event() for name in ("sheets", "slides")}

    async def respond(payload):
        name = payload["new_facts"][0]["entities"][0]
        ready[name].set()
        await asyncio.wait_for(ready["slides" if name == "sheets" else "sheets"].wait(), 3)
        old = payload["related_observations"]
        if old:
            return [{**old[0], "content": "second batch"}]
        return [{"observation_id": None, "memory_type": "operation_experience", "scenario": "文件，",
                 "content": "first batch", "rationale": "fixture"}]

    data = [fact(f"sheet-{i}") for i in range(9)] + [fact("slide", "slides")]
    provider = Provider(respond)
    saved = await consolidate(memory, data, provider)
    assert len(provider.requests) == 3 and len(saved) == 2
    assert all(set(p) == {"new_facts", "related_observations"} for p in provider.requests)
    assert all(f["evidence_ids"] == [1] for p in provider.requests for f in p["new_facts"])
    history, = memory[0].load("sheets")["observations"].values()
    assert [r["revision"] for r in history] == [1, 2]
    assert history[-1]["fact_ids"] == [f"sheet-{i}" for i in range(9)]


async def test_unowned_facts_see_only_active_unowned_observations(memory):
    row = fact("prior", None)
    seed(memory, row, observation("unassigned", [row]))
    named = fact("other")
    seed(memory, named, observation("named", [named]))
    provider = Provider()
    await consolidate(memory, [fact("fresh", None)], provider)
    assert [r["content"] for r in provider.requests[0]["related_observations"]] == ["unassigned"]
    assert memory[0].path(None).name == "unassigned.json"


async def test_budget_failure_preserves_completed_sibling_decision_for_retry(memory):
    row = fact("old")
    seed(memory, row, observation("long", [row], "x" * 4000))
    data = [fact("sheet"), fact("slide", "slides")]
    provider = Provider()
    with pytest.raises(EvidenceRejected, match="input_too_large"):
        await consolidate(memory, data, provider, max_extraction_input_chars=len(OPERATION_CONSOLIDATION_PROMPT) + 1500)
    assert [p["new_facts"][0]["content"] for p in provider.requests] == ["slide"]
    assert not memory[0].path("slides").exists()
    await consolidate(memory, data, provider)
    assert [p["new_facts"][0]["content"] for p in provider.requests] == ["slide", "sheet"]


async def test_restart_after_atomic_replace_keeps_all_revisions_without_relearning(memory, monkeypatch):
    records, store = memory
    data = [fact(f"sheet-{i}") for i in range(9)] + [fact("slide", "slides")]
    provider = Provider()
    original = records.save

    def interrupt(doc):
        original(doc)
        raise OSError("crash after rename")

    monkeypatch.setattr(records, "save", interrupt)
    with pytest.raises(OSError):
        await consolidate(memory, data, provider)
    assert len(store.job("qa")["progress"]["commits"]) == 2
    reopened = (LocalRecords(records.directory), ExperienceStore(store.path, store.scope))
    saved = await consolidate(reopened, data, provider)
    assert len(provider.requests) == 3 and len(saved) == 3
    assert all(len(h) == 1 for doc in reopened[0].documents() for h in doc["observations"].values())


async def test_two_body_versions_share_one_json_and_consolidate_independently(memory):
    rows = [fact("v1"), fact("v2", version="2" * 64)]
    provider = Provider()
    await consolidate(memory, rows, provider)
    assert len(list(memory[0].documents())) == 1
    assert all(p["related_observations"] == [] for p in provider.requests)
    assert len(memory[0].load("sheets")["observations"]) == 2


async def test_withdrawn_evidence_is_left_out_of_a_retried_batch(memory):
    records, store = memory
    old = fact("old")
    seed(memory, old, observation("previous", [old]))
    store.add_barriers([("evidence", old["fact_id"])])
    provider = Provider()
    await consolidate(memory, [old, fact("new")], provider)
    assert [f["content"] for f in provider.requests[0]["new_facts"]] == ["new"]
    assert provider.requests[0]["related_observations"] == []
    assert records.load("sheets")["facts"]["old"]["status"] == "active"
