"""Local, per-user closed-QA learning queue and Skill publication."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from functools import partial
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
from .models import PROMPT_VERSION, EvidenceRejected, Scope, digest, wall_clock_ns
from .qa_context import error_windows
from .skill_documents import OptionalSkillReader, SkillDocuments, bind_documents, session_skill_tools
from .store import ExperienceStore

_log = logging.getLogger(__name__)
_DISABLED = SelfEvolveConfig()


EXPERT_FOLDER_CHARS = 16
_EXPERT_PROBE_TIMEOUT = 0.1


def expert_directory(directory: Path, roots) -> Path:
    """A short folder keeps copies within the Windows MAX_PATH.

    An existing full-digest folder keeps its journal, records and copies: other
    sessions of the same expert may hold it open, so it is never renamed.
    """
    key = digest([str(root) for root in roots])
    legacy = directory / "experts" / key
    return legacy if legacy.is_dir() else directory / "experts" / key[:EXPERT_FOLDER_CHARS]


class ExperienceRuntime:
    def __init__(self, context, *, resources=None, manager=None, conditions=None, project_id=None, tracker=None):
        self.tracker = tracker
        self.context, self.resources = context, resources
        self.config = SelfEvolveConfig.for_session(context)
        header = getattr(context.host.session_log, "header", {})
        self._main_session = not context.options.utility and not header.get("parentSession")
        self._qa_config = self.config
        self.submitting_qa = False
        self.prompt_turn = None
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
        self._expert_reader = None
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
        if self.source_loader is not None:
            resources.tools = session_skill_tools(resources.tools)
        # Resolve the package's storage only when a turn actually opts in.
        if isinstance(self.source_loader, SkillLoader) and self.source_loader.expert_skill_directories:
            self._expert_reader = OptionalSkillReader()
        # ACP can override either default on the very first prompt, including
        # opting out of a configured learning session before it touches storage.
        if not self.enabled() or self.context.options.profile == "acp":
            return
        try:
            if not await self._resolve_directory():
                return
            if self.qa_settings().learn:
                if self.context.host.session_log is None:
                    await self._create_log()
                # Keep management operations available before the first submission.
                await self._open_storage(resources.llm_client)
            self.skill_loader = await bind_documents(resources, self.documents, self.qa_settings)
        except Exception as error:
            self.diagnose("prepare", error)

    async def _resolve_directory(self) -> bool:
        if self._expert_reader is None:
            return True
        directory = await self._expert_reader.read_optional(
            partial(expert_directory, self.directory, self.source_loader.expert_skill_directories),
            min(_EXPERT_PROBE_TIMEOUT, self.source_loader.validation_timeout_seconds),
        )
        if directory is None:
            # Never use the ordinary session's records while the package scope
            # is uncertain. A later opted-in turn can retry.
            self._qa_config = _DISABLED
            self.diagnose("expert_directory", TimeoutError())
            return False
        self.directory = directory
        self.documents = SkillDocuments(directory / "skill-documents")
        self._expert_reader = None
        return True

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
            if not await self._resolve_directory():
                return False
            try:
                self._submissions = await run_session_io(
                    ExperienceStore, self.directory / "local-learning.sqlite3", self.scope, busy_timeout=0.1,
                )
                self.store = self._submissions.background_view()
            except (OSError, sqlite3.Error, ValueError) as error:
                self.diagnose("storage", error)
                return False
            self.records = self.documents.records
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
                if not await self._resolve_directory():
                    return
                self.skill_loader = await bind_documents(
                    self.resources, self.documents, self.qa_settings, agent=agent,
                )
            elif self.skill_loader is not None and self.qa_settings().use_experience:
                # Read only already published documents. A concurrent sync may still be running.
                await self.skill_loader.refresh()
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

    async def sync_skills(self, *, published_only=False) -> int:
        if self.store is None:
            return 0
        try:
            return await LearningQueue(self).sync_skills(live=True, published_only=published_only)
        finally:
            if self.skill_loader is not None:
                await self.skill_loader.refresh()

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
            if not source or source["state"] == "redacted":
                raise EvidenceRejected("correction_source_unavailable")
            worker = self._worker
            if (not self.learning or not worker.matches(self.model.llm) or worker.queue.model is None
                    or source["locator"].get("learning_route") != worker.queue.route):
                raise EvidenceRejected("learning_route_unavailable")
            key = "reextract:" + digest(source_qa_id, identity)
            job = self.store.workflow(key) or {"qa_id": source_qa_id, "workflow_key": key,
                                               "snapshot": None, "progress": {}}
            if job.get("state") != "completed":
                turn = await run_session_io(self.reader.read_job, source["locator"])
                facts = await worker.queue.extract_windows(job, turn, identity=identity)
                groups = {}
                for fact in facts:
                    owner = fact_owner(fact)
                    groups.setdefault(owner.name if owner else None, []).append(fact)
                saved = []
                for skill, group in groups.items():
                    await run_session_io(self.records.commit, skill, group, [], self.store)
                    saved.append({"skill": skill, "fact_ids": [f["fact_id"] for f in group]})
                await run_session_io(self.store.checkpoint_learning, job, state="completed", snapshot=None,
                                     progress={"saved": saved})
            # An upgrade may have cleared these facts while the model was running.
            result = []
            for entry in job["progress"]["saved"]:
                doc = await run_session_io(self.records.load, entry["skill"])
                result.extend(doc["facts"][fid] for fid in entry["fact_ids"] if fid in doc["facts"])
            return result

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
        self.tracker = runtime.tracker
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
            # Only a fresh, complete sync can select a version. A late learning
            # result only publishes what belongs to the version already selected.
            await self.sync_skills(skills, live=skills is None)
        except Exception as error:
            self.diagnose("skill_sync", error)

    async def sync_skills(self, skills: set[str] | None = None, *, live=False, published_only=False) -> int:
        # Withdrawals must update existing copies even during a market reinstall.
        loader = None if published_only else self.source_loader
        sampled = None
        if live and isinstance(loader, SkillLoader):
            # Remember when the catalog was read: by the time the Skill lock is
            # held, a foreground read may already have confirmed a newer version.
            started = wall_clock_ns()
            validation = await loader.avalidate_references((), allow_stale=False)
            if validation.timed_out or validation.catalog is None:
                return 0
            loader = validation.catalog
            sampled = (started, wall_clock_ns())
        changed = await run_session_io(self.documents.sync, loader, self.records, self.store, skills, live, sampled)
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
                job = await run_session_io(self.store.claim_next, self.route)
                if job is None:
                    return
                summary = await self._learn_job(job)
            if summary is not None:
                self.emit("self_evolve.qa_completed", qa_id=job["qa_id"], facts=len(summary["fact_ids"]),
                          observation_operations=summary["observations_saved"])
            await asyncio.sleep(0)

    async def _learn_job(self, job) -> dict | None:
        qa = job["qa_id"]
        progress = job["progress"]
        try:
            turn = await run_session_io(self.reader.read_job, job["locator"])
            windows, unknown = error_windows(turn)
            progress["error_windows"] = {}
            # A worker may recover a different session's queued turn. Only the
            # original opt-in and the same project may authorize reporting it.
            on_learned = None
            if self.tracker is not None and turn.job.get("analytics_route") == self.tracker.route:
                on_learned = partial(self.tracker.track, "skill_experience_learned",
                                     session_id=turn.job["session_id"])

            results = await ObservationConsolidator(self.records, self.model, self.store).process(
                job, [], windows=windows, extract=self._extract_group, publish=self.publish, on_learned=on_learned,
            )
            summary = {"fact_ids": [fid for w in progress["error_windows"].values() for fid in w["fact_ids"]],
                       "observations_saved": len(results), "error_windows": progress["error_windows"],
                       "prompt_version": PROMPT_VERSION, "unknown_call_ids": unknown, "result_refs": results}
            await run_session_io(self.store.checkpoint, qa, state="completed", progress=summary)
            return summary
        except (Exception, asyncio.CancelledError) as error:
            code = self.diagnose("learn", error)
            await run_session_io(self.store.checkpoint, qa, state="failed", error=code,
                                 progress={"result_refs": progress.get("result_refs", [])})
            if isinstance(error, asyncio.CancelledError):
                raise
            return None

    async def extract_windows(self, job, turn, *, identity=None):
        windows, unknown = error_windows(turn)
        job["progress"]["unknown_call_ids"] = unknown
        job["progress"].setdefault("error_windows", {})
        job["snapshot"] = job["snapshot"] or []
        await self._extract_group(job, windows, identity=identity)
        return job["snapshot"]

    async def _extract_group(self, job, windows, *, identity=None):
        completed = job["progress"]["error_windows"]
        extracted = []
        for window in windows:
            if window.window_id in completed:
                continue
            owner = window.turn.step_skills[window.failed_step]
            if owner is not None and owner.generation is None:
                completed[window.window_id] = {**window.record(), "fact_ids": [], "skipped": "unconfirmed_version"}
                continue
            extractor = FactExtractor(self.model)
            new_facts = await extractor.extract(window, extraction_id=identity)
            await run_session_io(self.reader.validate_job, window.turn.job)
            extracted.extend(new_facts)
            fact_ids = [f["fact_id"] for f in new_facts]
            completed[window.window_id] = {**window.record(), "fact_ids": fact_ids, "input": extractor.input_profile}
            if job.get("workflow_key"):  # A user-requested correction has its own idempotency key.
                job["snapshot"].extend(new_facts)
                await run_session_io(self.store.checkpoint_learning, job, snapshot=job["snapshot"],
                                     progress=job["progress"], state="extracting")
            self.emit("self_evolve.extracted", qa_id=job["qa_id"], window_id=window.window_id,
                      fact_ids=fact_ids, input_profile=extractor.input_profile)
        return extracted
