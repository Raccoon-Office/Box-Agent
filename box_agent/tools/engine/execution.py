"""Common single-attempt invocation and streaming permission continuation."""

from __future__ import annotations

import json
import logging
from collections.abc import AsyncIterator, Callable
from contextlib import aclosing
from copy import deepcopy
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final

from ...session_log import SessionLogDurabilityError, run_session_io, run_session_write
from ..base import (
    EventEmittingTool, Tool, ToolInvocationContext, ToolResult,
    current_tool_cancel_checker, tool_cancellation_requested,
)
from ..permissions import GrantStore, approval_turn_id, capture_permission_requests
from ..delegated_budget import current_budgets
from ..schema_validation import validate_tool_arguments, ToolSchemaValidationError
from ..chat_references import bind_chat_references

if TYPE_CHECKING:
    from .scheduler import ToolEngineRecord


# Preserve the established log category while moving the implementation out of
# the legacy core compatibility facade.
_log = logging.getLogger("box_agent.core")

MAX_TOOL_PERMISSION_RETRIES: Final[int] = 4


class _BoundPermission(dict):
    """In-process proof that the executing tool encountered this local policy gate."""

    def __init__(self, request: dict, tool: Tool, arguments: dict[str, Any]) -> None:
        super().__init__(request)
        self._request = deepcopy(request)
        self._tool = tool
        self._arguments = deepcopy(arguments)
        self._turn = approval_turn_id()

    def matches(self, tool: Tool, arguments: dict[str, Any]) -> bool:
        return (self._tool is tool and self._arguments == arguments
                and self._turn == approval_turn_id() and self == self._request)


def _matches_bound_permission(request: dict, tool: Tool | None, arguments: dict[str, Any]) -> bool:
    return isinstance(request, _BoundPermission) and request.matches(tool, arguments)


@dataclass(frozen=True, slots=True)
class PermissionChainCompleted:
    """The final result and last decision for one permission continuation."""

    result: ToolResult
    policy_decision: dict[str, Any] | None


