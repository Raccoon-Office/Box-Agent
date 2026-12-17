"""Local, per-user closed-QA learning queue and Skill publication."""

from __future__ import annotations

import asyncio
from dataclasses import replace
import logging
import sqlite3
from pathlib import Path
import weakref

from box_agent.image_store import SessionImageStore
from box_agent.memory import memory_identity, scoped_memory_dir
from box_agent.session_log import SessionLog, run_session_io
from box_agent.tools.skill_loader import SkillLoader

from .attribution import fact_owner
from .background import LearningManager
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
_DISABLED = SelfEvolveConfig()


class ExperienceRuntime:
    def __init__(self, context, *, resources=None, manager=None, conditions=None, project_id=None):
        self.context, self.resources = context, resources
        self.config = SelfEvolveConfig.for_session(context)
        header = getattr(context.host.session_log, "header", {})
        self._main_session = not context.options.utility and not header.get("parentSession")
        self._qa_config = self.config
        self.submitting_qa = False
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
        self.documents = SkillDocuments(self.directory / "skill-documents")
        self.store = self.records = self.model = None
        self.source_loader = self.skill_loader = None
        self._manager = manager if manager is not None else LearningManager()
        # A standalone Python session disposes its private plugin host on close,
        # even though the application's event loop can keep running.
        self._standalone = manager is None or (context.owns_plugin_runtime and context.options.profile == "python")
        self._worker = None
        self._start_lock = asyncio.Lock()
        self._closing = False

    def current_scope(self) -> Scope:
        settings, options = self.context.config.agent, self.context.options
        return Scope(*memory_identity(
            options.memory_tenant_id if options.memory_tenant_id is not None else settings.memory_tenant_id,
            options.memory_user_id if options.memory_user_id is not None else settings.memory_user_id))

    def qa_settings(self) -> SelfEvolveConfig:
        # Only identity and lifecycle can invalidate the submitted QA mid-run.
        if not self._main_session or self._closing or self.current_scope() != self.scope:
            return _DISABLED
        return self._qa_config

    def enabled(self) -> bool:
        """Whether this QA has either experience capability enabled."""
        settings = self.qa_settings()
        return settings.learn or settings.use_experience

    @property
    def learning(self) -> bool:
        return self._worker is not None and self._worker.active and self.qa_settings().learn

    def diagnose(self, stage, error):
        code = getattr(error, "code", type(error).__name__)
        self.context.emit("self_evolve.degraded", stage=stage, reason=code)
        _log.warning("self_evolve %s (%s)", stage, code)
        return code

    async def prepare(self) -> None:
        """Install a session-owned reader before the native Agent is constructed."""
        if not self._main_session:
            return
        resources = self.resources
        runtime = resources.state.get("skill_runtime")
        self.source_loader = runtime.loader if runtime is not None else resources.skill_loader
        # ACP can override either default on the very first prompt, including
        # opting out of a configured learning session before it touches storage.
        if not self.enabled() or self.context.options.profile == "acp":
            return
        try:
            if self.qa_settings().learn:
                if self.context.host.session_log is None:
                    await self._create_log()
                # Keep management operations available before the first submission.
                await self._open_storage(resources.llm_client)
            self.skill_loader = await bind_documents(resources, self.documents, self.qa_settings)
        except Exception as error:
            self.diagnose("prepare", error)

    async def _create_log(self) -> SessionLog:
        log = await run_session_io(SessionLog.create, self.directory / "sessions",
                                   session_id=self.context.session_key, cwd=self.context.workspace,
                                   origin="self-evolve-sdk")
        self.context.host = replace(self.context.host, session_log=log)
        self.resources.cleanup.push_async_callback(run_session_io, log.close)
        return log

    @staticmethod
    def _attach_log(agent, log: SessionLog) -> None:
        """Adopt an initially unlogged SDK session before its first learning turn."""
        log.bind_tool_interface_version(agent.tool_interface_version)
        images = agent.image_context
        target = SessionImageStore(log.path.parent / "images")
        refs = {ref["imageId"]: ref for ref in images.images}
        for message in agent.messages[1:]:
            attached = [refs[key] for key in message._image_ids if key in refs]
            if not attached:
                continue
            for ref in attached:
                if ref.get("contentRef"):
                    try:
                        target.persist_block(images.store.load_block(ref))
                    except ValueError:
                        _log.warning("Session image unavailable while enabling learning")
            log.queue_message_images(message, attached)
        log.append_unlogged_messages(agent.messages[1:], turn=log.next_turn_number(), step=None)
        log.flush()
        images.store = target
        images.session_log = log
        agent.skill_runtime.session_log = log
        agent.session_log = log

    async def _open_storage(self, llm) -> bool:
        if self.store is None:
            try:
                self._submissions = await run_session_io(
                    ExperienceStore, self.directory / "local-learning.sqlite3", self.scope, busy_timeout=0.1,
                )
                self.store = self._submissions.background_view()
            except (OSError, sqlite3.Error, ValueError) as error:
                self.diagnose("storage", error)
                return False
            self.records = LocalRecords(self.directory / "records")
        if llm is not None:
            self.model = UtilityModel(llm, self.config)
        return True

    async def begin_qa(self, agent, llm, settings: SelfEvolveConfig) -> None:
        """Apply a frozen choice before materializing this QA's Skill references."""
        if not self._main_session:
            return
        self._qa_config = settings
        if not self.qa_settings().learn:
            self._stop_learning()
        try:
            if self.enabled() and self.source_loader is not None and self.skill_loader is None:
                self.skill_loader = await bind_documents(
                    self.resources, self.documents, self.qa_settings, agent=agent,
                )
            elif self.skill_loader is not None and self.qa_settings().use_experience:
                # Read only already published documents. A concurrent sync may still be running.
                await run_session_io(self.skill_loader.refresh)
            if self.qa_settings().learn:
                log = agent.session_log
                if log is None:
                    log = self.context.host.session_log or await self._create_log()
                    await run_session_io(self._attach_log, agent, log)
                # ACP can still change providers after input preparation.
                if self.context.options.profile != "acp":
                    await self.start(llm, log)
        except Exception as error:
            self.diagnose("begin_qa", error)

    async def start(self, llm, log=None) -> str | None:
        if not self.qa_settings().learn or (log is not None and log.header.get("parentSession")):
            return None
        async with self._start_lock:
            if self.learning and self._worker.matches(llm):
                return self._worker.queue.route
            if not await self._open_storage(llm):
                return None
            if log is not None:
                await run_session_io(self._submissions.watch, Path(log.path).resolve())
            self._stop_learning()
            queue = LearningQueue(self)
            if isinstance(self.source_loader, SkillLoader):
                queue.source_loader = self.source_loader.detached_copy()
            self._worker = self._manager.start(queue, llm, self.config)
            return queue.route

    async def sync_skills(self) -> int:
        if self.store is None:
            return 0
        try:
            return await LearningQueue(self).sync_skills()
        finally:
            if self.skill_loader is not None:
                await run_session_io(self.skill_loader.refresh)

    async def enqueue_closed(self, path: str | Path) -> None:
        # The log is registered before the turn starts. Its durable closure
        # can be collected off the prompt path, including after a restart.
        try:
            if isinstance(self.source_loader, SkillLoader):
                self._worker.queue.source_loader = self.source_loader.detached_copy()
        except Exception as error:
            self.diagnose("catalog", error)
        self._worker.wake(path=str(path))

    async def reextract_facts(self, source_qa_id: str, *, identity: str) -> list[dict]:
        if not self.qa_settings().learn or self.model is None:
            raise EvidenceRejected("learning_unavailable")
        async with self.store.user_lock():
            source = await run_session_io(self.store.job, source_qa_id)
            if not source or await run_session_io(self.store.blocked, "qa", source_qa_id):
                raise EvidenceRejected("correction_source_unavailable")
            worker = self._worker
            if (not self.learning or not worker.matches(self.model.llm) or worker.queue.model is None
                    or source["locator"].get("learning_route") != worker.queue.route):
                raise EvidenceRejected("learning_route_unavailable")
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
            facts = await worker.queue.extract_windows(job, turn, identity=identity)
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

    async def _management(self):
        from .lifecycle import MemoryLifecycle

        # Reading published experience alone should not create a journal or start learning.
        async with self._start_lock:
            if not self.enabled() or not await self._open_storage(None):
                raise EvidenceRejected("experience_management_unavailable")
        return MemoryLifecycle(self)

    async def disable(self, observation_id, reason, *, identity):
        lifecycle = await self._management()
        return await lifecycle.disable(observation_id, reason, identity=identity)

    async def invalidate(self, fact_ids, reason, *, identity, replacement_fact_ids=()):
        lifecycle = await self._management()
        return await lifecycle.invalidate(fact_ids, reason, identity=identity,
                                          replacement_fact_ids=replacement_fact_ids)

    async def correct_fact(self, fact_id, *, replacement_fact_ids=(), reason, identity):
        return await self.invalidate([fact_id], reason, identity=identity, replacement_fact_ids=replacement_fact_ids)

    async def forget(self, targets, *, identity, coverage_confirmed=False, source_cleanup=None):
        lifecycle = await self._management()
        return await lifecycle.forget(targets, identity=identity, coverage_confirmed=coverage_confirmed,
                                      source_cleanup=source_cleanup)

    async def drain(self) -> None:
        """Explicit barrier for callers that need completed records."""
        if self._worker is not None:
            await self._worker.drain()

    def _stop_learning(self) -> None:
        if self._worker is not None and self._worker.active:
            self._worker.finish()
            if self._standalone:
                self._manager.detach(self._worker)

    async def aclose(self) -> None:
        self._closing = True
        self._stop_learning()


