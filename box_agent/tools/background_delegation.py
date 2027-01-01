"""Turn-owned, explicitly enabled background delegations backed by BackgroundJobRegistry."""
from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from anyio import fail_after

from .base import EventEmittingTool, ParallelToolWindow, Tool, ToolInvocationContext, ToolResult, bind_parallel_tool_window
from .file_change_receipts import FileChangeReceiptMixin, FileWriteInvocationContext
from .sub_agent_capabilities import DEFAULT_READ_TOOL_NAMES, PATH_SCOPED_WRITE_TOOLS, can_delegate_tool
from .jobs import BackgroundJob, BackgroundJobLimitError, BackgroundJobRegistry

BACKGROUND = "com.raccoon/backgroundDelegation"
BATCH_CHECKS = "com.raccoon/batchChecks"
AUTO_DISPATCH = "com.raccoon/autoDispatch"
JOB_FIELDS = {
    "background": {"type": "boolean", "description": "Resolve user choices BEFORE dispatch. Returns a job receipt valid only in this turn. Collect with wait_for before asking the user or finishing."},
    "seconds": {"type": "integer", "minimum": 1, "maximum": 900},
    "wait_for": {"type": "string", "description": "With task='wait' only: any, all, or a job ID. Blocks without polling."},
    "read_result": {"type": "string", "description": "With task='read': page a completed job by ID."},
    "offset": {"type": "integer", "minimum": 0},
    "cancel_job": {"type": "string", "description": "With task='cancel': stop a specific job by ID."},
}


def wait_instruction(target: str) -> str:
    return (
        f"Use plugin_delegate with only task='wait', wait_for='{target}'. "
        "For deferred plugin_delegate, follow the tool_search invocation instructions."
    )


def _reply(**data) -> ToolResult:
    return ToolResult(success=True, content=json.dumps(data, ensure_ascii=False, separators=(",", ":")))


def unavailable(reason: str) -> ToolResult:
    return ToolResult(success=False, error=reason)


@dataclass
class _Job:
    channel: str
    roots: tuple[Path, ...]
    bg_job: BackgroundJob
    delivered: bool = False

    @property
    def task(self) -> asyncio.Task[object]:
        assert self.bg_job.task is not None
        return self.bg_job.task


