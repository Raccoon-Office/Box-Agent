"""Unified background job registry and model-facing control tools."""

from ..output_capture import JobOutputBuffer, MAX_JOB_OUTPUT_CHARS, truncate_middle_output
from .registry import (
    BackgroundJob,
    BackgroundJobLimitError,
    BackgroundJobRegistry,
    JOB_LIFETIME_RUNTIME,
    JOB_LIFETIME_TURN,
    build_lost_jobs_injection,
    default_job_registry,
    format_promoted_notice,
    record_job_notice_committed,
    wait_first,
)
from .tools import JobKillTool, JobListTool, JobOutputTool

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
    "MAX_JOB_OUTPUT_CHARS",
    "build_lost_jobs_injection",
    "default_job_registry",
    "format_promoted_notice",
    "record_job_notice_committed",
    "truncate_middle_output",
    "wait_first",
]
