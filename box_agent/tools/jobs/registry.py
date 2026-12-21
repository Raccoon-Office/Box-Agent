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
VALID_JOB_LIFETIMES = frozenset({JOB_LIFETIME_TURN, JOB_LIFETIME_RUNTIME})

_READ_CHUNK_BYTES = 64 * 1024
_SPOOL_MEMORY_BYTES = 256 * 1024
_INLINE_NOTICE_BYTES = 2048
_EXIT_POLL_SECONDS = 0.05
_MAX_WAIT_TIMEOUT_MS = 300_000
_MIN_WAIT_TIMEOUT_MS = 1_000
_DEFAULT_WAIT_TIMEOUT_MS = 30_000
_DEFAULT_MAX_CONCURRENT_JOBS = 8
_DEFAULT_MAX_RETAINED_COMPLETED = 64
_CANCEL_GRACE_SECONDS = 5.0
_MAX_LABEL_CHARS = 120


def format_job_label(text: str) -> str:
    """Return a single bounded line for display in lists and notices."""
    line = next((part.strip() for part in str(text or "").splitlines() if part.strip()), "")
    if len(line) > _MAX_LABEL_CHARS:
        return line[: _MAX_LABEL_CHARS - 1].rstrip() + "…"
    return line or "(unnamed)"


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
    if job_registry is not None:
        job_registry.mark_notice_committed(
            injection_id, turn_id=turn_id, step=step, session_log=session_log,
        )
        return
    if session_log is not None and injection_id.startswith("job-lost:"):
        lost_ids = [jid for jid in injection_id[len("job-lost:") :].split(",") if jid]
        if lost_ids:
            try:
                session_log.append(
                    "job/notice",
                    {"job_ids": lost_ids, "delivered_turn_id": turn_id, "step": step},
                )
            except Exception:
                log.warning("jobs/session_log_append_failed type=job/notice", exc_info=True)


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

    def take_lines(self) -> list[str]:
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
        return text.split("\n")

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
    entry: Literal["explicit", "handoff"] = "explicit"
    origin_call_id: str = ""
    origin_tool_name: str = ""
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
    _output_ready: asyncio.Event = field(default_factory=asyncio.Event, repr=False)
    _finished: asyncio.Event = field(default_factory=asyncio.Event, repr=False)
    _waiters: int = field(default=0, repr=False)
    _cancel_fn: Callable[[str | None, bool], Awaitable[None]] | None = field(default=None, repr=False)
    _poll_returncode_fn: Callable[[], int | None] | None = field(default=None, repr=False)
    _is_alive_fn: Callable[[], bool] | None = field(default=None, repr=False)
    _task: asyncio.Task[Any] | None = field(default=None, repr=False)
    _cancel_requested: bool = field(default=False, repr=False)
    _producer: Any = field(default=None, repr=False)
    _run_token: object | None = field(default=None, repr=False)
    _held_notice_output: str | None = field(default=None, repr=False)
    _notice_committed: bool = field(default=False, repr=False)

    @property
    def is_active(self) -> bool:
        return self.status in {"running", "stopping"}

    def append_output(self, data: bytes) -> None:
        if not data:
            return
        self.output.append(data)
        if b"\n" in data:
            self._output_ready.set()

    def append_text(self, text: str) -> None:
        if not text:
            return
        self.append_output((text if text.endswith("\n") else f"{text}\n").encode("utf-8"))

    def take_new_lines(self, filter_pattern: str | None = None) -> list[str]:
        new_lines = self.output.take_lines()
        if self.is_active:
            self._output_ready.clear()
        if filter_pattern:
            try:
                pattern = re.compile(filter_pattern)
                new_lines = [line for line in new_lines if pattern.search(line)]
            except re.error:
                pass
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
    tool_result_store: Any = None
    session_id: str = ""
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
        self.max_retained_completed = max(1, max_retained_completed)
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

    def bind_run(
        self,
        *,
        session_log: Any = None,
        inject_queue: asyncio.Queue[Any] | None = None,
        turn_id: str = "",
        step_getter: Callable[[], int | None] | None = None,
        tool_result_store: Any = None,
        session_id: str = "",
        is_cancelled: Callable[[], bool] | None = None,
    ) -> None:
        self._binding = _RunBinding(
            session_log=session_log,
            inject_queue=inject_queue,
            turn_id=turn_id,
            step_getter=step_getter,
            tool_result_store=tool_result_store,
            session_id=session_id,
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
        resolved_owner = self._effective_owner(owner_id)
        return [
            job
            for job in self._jobs.values()
            if job.is_active
            and (resolved_owner is None or job.owner_id == resolved_owner)
            and (lifetime is None or job.lifetime == lifetime)
        ]

    def has_active_turn_jobs(self, owner_id: str | None = None) -> bool:
        jobs = self.active_jobs(owner_id, lifetime=JOB_LIFETIME_TURN)
        if self._binding is not None:
            token = self._binding.run_token
            jobs = [job for job in jobs if job._run_token is token]
        return bool(jobs)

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
        if job is None or (owner_id is not None and job.owner_id != owner_id):
            return None
        return job

    def list_jobs(
        self,
        owner_id: str | None = None,
        *,
        lifetime: str | None = None,
        active_only: bool = False,
    ) -> list[BackgroundJob]:
        return [
            job
            for job in self._jobs.values()
            if (owner_id is None or job.owner_id == owner_id)
            and (lifetime is None or job.lifetime == lifetime)
            and (not active_only or job.is_active)
        ]

    def get_available_ids(
        self,
        owner_id: str | None = None,
        *,
        lifetime: str | None = None,
    ) -> list[str]:
        return [job.job_id for job in self.list_jobs(owner_id, lifetime=lifetime)]

    def register_job(
        self,
        *,
        kind: str,
        label: str,
        owner_id: str | None = None,
        lifetime: Literal["turn", "runtime"] = JOB_LIFETIME_TURN,
        entry: Literal["explicit", "handoff"] = "explicit",
        job_id: str | None = None,
        origin_turn_id: str = "",
        origin_step: int | None = None,
        origin_call_id: str = "",
        origin_tool_name: str = "",
        cancel_fn: Callable[[str | None, bool], Awaitable[None]] | None = None,
        poll_returncode_fn: Callable[[], int | None] | None = None,
        is_alive_fn: Callable[[], bool] | None = None,
        producer: Any = None,
        enforce_limit: bool = True,
    ) -> BackgroundJob:
        resolved_owner = self._effective_owner(owner_id)
        if enforce_limit:
            self.check_capacity(resolved_owner)
        binding = self._binding
        resolved_turn_id = origin_turn_id or (binding.turn_id if binding else "")
        resolved_step = (
            origin_step
            if origin_step is not None
            else (binding.step_getter() if binding and binding.step_getter else None)
        )
        job = BackgroundJob(
            job_id=job_id or self._generate_id(kind),
            kind=kind,
            label=format_job_label(label),
            owner_id=resolved_owner,
            lifetime=lifetime,
            entry=entry,
            origin_call_id=origin_call_id,
            origin_tool_name=origin_tool_name or kind,
            _cancel_fn=cancel_fn,
            _poll_returncode_fn=poll_returncode_fn,
            _is_alive_fn=is_alive_fn,
            _producer=producer,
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
                "entry": job.entry,
                "origin": {
                    "turn_id": resolved_turn_id,
                    "step": resolved_step,
                    "tool_call_id": job.origin_call_id,
                    "tool_name": job.origin_tool_name,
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
                cause="model_kill" if job._cancel_requested else "turn_cancel",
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
        coro_factory: Callable[[asyncio.Queue[Any]], Awaitable[ToolResult]],
        **job_meta: Any,
    ) -> BackgroundJob:
        """Start an async tool coroutine as a tracked background job."""
        job, is_job_cancelled = self._register_task_job(**job_meta)
        progress_queue: asyncio.Queue[Any] = asyncio.Queue()

        async def runner() -> None:
            progress_task = asyncio.create_task(self._drain_progress_queue(job, progress_queue))
            try:
                with bind_tool_cancellation(is_job_cancelled):
                    result = await coro_factory(progress_queue)
                self._settle_task_result(job, result)
            except BaseException as exc:
                self._settle_task_exception(job, exc)
            finally:
                progress_task.cancel()
                await asyncio.gather(progress_task, return_exceptions=True)
                while not progress_queue.empty():
                    try:
                        self._record_progress_event(job, progress_queue.get_nowait())
                    except asyncio.QueueEmpty:
                        break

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

    async def _drain_progress_queue(self, job: BackgroundJob, queue: asyncio.Queue[Any]) -> None:
        while True:
            self._record_progress_event(job, await queue.get())

    def _record_progress_event(self, job: BackgroundJob, event: Any) -> None:
        message = getattr(event, "message", None) or getattr(event, "content", None)
        if isinstance(message, str) and message.strip():
            job.append_text(message.strip())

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

    def _maybe_enqueue_notice(self, job: BackgroundJob) -> None:
        binding = self._binding
        if binding is None or binding.inject_queue is None:
            return
        if job.awaited or job.cause in {"model_kill", "turn_cancel", "session_end", "shutdown"}:
            return

        notice_text, consumed_output = self._render_completion_notice(job)
        injection_id = f"job-notice:{job.job_id}"
        job._held_notice_output = consumed_output
        self._pending_notices[job.job_id] = injection_id

        injection = MessageInjection(
            kind=InjectionKind.BACKGROUND_JOB,
            content=notice_text,
            injection_id=injection_id,
            user_visible=False,
        )
        queue = binding.inject_queue
        if isinstance(queue, InjectionManager):
            queue.submit(injection)
        else:
            queue.put_nowait(injection)

    def _render_completion_notice(self, job: BackgroundJob) -> tuple[str, str | None]:
        elapsed = max(0.0, (job.finished_at or time.time()) - job.started_at)
        meta_parts = [f"status: {job.status}"]
        if job.cause == "user_kill":
            meta_parts.append("cause: cancelled by user")
        if job.exit_code is not None:
            meta_parts.append(f"exit_code: {job.exit_code}")
        meta_parts.append(f"elapsed: {elapsed:.1f}s")
        header = f"job {job.job_id} ({job.kind}: {job.label}) finished [{', '.join(meta_parts)}]"

        body = ""
        consumed_stream: str | None = None
        if job.final_result is not None:
            result = job.final_result
            raw_body = result.content if result.success else (result.error or result.content or "")
            body = self._bound_with_result_store(job, raw_body, result)
        elif job.output.size <= self.inline_output_bytes:
            consumed_stream = "\n".join(job.take_new_lines())
            body = consumed_stream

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
        return "\n".join(lines_out), consumed_stream

    def _bound_with_result_store(self, job: BackgroundJob, text: str, result: ToolResult) -> str:
        binding = self._binding
        if binding is None or binding.tool_result_store is None:
            return text
        if len(text.encode("utf-8", errors="replace")) <= self.inline_output_bytes:
            return text
        try:
            from ...schema import Message

            msg = Message(
                role="tool",
                content=text,
                tool_call_id=job.origin_call_id or job.job_id,
                name=job.origin_tool_name or job.kind,
            )
            processed = binding.tool_result_store.process_message(
                msg,
                tool=None,
                session_id=binding.session_id,
                persistence_content=result.persistence_content,
            )
            return str(processed.content or text)
        except Exception:
            return text

    def mark_notice_committed(
        self,
        injection_id: str | None,
        *,
        turn_id: str = "",
        step: int | None = None,
        session_log: Any = None,
    ) -> None:
        if not injection_id:
            return
        if injection_id.startswith("job-notice:"):
            job_id = injection_id[len("job-notice:") :]
            job = self._jobs.get(job_id)
            if job is not None:
                job._notice_committed = True
                job._held_notice_output = None
            self._pending_notices.pop(job_id, None)
            job_ids = [job_id]
        elif injection_id.startswith("job-lost:"):
            job_ids = [jid for jid in injection_id[len("job-lost:") :].split(",") if jid]
            if not job_ids:
                return
        else:
            return
        self._record_session_event(
            "job/notice",
            {"job_ids": job_ids, "delivered_turn_id": turn_id, "step": step},
            session_log=session_log,
        )

    def _withdraw_pending_notice(self, job: BackgroundJob) -> str:
        held = ""
        notice_id = self._pending_notices.get(job.job_id)
        binding = self._binding
        if notice_id and binding is not None and isinstance(binding.inject_queue, InjectionManager):
            if binding.inject_queue.cancel(notice_id):
                self._pending_notices.pop(job.job_id, None)
                held = job._held_notice_output or ""
                job._held_notice_output = None
        elif not job._notice_committed and job._held_notice_output:
            held = job._held_notice_output
            job._held_notice_output = None
        return held

    async def read_output(
        self,
        job_id: str,
        *,
        owner_id: str | None = None,
        wait: bool = False,
        timeout_ms: int | float = _DEFAULT_WAIT_TIMEOUT_MS,
        wait_for: str = "output",
        filter_str: str | None = None,
        steer_event: asyncio.Event | None = None,
    ) -> JobReadResult:
        job = self.get(job_id, owner_id)
        if job is None:
            raise KeyError(job_id)

        if steer_event is None and self._binding is not None:
            q = self._binding.inject_queue
            if isinstance(q, InjectionManager):
                steer_event = q.user_steer_event

        held = self._withdraw_pending_notice(job)
        user_steered = False
        timed_out = False
        matched_lines: list[str] = []

        if wait and job.is_active:
            wait_seconds = min(max(float(timeout_ms), 1.0), float(_MAX_WAIT_TIMEOUT_MS)) / 1000.0
            deadline = time.monotonic() + wait_seconds
            job._waiters += 1
            try:
                while job.is_active:
                    if steer_event is not None and steer_event.is_set():
                        user_steered = True
                        break
                    exited_rc = job._poll_returncode_fn() if job._poll_returncode_fn else None
                    exited = exited_rc is not None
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
                        if job.is_active:
                            self.settle(
                                job.job_id,
                                status="completed" if exited_rc == 0 else "failed",
                                cause="producer",
                                exit_code=exited_rc,
                            )
                        break
            finally:
                job._waiters = max(0, job._waiters - 1)
            extra_held = self._withdraw_pending_notice(job)
            if extra_held:
                held = f"{held}\n{extra_held}" if held else extra_held

        if job.exit_code is None and job._poll_returncode_fn is not None:
            rc = job._poll_returncode_fn()
            if rc is not None:
                job.exit_code = rc
                if job.is_active:
                    self.settle(
                        job.job_id,
                        status="completed" if rc == 0 else "failed",
                        cause="producer",
                        exit_code=rc,
                    )

        extra_lines = job.take_new_lines(filter_str)
        stream_text = "\n".join(matched_lines + extra_lines if matched_lines else extra_lines)
        combined = f"{held}\n{stream_text}" if (held and stream_text) else (held or stream_text)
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

    def _sync_producer_state(self, job: BackgroundJob) -> None:
        if job._producer is None:
            return
        producer_err = getattr(job._producer, "output_error", None)
        if producer_err and not job.output_error:
            job.output_error = producer_err
        if job.exit_code is None:
            producer_rc = getattr(job._producer, "exit_code", None)
            if producer_rc is not None:
                job.exit_code = producer_rc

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

        held = self._withdraw_pending_notice(job)
        was_active = job.is_active
        if was_active:
            job.status = "stopping"
            job.cancel_reason = reason
            job._cancel_requested = True
            self._change_event.set()

        if job._cancel_fn is not None and (was_active or (job._is_alive_fn is not None and job._is_alive_fn())):
            try:
                await job._cancel_fn(reason, preserve_output)
            except Exception as exc:
                log.warning("jobs/cancel_failed job_id=%s error=%s", job_id, exc)
                job.output_error = job.output_error or f"Job cancellation encountered an error: {exc}"

        self._sync_producer_state(job)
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
        combined = f"{held}\n{tail}".strip() if held and tail else (held or tail)
        return job, combined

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

    async def cancel_owner(
        self,
        owner_id: str | None,
        *,
        lifetime: str | None = None,
        cause: JobCause = "turn_cancel",
    ) -> list[str]:
        return await self._cancel_jobs(self.active_jobs(owner_id, lifetime=lifetime), cause=cause)

    async def cancel_all(self, *, cause: JobCause = "shutdown") -> list[str]:
        return await self._cancel_jobs([job for job in self._jobs.values() if job.is_active], cause=cause)

    def _prune_completed(self) -> None:
        completed = sorted(
            (
                job
                for job in self._jobs.values()
                if not job.is_active
                and not job.output.size
                and job.job_id not in self._pending_notices
                and (job._is_alive_fn is None or not job._is_alive_fn())
            ),
            key=lambda item: item.finished_at or item.started_at,
        )
        excess = len(completed) - self.max_retained_completed
        for job in completed[: max(0, excess)]:
            job.output.close()
            self._jobs.pop(job.job_id, None)

    def _record_session_event(
        self,
        event_type: str,
        data: dict[str, Any],
        *,
        session_log: Any = None,
    ) -> None:
        target_log = session_log if session_log is not None else (
            self._binding.session_log if self._binding is not None else None
        )
        if target_log is None:
            return
        try:
            target_log.append(event_type, data)
        except Exception:
            log.warning("jobs/session_log_append_failed type=%s", event_type, exc_info=True)


_DEFAULT_REGISTRY = BackgroundJobRegistry()


def default_job_registry() -> BackgroundJobRegistry:
    """Process-wide fallback registry for standalone tool construction."""
    return _DEFAULT_REGISTRY