class LearningQueue:
    """Storage and learning operations that can outlive the originating session."""

    def __init__(self, runtime: ExperienceRuntime, model=None):
        self.store, self.records = runtime.store, runtime.records
        self.reader, self.documents = runtime.reader, runtime.documents
        # Use the native catalog, never the session's settings-bound UserSkillLoader.
        self.source_loader = runtime.source_loader
        self.model = model
        self.route = None
        self._owner = weakref.ref(runtime)

    def emit(self, event, **data):
        owner = self._owner()
        if owner is not None and not owner._closing:
            owner.context.emit(event, **data)

    def diagnose(self, stage, error):
        code = getattr(error, "code", type(error).__name__)
        self.emit("self_evolve.degraded", stage=stage, reason=code)
        _log.warning("self_evolve %s (%s)", stage, code)
        return code

    async def publish(self, skills: set[str] | None = None) -> None:
        # Publication is recoverable from JSON. Never retry completed model work on a write failure.
        try:
            await self.sync_skills(skills)
        except Exception as error:
            self.diagnose("skill_sync", error)

    async def sync_skills(self, skills: set[str] | None = None) -> int:
        async with self.store.user_lock("publication"):
            changed = await run_session_io(self.documents.sync, self.source_loader, self.records, self.store, skills)
        if changed:
            self.emit("self_evolve.skills_updated", files=changed)
        return changed

    async def collect_registered(self, paths=None) -> None:
        if paths is None:
            paths = await run_session_io(self.store.sources)
        for path in paths:
            try:
                await run_session_io(self.reader.collect, path, self.store)
            except (OSError, InvalidSource, ValueError) as error:
                self.diagnose("collect", error)

    async def recover(self) -> None:
        from .lifecycle import MemoryLifecycle

        lifecycle = MemoryLifecycle(self)
        await lifecycle.recover()
        while True:
            async with self.store.user_lock():
                if await run_session_io(self.store.pending_forget):
                    return
                job = await run_session_io(self.store.next_job, self.route)
                if job is None:
                    return
                summary = await self._learn_job(job)
            if summary is not None:
                changed_skills = {entry["skill"] for entry in job["progress"]["commits"]
                                  if entry["skill"] and entry["operations"]}
                if changed_skills:
                    await self.publish(changed_skills)
                self.emit("self_evolve.qa_completed", qa_id=job["qa_id"], facts=len(summary["fact_ids"]),
                          observation_operations=summary["observations_saved"])
            await asyncio.sleep(0)

    async def _learn_job(self, job) -> dict | None:
        qa = job["qa_id"]
        if await run_session_io(self.store.blocked, "qa", qa):
            await run_session_io(self.store.checkpoint, qa, state="redacted", snapshot=None, progress={})
            return
        try:
            if job["state"] == "committing":
                # Decisions are already durable. Resume only local writes,
                # without reopening evidence or calling a different model.
                if "commits" not in job["progress"]:
                    raise InvalidSource("missing prepared operations")
                facts = job["snapshot"] or []
            else:
                turn = await run_session_io(self.reader.read_job, job["locator"])
                facts = await self.extract_windows(job, turn)
            results = await ObservationConsolidator(self.records, self.model, self.store).process(job, facts)
            summary = {"fact_ids": [f["fact_id"] for f in facts], "observations_saved": len(results),
                       "error_windows": job["progress"]["error_windows"], "prompt_version": PROMPT_VERSION,
                       "unknown_call_ids": job["progress"]["unknown_call_ids"],
                       "result_refs": results}
            await run_session_io(self.store.checkpoint, qa, state="completed", attempts=job["attempts"] + 1,
                                 progress=summary, snapshot=None, error=None)
            return summary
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
            self.emit("self_evolve.extracted", qa_id=job["qa_id"], window_id=window.window_id,
                              fact_ids=fact_ids, input_profile=extractor.input_profile)
        return facts
