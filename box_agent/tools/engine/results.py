"""Shared tool-result preparation and its caller-owned commit boundary."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from time import perf_counter
from typing import Any, Literal

from ...context_resources import ContextResourceLedger, ResourceClass
from ...correction import CorrectionNotice
from ...events import (
    AgentEvent,
    PermissionRequestEvent,
    ToolCallResult,
    WebSearchEvent,
)
from ...llm.token_estimator import estimate_text_tokens
from ...schema import Message
from ...session_trace import emit_session_trace
from ...tool_result_storage import (
    MAX_TOOL_RESULT_BYTES,
    ToolResultDelivery,
    ToolResultStorage,
    _json_fits,
    is_persisted_output,
)
from ..base import Tool, ToolResult
from ..background_delegation import batch_checks_enabled
from ..browser_intent import commit_browser_target
from ..browser_result_adapter import _playwright_model_content, _trace_safe_tool_raw_output
from ..file_tools import ReadTool
from ..file_result_adapter import (
    _context_resource_history_decision,
    _record_context_resource_history,
    _repeatable_framework_error,
    _tool_message_content_for_model,
)
from ..web_search_preview import SearchDelivery
from ..web_search_runtime import (
    _bind_web_search_citations,
    _compact_web_search_model_content,
    _dedupe_web_search_content,
    _extract_web_search_payload,
    _log_web_search_model_results,
    _normalize_web_search_query,
    _normalize_web_search_refs,
)
from .execution import _permission_event_kwargs


@dataclass(frozen=True, slots=True)
class ToolResultPipelineInput:
    """Explicit inputs for one completed tool call's shared post-processing."""

    messages: list[Message]
    tool_call_id: str
    tool_name: str
    arguments: dict[str, Any]
    result: ToolResult
    visible_content: str
    visible_error: str | None
    result_storage: ToolResultStorage
    tool: Tool | None = None
    session_id: str = ""
    resource_ledger: ContextResourceLedger | None = None
    web_search_seen_result_keys: set[str] | None = None
    framework_error_counts: dict[str, int] | None = None
    user_visible: bool = True
    emit_legacy_permission_request: bool = False
    policy_decision: dict[str, Any] | None = None
    tool_id: str | None = None
    server_name: str | None = None
    turn_id: str = ""
    step: int = 0
    started_at: float | None = None
    parallel: bool = False
    commit_result: Callable[[Message, ToolCallResult, int], None] | None = None
    hook_text_modified: bool = False
    executed: bool = False
    correction_observer: Callable[[str, ToolResult, str | None, str, dict, bool], CorrectionNotice | None] | None = None


@dataclass(frozen=True, slots=True)
class ToolResultPipelineOutcome:
    """Events and explicit counter deltas produced for one completed tool call."""

    events: tuple[AgentEvent, ...]
    tool_message: Message
    model_content: str
    visible_content: str
    visible_error: str | None
    web_search_new_results: int = 0
    web_search_duplicate_results: int = 0
    web_search_labels: tuple[str, ...] = ()
    web_search_inspected: bool = False
    correction_notice: CorrectionNotice | None = None


def _failure_preview(value: str | None) -> str:
    """Emergency output must not depend on persistence or the failed formatter."""
    if not isinstance(value, str):
        return ""
    if len(value) > 4096:
        value = value[:2048] + "\n...[preview omitted]...\n" + value[-2048:]
    return value.encode("utf-8", errors="replace").decode("utf-8")


def _web_search_payload_for_delivery(content: str) -> dict[str, Any] | None:
    payload = _extract_web_search_payload("web_search", content)
    if payload is None or _json_fits(payload, MAX_TOOL_RESULT_BYTES):
        return payload

    # Keep links within the event budget. The full result has its own delivery.
    citation_fields = ("url", "title", "domain", "reference_tag", "reference_aliases")
    compact = {
        "type": "web_search",
        "refs": [
            {field: ref[field] for field in citation_fields if field in ref}
            for ref in _normalize_web_search_refs(payload["refs"])
        ],
    }
    return compact if _json_fits(compact, MAX_TOOL_RESULT_BYTES) else None


def _large_fresh_result(request: ToolResultPipelineInput, text: str) -> bool:
    """Budget only new retrievable text in long runs. Never rewrite sent history."""
    if request.step < 12 or len(text) < 4000 or request.hook_text_modified:
        return False
    remaining = 6000
    for previous in reversed(request.messages):
        if previous.is_model_response:
            break
        if previous.role == "tool" and isinstance(previous.content, str):
            remaining -= estimate_text_tokens(previous.content)
            if remaining <= 0:
                break
    return estimate_text_tokens(text) > max(2000, remaining)


