"""Consolidate a closed QA in ordered Skill batches with atomic MemSense writes."""

import asyncio

from .attribution import fact_owner
from .client import MemSenseError
from .models import (
    EXTRACTOR_VERSION, ConsolidationInput, EvidenceRejected, check_refs, digest, entity_key,
    valid_text,
)
from .prompts import OPERATION_CONSOLIDATION_PROMPT

FACTS_PER_BATCH = 8
MAX_CONCURRENT_SKILLS = 4


def pick_record(row):
    return {k: row[k] for k in ('observation_id', 'memory_type', 'scenario', 'content', 'rationale',
                               'entities', 'fact_ids', 'status', 'superseded_by', 'status_reason')}


def fact_input(row):
    return {**{k: row[k] for k in ('fact_id', 'source_qa_id', 'content', 'entities')},
            'skill': fact_owner(row)}


def model_view(data: ConsolidationInput) -> tuple[ConsolidationInput, dict[str, str], dict[str, str]]:
    new = {row['fact_id']: f'N{i}' for i, row in enumerate(data['new_facts'], 1)}
    supporting = [row for row in data['supporting_facts'] if row['fact_id'] not in new]
    facts = {**new, **{row['fact_id']: f'S{i}' for i, row in enumerate(supporting, 1)}}
    observations = {row['observation_id']: f'O{i}'
                    for i, row in enumerate(data['related_observations'], 1)}
    unavailable = {fid: f'U{i}' for i, fid in enumerate(
        (fid for fid in data['unavailable_sources'] if fid not in facts), 1)}
    source_refs = {**facts, **unavailable}
    fact_views = {row['fact_id']: {**row, 'fact_id': facts[row['fact_id']]}
                  for row in [*data['new_facts'], *supporting]}
    payload: ConsolidationInput = {
        **data,
        'new_facts': [fact_views[row['fact_id']] for row in data['new_facts']],
        'supporting_facts': [fact_views[row['fact_id']] for row in supporting],
        'related_observations': [
            {**row, 'observation_id': observations[row['observation_id']],
             'fact_ids': [source_refs[fid] for fid in row['fact_ids']]}
            for row in data['related_observations']
        ],
        'unavailable_sources': list(unavailable.values()),
    }
    return payload, {ref: fid for fid, ref in facts.items()}, {ref: oid for oid, ref in observations.items()}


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
        self, owner: str | None, new_facts: list[dict], previous_ids: set[str],
    ) -> ConsolidationInput:
        filters: dict[str, str | list[str]] = {'status': 'active', 'memory_type': 'operation_experience'}
        entities = [owner] if owner is not None else []
        if owner is not None:
            filters['entities'] = [entity_key(owner)]
        listed = await self.remote.directory('observations', filters)
        ids = previous_ids | {row['observation_id'] for row in listed if row['entities'] == entities}
        current = await self.active_targets(sorted(ids))
        related = [row for row in current if row['entities'] == entities]
        evidence_ids = sorted({fid for row in related for fid in row['fact_ids']})
        evidence = await self.remote.get('facts', evidence_ids)
        support = {f['fact_id']: f for f in evidence if f['extractor_version'] == EXTRACTOR_VERSION
                   and fact_owner(f) == owner and self.valid_fact(f)}
        eligible = sorted(
            ({**row, 'skill': owner} for row in related
             if row['fact_ids'] and all(fid in support for fid in row['fact_ids'])),
            key=lambda row: row['observation_id'],
        )
        supporting_ids = sorted({fid for row in eligible for fid in row['fact_ids']})
        return {
            'new_facts': [fact_input(f) for f in new_facts],
            'related_observations': eligible,
            'supporting_facts': [fact_input(support[fid]) for fid in supporting_ids],
            'unavailable_sources': [],
        }

    @staticmethod
    def validate(proposal, data, fact_ids, observation_ids):
        if not isinstance(proposal, dict) or set(proposal) != {'operations'}:
            raise EvidenceRejected('invalid_observation_response')
        decisions = proposal['operations']
        if not isinstance(decisions, list) or len(decisions) > 200:
            raise EvidenceRejected('invalid_observation_array')
        valid_facts = {f['fact_id']: f for f in [*data['new_facts'], *data['supporting_facts']]}
        new_ids = {f['fact_id'] for f in data['new_facts']}
        old = {r['observation_id']: r for r in data['related_observations'] if r['status'] == 'active'}
        used = set()
        from box_agent.correction import classify_forbidden_content
        for row in decisions:
            if not isinstance(row, dict):
                raise EvidenceRejected('invalid_observation_schema')
            operation = row.get('operation')
            fields = {'operation', 'observation_ids', 'fact_ids', 'reason'}
            if operation != 'disable':
                fields |= {'memory_type', 'scenario', 'content', 'rationale'}
            if set(row) != fields or not valid_text(row['reason'], None):
                raise EvidenceRejected('invalid_observation_schema')
            for key in ('observation_ids', 'fact_ids'):
                check_refs(row[key], required=key == 'fact_ids')
            try:
                ids = [observation_ids[ref] for ref in row['observation_ids']]
            except KeyError:
                raise EvidenceRejected('invalid_observation_targets') from None
            if ((operation == 'create' and ids) or (operation in {'update', 'disable'} and len(ids) != 1)
                    or (operation == 'merge' and len(ids) < 2)
                    or operation not in {'create', 'update', 'merge', 'disable'}
                    or any(i not in old or i in used for i in ids)):
                raise EvidenceRejected('invalid_observation_targets')
            used.update(ids)
            try:
                sources = [fact_ids[ref] for ref in row['fact_ids']]
            except KeyError:
                raise EvidenceRejected('observation_evidence_without_source') from None
            fids = set(sources)
            if not fids <= valid_facts.keys() or not fids & new_ids:
                raise EvidenceRejected('observation_evidence_without_source')
            owners = {valid_facts[fid]['skill'] for fid in fids} | {old[oid]['skill'] for oid in ids}
            if len(owners) != 1:
                raise EvidenceRejected('observation_skill_mismatch')
            if operation != 'disable':
                if row['memory_type'] != 'operation_experience':
                    raise EvidenceRejected('invalid_observation_memory_type')
                if not valid_text(row['scenario'], None):
                    raise EvidenceRejected('invalid_observation_scenario')
                if not valid_text(row['content'], None):
                    raise EvidenceRejected('unbounded_observation_content')
                if not valid_text(row['rationale'], None):
                    raise EvidenceRejected('invalid_observation_rationale')
            if any(classify_forbidden_content(row[k]) == 'secret'
                   for k in ('reason', 'scenario', 'content', 'rationale') if k in row):
                raise EvidenceRejected('unsafe_observation_content')
            row['observation_ids'] = ids
            row['fact_ids'] = sources
        return decisions

    def operations(self, qa_id, decisions, data):
        old = {r['observation_id']: r for r in data['related_observations']}
        facts = {f['fact_id']: f for f in [*data['new_facts'], *data['supporting_facts']]}
        operations, merges = [], []
        for index, row in enumerate(decisions):
            ids = row['observation_ids']
            oid = ids[0] if ids else 'O-' + digest(qa_id, decisions, index)
            owner = facts[row['fact_ids'][0]]['skill']
            entities = [owner] if owner is not None else []
            if row['operation'] == 'disable':
                fids = list(row['fact_ids'])
                fids.extend(f for f in old[oid]['fact_ids'] if f not in fids)
                fids = fids[:200]
                record = {**pick_record(old[oid]), 'status': 'disabled', 'status_reason': row['reason'],
                          'superseded_by': None, 'fact_ids': fids, 'entities': entities}
            else:
                record = {'observation_id': oid, 'memory_type': row['memory_type'],
                          'scenario': row['scenario'], 'content': row['content'], 'rationale': row['rationale'],
                          'entities': entities,
                          'fact_ids': row['fact_ids'], 'status': 'active',
                          'status_reason': None, 'superseded_by': None}
            operations.append({'operation': 'update' if ids else 'create', 'reason': row['reason'],
                               'expected_revision': old[oid]['revision'] if ids else 0, 'record': record})
            for other in ids[1:]:
                operations.append({'operation': 'update', 'expected_revision': old[other]['revision'],
                                   'reason': row['reason'], 'record': {**pick_record(old[other]),
                                   'status': 'superseded', 'superseded_by': oid, 'status_reason': None}})
                merges.append((other, oid))
        if len(operations) > 200:
            raise EvidenceRejected('atomic_batch_too_large')
        return operations, merges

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

        groups: dict[str | None, list[dict]] = {}
        remaining = progress.get('remaining_consolidation_skills')
        for fact in facts:
            owner = fact_owner(fact)
            if remaining is None or owner in remaining:
                groups.setdefault(owner, []).append(fact)

        completed = {r['batch_id']: r for r in progress.get('consolidation_batches', []) if 'batch_id' in r}
        # Older receipts cover several Skills and are narrowed by owner when reading their targets.
        legacy_ids = {r['observation_id'] for r in progress.get('result_refs', [])} if remaining is not None else set()
        slots = asyncio.Semaphore(MAX_CONCURRENT_SKILLS)

        async def run_skill(owner: str | None, group: list[dict]) -> None:
            async with slots:
                previous_ids = set(legacy_ids)
                for start in range(0, len(group), FACTS_PER_BATCH):
                    # Partition the frozen manifest before filtering withdrawn Facts.
                    batch = group[start:start + FACTS_PER_BATCH]
                    fact_ids = [fact['fact_id'] for fact in batch]
                    batch_id = digest(owner, fact_ids)
                    receipt = completed.get(batch_id)
                    if receipt is None:
                        usable = [fact for fact in batch if self.valid_fact(fact)]
                        saved = await self._process_batch(job, batch_id, owner, usable, previous_ids)
                        receipt = self._record_batch(progress, saved, batch_id=batch_id, skill=owner, fact_ids=fact_ids)
                        progress['pending_observation_batches'].pop(batch_id, None)
                        self.store.checkpoint(job['qa_id'], progress=progress, state='confirmed')
                    previous_ids.update(r['observation_id'] for r in receipt['result_refs'])

        # Finish sibling groups before releasing the QA's user lock, even on a partial failure.
        outcomes = await asyncio.gather(*(run_skill(owner, group) for owner, group in groups.items()),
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
        self, job: dict, batch_id: str, owner: str | None, new_facts: list[dict], previous_ids: set[str],
    ) -> dict:
        progress = job['progress']
        pending = progress.setdefault('pending_observation_batches', {})
        identity = f"{job['qa_id']}:observations:{batch_id}"
        for _ in range(3):
            prepared = pending.get(batch_id)
            if prepared is None:
                if not new_facts:
                    return {'result_refs': []}
                supplied = await self.inputs(owner, new_facts, previous_ids)
                payload, fact_ids, observation_ids = model_view(supplied)
                proposal = await self.model.ask(OPERATION_CONSOLIDATION_PROMPT, payload, call_kind='experience_consolidate')
                decisions = self.validate(proposal, supplied, fact_ids, observation_ids)
                operations, merges = self.operations(job['qa_id'], decisions, supplied)
                targets = {oid for decision in decisions for oid in decision['observation_ids']}
                prepared = {
                    'body': {'operations': operations}, 'merges': merges,
                    'base_refs': [{'observation_id': row['observation_id'], 'revision': row['revision']}
                                  for row in supplied['related_observations'] if row['observation_id'] in targets],
                    'input_hash': digest(payload), 'decision_hash': digest(decisions),
                }
                if not operations:
                    return {**prepared, 'result_refs': []}
                pending[batch_id] = prepared
                self.store.checkpoint(job['qa_id'], progress=progress, state='operations_generated')

            # A sent write must be retried with exactly the same body and key.
            if not self.store.operation_started('observations/save', identity, prepared['body']):
                refs = prepared['base_refs']
                current = await self.remote.get('observations', [r['observation_id'] for r in refs])
                expected = {r['observation_id']: r['revision'] for r in refs}
                if (len(current) != len(expected) or any(r['status'] != 'active'
                        or r['revision'] != expected[r['observation_id']] for r in current)):
                    del pending[batch_id]
                    self.store.checkpoint(job['qa_id'], progress=progress)
                    continue
                fids = sorted({f for op in prepared['body']['operations'] for f in op['record']['fact_ids']})
                facts = await self.remote.get('facts', fids)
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
