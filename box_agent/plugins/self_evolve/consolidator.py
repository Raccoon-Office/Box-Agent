"""Consolidate a closed QA in ordered Skill batches with atomic MemSense writes."""

import asyncio

from box_agent.correction import classify_forbidden_content

from .attribution import SkillVersion, fact_owner
from .client import MemSenseError
from .models import (
    EXTRACTOR_VERSION, ConsolidationInput, EvidenceRejected, check_refs, digest,
    entity_key, fact_evidence_steps, valid_text,
)
from .prompts import OPERATION_CONSOLIDATION_PROMPT

FACTS_PER_BATCH = 8
MAX_CONCURRENT_SKILLS = 4


def pick_record(row):
    return {k: row[k] for k in ('observation_id', 'memory_type', 'scenario', 'content', 'rationale',
                               'entities', 'fact_ids', 'status', 'superseded_by', 'status_reason')}


OBSERVATION_FIELDS = ('memory_type', 'scenario', 'content', 'rationale')


def model_view(data: ConsolidationInput) -> tuple[ConsolidationInput, dict[str, dict]]:
    previous = {f'O{i}': row for i, row in enumerate(data['related_observations'], 1)}
    payload: ConsolidationInput = {
        'new_facts': [{'source_qa_id': fact['source_qa_id'], 'content': fact['content'],
                       'entities': fact['entities'], 'evidence_ids': fact_evidence_steps(fact)}
                      for fact in data['new_facts']],
        'related_observations': [
            {'observation_id': alias, **{key: row[key] for key in OBSERVATION_FIELDS}}
            for alias, row in previous.items()
        ],
    }
    return payload, previous


