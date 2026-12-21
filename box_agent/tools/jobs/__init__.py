"""Unified background job registry and model-facing control tools."""

from .registry import (
    BackgroundJob,
    BackgroundJobLimitError,
    BackgroundJobRegistry,
    JOB_LIFETIME_RUNTIME,
    JOB_LIFETIME_TURN,
    JobOutputBuffer,
    JobReadResult,
    VALID_JOB_LIFETIMES,
    build_lost_jobs_injection,
    default_job_registry,
    format_job_label,
    record_job_notice_committed,
    wait_first,
)
from .tools import JobKillTool, JobListTool, JobOutputTool, MAX_JOB_OUTPUT_CHARS

__all__ = [
    "BackgroundJob",
    "BackgroundJobLimitError",
    "BackgroundJobRegistry",
    "JOB_LIFETIME_RUNTIME",
    "JOB_LIFETIME_TURN",
    "JobKillTool",
    "JobListTool",
    "JobOutputBuffer",
    "JobOutputTool",
    "JobReadResult",
    "MAX_JOB_OUTPUT_CHARS",
    "VALID_JOB_LIFETIMES",
    "build_lost_jobs_injection",
    "default_job_registry",
    "format_job_label",
    "record_job_notice_committed",
    "wait_first",
]
