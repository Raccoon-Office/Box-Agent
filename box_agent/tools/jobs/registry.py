"""Session-scoped background job registry, output buffer, and notice routing."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
import logging
import os
import re
import tempfile
import time
from typing import Any, Literal
from uuid import uuid4

from ...injections import InjectionKind, InjectionManager, MessageInjection
from ..base import (
    CancelScope,
    ToolInterruptionReceipt,
    ToolResult,
    bind_tool_cancellation,
)

log = logging.getLogger("box_agent.jobs")

JOB_LIFETIME_TURN = "turn"
JOB_LIFETIME_RUNTIME = "runtime"
MAX_JOB_OUTPUT_CHARS = 50_000

_READ_CHUNK_BYTES = 64 * 1024
_SPOOL_MEMORY_BYTES = 256 * 1024
_INLINE_NOTICE_BYTES = 2048
_EXIT_POLL_SECONDS = 0.05
_MAX_WAIT_TIMEOUT_MS = 300_000
_MIN_WAIT_TIMEOUT_MS = 1
_DEFAULT_WAIT_TIMEOUT_MS = 30_000
_DEFAULT_MAX_CONCURRENT_JOBS = 8
_DEFAULT_MAX_RETAINED_COMPLETED = 64
_CANCEL_GRACE_SECONDS = 5.0
_MAX_LABEL_CHARS = 120


def truncate_middle_output(
    text: str,
    label: str = "output",
    limit: int = MAX_JOB_OUTPUT_CHARS,
    *,
    tip: str = "",
) -> tuple[str, int]:
    """Bound text to ``limit`` payload chars using a 40%-head / 60%-tail split."""
    if not text or len(text) <= limit:
        return text, 0
    head_n = limit * 2 // 5
    tail_n = limit - head_n
    dropped = len(text) - limit
    suffix = f" {tip}" if tip else ""
    marker = (
        f"\n\n...[{label} truncated: dropped {dropped:,} chars "
        f"(showing first {head_n:,} + last {tail_n:,} of {len(text):,}).{suffix}]...\n\n"
    )
    return text[:head_n] + marker + text[-tail_n:], dropped


def format_job_label(text: str) -> str:
    """Return a single bounded line for display in lists and notices."""
    line = next((part.strip() for part in str(text or "").splitlines() if part.strip()), "")
    if len(line) > _MAX_LABEL_CHARS:
        return line[: _MAX_LABEL_CHARS - 1].rstrip() + "…"
    return line or "(unnamed)"


def format_promoted_notice(
    job: BackgroundJob,
    *,
    timeout_seconds: int | float | None = None,
    detail: str = "",
    extra_raw: dict[str, Any] | None = None,
) -> tuple[str, dict[str, Any]]:
    """Build consistent model-facing notice text and raw_output for timeout promotion."""
    when = f" after {timeout_seconds}s" if timeout_seconds is not None else ""
    context_note = f" {detail}" if detail else ""
    notice = (
        f"[Still running{when}; moved to background job {job.job_id}{context_note}. "
        "Do not re-run it; completion will be delivered automatically, or inspect/stop "
        "with job_output / job_kill.]"
    )
    raw: dict[str, Any] = {
        "code": "BACKGROUND_JOB_PROMOTED",
        "job_id": job.job_id,
        "kind": job.kind,
        "lifetime": job.lifetime,
    }
    if timeout_seconds is not None:
        raw["timeout_seconds"] = timeout_seconds
    if extra_raw:
        raw.update(extra_raw)
    return notice, raw


async def wait_first(coros: list[Any], timeout: float) -> set[asyncio.Task[Any]]:
    """Await the first completing coroutine within timeout, cancelling the rest."""
    if not coros:
        await asyncio.sleep(timeout)
        return set()
    tasks = [asyncio.create_task(coro) for coro in coros]
    try:
        done, _ = await asyncio.wait(tasks, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
        return done
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


def _append_session_event(target_log: Any, event_type: str, data: dict[str, Any]) -> None:
    if target_log is None:
        return
    try:
        target_log.append(event_type, data)
    except Exception:
        log.warning("jobs/session_log_append_failed type=%s", event_type, exc_info=True)


def record_job_notice_committed(
    job_registry: BackgroundJobRegistry | None,
    session_log: Any,
    injection_id: str | None,
    *,
    turn_id: str = "",
    step: int | None = None,
) -> None:
    """Persist job/notice once a background job or lost-job injection commits."""
    if not injection_id:
        return
    if injection_id.startswith("job-notice:"):
        job_id = injection_id[len("job-notice:") :]
        if job_registry is not None:
            job_registry.mark_notice_committed(job_id)
        job_ids = [job_id]
    elif injection_id.startswith("job-lost:"):
        job_ids = [jid for jid in injection_id[len("job-lost:") :].split(",") if jid]
        if not job_ids:
            return
    else:
        return
    target_log = session_log
    if target_log is None and job_registry is not None:
        target_log = job_registry.bound_session_log
    _append_session_event(
        target_log,
        "job/notice",
        {"job_ids": job_ids, "delivered_turn_id": turn_id, "step": step},
    )


def build_lost_jobs_injection(session_log: Any) -> MessageInjection | None:
    """Build a one-shot runtime notice for jobs marked lost during session resume."""
    if session_log is None or not hasattr(session_log, "unnotified_lost_jobs"):
        return None
    lost_jobs = session_log.unnotified_lost_jobs()
    if not lost_jobs:
        return None
    lines = [
        "<background_job_update>",
        "The following background jobs were still running when the previous process stopped "
        "and were NOT automatically re-run (their outcomes are unknown; verify external state before retrying):",
    ]
    lost_ids: list[str] = []
    for entry in lost_jobs:
        jid = str(entry.get("job_id") or "")
        if jid:
            lost_ids.append(jid)
        lines.append(
            f"- {jid} ({entry.get('kind', 'job')}: {entry.get('label', '')}) [status: lost]"
        )
    lines.append("</background_job_update>")
    return MessageInjection(
        kind=InjectionKind.BACKGROUND_JOB,
        content="\n".join(lines),
        injection_id=f"job-lost:{','.join(lost_ids)}",
        user_visible=False,
    )


class JobOutputBuffer:
    """Unread bytes, spilling to a private temporary file above the RAM budget."""

    def __init__(self, *, max_memory_bytes: int | None = None) -> None:
        self._max_memory_bytes = _SPOOL_MEMORY_BYTES if max_memory_bytes is None else max_memory_bytes
        self._stream: tempfile.SpooledTemporaryFile | None = None
        self.size = 0
        self._readable = 0

    def append(self, data: bytes) -> None:
        if not data:
            return
        if self._stream is None:
            self._stream = tempfile.SpooledTemporaryFile(max_size=self._max_memory_bytes)
        self._stream.seek(0, os.SEEK_END)
        self._stream.write(data)
        last_newline = data.rfind(b"\n")
        if last_newline >= 0:
            self._readable = self.size + last_newline + 1
        self.size += len(data)

    def finish(self) -> None:
        """Expose the final unterminated line once writing has stopped."""
        self._readable = self.size

    def peek_text(self) -> str:
        """Return currently readable text without consuming the buffer."""
        if not self._readable or self._stream is None:
            return ""
        self._stream.seek(0)
        data = self._stream.read(self._readable)
        text = data.decode("utf-8", errors="replace")
        return text[:-1] if text.endswith("\n") else text

    def take_lines(self, filter_pattern: str | None = None) -> list[str]:
        if not self._readable or self._stream is None:
            return []
        stream = self._stream
        stream.seek(0)
        data = stream.read(self._readable)
        remaining = self.size - self._readable
        replacement = None
        try:
            if remaining:
                replacement = tempfile.SpooledTemporaryFile(max_size=self._max_memory_bytes)
                while chunk := stream.read(_READ_CHUNK_BYTES):
                    replacement.write(chunk)
        except BaseException:
            if replacement is not None:
                replacement.close()
            raise
        stream.close()
        self._stream = replacement
        self.size = remaining
        self._readable = 0
        text = data.decode("utf-8", errors="replace")
        if text.endswith("\n"):
            text = text[:-1]
        lines = text.split("\n")
        if filter_pattern:
            try:
                pattern = re.compile(filter_pattern)
                lines = [line for line in lines if pattern.search(line)]
            except re.error:
                pass
        return lines

    def close(self) -> None:
        if self._stream is not None:
            self._stream.close()
        self._stream = None
        self.size = self._readable = 0


JobStatus = Literal["running", "stopping", "completed", "failed", "cancelled", "lost"]
JobCause = Literal[
    "producer",
    "model_kill",
    "user_kill",
    "turn_cancel",
    "session_end",
    "shutdown",
    "interrupted",
]


@dataclass
class BackgroundJob:
    """State and output ownership for one background tool execution."""

    job_id: str
    kind: str
    label: str
    owner_id: str | None = None
    lifetime: Literal["turn", "runtime"] = JOB_LIFETIME_TURN
    started_at: float = field(default_factory=time.time)
    finished_at: float | None = None
    status: JobStatus = "running"
    cause: JobCause | None = None
    exit_code: int | None = None
    output: JobOutputBuffer = field(default_factory=JobOutputBuffer)
    final_result: ToolResult | None = None
    output_error: str | None = None
    awaited: bool = False
    cancel_reason: str | None = None
    externally_managed: bool = False
    process: Any = field(default=None, repr=False)
    _output_ready: asyncio.Event = field(default_factory=asyncio.Event, repr=False)
    _finished: asyncio.Event = field(default_factory=asyncio.Event, repr=False)
    _waiters: int = field(default=0, repr=False)
    _cancel_fn: Callable[[str | None, bool], Awaitable[None]] | None = field(default=None, repr=False)
    _poll_returncode_fn: Callable[[], int | None] | None = field(default=None, repr=False)
    _is_alive_fn: Callable[[], bool] | None = field(default=None, repr=False)
    _task: asyncio.Task[Any] | None = field(default=None, repr=False)
    _cancel_requested: bool = field(default=False, repr=False)
    _cancel_cause: JobCause | None = field(default=None, repr=False)
    _run_token: object | None = field(default=None, repr=False)

    @property
    def is_active(self) -> bool:
        return self.status in {"running", "stopping"}

    @property
    def is_live(self) -> bool:
        """True while the job is active or still owns a live OS process / monitor."""
        return self.is_active or (self._is_alive_fn is not None and self._is_alive_fn())

    def append_output(self, data: bytes) -> None:
        if not data:
            return
        self.output.append(data)
        if b"\n" in data:
            self._output_ready.set()

    def finish_output(self) -> None:
        """Expose any final unterminated line and wake output waiters."""
        self.output.finish()
        self._output_ready.set()

    def take_new_lines(self, filter_pattern: str | None = None) -> list[str]:
        new_lines = self.output.take_lines(filter_pattern)
        if self.is_active:
            self._output_ready.clear()
        return new_lines

    def snapshot(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "jobId": self.job_id,
            "kind": self.kind,
            "label": self.label,
            "lifetime": self.lifetime,
            "status": self.status,
            "startedAt": self.started_at,
        }
        if self.cause is not None:
            payload["cause"] = self.cause
        if self.exit_code is not None:
            payload["exitCode"] = self.exit_code
        if self.finished_at is not None:
            payload["finishedAt"] = self.finished_at
        return payload


@dataclass(slots=True)
class JobReadResult:
    """Result of reading or waiting on one background job."""

    job: BackgroundJob
    output: str
    user_steered: bool = False
    timed_out: bool = False


@dataclass(slots=True)
class _RunBinding:
    session_log: Any = None
    inject_queue: asyncio.Queue[Any] | None = None
    turn_id: str = ""
    step_getter: Callable[[], int | None] | None = None
    is_cancelled: Callable[[], bool] | None = None
    run_token: object = field(default_factory=object)


class BackgroundJobLimitError(RuntimeError):
    """Raised when an owner reaches the concurrent background job limit."""

    def __init__(self, limit: int, active_ids: list[str]) -> None:
        self.limit = limit
        self.active_ids = active_ids
        listed = ", ".join(active_ids) if active_ids else "none"
        super().__init__(
            f"BACKGROUND_JOB_LIMIT: background job limit reached ({limit} active). "
            f"Active jobs: {listed}. Use job_kill to stop an unneeded job or wait for one to finish."
        )


class BackgroundJobRegistry:
    """Session-scoped registry of background tool executions and notice delivery."""

    def __init__(
        self,
        *,
        owner_id: str | None = None,
        max_concurrent_jobs: int = _DEFAULT_MAX_CONCURRENT_JOBS,
        max_retained_completed: int = _DEFAULT_MAX_RETAINED_COMPLETED,
        inline_output_bytes: int = _INLINE_NOTICE_BYTES,
    ) -> None:
        self.default_owner_id = owner_id
        self.max_concurrent_jobs = max(1, max_concurrent_jobs)
        self.max_retained_completed = max(0, max_retained_completed)
        self.inline_output_bytes = max(256, inline_output_bytes)
        self._jobs: dict[str, BackgroundJob] = {}
        self._binding: _RunBinding | None = None
        self._change_event = asyncio.Event()
        self._pending_notices: dict[str, str] = {}  # job_id -> injection_id
        self._retained_tasks: set[asyncio.Task[Any]] = set()

    @property
    def change_event(self) -> asyncio.Event:
        return self._change_event

    def clear_change_event(self) -> None:
        self._change_event.clear()

    @property
    def is_bound(self) -> bool:
        return self._binding is not None

    @property
    def bound_session_log(self) -> Any:
        return self._binding.session_log if self._binding is not None else None

    def bind_run(
        self,
        *,
        session_log: Any = None,
        inject_queue: asyncio.Queue[Any] | None = None,
        turn_id: str = "",
        step_getter: Callable[[], int | None] | None = None,
        is_cancelled: Callable[[], bool] | None = None,
    ) -> None:
        self._binding = _RunBinding(
            session_log=session_log,
            inject_queue=inject_queue,
            turn_id=turn_id,
            step_getter=step_getter,
            is_cancelled=is_cancelled,
        )

    def unbind_run(self) -> None:
        self._binding = None

    def _effective_owner(self, owner_id: str | None) -> str | None:
        return self.default_owner_id if owner_id is None else owner_id

    def _generate_id(self, kind: str) -> str:
        prefix = re.sub(r"[^a-z0-9_]+", "-", kind.lower()).strip("-") or "job"
        for _ in range(16):
            candidate = f"{prefix}-{uuid4().hex[:12]}"
            if candidate not in self._jobs:
                return candidate
        return f"{prefix}-{uuid4().hex}"

    def active_jobs(
        self,
        owner_id: str | None = None,
        *,
        lifetime: str | None = None,
    ) -> list[BackgroundJob]:
        return self.list_jobs(owner_id, lifetime=lifetime, active_only=True)

    def active_turn_jobs(self, owner_id: str | None = None) -> list[BackgroundJob]:
        jobs = [
            job for job in self.active_jobs(owner_id, lifetime=JOB_LIFETIME_TURN)
            if not job.externally_managed
        ]
        if self._binding is not None:
            token = self._binding.run_token
            jobs = [job for job in jobs if job._run_token is token]
        return jobs

    def has_active_turn_jobs(self, owner_id: str | None = None) -> bool:
        return bool(self.active_turn_jobs(owner_id))

    def has_capacity(self, owner_id: str | None = None) -> bool:
        return len(self.active_jobs(owner_id)) < self.max_concurrent_jobs

    def check_capacity(self, owner_id: str | None = None) -> None:
        active = self.active_jobs(owner_id)
        if len(active) >= self.max_concurrent_jobs:
            raise BackgroundJobLimitError(
                self.max_concurrent_jobs, [job.job_id for job in active]
            )

    def get(self, job_id: str, owner_id: str | None = None) -> BackgroundJob | None:
        job = self._jobs.get(job_id)
        resolved_owner = self._effective_owner(owner_id)
        if job is None or (resolved_owner is not None and job.owner_id != resolved_owner):
            return None
        return job

    def list_jobs(
        self,
        owner_id: str | None = None,
        *,
        lifetime: str | None = None,
        active_only: bool = False,
    ) -> list[BackgroundJob]:
        resolved_owner = self._effective_owner(owner_id)
        return [
            job
            for job in self._jobs.values()
            if (resolved_owner is None or job.owner_id == resolved_owner)
            and (lifetime is None or job.lifetime == lifetime)
            and (not active_only or job.is_active)
        ]

    def register_job(
        self,
        *,
        kind: str,
        label: str,
        owner_id: str | None = None,
        lifetime: Literal["turn", "runtime"] = JOB_LIFETIME_TURN,
        entry: Literal["explicit", "handoff"] = "explicit",
        job_id: str | None = None,
        origin_call_id: str = "",
        origin_tool_name: str = "",
        cancel_fn: Callable[[str | None, bool], Awaitable[None]] | None = None,
        poll_returncode_fn: Callable[[], int | None] | None = None,
        is_alive_fn: Callable[[], bool] | None = None,
        process: Any = None,
        output_max_memory_bytes: int | None = None,
        enforce_limit: bool = True,
        externally_managed: bool = False,
    ) -> BackgroundJob:
        resolved_owner = self._effective_owner(owner_id)
        if enforce_limit:
            self.check_capacity(resolved_owner)
        binding = self._binding
        resolved_turn_id = binding.turn_id if binding else ""
        resolved_step = binding.step_getter() if binding and binding.step_getter else None
        job = BackgroundJob(
            job_id=job_id or self._generate_id(kind),
            kind=kind,
            label=format_job_label(label),
            owner_id=resolved_owner,
            lifetime=lifetime,
            output=JobOutputBuffer(max_memory_bytes=output_max_memory_bytes),
            externally_managed=externally_managed,
            process=process,
            _cancel_fn=cancel_fn,
            _poll_returncode_fn=poll_returncode_fn,
            _is_alive_fn=is_alive_fn,
            _run_token=binding.run_token if binding is not None else None,
        )
        self._jobs[job.job_id] = job
        self._prune_completed()
        self._record_session_event(
            "job/registered",
            {
                "job_id": job.job_id,
                "kind": job.kind,
                "label": job.label,
                "lifetime": job.lifetime,
                "owner": job.owner_id,
                "entry": entry,
                "origin": {
                    "turn_id": resolved_turn_id,
                    "step": resolved_step,
                    "tool_call_id": origin_call_id,
                    "tool_name": origin_tool_name or kind,
                },
                "started_at": job.started_at,
            },
        )
        self._change_event.set()
        return job

    def _register_task_job(
        self,
        *,
        lifetime: Literal["turn", "runtime"] = JOB_LIFETIME_TURN,
        **job_meta: Any,
    ) -> tuple[BackgroundJob, Callable[[], bool]]:
        holder: list[BackgroundJob] = []

        def is_job_cancelled() -> bool:
            if holder and holder[0]._cancel_requested:
                return True
            checker = self._binding.is_cancelled if self._binding is not None else None
            return lifetime == JOB_LIFETIME_TURN and bool(checker and checker())

        async def cancel_task(_reason: str | None, _preserve_output: bool) -> None:
            job = holder[0]
            job._cancel_requested = True
            task = job._task
            if task is not None and not task.done():
                task.cancel()
                try:
                    await asyncio.wait_for(asyncio.shield(task), timeout=_CANCEL_GRACE_SECONDS)
                except (asyncio.TimeoutError, asyncio.CancelledError, BaseException):
                    pass

        job = self.register_job(lifetime=lifetime, cancel_fn=cancel_task, **job_meta)
        holder.append(job)
        return job, is_job_cancelled

    def _retain_task(self, task: asyncio.Task[Any]) -> None:
        self._retained_tasks.add(task)
        task.add_done_callback(self._retained_tasks.discard)

    def _settle_task_result(self, job: BackgroundJob, outcome: Any) -> None:
        result = outcome if isinstance(outcome, ToolResult) else ToolResult(success=True, content=str(outcome))
        self.settle(
            job.job_id,
            status="completed" if result.success else "failed",
            cause="producer",
            final_result=result,
        )

    def _settle_task_exception(
        self,
        job: BackgroundJob,
        exc: BaseException,
        *,
        cancelled_result: ToolResult | None = None,
    ) -> None:
        if isinstance(exc, asyncio.CancelledError):
            self.settle(
                job.job_id,
                status="cancelled",
                cause=job._cancel_cause or ("model_kill" if job._cancel_requested else "turn_cancel"),
                final_result=cancelled_result,
            )
            return
        self.settle(
            job.job_id,
            status="failed",
            cause="producer",
            final_result=ToolResult(
                success=False,
                content="",
                error=f"Background job failed: {type(exc).__name__}: {exc}",
            ),
        )

    def start_coroutine_job(
        self,
        *,
        coro_factory: Callable[[], Awaitable[ToolResult]],
        **job_meta: Any,
    ) -> BackgroundJob:
        """Start an async tool coroutine as a tracked background job."""
        job, is_job_cancelled = self._register_task_job(**job_meta)

        async def runner() -> None:
            try:
                with bind_tool_cancellation(is_job_cancelled):
                    result = await coro_factory()
                self._settle_task_result(job, result)
            except BaseException as exc:
                self._settle_task_exception(job, exc)

        task = asyncio.create_task(runner(), name=f"bg-job-{job.job_id}")
        job._task = task
        self._retain_task(task)
        return job

    def adopt_task_job(
        self,
        *,
        task: asyncio.Task[Any],
        cancel_scope: CancelScope,
        receipt: ToolInterruptionReceipt | None = None,
        owner_id: str | None = None,
        result_extractor: Callable[[Any], ToolResult] | None = None,
        **job_meta: Any,
    ) -> BackgroundJob | None:
        """Adopt an already-running foreground asyncio.Task into the background registry."""
        resolved_owner = self._effective_owner(owner_id)
        if not self.has_capacity(resolved_owner):
            return None

        job, is_job_cancelled = self._register_task_job(
            owner_id=resolved_owner, entry="handoff", enforce_limit=False, **job_meta,
        )
        job._task = task
        cancel_scope.rebind(is_job_cancelled)

        async def watch_adopted() -> None:
            try:
                outcome = await task
                result = result_extractor(outcome) if result_extractor is not None else outcome
                self._settle_task_result(job, result)
            except BaseException as exc:
                self._settle_task_exception(
                    job,
                    exc,
                    cancelled_result=receipt.result if receipt is not None else None,
                )

        self._retain_task(asyncio.create_task(watch_adopted(), name=f"bg-watch-{job.job_id}"))
        return job

    def settle(
        self,
        job_id: str,
        *,
        status: JobStatus,
        cause: JobCause,
        exit_code: int | None = None,
        final_result: ToolResult | None = None,
        output_error: str | None = None,
    ) -> bool:
        """Idempotently settle a running/stopping job (first-wins)."""
        job = self._jobs.get(job_id)
        if job is None or not job.is_active:
            return False

        job.status = status
        job.cause = cause
        if exit_code is not None:
            job.exit_code = exit_code
        if final_result is not None:
            job.final_result = final_result
        if output_error is not None:
            job.output_error = output_error
        job.finished_at = time.time()
        job.awaited = job._waiters > 0
        job.output.finish()

        self._record_session_event(
            "job/settled",
            {
                "job_id": job.job_id,
                "status": job.status,
                "cause": job.cause,
                "exit_code": job.exit_code,
                "finished_at": job.finished_at,
                "awaited": job.awaited,
                "cancel_reason": job.cancel_reason,
            },
        )
        self._maybe_enqueue_notice(job)
        job._finished.set()
        job._output_ready.set()
        self._change_event.set()
        self._prune_completed()
        return True

    def _reconcile_exited(self, job: BackgroundJob) -> int | None:
        """Poll a process returncode and settle if it has already exited."""
        rc = job._poll_returncode_fn() if job._poll_returncode_fn is not None else None
        if rc is None:
            return None
        if job.exit_code is None:
            job.exit_code = rc
        if job.is_active:
            self.settle(
                job.job_id,
                status="completed" if rc == 0 else "failed",
                cause="producer",
                exit_code=rc,
            )
        return rc

    def _maybe_enqueue_notice(self, job: BackgroundJob) -> None:
        binding = self._binding
        if binding is None or binding.inject_queue is None or job.externally_managed:
            return
        if job.awaited or job.cause in {"model_kill", "turn_cancel", "session_end", "shutdown"}:
            return

        notice_text = self._render_completion_notice(job)
        injection_id = f"job-notice:{job.job_id}"
        self._pending_notices[job.job_id] = injection_id

        binding.inject_queue.put_nowait(
            MessageInjection(
                kind=InjectionKind.BACKGROUND_JOB,
                content=notice_text,
                injection_id=injection_id,
                user_visible=False,
            )
        )

    def _render_completion_notice(self, job: BackgroundJob) -> str:
        elapsed = max(0.0, (job.finished_at or time.time()) - job.started_at)
        meta_parts = [f"status: {job.status}"]
        if job.cause == "user_kill":
            meta_parts.append("cause: cancelled by user")
        if job.exit_code is not None:
            meta_parts.append(f"exit_code: {job.exit_code}")
        meta_parts.append(f"elapsed: {elapsed:.1f}s")
        header = f"job {job.job_id} ({job.kind}: {job.label}) finished [{', '.join(meta_parts)}]"

        body = ""
        if job.final_result is not None:
            result = job.final_result
            body = result.content if result.success else (result.error or result.content or "")
        elif job.output.size <= self.inline_output_bytes:
            body = job.output.peek_text()

        lines_out = ["<background_job_update>", header]
        if job.output_error:
            lines_out.append(f"Error: {job.output_error}")
        if body:
            encoded = body.encode("utf-8", errors="replace")
            if len(encoded) <= self.inline_output_bytes or "<persisted-output>" in body:
                lines_out.extend(["Output:", body])
            else:
                preview = encoded[: self.inline_output_bytes].decode("utf-8", errors="ignore")
                lines_out.extend([
                    "Output (preview):",
                    preview,
                    f'... truncated. Read full output with job_output(job_id="{job.job_id}").',
                ])
        elif job.output.size > 0:
            lines_out.append(
                f'Output exceeds inline limit ({job.output.size} bytes). Read it with job_output(job_id="{job.job_id}").'
            )
        else:
            lines_out.append("No new output.")
        lines_out.append("</background_job_update>")
        return "\n".join(lines_out)

    def mark_notice_committed(self, job_id: str) -> None:
        """Consume inline stream output once its completion notice has committed."""
        self._pending_notices.pop(job_id, None)
        job = self._jobs.get(job_id)
        if job is not None and job.final_result is None and job.output.size <= self.inline_output_bytes:
            job.take_new_lines()
        self._prune_completed()

    def _withdraw_pending_notice(self, job: BackgroundJob) -> None:
        notice_id = self._pending_notices.get(job.job_id)
        binding = self._binding
        if notice_id and binding is not None and isinstance(binding.inject_queue, InjectionManager):
            if binding.inject_queue.cancel(notice_id):
                self._pending_notices.pop(job.job_id, None)

    async def read_output(
        self,
        job_id: str,
        *,
        owner_id: str | None = None,
        wait: bool = False,
        timeout_ms: int | float = _DEFAULT_WAIT_TIMEOUT_MS,
        wait_for: str = "output",
        filter_str: str | None = None,
    ) -> JobReadResult:
        job = self.get(job_id, owner_id)
        if job is None:
            raise KeyError(job_id)

        steer_event: asyncio.Event | None = None
        if self._binding is not None and isinstance(self._binding.inject_queue, InjectionManager):
            steer_event = self._binding.inject_queue.user_steer_event

        self._withdraw_pending_notice(job)
        user_steered = False
        timed_out = False
        matched_lines: list[str] = []

        if wait and job.is_active:
            wait_seconds = min(max(float(timeout_ms), float(_MIN_WAIT_TIMEOUT_MS)), float(_MAX_WAIT_TIMEOUT_MS)) / 1000.0
            deadline = time.monotonic() + wait_seconds
            job._waiters += 1
            try:
                while job.is_active:
                    if steer_event is not None and steer_event.is_set():
                        user_steered = True
                        break
                    exited = job._poll_returncode_fn is not None and job._poll_returncode_fn() is not None
                    if wait_for == "output" and not exited:
                        lines_now = job.take_new_lines(filter_str)
                        if lines_now:
                            matched_lines.extend(lines_now)
                            break
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        timed_out = True
                        break
                    target_event = job._finished if (wait_for == "completion" or exited) else job._output_ready
                    waitables: list[Any] = [target_event.wait()]
                    if steer_event is not None:
                        waitables.append(steer_event.wait())
                    done = await wait_first(waitables, min(remaining, _EXIT_POLL_SECONDS))
                    if steer_event is not None and steer_event.is_set():
                        user_steered = True
                        break
                    if not done and exited:
                        self._reconcile_exited(job)
                        break
            finally:
                job._waiters = max(0, job._waiters - 1)
            self._withdraw_pending_notice(job)

        if job.exit_code is None:
            self._reconcile_exited(job)

        extra_lines = job.take_new_lines(filter_str)
        combined = "\n".join(matched_lines + extra_lines if matched_lines else extra_lines)
        if not job.is_active and job.final_result is not None and not combined:
            fr = job.final_result
            combined = fr.content if fr.success else (fr.error or fr.content or "")

        self._prune_completed()
        return JobReadResult(
            job=job,
            output=combined,
            user_steered=user_steered,
            timed_out=timed_out,
        )

    async def kill(
        self,
        job_id: str,
        *,
        owner_id: str | None = None,
        reason: str | None = None,
        cause: JobCause = "model_kill",
        preserve_output: bool = True,
    ) -> tuple[BackgroundJob, str]:
        job = self.get(job_id, owner_id)
        if job is None:
            raise KeyError(job_id)

        self._withdraw_pending_notice(job)
        was_active = job.is_active
        needs_cancel = job.is_live
        if was_active:
            job.status = "stopping"
            job.cancel_reason = reason
            job._cancel_requested = True
            job._cancel_cause = cause
            self._change_event.set()

        if job._cancel_fn is not None and needs_cancel:
            try:
                await job._cancel_fn(reason, preserve_output)
            except Exception as exc:
                log.warning("jobs/cancel_failed job_id=%s error=%s", job_id, exc)
                job.output_error = job.output_error or f"Job cancellation encountered an error: {exc}"

        if was_active:
            self.settle(
                job_id,
                status="cancelled",
                cause=cause,
                exit_code=job.exit_code,
                output_error=job.output_error,
            )
        tail = "\n".join(job.take_new_lines()) if preserve_output else ""
        if not preserve_output:
            job.output.close()
        self._prune_completed()
        return job, tail

    async def _cancel_jobs(self, targets: list[BackgroundJob], *, cause: JobCause) -> list[str]:
        if not targets:
            return []
        results = await asyncio.gather(
            *(self.kill(job.job_id, owner_id=job.owner_id, cause=cause, preserve_output=False) for job in targets),
            return_exceptions=True,
        )
        cancelled: list[str] = []
        for job, result in zip(targets, results):
            if isinstance(result, BaseException):
                log.warning("jobs/cleanup_failed cause=%s job_id=%s error=%s", cause, job.job_id, result)
                continue
            cancelled.append(job.job_id)
        return cancelled

    async def cancel_current_turn_jobs(self, *, cause: JobCause = "turn_cancel") -> list[str]:
        """Cancel live turn-scoped jobs belonging to the currently bound run."""
        token = self._binding.run_token if self._binding is not None else None
        targets = [
            job for job in self.list_jobs(lifetime=JOB_LIFETIME_TURN)
            if job.is_live
            and not job.externally_managed
            and (token is None or job._run_token is token)
        ]
        return await self._cancel_jobs(targets, cause=cause)

    async def cancel_owner(
        self,
        owner_id: str | None,
        *,
        lifetime: str | None = None,
        cause: JobCause = "turn_cancel",
    ) -> list[str]:
        targets = [job for job in self.list_jobs(owner_id, lifetime=lifetime) if job.is_live]
        return await self._cancel_jobs(targets, cause=cause)

    async def cancel_ids(self, job_ids: list[str], *, cause: JobCause = "turn_cancel") -> list[str]:
        targets = [
            job for jid in job_ids
            if (job := self._jobs.get(jid)) is not None and job.is_live
        ]
        return await self._cancel_jobs(targets, cause=cause)

    async def cancel_all(self, *, cause: JobCause = "shutdown") -> list[str]:
        return await self._cancel_jobs([job for job in self._jobs.values() if job.is_live], cause=cause)

    def _prune_completed(self) -> None:
        completed = sorted(
            (
                job
                for job in self._jobs.values()
                if not job.is_live
                and not job.output.size
                and not job.output_error
                and job.job_id not in self._pending_notices
            ),
            key=lambda item: item.finished_at or item.started_at,
        )
        excess = len(completed) - self.max_retained_completed
        for job in completed[: max(0, excess)]:
            job.output.close()
            self._jobs.pop(job.job_id, None)

    def _record_session_event(self, event_type: str, data: dict[str, Any]) -> None:
        target_log = self._binding.session_log if self._binding is not None else None
        _append_session_event(target_log, event_type, data)


_DEFAULT_REGISTRY = BackgroundJobRegistry()


def default_job_registry() -> BackgroundJobRegistry:
    """Process-wide fallback registry for standalone tool construction."""
    return _DEFAULT_REGISTRY