class TurnJobs:
    """Turn-scoped plugin delegation adapter backed by BackgroundJobRegistry."""

    def __init__(self, *, registry: BackgroundJobRegistry | None = None):
        self._registry = registry if registry is not None else BackgroundJobRegistry(max_concurrent_jobs=4)
        self._jobs: dict[str, _Job] = {}
        self._closed = False
        self._waiting = False
        self.batch_checks = False
        self.channels: set[str] = set()
        self.auto: dict[str, int] = {}

    def owns(self, channel: str) -> bool:
        return any(job.channel == channel for job in self._jobs.values())

    def running_here(self, channel: str) -> bool:
        return any(job.channel == channel and job.task is asyncio.current_task() for job in self._jobs.values())

    @property
    def pending(self) -> list[str]:
        return [k for k, job in self._jobs.items() if not job.delivered]

    def conflicts(self, roots: tuple[Path, ...]) -> bool:
        return any(a == b or a in b.parents or b in a.parents
                   for job in self._jobs.values() if job.bg_job.is_active
                   for a in job.roots for b in roots)

    def start(
        self, title: str, channel: str, roots: tuple[Path, ...], seconds: float,
        run: Callable[[ParallelToolWindow], Awaitable[ToolResult]],
    ) -> ToolResult:
        if self._closed or len(self._jobs) >= 48:
            return unavailable("Turn closed or job limit reached. Use completed results.")
        if self.owns(channel):
            return unavailable("Already delegated. Use wait_for or read_result.")
        if self.conflicts(roots) or sum(j.bg_job.is_active for j in self._jobs.values()) >= 4:
            return unavailable("Overlapping writes or four active jobs. Wait before dispatch.")
        loop = asyncio.get_running_loop()
        deadline = loop.time() + seconds
        window = ParallelToolWindow(lambda: deadline - loop.time(), min(15, seconds * .1), seconds)

        async def bounded() -> ToolResult:
            try:
                with bind_parallel_tool_window(window):
                    with fail_after(max(0, deadline - loop.time())):
                        return await run(window)
            except TimeoutError:
                result = window.timeout_result(True) if window.timeout_result else ToolResult(success=False)
                result.error = "timeout: inspect partial work before retrying. " + (result.error or "")
                return result
            except Exception as exc:
                return unavailable(f"Background delegation failed ({type(exc).__name__}). Check partial work.")

        try:
            bg_job = self._registry.start_coroutine_job(
                kind="sub_agent", label=title[:64], externally_managed=True, coro_factory=bounded,
            )
        except BackgroundJobLimitError as exc:
            return unavailable(str(exc))
        key = bg_job.job_id
        self._jobs[key] = _Job(channel, roots, bg_job)
        return _reply(job=key, title=title[:64], status="started",
                      next=f"Continue independent preparation and checks. Wait only when blocked. {wait_instruction('any')} "
                           "Review completed items before waiting again. Collect before questions or final reply.")

    @staticmethod
    def _result(job: _Job) -> ToolResult:
        if job.bg_job.status == "cancelled" or job.task.cancelled():
            return unavailable("cancelled")
        return job.bg_job.final_result or unavailable("Background delegation failed.")

    def _collect(self, key: str, job: _Job) -> dict:
        result = self._result(job)
        job.delivered = True
        row = dict(job=key, title=job.bg_job.label, success=result.success, summary=result.content[:1200])
        if result.error:
            row["error"] = result.error[:600]
        if len(result.content) > 1200:
            row["read_result"] = key
            row["offset"] = 1200
        if (result.raw_output or {}).get("type") == "sub_agent_handoff" and len(result.error or "") > 600:
            row["read_result"] = key
            row["offset"] = 0
        if result.raw_output:
            for field in ("stop_reason", "usage", "child_session_id"):
                if field in result.raw_output:
                    row[field] = result.raw_output[field]
        return row

    async def wait(self, target: str) -> ToolResult:
        if self._waiting:
            return unavailable("Only one outstanding wait is allowed.")
        selected = {k: self._jobs[k] for k in self.pending if target in ("any", "all", k)}
        if not selected:
            return unavailable("No matching uncollected jobs. Use read_result for a collected job.")
        self._waiting = True
        try:
            await asyncio.wait([j.task for j in selected.values()],
                               return_when=asyncio.FIRST_COMPLETED if target == "any" else asyncio.ALL_COMPLETED)
            rows = [self._collect(k, j) for k, j in selected.items() if j.task.done() and not j.delivered]
            guidance = {}
            if self.pending and self.auto:
                guidance["next"] = ("Review completed items and launch newly unblocked work now. "
                                    f"Reuse the returned evidence. Wait only when blocked. {wait_instruction('any')}")
            reply = _reply(completed=rows, pending=self.pending, **guidance)
            counts = [(self._result(selected[row["job"]]).raw_output or {}).get("tool_calls") for row in rows]
            reply.raw_output = {
                "type": "sub_agent_delegation",
                "tool_calls": sum(n for n in counts if type(n) is int and n > 0),
            }
            return reply
        finally:
            self._waiting = False

    def read(self, key: str, offset: int) -> ToolResult:
        job = self._jobs.get(key)
        if not job or not job.task.done() or offset < 0:
            return unavailable("Unknown or unfinished job. Use wait_for.")
        result = self._result(job)
        text = result.content or result.error or ""
        if (result.raw_output or {}).get("code") == "SUB_AGENT_WRAPUP" and result.persistence_content:
            text = result.persistence_content
        end = offset + 4000
        return _reply(job=key, success=result.success, text=text[offset:end],
                      next_offset=end if end < len(text) else None)

    async def cancel(self, key: str) -> ToolResult:
        job = self._jobs.get(key)
        if not job or job.delivered or self._waiting:
            return unavailable("Unknown, collected or currently awaited job.")
        if job.bg_job.is_active:
            await self._registry.kill(key, cause="model_kill", preserve_output=False)
            if job.bg_job.is_active:
                return unavailable("Cancellation pending. Wait for cleanup before reusing the write scope.")
        return await self.wait(key)

    async def close(self) -> None:
        self._closed = True
        ids = list(self._jobs)
        if ids:
            await self._registry.cancel_ids(ids, cause="turn_cancel")
            self._registry.release_completed(ids)
            for key, job in self._jobs.items():
                if job.bg_job.is_active:
                    # A producer that outlives cancellation still owns its slot.
                    job.task.add_done_callback(lambda _, key=key: self._registry.release_completed([key]))
        self._jobs.clear()
        self.batch_checks = False
        self.channels.clear()
        self.auto.clear()


