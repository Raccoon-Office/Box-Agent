"""Learning, evidence and crash recovery against real per-Skill JSON files."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from box_agent.plugins.self_evolve.attribution import fact_owner
from box_agent.plugins.self_evolve.config import SelfEvolveConfig
from box_agent.plugins.self_evolve.consolidator import ObservationConsolidator
from box_agent.plugins.self_evolve.extractor import UtilityModel
from box_agent.plugins.self_evolve.lifecycle import MemoryLifecycle
from box_agent.plugins.self_evolve.models import EvidenceRejected, LearningSource, Scope
from box_agent.plugins.self_evolve.prompts import OPERATION_CONSOLIDATION_PROMPT
from box_agent.plugins.self_evolve.records import LocalRecords, ranked_observations
from box_agent.plugins.self_evolve.store import ExperienceStore
from tests.self_evolve_test_support import fact, observation
from box_agent.schema import LLMResponse


def new_row(content, refs):
    return {"observation_id": None, "memory_type": "operation_experience", "scenario": "打开文件时，",
            "content": content, "rationale": "fixture", "fact_refs": refs}


class Provider:
    model = "offline"
    max_output_tokens = 1024

    def __init__(self, respond=None, *, retired=None):
        self.retired = retired or {}
        self.requests = []
        self.respond = respond

    def for_model(self, *args, **kwargs):
        return self

    async def generate(self, messages, *, call_kind):
        assert call_kind == "experience_consolidate"
        assert messages[0].content == OPERATION_CONSOLIDATION_PROMPT
        payload = json.loads(messages[1].content)
        self.requests.append(payload)
        if self.respond:
            rows = await self.respond(payload)
        else:
            rows = [{**row, "fact_refs": []} for row in payload["related_observations"]]
            rows.append(new_row("建议 " + payload["new_facts"][0]["content"], ["F1"]))
        response = {"observations": rows, "retired": self.retired, "reason": "evidence"}
        return LLMResponse(content=json.dumps(response), finish_reason="stop")


@pytest.fixture
def memory(tmp_path):
    store = ExperienceStore(tmp_path / "journal.sqlite", Scope("tenant", "user"))
    store.enqueue({"qa_id": "qa"})
    return LocalRecords(tmp_path / "records"), store


async def consolidate(memory, facts, provider, *, qa_id="qa", **settings):
    records, store = memory
    model = UtilityModel(provider, SelfEvolveConfig(**settings))
    return await ObservationConsolidator(records, model, store).process(
        store.job(qa_id), facts, source=LearningSource("session", qa_id),
    )


def seed(memory, row, obs):
    records, store = memory
    records.commit(row["entities"][0] if row["entities"] else None, [row],
                   [{"record": obs, "expected_revision": 0, "reason": "prior QA"}], store)


@pytest.mark.parametrize("case", ["retired", "unassigned", "unchanged"])
async def test_only_active_skill_changes_notify_learning(memory, case):
    records, store = memory
    old = fact("old")
    seed(memory, old, observation("prior", [old]))

    async def respond(payload):
        if case == "retired":
            return []
        if case == "unchanged":
            return [{**payload["related_observations"][0], "fact_refs": []}]
        return [new_row("suggestion", ["F1"])]

    provider = Provider(respond, retired={"O1": None} if case == "retired" else None)
    model = UtilityModel(provider, SelfEvolveConfig())
    events = []
    fresh = fact("fresh", None if case == "unassigned" else "sheets")
    refs = await ObservationConsolidator(records, model, store).process(
        store.job("qa"), [fresh], source=LearningSource("session", "qa"), on_learned=lambda: events.append(1),
    )
    assert bool(refs) == (case != "unchanged")
    assert not events


async def test_skill_batches_overlap_and_later_batches_see_earlier_decisions(memory):
    ready = {name: asyncio.Event() for name in ("sheets", "slides")}

    async def respond(payload):
        name = payload["new_facts"][0]["entities"][0]
        ready[name].set()
        await asyncio.wait_for(ready["slides" if name == "sheets" else "sheets"].wait(), 3)
        old = payload["related_observations"]
        refs = [f["fact_ref"] for f in payload["new_facts"]]
        assert refs == [f"F{i}" for i in range(1, len(refs) + 1)]
        if old:
            return [{**old[0], "content": "second batch", "fact_refs": refs}]
        return [new_row("first batch", refs)]

    data = [fact(f"sheet-{i}") for i in range(9)] + [fact("slide", "slides")]
    provider = Provider(respond)
    saved = await consolidate(memory, data, provider)
    assert len(provider.requests) == 3 and len(saved) == 2
    assert all(set(p) == {"new_facts", "related_observations"} for p in provider.requests)
    assert all(f["evidence_ids"] == [1] for p in provider.requests for f in p["new_facts"])
    history, = memory[0].load("sheets")["observations"].values()
    assert [r["revision"] for r in history] == [1, 2]
    assert history[-1]["fact_ids"] == [f"sheet-{i}" for i in range(9)]


async def test_repeated_errors_add_only_matching_evidence_and_withdrawal_is_isolated(memory):
    records, store = memory

    async def respond(payload):
        old = payload["related_observations"]
        if not old:
            return [new_row("dates", ["F1", "F3"]), new_row("names", ["F2"])]
        return [{**row, "fact_refs": ["F1", "F2"] if row["content"] == "dates" else []} for row in old]

    provider = Provider(respond)
    await consolidate(memory, [fact("date1"), fact("name", step=2), fact("date2", step=3)], provider)
    store.enqueue({"qa_id": "next"})
    await consolidate(memory, [fact("date3", qa="next"), fact("date4", qa="next", step=3)],
                      provider, qa_id="next")
    assert [[f["fact_ref"] for f in p["new_facts"]] for p in provider.requests] == [["F1", "F2", "F3"], ["F1", "F2"]]
    doc = records.load("sheets")
    histories = {h[0]["content"]: h for h in doc["observations"].values()}
    first, second = histories["dates"]
    names, = histories["names"]
    assert first["fact_ids"] == ["date1", "date2"]
    assert second == {**first, "revision": 2, "fact_ids": ["date1", "date2", "date3", "date4"]}
    assert names["fact_ids"] == ["name"]
    assert "fact_ref" not in json.dumps([doc, store.jobs()])

    lifecycle = MemoryLifecycle(SimpleNamespace(records=records, store=store, sync_skills=AsyncMock()))
    result = await lifecycle.invalidate(["name"], "withdrawn", identity="review")
    assert result["affected"] == [names["observation_id"]]
    saved = records.load("sheets")["observations"]
    assert saved[first["observation_id"]] == [first, second]
    assert saved[names["observation_id"]][-1]["status"] == "pending_review"


async def test_ranking_counts_distinct_qa_steps_when_observations_share_a_fact(memory):
    same = fact("same")
    other = fact("other", qa="prior")
    seed(memory, same, observation("a", [same]))
    seed(memory, other, observation("b", [other]))

    async def respond(payload):
        a, b = payload["related_observations"]
        return [{**a, "fact_refs": ["F1", "F2"]}, {**b, "fact_refs": ["F2"]}]

    await consolidate(memory, [fact("one"), fact("shared"), fact("unused", step=2)], Provider(respond))
    doc = memory[0].load("sheets")
    # Two QAs at step 1 rank ahead of three Facts from a single QA step.
    ranked = ranked_observations(doc, fact_owner(same), set())
    assert [row["fact_ids"] for row in ranked] == [["other", "shared"], ["same", "one", "shared"]]


@pytest.mark.parametrize(("content", "refs", "expected"), [
    ("before", ["F1"], ["old"]),
    ("after", [], ["old"]),
    ("after", ["F2", "F2"], ["old", "fresh"]),
])
async def test_edits_keep_prior_evidence_and_replayed_facts_do_not_create_revisions(memory, content, refs, expected):
    old = fact("old")
    seed(memory, old, observation("keep", [old], "before"))
    seed(memory, old, observation("omit", [old]))

    async def respond(payload):
        keep, _ = payload["related_observations"]
        return [{**keep, "content": content, "fact_refs": refs}]

    await consolidate(memory, [old, fact("fresh", step=2)], Provider(respond, retired={"O2": None}))
    histories = memory[0].load("sheets")["observations"]
    assert len(histories["keep"]) == (1 if content == "before" else 2)
    assert histories["keep"][-1]["content"] == content
    assert histories["keep"][-1]["fact_ids"] == expected
    assert histories["omit"][-1]["status"] == "disabled"


@pytest.mark.parametrize("fields", [
    {}, {"fact_refs": None}, {"fact_refs": "F1"}, {"fact_refs": ["F1", {}]},
    {"fact_refs": []}, {"fact_refs": ["F1", "F2"]}, {"fact_refs": ["real-id"]},
])
async def test_invalid_fact_references_reject_the_whole_batch_before_publication(memory, fields):
    async def respond(payload):
        invalid = new_row("invalid", [])
        del invalid["fact_refs"]
        return [new_row("valid", ["F1"]), {**invalid, **fields}]

    with pytest.raises(EvidenceRejected, match="invalid_observation"):
        await consolidate(memory, [fact("real-id")], Provider(respond))
    assert not memory[0].path("sheets").exists()
    assert "commits" not in memory[1].job("qa")["progress"]


async def test_unowned_facts_see_only_active_unowned_observations(memory):
    row = fact("prior", None)
    seed(memory, row, observation("unassigned", [row]))
    named = fact("other")
    seed(memory, named, observation("named", [named]))
    provider = Provider()
    await consolidate(memory, [fact("fresh", None)], provider)
    assert [r["content"] for r in provider.requests[0]["related_observations"]] == ["unassigned"]
    assert memory[0].path(None).name == "unassigned.json"


async def test_budget_failure_saves_other_skill_immediately_without_retry(memory):
    async def respond(payload):
        return [new_row("short advice", ["F1"])]

    data = [fact("sheet"), fact("slide", "slides")]
    data[0]["content"] *= 800
    provider = Provider(respond)
    with pytest.raises(EvidenceRejected, match="input_too_large"):
        await consolidate(memory, data, provider, max_extraction_input_chars=len(OPERATION_CONSOLIDATION_PROMPT) + 1500)
    assert [p["new_facts"][0]["content"] for p in provider.requests] == ["slide"]
    before = memory[0].path("slides").read_bytes()
    assert len(json.loads(before)["observations"]) == 1
    assert not memory[0].path("sheets").exists()
    assert not memory[1].job("qa")["progress"].get("batches")


async def test_long_historical_rationale_stays_local_without_blocking_new_advice(memory):
    old = fact("prior")
    long_reason = "旧报错详情" * 3000
    seed(memory, old, {**observation("old", [old]), "rationale": long_reason})
    provider = Provider()
    await consolidate(memory, [fact("new")], provider,
                      max_extraction_input_chars=len(OPERATION_CONSOLIDATION_PROMPT) + 1500)
    assert len(provider.requests[0]["related_observations"][0]["rationale"]) <= 100
    saved = memory[0].load("sheets")["observations"]
    assert len(saved) == 2 and len(saved["old"]) == 1
    assert saved["old"][0]["rationale"] == long_reason


async def test_oversize_rewrite_preserves_the_last_published_advice(memory):
    old = fact("prior")
    seed(memory, old, observation("old", [old]))
    before = memory[0].path("sheets").read_bytes()

    async def rewrite(payload):
        row, = payload["related_observations"]
        return [{**row, "content": "a" * 101, "fact_refs": ["F1"]}]

    with pytest.raises(EvidenceRejected, match="invalid_observation_content"):
        await consolidate(memory, [fact("new")], Provider(rewrite))
    assert memory[0].path("sheets").read_bytes() == before


async def test_old_excess_is_trimmed_before_learning_and_after_each_batch(memory):
    records, store = memory
    doc = records.load("sheets")
    for i in range(30):
        key = f"old-{i:02d}"
        row = fact(key, qa=key)
        doc["facts"][key] = {**row, "status": "active"}
        doc["observations"][key] = [{**observation(key, [row]), "revision": 1}]
    path = records.path("sheets")
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(doc))
    provider = Provider()
    saved = await consolidate(memory, [fact(f"new-{i}") for i in range(17)], provider)
    assert [len(p["related_observations"]) for p in provider.requests] == [10, 10, 10]
    persisted = json.loads(path.read_bytes())
    assert sum(map(len, persisted["observations"].values())) == 10
    assert "old-29" not in path.read_text()
    assert all(r["observation_id"] in persisted["observations"] for r in saved)
    assert all(set(h[-1]["fact_ids"]) <= persisted["facts"].keys() for h in persisted["observations"].values())


async def test_repeated_updates_never_leave_more_than_ten_advice_texts(memory):
    records, store = memory
    row = fact("first")
    seed(memory, row, observation("one", [row]))

    async def update(payload):
        old, = payload["related_observations"]
        return [{**old, "content": payload["new_facts"][0]["content"], "fact_refs": ["F1"]}]

    for i in range(13):
        key = f"qa-{i}"
        store.enqueue({"qa_id": key})
        await consolidate(memory, [fact(key, qa=key)], Provider(update), qa_id=key)
        history = json.loads(records.path("sheets").read_bytes())["observations"]["one"]
        assert len(history) <= 10 and history[-1]["content"] == key
        assert history[-1]["revision"] == i + 2 and len(history[-1]["fact_ids"]) == i + 2


async def test_interrupted_save_does_not_retry_or_block_the_other_skill(memory, monkeypatch):
    records, store = memory
    data = [fact(f"sheet-{i}") for i in range(9)] + [fact("slide", "slides")]
    provider = Provider()
    original = records.save
    writes = []

    def interrupt(doc):
        writes.append(doc["skill"])
        if doc["skill"] == "sheets":
            raise OSError("disk full")
        return original(doc)

    monkeypatch.setattr(records, "save", interrupt)
    with pytest.raises(OSError):
        await consolidate(memory, data, provider)
    assert sorted(writes) == ["sheets", "slides"] and len(provider.requests) == 3
    assert not records.path("sheets").exists()
    assert len(records.load("slides")["observations"]) == 1
    assert not store.job("qa")["progress"].get("commits")


async def test_mixed_batch_only_learns_the_current_skill_version(memory):
    rows = [fact("v1"), fact("v2", version="2" * 64)]
    records, _ = memory
    with records.locked(records.path("sheets")):
        records.select_version(records.load("sheets"), "2" * 64, set())
    provider = Provider()
    await consolidate(memory, rows, provider)
    payload, = provider.requests
    assert [f["content"] for f in payload["new_facts"]] == ["v2"]
    doc, = records.documents()
    assert set(doc["facts"]) == {"v2"} and len(doc["observations"]) == 1


async def test_pending_correction_is_left_out_of_a_retried_batch(memory, monkeypatch):
    records, store = memory
    old = fact("old")
    seed(memory, old, observation("previous", [old]))
    lifecycle = MemoryLifecycle(SimpleNamespace(records=records, store=store, sync_skills=AsyncMock()))
    with monkeypatch.context() as patch:
        def interrupt(doc):
            raise OSError("interrupted correction")

        patch.setattr(records, "save", interrupt)
        with pytest.raises(OSError, match="interrupted correction"):
            await lifecycle.invalidate(["old"], "wrong evidence", identity="correction")
    provider = Provider()
    saved, = await consolidate(memory, [old, fact("new")], provider)
    assert [f["content"] for f in provider.requests[0]["new_facts"]] == ["new"]
    assert provider.requests[0]["new_facts"][0]["fact_ref"] == "F1"
    assert provider.requests[0]["related_observations"] == []
    doc = records.load("sheets")
    assert doc["facts"]["old"]["status"] == "active"
    history = doc["observations"][saved["observation_id"]]
    assert history[-1]["fact_ids"] == ["new"]
    await lifecycle.recover()
    doc = records.load("sheets")
    assert doc["facts"]["old"]["status"] == "invalidated"
    assert doc["observations"]["previous"][-1]["status"] == "pending_review"
    assert doc["observations"][saved["observation_id"]] == history


@pytest.mark.parametrize("target", ["source-a", "source-b"])
async def test_merge_retains_history_when_either_source_is_corrected(memory, target):
    records, store = memory
    for oid in ("a", "b", "untouched"):
        prior = fact("source-" + oid, qa="earlier")
        seed(memory, prior, observation(oid, [prior]))

    async def merge(payload):
        a, _, other = payload["related_observations"]
        return [{**a, "content": "combined advice", "fact_refs": ["F1"]}, {**other, "fact_refs": []}]

    await consolidate(memory, [fact("fresh")], Provider(merge, retired={"O2": "O1"}))
    histories = records.load("sheets")["observations"]
    assert histories["a"][-1]["fact_ids"] == ["source-a", "source-b", "fresh"]
    assert histories["b"][-1]["superseded_by"] == "a"
    assert histories["b"][-1]["status"] == "disabled"
    lifecycle = MemoryLifecycle(SimpleNamespace(records=records, store=store, sync_skills=AsyncMock()))
    result = await lifecycle.invalidate([target], "source corrected", identity="review")
    assert result["status"] == "completed"
    doc = records.load("sheets")
    assert doc["facts"][target]["status"] == "invalidated"
    assert doc["observations"]["a"][:-1] == histories["a"]
    assert doc["observations"]["a"][-1]["status"] == "pending_review"
    assert doc["observations"]["b"] == histories["b"]
    assert doc["observations"]["untouched"] == histories["untouched"]
    ranked = ranked_observations(doc, fact_owner(fact("fresh")), store.invalidated_fact_ids())
    assert [r["content"] for r in ranked] == ["untouched"]


@pytest.mark.parametrize("retired", [{}, {"O2": "O2"}, {"O2": "O3"}, {"O3": "O1"},
                                    {"O1": None, "O2": "O1"}, {"O2": []}])
async def test_missing_or_ambiguous_merge_sources_leave_published_experience_intact(memory, retired):
    for oid in ("a", "b"):
        source = fact(oid)
        seed(memory, source, observation(oid, [source]))
    before = memory[0].load("sheets")

    async def merge(payload):
        return [{**payload["related_observations"][0], "content": "combined", "fact_refs": []}]

    with pytest.raises(EvidenceRejected, match="invalid_observation"):
        await consolidate(memory, [fact("new")], Provider(merge, retired=retired))
    assert memory[0].load("sheets") == before
