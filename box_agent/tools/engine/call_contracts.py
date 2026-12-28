"""Explicit run inputs, call ownership, and model-step outcomes."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ...schema import Message
from ..base import Tool, ToolResult
from ..delegated_budget import BudgetCharge

if TYPE_CHECKING:
    from ...config import ToolLimitsConfig
    from ...context_resources import ContextResourceLedger
    from ...run_control import RunControl
    from ...correction import CorrectionNotice
    from ...events import ArtifactEvent, ToolCallResult
    from ...kernel.ports import HookBusPort, HookDispatchPort
    from ...kernel.hook_types import HookContext
    from ...logger import AgentLogger
    from ...tool_result_storage import ToolResultStorage


@dataclass(frozen=True, slots=True)
class ToolExecutionOptions:
    tool_call_limits: dict[str, int]
    max_tool_calls: int | None
    max_delegated_tool_calls: int | None
    search_files_empty_result_limit: int
    tool_concurrency_limits: dict[str, int]
    max_parallel_tools: int
    batch_timeout_seconds: float | None
    activity_interval_seconds: float
    event_poll_interval_seconds: float
    cancel_grace_seconds: float
    artifact_detection_enabled: bool = True
    tool_limits: ToolLimitsConfig | None = None
    max_steps: int | None = None
    no_progress_limit: int | None = None

    @property
    def web_search_batch_size(self) -> int:
        """Legacy engine hint only. Keep the old default and fit all search slots."""
        return max(8, self.web_search_concurrency)

    @property
    def web_search_concurrency(self) -> int:
        """Compatibility for existing ToolEnginePort implementations."""
        return self.tool_concurrency_limits["web_search"]


@dataclass(frozen=True, slots=True)
class ToolRunContext:
    """Borrowed services and narrow kernel callbacks for one outer run."""

    messages: list[Message]
    hooks: HookBusPort
    result_storage: ToolResultStorage
    is_cancelled: Callable[[], bool]
    record_call: Callable[[ToolCallRecord, int], None]
    flush_calls: Callable[[], None]
    commit_result: Callable[[Message, ToolCallResult, int], None]
    validate_followup: Callable[[ToolResult, Tool | None, int], tuple[ToolResult, list[dict[str, Any]] | None, int]]
    policy_error: Callable[[str, dict[str, Any]], str | None]
    workspace_dir: str | None = None
    # Deprecated compatibility input; artifact discovery always uses workspace_dir.
    artifact_root_dir: str | Path | None = None
    session_id: str = ""
    turn_id: str = ""
    permission_negotiator: Any = None
    logger: AgentLogger | None = None
    resource_ledger: ContextResourceLedger | None = None
    activate_skill: Callable[[str, str], None] | None = None
    hook_dispatch: HookDispatchPort | None = None
    hook_context: HookContext | None = None
    skill_reader: Callable[..., ToolResult] | None = None
    correction_observer: Callable[[str, ToolResult, str | None, str, dict, bool], CorrectionNotice | None] | None = None
    session_log: Any = None
    completion_gates: dict[str, Any] = field(default_factory=dict)
    managed_browser_click_requested: bool = False
    run_control: RunControl | None = None
    job_registry: Any = None
    nested: bool = False
    inject_queue: Any = None
    step_getter: Callable[[], int | None] | None = None
    background_artifacts: list[ArtifactEvent] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class ToolStepControl:
    """Conversation decisions supplied by the kernel, not made by tools."""

    step: int
    allowed_names: frozenset[str] | None = None
    blocked_reason: str = ""
    result_transform: Callable[[str, ToolResult], ToolResult] | None = None
    pending_followup_tokens: int = 0


@dataclass(slots=True)
class ToolCallRecord:
    """One logical call, including its final arguments and original outcome."""

    call_id: str
    requested_name: str
    name: str
    arguments: dict[str, Any]
    target: Tool | None
    budget_charge: BudgetCharge = field(default_factory=BudgetCharge, kw_only=True)
    tool_id: str | None = None
    server_name: str | None = None
    allowed: bool = False
    user_visible: bool = False
    rejection: str | ToolResult | None = None
    started_at: float = 0.0
    requested_filename: str | None = None
    snapshot_target: Path | None = None
    screenshot_target: Path | None = None
    before_files: dict[Path, tuple[int, int]] | None = None
    execution_result: ToolResult | None = None
    policy_decision: dict[str, Any] | None = None
    parallel: bool = False
    invoked: bool = False
    executed: bool = False
    routed: bool = False
    resolution_error: str | None = None
    hook_rejection: dict[str, Any] | None = None
    artifact_evidence_text: str | None = None
    artifact_evidence_files: tuple[Path, ...] = ()
    parent_tool_call_id: str | None = None
    child_result: ToolResult | None = None
    duplicate_query: bool = False
    child_web_results: list[dict[str, Any]] = field(default_factory=list)
    child_artifacts: dict[str, ArtifactEvent] = field(default_factory=dict)
    child_images: list[tuple[str, list[dict[str, Any]]]] = field(default_factory=list, repr=False)


@dataclass(slots=True)
class ToolStepSummary:
    """Internal summary; never forwarded as a host event."""

    made_progress: bool = False
    visible_calls: int = 0
    completed_turn_ending_tool: str | None = None
    successful_tools: set[str] = field(default_factory=set)
    # Targets that actually ran (success or not): a failed command may still have
    # changed files, and a failing App call may still have produced a card.
    executed_targets: list[Any] = field(default_factory=list)
    transient_blocks: list[dict[str, Any]] = field(default_factory=list)
    transient_tokens: int = 0
    correction_notices: list[CorrectionNotice] = field(default_factory=list)
    repair_guidance: str | None = None
    search_guidance: str | None = None
    reported_outcome: str | None = None
