"""Session lifecycle owner for learning, remote memory, and local barriers."""

from __future__ import annotations

import asyncio
import json
import logging
import os
from pathlib import Path

from box_agent.memory import memory_identity, scoped_memory_dir

from .attribution import fact_owner
from .client import MemSenseClient
from .config import SelfEvolveConfig
from .consolidator import ObservationConsolidator
from .extractor import FactExtractor, UtilityModel
from .history import discard_history
from .log_reader import LogReader
from .models import (
    EXTRACTOR_VERSION, PROMPT_VERSION, EvidenceRejected, Scope, digest,
)
from .operation_context import OperationContext
from .qa_context import error_windows
from .recall import ExperienceRecall
from .store import ExperienceStore

_log = logging.getLogger(__name__)


def fact_write_item(fact: dict) -> dict:
    """Project a saved Fact onto the existing MemSense write contract."""
    fields = ('fact_id', 'source_qa_id', 'content', 'entities', 'source_refs', 'occurred_at', 'extractor_version')
    return {key: fact[key] for key in fields}


class ExperienceRuntime:
    def __init__(self, context, *, learn=True, conditions=None, project_id=None):
        self.context = context
        self.config = SelfEvolveConfig.for_session(context)
        self.learn = learn and self.config.learn
        settings, options = context.config.agent, context.options
        tenant, user = memory_identity(
            options.memory_tenant_id if options.memory_tenant_id is not None else settings.memory_tenant_id,
            options.memory_user_id if options.memory_user_id is not None else settings.memory_user_id)
        self.scope = Scope(tenant, user)
        self._identity = (tenant, user)
        # The root and user namespace never include workspace/project/session.
        self.directory = Path(self.config.state_dir or scoped_memory_dir(settings.memory_dir, tenant, user)).expanduser()
        if self.config.state_dir:
            self.directory /= self.scope.key
        self.conditions = dict(conditions or {})
        if project_id:
            self.conditions['project'] = project_id
        if any(not isinstance(k, str) or not isinstance(v, str) for k, v in self.conditions.items()):
            raise ValueError('trusted conditions must be string pairs')
        self.store = self.remote = self.model = self.recall = None
        self.reader = LogReader(self.scope)
        self.tasks = set()
        self._start_lock = asyncio.Lock()
        self.delivery_lock = asyncio.Lock()
        self._closing = self._started = False
        self._logs = {}
        self.history_agent = None
        self.operation_context = None

    def diagnose(self, stage, error):
        code = getattr(error, 'code', type(error).__name__)
        self.context.emit('self_evolve.degraded', stage=stage, reason=code)
        _log.warning('self_evolve %s (%s)', stage, code)
        return code

    def enabled(self):
        if self._closing or not self.config.enabled:
            return False
        try:
            settings, options = self.context.config.agent, self.context.options
            identity = memory_identity(
                options.memory_tenant_id if options.memory_tenant_id is not None else settings.memory_tenant_id,
                options.memory_user_id if options.memory_user_id is not None else settings.memory_user_id)
            return SelfEvolveConfig.for_session(self.context) == self.config and identity == self._identity
        except ValueError:
            return False

    async def start(self, llm, log=None):
        if not self.enabled() or (log is not None and log.header.get('parentSession')):
            return False
        async with self._start_lock:
            if not self._started:
                self.store = ExperienceStore(self.directory / 'experience-v5-journal.sqlite3', self.scope)
                # Learning uses model-declared windows, independent of the main conversation budget.
                self.model = UtilityModel(llm, self.config)
                try:
                    self.remote = MemSenseClient(self.config, self.scope, self.store,
                                                headers={**(dict(self.context.config.agent.memory_external.headers)
                                                           if self.config.base_url == self.context.config.agent.memory_external.base_url else {}),
                                                         **json.loads(os.environ.get(self.config.headers_env, '{}'))},
                                                emit=self.context.emit)
                    self.recall = ExperienceRecall(self.remote, self.store)
                except EvidenceRejected as error:
                    self.diagnose('remote_configuration', error)
                self._started = True
                # Existing barriers are loaded by the journal before recovery or recall.
                if self.remote and self.store.pending_forget():
                    self.launch(self.resume_forgetting())
            if log is not None:
                if self.operation_context is None or self.operation_context.log is not log:
                    context = OperationContext(self, log)
                    await context.restore()
                    self.operation_context = context
                self._logs[str(log.path)] = log
        return True

    async def recover(self):
        """Explicit startup recovery; replay controls chronology before invoking it."""
        if self.store.pending_forget():
            await self.resume_forgetting()
            return
        if not self.learn or not self.enabled():
            return
        if self.remote:
            async with self.store.user_lock():
                for operation in self.store.uncertain():
                    if operation['state'] not in {'sent', 'uncertain'}:
                        continue
                    try:
                        await self.remote.replay(operation)
                    except Exception as error:
                        self.diagnose('recover_write', error)
        for key, state in self.store.workflows('invalidation:'):
            if state['status'] not in {'completed', 'redacted'} and self.remote:
                from .lifecycle import MemoryLifecycle
                async with self.store.user_lock():
                    await MemoryLifecycle(self).resume_invalidation(key, state)
        for _, state in self.store.workflows('reextract:'):
            if state.get('status') != 'redacted' and state.get('state') not in {'completed', 'redacted'}:
                await self.reextract_facts(state['qa_id'], identity=state['identity'])
        for job in self.store.jobs():
            if job['state'] not in {'completed', 'redacted', 'stopped'}:
                reader = LogReader(self.scope, allow_unowned=bool(job['locator'].get('trusted_import')))
                try:
                    turn = reader.read_job(job['locator'])
                    await self.learn_turn(turn, reader)
                except Exception as error:
                    self.diagnose('recover_source', error)

    def launch(self, coroutine):
        if self._closing:
            coroutine.close()
            return None
        task = asyncio.create_task(coroutine, name='self-evolve-worker')
        self.tasks.add(task)

        def completed(done):
            self.tasks.discard(done)
            if not done.cancelled() and done.exception():
                self.diagnose('background', done.exception())
        task.add_done_callback(completed)
        return task

    def after_run(self, agent, owner):
        if not self.learn or not self.enabled():
            return

        async def settled():
            handle = owner.run_handle if owner is not None else None
            if handle is not None and handle.is_active:
                try:
                    await handle.result(consume_events=False)
                except asyncio.CancelledError:
                    if asyncio.current_task().cancelling():
                        raise
                except Exception:
                    pass
            await self.process(agent.session_log.path)
        self.launch(settled())

    async def process(self, path, *, recover=True):
        if not self.store or not self.learn or not self.enabled():
            return
        # Only explicitly attached, scope-marked Session Logs are learned. No
        # unowned log directory scan that could cross a tenant/user boundary.
        sources = set(self._logs) if recover else set()
        sources.add(str(path))
        for source in sorted(sources):
            try:
                for turn in self.reader.scan(source):
                    await self.learn_turn(turn, self.reader)
            except Exception as error:
                self.diagnose('collect', error)

    async def learn_turn(self, turn, reader=None):
        if not self.learn or not self.enabled():
            return
        reader = reader or self.reader
        self.store.enqueue(turn.job)
        async with self.store.user_lock():
            job = self.store.job(turn.job['qa_id'])
            if any(job['locator'].get(k) != turn.job.get(k) for k in ('prefix_hash', 'closure_id')):
                raise EvidenceRejected('closed_qa_source_changed')
            reader.validate_job(turn.job)
            if job['state'] in {'completed', 'redacted', 'stopped'}:
                return
            if self.store.blocked('qa', job['qa_id']):
                self.store.checkpoint(job['qa_id'], state='redacted', snapshot=None, progress={})
                return
            if self.store.pending_forget():
                self.store.checkpoint(job['qa_id'], state='pending', error='forget_barrier_pending')
                return
            self.store.checkpoint(job['qa_id'], attempts=job['attempts'] + 1, error=None)
            try:
                reader.validate_job(turn.job)
                progress = job['progress']
                await self.extract_windows(job, turn, reader)
                if not job['snapshot']:
                    progress.update(fact_ids=[], observation_ids=[], observations_saved=0)
                    self.store.checkpoint_learning(job, state='completed', progress=progress)
                    self.context.emit('self_evolve.qa_completed', qa_id=job['qa_id'], facts=0,
                                      observation_operations=0)
                    return
                if not self.remote:
                    self.store.checkpoint(job['qa_id'], state='awaiting_service', error='memsense_base_url_required')
                    return
                current = await self.save_facts(job, turn, reader)
                new_facts = [f for f in current if self.store.fact_usable(f)]
                self.store.check_publish(facts=new_facts)
                self.store.associate_delivery_facts(job['qa_id'], [f['fact_id'] for f in new_facts])
                result = await ObservationConsolidator(self.remote, self.model, self.store, self.config,
                                                       self.context.emit).process(job, new_facts)
                progress.update(observation_ids=[r['observation_id'] for r in result], observations_saved=len(result),
                                delivery_fact_ids=[f['fact_id'] for f in new_facts])
                deferred = bool(progress.get('deferred_targets'))
                self.store.checkpoint(job['qa_id'], state='pending' if deferred else 'completed', progress=progress,
                                      error='consolidation_targets_deferred' if deferred else None)
                self.context.emit('self_evolve.qa_deferred' if deferred else 'self_evolve.qa_completed', qa_id=job['qa_id'], facts=len(new_facts),
                                  observation_operations=len(result), deferred_targets=progress.get('deferred_targets', []))
            except asyncio.CancelledError:
                self.store.checkpoint(job['qa_id'], state='pending', error='interrupted')
                raise
            except Exception as error:
                state = 'pending' if (getattr(error, 'code', '') in {
                    'input_too_large', 'model_output_truncated', 'invalid_model_json', 'source_reference_too_large',
                    'legacy_learning_snapshot', 'forget_barrier_pending', 'EXPERIENCE_ROUTE_NOT_FOUND',
                    'EXPERIENCE_DISABLED', 'INVALID_SERVICE_RESPONSE', 'RETRYABLE_CONFLICT'}
                    or getattr(error, 'status', 0) in {401, 403, 429, 500, 502, 503, 504}
                    or type(error).__name__ in {'ConnectError', 'ConnectTimeout', 'ReadTimeout'}) else 'failed'
                self.store.checkpoint(job['qa_id'], state=state, error=self.diagnose('learn', error))

    async def extract_windows(self, job, turn, reader, *, identity=None):
        windows, unknown = error_windows(turn)
        progress = job['progress']
        previous = job['snapshot'] or ()
        if any(fact['extractor_version'] != EXTRACTOR_VERSION for fact in previous):
            raise EvidenceRejected('legacy_learning_snapshot')
        snapshots = [fact_write_item(fact) for fact in previous]
        progress.update(source_qa_id=job['qa_id'], prompt_version=PROMPT_VERSION, unknown_call_ids=unknown)
        completed = progress.setdefault('error_windows', {})
        for window in windows:
            if window.window_id in completed:
                continue
            extractor = FactExtractor(self.model)
            facts = await extractor.extract(window, extraction_id=identity)
            reader.validate_job(turn.job)
            snapshots.extend(facts)
            fact_ids = [fact['fact_id'] for fact in facts]
            completed[window.window_id] = {**window.record(), 'fact_ids': fact_ids,
                                          'input': extractor.input_profile}
            self.store.checkpoint_learning(job, snapshot=snapshots, progress=progress, state='extracting')
            self.context.emit('self_evolve.extracted', qa_id=job['qa_id'], window_id=window.window_id,
                              facts=len(facts), input_profile=extractor.input_profile, fact_ids=fact_ids)
        self.store.checkpoint_learning(job, snapshot=snapshots, progress=progress, state='extracted')

    async def save_facts(self, job, turn, reader):
        progress = job['progress']
        if 'fact_manifest' not in progress:
            facts = [fact_write_item(fact) for fact in job['snapshot']]
            self.store.check_publish(facts=facts)
            progress['fact_manifest'] = facts
            progress['fact_ids'] = [f['fact_id'] for f in facts]
            progress['fact_batches'] = []
            for start in range(0, len(facts), 5):
                body = {'source_qa_id': job['qa_id'], 'items': facts[start:start + 5]}
                identity = job.get('identity', job['qa_id']) + ':facts:' + str(start // 5)
                progress['fact_batches'].append({'body': body, 'identity': identity,
                    'idempotency_key': self.store.prepare('facts/save', identity, body), 'confirmed': False})
            self.store.checkpoint_learning(job, progress=progress, state='facts_prepared')
        for batch in progress['fact_batches']:
            if batch['confirmed']:
                continue
            facts = batch['body']['items']
            self.store.check_publish(facts=facts)
            for fact in facts:
                self.store.index_fact(fact)
            reader.validate_job(turn.job)
            result = await self.remote.write('facts/save', batch['body'], identity=batch['identity'])
            if {r['fact_id'] for r in result['saved']} != {f['fact_id'] for f in facts}:
                raise EvidenceRejected('fact_acknowledgement_mismatch')
            await self.check_fact_manifest(facts)
            batch['confirmed'] = True
            self.store.checkpoint_learning(job, progress=progress, state='facts_partially_saved')
        # Read exactly the frozen manifest. A partial source_qa_id listing is never completion proof.
        current = await self.check_fact_manifest(progress['fact_manifest'])
        progress['facts_saved'] = True
        self.store.checkpoint_learning(job, progress=progress, state='facts_saved')
        self.context.emit('self_evolve.fact_readback', qa_id=job['qa_id'], fact_ids=progress['fact_ids'],
                          content_hashes={f['fact_id']: digest(f['content']) for f in current})
        return current

    async def check_fact_manifest(self, expected: list[dict]) -> list[dict]:
        current = await self.remote.get('facts', [f['fact_id'] for f in expected])
        by_id = {f['fact_id']: f for f in current}
        if set(by_id) != {f['fact_id'] for f in expected}:
            raise EvidenceRejected('fact_readback_missing')
        for fact in expected:
            actual = by_id[fact['fact_id']]
            if fact['extractor_version'] == EXTRACTOR_VERSION and fact_owner(actual) != fact_owner(fact):
                raise EvidenceRejected('fact_readback_mismatch')
            for key, value in fact.items():
                received = actual.get(key)
                if key == 'entities' and isinstance(received, list):
                    received, value = sorted(received), sorted(value)
                if key == 'source_refs' and isinstance(received, list):
                    received = sorted(received, key=lambda ref: ref['evidence_id'])
                    value = sorted(value, key=lambda ref: ref['evidence_id'])
                if received != value:
                    raise EvidenceRejected('fact_readback_mismatch')
        return current

    async def reextract_facts(self, source_qa_id: str, *, identity: str) -> list[dict]:
        """Explicitly re-extract an original QA; preserve its ownership and use new Fact IDs."""
        if not self.learn or not self.enabled() or not self.remote:
            raise EvidenceRejected('learning_service_required')
        source = self.store.job(source_qa_id)
        if not source or self.store.blocked('qa', source_qa_id):
            raise EvidenceRejected('correction_source_unavailable')
        key = 'reextract:' + digest(self.scope.key, source_qa_id, identity)
        async with self.store.user_lock():
            job = self.store.workflow(key) or {'qa_id': source_qa_id, 'identity': identity,
                'workflow_key': key, 'state': 'pending', 'snapshot': None,
                'progress': {'source_qa_id': source_qa_id, 'prompt_version': PROMPT_VERSION}}
            if job.get('status') == 'redacted' or job.get('state') == 'redacted':
                raise EvidenceRejected('forgotten_source')
            reader = LogReader(self.scope, allow_unowned=bool(source['locator'].get('trusted_import')))
            turn = reader.read_job(source['locator'])
            await self.extract_windows(job, turn, reader, identity=identity)
            current = await self.save_facts(job, turn, reader)
            self.store.checkpoint_learning(job, state='completed')
            return current

    async def disable(self, observation_id, reason, *, identity):
        from .lifecycle import MemoryLifecycle
        return await MemoryLifecycle(self).disable(observation_id, reason, identity=identity)

    async def invalidate(self, fact_ids, reason, *, identity, replacement_fact_ids=()):
        from .lifecycle import MemoryLifecycle
        return await MemoryLifecycle(self).invalidate(fact_ids, reason, identity=identity,
                                                     replacement_fact_ids=replacement_fact_ids)

    async def correct_fact(self, fact_id, *, replacement_fact_ids=(), reason, identity):
        from .lifecycle import MemoryLifecycle
        return await MemoryLifecycle(self).correct_fact(fact_id, replacement_fact_ids=replacement_fact_ids,
                                                       reason=reason, identity=identity)

    async def forget(self, targets, *, identity, coverage_confirmed=False, source_cleanup=None):
        from .lifecycle import MemoryLifecycle
        return await MemoryLifecycle(self).forget(targets, identity=identity,
                  coverage_confirmed=coverage_confirmed, source_cleanup=source_cleanup)

    async def resume_forgetting(self):
        from .lifecycle import MemoryLifecycle
        for progress in self.store.forget_intents():
            if progress['status'] != 'completed':
                await MemoryLifecycle(self).resume_forget(progress)

    def revoke(self):
        if self.operation_context is not None:
            self.operation_context.revoke()
        if self.history_agent is not None:
            discard_history(self.history_agent, query_context=True, skill_sections=True)

    async def drain(self):
        while self.tasks:
            await asyncio.gather(*tuple(self.tasks), return_exceptions=True)

    async def aclose(self):
        try:
            await asyncio.wait_for(self.drain(), self.config.shutdown_timeout_seconds)
        except asyncio.TimeoutError:
            for task in tuple(self.tasks):
                task.cancel()
            await asyncio.gather(*tuple(self.tasks), return_exceptions=True)
        finally:
            self._closing = True
            self.history_agent = None
            if self.remote:
                await self.remote.aclose()
