"""Model-facing control tools for background jobs: job_output, job_list, job_kill."""

from __future__ import annotations

import math
from typing import Any

from ..base import JobAwareTool, ToolInvocationContext, ToolResult
from .registry import (
    BackgroundJob,
    BackgroundJobRegistry,
    _DEFAULT_WAIT_TIMEOUT_MS,
    _MAX_WAIT_TIMEOUT_MS,
    _MIN_WAIT_TIMEOUT_MS,
    default_job_registry,
)
from ..output_capture import MAX_JOB_OUTPUT_CHARS, truncate_middle_output


def _format_job_status_footer(job: BackgroundJob, *, user_steered: bool = False) -> str:
    parts = [f"status: {job.status}"]
    if job.exit_code is not None:
        parts.append(f"exit_code: {job.exit_code}")
    parts.append(f"lifetime: {job.lifetime}")
    if user_steered:
        parts.append("user steered")
    return f"[{', '.join(parts)}]"


class _BaseJobTool(JobAwareTool):
    """Shared registry/owner wiring and bounded result formatting for job controls."""

    def __init__(
        self,
        *,
        job_registry: BackgroundJobRegistry | None = None,
        process_owner_id: str | None = None,
    ) -> None:
        self.job_registry = job_registry or default_job_registry()
        self.process_owner_id = process_owner_id

    def _public_jobs(self, registry: BackgroundJobRegistry) -> list[BackgroundJob]:
        # Plugin channels have a separate collection protocol and write-scope receipts.
        return [job for job in registry.list_jobs(self.process_owner_id) if not job.externally_managed]

    def _not_found(self, job_id: str, registry: BackgroundJobRegistry) -> ToolResult:
        available = [job.job_id for job in self._public_jobs(registry)]
        return ToolResult(
            success=False,
            error=f"Job not found: {job_id}. Available: {available or 'none'}",
            raw_output={"code": "JOB_NOT_FOUND", "job_id": job_id},
        )

    @staticmethod
    def _format_result(
        job: BackgroundJob,
        body: str,
        *,
        user_steered: bool = False,
        extra_raw: dict[str, Any] | None = None,
    ) -> ToolResult:
        footer = _format_job_status_footer(job, user_steered=user_steered)
        complete_content = f"{body}\n{footer}"
        bounded_body, dropped = truncate_middle_output(
            body, "job output", limit=MAX_JOB_OUTPUT_CHARS, tip="Complete output saved.",
        )
        content = f"{bounded_body}\n{footer}"
        raw_output: dict[str, Any] = {"job": job.snapshot(), **(extra_raw or {})}
        if dropped:
            raw_output["dropped_chars"] = dropped
            raw_output["original_output_chars"] = len(body)
            raw_output["max_output_chars"] = MAX_JOB_OUTPUT_CHARS
        if job.output_error:
            diagnostic, diagnostic_dropped = truncate_middle_output(
                complete_content, "error context", limit=8_000,
            )
            return ToolResult(
                success=False,
                content=content,
                error=f"{job.output_error}\n{diagnostic}",
                raw_output=raw_output,
                persistence_content=complete_content if dropped or diagnostic_dropped else None,
            )
        return ToolResult(
            success=True,
            content=content,
            raw_output=raw_output,
            persistence_content=complete_content if dropped else None,
        )


