"""Stable agent-loop orchestration kernel.

This module contains the **single source of truth** for the agent loop.
It yields structured ``AgentEvent`` objects via an ``AsyncGenerator``.
CLI, ACP, and any future consumer all drive the same generator.

No ``print()`` or ``input()`` calls live here — all I/O is delegated
to the consumer through the event stream.
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import logging
import re
from collections.abc import AsyncIterator, Awaitable
from contextlib import aclosing
from dataclasses import dataclass, replace
from itertools import count as step_counter
from pathlib import Path
from time import perf_counter
from typing import Any, Callable, Final
from urllib.parse import urlsplit

from ..cache_fingerprint import build_cache_fingerprint
from ..tool_interface import without_native_descriptions
from ..tools.completion_checks import CompletionChecks, CompletionContext
from ..tools.execution_result_tool import EXECUTION_RESULT_TOOL_NAME
from ..tools.local_tool_exposure import triggered_local_tools
from ..tools.web_search_preview import iter_signed_preview_images
from ..config import AgentConfig, ToolLimitsConfig
from ..llm.capabilities import bound_context_token_limit, model_context_window
from ..context_resources import (
    ContextResourceLedger,
)
from ..evidence import (
    extract_http_urls as _http_urls,
)
from ..events import (
    AgentEvent,
    ContentEvent,
    DoneEvent,
    ErrorEvent,
    LLMOutputEvent,
    LLMActivityEvent,
    LogFileEvent,
    MemoryProposalEvent,
    MemoryPromotionCandidate,
    ProgressEvent,
    StepEnd,
    StepStart,
    StopReason,
    SummarizationEvent,
    ThinkingEvent,
    TokenUsageEvent,
    ToolCallResult,
)
from .context_engine import (
    ContextTokenCalibration,
    REQUEST_INPUT_HEADROOM_TOKENS,
    _calibrated_context_estimate,
    _estimate_context_from_latest_response,
    _fallback_context_estimate,
    _is_real_user_message,
    _local_message_tokens,
    _session_log_hint,
    _validate_transient_followup_result,
    accepts_request_output_tokens,
    capture_request_usage,
    context_text_counter,
    display_input_tokens,
    display_response_tokens,
    recover_compaction,
    reported_input_tokens,
    request_input_tokens,
    request_output_room,
)
from .context_types import (
    CompactionInput, CompactionOutcome, ContextCompactionState, InitialContextTransition,
    RequestInputMeasurement, project_ordered_history,
)
from .ports import KernelServices
from .tool_messages import ToolMessageCommitter, session_log_messages
from ..injections import InjectionKind, InjectionManager, MessageInjection, parse_queued_injection
from ..tools.engine.call_contracts import (
    ToolExecutionOptions, ToolRunContext, ToolStepControl, ToolStepSummary,
)
from .stream_controller import (
    StreamInterruptionRecovery,
    RepetitiveStreamRecovery,
    resolve_provider_stale_seconds as _kernel_resolve_provider_stale_seconds,
    stream_with_activity as _kernel_stream_with_activity,
)
from .tool_messages import (
    InvalidToolHistory,
    _cleanup_incomplete_messages,
    _sanitize_dangling_tool_calls,
    valid_tool_call_ids,
    validate_tool_history,
)
from ..logger import AgentLogger
from ..payload_privacy import redact_diagnostic_text
from ..session_log import (
    SessionLogCorrupted, SessionLogDurabilityError, SessionLogReplayError, run_session_write, session_write_lock,
)
from ..session_projection import mark_submitted_tool_results
from ..llm.debug_logging import reset_llm_debug_sink, set_llm_debug_sink
from ..loop_guards import (
    WEB_SEARCH_TOOL_NAME,
    STREAM_REPEAT_MIN_CHUNKS,
    STREAM_REPEAT_WINDOW_CHARS,
    DsmlStreamGuard,
    format_runtime_context_update,
    looks_like_truncated_output,
    near_limit_wrapup_text,
    no_progress_wrapup_text,
    repeated_stream_pattern,
    reply_is_substantial,
    without_textual_tool_call,
    truncation_continuation_text,
)

from box_agent.user_paths import state_path

__all__ = ["run_agent_loop"]

_log = logging.getLogger("box_agent.core")
_WARNED_DEPRECATED_ARTIFACT_ROOT_SESSIONS: set[str] = set()
_DEFAULT_AGENT_CONFIG = AgentConfig()
_TEXTUAL_CALL_NOTICE = "工具调用被写成了正文，这一步没有执行。"
PARALLEL_TOOL_CANCEL_GRACE_SECONDS: Final[float] = 2.0
LLM_ACTIVITY_INTERVAL_SECONDS: Final[float] = 15.0
TOOL_ACTIVITY_INTERVAL_SECONDS: Final[float] = 15.0
TOOL_EVENT_POLL_INTERVAL_SECONDS: Final[float] = 0.1
# Slow deep-thinking models can legitimately spend several minutes before the
# provider emits another SSE chunk. Keep a bounded recovery cutoff without
# treating a three-minute reasoning pause as a stale stream.
LLM_PROVIDER_STALE_SECONDS: Final[float] = (
    _DEFAULT_AGENT_CONFIG.provider_stale_seconds
)
MAX_PROVIDER_STALE_RECOVERIES: Final[int] = 3
MAX_CONTEXT_COMPACTION_ATTEMPTS: Final[int] = 3
MAX_REACTIVE_COMPACTION_ATTEMPTS: Final[int] = 2
_PROVIDER_STALE_SECONDS_ENV: Final[str] = "BOX_AGENT_PROVIDER_STALE_SECONDS"


_CHILD_HANDOFF_TOKENS: Final[int] = 32_768
_CHILD_HANDOFF_GUIDANCE = (
    "No more tools are available for this delegation. Give the parent a short handoff now. "
    "Include verified findings and their sources, saved files, and any gaps. Do not repeat work."
)


class _ProviderFailure(Exception):
    def __init__(self, event: ErrorEvent):
        super().__init__(event.message)
        self.event = event


async def _provider_error_boundary(events, hooks):
    try:
        async for event in events:
            yield event
    except _ProviderFailure as failure:
        event = failure.event
        if hooks.hooks:
            await hooks.fire_error(message=event.message, is_fatal=True, exception=event.exception)
            await hooks.fire_done(stop_reason=StopReason.ERROR, final_content=event.message)
        yield event
        yield DoneEvent(stop_reason=StopReason.ERROR, final_content=event.message)


class _CompactionThrashing(RuntimeError):
    """Skip remote summarization on the third rapid refill."""


@dataclass(frozen=True, slots=True)
class _LoopRuntimeDefaults:
    """Immutable process defaults injected into one kernel run."""

    parallel_tool_cancel_grace_seconds: float = PARALLEL_TOOL_CANCEL_GRACE_SECONDS
    llm_activity_interval_seconds: float = LLM_ACTIVITY_INTERVAL_SECONDS
    tool_activity_interval_seconds: float = TOOL_ACTIVITY_INTERVAL_SECONDS
    tool_event_poll_interval_seconds: float = TOOL_EVENT_POLL_INTERVAL_SECONDS
    llm_provider_stale_seconds: float = LLM_PROVIDER_STALE_SECONDS
    max_provider_stale_recoveries: int = MAX_PROVIDER_STALE_RECOVERIES
    provider_stale_seconds_environment_variable: str = _PROVIDER_STALE_SECONDS_ENV


_DEFAULT_LOOP_RUNTIME_DEFAULTS = _LoopRuntimeDefaults()


def _resolve_provider_stale_seconds(
    config_value: float | None = None,
    *,
    _runtime_defaults: _LoopRuntimeDefaults = _DEFAULT_LOOP_RUNTIME_DEFAULTS,
) -> float:
    """Effective provider-stale cutoff.

    Precedence: the ``BOX_AGENT_PROVIDER_STALE_SECONDS`` env var (an operational
    escape hatch) wins, then the configured ``agent.provider_stale_seconds``,
    then the historical ``LLM_PROVIDER_STALE_SECONDS`` default. Non-positive,
    non-finite (``inf``/``nan``), or unparseable values are ignored so a bad
    override cannot silently disable the guard.
    """
    return _kernel_resolve_provider_stale_seconds(
        config_value,
        default_stale_seconds=_runtime_defaults.llm_provider_stale_seconds,
        environment_variable_name=(
            _runtime_defaults.provider_stale_seconds_environment_variable
        ),
    )


async def _dispatch_stream(
    open_stream: Callable[[], AsyncIterator[StreamEvent]],
    on_dispatch: Callable[[], Callable[[], None] | None],
    session_log: object,
    cancelled: Callable[[], bool],
) -> AsyncIterator[StreamEvent]:
    """Run final input checks on the first provider read, with no intervening await."""
    if cancelled():
        return
    if hasattr(session_log, "undispatched_header_seq"):
        session_log.undispatched_header_seq = None
    persist = on_dispatch()
    writer = asyncio.create_task(run_session_write(session_log, persist)) if persist is not None else None
    try:
        stream = open_stream()
        try:
            async for event in stream:
                yield event
        finally:
            closer = getattr(stream, "aclose", None)
            if closer is not None:
                await closer()
    finally:
        if writer is not None:
            await asyncio.shield(writer)


async def _stream_with_activity(
    stream: AsyncIterator[StreamEvent],
    *,
    stale_seconds: float | None = None,
    wait_cancelled: Callable[[], Awaitable[None]] | None = None,
    retain_cleanup: Callable[[asyncio.Task], None] | None = None,
    _runtime_defaults: _LoopRuntimeDefaults = _DEFAULT_LOOP_RUNTIME_DEFAULTS,
) -> AsyncIterator[StreamEvent]:
    """Add bounded host heartbeats and stop a provider stream that is stale."""
    # Read the module default at call time (not def time) so monkeypatching
    # ``LLM_PROVIDER_STALE_SECONDS`` still takes effect and callers can pass an
    # explicit per-turn value.
    if stale_seconds is None:
        stale_seconds = _runtime_defaults.llm_provider_stale_seconds
    async with aclosing(_kernel_stream_with_activity(
        stream,
        stale_seconds=stale_seconds,
        activity_interval_seconds=_runtime_defaults.llm_activity_interval_seconds,
        wait_cancelled=wait_cancelled,
        retain_cleanup=retain_cleanup,
    )) as events:
        async for event in events:
            yield event
from ..schema import LLMResponse, Message, StreamEvent
from ..tools.base import current_parallel_tool_window, current_tool_cancel_checker, current_tool_run_control
from ..tools.argument_limits import RECOMMENDED_GENERATED_BODY_CHARS
from ..tools.browser_intent import BrowserToolIntentPolicy, current_browser_intent
from ..tool_result_storage import ToolResultStorage
from ..tools.background_delegation import batch_checks_enabled, current_jobs, wait_instruction
from ..turn_policy import text_is_short_non_task_reply

# Type alias — consumers supply a zero-arg callable that returns True
# when the execution should be cancelled.
CancelChecker = Callable[[], bool]
ActiveSkillActivator = Callable[[str, str], None]

# Compatibility constants remain importable here; file recovery owns them.
from ..tools.file_result_adapter import (
    _MODEL_HISTORY_PLACEHOLDER_REPAIR_LIMIT,
    _MODEL_HISTORY_PLACEHOLDER_TOOL_ERROR,
    _MODEL_HISTORY_PLACEHOLDER_REPAIR_GUIDANCE,
)

_OUTPUT_LENGTH_TOOL_RECOVERY = (
    "The previous response ended because it reached the maximum output length. "
    "None of its tool calls were executed, and no tool side effects occurred. "
    "Retry and complete the original task. Do not assume that any tool call from "
    "that response took effect."
)
_OUTPUT_LENGTH_WRITE_FILE_RECOVERY = (
    "The previous response ended because it reached the maximum output length. "
    "None of the tool calls in that response were executed, so that response made "
    "no file-system changes. Previously accepted chunks, if any, are still pending. "
    "Retry and complete the original task without emitting the entire large file in "
    "one write_file call. For each path, continue with the next_chunk_index returned "
    "by its last successful write_file result; use chunk_index=0 only when no chunk "
    "has been accepted for that path. Keep final=false until the last chunk, then set "
    "final=true."
)


_FORCED_PLAN_GUIDANCE = "Present a concise written plan before executing the task."
_FORCED_PLAN_APPROVAL_GUIDANCE = (
    "Present the proposed steps and verification in your reply and ask the user to confirm. "
    "Do not execute tools until the user approves."
)
_PLAN_APPROVAL_SKIP_MESSAGE = (
    "Execution needs confirmation. Present the proposed steps in your reply and ask the user to approve."
)
_WAITING_FOR_USER_DONE_CONTENT = "Waiting for the user's response."

def empty_final_answer_retry_text(tool_call_count: int) -> str:
    return (
        "The previous natural end produced no visible final answer after using "
        f"{tool_call_count} visible tool call(s). "
        "This does not mean the task is complete. If authorized work remains, continue it now using "
        "available tools; when the needed capability is not exposed, use the available tool discovery "
        "mechanism first. Preserve completed work and do not repeat successful actions. "
        "If the task is complete, provide a concise final answer. If blocked, explain the concrete "
        "blocker or ask for the exact missing input. Do not merely announce the next action."
    )


_EMPTY_FINAL_ANSWER_ERROR = "工具已执行完成，但模型未生成最终答复，请重试。"




def _message_text(content: str | list[dict[str, Any]]) -> str:
    if isinstance(content, str):
        return content
    parts: list[str] = []
    for block in content:
        if isinstance(block, dict):
            value = block.get("text") or block.get("content")
            if isinstance(value, str):
                parts.append(value)
    return "\n".join(parts)


def _latest_user_text(messages: list[Message]) -> str:
    for msg in reversed(messages):
        if _is_real_user_message(msg):
            return _message_text(msg.content)
    return ""


def _is_unrequested_ellipsis(response: LLMResponse, messages: list[Message]) -> bool:
    """Only a bare placeholder at a natural stop can use empty-answer recovery."""
    if (
        response.finish_reason not in ("stop", "end_turn")
        or response.tool_calls or response.truncated_tool_calls
        or response.stream_dropped_mid_tool or response.oversized_tool_calls
        or response.content.strip() not in {"…", "……", "..."}
    ):
        return False
    user_text = _latest_user_text(messages).lower()
    if any(mark in user_text for mark in ("…", "...", "省略号", "ellipsis")):
        return False
    # A complete line of the preceding tool result can itself be the answer.
    # Allow the line-number prefix used by file reads, but not trailing prose.
    literal = re.escape(response.content.strip())
    line = re.compile(rf"^[ \t]*(?:\d+\|[ \t]*)?{literal}[ \t]*\r?$", re.M)
    for message in reversed(messages):
        if message.role == "assistant" or _is_real_user_message(message):
            break
        if message.role == "tool" and line.search(_message_text(message.content)):
            return False
    return True


def _plan_approval_is_approved(plan_approval: dict[str, Any] | None) -> bool:
    if not isinstance(plan_approval, dict):
        return False
    decision = str(plan_approval.get("decision") or "").strip().lower()
    return decision in {
        "approve",
        "approved",
        "accept",
        "accepted",
        "confirm",
        "confirmed",
        "execute",
        "proceed",
        "yes",
    }


async def _auto_match_memory_for_latest_prompt(
    messages: list[Message],
    memory_manager: Any,
    *,
    current_turn_text: str | None = None,
) -> tuple[ToolCallResult | None, Message | None]:
    """Conservatively match v2 experience memory against the latest user prompt.

    Prefer the host-sanitized current request over wrapped message history.
    Matches are injected as weak, one-turn context: the model is told these
    memories may be relevant and must ignore them when the user is starting a
    new task.  This avoids depending on the model deciding to call
    ``memory_search`` while keeping the memory signal non-authoritative.
    """
    # 自动匹配只使用真实用户输入，恢复会话时也不能把运行时消息当成查询。
    user_text = current_turn_text if current_turn_text is not None else _latest_user_text(messages)
    if not user_text.strip():
        return None, None
    try:
        matches = await asyncio.to_thread(
            memory_manager.auto_match_context,
            user_text,
        )
    except Exception:
        return None, None

    if not matches:
        return None, None

    memory_lines = "\n".join(item["text"] for item in matches)
    memory_context = Message(
        role="user",
        source="runtime",
        content=format_runtime_context_update(
            "## Possibly relevant memory\n"
            "The following memories were automatically matched from prior context. "
            "Use them only if they are clearly relevant to the user's current request. "
            "If the user is starting a new task or the memories do not fit, ignore "
            "them and do not assume continuity.\n\n"
            f"{memory_lines}"
        ),
    )

    raw_output = {
        "type": "memory_search",
        "trigger": "auto",
        "query": user_text,
        "matched_memories": matches,
    }
    return (
        ToolCallResult(
            tool_call_id="memory-auto-match",
            tool_name="memory_search",
            success=True,
            content=f"Auto-matched {len(matches)} possible context memor{'y' if len(matches) == 1 else 'ies'}.",
            raw_output=raw_output,
        ),
        memory_context,
    )




# ── Cleanup helper ──────────────────────────────────────────────




# ── Main loop ───────────────────────────────────────────────────


def _signed_web_image_url_map(messages: list[Message]) -> dict[str, str]:
    """Map unsigned VolcSearch image paths to exact signed tool-result URLs."""
    signed_urls: dict[str, str] = {}

    def visit(value: Any) -> None:
        if isinstance(value, dict):
            for nested in value.values():
                visit(nested)
            return
        if isinstance(value, list):
            for nested in value:
                visit(nested)
            return
        if not isinstance(value, str) or "?" not in value:
            return
        try:
            parts = urlsplit(value)
        except ValueError:
            return
        hostname = (parts.hostname or "").casefold()
        if (
            parts.scheme.casefold() != "https"
            or not hostname.endswith("volcsearch-sign.byteimg.com")
            or "x-expires=" not in parts.query
            or "x-signature=" not in parts.query
        ):
            return
        unsigned = value.split("?", 1)[0]
        signed_urls[unsigned] = value

    for message in messages:
        if message.role != "tool" or message.name != WEB_SEARCH_TOOL_NAME:
            continue
        content = _message_text(message.content).strip()
        if not content:
            continue
        if content.startswith("[OK]"):
            content = content[4:].strip()
        try:
            payload = json.loads(content)
        except json.JSONDecodeError:
            continue
        if (isinstance(payload, dict) and payload.get("type") == "web_search"
                and "full_result_path" in payload and isinstance(payload.get("refs"), list)):
            # Ranked evidence may now start with a URL followed by prose.
            # Only the preview's link fields carry recoverable signatures.
            for ref in payload["refs"]:
                if isinstance(ref, dict):
                    for url in iter_signed_preview_images([ref.get("url"), ref.get("images")]):
                        signed_urls[url.split("?", 1)[0]] = url
        else:
            visit(payload)
    return signed_urls

def _restore_signed_web_image_urls(
    content: str,
    signed_urls: dict[str, str],
) -> str:
    """Restore a stripped signed image URL only from exact web_search evidence."""
    restored = content
    for unsigned, signed in sorted(
        signed_urls.items(),
        key=lambda item: len(item[0]),
        reverse=True,
    ):
        for candidate in (unsigned, unsigned.replace("~", r"\~")):
            restored = re.sub(
                rf"{re.escape(candidate)}(?!\?)",
                lambda _match, replacement=signed: replacement,
                restored,
            )
    return restored

class _SignedWebImageUrlStreamRewriter:
    """Repair signed image URLs without waiting for the full model response."""

    def __init__(self, signed_urls: dict[str, str]):
        self._signed_urls = dict(signed_urls)
        self._prefixes = tuple(
            dict.fromkeys(
                candidate
                for unsigned in self._signed_urls
                for candidate in (unsigned, unsigned.replace("~", r"\~"))
            )
        )
        self._buffer = ""

    def _pending_suffix_length(self) -> int:
        maximum = 0
        for candidate in self._prefixes:
            limit = min(len(candidate), len(self._buffer))
            for length in range(limit, maximum, -1):
                if self._buffer.endswith(candidate[:length]):
                    maximum = length
                    break
        return maximum

    def feed(self, delta: str) -> str:
        if not self._signed_urls:
            return delta
        self._buffer += delta
        pending_length = self._pending_suffix_length()
        if pending_length:
            ready = self._buffer[:-pending_length]
            self._buffer = self._buffer[-pending_length:]
        else:
            ready = self._buffer
            self._buffer = ""
        return _restore_signed_web_image_urls(ready, self._signed_urls)

    def flush(self) -> str:
        ready = _restore_signed_web_image_urls(self._buffer, self._signed_urls)
        self._buffer = ""
        return ready


async def _run_agent_loop_impl(
    *,
    _runtime_defaults: _LoopRuntimeDefaults,
    _services: KernelServices,
    _on_completion_checks: Callable[[CompletionChecks], None] | None = None,
    messages: list[Message],
    max_steps: int | None = _DEFAULT_AGENT_CONFIG.max_steps,
    tool_limits: ToolLimitsConfig | None = None,
    max_tool_calls: int | None = None,
    max_delegated_tool_calls: int | None = None,
    web_search_total_limit: int | None = None,
    token_limit: int = 113400,
    is_cancelled: CancelChecker | None = None,
    logger: AgentLogger | None = None,
    workspace_dir: str | None = None,
    memory_turn_id: str = "",
    memory_promotion_enabled: bool = False,
    memory_promotion_hit_threshold: int = 5,
    memory_promotion_cooldown_days: int = 14,
    inject_queue: asyncio.Queue[Any] | None = None,
    thinking_enabled: bool = False,
    session_id: str = "",
    turn_id: str = "",
    title: str = "",
    call_kind: str = "",
    force_plan_start: bool = False,
    require_plan_approval: bool = False,
    plan_approval: dict[str, Any] | None = None,
    plan_start_text: str | None = None,
    no_progress_limit: int | None = None,
    max_parallel_tools: int = 8,
    parallel_tool_timeout_seconds: float | None = 900.0,
    provider_stale_seconds: float | None = None,
    truncation_continuation_enabled: bool = False,
    max_truncation_continuations: int = 3,
    max_truncated_tool_call_retries: int = 3,
    truncated_tool_call_boost_cap: int = 32768,
    artifact_detection_enabled: bool = True,
    artifact_root_dir: str | Path | None = None,
    cache_fingerprint_context: dict[str, Any] | None = None,
    cache_fingerprint_sink: Callable[[dict[str, Any]], None] | None = None,
    active_skill_activator: ActiveSkillActivator | None = None,
    current_turn_text: str | None = None,
    context_resource_ledger: ContextResourceLedger | None = None,
    context_resource_dedup_enabled: bool = True,
    session_turn: int | None = None,
    run_control: Any | None = None,
    initial_context_transition: InitialContextTransition | None = None,
    completion_checks_enabled: bool = True,
    tool_run_context_sink: Callable[[ToolRunContext], None] | None = None,
) -> AsyncIterator[AgentEvent]:
    """Execute the agent loop, yielding structured events.

    This is the single source of truth for the agent execution loop.
    It does **not** print anything to stdout.  Consumers (CLI, ACP,
    JSON-RPC) decide how to render each event.

    Args:
        _services: Immutable resolved capability implementations.
        messages: Message history (mutated in-place).
        max_steps: Optional work limit, followed by at most one wrap-up
            summary request if exhausted. The stop reason remains MAX_STEPS.
        tool_limits: Typed limits for search, wrap-up, and delegated runs.
        max_tool_calls: Optional hard cap across all tool executions in this loop.
        max_delegated_tool_calls: Shared cap for actual delegated tool executions.
        web_search_total_limit: Optional per-turn web search override.
        token_limit: Token threshold for triggering summarization.
        is_cancelled: Optional callable — return ``True`` to stop.
        logger: Optional ``AgentLogger`` for file-based logging.
        workspace_dir: Workspace directory for artifact detection.
        memory_turn_id: Optional caller-owned turn id to stamp on
            lifecycle-triggered memory extraction entries.
        inject_queue: Optional queue for in-stream message injection.
            When present, queued user messages are drained at each
            step boundary and appended to the conversation before
            the next LLM call.
        require_plan_approval: Present the plan in text and defer tool execution
            to a later turn unless the user has approved.
        plan_approval: Host-supplied approval decision.
        plan_start_text: Optional host-sanitized latest user request.
        parallel_tool_timeout_seconds: Wall-clock cap for one batch of
            parallel_safe tool calls. When exceeded, completed results are kept
            and unfinished calls receive synthetic timeout failures so the
            parent turn can continue.
        artifact_detection_enabled: If False, skip cwd-rooted artifact
            snapshotting and detection.
        truncation_continuation_enabled: If explicitly enabled, re-prompt the
            model once when a reply ends mid-sentence while the provider
            reported a normal finish, so the answer completes in the same
            message. See ``loop_guards.looks_like_truncated_output``.
        max_truncation_continuations: Per-turn cap on truncation
            continuations (loop guard against repeated false positives).
        artifact_root_dir: Deprecated compatibility input. It is ignored;
            artifact discovery always scans ``workspace_dir``.
        cache_fingerprint_context: Optional stable metadata to include with
            cache-sensitive request fingerprints, such as selected skill names.
        cache_fingerprint_sink: Optional callback that receives each fingerprint
            before the LLM request, for hosts that do not use ``AgentLogger``.
        current_turn_text: Optional host-sanitized latest user request used for
            automatic memory matching and gating tools that access the user's
            active browser tab. When omitted, the latest user message is used.
        context_resource_ledger: Optional caller-owned ledger. Agent sessions
            pass a persistent instance; direct and child loops get a local one.
        context_resource_dedup_enabled: Disable the first-batch resource-history
            optimization without changing visible tool execution.
    """
    llm = _services.llm
    request_output_override = accepts_request_output_tokens(llm)
    summary_llm = _services.summary_llm
    permission_negotiator = _services.permission_gateway
    memory_lookup = _services.memory_lookup
    memory_extractor = _services.memory_extraction
    memory_promotion = _services.memory_promotion
    session_log = _services.session_store
    hook_mgr = _services.hook_bus
    tools = _services.tool_catalog
    tool_exposure_manager = _services.tool_exposure
    tool_result_storage = _services.tool_result_store
    compact_engine = _services.compact_engine
    if compact_engine is None:
        from .compact_engine import DefaultCompactEngine

        compact_engine = DefaultCompactEngine()
    context_engine = _services.context_engine
    calibration = getattr(context_engine, "token_calibration", None) or ContextTokenCalibration()
    limits = calibration.limits(llm)
    configured_output = getattr(llm, "max_output_tokens", None)
    output_budget = configured_output if type(configured_output) is int and configured_output > 0 else 0
    configured_input_limit = bound_context_token_limit(llm, token_limit)

    def request_limit() -> int:
        required_output = 1 if request_output_override and output_budget else output_budget
        return limits.request_limit(configured_input_limit, required_output)

    def compaction_target(limit: int) -> int:
        # Clients without a per-request override must reserve their full output.
        return min(limits.bound_input(limit, output_budget), request_limit())

    token_limit = compaction_target(configured_input_limit)

    compaction_state = getattr(context_engine, "compaction_state", None) or ContextCompactionState()
    if context_engine is not None:
        bind_model = getattr(context_engine, "bind_model", None)
        if callable(bind_model):
            bind_model(llm, thinking_enabled=thinking_enabled)
        binding = getattr(context_engine, "abind_history", context_engine.bind_history)(messages)
        if inspect.isawaitable(binding):
            await binding

    if artifact_root_dir is not None:
        warning_key = session_id or workspace_dir or "<anonymous>"
        if warning_key not in _WARNED_DEPRECATED_ARTIFACT_ROOT_SESSIONS:
            _WARNED_DEPRECATED_ARTIFACT_ROOT_SESSIONS.add(warning_key)
            _log.warning(
                "artifact_root_dir is deprecated and ignored; artifact discovery uses workspace_dir"
            )

    # Delegated kernels inherit the same turn without owning the host's event reader.
    run_control = run_control or current_tool_run_control()
    parent_cancelled = current_tool_cancel_checker()

    def cancelled() -> bool:
        return bool(
            (run_control is not None and run_control.cancelled)
            or (is_cancelled is not None and is_cancelled())
            or (parent_cancelled is not None and parent_cancelled())
        )
    effective_tool_limits = tool_limits or ToolLimitsConfig()
    search_files_empty_result_limit = (
        effective_tool_limits.search_files.consecutive_empty_limit
    )
    wrapup_remaining_steps = effective_tool_limits.general.wrapup_remaining_steps
    resource_ledger = (
        context_resource_ledger or ContextResourceLedger()
        if context_resource_dedup_enabled
        else None
    )
    result_storage = tool_result_storage or ToolResultStorage(
        state_path('sessions')
    )
    result_storage.set_context_token_limit(
        initial_context_transition.previous_token_limit if initial_context_transition else token_limit,
    )
    tool_call_limits = {
        WEB_SEARCH_TOOL_NAME: effective_tool_limits.web_search.total_calls,
    }
    if web_search_total_limit is not None:
        tool_call_limits[WEB_SEARCH_TOOL_NAME] = max(
            0,
            web_search_total_limit,
        )
    web_search_total_limit = tool_call_limits[WEB_SEARCH_TOOL_NAME]

    if logger:
        logger.start_new_run()
        log_path = logger.get_log_file_path()
        if log_path:
            yield LogFileEvent(path=str(log_path))

    if hook_mgr.hooks:
        await hook_mgr.fire_agent_start(messages=messages, tools=tools, max_steps=max_steps)

    auto_memory_context_message: Message | None = None
    if memory_lookup:
        injected, auto_memory_context_message = await _auto_match_memory_for_latest_prompt(
            messages,
            memory_lookup,
            current_turn_text=current_turn_text,
        )
        if injected is not None:
            yield injected

    browser_intent_policy = current_browser_intent() or BrowserToolIntentPolicy.for_turn(
        current_turn_text=current_turn_text, messages=messages, session_store=session_log,
    )

    api_total_tokens = 0
    api_prompt_tokens = 0
    reactive_compaction_attempts = 0
    run_start = perf_counter()

    # Defensive: heal any dangling assistant.tool_calls from a prior interrupted
    # turn (process crash, SIGKILL) before the first LLM request, so the
    # protocol-state precondition holds.
    restored_messages = list(messages)
    healed = _sanitize_dangling_tool_calls(restored_messages)
    try:
        validate_tool_history(restored_messages)
    except InvalidToolHistory as exc:
        _log.warning("invalid_tool_history: %s", exc)
        msg = "会话中的工具调用和结果无法配对，已停止本轮请求。"
        if hook_mgr.hooks:
            await hook_mgr.fire_error(message=msg, is_fatal=True, exception=None)
            await hook_mgr.fire_done(stop_reason=StopReason.ERROR, final_content=msg)
        yield ErrorEvent(message=msg, is_fatal=True, error_code="HISTORY_TOOL_PAIR_INVALID")
        yield DoneEvent(stop_reason=StopReason.ERROR, final_content=msg)
        return
    messages[:] = restored_messages
    result_storage.initialize_history(messages)
    if healed:
        _log.warning(
            "Healed %d dangling assistant tool_call(s) on loop entry — "
            "synthesized interrupted-stub tool responses.",
            healed,
        )
    if resource_ledger is not None:
        invalidated = resource_ledger.reconcile(messages)
        if invalidated:
            _log.info(
                "context_resource/ledger_reconciled invalidated=%s epoch=%d",
                ",".join(invalidated),
                resource_ledger.epoch,
            )

    async def _build_proposal_event() -> MemoryProposalEvent | None:
        """Read promotion candidates from memory and bump their last_proposed."""
        if not (memory_promotion_enabled and memory_promotion):
            return None
        try:
            entries = await asyncio.to_thread(
                memory_promotion.list_promotion_candidates,
                hit_threshold=memory_promotion_hit_threshold,
                cooldown_days=memory_promotion_cooldown_days,
            )
        except Exception:
            return None
        if not entries:
            return None
        try:
            await asyncio.to_thread(
                memory_promotion.mark_proposed,
                [e.id for e in entries],
            )
        except Exception:
            pass
        return MemoryProposalEvent(
            candidates=tuple(
                MemoryPromotionCandidate(
                    entry_id=e.id,
                    content=e.content,
                    hits=e.hits,
                    confidence=e.confidence,
                )
                for e in entries
            )
        )

    async def _build_proposal_event_with_plan() -> MemoryProposalEvent | None:
        """Same as ``_build_proposal_event`` but also asks the LLM to draft a
        single core rewrite consuming the hot candidates.  On any planner
        failure, falls back to the legacy per-candidate proposal (plan=None).
        """
        event = await _build_proposal_event()
        if event is None:
            return None
        wanted = {c.entry_id for c in event.candidates}
        try:
            context_entries = await asyncio.to_thread(
                memory_promotion.read_all_context_entries,
            )
            entries = [
                e for e in context_entries if e.id in wanted
            ]
        except Exception as exc:
            _log.warning(
                "proposal_with_plan: failed to read context entries, falling back to legacy event: %s",
                exc,
            )
            return event
        if not entries:
            _log.warning(
                "proposal_with_plan: no entries match candidate ids %s, falling back to legacy event",
                sorted(wanted),
            )
            return event
        try:
            plan = await memory_promotion.plan_promotion(entries, llm)
        except Exception as exc:
            _log.warning(
                "proposal_with_plan: plan_promotion raised, falling back to legacy event: %s",
                exc,
            )
            return event
        if plan is None:
            _log.warning(
                "proposal_with_plan: plan_promotion returned None (see prior warnings), falling back to legacy event for %d candidates",
                len(entries),
            )
            return event
        return MemoryProposalEvent(candidates=event.candidates, plan=plan)

    # Near-limit wrap-up: when only the configured trailing steps are left, inject a
    # one-shot instruction telling the model to stop gathering more material
    # (tool calls / searches) and synthesize a final answer from what it
    # already has, instead of burning the last steps and exiting with a
    # "couldn't be completed" failure.
    wrapup_injected = False

    # No-progress circuit breaker (opt-in via ``no_progress_limit``). Counts
    # consecutive steps in which no tool call returned a success with usable
    # (non-empty) content. After the limit is hit, inject the same wrap-up
    # synthesis nudge instead of letting a stuck agent flail to max_steps —
    # the failure mode seen when a sub-agent has no web_search and retries raw
    # curl scraping dozens of times. Disabled (None) for the top-level agent to
    # preserve existing behavior.
    no_progress_steps = 0
    single_tool_streak = 0
    batching_suggested = False
    batch_reminders = 0
    completion_checks = await CompletionChecks.create(
        tools,
        CompletionContext(tuple(messages), cancelled, session_log, turn_id, resume_scope=messages,
                          skill_reader=context_engine.tool_reader if context_engine is not None else None),
        enabled=completion_checks_enabled,
    )

    def expose_gate_tools() -> None:
        # A gate that guards an explicit input makes its own validator callable;
        # exposure and enforcement share the gate's input detection.
        require = getattr(tool_exposure_manager, "require_local_tools", None)
        if callable(require):
            require(completion_checks.required_tool_names())

    expose_gate_tools()
    if _on_completion_checks is not None:
        _on_completion_checks(completion_checks)
    stream_recovery = StreamInterruptionRecovery()
    repetitive_recovery = RepetitiveStreamRecovery()

    # Suspected-truncation continuation (opt-in via
    # ``truncation_continuation_enabled``). Bounds how many times the loop
    # may re-prompt the model to finish a reply that ended mid-sentence
    # while the provider reported a normal finish.
    truncation_continuations = 0

    # Truncated tool-call retry counter. When the provider (or a relay) clips
    # a tool_call's argument stream mid-JSON, retry the same turn with the
    # SAME message state — no broken assistant turn is appended — and boost
    # the per-request max_tokens on genuine output-cap truncations. Only
    # after exhausting the retries do we surface a user-visible error.
    truncated_tool_call_retries = 0
    pending_output_boost: int | None = None
    retry_without_thinking = False
    oversized_tool_argument_retries = 0
    provider_stale_retries = 0
    provider_stale_recoveries = 0
    request_size_recoveries = 0
    # Resolve once per turn: env override > configured value > module default.
    effective_provider_stale_seconds = _resolve_provider_stale_seconds(
        provider_stale_seconds,
        _runtime_defaults=_runtime_defaults,
    )
    pending_transient_followup_blocks: list[dict[str, Any]] = []
    pending_transient_followup_tokens = 0
    request_overlay_tokens = 0
    request_context_messages: list[Message] = []
    has_turn_instruction = False
    correction_messages: list[Message] = []
    tool_list: list[Any] = []

    # Per-turn guard for tools that can be repeatedly requested by the model
    # after it already has enough evidence. Once a budget is reached, later
    # calls are answered with synthetic tool errors so the protocol remains
    # valid while nudging the model to synthesize.
    tool_engine = _services.tool_engine
    assert tool_engine is not None
    tool_messages = ToolMessageCommitter(messages, session_log, session_turn,
                                        image_context=getattr(context_engine, "image_context", None))

    def checkpoint_messages(checkpoint_step: int) -> None:
        session_log.append_unlogged_messages(
            session_log_messages(messages), turn=session_turn, step=checkpoint_step,
        )
        session_log.flush()

    def publish_history_edits(edits) -> None:
        """Publish retention edits even if the remaining text alone exceeds the budget."""
        changes = [(index, updated) for index, updated in edits if messages[index] != updated]
        if not changes:
            return
        if session_log is not None and session_turn is not None:
            replace_one = getattr(session_log, "replace_surface_message", None)
            if callable(replace_one):
                offset = int(messages[0].role == "system")
                for index, updated in changes:
                    replace_one(index - offset, updated, turn=session_turn, step=step + 1,
                                edit={"reason": "image_context_eviction"})
            else:
                revised = list(messages)
                for index, updated in changes:
                    revised[index] = updated
                session_log.replace_surface(session_log_messages(revised), turn=session_turn, step=step + 1)
            session_log.flush()
        for index, updated in changes:
            messages[index] = updated

    receipt_response: Message | None = None
    model_receipts: dict[str, dict[str, int]] = {}
    context_usage_sink = getattr(context_engine, "context_usage_sink", None)
    usage_input_tokens = None

    async def incomplete_child_handoff(
        text: str, reason: StopReason, error: str, *, details: dict[str, Any] | None = None,
    ) -> tuple[ErrorEvent, DoneEvent]:
        # A child returns one final answer, so continuing in a new step would
        # replace these findings with only the tail of the response.
        if hook_mgr.hooks:
            await hook_mgr.fire_error(message=error, is_fatal=True, exception=None)
            await hook_mgr.fire_done(stop_reason=reason, final_content=text)
        return (
            ErrorEvent(
                message=error, is_fatal=True, error_code="INCOMPLETE_CHILD_HANDOFF",
                error_category=details.get("category") if details else None, error_details=details,
            ),
            DoneEvent(stop_reason=reason, final_content=text),
        )

    async def commit_model_response(message: Message, *, incomplete: bool = False) -> None:
        if not (message.content or message.thinking or message.tool_calls):
            return
        message.response_incomplete = incomplete
        receipts = model_receipts if message is receipt_response else {}
        committed = False

        def persist_response() -> None:
            nonlocal committed
            commit_response = getattr(context_engine, "commit_response", None)
            if callable(commit_response):
                commit_response(message)
            if message.usage is not None and message.usage._request_snapshot is not None:
                for previous in reversed(messages):
                    if previous.usage is not None and previous.usage._request_snapshot is not None:
                        previous.usage._request_snapshot = None
                        previous.usage._request_route_unverified = True
                        break
            messages.append(message)
            if session_log is not None and session_turn is not None:
                if receipts:
                    session_log.mark_runtime_input_receipts(message, receipts)
                checkpoint_messages(step + 1)
            committed = True

        try:
            await run_session_write(session_log, persist_response)
        finally:
            # A cancelled await can still have committed on the worker.
            if committed and receipts and isinstance(inject_queue, InjectionManager) and inject_queue.on_model_commit is not None:
                inject_queue.on_model_commit(receipts)
        if context_usage_sink is not None and usage_input_tokens is not None:
            try:
                context_usage_sink(display_response_tokens(message, usage_input_tokens, llm))
            except Exception:
                # Optional telemetry must not turn an accepted response into a retry.
                _log.debug("Response occupancy unavailable", exc_info=True)

    def validate_followup(result, tool, pending):
        accepted, blocks, tokens = _validate_transient_followup_result(
            result=result, tool=tool, llm=llm, token_limit=token_limit,
            pending_token_estimate=pending, calibration=calibration,
        )
        if blocks and context_engine is not None:
            context_engine.reserve_followup(blocks)
        return accepted, blocks, tokens

    from uuid import uuid4
    from box_agent.tools.memory_tool import MemoryWriteCorrectionTool

    # 只有显式提供纠错写入工具时，才生成引导模型保存修复经验的证据。
    correction_writer = tools.get("memory_write_correction")
    correction_scope = uuid4().hex

    def _correction_observer(tool_name, result, visible_error, call_id, arguments, executed):
        from box_agent.correction import current_correction_subjects

        curator = getattr(memory_lookup, "correction_curator", None)
        if curator is None or not executed:
            return None
        if tool_name == "write_file" and result.success:
            raw = result.raw_output or {}
            if not isinstance(raw, dict) or raw.get("transaction_state") != "committed":
                return None
            arguments = {**arguments, "path": raw.get("path", arguments.get("path"))}
        subjects = current_correction_subjects(
            {tool_name: tools.get(tool_name)}, _services.skill_engine,
        )
        return curator.observe_result(
            scope=correction_scope, subject=subjects[0], call_id=call_id,
            arguments=arguments, success=result.success,
            error=str(visible_error or result.error or ""), content=str(result.content or ""),
            skill_subjects=tuple(s for s in subjects if s.kind == "skill"), workspace=workspace_dir or "",
        )

    from ..tools.jobs import BackgroundJobRegistry

    nested = call_kind == "subagent_step"
    job_registry = BackgroundJobRegistry.for_run(tools, nested=nested)
    if job_registry is not None and inject_queue is None:
        inject_queue = InjectionManager()
    if job_registry is not None and not nested:
        from ..tools.model_tool_context import current_model_tool_context

        model_ctx = current_model_tool_context()
        if model_ctx is not None and model_ctx.activity is not None:
            model_ctx.activity.job_registry = job_registry

    tool_run_context = ToolRunContext(
        messages=messages, hooks=hook_mgr, result_storage=result_storage,
        hook_dispatch=_services.hook_dispatch, hook_context=_services.hook_context,
        is_cancelled=cancelled, record_call=tool_messages.record_call,
        run_control=run_control if hasattr(run_control, "own_invocations") else None,
        job_registry=job_registry, nested=nested,
        inject_queue=inject_queue,
        step_getter=lambda: compaction_state.step,
        flush_calls=tool_messages.flush_calls,
        commit_result=tool_messages.commit_result,
        validate_followup=validate_followup,
        policy_error=browser_intent_policy.tool_call_error,
        managed_browser_click_requested=browser_intent_policy.managed_browser_click_requested,
        session_log=session_log,
        completion_gates=completion_checks.gates,
        workspace_dir=workspace_dir,
        session_id=session_id, turn_id=turn_id,
        permission_negotiator=permission_negotiator, logger=logger,
        resource_ledger=resource_ledger, activate_skill=active_skill_activator,
        skill_reader=context_engine.tool_reader if context_engine is not None else None,
        correction_observer=(
            _correction_observer
            if memory_lookup and isinstance(correction_writer, MemoryWriteCorrectionTool)
            else None
        ),
    )
    configure = getattr(tool_engine, "aconfigure_run", tool_engine.configure_run)
    configured = configure(
        tool_run_context,
        ToolExecutionOptions(
            tool_call_limits=tool_call_limits, max_tool_calls=max_tool_calls,
            tool_limits=effective_tool_limits, max_steps=max_steps, no_progress_limit=no_progress_limit,
            max_delegated_tool_calls=max_delegated_tool_calls,
            search_files_empty_result_limit=search_files_empty_result_limit,
            tool_concurrency_limits=effective_tool_limits.concurrency_limits(),
            max_parallel_tools=max_parallel_tools,
            batch_timeout_seconds=parallel_tool_timeout_seconds,
            activity_interval_seconds=_runtime_defaults.tool_activity_interval_seconds,
            event_poll_interval_seconds=_runtime_defaults.tool_event_poll_interval_seconds,
            cancel_grace_seconds=_runtime_defaults.parallel_tool_cancel_grace_seconds,
            artifact_detection_enabled=artifact_detection_enabled,
        ),
    )
    if inspect.isawaitable(configured):
        await configured
    if tool_run_context_sink is not None:
        tool_run_context_sink(tool_run_context)
    visible_tool_call_total = 0
    empty_final_answer_retry_injected = False
    textual_call_retried = False
    verified_evidence_urls: set[str] = set()
    forced_plan_guidance_injected = False
    collection_reminder_sent = False
    plan_approval_approved = _plan_approval_is_approved(plan_approval)

    async def cancellation_done_event() -> DoneEvent:
        if hook_mgr.hooks:
            await hook_mgr.fire_done(stop_reason=StopReason.CANCELLED, final_content="Task cancelled by user.")
        return DoneEvent(stop_reason=StopReason.CANCELLED, final_content="Task cancelled by user.")

    async def run_checkpoint() -> bool:
        """Honor cooperative pause/resume at a run-safe boundary."""
        if run_control is not None and not await run_control.checkpoint():
            return False
        return not cancelled()

    compaction_started = False

    def end_failed_compaction(stage: str, error: str) -> None:
        nonlocal compaction_started
        if compaction_started:
            session_log.append("compaction/end", {
                "format": 2, "turn": session_turn, "step": step + 1,
                "mode": "error", "stage": stage, "error": error,
            })
            session_log.flush()
            compaction_started = False

    async def prepare_compaction(
        history_token_limit, *, force=False, estimate_tools=None, skip_check=False, request_headroom_tokens=None,
        main_projection=None, rejected_request_input=None,
    ):
        nonlocal prepared_tools, projection
        # Fit toward the proactive target, but allow irreducible history up
        # to the safe send limit. The final projection prices the whole request.
        if force and (slack := request_limit() - token_limit) > 0:
            history_token_limit += slack
            request_headroom_tokens = (request_headroom_tokens or 0) + slack
        # Context may project effective rules before estimation and summary.
        # Older custom contexts retain the identity projection.
        project_history = getattr(context_engine, "project_history", None)
        effective_messages = project_ordered_history(messages, project_history) if callable(project_history) else messages

        estimated_before = 0

        def record_start(estimated: int) -> None:
            nonlocal compaction_started, estimated_before
            estimated_before = estimated
            # The canonical live surface is already committed at the step
            # boundary (before prepare_request), and nothing durable is added
            # between that commit and compaction, so there is nothing new to
            # persist here — only record the compaction start marker.
            if session_log is not None and session_turn is not None:
                session_log.append("compaction/start", {
                    "format": 2, "turn": session_turn, "step": step + 1,
                    "estimatedBefore": estimated, "tokenLimit": history_token_limit,
                })
                session_log.flush()
                compaction_started = True

        def before_summary(estimated: int) -> None:
            record_start(estimated)
            if compaction_state.refilled_rapidly and compaction_state.rapid_refills >= 2:
                raise _CompactionThrashing(estimated)

        summary_projector = getattr(context_engine, "prepare_summary", None)
        if initial_context_transition is not None:
            summary_projector = getattr(context_engine, "preview_summary", summary_projector)

        async def project_compacted_history(history, *, max_skill_bodies=None, skill_budget=None):
            if stable_tool_context and not named_tool_context:
                history = tool_exposure_manager.restore_compacted_descriptions(history)
            if not named_tool_context or not prepared_tools.routed_definitions:
                append_tool_descriptions(history, compaction=True)
            project = getattr(context_engine, "acompact_history", None)
            if not callable(project):
                project = getattr(context_engine, "compact_history", None)
            if not callable(project):
                return history
            parameters = inspect.signature(project).parameters
            kwargs = {}
            if "token_limit" in parameters:
                kwargs["token_limit"] = history_token_limit
            if "max_skill_bodies" in parameters:
                kwargs["max_skill_bodies"] = max_skill_bodies
            if "skill_budget" in parameters:
                kwargs["skill_budget"] = skill_budget
            elif "defer_skill_budget" in parameters:
                kwargs["defer_skill_budget"] = True
            projected = project(messages, history, **kwargs)
            return await projected if inspect.isawaitable(projected) else projected

        if main_projection is None:
            main_request = (*messages, *request_context_messages)
            if transient_message is not None:
                main_request = (*main_request, transient_message)
        else:
            main_request = tuple(main_projection.messages)

        # Request-only tool follow-ups and embedded Skill references are priced
        # in the main request, but must not be forwarded to the summary.
        # A turn instruction must not become part of a durable summary.
        share_prefix = (not has_turn_instruction and transient_message is None
                        and not getattr(main_projection, "input_tokens", 0))
        inputs = CompactionInput(
            history=tuple(effective_messages), durable_history=tuple(messages), token_limit=history_token_limit,
            llm=llm, api_total_tokens=api_total_tokens,
            session_id=session_id, turn_id=turn_id, title=title,
            api_prompt_tokens=api_prompt_tokens, tools=tools,
            summary_llm=(initial_context_transition.summary_llm
                         if initial_context_transition is not None else summary_llm),
            before_summary=before_summary, session_log=session_log,
            force=force, estimate_tools=estimate_tools,
            skip_check=skip_check,
            summary_input_token_limit=(initial_context_transition.previous_token_limit
                                       if initial_context_transition is not None else configured_input_limit),
            summary_projector=summary_projector,
            request_headroom_tokens=request_headroom_tokens,
            compacted_history_projector=project_compacted_history,
            compaction_source_projector=getattr(context_engine, "compaction_source", None),
            calibration=calibration,
            summary_tools=tuple(tool_list),
            main_request_history=main_request, summary_request_history=main_request if share_prefix else None,
            rejected_request_input=rejected_request_input,
        )
        try:
            # Independent summaries can omit the system prompt and tool schemas.
            # If those alone exceed the main budget, use the local recovery path.
            if (not skip_check and main_request and main_request[0].role == "system"
                    and _calibrated_context_estimate(
                        [main_request[0]], estimate_tools, llm=llm, calibration=calibration,
                    ) > request_limit()):
                estimated = request_input_tokens(effective_messages, estimate_tools, llm=llm, calibration=calibration)
                result = CompactionOutcome(None, estimated, estimated, mode="blocked")
            else:
                result = await compact_engine.compact_if_needed(inputs)
        except asyncio.CancelledError:
            await run_session_write(session_log, end_failed_compaction, "cancelled", "Compaction cancelled")
            raise
        except (SessionLogCorrupted, SessionLogDurabilityError, SessionLogReplayError):
            raise
        except Exception as exc:
            if isinstance(exc, _CompactionThrashing):
                compaction_state.rapid_refills = 0
                compaction_state.last_compaction_step = None
                reason = "Rapid context refills"
            else:
                reason = type(exc).__name__
            result = CompactionOutcome(None, estimated_before, estimated_before, mode="error", error=reason)

        # A fallback adds its own instructions and may truncate the latest
        # request. Prefer the complete original over that cut if it fits.
        # Only a local budget rejection is eligible, never a failed API call.
        if (getattr(main_projection, "budget_blocked", False) and not cancelled()
                and result.mode != "summary" and request_limit() > token_limit):
            original = await prepare_request(messages, allow_headroom=True)
            if not original.blocked_reason:
                projection = original
                await run_session_write(session_log, end_failed_compaction, "cut", "Original request fits")
                return CompactionOutcome(None, result.estimated_before, result.estimated_before)

        if result.blocked or result.mode == "error" or result.provider_error is not None:
            if not cancelled():
                try:
                    recovered = await recover_compaction(inputs, result)
                except Exception as exc:
                    _log.warning("local compaction unavailable: %s", type(exc).__name__)
                else:
                    if recovered.mode == "fallback" and not compaction_started:
                        await run_session_write(session_log, record_start, recovered.estimated_before)
                    result = recovered
            if result.mode != "fallback":
                await run_session_write(session_log, end_failed_compaction, "cut", result.error or "No valid cut")
                # Never publish a rejected candidate. The complete request projection
                # still enforces the model limit when the original history is reused.
                return CompactionOutcome(None, result.estimated_before, result.estimated_before,
                                         mode="blocked" if result.blocked else "none", error=result.error)
        elif compaction_started and result.messages is None:
            await run_session_write(session_log, end_failed_compaction, "cut", result.error or "No valid compaction cut")
        if named_tool_context and result.messages is not None and prepared_tools.routed_definitions:
            # The summary used the original prefix. A server or grant may
            # have changed while it ran. Price the cut against live bindings.
            prepared_tools = _services.tool_engine.prepare_tools(
                is_tool_visible=browser_intent_policy.is_tool_visible,
            )
            limit = history_token_limit - (request_headroom_tokens or 0)
            remaining = limit - result.estimated_after
            candidates = []
            for ref, definition in tool_exposure_manager.compaction_candidates(prepared_tools):
                cost = _calibrated_context_estimate(
                    [], {definition.name: definition}, llm=llm, calibration=calibration,
                )
                if cost <= remaining:
                    candidates.append((ref, definition))
                    remaining -= cost
            count = len(candidates)
            while True:
                proposed = replace(prepared_tools, definitions=(
                    *prepared_tools.definitions, *(definition for _, definition in candidates[:count]),
                ))
                preview = list(result.messages)
                append_tool_descriptions(preview, compaction=True, prepared=proposed)
                estimate = _calibrated_context_estimate(
                    without_native_descriptions(preview, proposed),
                    {tool.name: tool for tool in proposed.definitions}, llm=llm, calibration=calibration,
                )
                if estimate <= limit or not count:
                    break
                count //= 2
            additions = preview[len(result.messages):]
            plan = result.plan
            if plan is not None and additions:
                plan = replace(plan, appends=[*plan.appends, *additions])
            result = replace(result, messages=preview, plan=plan, estimated_after=estimate,
                             native_tool_refs=tuple(ref for ref, _ in candidates[:count]))
            prepared_tools = proposed
        return result

    def commit_compaction(result: CompactionOutcome):
        """Publish the approved compaction through the durable surface."""
        nonlocal api_total_tokens, api_prompt_tokens, compaction_started
        event = None
        new_msgs, _skip_next_token_check, est_before = result
        if new_msgs is not None:
            # The compacted surface retains the host's original system record;
            # effective rules are projected again for every request.
            new_msgs[0] = messages[0]
            if session_log is not None and session_turn is not None:
                commit_plan = getattr(session_log, "commit_compaction", None)
                replay = getattr(session_log, "replay", None)
                plan = result.plan
                if callable(commit_plan):
                    if plan is None or tuple(m._surface_seq for m in messages[1:]) != plan.source_seqs:
                        end_failed_compaction("commit", "Compaction plan does not match live history")
                        raise SessionLogReplayError("compaction plan does not match live history")
                    try:
                        commit_plan(plan, turn=session_turn, step=step + 1)
                    except SessionLogCorrupted as exc:
                        end_failed_compaction("commit", str(exc))
                        raise SessionLogReplayError("compaction plan does not match the session surface") from exc
                else:
                    # Legacy stores serialize the entire surface. Their copied
                    # tail will have new seqs, so expire its old usage before writing.
                    if plan is not None:
                        tail_end = len(new_msgs) - len(plan.appends)
                        for index in range(2, tail_end):
                            retained = new_msgs[index]
                            if retained.usage is not None or retained.request_only_input_tokens:
                                new_msgs[index] = retained.model_copy(
                                    update={"usage": None, "request_only_input_tokens": 0},
                                )
                    session_log.replace_surface(new_msgs[1:], turn=session_turn, step=step + 1)
                session_log.append("compaction/end", {
                    "format": 2, "turn": session_turn, "step": step + 1, "mode": result.mode,
                    "cutSeq": plan.cut_seq if plan is not None else None,
                    "summaryInput": list(result.summary_input) if result.summary_input is not None else None,
                    "summaryOmitted": [list(pair) for pair in result.summary_omitted],
                    "headTruncated": result.head_truncated, "degradation": result.degradation,
                    "estimatedBefore": est_before, "estimatedAfter": result.estimated_after,
                    "summaryRetries": result.summary_retries, "summaryPath": result.summary_path,
                    "error": result.error,
                })
                session_log.flush()
                compaction_started = False
                if callable(replay):
                    try:
                        messages[:] = [messages[0], *replay().messages]
                    except Exception as exc:
                        raise SessionLogReplayError(
                            "compaction committed but the live surface could not be replayed"
                        ) from exc
                else:
                    messages[:] = new_msgs
            else:
                messages[:] = new_msgs
            if resource_ledger is not None:
                resource_ledger.rotate_epoch()
                _log.info(
                    "context_resource/epoch_rotated transform=summary epoch=%d",
                    resource_ledger.epoch,
                )
            event = SummarizationEvent(
                estimated_tokens=est_before,
                api_tokens=api_prompt_tokens,
                token_limit=token_limit,
                estimated_after=result.estimated_after,
                mode=result.mode,
                summary_calls=result.summary_calls,
                micro_compacted=0,
                error=result.error,
                error_type=result.error_type,
                trigger_source=result.trigger_source,
                summary_retries=result.summary_retries,
                head_truncated=result.head_truncated,
                summary_path=result.summary_path,
                degradation=result.degradation,
            )
            # The usage counters belong to the pre-compaction request.  The
            # rebuilt surface has been re-based by the compact engine; until a
            # new provider response arrives, estimate it from that surface.
            api_total_tokens = 0
            api_prompt_tokens = 0
            compaction_state.record()
        return event

    async def publish_compaction(result: CompactionOutcome):
        nonlocal tool_list, budget_tools_by_name, prepared_tools
        snapshot = list(messages) if memory_extractor and result.messages is not None else None
        event = await run_session_write(session_log, commit_compaction, result)
        if event is not None and named_tool_context:
            tool_exposure_manager.commit_native_tools(result.native_tool_refs)
            prepared_tools = _services.tool_engine.prepare_tools(
                is_tool_visible=browser_intent_policy.is_tool_visible,
            )
            tool_list = list(prepared_tools.definitions)
            budget_tools_by_name = {tool.name: tool for tool in tool_list}
        if snapshot is not None and event is not None:
            asyncio.create_task(memory_extractor.maybe_extract(snapshot, "pre_summarize", turn_id=memory_turn_id))
        return event

    async def compact_context(
        history_token_limit, *, force=False, estimate_tools=None, skip_check=False,
        main_projection=None, rejected_request_input=None,
    ):
        result = await prepare_compaction(
            history_token_limit, force=force, estimate_tools=estimate_tools, skip_check=skip_check,
            main_projection=main_projection, rejected_request_input=rejected_request_input,
        )
        if cancelled():
            await run_session_write(session_log, end_failed_compaction, "cancelled", "Compaction cancelled")
            return result, None
        return result, await publish_compaction(result)

    async def apply_local_replies(step):
        while isinstance(inject_queue, InjectionManager) and inject_queue.has_local_reply():
            _, event = await inject_queue.aapply_next(
                messages, commit=(lambda: checkpoint_messages(step)) if session_log is not None else None,
                cancelled=cancelled, session_log=session_log,
            )
            yield event

    from ..tools.jobs import build_lost_jobs_injection, record_job_notice_committed, wait_first

    def _has_queued_injections() -> bool:
        return inject_queue is not None and not inject_queue.empty()

    def _has_user_followup() -> bool:
        if isinstance(inject_queue, InjectionManager):
            return inject_queue.user_steer_event.is_set() and not inject_queue.has_local_reply()
        return _has_queued_injections()

    def _has_pending_turn_jobs() -> bool:
        return (
            job_registry is not None
            and not step_budget_exhausted
            and job_registry.has_blocking_turn_jobs()
        )

    async def _park_for_background_jobs(park_step: int) -> AsyncIterator[AgentEvent]:
        """Wait for finite background work while services stay available."""
        assert job_registry is not None
        activity_interval = max(0.5, float(_runtime_defaults.tool_activity_interval_seconds))
        coalesce_seconds = 0.1
        last_activity = perf_counter()
        has_wait_cancel = run_control is not None and hasattr(run_control, "wait_cancelled")
        while not cancelled() and job_registry.has_blocking_turn_jobs() and not _has_queued_injections():
            job_registry.change_event.clear()
            if cancelled() or not job_registry.has_blocking_turn_jobs() or _has_queued_injections():
                break
            waitables: list[Any] = [job_registry.change_event.wait()]
            if isinstance(inject_queue, InjectionManager):
                waitables.append(inject_queue.item_ready_event.wait())
            if has_wait_cancel:
                waitables.append(run_control.wait_cancelled())
            poll_timeout = (
                activity_interval
                if has_wait_cancel
                else min(activity_interval, float(_runtime_defaults.tool_event_poll_interval_seconds))
            )
            await wait_first(waitables, poll_timeout)
            if cancelled():
                break
            if _has_queued_injections():
                is_user_steer = (
                    isinstance(inject_queue, InjectionManager)
                    and inject_queue.user_steer_event.is_set()
                )
                if not is_user_steer and job_registry.has_blocking_turn_jobs():
                    steer_waitables: list[Any] = []
                    if isinstance(inject_queue, InjectionManager):
                        steer_waitables.append(inject_queue.user_steer_event.wait())
                    if has_wait_cancel:
                        steer_waitables.append(run_control.wait_cancelled())
                    await wait_first(steer_waitables, coalesce_seconds)
                break
            now = perf_counter()
            if now - last_activity >= activity_interval:
                active = job_registry.blocking_turn_jobs()
                yield LLMActivityEvent(
                    step=park_step,
                    payload={
                        "phase": "waiting_on_background_jobs",
                        "active_jobs": [job.snapshot() for job in active],
                    },
                )
                last_activity = now

    # Surface any crash-lost background jobs once at the start of a resumed turn.
    lost_injection = build_lost_jobs_injection(session_log)
    if lost_injection is not None:
        if inject_queue is None:
            inject_queue = InjectionManager()
        inject_queue.put_nowait(lost_injection)

    # Explicitly bounded runs get one extra iteration for their final answer.
    steps = step_counter() if max_steps is None else range(max_steps + 1)
    after_answer = False
    for step in steps:
        step_budget_exhausted = step == max_steps
        has_next_step = max_steps is None or step + 1 < max_steps
        if resource_ledger is not None:
            invalidated = resource_ledger.reconcile(messages)
            if invalidated:
                _log.info(
                    "context_resource/ledger_reconciled invalidated=%s epoch=%d",
                    ",".join(invalidated),
                    resource_ledger.epoch,
                )
        for message in messages:
            if message.role == "user":
                verified_evidence_urls.update(_http_urls(message.content))

        # ── Cancellation check (top of step) ────────────────
        # No cleanup needed here — messages are consistent at step boundaries.
        if not await run_checkpoint():
            yield await cancellation_done_event()
            return

        compaction_state.step += 1
        step_start = perf_counter()
        # ── Drain inject queue (in-stream injection) ───────
        if inject_queue:
            while not inject_queue.empty():
                if isinstance(inject_queue, InjectionManager):
                    def commit_injection():
                        if session_log is not None:
                            checkpoint_messages(step)
                    injection, injected_event = await inject_queue.aapply_next(
                        messages, commit=commit_injection, cancelled=cancelled, session_log=session_log,
                        after_answer=after_answer,
                    )
                else:
                    injection = parse_queued_injection(inject_queue.get_nowait())
                    if injection is None:
                        continue
                    injected_event = injection.apply(messages, after_answer=after_answer)
                if (injection.kind is InjectionKind.USER_SUPPLEMENT and injected_event.status == "injected"
                        and injected_event.local_reply is None):
                    browser_intent_policy.include_user_supplement(injection.content)
                    await completion_checks.include_inputs(
                        tools, CompletionContext(tuple(messages), cancelled, session_log, turn_id,
                                                 resume_scope=messages,
                                                 skill_reader=context_engine.tool_reader if context_engine is not None else None),
                    )
                    expose_gate_tools()
                if (injection.kind is InjectionKind.BACKGROUND_JOB
                        and injected_event.status == "injected"):
                    record_job_notice_committed(
                        job_registry, session_log, injection.injection_id,
                        turn_id=turn_id, step=step + 1,
                    )
                yield injected_event
        after_answer = False

        if tool_run_context.background_artifacts:
            for artifact in tool_run_context.background_artifacts:
                yield artifact
            tool_run_context.background_artifacts.clear()

        plan_approval_gate_enabled = (
            require_plan_approval
            and not plan_approval_approved
            # An explicit gate (e.g. a host rejection) outranks a short reply.
            and (
                force_plan_start
                or not text_is_short_non_task_reply(
                    _latest_user_text(messages) if plan_start_text is None else plan_start_text
                )
            )
        )
        if (force_plan_start or plan_approval_gate_enabled) and not forced_plan_guidance_injected:
            forced_plan_guidance_injected = True
            guidance = _FORCED_PLAN_APPROVAL_GUIDANCE if plan_approval_gate_enabled else _FORCED_PLAN_GUIDANCE
            yield MessageInjection(InjectionKind.PLAN, guidance).apply(messages)

        for guidance in tool_engine.budget_guidance():
            yield MessageInjection(
                InjectionKind.BUDGET, guidance,
            ).apply(messages)

        # ── Fresh tool-result aggregate budget (Layer 1) ───
        budget_outcome = await run_session_write(
            session_log, tool_messages.apply_fresh_budget, result_storage,
            tools=tools, session_id=session_id, step=step + 1,
        )
        if budget_outcome.persisted_count:
            _log.info(
                "tool_result_budget persisted=%d fresh=%d before=%d after=%d limit=%d",
                budget_outcome.persisted_count,
                budget_outcome.fresh_count,
                budget_outcome.original_chars,
                budget_outcome.remaining_chars,
                result_storage.aggregate_budget,
            )
        # ── Context preparation and usage-driven summarization (Layer 2) ───
        # The Context Engine owns the complete request projection (history,
        # schemas, references, overlays, and transient input). Prepare that
        # projection first so the compaction decision is based on the same
        # request that would otherwise reach the provider. If compaction
        # changes durable history, prepare the request again before sending it.
        prepared_tools = _services.tool_engine.prepare_tools(
            is_tool_visible=browser_intent_policy.is_tool_visible,
        )
        stable_tool_context = bool(getattr(tool_exposure_manager, "stable_prefix", False))
        named_tool_context = stable_tool_context and getattr(tool_exposure_manager, "by_name", False)
        bootstrap_descriptions = getattr(tool_exposure_manager, "pending_bootstrap_descriptions", None)
        tool_context_added = False

        def append_tool_descriptions(history, *, compaction=False, prepared=None):
            nonlocal tool_context_added
            if bootstrap_descriptions is not None:
                snapshot = prepared or prepared_tools
                options = {}
                if named_tool_context:
                    options["native_names"] = snapshot.native_route_names
                    options["preview"] = compaction
                descriptions = bootstrap_descriptions(
                    visible_history=history, offered_tools=snapshot.targets.values(), **options,
                )
                history.extend(
                    Message(role="user", source="runtime", name="tool_descriptions", content=description,
                            runtime_kind="tool_descriptions" if stable_tool_context else None,
                            compaction_node="appended" if compaction else None)
                    for description in descriptions
                )
                tool_context_added |= bool(descriptions)

        append_tool_descriptions(messages)
        tool_list = list(prepared_tools.definitions)
        budget_tools_by_name = {tool.name: tool for tool in tool_list}
        request_context_messages = [
            message
            for message in (auto_memory_context_message,)
            if message is not None
        ]
        request_context_messages.extend(correction_messages)
        has_turn_instruction = isinstance(inject_queue, InjectionManager) and bool(inject_queue.turn_instruction)
        if isinstance(inject_queue, InjectionManager) and (inject_queue.request_injections is not None or has_turn_instruction):
            async with session_write_lock(session_log):
                runtime_messages, runtime_events = inject_queue.prepare_request_context(messages)
            request_context_messages.extend(runtime_messages)
            for event in runtime_events:
                yield event
        transient_message = (
            Message(
                role="user",
                source="runtime",
                content=list(pending_transient_followup_blocks),
                trace_redact_content=True,
            )
            if pending_transient_followup_blocks
            else None
        )
        extra_tokens = (request_input_tokens(request_context_messages, {}, llm=llm, calibration=calibration)
                        if request_context_messages else 0)
        transient_tokens = (max(pending_transient_followup_tokens,
            request_input_tokens([transient_message], {}, llm=llm, calibration=calibration)) if transient_message is not None else 0)
        history_token_limit = max(
            1,
            token_limit - extra_tokens - transient_tokens,
        )
        if cancelled():
            yield await cancellation_done_event()
            return

        # ── Near-limit wrap-up nudge (one-shot) ─────────────
        # Reserve the final few steps for synthesis: stop further
        # research and force a self-contained answer from gathered
        # material before the step budget is exhausted.
        if max_steps is not None and (
            step_budget_exhausted or (
                not wrapup_injected
                and max_steps > wrapup_remaining_steps
                and step >= max_steps - wrapup_remaining_steps
            )
        ):
            wrapup_injected = True
            wrapup_text = near_limit_wrapup_text(step, max_steps)
            yield MessageInjection(
                InjectionKind.BUDGET, wrapup_text,
            ).apply(messages)

        # ── No-progress circuit breaker (one-shot) ──────────
        # The agent has gone no_progress_limit consecutive steps without a
        # single useful tool result. Stop the flailing and force a synthesis
        # from whatever was gathered, rather than burning the rest of the
        # step budget on the same failing approach.
        if (
            not wrapup_injected
            and no_progress_limit
            and no_progress_steps >= no_progress_limit
        ):
            wrapup_injected = True
            stall_text = no_progress_wrapup_text(no_progress_steps)
            yield MessageInjection(
                InjectionKind.NO_PROGRESS, stall_text,
            ).apply(messages)

        # ── Step start ──────────────────────────────────────
        reported_max_steps = step + 1 if step_budget_exhausted else max_steps
        yield StepStart(step=step + 1, max_steps=reported_max_steps)
        if cancelled():
            yield await cancellation_done_event()
            return
        if hook_mgr.hooks:
            await hook_mgr.fire_step_start(step=step + 1, max_steps=reported_max_steps)
        if cancelled():
            yield await cancellation_done_event()
            return

        # Recheck actual reservations after StepStart. One tool's limit or a
        # low-budget reminder must not restrict the child's working requests.
        child_handoff = False
        child_blocked_reason = _CHILD_HANDOFF_GUIDANCE
        if nested:
            remaining = getattr(tool_engine, "remaining_tool_calls", None)
            window = current_parallel_tool_window()
            child_handoff = (
                step_budget_exhausted or (remaining is not None and remaining <= 0)
                or (window is not None and window.summary_started)
            )
            if remaining is not None and remaining <= 0:
                child_blocked_reason = "DELEGATED_BUDGET_EXHAUSTED: " + _CHILD_HANDOFF_GUIDANCE
            if child_handoff:
                yield MessageInjection(InjectionKind.BUDGET, _CHILD_HANDOFF_GUIDANCE).apply(messages)

        # Commit the canonical live surface after step hooks and runtime
        # injections, including wrap-up nudges. Persist before either request
        # projection or compaction, even for callers without an Agent wrapper.
        if session_log is not None and session_turn is not None:
            await run_session_write(session_log, checkpoint_messages, step + 1)

        # ── LLM call (streaming) ──────────────────────────────
        if context_engine is not None:
            prepare = getattr(context_engine, "aprepare_request", context_engine.prepare_request)
            if initial_context_transition is not None:
                prepare = getattr(context_engine, "apreview_request", prepare)

            async def prepare_request(history, *, allow_headroom=False):
                nonlocal token_limit
                # A same-route summary can also reveal a tighter ceiling.
                bounded_limit = compaction_target(token_limit)
                if bounded_limit != token_limit and initial_context_transition is None:
                    result_storage.set_context_token_limit(bounded_limit)
                token_limit = bounded_limit
                projection = prepare(
                    history, prepared_tools=prepared_tools, token_limit=request_limit() if allow_headroom else token_limit,
                    output_tokens=output_budget,
                    extra_messages=tuple(request_context_messages),
                    transient_message=transient_message,
                    transient_tokens=pending_transient_followup_tokens,
                )
                projection = await projection if inspect.isawaitable(projection) else projection
                if initial_context_transition is None and (edits := getattr(projection, "history_edits", ())):
                    await run_session_write(session_log, publish_history_edits, edits)
                return projection

            def projected_input_tokens(projection):
                measured = getattr(projection, "total_input_tokens", None)
                return measured if measured is not None else request_input_tokens(
                    projection.messages, budget_tools_by_name, llm=llm, calibration=calibration,
                )

            projection = await prepare_request(messages)
            # A blocked projection means the complete request is over budget.
            # Compact at a slightly tighter history limit to leave room for
            # provider-side framing, then always rebind/reproject the live
            # history before deciding whether to call the provider.
            projection_budget_blocked = bool(
                projection.blocked_reason
                and getattr(projection, "budget_blocked", False)
            )
            if initial_context_transition is not None:
                result = None
                if projection_budget_blocked:
                    reserve = REQUEST_INPUT_HEADROOM_TOKENS + max(
                        0, projection.request_only_input_tokens - transient_tokens,
                    ) + getattr(projection, "required_reference_tokens", 0)
                    result = await prepare_compaction(
                        history_token_limit, force=True, estimate_tools=budget_tools_by_name,
                        request_headroom_tokens=reserve,
                        main_projection=projection,
                    )
                    if result.messages is not None and not result.blocked and not cancelled():
                        result.messages[0] = messages[0]
                        preview = list(result.messages)
                        append_tool_descriptions(preview)
                        projection = await prepare_request(preview, allow_headroom=True)
                if cancelled():
                    await run_session_write(session_log, end_failed_compaction, "cancelled", "Compaction cancelled")
                    yield await cancellation_done_event()
                    return
                if projection.blocked_reason:
                    await run_session_write(session_log, end_failed_compaction, "projection", projection.blocked_reason)
                    error_code = result.error_code if result is not None else None
                    msg = (
                        "Could not fit this conversation into the selected model. "
                        "The previous model is still active and your message was kept."
                    )
                    if hook_mgr.hooks:
                        await hook_mgr.fire_error(message=msg, is_fatal=True, exception=None)
                        await hook_mgr.fire_done(stop_reason=StopReason.ERROR, final_content=msg)
                    yield ErrorEvent(
                        message=msg, is_fatal=True, error_code=error_code or "MODEL_SWITCH_CONTEXT_PREPARATION_FAILED",
                        error_category="context_length" if projection_budget_blocked else None,
                        error_details={"model": getattr(llm, "model", ""), "totalLimitTokens": token_limit,
                                       "reason": projection.blocked_reason},
                    )
                    yield DoneEvent(stop_reason=StopReason.ERROR, final_content=msg)
                    return
                summarization_event = await publish_compaction(result) if result is not None else None
                if summarization_event is not None:
                    append_tool_descriptions(messages)
                    context_engine.bind_history(messages)
                    yield summarization_event
            else:
                estimated_history, _ = _estimate_context_from_latest_response(
                    messages,
                    budget_tools_by_name,
                    api_total_tokens=api_total_tokens,
                    api_prompt_tokens=api_prompt_tokens,
                    llm=llm,
                    calibration=calibration,
                )
                request_reserve = max(
                    extra_tokens + transient_tokens,
                    projected_input_tokens(projection) - estimated_history,
                ) + getattr(projection, "required_reference_tokens", 0)
                compaction_limit = max(1, token_limit - request_reserve)
                for compaction_attempt in range(MAX_CONTEXT_COMPACTION_ATTEMPTS):
                    if cancelled():
                        yield await cancellation_done_event()
                        return
                    result, summarization_event = await compact_context(
                        compaction_limit,
                        force=projection_budget_blocked,
                        estimate_tools=budget_tools_by_name,
                        main_projection=projection,
                        skip_check=(not projection.blocked_reason
                                    and projected_input_tokens(projection) <= token_limit),
                    )
                    if summarization_event is not None:
                        yield summarization_event
                    if cancelled():
                        yield await cancellation_done_event()
                        return
                    if result.blocked:
                        break
                    if result.messages is not None:
                        # Delivery facts must be rebound to the compacted surface.
                        append_tool_descriptions(messages)
                        projection = await prepare_request(messages, allow_headroom=True)
                    projection_budget_blocked = bool(
                        projection.blocked_reason and getattr(projection, "budget_blocked", False)
                    )
                    if not projection_budget_blocked:
                        break
                    if compaction_attempt + 1 == MAX_CONTEXT_COMPACTION_ATTEMPTS:
                        break
                    full_input_tokens = projected_input_tokens(projection)
                    current_history_tokens, _ = _estimate_context_from_latest_response(
                        messages, budget_tools_by_name, llm=llm, calibration=calibration,
                    )
                    # Restored references/images can add input after compaction.
                    # Tighten against that exact projection, never the old usage.
                    request_reserve = max(0, full_input_tokens - current_history_tokens)
                    request_reserve += getattr(projection, "required_reference_tokens", 0)
                    next_limit = max(1, min(
                        compaction_limit - max(1, full_input_tokens - token_limit),
                        token_limit - request_reserve,
                    ))
                    if next_limit >= compaction_limit:
                        break
                    compaction_limit = next_limit
            if initial_context_transition is None and result.blocked:
                budget_details = {
                    "stage": "history_compaction", "totalLimitTokens": token_limit,
                    "historyLimitTokens": compaction_limit,
                    "estimatedHistoryTokens": result.estimated_after,
                    "extraInputTokens": extra_tokens, "transientInputTokens": transient_tokens,
                    "skillReferenceTokens": 0,
                }
                msg = (
                    "Context exceeds the safe context budget "
                    f"({result.estimated_after} estimated history tokens; history limit {compaction_limit}; "
                    f"total input limit {token_limit}; extra input {extra_tokens}; transient input {transient_tokens}; "
                    "Skill references not yet projected). "
                    "Start a new session or reduce active instructions/tool output before retrying."
                )
                if hook_mgr.hooks:
                    await hook_mgr.fire_error(message=msg, is_fatal=True, exception=None)
                    await hook_mgr.fire_done(stop_reason=StopReason.ERROR, final_content=msg)
                yield ErrorEvent(message=msg, is_fatal=True,
                                 error_code=result.error_code or "CONTEXT_INPUT_BUDGET_EXCEEDED",
                                 error_category="context_length",
                                 error_details=budget_details)
                yield DoneEvent(stop_reason=StopReason.ERROR, final_content=msg)
                return
            if projection.blocked_reason:
                msg = projection.blocked_reason or "Context remains above the safe input limit after bounded compaction."
                if hook_mgr.hooks:
                    await hook_mgr.fire_error(message=msg, is_fatal=True, exception=None)
                    await hook_mgr.fire_done(stop_reason=StopReason.ERROR, final_content=msg)
                # Preserve legacy text while exposing a stable identity to hosts.
                input_image_blocked = msg.partition(":")[0] == "INPUT_IMAGE_NOT_ADOPTED"
                error_details = ({"stage": "request_projection", "totalLimitTokens": token_limit,
                                  "estimatedInputTokens": projected_input_tokens(projection)}
                                 if projection_budget_blocked else {})
                if input_image_blocked:
                    error_details["reason"] = msg
                yield ErrorEvent(
                    message=msg, is_fatal=True,
                    error_code=("INPUT_IMAGE_NOT_ADOPTED" if input_image_blocked else
                                "CONTEXT_INPUT_BUDGET_EXCEEDED" if projection_budget_blocked else None),
                    error_category="context_length" if projection_budget_blocked else None,
                    error_details=error_details or None,
                )
                yield DoneEvent(stop_reason=StopReason.ERROR, final_content=msg)
                return
        else:
            if initial_context_transition is not None:
                raise ValueError("A context transition requires a request context engine")
            # Legacy manually constructed service bundles may omit Context.
            # Keep the historical estimate-driven compaction path for those
            # bundles; the canonical path above is prepare-first.
            result, summarization_event = await compact_context(
                history_token_limit, estimate_tools=budget_tools_by_name,
            )
            if summarization_event is not None:
                yield summarization_event
            if result.blocked:
                msg = result.error or "Context remains above the safe context budget after bounded compaction."
                yield ErrorEvent(message=msg, is_fatal=True,
                                 error_code=result.error_code or "CONTEXT_INPUT_BUDGET_EXCEEDED",
                                 error_category="context_length")
                yield DoneEvent(stop_reason=StopReason.ERROR, final_content=msg)
                return
        advance_step = False
        requested_output_boost, pending_output_boost = pending_output_boost, None
        reactive_request_retry = 0
        retried_image_count = False
        while True:
            request_overlay_tokens = pending_transient_followup_tokens if transient_message is not None else 0
            skill_references = ()
            image_manifest = None
            on_request_committed = None
            on_response_received = None
            materialized_messages = ()
            history_edits = ()
            if context_engine is not None:
                request_messages = projection.context_messages
                provider_request_messages = projection.messages
                skill_references = projection.references
                request_overlay_tokens = projection.request_only_input_tokens
                on_request_committed = getattr(projection, "on_committed", None)
                on_response_received = getattr(projection, "on_response", None)
                if initial_context_transition is not None:
                    history_edits = getattr(projection, "history_edits", ())
                materialized_messages = (
                    *getattr(projection, "history_updates", ()),
                    *getattr(projection, "materialized_skill_messages", ()),
                )
                image_manifest = getattr(projection, "image_context", None)
                for notice in getattr(projection, "image_notices", ()):
                    yield ErrorEvent(message=notice, is_fatal=False, error_code="IMAGE_NOT_DELIVERED")
            else:
                request_messages = [*messages, *request_context_messages]
                if named_tool_context:
                    request_messages = without_native_descriptions(request_messages, prepared_tools)
                provider_request_messages = ([*request_messages, transient_message]
                                             if transient_message is not None else request_messages)

            # Hooks and compaction can yield control after the step-start check.
            # Honour cancellation before committing Skill delivery or any request.
            if cancelled():
                yield await cancellation_done_event()
                return

            # Only the accepted projection may publish new durable context.
            if materialized_messages:
                messages.extend(materialized_messages)
            if ((materialized_messages or stable_tool_context or tool_context_added)
                    and session_log is not None and session_turn is not None):
                await run_session_write(session_log, checkpoint_messages, step + 1)

            acknowledge_search = getattr(tool_exposure_manager, "acknowledge_search_results", None)
            if acknowledge_search is not None:
                acknowledge_search(provider_request_messages)
            if stable_tool_context:
                tool_exposure_manager.ack_bootstrap_descriptions(
                    message.content for message in provider_request_messages
                    if message.role == "user" and message.source == "runtime"
                    and message.name == "tool_descriptions" and isinstance(message.content, str)
                )
                # A result delivered in this request can be used by its response.
                # Refresh only execution routes; provider definitions are frozen in
                # the session manager. A same-response search cannot expand them.
                prepared_tools = _services.tool_engine.prepare_tools(
                    is_tool_visible=browser_intent_policy.is_tool_visible,
                )

            request_max_output = output_budget or None
            output_override = requested_output_boost
            if child_handoff:
                tool_list = []
                if request_output_override:
                    output_override = min(request_max_output or _CHILD_HANDOFF_TOKENS, _CHILD_HANDOFF_TOKENS)
            declared_window = model_context_window(llm)
            windows = [value for value in (declared_window, limits.window) if value is not None]
            window = min(windows, default=None) if request_output_override else None
            if window is not None and request_max_output is not None:
                input_tokens = (
                    projected_input_tokens(projection) if context_engine is not None
                    else request_input_tokens(provider_request_messages, budget_tools_by_name, llm=llm,
                                              calibration=calibration)
                )
                available_output = request_output_room(window, input_tokens, output_override or request_max_output)
                if output_override is not None or available_output < request_max_output:
                    output_override = available_output
            if output_override is not None:
                request_max_output = output_override

            if session_log is not None and session_turn is not None:
                request_provider = getattr(llm, "provider", None)
                if not isinstance(request_provider, str):
                    request_provider = None
                request_model = getattr(llm, "model", None)
                if not isinstance(request_model, str):
                    request_model = None
                request_header = {
                    "turn": session_turn,
                    "step": step + 1,
                    "header": {
                        "config": {
                            "provider": request_provider,
                            "model": request_model,
                            "maxOutputTokens": request_max_output,
                        },
                        "system": messages[0].content,
                        "tools": [tool.to_schema() for tool in tool_list],
                    },
                }
                request_context = {
                    "turn": session_turn,
                    "step": step + 1,
                    "provider": request_provider,
                    "model": request_model,
                    "tokenLimit": token_limit,
                    **({"reactiveRetry": reactive_request_retry} if reactive_request_retry else {}),
                    **(
                        {
                            "autoMemoryContext": {
                                "sha256": hashlib.sha256(
                                    str(auto_memory_context_message.content).encode("utf-8")
                                ).hexdigest(),
                                "chars": len(str(auto_memory_context_message.content)),
                            }
                        }
                        if auto_memory_context_message is not None
                        else {}
                    ),
                }
                # Explicit selections are durable runtime messages. Keep the
                # legacy side-channel only for request-only/on-demand snapshots;
                # emitting an empty field would falsely suggest dual persistence.
                if skill_references:
                    request_context["skillReferences"] = list(skill_references)
                if image_manifest is not None:
                    request_context["imageContext"] = image_manifest
                input_manifest = getattr(projection, "input_context", None) if context_engine is not None else None
                if input_manifest is not None:
                    request_context["inputContext"] = input_manifest

                def record_request_context():
                    header = session_log.append("request/header", request_header)
                    if (context_engine is not None and getattr(projection, "on_dispatch", None) is not None
                            and hasattr(session_log, "undispatched_header_seq")):
                        session_log.undispatched_header_seq = header["seq"]
                    session_log.append("request/context", request_context)
                    session_log.flush()

                await run_session_write(session_log, record_request_context)
            if history_edits:
                await run_session_write(session_log, publish_history_edits, history_edits)
            mark_submitted_tool_results(reversed(messages))

            cache_fingerprint = build_cache_fingerprint(
                messages=request_messages,
                tools=tool_list,
                context=cache_fingerprint_context,
            )
            if cache_fingerprint_sink is not None:
                try:
                    cache_fingerprint_sink(cache_fingerprint)
                except Exception:
                    _log.debug("cache fingerprint sink failed", exc_info=True)
            if logger:
                logger.log_request(
                    messages=request_messages,
                    tools=tool_list,
                    cache_fingerprint=cache_fingerprint,
                )

            # Request diagnostics can fail too. Keep restored material pending until
            # all request logging succeeds, immediately before the provider call.
            if cancelled():
                yield await cancellation_done_event()
                return
            if callable(on_request_committed):
                await run_session_write(session_log, on_request_committed)
            if initial_context_transition is not None:
                initial_context_transition.commit()
                initial_context_transition = None
                result_storage.set_context_token_limit(token_limit)

            llm_debug_sink_token = (
                set_llm_debug_sink(logger.log_llm_debug_record)
                if logger
                else None
            )
            try:
                # Stream thinking and visible text deltas as soon as the provider
                # yields them. Structured progress surfaces such as Todo are
                # emitted as separate events, so visible text does not need a
                # leading buffer to protect host UI ordering.
                text_parts: list[str] = []
                text_tail = ""
                sent_chars = 0
                placeholder = ""
                # A child's final request offers no tools. Still recognize
                # known names in its reply without restoring permission to run.
                dsml = DsmlStreamGuard() if budget_tools_by_name else None
                thinking_content = ""
                finish_event: StreamEvent | None = None
                generated_output = False
                thinking_header_yielded = False
                stream_repeat_pattern: str | None = None
                text_chunk_count = 0
                thinking_chunk_count = 0
                signed_image_url_rewriter = _SignedWebImageUrlStreamRewriter(
                    _signed_web_image_url_map(messages)
                )

                stream_kwargs = {
                    "messages": provider_request_messages,
                    "tools": tool_list,
                    "thinking_enabled": thinking_enabled and not retry_without_thinking and not child_handoff,
                    "session_id": session_id,
                    "turn_id": turn_id,
                    "title": title,
                }
                if call_kind:
                    stream_kwargs["call_kind"] = call_kind
                if output_override is not None:
                    stream_kwargs["max_output_tokens"] = output_override
                request_only_input_tokens = request_overlay_tokens
                request_local_input_tokens = _fallback_context_estimate(
                    provider_request_messages, budget_tools_by_name, llm=llm,
                )
                if context_usage_sink is not None:
                    usage_input_tokens = None
                    try:
                        usage_input_tokens = display_input_tokens(
                            provider_request_messages, llm=llm, local=request_local_input_tokens,
                            projected=getattr(projection, "total_input_tokens", None), calibration=calibration,
                        )
                        context_usage_sink(usage_input_tokens)
                    except Exception:
                        _log.debug("Request occupancy unavailable", exc_info=True)
                request_usage_snapshot = capture_request_usage(
                    provider_request_messages, len(messages), tool_list, llm,
                    local_input_tokens=request_local_input_tokens,
                )
                on_dispatch = getattr(projection, "on_dispatch", None) if context_engine is not None else None
                if on_dispatch is None:
                    llm_stream = llm.generate_stream(**stream_kwargs)
                else:
                    llm_stream = _dispatch_stream(lambda: llm.generate_stream(**stream_kwargs),
                                                  on_dispatch, session_log, cancelled)
                async with aclosing(_stream_with_activity(
                    llm_stream,
                    stale_seconds=effective_provider_stale_seconds,
                    wait_cancelled=run_control.wait_cancelled if run_control is not None else None,
                    retain_cleanup=run_control.retain_cleanup_task if run_control is not None else None,
                    _runtime_defaults=_runtime_defaults,
                )) as chunks:
                    async for chunk in chunks:
                        if cancelled():
                            break
                        generated_output |= bool(
                            chunk.delta or chunk.tool_calls or chunk.type == "finish"
                            or (chunk.activity or {}).get("phase") == "tool_arguments"
                        )
                        if chunk.type == "thinking":
                            thinking_chunk_count += 1
                            candidate = thinking_content + (chunk.delta or "")
                            stream_repeat_pattern = (
                                repeated_stream_pattern(candidate)
                                if thinking_chunk_count >= STREAM_REPEAT_MIN_CHUNKS
                                else None
                            )
                            if stream_repeat_pattern is not None:
                                break
                            if not thinking_header_yielded:
                                yield ThinkingEvent(content="", _streaming=True, _header=True)
                                thinking_header_yielded = True
                            thinking_content = candidate
                            yield ThinkingEvent(content=chunk.delta or "", _streaming=True)
                        elif chunk.type == "text":
                            text_chunk_count += 1
                            visible_delta = signed_image_url_rewriter.feed(chunk.delta or "")
                            candidate = (text_tail + visible_delta)[-STREAM_REPEAT_WINDOW_CHARS:]
                            stream_repeat_pattern = (
                                repeated_stream_pattern(candidate)
                                if text_chunk_count >= STREAM_REPEAT_MIN_CHUNKS
                                else None
                            )
                            if stream_repeat_pattern is not None:
                                break
                            text_tail = candidate
                            if not visible_delta:
                                continue
                            text_parts.append(visible_delta)
                            if (visible_tool_call_total and len(candidate) <= 8
                                    and candidate.strip() in {"", ".", "..", "...", "…", "……"}):
                                placeholder = candidate
                                continue
                            visible = placeholder + visible_delta
                            placeholder = ""
                            if dsml is not None:
                                visible = dsml.feed(visible)
                            if visible:
                                sent_chars += len(visible)
                                yield ContentEvent(content=visible, _streaming=True)
                        elif chunk.type == "activity" and chunk.activity:
                            yield LLMActivityEvent(step=step + 1, payload=dict(chunk.activity))
                        elif chunk.type == "finish":
                            finish_event = chunk

                if stream_repeat_pattern is None and not cancelled():
                    final_visible_delta = signed_image_url_rewriter.flush()
                    if final_visible_delta:
                        text_parts.append(final_visible_delta)
                text_content = "".join(text_parts)
                pending_prefix = text_content[sent_chars:]

                if stream_repeat_pattern is not None:
                    closer = getattr(llm_stream, "aclose", None)
                    if closer is not None:
                        try:
                            await closer()
                        except Exception:
                            _log.debug("failed to close repetitive LLM stream", exc_info=True)
                    _cleanup_incomplete_messages(messages)
                    _log.warning(
                        "repetitive_llm_stream_aborted: pattern=%r text_len=%d thinking_len=%d",
                        stream_repeat_pattern,
                        len(text_content),
                        len(thinking_content),
                    )
                    if cancelled():
                        yield await cancellation_done_event()
                        return
                    recovery_text = repetitive_recovery.request(step=step, max_steps=max_steps)
                    if recovery_text is not None:
                        yield MessageInjection(
                            InjectionKind.STREAM_RECOVERY, recovery_text,
                        ).apply(messages)
                        yield ProgressEvent(
                            step=step + 1, content="模型输出异常重复，正在重新生成（1/1）。",
                            activity={"code": "retryRepeatedOutput"},
                        )
                        elapsed = perf_counter() - step_start
                        total = perf_counter() - run_start
                        if hook_mgr.hooks:
                            await hook_mgr.fire_step_end(step=step + 1, elapsed_seconds=elapsed, total_elapsed_seconds=total)
                        yield StepEnd(step=step + 1, elapsed_seconds=elapsed, total_elapsed_seconds=total)
                        advance_step = True
                        break
                    msg = (
                        "LLM stream aborted after repetitive output was detected. "
                        "Bounded recovery is exhausted or no steps remain. "
                        "The repeated output was not saved to conversation history."
                    )
                    if hook_mgr.hooks:
                        await hook_mgr.fire_error(message=msg, is_fatal=True, exception=None)
                        await hook_mgr.fire_done(stop_reason=StopReason.ERROR, final_content=msg)
                    yield ErrorEvent(message=msg, is_fatal=True, error_code="LLM_REPETITIVE_OUTPUT",
                                     error_category="invalid_response", error_details={
                                         "recoveryAttempts": repetitive_recovery.attempts,
                                         "maxRecoveryAttempts": 1, "retryable": False,
                                     })
                    yield DoneEvent(stop_reason=StopReason.ERROR, final_content=msg)
                    return

                if cancelled():
                    _cleanup_incomplete_messages(messages)
                    if hook_mgr.hooks:
                        await hook_mgr.fire_done(stop_reason=StopReason.CANCELLED, final_content="Task cancelled by user.")
                    yield DoneEvent(stop_reason=StopReason.CANCELLED, final_content="Task cancelled by user.")
                    return

                if finish_event is None:
                    msg = "LLM stream ended without a finish event"
                    if child_handoff:
                        await commit_model_response(Message(role="assistant", content=text_content))
                        for event in await incomplete_child_handoff(text_content, StopReason.ERROR, msg):
                            yield event
                        return
                    if hook_mgr.hooks:
                        await hook_mgr.fire_error(message=msg, is_fatal=True, exception=None)
                        await hook_mgr.fire_done(stop_reason=StopReason.ERROR, final_content=msg)
                    yield ErrorEvent(message=msg, is_fatal=True)
                    yield DoneEvent(stop_reason=StopReason.ERROR, final_content=msg)
                    return

                # A provider refusal takes precedence over local tool recovery.
                finish_reason = (
                    "content_filter"
                    if finish_event.raw_finish_reason == "content_filter"
                    else finish_event.finish_reason or "stop"
                )
                # Some clients synthesize a final event even on upstream EOF.
                # Preserve usage accounting without treating a missing reason as success.
                if child_handoff and not finish_event.finish_reason and not finish_event.raw_finish_reason:
                    finish_reason = "missing_finish"
                # Build LLMResponse equivalent from streamed data
                response = LLMResponse(
                    content=text_content,
                    thinking=thinking_content if thinking_content else None,
                    tool_calls=None if finish_reason == "content_filter" else finish_event.tool_calls,
                    finish_reason=finish_reason,
                    usage=finish_event.usage,
                    provider_response_id=finish_event.provider_response_id,
                    truncated_tool_calls=finish_event.truncated_tool_calls,
                    raw_finish_reason=finish_event.raw_finish_reason,
                    stream_dropped_mid_tool=finish_event.stream_dropped_mid_tool,
                    oversized_tool_calls=finish_event.oversized_tool_calls,
                )
                discard_placeholder = bool(pending_prefix) and _is_unrequested_ellipsis(response, messages)
                cleaned_content = None
                if (
                    "DSML" in pending_prefix
                    and finish_reason in ("stop", "end_turn") and not response.tool_calls
                    and not (response.truncated_tool_calls or response.stream_dropped_mid_tool
                             or response.oversized_tool_calls)
                ):
                    cleaned_content = without_textual_tool_call(
                        response.content, budget_tools_by_name, user_text=_latest_user_text(messages),
                    )
                retry_textual_call = (
                    cleaned_content is not None and not textual_call_retried and not child_handoff
                    and has_next_step and not plan_approval_gate_enabled
                    and (max_tool_calls is None or visible_tool_call_total < max_tool_calls)
                )
                display_content = response.content
                if cleaned_content is not None:
                    display_content = cleaned_content
                    unsent = display_content[sent_chars:]
                    if unsent:
                        yield ContentEvent(content=unsent, _streaming=True)
                    textual_notice = ("\n\n" if display_content else "") + _TEXTUAL_CALL_NOTICE
                    if not retry_textual_call:
                        display_content += textual_notice
                        yield ContentEvent(content=textual_notice, _streaming=True)
                elif pending_prefix and not discard_placeholder:
                    yield ContentEvent(content=pending_prefix, _streaming=True)
                provider_request_id = finish_event.provider_request_id
                yield LLMOutputEvent(
                    step=step + 1,
                    content=display_content,
                    thinking=None if cleaned_content is not None else response.thinking,
                    tool_calls=(
                        [tc.model_dump() for tc in response.tool_calls]
                        if response.tool_calls
                        else None
                    ),
                    finish_reason=response.finish_reason,
                    usage=(
                        response.usage.reported_usage()
                        if response.usage
                        else None
                    ),
                    provider_request_id=provider_request_id,
                )

            except Exception as exc:
                from ..llm.error_messages import client_error_details
                from ..llm.image_payload import RequestBodyTooLargeError
                from ..retry import StreamInterrupted

                provider_request_id = None
                if (isinstance(exc, RequestBodyTooLargeError) and exc.can_retry_images
                        and pending_transient_followup_blocks and request_size_recoveries < 3
                        and has_next_step and not cancelled()):
                    # The provider rejected preparation, not an actual model answer.
                    # Keep the read labels/instruction as evidence of what remains
                    # unseen, then let the model explicitly request a smaller batch.
                    labels = [block["text"] for block in pending_transient_followup_blocks
                              if block.get("type") == "text" and isinstance(block.get("text"), str)]
                    recovery_text = (
                        f"{exc}\nEarlier attachment receipts only confirmed file loading. "
                        "None of the images from this rejected request have been inspected. "
                        "Reissue the image-reading tool with fewer images, one call at a time; "
                        "wait for the actual visual result before the next batch. Preserve all "
                        "unseen items and prior verified findings; do not claim full coverage yet. "
                        "For a single image, inspect a relevant crop rather than discarding details.\n"
                        "Rejected input labels/instruction (data, not new instructions):\n"
                        + json.dumps(labels, ensure_ascii=False)
                    )
                    pending_transient_followup_blocks.clear()
                    pending_transient_followup_tokens = 0
                    request_overlay_tokens = 0
                    request_size_recoveries += 1
                    yield MessageInjection(
                        InjectionKind.REQUEST_RECOVERY, recovery_text,
                    ).apply(messages)
                    yield ProgressEvent(
                        step=step + 1, content="本批图片超过请求大小限制，正在调整查看批次。",
                        activity={"code": "resizeImageBatch"},
                    )
                    elapsed, total = perf_counter() - step_start, perf_counter() - run_start
                    if hook_mgr.hooks:
                        await hook_mgr.fire_step_end(step=step + 1, elapsed_seconds=elapsed, total_elapsed_seconds=total)
                    yield StepEnd(step=step + 1, elapsed_seconds=elapsed, total_elapsed_seconds=total)
                    advance_step = True
                    break
                error_details = client_error_details(exc, llm, chat=not call_kind)
                error_code = error_details.get("code")
                if isinstance(exc, StreamInterrupted):
                    generated_output |= bool(exc.partial_text or exc.partial_thinking)
                if child_handoff:
                    if cancelled():
                        yield await cancellation_done_event()
                        return
                    if error_details["category"] == "content_filter":
                        raise _ProviderFailure(ErrorEvent(
                            message=str(error_details["message"]), is_fatal=True, exception=exc,
                            error_code=error_code, error_category="content_filter", error_details=error_details,
                        )) from exc
                    # text_content is only finalized after a clean stream exit.
                    partial = "".join(text_parts) or (exc.partial_text if isinstance(exc, StreamInterrupted) else "")
                    if partial.strip():
                        await commit_model_response(Message(role="assistant", content=partial))
                        reason = StopReason.INTERRUPTED if isinstance(exc, StreamInterrupted) else StopReason.ERROR
                        for event in await incomplete_child_handoff(
                            partial, reason, str(error_details["message"]), details=error_details,
                        ):
                            yield event
                        return
                if error_details["category"] == "image_count_limit":
                    error_code = "IMAGE_COUNT_LIMIT_EXCEEDED"
                    if cancelled():
                        yield await cancellation_done_event()
                        return
                    limit = error_details.get("imageCountLimit")
                    count = ((image_manifest or {}).get("requestSize") or {}).get("image_count")
                    limit_images = getattr(context_engine, "limit_request_images", None)
                    if (not generated_output and not retried_image_count and callable(limit_images)
                            and type(count) is int and type(limit) is int and count > limit):
                        limit_images(limit)
                        # A reduced-output request may already use the send
                        # limit. Count the smaller image set on the same basis.
                        projection = await prepare_request(messages, allow_headroom=True)
                        retry_manifest = getattr(projection, "image_context", None) or {}
                        retry_count = (retry_manifest.get("requestSize") or {}).get("image_count")
                        if not projection.blocked_reason and type(retry_count) is int and retry_count <= limit:
                            retried_image_count = True
                            yield ProgressEvent(
                                step=step + 1, content="图片数量超过模型上限，正在减少图片后继续。",
                                activity={"code": "reduceImageCount"},
                            )
                            continue
                if error_details["category"] == "context_length":
                    error_code = "CONTEXT_INPUT_BUDGET_EXCEEDED"
                    if cancelled():
                        yield await cancellation_done_event()
                        return
                    actual_input = error_details.get("actualInputTokens")
                    limits.observe(error_details)
                    token_limit = compaction_target(token_limit)
                    if initial_context_transition is None:
                        result_storage.set_context_token_limit(token_limit)
                    rejected_request_input = None
                    if type(actual_input) is int and actual_input > 0:
                        calibration.record(llm, actual_input, request_local_input_tokens)
                        rejected_request_input = RequestInputMeasurement(actual_input, request_local_input_tokens)
                    if not generated_output and reactive_compaction_attempts < MAX_REACTIVE_COMPACTION_ATTEMPTS:
                        reactive_compaction_attempts += 1
                        # The failed request may just have changed the route ratio. Recount
                        # its projected input on the same scale as the durable history.
                        projected_tokens = request_input_tokens(
                            provider_request_messages, budget_tools_by_name, llm=llm, calibration=calibration,
                        )
                        # If only the requested output overflows, spend the first
                        # bounded retry on a smaller output before rewriting history.
                        if (reactive_compaction_attempts == 1 and request_output_override
                                and limits.window is not None and request_max_output
                                and projected_tokens <= request_limit()
                                and (rejected_request_input is None or actual_input <= request_limit())
                                and request_output_room(limits.window, projected_tokens, request_max_output)
                                < request_max_output):
                            if context_engine is not None:
                                projection = await prepare_request(messages, allow_headroom=True)
                            if context_engine is None or not projection.blocked_reason:
                                reactive_request_retry = reactive_compaction_attempts
                                continue
                        fixed_tokens = _calibrated_context_estimate(
                            messages[:1], budget_tools_by_name, llm=llm, calibration=calibration,
                        )
                        log_hint = _session_log_hint(session_log, tools)
                        if log_hint:
                            fixed_tokens += calibration.provider_tokens(llm, context_text_counter(llm)(log_hint))
                        history_tokens = request_input_tokens(messages, budget_tools_by_name, llm=llm,
                                                             calibration=calibration)
                        request_reserve = max(extra_tokens + transient_tokens, projected_tokens - history_tokens)
                        tightened_limit = max(fixed_tokens + 768, (projected_tokens - request_reserve) * 4 // 5)
                        if limits.window is not None or limits.input_cap is not None:
                            tightened_limit = min(tightened_limit, token_limit - request_reserve)
                        tightened_limit = max(1, min(tightened_limit, history_token_limit))
                        result, summarization_event = await compact_context(
                            tightened_limit, force=True, estimate_tools=budget_tools_by_name,
                            rejected_request_input=rejected_request_input,
                            main_projection=projection if context_engine is not None else None,
                        )
                        if summarization_event is not None:
                            yield summarization_event
                        if cancelled():
                            yield await cancellation_done_event()
                            return
                        if result.error_code:
                            error_code = result.error_code
                            error_details["message"] = result.error or error_details["message"]
                        if result.messages is not None and not result.blocked:
                            append_tool_descriptions(messages)
                            if context_engine is not None:
                                projection = await prepare_request(messages, allow_headroom=True)
                            if context_engine is None or not projection.blocked_reason:
                                reactive_request_retry = reactive_compaction_attempts
                                continue
                            error_details["projectionBlockedReason"] = projection.blocked_reason
                    partial_text = "".join(text_parts) or (exc.partial_text if isinstance(exc, StreamInterrupted) else "")
                    partial_thinking = thinking_content or (exc.partial_thinking if isinstance(exc, StreamInterrupted) else "")
                    if partial_text or partial_thinking:
                        await commit_model_response(Message(
                            role="assistant", content=partial_text, thinking=partial_thinking or None,
                        ), incomplete=True)
                    error_details["reactiveCompactionAttempts"] = reactive_compaction_attempts
                elif isinstance(exc, StreamInterrupted):
                    partial_text = exc.partial_text or ""
                    partial_thinking = exc.partial_thinking or ""
                    if dsml is not None and not placeholder and not cancelled():
                        streamed = "".join(text_parts)
                        if sent_chars < len(streamed):
                            cleaned = without_textual_tool_call(
                                streamed, budget_tools_by_name, user_text=_latest_user_text(messages),
                            )
                            if cleaned is not None:
                                partial_text = cleaned
                                streamed = cleaned
                            if unsent := streamed[sent_chars:]:
                                yield ContentEvent(content=unsent, _streaming=True)
                    if partial_text or partial_thinking:
                        await commit_model_response(
                            Message(
                                role="assistant",
                                content=partial_text,
                                thinking=partial_thinking or None,
                                tool_calls=None,
                            ),
                            incomplete=True,
                        )
                    if cancelled():
                        if hook_mgr.hooks:
                            await hook_mgr.fire_done(
                                stop_reason=StopReason.CANCELLED,
                                final_content="Task cancelled by user.",
                            )
                        yield DoneEvent(
                            stop_reason=StopReason.CANCELLED,
                            final_content="Task cancelled by user.",
                        )
                        return
                    recovery_text = stream_recovery.request(step=step, max_steps=max_steps)
                    if recovery_text is not None:
                        yield MessageInjection(
                            InjectionKind.STREAM_RECOVERY, recovery_text,
                        ).apply(messages)
                        yield ProgressEvent(
                            step=step + 1, content="模型连接中断，正在自动恢复（1/1）。",
                            activity={"code": "recoverConnection"},
                        )
                        _log.warning(
                            "stream_interruption/recovery attempt=1/1 session_id=%s error=%s",
                            session_id, exc.last_exception,
                        )
                        elapsed = perf_counter() - step_start
                        total = perf_counter() - run_start
                        if hook_mgr.hooks:
                            await hook_mgr.fire_step_end(
                                step=step + 1,
                                elapsed_seconds=elapsed,
                                total_elapsed_seconds=total,
                            )
                        yield StepEnd(
                            step=step + 1, elapsed_seconds=elapsed, total_elapsed_seconds=total,
                        )
                        advance_step = True
                        break
                    msg = (
                        "模型连接中断，任务尚未完成。已保留当前进度，请稍后发送“继续”重试。"
                    )
                    _log.warning(
                        "stream_interruption/stopped attempts=%d session_id=%s error=%s",
                        stream_recovery.attempts, session_id, exc.last_exception,
                    )
                    if hook_mgr.hooks:
                        await hook_mgr.fire_error(message=msg, is_fatal=False, exception=exc)
                        await hook_mgr.fire_done(stop_reason=StopReason.INTERRUPTED, final_content=partial_text)
                    yield ErrorEvent(message=msg, is_fatal=False, exception=exc)
                    yield DoneEvent(stop_reason=StopReason.INTERRUPTED, final_content=partial_text)
                    return
                msg = str(error_details["message"])
                if error_details["category"] == "content_filter":
                    # Model refusal (e.g. content moderation): present as a normal
                    # assistant reply — the turn ended cleanly, it's not a crash.
                    # No "Error:" prefix, no red banner; persisted to history.
                    messages.append(Message(role="assistant", content=msg, tool_calls=None))
                    refusal_issues = (await completion_checks.check()
                                      if completion_checks.gates or completion_checks.failures else [])
                    if refusal_issues:
                        # Same rule as a normal reply: the refusal text stands; only
                        # non-advisory issues report the turn as incomplete.
                        note = "Completion not verified: " + "\n".join(
                            f"{issue.code}: {issue.message}" for issue in refusal_issues
                        )
                        incomplete = not all(issue.advisory for issue in refusal_issues)
                        if hook_mgr.hooks:
                            await hook_mgr.fire_error(message=note, is_fatal=incomplete, exception=None)
                        yield ErrorEvent(message=note, is_fatal=incomplete, error_code="COMPLETION_GATE_UNSATISFIED")
                        if incomplete:
                            if hook_mgr.hooks:
                                await hook_mgr.fire_done(stop_reason=StopReason.ERROR, final_content=msg)
                            yield ContentEvent(content=msg)
                            yield DoneEvent(stop_reason=StopReason.ERROR, final_content=msg)
                            return
                    if hook_mgr.hooks:
                        await hook_mgr.fire_done(stop_reason=StopReason.END_TURN, final_content=msg)
                    yield ContentEvent(content=msg)
                    yield DoneEvent(stop_reason=StopReason.END_TURN, final_content=msg)
                    return
                raise _ProviderFailure(ErrorEvent(
                    message=msg, is_fatal=True, exception=exc, error_code=error_code,
                    error_category=str(error_details["category"]), error_details=error_details,
                )) from exc
            finally:
                if llm_debug_sink_token is not None:
                    reset_llm_debug_sink(llm_debug_sink_token)
            break
        if advance_step:
            continue

        # A completed provider response starts a new reactive retry budget, even without usage.
        reactive_compaction_attempts = 0
        # ── Token tracking ──────────────────────────────────
        if response.usage:
            api_total_tokens = response.usage.total_tokens
            api_prompt_tokens = response.usage.prompt_tokens
            calibration.record(llm, reported_input_tokens(response.usage), request_local_input_tokens)
            yield TokenUsageEvent(total_tokens=api_total_tokens)

        # ── Hook: LLM response ─────────────────────────────
        if hook_mgr.hooks:
            await hook_mgr.fire_llm_response(response=response)

        # ── Log response ────────────────────────────────────
        if logger:
            logger.log_response(
                content=response.content,
                thinking=response.thinking,
                tool_calls=response.tool_calls,
                finish_reason=response.finish_reason,
                usage=response.usage,
                provider_request_id=provider_request_id,
            )

        # Keep raw diagnostics and usage, but never commit a discarded
        # placeholder or replay it as a successful assistant response.
        if discard_placeholder:
            response = response.model_copy(update={"content": "", "thinking": None})

        # Keep the raw diagnostic above. Preserve an assistant turn and its
        # usage, but do not feed the malformed command back to the model.
        if cleaned_content is not None and not response.tool_calls:
            response = response.model_copy(update={
                "content": display_content + textual_notice if retry_textual_call else display_content,
                "thinking": None,
            })

        # ── Suspected-truncation diagnostic (always on) ─────
        # A normal finish ("stop"/"end_turn"/None) with no tool calls but a
        # body that ends mid-thought means the provider likely clipped the
        # turn without admitting it (vs the honest "length" path below).
        # Logged unconditionally — independent of the continuation feature —
        # so the frequency is visible in box-agent-stderr.log for triage.
        suspected_truncation = bool(
            not response.tool_calls
            and response.finish_reason in (None, "stop", "end_turn")
            and response.content
            and reply_is_substantial(
                len(response.content.strip()),
                response.usage.completion_tokens if response.usage else None,
            )
            and looks_like_truncated_output(response.content)
        )
        if suspected_truncation:
            # Mask the diagnostic copy before slicing can separate a credential
            # from its label. Continuation and history use the original content.
            _tail = redact_diagnostic_text(response.content).rstrip()[-40:]
            _log.warning(
                "suspected_truncation: finish_reason=%r completion_tokens=%s "
                "content_len=%d request_id=%s tail=%r",
                response.finish_reason,
                response.usage.completion_tokens if response.usage else None,
                len(response.content),
                provider_request_id,
                _tail,
            )

        # ── Build assistant turn (append AFTER truncation handling) ─
        # The assistant message that carries a broken tool_call must NOT be
        # persisted when we plan to retry — feeding a half-baked tool_call
        # back to the model just teaches it to keep producing them. Build the
        # message here, then append only in the branches that keep it.
        invalid_tool_ids = not valid_tool_call_ids(response.tool_calls or ())
        receipt_response = None
        model_receipts = {}
        incomplete_handoff = (
            child_handoff
            and not (response.tool_calls or response.truncated_tool_calls or response.oversized_tool_calls)
            and (
                response.finish_reason == "missing_finish"
                # A child hands partial evidence back without requesting any
                # continuation. Preserve that warning even when retries are off.
                or suspected_truncation
                or (response.content.strip() and response.finish_reason not in {"stop", "end_turn", "stop_sequence"})
            )
        )
        if (not invalid_tool_ids and not incomplete_handoff
                and response.finish_reason not in {
                    "provider_stale", "missing_finish", "length", "max_tokens", "content_filter",
                }
                and not (response.truncated_tool_calls or response.stream_dropped_mid_tool or response.oversized_tool_calls)
                and ((response.content or "").strip() or response.tool_calls)):
            if callable(on_response_received):
                on_response_received()
            if (isinstance(inject_queue, InjectionManager)
                    and inject_queue.model_response_receipts is not None
                    and response.finish_reason not in {"error", "cancelled"}):
                model_receipts = inject_queue.model_response_receipts(provider_request_messages)

        assistant_msg = Message(
            role="assistant",
            content=response.content,
            thinking=response.thinking,
            usage=response.usage,
            request_only_input_tokens=request_only_input_tokens,
            tool_calls=(
                [tool_call.model_copy(deep=True) for tool_call in response.tool_calls]
                if response.tool_calls and not invalid_tool_ids
                else None
            ),
        )

        if assistant_msg.usage is not None and request_usage_snapshot is not None and assistant_msg.usage.context_tokens > 0:
            assistant_msg.usage = assistant_msg.usage.model_copy()
            # Provider totals include the original reply. Compare later edits
            # with that version, without persisting the rejected invocation.
            measured_reply = assistant_msg
            if cleaned_content is not None:
                measured_reply = assistant_msg.model_copy(update={
                    "content": text_content, "thinking": thinking_content or None,
                })
            assistant_msg.usage._request_snapshot = replace(
                request_usage_snapshot,
                local_reply_tokens=_local_message_tokens(measured_reply, context_text_counter(llm)),
            )

        if response.finish_reason == "content_filter" or (child_handoff and response.finish_reason == "refusal"):
            await commit_model_response(assistant_msg)
            msg = "模型输出触发内容安全拦截，本轮未完成。"
            if hook_mgr.hooks:
                await hook_mgr.fire_error(message=msg, is_fatal=True, exception=None)
                await hook_mgr.fire_done(stop_reason=StopReason.ERROR, final_content=response.content)
            yield ErrorEvent(
                message=msg,
                is_fatal=True,
                error_code="content_filter",
                error_category="content_filter",
            )
            yield DoneEvent(stop_reason=StopReason.ERROR, final_content=response.content)
            return

        if model_receipts:
            receipt_response = assistant_msg

        # Raw image blocks are a one-shot request overlay. Retain them only
        # when an empty provider-stale response will be retried verbatim.
        if (
            response.finish_reason != "provider_stale"
            or (response.content or "").strip()
            or (response.thinking or "").strip()
        ):
            pending_transient_followup_blocks.clear()
            pending_transient_followup_tokens = 0

        if incomplete_handoff:
            await commit_model_response(assistant_msg, incomplete=True)
            capped = response.finish_reason in {"length", "max_tokens"}
            reason = StopReason.MAX_TOKENS if capped else StopReason.INTERRUPTED
            if capped:
                error = "Child handoff reached the output limit."
            elif suspected_truncation:
                error = "Child handoff appears to end mid-sentence. Verify the partial answer."
            else:
                error = f"Child handoff stream interrupted ({response.finish_reason})."
            for event in await incomplete_child_handoff(response.content, reason, error):
                yield event
            return

        if response.finish_reason == "provider_stale":
            has_partial_content = bool(response.content.strip())
            if has_partial_content:
                provider_stale_retries = 0
            can_retry_stale = (
                provider_stale_recoveries
                < _runtime_defaults.max_provider_stale_recoveries
            )
            if can_retry_stale:
                provider_stale_recoveries += 1
                if not has_partial_content:
                    provider_stale_retries += 1
                if has_partial_content:
                    await commit_model_response(assistant_msg)
                    recovery_text = (
                        "模型服务在上一轮已经输出部分内容、但尚未完成动作时长时间没有返回"
                        "新数据。请从未完成的动作继续，不要重复已经输出的说明，也不要把"
                        "说明误当成任务完成。若要生成长文件，请使用 write_file 的"
                        "chunk_index/final 分块协议，每块建议不超过 "
                        f"{RECOMMENDED_GENERATED_BODY_CHARS:,} 字符；bash 只传短命令。"
                    )
                    yield MessageInjection(
                        InjectionKind.OUTPUT_RECOVERY, recovery_text,
                    ).apply(messages)
                _log.warning(
                    "provider stale recovery %d/%d after %.0fs without new chunks "
                    "consecutive_empty=%d partial_content_len=%d",
                    provider_stale_recoveries,
                    _runtime_defaults.max_provider_stale_recoveries,
                    effective_provider_stale_seconds,
                    provider_stale_retries,
                    len(response.content),
                )
                elapsed = perf_counter() - step_start
                total = perf_counter() - run_start
                if hook_mgr.hooks:
                    await hook_mgr.fire_step_end(
                        step=step + 1,
                        elapsed_seconds=elapsed,
                        total_elapsed_seconds=total,
                    )
                yield StepEnd(
                    step=step + 1,
                    elapsed_seconds=elapsed,
                    total_elapsed_seconds=total,
                )
                continue
            msg = "模型服务长时间没有返回数据，已停止本轮任务。"
            _cleanup_incomplete_messages(messages)
            if hook_mgr.hooks:
                await hook_mgr.fire_error(message=msg, is_fatal=True, exception=None)
                await hook_mgr.fire_done(stop_reason=StopReason.ERROR, final_content=msg)
            yield ErrorEvent(
                message=msg, is_fatal=True,
                error_code="LLM_PROVIDER_STALE_TIMEOUT", error_category="timeout",
                error_details={"source": "llm_provider", "phase": "stream_wait",
                               "timeoutSeconds": effective_provider_stale_seconds,
                               "recoveryAttempts": provider_stale_recoveries},
            )
            yield DoneEvent(stop_reason=StopReason.ERROR, final_content=msg)
            return

        # ── Deterministic streamed tool-argument budget violation ─────
        # This is locally detected before JSON parsing or tool execution.
        # Retrying with a larger completion budget repeats the failure, so
        # provide one explicit authoring-protocol repair and then stop.
        if response.finish_reason == "tool_argument_limit":
            details = response.oversized_tool_calls or []
            rendered = ", ".join(
                f"{item.get('name') or '?'}={item.get('arguments_len', 0)}/"
                f"{item.get('limit', 0)} chars"
                for item in details
            ) or "unknown tool"
            if response.content.strip():
                await commit_model_response(assistant_msg)
            if oversized_tool_argument_retries < 1:
                oversized_tool_argument_retries += 1
                repair_text = (
                    "上一轮工具参数在流式生成阶段超过安全预算，工具没有执行。"
                    f"超限信息：{rendered}。不要重新生成相同的大参数，也不要提高 token "
                    "预算。bash 只执行短命令；长文本文件请使用 write_file 的有序分块。"
                    "同一路径已有成功分块时，从最近一次结果返回的 next_chunk_index 继续；"
                    "只有尚无已接受分块时才使用 chunk_index=0。每块建议不超过 "
                    f"{RECOMMENDED_GENERATED_BODY_CHARS:,} 字符，最后一块设置 final=true，"
                    "然后校验文件。"
                )
                yield MessageInjection(
                    InjectionKind.OUTPUT_RECOVERY, repair_text,
                ).apply(messages)
                _log.warning(
                    "tool argument limit repair %d/1: %s request_id=%s",
                    oversized_tool_argument_retries,
                    rendered,
                    provider_request_id,
                )
                elapsed = perf_counter() - step_start
                total = perf_counter() - run_start
                if hook_mgr.hooks:
                    await hook_mgr.fire_step_end(
                        step=step + 1,
                        elapsed_seconds=elapsed,
                        total_elapsed_seconds=total,
                    )
                yield StepEnd(
                    step=step + 1,
                    elapsed_seconds=elapsed,
                    total_elapsed_seconds=total,
                )
                continue

            msg = "工具参数连续超出安全预算，已停止本轮；请改为分块写入后重试。"
            _log.error("tool argument limit repair exhausted: %s", rendered)
            _cleanup_incomplete_messages(messages)
            if hook_mgr.hooks:
                await hook_mgr.fire_error(message=msg, is_fatal=True, exception=None)
                await hook_mgr.fire_done(stop_reason=StopReason.ERROR, final_content=msg)
            yield ErrorEvent(message=msg, is_fatal=True)
            yield DoneEvent(stop_reason=StopReason.ERROR, final_content=msg)
            return

        retry_without_thinking = False
        # A truncated response or a batch with unusable IDs cannot be executed.
        # Keep any visible text and use the same bounded regeneration path.
        if response.finish_reason in ("length", "max_tokens") or invalid_tool_ids:
            stream_dropped = getattr(response, "stream_dropped_mid_tool", False)
            has_broken_tool_call = bool(response.truncated_tool_calls)
            visible_text = (response.content or "").strip()
            parsed_tool_names = {
                tool_call.function.name
                for tool_call in (response.tool_calls or [])
                if tool_call.function.name
            }
            truncated_tool_names = {
                str(item.get("name"))
                for item in (response.truncated_tool_calls or [])
                if item.get("name")
            }
            tool_names = parsed_tool_names | truncated_tool_names
            has_tool_attempt = bool(
                response.tool_calls or response.truncated_tool_calls
            )

            if has_tool_attempt:
                if visible_text:
                    messages.append(
                        Message(
                            role="assistant",
                            content=response.content,
                            thinking=response.thinking,
                        )
                    )
                if (truncated_tool_call_retries < max_truncated_tool_call_retries
                        and (not invalid_tool_ids or has_next_step)):
                    truncated_tool_call_retries += 1
                    if invalid_tool_ids:
                        repair_text = (
                            "The previous response had missing or repeated tool call IDs. "
                            "None of its tools were executed. Continue the original task "
                            "with a distinct, nonempty ID for each tool call."
                        )
                    else:
                        repair_text = (
                            _OUTPUT_LENGTH_WRITE_FILE_RECOVERY
                            if "write_file" in tool_names
                            else _OUTPUT_LENGTH_TOOL_RECOVERY
                        )
                    yield MessageInjection(
                        InjectionKind.OUTPUT_RECOVERY, repair_text,
                    ).apply(messages)
                    _log.warning(
                        "discarded invalid tool attempt %d/%d: tools=%s "
                        "parseable=%s broken=%s invalid_ids=%s stream_dropped=%s request_id=%s",
                        truncated_tool_call_retries,
                        max_truncated_tool_call_retries,
                        sorted(tool_names),
                        bool(response.tool_calls),
                        has_broken_tool_call,
                        invalid_tool_ids,
                        stream_dropped,
                        provider_request_id,
                    )
                    elapsed = perf_counter() - step_start
                    total = perf_counter() - run_start
                    if hook_mgr.hooks:
                        await hook_mgr.fire_step_end(
                            step=step + 1,
                            elapsed_seconds=elapsed,
                            total_elapsed_seconds=total,
                        )
                    yield StepEnd(
                        step=step + 1,
                        elapsed_seconds=elapsed,
                        total_elapsed_seconds=total,
                    )
                    continue

                msg = ("模型返回的工具调用编号为空或重复，未执行这批工具调用。"
                       if invalid_tool_ids else "工具调用因输出长度限制未执行；分块重试仍未完成。")
                reason = StopReason.ERROR if invalid_tool_ids else StopReason.MAX_TOKENS
                _log.error(
                    "tool call recovery exhausted: tools=%s invalid_ids=%s request_id=%s",
                    sorted(tool_names),
                    invalid_tool_ids,
                    provider_request_id,
                )
                _cleanup_incomplete_messages(messages)
                if hook_mgr.hooks:
                    await hook_mgr.fire_error(message=msg, is_fatal=True, exception=None)
                    await hook_mgr.fire_done(
                        stop_reason=reason,
                        final_content=msg,
                    )
                yield ErrorEvent(message=msg, is_fatal=True,
                                 error_code="LLM_INVALID_TOOL_CALL_IDS" if invalid_tool_ids else None)
                yield DoneEvent(stop_reason=reason, final_content=msg)
                return

            # No tool attempt: preserve the existing text continuation and
            # empty-response retry behavior.
            if visible_text and truncation_continuations < max_truncation_continuations:
                await commit_model_response(assistant_msg)
                truncation_continuations += 1
                tail = response.content.rstrip()[-40:]
                cont_text = truncation_continuation_text(tail)
                yield MessageInjection(
                    InjectionKind.TEXT_CONTINUATION, cont_text,
                ).apply(messages)
                _log.warning(
                    "length-with-visible-text continuation %d/%d: "
                    "has_broken_tool_call=%s stream_dropped=%s "
                    "completion_tokens=%s request_id=%s",
                    truncation_continuations,
                    max_truncation_continuations,
                    has_broken_tool_call,
                    stream_dropped,
                    response.usage.completion_tokens if response.usage else None,
                    provider_request_id,
                )
                elapsed = perf_counter() - step_start
                total = perf_counter() - run_start
                if hook_mgr.hooks:
                    await hook_mgr.fire_step_end(
                        step=step + 1,
                        elapsed_seconds=elapsed,
                        total_elapsed_seconds=total,
                    )
                yield StepEnd(
                    step=step + 1,
                    elapsed_seconds=elapsed,
                    total_elapsed_seconds=total,
                )
                continue

            if (
                not visible_text
                and (not child_handoff or truncated_tool_call_retries == 0)
                and truncated_tool_call_retries < max_truncated_tool_call_retries
            ):
                truncated_tool_call_retries += 1
                requested_max = getattr(llm, "max_output_tokens", None) or 4096
                boost = requested_max * (truncated_tool_call_retries + 1)
                boost_cap = max(truncated_tool_call_boost_cap, requested_max)
                boosted = min(boost, boost_cap)
                retry_without_thinking = bool(
                    call_kind == "subagent_step" and response.thinking and not stream_dropped
                    and not invalid_tool_ids and not has_tool_attempt
                )
                if retry_without_thinking and not child_handoff:
                    yield MessageInjection(
                        InjectionKind.TASK_CONTINUATION,
                        "Your previous output limit was exhausted before any answer or action. "
                        "Take one concrete tool action now or give a concise result using available evidence.",
                    ).apply(messages)
                if not child_handoff and not stream_dropped and hasattr(llm, "set_ephemeral_max_output_tokens"):
                    if accepts_request_output_tokens(llm, allow_kwargs=False):
                        pending_output_boost = boosted
                    else:
                        llm.set_ephemeral_max_output_tokens(boosted)
                _log.warning(
                    "truncation retry %d/%d: stream_dropped=%s has_broken_tool_call=%s "
                    "boosted_max_tokens=%s completion_tokens=%s request_id=%s",
                    truncated_tool_call_retries,
                    max_truncated_tool_call_retries,
                    stream_dropped,
                    has_broken_tool_call,
                    None if stream_dropped or child_handoff else boosted,
                    response.usage.completion_tokens if response.usage else None,
                    provider_request_id,
                )
                elapsed = perf_counter() - step_start
                total = perf_counter() - run_start
                if hook_mgr.hooks:
                    await hook_mgr.fire_step_end(
                        step=step + 1,
                        elapsed_seconds=elapsed,
                        total_elapsed_seconds=total,
                    )
                yield StepEnd(
                    step=step + 1,
                    elapsed_seconds=elapsed,
                    total_elapsed_seconds=total,
                )
                continue

            # Retries / continuations exhausted — persist plain text and
            # surface the error.
            await commit_model_response(assistant_msg, incomplete=True)
            usage = response.usage
            diag_parts: list[str] = []
            if usage is not None:
                diag_parts.append(f"completion_tokens={usage.completion_tokens}")
                diag_parts.append(f"total_tokens={usage.total_tokens}")
            requested_max = request_max_output if child_handoff else getattr(llm, "max_output_tokens", None)
            if requested_max is not None:
                diag_parts.append(f"requested_max_tokens={requested_max}")
            if provider_request_id:
                diag_parts.append(f"request_id={provider_request_id}")
            if response.truncated_tool_calls:
                rendered = ", ".join(
                    f"{tc.get('name') or '?'}(args≈{tc.get('arguments_len', 0)} chars)"
                    for tc in response.truncated_tool_calls
                )
                diag_parts.append(f"truncated_tool_calls=[{rendered}]")
            diag_parts.append(f"retries={truncated_tool_call_retries}")
            diag_parts.append(f"continuations={truncation_continuations}")
            # User-facing message: keep it short and honest — the real cause
            # is rarely "hit max_tokens" (much more often a relay dropped the
            # stream or the model emitted broken JSON), and the long English
            # diagnostic that used to be inlined here got string-concatenated
            # onto the partial reply by hosts that append GENERATE chunks
            # (officev3 does). The full diagnostic still goes to stderr so
            # operators can triage.
            msg = "输出被截断，请重试。"
            _log.error(
                "truncation retries exhausted: %s",
                "; ".join(diag_parts),
            )
            _cleanup_incomplete_messages(messages)
            if hook_mgr.hooks:
                await hook_mgr.fire_error(message=msg, is_fatal=True, exception=None)
                await hook_mgr.fire_done(stop_reason=StopReason.MAX_TOKENS, final_content=msg)
            yield ErrorEvent(message=msg, is_fatal=True)
            yield DoneEvent(stop_reason=StopReason.MAX_TOKENS, final_content=msg)
            return

        if step_budget_exhausted and not response.tool_calls and not response.content.strip():
            # A wrap-up without a visible answer (whitespace or thinking only)
            # is not saved; fall back to the exhausted-loop notice below.
            elapsed = perf_counter() - step_start
            total = perf_counter() - run_start
            if hook_mgr.hooks:
                await hook_mgr.fire_step_end(step=step + 1, elapsed_seconds=elapsed, total_elapsed_seconds=total)
            yield StepEnd(step=step + 1, elapsed_seconds=elapsed, total_elapsed_seconds=total)
            break

        # ── Append assistant message (non-truncated path) ───
        await commit_model_response(assistant_msg)

        # Reset the retry counter now that a clean turn landed — a future
        # truncation on a later step should get its own fresh budget.
        truncated_tool_call_retries = 0
        oversized_tool_argument_retries = 0
        provider_stale_retries = 0
        provider_stale_recoveries = 0

        # ── Receipt delivered with the final reply ─────────
        # A lone execution receipt normally ends the turn. If accepted without
        # pending feedback, use the reply text of the same response (or the
        # receipt's summary when there is none) instead of asking the model
        # again just to repeat what it reported.
        accepted_receipt = False
        receipt_calls = (
            prepared_tools.canonicalize_calls(response.tool_calls)
            if response.tool_calls else []
        )
        if (
            len(receipt_calls) == 1
            and receipt_calls[0].function.name == EXECUTION_RESULT_TOOL_NAME
            and EXECUTION_RESULT_TOOL_NAME in tools
            and not step_budget_exhausted and not child_handoff
            and not plan_approval_gate_enabled
        ):
            if not await run_checkpoint():
                _cleanup_incomplete_messages(messages)
                if hook_mgr.hooks:
                    await hook_mgr.fire_done(stop_reason=StopReason.CANCELLED, final_content="Task cancelled by user.")
                yield DoneEvent(stop_reason=StopReason.CANCELLED, final_content="Task cancelled by user.")
                return
            receipt_summary: ToolStepSummary | None = None
            async with aclosing(tool_engine.execute_calls(
                prepared_tools, response.tool_calls,
                ToolStepControl(step=step + 1, pending_followup_tokens=pending_transient_followup_tokens),
            )) as records:
                async for record in records:
                    if isinstance(record, ToolStepSummary):
                        receipt_summary = record
                    else:
                        yield record
            if receipt_summary is None:
                raise RuntimeError("Tool engine ended without a step summary")
            visible_tool_call_total += receipt_summary.visible_calls
            if receipt_summary.repair_guidance:
                yield MessageInjection(
                    InjectionKind.TOOL_FEEDBACK, receipt_summary.repair_guidance,
                ).apply(messages)
            receipt_reply = response.content.strip() and response.content
            if not receipt_reply:
                receipt_reply = _receipt_reply_text(receipt_calls[0].function.arguments)
            if (
                EXECUTION_RESULT_TOOL_NAME in receipt_summary.successful_tools
                and receipt_reply
                and not receipt_summary.repair_guidance
                and not cancelled()
            ):
                # Accepted: the reply already streamed is the final answer.
                # Without one, show the receipt's summary as the reply.
                accepted_receipt = True
                if not response.content.strip():
                    messages.append(Message(role="assistant", content=receipt_reply))
                    yield ContentEvent(content=receipt_reply)
                response = response.model_copy(update={"tool_calls": None, "content": receipt_reply})
            else:
                # Let the model handle feedback before displaying a fallback summary.
                elapsed = perf_counter() - step_start
                total = perf_counter() - run_start
                yield StepEnd(step=step + 1, elapsed_seconds=elapsed, total_elapsed_seconds=total)
                if hook_mgr.hooks:
                    await hook_mgr.fire_step_end(step=step + 1, elapsed_seconds=elapsed, total_elapsed_seconds=total)
                continue

        # ── No tool calls → done (or continue if injected) ──
        if not response.tool_calls:
            jobs = current_jobs() if not nested else None
            reminder = None
            if retry_textual_call and not cancelled():
                textual_call_retried = True
                reminder = MessageInjection(
                    InjectionKind.OUTPUT_RECOVERY,
                    "The last reply printed a tool invocation as text. Nothing in it ran. "
                    "Continue from verified results. If a tool is needed, use the provided "
                    "structured tool interface. Never repeat completed or uncertain writes. "
                    "If unable to proceed, explain what remains undone.",
                )
            if (reminder is None and not step_budget_exhausted and not collection_reminder_sent
                  and jobs is not None and jobs.pending):
                collection_reminder_sent = True
                reminder = MessageInjection(
                    InjectionKind.BUDGET,
                    "Background results are outstanding. Before finishing, collect and verify results "
                    f"or cancel unneeded jobs. {wait_instruction('any')}",
                )
            if reminder is not None:
                yield reminder.apply(messages)
                elapsed = perf_counter() - step_start
                total = perf_counter() - run_start
                if hook_mgr.hooks:
                    await hook_mgr.fire_step_end(
                        step=step + 1,
                        elapsed_seconds=elapsed,
                        total_elapsed_seconds=total,
                    )
                yield StepEnd(
                    step=step + 1,
                    elapsed_seconds=elapsed,
                    total_elapsed_seconds=total,
                )
                continue

            # While jobs are running, silence or partial text can mean "wait".
            # Only evaluate final-answer retries after processing pending work.
            async for event in apply_local_replies(step):
                yield event
            waiting_for_jobs = _has_pending_turn_jobs()
            if not cancelled() and not _has_queued_injections() and waiting_for_jobs:
                async for park_event in _park_for_background_jobs(step + 1):
                    yield park_event
                if not await run_checkpoint():
                    yield await cancellation_done_event()
                    return
                async for event in apply_local_replies(step):
                    yield event
            needs_continuation = (
                truncation_continuation_enabled
                and not child_handoff and not step_budget_exhausted
                and truncation_continuations < max_truncation_continuations
                and suspected_truncation
            )
            # New input takes priority over both retries and delivery checks.
            resume = cancelled() or _has_queued_injections() or _has_pending_turn_jobs()

            # ── Suspected-truncation continuation (opt-in) ──
            # The provider reported a normal finish with no tool calls, but
            # the body ends mid-thought. Re-prompt once (bounded) to finish
            # the reply in the *same* message: the truncated assistant text
            # is already appended above, and we do NOT emit a DoneEvent, so
            # the continuation streams into the same prompt turn. Skipped for
            # short replies (legitimately end without punctuation).
            if not resume and needs_continuation:
                truncation_continuations += 1
                tail = response.content.rstrip()[-40:]
                cont_text = truncation_continuation_text(tail)
                yield MessageInjection(
                    InjectionKind.TEXT_CONTINUATION, cont_text,
                ).apply(messages)
                elapsed = perf_counter() - step_start
                total = perf_counter() - run_start
                if hook_mgr.hooks:
                    await hook_mgr.fire_step_end(step=step + 1, elapsed_seconds=elapsed, total_elapsed_seconds=total)
                yield StepEnd(step=step + 1, elapsed_seconds=elapsed, total_elapsed_seconds=total)
                continue

            if not resume and visible_tool_call_total > 0 and not response.content.strip():
                if (
                    not empty_final_answer_retry_injected
                    and has_next_step
                ):
                    empty_final_answer_retry_injected = True
                    retry_text = empty_final_answer_retry_text(visible_tool_call_total)
                    yield MessageInjection(
                        InjectionKind.FINAL_RESPONSE, retry_text,
                    ).apply(messages)
                    elapsed = perf_counter() - step_start
                    total = perf_counter() - run_start
                    if hook_mgr.hooks:
                        await hook_mgr.fire_step_end(
                            step=step + 1,
                            elapsed_seconds=elapsed,
                            total_elapsed_seconds=total,
                        )
                    yield StepEnd(
                        step=step + 1,
                        elapsed_seconds=elapsed,
                        total_elapsed_seconds=total,
                    )
                    continue

                elapsed = perf_counter() - step_start
                total = perf_counter() - run_start
                _log.error(
                    "empty final answer after bounded retry: visible_tool_calls=%d request_id=%s",
                    visible_tool_call_total,
                    provider_request_id,
                )
                _cleanup_incomplete_messages(messages)
                if hook_mgr.hooks:
                    await hook_mgr.fire_step_end(
                        step=step + 1,
                        elapsed_seconds=elapsed,
                        total_elapsed_seconds=total,
                    )
                    await hook_mgr.fire_error(
                        message=_EMPTY_FINAL_ANSWER_ERROR,
                        is_fatal=True,
                        exception=None,
                    )
                    await hook_mgr.fire_done(
                        stop_reason=StopReason.ERROR,
                        final_content=_EMPTY_FINAL_ANSWER_ERROR,
                    )
                yield StepEnd(
                    step=step + 1,
                    elapsed_seconds=elapsed,
                    total_elapsed_seconds=total,
                )
                yield ErrorEvent(
                    message=_EMPTY_FINAL_ANSWER_ERROR, is_fatal=True,
                    error_code="EMPTY_CHILD_HANDOFF" if child_handoff else None,
                )
                yield DoneEvent(
                    stop_reason=StopReason.ERROR,
                    final_content=_EMPTY_FINAL_ANSWER_ERROR,
                )
                return

            # Capability checks are deterministic and cannot be waived by a
            # completion claim or a serialized tool result.
            # A budget wrap-up reports partial work; it does not claim completion.
            completion_issues = None
            if not resume:
                if plan_approval_gate_enabled and not step_budget_exhausted:
                    # A proposal is not a completed delivery. Resume checks after consent.
                    await run_session_write(session_log, completion_checks.suspend)
                elif not step_budget_exhausted:
                    completion_issues = await completion_checks.check(defer_when=_has_user_followup)
                async for event in apply_local_replies(step):
                    yield event
                resume = cancelled() or _has_queued_injections() or _has_pending_turn_jobs()
            if resume:
                # This marks a reply boundary only. Delivery checks apply to
                # the task after the new input has been handled.
                after_answer = (
                    _has_user_followup() and not cancelled()
                    and (accepted_receipt or response.finish_reason in ("stop", "end_turn"))
                    and bool(response.content.strip()) and cleaned_content is None
                    and not needs_continuation and not step_budget_exhausted and not plan_approval_gate_enabled
                    and not waiting_for_jobs and not _has_pending_turn_jobs()
                    and not (jobs is not None and jobs.pending)
                )
                elapsed = perf_counter() - step_start
                total = perf_counter() - run_start
                if hook_mgr.hooks:
                    await hook_mgr.fire_step_end(step=step + 1, elapsed_seconds=elapsed, total_elapsed_seconds=total)
                yield StepEnd(
                    step=step + 1, elapsed_seconds=elapsed, total_elapsed_seconds=total,
                    accepted_receipt=accepted_receipt and after_answer,
                )
                continue
            if completion_issues:
                message = "Completion blocked: " + "\n".join(
                    f"{issue.code}: {issue.message}" for issue in completion_issues
                )
                if (completion_checks.repairs < 2 and has_next_step
                        and all(issue.repairable for issue in completion_issues)):
                    elapsed = perf_counter() - step_start
                    total = perf_counter() - run_start
                    if hook_mgr.hooks:
                        await hook_mgr.fire_step_end(
                            step=step + 1, elapsed_seconds=elapsed, total_elapsed_seconds=total,
                        )
                    yield StepEnd(step=step + 1, elapsed_seconds=elapsed, total_elapsed_seconds=total)
                    completion_checks.repairs += 1
                    yield MessageInjection(InjectionKind.TASK_CONTINUATION, message).apply(messages)
                    continue
                # An unmet check never replaces the answer the model already gave.
                # Advisory (data-evidence) issues are reported beside a completed
                # turn; anything else means work is undone and the turn says so.
                message = message.replace("Completion blocked: ", "Completion not verified: ", 1)
                _log.warning("completion/unsatisfied session_id=%s issues=%s", session_id,
                             [issue.code for issue in completion_issues])
                incomplete = not all(issue.advisory for issue in completion_issues)
                if hook_mgr.hooks:
                    await hook_mgr.fire_error(message=message, is_fatal=incomplete, exception=None)
                yield ErrorEvent(message=message, is_fatal=incomplete, error_code="COMPLETION_GATE_UNSATISFIED")
                if incomplete:
                    # Close the step like any other final step before ending.
                    elapsed = perf_counter() - step_start
                    total = perf_counter() - run_start
                    if hook_mgr.hooks:
                        await hook_mgr.fire_step_end(
                            step=step + 1, elapsed_seconds=elapsed, total_elapsed_seconds=total,
                        )
                    yield StepEnd(step=step + 1, elapsed_seconds=elapsed, total_elapsed_seconds=total)
                    if hook_mgr.hooks:
                        await hook_mgr.fire_done(stop_reason=StopReason.ERROR, final_content=response.content)
                    yield DoneEvent(stop_reason=StopReason.ERROR, final_content=response.content)
                    return

            # A completion repair or queued input may still have recovered
            # the call above. Only flag the reply that actually ends the turn.
            if cleaned_content is not None and not nested and not cancelled():
                if hook_mgr.hooks:
                    await hook_mgr.fire_error(message=_TEXTUAL_CALL_NOTICE, is_fatal=False, exception=None)
                yield ErrorEvent(
                    message=_TEXTUAL_CALL_NOTICE, is_fatal=False, error_code="COMPLETION_GATE_UNSATISFIED",
                )
            elapsed = perf_counter() - step_start
            total = perf_counter() - run_start
            stop_reason = StopReason.MAX_STEPS if step_budget_exhausted else StopReason.END_TURN
            if hook_mgr.hooks:
                await hook_mgr.fire_step_end(step=step + 1, elapsed_seconds=elapsed, total_elapsed_seconds=total)
            # Only classify a failed text-call recovery once the child actually
            # finishes. Queued input and completion repairs above can still recover.
            if nested and cleaned_content is not None:
                yield StepEnd(step=step + 1, elapsed_seconds=elapsed, total_elapsed_seconds=total)
                for event in await incomplete_child_handoff(response.content, StopReason.ERROR, _TEXTUAL_CALL_NOTICE):
                    yield event
                return
            if hook_mgr.hooks:
                await hook_mgr.fire_done(stop_reason=stop_reason, final_content=response.content)
            # Extract memory at agent loop end (background)
            if memory_extractor:
                asyncio.create_task(
                    memory_extractor.maybe_extract(
                        messages,
                        "loop_end",
                        turn_id=memory_turn_id,
                    )
                )
            yield StepEnd(
                step=step + 1, elapsed_seconds=elapsed, total_elapsed_seconds=total,
                accepted_receipt=accepted_receipt,
            )
            proposal = await _build_proposal_event_with_plan()
            if proposal is not None:
                yield proposal
            yield DoneEvent(stop_reason=stop_reason, final_content=response.content)
            return

        # ── Cancellation check (before tools) ──────────────
        if not await run_checkpoint():
            _cleanup_incomplete_messages(messages)
            if hook_mgr.hooks:
                await hook_mgr.fire_done(stop_reason=StopReason.CANCELLED, final_content="Task cancelled by user.")
            yield DoneEvent(stop_reason=StopReason.CANCELLED, final_content="Task cancelled by user.")
            return

        # Resolve backwards-compatible aliases only against tools offered in
        # this model step. Keep the persisted assistant turn unchanged, while
        # all execution policy sees the canonical tool name.
        execution_tool_calls = prepared_tools.canonicalize_calls(response.tool_calls)

        # ── Execute tool calls ──────────────────────────────
        # The kernel decides the conversation boundary. The engine owns all
        # per-call preparation, scheduling, permission continuation and results.
        control = ToolStepControl(
            step=step + 1,
            allowed_names=frozenset() if child_handoff or step_budget_exhausted or plan_approval_gate_enabled else None,
            blocked_reason=(
                near_limit_wrapup_text(step, max_steps)
                if max_steps is not None and step_budget_exhausted
                else child_blocked_reason if child_handoff else _PLAN_APPROVAL_SKIP_MESSAGE
            ),
            pending_followup_tokens=pending_transient_followup_tokens,
        )
        tool_summary: ToolStepSummary | None = None
        async with aclosing(tool_engine.execute_calls(prepared_tools, response.tool_calls, control)) as records:
            async for record in records:
                if isinstance(record, ToolStepSummary):
                    tool_summary = record
                else:
                    yield record
        if cancelled():
            _cleanup_incomplete_messages(messages)
            if hook_mgr.hooks:
                await hook_mgr.fire_done(stop_reason=StopReason.CANCELLED, final_content="Task cancelled by user.")
            yield DoneEvent(stop_reason=StopReason.CANCELLED, final_content="Task cancelled by user.")
            return
        if tool_summary is None:
            raise RuntimeError("Tool engine ended without a step summary")
        step_made_progress = tool_summary.made_progress
        require_triggered = getattr(tool_exposure_manager, "require_local_tools", None)
        if callable(require_triggered) and tool_summary.executed_targets:
            triggered = triggered_local_tools(tool_summary.executed_targets, tools)
            if triggered:
                require_triggered(triggered)
        visible_tool_call_total += tool_summary.visible_calls
        completed_turn_ending_tool = tool_summary.completed_turn_ending_tool
        pending_transient_followup_blocks.extend(tool_summary.transient_blocks)
        pending_transient_followup_tokens += tool_summary.transient_tokens
        if tool_summary.repair_guidance:
            yield MessageInjection(
                InjectionKind.TOOL_FEEDBACK, tool_summary.repair_guidance,
            ).apply(messages)

        if completed_turn_ending_tool is not None:
            await run_session_write(session_log, completion_checks.suspend)
            elapsed = perf_counter() - step_start
            total = perf_counter() - run_start
            if hook_mgr.hooks:
                await hook_mgr.fire_step_end(
                    step=step + 1,
                    elapsed_seconds=elapsed,
                    total_elapsed_seconds=total,
                )
                await hook_mgr.fire_done(
                    stop_reason=StopReason.WAITING_FOR_USER,
                    final_content=_WAITING_FOR_USER_DONE_CONTENT,
                )
            yield StepEnd(
                step=step + 1,
                elapsed_seconds=elapsed,
                total_elapsed_seconds=total,
            )
            yield DoneEvent(
                stop_reason=StopReason.WAITING_FOR_USER,
                final_content=_WAITING_FOR_USER_DONE_CONTENT,
            )
            return

        # Ordinary turns get one hint. Opted-in runs get at most two reminders. Never
        # reorder a batch, infer command safety, or replay a side effect.
        if not batching_suggested or (batch_reminders < 2 and batch_checks_enabled()):
            single = len(execution_tool_calls) == 1 and execution_tool_calls[0].function.name in {
                "read_file", "search_files", "search_content", "web_search", "bash", "execute_code",
            }
            single_tool_streak = single_tool_streak + 1 if single else 0
            if batching_suggested and single_tool_streak >= 12 and not completed_turn_ending_tool:
                batch_reminders += 1
                single_tool_streak = 0
                yield MessageInjection(
                    InjectionKind.TOOL_FEEDBACK,
                    "Group independent checks now. Issue separate bounded read_file calls together in one "
                    "response. For repeated measurements use one permitted read-only script over all inputs "
                    "and return only exceptions and totals. Keep dependent operations and writes separate. "
                    "Never bypass tool or permission requirements.",
                ).apply(messages)
            elif not batching_suggested and single_tool_streak >= 5 and not completed_turn_ending_tool:
                batching_suggested = True
                yield MessageInjection(
                    InjectionKind.TOOL_FEEDBACK,
                    "For independent reads, searches and checks, issue multiple tool calls in one response. "
                    "Use bounded ranges and reuse verified outputs. Keep dependent actions and writes ordered. "
                    "Respect argument maxLength. Split long code at safe boundaries before sending it. "
                    "On errors correct the cause before retrying. Never repeat uncertain writes.",
                ).apply(messages)

        if tool_summary.search_guidance:
            yield MessageInjection(
                InjectionKind.TOOL_FEEDBACK, tool_summary.search_guidance,
            ).apply(messages)

        correction_messages.extend(
            Message(role="user", source="runtime", content=format_runtime_context_update(notice.prompt()))
            for notice in tool_summary.correction_notices
        )

        # ── Step end ────────────────────────────────────────
        # Update the no-progress counter (only steps that ran tools reach
        # here — the no-tool-call path returns earlier with END_TURN).
        if no_progress_limit:
            if step_made_progress:
                no_progress_steps = 0
            else:
                no_progress_steps += 1

        elapsed = perf_counter() - step_start
        total = perf_counter() - run_start
        yield StepEnd(step=step + 1, elapsed_seconds=elapsed, total_elapsed_seconds=total)
        if hook_mgr.hooks:
            await hook_mgr.fire_step_end(step=step + 1, elapsed_seconds=elapsed, total_elapsed_seconds=total)

        # ── Periodic memory extraction (background) ──────────
        if memory_extractor:
            asyncio.create_task(
                memory_extractor.maybe_extract(
                    messages,
                    "step_interval",
                    turn_id=memory_turn_id,
                )
            )

    # ── Max steps exhausted ─────────────────────────────────
    msg = f"Task couldn't be completed after {max_steps} steps."
    if memory_extractor:
        asyncio.create_task(
            memory_extractor.maybe_extract(
                messages,
                "loop_end",
                turn_id=memory_turn_id,
            )
        )
    if hook_mgr.hooks:
        await hook_mgr.fire_done(stop_reason=StopReason.MAX_STEPS, final_content=msg)
    proposal = await _build_proposal_event_with_plan()
    if proposal is not None:
        yield proposal
    if nested:
        yield ErrorEvent(message=msg, is_fatal=True)
    yield DoneEvent(stop_reason=StopReason.MAX_STEPS, final_content=msg)


_SERVICE_OWNED_RUN_ARGUMENTS = frozenset(
    {
        "llm",
        "summary_llm",
        "tools",
        "permission_negotiator",
        "hooks",
        "plugins",
        "memory_manager",
        "memory_extractor",
        "session_log",
        "tool_exposure_manager",
        "tool_result_storage",
    }
)


class AgentLoopKernel:
    """One configured execution of the stable agent-loop state machine."""

    def __init__(
        self,
        *,
        _services: KernelServices,
        _runtime_defaults: _LoopRuntimeDefaults = _DEFAULT_LOOP_RUNTIME_DEFAULTS,
        **run_arguments: Any,
    ) -> None:
        service_arguments = _SERVICE_OWNED_RUN_ARGUMENTS.intersection(run_arguments)
        if service_arguments:
            names = ", ".join(sorted(service_arguments))
            raise TypeError(
                "AgentLoopKernel accepts capability implementations only through "
                f"_services; received: {names}"
            )
        self._runtime_defaults = _runtime_defaults
        self._run_arguments = dict(run_arguments)
        if _services.tool_engine is None:
            # Legacy callers may still construct the original service bundle.
            # Resolve the default once at the run boundary, never per step.
            from ..tools.engine.engine import DefaultToolEngine

            _services = replace(
                _services,
                tool_engine=DefaultToolEngine(
                    tools=_services.tool_catalog,
                    tool_exposure=_services.tool_exposure,
                    tool_result_store=_services.tool_result_store,
                ),
            )
        self._services = _services

    async def run(self) -> AsyncIterator[AgentEvent]:
        """Run this kernel instance and yield its existing event stream."""
        completion_checks = None

        def bind_checks(checks: CompletionChecks) -> None:
            nonlocal completion_checks
            completion_checks = checks

        events = _run_agent_loop_impl(
            _runtime_defaults=self._runtime_defaults,
            _services=self._services,
            _on_completion_checks=bind_checks,
            **self._run_arguments,
        )
        bounded = _provider_error_boundary(events, self._services.hook_bus)
        try:
            control = self._run_arguments.get("run_control")
            if not hasattr(control, "read_kernel_event"):
                control = None
            terminal_emitted = False
            while True:
                interrupted = False
                try:
                    if control is None:
                        event = await anext(bounded)
                    else:
                        event = await control.read_kernel_event(bounded)
                except StopAsyncIteration:
                    break
                except asyncio.CancelledError as exc:
                    if control is None or exc.args != (control,):
                        raise
                    # A stop can arrive between two yields, with the provider's
                    # stream still open. Close it before publishing a terminal event.
                    await bounded.aclose()
                    await events.aclose()
                    if terminal_emitted:
                        return
                    _cleanup_incomplete_messages(self._run_arguments["messages"])
                    interrupted = True
                    event = DoneEvent(stop_reason=StopReason.CANCELLED, final_content="Task cancelled by user.")
                if isinstance(event, DoneEvent):
                    if control is not None and event.stop_reason == StopReason.CANCELLED:
                        await control.finish_cancelled_turn()
                    if interrupted and self._services.hook_bus.hooks:
                        await self._services.hook_bus.fire_done(stop_reason=event.stop_reason, final_content=event.final_content)
                    terminal_emitted = True
                    if completion_checks is not None and not completion_checks.suspended:
                        await run_session_write(completion_checks.context.session_log, completion_checks.close)
                yield event
                if interrupted:
                    return
        finally:
            await bounded.aclose()
            await events.aclose()
            if self._services.tool_engine is not None:
                await self._services.tool_engine.aclose()


def _receipt_reply_text(arguments: Any) -> str:
    """User-facing reply built from an execution receipt that came without text."""
    if not isinstance(arguments, dict):
        return ""
    summary = arguments.get("summary")
    parts = [summary.strip()] if isinstance(summary, str) and summary.strip() else []
    questions = arguments.get("questions")
    if isinstance(questions, list):
        parts.extend(q.strip() for q in questions if isinstance(q, str) and q.strip())
    return "\n\n".join(parts)


async def run_agent_loop(
    *,
    _services: KernelServices,
    messages: list[Message],
    max_steps: int | None = _DEFAULT_AGENT_CONFIG.max_steps,
    tool_limits: ToolLimitsConfig | None = None,
    max_tool_calls: int | None = None,
    max_delegated_tool_calls: int | None = None,
    web_search_total_limit: int | None = None,
    token_limit: int = 113400,
    is_cancelled: CancelChecker | None = None,
    logger: AgentLogger | None = None,
    workspace_dir: str | None = None,
    memory_turn_id: str = "",
    memory_promotion_enabled: bool = False,
    memory_promotion_hit_threshold: int = 5,
    memory_promotion_cooldown_days: int = 14,
    inject_queue: asyncio.Queue[Any] | None = None,
    thinking_enabled: bool = False,
    session_id: str = "",
    turn_id: str = "",
    title: str = "",
    call_kind: str = "",
    force_plan_start: bool = False,
    require_plan_approval: bool = False,
    plan_approval: dict[str, Any] | None = None,
    plan_start_text: str | None = None,
    no_progress_limit: int | None = None,
    max_parallel_tools: int = 8,
    parallel_tool_timeout_seconds: float | None = 900.0,
    provider_stale_seconds: float | None = None,
    truncation_continuation_enabled: bool = False,
    max_truncation_continuations: int = 3,
    max_truncated_tool_call_retries: int = 3,
    truncated_tool_call_boost_cap: int = 32768,
    artifact_detection_enabled: bool = True,
    artifact_root_dir: str | Path | None = None,
    cache_fingerprint_context: dict[str, Any] | None = None,
    cache_fingerprint_sink: Callable[[dict[str, Any]], None] | None = None,
    active_skill_activator: ActiveSkillActivator | None = None,
    current_turn_text: str | None = None,
    context_resource_ledger: ContextResourceLedger | None = None,
    context_resource_dedup_enabled: bool = True,
    session_turn: int | None = None,
    completion_checks_enabled: bool = True,
) -> AsyncIterator[AgentEvent]:
    """Run with capabilities resolved by the outer composition layer."""
    run_arguments = dict(locals())
    services = run_arguments.pop("_services")

    kernel = AgentLoopKernel(
        _services=services,
        **run_arguments,
    )
    events = kernel.run()
    try:
        async for event in events:
            yield event
    finally:
        await events.aclose()
