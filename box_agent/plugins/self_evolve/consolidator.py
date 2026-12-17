"""Prepare per-version batches and publish each Skill file atomically after model work."""

import asyncio

from box_agent.correction import classify_forbidden_content
from box_agent.session_log import run_session_io

from .attribution import fact_owner
from .models import (
    EXTRACTOR_VERSION, PROMPT_VERSION, ConsolidationInput, EvidenceRejected, digest,
    fact_evidence_steps, valid_text,
)
from .prompts import OPERATION_CONSOLIDATION_PROMPT
from .records import MAX_ITEM_CHARS, apply_operations, compact_observations, current_fact, ranked_observations

FACTS_PER_BATCH = 8
MAX_CONCURRENT_SKILLS = 4


def pick_record(row):
    return {k: row[k] for k in ('observation_id', 'memory_type', 'scenario', 'content', 'rationale',
                               'entities', 'fact_ids', 'status', 'superseded_by', 'status_reason')}


OBSERVATION_FIELDS = ('memory_type', 'scenario', 'content', 'rationale')
LOCAL_RATIONALE = "完整依据保存在本地。"


def model_view(data: ConsolidationInput) -> tuple[ConsolidationInput, dict[str, dict], dict[str, dict]]:
    previous = {f'O{i}': row for i, row in enumerate(data['related_observations'], 1)}
    facts_by_ref = {f'F{i}': fact for i, fact in enumerate(data['new_facts'], 1)}
    payload: ConsolidationInput = {
        'new_facts': [{'fact_ref': ref, 'source_qa_id': fact['source_qa_id'], 'content': fact['content'],
                       'entities': fact['entities'], 'evidence_ids': fact_evidence_steps(fact)}
                      for ref, fact in facts_by_ref.items()],
        'related_observations': [
            {'observation_id': alias, 'memory_type': row['memory_type'], 'scenario': row['scenario'],
             'content': row['content'],
             'rationale': row['rationale'] if len(row['rationale']) <= MAX_ITEM_CHARS else LOCAL_RATIONALE}
            for alias, row in previous.items()
        ],
    }
    return payload, previous, facts_by_ref


