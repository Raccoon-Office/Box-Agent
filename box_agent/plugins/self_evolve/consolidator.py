"""One evidence-based consolidation call, compiled into atomic MemSense writes."""

from .attribution import fact_owner
from .client import MemSenseError
from .models import (
    EXTRACTOR_VERSION, ConsolidationInput, EvidenceRejected, canonical, check_refs, digest, entity_key,
    valid_text,
)
from .prompts import OPERATION_CONSOLIDATION_PROMPT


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

    async def inputs(self, job, new_facts):
        owners = {fact_owner(f) for f in new_facts}
        entities = sorted(entity_key(name) for name in owners if name is not None)
        progress = job['progress']
        resuming = progress.get('consolidation_started', False)
        related = {}
        required = set()
        if resuming:
            # Previously saved guidance remains visible to avoid duplicate creates.
            context = await self.active_targets([r['observation_id'] for r in progress.get('result_refs', [])])
            required = {r['observation_id'] for r in context}
            remaining = await self.active_targets([r['observation_id'] for r in progress['deferred_targets']])
            related.update((r['observation_id'], r) for r in [*context, *remaining])
        else:
            for start in range(0, len(entities), 200):
                rows = await self.remote.directory('observations', {
                    'entities': entities[start:start + 200], 'status': 'active',
                    'memory_type': 'operation_experience'})
                related.update((r['observation_id'], r) for r in rows)
        if not resuming:
            # Entity listings are an index; always mutate freshly read targets.
            related = {r['observation_id']: r for r in await self.active_targets(list(related))}
        related = {oid: r for oid, r in related.items() if r['status'] == 'active'
                   and not self.store.blocked('observation', oid)}
        for row in related.values():
            self.store.index_observation(row)
        old_fids = sorted({f for row in related.values() for f in row['fact_ids']})
        support_rows = await self.remote.get('facts', old_fids)
        support = {f['fact_id']: f for f in support_rows if self.valid_fact(f)}
        # Legacy Fact entities cannot reconstruct an owner's original failure boundary.
        attributions = {fid: fact_owner(f) for fid, f in support.items()
                        if f['extractor_version'] == EXTRACTOR_VERSION}
        eligible = {}
        for oid, row in related.items():
            if not row['fact_ids'] or not all(fid in attributions for fid in row['fact_ids']):
                continue
            owner = attributions[row['fact_ids'][0]]
            if (owner in owners and all(attributions[fid] == owner for fid in row['fact_ids'])
                    and row['entities'] == ([owner] if owner is not None else [])):
                eligible[oid] = {**row, 'skill': owner}
        related = eligible
        ordered = sorted(related.values(), key=lambda row: row['observation_id'])
        return ordered, support, required & related.keys()

    def fit(self, new_facts, related, support, required, budget) -> ConsolidationInput:
        data = {'new_facts': [fact_input(f) for f in new_facts], 'related_observations': [],
                'supporting_facts': [], 'unavailable_sources': []}
        if len(canonical(data)) > budget:
            raise EvidenceRejected('input_too_large')
        for row in sorted(related, key=lambda r: r['observation_id'] not in required):
            fids = {f['fact_id'] for f in data['supporting_facts']} | set(row['fact_ids'])
            sources = [fact_input(support[f]) for f in sorted(fids) if f in support]
            candidate = {**data, 'related_observations': [*data['related_observations'], row],
                         'supporting_facts': sources,
                         'unavailable_sources': sorted(fids - support.keys())}
            if len(canonical(candidate)) <= budget:
                data = candidate
            elif row['observation_id'] in required:
                raise EvidenceRejected('input_too_large')
        selected = {r['observation_id'] for r in data['related_observations']}
        if any(r['observation_id'] not in required for r in related) and not selected - required:
            raise EvidenceRejected('input_too_large')
        return data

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

    async def process(self, job, new_facts):
        progress = job['progress']
        if not new_facts:
            progress['withdrawn_targets'] = progress.pop('deferred_targets', [])
            return progress.get('result_refs', [])
        for _ in range(3):
            prepared = progress.get('observation_commit')
            if prepared is None:
                related, support, required = await self.inputs(job, new_facts)
                if progress.get('consolidation_started') and not any(
                        r['observation_id'] not in required for r in related):
                    progress['deferred_targets'] = []
                    self.store.checkpoint(job['qa_id'], progress=progress)
                    return progress.get('result_refs', [])
                supplied: ConsolidationInput
                model_input: ConsolidationInput
                fact_ids: dict[str, str]
                observation_ids: dict[str, str]

                def payload(budget):
                    nonlocal supplied, model_input, fact_ids, observation_ids
                    supplied = self.fit(new_facts, related, support, required, budget)
                    model_input, fact_ids, observation_ids = model_view(supplied)
                    return model_input

                proposal = await self.model.ask(OPERATION_CONSOLIDATION_PROMPT, payload, call_kind='experience_consolidate')
                decisions = self.validate(proposal, supplied, fact_ids, observation_ids)
                selected = {r['observation_id'] for r in supplied['related_observations']}
                progress['deferred_targets'] = [{'observation_id': r['observation_id'], 'revision': r['revision'],
                                                 'state': 'pending', 'reason': 'input_budget'}
                                                for r in related if r['observation_id'] not in selected]
                progress['base_refs'] = [{'observation_id': r['observation_id'], 'revision': r['revision']}
                                         for r in supplied['related_observations']]
                if not decisions:
                    progress['observation_decision'] = {'operations': []}
                    progress['consolidation_started'] = True
                    self.store.checkpoint(job['qa_id'], progress=progress, state='confirmed')
                    return progress.get('result_refs', [])
                operations, merges = self.operations(job['qa_id'], decisions, supplied)
                prepared = {'body': {'operations': operations}, 'merges': merges,
                            'pending_targets': [{'observation_id': r['observation_id'], 'revision': r['revision']}
                                                for r in related if r['observation_id'] not in required],
                            'base_refs': [r for r in progress['base_refs']
                                          if r['observation_id'] in {i for d in decisions for i in d['observation_ids']}],
                            'input_hash': digest(model_input), 'decision_hash': digest(decisions)}
                progress['observation_commit'] = prepared
                self.store.checkpoint(job['qa_id'], progress=progress, state='operations_generated')
            identity = job['qa_id'] + ':observations'
            # Sent requests retain their payload/key. An unsent stale decision is discarded.
            if not self.store.operation_started('observations/save', identity, prepared['body']):
                refs = prepared['base_refs']
                current = await self.remote.get('observations', [r['observation_id'] for r in refs])
                expected = {r['observation_id']: r['revision'] for r in refs}
                if (len(current) != len(expected) or any(r['status'] != 'active'
                        or r['revision'] != expected[r['observation_id']] for r in current)):
                    progress['deferred_targets'] = prepared['pending_targets']
                    progress.pop('observation_commit')
                    self.store.checkpoint(job['qa_id'], progress=progress)
                    continue
                fids = sorted({f for op in prepared['body']['operations'] for f in op['record']['fact_ids']})
                facts = await self.remote.get('facts', fids)
                if len(facts) != len(fids) or not all(self.valid_fact(f) for f in facts):
                    raise EvidenceRejected('evidence_changed_before_commit')
            try:
                self.store.checkpoint(job['qa_id'], state='pending_commit')
                result = await self.commit(identity, prepared)
            except MemSenseError as error:
                if not error.conflict:
                    raise
                progress['deferred_targets'] = prepared['pending_targets']
                progress.pop('observation_commit')
                self.store.checkpoint(job['qa_id'], progress=progress)
                continue
            results = {r['observation_id']: r for r in progress.get('result_refs', [])}
            results.update((r['observation_id'], r) for r in prepared['result_refs'])
            progress['result_refs'] = list(results.values())
            progress.setdefault('consolidation_batches', []).append({
                'base_refs': prepared['base_refs'], 'result_refs': prepared['result_refs'],
                'input_hash': prepared['input_hash'], 'decision_hash': prepared['decision_hash']})
            progress['consolidation_started'] = True
            progress.pop('observation_commit')
            self.store.checkpoint(job['qa_id'], progress=progress, state='confirmed')
            return progress['result_refs']
        raise EvidenceRejected('observation_concurrent_changes')
