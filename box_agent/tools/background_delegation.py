"""Turn-owned, explicitly enabled background delegations backed by BackgroundJobRegistry."""
from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path

from anyio import fail_after

from .base import ParallelToolWindow, ToolResult, bind_parallel_tool_window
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
        f"Use sub_agent with only task='wait', wait_for='{target}'. "
        "For deferred sub_agent, use the current definition and follow the tool_search invocation instructions."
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
        if result.raw_output:
            for field in ("stop_reason", "usage", "child_session_id", "resume_from"):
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