class ObservationConsolidator:
    def __init__(self, remote, model, store, config, emit):
        self.remote, self.model, self.store, self.config, self.emit = remote, model, store, config, emit

    def valid_fact(self, fact: dict) -> bool:
        return self.store.fact_usable(fact)

    async def active_targets(self, ids: list[str]) -> list[dict]:
        found, seen = {}, set()
        pending = list(dict.fromkeys(ids))
        while pending:
            if set(pending) & seen:
                raise EvidenceRejected('superseded_observation_cycle')
            seen.update(pending)
            next_ids = set()
            for row in await self.remote.get('observations', pending):
                if self.store.blocked('observation', row['observation_id']):
                    continue
                if row['status'] == 'active' and row['memory_type'] == 'operation_experience':
                    found[row['observation_id']] = row
                elif row['status'] == 'superseded':
                    next_ids.add(row['superseded_by'])
            pending = sorted(next_ids - found.keys())
        return list(found.values())

    async def inputs(
        self, owner: SkillVersion | None, new_facts: list[dict], previous_ids: set[str],
    ) -> ConsolidationInput:
        filters: dict[str, str | list[str]] = {'status': 'active', 'memory_type': 'operation_experience'}
        if owner is not None:
            filters['entities'] = [entity_key(owner.name)]
        listed = await self.remote.directory('observations', filters)
        ids = previous_ids | {row['observation_id'] for row in listed if fact_owner(row) == owner}
        current = await self.active_targets(sorted(ids))
        related = [row for row in current if fact_owner(row) == owner]
        evidence_ids = sorted({fid for row in related for fid in row['fact_ids']})
        evidence = await self.remote.get('facts', evidence_ids)
        support = {f['fact_id'] for f in evidence if f['extractor_version'] == EXTRACTOR_VERSION
                   and fact_owner(f) == owner and self.valid_fact(f)}
        eligible = sorted((row for row in related if row['fact_ids'] and support.issuperset(row['fact_ids'])),
                          key=lambda row: row['observation_id'])
        return {'new_facts': new_facts, 'related_observations': eligible}

    @staticmethod
    def operations(batch_id, proposal, previous, new_facts):
        if not isinstance(proposal, dict) or set(proposal) != {'observations', 'reason'}:
            raise EvidenceRejected('invalid_observation_response')
        rows, reason = proposal['observations'], proposal['reason']
        if not isinstance(rows, list) or not valid_text(reason, None):
            raise EvidenceRejected('invalid_observation_response')
        if classify_forbidden_content(reason) == 'secret':
            raise EvidenceRejected('unsafe_observation_content')

        operations, retained = [], set()
        new_ids = [f['fact_id'] for f in new_facts]
        for index, row in enumerate(rows):
            if not isinstance(row, dict) or set(row) != {'observation_id', *OBSERVATION_FIELDS}:
                raise EvidenceRejected('invalid_observation_schema')
            alias = row['observation_id']
            if alias is not None and (not isinstance(alias, str) or alias not in previous or alias in retained):
                raise EvidenceRejected('invalid_observation_targets')
            if row['memory_type'] != 'operation_experience':
                raise EvidenceRejected('invalid_observation_memory_type')
            for field in ('scenario', 'content', 'rationale'):
                if not valid_text(row[field], None) or classify_forbidden_content(row[field]) == 'secret':
                    raise EvidenceRejected('invalid_observation_' + field)

            old = previous.get(alias)
            if old is not None:
                retained.add(alias)
                if all(row[k] == old[k] for k in OBSERVATION_FIELDS):
                    continue
            sources = list(dict.fromkeys([*(old['fact_ids'] if old else []), *new_ids]))
            check_refs(sources, required=True)
            oid = old['observation_id'] if old else 'O-' + digest(batch_id, index, row)
            record = {**row, 'observation_id': oid, 'fact_ids': sources, 'entities': new_facts[0]['entities'],
                      'status': 'active', 'status_reason': None, 'superseded_by': None}
            operations.append({'operation': 'update' if old else 'create', 'reason': reason,
                               'expected_revision': old['revision'] if old else 0, 'record': record})

        for alias, old in previous.items():
            if alias not in retained:
                record = {**pick_record(old), 'status': 'disabled', 'status_reason': reason, 'superseded_by': None}
                operations.append({'operation': 'update', 'reason': reason,
                                   'expected_revision': old['revision'], 'record': record})
        if len(operations) > 200:
            raise EvidenceRejected('atomic_batch_too_large')
        return operations

    async def commit(self, identity, prepared):
        body = prepared['body']
        self.store.check_publish(observations=[o['record'] for o in body['operations']])
        for op in body['operations']:
            self.store.index_observation({**op['record'], 'revision': op['expected_revision'] + 1})
        result = await self.remote.write('observations/save', body, identity=identity, merges=prepared['merges'])
        ack = {r['observation_id']: r for r in result['items']}
        if set(ack) != {o['record']['observation_id'] for o in body['operations']}:
            raise EvidenceRejected('observation_acknowledgement_mismatch')
        # Verify the acknowledged revision even if a concurrent writer has advanced it.
        verified = []
        for operation in body['operations']:
            oid = operation['record']['observation_id']
            rows = await self.remote.get('observations', [oid], revision=ack[oid]['revision'])
            if len(rows) != 1:
                raise EvidenceRejected('observation_readback_missing')
            actual = rows[0]
            for key, value in operation['record'].items():
                if (set(actual[key]) != set(value) if key in {'entities', 'fact_ids'} else actual.get(key) != value):
                    raise EvidenceRejected('observation_readback_mismatch')
            if ack[oid]['changed'] and actual['change_reason'] != operation['reason']:
                raise EvidenceRejected('observation_reason_readback_mismatch')
            verified.append({'observation_id': oid, 'revision': actual['revision']})
        prepared['result_refs'] = verified
        self.emit('self_evolve.observation_readback', result_refs=verified)
        return result

    async def process(self, job: dict, facts: list[dict]) -> list[dict]:
        progress = job['progress']
        if 'observation_commit' in progress or progress.get('consolidation_started'):
            await self._resume_legacy(job)

        groups: dict[tuple[str, SkillVersion | None], list[dict]] = {}
        remaining = progress.get('remaining_consolidation_skills')
        for fact in facts:
            owner = fact_owner(fact)
            if remaining is None or (owner.name if owner else None) in remaining:
                groups.setdefault((fact['extractor_version'], owner), []).append(fact)

        completed = {r['batch_id']: r for r in progress.get('consolidation_batches', []) if 'batch_id' in r}
        # Older receipts cover several Skills and are narrowed by owner when reading their targets.
        legacy_ids = {r['observation_id'] for r in progress.get('result_refs', [])} if remaining is not None else set()
        slots = asyncio.Semaphore(MAX_CONCURRENT_SKILLS)

        async def run_skill(version: str, owner: SkillVersion | None, group: list[dict]) -> None:
            async with slots:
                previous_ids = set(legacy_ids)
                # Keep the original batch identity to settle writes prepared by the v2 extractor.
                batch_owner = owner.name if version != EXTRACTOR_VERSION and owner else owner
                can_learn = version == EXTRACTOR_VERSION and (owner is None or owner.revision is not None)
                for start in range(0, len(group), FACTS_PER_BATCH):
                    # Partition the frozen manifest before filtering withdrawn Facts.
                    batch = group[start:start + FACTS_PER_BATCH]
                    fact_ids = [fact['fact_id'] for fact in batch]
                    batch_id = digest(batch_owner, fact_ids)
                    receipt = completed.get(batch_id)
                    if receipt is None:
                        usable = [fact for fact in batch if can_learn and self.valid_fact(fact)]
                        saved = await self._process_batch(job, batch_id, owner, usable, previous_ids)
                        receipt = self._record_batch(progress, saved, batch_id=batch_id, fact_ids=fact_ids,
                                                     skill=owner.name if owner else None,
                                                     skill_revision=owner.revision if owner else None)
                        progress['pending_observation_batches'].pop(batch_id, None)
                        self.store.checkpoint(job['qa_id'], progress=progress, state='confirmed')
                    previous_ids.update(r['observation_id'] for r in receipt['result_refs'])

        # Finish sibling groups before releasing the QA's user lock, even on a partial failure.
        outcomes = await asyncio.gather(*(run_skill(version, owner, group) for (version, owner), group in groups.items()),
                                        return_exceptions=True)
        for outcome in outcomes:
            if isinstance(outcome, BaseException):
                raise outcome
        return progress.get('result_refs', [])

    @staticmethod
    def _record_batch(progress: dict, prepared: dict, **metadata) -> dict:
        results = {r['observation_id']: r for r in progress.get('result_refs', [])}
        results.update((r['observation_id'], r) for r in prepared['result_refs'])
        progress['result_refs'] = list(results.values())
        receipt = {k: prepared[k] for k in ('base_refs', 'result_refs', 'input_hash', 'decision_hash') if k in prepared}
        receipt.update(metadata)
        progress.setdefault('consolidation_batches', []).append(receipt)
        return receipt

    async def _resume_legacy(self, job: dict) -> None:
        """Settle an outstanding QA-wide write with its original idempotency key."""
        progress = job['progress']
        prepared = progress.get('observation_commit')
        if prepared is not None:
            identity = job['qa_id'] + ':observations'
            if self.store.operation_started('observations/save', identity, prepared['body']):
                try:
                    await self.commit(identity, prepared)
                except MemSenseError as error:
                    if not error.conflict:
                        raise
                    progress['deferred_targets'] = prepared['pending_targets']
                else:
                    self._record_batch(progress, prepared)
                    progress['consolidation_started'] = True
            elif progress.get('consolidation_started'):
                progress['deferred_targets'] = prepared['pending_targets']
            del progress['observation_commit']
            self.store.checkpoint(job['qa_id'], progress=progress)

        if progress.get('consolidation_started'):
            deferred = await self.active_targets([r['observation_id'] for r in progress.get('deferred_targets', [])])
            progress['remaining_consolidation_skills'] = list(dict.fromkeys(
                row['entities'][0] if row['entities'] else None for row in deferred if len(row['entities']) <= 1
            ))
            del progress['consolidation_started']
        progress.pop('deferred_targets', None)
        self.store.checkpoint(job['qa_id'], progress=progress)

    async def _process_batch(
        self, job: dict, batch_id: str, owner: SkillVersion | None, new_facts: list[dict], previous_ids: set[str],
    ) -> dict:
        progress = job['progress']
        pending = progress.setdefault('pending_observation_batches', {})
        identity = f"{job['qa_id']}:observations:{batch_id}"
        new_ids = [f['fact_id'] for f in new_facts]
        for _ in range(3):
            prepared = pending.get(batch_id)
            if not new_facts and (prepared is None or not self.store.operation_started(
                    'observations/save', identity, prepared['body'])):
                return {'result_refs': []}
            if prepared is None:
                supplied = await self.inputs(owner, new_facts, previous_ids)
                payload, previous = model_view(supplied)
                proposal = await self.model.ask(OPERATION_CONSOLIDATION_PROMPT, payload, call_kind='experience_consolidate')
                operations = self.operations(batch_id, proposal, previous, new_facts)
                prepared = {
                    'body': {'operations': operations}, 'merges': [],
                    'new_fact_ids': new_ids,
                    'base_refs': [{'observation_id': row['observation_id'], 'revision': row['revision']}
                                  for row in previous.values()],
                    'input_hash': digest(payload), 'decision_hash': digest(proposal),
                }
                if not operations:
                    return {**prepared, 'result_refs': []}
                pending[batch_id] = prepared
                self.store.checkpoint(job['qa_id'], progress=progress, state='operations_generated')

            # A sent write must be retried with exactly the same body and key.
            if not self.store.operation_started('observations/save', identity, prepared['body']):
                current = await self.inputs(owner, new_facts, previous_ids)
                expected = {r['observation_id']: r['revision'] for r in prepared['base_refs']}
                revisions = {r['observation_id']: r['revision'] for r in current['related_observations']}
                if revisions != expected or prepared['new_fact_ids'] != new_ids:
                    del pending[batch_id]
                    self.store.checkpoint(job['qa_id'], progress=progress)
                    continue
                fids = {f for op in prepared['body']['operations'] for f in op['record']['fact_ids']}
                fids.update(new_ids)
                facts = await self.remote.get('facts', sorted(fids))
                if len(facts) != len(fids) or not all(self.valid_fact(f) for f in facts):
                    del pending[batch_id]
                    self.store.checkpoint(job['qa_id'], progress=progress)
                    raise EvidenceRejected('evidence_changed_before_commit')
            try:
                self.store.checkpoint(job['qa_id'], state='pending_commit')
                await self.commit(identity, prepared)
            except MemSenseError as error:
                if not error.conflict:
                    raise
                del pending[batch_id]
                self.store.checkpoint(job['qa_id'], progress=progress)
                continue
            return prepared
        raise EvidenceRejected('observation_concurrent_changes')