async def invoke_tool_once(
    tool: Tool,
    arguments: dict[str, Any],
    context: ToolInvocationContext | None = None,
    *,
    approved_permission_request: dict[str, Any] | None = None,
    on_invoke: Callable[[], None] | None = None,
    admission_check: Callable[[], str | None] | None = None,
) -> ToolResult:
    """Invoke the validated tool interface once, preserving legacy overrides."""
    context = context or ToolInvocationContext()
    if isinstance(tool, Tool):
        arguments = tool.normalize_arguments(arguments)
    if (approval_turn_id() and approved_permission_request is not None
            and not _matches_bound_permission(approved_permission_request, tool, arguments)):
        context.budget_charge.release_unexecuted()
        return ToolResult(success=False, error="Device approval does not match the tool invocation.")
    for gate in context.capability_gates:
        check = getattr(gate, "check_invocation", None)
        if check is None:
            continue
        try:
            issue = await check(tool.name, arguments)
        except Exception as exc:
            result = ToolResult(success=False, error=f"CAPABILITY_CHECK_FAILED: {exc}")
        else:
            if issue is None:
                continue
            result = ToolResult(success=False, error=f"{issue.code}: {issue.message}")
        result._invocation_rejected = True
        context.budget_charge.release_unexecuted()
        return result
    guard = context.chat_references
    referenced_deletions = frozenset()
    if guard is not None:
        try:
            issues = validate_tool_arguments(tool.parameters, arguments)
        except ToolSchemaValidationError:
            return tool._invalid_schema_result()
        if issues:
            return tool._invalid_arguments_result(issues)
        denied, referenced_deletions = await guard.acheck(tool.name, arguments, approved_permission_request)
        if denied is not None:
            if approval_turn_id() and denied.permission_request:
                denied.permission_request = _BoundPermission(denied.permission_request, tool, arguments)
            denied._invocation_rejected = True
            context.budget_charge.release_unexecuted()
            return denied
    ledgers = current_budgets()
    if getattr(tool, "name", "") == "sub_agent" and (ledgers or context.child_budgets):
        if not (getattr(tool, "supports_delegated_budget", False) and (
            isinstance(tool, EventEmittingTool) or getattr(tool, "uses_invocation_context", False)
        )):
            return ToolResult(success=False, error="DELEGATED_BUDGET_UNSUPPORTED: sub_agent must honor invocation context budgets")
        if any(ledger.used >= ledger.limit for ledger in context.child_budgets):
            return ToolResult(success=False, error="DELEGATED_BUDGET_EXHAUSTED: no child execution quota remains")
    if ledgers:
        try:
            issues = validate_tool_arguments(tool.parameters, arguments)
        except ToolSchemaValidationError:
            return tool._invalid_schema_result()
        if issues:
            return tool._invalid_arguments_result(issues)
        if not context.budget_charge.reserve(ledgers):
            return ToolResult(success=False, error="DELEGATED_BUDGET_EXHAUSTED: ancestor execution quota exhausted")
    if tool_cancellation_requested():
        context.budget_charge.release_unexecuted()
        return ToolResult(success=False, error="Tool execution cancelled before invocation.")
    if admission_check is not None:
        error = admission_check()
        if error:
            context.budget_charge.release_unexecuted()
            return ToolResult(success=False, error=error)
    try:
        if approved_permission_request is not None:
            _approve_tool_permission(tool, approved_permission_request)
        if on_invoke is not None:
            on_invoke()
    except BaseException:
        context.budget_charge.release_unexecuted()
        raise
    with bind_chat_references(guard, referenced_deletions), capture_permission_requests() as issued:
        if isinstance(tool, EventEmittingTool) or getattr(tool, "uses_invocation_context", False):
            result = await tool.invoke(arguments, context=context)
        else:
            result = await tool.invoke(arguments)
    if issued is not None and result.permission_request:
        result.permission_request = (_BoundPermission(result.permission_request, tool, arguments)
                                     if result.permission_request in issued else None)
    if guard is not None and referenced_deletions:
        if result.permission_request:
            result._referenced_deletions = referenced_deletions
        elif not result._invocation_rejected:
            # The command may have partially succeeded. Never replay it or
            # replace its outcome with a failure of the derived reference cache.
            try:
                if guard.log is None:
                    await run_session_io(guard.deleted, referenced_deletions)
                else:
                    await run_session_write(guard.log, guard.deleted, referenced_deletions)
            except (OSError, ValueError, RuntimeError) as exc:
                _log.warning("Could not update chat references after tool execution: %s", exc)
                notice = "Chat reference cleanup was incomplete. Keep the tool result and do not repeat the command."
                if result.success:
                    result.content = f"{result.content}\n{notice}"
                else:
                    result.error = f"{result.error or result.content}\n{notice}"
    if result.permission_request or result._invocation_rejected:
        context.budget_charge.release_unexecuted()
    return result


async def stream_tool_invocation(
    tool: Tool,
    arguments: dict[str, Any],
    *,
    invocation_context: ToolInvocationContext | None = None,
    is_cancelled: Callable[[], bool] | None = None,
    passthrough_exceptions: tuple[type[BaseException], ...] = (),
    approved_permission_request: dict[str, Any] | None = None,
) -> AsyncIterator[ToolEngineRecord]:
    """Schedule one standalone attempt with an owned progress queue."""
    # Local import keeps the scheduler -> invoke_tool_once dependency acyclic.
    from .scheduler import ToolEngine, ToolInvocationRequest

    # Legacy standalone adapters can provide an invoke-only tool object.
    tool_name = getattr(tool, "name", type(tool).__name__)
    scheduler = ToolEngine(
        tools={tool_name: tool},
        is_cancelled=is_cancelled or current_tool_cancel_checker() or (lambda: False),
        activity_interval_seconds=15.0,
        event_poll_interval_seconds=0.1,
        cancel_grace_seconds=2.0,
        max_parallel_tools=1,
        batch_timeout_seconds=None,
        web_search_concurrency=1,
        web_search_tool_name="web_search",
        passthrough_exceptions=passthrough_exceptions,
    )
    request = ToolInvocationRequest(
        call_id=(
            invocation_context.parent_tool_call_id
            if invocation_context is not None else ""
        ),
        tool_name=tool_name,
        arguments=arguments,
        invocation_context=invocation_context,
        approved_permission_request=approved_permission_request,
    )
    async with aclosing(scheduler.invoke_serial(request)) as records:
        async for record in records:
            yield record


