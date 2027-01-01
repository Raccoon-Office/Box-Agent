"""Run-scoped orchestration over caller-owned tool capabilities."""

from __future__ import annotations

import asyncio
import json
import logging
from collections import deque
from collections.abc import AsyncIterator, Callable, Iterator, Mapping
from contextlib import aclosing, nullcontext
from copy import deepcopy
from dataclasses import replace
from functools import partial
from itertools import groupby
from pathlib import Path
from time import perf_counter
from typing import TYPE_CHECKING, Any

from ...events import AgentEvent, ArtifactEvent, LLMActivityEvent, ToolCallResult, ToolCallStart
from ...tool_result_storage import is_persisted_output
from ...artifact_publication import apply_delivery_policy
from ..chat_references import DeletionDenials
from ...kernel.hook_types import HookContext, ResultText, ResultTextResolution, copy_data
from ...loop_guards import (
    FINAL_SUMMARY_EXCLUDED_TOOLS,
    delegated_tool_call_budget_wrapup_text,
    search_files_empty_result_guidance,
    search_files_result_is_empty,
    tool_call_budget_wrapup_text,
    total_tool_call_budget_wrapup_text,
)
from .convergence import (
    TOOL_CALL_CLOSEOUT_MIN_BUDGET,
    TOOL_CALL_CLOSEOUT_RESERVE,
    closeout_tool_reserve_guidance,
)
from ...schema import Message, ToolCall
from ...session_log import SessionLogDurabilityError, run_session_io, run_session_write
from ...session_trace import emit_session_trace
from ..background_delegation import batch_checks_enabled, current_jobs, wait_instruction
from ..base import (
    CancelScope,
    Tool,
    ToolInvocationContext,
    ToolInterruptionReceipt,
    ToolResult,
    bind_tool_cancellation,
)
from ..jobs import (
    BackgroundJobLimitError,
    BackgroundJobRegistry,
    format_promoted_notice,
)
from ..process_cleanup import await_cleanup, start_cleanup
from ..todo_tool import TodoReview
from ..execution_result_tool import EXECUTION_RESULT_TOOL_NAME, ExecutionReview, ReportExecutionResultTool
from ..file_change_receipts import committed_file_changes, persist_file_change
from ..delegated_budget import DelegatedBudget, bind_budgets, current_budgets
from ..local_tool_exposure import PLANNING_TOOL_NAMES
from ..sub_agent_capabilities import DELEGATION_TOOLS, MAX_DELEGATION_DEPTH, active_delegation, delegation_depth
from ..bash_tool import BashOutputResult, BashTool
from ..jupyter_tool import JupyterSandboxTool
from ..file.apply_patch_tool import ApplyPatchTool
from ..file_tools import AppendTool, EditTool, ReadTool, WriteTool
from ..staged_file_write_tool import StagedFileWriteTool
from ..image_generation_tool import GenerateImageTool
from ..browser_result_adapter import (
    _prepare_browser_snapshot_output, _prepare_browser_screenshot_output,
    _persist_browser_snapshot_output, _persist_browser_screenshot_output,
    _trace_safe_tool_raw_output,
)
from ..file_result_adapter import (
    _ModelHistoryPlaceholderRecovery, _model_history_placeholder_argument,
    _MODEL_HISTORY_PLACEHOLDER_REPAIR_LIMIT, _MODEL_HISTORY_PLACEHOLDER_TOOL_ERROR,
    _MODEL_HISTORY_PLACEHOLDER_REPAIR_GUIDANCE,
    _model_history_placeholder_recovery_error, _model_history_recovery_target,
    _record_model_history_placeholder_recovery_result,
)
from ..skill_tool import GetSkillTool
from ..web_search_policy import SearchBatch, WebSearchPolicy
from .artifact_results import (
    _RESULT_ONLY_TOOLS, _RECEIPT_TOOLS, _receipt_signatures,
    _snapshot_workspace_signatures, _detect_tool_artifacts, _detect_artifacts_in_chunks,
    _detect_regex_artifacts, _detect_changed_files, _detect_file_artifacts, _detect_text_artifacts,
)
from .budget import ToolBudgetState
from .call_contracts import (
    ToolCallRecord, ToolExecutionOptions, ToolRunContext, ToolStepControl, ToolStepSummary,
)
from .contracts import PreparedTools
from .execution import PermissionChainCompleted, _policy_decision_payload, stream_tool_permission_chain
from .preparation import prepare_tools
from .results import (
    ToolResultPipelineInput, ToolResultPipelineOutcome, finish_tool_result,
    prepare_delivery, prepare_tool_result, process_tool_result, save_child_web_result,
)
from .scheduler import (
    ToolEngine, ToolEngineActivity, ToolEngineProgress, ToolInvocationRequest,
    ToolInvocationCompleted, ToolBatchCompleted,
)
from .wait_guidance import WaitGuidance


if TYPE_CHECKING:
    from .nested import ChildToolScope

_log = logging.getLogger("box_agent.core")


async def _discover_files(operation, *args, fallback=None, **kwargs):
    """Filesystem evidence is optional. Keep execution and its result independent."""
    try:
        return await asyncio.to_thread(operation, *args, **kwargs)
    except (OSError, RuntimeError, ValueError):
        _log.warning("Tool file discovery unavailable", exc_info=True)
        return fallback


def _needs_workspace_diff(call: ToolCallRecord) -> bool:
    # A host extension can reuse a built-in name without its result contract.
    return bool(call.server_name) or call.name not in _RESULT_ONLY_TOOLS or not (
        type(call.target).__module__.startswith("box_agent.tools.")
    )


