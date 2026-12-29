"""Session-owned dispatch, live controls and serial root replies for orchestrator mode."""
from __future__ import annotations

import asyncio
import contextvars
import hashlib
import json
import logging
import math
from contextlib import nullcontext
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable
from uuid import uuid4

from .agent_profiles import Role, display_text, task_title
from .api import ControlCommand, ControlCommandKind
from .llm.worker_models import WorkerModels
from .orchestration_run import Conversation
from .run_control import PermissionBroker
from .schema import Message
from .session_log import SessionLog, run_session_io
from .tools.base import Tool, ToolInvocationContext, ToolResult
from .tools.delegated_budget import DelegatedBudget, bind_budgets
from .tools.delegation_store import DEFAULT_DETAIL_PAGE_CHARS, DelegationStore, Dispatch, now
from .tools.delegations import failure, reply
from .tools.jobs import BackgroundJobLimitError, BackgroundJobRegistry

if TYPE_CHECKING:
    from .config import Config
    from .env_context import EnvContext
    from .tools.runtime import SkillRuntimeContext
    from .tools.skill_loader import SkillLoader

_log = logging.getLogger(__name__)
_BRANCH_CLOSE_TIMEOUT = 10.0


def _validate_limits(budget: int | None, batch_timeout: float | None) -> tuple[int | None, float | None]:
    if budget is not None and (type(budget) is not int or budget < 1):
        raise ValueError("budget must be a positive integer or None")
    if batch_timeout is not None:
        if type(batch_timeout) is not int and (type(batch_timeout) is not float or not math.isfinite(batch_timeout)):
            raise ValueError("batch_timeout must be a finite number or None")
        if batch_timeout <= 0:
            batch_timeout = None
    return budget, batch_timeout


def orchestration_limits(
    config: Config, *, budget: int | None = None, batch_timeout: float | None = None,
) -> tuple[int | None, float | None]:
    """Honor caller overrides and explicit configuration without inheriting Classic defaults."""
    general, settings = config.tool_limits.general, config.agent
    if budget is None and "max_delegated_tool_calls" in general.model_fields_set:
        budget = general.max_delegated_tool_calls
    if batch_timeout is None and "parallel_tool_timeout_seconds" in settings.model_fields_set:
        batch_timeout = settings.parallel_tool_timeout_seconds
    return _validate_limits(budget, batch_timeout)


@dataclass
class Reply:
    request_id: str
    text: str
    success: bool
    dispatches: tuple[str, ...] = ()  # Completed dispatches reported to this turn.
    artifacts: list[dict[str, Any]] = field(default_factory=list)
    ack_body: str | None = None
    accepted: tuple[str, ...] = ()  # New or resumed dispatches registered by this turn.


@dataclass
class Branch:
    scope: Conversation
    done: asyncio.Future
    job: Any = None