def batch_checks_enabled() -> bool:
    jobs = current_jobs()
    return jobs is not None and jobs.batch_checks


def current_jobs() -> TurnJobs | None:
    from .model_tool_context import current_model_tool_context

    context = current_model_tool_context()
    return context.activity.jobs if context and context.activity else None


class PluginDelegateTool(EventEmittingTool):
    """Turn-local panel protocol. Ordinary sub_agent calls never acquire a channel."""

    name = "plugin_delegate"
    turn_scoped_schema = True
    description = "Delegate to an assigned local plugin progress channel or collect its jobs."
    supports_delegated_budget = True
    parallel_safe = True

    def __init__(self, parent):
        super().__init__()
        self.parent = parent

    @property
    def parameters(self):
        jobs = current_jobs()
        return {
            "type": "object", "required": ["task"], "additionalProperties": False,
            "properties": {
                "task": {"type": "string", "minLength": 1},
                "required_tools": {
                    "type": "array", "items": {"type": "string"}, "uniqueItems": True,
                    "description": "Include exactly one assigned report_progress channel and any required file tools.",
                },
                "write_scope": {"type": "array", "items": {"type": "string", "minLength": 1}, "minItems": 1},
                **(JOB_FIELDS if jobs else {}),
                **({"progress_channel": {"type": "string", "description": "Foreground lifecycle only."}}
                   if jobs and jobs.auto else {}),
            },
        }

    @staticmethod
    def manages_existing_job(arguments):
        return current_jobs() is not None and set(arguments) - {"task"} in (
            {"wait_for"}, {"cancel_job"}, {"read_result"}, {"read_result", "offset"},
        )

    async def _invoke_validated(self, arguments, *, context):
        return await self.execute(**arguments, _context=context)

    async def execute(self, task, *, _context=None, **args):
        from .plugin_progress import resolve_reporter

        jobs = current_jobs()
        if jobs and self.manages_existing_job(args):
            if "wait_for" in args:
                return await jobs.wait(args["wait_for"])
            if "cancel_job" in args:
                return await jobs.cancel(args["cancel_job"])
            return jobs.read(args["read_result"], args.get("offset", 0))
        if set(args) & {"wait_for", "cancel_job", "read_result", "offset"}:
            return unavailable("Choose one collection operation.")
        tools = self.parent._parent_tools()
        requested = set(args.get("required_tools", ()))
        tracking = args.get("progress_channel")
        channels = {name for name in requested if name.startswith("report_progress_")}
        if tracking:
            if channels or not jobs or tracking not in jobs.auto or args.get("background"):
                return unavailable("Choose a current foreground tracking channel.")
            channel = tracking
        elif len(channels) == 1:
            channel = channels.pop()
            requested.remove(channel)
        else:
            return unavailable("Choose exactly one current progress channel.")
        reporter = resolve_reporter(channel, tools)
        if not reporter or (jobs and jobs.owns(channel)):
            return unavailable("Choose an unused, current progress channel.")
        scopes = args.get("write_scope")
        safe = DEFAULT_READ_TOOL_NAMES | PATH_SCOPED_WRITE_TOOLS if scopes else DEFAULT_READ_TOOL_NAMES
        if not requested <= safe or any(n not in tools or not can_delegate_tool(n, tools[n]) for n in requested):
            return unavailable("Only available read tools and scoped writes are allowed.")
        child_tools = {n: tools[n] for n in requested}
        roots = []
        for name in requested & PATH_SCOPED_WRITE_TOOLS:
            from .file.apply_patch_tool import ApplyPatchTool
            from .file.email_tool import ExtractEmailAttachmentTool

            if not isinstance(tools[name], (FileChangeReceiptMixin, ApplyPatchTool, ExtractEmailAttachmentTool)):
                return unavailable("The requested writer cannot enforce the plugin write scope.")
            writer = _WriteScopedTool(tools[name], self.parent._workspace_dir, scopes)
            child_tools[name] = writer
            roots.extend(writer._roots)
        if jobs and jobs.conflicts(roots):
            return unavailable("Write scope overlaps an active job. Wait before dispatch.")
        if not tracking:
            child_tools[channel] = reporter
        if args.get("background", bool(jobs and channel in jobs.auto and not tracking)):
            if not jobs or channel not in jobs.channels:
                return unavailable("Choose a current background channel.")
            seconds = args.get("seconds") or jobs.auto.get(channel, 240)
            if _context and _context.parallel_window:
                seconds = min(seconds, _context.parallel_window.seconds_remaining())
                if seconds <= 0:
                    return unavailable("No time remaining for a new job.")

            async def run(window):
                context = replace(_context or ToolInvocationContext(), event_queue=None, parallel_window=window)
                return await self.parent._run_child(task, child_tools, context, reporter=reporter)

            return jobs.start(task[:48], channel, tuple(roots), seconds, run)
        return await self.parent._run_child(task, child_tools, _context, reporter=reporter)