class ObservationConsolidator:
    def __init__(self, records, model, store):
        self.records, self.model, self.store = records, model, store

    @staticmethod
    def operations(
        batch_id: str, proposal: dict, previous: dict[str, dict], facts_by_ref: dict[str, dict],
    ) -> list[dict]:
        if not isinstance(proposal, dict) or proposal.keys() - {'retired'} != {'observations', 'reason'}:
            raise EvidenceRejected('invalid_observation_response')
        rows, reason = proposal['observations'], proposal['reason']
        if not isinstance(rows, list) or not valid_text(reason, None):
            raise EvidenceRejected('invalid_observation_response')
        if classify_forbidden_content(reason) == 'secret':
            raise EvidenceRejected('unsafe_observation_content')

        # An omitted old row could have been dropped or merged. Never infer the
        # relationship from text or attach its evidence to unrelated survivors.
        retired = proposal.get('retired', {})
        if not isinstance(retired, dict) or not retired.keys() <= previous.keys():
            raise EvidenceRejected('invalid_observation_retirement')
        inherited = {}
        for source, target in retired.items():
            if target is None:
                continue
            if not isinstance(target, str) or target not in previous or target in retired:
                raise EvidenceRejected('invalid_observation_retirement')
            inherited.setdefault(target, []).extend(previous[source]['fact_ids'])

        operations, retained = [], set()
        for index, row in enumerate(rows):
            if not isinstance(row, dict) or set(row) != {'observation_id', 'fact_refs', *OBSERVATION_FIELDS}:
                raise EvidenceRejected('invalid_observation_schema')
            alias = row['observation_id']
            if alias is not None and (not isinstance(alias, str) or alias not in previous or alias in retained):
                raise EvidenceRejected('invalid_observation_targets')
            row = row.copy()
            refs = row.pop('fact_refs')
            if (not isinstance(refs, list) or (alias is None and not refs)
                    or any(not isinstance(ref, str) or ref not in facts_by_ref for ref in refs)):
                raise EvidenceRejected('invalid_observation_fact_refs')
            if row['memory_type'] != 'operation_experience':
                raise EvidenceRejected('invalid_observation_memory_type')
            for field in ('scenario', 'content', 'rationale'):
                if not valid_text(row[field], None) or classify_forbidden_content(row[field]) == 'secret':
                    raise EvidenceRejected('invalid_observation_' + field)

            old = previous.get(alias)
            text = row['scenario'] + row['content']
            if len(text) > MAX_ITEM_CHARS or len(text.splitlines()) != 1:
                raise EvidenceRejected('invalid_observation_content')
            old_ids = old['fact_ids'] if old else []
            referenced_ids = [facts_by_ref[ref]['fact_id'] for ref in refs]
            sources = list(dict.fromkeys([*old_ids, *inherited.get(alias, ()), *referenced_ids]))
            if old is not None:
                retained.add(alias)
                if row['rationale'] == LOCAL_RATIONALE:
                    row['rationale'] = old['rationale']
                if sources == old_ids and all(row[k] == old[k] for k in OBSERVATION_FIELDS):
                    continue
            oid = old['observation_id'] if old else 'O-' + digest(batch_id, index, row)
            entities = old['entities'] if old else facts_by_ref[refs[0]]['entities']
            record = {**row, 'observation_id': oid, 'fact_ids': sources, 'entities': entities,
                      'status': 'active', 'status_reason': None, 'superseded_by': None}
            operations.append({'operation': 'update' if old else 'create', 'reason': reason,
                               'expected_revision': old['revision'] if old else 0, 'record': record})

        if previous.keys() - retained != retired.keys():
            raise EvidenceRejected('invalid_observation_retirement')
        for alias, target in retired.items():
            old = previous[alias]
            record = {**pick_record(old), 'status': 'disabled', 'status_reason': reason,
                      'superseded_by': previous[target]['observation_id'] if target is not None else None}
            operations.append({'operation': 'update', 'reason': reason,
                               'expected_revision': old['revision'], 'record': record})
        return operations

    async def _prepare(self, job, name, facts, checkpoint):
        doc = await run_session_io(self.records.load, name)
        compact_observations(doc)
        groups = {}
        for fact in facts:
            if current_fact(doc, fact):
                groups.setdefault(fact_owner(fact), []).append(fact)
        invalidated = await run_session_io(self.store.invalidated_fact_ids)
        cached = job["progress"]["batches"]
        changes, batches = [], []
        for owner, group in groups.items():
            for start in range(0, len(group), FACTS_PER_BATCH):
                batch = group[start:start + FACTS_PER_BATCH]
                usable = []
                for fact in batch:
                    fid = fact["fact_id"]
                    saved = doc["facts"].setdefault(fid, {**fact, "status": "active"})
                    if (saved["status"] == "active" and fid not in invalidated
                            and fact["extractor_version"] == EXTRACTOR_VERSION):
                        usable.append(fact)
                if not usable or (owner and not owner.revision):
                    continue
                related = ranked_observations(doc, owner, invalidated)
                payload, previous, facts_by_ref = model_view({
                    "new_facts": usable, "related_observations": related,
                })
                batch_id = digest(owner, [f["fact_id"] for f in batch])
                batches.append(batch_id)
                signature = digest(PROMPT_VERSION, payload, [f["fact_id"] for f in usable],
                                   [(r["observation_id"], r["revision"]) for r in related])
                entry = cached.get(batch_id)
                if entry is None or entry["input"] != signature:
                    proposal = await self.model.ask(OPERATION_CONSOLIDATION_PROMPT, payload,
                                                    call_kind="experience_consolidate")
                    ops = self.operations(batch_id, proposal, previous, facts_by_ref)
                    entry = {"input": signature, "operations": ops}
                    async with checkpoint:
                        cached[batch_id] = entry
                        await run_session_io(self.store.checkpoint, job["qa_id"], progress=job["progress"])
                apply_operations(doc, entry["operations"])
                changes.extend(entry["operations"])
        return {"skill": name, "fact_ids": [f["fact_id"] for f in facts], "operations": changes}, batches

    async def process(self, job, facts, *, windows=(), extract=None, publish=None) -> list[dict]:
        """Run each Skill through extraction, consolidation and publication independently."""
        progress = job["progress"]
        prepared = {entry["skill"]: entry for entry in progress.get("commits", [])}
        groups = {name: [] for name in prepared}
        rows = {}
        for fact in facts:
            owner = fact_owner(fact)
            name = owner.name if owner else None
            rows.setdefault(name, []).append(fact)
            if job["state"] != "committing":
                groups.setdefault(name, [])
        if job["state"] != "committing":
            for window in windows:
                owner = window.turn.step_skills[window.failed_step]
                groups.setdefault(owner.name if owner else None, []).append(window)
        cached = progress.setdefault("batches", {})
        checkpoint = asyncio.Lock()
        slots = asyncio.Semaphore(MAX_CONCURRENT_SKILLS)

        async def learn(name, pending):
            entry = prepared.get(name)
            if entry and "result_refs" in entry:
                return entry["result_refs"]
            async with slots:
                group = rows.get(name, [])
                if entry is None:
                    if pending:
                        group.extend(await extract(job, pending, checkpoint))
                    entry, batches = await self._prepare(job, name, group, checkpoint)
                    async with checkpoint:
                        for key in batches:
                            cached.pop(key, None)
                        commits = progress.setdefault("commits", [])
                        commits.append(entry)
                        # Only fully prepared jobs may resume on another model route.
                        state = "committing" if len(commits) == len(groups) else "extracting"
                        await run_session_io(self.store.checkpoint, job["qa_id"], progress=progress, state=state)
                        job["state"] = state
                by_id = {f["fact_id"]: f for f in group}
                applied = await run_session_io(
                    self.records.commit, name, [by_id[fid] for fid in entry["fact_ids"]],
                    entry["operations"], self.store, qa_id=job["qa_id"],
                )
                if publish and name and applied:
                    await publish({name})
                results = {op["record"]["observation_id"]: op["expected_revision"] + 1 for op in applied}
                refs = [{"observation_id": oid, "revision": revision} for oid, revision in results.items()]
                async with checkpoint:
                    entry["result_refs"] = refs
                    del entry["operations"]
                    await run_session_io(self.store.checkpoint, job["qa_id"], progress=progress)
                return refs

        outcomes = await asyncio.gather(*(learn(name, pending) for name, pending in groups.items()),
                                        return_exceptions=True)
        for outcome in outcomes:
            if isinstance(outcome, BaseException):
                raise outcome
        return [ref for outcome in outcomes for ref in outcome]