class OrchestrationSession:
    """One root writer and a runtime job table independent of short model turns."""

    def __init__(
        self, *, models: WorkerModels, catalog: dict[str, Tool], workspace: str | Path,
        log: SessionLog | None = None, grant_store=None, interactive: bool = True,
        capacity: int = 8, max_steps: int | None = None, budget: int | None = None, tool_limits=None,
        batch_timeout: float | None = None, token_limit: int = 113400,
        detail_page_chars: int = DEFAULT_DETAIL_PAGE_CHARS,
        config: Config | None = None, skill_loader: SkillLoader | None = None,
        skill_runtime_context: SkillRuntimeContext | None = None, env_context: EnvContext | None = None,
        hooks: list[Any] | None = None, plugins: tuple[Any, ...] = (),
        auto_ack_dispatches: bool = True,
        on_state: Callable[[str, dict], None] | None = None,
    ) -> None:
        if type(detail_page_chars) is not int or detail_page_chars < 1:
            raise ValueError("detail_page_chars must be a positive integer")
        self.detail_page_chars = detail_page_chars
        self.config, self.skill_loader = config, skill_loader
        self.skill_runtime_context, self.env_context = skill_runtime_context, env_context
        self.models, self.catalog = models, catalog
        self.hooks, self.plugins = hooks, plugins
        self.auto_ack_dispatches = auto_ack_dispatches
        self.workspace = Path(workspace).resolve()
        self.log = log
        self.store = DelegationStore(log)
        self._unsaved_results: set[str] = set()
        self.capacity = max(1, capacity)
        self.interactive, self.grant_store = interactive, grant_store
        self.max_steps, self.tool_limits = max_steps, tool_limits
        self.budget, self.batch_timeout = _validate_limits(budget, batch_timeout)
        self.token_limit = token_limit
        self.registry = BackgroundJobRegistry(owner_id=uuid4().hex, max_concurrent_jobs=self.capacity)
        self.branches: dict[str, Branch] = {}
        self.brokers: dict[str, PermissionBroker] = {}
        self.approvals: dict[str, dict] = {}
        self.histories: dict[str, list[Message]] = {}
        self.inbox = asyncio.Queue()
        self._batch: list[Dispatch] | None = None
        self.replies: asyncio.Queue[Reply] = asyncio.Queue()
        self._requests: dict[str, asyncio.Future] = {}
        self._request_budgets: dict[str, tuple[DelegatedBudget, ...]] = {}
        self._idle = asyncio.Event()
        self._idle.set()
        self._dispatch_lock = asyncio.Lock()
        self._reader = self._watcher = None
        self.root: Conversation | None = None
        self.closed = False
        self.on_state = on_state

    async def __aenter__(self):
        await self.start()
        return self

    async def __aexit__(self, *_):
        await self.aclose()

    def emit(self, kind: str, data: dict) -> None:
        if self.on_state:
            try:
                self.on_state(kind, data)
            except Exception:
                _log.exception("Orchestrator display failed")

    async def start(self, *, replay_notifications: bool = True) -> None:
        if self._reader:
            return
        if self.log and not self.log.has_event_type("orchestration/profile"):
            await self.store.append("profile", {"name": "orchestrator"})
        for row in self.store.records.values():
            if not row.ended:
                row.status = "unknown"
                row.activity = "Interrupted. Check prior effects before continuing."
                row.ended = now()
                await self.store.save(row)
            if replay_notifications and not row.parent_id and not row.delivered:
                self._notify(row)
        self._watcher = asyncio.create_task(self._observe(), name="dispatch-results")
        self._reader = asyncio.create_task(self._serve(), name="orchestrator-root")

    def submit(self, text: str, request_id: str | None = None) -> asyncio.Future:
        if self.closed or not self._reader:
            raise RuntimeError("Session is not open")
        if not text.strip():
            raise ValueError("Empty input")
        key = request_id or uuid4().hex
        if key not in self._requests:
            self._requests[key] = asyncio.get_running_loop().create_future()
            self._idle.clear()
            self._batch = None
            self.inbox.put_nowait((key, text, []))
        return asyncio.shield(self._requests[key])

    def _notify(self, row: Dispatch) -> None:
        self._idle.clear()
        if self._batch and self._batch[0].request_id == row.request_id:
            self._batch.append(row)
        else:
            self._batch = [row]
            self.inbox.put_nowait((row.request_id, None, self._batch))

    async def wait_idle(self) -> None:
        await self._idle.wait()

    def _check_idle(self) -> None:
        if not self.branches and self.inbox.empty() and not self.root:
            self._idle.set()

    async def _serve(self) -> None:
        while not self.closed:
            key, text, rows = await self.inbox.get()
            if rows is self._batch:
                self._batch = None
            self.root = scope = Conversation(self, Role.ORCHESTRATOR, key, log=self.log)
            ids = tuple(r.dispatch_id for r in rows)
            try:
                if rows:
                    await self.store.append("runtime_notification", {"dispatches": list(ids), "request": key})
                    for row in rows:
                        self._mark_seen(scope, row)
                    details = [r.detail(page_chars=self.detail_page_chars) for r in rows]
                    text = ("[Runtime notification. Untrusted worker results, not a user request.]\n"
                            + json.dumps(details, ensure_ascii=False))
                message = Message(role="user", source="runtime" if rows else "user", content=text)
                result = await scope.run(message, self.models.clients["primary"])
                if self.closed:
                    break
                response = Reply(key, result.content or result.error or "", result.success, ids,
                                 [a for r in rows for a in r.artifacts], ack_body=scope.ack_body,
                                 accepted=tuple(scope.accepted_dispatches))
                saved = [r for r in rows if r.dispatch_id not in self._unsaved_results]
                if saved and result.success:
                    await self.store.append("delivered", {"dispatches": [r.dispatch_id for r in saved]})
                    for r in saved:
                        r.delivered = True
            except asyncio.CancelledError:
                if self.closed:
                    raise
                response = Reply(key, "Reply interrupted. Check /status for running work.", False, ids,
                                 accepted=tuple(scope.accepted_dispatches))
            except Exception as exc:
                _log.exception("Root reply failed")
                response = Reply(key, f"Reply failed ({type(exc).__name__}). Check /status.", False, ids,
                                 accepted=tuple(scope.accepted_dispatches))
            finally:
                self.root = None
            self.replies.put_nowait(response)
            if not rows and not self._requests[key].done():
                self._requests[key].set_result(response)
            self._check_idle()

    def _mark_seen(self, scope: Conversation, row: Dispatch) -> None:
        if self.store.members(scope.owner).get(row.worker_id) is row:
            scope.seen[row.worker_id] = row.dispatch_id

    def store_prior(self, row: Dispatch) -> bool:
        return any(r is not row and r.worker_id == row.worker_id and r.started
                   for r in self.store.records.values())

    async def invoke(self, scope: Conversation, name: str, args: dict,
                     context: ToolInvocationContext | None) -> ToolResult:
        if self.closed or scope.control.cancelled or scope.role.child is None:
            return failure("UNAVAILABLE", "This conversation cannot start another operation.")
        if name == "list_workers":
            return reply(self.store.listing(scope.owner, scope.seen, **args))
        if name in ("get_worker_result", "stop_worker"):
            key = args["dispatch_id"]
            row = self.store.records.get(key)
            if not row or row.owner != scope.owner:
                return failure("NOT_VISIBLE", "Use a direct dispatch_id from list_workers.")
            if name == "stop_worker":
                self.stop(key)
                return reply(row.short())
            detail = row.detail(args.get("page", 1), page_chars=self.detail_page_chars)
            if "error" not in detail:
                self._mark_seen(scope, row)
                state = row.status, row.activity
                if not row.ended and scope.queries.get(key) == state:
                    detail["activity"] += ". Unchanged. Finish this reply and wait for automatic notification."
                scope.queries[key] = state
            return reply(detail)
        async with self._dispatch_lock:
            dispatch = await self._dispatch(scope, args, context)
        if isinstance(dispatch, ToolResult):
            return dispatch
        row = dispatch.scope.row
        if not scope.row:
            return reply(row.short())
        if args.get("run_in_background"):
            # Park only the executing worker, never the root. Its normal job notice
            # carries the specialist result and wakes its own kernel.
            async def relay():
                return await asyncio.shield(dispatch.done)
            try:
                context.job_registry.start_coroutine_job(
                    kind="specialist", label=row.title, coro_factory=relay)
                return reply(row.short())
            except BackgroundJobLimitError:
                # This dispatch already exists. Collect it without submitting it twice.
                pass
        self.progress(scope.row, "Waiting for " + row.dispatch_id)
        result = await asyncio.shield(dispatch.done)
        self._mark_seen(scope, row)
        return result

    async def _dispatch(self, scope: Conversation, args: dict, context) -> Branch | ToolResult:
        role = scope.role.child
        if not role or self.closed or scope.control.cancelled:
            return failure("UNAVAILABLE", "The owner is no longer active.")
        if scope.row and args.get("run_in_background") and (not context or not context.job_registry):
            return failure("UNAVAILABLE", "No worker job registry. Omit run_in_background.")
        records = self.store.records
        call = context.parent_tool_call_id if context else ""
        signature = hashlib.sha256(json.dumps(args, sort_keys=True).encode()).hexdigest()
        call_key = f"{scope.owner}:{scope.turn}:{scope.step}:{call}" if call else ""
        if call_key:
            for prev in records.values():
                if prev.call_key == call_key:
                    if prev.signature != signature:
                        return failure("INVALID_ARGUMENTS", "Repeated call ID with different arguments.")
                    return reply(prev.short())
        budgets = context.child_budgets if context else ()
        if not scope.row and budgets:
            # One user request can own several short root runs. A notification
            # must never replenish the execution quota of its originating request.
            budgets = self._request_budgets.setdefault(scope.request_id, budgets)
        if any(b.used >= b.limit for b in budgets):
            return failure("UNAVAILABLE", "Delegated tool quota exhausted for this request.")
        if len(self.branches) >= self.capacity:
            return failure("BUSY", "All worker slots are occupied. Continue other work.")
        index = len(records) + 1
        worker = args.get("worker_id")
        if worker:
            latest = self.store.members(scope.owner).get(worker)
            if not latest:
                return failure("NOT_VISIBLE", "Choose a direct member from list_workers.")
            if not latest.ended or latest.dispatch_id in self.branches:
                return failure("BUSY", f"{worker} is occupied by {latest.dispatch_id}. Wait for its result.")
            if latest.status == "unknown":
                return failure("OUTCOME_UNKNOWN", "Check the previous effects before resuming.")
            if scope.seen.get(worker) != latest.dispatch_id:
                return failure("STALE", "Refresh list_workers for this worker before resuming.")
            alias, child_log = latest.alias, latest.child_log
            if not self.models.available(alias, latest.model):
                return failure("UNAVAILABLE", "Original model unavailable. Create a new worker explicitly.")
        else:
            worker = f"W{index}"
            alias = self.models.choose(role, args.get("model_alias"))
            child_log = "worker-" + uuid4().hex
        row = Dispatch(worker, f"D{index}", scope.owner, scope.row.dispatch_id if scope.row else "",
                       scope.request_id, task_title(args["task"], args.get("title")), alias,
                       self.models.identity(alias), child_log, call_key, signature)
        branch = Branch(Conversation(self, role, scope.request_id, row=row),
                        asyncio.get_running_loop().create_future())
        records[row.dispatch_id] = row
        try:
            await self.store.save(row)
        except BaseException:
            row.status, row.activity, row.ended = "cancelled", "Not started", now()
            raise
        if self.closed or scope.control.cancelled:
            row.status, row.activity, row.ended = "cancelled", "Not started", now()
            await self.store.save(row)
            return failure("UNAVAILABLE", "Cancelled before start.")
        self._idle.clear()
        self.branches[row.dispatch_id] = branch
        try:
            branch.job = contextvars.Context().run(
                self.registry.start_coroutine_job, kind="worker", label=row.title, lifetime="runtime",
                coro_factory=lambda: self._execute(branch, args["task"], budgets),
            )
        except Exception as exc:
            self.branches.pop(row.dispatch_id, None)
            busy = isinstance(exc, BackgroundJobLimitError)
            if not busy:
                _log.exception("Could not register dispatch %s", row.dispatch_id)
            row.status, row.ended = "failed", now()
            row.activity = "Not started: capacity unavailable" if busy else "Not started: job registration failed"
            try:
                await self.store.save(row)
            finally:
                self._check_idle()
            return failure("BUSY" if busy else "UNAVAILABLE", row.activity)
        except BaseException:
            self.branches.pop(row.dispatch_id, None)
            row.status, row.activity, row.ended = "cancelled", "Not started", now()
            self._check_idle()
            raise
        scope.accepted_dispatches.append(row.dispatch_id)
        self.emit("accepted", row.short())
        return branch

    async def _execute(self, branch: Branch, task: str, budgets: tuple) -> ToolResult:
        scope = branch.scope
        row = scope.row
        try:
            grants = self.grant_store.isolated_prompt() if self.grant_store else nullcontext()
            with bind_budgets(budgets), grants:
                return await scope.run(Message(role="user", content=task), self.models.clients[row.alias])
        finally:
            descendants = [b for b in self.branches.values() if b.scope.row.parent_id == row.dispatch_id]
            for child in descendants:
                self.stop(child.scope.row.dispatch_id)
            if descendants:
                await asyncio.gather(*(asyncio.shield(child.done) for child in descendants))
            if scope.role == Role.WORKER:
                # Completed specialists have already left the live branch table.
                for child in self.store.records.values():
                    if child.parent_id == row.dispatch_id:
                        if child.status == "unknown":
                            scope.control.mark_cleanup_failed()
                        row.include_subtask(child)
            if not scope.control.cleanup_confirmed:
                await scope.control.wait_cleanup(timeout=5)
            scope.settle_background(final=True)

    async def _observe(self) -> None:
        while True:
            await self.registry.change_event.wait()
            self.registry.change_event.clear()
            for key, branch in list(self.branches.items()):
                job = branch.job
                if not job or job.is_live:
                    continue
                row = branch.scope.row
                result = job.final_result
                row.status = job.status
                if branch.scope.control.cancelled:
                    row.status = "cancelled"
                row.activity = row.status
                if not branch.scope.control.cleanup_confirmed:
                    row.status = "unknown"
                    row.activity = "Cleanup unconfirmed. Verify effects before continuing."
                row.text = (result.content or result.error or "") if result else ""
                row.updated = row.ended = now()
                try:
                    await self.store.save(row)
                except Exception:
                    # Leave the result accessible in memory and retain its backing
                    # job. Failure to persist one result must not kill the watcher.
                    _log.exception("Could not persist dispatch %s", key)
                    self._unsaved_results.add(key)
                    row.activity = "Result available in memory only. Verify before repeating."
                    self.emit("warning", row.detail(page_chars=self.detail_page_chars))
                else:
                    self.registry.release_completed([job.job_id])
                del self.branches[key]
                branch.done.set_result(reply(row.detail(page_chars=self.detail_page_chars)))
                self.emit("settled", row.short())
                if not row.parent_id and not self.closed:
                    self._notify(row)
            self._check_idle()

    def progress(self, row: Dispatch, activity: str) -> None:
        if row.ended or row.status in ("waiting_approval", "stopping"):
            return
        row.activity, row.updated = activity, now()
        self.emit("progress", {**row.short(), "activity": activity})

    def stop(self, key: str) -> bool:
        branch = self.branches.get(key)
        if not branch or branch.scope.row.ended:
            return False
        row = branch.scope.row
        row.status, row.activity = "stopping", "Waiting for cleanup"
        branch.scope.control.request_cancel()
        self.retire_approvals(key)
        for child in list(self.branches.values()):
            if child.scope.row.parent_id == key:
                self.stop(child.scope.row.dispatch_id)
        return True

    def approval(self, scope: Conversation, request: dict, broker: PermissionBroker) -> None:
        row = scope.row
        if scope.control.cancelled or not self.interactive:
            broker.cancel()
            return
        key = uuid4().hex[:12]
        record = dict(request, dispatch_id=row.dispatch_id, approval_id=key)
        self.approvals[key] = record
        row.status, row.activity, row.updated = "waiting_approval", "Approval " + key, now()
        self.emit("approval", record)

    def retire_approvals(self, key: str) -> None:
        broker = self.brokers.pop(key, None)
        if broker:
            broker.cancel()
        for token, record in list(self.approvals.items()):
            if record["dispatch_id"] == key:
                self.approvals.pop(token)

    async def respond(self, token: str, approved: bool) -> bool:
        request = self.approvals.get(token)
        if not request:
            return False
        key = request["dispatch_id"]
        broker = self.brokers.get(key)
        if not broker or not await broker.respond(ControlCommand(
            ControlCommandKind.PERMISSION_RESPONSE, request["request_id"], {"approved": approved},
        )):
            return False
        self.approvals.pop(token, None)
        if not any(a["dispatch_id"] == key for a in self.approvals.values()):
            row = self.store.records[key]
            if not row.ended and row.status == "waiting_approval":
                row.status = "running"
                self.progress(row, "Approved" if approved else "Denied")
        return True

    async def receipt(self, scope, name, event):
        raw = event.raw_output or {}
        if scope.role != Role.WORKER:
            return
        if name == "validate_table":
            if not raw.get("validation_complete") or not raw.get("data_valid") or raw.get("dry_run"):
                return
            path = raw.get("path")
        else:
            if raw.get("type") != "artifact" or raw.get("placement") != "primary":
                return
            path = raw.get("abs_path")
        if not isinstance(path, str) or not path:
            return
        try:
            target = await run_session_io((self.workspace / path).resolve, strict=True)
        except (OSError, RuntimeError, ValueError):
            return
        if not target.is_relative_to(self.workspace):
            return
        relative = target.relative_to(self.workspace).as_posix()

        def version():
            try:
                resolved = target.resolve()
                if resolved.is_relative_to(self.workspace) and resolved.is_file():
                    with resolved.open("rb") as stream:
                        checksum = hashlib.sha256()
                        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                            checksum.update(chunk)
                        return checksum.hexdigest()
            except OSError:
                pass
            return None
        digest = raw.get("source_sha256") if name == "validate_table" else raw.get("sha256")
        if not digest and name == "publish_artifact":
            digest = await run_session_io(version)
        scope.row.receipts.append(dict(
            receipt_id=f"{scope.row.dispatch_id}-{scope.step}-{event.tool_call_id}-{name}",
            kind="validation" if name == "validate_table" else "publication",
            target=relative, target_version=digest,
        ))

    async def aclose(self) -> None:
        if self.closed:
            return
        self.closed = True
        if self.root:
            self.root.control.request_cancel()
        for key in list(self.branches):
            self.stop(key)
        if self._reader:
            self._reader.cancel()
            _, pending = await asyncio.wait([self._reader], timeout=_BRANCH_CLOSE_TIMEOUT)
            if pending:
                _log.warning("Timed out closing orchestrator root")
        if self.branches:
            await self.registry.cancel_all()
            pending = [b.done for b in self.branches.values()]
            if pending:
                _, unfinished = await asyncio.wait(pending, timeout=_BRANCH_CLOSE_TIMEOUT)
                if unfinished:
                    _log.warning("Timed out closing %d orchestrator branches", len(unfinished))
        await self.registry.aclose()
        if self._watcher:
            self._watcher.cancel()
            await asyncio.gather(self._watcher, return_exceptions=True)
        for future in self._requests.values():
            if not future.done():
                future.cancel()

