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
from ..output_capture import FAILURE_PREVIEW_CHARS, MAX_JOB_OUTPUT_CHARS, truncate_middle_output


def _format_job_status_footer(job: BackgroundJob, *, user_steered: bool = False) -> str:
    parts = [f"status: {job.status}"]
    if job.exit_code is not None:
        parts.append(f"exit_code: {job.exit_code}")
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
        model_context = None
        if job.output_error and len(complete_content) + len(job.output_error) > FAILURE_PREVIEW_CHARS:
            from ...tool_result_storage import generate_preview

            diagnostic, _ = generate_preview(job.output_error, max_chars=1_000)
            preview, _ = generate_preview(complete_content, max_chars=FAILURE_PREVIEW_CHARS - len(diagnostic))
            model_context = f"{preview}\n\nError: {diagnostic}"
            complete_content += f"\n\nError: {job.output_error}"
        return ToolResult(
            success=not job.output_error,
            content=content,
            error=job.output_error,
            model_context=model_context,
            raw_output=raw_output,
            persistence_content=complete_content if dropped or model_context is not None else None,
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
            "Read new output or the final result of a background job. Completions are delivered automatically. "
            "Read progress without waiting. Set wait=true only when blocked on completion."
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
                        "Wait for completion or timeout_ms. User input releases the wait early. "
                        "A timeout returns available output and leaves the job running."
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
            },
            "required": ["job_id"],
            "additionalProperties": False,
        }

    async def execute(
        self,
        job_id: str,
        wait: bool = False,
        timeout_ms: int = _DEFAULT_WAIT_TIMEOUT_MS,
        *,
        _invocation_context: ToolInvocationContext | None = None,
    ) -> ToolResult:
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
            )
        except KeyError:
            return self._not_found(job_id, registry)

        result = self._format_result(
            read_result.job,
            read_result.output or "(no new output)",
            user_steered=read_result.user_steered,
            extra_raw={
                "user_steered": read_result.user_steered,
                "timed_out": read_result.timed_out,
            },
        )
        # The first successful completion can be meaningful even without stdout.
        result._empty_job_poll = not read_result.job.record_output_delivery(read_result.output)
        return result


class JobListTool(_BaseJobTool):
    """List background jobs owned by the current session."""

    parallel_safe = True

    @property
    def name(self) -> str:
        return "job_list"

    @property
    def description(self) -> str:
        return "List background jobs in the current session with their IDs, kinds, statuses, and labels."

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
            f"{job.job_id} [{job.kind}] {job.status} — {job.label}"
            for job in jobs
        ]
        return ToolResult(
            success=True,
            content="\n".join(lines),
            raw_output={"jobs": [job.summary() for job in jobs]},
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
            "Returns the current status and any remaining output."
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
        stop = await registry.kill_with_status(
            job_id,
            owner_id=self.process_owner_id,
            reason=reason,
            cause="model_kill",
            preserve_output=True,
        )
        job, remaining = stop.job, stop.output
        if job.status == "stopping":
            summary = f"Stop requested for {job.job_id}. Cleanup is pending. Verify its outcome before retrying."
        elif was_active and job.status == "cancelled":
            summary = f"Stopped job {job.job_id}."
        elif was_active:
            summary = f"Job {job.job_id} finished while stopping."
        else:
            summary = f"Job {job.job_id} had already finished."
        body = f"{summary}\n{remaining}".strip() if remaining else summary
        result = self._format_result(job, body, extra_raw={"was_active": was_active})
        # Record delivery even when this call also initiated cleanup.
        has_update = job.record_output_delivery(remaining)
        result._empty_job_poll = not stop.started_stop and not has_update
        return result