def process_tool_result(
    pipeline_input: ToolResultPipelineInput,
) -> ToolResultPipelineOutcome:
    """Commit one stored tool reply before exposing its result-derived events."""

    result = pipeline_input.result
    visible_content = pipeline_input.visible_content
    visible_error = pipeline_input.visible_error
    # The structured hook bus records an explicit choice even when a handler
    # deliberately keeps one of the two fields unchanged. Legacy hooks do not.
    hook_text_source: Literal["explicit", "legacy"] | None = None
    if pipeline_input.hook_text_modified:
        hook_text_source = "explicit"
    elif visible_content != result.content or visible_error != result.error:
        hook_text_source = "legacy"
    hook_text_modified = hook_text_source is not None
    correction_notice: CorrectionNotice | None = None
    new_count = 0
    duplicate_count = 0
    new_labels: list[str] = []
    inspected = False

    if result.success and pipeline_input.tool_name == "web_search":
        (
            visible_content,
            new_count,
            duplicate_count,
            new_labels,
            inspected,
        ) = _dedupe_web_search_content(
            visible_content,
            (
                pipeline_input.web_search_seen_result_keys
                if pipeline_input.web_search_seen_result_keys is not None
                else set()
            ),
            pipeline_input.arguments,
        )

    resource_decision = _context_resource_history_decision(
        tool_name=pipeline_input.tool_name,
        arguments=pipeline_input.arguments,
        result=result,
        messages=pipeline_input.messages,
        ledger=pipeline_input.resource_ledger,
    )
    model_content = _tool_message_content_for_model(
        tool_name=pipeline_input.tool_name,
        arguments=pipeline_input.arguments,
        result=result,
        visible_content=visible_content,
        visible_error=visible_error,
        resource_receipt=resource_decision.receipt,
        hook_text_source=hook_text_source,
    )
    if not hook_text_modified and result.success and pipeline_input.server_name == "playwright":
        model_content = _playwright_model_content(
            model_content, explicit_filename=bool(pipeline_input.arguments.get("filename")),
        )
    repeated = _repeatable_framework_error(
        tool_name=pipeline_input.tool_name,
        result=result,
        visible_error=visible_error,
    )
    if repeated is not None and pipeline_input.framework_error_counts is not None and not hook_text_modified:
        signature, label = repeated
        count = pipeline_input.framework_error_counts.get(signature, 0) + 1
        pipeline_input.framework_error_counts[signature] = count
        if count > 1:
            model_content = (
                f"Error: REPEATED_FRAMEWORK_FAILURE: {label} occurrence {count}. "
                "The first matching tool result contains the full diagnostic and repair "
                "guidance. Do not retry the unchanged call."
            )
    # Persist a small, stable history entry at the first delivery. Replacing
    # previously sent messages every step would invalidate the cached prefix.
    bounded_checks = (result.success and not hook_text_modified
                      and batch_checks_enabled() and isinstance(model_content, str)
                      and len(model_content) >= 3200)
    web_search_payload = None
    if result.success and pipeline_input.tool_name == "web_search":
        visible_content, model_content = _bind_web_search_citations(
            visible_content, model_content,
        )
        if model_content == visible_content:
            # Client refs and the stored raw payload stay complete.
            model_content = _compact_web_search_model_content(
                model_content,
                query=_normalize_web_search_query(pipeline_input.arguments),
                passage_chars=(220 if bounded_checks else
                               420 if _large_fresh_result(pipeline_input, model_content) else None),
                save_full=lambda text: pipeline_input.result_storage.save_full_result(
                    text, pipeline_input.tool_call_id,
                    session_id=pipeline_input.session_id, label="full",
                ),
            )
        # Delivery can replace the JSON or append a file receipt to it.
        if pipeline_input.user_visible:
            web_search_payload = _web_search_payload_for_delivery(visible_content)
        _log_web_search_model_results(
            pipeline_input.arguments,
            visible_content,
            model_content,
        )

    if (pipeline_input.tool_name in {"bash", "job_output"}
            and result.success and not result.model_context and result.persistence_content is None
            and isinstance(model_content, str) and not is_persisted_output(model_content)
            and (bounded_checks or _large_fresh_result(pipeline_input, model_content))):
        model_content = pipeline_input.result_storage.preview_log(
            model_content, pipeline_input.tool_call_id, session_id=pipeline_input.session_id,
            **({"preview_chars": 1100} if bounded_checks else {}),
        )

    # Python and failed tools supply complete model text, even when it is a
    # cleaned projection. Both single-result and fresh-batch budgets apply.
    needs_budget = pipeline_input.tool_name == "execute_code" or not result.success
    tool_message = Message(
        role="tool",
        content=model_content,
        tool_call_id=pipeline_input.tool_call_id,
        name=pipeline_input.tool_name,
        user_browser_tab=result._user_browser_tab,
        tool_result_budget_exempt=False if needs_budget else None,
    )
    # Only the actual invocation knows the final arguments after hooks and
    # whether the resolved file is protected Skill material or a byte page.
    descriptor = resource_decision.descriptor
    if type(pipeline_input.tool) is ReadTool and not hook_text_modified and descriptor is not None:
        tool_message._default_file_read = False
        if (resource_decision.receipt is None and descriptor.resource_class is ResourceClass.RECONSTRUCTABLE
                and descriptor.start_line == 1 and not pipeline_input.arguments.get("refresh")
                and all(pipeline_input.arguments.get(k) is None for k in ("offset", "limit", "byte_offset"))):
            tool_message._default_file_read = (descriptor.end_line, descriptor.total_lines)
    if resource_decision.source_tool_call_ids:
        # A later read in this very batch may already refer to an earlier
        # page. Keep that source available under the ordinary budget.
        for previous in reversed(pipeline_input.messages):
            if previous.is_model_response:
                break
            if previous._default_file_read and previous.tool_call_id in resource_decision.source_tool_call_ids:
                previous._default_file_read = False
    original_model_content = model_content
    search_context = None
    try:
        process_message = pipeline_input.result_storage.process_message
        # Keep the existing call signature for plugins and storage overrides.
        options = {}
        if (pipeline_input.tool_name == "web_search"
                and getattr(process_message, "__func__", None) is ToolResultStorage.process_message):
            search_context = SearchDelivery(_normalize_web_search_query(pipeline_input.arguments))
            process_message = pipeline_input.result_storage.process_message_with_context
            options["search_context"] = search_context
        persistence_content = None
        if not hook_text_modified:
            persistence_content = (result._model_context_stream() if result._model_context_stream is not None
                                   else result.persistence_content)
        tool_message = process_message(
            tool_message,
            tool=pipeline_input.tool,
            session_id=pipeline_input.session_id,
            persistence_content=persistence_content,
            content_already_processed=(
                is_persisted_output(model_content)
                or (not needs_budget and not hook_text_modified and result.model_context is not None
                    and model_content == result.model_context)
            ),
            **options,
        )
    except Exception as exc:
        # Only output presentation/storage is best-effort. The durable result
        # commit below still retains its normal error semantics.
        note = f"\nOutput history preparation failed ({type(exc).__name__}); bounded output retained."
        retained = _failure_preview(model_content) if needs_budget else model_content
        tool_message = tool_message.model_copy(update={"content": retained + note})
        visible_content += note
    # The session and call ID become available after result hooks. Keep the
    # single budgeted reply on ToolResult and release any lazy capture reader.
    if pipeline_input.tool_name == "execute_code" and not hook_text_modified:
        result.model_context = tool_message.content
        result._model_context_stream = None
    event_metadata = dict(
        tool_call_id=pipeline_input.tool_call_id,
        tool_name=pipeline_input.tool_name,
        success=result.success,
        user_visible=pipeline_input.user_visible,
        policy_decision=pipeline_input.policy_decision,
        tool_id=pipeline_input.tool_id,
        server_name=pipeline_input.server_name,
    )
    try:
        delivery = pipeline_input.result_storage.prepare_delivery(
            tool_call_id=pipeline_input.tool_call_id,
            session_id=pipeline_input.session_id,
            content=visible_content,
            error=visible_error,
            raw_output=_trace_safe_tool_raw_output(result.raw_output),
            raw_output_preview=result.raw_output_preview,
            raw_output_notice_in_model=result.raw_output_notice_in_model and not hook_text_modified,
            model_content=tool_message.content,
            original_model_content=original_model_content,
            event_metadata=event_metadata,
        )
        # Check every public result field after preparation, including metadata.
        # The 1 MiB budget leaves room for the envelope below the 4 MiB limit.
        if not _json_fits({
            **event_metadata, "content": delivery.content,
            "error": delivery.error, "raw_output": delivery.raw_output,
        }, MAX_TOOL_RESULT_BYTES):
            raise ValueError("result event is oversized or cannot be serialized")
    except Exception as exc:
        detail = next((arg[:512] for arg in exc.args if isinstance(arg, str)), "")
        reason = _failure_preview(type(exc).__name__[:128] + (": " + detail if detail else ""))
        notice = (
            f"Output delivery failed ({reason}). "
            f"The tool reported {'success' if result.success else 'failure'}; "
            "only a bounded preview is available and full output availability is unverified. "
            "Continue using this diagnostic or another method; do not blindly repeat side effects."
        )
        delivery = ToolResultDelivery(
            content=notice + "\n\n" + _failure_preview(visible_content),
            error=(notice + "\n\n" + _failure_preview(visible_error))
            if visible_error is not None or not result.success else None,
            raw_output=None,
            model_content=notice + "\n\n" + _failure_preview(tool_message.content),
        )
        # Fixed-size primitives also cover malformed/oversized metadata. Do not
        # call the failed formatter or attempt another disk write in this path.
        event_metadata = dict(
            tool_call_id=_failure_preview(pipeline_input.tool_call_id[:256]),
            tool_name=_failure_preview(pipeline_input.tool_name[:256]),
            success=result.success, user_visible=pipeline_input.user_visible,
            policy_decision=None, tool_id=None, server_name=None,
        )
    visible_content, visible_error, model_content = delivery.content, delivery.error, delivery.model_content
    # Older storage plugins return only the four original delivery fields.
    raw_path_only = getattr(delivery, "raw_path_only", False)
    if (search_context is not None and search_context.preview is not None
            and raw_path_only and delivery.raw_output is not None):
        model_content = search_context.with_raw_path(delivery.raw_output["_persisted_output"]["path"])
    if model_content != tool_message.content:
        # A raw JSON path alone leaves the existing rewrite policy unchanged.
        updates: dict[str, Any] = {"content": model_content}
        if not raw_path_only:
            updates["tool_result_budget_exempt"] = True
        tool_message = tool_message.model_copy(update=updates)
    result_event = ToolCallResult(
        **event_metadata,
        content=visible_content,
        error=visible_error,
        raw_output=delivery.raw_output,
        image_content=result.image_content if result.success else None,
        image_source=result.image_source,
        image_context_eligible=result.image_context_eligible,
    )
    if pipeline_input.commit_result is None:
        pipeline_input.messages.append(tool_message)
    else:
        pipeline_input.commit_result(tool_message, result_event, pipeline_input.step)
    commit_browser_target(tool_message, result_event.success)
    if pipeline_input.correction_observer is not None:
        try:
            correction_notice = pipeline_input.correction_observer(
                pipeline_input.tool_name, result, visible_error,
                pipeline_input.tool_call_id, pipeline_input.arguments, pipeline_input.executed,
            )
        except Exception:
            pass  # Memory observation must not change the executed tool's outcome.
    _record_context_resource_history(
        tool_call_id=pipeline_input.tool_call_id,
        arguments=pipeline_input.arguments,
        decision=resource_decision,
        result=result,
        visible_content=visible_content,
        model_content=model_content,
        ledger=pipeline_input.resource_ledger,
    )

    trace_data: dict[str, Any] = {
        "tool_name": event_metadata["tool_name"],
        "tool_id": event_metadata["tool_id"],
        "server_name": event_metadata["server_name"],
        "success": result.success,
        "content": visible_content,
        "error": visible_error,
        "raw_output": delivery.raw_output,
        "model_content": model_content,
        "policy_decision": event_metadata["policy_decision"],
        "user_visible": pipeline_input.user_visible,
    }
    if type(getattr(result, "exit_code", None)) is int:
        trace_data["exit_code"] = result.exit_code
    if pipeline_input.parallel:
        trace_data["parallel"] = True
    trace_data["duration_ms"] = (
        max(0, int((perf_counter() - pipeline_input.started_at) * 1000))
        if pipeline_input.started_at is not None
        else 0
    )
    emit_session_trace(
        "tool.response",
        turn_id=pipeline_input.turn_id,
        step=pipeline_input.step,
        tool_call_id=pipeline_input.tool_call_id,
        data=trace_data,
    )

    events: list[AgentEvent] = [result_event]
    if web_search_payload is not None:
        events.append(
            WebSearchEvent(
                tool_call_id=pipeline_input.tool_call_id,
                payload=web_search_payload,
            )
        )
    if (
        not result.success
        and result.permission_request
        and pipeline_input.emit_legacy_permission_request
    ):
        events.append(
            PermissionRequestEvent(
                tool_call_id=pipeline_input.tool_call_id,
                **_permission_event_kwargs(result.permission_request),
            )
        )

    return ToolResultPipelineOutcome(
        events=tuple(events),
        tool_message=tool_message,
        model_content=model_content,
        visible_content=visible_content,
        visible_error=visible_error,
        web_search_new_results=new_count,
        web_search_duplicate_results=duplicate_count,
        web_search_labels=tuple(new_labels),
        web_search_inspected=inspected,
        correction_notice=correction_notice,
    )
