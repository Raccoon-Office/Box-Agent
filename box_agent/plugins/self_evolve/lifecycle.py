"""Explicit withdrawal, direct Fact correction, and recoverable forgetting."""

import inspect
import json

from .client import MemSenseError
from .consolidator import pick_record
from .models import EvidenceRejected, canonical, check_refs, digest, valid_text


class MemoryLifecycle:
    def __init__(self, runtime):
        self.runtime = runtime
        self.store = runtime.store
        self.remote = runtime.remote.storage if runtime.remote else None

    def require_remote(self):
        if not self.remote:
            raise EvidenceRejected('memsense_base_url_required')

    async def disable(self, oid, reason, *, identity):
        self.require_remote()
        if not valid_text(reason, None):
            raise ValueError('disable reason must be nonempty valid text')
        async with self.runtime.delivery_lock, self.store.user_lock():
            self.runtime.revoke()
            for attempt in range(3):
                rows = await self.remote.get('observations', [oid])
                if not rows:
                    raise EvidenceRejected('observation_unavailable')
                old = rows[0]
                record = {**pick_record(old), 'status': 'disabled', 'status_reason': reason, 'superseded_by': None}
                try:
                    result = await self.remote.write('observations/save', {'operations': [{
                        'operation': 'update', 'expected_revision': old['revision'], 'reason': reason, 'record': record}]}, identity=identity)
                    await self.remote.get('observations', [oid])
                    return result
                except MemSenseError as error:
                    if not error.conflict:
                        raise
            raise EvidenceRejected('withdrawal_concurrent_changes')

    async def invalidate(self, fact_ids, reason, *, identity, replacement_fact_ids=()):
        self.require_remote()
        fact_ids, replacement_fact_ids = list(fact_ids), list(replacement_fact_ids)
        check_refs(fact_ids, required=True)
        check_refs(replacement_fact_ids)
        if not valid_text(reason, 1000) or set(fact_ids) & set(replacement_fact_ids):
            raise ValueError('explicit invalidation reason and distinct replacement Facts required')
        key = 'invalidation:' + digest(identity, fact_ids, reason, replacement_fact_ids)
        state = self.store.workflow(key) or {'identity': identity, 'fact_ids': list(fact_ids), 'reason': reason,
                 'replacement_fact_ids': list(replacement_fact_ids), 'affected': [], 'cursor': None,
                 'first_done': False, 'pages_complete': False, 'status': 'pending'}
        self.store.save_workflow(key, state)
        self.runtime.revoke()
        async with self.store.user_lock():
            return await self.resume_invalidation(key, state)

    async def resume_invalidation(self, key, state):
        body = {'fact_ids': state['fact_ids'], 'reason': state['reason'],
                'replacement_fact_ids': state['replacement_fact_ids'], 'limit': 200}
        if not state['first_done'] and not self.store.operation_started('facts/invalidate', state['identity'], body):
            replacements = await self.remote.get('facts', state['replacement_fact_ids'])
            if (len(replacements) != len(state['replacement_fact_ids'])
                    or any(f['status'] != 'active' for f in replacements)):
                raise EvidenceRejected('replacement_fact_not_active')
            self.store.check_publish(facts=replacements)
        if not state['pages_complete']:
            while True:
                if not state['first_done']:
                    for replacement in state['replacement_fact_ids']:
                        self.store.link('fact', replacement, [('correction', fid) for fid in state['fact_ids']])
                    data = await self.remote.write('facts/invalidate', body, identity=state['identity'])
                    self.store.add_barriers(('evidence', fid) for fid in state['fact_ids'])
                    self.runtime.revoke()
                else:
                    data = await self.remote.post('facts/invalidate', {'cursor': state['cursor'], 'limit': 200})
                state['first_done'] = True
                state['affected'] = sorted(set(state['affected']) | set(data['affected_observation_ids']))
                state['cursor'] = data.get('next_cursor')
                state['pages_complete'] = not data.get('has_more')
                self.store.save_workflow(key, state)
                if state['pages_complete']:
                    break
                if not state['cursor']:
                    raise EvidenceRejected('invalidation_cursor_missing')
        self.store.add_barriers(('evidence', fid) for fid in state['fact_ids'])
        state.pop('reviewed', None)
        state['status'] = 'completed'
        self.store.save_workflow(key, state)
        self.runtime.revoke()
        return state

    async def forget(self, targets, *, identity, coverage_confirmed=False, source_cleanup=None):
        if not targets or any(set(t) != {'record_type', 'record_id'} or t['record_type'] not in
                              {'fact', 'observation'} or not isinstance(t['record_id'], str) for t in targets):
            raise ValueError('explicit forget targets required')
        # A missing service must not prevent installing the durable local barrier.
        iid = self.store.begin_forget(targets, identity=identity, coverage_confirmed=coverage_confirmed)
        self.runtime.revoke()
        progress = next(p for p in self.store.forget_intents() if p['intent_id'] == iid)
        if not self.remote:
            progress['error'] = 'memsense_base_url_required'
            self.store.save_forget(progress)
            return progress
        return await self.resume_forget(progress, source_cleanup=source_cleanup)

    async def _inventory_history(self):
        # Existing get can enumerate CURRENT IDs. Only explicitly numbered
        # revisions are read; no invented history/filter.fact_ids fields.
        rows = await self.remote.directory('observations', {'status': 'all'})
        for row in rows:
            self.store.index_observation(row)
            for revision in range(1, row['revision']):
                history = await self.remote.get('observations', [row['observation_id']], revision=revision)
                if not history:
                    raise EvidenceRejected('forget_history_incomplete')
        for fact in await self.remote.directory('facts', {'status': 'all'}):
            self.store.index_fact(fact)

    async def _resolve_uncertain(self):
        # A write sent before the barrier may already have committed remotely.
        # Its full identifier relationships and possible merge edges are indexed
        # before this point. Do not replay an old content write during forgetting.
        for operation in self.store.uncertain():
            payload = json.loads(operation['payload']) if operation['payload'] else {}
            for op in payload.get('operations', []):
                self.store.index_observation({**op['record'], 'revision': max(1, op['expected_revision'])})
            for fact in payload.get('items', []) if operation['route'] == 'facts/save' else []:
                self.store.index_fact(fact)

    async def resume_forget(self, progress, *, source_cleanup=None):
        self.runtime.revoke()
        try:
            async with self.store.user_lock():
                await self._resolve_uncertain()
                await self._inventory_history()
                while True:
                    progress['targets'] = self.store.expand(progress['targets'] + progress['deleted'])
                    self.store.add_barriers((t['record_type'], t['record_id']) for t in progress['targets'])
                    # Keep every batch identity and fixed-result paging cursor.
                    batch = next((b for b in progress['batches'] if not b['complete']), None)
                    if batch is None:
                        submitted = {canonical(t) for t in progress['submitted']}
                        todo = [t for t in progress['targets'] if canonical(t) not in submitted]
                        if not todo:
                            break
                        batch = {'targets': todo[:200], 'identity': progress['intent_id'] + ':' + str(len(progress['batches'])),
                                 'cursor': None, 'first_done': False, 'complete': False}
                        progress['batches'].append(batch)
                        self.store.save_forget(progress)
                    while not batch['complete']:
                        if not batch['first_done']:
                            data = await self.remote.write('records/forget', {'targets': batch['targets'], 'limit': 200},
                                                           identity=batch['identity'], allow_forget=True)
                        else:
                            data = await self.remote.post('records/forget', {'cursor': batch['cursor'], 'limit': 200})
                        for target in data['deleted']:
                            if target not in progress['deleted']:
                                progress['deleted'].append(target)
                        batch['first_done'] = True
                        batch['cursor'] = data.get('next_cursor')
                        batch['complete'] = not data.get('has_more')
                        batch['completion'] = data.get('completion')
                        batch['missing_targets'] = data.get('missing_targets', [])
                        if batch['complete']:
                            progress['submitted'].extend(t for t in batch['targets'] if t not in progress['submitted'])
                        elif not batch['cursor']:
                            raise EvidenceRejected('forget_cursor_missing')
                        self.store.save_forget(progress)
                # Explicit targets, including merge keepers, must be unreadable.
                for kind, plural in [('fact', 'facts'), ('observation', 'observations')]:
                    ids = [t['record_id'] for t in progress['targets'] if t['record_type'] == kind]
                    if await self.remote.get(plural, ids):
                        raise EvidenceRejected('forget_readback_not_empty')
                progress['online'] = 'completed_for_expanded_targets'
                sources = self.store.scrub(progress['targets'] + progress['deleted'])
                progress['sources'] = sorted(set(progress['sources']) | set(sources))
                progress['local'] = 'derived_cleaned_raw_source_pending' if progress['sources'] else 'cleaned'
                if source_cleanup is not None and progress['sources']:
                    # The host owns the sole Session Log writer. It may perform
                    # authorized redaction without corrupting an active log. The
                    # callback must return explicit completion for each QA locator.
                    locators = [j['locator'] for j in self.store.jobs() if j['qa_id'] in progress['sources']]
                    ack = source_cleanup(locators)
                    ack = await ack if inspect.isawaitable(ack) else ack
                    if isinstance(ack, dict) and all(ack.get(q) is True for q in progress['sources']):
                        progress['local'] = 'cleaned'
                progress['anti_relearn'] = 'blocked_for_original_sources_and_retained_evidence'
                limitations = []
                if not progress['coverage_confirmed']:
                    limitations.append('external_writers_or_unindexed_copies_not_confirmed')
                if progress['local'] != 'cleaned':
                    limitations.append('host_session_log_redaction_required')
                progress['limitations'] = limitations
                progress['status'] = 'pending' if limitations else 'completed'
                progress.pop('error', None)
                self.store.save_forget(progress)
                self.runtime.context.emit('self_evolve.forget_progress', **progress)
                return progress
        except Exception as error:
            progress['error'] = self.runtime.diagnose('forget', error)
            progress['status'] = 'pending'
            self.store.save_forget(progress)
            return progress

    async def correct_fact(self, fact_id, *, replacement_fact_ids=(), reason, identity):
        """Invalidate an explicit erroneous Fact after its replacements are saved."""
        self.require_remote()
        rows = await self.remote.get('facts', [fact_id])
        if not rows:
            raise EvidenceRejected('correction_original_fact_missing')
        return await self.invalidate([fact_id], reason, identity=identity,
                                     replacement_fact_ids=replacement_fact_ids)
