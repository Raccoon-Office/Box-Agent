"""Base tool classes."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel, Field, PrivateAttr

from .delegated_budget import BudgetCharge, DelegatedBudget

from .schema_validation import (
    ToolArgumentIssue,
    ToolSchemaValidationError,
    validate_tool_arguments,
)

if TYPE_CHECKING:
    from ..kernel.hook_types import HookContext
    from ..kernel.ports import HookDispatchPort
    from ..run_control import RunControl
    from .completion_checks import CompletionCheck, CompletionContext
    from .engine.budget import ToolBudgetState
    from .engine.call_contracts import ToolExecutionOptions
    from .engine.contracts import ToolDefinitionView
    from .execution_result_tool import ExecutionReview


class ToolResult(BaseModel):
    """Tool execution result."""

    # Trusted invocation state, never inferred from tool-supplied raw output or
    # serialized into protocol/session-log payloads.
    _invocation_rejected: bool = PrivateAttr(default=False)
    _user_browser_tab: str | None = PrivateAttr(default=None)
    _written_file_sha256: str | None = PrivateAttr(default=None)
    _artifact_evidence_files: tuple[Path, ...] = PrivateAttr(default=())
    # A file-backed equivalent of model_context for text too large to materialize.
    # Private so session logs, events and hooks never serialize the stream.
    _model_context_stream: Callable[[], Iterator[str]] | None = PrivateAttr(default=None)
    # Tool-owned fingerprints of the inspected inputs AND check scope. Never a pass verdict.
    _inspection_keys: tuple[bytes, ...] = PrivateAttr(default=())

    success: bool
    # By default the model sees both the acquired output (even if partial)
    # and the failure reason. Keep independent information in these fields.
    content: str = ""
    error: str | None = None
    permission_request: dict | None = None  # capability request payload
    raw_output: dict | None = None  # optional structured payload for host UIs
    # Tool-owned host projection, used only when the full raw output is saved.
    # Never serialize this private handoff or treat it as the complete result.
    raw_output_preview: dict | None = Field(default=None, exclude=True, repr=False)
    # A tool that verifies its model reply verbatim can keep storage notices in the event only.
    raw_output_notice_in_model: bool = Field(default=True, exclude=True, repr=False)
    # Optional complete model reply for success or failure, e.g. a redacted
    # diagnostic. Include all relevant output and errors in this replacement.
    # Python and failed replies pass through the shared single-result and batch budgets.
    model_context: str | None = None
    # Internal only. A text replacement invalidates both the original data and
    # the right to resume a program with the original error.
    program_data: Any | None = Field(default=None, exclude=True, repr=False)
    # Successful durable state changes, including non-file writes. Private receipt
    # for the host if a later operation in the same program fails.
    state_changed: bool = Field(default=False, exclude=True, repr=False)
    error_kind: Literal["business", "internal"] | None = Field(default=None, exclude=True, repr=False)
    # Complete persistable text when ``content`` is intentionally bounded by
    # the tool. The shared result-storage seam consumes it before the
    # object leaves the execution loop; excluding it avoids duplicating a large
    # payload in serialized host events.
    persistence_content: str | None = Field(default=None, exclude=True)
    # Canonical request-only content to expose to the active model exactly once
    # on its next call. Core never appends this payload to durable conversation
    # history; raw multimodal bytes are trace-redacted and released after use.
    transient_followup_content: list[dict[str, Any]] | None = Field(
        default=None,
        exclude=True,
    )
    # Private image payload consumed by the shared session attachment commit.
    # Durable messages and public events carry references, never these bytes.
    image_content: list[dict[str, Any]] | None = Field(default=None, exclude=True, repr=False)
    image_source: str | None = Field(default=None, exclude=True)
    image_context_eligible: bool = Field(default=True, exclude=True)


class ToolInvocationRejected(RuntimeError):
    """Stop an invocation before its side effects and return a structured failure."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code

    def to_result(self) -> ToolResult:
        result = ToolResult(success=False, error=str(self), raw_output={"code": self.code})
        result._invocation_rejected = True
        return result


_cancel_checker: ContextVar[Callable[[], bool] | None] = ContextVar(
    "tool_cancel_checker", default=None,
)


_turn_control: ContextVar[RunControl | None] = ContextVar("tool_turn_control", default=None)


def current_tool_run_control() -> RunControl | None:
    return _turn_control.get()


class CancelScope:
    """Rebindable cancellation predicate so an adopted task can switch owners."""

    __slots__ = ("_checker",)

    def __init__(self, checker: Callable[[], bool]) -> None:
        self._checker = checker

    def rebind(self, checker: Callable[[], bool]) -> None:
        self._checker = checker

    def __call__(self) -> bool:
        return self._checker()