class DefaultToolEngine:
    """Keep request definitions bound to the original session's real tools.

    The catalog, MCP exposure and result store are borrowed. Creating or
    finishing a run never recreates or disposes of those session resources.
    """

    def __init__(
        self,
        *,
        tools: Mapping[str, Tool],
        tool_exposure: Any = None,
        tool_result_store: Any = None,
    ) -> None:
        self._tools = tools
        self._tool_exposure = tool_exposure
        self._tool_result_store = tool_result_store
        self._context: ToolRunContext | None = None
        self._excluded_tools: frozenset[str] = frozenset()
        self._active_calls: AsyncIterator | None = None
        self._batch_token: object | None = None
        self._job_registry: BackgroundJobRegistry | None = None

    def prepare_tools(
        self,
        *,
        is_tool_visible: Callable[[str], bool] | None = None,
    ) -> PreparedTools:
        """Prepare the model's definitions without copying tool instances."""
        if self._tool_exposure is not None and getattr(self._tool_exposure, "stable_prefix", False):
            self._tool_exposure._live_candidates = lambda tools=self._tools: tools
        prepared = prepare_tools(
            self._tools.values(), excluded=self._excluded_tools,
            tool_exposure=self._tool_exposure,
            is_tool_visible=(
                (lambda tool: is_tool_visible(tool.name))
                if is_tool_visible is not None
                else None
            ),
        )
        if "run_code" in prepared.targets:
            from ..run_code import describe_run_code

            prepared = describe_run_code(prepared)
        return prepared

    async def aconfigure_run(self, context: ToolRunContext, options: ToolExecutionOptions) -> None:
        # A pause requested before startup must take effect before dispatching file work.
        if context.run_control is not None and context.run_control.state == "pausing":
            await context.run_control.checkpoint()
        await run_session_io(self.configure_run, context, options)

    def configure_run(self, context: ToolRunContext, options: ToolExecutionOptions) -> None:
        """Bind run services once; keep every session-owned object borrowed."""
        if context.artifact_root_dir is not None:
            _log.warning(
                "artifact_root_dir is deprecated and ignored; artifact discovery uses workspace_dir"
            )
        # A delegated loop may be handed the parent's entire catalog. A restored
        # session owns its planning state, but cannot start another delegation.
        self._excluded_tools = frozenset()
        if context.nested:
            self._excluded_tools = DELEGATION_TOOLS | PLANNING_TOOL_NAMES
        elif delegation_depth(context.session_log) >= MAX_DELEGATION_DEPTH:
            self._excluded_tools = DELEGATION_TOOLS
        # Borrow only the parent's tool hooks. The child owns its loop and lifecycle hooks.
        _, parent = active_delegation.get()
        if parent is not None and parent.hook_dispatch is not None:
            context = replace(context, hook_dispatch=parent.hook_dispatch, hook_context=parent.hook_context)
        self._context, self._options = context, options
        self._deletion_denials = DeletionDenials(context.workspace_dir) if context.workspace_dir else None
        self._ancestor_budgets = current_budgets()
        self._delegated_budget = (
            DelegatedBudget(options.max_delegated_tool_calls)
            if options.max_delegated_tool_calls is not None else None
        )
        self._child_budgets = self._ancestor_budgets + (
            (self._delegated_budget,) if self._delegated_budget is not None else ()
        )
        self._budget = ToolBudgetState(
            tool_call_limits=options.tool_call_limits,
            max_tool_calls=options.max_tool_calls,
            search_files_empty_result_limit=options.search_files_empty_result_limit,
            has_publish_artifact="publish_artifact" in self._tools,
        )
        review = context.completion_gates.get(EXECUTION_RESULT_TOOL_NAME)
        if isinstance(review, ExecutionReview):
            self._budget.execution_review = review
        self._budget.sync_user_messages(
            context.messages, workspace_dir=context.workspace_dir
        )
        self._step_blocked_all_tools = False
        self._search = WebSearchPolicy(options.tool_call_limits.get("web_search", 0))
        self._recovery: _ModelHistoryPlaceholderRecovery | None = None
        self._placeholder_repairs = 0
        self._framework_errors: dict[str, int] = {}
        self._empty_search_guidance = False
        self._wait_guidance = WaitGuidance()
        self._todo_review = TodoReview(self._tools.get("todo_write") if not context.nested else None)
        self._execution_targets: dict[str, Tool] = {}
        self._job_registry = context.job_registry
        if self._job_registry is not None:
            output_directory = getattr(context.result_storage, "output_directory", None)
            self._job_registry.bind_run(
                output_dir=output_directory(context.session_id) if callable(output_directory) else None,
                session_log=context.session_log,
                inject_queue=context.inject_queue,
                turn_id=context.turn_id,
                step_getter=context.step_getter,
                is_cancelled=context.is_cancelled,
                run_control=context.run_control,
            )
        self._scheduler = ToolEngine(
            tools=self._execution_targets, is_cancelled=context.is_cancelled,
            run_control=context.run_control,
            activity_interval_seconds=options.activity_interval_seconds,
            event_poll_interval_seconds=options.event_poll_interval_seconds,
            cancel_grace_seconds=options.cancel_grace_seconds,
            max_parallel_tools=options.max_parallel_tools,
            batch_timeout_seconds=options.batch_timeout_seconds,
            tool_concurrency_limits=options.tool_concurrency_limits,
            passthrough_exceptions=(SessionLogDurabilityError,),
            # A bare SDK toolset without job controls must retain checkpoint handoff.
            adopt_job=self._adopt_background_job if self._job_registry is not None
            and "job_output" in self._tools else None,
        )

    async def aclose(self) -> None:
        if self._active_calls is not None:
            await self._active_calls.aclose()
            self._active_calls = None
        if self._job_registry is not None:
            try:
                was_cancelled = self._context is not None and self._context.is_cancelled()
                if was_cancelled or self._job_registry.has_live_jobs():
                    cleanup_task = start_cleanup(
                        self._job_registry.cancel_current_turn_jobs(
                            cause="turn_cancel" if was_cancelled else "session_end",
                        ),
                        name="background-jobs-cleanup",
                        owner=("jobs", self._job_registry.default_owner_id),
                        control=self._context.run_control if self._context is not None else None,
                    )
                    grace = self._options.cancel_grace_seconds if hasattr(self, "_options") else 2.0
                    try:
                        await await_cleanup(cleanup_task, timeout=grace)
                    except TimeoutError:
                        pass
            finally:
                self._job_registry.unbind_run()
                self._job_registry = None

    @property
    def remaining_tool_calls(self) -> int | None:
        """Hard limits only. Shared reservations may change between steps."""
        remaining = [budget.limit - budget.used for budget in self._ancestor_budgets]
        if self._options.max_tool_calls is not None:
            remaining.append(self._options.max_tool_calls - self._budget.tool_call_total)
        return min(remaining, default=None)

    def budget_guidance(self) -> list[str]:
        """Return original one-shot budget notices at the next request boundary."""
        budget, options = self._budget, self._options
        guidance = []
        for name, limit in options.tool_call_limits.items():
            if budget.tool_call_counts.get(name, 0) >= limit and name not in budget.tool_budget_wrapup_injected:
                budget.tool_budget_wrapup_injected.add(name)
                guidance.append(tool_call_budget_wrapup_text(name, limit))
        if (self._delegated_budget is not None
                and self._delegated_budget.used >= self._delegated_budget.limit
                and not budget.delegated_budget_guidance_injected):
            budget.delegated_budget_guidance_injected = True
            guidance.append(delegated_tool_call_budget_wrapup_text(options.max_delegated_tool_calls))
        if (budget.search_files_consecutive_empty_results >= options.search_files_empty_result_limit
                and not self._empty_search_guidance):
            self._empty_search_guidance = True
            guidance.append(search_files_empty_result_guidance(options.search_files_empty_result_limit))
        has_publish = "publish_artifact" in self._tools
        effective_remaining = self.remaining_tool_calls

        if (options.max_tool_calls is not None and budget.tool_call_total >= options.max_tool_calls
                and "__total__" not in budget.tool_budget_wrapup_injected):
            budget.tool_budget_wrapup_injected.add("__total__")
            guidance.append(total_tool_call_budget_wrapup_text(options.max_tool_calls))

        tools_exhausted = (
            self._step_blocked_all_tools
            or (effective_remaining is not None and effective_remaining <= 0)
        )
        if tools_exhausted:
            budget.pending_blocked_domain_guidance.clear()
            budget.pending_deliverable_guidance.clear()
            return guidance

        large_budget_candidates: list[tuple[int, int]] = []
        if (
            options.max_tool_calls is not None
            and options.max_tool_calls >= TOOL_CALL_CLOSEOUT_MIN_BUDGET
        ):
            large_budget_candidates.append(
                (options.max_tool_calls - budget.tool_call_total, options.max_tool_calls)
            )
        for ancestor in self._ancestor_budgets:
            if ancestor.limit >= TOOL_CALL_CLOSEOUT_MIN_BUDGET:
                large_budget_candidates.append((ancestor.limit - ancestor.used, ancestor.limit))
        if large_budget_candidates and not budget.closeout_reserve_guidance_injected:
            cand_rem, cand_lim = min(large_budget_candidates, key=lambda item: item[0])
            shown_rem = (
                min(cand_rem, effective_remaining)
                if effective_remaining is not None
                else cand_rem
            )
            if cand_rem <= TOOL_CALL_CLOSEOUT_RESERVE:
                budget.closeout_reserve_guidance_injected = True
                guidance.append(
                    closeout_tool_reserve_guidance(
                        max(0, shown_rem),
                        cand_lim,
                        has_publish_artifact=has_publish,
                    )
                )
        if budget.pending_blocked_domain_guidance:
            guidance.extend(budget.pending_blocked_domain_guidance)
            budget.pending_blocked_domain_guidance.clear()
        if budget.pending_deliverable_guidance:
            guidance.extend(budget.pending_deliverable_guidance)
            budget.pending_deliverable_guidance.clear()
        if notice := self._wait_guidance.take(self._job_registry):
            guidance.append(notice)
        return guidance

    def _event(self, record: ToolEngineProgress | ToolEngineActivity, step: int) -> AgentEvent:
        if isinstance(record, ToolEngineProgress):
            return record.event
        return LLMActivityEvent(step=step, payload={
            "protocol": "agent_activity_v1", "phase": "tool_running", "tool_name": record.tool_name,
        })

    def _prepare_paths(self, call: ToolCallRecord) -> str | None:
        context = self._context
        if "filename" in call.arguments and call.name in {
            "managed_browser_snapshot", "managed_browser_take_screenshot",
        }:
            # The adapter consumes this argument. Generated filenames must not distinguish retries.
            call.requested_filename = call.arguments["filename"]
            call.snapshot_target = call.screenshot_target = None
        snapshot, snapshot_error = _prepare_browser_snapshot_output(
            call.name, call.arguments, context.workspace_dir,
        )
        screenshot, screenshot_error = (None, None)
        if call.screenshot_target is None or "filename" in call.arguments:
            screenshot, screenshot_error = _prepare_browser_screenshot_output(
                call.name, call.arguments, context.workspace_dir,
            )
        # The adapters consume a managed filename. Preserve that saved target
        # when rechecking unchanged arguments after a Hook, replace it if a Hook
        # explicitly supplies a new managed target.
        if snapshot is not None:
            call.snapshot_target = snapshot
        if screenshot is not None:
            call.screenshot_target = screenshot
        return snapshot_error or screenshot_error

    def _argument_error(self, call: ToolCallRecord, summary: ToolStepSummary) -> str | None:
        context = self._context
        argument = _model_history_placeholder_argument(call.name, call.arguments)
        if argument is not None:
            if self._placeholder_repairs < _MODEL_HISTORY_PLACEHOLDER_REPAIR_LIMIT:
                summary.repair_guidance = _MODEL_HISTORY_PLACEHOLDER_REPAIR_GUIDANCE
            if self._recovery is None:
                self._recovery = _ModelHistoryPlaceholderRecovery(
                    tool_name=call.name, argument_name=argument,
                    target=_model_history_recovery_target(
                        call.name, call.arguments, context.workspace_dir,
                    ),
                    action=str(call.arguments.get("action")) if call.name == "staged_file_write" else None,
                )
            return f"{_MODEL_HISTORY_PLACEHOLDER_TOOL_ERROR} Rejected argument: {call.name}.{argument}."
        return _model_history_placeholder_recovery_error(
            self._recovery, call.name, call.arguments, context.workspace_dir,
        )

    async def _start_call(
        self, call: ToolCallRecord, prepared: PreparedTools,
        control: ToolStepControl, summary: ToolStepSummary, search: SearchBatch,
        *, allow_hosted_image_approval: bool = False,
    ) -> AsyncIterator[AgentEvent]:
        context = self._context
        path_error = self._prepare_paths(call)
        intent_error = context.policy_error(call.name, call.arguments)
        offer_error = call.resolution_error or (prepared.validate_routed_call(call.name) if call.routed else prepared.admission_error(call.name))
        if offer_error and intent_error:
            offer_error = f"{intent_error}\n{offer_error}"
        placeholder = _model_history_placeholder_argument(call.name, call.arguments)
        if summary.completed_turn_ending_tool is not None:
            call.rejection = (
                f"Skipped because interactive tool '{summary.completed_turn_ending_tool}' "
                "already completed in this model step. Resume after the user responds."
            )
        elif offer_error or intent_error:
            call.rejection = offer_error or intent_error
        elif argument_error := self._argument_error(call, summary):
            call.rejection = argument_error
        elif path_error:
            call.rejection = path_error
        elif control.allowed_names is not None and call.name not in control.allowed_names:
            call.rejection = control.blocked_reason
        elif getattr(call.target, "ends_turn_on_success", False) and (
            (has_plugin_jobs := ((jobs := current_jobs()) is not None and bool(jobs.pending)))
            or (self._job_registry is not None and self._job_registry.has_blocking_turn_jobs())
        ):
            # A user reply starts a new turn. Never strand a worker or its result
            # on the far side of that boundary. No question has been sent yet.
            if has_plugin_jobs:
                call.rejection = (
                    "Question not sent. It would end the current turn and discard outstanding jobs. "
                    f"Collect outstanding results or cancel unneeded jobs. {wait_instruction('all')} "
                    "Verify and record results, then ask the same question before proceeding."
                )
            else:
                call.rejection = (
                    "Question not sent. It would end the current turn while turn-scoped background "
                    "jobs are still running. Wait for them to finish or stop unneeded jobs with "
                    "job_kill before asking the user."
                )
        elif call.name == "web_search":
            reservation = self._search.reserve(call.arguments, search, self._budget)
            call.allowed, call.rejection = reservation.allowed, reservation.error
            call.duplicate_query = reservation.duplicate
        else:
            call.allowed, call.rejection = self._budget.reserve(
                call.name, call.arguments, workspace_dir=context.workspace_dir
            )
        call.user_visible = call.allowed or (
            placeholder is not None and self._placeholder_repairs >= _MODEL_HISTORY_PLACEHOLDER_REPAIR_LIMIT
        )
        if call.user_visible and call.name not in FINAL_SUMMARY_EXCLUDED_TOOLS:
            summary.visible_calls += 1
        yield ToolCallStart(
            tool_call_id=call.call_id, tool_name=call.name,
            arguments=deepcopy(call.arguments), user_visible=call.user_visible,
            tool_id=call.tool_id, server_name=call.server_name,
        )
        if call.user_visible and call.allowed:
            if context.hook_dispatch is not None:
                resolution = await context.hook_dispatch.before_tool(
                    self._hook_context(call, control.step, "tool.before_execution"), call.arguments,
                )
                if resolution.action == "deny":
                    call.allowed = False
                    call.rejection = f"{resolution.code}: {resolution.reason}"
                    call.hook_rejection = {
                        "code": resolution.code, "reason": resolution.reason,
                        "hook_id": resolution.hook_id, "source": resolution.source,
                    }
                else:
                    call.arguments = copy_data(resolution.arguments)
            elif context.hooks.hooks:
                call.arguments = deepcopy(await context.hooks.fire_tool_start(
                    tool_call_id=call.call_id, tool_name=call.name, arguments=call.arguments,
                ))
            if call.allowed:
                if isinstance(call.target, GetSkillTool):
                    # Key retries and record reads by effective arguments, not
                    # by the provider's varying filler text for an unused field.
                    call.arguments = call.target.normalize_arguments(call.arguments)
                final_path_error = self._prepare_paths(call)
                final_error = ((prepared.validate_routed_call(call.name) if call.routed else prepared.admission_error(call.name))
                               or context.policy_error(call.name, call.arguments)
                               or self._argument_error(call, summary) or final_path_error)
                if final_error:
                    call.allowed, call.rejection = False, final_error
                elif rejection := self._budget.reject_repeated_failure(call):
                    call.allowed, call.rejection = False, rejection
        if call.allowed and call.target is not None:
            # A hook may change the operation or introduce an approval wait.
            # Only narrow eligibility here: never cross an earlier barrier.
            if call.parallel and not allow_hosted_image_approval:
                call.parallel = (self._concurrency_safe(call)
                                 and not call.target.invocation_may_require_user_input(call.arguments))
            if call.parent_tool_call_id is None:
                await run_session_write(context.session_log, context.record_call, call, control.step)
        call.started_at = perf_counter()
        if not allow_hosted_image_approval:
            self._trace_call_request(call, control.step)

    def _trace_call_request(self, call: ToolCallRecord, step: int) -> None:
        trace = {
            "tool_name": call.name, "tool_id": call.tool_id, "server_name": call.server_name,
            "arguments": call.arguments, "allowed_to_execute": call.allowed,
            "user_visible": call.user_visible,
        }
        if call.parent_tool_call_id is not None:
            from .nested import child_argument_summary

            trace["arguments"] = child_argument_summary(call.name, call.arguments)
            trace["parent_tool_call_id"] = call.parent_tool_call_id
            trace["user_visible"] = False
        if call.parallel:
            trace["parallel"] = True
        emit_session_trace("tool.request", turn_id=self._context.turn_id, step=step,
                           tool_call_id=call.call_id, data=trace)

    def _hook_context(self, call: ToolCallRecord, step: int, event: str, **payload: Any) -> HookContext:
        """由装配层的运行身份创建本次工具调用快照。"""
        base = self._context.hook_context
        if base is None:
            raise RuntimeError("HookDispatchPort 缺少装配层提供的 Run 身份")
        if call.parent_tool_call_id is not None:
            payload["parent_tool_call_id"] = call.parent_tool_call_id
        return replace(
            base, event=event, step=step, tool_call_id=call.call_id,
            payload={"tool_name": call.name, "tool_call_id": call.call_id,
                     "arguments": call.arguments, **payload},
        )

    async def _result_text_hook(
        self, call: ToolCallRecord, step: int, result: ToolResult, *, executed: bool,
    ) -> ResultTextResolution:
        context = self._context
        text = ResultText(result.content, result.error)
        if context.hook_dispatch is not None:
            return await context.hook_dispatch.after_tool(
                self._hook_context(call, step, "tool.after_execution", executed=executed,
                                   success=result.success,
                                   user_visible=call.user_visible and call.parent_tool_call_id is None), text,
            )
        if context.hooks.hooks and call.user_visible:
            content, error = await context.hooks.fire_tool_result(
                tool_call_id=call.call_id, tool_name=call.name, success=result.success,
                content=text.content, error=text.error,
            )
            return ResultTextResolution(ResultText(content, error), modified=(content, error) != (text.content, text.error))
        return ResultTextResolution(text)

    @staticmethod
    def _background_job_label(tool_name: str, arguments: Mapping[str, Any]) -> str:
        for key in ("title", "command", "task", "code", "query", "path"):
            value = arguments.get(key)
            if isinstance(value, str) and value.strip():
                return value
        return tool_name

    def _start_background_call(self, call: ToolCallRecord, request: ToolInvocationRequest) -> ToolResult:
        tool = call.target
        assert tool is not None
        if tool.invocation_may_require_user_input(call.arguments):
            return ToolResult(
                success=False,
                error=f"BACKGROUND_NOT_SUPPORTED: tool '{call.name}' cannot run in the background.",
                raw_output={"code": "BACKGROUND_NOT_SUPPORTED", "tool": call.name},
            )
        registry = self._job_registry
        if registry is None:
            return ToolResult(
                success=False,
                error="BACKGROUND_UNAVAILABLE: background job registry is not configured.",
                raw_output={"code": "BACKGROUND_UNAVAILABLE"},
            )
        exec_args, arg_error = tool.prepare_arguments(dict(call.arguments))
        if arg_error is not None:
            return arg_error
        label = self._background_job_label(call.name, exec_args)

        async def _run_in_bg() -> ToolResult:
            result = await self._scheduler.invoke_background(replace(request, arguments=exec_args), tool)
            if result.permission_request is not None:
                return ToolResult(
                    success=False,
                    content=result.content,
                    error=(
                        "BACKGROUND_PERMISSION_REQUIRED: "
                        + (result.error or "Tool required interactive permission while running in background.")
                    ),
                    raw_output={"code": "BACKGROUND_PERMISSION_REQUIRED", "tool": call.name},
                )
            return result

        if isinstance(tool, JupyterSandboxTool):
            kernel = tool.reserve_kernel(exec_args.get("session_id"))
            if isinstance(kernel, ToolResult):
                return kernel
            request = replace(request, invocation_context=replace(request.invocation_context, reserved_kernel_id=kernel))
        try:
            job = registry.start_coroutine_job(
                kind=call.name,
                label=label,
                coro_factory=_run_in_bg,
                entry="explicit",
                invocation_context=request.invocation_context,
                origin_tool_name=call.name,
            )
        except BackgroundJobLimitError as exc:
            if isinstance(tool, JupyterSandboxTool):
                tool.release_kernel(kernel)
            return ToolResult(
                success=False,
                error=str(exc),
                raw_output={"code": "BACKGROUND_JOB_LIMIT", "active_jobs": exc.active_ids},
            )
        if isinstance(tool, JupyterSandboxTool):
            # Includes cancellation before the first instruction of the coroutine.
            job.task.add_done_callback(lambda _: tool.release_kernel(kernel))
        return ToolResult(
            success=True,
            content=(
                f"Background job started with ID: {job.job_id} ({job.kind}: {job.label}). "
                "Completion will be delivered automatically when it finishes; continue independent "
                "work or inspect/stop with job_output / job_list / job_kill."
            ),
            raw_output={
                "code": "BACKGROUND_JOB_STARTED",
                "job_id": job.job_id,
                "kind": job.kind,
            },
        )

    def _adopt_background_job(
        self,
        request: ToolInvocationRequest,
        task: asyncio.Task[Any],
        cancel_scope: CancelScope,
        receipt: ToolInterruptionReceipt,
    ) -> ToolResult | None:
        registry = self._job_registry
        if registry is None:
            return None
        label = self._background_job_label(request.tool_name, request.arguments)
        job = registry.adopt_task_job(
            kind=request.tool_name,
            label=label,
            task=task,
            cancel_scope=cancel_scope,
            receipt=receipt,
            invocation_context=request.invocation_context,
            origin_call_id=request.call_id,
            origin_tool_name=request.tool_name,
            result_extractor=lambda out: out.result if isinstance(out, ToolInvocationCompleted) else out,
        )
        if job is None:
            return None
        partial_text = ""
        if receipt.result is not None and receipt.result.content:
            partial_text = f"{receipt.result.content.rstrip()}\n\n"
        notice, raw_output = format_promoted_notice(job, detail=f"({job.kind}: {job.label})")
        return ToolResult(
            success=True,
            content=f"{partial_text}{notice}",
            raw_output=raw_output,
        )

    def _request(self, call: ToolCallRecord, prepared: PreparedTools,
                 control: ToolStepControl | None = None, search: SearchBatch | None = None,
                 summary: ToolStepSummary | None = None,
                 deliveries: list[str] | None = None) -> ToolInvocationRequest:
        error = call.rejection if not call.allowed else (prepared.validate_routed_call(call.name) if call.routed else prepared.validate_call(call.name))
        if call.allowed and call.target is None:
            error = f"Unknown tool: {call.name}"
        if isinstance(error, ToolResult):
            result = error
        else:
            result = ToolResult(
                success=False, content="", error=error or "", raw_output=call.hook_rejection,
                error_kind="business" if call.duplicate_query else None,
            ) if not call.allowed or error else None
        invocation = self._invocation_context(call)
        if call.name == "tool_search" and "run_code" in prepared.targets:
            from ..run_code import RunCodeTool

            runner = prepared.targets["run_code"]
            if type(runner) is RunCodeTool:
                invocation = replace(
                    invocation, script_exposure_mode=runner.exposure_mode,
                    script_definitions=prepared.script_definitions,
                )
        if control is not None and call.allowed and call.name == "run_code" and call.parent_tool_call_id is None:
            from ..run_code import RunCodeTool

            if type(call.target) is RunCodeTool and search is not None:
                from .nested import ChildToolScope

                assert summary is not None
                invocation = replace(invocation, invoke_child_tool=ChildToolScope(
                    call.call_id, prepared, partial(self._invoke_child_tool, control, search, summary, deliveries),
                    asyncio.Semaphore(max(1, self._options.max_parallel_tools)),
                    {name: asyncio.Semaphore(limit) for name, limit in self._options.tool_concurrency_limits.items()},
                    web_results=call.child_web_results, artifacts=call.child_artifacts,
                    native_images=call.child_images,
                ))

        def check_admission() -> str | None:
            if call.parent_tool_call_id is not None:
                from .nested import trusted_target

                # Deferred MCP targets live in the exposure catalog. The prepared
                # call below checks the catalog's current object and generation.
                if call.tool_id and getattr(self._tool_exposure, "_deferred_mcp", False):
                    current = self._tool_exposure.is_current_target(call.name, call.target)
                else:
                    current = self._tools.get(call.name) is call.target
                if not current or not trusted_target(call):
                    return f"Tool '{call.name}' is no longer available."
            issue = prepared.validate_routed_call(call.name) if call.routed else prepared.validate_call(call.name)
            return issue or self._context.policy_error(call.name, call.arguments)

        recheck = (
            call.parent_tool_call_id is not None or call.routed
            or getattr(self._tool_exposure, "stable_prefix", False)
        )
        request = ToolInvocationRequest(
            call.call_id, call.name, call.arguments, immediate_result=result,
            on_invoke=lambda: setattr(call, "invoked", True),
            invocation_context=invocation,
            admission_check=check_admission if recheck else None,
        )

        if (
            result is None
            and call.allowed
            and call.parent_tool_call_id is None
            and call.target is not None
            and getattr(call.target, "background_capable", False)
            and call.arguments.get("run_in_background") is True
        ):
            return replace(request, immediate_result=self._start_background_call(call, request))
        return request

    async def _invoke_child_tool(
        self, control: ToolStepControl, search: SearchBatch, parent_step: ToolStepSummary,
        deliveries: list[str] | None, scope: ChildToolScope, name: str, arguments: dict[str, Any],
        child_record: dict[str, Any] | None,
    ) -> ToolResult:
        """Run one tool against the parent's snapshot without opening a model step."""
        if self._active_calls is None or self._context.is_cancelled():
            return ToolResult(success=False, error="Child invocation cancelled")
        prepared = scope.prepared
        call = scope.prepare(name, arguments)
        # Keep progress and turn-ending decisions local. A write can trigger
        # the next step's completion gate even when the program later fails.
        summary = ToolStepSummary(correction_notices=parent_step.correction_notices,
                                  executed_targets=parent_step.executed_targets)
        # Programs submit individual futures. The scheduler limits concurrent
        # reads and hosted searches; admission still demotes interactive calls.
        call.parallel = self._concurrency_safe(call)
        start = self._start_call(call, prepared, control, summary, search)
        async with scope.schedule(call, start, self._can_join):
            if (call.allowed and self._options.artifact_detection_enabled
                    and self._context.workspace_dir and _needs_workspace_diff(call)):
                call.before_files = await _discover_files(
                    _snapshot_workspace_signatures, self._context.workspace_dir,
                )
            result = ToolResult(success=False, error="Child invocation interrupted")
            request = self._request(call, prepared)
            receipt = ToolInterruptionReceipt()
            # Script calls belong to this agent. Keep inherited quotas, reserving
            # this agent's delegation budget for the sub-agents it starts.
            with bind_budgets(self._ancestor_budgets):
                try:
                    async with aclosing(self._scheduler.invoke_serial(request, receipt=receipt)) as records:
                        async for record in records:
                            if isinstance(record, ToolInvocationCompleted):
                                result = record.result
                    # Keep retries in the original budget and scheduling scope. Only the
                    # parent emits public progress, including during a child retry.
                    async for _ in self._finish_call(
                        call, result, prepared, control, summary, search, set(), child_scope=scope,
                        child_request=request, child_record=child_record, child_receipt=receipt, deliveries=deliveries,
                    ):
                        pass
                except asyncio.CancelledError:
                    if child_record is not None:
                        if call.execution_result is None and receipt.result is not None:
                            # The producer committed before the scheduler could yield its result.
                            paths = scope.collect_file_changes(receipt.result.raw_output)
                            if paths or receipt.result.state_changed:
                                child_record["write_completed"] = True
                        if call.child_result is not None:
                            from .nested import child_status

                            child_record["status"] = child_status(call.child_result)
                    raise
        assert call.child_result is not None
        return call.child_result

    def _invocation_context(self, call: ToolCallRecord) -> ToolInvocationContext:
        context = self._context
        step = context.step_getter() if context.step_getter else 0

        async def background_result(result: ToolResult) -> ToolResult:
            resolution = await self._result_text_hook(call, step, result, executed=True)
            if not resolution.modified:
                return result
            # Replaced text must also take precedence over any raw persistence copy.
            return ToolResult(success=result.success, content=resolution.text.content, error=resolution.text.error)

        async def background_finished(result: ToolResult, chunks: Iterator[str] | None) -> None:
            if context.is_cancelled() or not call.invoked or result._invocation_rejected:
                return
            # A fast job may finish before its startup receipt has been committed.
            producer = replace(call, executed=True, parallel=False)
            self._budget.record_outcome(producer, result)
            artifacts, after = await self._collect_artifacts(
                producer, result, result.content, result.content, set(), chunks,
            )
            context.background_artifacts.extend(artifacts)
            if call.name in {"bash", "execute_code"}:
                self._observe_script_result(
                    producer, result, {Path(a.abs_path) for a in artifacts}, call.before_files, after,
                )
            else:
                self._budget.observe_completed_call(call.name, call.arguments, result, workspace_dir=context.workspace_dir)

        return ToolInvocationContext(
            background_finished=background_finished,
            background_result_hook=background_result if context.hook_dispatch or context.hooks.hooks else None,
            parent_tool_call_id=call.call_id, skill_reader=self._context.skill_reader,
            batch_token=self._batch_token,
            child_budgets=self._child_budgets, budget_charge=call.budget_charge,
            parent_options=self._options, permission_negotiator=context.permission_negotiator,
            hook_dispatch=context.hook_dispatch, hook_context=context.hook_context,
            deletion_denials=self._deletion_denials,
            completion_gate=self._context.completion_gates.get(call.name),
            execution_review=self._budget.execution_review,
            was_generated=self._budget.generated_paths.__contains__,
            capability_gates=tuple(self._context.completion_gates.values()),
            managed_browser_click_requested=self._context.managed_browser_click_requested,
            browser_qa_budget=self._budget if call.name == "browser_repl_js" else None,
            job_registry=self._job_registry,
        )

    def _log_result(self, call: ToolCallRecord, result: ToolResult) -> None:
        if self._context.logger:
            self._context.logger.log_tool_result(
                tool_name=call.name, arguments=call.arguments, result_success=result.success,
                result_content=result.content if result.success else None,
                result_error=result.error if not result.success else None,
                raw_output=_trace_safe_tool_raw_output(result.raw_output),
                tool_id=call.tool_id, server_name=call.server_name,
                **({"parent_tool_call_id": call.parent_tool_call_id} if call.parent_tool_call_id is not None else {}),
            )

    def _observe_script_result(
        self, call: ToolCallRecord, result: ToolResult, paths: set[Path],
        before: dict[Path, tuple[int, int]] | None,
        after: dict[Path, tuple[int, int]] | None,
    ) -> None:
        if not call.executed or call.name not in {"bash", "execute_code"}:
            return
        changed = {}
        if result.success and before is not None and after is not None:
            for path in paths:
                signature = after.get(path)
                if signature is not None and before.get(path) != signature:
                    changed[path] = signature
        intermediate = (result.raw_output or {}).get("type") == "intermediate_asset"
        tracked_changed = (
            before is not None and (after is not None or not result.success) and not intermediate
            and self._budget.observe_deliverable_revisions(before, after, workspace_dir=self._context.workspace_dir)
        )
        if changed and not intermediate:
            self._budget.observe_generated_files(changed, workspace_dir=self._context.workspace_dir)
            if call.parent_tool_call_id and self._context.workspace_dir:
                from .nested import ChildReply

                reply = call.child_result
                if isinstance(reply, ChildReply) and reply.write_paths is not None:
                    root = Path(self._context.workspace_dir).resolve()
                    reply.write_paths = sorted(p.relative_to(root).as_posix() for p in changed if p.is_relative_to(root))
                    reply.write_completed = bool(reply.write_paths)
        # Observe after discovery so render words in a generator cannot count
        # that same invocation as both an independent check and a repair.
        self._budget.observe_completed_call(
            call.name, call.arguments, result, workspace_dir=self._context.workspace_dir,
            allow_render_check=(
                before is not None and after is not None and not changed and not tracked_changed and not intermediate
            ),
        )

    async def _finish_call(
        self, call: ToolCallRecord, result: ToolResult,
        prepared: PreparedTools, control: ToolStepControl,
        summary: ToolStepSummary, search: SearchBatch, emitted_paths: set,
        *, skip_result_hooks: bool = False, preserve_result_on_cancel: bool = False,
        child_scope: ChildToolScope | None = None, child_request: ToolInvocationRequest | None = None,
        child_record: dict[str, Any] | None = None,
        child_receipt: ToolInterruptionReceipt | None = None,
        deliveries: list[str] | None = None,
    ) -> AsyncIterator[AgentEvent]:
        context = self._context
        if call.parent_tool_call_id is None:
            self._log_result(call, result)
        if not result.success and result.permission_request:
            if context.permission_negotiator:
                def retry_offer_error() -> str | None:
                    if child_request is not None:
                        # Each permission gate can be followed by a new admission failure.
                        call.invoked = False
                    validate = prepared.validate_routed_call if call.routed else prepared.validate_call
                    return validate(call.name) or context.policy_error(call.name, call.arguments)

                async with aclosing(stream_tool_permission_chain(
                    result=result, permission_negotiator=context.permission_negotiator,
                    approval_wait=child_scope.approval_wait if child_scope else None,
                    tool_name=call.name, tool=call.target, arguments=call.arguments,
                    retry_offer_error=retry_offer_error,
                    retry_records=lambda approval: self._scheduler.invoke_serial(
                        replace(child_request, approved_permission_request=approval)
                        if child_request is not None else ToolInvocationRequest(
                            call.call_id, call.name, call.arguments,
                            approved_permission_request=approval,
                            invocation_context=self._invocation_context(call),
                            on_invoke=lambda: setattr(call, "invoked", True),
                            admission_check=retry_offer_error if call.routed or getattr(self._tool_exposure, "stable_prefix", False) else None,
                        ),
                        receipt=child_receipt,
                    ),
                    on_retry=None if child_request is not None else lambda retry: self._log_result(call, retry),
                )) as records:
                    async for record in records:
                        if isinstance(record, PermissionChainCompleted):
                            result, call.policy_decision = record.result, record.policy_decision
                            if self._deletion_denials and call.policy_decision and call.policy_decision.get("decision") == "denied":
                                await run_session_io(
                                    self._deletion_denials.record, call.name, call.arguments, result.permission_request or {},
                                )
                        else:
                            yield self._event(record, control.step)
            else:
                call.policy_decision = _policy_decision_payload(
                    tool_name=call.name, permission_request=result.permission_request, decision="requested",
                )
        # Shared budget and search updates are synchronous on the event loop.
        # Never hold the admission lock across result hooks or storage.
        # Keep the actual execution outcome apart from adaptations and Hook
        # display changes. Large result payloads are referenced, not recopied.
        call.execution_result = result
        if isinstance(call.target, WriteTool) and result.success:
            raw = result.raw_output or {}
            if raw.get("created") is True and raw.get("temporary") is True and raw.get("sha256") and raw.get("path"):
                bash = self._tools.get("bash")
                if isinstance(bash, BashTool):
                    bash.owned_file_cleanup.record(raw["path"], sha256=raw["sha256"])
        call.executed = bool(
            call.invoked and not result.permission_request
            and not result._invocation_rejected
            and (result.raw_output or {}).get("code") not in {"INVALID_TOOL_SCHEMA", "INVALID_TOOL_ARGUMENTS"}
        )
        deferred = (result.raw_output or {}).get("code") in {"BACKGROUND_JOB_STARTED", "BACKGROUND_JOB_PROMOTED"}
        # Preserve execution facts before cancellable hooks. Paths and text still require delivery.
        if child_record is not None and call.executed:
            if result.state_changed or any(committed_file_changes(result.raw_output)):
                child_record["write_completed"] = True
            if deferred and isinstance(call.target, BashTool) and isinstance(result, BashOutputResult) and result.bash_id:
                child_record["job_id"] = result.bash_id
        # Delegated reads can fail validation before on_invoke. Count retries
        # without marking a rejected read as executed or charging its parent.
        if (call.executed and not deferred) or (
            (result.raw_output or {}).get("code") == "INVALID_TOOL_ARGUMENTS"
            and (
                (call.allowed and call.name == "read_file" and isinstance(call.target, ReadTool))
                or (call.invoked and isinstance(call.target, ReportExecutionResultTool))
            )
        ):
            result = self._budget.record_outcome(call, result)
        if control.result_transform is not None:
            result = control.result_transform(call.name, result)
        with bind_tool_cancellation(context.is_cancelled):
            result = await persist_file_change(context.workspace_dir, call.snapshot_target,
                                              lambda target: _persist_browser_snapshot_output(result, target))
            result = await persist_file_change(context.workspace_dir, call.screenshot_target,
                                              lambda target: _persist_browser_screenshot_output(result, target))
        published_output = apply_delivery_policy(result.raw_output, context.workspace_dir)
        if published_output is not result.raw_output:
            result = result.model_copy(update={"raw_output": published_output})
        # Skill text remains an ordinary tool result. The reader has already
        # applied its shared request budget; no system activation is performed.
        result, blocks, tokens = context.validate_followup(
            result, call.target, control.pending_followup_tokens + summary.transient_tokens,
        )
        if blocks:
            summary.transient_blocks.extend(blocks)
            summary.transient_tokens += tokens
        self._recovery = _record_model_history_placeholder_recovery_result(
            self._recovery, call.name, call.arguments, result,
        )
        self._wait_guidance.observe(call.name, call.arguments, result)
        if call.executed:
            if call.screenshot_target is not None and result.success:
                self._budget.record_generated_path(
                    str(call.screenshot_target.resolve(strict=False))
                )
            if not deferred and call.name not in {"bash", "execute_code"}:
                self._budget.observe_completed_call(
                    call.name,
                    call.arguments,
                    result,
                    workspace_dir=context.workspace_dir,
                )
        if call.name == "search_files":
            if search_files_result_is_empty(result):
                self._budget.search_files_consecutive_empty_results += 1
            elif result.success:
                self._budget.search_files_consecutive_empty_results = 0
        if call.executed and call.target is not None:
            summary.executed_targets.append(call.target)
        if result.success:
            summary.successful_tools.add(call.name)
            if isinstance(call.target, ReportExecutionResultTool) and result.raw_output:
                summary.reported_outcome = result.raw_output.get("outcome")
            if (result.content or "").strip() and not search_files_result_is_empty(result):
                summary.made_progress = True
            if call.allowed and call.target is not None and call.target.ends_turn_after_success(result):
                summary.completed_turn_ending_tool = call.name
        content, error = result.content, result.error
        text_resolution = None
        result_control = context.run_control if preserve_result_on_cancel else None

        def result_hook_scope():
            task = asyncio.current_task()
            if result_control is None or result_control.cancelled or task is None:
                return nullcontext()
            # Interrupt a waiting hook while the batch still owns result recording.
            return result_control.own_invocations(lambda: result_control.cancel_task(task, result_control))

        hooks_interrupted = preserve_result_on_cancel and context.is_cancelled()
        if not skip_result_hooks and not hooks_interrupted:
            try:
                with result_hook_scope():
                    text_resolution = await self._result_text_hook(call, control.step, result, executed=call.executed)
            except asyncio.CancelledError:
                if not preserve_result_on_cancel or not context.is_cancelled():
                    if child_scope is not None and call.executed:
                        # The writer committed, but the hook never cleared the result for delivery.
                        child_scope.collect_file_changes(result.raw_output)
                    raise
                hooks_interrupted = True
        if not skip_result_hooks and hooks_interrupted:
            # Record the execution outcome without publishing text the hook did not clear.
            cancelled_text = (
                ResultText("Image generated before cancellation.") if result.success
                else ResultText("", "Tool result processing was cancelled.")
            )
            text_resolution = ResultTextResolution(cancelled_text, suppressed=True, modified=True)
        if text_resolution is not None:
            content, error = text_resolution.text.content, text_resolution.text.error
        suppressed = bool(text_resolution and text_resolution.suppressed)
        hook_text_modified = bool(text_resolution and text_resolution.modified) or suppressed
        if (call.executed and result.success and not deferred and not hook_text_modified
                and isinstance(call.target, (
                    WriteTool, EditTool, AppendTool, StagedFileWriteTool, ApplyPatchTool, ReadTool,
                ))):
            self._todo_review.observe(call.name, result, control.step, workspace_dir=call.target.workspace_dir)
        pipeline = ToolResultPipelineInput(
            messages=context.messages, tool_call_id=call.call_id, tool_name=call.name,
            arguments=call.arguments, result=result, visible_content=content, visible_error=error,
            result_storage=context.result_storage, tool=call.target, session_id=context.session_id,
            resource_ledger=context.resource_ledger, web_search_seen_result_keys=self._search.seen_result_keys,
            framework_error_counts=self._framework_errors,
            user_visible=call.user_visible and child_scope is None,
            parent_tool_call_id=call.parent_tool_call_id,
            emit_legacy_permission_request=not context.permission_negotiator,
            policy_decision=call.policy_decision, tool_id=call.tool_id, server_name=call.server_name,
            turn_id=context.turn_id, step=control.step, started_at=call.started_at,
            parallel=call.parallel, commit_result=context.commit_result,
            hook_text_modified=bool(text_resolution and text_resolution.modified) or suppressed,
            child_web_results=call.child_web_results,
            child_images=call.child_images,
            correction_observer=context.correction_observer, executed=call.executed,
        )
        if child_scope is None:
            outcome = await run_session_write(context.session_log, process_tool_result, pipeline)
        else:
            outcome = await self._deliver_child(call, child_scope, pipeline, suppressed, deliveries)

        if outcome.correction_notice is not None:
            summary.correction_notices.append(outcome.correction_notice)
        if (call.name == "tool_search" and call.requested_name == "tool_search"
                and result.success and self._tool_exposure is not None
                and getattr(self._tool_exposure, "stable_prefix", False)):
            self._tool_exposure.record_search_result(call.call_id, result.content)
        self._search.record_result(outcome, search)
        if context.hook_dispatch is not None and not context.is_cancelled():
            try:
                with result_hook_scope():
                    await context.hook_dispatch.observe(self._hook_context(
                        call, control.step, "tool.finished", executed=call.executed,
                        success=call.child_result.success if call.child_result is not None else result.success,
                        user_visible=pipeline.user_visible,
                        content=outcome.visible_content, error=outcome.visible_error,
                        suppressed=suppressed,
                        hook_source=text_resolution.source if text_resolution else None,
                        hook_rejection=call.hook_rejection,
                    ))
            except asyncio.CancelledError:
                if not preserve_result_on_cancel or not context.is_cancelled():
                    raise
        if child_scope is None:
            artifacts, after = await self._collect_artifacts(
                call, result, content, outcome.visible_content, emitted_paths,
            )
            if not call.parallel and not deferred:
                self._observe_script_result(
                    call, result, {Path(artifact.abs_path) for artifact in artifacts},
                    call.before_files, after,
                )
            for event in outcome.events:
                yield event
            # Retain the latest version per path even if the parent fails.
            if call.child_artifacts:
                call.child_artifacts.update((item.abs_path, item) for item in artifacts)
                artifacts = list(call.child_artifacts.values())
            for artifact in artifacts:
                yield artifact
        elif call.executed and (_needs_workspace_diff(call) or call.name in _RECEIPT_TOOLS
                                or result._artifact_evidence_files
                                or (result.raw_output or {}).get("file_changes_version") == 2
                                or (result.raw_output or {}).get("type") in {"artifact", "intermediate_asset"}):
            artifacts, after = await self._collect_artifacts(
                call, result, content, outcome.visible_content, emitted_paths,
            )
            if not call.parallel:
                self._observe_script_result(
                    call, result, {Path(artifact.abs_path) for artifact in artifacts},
                    call.before_files, after,
                )
            for artifact in artifacts:
                child_scope.artifacts[artifact.abs_path] = replace(artifact, tool_call_id=child_scope.parent_id)

    async def _deliver_child(
        self, call: ToolCallRecord, scope: ChildToolScope, data: ToolResultPipelineInput, suppressed: bool,
        deliveries: list[str] | None,
    ) -> ToolResultPipelineOutcome:
        from .nested import ChildReply, child_argument_summary, child_reply

        # Dedupe and bind without suspending between reading and updating seen keys.
        prepared = prepare_tool_result(data)
        reply = child_reply(call, data.result, data.visible_content, data.visible_error, prepared=prepared)

        # Only approved values can cross into the script.
        modified = prepared.modified or suppressed or call.execution_result is None or (
            data.visible_content != call.execution_result.content or data.visible_error != call.execution_result.error
            or data.result.success != call.execution_result.success
        )
        # Only explicit full captures need native storage before the parent commits.
        capture = data.result.persistence_content is not None or data.result._model_context_stream is not None
        if deliveries is not None and call.executed and not modified and capture:
            message, _ = await run_session_io(prepare_delivery, data, prepared)
            if is_persisted_output(message.content):
                deliveries.append(f"{call.name}: {message.content.splitlines()[1]}")
            else:
                deliveries.append(f"{call.name}: Full output unavailable. Only a preview was retained.")
        arguments = {} if modified else call.arguments
        if call.executed and isinstance(reply, ChildReply):
            scope.collect_result(reply, data.result, arguments, modified=modified)
        if (call.name in {"web_search", "web_extract"} and call.executed
                and reply.success and reply.content and not suppressed):
            source = {"tool": call.name, "child_call_id": call.call_id}
            key = "query" if call.name == "web_search" else "url"
            value = arguments.get(key) or arguments.get(key.capitalize())
            if isinstance(value, str):
                source[key] = value
            entry = await run_session_io(
                save_child_web_result, data.result_storage, data.session_id, source, reply.content,
                web_search_payload=prepared.web_search_payload,
            )
            scope.web_results.append(entry)

        filtered = ToolResult(success=reply.success, content=reply.content, error=reply.error)
        audit = replace(data, result=filtered, arguments=arguments, policy_decision=None)

        def finalize() -> ToolResultPipelineOutcome:
            if self._context.logger:
                try:
                    diagnostic = child_argument_summary(call.name, arguments)
                    self._log_result(replace(call, arguments=diagnostic), filtered)
                except Exception:
                    _log.warning("Child tool result logging failed for %s", call.call_id)
            outcome = finish_tool_result(audit, prepared)
            # run_session_io settles this worker even when its await is cancelled.
            # Only a completed audit confirms a child, never a pending hook or archive.
            call.child_result = reply
            return outcome

        # The session logger and correction observer are stateful. Serialize
        # only those writers, never tool execution, result hooks or archives.
        async with scope.audit:
            return await run_session_io(finalize)

    async def _collect_artifacts(
        self, call: ToolCallRecord, result: ToolResult, content: str, visible_content: str, emitted_paths: set[str],
        chunks: Iterator[str] | None = None,
    ) -> tuple[list[ArtifactEvent], dict[Path, tuple[int, int]] | None]:
        context = self._context
        # A receipt can contain arbitrary source text. Terminal reads replay
        # output already attributed to the producer, including repeat reads.
        raw = result.raw_output or {}
        if raw.get("code") == "BACKGROUND_JOB_STARTED" or (
            call.name in {"job_output", "job_kill"} and (raw.get("job") or {}).get("status") == "completed"
        ):
            return [], None
        artifacts = []
        after = None
        temporary = raw.get("temporary") is True
        if self._options.artifact_detection_enabled and result.success and context.workspace_dir and not temporary:
            if content == result.content:
                call.artifact_evidence_files = result._artifact_evidence_files
            # Shared delivery may bound a large tool result after hooks have
            # filtered it. Scan that already-existing text in bounded chunks.
            if (call.name != "web_search" and len(content) > 65536
                    and len(visible_content) < len(content)):
                call.artifact_evidence_text = content
            if call.parallel:
                if call.user_visible:
                    artifacts, paths = await _discover_files(
                        _detect_regex_artifacts,
                        call.call_id, call.name, visible_content, result.raw_output,
                        context.workspace_dir, fallback=([], set()),
                    )
                    emitted_paths.update(paths)
            else:
                if _needs_workspace_diff(call):
                    after = await _discover_files(_snapshot_workspace_signatures, context.workspace_dir)
                elif call.name in _RECEIPT_TOOLS:
                    call.before_files = {}
                    after = await _discover_files(_receipt_signatures, context.workspace_dir, raw)
                if chunks is not None:
                    return await run_session_io(
                        _detect_artifacts_in_chunks, call.call_id, call.name, chunks, context.workspace_dir, call.before_files, after,
                    ), after
                artifacts = await _discover_files(
                    _detect_tool_artifacts, call.call_id, call.name, visible_content, result.raw_output,
                    call.before_files, after, context.workspace_dir, fallback=[],
                )
                if raw.get("type") == "intermediate_asset":
                    _, protected = await _discover_files(
                        _detect_regex_artifacts, call.call_id, call.name, "", result.raw_output, context.workspace_dir,
                        fallback=([], set()),
                    )
                    emitted_paths.update(protected)
            # Only use the tool-owned evidence when hooks did not replace its
            # result text. Never infer an evidence path from model-visible text.
            if call.artifact_evidence_files and (not call.parallel or call.user_visible):
                extra = await _discover_files(
                    _detect_file_artifacts, call.call_id, call.name, call.artifact_evidence_files,
                    context.workspace_dir,
                    None if call.parallel else call.before_files,
                    None if call.parallel else after,
                    {artifact.abs_path for artifact in artifacts} | emitted_paths, fallback=[],
                )
                artifacts.extend(extra)
                emitted_paths.update(artifact.abs_path for artifact in extra)
            if call.artifact_evidence_text and (not call.parallel or call.user_visible):
                extra = await _discover_files(
                    _detect_text_artifacts, call.call_id, call.name, call.artifact_evidence_text,
                    context.workspace_dir,
                    None if call.parallel else call.before_files,
                    None if call.parallel else after,
                    {artifact.abs_path for artifact in artifacts} | emitted_paths, fallback=[],
                )
                artifacts.extend(extra)
                emitted_paths.update(artifact.abs_path for artifact in extra)
        return artifacts, after

    async def execute_calls(self, prepared: PreparedTools, calls: list[ToolCall],
                            control: ToolStepControl) -> AsyncIterator[AgentEvent | ToolStepSummary]:
        if self._context is None:
            raise RuntimeError("Tool engine run has not been configured")
        if self._active_calls is not None:
            raise RuntimeError("A tool step is already running")
        async with aclosing(self._execute_calls(prepared, calls, control)) as records:
            self._active_calls = records
            self._batch_token = object()
            try:
                async for record in records:
                    yield record
            finally:
                self._active_calls = None
                self._batch_token = None

    @staticmethod
    def _concurrency_safe(call: ToolCallRecord) -> bool:
        # A question runs alone. Its result decides whether later calls may run.
        if (call.target is None or call.resolution_error or call.target.ends_turn_on_success
                or _model_history_placeholder_argument(call.name, call.arguments)):
            return False
        try:
            return call.target.is_concurrency_safe(call.arguments) is True
        except Exception:
            # Classification is optional. Normal invocation still owns validation.
            _log.warning("tool/concurrency decision failed for %s; running serially", call.name)
            return False

    @staticmethod
    def _can_join(first: ToolCallRecord, candidate: ToolCallRecord) -> bool:
        if not candidate.parallel:
            return False
        # Delegation and image generation may write files. Their own safeguards
        # cover peers of the same tool, not arbitrary readers of those files.
        if first.name in {"sub_agent", "generate_image"} or candidate.name in {"sub_agent", "generate_image"}:
            return first.target is candidate.target
        return True

    @staticmethod
    def _parallel_hosted_image_tool(calls: list[ToolCallRecord]) -> GenerateImageTool | None:
        tool = calls[0].target if len(calls) > 1 else None
        if not isinstance(tool, GenerateImageTool):
            return None
        if any(call.target is not tool or not call.parallel for call in calls):
            return None
        return tool if tool.can_parallelize_hosted_batch([call.arguments for call in calls]) else None

    async def _execute_calls(self, prepared: PreparedTools, calls: list[ToolCall],
                             control: ToolStepControl) -> AsyncIterator[AgentEvent | ToolStepSummary]:
        context = self._context
        self._budget.sync_user_messages(
            context.messages, workspace_dir=context.workspace_dir
        )
        self._step_blocked_all_tools = (
            control.allowed_names is not None and len(control.allowed_names) == 0
        )
        self._execution_targets.clear()
        self._execution_targets.update(prepared.targets)
        self._execution_targets.update(prepared.routed_targets)
        summary, search = ToolStepSummary(), SearchBatch()
        unique, first_by_signature = [], {}
        duplicates_after: dict[str, list[tuple[ToolCallRecord, ToolCallRecord]]] = {}
        for original in calls:
            normalized, routed, resolution_error = prepared.resolve_call(original)
            if not routed:
                normalized = prepared.canonicalize_calls([original])[0]
            name, arguments = normalized.function.name, normalized.function.arguments
            # Apply routing only to model calls, after canonicalizing aliases and refs.
            if not resolution_error and name in prepared.script_routes:
                resolution_error = f"Use run_code with {prepared.script_routes[name]} instead of calling {name} directly."
            deduplicate = prepared.allows_batch_deduplication(name)
            signature = (
                name, json.dumps(arguments, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
            ) if deduplicate else None
            tool_id, server_name = prepared.target_identity(name)
            call = ToolCallRecord(normalized.id, original.function.name, name, arguments,
                                  (prepared.routed_targets.get(name) if routed else prepared.targets.get(name)), tool_id, server_name,
                                  routed=routed, resolution_error=resolution_error)
            if deduplicate and signature in first_by_signature:
                # Anchor each skipped reply to the previous result slot. Its
                # execution source can be much earlier (e.g. A B A C).
                duplicates_after.setdefault(unique[-1].call_id, []).append((call, first_by_signature[signature]))
            else:
                if deduplicate:
                    first_by_signature[signature] = call
                unique.append(call)
        if duplicates_after:
            _log.info("tool/dedupe skipped=%d unique=%d", len(calls) - len(unique), len(unique))
        for call in unique:
            call.parallel = self._concurrency_safe(call)
        hosted_image_tool = self._parallel_hosted_image_tool(unique)
        allow_hosted_image_approval = hosted_image_tool is not None
        # In-call approval waits still need protection from the parallel batch timeout.
        if not allow_hosted_image_approval and any(
            call.target is not None and call.target.invocation_may_require_user_input(call.arguments)
            for call in unique
        ):
            for call in unique:
                call.parallel = False
        outcomes: dict[str, bool] = {}

        async def finish_duplicates(call: ToolCallRecord) -> AsyncIterator[AgentEvent]:
            for duplicate, source in duplicates_after.get(call.call_id, ()):
                duplicate_events = await run_session_write(
                    context.session_log, self._finish_duplicate, duplicate, source,
                    outcomes.get(source.call_id), control.step,
                )
                if context.hook_dispatch is not None and not context.is_cancelled():
                    final = duplicate_events[-1]
                    await context.hook_dispatch.observe(self._hook_context(
                        duplicate, control.step, "tool.finished", executed=False,
                        success=final.success, content=final.content, error=final.error,
                        duplicate_of=source.call_id, user_visible=False,
                    ))
                for event in duplicate_events:
                    yield event

        async def finish_serial(
            call: ToolCallRecord, *, cancelled_before_invocation: bool = False,
        ) -> AsyncIterator[AgentEvent]:
            deliveries: list[str] = []
            if cancelled_before_invocation:
                result = ToolResult(success=False, error="Tool execution cancelled before invocation.")
            else:
                # A reclassified call can wait for a preceding parallel batch.
                if (self._options.artifact_detection_enabled and call.allowed
                        and call.user_visible and context.workspace_dir and _needs_workspace_diff(call)):
                    call.before_files = await _discover_files(_snapshot_workspace_signatures, context.workspace_dir)
                result = ToolResult(success=False, error="Tool execution interrupted — no result returned.")
                request = self._request(call, prepared, control, search, summary, deliveries)
                async with aclosing(self._scheduler.invoke_serial(request)) as records:
                    async for record in records:
                        if isinstance(record, ToolInvocationCompleted):
                            result = record.result
                        else:
                            yield self._event(record, control.step)
            if deliveries:
                receipt = "\n".join(deliveries)
                result.content = f"{result.content}\n{receipt}" if result.content else receipt
                if result.model_context is not None:
                    result.model_context += "\n" + receipt
            skip_result_hooks = cancelled_before_invocation
            if not cancelled_before_invocation and (
                allow_hosted_image_approval and context.is_cancelled() and not result.success
            ):
                # Finish with a safe cancellation message if result hooks can no longer run.
                result = ToolResult(success=False, error="Tool execution cancelled before completion.")
                skip_result_hooks = True
            async with aclosing(self._finish_call(
                call, result, prepared, control, summary, search, set(), skip_result_hooks=skip_result_hooks, deliveries=deliveries,
                preserve_result_on_cancel=allow_hosted_image_approval,
            )) as events:
                async for event in events:
                    if isinstance(event, ToolCallResult):
                        outcomes[call.call_id] = event.success
                    yield event
            async for event in finish_duplicates(call):
                yield event

        async def finish_parallel(parallel: list[ToolCallRecord]) -> AsyncIterator[AgentEvent]:
            await run_session_write(context.session_log, context.flush_calls)
            # Hooks may demote a call. Only snapshot an admitted batch with
            # a producer that actually needs workspace change evidence.
            diff_calls = {
                call.call_id for call in parallel
                if call.allowed and call.user_visible and _needs_workspace_diff(call)
            }
            before = None
            if diff_calls and self._options.artifact_detection_enabled and context.workspace_dir:
                before = await _discover_files(_snapshot_workspace_signatures, context.workspace_dir)
            results = {}
            emitted = set()
            artifact_results = {}
            observed_paths = {}
            after = None
            requests = [self._request(call, prepared) for call in parallel]
            # A hook or rejection can leave just one read. Keep parallel result
            # delivery, but don't impose a batch deadline on that read.
            lone_read = (
                parallel[0].name != "generate_image"
                and not any(getattr(call.target, "supports_parallel_handoff", False) for call in parallel)
                and sum(request.immediate_result is None for request in requests) <= 1
            )
            async with aclosing(self._scheduler.invoke_parallel(
                requests, wait_for_host_approval=allow_hosted_image_approval,
                apply_batch_timeout=not lone_read,
            )) as records:
                async for record in records:
                    if isinstance(record, ToolBatchCompleted):
                        results = {outcome.call_id: outcome.result for outcome in record.outcomes}
                        if allow_hosted_image_approval:
                            # Keep scheduler cancellation ownership until every image has a result record.
                            break
                    else:
                        yield self._event(record, control.step)
                # Keep the input order when committing results and building history.
                for call in parallel:
                    result = results.get(call.call_id, ToolResult(
                        success=False, content="", error="Tool execution interrupted — no result returned.",
                    ))
                    call_artifacts = []
                    async with aclosing(self._finish_call(
                        call, result, prepared, control, summary, search, emitted,
                        preserve_result_on_cancel=allow_hosted_image_approval,
                    )) as events:
                        async for event in events:
                            if isinstance(event, ToolCallResult):
                                outcomes[call.call_id] = event.success
                                # Partial failures may still have committed usable outputs.
                                if call.call_id in diff_calls and not (event.raw_output or {}).get("temporary"):
                                    artifact_results[call.call_id] = (
                                        event.content,
                                        call.artifact_evidence_files,
                                        call.artifact_evidence_text,
                                        call.name,
                                        call_artifacts,
                                    )
                            elif isinstance(event, ArtifactEvent):
                                call_artifacts.append(event)
                            yield event
                    async for event in finish_duplicates(call):
                        yield event
            if artifact_results and before is not None:
                after = await _discover_files(_snapshot_workspace_signatures, context.workspace_dir)
                for call_id, (content, evidence_files, evidence_text, tool_name, call_artifacts) in artifact_results.items():
                    changed_paths = observed_paths.setdefault(call_id, set())
                    for artifact in await _discover_files(
                        _detect_changed_files, call_id, before, after, emitted, context.workspace_dir, content=content,
                        changed_paths=changed_paths, fallback=[],
                    ):
                        emitted.add(artifact.abs_path)
                        call_artifacts.append(artifact)
                        yield artifact
                    extra = await _discover_files(
                        _detect_file_artifacts, call_id, tool_name, evidence_files,
                        context.workspace_dir, before, after, emitted,
                        changed_paths=changed_paths, fallback=[],
                    )
                    for artifact in extra:
                        emitted.add(artifact.abs_path)
                        call_artifacts.append(artifact)
                        yield artifact
                    if evidence_text:
                        extra = await _discover_files(
                            _detect_text_artifacts, call_id, tool_name, evidence_text,
                            context.workspace_dir, before, after, emitted,
                            changed_paths=changed_paths, fallback=[],
                        )
                        for artifact in extra:
                            emitted.add(artifact.abs_path)
                            call_artifacts.append(artifact)
                            yield artifact
                    changed_paths.update(Path(artifact.abs_path) for artifact in call_artifacts)
            for call in parallel:
                if call.execution_result is not None:
                    self._observe_script_result(
                        call, call.execution_result,
                        observed_paths.get(call.call_id, set()) if outcomes.get(call.call_id) else set(),
                        before, after,
                    )

        # Consume only a compatible prefix. Never start a later hook across
        # a known barrier. A hook that downgrades a call ends this prefix.
        pending = deque(unique)
        while pending and not context.is_cancelled():
            parallel, serial = [], []
            # A skipped call needs only its ordered result, outside the batch timeout.
            if summary.completed_turn_ending_tool is not None:
                pending[0].parallel = False
            while pending and (not parallel or self._can_join(parallel[0], pending[0])):
                call = pending.popleft()
                async for event in self._start_call(
                    call, prepared, control, summary, search,
                    allow_hosted_image_approval=allow_hosted_image_approval,
                ):
                    yield event
                if not call.parallel:
                    serial.append(call)
                    break
                parallel.append(call)

            if hosted_image_tool is not None:
                # Recheck the entire hosted batch against the hooks' final paths.
                if (not all(self._concurrency_safe(call) for call in parallel if call.allowed)
                        or not hosted_image_tool.can_parallelize_hosted_batch(
                            [call.arguments for call in parallel if call.allowed],
                        )):
                    serial, parallel = parallel, []
                    for call in serial:
                        call.parallel = False
                    await run_session_write(context.session_log, context.flush_calls)
                for call in parallel or serial:
                    self._trace_call_request(call, control.step)
            if parallel:
                async with aclosing(finish_parallel(parallel)) as events:
                    async for event in events:
                        yield event
            for call in serial:
                async with aclosing(finish_serial(call, cancelled_before_invocation=context.is_cancelled())) as events:
                    async for event in events:
                        yield event
        if context.is_cancelled():
            return
        if self._budget.publication_drafts.needs_flush and context.workspace_dir and not context.is_cancelled():
            self._budget.pending_deliverable_guidance.extend(await asyncio.to_thread(
                self._budget.publication_drafts.flush, context.workspace_dir,
            ))
        if summary.repair_guidance:
            self._placeholder_repairs += 1
        elif (not summary.completed_turn_ending_tool
              and (self._options.max_steps is None or control.step < self._options.max_steps)
              and (self.remaining_tool_calls is None or self.remaining_tool_calls > 0)):
            # A report owns the batch, including rejected reports with their own feedback.
            if summary.reported_outcome == "completed":
                summary.repair_guidance = self._todo_review.reminder()
            elif (not any(call.name == EXECUTION_RESULT_TOOL_NAME for call in unique)
                  and "todo_write" in self._execution_targets
                  and (control.allowed_names is None or "todo_write" in control.allowed_names)):
                summary.repair_guidance = self._todo_review.reminder(progress_step=control.step)
        summary.search_guidance = self._search.guidance(search, self._budget.tool_call_counts.get("web_search", 0))
        yield summary

    def _finish_duplicate(self, call: ToolCallRecord, source: ToolCallRecord,
                          succeeded: bool | None, step: int) -> list[AgentEvent]:
        if succeeded is True:
            content = f"Duplicate tool call skipped: identical call {source.call_id} already executed successfully in this response. Reuse its result."
            error = None
        elif succeeded is False:
            content = ""
            error = f"Duplicate tool call skipped: identical call {source.call_id} already failed in this response. Fix that failure before retrying."
        else:
            content = ""
            error = f"Duplicate tool call skipped because its identical source call {source.call_id} did not produce a result."
        context = self._context
        trace = {
            "tool_name": call.name, "tool_id": call.tool_id, "server_name": call.server_name,
            "arguments": call.arguments, "allowed_to_execute": False, "user_visible": False,
            "duplicate_of": source.call_id,
        }
        emit_session_trace("tool.request", turn_id=context.turn_id, step=step, tool_call_id=call.call_id, data=trace)
        start = ToolCallStart(tool_call_id=call.call_id, tool_name=call.name, arguments=call.arguments,
                              user_visible=False, tool_id=call.tool_id, server_name=call.server_name)
        event = ToolCallResult(tool_call_id=call.call_id, tool_name=call.name, success=succeeded is True,
                               content=content, error=error, user_visible=False,
                               tool_id=call.tool_id, server_name=call.server_name)
        context.commit_result(Message(role="tool", content=content or error or "",
                                      tool_call_id=call.call_id, name=call.name), event, step)
        emit_session_trace("tool.response", turn_id=context.turn_id, step=step, tool_call_id=call.call_id, data={
            "tool_name": call.name, "tool_id": call.tool_id, "server_name": call.server_name,
            "success": succeeded is True, "content": content, "error": error, "raw_output": None,
            "model_content": content or error or "", "policy_decision": None, "user_visible": False,
            "duplicate_of": source.call_id, "duration_ms": 0,
        })
        return [start, event]