class _WriteScopedTool(Tool):
    """Restrict path-based file writes before delegating to the live tool."""

    def __init__(self, tool: Tool, workspace_dir: str | None, scopes: tuple[str, ...]):
        self._tool = tool
        self.uses_invocation_context = getattr(tool, "uses_invocation_context", False)
        root = getattr(tool, "relative_root_dir", None) or getattr(tool, "workspace_dir", None)
        base = Path(root or workspace_dir or ".").expanduser().resolve()
        self._roots = tuple((base / Path(scope).expanduser()).resolve() for scope in scopes)

    @property
    def name(self) -> str:
        return self._tool.name

    @property
    def allow_in_run_code(self) -> bool:
        return self._tool.allow_in_run_code

    @property
    def script_description(self) -> str | None:
        return self._tool.script_description

    @property
    def parallel_safe(self) -> bool:
        return self._tool.parallel_safe

    def is_concurrency_safe(self, arguments: dict[str, Any]) -> bool:
        return self._tool.is_concurrency_safe(arguments)

    @property
    def may_require_user_input(self) -> bool:
        return self._tool.may_require_user_input

    def invocation_may_require_user_input(self, arguments: dict[str, Any]) -> bool:
        return self._tool.invocation_may_require_user_input(arguments)

    @property
    def ends_turn_on_success(self) -> bool:
        return self._tool.ends_turn_on_success

    def ends_turn_after_success(self, result: ToolResult) -> bool:
        return self._tool.ends_turn_after_success(result)

    @property
    def transient_followup_allowed(self) -> bool:
        return self._tool.transient_followup_allowed

    @property
    def aliases(self) -> tuple[str, ...]:
        return self._tool.aliases

    @property
    def description(self) -> str:
        return self._tool.description

    @property
    def parameters(self) -> dict[str, Any]:
        return self._tool.parameters

    async def execute(self, **kwargs: Any) -> ToolResult:
        return await self._invoke_validated(kwargs, context=None)

    async def _invoke_validated(
        self, arguments: dict[str, Any], *, context: ToolInvocationContext | None,
    ) -> ToolResult:
        # The writer validates the actual destination while holding its lock.
        return await self._tool.invoke(arguments, context=FileWriteInvocationContext(
            validate_write_target=self._write_scope_error,
            interruption_receipt=context.interruption_receipt if context else None,
        ))

    def _write_scope_error(self, target: Path) -> ToolResult | None:
        if not any(target == root or root in target.parents for root in self._roots):
            return ToolResult(
                success=False,
                error=f"WRITE_SCOPE_VIOLATION: {target} is outside the delegated write scope.",
                raw_output={
                    "code": "WRITE_SCOPE_VIOLATION",
                    "path": str(target),
                    "allowed_roots": [str(root) for root in self._roots],
                },
            )
        return None