@contextmanager
def bind_tool_cancellation(
    is_cancelled: Callable[[], bool], control: RunControl | None = None,
) -> Iterator[None]:
    """Carry cancellation through ordinary and delegated invocation wrappers."""
    parent = _cancel_checker.get()
    scope = _turn_control.set(control) if control is not None else None
    token = _cancel_checker.set(lambda: is_cancelled() or (parent is not None and parent()))
    try:
        yield
    finally:
        _cancel_checker.reset(token)
        if scope is not None:
            _turn_control.reset(scope)


def current_tool_cancel_checker() -> Callable[[], bool] | None:
    """Capture the owner before entering a delegated execution scope."""
    return _cancel_checker.get()


def tool_cancellation_requested() -> bool:
    checker = _cancel_checker.get()
    return checker is not None and checker()


def check_tool_cancellation() -> None:
    if tool_cancellation_requested():
        raise ToolInvocationRejected("TOOL_EXECUTION_CANCELLED", "Tool execution cancelled before writing.")


@dataclass(slots=True)
class ParallelToolWindow:
    """Timing and handoff callbacks for one invocation in a timed batch."""

    seconds_remaining: Callable[[], float]
    wrapup_seconds: float
    timeout_seconds: float
    on_wrapup: Callable[[], None] | None = None
    timeout_result: Callable[[bool], ToolResult] | None = None

    # Set only when the child accepts a final summary, not by the scheduler's
    # progress notification (which can fire during a normal model request).
    summary_started: bool = field(default=False, init=False)

    def wrapping_up(self) -> bool:
        return self.seconds_remaining() <= self.wrapup_seconds

    def notify_wrapup(self) -> None:
        notify, self.on_wrapup = self.on_wrapup, None
        if notify is not None:
            notify()


_parallel_tool_window: ContextVar[ParallelToolWindow | None] = ContextVar(
    "parallel_tool_window", default=None,
)


@contextmanager
def bind_parallel_tool_window(window: ParallelToolWindow | None) -> Iterator[None]:
    token = _parallel_tool_window.set(window or _parallel_tool_window.get())
    try:
        yield
    finally:
        _parallel_tool_window.reset(token)


def current_parallel_tool_window() -> ParallelToolWindow | None:
    return _parallel_tool_window.get()


@dataclass(slots=True)
class ToolInterruptionReceipt:
    """Latest completed steps, copied into an interrupted invocation's result."""

    result: ToolResult | None = None

    def capture(self, interrupted: ToolResult) -> ToolResult:
        if self.result is None:
            return interrupted
        return self.result.model_copy(deep=True, update={
            "success": False, "content": interrupted.content, "error": interrupted.error,
            "permission_request": None,
        })


@dataclass(frozen=True, slots=True)
class ToolInvocationContext:
    """Optional runtime context hidden behind the tool invocation interface."""

    event_queue: asyncio.Queue | None = None
    parent_tool_call_id: str = ""
    skill_reader: Callable[..., ToolResult] | None = None
    child_budgets: tuple[DelegatedBudget, ...] = ()
    parent_options: ToolExecutionOptions | None = None
    permission_negotiator: Any = None
    hook_dispatch: HookDispatchPort | None = None
    hook_context: HookContext | None = None
    budget_charge: BudgetCharge = field(default_factory=BudgetCharge)
    deletion_denials: Any = None
    completion_gate: Any = None
    # Capability-owned optional check_invocation(name, arguments) callbacks.
    # Kept off the public model schema and evaluated before tool side effects.
    capability_gates: tuple[Any, ...] = ()
    parallel_window: ParallelToolWindow | None = None
    managed_browser_click_requested: bool = False
    browser_qa_budget: ToolBudgetState | None = None
    execution_review: ExecutionReview | None = None
    was_generated: Callable[[str], bool] | None = None
    interruption_receipt: ToolInterruptionReceipt | None = None
    # Shared only by calls issued together, before the model can observe results.
    batch_token: object | None = None
    # Session-scoped background job registry when background execution is enabled.
    job_registry: Any = None
    background_result_hook: Callable[[ToolResult], Awaitable[ToolResult]] | None = None
    background_finished: Callable[[ToolResult, Iterator[str] | None], Awaitable[None]] | None = None
    reserved_kernel_id: str | None = None
    # Bound to a single model step by the engine, never passed to the guest.
    invoke_child_tool: Callable[[str, dict[str, Any]], Awaitable[ToolResult]] | None = None
    # Read-only projection for discovery. No executable targets cross this boundary.
    script_exposure_mode: str | None = None
    script_definitions: tuple[ToolDefinitionView, ...] = ()


