"""Local, per-user closed-QA learning queue and periodic Skill publication."""

from __future__ import annotations

import asyncio
from dataclasses import replace
import logging
import sqlite3
from pathlib import Path

from box_agent.memory import memory_identity, scoped_memory_dir
from box_agent.session_log import SessionLog, run_session_io

from .attribution import fact_owner
from .config import SelfEvolveConfig
from .consolidator import ObservationConsolidator
from .extractor import FactExtractor, UtilityModel
from .log_reader import InvalidSource, LogReader
from .models import PROMPT_VERSION, EvidenceRejected, Scope, digest
from .qa_context import error_windows
from .records import LocalRecords
from .skill_documents import SkillDocuments, bind_documents
from .store import ExperienceStore

_log = logging.getLogger(__name__)


class ExperienceRuntime:
    def __init__(self, context, *, resources=None, conditions=None, project_id=None):
        self.context, self.resources = context, resources
        self.config = SelfEvolveConfig.for_session(context)
        self.scope = self.current_scope()
        settings = context.config.agent
        if self.config.state_dir:
            self.directory = Path(self.config.state_dir).expanduser() / self.scope.key
        else:
            self.directory = Path(scoped_memory_dir(settings.memory_dir, self.scope.tenant,
                                                    self.scope.user)).expanduser() / "self_evolve"
        self.conditions = dict(conditions or {})
        if project_id:
            self.conditions["project"] = project_id
        if any(not isinstance(k, str) or not isinstance(v, str) for k, v in self.conditions.items()):
            raise ValueError("trusted conditions must be string pairs")
        self.reader = LogReader(self.scope)
        self.store = self.records = self.documents = self.model = None
        self.source_loader = self.skill_loader = None
        self._timer = self._worker = None
        self._wake = False
        self._collect_on_start = True
        self._start_lock = asyncio.Lock()
        self._closing = False

    def current_scope(self) -> Scope:
        settings, options = self.context.config.agent, self.context.options
        return Scope(*memory_identity(
            options.memory_tenant_id if options.memory_tenant_id is not None else settings.memory_tenant_id,
            options.memory_user_id if options.memory_user_id is not None else settings.memory_user_id))

    def enabled(self) -> bool:
        return (not self._closing and self.config.enabled and self.current_scope() == self.scope
                and (self.context.config.plugins.get("self_evolve") or {}).get("enabled", False))

    def diagnose(self, stage, error):
        code = getattr(error, "code", type(error).__name__)
        self.context.emit("self_evolve.degraded", stage=stage, reason=code)
        _log.warning("self_evolve %s (%s)", stage, code)
        return code

    async def prepare(self) -> None:
        """Install a session-owned reader before the native Agent is constructed."""
        if not self.enabled():
            return
        resources = self.resources
        if self.context.host.session_log is None:
            log = await run_session_io(SessionLog.create, self.directory / "sessions",
                                       session_id=self.context.session_key, cwd=self.context.workspace,
                                       origin="self-evolve-sdk")
            self.context.host = replace(self.context.host, session_log=log)
            resources.cleanup.push_async_callback(run_session_io, log.close)
        runtime = resources.state.get("skill_runtime")
        self.source_loader = runtime.loader if runtime is not None else resources.skill_loader
        if await self.start(resources.llm_client, resources.context.host.session_log):
            self.skill_loader = await bind_documents(resources, self.documents, self.enabled)

    async def start(self, llm, log=None) -> bool:
        if not self.enabled() or (log is not None and log.header.get("parentSession")):
            return False
        async with self._start_lock:
            if self.store is None:
                try:
                    store = await run_session_io(ExperienceStore, self.directory / "local-learning.sqlite3", self.scope)
                except (OSError, sqlite3.Error, ValueError) as error:
                    self.diagnose("storage", error)
                    return False
                self.store = store
                self.records = LocalRecords(self.directory / "records")
                self.documents = SkillDocuments(self.directory / "skill-documents", self.records, self.store)
                self.model = UtilityModel(llm, self.config)
                await self._sync_safely()
                self._timer = asyncio.create_task(self._periodic_sync(), name="self-evolve-skill-sync")
                self.wake_worker()
            if log is not None:
                await run_session_io(self.store.watch, Path(log.path).resolve())
        return True

    async def sync_skills(self) -> int:
        async with self.store.user_lock("publication"):
            try:
                changed = await run_session_io(self.documents.sync, self.source_loader)
            finally:
                if self.skill_loader is not None:
                    await run_session_io(self.skill_loader.refresh)
        if changed:
            self.context.emit("self_evolve.skills_updated", files=changed)
        return changed

    async def _sync_safely(self):
        try:
            await self.sync_skills()
        except Exception as error:
            self.diagnose("skill_sync", error)

    async def _periodic_sync(self):
        while True:
            await asyncio.sleep(self.config.skill_sync_interval_seconds)
            if self.enabled():
                await self._sync_safely()
                self.wake_worker()

    async def collect_registered(self) -> None:
        for path in await run_session_io(self.store.sources):
            try:
                await run_session_io(self.reader.collect, path, self.store)
            except (OSError, InvalidSource, ValueError) as error:
                self.diagnose("collect", error)

    async def enqueue_closed(self, path: str | Path) -> None:
        try:
            await run_session_io(self.reader.collect, str(Path(path).resolve()), self.store)
            self.wake_worker()
        except Exception as error:
            self.diagnose("enqueue", error)

    def wake_worker(self) -> None:
        self._wake = True
        if self._worker is None or self._worker.done():
            self._worker = asyncio.create_task(self._work(), name="self-evolve-qa-queue")

    async def _work(self):
        try:
            while self._wake and self.enabled():
                self._wake = False
                if self._collect_on_start:
                    await self.collect_registered()
                    self._collect_on_start = False
                await self.recover()
        except Exception as error:
            self.diagnose("worker", error)

    async def recover(self) -> None:
        from .lifecycle import MemoryLifecycle

        lifecycle = MemoryLifecycle(self)
        await lifecycle.recover()
        while self.enabled():
            async with self.store.user_lock():
                if await run_session_io(self.store.pending_forget):
                    return
                job = await run_session_io(self.store.next_job)
                if job is None:
                    return
                await self._learn_job(job)
            await asyncio.sleep(0)

    async def _learn_job(self, job):
        qa = job["qa_id"]
        if await run_session_io(self.store.blocked, "qa", qa):
            await run_session_io(self.store.checkpoint, qa, state="redacted", snapshot=None, progress={})
            return
        try:
            turn = await run_session_io(self.reader.read_job, job["locator"])
            facts = await self.extract_windows(job, turn)
            results = await ObservationConsolidator(self.records, self.model, self.store).process(job, facts)
            summary = {"fact_ids": [f["fact_id"] for f in facts], "observations_saved": len(results),
                       "error_windows": job["progress"]["error_windows"], "prompt_version": PROMPT_VERSION,
                       "unknown_call_ids": job["progress"]["unknown_call_ids"],
                       "result_refs": results}
            await run_session_io(self.store.checkpoint, qa, state="completed", attempts=job["attempts"] + 1,
                                 progress=summary, snapshot=None, error=None)
            self.context.emit("self_evolve.qa_completed", qa_id=qa, facts=len(facts),
                              observation_operations=len(results))
        except Exception as error:
            if getattr(error, "code", None) == "forget_barrier_pending":
                await run_session_io(self.store.checkpoint, qa, state="pending", error=error.code)
                return
            if isinstance(error, (OSError, sqlite3.Error)) and "commits" in job["progress"]:
                # A rename may already have succeeded. Keep the prepared transaction
                # at the head until storage is available on a later wake or restart.
                await run_session_io(self.store.checkpoint, qa, state="committing", error=type(error).__name__)
                raise
            attempts = job["attempts"] + 1
            terminal = attempts >= 3 or isinstance(error, InvalidSource)
            code = self.diagnose("learn", error)
            await run_session_io(self.store.checkpoint, qa, state="failed" if terminal else "pending",
                                 attempts=attempts, error=code)

    async def extract_windows(self, job, turn, *, identity=None):
        windows, unknown = error_windows(turn)
        progress = job["progress"]
        progress["unknown_call_ids"] = unknown
        completed = progress.setdefault("error_windows", {})
        facts = list(job["snapshot"] or ())
        for window in windows:
            if window.window_id in completed:
                continue
            extractor = FactExtractor(self.model)
            new_facts = await extractor.extract(window, extraction_id=identity)
            await run_session_io(self.reader.validate_job, turn.job)
            facts.extend(new_facts)
            fact_ids = [f["fact_id"] for f in new_facts]
            completed[window.window_id] = {**window.record(), "fact_ids": fact_ids, "input": extractor.input_profile}
            await run_session_io(self.store.checkpoint_learning, job, snapshot=facts, progress=progress,
                                 state="extracting")
            self.context.emit("self_evolve.extracted", qa_id=job["qa_id"], window_id=window.window_id,
                              fact_ids=fact_ids, input_profile=extractor.input_profile)
        return facts

    async def reextract_facts(self, source_qa_id: str, *, identity: str) -> list[dict]:
        async with self.store.user_lock():
            source = await run_session_io(self.store.job, source_qa_id)
            if not source or self.store.blocked("qa", source_qa_id):
                raise EvidenceRejected("correction_source_unavailable")
            key = "reextract:" + digest(source_qa_id, identity)
            job = self.store.workflow(key) or {"qa_id": source_qa_id, "workflow_key": key,
                                               "snapshot": None, "progress": {}}
            if job.get("state") == "completed":
                saved = []
                for entry in job["progress"]["saved"]:
                    doc = await run_session_io(self.records.load, entry["skill"])
                    saved.extend(doc["facts"][fid] for fid in entry["fact_ids"])
                return saved
            turn = await run_session_io(self.reader.read_job, source["locator"])
            facts = await self.extract_windows(job, turn, identity=identity)
            groups = {}
            for fact in facts:
                owner = fact_owner(fact)
                groups.setdefault(owner.name if owner else None, []).append(fact)
            for skill, group in groups.items():
                await run_session_io(self.records.commit, skill, group, [], self.store)
            saved = [{"skill": name, "fact_ids": [f["fact_id"] for f in group]} for name, group in groups.items()]
            await run_session_io(self.store.checkpoint_learning, job, state="completed", snapshot=None,
                                 progress={"saved": saved})
            return [{**fact, "status": "active"} for fact in facts]

    async def disable(self, observation_id, reason, *, identity):
        from .lifecycle import MemoryLifecycle
        return await MemoryLifecycle(self).disable(observation_id, reason, identity=identity)

    async def invalidate(self, fact_ids, reason, *, identity, replacement_fact_ids=()):
        from .lifecycle import MemoryLifecycle
        return await MemoryLifecycle(self).invalidate(fact_ids, reason, identity=identity,
                                                     replacement_fact_ids=replacement_fact_ids)

    async def correct_fact(self, fact_id, *, replacement_fact_ids=(), reason, identity):
        return await self.invalidate([fact_id], reason, identity=identity, replacement_fact_ids=replacement_fact_ids)

    async def forget(self, targets, *, identity, coverage_confirmed=False, source_cleanup=None):
        from .lifecycle import MemoryLifecycle
        return await MemoryLifecycle(self).forget(targets, identity=identity, coverage_confirmed=coverage_confirmed,
                                                 source_cleanup=source_cleanup)

    async def drain(self) -> None:
        if self._worker is not None:
            await asyncio.shield(self._worker)

    async def aclose(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            await asyncio.gather(self._timer, return_exceptions=True)
        try:
            await asyncio.wait_for(self.drain(), self.config.shutdown_timeout_seconds)
        except asyncio.TimeoutError:
            self._worker.cancel()
            await asyncio.gather(self._worker, return_exceptions=True)
        finally:
            self._closing = True