def _permission_event_kwargs(permission_request: dict[str, Any]) -> dict[str, Any]:
    """Normalize a tool permission_request dict for PermissionRequestEvent."""
    temporary_supported = permission_request.get("temporary_supported")
    persistent_supported = permission_request.get("persistent_supported")
    return {
        "scope": str(permission_request.get("scope") or ""),
        "requested_scope": str(permission_request.get("requested_scope") or ""),
        "reason": str(permission_request.get("reason") or ""),
        "path": str(permission_request.get("path") or ""),
        "temporary_supported": (
            True if temporary_supported is None else bool(temporary_supported)
        ),
        "persistent_supported": (
            True if persistent_supported is None else bool(persistent_supported)
        ),
        "persistent_label": str(permission_request.get("persistent_label") or ""),
        "command": str(permission_request.get("command") or ""),
        "risk": str(permission_request.get("risk") or ""),
    }


def _approve_tool_permission(tool: Tool, permission_request: dict[str, Any]) -> None:
    """Let a tool consume one-shot approval state before core retries it."""
    approver = getattr(tool, "approve_permission_request", None)
    if not callable(approver):
        return
    try:
        approver(permission_request)
    except SessionLogDurabilityError:
        raise
    except Exception as exc:
        _log.warning(
            "tool/permission_approval_hook_failed tool=%s error=%s",
            getattr(tool, "name", type(tool).__name__),
            exc,
        )


def _policy_decision_payload(
    *,
    tool_name: str,
    permission_request: dict[str, Any],
    decision: str,
    retry_count: int = 0,
    error: str = "",
) -> dict[str, Any]:
    """Build a host-facing policy decision payload for a permission request."""
    payload = {
        "type": "policy_decision",
        "tool_name": tool_name,
        "decision": decision,
        "retry_count": retry_count,
        **_permission_event_kwargs(permission_request),
    }
    if error:
        payload["error"] = error
    return payload