class Tool:
    """Base class for all tools."""

    aliases: tuple[str, ...] = ()
    # Ordinary registered tools can also be called from a program. Host-only
    # controls and tools needing their own user-facing event can opt out.
    allow_in_run_code: bool = True
    # Optional wording for scripts. Parameters and execution stay native.
    script_description: str | None = None
    parallel_safe: bool = False
    supports_parallel_handoff: bool = False
    background_capable: bool = False
    allowed_during_wrapup: bool = False
    # Trusted opt-in: identical calls in one model response may share an
    # execution and its outcome (including failure). This also skips per-call
    # execution hooks for duplicates. Read-only or idempotent is not enough.
    deduplicate_within_batch: bool = False
    # Trusted interactive tools may stop the current Agent turn after a
    # successful invocation. Dynamic/MCP and ordinary tools inherit False.
    ends_turn_on_success: bool = False
    # In-call host approval waits must stay outside timed parallel batches.
    may_require_user_input: bool = False
    # Explicit opt-in for the transient Tool -> next-model-request seam. MCP and
    # ordinary tools remain unable to inject request-only user content.
    transient_followup_allowed: bool = False
    # ``None`` uses the shared context-scaled result limit. Tools with a real
    # lower operational bound may declare it explicitly; tools that already
    # self-bound output may opt out with ``math.inf`` and still hand complete
    # recoverable text to the persistence seam through
    # ``ToolResult.persistence_content``.
    max_result_size_chars: float | None = None

    def is_concurrency_safe(self, arguments: dict[str, Any]) -> bool:
        """Can this invocation overlap compatible peers in the same response?

        This must be a side-effect-free decision, including for unvalidated
        arguments. The engine rechecks it after hooks and owns group boundaries.
        It grants neither permission to execute nor permission to deduplicate.
        """
        return self.parallel_safe

    def invocation_may_require_user_input(self, arguments: dict[str, Any]) -> bool:
        """Classify an invocation before scheduling a potentially interactive batch."""
        return self.may_require_user_input

    def ends_turn_after_success(self, result: ToolResult) -> bool:
        """Whether a trusted successful result requires a user response before continuing."""
        return self.ends_turn_on_success

    def compaction_state(self) -> tuple[str, str] | None:
        """Return trusted read-only runtime state for history compaction."""

        return None

    async def create_completion_gate(self, context: CompletionContext) -> CompletionCheck | None:
        """Optionally create a trusted capability-owned gate for this run."""
        return None

    @property
    def name(self) -> str:
        """Tool name."""
        raise NotImplementedError

    @property
    def description(self) -> str:
        """Tool description."""
        raise NotImplementedError

    @property
    def parameters(self) -> dict[str, Any]:
        """Tool parameters schema (JSON Schema format)."""
        raise NotImplementedError

    async def execute(self, *args, **kwargs) -> ToolResult:  # type: ignore
        """Execute the tool with arbitrary arguments."""
        raise NotImplementedError

    def normalize_arguments(self, arguments: dict[str, Any]) -> dict[str, Any]:
        """Map compatible historical call arguments to the current schema."""
        return arguments

    def prepare_arguments(
        self,
        arguments: dict[str, Any],
    ) -> tuple[dict[str, Any], ToolResult | None]:
        """Normalize and validate call arguments, returning an error result on failure."""
        normalized = self.normalize_arguments(arguments)
        try:
            issues = validate_tool_arguments(self.parameters, normalized)
        except ToolSchemaValidationError:
            return normalized, self._invalid_schema_result()
        if issues:
            return normalized, self._invalid_arguments_result(issues)
        return normalized, None

    async def invoke_validated(
        self,
        arguments: dict[str, Any],
        *,
        context: ToolInvocationContext | None = None,
    ) -> ToolResult:
        """Execute already-validated arguments while translating invocation rejections."""
        try:
            return await self._invoke_validated(arguments, context=context)
        except ToolInvocationRejected as exc:
            return exc.to_result()

    async def invoke(
        self,
        arguments: dict[str, Any],
        *,
        context: ToolInvocationContext | None = None,
    ) -> ToolResult:
        """Validate an invocation and execute the tool implementation."""

        normalized, error = self.prepare_arguments(arguments)
        if error is not None:
            return error
        return await self.invoke_validated(normalized, context=context)

    def _invalid_schema_result(self) -> ToolResult:
        message = "tool parameter schema is invalid"
        return ToolResult(
            success=False,
            error=f"INVALID_TOOL_SCHEMA: {self.name}\n- /: {message}",
            raw_output={
                "code": "INVALID_TOOL_SCHEMA",
                "tool": self.name,
                "issues": [
                    {
                        "path": "/",
                        "keyword": "schema",
                        "message": message,
                    }
                ],
            },
        )

    def _invalid_arguments_result(
        self,
        issues: tuple[ToolArgumentIssue, ...],
    ) -> ToolResult:
        details = "\n".join(
            f"- {issue.path}: {issue.message}" for issue in issues
        )
        return ToolResult(
            success=False,
            error=f"INVALID_TOOL_ARGUMENTS: {self.name}\n{details}",
            raw_output={
                "code": "INVALID_TOOL_ARGUMENTS",
                "tool": self.name,
                "issues": [issue.to_dict() for issue in issues],
            },
        )

    async def _invoke_validated(
        self,
        arguments: dict[str, Any],
        *,
        context: ToolInvocationContext | None,
    ) -> ToolResult:
        return await self.execute(**arguments)

    def to_schema(self) -> dict[str, Any]:
        """Convert tool to Anthropic tool schema."""
        return {
            "name": self.name,
            "description": self.description,
            "input_schema": self.parameters,
        }

    def to_openai_schema(self) -> dict[str, Any]:
        """Convert tool to OpenAI tool schema."""
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters,
            },
        }