class JobOutputTool(_BaseJobTool):
    """Read incremental output or final result from a background job."""

    parallel_safe = False
    max_result_size_chars = math.inf

    @property
    def name(self) -> str:
        return "job_output"

    @property
    def description(self) -> str:
        return (
            "Read a background job: incremental output since the last read, or the final result "
            "of a finished job. Completions are delivered automatically when turn-scoped jobs finish; "
            "do not busy-poll or sleep on them. Finish independent work first, and only set wait=true "
            "when genuinely blocked on a running job or checking a long-running runtime service."
        )

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "job_id": {
                    "type": "string",
                    "description": "Background job ID returned when the job started or was promoted.",
                },
                "wait": {
                    "type": "boolean",
                    "default": False,
                    "description": (
                        "Optional: block until new output or completion (or timeout_ms). "
                        "A timeout leaves the job running and is not an error; user input releases the wait early."
                    ),
                },
                "timeout_ms": {
                    "type": "integer",
                    "minimum": _MIN_WAIT_TIMEOUT_MS,
                    "maximum": _MAX_WAIT_TIMEOUT_MS,
                    "default": _DEFAULT_WAIT_TIMEOUT_MS,
                    "description": (
                        f"Optional wait timeout in milliseconds when wait=true "
                        f"(default {_DEFAULT_WAIT_TIMEOUT_MS}, range {_MIN_WAIT_TIMEOUT_MS}-{_MAX_WAIT_TIMEOUT_MS})."
                    ),
                },
                "wait_for": {
                    "type": "string",
                    "enum": ["output", "completion"],
                    "default": "output",
                    "description": "When wait=true, return on new matching output (default) or only on completion.",
                },
                "filter_str": {
                    "type": "string",
                    "description": "Optional regex pattern to filter output lines. Non-matching lines are consumed.",
                },
            },
            "required": ["job_id"],
            "additionalProperties": False,
        }

    async def execute(
        self,
        job_id: str,
        wait: bool = False,
        timeout_ms: int = _DEFAULT_WAIT_TIMEOUT_MS,
        wait_for: str = "output",
        filter_str: str | None = None,
        *,
        _invocation_context: ToolInvocationContext | None = None,
    ) -> ToolResult:
        if wait_for not in ("output", "completion"):
            return ToolResult(success=False, error="wait_for must be 'output' or 'completion'.")
        if (
            isinstance(timeout_ms, bool)
            or not isinstance(timeout_ms, (int, float))
            or not math.isfinite(timeout_ms)
            or timeout_ms < _MIN_WAIT_TIMEOUT_MS
            or timeout_ms > _MAX_WAIT_TIMEOUT_MS
        ):
            return ToolResult(
                success=False,
                error=f"timeout_ms must be a finite number between {_MIN_WAIT_TIMEOUT_MS} and {_MAX_WAIT_TIMEOUT_MS}.",
            )
        registry = self._resolve_registry(_invocation_context)
        try:
            read_result = await registry.read_output(
                job_id,
                owner_id=self.process_owner_id,
                wait=bool(wait),
                timeout_ms=timeout_ms,
                wait_for=wait_for,
                filter_str=filter_str,
            )
        except KeyError:
            return self._not_found(job_id, registry)

        return self._format_result(
            read_result.job,
            read_result.output or "(no new output)",
            user_steered=read_result.user_steered,
            extra_raw={
                "user_steered": read_result.user_steered,
                "timed_out": read_result.timed_out,
            },
        )


class JobListTool(_BaseJobTool):
    """List background jobs owned by the current session."""

    parallel_safe = True

    @property
    def name(self) -> str:
        return "job_list"

    @property
    def description(self) -> str:
        return "List background jobs in the current session with their IDs, kinds, statuses, lifetimes, and labels."

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        }

    async def execute(
        self,
        *,
        _invocation_context: ToolInvocationContext | None = None,
    ) -> ToolResult:
        registry = self._resolve_registry(_invocation_context)
        jobs = self._public_jobs(registry)
        if not jobs:
            return ToolResult(success=True, content="(no background jobs)", raw_output={"jobs": []})
        lines = [
            f"{job.job_id} [{job.kind}] {job.status} ({job.lifetime}) — {job.label}"
            for job in jobs
        ]
        return ToolResult(
            success=True,
            content="\n".join(lines),
            raw_output={"jobs": [job.snapshot() for job in jobs]},
        )


class JobKillTool(_BaseJobTool):
    """Stop a running background job by ID."""

    parallel_safe = False
    max_result_size_chars = math.inf

    @property
    def name(self) -> str:
        return "job_kill"

    @property
    def description(self) -> str:
        return (
            "Stop a running background job by its job_id and clean up its resources. "
            "Works for both turn-scoped jobs and runtime services, returning final status and any remaining output."
        )

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "job_id": {
                    "type": "string",
                    "description": "The ID of the background job to stop.",
                },
                "reason": {
                    "type": "string",
                    "description": "Optional short reason recorded in logs.",
                },
            },
            "required": ["job_id"],
            "additionalProperties": False,
        }

    async def execute(
        self,
        job_id: str,
        reason: str | None = None,
        *,
        _invocation_context: ToolInvocationContext | None = None,
    ) -> ToolResult:
        registry = self._resolve_registry(_invocation_context)
        existing = registry.get(job_id, self.process_owner_id)
        if existing is None or existing.externally_managed:
            return self._not_found(job_id, registry)
        was_active = existing.is_active
        job, remaining = await registry.kill(
            job_id,
            owner_id=self.process_owner_id,
            reason=reason,
            cause="model_kill",
            preserve_output=True,
        )
        if job.status == "stopping":
            summary = f"Stop requested for {job.job_id}. Cleanup is pending. Verify its outcome before retrying."
        elif was_active and job.status == "cancelled":
            summary = f"Stopped job {job.job_id}."
        else:
            summary = f"Job {job.job_id} had already finished."
        body = f"{summary}\n{remaining}".strip() if remaining else summary
        return self._format_result(job, body, extra_raw={"was_active": was_active})