async def stream_tool_permission_chain(
    *,
    result: ToolResult,
    permission_negotiator: Any,
    tool_name: str,
    tool: Tool | None,
    arguments: dict[str, Any],
    retry_offer_error: Callable[[], str | None],
    retry_records: Callable[[dict[str, Any]], AsyncIterator[ToolEngineRecord]] | None = None,
    on_retry: Callable[[ToolResult], None] | None = None,
) -> AsyncIterator[ToolEngineRecord | PermissionChainCompleted]:
    """Negotiate distinct permission gates until the tool can execute.

    One invocation can legitimately cross more than one independent gate, for
    example a dangerous command that also targets an out-of-workspace path.
    Repeated identical requests are stopped rather than prompting forever when
    a tool or negotiator failed to apply an approved grant.
    """
    from ..bash_tool import BashTool
    from .scheduler import ToolEngineActivity, ToolEngineProgress, ToolInvocationCompleted

    bash_approval = None
    policy_decision: dict[str, Any] | None = None
    retry_count = 0
    seen_requests: set[str] = set()

    while (
        permission_negotiator is not None
        and not result.success
        and result.permission_request
    ):
        permission_request = result.permission_request
        if approval_turn_id() and not _matches_bound_permission(permission_request, tool, arguments):
            result = result.model_copy(update={"permission_request": None})
            break
        request_key = json.dumps(
            permission_request,
            sort_keys=True,
            ensure_ascii=True,
            default=str,
        )
        if request_key in seen_requests:
            policy_decision = _policy_decision_payload(
                tool_name=tool_name,
                permission_request=permission_request,
                decision="error",
                retry_count=retry_count,
                error="Permission request repeated after approval",
            )
            _log.warning(
                "permission/repeated_after_approval tool=%s retry_count=%d",
                tool_name,
                retry_count,
            )
            break
        if retry_count >= MAX_TOOL_PERMISSION_RETRIES:
            policy_decision = _policy_decision_payload(
                tool_name=tool_name,
                permission_request=permission_request,
                decision="error",
                retry_count=retry_count,
                error="Permission retry limit reached",
            )
            _log.warning(
                "permission/retry_limit tool=%s retry_count=%d",
                tool_name,
                retry_count,
            )
            break

        seen_requests.add(request_key)
        policy_decision = _policy_decision_payload(
            tool_name=tool_name,
            permission_request=permission_request,
            decision="requested",
            retry_count=retry_count,
        )
        try:
            granted = await permission_negotiator.negotiate(permission_request)
        except SessionLogDurabilityError:
            raise
        except Exception as exc:
            policy_decision = _policy_decision_payload(
                tool_name=tool_name,
                permission_request=permission_request,
                decision="error",
                retry_count=retry_count,
                error=str(exc),
            )
            _log.warning(
                "permission/negotiator_error tool=%s error=%s",
                tool_name,
                exc,
            )
            break

        if not granted:
            if result._referenced_deletions and permission_request.get("scope") == "filesystem":
                # A compound command may also read an unrelated external file.
                target = await run_session_io(GrantStore.filesystem_target, permission_request)
                result._referenced_deletions = frozenset(
                    ref for ref in result._referenced_deletions
                    if target is not None and (ref.is_relative_to(target) or target.is_relative_to(ref))
                )
            if result._referenced_deletions or permission_request.get("chat_reference_delete"):
                result = result.model_copy(update={"error": (
                    "CHAT_REFERENCE_DELETE_DENIED: Permission was declined. No part of this command ran. "
                    "Do not retry these paths with other commands or tools. Continue with independent work."
                )})
            elif permission_request.get("scope") == "filesystem" and permission_request.get("path"):
                result = result.model_copy(update={"error": (
                    f"{result.error or 'Access denied'} Access was not granted for this prompt. "
                    "Do not retry this path with another tool or copy the file. "
                    "Continue with independent work if possible."
                )})
            policy_decision = _policy_decision_payload(
                tool_name=tool_name,
                permission_request=permission_request,
                decision="denied",
                retry_count=retry_count,
            )
            break

        retry_count += 1
        policy_decision = _policy_decision_payload(
            tool_name=tool_name,
            permission_request=permission_request,
            decision="approved",
            retry_count=retry_count,
        )
        offer_error = retry_offer_error()
        if offer_error is not None:
            result = ToolResult(success=False, content="", error=offer_error)
        elif tool is None:
            result = ToolResult(
                success=False,
                content="",
                error=f"Unknown tool: {tool_name}",
            )
        else:
            # The negotiator applies filesystem grants to the grant store.
            # Keep Bash consent local to retries of this invocation.
            approval = permission_request
            if isinstance(tool, BashTool) and permission_request.get("scope") == "safety":
                bash_approval = permission_request
            elif bash_approval is not None and permission_request.get("scope") == "filesystem":
                approval = bash_approval
            records = (
                retry_records(approval)
                if retry_records is not None
                else stream_tool_invocation(
                    tool, arguments, approved_permission_request=approval,
                )
            )
            async with aclosing(records):
                async for record in records:
                    if isinstance(record, (ToolEngineProgress, ToolEngineActivity)):
                        yield record
                    elif isinstance(record, ToolInvocationCompleted):
                        result = record.result
        if on_retry is not None:
            on_retry(result)

    yield PermissionChainCompleted(result=result, policy_decision=policy_decision)


async def _negotiate_tool_permission_chain(
    *,
    result: ToolResult,
    permission_negotiator: Any,
    tool_name: str,
    tool: Tool | None,
    arguments: dict[str, Any],
    retry_offer_error: Callable[[], str | None],
    on_retry: Callable[[ToolResult], None] | None = None,
) -> tuple[ToolResult, dict[str, Any] | None]:
    """Compatibility adapter for callers that only consume the final tuple."""
    async with aclosing(stream_tool_permission_chain(
        result=result,
        permission_negotiator=permission_negotiator,
        tool_name=tool_name,
        tool=tool,
        arguments=arguments,
        retry_offer_error=retry_offer_error,
        on_retry=on_retry,
    )) as records:
        async for record in records:
            if isinstance(record, PermissionChainCompleted):
                return record.result, record.policy_decision
    raise RuntimeError("Permission chain ended without a final result")