class JobAwareTool(Tool):
    """Prefer a nested run's registry over the session default."""

    uses_invocation_context = True

    async def _invoke_validated(
        self, arguments: dict[str, Any], *, context: ToolInvocationContext | None,
    ) -> ToolResult:
        return await self.execute(**arguments, _invocation_context=context)

    def _resolve_registry(self, context: ToolInvocationContext | None):
        return getattr(context, "job_registry", None) or self.job_registry


def tool_call_name_variants(name: str) -> tuple[str, ...]:
    """Return a declared tool name and its underscore-to-hyphen variant."""

    hyphenated = name.replace("_", "-")
    return (name,) if hyphenated == name else (name, hyphenated)


def build_tool_name_index(tools: Iterable[Tool]) -> dict[str, Tool]:
    """Index offered tools by canonical and compatible call names."""

    offered_tools = list(tools)
    index: dict[str, Tool] = {}
    implicit_mcp_aliases: dict[str, list[Tool]] = {}

    for tool in offered_tools:
        existing = index.get(tool.name)
        if existing is not None and existing is not tool:
            raise ValueError(f"Tool name '{tool.name}' conflicts with another tool")
        index[tool.name] = tool

    for tool in offered_tools:
        seen_aliases: set[str] = set()
        for alias in tool.aliases:
            if not alias:
                raise ValueError(f"Tool '{tool.name}' has an empty alias")
            if alias == tool.name or alias in seen_aliases:
                raise ValueError(f"Tool '{tool.name}' repeats alias '{alias}'")
            seen_aliases.add(alias)

        for declared_name in (tool.name, *tool.aliases):
            if declared_name == tool.name and getattr(tool, "mcp_tool_id", None) is not None:
                # MCP identifiers are exact. A synthesized hyphen alias must not
                # make distinct server/tool names collide or shadow native aliases.
                for call_name in tool_call_name_variants(declared_name)[1:]:
                    implicit_mcp_aliases.setdefault(call_name, []).append(tool)
                continue
            for call_name in tool_call_name_variants(declared_name):
                existing = index.get(call_name)
                if existing is not None and existing is not tool:
                    raise ValueError(
                        f"Tool alias '{call_name}' for '{tool.name}' conflicts with "
                        f"tool '{existing.name}'"
                    )
                index[call_name] = tool

    for name, targets in implicit_mcp_aliases.items():
        if len(targets) == 1 and name not in index:
            index[name] = targets[0]
    return index


class EventEmittingTool(Tool):
    """Tool that can emit progress events during execution.

    Subclasses call ``_emit(payload)`` to push structured events to a
    shared ``asyncio.Queue``.  The core loop wires the queue before
    execution and drains it in the foreground generator so events are
    yielded to consumers in real-time.
    """

    def __init__(self) -> None:
        # Set by core.py before execution to collect progress events.
        self._event_queue: asyncio.Queue | None = None
        self._parent_tool_call_id: str = ""

    async def execute_with_event_context(
        self,
        *,
        event_queue: asyncio.Queue,
        parent_tool_call_id: str,
        **kwargs: Any,
    ) -> ToolResult:
        """Execute with progress events routed to a parent tool call.

        Subclasses that are truly parallel-safe should override this if they
        need per-call context without shared mutable state.
        """
        previous_queue = self._event_queue
        previous_parent_tool_call_id = self._parent_tool_call_id
        self._event_queue = event_queue
        self._parent_tool_call_id = parent_tool_call_id
        try:
            return await self.execute(**kwargs)
        finally:
            self._event_queue = previous_queue
            self._parent_tool_call_id = previous_parent_tool_call_id

    async def _invoke_validated(
        self,
        arguments: dict[str, Any],
        *,
        context: ToolInvocationContext | None,
    ) -> ToolResult:
        if context is not None and context.event_queue is not None:
            return await self.execute_with_event_context(
                event_queue=context.event_queue,
                parent_tool_call_id=context.parent_tool_call_id,
                **arguments,
            )
        return await self.execute(**arguments)
