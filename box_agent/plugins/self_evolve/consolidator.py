"""Prepare per-version batches and publish each Skill file atomically after model work."""

import asyncio

from box_agent.correction import classify_forbidden_content

from .attribution import SkillVersion, fact_owner
from box_agent.session_log import run_session_io

from .records import apply_operations, eligible_observations
from .models import (
    EXTRACTOR_VERSION, PROMPT_VERSION, ConsolidationInput, EvidenceRejected, digest,
    fact_evidence_steps, valid_text,
)
from .prompts import OPERATION_CONSOLIDATION_PROMPT

FACTS_PER_BATCH = 8
MAX_CONCURRENT_SKILLS = 4


def pick_record(row):
    return {k: row[k] for k in ('observation_id', 'memory_type', 'scenario', 'content', 'rationale',
                               'entities', 'fact_ids', 'status', 'superseded_by', 'status_reason')}


OBSERVATION_FIELDS = ('memory_type', 'scenario', 'content', 'rationale')


def model_view(data: ConsolidationInput) -> tuple[ConsolidationInput, dict[str, dict], dict[str, dict]]:
    previous = {f'O{i}': row for i, row in enumerate(data['related_observations'], 1)}
    facts_by_ref = {f'F{i}': fact for i, fact in enumerate(data['new_facts'], 1)}
    payload: ConsolidationInput = {
        'new_facts': [{'fact_ref': ref, 'source_qa_id': fact['source_qa_id'], 'content': fact['content'],
                       'entities': fact['entities'], 'evidence_ids': fact_evidence_steps(fact)}
                      for ref, fact in facts_by_ref.items()],
        'related_observations': [
            {'observation_id': alias, **{key: row[key] for key in OBSERVATION_FIELDS}}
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
            old_ids = old['fact_ids'] if old else []
            referenced_ids = [facts_by_ref[ref]['fact_id'] for ref in refs]
            sources = list(dict.fromkeys([*old_ids, *inherited.get(alias, ()), *referenced_ids]))
            if old is not None:
                retained.add(alias)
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

    async def process(self, job: dict, facts: list[dict]) -> list[dict]:
        progress = job["progress"]
        if "commits" not in progress:
            groups = {}
            for fact in facts:
                groups.setdefault(fact_owner(fact), []).append(fact)
            slots = asyncio.Semaphore(MAX_CONCURRENT_SKILLS)
            checkpoint = asyncio.Lock()
            barriers = await run_session_io(self.store.barriers)
            cached = progress.setdefault("batches", {})

            async def prepare(owner, group):
                name = owner.name if owner else None
                changes = []
                async with slots:
                    doc = await run_session_io(self.records.load, name)
                    for start in range(0, len(group), FACTS_PER_BATCH):
                        batch = group[start:start + FACTS_PER_BATCH]
                        usable = []
                        for fact in batch:
                            fid = fact["fact_id"]
                            saved = doc["facts"].setdefault(fid, {**fact, "status": "active"})
                            if (saved["status"] == "active" and ("fact", fid) not in barriers
                                    and ("evidence", fid) not in barriers
                                    and ("qa", fact["source_qa_id"]) not in barriers
                                    and fact["extractor_version"] == EXTRACTOR_VERSION):
                                usable.append(fact)
                        if not usable or (owner and not owner.revision):
                            continue
                        related = eligible_observations(doc, owner, barriers)
                        payload, previous, facts_by_ref = model_view({
                            "new_facts": usable, "related_observations": related,
                        })
                        batch_id = digest(owner, [f["fact_id"] for f in batch])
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
                                await run_session_io(self.store.checkpoint, job["qa_id"], progress=progress)
                        apply_operations(doc, entry["operations"])
                        changes.extend(entry["operations"])
                return {"skill": name, "fact_ids": [f["fact_id"] for f in group], "operations": changes}

            outcomes = await asyncio.gather(*(prepare(owner, group) for owner, group in groups.items()),
                                            return_exceptions=True)
            for outcome in outcomes:
                if isinstance(outcome, BaseException):
                    raise outcome
            # Freeze all decisions before publishing any Skill, including when the
            # same Skill has several body versions in this QA.
            commits = {}
            for result in outcomes:
                entry = commits.setdefault(result["skill"], {"skill": result["skill"], "fact_ids": [], "operations": []})
                entry["fact_ids"].extend(result["fact_ids"])
                entry["operations"].extend(result["operations"])
            progress["commits"] = list(commits.values())
            progress.pop("batches")
            await run_session_io(self.store.checkpoint, job["qa_id"], progress=progress, state="committing")

        by_id = {fact["fact_id"]: fact for fact in facts}
        results = {}
        for entry in progress["commits"]:
            await run_session_io(self.records.commit, entry["skill"], [by_id[fid] for fid in entry["fact_ids"]],
                                 entry["operations"], self.store)
            for op in entry["operations"]:
                oid = op["record"]["observation_id"]
                results[oid] = {"observation_id": oid, "revision": op["expected_revision"] + 1}
        return list(results.values())
