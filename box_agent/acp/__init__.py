"""ACP (Agent Client Protocol) bridge for Box-Agent.

本模块是执行事件与客户端 ACP 协议之间的适配层。
工作过程的身份跟踪交给 acp/message_display.py；本层透传元数据，
并在本轮结果登记完成后发布最终回执；取消后的资源清理可继续受控执行。

Consumes the shared ``AgentSession.run_events`` facade instead of maintaining its own
agent loop or importing the core implementation.  This gives ACP access to
summarization, logging, and safety — features the old ``_run_turn``
reimplementation was missing.

PoC Behavior Boundaries
-----------------------
**Cancellation**: ``cancel()`` signals the current run. A pending primary
model stream read is interrupted without waiting for another HTTP chunk or
heartbeat. The logical turn may return after a bounded cleanup grace, while
owned resources continue cleaning up. Unconfirmed runtimes are replaced before reuse.
The shared runtime and unrelated sessions are not killed.

**Safety confirmation**: protocol-aware. Dangerous commands return a
canonical permission request with ``scope="safety"``. The shared core
uses the same in-band ``session/request_permission`` reverse RPC as
filesystem and memory escalation, then retries the tool only if the
host explicitly approves.

**Sandbox**: Enabled by default for ACP sessions. ``session/new.params.cwd``
is the stable session working directory and is not replaced by a generated
output root. The sandbox Jupyter kernel persists across prompts within the
same session.
"""

from __future__ import annotations

import asyncio
import base64
import json as _json
import logging
import os
import re
import signal
import sys
import weakref
from contextlib import AsyncExitStack, aclosing, asynccontextmanager, contextmanager, nullcontext, suppress
from contextvars import ContextVar
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine
from dataclasses import dataclass, field, replace
from functools import partial, wraps
from hashlib import sha256
from pathlib import Path
from threading import Event, current_thread, main_thread
from time import perf_counter
from typing import TYPE_CHECKING, Any
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

from acp import (
    PROTOCOL_VERSION,
    InitializeResponse,
    NewSessionRequest,
    NewSessionResponse,
    PromptRequest,
    PromptResponse,
    RequestError,
    start_tool_call,
    text_block,
    tool_content,
    update_agent_message,
    update_agent_thought,
    update_tool_call,
)
from acp.agent.connection import AgentSideConnection
from acp.schema import AgentCapabilities, Implementation, McpCapabilities, PromptCapabilities
from acp.schema import LoadSessionResponse, SessionInfoUpdate, UserMessageChunk
from acp.schema import (
    CloseSessionResponse, ResumeSessionResponse, SessionCapabilities,
    SessionCloseCapabilities, SessionResumeCapabilities,
)

from box_agent import __version__
from box_agent.auth import current_request_org, normalize_request_org, scoped_request_org
from box_agent.cache_fingerprint import sha256_fingerprint
from box_agent.artifacts import is_intermediate_artifact
from box_agent.agent_session import AgentSession
from box_agent.cloud_handoff import cloud_handoff_instruction, cloud_handoff_template, validate_cloud_handoff
from box_agent.acp.message_display import MessageDisplay
from box_agent.acp.session_title import SessionTitle, generate_session_title, restore_title, save_title
from box_agent.injections import InjectionKind, InjectionManager, MessageInjection
from box_agent.payload_privacy import (
    diagnostic_continuation_quote,
    private_payload_scope,
    redact_diagnostic_text,
)
from box_agent.session_context import AgentIdentity, HostBindings, SessionOptions
from box_agent.input_policy import InputPolicy, normalize_input_policy, record_input_reply
from box_agent.session_prompts import GENERAL_DIRECTORY_ORGANIZATION_PROMPT
from box_agent.session_assembly import (
    create_application_runtime, self_evolve_defaults, self_evolve_overrides, self_evolve_turn,
)
from box_agent.agent_service import AgentService
from box_agent.run_control import RunControl
from box_agent.tool_interface import discovery_guidance
from box_agent.tools.base import bind_tool_cancellation
from box_agent.agent_runtime import (
    build_agent,
    build_llm_client,
    build_memory_extractor,
    build_memory_manager,
    build_permission_engine,
)
from box_agent.agent_run import AgentRunHandle
from box_agent.api import RunDeliveryOptions, RunRequest, RunStatus
from box_agent.acp.stdio_compat import StdioTransport, stdio_streams_largebuf
from box_agent.acp.request_state import release_received_frames
from box_agent.agent import (
    Agent,
    InitialContextTransition,
    goal_autopilot_prompt,
    goal_autopilot_progress_signature,
    goal_payload,
    resolve_agent_tool_availability,
    should_continue_goal_autopilot,
)
from box_agent.tools.setup import (
    add_workspace_tools,
    await_mcp_tools,
    await_skill_discovery,
    build_file_delivery_prompt,
    build_image_generation_prompt,
    build_sandbox_info_prompt,
    initialize_base_tools,
    render_system_prompt_template,
    normalize_agent_identity,
    resolve_workspace_tool_availability,
    # Retained as module-level compatibility hooks; MCP reconciliation now
    # delegates through ``MCPRuntimeController`` below.
    sync_mcp_tool_list,
    sync_mcp_tools,
)
from box_agent.tools.skill_execution_env import bind_user_source_text
from box_agent.tools.bash_tool import (
    BASH_LIFETIME_TURN,
    BashTool,
)
from box_agent.tools.jobs import (
    BackgroundJobRegistry,
    default_job_registry,
)
from box_agent.tools.execution_result_tool import ReportExecutionResultTool
from box_agent.tools.file_tools import WriteTool
from box_agent.tools.standard_plugin_projection import live_plugin_catalog, standard_plugins_enabled
from box_agent.tools.skillhub_search_tool import (
    HARD_CAPABILITY_GAP_PROMPT,
    SKILLHUB_SEARCH_CAPABILITY_VERSION,
    SKILLHUB_SEARCH_METHOD,
    SkillHubSearchTool,
    capability_snapshot,
)
from box_agent.tools.skillhub_install_tool import (
    SKILLHUB_INSTALL_CAPABILITY_VERSION,
    SKILLHUB_INSTALL_METHOD,
    SkillHubInstallTool,
)
from box_agent.tools.mcp_loader import close_browser_session, get_playwright_session_pool
from box_agent.tools.completion_checks import CompletionChecks, CompletionContext
from box_agent.tools.browser_runtime_scope import (
    release_browser_runtime,
    reset_browser_host_binding,
    reset_browser_runtime_owner,
    reset_browser_session_key,
    set_browser_host_binding,
    set_browser_runtime_owner,
    set_browser_session_key,
)
from box_agent.config import Config, derive_context_token_limit
from box_agent.turn_policy import (
    text_declines_plan_execution,
    text_is_short_acknowledgement,
    text_requests_plan_revision,
    text_requests_plan_start,
)
from box_agent.events import (
    ArtifactEvent,
    ContentEvent,
    DoneEvent,
    ErrorEvent,
    InjectedMessageEvent,
    LLMOutputEvent,
    LLMActivityEvent,
    MemoryProposalEvent,
    ProgressEvent,
    StepEnd,
    StepStart,
    StopReason,
    SubAgentEvent,
    SummarizationEvent,
    ThinkingEvent,
    ToolCallResult as ToolCallResultEvent,
    ToolCallStart as ToolCallStartEvent,
    WebSearchEvent,
)
from box_agent.goal_runtime import (
    GoalAutopilotController,
)
from box_agent.mcp_runtime import MCPRuntimeController
from box_agent.skill_runtime import SkillRuntime
from box_agent.turn_runtime import sync_skill_cache_fingerprint_context
from box_agent.client_info import ClientInfo, is_cloud_runtime, scoped_client_info
from box_agent.llm import LLMClient, SessionBoundLLM
from box_agent.llm.base import closing_llm_stream
from box_agent.llm.model_routing import ModelRoutingError, normalize_auto_routing, resolve_model_client
from box_agent.llm.task_budgets import (
    SMALL_TASK_MAX_OUTPUT_TOKENS, TITLE_MAX_OUTPUT_TOKENS, lightweight_output_budget,
)
from box_agent.llm.model_profiles import ModelProfileUnavailable, client_for_model_profile
from box_agent.llm.token_meter import get_token_meter, reset_token_meter, start_token_meter
from box_agent.runtime import invoke_tool_with_permissions
from box_agent.session_trace import (
    SessionTraceWriter, reset_session_trace_writer, scoped_session_trace,
    set_session_trace_writer,
)
from box_agent.tools.file_change_receipts import (
    parse_change_checkpoint_target_with_reason, reset_change_checkpoint, set_change_checkpoint,
)
from box_agent.session_log import (
    SessionLog, SessionLogCorrupted, SessionLogDurabilityError, SessionLogInUseError,
    SessionLogReplayError, SessionLogWorkspaceMismatch, TOOL_OUTCOME_UNKNOWN, run_session_io, run_session_write,
    session_write_lock,
)
from box_agent.windows_session_lock import ERROR_ACCESS_DENIED
from box_agent.api.input import UserInput
from box_agent.input_preparation import (
    combine_attachment_images, prepare_user_input, register_legacy_image_paths, resource_image_paths,
)
from box_agent.input_images import MAX_INPUT_IMAGES
from box_agent.acp.wire_fields import (
    activity_output, artifact_output, expert_progress, llm_usage, permission_input,
    request_metadata, response_metadata, tool_receipt,
)
from box_agent.task_context import TaskContext, new_turn_id, normalize_task_id, uuid7
from box_agent.session_continuation import import_continuation_images, parse_session_continuation
from box_agent.session_history import device_wake_turn_id, prompt_fingerprint, revision_request, revise_agent_history
from box_agent.input_context import normalize_input_context, original_request, project_input_context
from box_agent.input_resources import normalize_file_inputs
from box_agent.task_registry import (
    ArtifactLineage,
    begin_task,
    finish_task,
    register_artifact_revision,
)
from box_agent.tools.skill_preload import prepare_skill_invocation, resolve_explicit_skill_invocation
from box_agent.acp.action_hints import (
    ActionHintStreamNormalizer,
    build_action_hints_prompt,
    is_memory_scarce,
    is_playwright_unavailable,
    is_playwright_unavailable_from_env_context,
    normalize_action_hint_blocks,
)
from box_agent.env_context import EnvContext, build_env_context_prompt
from box_agent.acp.follow_up_suggestions import (
    FollowUpSuggestionsStreamExtractor,
    build_follow_up_suggestions_generation_prompt,
    build_follow_up_suggestions_generation_system_prompt,
    build_follow_up_suggestions_prompt,
    parse_follow_up_suggestions_response,
)
from box_agent.llm.lightweight import LightweightPromptError, run_lightweight_prompt
from box_agent.turn_hints import turn_hints
from box_agent.turn_language import with_ui_language_hint
from box_agent.project_context import (
    PROJECT_WORKSPACE_MODE_PROMPT,
    append_prompt_segment,
    build_project_startup_context_prompt,
    compose_prompt_segments,
)
from box_agent.run_observer import (
    ArtifactObserver,
    RunObserver,
    cleanup_turn_resources,
)
from box_agent.experts import ExpertSessionContext, ExpertTeamValidationError
from box_agent.expert_dependencies import (
    ExpertDependencyError, bind_expert_skill_sources, expert_dependency_market_bindings, expert_market_skill_bindings,
    resolve_optional_market_conflicts,
    validate_expert_dependencies,
)
from box_agent.expert_package_format import ExpertPackageError
from box_agent.expert_packages import prepare_expert_meta
from box_agent.llm.reasoning import (
    is_raccoon_gateway,
    normalize_raccoon_thinking,
    parse_raccoon_thinking_level,
    parse_reasoning_effort,
)
from box_agent.execution_profile import (
    ExecutionProfile,
    normalize_execution_profile,
)
from box_agent.memory import MemoryManager, memory_identity, memory_user_turn, uses_local_memory
from box_agent.retry import RetryConfig as RetryConfigBase
from box_agent.retry import StreamInterrupted
from box_agent.schema import LLMProvider, Message
from box_agent.tools.permissions import (
    CapabilityPolicy, GrantStore, PermissionEngine, approval_turn_id,
    scoped_device_approval_turn,
)
from box_agent.skill_paths import managed_builtin_skills_dir
from box_agent.tools.mcp_loader import get_mcp_connector_server_names, get_mcp_status
from box_agent.tools.runtime import (
    SkillRuntimeContext,
    build_skill_runtime_context,
    build_skill_runtime_prompt,
    managed_python_shell_command,
)
from box_agent.tools.skill_preload import (
    SkillPreloadAttribution,
    web_search_total_limit_for_active_skills,
)
from box_agent.workspace_registry import WorkspaceProfile, WorkspaceRegistry, WorkspaceRegistryError

from .debug_logger import acp_logger as log

from box_agent.user_paths import browser_cache_path, configured_box_agent_home, state_path

if TYPE_CHECKING:
    from box_agent.device_delegation import DeviceDelegations

# Keep stdlib logger for backward compat with existing log calls
logger = logging.getLogger(__name__)
_DEFAULT_AGENT_TITLE = "Box-Agent"

def _artifact_envelope(
    art: ArtifactEvent,
    session_id: str | None = None,
    task_id: str | None = None,
    turn_id: str | None = None,
    lineage: ArtifactLineage | None = None,
) -> dict[str, Any]:
    """Serialize an ArtifactEvent to the wire envelope hosts dispatch on.

    The ``type: "artifact"`` discriminator is stable; downstream consumers
    branch on ``kind`` for category-specific rendering.
    """
    payload: dict[str, Any] = {
        "type": "artifact",
        "kind": art.kind,
        "placement": art.placement,
        "filename": art.filename,
        "rel_path": art.rel_path,
        "abs_path": art.abs_path,
        "uri": art.uri,
        "mime": art.mime,
        "size": art.size,
        "sha256": art.sha256,
        "produced_at": art.produced_at,
        "tool_call_id": art.tool_call_id,
    }
    if art.description:
        payload["description"] = art.description
    if art.layout_id:
        payload["layout_id"] = art.layout_id
    if art.edit_mode:
        payload["edit_mode"] = art.edit_mode
    if session_id:
        payload["session_id"] = session_id
    if task_id:
        payload["task_id"] = task_id
    if turn_id:
        payload["turn_id"] = turn_id
    if lineage is not None:
        payload["artifact_id"] = lineage.artifact_id
        payload["artifact_revision_id"] = lineage.artifact_revision_id
        payload["sha256"] = lineage.sha256
        payload["manifest_path"] = lineage.manifest_path
    return artifact_output(payload)


def _inject_item_text(item: Any) -> str:
    if isinstance(item, MessageInjection):
        return item.content
    if isinstance(item, dict):
        return str(item.get("content") or "")
    return str(item or "")


def _inject_item_id(item: Any) -> str | None:
    if isinstance(item, MessageInjection):
        return item.injection_id
    if not isinstance(item, dict):
        return None
    item_id = item.get("id")
    return item_id if isinstance(item_id, str) else None


class _ActionHintNormalizingLLM:
    """Normalize action_hint protocol drift before core/history see content."""

    def __init__(self, wrapped: Any):
        self._wrapped = self.__wrapped__ = wrapped

    def __getattr__(self, name: str) -> Any:
        return getattr(self._wrapped, name)

    async def generate_stream(self, *args: Any, **kwargs: Any):
        normalizer = ActionHintStreamNormalizer()
        text_template = None
        async with closing_llm_stream(self._wrapped.generate_stream(*args, **kwargs)) as stream:
            async for event in stream:
                event_type = getattr(event, "type", None)
                if event_type == "finish":
                    for text in normalizer.finish():
                        if text:
                            yield _text_stream_event_like(event, text)
                    yield event
                    continue
                if event_type != "text":
                    yield event
                    continue

                text_template = event
                for text in normalizer.push(event.delta or ""):
                    if text:
                        yield event.model_copy(update={"delta": text})

        if text_template is not None:
            for text in normalizer.finish():
                if text:
                    yield text_template.model_copy(update={"delta": text})

    async def generate(self, *args: Any, **kwargs: Any):
        response = await self._wrapped.generate(*args, **kwargs)
        content = normalize_action_hint_blocks(response.content)
        if content == response.content:
            return response
        return response.model_copy(update={"content": content})


class _FollowUpSuggestionsExtractingLLM:
    """Strip model-authored suggestion metadata before core/history see it."""

    def __init__(self, wrapped: Any):
        self._wrapped = self.__wrapped__ = wrapped
        self._extractor = FollowUpSuggestionsStreamExtractor()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._wrapped, name)

    @property
    def follow_up_suggestions(self) -> list[str]:
        return self._extractor.suggestions

    async def generate_stream(self, *args: Any, **kwargs: Any):
        extractor = FollowUpSuggestionsStreamExtractor()
        self._extractor = extractor
        text_template = None
        async with closing_llm_stream(self._wrapped.generate_stream(*args, **kwargs)) as stream:
            async for event in stream:
                event_type = getattr(event, "type", None)
                if event_type == "finish":
                    for text in extractor.finish():
                        if text:
                            yield _text_stream_event_like(event, text)
                    yield event
                    continue
                if event_type != "text":
                    yield event
                    continue

                text_template = event
                for text in extractor.push(event.delta or ""):
                    if text:
                        yield event.model_copy(update={"delta": text})

        if text_template is not None:
            for text in extractor.finish():
                if text:
                    yield text_template.model_copy(update={"delta": text})

    async def generate(self, *args: Any, **kwargs: Any):
        response = await self._wrapped.generate(*args, **kwargs)
        extractor = FollowUpSuggestionsStreamExtractor()
        self._extractor = extractor
        visible = "".join(extractor.push(response.content) + extractor.finish())
        if visible == response.content:
            return response
        return response.model_copy(update={"content": visible})


def _text_stream_event_like(event: Any, text: str) -> Any:
    return event.model_copy(
        update={
            "type": "text",
            "delta": text,
            "finish_reason": None,
            "usage": None,
            "tool_calls": None,
            "provider_request_id": None,
            "truncated_tool_calls": None,
            "oversized_tool_calls": None,
            "activity": None,
        }
    )


def _injected_marker(text: str, injection_id: str | None = None) -> str:
    if injection_id:
        return f"[Injected:{injection_id}] {text}"
    return f"[Injected] {text}"


def _meta_bool(meta: Any, *keys: str) -> bool:
    if not isinstance(meta, dict):
        return False
    return any(bool(meta.get(key, False)) for key in keys)


def _valid_replay_request_id(value: object) -> bool:
    return (type(value) is int and value >= 1) or (
        isinstance(value, str) and 0 < len(value) <= 256 and bool(value.strip())
    )


def _meta_string(meta: Any, *keys: str) -> str:
    if not isinstance(meta, dict):
        return ""
    for key in keys:
        value = meta.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _meta_string_list(meta: Any, *keys: str, limit: int | None = None) -> list[str]:
    if not isinstance(meta, dict):
        return []
    for key in keys:
        value = meta.get(key)
        if not isinstance(value, list):
            continue
        result: dict[str, None] = {}
        for item in value:
            if isinstance(item, str) and item.strip():
                result[item.strip()] = None
            if limit is not None and len(result) >= limit:
                break
        return list(result)
    return []


@contextmanager
def _request_org_scope(meta: Any):
    org = ""  # Missing org and explicit null both select personal billing.
    if isinstance(meta, dict) and "org" in meta:
        try:
            org = normalize_request_org(meta["org"])
        except ValueError as exc:
            raise RequestError(-32602, "Invalid org", {"code": "INVALID_ORG", "detail": str(exc)}) from exc
    with scoped_request_org(org):
        yield


def _with_request_org(method):
    """Scope the SDK's expanded _meta before any work or child task starts."""
    @wraps(method)
    async def wrapped(self, *args, **meta):
        with _request_org_scope(meta):
            return await method(self, *args, **meta)
    return wrapped


def _device_enabled(meta: dict[str, Any] | None) -> bool:
    meta = meta or {}
    if "device" not in meta:
        return not meta.get("utility") and is_cloud_runtime()
    device = meta["device"]
    return isinstance(device, dict) and type(device.get("version")) is int and device["version"] == 1


def _normalize_llm_binding(meta: Any) -> dict[str, Any] | None:
    """Parse the host-owned, session-scoped LLM binding extension."""
    if not isinstance(meta, dict):
        return None
    raw = meta.get("llm_binding")
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ValueError("llm_binding must be an object")

    source = str(raw.get("source") or "").strip()
    model = str(raw.get("model") or "").strip()
    binding_version = raw.get("version", 1)
    if source not in {"builtin", "profile"}:
        raise ValueError(f"unsupported llm_binding source: {source or '<empty>'}")
    if source == "profile" and binding_version != 2:
        raise ValueError("llm_binding.version is invalid")
    if not model or len(model) > 200 or any(ord(char) < 32 or ord(char) == 127 for char in model):
        raise ValueError("llm_binding.model is invalid")
    raw_max_tokens = raw.get("maxTokens", raw.get("max_tokens"))
    raw_context_window = raw.get("contextWindow", raw.get("context_window"))
    if raw_max_tokens is not None and (
        isinstance(raw_max_tokens, bool)
        or not isinstance(raw_max_tokens, int)
        or raw_max_tokens <= 0
    ):
        raise ValueError("llm_binding.maxTokens is invalid")
    if raw_context_window is not None and (
        isinstance(raw_context_window, bool)
        or not isinstance(raw_context_window, int)
        or raw_context_window <= 0
    ):
        raise ValueError("llm_binding.contextWindow is invalid")
    if raw_context_window is not None and raw_max_tokens is not None:
        try:
            derive_context_token_limit(raw_context_window, raw_max_tokens)
        except ValueError as exc:
            raise ValueError("llm_binding.maxTokens leaves no safe input budget for contextWindow") from exc
    binding: dict[str, Any] = {"source": source, "model": model}
    routing_mode = str(raw.get("routingMode", raw.get("routing_mode")) or "").strip()
    if source == "profile":
        profile_id = str(raw.get("profileId", raw.get("profile_id")) or "").strip()
        profile_revision = str(
            raw.get("profileRevision", raw.get("profile_revision")) or ""
        ).strip()
        if (
            not profile_id
            or not profile_revision
            or routing_mode not in {"auto", "manual"}
        ):
            raise ValueError("llm_binding model profile is invalid")
        binding.update(
            {
                "version": 2,
                "profileId": profile_id,
                "profileRevision": profile_revision,
                "routingMode": routing_mode,
            }
        )
    if raw_context_window is not None:
        binding["contextWindow"] = raw_context_window
    if raw_max_tokens is not None:
        binding["maxTokens"] = raw_max_tokens
    # An explicit manual choice overrides even a stale or malformed automatic pool.
    # Legacy builtin bindings without a routing mode retain pool-based routing.
    if routing_mode != "manual":
        auto_routing = normalize_auto_routing(
            raw.get("autoRouting", raw.get("auto_routing"))
        )
        if auto_routing is not None:
            if raw_context_window is not None:
                # Route and budget the selected model with the same session window.
                for candidate in auto_routing["models"]:
                    if candidate["model"] == model:
                        candidate["contextWindow"] = raw_context_window
                        break
            binding["autoRouting"] = auto_routing
    return binding


def _plan_approval_from_meta(meta: Any) -> dict[str, Any] | None:
    if not isinstance(meta, dict):
        return None
    raw = meta.get("plan_approval")
    if isinstance(raw, dict):
        return dict(raw)
    decision = meta.get("plan_approval_decision")
    if isinstance(decision, str) and decision.strip():
        request_id = meta.get("plan_approval_request_id")
        payload: dict[str, Any] = {"decision": decision.strip()}
        if isinstance(request_id, str) and request_id.strip():
            payload["request_id"] = request_id.strip()
        return payload
    return None


def _user_decision_response_from_meta(meta: Any) -> dict[str, str] | None:
    """Normalize the host response to a public ``request_user_decision`` call."""
    if not isinstance(meta, dict):
        return None
    from box_agent.tools.request_user_decision_tool import decision_response_fields

    raw = decision_response_fields(meta.get("user_decision"))
    request_id = str(raw.get("request_id") or "").strip()
    decision_kind = str(raw.get("decision_kind") or "").strip()
    option_id = str(raw.get("selected_option_id") or "").strip()
    option_label = str(raw.get("selected_option_label") or "").strip()
    custom_text = str(raw.get("custom_text") or "").strip()
    trigger = str(raw.get("trigger") or "user").strip().lower()
    if not request_id or not decision_kind or not (option_id or custom_text):
        return None
    if trigger not in {"user", "timeout"}:
        trigger = "user"
    return {
        "request_id": request_id[:128],
        "decision_kind": decision_kind[:128],
        "selected_option_id": option_id[:128],
        "selected_option_label": option_label[:500],
        "custom_text": custom_text[:2_000],
        "trigger": trigger,
    }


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


def _looks_like_plan_approval_text(text: str) -> bool:
    if text_is_short_acknowledgement(text):
        return True
    compact = "".join(ch for ch in text.strip().lower() if ch not in " \t\r\n,，.。!！?？;；:：")
    if not compact or len(compact) > 40:
        return False
    if compact in {
        "同意",
        "同意执行",
        "确认",
        "确认执行",
        "继续",
        "继续执行",
        "执行",
        "开始执行",
        "可以执行",
        "可以继续",
        "按计划执行",
        "按这个计划执行",
        "就这样执行",
        "没问题",
        "没问题继续",
    }:
        return True
    english = " ".join(text.strip().lower().split())
    return english in {
        "yes",
        "ok",
        "approve",
        "approved",
        "confirm",
        "confirmed",
        "continue",
        "proceed",
        "go ahead",
        "execute",
        "run it",
    }


def _plan_approval_from_pending_text(
    pending: dict[str, Any] | None,
    text: str,
) -> dict[str, Any] | None:
    if not isinstance(pending, dict) or not _looks_like_plan_approval_text(text):
        return None
    payload: dict[str, Any] = {
        "decision": "approved",
        "source": "text",
    }
    for key in ("request_id", "plan_id"):
        value = pending.get(key)
        if isinstance(value, str) and value.strip():
            payload[key] = value.strip()
    return payload


_USER_QUESTION_MARKERS = (
    "用户问题：",
    "用户问题:",
    "当前用户问题：",
    "当前用户问题:",
    "User question:",
    "Current user question:",
)
_USER_ROLE_LABELS = {"用户:", "用户：", "user:", "User:"}
_ASSISTANT_ROLE_LABELS = {"助手:", "助手：", "assistant:", "Assistant:"}


def _strip_history_text_prefix(text: str) -> str:
    stripped = text.strip()
    lowered = stripped.lower()
    for prefix in ("text:", "content:"):
        if lowered.startswith(prefix):
            return stripped[len(prefix):].strip()
    return stripped


def _latest_user_request_for_plan_detection(prompt_text: str) -> str:
    """Extract the newest real user request from a host-wrapped prompt.

    officev3 may restore a new ACP session by sending a large prompt that starts
    with recent chat history. That history can contain old ``plan:`` snapshots,
    so plan-start detection must not scan the whole wrapper.
    """
    text = (prompt_text or "").strip()
    if not text:
        return ""

    marker_index = -1
    marker_text = ""
    for marker in _USER_QUESTION_MARKERS:
        index = text.rfind(marker)
        if index > marker_index:
            marker_index = index
            marker_text = marker
    if marker_index >= 0:
        return text[marker_index + len(marker_text):].strip()

    user_blocks: list[str] = []
    current_role: str | None = None
    current_lines: list[str] = []

    def flush_user_block() -> None:
        if current_role != "user":
            return
        block = _strip_history_text_prefix("\n".join(current_lines))
        if block:
            user_blocks.append(block)

    for line in text.splitlines():
        label = line.strip()
        if label in _USER_ROLE_LABELS:
            flush_user_block()
            current_role = "user"
            current_lines = []
            continue
        if label in _ASSISTANT_ROLE_LABELS:
            flush_user_block()
            current_role = "assistant"
            current_lines = []
            continue
        if current_role == "user":
            current_lines.append(line)

    flush_user_block()
    if user_blocks:
        return user_blocks[-1]
    return text


def _user_source_text_for_binding(prompt_text: str) -> str:
    """Recover only real user-authored text from an officev3 history wrapper.

    A restored ACP session starts with an empty in-memory provenance buffer even
    though officev3 includes recent user/assistant history in the first prompt.
    Keep every user block (plus the current ``用户问题`` tail), but never bind
    assistant history as source material.
    """
    text = (prompt_text or "").strip()
    if not text:
        return ""

    user_blocks: list[str] = []
    current_role: str | None = None
    current_lines: list[str] = []

    def flush_user_block() -> None:
        if current_role != "user":
            return
        block = _strip_history_text_prefix("\n".join(current_lines))
        if block:
            user_blocks.append(block)

    for line in text.splitlines():
        label = line.strip()
        if label in _USER_ROLE_LABELS:
            flush_user_block()
            current_role = "user"
            current_lines = []
            continue
        if label in _ASSISTANT_ROLE_LABELS:
            flush_user_block()
            current_role = "assistant"
            current_lines = []
            continue
        if current_role == "user":
            current_lines.append(line)
    flush_user_block()

    marker_index = -1
    marker_text = ""
    for marker in _USER_QUESTION_MARKERS:
        index = text.rfind(marker)
        if index > marker_index:
            marker_index = index
            marker_text = marker
    if marker_index >= 0:
        latest = text[marker_index + len(marker_text):].strip()
        if latest and (not user_blocks or latest != user_blocks[-1]):
            user_blocks.append(latest)

    return "\n\n".join(user_blocks) if user_blocks else text


def _deprecated_artifact_fields(meta: Any) -> list[str]:
    """Return legacy host fields that are accepted but ignored."""
    if not isinstance(meta, dict):
        return []
    fields: list[str] = []
    for key in (
        "artifact_mode",
        "artifact_root",
        "artifactRoot",
        "artifact_root_dir",
        "artifactRootDir",
        "session_workspace_dir",
        "sessionWorkspaceDir",
    ):
        if key in meta:
            fields.append(key)
    layout = meta.get("workspace_layout")
    if isinstance(layout, dict):
        for key in (
            "artifact_root",
            "artifactRoot",
            "artifact_root_dir",
            "artifactRootDir",
            "session_workspace_dir",
            "sessionWorkspaceDir",
        ):
            if key in layout:
                fields.append(f"workspace_layout.{key}")
    return fields


def _session_workspace_path(cwd: str) -> Path:
    workspace = Path(cwd).expanduser()
    return workspace if workspace.is_absolute() else workspace.resolve()


def _normalize_workspace_layout(layout):
    if not isinstance(layout, dict):
        return None
    normalized = {}
    for canonical, alias in (
        ("selected_root_dir", "selectedRootDir"),
        ("session_workspace_dir", "sessionWorkspaceDir"),
        ("artifact_root_dir", "artifactRootDir"),
    ):
        for key in (canonical, alias):
            value = layout.get(key)
            if isinstance(value, str) and value.strip():
                normalized[canonical] = value.strip()
                break
    return normalized


def _workspace_layout_prompt(**kwargs):
    from box_agent.session_assembly import _workspace_layout_prompt as build
    kwargs["layout"] = _normalize_workspace_layout(kwargs.get("layout"))
    return build(**kwargs)


def _workspace_payload(profile: WorkspaceProfile) -> dict[str, str]:
    return {"path": profile.path, "taskType": profile.task_type, "updatedAt": profile.updated_at}


def _goal_payload(agent: Agent) -> dict[str, Any] | None:
    return goal_payload(agent.goal)


def _goal_request_from_meta(meta: Any) -> dict[str, Any] | None:
    if not isinstance(meta, dict):
        return None

    raw_goal = meta.get("goal")
    if isinstance(raw_goal, str):
        objective = raw_goal.strip()
        return {"action": "set", "objective": objective} if objective else None
    if isinstance(raw_goal, dict):
        request = dict(raw_goal)
        if "action" not in request and isinstance(request.get("objective"), str):
            request["action"] = "set"
        return request

    raw_objective = meta.get("goal_objective")
    if isinstance(raw_objective, str) and raw_objective.strip():
        return {"action": "set", "objective": raw_objective.strip()}
    return None


def _tool_result_raw_output(
    raw_output: Any,
    result_text: str,
    policy_decision: dict[str, Any] | None,
    *,
    session_id: str | None = None,
    task_id: str | None = None,
    turn_id: str | None = None,
    workspace_dir: str | None = None,
) -> Any:
    if isinstance(raw_output, dict):
        payload = dict(raw_output)
        if payload.get("type") == "artifact":
            for key in ("abs_path", "absolute_path", "path"):
                value = payload.get(key)
                if not isinstance(value, str) or not value.strip():
                    continue
                try:
                    candidate = Path(value).expanduser()
                    if not candidate.is_absolute():
                        if workspace_dir is None:
                            continue
                        candidate = Path(workspace_dir) / candidate
                    if is_intermediate_artifact(candidate.resolve()):
                        payload["type"] = "intermediate_asset"
                    break
                except (OSError, RuntimeError, ValueError):
                    continue
            if session_id:
                payload.setdefault("session_id", session_id)
        if session_id and payload.get("file_changes_version") in (1, 2):
            payload.setdefault("session_id", session_id)
        is_artifact = payload.get("type") in ("artifact", "intermediate_asset")
        if not is_artifact and payload.get("file_changes_version") not in (1, 2):
            # A device tool can return the child turn's identity. The parent
            # turn is already carried by the ACP update metadata.
            if task_id:
                payload.setdefault("taskId", task_id)
            if turn_id:
                payload.setdefault("turnId", turn_id)
            if policy_decision is not None:
                payload.update(tool_receipt({"policy_decision": policy_decision}))
            return payload
        if task_id:
            payload.setdefault("task_id", task_id)
        if turn_id:
            payload.setdefault("turn_id", turn_id)
        if policy_decision is not None:
            payload["policy_decision"] = policy_decision
        if is_artifact:
            return artifact_output(payload)
        return tool_receipt(payload)
    if policy_decision is None:
        return result_text
    return tool_receipt({"type": "tool_result", "text": result_text, "policy_decision": policy_decision})


_DEVICE_RUNTIME_INPUT_KINDS = {"device_delegation"}
_DEVICE_INPUT_KINDS = _DEVICE_RUNTIME_INPUT_KINDS | {"device_delegation_continuation"}


def _session_busy_error(session_id: str | None, *, rebinding: bool = False) -> RequestError:
    data = {"code": "SESSION_BUSY"}
    if session_id is not None:
        data["sessionId"] = session_id
    message = (
        "This session is being created or rebound. Wait for it to finish before retrying."
        if rebinding else
        "This session already has an active task. Wait for it to finish, "
        "or cancel it and wait for cancellation to complete before retrying."
    )
    return RequestError(-32010, message, data)


def _validate_session_thinking_meta(meta: dict[str, Any]) -> None:
    try:
        if "reasoning_effort" in meta:
            if meta["reasoning_effort"] is None:
                raise ValueError("reasoning_effort must not be null")
            parse_reasoning_effort(meta["reasoning_effort"])
        if "raccoon_thinking_level" in meta:
            parse_raccoon_thinking_level(meta["raccoon_thinking_level"])
            if "reasoning_effort" in meta:
                raise ValueError("reasoning_effort and raccoon_thinking_level are mutually exclusive")
    except ValueError as exc:
        raise RequestError(-32602, "Invalid params", {"detail": str(exc)}) from exc


def _resolve_hosted_target(
    client: LLMClient, meta: dict[str, Any] | None = None, *, prompt: bool = False,
) -> tuple[LLMProvider, str, str] | None:
    """Validate a new choice and identify the endpoint allowed to forward it."""
    provider = getattr(client, "_client", None)
    gateway = getattr(client, "provider", None) == LLMProvider.OPENAI and is_raccoon_gateway(provider)
    capability = normalize_raccoon_thinking(
        getattr(provider, "raccoon_thinking_models", {}).get(client.model)
    ) if gateway else None
    unmanaged = capability is not None and capability.get("managed") is False
    # Legacy bindings can carry a saved choice from the other protocol.
    # A prompt override must be usable before replacing the active preference.
    if not gateway or unmanaged:
        if meta and "raccoon_thinking_level" in meta and (prompt or not gateway):
            raise RequestError(-32602, "Invalid params", {
                "detail": "raccoonThinkingLevel requires a hosted gateway model with managed thinking",
            })
        return None
    if prompt and meta and "reasoning_effort" in meta:
        detail = ("managed models require raccoonThinkingLevel instead of reasoningEffort"
                  if capability is not None else
                  "gateway model has no native reasoning capability entry. Use raccoonThinkingLevel")
        raise RequestError(-32602, "Invalid params", {"detail": detail})
    # Budget, routing pool and profile revision do not identify a model.
    return client.provider, client.api_base.rstrip("/"), client.model


def _session_storage_error(error: OSError, operation: str) -> RequestError:
    cause = error.__cause__ if isinstance(error.__cause__, OSError) else error
    winerror = getattr(cause, "winerror", None)
    data: dict[str, Any] = {
        "code": "SESSION_STORAGE_UNAVAILABLE",
        "operation": operation,
        "reason": (
            "access_denied"
            if winerror == ERROR_ACCESS_DENIED or (os.name != "nt" and isinstance(cause, PermissionError))
            else "io_error"
        ),
    }
    if cause.errno is not None:
        data["errno"] = cause.errno
    if winerror is not None:
        data["winerror"] = winerror
    if cause.filename and Path(cause.filename).name == ".writer.lock":
        data["resource"] = "writer_lock"
    log.warn("session/storage_unavailable", **data, error_type=type(cause).__name__)
    return RequestError(-32012, "SESSION_STORAGE_UNAVAILABLE", data)


_RECOVERY_SESSION_ID = re.compile(r"desktop-recovery-[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
_RECOVERY_PROMPT = (
    "\n\nThe previous session runtime log could not be fully restored. "
    "Use supplied conversation history for context, but verify existing "
    "artifacts and outcomes before repeating earlier actions with side effects."
)


def _session_storage_root(session_id: str) -> Path:
    root = state_path("sessions")
    if not _RECOVERY_SESSION_ID.fullmatch(session_id):
        recovered = state_path("recovered-sessions")
        return recovered if SessionLog.has_session_directory(recovered, session_id) else root
    # Older Agents stored these IDs in sessions. Keep their existing writer lock
    # and history there, including a directory whose first write is still active.
    try:
        if SessionLog.has_session_directory(root, session_id):
            return root
    except PermissionError:
        # An independently recovered session can live outside the blocked tree.
        pass
    return state_path("recovered-sessions")


@dataclass
class _SessionBinding:
    handles: tuple[str, ...]
    done: asyncio.Event = field(default_factory=asyncio.Event)


@dataclass(frozen=True)
class _PendingModel:
    """A model choice awaiting context preflight on the next ordinary prompt."""

    llm_binding: dict[str, Any]
    reasoning_effort: str | None
    raccoon_thinking_level: str | None
    thinking_enabled: bool
    hosted_level_target: tuple[LLMProvider, str, str] | None
    route_fingerprint: str | None

    def matches_model(self, binding: dict[str, Any] | None) -> bool:
        # A refreshed revision can still select the same model. Route validation
        # and explicit hosted-level forwarding check the actual endpoint separately.
        return binding is not None and all(
            binding.get(key) == self.llm_binding.get(key) for key in ("source", "profileId", "model")
        )


# Only an ordinary prompt can authorize replacing an unavailable route on wake.
_WakePrompt = tuple[dict[str, Any], Callable[["SessionState"], None]]


@dataclass(frozen=True)
class _PromptModel:
    client: LLMClient
    binding: dict[str, Any] | None
    hosted_target: tuple[LLMProvider, str, str] | None
    switch_llm: SessionBoundLLM | None = None
    summary_llm: SessionBoundLLM | None = None
    token_limit: int | None = None

    @property
    def switch_binding(self) -> dict[str, Any] | None:
        # Preference-only changes resolve the current route without rebinding.
        return self.binding if self.token_limit is not None else None


def _model_route_fingerprint(client: SessionBoundLLM | LLMClient | None) -> str | None:
    """Identify the effective provider and endpoint without retaining the URL or credentials."""
    provider = getattr(client, "provider", None)
    endpoint = getattr(client, "api_base", None)
    if not isinstance(provider, str) or not provider or not isinstance(endpoint, str):
        return None
    endpoint = endpoint.rstrip("/")
    return sha256_fingerprint((provider, endpoint)) if endpoint else None


@dataclass(frozen=True)
class _DormantSession:
    # Host-managed resumes need the committed model for compaction, but must
    # still supply fresh session parameters before any prompt can run.
    params: NewSessionRequest | None
    token_limit: int
    llm_binding: dict[str, Any] | None
    route_fingerprint: str | None
    reasoning_effort: str | None
    raccoon_thinking_level: str | None
    thinking_enabled: bool
    # None keeps device wakes disabled when reopening a replay-only session.
    device_wake_orgs: dict[str, str] | None = None
    hosted_level_target: tuple[LLMProvider, str, str] | None = None
    # A cancelled turn or failed host restore can interrupt a pending switch.
    pending_after_cancel: _PendingModel | None = None


def _expected_route(
    binding: dict[str, Any] | None, committed: SessionState | _DormantSession | None, pending: _PendingModel | None,
) -> SessionState | _DormantSession | _PendingModel | None:
    """Keep the accepted profile route across model and token budget changes."""
    if not binding or binding["source"] != "profile":
        return None

    def same_revision(saved: dict[str, Any]) -> bool:
        return (saved.get("profileId") == binding["profileId"]
                and saved.get("profileRevision") == binding["profileRevision"])

    active = committed.llm_binding if committed else None
    # Prefer a matching selection before falling back to the profile revision.
    if pending and binding == pending.llm_binding:
        return pending
    if active and same_revision(active) and binding["model"] == active["model"]:
        return committed
    if pending and same_revision(pending.llm_binding):
        return pending
    if active and same_revision(active):
        return committed
    return None


def _binding_model_key(binding: dict[str, Any]) -> tuple[str, ...]:
    """Identify the selected model independently of its token budget."""
    return binding["source"], binding.get("profileId", ""), binding.get("profileRevision", ""), binding["model"]


def _same_cloud_auto_choice(
    previous: SessionState | _PendingModel, binding: dict[str, Any] | None,
    target: tuple[LLMProvider, str, str] | None,
) -> bool:
    """Cloud binds the level before task routing picks a concrete builtin model."""
    origin = previous.hosted_level_target
    active = previous.llm_binding
    if not origin or not target or origin[:2] != target[:2] or not active or not binding:
        return False
    if active["source"] != "builtin" or binding["source"] != "builtin" or active["model"] != origin[2]:
        return False
    pool = {item["model"] for item in active.get("autoRouting", {}).get("models", ())}
    return origin[2] in pool and target[2] in pool and pool == {
        item["model"] for item in binding.get("autoRouting", {}).get("models", ())
    }


def _prompt_preferences(
    preferences: SessionState | _DormantSession | _PendingModel, meta: dict[str, Any],
    target: tuple[LLMProvider, str, str] | None, utility: bool,
) -> tuple[str | None, str | None, tuple[LLMProvider, str, str] | None, bool]:
    if "reasoning_effort" in meta or "raccoon_thinking_level" in meta:
        level = meta.get("raccoon_thinking_level")
        return meta.get("reasoning_effort"), level, target if level is not None else None, not utility
    origin = preferences.hosted_level_target
    enabled = preferences.thinking_enabled if origin is None else not utility and target is not None
    return preferences.reasoning_effort, preferences.raccoon_thinking_level, origin, enabled


@dataclass
class _SessionReplay:
    request_id: int | str | None
    stop: Event
    task: asyncio.Task[LoadSessionResponse]

    def cancel(self) -> None:
        if not self.stop.is_set() and not self.task.done():
            self.stop.set()
            self.task.cancel()


@dataclass(frozen=True)
class _ImageAttachmentContext:
    text: str
    image_content: list[dict[str, Any]] | None = field(default=None, repr=False)
    image_context_eligible: bool = True


def _prompt_image_blocks(prompt: list[Any]) -> list[dict[str, Any]]:
    """Translate standard ACP image blocks to the shared private input contract."""
    images = []
    for block in prompt:
        get = block.get if isinstance(block, dict) else lambda key, default=None: getattr(block, key, default)
        if get("type") != "image":
            continue
        data, mime_type = get("data"), get("mimeType")
        if not isinstance(data, str) or not data or mime_type not in {"image/png", "image/jpeg"}:
            raise ValueError("INVALID_ACP_IMAGE_ATTACHMENT")
        images.append({"type": "input_image", "data": data, "media_type": mime_type})
    return images


def _prompt_blocks_for_trace(prompt: list[Any]) -> list[Any]:
    """Keep attachment diagnostics without copying inline pixels to trace JSONL."""
    blocks = []
    for block in prompt:
        get = block.get if isinstance(block, dict) else lambda key, default=None: getattr(block, key, default)
        if get("type") == "image":
            data = get("data")
            blocks.append({"type": "image", "mimeType": get("mimeType"),
                           "data": {"redacted": True, "characters": len(data) if isinstance(data, str) else 0}})
        else:
            blocks.append(block)
    return blocks


@dataclass
class SessionState(AgentSession):
    """ACP metadata layered over the independent Agent session state."""

    job_registry: BackgroundJobRegistry | None = field(default=None, init=False, repr=False)
    _prompt_in_progress: bool = field(default=False, init=False, repr=False)
    _cloud_handoff_active: bool = field(default=False, init=False, repr=False)
    _prompt_finished: asyncio.Future[None] | None = field(default=None, init=False, repr=False)
    _history_edit_in_progress: bool = field(default=False, init=False, repr=False)
    _history_cancel_requested: bool = field(default=False, init=False, repr=False)
    _user_stop_requested: bool = field(default=False, init=False, repr=False)
    _prompt_turn_id: str = field(default="", init=False, repr=False)
    _last_prompt_turn_id: str = field(default="", init=False, repr=False)
    _prompt_control: RunControl | None = field(default=None, init=False, repr=False)
    _registered_task: TaskContext | None = field(default=None, init=False, repr=False)
    _prompt_task: asyncio.Task[PromptResponse] | None = field(default=None, init=False, repr=False)
    _cancelled_prompt_tasks: weakref.WeakSet[asyncio.Task] = field(
        default_factory=weakref.WeakSet, init=False, repr=False,
    )
    _retired_after_cancel: bool = field(default=False, init=False, repr=False)
    _retirement_cleanup_gate: asyncio.Future[None] | None = field(default=None, init=False, repr=False)
    _retirement_finish_resources: Callable[[], Awaitable[None]] | None = field(default=None, init=False, repr=False)
    _retirement_history_failure: object = field(default_factory=object, init=False, repr=False)
    _history_restore_failed: bool = field(default=False, init=False, repr=False)
    _mcp_apps_closing: bool = field(default=False, init=False, repr=False)
    resume_params: NewSessionRequest | None = field(default=None, repr=False)
    session_capabilities: dict[str, Any] = field(default_factory=dict, repr=False)
    host_can_resume: bool = False
    last_used: float = field(default_factory=perf_counter, init=False)
    extension_calls: int = field(default=0, init=False)
    mcp_app_calls: int = field(default=0, init=False)
    device_delegations: DeviceDelegations | None = None
    device_expert_id: str | None = None
    device_expert_session_id: str | None = None
    device_expert_device_id: str | None = None
    device_wake_task: asyncio.Task[None] | None = None
    device_wake_closed: bool = False
    device_auto_wake_enabled: bool = True
    prompt_target_turn: str = ""
    prompt_stop_requested: bool = False
    trace_writer: SessionTraceWriter | None = None
    session_mode: str | None = None
    llm_binding: dict[str, Any] | None = None
    pending_model: _PendingModel | None = None
    # Only an explicit same-pool retry may reuse this preference, never the rejected binding.
    auto_retry_preference: _PendingModel | None = None
    hosted_level_target: tuple[LLMProvider, str, str] | None = None
    inject_queue: InjectionManager = field(default_factory=InjectionManager)
    wrap_up_requested: bool = False
    connector_skill_grants: set[str] = field(default_factory=set)
    selected_connector_ids: set[str] = field(default_factory=set)
    connector_statuses: tuple[tuple[str, str, str], ...] | None = None
    connector_status_unavailable: bool = False
    utility_session: bool = False
    expert_context: ExpertSessionContext | None = None
    upstream_session_id: str = ""
    current_task_id: str = ""
    upstream_title: str = _DEFAULT_AGENT_TITLE
    auto_title_pending: bool = False
    session_title: SessionTitle | None = None
    title_delivered: bool = False
    follow_up_suggestions_enabled: bool = False
    follow_up_suggestions_task: asyncio.Task[None] | None = None
    mcp_runtime_updates_requested: bool = False

    @property
    def needs_retirement(self) -> bool:
        # A failed model request can leave the same outstanding writers as a user stop.
        control = self.run_handle._control
        return self._retired_after_cancel or (
            not self._prompt_in_progress and control is not None and control.needs_runtime_replacement
        )

    @property
    def pending_llm_binding(self) -> dict[str, Any] | None:
        return self.pending_model.llm_binding if self.pending_model else None

    @property
    def route_fingerprint(self) -> str | None:
        return _model_route_fingerprint(self.session_llm)

    def dormant_snapshot(self, *, retain_params: bool = True) -> _DormantSession:
        broker = self.device_delegations
        return _DormantSession(
            params=self.resume_params if retain_params else None,
            token_limit=self.agent.token_limit,
            llm_binding=self.llm_binding,
            route_fingerprint=self.route_fingerprint,
            reasoning_effort=self.reasoning_effort,
            raccoon_thinking_level=self.raccoon_thinking_level,
            thinking_enabled=self.thinking_enabled,
            device_wake_orgs=(broker.idle_wake_orgs()
                              if retain_params and broker is not None and self.device_auto_wake_enabled else None),
            hosted_level_target=self.hosted_level_target,
            pending_after_cancel=self.pending_model if self._retired_after_cancel else None,
        )

    def remember_thinking_preferences(self) -> None:
        """Save preferences without changing who resumes an idle session."""
        if self.resume_params is None:
            return
        meta = self.resume_params.field_meta
        meta["deep_think"] = self.thinking_enabled
        meta.pop("reasoning_effort", None)
        meta.pop("raccoon_thinking_level", None)
        if self.reasoning_effort is not None:
            meta["reasoning_effort"] = self.reasoning_effort
        if self.raccoon_thinking_level is not None:
            meta["raccoon_thinking_level"] = self.raccoon_thinking_level

    def remember_model_binding(self, *, changed: bool) -> None:
        """Snapshot the active model. Only a committed change transfers idle recovery."""
        self.remember_thinking_preferences()
        if changed:
            self.remember_binding_change(llm_binding=self.llm_binding)
        elif self.resume_params is not None:
            self.resume_params.field_meta["llm_binding"] = self.llm_binding

    def apply_prompt_connectors(
        self, selected: set[str] | None, statuses: tuple[tuple[str, str, str], ...] | None,
        unavailable: bool | None,
    ) -> None:
        if selected is not None and selected != self.selected_connector_ids:
            self.remember_binding_change(selected_connector_ids=sorted(selected))
            self.selected_connector_ids.clear()
            self.selected_connector_ids.update(selected)
        if statuses is not None:
            if statuses != self.connector_statuses or self.connector_status_unavailable:
                self.remember_binding_change(connector_statuses=[
                    {"id": key, "name": name, "status": status} for key, name, status in statuses
                ], connector_status_unavailable=False)
            self.connector_statuses = statuses
            self.connector_status_unavailable = False
        elif unavailable is not None:
            if unavailable != self.connector_status_unavailable:
                self.remember_binding_change(connector_status_unavailable=unavailable)
                if unavailable:
                    self.remember_binding_change(connector_statuses=None)
            self.connector_status_unavailable = unavailable
            if unavailable:
                self.connector_statuses = None

    def remember_binding_change(self, **values: Any) -> None:
        # Later prompts may revoke a connector or switch models after the initial
        # bind. A cold handle must not silently regain its original authority.
        if self.resume_params is not None:
            self.resume_params.field_meta.update(values)
            self.resume_params.field_meta["idle_session_resume"] = False
            self.host_can_resume = False

    async def finish_execution(self, status: str) -> None:
        task = self._registered_task
        if task is None:
            return
        try:
            await run_session_io(finish_task, self.agent.workspace_dir, task, execution_status=status)
        except Exception as exc:
            log.warn("task_registry/finish_failed", session_id=task.session_id,
                     task_id=task.task_id, error=str(exc))

    def request_cancel(self) -> None:
        super().request_cancel()
        control, task = self._prompt_control, self._prompt_task
        if control is not None:
            control.request_cancel()
        if self._prompt_in_progress and task is not None and not task.done():
            # Preparation and postprocessing also own work. This task excludes
            # the SDK handler that writes the final protocol response.
            if control is not None:
                control.retain_cleanup_task(task)
            if not self.run_handle.is_active:
                self._cancel_prompt_task(task)

    def _cancel_prompt_task(self, task: asyncio.Task) -> None:
        if not task.done() and task not in self._cancelled_prompt_tasks:
            self._cancelled_prompt_tasks.add(task)
            if self._prompt_control is not None:
                self._prompt_control.cancel_task(task)
            else:
                task.cancel()

    async def aclose(self) -> None:
        self.device_wake_closed = True
        prompt = self._prompt_task
        if prompt is not None and prompt is not asyncio.current_task():
            if not prompt.done():
                self.request_cancel()
                self._cancel_prompt_task(prompt)
                done, _ = await asyncio.wait((prompt,), timeout=5)
                if not done:
                    raise TimeoutError("ACP prompt execution has not stopped")
            if not prompt.cancelled():
                prompt.exception()
            if self._prompt_task is prompt:
                self._prompt_task = None
        task = self.follow_up_suggestions_task
        if task is not None:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            self.follow_up_suggestions_task = None
        if self.device_wake_task is not None:
            self.device_wake_task.cancel()
            await asyncio.gather(self.device_wake_task, return_exceptions=True)
        if self.device_delegations is not None:
            await self.device_delegations.aclose()
        await super().aclose()


@dataclass
class _RetiredCleanup:
    state: SessionState | None
    identity: tuple[str, str]
    retire: Callable[[], Awaitable[None]] | None = None
    retry: Callable[[], Awaitable[None]] | None = None
    retirement: asyncio.Task[None] | None = None
    requested_attempt: asyncio.Task[None] | None = None
    retired: bool = False
    complete: bool = False
    settled: asyncio.Event = field(default_factory=asyncio.Event)


_prompt_owner: ContextVar[tuple[str, SessionState, str] | None] = ContextVar(
    "acp_prompt_owner", default=None,
)


_CONTEXT_SUMMARY_MAX_OUTPUT_TOKENS = SMALL_TASK_MAX_OUTPUT_TOKENS
_TITLE_MAX_OUTPUT_TOKENS = TITLE_MAX_OUTPUT_TOKENS
_CONNECTOR_ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_CONNECTOR_STATUS_VALUES = frozenset({"connected", "disconnected"})
_MAX_CONNECTOR_STATUSES = 256
_CANCELLED_CLEANUP_RETRY_DELAYS = (1, 2, 4)


def _connector_ids_from_meta(meta: Any) -> set[str] | None:
    """Read the host's per-conversation connector selection without guessing IDs."""
    if not isinstance(meta, dict):
        return None
    marker = meta.get("selected_connector_ids")
    if marker is None:
        return None
    if not isinstance(marker, list):
        raise ValueError("selected_connector_ids must be an array")
    selected: set[str] = set()
    for raw in marker:
        if not isinstance(raw, str):
            raise ValueError("selected_connector_ids must contain strings")
        connector_id = raw.strip().lower()
        if not _CONNECTOR_ID_PATTERN.fullmatch(connector_id):
            raise ValueError("selected_connector_ids contains an invalid connector id")
        selected.add(connector_id)
    return selected


def _connector_statuses_from_meta(
    meta: Any,
) -> tuple[tuple[str, str, str], ...] | None:
    """Read the host's complete connector catalog snapshot for one turn."""
    if not isinstance(meta, dict):
        return None
    marker = meta.get("connector_statuses")
    if marker is None:
        return None
    if not isinstance(marker, list):
        raise ValueError("connector_statuses must be an array")
    if len(marker) > _MAX_CONNECTOR_STATUSES:
        raise ValueError("connector_statuses contains too many entries")

    statuses: list[tuple[str, str, str]] = []
    seen: set[str] = set()
    for raw in marker:
        if not isinstance(raw, dict):
            raise ValueError("connector_statuses entries must be objects")
        raw_id = raw.get("id")
        raw_name = raw.get("name")
        raw_status = raw.get("status")
        if not isinstance(raw_id, str):
            raise ValueError("connector_statuses id must be a string")
        connector_id = raw_id.strip().lower()
        if not _CONNECTOR_ID_PATTERN.fullmatch(connector_id):
            raise ValueError("connector_statuses contains an invalid connector id")
        if connector_id in seen:
            raise ValueError("connector_statuses contains a duplicate connector id")
        if (
            not isinstance(raw_name, str)
            or not raw_name.strip()
            or len(raw_name.strip()) > 128
            or any(character in raw_name for character in "\r\n")
        ):
            raise ValueError("connector_statuses contains an invalid connector name")
        if not isinstance(raw_status, str) or raw_status not in _CONNECTOR_STATUS_VALUES:
            raise ValueError("connector_statuses contains an invalid status")
        seen.add(connector_id)
        statuses.append((connector_id, raw_name.strip(), raw_status))
    return tuple(statuses)


def _connector_status_unavailable_from_meta(meta: Any) -> bool | None:
    """Read the host signal that the connector snapshot could not be refreshed."""
    if not isinstance(meta, dict):
        return None
    marker = meta.get("connector_status_unavailable")
    if marker is None:
        return None
    if not isinstance(marker, bool):
        raise ValueError("connector_status_unavailable must be a boolean")
    return marker


def _connector_server_statuses() -> dict[str, list[tuple[str, str, str]]]:
    """Return the current connector runtime state keyed by canonical connector ID."""
    statuses_by_connector: dict[str, list[tuple[str, str, str]]] = {}
    expected_by_connector = get_mcp_connector_server_names()
    for status in get_mcp_status():
        if status.get("owner") != "connector":
            continue
        connector_id = status.get("connectorId")
        if isinstance(connector_id, str) and connector_id:
            server_name = str(status.get("name") or connector_id)
            if server_name not in expected_by_connector.get(connector_id, ()):
                continue
            connector_name = status.get("connectorName")
            statuses_by_connector.setdefault(connector_id, []).append(
                (
                    str(status.get("name") or connector_id),
                    connector_name.strip()
                    if isinstance(connector_name, str) and connector_name.strip()
                    else connector_id,
                    str(status.get("state") or "disconnected"),
                )
            )
    return statuses_by_connector


def _connected_connector_ids(selected_connector_ids: set[str]) -> frozenset[str]:
    statuses_by_connector = _connector_server_statuses()
    expected_by_connector = get_mcp_connector_server_names()
    return frozenset(
        connector_id
        for connector_id in selected_connector_ids
        if (expected := expected_by_connector.get(connector_id))
        and (statuses := statuses_by_connector.get(connector_id))
        and expected == {server_name for server_name, _, _ in statuses}
        and all(state == "connected" for _, _, state in statuses)
    )


def _connector_skill_is_available(skill: Any, selected_connector_ids: set[str], discovery=None) -> bool:
    """Gate new connector-Skill recognition without removing already loaded guidance."""
    if getattr(skill, "source", None) != "connector":
        return True
    if discovery is not None:
        owner_id = getattr(skill, "owner_id", None)
        if not discovery.permitted(owner_id):
            return False
        entry = discovery.entries[owner_id]
        if entry["kind"] == "cli":
            # The host manifest lists the original name, without local selector qualification.
            declared = getattr(skill, "declared_skill", None) or skill
            return declared.name in entry["skills"] and not getattr(skill, "disabled", False)
    return getattr(skill, "owner_id", None) in _connected_connector_ids(
        selected_connector_ids
    )


def _connector_skill_is_granted(skill: Any, connector_skill_grants: set[str], discovery=None) -> bool:
    """Keep selector grants; a selected ready CLI also permits its verified methods."""
    if getattr(skill, "source", None) != "connector" or getattr(skill, "name", None) in connector_skill_grants:
        return True
    if discovery is not None:
        entry = discovery.entries.get(getattr(skill, "owner_id", None), {})
        return entry.get("kind") == "cli" and _connector_skill_is_available(skill, set(), discovery)
    return False


_UNAVAILABLE_CONNECTOR_STATUS = (
    "<connector-status>\n"
    "status: unavailable\n"
    "连接器状态读取失败，请勿沿用之前轮次的连接状态。\n"
    "</connector-status>"
)


def _connector_status_context(
    selected_connector_ids: set[str],
    connector_statuses: tuple[tuple[str, str, str], ...] | None = None,
    connector_status_unavailable: bool = False,
) -> str:
    """Render connector-level state; individual MCP server health stays internal."""
    if connector_status_unavailable:
        return _UNAVAILABLE_CONNECTOR_STATUS
    lines = ["<connector-status>"]
    if connector_statuses is not None:
        lines.extend(
            f"{connector_id} {connector_name}: {status}"
            for connector_id, connector_name, status in sorted(connector_statuses)
        )
        lines.append("</connector-status>")
        return "\n".join(lines)

    statuses_by_connector = _connector_server_statuses()
    expected_by_connector = get_mcp_connector_server_names()

    for connector_id in sorted(selected_connector_ids):
        statuses = statuses_by_connector.get(connector_id, [])
        if not statuses:
            lines.append(f"{connector_id}: disconnected")
            continue
        connector_name = sorted(statuses)[0][1]
        expected = expected_by_connector.get(connector_id, frozenset())
        overall_state = (
            "connected"
            if expected
            and expected == {server_name for server_name, _, _ in statuses}
            and all(state == "connected" for _, _, state in statuses)
            else "disconnected"
        )
        lines.append(f"{connector_id} {connector_name}: {overall_state}")
    if len(lines) == 1:
        lines.append("none: selected")
    lines.append("</connector-status>")
    return "\n".join(lines)


def _bind_user_source_text(state: SessionState, user_request: str) -> None:
    state.source_text = bind_user_source_text(
        state.agent.tools, state.source_text, user_request
    )


def _restored_turn_state(
    store: SessionLog, stop: Event | None = None,
) -> tuple[str, dict[str, Any] | None]:
    """Rebuild input provenance and pending consent from the active history."""
    def checkpoint() -> None:
        if stop is not None and stop.is_set():
            raise asyncio.CancelledError

    events = store._active_events(checkpoint=checkpoint)
    user_inputs = set()
    pending = None
    bound = False
    awaiting_input = True
    for event in events:
        checkpoint()
        kind, data = event["type"], event["data"]
        if kind == "turn/binding":
            bound, awaiting_input = True, True
        elif kind == "turn/end" and bound:
            awaiting_input = False
            if "pending_plan_approval" in data:
                pending = data["pending_plan_approval"]
        elif (kind == "user/message" and data.get("source", "user") == "user"
              and event.get("surfaceOp") == "append" and not data.get("surfaceDerived")):
            if not bound or awaiting_input:
                user_inputs.add(event["seq"])
                if bound:
                    awaiting_input = False

    source = ""
    for seq, message, _ in store.history_messages(events=events, checkpoint=checkpoint):
        checkpoint()
        if seq not in user_inputs:
            continue
        facts = message.input_facts
        if facts and isinstance(facts.get("policy", {}).get("local_reply"), str):
            continue
        context = facts.get("context", {}) if facts else {}
        text = ("\n".join(block["text"] for block in facts["blocks"] if block["type"] == "text")
                if facts else message.content if isinstance(message.content, str) else "")
        if "input_context" in context:
            text = original_request(text, context)
        elif source.strip():
            text = _latest_user_request_for_plan_detection(text)
        else:
            text = _user_source_text_for_binding(text)
        source = bind_user_source_text({}, source, text)
    return source, pending


def _restored_user_source_text(store: SessionLog, stop: Event | None = None) -> str:
    return _restored_turn_state(store, stop)[0]


def _preview_input_grants(
    state: SessionState, meta: dict,
) -> tuple[PermissionEngine | None, GrantStore | None]:
    """Validate links against the proposed snapshot before accepting an input."""
    engine = state.permission_engine
    if "attachment_file_grants" not in meta or not state.grant_store:
        return engine, None
    preview = state.grant_store.preview_attachment_files(meta["attachment_file_grants"])
    return engine.with_attachment_grants(preview) if engine else None, preview


class BoxACPAgent:
    """Minimal ACP adapter wrapping the existing Agent runtime."""

    _MAX_IDLE_SESSIONS = 8
    # Keep the original send in flight through transient host stalls. Cancelling
    # and resending could duplicate bytes already accepted by the stdout pipe.
    _SESSION_UPDATE_SLOW_SECONDS: float = 15.0
    _SESSION_UPDATE_TIMEOUT_SECONDS: float = RunDeliveryOptions().congestion_timeout_seconds
    _CANCEL_REPLY_GRACE_SECONDS: float = 5.0
    _SESSION_PROGRESS_TIMEOUT_SECONDS: float = 1.0
    # After a best-effort progress send times out, skip display-only progress
    # for this long, then probe again so one host hiccup does not silence the
    # rest of a long run.
    _SESSION_PROGRESS_RETRY_SECONDS: float = 10.0

    def __init__(
        self,
        conn: AgentSideConnection,
        config: Config,
        llm: LLMClient,
        base_tools: list,
        system_prompt: str,
        memory_manager: MemoryManager | None = None,
        hooks: list | None = None,
        skill_loader: Any | None = None,
        mcp_task: asyncio.Task | None = None,
        skill_task: asyncio.Task | None = None,
        *,
        lite_llm: LLMClient | None = None,
    ):
        self._conn = conn
        self._mcp_status_notice: asyncio.Task[None] | None = None
        self._mcp_status_dirty = False
        from box_agent.session_import_jobs import HistoryImportJobs
        self._history_imports = HistoryImportJobs(self._notify_history_import_progress)
        self._plugin_runtime = create_application_runtime()
        try:
            self._experience_defaults = self_evolve_defaults(config)
        except ValueError:
            # A legacy or invalid optional namespace must not prevent ACP startup.
            log.warn("self_evolve/config_unavailable", message="Ignoring invalid plugins.self_evolve settings")
            self._experience_defaults = None
            plugins = {name: value for name, value in config.plugins.items() if name != "self_evolve"}
            config = config.model_copy(update={"plugins": plugins})
        self._config = config
        self._llm = llm
        self._default_llm_binding: dict[str, Any] | None = None
        self._memory_bootstrap_task: asyncio.Task | None = None
        self._lite_llm = lite_llm or llm
        self._base_tools = base_tools
        self._system_prompt = system_prompt
        self._agent_identity: AgentIdentity | None = None
        self._input_policy: InputPolicy | None = None
        self._sessions: dict[str, SessionState] = {}
        self._retirements: dict[str, asyncio.Task[None]] = {}
        self._cancelled_session_cleanup: set[asyncio.Task[None]] = set()
        self._cancelled_resource_tasks: set[asyncio.Task] = set()
        self._retired_cleanups: dict[tuple[str, str], _RetiredCleanup] = {}
        self._failed_cancelled_cleanup: dict[int, Any] = {}
        self._cancelled_cleanup_retries: dict[int, asyncio.Task[None]] = {}
        # Legacy callers can continue using an issued handle directly. Only the
        # original connection-scoped binding survives eviction, never the Agent,
        # log, tool instances or conversation history. Desktop owns its own binding.
        self._dormant: dict[str, _DormantSession] = {}
        self._waking_prompts: dict[str, tuple[str, asyncio.Event]] = {}
        from .mcp_apps import McpAppsACP
        self._mcp_apps = McpAppsACP(self._sessions, self._notify_mcp_status_changed)
        # Background services belong to a product session within this adapter,
        # not its replaceable ACP handle. No per-session owner cache is needed.
        self._process_owner_namespace = uuid4()
        self._job_registries: dict[str, BackgroundJobRegistry] = {}
        self._session_bindings_in_progress: dict[str, _SessionBinding] = {}
        self._session_creation_tasks: set[asyncio.Task[Any]] = set()
        self._session_title_tasks: dict[str, asyncio.Task[None]] = {}
        self._session_replays: dict[str, _SessionReplay] = {}
        self._closing = False
        self._close_lock = asyncio.Lock()
        self._device_delegation_receiver = False
        self._device_approval_relay = False
        self._client_info: ClientInfo | None = None
        self._memory = memory_manager
        self._hooks = hooks
        self._skill_loader = skill_loader
        self._base_mcp_fallback_tools: dict[str, Any] = {}
        self._mcp_controller = MCPRuntimeController(
            base_tools=self._base_tools,
            base_fallback_tools=self._base_mcp_fallback_tools,
            session_registries=lambda: (
                (state.agent.tools, state.mcp_fallback_tools)
                for state in self._sessions.values()
                if not state.utility_session
            ),
        )
        self._mcp_cloud_probe: tuple[dict[str, str], asyncio.Task] | None = None
        self._mcp_task = mcp_task  # background MCP discovery; awaited on first prompt
        self._mcp_loaded = mcp_task is None  # True once the live catalog is ready
        # Guards against re-scheduling the deferred finalize task on subsequent
        # prompts while the first one is still awaiting the background load.
        # Distinct from `_mcp_loaded` — see `_ensure_mcp_loaded` for why.
        self._mcp_finalize_scheduled = False
        self._mcp_finalize_task = None
        # Background skill discovery: awaited before the first turn's
        # SkillSelector runs. See `_ensure_skills_loaded`. When None,
        # discovery ran inline in initialize_base_tools (CLI path only —
        # ACP always defers).
        self._skill_task = skill_task
        self._skills_loaded = skill_task is None

    async def aclose(self) -> None:
        """Release sessions and application plugins, retaining interrupted owners."""
        self._closing = True
        async with self._close_lock:
            if self._mcp_status_notice is not None:
                self._mcp_status_notice.cancel()
                await asyncio.gather(self._mcp_status_notice, return_exceptions=True)
            retries = tuple(self._cancelled_cleanup_retries.values())
            for task in retries:
                task.cancel()
            await asyncio.gather(*retries, return_exceptions=True)
            self._cancelled_cleanup_retries.clear()
            retirements = set(self._retirements.values()) | {
                record.retirement for record in self._retired_cleanups.values()
                if record.retirement is not None
            }
            if retirements:
                _, unfinished = await asyncio.wait(retirements, timeout=5)
                if unfinished:
                    log.warn("session/cancel_retirement_shutdown_unconfirmed", count=len(unfinished))
            # Retired runtimes are no longer in _sessions. Retry their failed
            # cleanup independently; they must not become unowned on failure.
            retrying = [asyncio.create_task(retry()) for retry in self._failed_cancelled_cleanup.values()]
            if retrying:
                await asyncio.wait(retrying, timeout=5)
                for task in retrying:
                    self._cancelled_session_cleanup.add(task)
                    def finished_retry(done: asyncio.Task) -> None:
                        self._cancelled_session_cleanup.discard(done)
                        if not done.cancelled():
                            done.exception()
                    task.add_done_callback(finished_retry)
            self._dormant.clear()
            await self._history_imports.aclose()
            await self._mcp_apps.close()
            try:
                await self._close_sessions()
            finally:
                owned = tuple(self._cancelled_session_cleanup | self._cancelled_resource_tasks)
                if owned:
                    done, pending = await asyncio.wait(owned, timeout=5)
                    for task in pending:
                        task.cancel()
                    if pending:
                        cancelled, pending = await asyncio.wait(pending, timeout=1)
                        done |= cancelled
                    for task in done:
                        if not task.cancelled():
                            task.exception()
                    if pending:
                        log.warn("session/cancel_cleanup_shutdown_unconfirmed", count=len(pending))

    async def _close_sessions(self) -> None:
        # A creation/rebind can own a close lock or an unpublished plugin session.
        # Settle it before taking a snapshot of sessions to avoid both waiting on
        # an initializer and racing its removal of a retired handle. These are
        # adapter-owned tasks, not SDK request tasks that may still send replies.
        replays = tuple(self._session_replays.values())
        for replay in replays:
            replay.cancel()
        creating = tuple(self._session_creation_tasks)
        for task in creating:
            task.cancel()
        await asyncio.gather(*creating, *(r.task for r in replays), return_exceptions=True)
        titles = tuple(self._session_title_tasks.values())
        for task in titles:
            task.cancel()
        await asyncio.gather(*titles, return_exceptions=True)
        errors = []
        if self._memory_bootstrap_task is not None:
            self._memory_bootstrap_task.cancel()
            await asyncio.gather(self._memory_bootstrap_task, return_exceptions=True)
        for handle, state in list(self._sessions.items()):
            try:
                await state.aclose()
            except BaseException as error:
                errors.append(error)
            if state._closed:
                self._detach_jobs(state)
                if state.agent.session_log is not None:
                    await run_session_write(state.agent.session_log, state.agent.session_log.close)
                self._sessions.pop(handle, None)
        if self._mcp_finalize_task is not None:
            self._mcp_finalize_task.cancel()
            await asyncio.gather(self._mcp_finalize_task, return_exceptions=True)
            self._mcp_finalize_task = None
        try:
            await self._plugin_runtime.aclose()
        except BaseException as error:
            errors.append(error)
        if len(errors) == 1:
            raise errors[0]
        if errors:
            from box_agent.session_assembly import combine_cleanup_errors

            raise combine_cleanup_errors(errors)

    def _require_accepting_requests(self) -> None:
        if self._closing:
            raise RequestError(
                -32000, "The agent is shutting down and cannot accept new tasks.",
                {"code": "AGENT_CLOSING"},
            )

    def _llm_for_binding(
        self, binding: dict[str, Any] | None, *, allow_revision_recovery: bool = True,
    ) -> LLMClient:
        if binding is None:
            binding = self._default_llm_binding
        if binding is None:
            return self._llm
        if binding.get("source") == "profile":
            return client_for_model_profile(
                binding, fallback_client=self._llm, allow_revision_recovery=allow_revision_recovery,
            )
        clone_for_model = getattr(self._llm, "for_model", None)
        if not callable(clone_for_model):
            raise ValueError("configured LLM client does not support session model binding")
        return clone_for_model(
            binding["model"],
            max_output_tokens=binding.get("maxTokens"),
        )

    async def _resolve_session_client(
        self, binding: dict[str, Any] | None, *,
        existing_session: bool,
        expected_route: SessionState | _DormantSession | _PendingModel | None = None,
    ) -> LLMClient:
        if not binding or binding["source"] != "profile":
            return self._llm_for_binding(binding)
        # A new selection within a known session has no trusted route for a fallback.
        # First binds (including old logs after restart) keep legacy profile recovery.
        try:
            client = await run_session_io(
                self._llm_for_binding, binding,
                allow_revision_recovery=not existing_session or expected_route is not None,
            )
        except ModelProfileUnavailable as exc:
            if not existing_session:
                raise
            raise RequestError(-32602, "Invalid params", {"detail": str(exc)}) from exc
        if expected_route is not None:
            fingerprint = expected_route.route_fingerprint
            if fingerprint is None or fingerprint != _model_route_fingerprint(client):
                # Profile lookups own their transport. Builtin views share the process client.
                await client.aclose()
                raise RequestError(-32602, "Invalid params", {
                    "detail": "Model route changed. Supply llmBinding with an updated profileRevision.",
                })
            if (
                isinstance(expected_route, _PendingModel)
                and hasattr(client, "recovered_profile_context_window")
                and client.recovered_profile_context_window is None
            ):
                await client.aclose()
                raise RequestError(-32602, "Invalid params", {
                    "detail": "Cannot verify the pending model window. Supply llmBinding with an updated profileRevision.",
                })
        return client

    async def _reopen_committed_client(self, sleeping: _DormantSession) -> LLMClient | None:
        """An unavailable profile cannot serve history, even for compaction."""
        profile = (sleeping.llm_binding or {}).get("source") == "profile"
        client = None
        try:
            client = await self._resolve_session_client(
                sleeping.llm_binding, existing_session=True, expected_route=sleeping,
            )
            # A rotated profile can keep its endpoint but lose the budget needed
            # to resume a cancelled switch. Use the verified target in that case.
            if profile and sleeping.pending_after_cancel is not None:
                window, output = self._context_capabilities_for_binding(sleeping.llm_binding, llm=client)
                if derive_context_token_limit(window, output) < sleeping.token_limit:
                    raise ValueError("Previous profile input budget decreased")
            return client
        except (ValueError, RequestError) as exc:
            if not profile:
                raise
            if client is not None:
                await client.aclose()
            log.info("session/previous_profile_unavailable", error_type=type(exc).__name__)
            return None

    def _config_for_session(self, state: SessionState) -> Config:
        """Bind adapter defaults once for legacy states wrapping an Agent."""

        if state.config is None:
            state.config = self._config
        return state.config

    def _context_capabilities_for_binding(
        self,
        binding: dict[str, Any] | None,
        *,
        config: Config | None = None,
        llm: Any | None = None,
    ) -> tuple[int, int]:
        """Use the binding's explicit window or resolve a known model fallback."""

        config = config if config is not None else self._config
        binding = binding or {}
        context_window = binding.get("contextWindow")
        if context_window is None:
            model = binding.get("model")
            configured_models = {config.llm.model, getattr(self._llm, "model", None)}
            windows = []
            if model is None or (binding.get("source") == "builtin" and model in configured_models):
                windows.append(config.llm.context_window)
            window = getattr(llm, "context_window", None)
            if type(window) is int and window > 0:
                windows.append(window)
            for candidate in binding.get("autoRouting", {}).get("models", ()):
                if candidate.get("model") == model:
                    window = candidate.get("contextWindow")
                    if type(window) is int and window > 0:
                        windows.append(window)
            if not windows and model not in configured_models:
                raise ValueError("llm_binding.contextWindow is required for the selected model")
            context_window = min(windows, default=config.llm.context_window)
        # A frozen host binding may predate a smaller window on the same route.
        recovered_window = getattr(llm, "recovered_profile_context_window", None)
        if recovered_window is not None:
            context_window = min(context_window, recovered_window)
        output_limits = [value for value in (
            binding.get("maxTokens"), getattr(llm, "max_output_tokens", None),
        ) if type(value) is int and value > 0]
        max_output_tokens = max(output_limits) if output_limits else config.llm.max_output_tokens
        recovered_output = getattr(llm, "recovered_profile_max_output_tokens", None)
        if recovered_output is not None:
            max_output_tokens = min(max_output_tokens, recovered_output)
        return context_window, max_output_tokens

    def _summary_llm_for_session(
        self,
        *,
        session_llm: SessionBoundLLM,
        session_id: str,
        title: str,
        client_info: ClientInfo | None,
        required_input_tokens: int | None = None,
    ) -> SessionBoundLLM:
        """Return a session-routed, output-bounded client for compaction."""

        summary_client, diagnostic = resolve_model_client(
            session_llm,
            task="总结压缩会话上下文，保留关键事实与执行状态",
            strategy="utility",
            max_output_tokens_cap=_CONTEXT_SUMMARY_MAX_OUTPUT_TOKENS,
            task_tags=("summary",),
            required_ability_level=1,
            estimated_input_tokens=required_input_tokens,
        )
        bound = (
            summary_client
            if isinstance(summary_client, SessionBoundLLM)
            else SessionBoundLLM(summary_client)
        )
        bound.set_request_context(
            session_id=session_id,
            title=title,
            call_kind="context_summary",
            client_info=client_info,
        )
        log.info(
            "context_summary/model_routing",
            session_id=session_id,
            model=str(getattr(bound, "model", "") or ""),
            routing=diagnostic,
        )
        return bound

    def _utility_llm_for_meta(self, meta: dict[str, Any], session_id: str = "") -> SessionBoundLLM:
        """Resolve the session/manual binding carried by a utility request."""

        binding = _normalize_llm_binding(meta)
        state = self._sessions.get(session_id) if session_id else None
        if binding is None and state is not None and state.session_llm is not None:
            return state.session_llm

        binding = binding or self._default_llm_binding
        bound = SessionBoundLLM(self._llm_for_binding(binding))
        bound.set_auto_model_candidates(
            (binding or {}).get("autoRouting", {}).get("models", [])
        )
        return bound

    def _set_agent_system_prompt(self, agent: Agent, system_prompt: str) -> None:
        """Update all live holders of the current system prompt."""
        agent.set_system_prompt(system_prompt, preserve_child_prompt=True)

    def _sync_cache_fingerprint_context(self, state: SessionState) -> None:
        sync_skill_cache_fingerprint_context(
            state.agent.cache_fingerprint_context,
            matched_skill_names=(
                state.skill_selector.matched_skill_names
                if state.skill_selector is not None
                else None
            ),
            preloaded_skill_names=state.preloaded_skill_names,
        )

    def _log_cache_fingerprint(
        self,
        session_id: str,
        fingerprint: dict[str, Any],
    ) -> None:
        log.info(
            "llm/cache_fingerprint",
            session_id=session_id,
            system_prompt_hash=fingerprint.get("system_prompt_hash"),
            system_prompt_chars=fingerprint.get("system_prompt_chars"),
            tool_schema_hash=fingerprint.get("tool_schema_hash"),
            tool_names_hash=fingerprint.get("tool_names_hash"),
            tool_count=fingerprint.get("tool_count"),
            mcp_tool_schema_hash=fingerprint.get("mcp_tool_schema_hash"),
            mcp_tool_count=fingerprint.get("mcp_tool_count"),
            mcp_tool_names_hash=fingerprint.get("mcp_tool_names_hash"),
            filtered_skill_names_hash=fingerprint.get("filtered_skill_names_hash"),
            filtered_skill_count=fingerprint.get("filtered_skill_count"),
            preloaded_skill_names_hash=fingerprint.get("preloaded_skill_names_hash"),
            preloaded_skill_count=fingerprint.get("preloaded_skill_count"),
            filtered_skills=",".join(fingerprint.get("filtered_skill_names") or []),
            preloaded_skills=",".join(fingerprint.get("preloaded_skill_names") or []),
        )

    async def _ensure_mcp_loaded(self) -> None:
        """Finalize startup MCP discovery on the first prompt.

        If the background task is already done, finalize immediately (zero wait).
        If it is still running, fire a background finalize task and proceed
        without blocking. Deferred mode keeps discovered tools catalog-only;
        legacy eager mode additionally merges them into stable agent registries.
        """
        if self._mcp_loaded:
            return
        if self._mcp_task is None:
            self._mcp_loaded = True
            return
        if not self._mcp_task.done():
            # Don't block the prompt; finalize discovery in background when ready.
            # NOTE: do NOT flip _mcp_loaded here — the finalize task needs it
            # to stay False so it can actually merge when the load completes.
            # We use a separate scheduled flag to prevent re-arming on later
            # prompts that also arrive before the load returns.
            if not self._mcp_finalize_scheduled:
                self._mcp_finalize_scheduled = True
                self._mcp_finalize_task = asyncio.create_task(self._finalize_mcp_load(), name="mcp-finalize")
            return
        mcp_tools = await await_mcp_tools(self._mcp_task)
        if not self._config.tools.mcp.deferred_loading_enabled:
            mcp_tools = self._sync_current_mcp_registries()
        self._mcp_loaded = True
        log.info("mcp/ready", count=len(mcp_tools))

    def _sync_mcp_registries(self, mcp_tools: list[Any]) -> None:
        """Apply the shared MCP catalog to base and live session registries."""
        # Keep legacy monkeypatch/reassignment of these ACP attributes visible
        # to the controller before each reconciliation.
        self._mcp_controller.base_tools = self._base_tools
        self._mcp_controller.base_fallback_tools = self._base_mcp_fallback_tools
        self._mcp_controller.base_sync = sync_mcp_tool_list
        self._mcp_controller.session_sync = sync_mcp_tools
        self._mcp_controller.reconcile(mcp_tools)

    def _sync_current_mcp_registries(self) -> list[Any]:
        # Hot reconciliation can supersede the startup task's cached result.
        from box_agent.tools.mcp_loader import get_all_mcp_tools

        mcp_tools = get_all_mcp_tools()
        self._sync_mcp_registries(mcp_tools)
        return mcp_tools

    def _notify_mcp_status_changed(self) -> None:
        if not self._config.tools.mcp.deferred_loading_enabled:
            self._sync_current_mcp_registries()
        notify = getattr(self._conn, "ext_notification", None)
        if notify is None or self._closing:
            return
        self._mcp_status_dirty = True
        if self._mcp_status_notice is not None and not self._mcp_status_notice.done():
            return

        async def publish() -> None:
            # Notification latency is independent of the card's recovery deadline.
            while self._mcp_status_dirty and not self._closing:
                self._mcp_status_dirty = False
                try:
                    await asyncio.wait_for(notify("mcp/status_changed", {}), timeout=1)
                except Exception as exc:
                    log.warn("mcp/status_notification_failed", error_type=type(exc).__name__)

        self._mcp_status_notice = asyncio.create_task(publish(), name="mcp-status-notice")

    async def _finalize_mcp_load(self) -> None:
        """Background drain of the MCP task after the prompt has already started."""
        if self._mcp_loaded or self._mcp_task is None:
            return
        mcp_tools = await await_mcp_tools(self._mcp_task)
        if self._mcp_loaded:
            return
        if not self._config.tools.mcp.deferred_loading_enabled:
            mcp_tools = self._sync_current_mcp_registries()
        self._mcp_loaded = True
        log.info("mcp/ready", count=len(mcp_tools), source="deferred")
        injected = self._inject_mcp_runtime_update(
            name="catalog",
            state="ready",
            tool_count=len(mcp_tools),
            always_load_count=sum(
                bool(getattr(tool, "mcp_always_load", False))
                for tool in mcp_tools
            ),
        )
        if injected:
            log.info("mcp/catalog_ready_injected", sessions=injected)

    async def _ensure_skills_loaded(self) -> None:
        """Await the background skill-discovery task before it's needed.

        SkillSelector runs at newSession + first-turn boundary; both call
        this. The task normally finishes long before then (skill parse ~ tens
        of ms per skill, agent startup is dominated by LLM cold-connect), but
        under a large / broken skills directory we still want to guarantee
        the catalog is present before the model sees the sentinel — the
        alternative is an empty ``## Available Skills`` block on turn 1.
        """
        if self._skills_loaded:
            return
        # wait() detaches a cancelled waiter without cancelling server-owned
        # discovery or leaving a per-request wrapper task behind.
        if self._skill_task is not None and not self._skill_task.done():
            await asyncio.wait((self._skill_task,))
        await await_skill_discovery(self._skill_task)
        self._skills_loaded = True

    def _skills_meta(self) -> list[dict] | None:
        """Return current skills metadata for ACP _meta payload, reloading if changed.

        Returns ``None`` (rather than an empty list) while background
        discovery is still running so the initialize RPC never blocks on
        skill parsing. Hosts that need the catalog can read
        ``session/new._meta.skills`` — by newSession time the task has been
        awaited via ``_ensure_skills_loaded``.
        """
        if not self._skill_loader:
            return None
        if not self._skills_loaded:
            return None
        try:
            return self._skill_loader.list_skills_metadata(include_connector=False)
        except Exception as exc:
            log.warn("skills/meta_error", message=f"Failed to build skills metadata: {exc}")
            return None

    def _start_memory_bootstrap(self) -> None:
        """Wait for the host model binding before any background model calls."""
        if not uses_local_memory(self._memory) or self._memory_bootstrap_task is not None:
            return
        memory_llm = self._utility_llm_for_meta({})
        bootstrap_id = f"local-agent-memory-{uuid4()}"
        memory_llm.set_request_context(
            session_id=bootstrap_id, turn_id=bootstrap_id,
            title="本地 Agent 记忆维护", client_info=self._client_info,
        )

        owns_client = (self._default_llm_binding or {}).get("source") == "profile"

        async def bootstrap() -> None:
            try:
                try:
                    if memory_identity(self._config.agent.memory_tenant_id, self._config.agent.memory_user_id) == ("default", "default"):
                        await self._memory.import_openclaw(memory_llm)
                except Exception:
                    log.warn("server/start", message="OpenClaw import failed (non-fatal)")
                if self._config.agent.memory_maintainer_enabled:
                    from box_agent.memory_maintainer import MemoryMaintainer

                    try:
                        await MemoryMaintainer(
                            self._memory, self._config.agent, llm=memory_llm,
                        ).run_if_due()
                    except Exception:
                        log.warn("server/start", message="Memory maintainer failed (non-fatal)")
            finally:
                if owns_client:
                    await memory_llm.aclose()

        self._memory_bootstrap_task = asyncio.create_task(bootstrap(), name="memory-bootstrap")

    @_with_request_org
    async def initialize(
        self, protocol_version: int, client_capabilities: Any = None,
        client_info: Implementation | None = None, **meta: Any,
    ) -> InitializeResponse:
        meta = request_metadata(meta)
        log.info("initialize", message="ACP initialize request received")
        receiver = meta.get("deviceDelegationReceiver")
        self._device_approval_relay = meta.get("deviceApprovalRelay") is True
        self._device_delegation_receiver = (
            isinstance(receiver, dict) and type(receiver.get("version")) is int
            and receiver["version"] == 1
        )
        if isinstance(meta, dict):
            self._client_info = ClientInfo.from_meta(meta.get("host_client_info"))
        self._agent_identity = normalize_agent_identity(meta.get("agent_identity"))
        self._input_policy = normalize_input_policy(meta.get("input_policy"))
        if meta.get("input_policy") is not None and self._input_policy is None:
            log.warn("initialize/input_policy", message="Ignoring invalid optional input_policy metadata")
        self._default_llm_binding = _normalize_llm_binding(meta)
        self._start_memory_bootstrap()
        kwargs: dict[str, Any] = dict(
            protocol_version=PROTOCOL_VERSION,
            agent_capabilities=AgentCapabilities(
                load_session=True, prompt_capabilities=PromptCapabilities(image=True),
                session_capabilities=SessionCapabilities(resume=SessionResumeCapabilities(), close=SessionCloseCapabilities()),
            ),
            agent_info=Implementation(name="box-agent", title="Box-Agent", version=__version__),
        )
        skills = self._skills_meta()
        response_meta: dict[str, Any] = {
            "expert_package_download": 1,
            "raccoon_thinking": {"protocol_version": 1},
            "prompt_thinking": {"protocol_version": 1},
            "user_decision_defaults": {"versions": [1]},
            "connector_discovery": {"versions": [1]},
            "session_replay": {"protocol_version": 1},
            "history_import": {"protocol_version": 1},
            "history_import_control": {"protocol_version": 1},
            "session_cancel_recovery": {
                "protocol_version": 1, "ping": 1, "retry_cleanup": 1, "cleanup_status": 1,
            },
        }
        if self._experience_defaults is not None:
            response_meta["self_evolve"] = {"protocol_version": 1, "defaults": self._experience_defaults}
        if skills is not None:
            # Pydantic alias: _meta ↔ field_meta
            response_meta["skills"] = skills
        if self._config.agent.memory_backend_type == "desktop":
            response_meta["desktop_memory"] = {
                "protocol_version": 2,
                "backend": "desktop",
                "enabled": self._config.agent.enable_memory,
                "attempt_log_v1": True,
            }
        if response_meta:
            kwargs["field_meta"] = response_metadata(response_meta)
        resp = InitializeResponse(**kwargs)
        log.info("initialize", message=f"Initialized box-agent v{__version__}, skills={len(skills) if skills else 0}")
        return resp

    @_with_request_org
    async def new_session(
        self, cwd: str, mcp_servers: list[Any] | None = None,
        additional_directories: list[str] | None = None, **meta: Any,
    ) -> NewSessionResponse:
        self._require_accepting_requests()
        params = NewSessionRequest(
            cwd=cwd or self._config.agent.workspace_dir or ".",
            mcp_servers=mcp_servers or [], additional_directories=additional_directories,
            field_meta=request_metadata(meta) or None,
        )
        return await self._start_session_binding(self._new_session_with_binding(params, session_id=str(uuid7())))

    def _start_session_binding(
        self, operation: Coroutine[Any, Any, NewSessionResponse],
    ) -> asyncio.Task[NewSessionResponse]:
        task = asyncio.create_task(operation, name="acp-session-binding")
        self._session_creation_tasks.add(task)
        task.add_done_callback(self._session_creation_tasks.discard)
        return task

    def _session_in_use(self, handle: str, state: SessionState) -> bool:
        return bool(
            state._prompt_in_progress or state.turn_active or state.run_handle.is_active
            or state._history_edit_in_progress or state.extension_calls or state.mcp_app_calls
            or handle in self._session_replays
            or state.upstream_session_id in self._session_bindings_in_progress
            or handle in self._waking_prompts or self._mcp_apps.has_active_interaction(handle)
            or state.device_wake_task is not None
            or (state.follow_up_suggestions_task and not state.follow_up_suggestions_task.done())
        )

    def _trim_idle_sessions(self) -> None:
        if self._closing or len(self._sessions) - len(self._retirements) <= self._MAX_IDLE_SESSIONS:
            return
        pool = get_playwright_session_pool()
        browser_sessions = set(pool.active_keys()) if pool is not None else set()
        idle = [
            (handle, state) for handle, state in self._sessions.items()
            if handle not in self._retirements and not state._closing and not state._mcp_apps_closing
            and not self._session_in_use(handle, state)
            and handle not in self._session_title_tasks
            and handle not in browser_sessions
            and not (state.agent.session_log and state.agent.session_log.failed)
            and not getattr(state.agent.tools.get("execute_code"), "has_live_kernel", False)
            and not (state.grant_store and state.grant_store.has_session_grants)
            and not state.connector_skill_grants and state.pending_model is None
            and not state.waiting_for_user_input and not state.pending_plan_approval
            and not (state.device_delegations and state.device_delegations.has_live_work())
            and not state._history_restore_failed and state.inject_queue.empty()
        ]
        idle.sort(key=lambda item: item[1].last_used)
        for handle, state in idle[:-self._MAX_IDLE_SESSIONS]:
            self._start_retirement(handle, state, idle=True)

    def _detach_jobs(self, state: SessionState, *, rebinding: bool = False) -> None:
        registry = state.job_registry
        if registry is None:
            return
        registry.attach_session_log(None)
        # Preserve unread output across a handle replacement, including when
        # the service finishes just before the new writer is attached.
        if not rebinding and not registry.has_live_jobs():
            self._job_registries.pop(registry.default_owner_id, None)
            registry.release_completed()

    async def _release_session(
        self, handle: str, state: SessionState, *, close_browser: bool, rebinding: bool = False,
    ) -> None:
        await self._mcp_apps.close_session(handle)
        await state.aclose()
        for tool in state.agent.tools.values():
            shutdown = getattr(tool, "shutdown_owned_sessions", None)
            if callable(shutdown) and getattr(tool, "process_owner_id", ""):
                await shutdown()
        self._detach_jobs(state, rebinding=rebinding)
        store = state.agent.session_log
        if store is not None:
            try:
                await run_session_write(store, store.close)
            except OSError as exc:
                raise _session_storage_error(exc, "close") from exc
        if close_browser:
            try:
                await close_browser_session(handle)
            except Exception as exc:
                log.warn("browser/session_close_failed", session_id=handle, error_type=type(exc).__name__)
        self._sessions.pop(handle)

    def _start_retirement(self, handle: str, state: SessionState, *, idle: bool = False) -> asyncio.Task[None]:
        # Reserve synchronously. An arriving prompt cannot race a closing writer.
        async def retire() -> None:
            try:
                await self._release_session(handle, state, close_browser=not idle)
                # A late device receipt can arrive before the host resumes the session.
                broker = state.device_delegations
                has_device_receipts = broker is not None and bool(broker.operations)
                retain_params = not state.host_can_resume or has_device_receipts
                if idle and state.resume_params is not None:
                    self._dormant[handle] = state.dormant_snapshot(retain_params=retain_params)
            finally:
                self._retirements.pop(handle, None)

        task = self._retirements[handle] = asyncio.create_task(retire(), name="acp-session-retire")

        def report_error(done: asyncio.Task[None]) -> None:
            if not done.cancelled() and (error := done.exception()) is not None:
                log.warn("session/close_failed", session_id=handle, error_type=type(error).__name__)
        task.add_done_callback(report_error)
        return task

    async def _wait_for_retirement(self, handle: str) -> None:
        task = self._retirements.get(handle)
        if task is not None:
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=5)
            except asyncio.TimeoutError as exc:
                raise _session_busy_error(handle, rebinding=True) from exc

    async def _wait_for_cancelled_cleanup(self, handle: str, upstream_id: str | None = None) -> None:
        """A sealed log releases the writer, but old tools may still be running."""
        for (owner, _), record in tuple(self._retired_cleanups.items()):
            if record.complete or (owner != handle and (
                not upstream_id or record.state is None or record.state.upstream_session_id != upstream_id
            )):
                continue
            try:
                await asyncio.wait_for(record.settled.wait(), timeout=5)
            except asyncio.TimeoutError as exc:
                raise _session_busy_error(handle) from exc
            if not record.complete:
                raise _session_busy_error(handle)

    async def _bound_session(
        self, handle: str, *, device_event: bool = False, wake_prompt: _WakePrompt | None = None,
    ) -> SessionState | None:
        await self._wait_for_retirement(handle)
        state = self._sessions.get(handle)
        if state is not None and state.needs_retirement:
            self._start_cancelled_retirement(handle, state)
            await self._wait_for_retirement(handle)
        await self._wait_for_cancelled_cleanup(handle)
        binding = self._dormant.get(handle)
        if binding is not None:
            if binding.params is None:
                return None
            if not device_event and (binding.params.field_meta or {}).get("idle_session_resume") is True:
                return None
            await self._new_session_with_binding(
                binding.params, session_id=handle, stored_id=self._upstream_from_handle(handle), wake_prompt=wake_prompt,
            )
        state = self._sessions.get(handle)
        if state is not None and (state._closing or state._mcp_apps_closing):
            raise _session_busy_error(handle, rebinding=True)
        if state is not None and binding is not None and binding.device_wake_orgs is not None:
            state.device_auto_wake_enabled = True
            self._enable_device_approvals(state)
        return state

    def _retain_failed_cancelled_cleanup(self, key: int, retry: Callable[[], Awaitable[None]]) -> None:
        self._failed_cancelled_cleanup[key] = retry
        if self._closing or key in self._cancelled_cleanup_retries:
            return

        async def retry_in_background() -> None:
            for delay in _CANCELLED_CLEANUP_RETRY_DELAYS:
                await asyncio.sleep(delay)
                callback = self._failed_cancelled_cleanup.get(key)
                if callback is None or self._closing:
                    break
                attempt = asyncio.create_task(callback(), name="acp-cancelled-cleanup-retry-attempt")
                self._cancelled_session_cleanup.add(attempt)

                def finished(done: asyncio.Task) -> None:
                    self._cancelled_session_cleanup.discard(done)
                    if not done.cancelled():
                        done.exception()
                attempt.add_done_callback(finished)
                # Shutdown can stop the retry loop without cancelling the owned attempt.
                await asyncio.wait((attempt,))
                if key not in self._failed_cancelled_cleanup:
                    break

        task = self._cancelled_cleanup_retries[key] = asyncio.create_task(
            retry_in_background(), name="acp-cancelled-cleanup-retries",
        )

        def finished_retries(done: asyncio.Task) -> None:
            if key not in self._failed_cancelled_cleanup:
                self._cancelled_cleanup_retries.pop(key, None)
            if not done.cancelled():
                done.exception()
        task.add_done_callback(finished_retries)

    async def _notify_cleanup_status(self, handle: str, turn_id: str, *, complete: bool) -> None:
        record = self._retired_cleanups.get((handle, turn_id))
        if record is not None:
            if record.complete and not complete:
                return
            record.complete = complete
            record.settled.set()
        log.info("session/cancel_cleanup_status", session_id=handle, turn_id=turn_id,
                 status="complete" if complete else "failed")
        if self._closing:
            return
        meta = {"turnId": turn_id, **({"cleanup_complete": True} if complete else {
            "cleanup_failed": True, "cleanup_retryable": True,
            "cleanup_error_code": "RESOURCE_CLEANUP_UNCONFIRMED",
        })}
        try:
            await asyncio.wait_for(self._conn.session_update(
                session_id=handle,
                update=SessionInfoUpdate(session_update="session_info_update", field_meta=meta),
            ), timeout=1)
        except Exception as error:
            log.warn("session/cancel_cleanup_notification_failed", session_id=handle,
                     turn_id=turn_id, error_type=type(error).__name__)

    def _prepare_cancelled_resource_cleanup(
        self, handle: str, state: SessionState, turn_id: str, control: RunControl | None,
    ) -> Callable[[], Awaitable[None]]:
        record = self._retired_cleanups[(handle, turn_id)]
        cleanup_gate = getattr(state, "_retirement_cleanup_gate", None)
        if cleanup_gate is None and control is not None:
            cleanup_gate = asyncio.get_running_loop().create_future()
            state._retirement_cleanup_gate = cleanup_gate

            async def resources_finished() -> None:
                await cleanup_gate
            control.retain_cleanup_task(asyncio.create_task(resources_finished()))

        from box_agent.tools.jupyter_tool import JupyterSandboxTool
        from box_agent.tools.sub_agent_tool import SubAgentTool

        # Capture original resources once. Replacement sessions never enter this closure.
        cleanups = {object(): state.aclose, object(): self._mcp_apps.detach_session(handle)}
        pool = get_playwright_session_pool()
        browser_cleanup = pool.detach(handle) if pool is not None else None
        if browser_cleanup is not None:
            cleanups[object()] = browser_cleanup
        for tool in state.agent.tools.values():
            if isinstance(tool, JupyterSandboxTool):
                cleanups[object()] = tool.shutdown_owned_sessions
            elif isinstance(tool, SubAgentTool):
                cleanups[object()] = tool.shutdown_owned_resources
        cleanup_lock = asyncio.Lock()
        pending: dict[object, asyncio.Task] = {}
        active_attempt: asyncio.Task[None] | None = None

        async def finish_resource_attempt() -> None:
            async with cleanup_lock:
                record.settled.clear()
                for owner, cleanup in cleanups.items():
                    if owner not in pending:
                        task = pending[owner] = asyncio.create_task(cleanup())
                        self._cancelled_resource_tasks.add(task)
                        task.add_done_callback(self._cancelled_resource_tasks.discard)
                        if control is not None:
                            control.retain_cleanup_task(task, owner=owner)
                if pending:
                    await asyncio.wait(tuple(pending.values()), timeout=5)
                for owner, task in tuple(pending.items()):
                    if not task.done():
                        continue  # A retry joins this same owner, never a duplicate writer.
                    outcome = asyncio.CancelledError() if task.cancelled() else task.exception()
                    pending.pop(owner)
                    if outcome is not None:
                        if control is not None:
                            control.mark_cleanup_failed(owner)
                        log.warn("session/cancel_cleanup_failed", session_id=handle,
                                 turn_id=turn_id, error_type=type(outcome).__name__)
                    else:
                        cleanups.pop(owner, None)
                        if control is not None:
                            control.clear_cleanup_failure(owner)
                if cleanup_gate is not None and not cleanup_gate.done():
                    cleanup_gate.set_result(None)
                if cleanups:
                    self._retain_failed_cancelled_cleanup(id(state), finish_resources)
                    await self._notify_cleanup_status(handle, turn_id, complete=False)
                    return
                if control is not None:
                    settled = await control.wait_cleanup(timeout=5)
                    if not settled or not control.cleanup_confirmed:
                        self._retain_failed_cancelled_cleanup(id(state), finish_resources)
                        await self._notify_cleanup_status(handle, turn_id, complete=False)
                        return
                self._failed_cancelled_cleanup.pop(id(state), None)
                if not record.complete:
                    await self._notify_cleanup_status(handle, turn_id, complete=True)
                # Completed receipts are small; pending/failed owners are never evicted.
                record.state = record.retire = record.retry = None
                for key, previous in tuple(self._retired_cleanups.items()):
                    if len(self._retired_cleanups) <= 128:
                        break
                    if previous.complete and key != (handle, turn_id):
                        self._retired_cleanups.pop(key)

        async def finish_resources() -> None:
            nonlocal active_attempt
            if record.complete:
                return
            if active_attempt is None or active_attempt.done():
                active_attempt = asyncio.create_task(finish_resource_attempt(), name="acp-resource-cleanup-attempt")
                self._cancelled_session_cleanup.add(active_attempt)

                def finished_attempt(done: asyncio.Task) -> None:
                    self._cancelled_session_cleanup.discard(done)
                    if not done.cancelled() and (error := done.exception()) is not None:
                        log.warn("session/cancel_cleanup_failed", session_id=handle,
                                 turn_id=turn_id, error_type=type(error).__name__)
                active_attempt.add_done_callback(finished_attempt)
            await asyncio.shield(active_attempt)

        return finish_resources

    def _launch_cancelled_retirement(self, handle: str, record: _RetiredCleanup) -> None:
        if record.retired or (record.retirement is not None and not record.retirement.done()):
            return
        assert record.retire is not None
        task = record.retirement = asyncio.create_task(record.retire(), name="acp-cancelled-session-retire")
        if self._sessions.get(handle) is record.state:
            self._retirements[handle] = task
        task.add_done_callback(lambda done: done.exception() if not done.cancelled() else None)

    def _start_cancelled_retirement(self, handle: str, state: SessionState) -> None:
        turn_id = state._last_prompt_turn_id or state.current_turn_id
        key = (handle, turn_id)
        if key in self._retired_cleanups:
            self._launch_cancelled_retirement(handle, self._retired_cleanups[key])
            return
        state._retired_after_cancel = True
        state.request_cancel()
        record = self._retired_cleanups[key] = _RetiredCleanup(
            state, memory_identity(self._config.agent.memory_tenant_id, self._config.agent.memory_user_id),
        )
        control = state.run_handle._control
        if state._retirement_finish_resources is None:
            state._retirement_finish_resources = self._prepare_cancelled_resource_cleanup(
                handle, state, turn_id, control,
            )
        finish_resources = state._retirement_finish_resources

        async def retry_retirement() -> None:
            if not record.retired:
                self._launch_cancelled_retirement(handle, record)
                _, pending_retirement = await asyncio.wait((record.retirement,), timeout=5)
                if pending_retirement:
                    await self._notify_cleanup_status(handle, turn_id, complete=False)
                    return
                await asyncio.shield(record.retirement)
            await finish_resources()

        async def retire() -> None:
            try:
                self._detach_jobs(state)
                store = state.agent.session_log
                if store is not None and not store._closed:
                    def seal_history() -> None:
                        repaired = store.repair_interrupted_turn()
                        if repaired and state._user_stop_requested:
                            marker = Message(role="user", source="runtime", name="turn_aborted", content=(
                                "<turn_aborted>\nThe user stopped this turn. Background tasks configured "
                                "to continue across turns may still be running. Interrupted commands or "
                                "remote tool calls may have partially executed. Check their state before "
                                "retrying.\n</turn_aborted>"
                            ))
                            store.append("user/message", {
                                **marker.model_dump(mode="json", exclude_none=True), "source": "runtime",
                            }, surface_op="append")
                        store.flush()
                        store.close()
                    await run_session_write(store, seal_history)
                if control is not None:
                    control.clear_cleanup_failure(state._retirement_history_failure)
                if self._sessions.get(handle) is state:
                    del self._sessions[handle]
                    if state.resume_params is not None:
                        self._dormant[handle] = state.dormant_snapshot()
                record.retired = True
                self._failed_cancelled_cleanup.pop(id(state), None)
                cleanup = asyncio.create_task(finish_resources(), name="acp-cancelled-session-cleanup")
                self._cancelled_session_cleanup.add(cleanup)

                def finished(done: asyncio.Task[None]) -> None:
                    self._cancelled_session_cleanup.discard(done)
                    if not done.cancelled() and (error := done.exception()) is not None:
                        log.warn("session/cancel_cleanup_failed", session_id=handle,
                                 turn_id=turn_id, error_type=type(error).__name__)
                cleanup.add_done_callback(finished)
            except BaseException:
                if control is not None:
                    control.mark_cleanup_failed(state._retirement_history_failure)
                self._retain_failed_cancelled_cleanup(id(state), retry_retirement)
                await self._notify_cleanup_status(handle, turn_id, complete=False)
                raise
            finally:
                if self._retirements.get(handle) is asyncio.current_task():
                    self._retirements.pop(handle, None)

        record.retire, record.retry = retire, retry_retirement
        self._launch_cancelled_retirement(handle, record)

    def _watch_cancelled_cleanup(self, handle: str, turn_id: str, control: Any) -> None:
        async def notify_when_finished() -> None:
            while not await control.wait_cleanup(timeout=5):
                pass
            if not control.cleanup_confirmed:
                return
            await self._conn.session_update(
                session_id=handle,
                update=SessionInfoUpdate(session_update="session_info_update", field_meta={
                    "turnId": turn_id, "cleanup_complete": True,
                }),
            )
        task = asyncio.create_task(notify_when_finished(), name="acp-turn-cleanup-notice")
        self._cancelled_session_cleanup.add(task)

        def finished(done: asyncio.Task[None]) -> None:
            self._cancelled_session_cleanup.discard(done)
            if not done.cancelled() and (error := done.exception()) is not None:
                log.warn("session/cancel_cleanup_notification_failed", session_id=handle,
                         error_type=type(error).__name__)
        task.add_done_callback(finished)

    async def close_session(self, session_id: str, **meta: Any) -> CloseSessionResponse:
        self._require_accepting_requests()
        if (
            session_id in self._session_bindings_in_progress
            or any(session_id in binding.handles for binding in self._session_bindings_in_progress.values())
            or session_id in self._session_replays
            or session_id in self._waking_prompts
        ):
            raise _session_busy_error(session_id, rebinding=True)
        state = self._sessions.get(session_id)
        if meta.get("force") is True:
            target = _meta_string(meta, "turn_id", "turnId")
            if not target:
                raise RequestError(-32602, "Forced recovery requires turn_id")
            if state is not None:
                if not state.cancelled or target != (state._last_prompt_turn_id or state.current_turn_id):
                    raise _session_busy_error(session_id)
                self._start_cancelled_retirement(session_id, state)
            record = self._retired_cleanups.get((session_id, target))
            if record is None:
                raise RequestError(-32012, "UNKNOWN_CANCELLED_TURN", {"code": "UNKNOWN_CANCELLED_TURN"})
            await self._wait_for_retirement(session_id)
            return CloseSessionResponse(field_meta={
                "turn_id": target, "cleanup_pending": not record.complete,
            })
        if state is not None and session_id not in self._retirements:
            if self._session_in_use(session_id, state):
                raise _session_busy_error(session_id)
            self._start_retirement(session_id, state)
        await self._wait_for_retirement(session_id)
        await self._wait_for_cancelled_cleanup(session_id)
        self._dormant.pop(session_id, None)
        return CloseSessionResponse()

    async def _new_session_with_binding(
        self, params: NewSessionRequest, *, session_id: str, stored_id: str | None = None,
        prepared_default: _PromptModel | None = None, wake_prompt: _WakePrompt | None = None,
        replay_backup: dict[str, _DormantSession] | None = None,
    ) -> NewSessionResponse:
        upstream_session_id = stored_id or session_id
        meta = getattr(params, "field_meta", None) or {}
        _validate_session_thinking_meta(meta)
        await self._wait_for_retirement(session_id)
        self._require_accepting_requests()
        reserved = self._session_bindings_in_progress.get(upstream_session_id)
        if reserved is not None:
            raise _session_busy_error(next(iter(reserved.handles), None), rebinding=True)
        existing = tuple(
            handle for handle, state in self._sessions.items()
            if state.upstream_session_id == upstream_session_id or handle == session_id
        )
        if existing and stored_id is None:
            raise _session_busy_error(session_id, rebinding=True)
        # No await between checking and reserving. Keep retired handles reserved
        # through close/open awaits too, so prompt cannot auto-create a session
        # while the original handle is temporarily absent from _sessions.
        binding = _SessionBinding(tuple(dict.fromkeys((*existing, session_id))))
        # UUID and legacy handles can name the same writer. A prompt owns it
        # through profile I/O, except for its own internal wake.
        sleeping = self._dormant.get(session_id)
        for handle in self._waking_prompts:
            if handle == session_id and sleeping and sleeping.params is params:
                continue
            if handle not in binding.handles:
                # Retirement can remove a handle before its prompt starts the
                # internal restore. Its alternate handle still names this log.
                try:
                    if self._upstream_from_handle(handle) != upstream_session_id:
                        continue
                except RequestError:
                    # Legacy prompts may use an arbitrary ID to request creation.
                    continue
            raise _session_busy_error(handle, rebinding=True)
        self._session_bindings_in_progress[upstream_session_id] = binding
        try:
            for handle in existing:
                state = self._sessions[handle]
                if state.needs_retirement:
                    self._start_cancelled_retirement(handle, state)
                    await self._wait_for_retirement(handle)
                    continue
                if (state._prompt_in_progress or state.turn_active or state.run_handle.is_active
                        or state._history_edit_in_progress or state.extension_calls):
                    raise _session_busy_error(handle)
            await self._wait_for_cancelled_cleanup(session_id, upstream_session_id)
            return await self._new_session(
                params, upstream_session_id, session_id, load_existing=stored_id is not None,
                prepared_default=prepared_default, wake_prompt=wake_prompt, replay_backup=replay_backup,
            )
        except BaseException:
            # Binding may be cancelled after releasing the old writer but before
            # replay starts. Restore its route before releasing the reservation.
            if replay_backup and not any(handle in self._sessions for handle in binding.handles):
                self._dormant.update(replay_backup)
            raise
        finally:
            del self._session_bindings_in_progress[upstream_session_id]
            binding.done.set()
            self._trim_idle_sessions()

    async def _new_session(
        self, params: NewSessionRequest, upstream_session_id: str, session_id: str, *, load_existing=False,
        prepared_default: _PromptModel | None = None, wake_prompt: _WakePrompt | None = None,
        replay_backup: dict[str, _DormantSession] | None = None,
    ) -> NewSessionResponse:
        meta = getattr(params, "field_meta", None) or {}
        device_enabled = _device_enabled(meta)
        device_expert = meta.get("deviceExpert")
        if device_expert is not None:
            if (not isinstance(device_expert, dict) or set(device_expert) != {"id"}
                    or not isinstance(device_expert["id"], str)
                    or not device_expert["id"].strip() or len(device_expert["id"]) > 200
                    or not device_enabled or meta.get("expert") is not None
                    or meta.get("expert_team") is not None):
                raise RequestError(-32602, "INVALID_DEVICE_EXPERT")
        previous = self._sessions.get(session_id)
        if previous is None and load_existing:
            previous = next((state for state in self._sessions.values()
                             if state.upstream_session_id == upstream_session_id), None)
        alias = None
        sleeping = self._dormant.get(session_id)
        if load_existing and self._dormant and not upstream_session_id.startswith("acp-v1-"):
            alias = (self._legacy_handle(upstream_session_id) if session_id == upstream_session_id
                     else upstream_session_id)
            sleeping = sleeping or self._dormant.get(alias)
        internal_wake = sleeping is not None and sleeping.params is params
        committed = previous or sleeping
        pending = previous.pending_model if previous else None
        if previous is None and sleeping is not None:
            pending = sleeping.pending_after_cancel

        # A prompt can supply a valid target even if the saved profile disappeared.
        # Never publish the recovered client until its route has been checked.
        reopened = await self._reopen_committed_client(sleeping) if internal_wake else None
        wake_target = internal_wake and reopened is None
        wake_meta, validate_wake = wake_prompt or (None, None)
        if prepared_default is not None:
            llm_binding = prepared_default.binding
            bound_client = prepared_default.client
            bound_target = prepared_default.hosted_target
        elif reopened is not None:
            llm_binding = sleeping.llm_binding
            bound_client = reopened
            bound_target = _resolve_hosted_target(bound_client)
        else:
            if wake_target and wake_meta is None:
                raise RequestError(-32602, "Invalid params", {"detail": "Previous model route unavailable"})
            selection = wake_meta if wake_target else meta
            try:
                llm_binding = _normalize_llm_binding(selection) or (pending.llm_binding if pending else None)
                if not wake_target:
                    llm_binding = llm_binding or self._default_llm_binding
                expected_route = _expected_route(llm_binding, committed, pending)
                if wake_target and (not llm_binding or expected_route is sleeping):
                    raise ValueError("Previous model route unavailable. Supply an updated llmBinding.")
                bound_client = await self._resolve_session_client(
                    llm_binding, existing_session=committed is not None, expected_route=expected_route,
                )
            except ValueError as exc:
                if not wake_target:
                    raise
                raise RequestError(-32602, "Invalid params", {"detail": str(exc)}) from exc
            bound_target = _resolve_hosted_target(bound_client, selection, prompt=wake_target)
        hosted_level_target = (
            sleeping.hosted_level_target if internal_wake
            else (bound_target if "raccoon_thinking_level" in meta else None)
        )
        # Experts build a private catalog from the last publication and their
        # package. They need not wait for unrelated sources at cold start.
        if not (meta.get("expert") or meta.get("expert_team")):
            await self._ensure_skills_loaded()
        bash_process_owner_id = (
            f"acp-{uuid5(self._process_owner_namespace, upstream_session_id).hex}"
            if upstream_session_id else session_id
        )
        workspace = _session_workspace_path(params.cwd or self._config.agent.workspace_dir)
        if not load_existing:
            try:
                workspace.mkdir(parents=True, exist_ok=True)
            except OSError as error:
                raise _session_storage_error(error, "workspace") from error

        # Extract session_mode from _meta (ACP extension point)
        # Pydantic aliases _meta to field_meta
        session_mode = None
        deep_think = False
        reasoning_effort = None
        raccoon_thinking_level = None
        execution_profile = normalize_execution_profile(None)
        env_context: EnvContext | None = None
        expert_context: ExpertSessionContext | None = None
        initial_task_id = ""
        upstream_title = _DEFAULT_AGENT_TITLE
        force_plan_start = False
        require_plan_approval = False
        initial_goal_request: dict[str, Any] | None = None
        follow_up_suggestions_enabled = False
        auto_resolve_decisions = True
        skillhub_search_enabled = False
        skillhub_install_enabled = False
        runtime_environment_enabled = False
        execution_result_partial = False
        host_operation_cancellation = False
        connector_discovery_requested = False
        connector_recommendation_requested = False
        connector_search_enabled = False
        # Lightweight one-shot utility session (e.g. host-side title/tag
        # generation). When set, the session carries no tools, skips memory
        # recall injection, and skips auto memory-extraction — it is a pure
        # text transform, not a real user conversation.
        utility = False
        meta = getattr(params, "field_meta", None) or {}
        memory_meta = meta.get("memory", {}) if isinstance(meta, dict) else {}
        memory_meta = memory_meta if isinstance(memory_meta, dict) else {}
        client_info = self._client_info
        if isinstance(meta, dict):
            client_info = ClientInfo.from_meta(meta.get("host_client_info")) or client_info
            session_mode = meta.get("session_mode")
            reasoning_effort = parse_reasoning_effort(meta.get("reasoning_effort"))
            # Main-request controls (including Fast/off) are interpreted by the
            # adapter. Auxiliary False must bypass the inherited session choice.
            deep_think = (
                True if reasoning_effort is not None or "raccoon_thinking_level" in meta
                else bool(meta.get("deep_think", False))
            )
            execution_profile = normalize_execution_profile(
                meta.get("execution_profile")
            )
            utility = bool(meta.get("utility", False))
            # Existing desktop hosts declare their platform at initialize and/or
            # session binding. Partial session metadata must not hide that UI.
            desktop_host = any(
                info is not None and info.platform.startswith("desktop-")
                for info in (client_info, self._client_info)
            )
            default_decision_mode = "interactive" if desktop_host else "auto_default"
            auto_resolve_decisions = (
                not utility and meta.get("user_decision_mode", default_decision_mode) == "auto_default"
            )
            raccoon_thinking_level = meta.get("raccoon_thinking_level")
            if utility:
                deep_think = False
            force_plan_start = _meta_bool(meta, "force_plan_start")
            require_plan_approval = _meta_bool(
                meta,
                "require_plan_approval",
            )
            deprecated_artifact_fields = _deprecated_artifact_fields(meta)
            if deprecated_artifact_fields:
                log.warn(
                    "session/deprecated_artifact_paths",
                    session_id=session_id,
                    fields=deprecated_artifact_fields,
                    message=(
                        "Deprecated artifact path fields are ignored; the session cwd is "
                        "the only runtime and artifact-scan root"
                    ),
                )
            initial_goal_request = _goal_request_from_meta(meta)
            follow_up_suggestions_enabled = _meta_bool(
                meta,
                "follow_up_suggestions",
            )
            host_capabilities = meta.get("host_capabilities")
            if isinstance(host_capabilities, dict):
                host_operation_cancellation = (
                    type(host_capabilities.get("host_operation_cancellation")) is int
                    and host_capabilities["host_operation_cancellation"] == 1
                )
                connector_discovery_requested = (
                    type(host_capabilities.get("connector_discovery")) is int
                    and host_capabilities["connector_discovery"] == 1
                )
                connector_search_enabled = (type(host_capabilities.get("connector_search")) is int
                                            and host_capabilities["connector_search"] == 1)
                connector_recommendation_requested = (
                    type(host_capabilities.get("connector_recommendation")) is int
                    and host_capabilities["connector_recommendation"] == 1
                )
                runtime_environment_enabled = host_capabilities.get("runtime_environment") == 1
                execution_result_partial = host_capabilities.get("execution_result_partial") == 1
                raw_skillhub_search = host_capabilities.get(
                    "skillhub_search",
                    host_capabilities.get("skillhubSearch"),
                )
                if isinstance(raw_skillhub_search, dict):
                    raw_skillhub_search = raw_skillhub_search.get("version")
                skillhub_search_enabled = (
                    raw_skillhub_search == SKILLHUB_SEARCH_CAPABILITY_VERSION
                )
                raw_skillhub_install = host_capabilities.get(
                    "skillhub_install",
                    host_capabilities.get("skillhubInstall"),
                )
                if isinstance(raw_skillhub_install, dict):
                    raw_skillhub_install = raw_skillhub_install.get("version")
                skillhub_install_enabled = (
                    skillhub_search_enabled
                    and raw_skillhub_install == SKILLHUB_INSTALL_CAPABILITY_VERSION
                )
            env_context = EnvContext.from_meta(meta.get("env_context"))
            try:
                meta = await prepare_expert_meta(meta)
                expert_context = ExpertSessionContext.from_meta(meta)
                if expert_context is not None:
                    expert_context = resolve_optional_market_conflicts(meta, expert_context)
                params.field_meta = meta
            except ExpertTeamValidationError as exc:
                raise RequestError(-32602, "Invalid expert team", {
                    "code": exc.code, "detail": str(exc),
                    "teamId": exc.team_id, "missingMemberIds": exc.missing_member_ids,
                }) from None
            except ExpertPackageError as exc:
                raise RequestError(-32602, "Invalid expert selection", {
                    "code": exc.code, "detail": str(exc),
                }) from None
            initial_task_id = normalize_task_id(
                meta.get("task_id")
            ) or ""
            upstream_title = (
                _meta_string(meta, "title", "session_title")
                or _DEFAULT_AGENT_TITLE
            )
        selected_connector_ids = _connector_ids_from_meta(meta) or set()
        connector_statuses = _connector_statuses_from_meta(meta)
        connector_status_unavailable = (
            _connector_status_unavailable_from_meta(meta) is True
            and connector_statuses is None
        )

        try:
            workspace_profile = WorkspaceRegistry().get(workspace)
        except WorkspaceRegistryError as exc:
            workspace_profile = None
            log.info("workspace/config_error", path=str(workspace), error=str(exc))
        if workspace_profile is not None and workspace_profile.task_type == "code":
            if session_mode is None:
                session_mode = "code_agent"

        session_context_window, session_max_output_tokens = (
            self._context_capabilities_for_binding(llm_binding, llm=bound_client)
        )
        session_token_limit = derive_context_token_limit(
            session_context_window,
            session_max_output_tokens,
        )
        pending_model = None
        if wake_target:
            reasoning_effort, raccoon_thinking_level, hosted_level_target, deep_think = _prompt_preferences(
                pending if pending and pending.matches_model(llm_binding) else sleeping,
                wake_meta, bound_target, utility,
            )
        # Ordinary cold restores bind directly. An interrupted pending switch
        # still needs preflight against the previously committed route.
        accepted_limit = 0
        if not internal_wake:
            if previous is not None and previous.session_llm is not None:
                accepted_limit = previous.agent.token_limit
            elif sleeping is not None and sleeping.pending_after_cancel is not None:
                accepted_limit = sleeping.token_limit
        defer_switch = (session_token_limit < accepted_limit and llm_binding is not None
                        and llm_binding != committed.llm_binding)
        target_route = _model_route_fingerprint(bound_client) if defer_switch else None
        if defer_switch and isinstance(committed, _DormantSession):
            previous_client = await self._reopen_committed_client(committed)
            if previous_client is None:
                defer_switch = False
            else:
                bound_client = previous_client
        if defer_switch:
            # A host may resume/recreate the session to change execution settings
            # and its model together. Keep the accepted model through that rebind;
            # prompt uses the same transactional preflight as an in-place switch.
            pending_model = _PendingModel(
                llm_binding, reasoning_effort, raccoon_thinking_level, deep_think, hosted_level_target,
                route_fingerprint=target_route,
            )
            # Edits and failed switches must still see the committed pair.
            llm_binding = committed.llm_binding
            reasoning_effort = committed.reasoning_effort
            raccoon_thinking_level = committed.raccoon_thinking_level
            deep_think = committed.thinking_enabled and not utility
            hosted_level_target = committed.hosted_level_target
            if isinstance(committed, SessionState):
                session_context_window = committed.session_llm.context_window
                session_max_output_tokens = committed.session_llm.max_output_tokens
                session_token_limit = accepted_limit
                bound_client = committed.session_llm.base_client.for_model(
                    committed.session_llm.model, max_output_tokens=session_max_output_tokens,
                )
            else:
                session_context_window, session_max_output_tokens = self._context_capabilities_for_binding(
                    llm_binding, llm=bound_client,
                )
                session_token_limit = derive_context_token_limit(session_context_window, session_max_output_tokens)
            bound_target = _resolve_hosted_target(bound_client)
        if hosted_level_target is not None and bound_target is None:
            deep_think = False
        session_llm = SessionBoundLLM(
            bound_client, reasoning_effort=reasoning_effort,
            raccoon_thinking_level=raccoon_thinking_level,
            explicit_hosted=(raccoon_thinking_level is not None and bound_target is not None
                             and hosted_level_target == bound_target),
        )
        session_llm.context_window = session_context_window
        session_llm.max_output_tokens = session_max_output_tokens
        session_llm.set_auto_model_candidates(
            previous.session_llm.auto_model_candidates if pending_model and previous is not None else
            (llm_binding or {}).get("autoRouting", {}).get("models", [])
        )
        session_llm.set_request_context(
            session_id=upstream_session_id or session_id,
            title=upstream_title,
            client_info=client_info,
        )
        summary_llm = self._summary_llm_for_session(
            session_llm=session_llm,
            session_id=upstream_session_id or session_id,
            title=upstream_title,
            client_info=client_info,
            required_input_tokens=session_token_limit,
        )

        log.info(
            "session/new",
            session_id=session_id,
            message=(
                f"Creating session, workspace={workspace}, session_mode={session_mode}, "
                f"deep_think={deep_think}, "
                f"execution_profile={execution_profile}, "
                f"force_plan_start={force_plan_start}, "
                f"require_plan_approval={require_plan_approval}, "
                f"llm_source={llm_binding['source'] if llm_binding else 'default'}, "
                f"llm_model={getattr(session_llm, 'model', '')}, "
                f"context_window={session_context_window}, "
                f"max_output_tokens={session_max_output_tokens}, "
                f"context_token_limit={session_token_limit}, "
                f"expert={expert_context.to_metadata() if expert_context else None}"
            ),
        )

        # Use the shared engine for restricted sessions and configured legacy policies.
        perm_engine = None
        grant_store = GrantStore()
        effective_policy: CapabilityPolicy | None = None
        raw_permission_mode = meta.get("permission_mode") if isinstance(meta, dict) else None
        elevated_permission_modes = {
            "unrestricted_filesystem",
            "full_access",
        }
        permission_mode = (
            raw_permission_mode
            if isinstance(raw_permission_mode, str)
            and (
                raw_permission_mode == "default"
                or raw_permission_mode in elevated_permission_modes
            )
            else None
        )
        if raw_permission_mode is not None and permission_mode is None:
            log.warn(
                "session/permissions",
                session_id=session_id,
                message=f"Invalid permission_mode={raw_permission_mode!r}; using default permissions",
            )
            permission_mode = "default"
        session_allow_full_access = (
            permission_mode in elevated_permission_modes
            or (
                permission_mode is None
                and self._config.tools.allow_full_access
            )
        )
        # Python execution is independent of the session permission mode.
        session_sandbox_mode = True

        if (
            permission_mode not in elevated_permission_modes
            and (self._has_officev3_policy() or not session_allow_full_access)
        ):
            try:
                # officev3_permissions_override is DEPRECATED — kept for parsing only.
                # In-band permission/request negotiation handles escalation now.
                permission_overrides = meta.get("officev3_permissions_override") if isinstance(meta, dict) else None
                if permission_overrides:
                    log.warn(
                        "session/permissions",
                        session_id=session_id,
                        message=(
                            "officev3_permissions_override is deprecated and has no effect; "
                            "use in-band permission/request negotiation instead"
                        ),
                    )

                # Host-supplied filesystem context: workspace root and any
                # extra allowed directories the host wants this session to
                # see. This is *context*, not escalation — escalation still
                # goes through in-band permission/request.
                fs_meta = meta.get("filesystem_policy") if isinstance(meta, dict) else None
                if isinstance(fs_meta, dict):
                    swr = fs_meta.get("session_workspace_root")
                    extra_dirs = fs_meta.get("allowed_directories")
                    fs_scope = fs_meta.get("filesystem_scope")
                    if isinstance(swr, str) and not swr.strip():
                        swr = None
                    if isinstance(extra_dirs, list):
                        extra_dirs = tuple(d for d in extra_dirs if isinstance(d, str) and d.strip())
                    else:
                        extra_dirs = None
                    if not isinstance(fs_scope, str):
                        fs_scope = None
                    fs_meta = dict(
                        session_workspace_root=swr,
                        allowed_directories=extra_dirs,
                        filesystem_scope=fs_scope,
                    )
                    log.info(
                        "session/permissions",
                        session_id=session_id,
                        message=(
                            f"filesystem_policy applied: session_workspace_root={swr!r}, "
                            f"extra_dirs={extra_dirs!r}, scope={fs_scope!r}"
                        ),
                    )

                from box_agent.session_assembly import build_session_permission_policy
                effective_policy = build_session_permission_policy(
                    self._config, workspace, permission_mode,
                    fs_meta if isinstance(fs_meta, dict) else None,
                )

                # Managed executable verification reads disk; keep it off the
                # shared ACP loop so another session can still start or reply.
                perm_engine = await asyncio.to_thread(
                    build_permission_engine,
                    effective_policy,
                    workspace,
                    grant_store=grant_store,
                    engine_factory=PermissionEngine,
                )
                log.info("session/permissions", session_id=session_id,
                         message=f"PermissionEngine created: scope={effective_policy.filesystem_scope}, "
                                 f"openclaw={effective_policy.openclaw_import_enabled}, "
                                 f"swr={effective_policy.session_workspace_root!r}, "
                                 f"allowed_dirs={list(effective_policy.allowed_directories)!r}")
            except Exception as exc:
                log.error("permission/init", message=f"Failed to build PermissionEngine: {exc}")
                # Use a restrictive fallback engine (session_workspace scope, no openclaw)
                fallback_policy = CapabilityPolicy(
                    session_workspace_root=str(workspace),
                    builtin_skills_dir=managed_builtin_skills_dir(self._config),
                )
                effective_policy = fallback_policy
                perm_engine = await asyncio.to_thread(
                    build_permission_engine,
                    fallback_policy,
                    workspace,
                    grant_store=grant_store,
                    engine_factory=PermissionEngine,
                )
        elif permission_mode in elevated_permission_modes:
            log.warn(
                "session/permissions",
                session_id=session_id,
                message=(
                    "Unrestricted filesystem access enabled for this session; "
                    "dangerous commands still require approval"
                    if permission_mode == "unrestricted_filesystem"
                    else "Full access enabled for this session; permission checks are bypassed"
                ),
            )

        # RPC tools are host bindings; session tools and prompt are prepared by plugins.
        tools: list = []
        if not utility:
            followup_tool = self._mcp_apps.followup_tool(session_id)
            # Offered once an App card can exist (an App tool ran); see
            # local_tool_exposure.triggered_local_tools.
            followup_tool._model_exposure_direct = not self._config.tools.on_demand_tool_exposure
            tools.append(followup_tool)
        runtime_environment_tool = None
        if runtime_environment_enabled and not utility:
            from box_agent.tools.runtime_environment_tool import (
                RuntimeEnvironmentTool, RUNTIME_ENVIRONMENT_METHOD,
            )

            async def _runtime_request(payload: dict[str, Any]) -> dict[str, Any]:
                return await self._request_host_tool(
                    RUNTIME_ENVIRONMENT_METHOD, {**payload, "sessionId": session_id},
                    cancellable=host_operation_cancellation,
                )

            runtime_environment_tool = RuntimeEnvironmentTool(_runtime_request)
            tools.append(runtime_environment_tool)
        session_skill_loader = self._skill_loader
        # Desktop offers cloud Skill sync only before a session exists.
        check_cloud_skills = is_cloud_runtime() and not load_existing
        if expert_context is not None and session_skill_loader is not None:
            session_skill_loader = await session_skill_loader.awith_expert_skill_sources(
                expert_context.skill_names(), skill_directories=expert_context.skill_directories,
                defer_external=True,
                skill_bindings_by_directory=expert_context.skill_bindings_by_directory,
                skill_bindings_by_path=expert_context.skill_bindings_by_path,
                market_skill_bindings=expert_market_skill_bindings(meta, expert_context),
                dependency_market_skill_bindings=expert_dependency_market_bindings(meta, expert_context),
            )
            needs_external = bind_expert_skill_sources(meta, expert_context, session_skill_loader)
            if check_cloud_skills and needs_external:
                # An upload may have completed since the shared catalog was
                # published. Never report an inconclusive scan as "missing".
                refreshed = await session_skill_loader.avalidate_references((), allow_stale=False)
                if refreshed.timed_out:
                    raise RequestError(-32602, "Expert Skill catalog refresh timed out", {
                        "code": "SKILL_VALIDATION_TIMEOUT",
                    })
        connector_skill_grants: set[str] = set()
        skillhub_search_tool: SkillHubSearchTool | None = None
        if skillhub_search_enabled and not utility:

            async def _search_skillhub(payload: dict[str, Any]) -> dict[str, Any]:
                return await self._request_skillhub_search(
                    session_id, payload, cancellable=host_operation_cancellation,
                )

            skillhub_search_tool = SkillHubSearchTool(
                _search_skillhub,
                installation_available=skillhub_install_enabled,
            )
            tools.append(skillhub_search_tool)
            if skillhub_install_enabled:

                async def _install_skillhub(payload: dict[str, Any]) -> dict[str, Any]:
                    return await self._request_skillhub_install(
                        session_id, payload, cancellable=host_operation_cancellation,
                    )

                tools.append(
                    SkillHubInstallTool(
                        _install_skillhub,
                        candidate_provider=skillhub_search_tool.candidate,
                        candidate_list_provider=skillhub_search_tool.candidates,
                        skill_loader=session_skill_loader,
                    )
                )

        from box_agent.tools.connector_discovery import (
            ConnectorDiscovery, bind_discovery_mode, resolve_discovery_mode,
        )

        def prepare_connector_discovery(session_log, *, new_session):
            configured_tool_version = self._config.agent.tool_interface_version
            discovery_mode = resolve_discovery_mode(
                session_log,
                requested=connector_discovery_requested and not utility,
                new_session=new_session,
                tool_version=(
                    session_log.resolve_tool_interface_version(configured_tool_version)
                    if session_log is not None else configured_tool_version
                ),
            )
            if discovery_mode and connector_discovery_requested and not utility:
                async def search_market(queries: list[str]) -> dict[str, Any]:
                    return await self._request_host_tool(
                        "session/connector_search", {"sessionId": session_id, "queries": queries},
                        cancellable=host_operation_cancellation,
                    )

                discovery = ConnectorDiscovery(
                    lambda: selected_connector_ids,
                    recommendation_supported=connector_recommendation_requested,
                    market_search=search_market if connector_search_enabled else None,
                )
                discovery.update(meta.get("connector_discovery"))
                return discovery
            return None

        connector_discovery = None

        def skill_access_filter(skill):
            return _connector_skill_is_granted(
                skill, connector_skill_grants, connector_discovery
            ) and (connector_discovery is None or _connector_skill_is_available(
                skill, selected_connector_ids, connector_discovery
            ))

        process_owner_id = f"acp-runtime-{uuid4().hex}"

        if device_enabled:
            from box_agent.device_delegation import DeviceDelegations, DeviceTool, TOOL_NAMES

        def preflight_expert_dependencies(session_log: SessionLog | None) -> str | None:
            # Check a saved device selection before retiring an existing session.
            if load_existing and session_log is not None:
                selections = list(session_log.events_of_type("device/expert-selection"))
                if selections:
                    if expert_context is not None:
                        raise RequestError(-32602, "INVALID_DEVICE_EXPERT")
                    return selections[-1]["data"].get("id")
            if expert_context is None:
                return None
            expert_tools = set(TOOL_NAMES.values()) if device_enabled else set()
            if not utility:
                expert_tools.update(tool.name for tool in [*self._base_tools, *tools])
                runtime_context = build_skill_runtime_context(
                    sandbox_mode=session_sandbox_mode, env_context=env_context,
                )
                expert_tools.update(resolve_workspace_tool_availability(
                    self._config, sandbox_mode=session_sandbox_mode,
                    session_mode=session_mode, llm=session_llm,
                    runtime_env=runtime_context.env(), process_owner_id=process_owner_id,
                ))
                # Restored logs pin the same interface used by Agent registration.
                tool_version = self._config.agent.tool_interface_version
                if session_log is not None:
                    tool_version = session_log.resolve_tool_interface_version(tool_version)
                expert_tools.update(resolve_agent_tool_availability(
                    tool_interface_version=tool_version,
                ))
            try:
                validate_expert_dependencies(
                    meta, expert_context, session_skill_loader, expert_tools,
                    defer_skill_reads=not check_cloud_skills,
                )
            except ExpertDependencyError as exc:
                raise RequestError(-32602, "Expert dependencies are not ready", {
                    "code": exc.code, "dependencies": exc.dependencies,
                }) from None
            return None

        # Existing logs pin connector mode. Preflight before retiring their live
        # session; cold sessions use the real opened log below, including resume.
        expert_preflight_complete = expert_context is not None and previous is not None
        if expert_preflight_complete:
            connector_discovery = prepare_connector_discovery(previous.agent.session_log, new_session=False)
            saved_expert_id = await asyncio.to_thread(preflight_expert_dependencies, previous.agent.session_log)

        recovery_storage = not load_existing and meta.get("recoverSessionStorage") is True
        recovery_prompt = _RECOVERY_PROMPT if recovery_storage or _RECOVERY_SESSION_ID.fullmatch(upstream_session_id) else None
        session_log: SessionLog | None = None
        session_projection = None
        session_log_restored = False
        auto_title_pending, session_title = not utility, None
        resumed = False
        session_jobs = self._job_registries.get(bash_process_owner_id) or BackgroundJobRegistry(
            owner_id=bash_process_owner_id,
        )
        if upstream_session_id:
            for existing_handle, existing_state in list(self._sessions.items()):
                if existing_state.upstream_session_id != upstream_session_id and existing_handle != session_id:
                    continue
                existing_log = existing_state.agent.session_log
                if existing_log is not None:
                    existing_log.assert_workspace(workspace)
                if replay_backup is not None:
                    # Keep the old route for a host retry without enabling automatic wake.
                    replay_backup[existing_handle] = replace(
                        existing_state.dormant_snapshot(retain_params=False),
                        pending_after_cancel=existing_state.pending_model,
                    )
                await self._release_session(existing_handle, existing_state, close_browser=True, rebinding=True)

            def open_log():
                # Retain ownership even if cancellation arrives before the
                # worker's result is delivered to this coroutine.
                nonlocal session_log
                session_root = state_path("recovered-sessions") if recovery_storage else _session_storage_root(upstream_session_id)
                if load_existing:
                    session_log, projection = SessionLog.open_with_projection(
                        session_root, session_id=upstream_session_id, cwd=workspace, recover=False,
                    )
                    return projection, True
                session_log = SessionLog.create(
                    session_root, session_id=upstream_session_id, cwd=workspace,
                )
                return session_log.replay(), False

            try:
                try:
                    session_projection, resumed = await run_session_io(open_log)
                except FileNotFoundError:
                    raise
                except OSError as exc:
                    raise _session_storage_error(exc, "open") from exc
                if resumed:
                    if session_log.path.is_relative_to(state_path("recovered-sessions")):
                        recovery_prompt = _RECOVERY_PROMPT
                    if not utility:
                        auto_title_pending, session_title = await run_session_write(
                            session_log, restore_title, session_log, session_projection.has_messages,
                        )
                    # Validate Skill sources before resume repair appends records.
                    restore_loader = (session_skill_loader if session_skill_loader is not None
                                      else AgentService.resolve_skill_loader(self._base_tools))
                    await SkillRuntime(restore_loader, allow_partial_restore=True).arestore_records(session_projection.skills)
                    session_log_restored = session_projection.has_messages
                    try:
                        session_jobs.attach_session_log(session_log)
                        owned_jobs = session_jobs.recovery_snapshot()
                        session_projection = await run_session_write(
                            session_log, session_log.prepare_resume_projection, session_projection,
                            **({"owned_jobs": owned_jobs} if owned_jobs else {}),
                        )
                    except OSError as exc:
                        raise _session_storage_error(exc, "restore") from exc
            except BaseException as error:
                session_jobs.attach_session_log(None)
                if session_log is not None:
                    try:
                        await run_session_write(session_log, session_log.close)
                    except OSError as cleanup_error:
                        from box_agent.session_assembly import attach_cleanup_error

                        attach_cleanup_error(error, cleanup_error)
                raise
            if resumed:
                if session_log.recovery_source is not None:
                    recovery_prompt = _RECOVERY_PROMPT
                    log.info(
                        "session/recovered", session_id=session_id,
                        source=str(session_log.recovery_source),
                    )

        diagnostic_events = []
        trace_writer = None

        def emit_diagnostic(event, data):
            if trace_writer is None:
                diagnostic_events.append((event, data))
            else:
                trace_writer.write(event, data=data)

        # Resolve the module-level factory at session creation time, matching
        # the historical direct ``Agent(...)`` call and its test hook.
        state = None
        try:
            if not expert_preflight_complete:
                connector_discovery = prepare_connector_discovery(session_log, new_session=not resumed)
                saved_expert_id = await asyncio.to_thread(preflight_expert_dependencies, session_log)
            state = await SessionState.open(
                config=self._config,
                runtime=self._plugin_runtime,
                options=SessionOptions(
                    profile="acp", workspace_dir=workspace, token_limit=session_token_limit,
                    utility=utility, sandbox_mode=session_sandbox_mode,
                    memory_tenant_id=memory_meta.get("tenant_id"),
                    memory_user_id=memory_meta.get("user_id"),
                    session_mode=session_mode, allow_full_access=session_allow_full_access,
                    permission_mode=permission_mode, effective_policy=effective_policy,
                    process_owner_id=process_owner_id,
                    workspace_layout=_normalize_workspace_layout(meta.get("workspace_layout") if isinstance(meta, dict) else None),
                    follow_up_suggestions_enabled=follow_up_suggestions_enabled,
                    auto_resolve_decisions=auto_resolve_decisions,
                ),
                host=HostBindings(
                    llm_client=session_llm, summary_llm=summary_llm,
                    base_tools=self._base_tools, system_prompt=self._system_prompt,
                    agent_identity=self._agent_identity,
                    memory_manager=self._memory, hooks=self._hooks,
                    skill_loader=session_skill_loader, mcp_task=self._mcp_task,
                    skill_task=self._skill_task, session_log=session_log,
                    workspace_tools_factory=partial(add_workspace_tools, job_registry=session_jobs),
                    skill_access_filter=skill_access_filter,
                    skill_catalog_filter=lambda skill: _connector_skill_is_available(
                        skill, selected_connector_ids, connector_discovery
                    ),
                    extra_tools=tools,
                    prompt_suffix="\n\n".join(part for part in (
                        HARD_CAPABILITY_GAP_PROMPT if skillhub_search_tool else None,
                        recovery_prompt,
                    ) if part) or None,
                    output=lambda msg: sys.stderr.write(msg + "\n"),
                    diagnostics=emit_diagnostic,
                ),
                agent_factory=Agent,
                session_projection=session_projection,
                allowed_connector_ids_provider=lambda: frozenset(
                    connector_id for connector_id in _connected_connector_ids(selected_connector_ids)
                    if connector_discovery is None or connector_discovery.permitted(connector_id)
                ),
                connector_discovery=connector_discovery,
                connector_skill_grants=connector_skill_grants,
                selected_connector_ids=selected_connector_ids,
                connector_statuses=connector_statuses,
                connector_status_unavailable=connector_status_unavailable,
                utility_session=utility,
                session_llm=session_llm,
                summary_llm=summary_llm,
                session_mode=session_mode,
                llm_binding=llm_binding,
                pending_model=pending_model,
                hosted_level_target=hosted_level_target,
                permission_engine=perm_engine, grant_store=grant_store,
                thinking_enabled=deep_think,
                reasoning_effort=reasoning_effort,
                raccoon_thinking_level=raccoon_thinking_level,
                execution_profile=execution_profile,
                env_context=env_context,
                expert_context=expert_context,
                upstream_session_id=upstream_session_id,
                current_task_id=initial_task_id,
                upstream_title=upstream_title,
                auto_title_pending=auto_title_pending, session_title=session_title,
                title_delivered=bool(previous and previous.title_delivered and previous.session_title == session_title),
                force_plan_start=force_plan_start,
                require_plan_approval=require_plan_approval,
                follow_up_suggestions_enabled=follow_up_suggestions_enabled,
                continuation_applied=session_log_restored,
                mcp_fallback_tools=dict(self._base_mcp_fallback_tools),
            )
            if connector_discovery is not None:
                await run_session_write(
                    session_log, bind_discovery_mode, session_log, requested=True, new_session=not resumed,
                    tool_version=state.agent.tool_interface_version,
                )
            agent = state.agent
            if device_expert is not None:
                if saved_expert_id is not None and saved_expert_id != device_expert["id"]:
                    raise RequestError(-32602, "DEVICE_EXPERT_MISMATCH")
                if saved_expert_id is None and agent.session_log is not None:
                    def save_selection():
                        agent.session_log.append("device/expert-selection", {"id": device_expert["id"]}, ignorable=True)
                        agent.session_log.flush()
                    await run_session_write(agent.session_log, save_selection)
            state.device_expert_id = device_expert["id"] if device_expert is not None else saved_expert_id
            sessions = list(agent.session_log.events_of_type("device/expert-session")) if agent.session_log else []
            if sessions:
                state.device_expert_session_id = sessions[-1]["data"].get("sessionId")
                state.device_expert_device_id = sessions[-1]["data"].get("deviceId")
            if resumed:
                replay = self._session_replays.get(session_id)
                source, state.pending_plan_approval = await run_session_io(
                    _restored_turn_state, session_log, replay.stop if replay is not None else None,
                )
                _bind_user_source_text(state, source)
            session_skill_loader = state.skill_loader
            if device_enabled:
                state.device_delegations = DeviceDelegations(
                    session_id, self._conn.ext_method,
                    lambda: state.current_turn_id if state.turn_active and not state.cancelled else "",
                    agent.session_log, cwd=params.cwd,
                )
                self._configure_device_state_updates(session_id, state, meta)
                if agent.session_log is not None:
                    for event in reversed(agent.session_log._active_events()):
                        if event["type"] == "surface/reset":
                            break
                        if event["type"] == "turn/end":
                            state.waiting_for_user_input = (
                                event["data"].get("reason", {}).get("kind") == StopReason.WAITING_FOR_USER.value
                            )
                            break
                state.inject_queue.request_injections = state.device_delegations.request_injections
                state.inject_queue.model_response_receipts = state.device_delegations.response_receipts
                state.inject_queue.on_model_commit = state.device_delegations.confirm_receipts
                for action in TOOL_NAMES:
                    tool = DeviceTool(
                        state.device_delegations, action, on_demand=self._config.tools.on_demand_tool_exposure,
                    )
                    agent.tools[tool.name] = tool
            from box_agent.tools.file.verify_excel_tool import VerifyExcelTool
            from box_agent.tools.jupyter_tool import JupyterSandboxTool

            tools = list(agent.tools.values())
            if runtime_environment_tool is not None:

                def _apply_runtime_environment(values: dict[str, str]) -> dict[str, str] | None:
                    shell = None
                    for runtime_tool in agent.tools.values():
                        if isinstance(runtime_tool, (BashTool, JupyterSandboxTool, VerifyExcelTool)):
                            runtime_tool.update_runtime_env(values)
                        if isinstance(runtime_tool, BashTool):
                            shell = {
                                "name": runtime_tool.shell_name,
                                "instruction": (
                                    f"Subsequent bash tool calls must use {runtime_tool.shell_name} syntax. "
                                    "When managed Python is ready, invoke it as "
                                    f"{managed_python_shell_command(runtime_tool.shell_name)}."
                                ),
                            }
                    return shell

                runtime_environment_tool.apply_environment = _apply_runtime_environment
                runtime_environment_tool.workspace_dir = workspace
                for runtime_tool in tools:
                    if isinstance(runtime_tool, JupyterSandboxTool):
                        runtime_environment_tool.runtime_env.update(runtime_tool.runtime_env)
                        runtime_tool.runtime_preparer = runtime_environment_tool.ensure_python
            for tool in tools:
                if isinstance(tool, SkillHubInstallTool):
                    tool._skill_loader = session_skill_loader

            if skillhub_search_tool is not None:
                skillhub_search_tool.set_snapshot_provider(
                    lambda: capability_snapshot(agent, session_skill_loader)
                )

            if initial_goal_request is not None:
                goal_result = await run_session_write(
                    agent.session_log, self._apply_goal_action, agent, initial_goal_request,
                )
                if "error" in goal_result:
                    log.warn(
                        "session/goal_init_error",
                        session_id=session_id,
                        message=str(goal_result["error"]),
                    )
                else:
                    goal_payload = goal_result.get("goal") or {}
                    log.info(
                        "session/goal_init",
                        session_id=session_id,
                        status=goal_payload.get("status"),
                    )

            trace_writer = SessionTraceWriter(
                session_id=upstream_session_id or session_id,
                acp_session_id=session_id,
            )
            state.trace_writer = trace_writer
            async def prepare_images(paths, text):
                return await self._run_image_attachment_tool(
                    state=state, session_id=session_id, turn_id=state.current_turn_id,
                    user_text=text, prompt_meta={"image_attachment_paths": paths},
                )
            state.agent._input_image_preparer = prepare_images
            trace_writer.write(
                "session.start",
                data={
                    "workspace": str(workspace),
                    "session_mode": session_mode,
                    "execution_profile": execution_profile,
                    "title": upstream_title,
                    "utility": utility,
                    "context_window": session_context_window,
                    "max_output_tokens": session_max_output_tokens,
                    "context_token_limit": session_token_limit,
                },
            )

            for event, data in diagnostic_events:
                trace_writer.write(event, data=data)
            diagnostic_events.clear()

            tool_names = [t.name for t in tools]
            log.info("session/new", session_id=session_id, message=f"Session ready, {len(tools)} tools: {', '.join(tool_names)}")
            for tool in tools:
                if isinstance(tool, ReportExecutionResultTool):
                    # Older hosts drop an unknown outcome; only declared hosts get partial.
                    tool.partial_supported = execution_result_partial

            kwargs: dict[str, Any] = {"session_id": session_id}
            response_meta: dict[str, Any] = {}
            response_meta["capabilities"] = {
                "session_continuation_versions": [1],
                "history_revision_versions": [1],
                "managed_mcp_config_versions": [1],
                "change_checkpoint_versions": [1],
                "execution_result_partial_versions": [1],
            }
            response_meta["history_revision_id"] = session_log.current_revision() if session_log else "initial"
            if "user_decision_mode" in meta:
                response_meta["user_decision_mode"] = (
                    "auto_default" if auto_resolve_decisions else "interactive"
                )
            if state.device_delegations is not None:
                response_meta["capabilities"]["deviceStateUpdateVersions"] = [1]
            if skillhub_search_enabled:
                response_meta["capabilities"]["skillhub_search_versions"] = [
                    SKILLHUB_SEARCH_CAPABILITY_VERSION
                ]
            if skillhub_install_enabled:
                response_meta["capabilities"]["skillhub_install_versions"] = [
                    SKILLHUB_INSTALL_CAPABILITY_VERSION
                ]
            if runtime_environment_tool is not None:
                response_meta["capabilities"]["runtime_environment_versions"] = [1]
            if host_operation_cancellation:
                response_meta["capabilities"]["host_operation_cancellation_versions"] = [1]
            if connector_discovery is not None:
                response_meta["capabilities"]["connector_discovery_versions"] = [1]
            skills = (
                session_skill_loader.list_skills_metadata(include_connector=False)
                if session_skill_loader is not None
                else self._skills_meta()
            )
            if skills is not None:
                response_meta["skills"] = skills
            if expert_context is not None:
                response_meta["expert_context"] = expert_context.to_metadata()
            if state.device_expert_id is not None:
                response_meta["deviceExpert"] = {"id": state.device_expert_id}
            if agent.goal is not None:
                response_meta["goal"] = _goal_payload(agent)
            if response_meta:
                kwargs["field_meta"] = response_metadata(response_meta)
            response = NewSessionResponse(**kwargs)
            state.session_capabilities = response.field_meta["capabilities"].copy()
            if wake_target:
                # A cancelled lookup must not replace a saved choice after its prompt returned.
                waking = self._waking_prompts.get(session_id)
                if waking and waking[1].is_set():
                    raise asyncio.CancelledError
                # Reject invalid input before consuming the dormant snapshot.
                validate_wake(state)
        except BaseException as error:
            session_jobs.attach_session_log(None)
            from box_agent.session_assembly import attach_cleanup_error

            # Until publication, this initializer owns both the managed session
            # and the log lock, including failures in diagnostics/response setup.
            if state is not None:
                try:
                    await state.aclose()
                except BaseException as cleanup_error:
                    attach_cleanup_error(error, cleanup_error)
            if session_log is not None:
                try:
                    await run_session_write(session_log, session_log.close)
                except BaseException as cleanup_error:
                    attach_cleanup_error(error, cleanup_error)
            if isinstance(error, OSError) and error.filename and Path(error.filename) == workspace:
                raise _session_storage_error(error, "workspace") from error
            raise
        prepare_memory = getattr(state.memory_runtime, "prepare_session", None)
        if callable(prepare_memory) and not utility:
            try:
                prepare_memory(state.agent.session_log, upstream_session_id or session_id)
            except Exception:
                log.warn("memory", message="Native preload unavailable")
        binding = dict(meta)
        for key in ("goal", "goalObjective", "goal_objective"):
            binding.pop(key, None)  # Creation actions must never be replayed.
        state.resume_params = params.model_copy(update={"field_meta": binding})
        state.host_can_resume = meta.get("idle_session_resume") is True
        if pending_model is not None or wake_target:
            # A deferred restore still uses the old model. A direct wake already switched.
            state.remember_model_binding(changed=wake_target)
        state.last_used = perf_counter()
        # Neither handle may wake the old configuration during replay.
        for handle in (session_id, alias):
            if handle is not None and handle in self._dormant:
                snapshot = self._dormant.pop(handle)
                if replay_backup is not None:
                    replay_backup[handle] = snapshot
        if internal_wake and not wake_target:
            state.pending_model = sleeping.pending_after_cancel
        # Load and resume both rebind an existing log. Neither may wake before
        # resume selects its org; load stays replay-only until an execution request.
        state.device_auto_wake_enabled = not load_existing
        if sleeping is not None and sleeping.device_wake_orgs is not None and state.device_delegations is not None:
            for turn, org in sleeping.device_wake_orgs.items():
                state.device_delegations.bind_turn_org(turn, org)
        session_jobs.attach_session_log(session_log)
        state.job_registry = session_jobs
        self._job_registries[bash_process_owner_id] = session_jobs
        self._sessions[session_id] = state
        if not load_existing:
            self._start_session_title(session_id, state)
            if state.device_delegations is not None:
                state.device_delegations.bind_pending_org(current_request_org() or "")
                state.device_delegations.retry_stopped_cancellations()
                self._enable_device_approvals(state)
            self._schedule_device_wake(session_id, state)
        return response

    @staticmethod
    def _legacy_handle(upstream: str) -> str:
        return "acp-v1-" + base64.urlsafe_b64encode(upstream.encode()).decode().rstrip("=")

    @classmethod
    def _upstream_from_handle(cls, session_id: str) -> str:
        try:
            if session_id.startswith("acp-v1-"):
                if len(session_id) > 4096:
                    raise ValueError("UNKNOWN_SESSION_ID")
                encoded = session_id[len("acp-v1-"):]
                upstream = base64.b64decode(encoded + "=" * (-len(encoded) % 4), altchars=b"-_", validate=True).decode()
                if not upstream or cls._legacy_handle(upstream) != session_id:
                    raise ValueError("UNKNOWN_SESSION_ID")
            else:
                parsed = UUID(session_id)
                if parsed.version != 7 or str(parsed) != session_id:
                    raise ValueError("UNKNOWN_SESSION_ID")
                upstream = session_id
        except (ValueError, UnicodeError) as exc:
            raise RequestError(-32602, "UNKNOWN_SESSION_ID") from exc
        return upstream

    @classmethod
    def _is_session_handle(cls, session_id: str) -> bool:
        if session_id.startswith("acp-v1-"):
            return True
        try:
            cls._upstream_from_handle(session_id)
        except RequestError:
            return False
        return True

    @asynccontextmanager
    async def _restore_session(
        self, cwd: str, session_id: str, mcp_servers=None, additional_directories=None, **meta: Any,
    ) -> AsyncIterator[NewSessionResponse]:
        """Keep the original route until load or resume finishes replaying."""
        self._require_accepting_requests()
        upstream = self._upstream_from_handle(session_id)
        meta = request_metadata(meta)
        params = NewSessionRequest(cwd=cwd, mcp_servers=mcp_servers or [],
                                   additional_directories=additional_directories,
                                   field_meta=meta)
        backup: dict[str, _DormantSession] = {}
        try:
            # Stay in the caller's managed task. A separate binding task could publish
            # the new route and finish just before cancellation reaches its waiter.
            response = await self._new_session_with_binding(
                params, session_id=session_id, stored_id=upstream, replay_backup=backup,
            )
        except SessionLogInUseError as exc:
            data = {"code": "SESSION_BUSY", "resource": "writer_lock"}
            winerror = getattr(exc.__cause__, "winerror", None)
            if winerror is not None:
                data["winerror"] = winerror
            raise RequestError(-32012, "SESSION_BUSY", data) from exc
        except (FileNotFoundError, SessionLogCorrupted, SessionLogReplayError, SessionLogWorkspaceMismatch) as exc:
            code = ("UNKNOWN_SESSION_ID" if isinstance(exc, FileNotFoundError) else
                    "SESSION_WORKSPACE_MISMATCH" if isinstance(exc, SessionLogWorkspaceMismatch) else
                    "SESSION_LOG_CORRUPTED")
            raise RequestError(-32012, code, {"code": code}) from exc

        try:
            yield response
        except BaseException:
            # Replay failure closes the temporary writer before returning control.
            self._dormant.update(backup)
            raise

    async def _resume_running_session(
        self, cwd: str, session_id: str, meta: dict[str, Any],
    ) -> ResumeSessionResponse | None:
        """Reconnect an in-flight prompt without replacing its binding."""
        if session_id not in self._sessions:
            return None
        self._require_accepting_requests()
        self._upstream_from_handle(session_id)
        _validate_session_thinking_meta(request_metadata(meta))
        workspace = Path(cwd or self._config.agent.workspace_dir).expanduser()
        if not workspace.is_absolute():
            workspace = await run_session_io(_session_workspace_path, str(workspace))
        # Re-read after any path resolution; the original request may have ended.
        self._require_accepting_requests()
        state = self._sessions.get(session_id)
        if state is None:
            return None
        prompt_running = (
            state._prompt_in_progress and state._prompt_finished is not None
            and not state._prompt_finished.done()
        )
        if not (prompt_running or state.turn_active or state.run_handle.is_active):
            return None
        if (
            state._closed or state._closing or state._mcp_apps_closing
            or state._history_edit_in_progress or state.extension_calls
            or session_id in self._retirements or session_id in self._session_replays
            or session_id in self._waking_prompts
            or state.upstream_session_id in self._session_bindings_in_progress
            or any(session_id in binding.handles for binding in self._session_bindings_in_progress.values())
        ):
            raise _session_busy_error(session_id)
        session_log = state.agent.session_log
        try:
            if session_log is not None:
                session_log.assert_workspace(workspace)
        except SessionLogWorkspaceMismatch as exc:
            raise RequestError(-32012, "SESSION_WORKSPACE_MISMATCH", {
                "code": "SESSION_WORKSPACE_MISMATCH",
            }) from exc
        # Reconnect only: keep the original task, writer, configuration and org.
        response_meta: dict[str, Any] = {
            "capabilities": state.session_capabilities.copy(),
            "historyRevisionId": session_log.current_revision() if session_log else "initial",
            "turnId": state.prompt_target_turn or state.current_turn_id,
            "runStatus": "running",
        }
        if state.device_expert_id is not None:
            response_meta["deviceExpert"] = {"id": state.device_expert_id}
        if "device" in meta:
            self._configure_device_state_updates(session_id, state, meta)
        if state.device_delegations is not None:
            # No await after sampling the live turn: a slow card transport must
            # not return a stale running receipt after the prompt has finished.
            state.device_delegations.queue_state_replay()
        return ResumeSessionResponse(field_meta=response_meta)

    @_with_request_org
    async def resume_session(
        self, cwd: str, session_id: str, mcp_servers=None, additional_directories=None, **meta: Any,
    ) -> ResumeSessionResponse:
        """Restore context, optionally replaying from an inclusive turn cursor."""
        replay_requested = "replayFromTurnId" in meta
        replay_from = meta.pop("replayFromTurnId", None)
        if replay_requested and (not isinstance(replay_from, str) or not replay_from.strip()):
            raise RequestError(-32602, "replayFromTurnId must be a non-empty string",
                               {"code": "INVALID_REPLAY_CURSOR"})
        if not replay_requested:
            running = await self._resume_running_session(cwd, session_id, meta)
            if running is not None:
                return running

        async def restore_and_replay() -> NewSessionResponse:
            async with self._restore_session(cwd, session_id, mcp_servers, additional_directories, **meta) as response:
                if replay_from is not None:
                    await self._replay_session_history(session_id, replay_from_turn_id=replay_from)
                return response

        response = await self._start_session_binding(restore_and_replay())
        state = self._sessions[session_id]
        self._start_session_title(session_id, state)
        if state.device_delegations is not None:
            state.device_delegations.bind_pending_org(current_request_org() or "", replace=True)
            state.device_auto_wake_enabled = True
            state.device_delegations.retry_stopped_cancellations()
            self._enable_device_approvals(state)
            self._schedule_device_wake(session_id, state)
            if replay_from is None:
                await state.device_delegations.replay_states()
        if replay_from is not None:
            return ResumeSessionResponse(field_meta={
                **(response.field_meta or {}), "replayed": True, "replayFromTurnId": replay_from,
            })
        return ResumeSessionResponse(field_meta=response.field_meta)

    @_with_request_org
    async def load_session(
        self, cwd: str, session_id: str, mcp_servers=None, additional_directories=None, **meta: Any,
    ) -> LoadSessionResponse:
        """Open and replay existing facts; never create a missing session or run tools."""
        self._require_accepting_requests()
        request_id = meta.pop("replayRequestId", None)
        if request_id is not None and not _valid_replay_request_id(request_id):
            raise RequestError(-32602, "Invalid replay request ID")
        if session_id in self._session_replays:
            raise _session_busy_error(session_id, rebinding=True)
        stop = Event()

        async def restore_and_replay() -> LoadSessionResponse:
            started = perf_counter()
            async with self._restore_session(cwd, session_id, mcp_servers, additional_directories, **meta) as response:
                log.info("session/replay", session_id=session_id, request_id=request_id,
                         phase="bound", duration_ms=round((perf_counter() - started) * 1000))
                await self._replay_session_history(session_id, request_id=request_id, stop=stop)
            state = self._sessions[session_id]
            if state.session_title and state.session_title.title is not None:
                self._start_session_title(session_id, state)
            return LoadSessionResponse(field_meta={**(response.field_meta or {}), "replayed": True})

        task = asyncio.create_task(restore_and_replay(), name="acp-session-load")
        replay = self._session_replays[session_id] = _SessionReplay(request_id, stop, task)
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            if task.cancelled() and stop.is_set():
                raise RequestError(-32012, "SESSION_REPLAY_CANCELLED", {"code": "SESSION_REPLAY_CANCELLED"}) from None
            replay.cancel()
            await asyncio.gather(task, return_exceptions=True)
            raise
        finally:
            if self._session_replays.get(session_id) is replay:
                self._session_replays.pop(session_id)
            self._trim_idle_sessions()

    async def _replay_session_history(
        self, session_id: str, *, replay_from_turn_id: str | None = None,
        request_id: int | str | None = None, stop: Event | None = None,
    ) -> None:
        """Send retained history using the same wire format for load and resume."""
        state = self._sessions[session_id]
        state._prompt_in_progress = True
        replay_device_inputs = state.device_delegations is not None or self._device_delegation_receiver
        started = perf_counter()

        def checkpoint() -> None:
            if stop is not None and stop.is_set():
                raise asyncio.CancelledError

        def prepare_history():
            session_log = state.agent.session_log
            events = session_log._active_events(checkpoint=checkpoint)
            history = session_log.history_messages(events=events, checkpoint=checkpoint)
            replay_status = {}
            anchors = {}
            seen_wakes = set()
            bound_turn = None
            for event in events:
                checkpoint()
                kind, data = event["type"], event["data"]
                if kind == "surface/reset":
                    bound_turn = None
                    anchors.clear()
                    seen_wakes.clear()
                    replay_status.clear()
                elif (wake_id := device_wake_turn_id(kind, data)) is not None:
                    # Legacy compaction copies may repeat the original input facts.
                    if wake_id not in seen_wakes:
                        bound_turn = wake_id
                        seen_wakes.add(wake_id)
                        anchors[event["seq"]] = wake_id
                elif kind == "turn/binding":
                    bound_turn = data.get("turn_id")
                elif kind == "turn/end" and bound_turn:
                    replay_status[bound_turn] = {"completed": "complete", "aborted": "cancelled",
                                                 "error": "error"}.get(data.get("reason", {}).get("kind"), "interrupted")
            # Derive cursors only from the effective display history. Older logs
            # may have no input facts; a stable cursor keeps load and resume aligned.
            hidden_inputs = set()
            for seq, message, _ in history:
                facts = message.input_facts or {}
                delegated = facts.get("kind") in _DEVICE_INPUT_KINDS
                if message.role == "user" and facts.get("kind") != "user_supplement" and (
                    message.source == "user" or delegated
                ):
                    anchors[seq] = facts.get("id") or str(uuid5(NAMESPACE_URL, f"box-agent:{session_id}:{seq}"))
                    if delegated and not replay_device_inputs and message.source != "user":
                        # Replies retain their turn identity even if this host hides the runtime input.
                        hidden_inputs.add(seq)
            if history and (not anchors or history[0][0] < min(anchors)):
                seq = history[0][0]
                anchors[seq] = str(uuid5(NAMESPACE_URL, f"box-agent:{session_id}:{seq}"))
            if replay_from_turn_id is not None:
                starts = [seq for seq, identifier in anchors.items()
                          if identifier == replay_from_turn_id and seq not in hidden_inputs]
                if len(starts) != 1:
                    raise RequestError(-32602, "REPLAY_CURSOR_NOT_FOUND", {
                        "code": "REPLAY_CURSOR_NOT_FOUND", "turnId": replay_from_turn_id,
                    })
                history = [item for item in history if item[0] >= starts[0]]
            return history, replay_status, sorted(anchors.items())

        try:
            history, replay_status, turn_anchors = await run_session_write(state.agent.session_log, prepare_history)
            log.info("session/replay", session_id=session_id, request_id=request_id,
                     phase="history_ready", duration_ms=round((perf_counter() - started) * 1000))
            replay_turn_id = None
            anchors = iter(turn_anchors)
            anchor = next(anchors, None)
            sent = 0
            for seq, message, saved_data in history:
                while anchor is not None and anchor[0] <= seq:
                    replay_turn_id = anchor[1]
                    anchor = next(anchors, None)
                assert replay_turn_id is not None
                updates = []
                record = message.input_facts or {}
                origin_kind = record.get("kind") if replay_device_inputs else None
                if message.role == "user" and (
                    message.source == "user" or origin_kind in _DEVICE_INPUT_KINDS
                ):
                    record = message.input_facts
                    blocks = record["blocks"] if record else [{"type": "text", "text": str(message.content)}]
                    for block in blocks:
                        if block["type"] == "image":
                            # Reuse retained immutable bytes; no attachment tool or upload.
                            refs = (record or {}).get("images", [])
                            index = block.get("imageIndex", -1)
                            if 0 <= index < len(refs):
                                try:
                                    image = await run_session_io(
                                        lambda: state.agent.image_context.store.load_block(refs[index]),
                                    )
                                    block = {"type": "image", "data": image["data"], "mimeType": image["media_type"]}
                                except (OSError, ValueError):
                                    block = {"type": "text", "text": "[Image unavailable in saved history]"}
                            else:
                                block = {"type": "text", "text": "[Image unavailable in saved history]"}
                        updates.append(UserMessageChunk(session_update="user_message_chunk", content=block))
                    # Attachment preparation ran before user/message was committed.
                    # Replay its saved result alongside that atomic input, never rerun it.
                    image_tool = (record or {}).get("image_tool")
                    if image_tool:
                        updates.append(start_tool_call(image_tool["toolCallId"], image_tool["name"],
                                                       raw_input=image_tool["arguments"]))
                        updates.append(update_tool_call(image_tool["toolCallId"],
                            status="completed" if image_tool["success"] else "failed",
                            content=[tool_content(text_block(image_tool["content"]))]))
                elif message.role == "assistant":
                    if message.content:
                        updates.append(update_agent_message(text_block(str(message.content))))
                    for call in message.tool_calls or []:
                        updates.append(start_tool_call(call.id, call.function.name, raw_input=call.function.arguments))
                elif message.role == "tool":
                    failed = bool(saved_data.get("error")) or saved_data.get("result", {}).get("success") is False
                    updates.append(update_tool_call(message.tool_call_id, status="failed" if failed else "completed",
                                                    content=[tool_content(text_block(str(message.content)))]))
                for index, update in enumerate(updates):
                    update.field_meta = {
                        "replay": True, "eventId": f"{seq}:{index}",
                        "turnStatus": replay_status.get(replay_turn_id, "interrupted"),
                    }
                    if request_id is not None:
                        update.field_meta["replayRequestId"] = request_id
                    tool_error = saved_data.get("error")
                    if (message.role == "tool" and isinstance(tool_error, dict)
                            and tool_error.get("code") == TOOL_OUTCOME_UNKNOWN):
                        update.field_meta["toolOutcomeUnknown"] = True
                    if message.input_facts and message.input_facts.get("kind") == "user_supplement":
                        update.field_meta.update(inputKind="user_supplement", inputId=message.input_facts["id"])
                    elif origin_kind in _DEVICE_INPUT_KINDS:
                        update.field_meta.update(inputKind=origin_kind, inputSource=message.source,
                                                 inputId=message.input_facts["id"])
                        update.field_meta["deviceDelegation"] = message.input_facts["deviceDelegation"]
                    call_id = getattr(update, "tool_call_id", None)
                    if isinstance(call_id, str):
                        app_marker = self._mcp_apps.marker(state, call_id)
                        if app_marker is not None:
                            update.field_meta["mcpApp"] = app_marker
                    await self._send(session_id, replay_turn_id, update)
                    sent += 1
                    if sent == 1:
                        log.info("session/replay", session_id=session_id, request_id=request_id,
                                 phase="first_update_written",
                                 duration_ms=round((perf_counter() - started) * 1000))
                    if sent % 32 == 0:
                        await asyncio.sleep(0)
            if state.device_delegations is not None:
                await state.device_delegations.replay_states()
        except BaseException:
            try:
                await self._mcp_apps.close_session(session_id)
            finally:
                try:
                    await state.aclose()
                finally:
                    try:
                        self._detach_jobs(state)
                        await run_session_write(state.agent.session_log, state.agent.session_log.close)
                    finally:
                        self._sessions.pop(session_id, None)
            raise
        finally:
            state._prompt_in_progress = False
            state.last_used = perf_counter()
            if session_id not in self._session_replays:
                self._trim_idle_sessions()

    def _filesystem_access_prompt(self, workspace, policy):
        from box_agent.session_assembly import _filesystem_access_prompt
        return _filesystem_access_prompt(workspace, policy)

    def _build_action_hints_prompt(self, env_context=None):
        from box_agent.session_assembly import _build_action_hints_prompt
        return _build_action_hints_prompt(self._config, self._memory, env_context)

    def _build_session_prompt(self, session_mode, **kwargs):
        from box_agent.session_assembly import build_acp_session_prompt
        if "workspace_layout" in kwargs:
            kwargs["workspace_layout"] = _normalize_workspace_layout(kwargs["workspace_layout"])
        return build_acp_session_prompt(
            self._config, self._system_prompt, self._memory, session_mode,
            agent_identity=self._agent_identity, **kwargs,
        )

    def _has_officev3_policy(self) -> bool:
        """Check if officev3 capability policy is configured (not just defaults)."""
        return getattr(self._config.officev3, "_present", False)

    async def _run_image_attachment_tool(
        self, *, state: SessionState, session_id: str, turn_id: str,
        user_text: str, prompt_meta: dict[str, Any],
        target_llm: SessionBoundLLM | None = None, target_thinking: bool = False,
    ) -> _ImageAttachmentContext | None:
        """Adapt the shared preparation's genuine tool results to ACP updates."""
        from box_agent.input_images import prepare_image_attachments
        paths = _meta_string_list(prompt_meta, "image_attachment_paths", limit=MAX_INPUT_IMAGES)
        trace = getattr(state, "trace_writer", None)

        async def started(call_id, name, arguments):
            log.info("tool/start", session_id=session_id, tool_call_id=call_id,
                     tool_name=name, arguments=arguments, user_visible=True, source="structured_attachment")
            if trace is not None:
                trace.write("tool.request", turn_id=turn_id, step=0, tool_call_id=call_id,
                            data={"tool_name": name, "arguments": arguments, "allowed_to_execute": True,
                                  "user_visible": True, "source": "structured_attachment"})
            await self._send(session_id, turn_id, start_tool_call(call_id, f"🔧 {name}(本轮图片附件)",
                                                       kind="execute", raw_input=arguments))

        async def finished(call_id, name, result, decision):
            ok = bool(result.success)
            text = result.content if ok else result.error or "Image understanding failed"
            raw = _tool_result_raw_output(result.raw_output, text, decision,
                                          session_id=session_id, turn_id=turn_id)
            log.info("tool/end" if ok else "tool/fail", session_id=session_id,
                     tool_call_id=call_id, tool_name=name, result=text if ok else None,
                     error=None if ok else text, user_visible=True, source="structured_attachment")
            if trace is not None:
                trace.write("tool.response", turn_id=turn_id, step=0, tool_call_id=call_id,
                            data={"tool_name": name, "success": ok, "content": result.content if ok else "",
                                  "error": None if ok else text, "raw_output": raw,
                                  "source": "structured_attachment"})
            await self._send(session_id, turn_id, update_tool_call(call_id, status="completed" if ok else "failed",
                content=[tool_content(text_block(("[OK] " if ok else "[ERROR] ") + text))],
                raw_output=raw or {"type": "structured_image_attachment_result", "success": ok,
                                   "imageCount": len(paths), "content": text}))

        negotiator = (_PermissionNegotiator(conn=self._conn, session_id=session_id, grant_store=state.grant_store)
                      if getattr(state, "grant_store", None) is not None else None)
        return await prepare_image_attachments(state.agent, paths,
            _latest_user_request_for_plan_detection(user_text), permission_engine=getattr(state, "permission_engine", None),
            allow_full_access=getattr(state.agent, "_input_allow_full_access", False),
            permission_negotiator=negotiator, on_start=started, on_result=finished,
            target_llm=target_llm, target_thinking=target_thinking)

    @_with_request_org
    async def prompt(
        self, session_id: str, prompt: list[Any], **meta: Any,
    ) -> PromptResponse:
        try:
            return await self._submit_prompt(session_id, prompt, meta)
        except RequestError as error:
            state = self._sessions.get(session_id)
            if error.data is None or isinstance(error.data, dict):
                data = dict(error.data or {})
                data.pop("sessionWritesStopped", None)
                if state is not None and not (
                    self._session_in_use(session_id, state)
                    or state._closing or state._mcp_apps_closing
                    or session_id in self._retirements
                ):
                    data["sessionWritesStopped"] = True
                if data or error.data is not None:
                    error.data = data
            raise

    async def _prepare_prompt_model(
        self, state: SessionState | None, meta: dict[str, Any], session_id: str,
    ) -> _PromptModel | None:
        """Resolve once, before accepting the turn or mutating its session."""
        if meta.get("history_edit") is not None:
            return None
        try:
            current = state.llm_binding if state is not None else self._default_llm_binding
            pending = state.pending_model if state is not None else None
            binding = _normalize_llm_binding(meta) or (pending.llm_binding if pending is not None else None)
            # Re-selecting the active model supersedes a deferred restore,
            # including its saved wake binding, even with identical budgets.
            rebind = binding is not None and (binding != current or pending is not None)
            retry = state.auto_retry_preference if state is not None and binding is not None else None
            if not rebind and not retry and "reasoning_effort" not in meta and "raccoon_thinking_level" not in meta:
                return None
            if state is not None:
                if state.turn_active:
                    raise _session_busy_error(session_id)
                if state.session_llm is None:
                    raise RequestError(-32602, "Session LLM binding is unavailable")
            target = binding or current
            if state is not None and target == current:
                client = state.session_llm.base_client
            else:
                client = await self._resolve_session_client(
                    target, existing_session=state is not None, expected_route=_expected_route(target, state, pending),
                )
            hosted_target = _resolve_hosted_target(client, meta, prompt=True)
            if not rebind:
                return _PromptModel(client, target, hosted_target)
            config = state.config if state is not None else self._config
            window, output = self._context_capabilities_for_binding(binding, config=config, llm=client)
            limit = derive_context_token_limit(window, output)
            # Validate the isolated target before creating an implicit session,
            # reserving a turn ID or applying any prompt-scoped state. Summary
            # routing uses model capabilities, independent of main-turn thinking.
            switch_llm = SessionBoundLLM(client)
            switch_llm.context_window = window
            switch_llm.max_output_tokens = output
            switch_llm.set_auto_model_candidates(binding.get("autoRouting", {}).get("models", []))
            try:
                summary_llm = self._summary_llm_for_session(
                    session_llm=switch_llm,
                    session_id=(state.upstream_session_id if state else None) or session_id,
                    title=state.upstream_title if state else "",
                    client_info=self._client_info,
                    required_input_tokens=limit,
                )
            except ModelRoutingError:
                # Only a newly resolved profile owns a separate transport.
                if binding["source"] == "profile" and (state is None or target != current):
                    await client.aclose()
                raise
            return _PromptModel(client, binding, hosted_target, switch_llm, summary_llm, limit)
        except ValueError as exc:
            raise RequestError(-32602, "Invalid params", {"detail": str(exc)}) from exc

    async def _submit_prompt(
        self, session_id: str, prompt: list[Any], meta: dict[str, Any],
        *, wake_turn: str | None = None,
    ) -> PromptResponse:
        self._require_accepting_requests()
        meta = request_metadata(meta)
        if meta.get("history_edit") is not None:
            # Editing replays the current session configuration. Ignore stale
            # composer selections before any history or cancellation side effect.
            for key in ("llm_binding", "reasoning_effort", "raccoon_thinking_level"):
                meta.pop(key, None)
        _validate_session_thinking_meta(meta)
        provenance = None
        device_origin = None
        continuation_response = None
        if wake_turn is not None:
            provenance = {"kind": "device_wake"}
        elif "deviceDelegation" in meta:
            from box_agent.device_delegation import validate_delegation_input
            if not self._device_delegation_receiver:
                raise RequestError(-32602, "DEVICE_DELEGATION_RECEIVER_REQUIRED")
            device_origin = validate_delegation_input(
                meta["deviceDelegation"], _meta_string(meta, "turn_id"),
            )
            kind = "device_delegation"
            if "continuationOfTurnId" in device_origin:
                kind = "device_delegation_continuation"
                continuation_response = meta.get("user_decision")
            provenance = {"kind": kind, "deviceDelegation": device_origin}
        try:
            experience_options = (self_evolve_overrides(meta.get("self_evolve", {}))
                                  if self._experience_defaults is not None else {})
        except ValueError as exc:
            raise RequestError(-32602, str(exc), {"code": "INVALID_SELF_EVOLVE"}) from exc
        params = PromptRequest(session_id=session_id, prompt=prompt, field_meta=meta or None)
        context = normalize_input_context(meta)
        if session_id in self._waking_prompts:
            raise _session_busy_error(session_id, rebinding=True)
        current = self._sessions.get(session_id)
        next_turn = _meta_string(meta, "turn_id", "turnId")
        broker = current.device_delegations if current is not None else None
        if broker is not None and wake_turn is None:
            if next_turn in broker.wakes:
                raise ValueError("TURN_ALREADY_ACCEPTED")
            if broker.reserves_wake_turn_id(next_turn):
                raise RequestError(-32602, "RESERVED_DEVICE_WAKE_TURN_ID")
        if (current is not None and current.cancelled and next_turn
                and next_turn != (current._last_prompt_turn_id or current.current_turn_id)
                and (current._prompt_in_progress or current.run_handle.is_active)):
            # The host may have completed the old RPC after its cancel grace.
            # Begin retirement now. Binding still waits for confirmed cleanup.
            self._start_cancelled_retirement(session_id, current)
        if (current is not None and not current._retired_after_cancel
                and session_id not in self._retirements
                and (current._history_edit_in_progress or (meta.get("history_edit") is None
                     and (current._prompt_in_progress or current.run_handle.is_active)))):
            raise _session_busy_error(session_id)
        # _bound_session can discover a cancelled runtime and start recovery
        # itself. Register the new turn before that first await, regardless of
        # whether a retirement was already visible at entry.
        cancelled = asyncio.Event()
        waking = (_meta_string(meta, "turn_id", "turnId"), cancelled)
        self._waking_prompts[session_id] = waking
        implicit_id: str | None = None

        edit = meta.get("history_edit")
        prepared_turn = None
        handoff_template = None

        def prepare_turn(state: SessionState) -> None:
            # A direct wake onto a different route needs these same checks before publication.
            # Retain the result so attachment preparation and policy checks run only once.
            nonlocal prepared_turn
            meta = getattr(params, "field_meta", None) or {}
            is_device_expert = bool(state.device_expert_id) and wake_turn is None
            device_id = _meta_string(meta, "sourceDeviceId") if is_device_expert else None
            if is_device_expert and not device_id:
                raise RequestError(-32602, "DEVICE_NOT_SELECTED")
            continuation = meta.get("session_continuation")
            if isinstance(continuation, dict) and continuation.get("schema_version") == "officev3-session-continuation/v2":
                raise RequestError(-32011, "HISTORY_EDIT_UNSUPPORTED_CONTINUATION", {
                    "code": "HISTORY_EDIT_UNSUPPORTED_CONTINUATION",
                })
            if edit is not None and device_origin is not None:
                raise RequestError(-32602, "DEVICE_DELEGATION_HISTORY_EDIT_UNSUPPORTED")
            if state._history_edit_in_progress:
                raise _session_busy_error(session_id)
            # Validate input and identity before cancelling an edited turn, revising
            # history, binding its ID, or running any tool. Local replies prepare only
            # text; accepted requests also validate their resources before mutation.
            if handoff_template is not None:
                instruction = cloud_handoff_instruction(handoff_template, state.agent.workspace_dir)
                # Older desktops sent the action as the first text block. Preserve
                # host facts appended afterwards (including scheduled task outputs).
                source = context.get("input_context", {})
                if params.prompt and params.prompt[0].type == "text" and (
                    params.prompt[0].text == source.get("userRequest")
                    or (not source and len(params.prompt) == 1)
                ):
                    params.prompt = params.prompt[1:]
                context["input_context"] = {"schemaVersion": 1, **source, "userRequest": ""}
                params.prompt = [text_block(instruction), *params.prompt]
            requested_turn_id = _meta_string(meta, "turn_id")
            broker = state.device_delegations
            if broker is not None and wake_turn is None:
                if requested_turn_id in broker.wakes:
                    raise ValueError("TURN_ALREADY_ACCEPTED")
                if broker.reserves_wake_turn_id(requested_turn_id):
                    raise RequestError(-32602, "RESERVED_DEVICE_WAKE_TURN_ID")
            requested_turn_id = requested_turn_id or new_turn_id()
            input_value = UserInput(tuple(params.prompt), context, requested_turn_id)
            input_fingerprint = input_value.fingerprint()
            if provenance is not None:
                input_fingerprint = sha256(
                    _json.dumps(
                        [input_fingerprint, provenance] if continuation_response is None
                        else [input_fingerprint, provenance, continuation_response], sort_keys=True,
                    ).encode(),
                ).hexdigest()
            if wake_turn is None and input_value.input_id and state.agent.session_log is not None:
                previous = state.agent.session_log.turn_binding(input_value.input_id)
                # Imported turns reserve their ID without a fingerprint for matching retries.
                if previous is not None and "input_fingerprint" not in previous and edit is None:
                    raise ValueError("TURN_ALREADY_ACCEPTED")
                if (previous is not None and "input_fingerprint" in previous
                        and (previous["input_fingerprint"] != input_fingerprint
                             or state.agent.session_log.has_committed_input(input_value.input_id))):
                    error = ("TURN_ALREADY_ACCEPTED" if previous["input_fingerprint"] == input_fingerprint
                             else "TURN_IDEMPOTENCY_CONFLICT")
                    if edit is not None:
                        if error == "TURN_IDEMPOTENCY_CONFLICT":
                            error = "HISTORY_REVISION_IDEMPOTENCY_CONFLICT"
                        raise RequestError(-32011, error, {"code": error,
                            "historyRevisionId": state.agent.session_log.current_revision()})
                    raise ValueError(error)
            # Hosts supply the original request via input_context.userRequest. Do not
            # split on user-authored history labels: that would let a prompt evade policy.
            policy_reply = (self._input_policy.reply_for(
                original_request(input_value.user_text, context),
                _meta_string(meta, "ui_language", "uiLanguage").lower(),
            ) if self._input_policy is not None and not state.utility_session else None)
            input_engine, preview = _preview_input_grants(state, meta)
            prepared_input, _ = prepare_user_input(
                input_value, state.agent.workspace_dir, input_engine, local_reply=policy_reply,
                attachment_grants=preview or state.grant_store,
                allow_full_access=getattr(state.agent, "_input_allow_full_access", False),
            )
            if provenance is not None:
                prepared_input.update(provenance, fingerprint=input_fingerprint)
            # Check the final prompt after handoff expansion, before publishing a wake target or binding a turn ID.
            connectors = None
            if is_device_expert:
                if broker is None:
                    raise RequestError(-32602, "DEVICE_UNAVAILABLE")
                if state.device_expert_device_id and state.device_expert_device_id != device_id:
                    raise RequestError(-32602, "DEVICE_EXPERT_DEVICE_MISMATCH")
                blocks = params.prompt
                if (len(blocks) != 1 or getattr(blocks[0], "type", None) != "text"
                        or not getattr(blocks[0], "text", "").strip()):
                    raise RequestError(-32602, "DEVICE_EXPERT_TEXT_ONLY")
            elif not state.utility_session:
                selected = _connector_ids_from_meta(meta)
                statuses = _connector_statuses_from_meta(meta)
                unavailable = _connector_status_unavailable_from_meta(meta) if statuses is None else None
                connectors = selected, statuses, unavailable
            delegated_turn = None
            if device_origin is not None:
                from box_agent.device_delegation import delegated_approval_turn

                delegated_turn = delegated_approval_turn(
                    state.agent.session_log, device_origin, requested_turn_id, continuation_response,
                )
            prepared_turn = requested_turn_id, input_fingerprint, prepared_input, preview, connectors, delegated_turn

        async def bind_prompt():
            nonlocal implicit_id, handoff_template
            if meta.get("cloudHandoff") is True:
                handoff_template = await asyncio.to_thread(
                    cloud_handoff_template, _meta_string(meta, "ui_language").lower(),
                )
                if cancelled.is_set():
                    return None, None
            wake_prompt = (meta, prepare_turn) if edit is None else None
            bound = await self._bound_session(session_id, wake_prompt=wake_prompt)
            if bound is None:
                # Keep identity errors ahead of model lookup. Legacy clients
                # skipping session/new must pass prompt validation before we
                # allocate a session ID or create a log.
                if self._is_session_handle(session_id) or (
                    device_origin is not None and "continuationOfTurnId" in device_origin
                ):
                    return None, None
            elif bound.device_expert_id and wake_turn is None:
                return bound, None
            prepared = await self._prepare_prompt_model(bound, meta, session_id)
            if bound is None and not cancelled.is_set():
                # Legacy clients can only cancel by the original handle. Keep
                # that reservation through default profile I/O and publication.
                self._require_accepting_requests()
                log.warn("session/prompt", session_id=session_id, message="Session not found, auto-creating")
                implicit_id = str(uuid7())
                creation = NewSessionRequest(
                    cwd=self._config.agent.workspace_dir or ".", mcp_servers=[],
                    field_meta={"org": current_request_org() or None},
                )
                await self._new_session_with_binding(
                    creation, session_id=implicit_id,
                    prepared_default=prepared if prepared and prepared.switch_binding is None else None,
                )
                bound = self._sessions.get(implicit_id)
            return bound, prepared

        binding = asyncio.create_task(bind_prompt(), name="acp-prompt-bind")
        self._session_creation_tasks.add(binding)
        binding.add_done_callback(self._session_creation_tasks.discard)
        cancellation = asyncio.create_task(cancelled.wait())

        def release_binding(done: asyncio.Task) -> None:
            if self._waking_prompts.get(session_id) is waking:
                self._waking_prompts.pop(session_id, None)
            if not done.cancelled():
                done.exception()  # Observe failures after the prompt returned.
            if cancelled.is_set():
                # Cancellation may have raced publication of an otherwise
                # unclaimed session. Release its writer, never a restored one.
                if implicit_id is not None and implicit_id in self._sessions and not self._closing:
                    unused = self._sessions[implicit_id]
                    if implicit_id not in self._retirements and not self._session_in_use(implicit_id, unused):
                        self._start_retirement(implicit_id, unused)
                self._trim_idle_sessions()

        try:
            await asyncio.wait({binding, cancellation}, return_when=asyncio.FIRST_COMPLETED)
            if cancelled.is_set():
                return PromptResponse(stop_reason="cancelled", field_meta={"turnId": waking[0]})
            state, prepared_model = binding.result()
        except asyncio.CancelledError:
            cancelled.set()
            raise
        finally:
            if cancelled.is_set() and implicit_id is not None and not binding.done():
                binding.cancel()
            cancellation.cancel()
            try:
                await asyncio.gather(cancellation, return_exceptions=True)
            finally:
                # Only this prompt's wait ends on cancel. Keep the initializer
                # owned by the adapter and reserved until it actually finishes.
                if binding.done():
                    release_binding(binding)
                else:
                    binding.add_done_callback(release_binding)
        if cancelled.is_set():
            return PromptResponse(stop_reason="cancelled", field_meta={"turnId": waking[0]})
        self._require_accepting_requests()
        if implicit_id is not None:
            session_id = implicit_id
        if (state is not self._sessions.get(session_id)
                or any(session_id in binding.handles for binding in self._session_bindings_in_progress.values())):
            raise _session_busy_error(session_id, rebinding=True)
        if state is None and implicit_id is None and self._is_session_handle(session_id):
            raise RequestError(-32012, "SESSION_RESUME_REQUIRED", {"code": "SESSION_RESUME_REQUIRED"})
        if not state:
            if device_origin is not None and "continuationOfTurnId" in device_origin:
                raise RequestError(-32602, "DEVICE_DELEGATION_CONTINUATION_MISMATCH")
            log.error("session/prompt", session_id=session_id, message="Failed to auto-create session")
            return PromptResponse(stop_reason="refusal")

        if prepared_turn is None:
            prepare_turn(state)
        requested_turn_id, input_fingerprint, prepared_input, preview, connectors, delegated_turn = prepared_turn
        broker = state.device_delegations
        context = prepared_input["context"]
        if edit is not None:
            try:
                state = await self._revise_session_history(params, state, edit, context)
            except Exception as exc:
                history = state.agent.session_log
                raise RequestError(-32011, str(exc), {
                    "code": str(exc),
                    "historyRevisionId": history.current_revision() if history else "initial",
                }) from exc
        elif state._history_restore_failed:
            raise ValueError("HISTORY_RESTORE_REQUIRED")

        # Reserve the whole ACP request before preparation mutates shared state.
        # AgentService only guards the inner run; preparation and finalization
        # also own history, grants, cancellation and the injection queue.
        # There is no await between checking and claiming this event-loop flag.
        if state._prompt_in_progress or state.run_handle.is_active or state.needs_retirement:
            raise _session_busy_error(session_id)
        state._prompt_in_progress = True
        state._cloud_handoff_active = handoff_template is not None
        state._prompt_turn_id = requested_turn_id
        state._last_prompt_turn_id = requested_turn_id
        state._user_stop_requested = False
        state.cancelled = False
        control = state._prompt_control = RunControl()
        # Recovery must see the current prompt's owner even before start() has
        # replaced the legacy/previous run handle with a live kernel handle.
        state.run_handle._control = control
        finished = asyncio.get_running_loop().create_future()
        state._prompt_finished = finished
        state.prompt_target_turn = requested_turn_id
        state.prompt_stop_requested = False
        trace_token = None
        checkpoint_token = None
        owner_token = _prompt_owner.set((session_id, state, state._last_prompt_turn_id))

        def response_with_cleanup(response: PromptResponse) -> PromptResponse:
            response.field_meta = {**(response.field_meta or {}), "turnId": state._last_prompt_turn_id}
            if control.needs_runtime_replacement:
                response.field_meta["cleanup_pending"] = True
            if response.stop_reason == "cancelled":
                # Cancellation can also win after the inner turn produced a reply.
                response.field_meta.update(
                    lastStopReason="cancelled", runStatus="cancelled", completed=False,
                    cleanup_pending=control.needs_runtime_replacement,
                )
            return response

        try:
            log_store = state.agent.session_log
            turn_id = state.prompt_target_turn
            if wake_turn is None and log_store is not None and (turn_id or context):
                def bind_input():
                    if turn_id:
                        binding = log_store.turn_binding(turn_id)
                        if binding is not None:
                            if binding.get("input_fingerprint", input_fingerprint) != input_fingerprint:
                                raise ValueError("TURN_IDEMPOTENCY_CONFLICT")
                            if "input_fingerprint" not in binding or log_store.has_committed_input(turn_id):
                                raise ValueError("TURN_ALREADY_ACCEPTED")
                        else:
                            log_store.append("turn/binding", {
                                "turn_id": turn_id,
                                "prompt_fingerprint": prompt_fingerprint(params.prompt, context),
                                "input_fingerprint": input_fingerprint,
                                **({"deviceDelegation": device_origin} if device_origin is not None else {}),
                            })
                            log_store.flush()
                    if context:
                        log_store.append("input/context", {"turn_id": turn_id, **context}, ignorable=True)

                await run_session_write(log_store, bind_input)
            if preview is not None:
                state.grant_store.accept_attachment_files(preview)
            if state.device_delegations is not None and turn_id in state.device_delegations.wakes:
                await self._notify_session_state(session_id, turn_id, "running")
            # Routing, memory refresh and final QA handoff run outside the
            # main model iterator. Their tasks inherit this prompt's writer.
            if state.trace_writer is not None:
                trace_token = set_session_trace_writer(state.trace_writer, turn_id=turn_id)
            checkpoint_target, checkpoint_reject_reason = await asyncio.to_thread(
                parse_change_checkpoint_target_with_reason, meta, state.agent.workspace_dir,
            )
            if checkpoint_target is not None:
                checkpoint_token = set_change_checkpoint(checkpoint_target)
            elif checkpoint_reject_reason is not None:
                log.warn(
                    "session/prompt",
                    session_id=session_id,
                    message=f"Ignoring invalid change_checkpoint metadata ({checkpoint_reject_reason})",
                )
            config = state.config or self._config
            if not state.device_auto_wake_enabled:
                self._enable_device_approvals(state)
            state.device_auto_wake_enabled = True
            wake_scope = broker.wake_request(wake_turn) if wake_turn is not None else nullcontext()
            with (scoped_device_approval_turn(delegated_turn), wake_scope,
                  private_payload_scope(config.agent.memory_backend_type == "desktop")):
                if control.cancelled:
                    return response_with_cleanup(PromptResponse(stop_reason="cancelled"))

                async def execute_prompt() -> PromptResponse:
                    # Capture this immutable owner, not state.cancelled: the
                    # next prompt may reset mutable session flags while an old
                    # task is still unwinding.
                    with bind_tool_cancellation(lambda: control.cancelled, control):
                        try:
                            if state.device_expert_id and wake_turn is None:
                                reply = await self._prompt_for_device_expert(
                                    params, session_id, state, turn_id, prepared_input,
                                )
                            else:
                                async with self_evolve_turn(state, **experience_options):
                                    # Async preparation can finish after a stop. Do not publish
                                    # connectors or model preferences for a cancelled turn.
                                    if control.cancelled:
                                        return PromptResponse(stop_reason="cancelled")
                                    if connectors is not None:
                                        state.apply_prompt_connectors(*connectors)
                                    reply = await self._prompt_for_session(
                                        params, session_id, state, turn_id, context, prepared_input,
                                        *((prepared_model,) if prepared_model is not None else ()),
                                    )
                            if control.cancelled:
                                reply.stop_reason = "cancelled"
                            return reply
                        except Exception:
                            if state._retired_after_cancel:
                                # A revoked runtime may reach a closed log while
                                # unwinding. Resource cleanup has its own tracked
                                # outcomes; this retired request ends cancelled.
                                return PromptResponse(stop_reason="cancelled")
                            raise
                        finally:
                            # run_session_io drains any in-flight write first. Cancellation
                            # can still win during postprocessing, until this owner exits.
                            try:
                                if control.cancelled:
                                    await state.finish_execution("cancelled")
                            finally:
                                state._registered_task = None

                task = state._prompt_task = asyncio.create_task(execute_prompt(), name="acp-prompt-execution")
                stop_waiter = asyncio.create_task(control.wait_cancelled())
                try:
                    await asyncio.wait((task, stop_waiter), return_when=asyncio.FIRST_COMPLETED)
                    if control.cancelled and not task.done():
                        done, _ = await asyncio.wait((task,), timeout=self._CANCEL_REPLY_GRACE_SECONDS)
                        if not done:
                            # End this ACP request without joining the old provider/tool.
                            # Retirement revokes its session ownership before the reply.
                            control.retain_cleanup_task(task)
                            self._start_cancelled_retirement(session_id, state)
                            log.warn("session/cancel_grace_expired", session_id=session_id,
                                     turn_id=state._last_prompt_turn_id,
                                     grace_seconds=self._CANCEL_REPLY_GRACE_SECONDS)
                            return response_with_cleanup(PromptResponse(stop_reason="cancelled"))
                    if not task.done():
                        await asyncio.wait((task,))
                    try:
                        response = task.result()
                    except asyncio.CancelledError:
                        # Only this read reports this child's cancellation.
                        # Other CancelledErrors, including caller cancellation,
                        # must pass through the outer handler.
                        if not state.cancelled:
                            raise
                        response = PromptResponse(stop_reason="cancelled")
                finally:
                    stop_waiter.cancel()
                    await asyncio.gather(stop_waiter, return_exceptions=True)
                return response_with_cleanup(response)
        except asyncio.CancelledError:
            state.request_cancel()
            raise
        except SessionLogDurabilityError as exc:
            raise _session_storage_error(exc, "prompt") from exc
        except Exception as exc:
            if state._retired_after_cancel:
                return PromptResponse(stop_reason="cancelled", field_meta={
                    "turnId": state._last_prompt_turn_id, "cleanup_pending": True,
                })
            if edit is not None:
                history = state.agent.session_log
                raise RequestError(-32011, str(exc), {
                    "code": str(exc),
                    "historyRevisionId": history.current_revision() if history else "initial",
                }) from exc
            raise
        finally:
            _prompt_owner.reset(owner_token)
            if checkpoint_token is not None:
                reset_change_checkpoint(checkpoint_token)
            if trace_token is not None:
                reset_session_trace_writer(trace_token)
            if control.needs_runtime_replacement and not state._retired_after_cancel:
                self._start_cancelled_retirement(session_id, state)
            state._prompt_in_progress = False
            state._cloud_handoff_active = False
            state._prompt_turn_id = ""
            self._mcp_apps.observations.end_turn(session_id)
            if state._prompt_task is not None and state._prompt_task.done():
                state._prompt_task = None
            state.last_used = perf_counter()
            state.prompt_target_turn = ""
            state.prompt_stop_requested = False
            if not finished.done():
                finished.set_result(None)
            if state.device_delegations is not None:
                state.device_delegations.bind_pending_org(current_request_org() or "")
            self._schedule_device_wake(session_id, state)
            self._trim_idle_sessions()

    async def _prompt_for_device_expert(
        self, params: PromptRequest, session_id: str, state: SessionState,
        turn_id: str, prepared_input: dict[str, Any],
    ) -> PromptResponse:
        """Run the selected expert on the current device and expose only its final reply."""
        broker = state.device_delegations
        if broker is None:
            raise RequestError(-32602, "DEVICE_UNAVAILABLE")
        meta = params.field_meta or {}
        device_id = _meta_string(meta, "sourceDeviceId")
        instruction = params.prompt[0].text
        state.current_turn_id = turn_id
        state.turn_active = True
        broker.bind_grant_turn(
            turn_id, device_id, partial(self._ask_device_grant, session_id, "zh"),
            lookup_unlisted=True,
        )
        try:
            await state.agent.aadd_user_message(
                UserInput(tuple(params.prompt), prepared_input["context"], turn_id),
                input_facts=prepared_input,
            )
            dispatched = await broker.start(
                device_id, instruction, session_id=state.device_expert_session_id,
                expert_id=None if state.device_expert_session_id else state.device_expert_id,
            )
            if "error" in dispatched:
                raise RequestError(-32003, "DEVICE_EXPERT_START_FAILED", {"detail": dispatched["error"]})
            target = {key: dispatched[key] for key in ("deviceId", "sessionId", "turnId")}
            if state.device_expert_session_id is None:
                state.device_expert_session_id = target["sessionId"]
                state.device_expert_device_id = device_id
                if state.agent.session_log is not None:
                    def save_session():
                        state.agent.session_log.append("device/expert-session", {
                            "sessionId": target["sessionId"], "deviceId": device_id,
                        }, ignorable=True)
                        state.agent.session_log.flush()
                    await run_session_write(state.agent.session_log, save_session)
            while True:
                if state.cancelled or state.prompt_stop_requested:
                    return PromptResponse(stop_reason="cancelled")
                waiting = await broker.query("session.wait", {"targets": [target], "timeoutMs": 30_000})
                if "error" in waiting:
                    raise RequestError(-32003, "DEVICE_EXPERT_WAIT_FAILED", {"detail": waiting["error"]})
                results = waiting.get("results") or []
                if results:
                    result = results[0]
                    if result.get("status") in {"succeeded", "failed", "cancelled", "interrupted"}:
                        break
                # Local input and approval waits return immediately; avoid a tight poll.
                await asyncio.sleep(1)
            if result["status"] != "succeeded":
                raise RequestError(-32003, "DEVICE_EXPERT_TASK_FAILED", {
                    "detail": result.get("error") or result["status"],
                })
            body = result.get("result")
            response_text = result.get("summary") or (body.get("text", "") if isinstance(body, dict) else body)
            if not isinstance(response_text, str) or not response_text.strip():
                response_text = "本地任务已完成，请在本地会话查看详情。"
            await self._send(session_id, turn_id, update_agent_message(text_block(response_text)))
            def save_reply():
                state.agent.messages.append(Message(role="assistant", content=response_text))
                state.agent._persist_unlogged_messages(turn=state.agent._next_session_turn(), step=0)
                state.agent.session_log.flush()
            if state.agent.session_log is not None:
                await run_session_write(state.agent.session_log, save_reply)
            return PromptResponse(stop_reason="end_turn", field_meta={
                "ok": True, "completed": True, "runStatus": "completed",
            })
        finally:
            state.turn_active = False

    def _configure_device_state_updates(self, session_id: str, state: SessionState, meta: dict) -> None:
        broker = state.device_delegations
        if broker is None:
            return
        device = meta.get("device")
        version = device.get("stateUpdates") if isinstance(device, dict) else None
        broker.notify_state = (
            partial(self._notify_device_state, session_id, state)
            if _device_enabled(meta) and type(version) is int and version == 1
            and callable(getattr(self._conn, "ext_notification", None))
            else None
        )
        if state.resume_params is not None and "device" in meta:
            state.resume_params.field_meta["device"] = dict(device) if isinstance(device, dict) else device

    async def _notify_device_state(self, session_id: str, state: SessionState, snapshot: dict, replay: bool) -> None:
        if (state.device_wake_closed or state._history_edit_in_progress or state._history_restore_failed
                or self._sessions.get(session_id) is not state):
            return
        # The sender may have yielded while history or a newer device state committed.
        snapshot = state.device_delegations.state_snapshot(snapshot["operationId"])
        if snapshot is None:
            return
        session_log = state.agent.session_log
        await self._conn.ext_notification("session/device_state_update", {
            "version": 1, "sessionId": session_id, "update": snapshot,
            "_meta": {"turnId": snapshot["parentTurnId"], "replay": replay,
                      "historyRevisionId": session_log.current_revision() if session_log else "initial"},
        })

    def _enable_device_approvals(self, state: SessionState) -> None:
        broker = state.device_delegations
        if self._device_approval_relay and broker is not None:
            broker.ask_permission = self._ask_device_permission
            broker.restore_approvals()

    async def _ask_device_permission(self, session_id: str, device: str, approval: dict) -> str | None:
        from acp.schema import AllowedOutcome, PermissionOption, ToolCallUpdate

        from box_agent.device_delegation import approval_options

        options = [PermissionOption.model_validate(item) for item in approval_options(approval)]
        reply = await self._conn.request_permission(
            session_id=session_id,
            tool_call=ToolCallUpdate(tool_call_id=f"device-approval-{approval['approvalRequestId']}",
                                     title=f"{device} · {approval['title']}"),
            options=options,
            deviceApproval={key: approval[key] for key in ("approvalRequestId", "expiresAt")},
        )
        if isinstance(reply.outcome, AllowedOutcome):
            if reply.outcome.option_id not in {option.option_id for option in options}:
                raise ValueError("unrecognized delegated permission option")
            return reply.outcome.option_id
        return None if "options" in approval else "deny"

    async def _ask_device_grant(self, session_id: str, language: str, device_id: str,
                                device_name: str, permission: str) -> bool:
        from acp.schema import AllowedOutcome, PermissionOption, ToolCallUpdate

        if permission != "execute":
            raise ValueError("unsupported device authorization")
        if language == "en":
            title = f'Allow the cloud agent to view sessions and run tasks on "{device_name}"?'
            grant, decline = "Enable for this account and continue", "Not now"
        elif language == "ja":
            title = f"クラウドから「{device_name}」のセッションを閲覧し、タスクを実行することを許可しますか？"
            grant, decline = "このアカウントで有効にして続ける", "今回は許可しない"
        else:
            title = f"允许云端查看「{device_name}」上的会话并执行任务？"
            grant, decline = "为此账号持续开启并继续", "这次不开启"
        reply = await self._conn.request_permission(
            session_id=session_id,
            tool_call=ToolCallUpdate(
                tool_call_id=f"device-grant-{uuid4().hex}", title=title,
                raw_input={"action": "grant_device_permission", "deviceId": device_id, "permission": permission},
            ),
            options=[
                PermissionOption(option_id="grant", kind="allow_always", name=grant),
                PermissionOption(option_id="decline", kind="reject_once", name=decline),
            ],
        )
        return isinstance(reply.outcome, AllowedOutcome) and reply.outcome.option_id == "grant"

    def _schedule_device_wake(self, session_id: str, state: SessionState) -> None:
        broker = state.device_delegations
        if broker is None or state.device_expert_id or state.device_wake_task is not None:
            return

        def ready() -> bool:
            return not (
                state.device_wake_closed or not state.device_auto_wake_enabled
                or session_id in self._waking_prompts
                or self._closing or state._prompt_in_progress
                or state._history_edit_in_progress or state._history_restore_failed
                or state.waiting_for_user_input or state.run_handle.is_active
            )

        if not ready():
            return

        async def run() -> None:
            try:
                while ready():
                    async with session_write_lock(broker.log):
                        turn = broker.next_wake() if ready() else None
                    if turn is None:
                        return
                    try:
                        org = broker.wake_org(turn)
                    except RequestError as error:
                        broker.attempted_wakes.add(turn)
                        await self._notify_session_state(session_id, turn, "running")
                        await self._notify_session_state(session_id, turn, "idle", error=error.to_error_obj())
                        return
                    try:
                        broker.attempted_wakes.add(turn)
                        with scoped_request_org(org):
                            response = await self._submit_prompt(
                                session_id, [],
                                {"turnId": turn, "org": org or None}, wake_turn=turn,
                            )
                    except asyncio.CancelledError:
                        await self._notify_session_state(session_id, turn, "idle", stopReason="cancelled")
                        raise
                    except Exception as exc:
                        error = exc if isinstance(exc, RequestError) else RequestError.internal_error()
                        await self._notify_session_state(session_id, turn, "idle", error=error.to_error_obj())
                        raise
                    await self._notify_session_state(session_id, turn, "idle", **response.model_dump(
                        mode="json", by_alias=True, exclude_none=True, exclude_unset=True,
                    ))
            except Exception as exc:
                log.error("device/wake_failed", session_id=session_id, error=str(exc))
            finally:
                state.device_wake_task = None
                self._trim_idle_sessions()

        state.device_wake_task = asyncio.create_task(run(), name=f"device-wake:{session_id}")

    async def _notify_session_state(
        self, session_id: str, turn: str, state: str, **details: Any,
    ) -> None:
        notify = getattr(self._conn, "ext_notification", None)
        if notify is None:
            return
        # Ordinary v1 prompt responses encode execution failures in _meta.
        # Autonomous turns expose that same outcome in the v2 idle update.
        meta = details.get("_meta") or {}
        if details.get("stopReason") == "end_turn" and meta.get("ok") is False:
            details["error"] = {"code": -32603, "message": meta.get("error") or "Agent execution failed."}
        if "error" in details:
            details["stopReason"] = "error"
        try:
            await asyncio.wait_for(notify("session/state_update", {
                "sessionId": session_id, "_meta": {"turnId": turn},
                "update": {"sessionUpdate": "state_update", "state": state, **details},
            }), timeout=self._SESSION_UPDATE_TIMEOUT_SECONDS)
        except Exception as exc:
            log.warn("session/state_notification_failed", session_id=session_id, error=str(exc))

    async def _revise_session_history(
        self, params: PromptRequest, state: SessionState, edit: Any, context: dict[str, Any],
    ) -> SessionState:
        if not isinstance(edit, dict) or set(edit) != {"target_turn_id", "expected_revision_id"}:
            raise ValueError("INVALID_HISTORY_REVISION")
        log_store = state.agent.session_log
        if log_store is None:
            raise ValueError("HISTORY_LOG_UNAVAILABLE")
        turn_id = _meta_string(getattr(params, "field_meta", None) or {}, "turn_id")
        def checked_revision():
            return revision_request(
                list(log_store.events), target_turn_id=edit["target_turn_id"], turn_id=turn_id,
                expected_revision_id=edit["expected_revision_id"],
                fingerprint=prompt_fingerprint(params.prompt, context),
            )
        checked_revision()
        if log_store.has_turn_binding(turn_id):
            raise ValueError("TURN_ALREADY_ACCEPTED")
        state._history_edit_in_progress = True
        state._history_cancel_requested = False
        try:
            if state._prompt_in_progress:
                state.request_cancel()
                finished = state._prompt_finished
                if finished is None:
                    raise ValueError("HISTORY_CANCEL_UNCONFIRMED")
                try:
                    await asyncio.wait_for(asyncio.shield(finished), timeout=30)
                except asyncio.TimeoutError as exc:
                    raise ValueError("HISTORY_CANCEL_TIMEOUT") from exc
            if state.turn_active or state.run_handle.is_active:
                raise ValueError("HISTORY_CANCEL_UNCONFIRMED")
            control = state.run_handle._control
            if control is not None and control.needs_runtime_replacement:
                # Editing also starts a new run. Do not reset the old tools'
                # cancellation flags while their cleanup is still executing.
                replacement = await self._bound_session(params.session_id)
                if replacement is None or replacement is state:
                    raise ValueError("HISTORY_CANCEL_UNCONFIRMED")
                return await self._revise_session_history(params, replacement, edit, context)
            if log_store.has_turn_binding(turn_id):
                raise ValueError("TURN_ALREADY_ACCEPTED")
            suggestions = state.follow_up_suggestions_task
            if suggestions is not None and not suggestions.done():
                suggestions.cancel()
                await asyncio.gather(suggestions, return_exceptions=True)
            state.follow_up_suggestions_task = None
            # Close mutable session browser resources before restoring durable facts.
            await close_browser_session(params.session_id)
            for tool in state.agent.tools.values():
                shutdown = getattr(tool, "shutdown_owned_sessions", None)
                if callable(shutdown) and getattr(tool, "process_owner_id", ""):
                    await shutdown()
            state._history_restore_failed = True
            try:
                await revise_agent_history(
                    state.agent, checked_revision(), cancelled=lambda: state._history_cancel_requested,
                )
            finally:
                if state.device_delegations is not None:
                    async with session_write_lock(state.device_delegations.log):
                        state.device_delegations.reconcile_history()
            state.source_text = ""
            source, state.pending_plan_approval = await run_session_io(_restored_turn_state, log_store)
            _bind_user_source_text(state, source)
            state.waiting_for_user_input = False
            state.preloaded_skill_names.clear()
            state.preloaded_skill_hashes.clear()
            state.preloaded_skill_attributions.clear()
            state.connector_skill_grants.clear()
            state.inject_queue.begin_run(discard_pending=True)
            state.inject_queue.end_run()
            state.continuation_applied = True
            state._history_restore_failed = False
            return state
        except BaseException:
            state._history_restore_failed = any(
                event["type"] == "history/revise" and event["data"].get("turn_id") == turn_id
                for event in log_store.events
            )
            raise
        finally:
            state._history_edit_in_progress = False
            if state.device_delegations is not None and not state._history_restore_failed:
                # Notifications suppressed during the edit must be reconsidered only
                # after reconciliation has removed operations from discarded history.
                state.device_delegations.queue_state_replay()
            self._schedule_device_wake(params.session_id, state)

    async def _prompt_for_session(
        self, params: PromptRequest, session_id: str, state: SessionState, turn_id: str, context: dict[str, Any],
        prepared_input: dict[str, Any], prepared_model: _PromptModel | None = None,
    ) -> PromptResponse:
        self._config_for_session(state)
        device_wake = (prepared_input or {}).get("kind") == "device_wake"

        # Prompt-scoped grants cover both deterministic attachment processing
        # and the subsequent agent loop. Clear them once at the actual prompt
        # boundary, not again between goal-autopilot continuations.
        if state.grant_store:
            state.grant_store.clear_prompt_grants()

        pending_suggestions = state.follow_up_suggestions_task
        if pending_suggestions is not None and not pending_suggestions.done():
            pending_suggestions.cancel()
        state.follow_up_suggestions_task = None
        state.wrap_up_requested = False
        # Per request: a turn cancelled during preparation must not report the
        # previous turn's unmet checks.
        state.completion_unverified = None
        policy_reply = prepared_input["policy"].get("local_reply")
        prompt_images = _prompt_image_blocks(params.prompt) if policy_reply is None else []
        user_text = "\n".join(
            block.get("text", "") if isinstance(block, dict) else getattr(block, "text", "")
            for block in params.prompt
            if (block.get("type") if isinstance(block, dict) else getattr(block, "type", None)) == "text"
        )
        prompt_meta = dict(getattr(params, "field_meta", None) or {})
        preload_receipt = prompt_meta.pop("memory_preload_receipt", None)
        request_text = original_request(user_text, context)
        # Judge the language on the user's own words, before host prefixes are added.
        hints = turn_hints(request_text)
        plan_detection_text = (request_text if "input_context" in context
                               else _latest_user_request_for_plan_detection(user_text))
        source_binding_text = (
            _user_source_text_for_binding(user_text)
            if "input_context" not in context and not state.source_text.strip()
            else plan_detection_text
        )
        if policy_reply is None:
            _bind_user_source_text(state, source_binding_text)
        cloud_handoff = prompt_meta.get("cloudHandoff") is True
        if not state.utility_session:
            from box_agent.tools.skill_tool import GetSkillTool

            connector_choice = prompt_meta.get("connector_continuation")
            skipped_connector_id = None
            skipped_connector_ids = frozenset()
            if isinstance(connector_choice, dict) and _meta_string(connector_choice, "request_id"):
                connector_id = connector_choice.get("skip_connector_id")
                if isinstance(connector_id, str) and _CONNECTOR_ID_PATTERN.fullmatch(connector_id):
                    skipped_connector_id = connector_id
                candidates = connector_choice.get("skip_connector_ids")
                if isinstance(candidates, list) and len(candidates) <= 3:
                    skipped_connector_ids = frozenset(
                        cid for cid in candidates
                        if isinstance(cid, str) and _CONNECTOR_ID_PATTERN.fullmatch(cid)
                    )
            component_choice = prompt_meta.get("component_continuation")
            skip_video = (isinstance(component_choice, dict) and bool(_meta_string(component_choice, "request_id"))
                          and component_choice.get("skip_component_id") == "video-generation")
            discovery = getattr(state.agent, "connector_discovery", None)
            if discovery is not None:
                discovery.update(
                    prompt_meta.get("connector_discovery"),
                    skipped_connector_id=skipped_connector_id,
                    skipped_connector_ids=skipped_connector_ids,
                    ready_only=skip_video,
                )
                snapshot = prompt_meta.get("connector_discovery")
                if state.resume_params and state.resume_params.field_meta.get("connector_discovery") != snapshot:
                    state.remember_binding_change(connector_discovery=snapshot)
            skill_tool = state.agent.tools.get("get_skill")
            if isinstance(skill_tool, GetSkillTool):
                # A partial selection excludes only the remaining candidates. The desktop
                # also supplies skip_connector_id when the entire card was skipped.
                skill_tool.allow_component_setup = not (skip_video or skipped_connector_id)
                skill_tool.skip_video_generation = skip_video
        user_decision_response = _user_decision_response_from_meta(prompt_meta)
        if user_decision_response is not None:
            user_text = (
                "[HOST_USER_DECISION_RESPONSE]\n"
                f"{_json.dumps(user_decision_response, ensure_ascii=False)}\n"
                "[/HOST_USER_DECISION_RESPONSE]\n\n"
                f"{user_text}"
            )
        # Host-only language guidance must not influence semantic skill routing.
        skill_selection_text = request_text if "input_context" in context else user_text
        if (
            user_decision_response is not None
            and user_decision_response["decision_kind"] == "presentation_mode"
            and user_decision_response["selected_option_id"] in {"fast", "design"}
        ):
            user_text = (
                "[Host presentation progress guidance: The choice card already displays the "
                "selected mode. Continue the existing task with the next concrete action; "
                "do not announce or reconfirm the mode in progress text before or after loading "
                "a Skill. Report new work, results, blockers or required decisions, rather than "
                "rephrasing the previous update. Keep meaningful long-running progress updates. "
                "Explain the choice if the user asks; a timeout must not be described as a user click.]\n\n"
                f"{user_text}"
            )
        ui_language = _meta_string(prompt_meta, "ui_language").lower()
        user_text = with_ui_language_hint(user_text, ui_language)
        if hints and not state.utility_session:
            user_text = "\n\n".join([user_text.rstrip(), *hints])
        host_connector_status = None
        if not state.utility_session:
            try:
                if discovery is None or discovery.available:
                    host_connector_status = _connector_status_context(
                        state.selected_connector_ids,
                        discovery.prompt_statuses(lambda: _connected_connector_ids(state.selected_connector_ids))
                        if discovery is not None else state.connector_statuses,
                        discovery is None and state.connector_status_unavailable,
                    )
            except Exception as exc:
                if discovery is None:
                    log.warn("connector/context_unavailable", session_id=session_id,
                             error_type=type(exc).__name__)
                    host_connector_status = _UNAVAILABLE_CONNECTOR_STATUS
            if (discovery is not None and host_connector_status is None
                    and any(message.role == "user" and message.host_connector_status
                            for message in reversed(state.agent.messages))):
                host_connector_status = _UNAVAILABLE_CONNECTOR_STATUS
        pending_llm = None
        target_summary = None
        if prepared_model is not None:
            requested_llm_binding = prepared_model.switch_binding
            requested_llm = prepared_model.client
            requested_target = prepared_model.hosted_target
            pending = state.pending_model
            if pending and not pending.matches_model(requested_llm_binding):
                if not _same_cloud_auto_choice(pending, requested_llm_binding, requested_target):
                    pending = None
            elif pending is not None:
                active = state.llm_binding or {"source": "builtin", "model": state.session_llm.base_client.model}
                # Budget and routing edits keep the pending choice, unless the host
                # reselects the active model with its original effective limits.
                if (
                    _binding_model_key(requested_llm_binding) == _binding_model_key(active)
                    and prepared_model.switch_llm.context_window == state.session_llm.context_window
                    and prepared_model.switch_llm.max_output_tokens == state.session_llm.max_output_tokens
                ):
                    pending = None
            preferences = pending or state
            retry = state.auto_retry_preference
            if retry and _same_cloud_auto_choice(retry, prepared_model.binding, requested_target):
                preferences = retry
            effort, level, next_hosted_target, target_thinking = _prompt_preferences(
                preferences, prompt_meta, requested_target, state.utility_session,
            )
            if level is not None and next_hosted_target != requested_target and _same_cloud_auto_choice(
                preferences, prepared_model.binding, requested_target,
            ):
                next_hosted_target = requested_target
            explicit_hosted = (
                level is not None and requested_target is not None and next_hosted_target == requested_target
            )

            def apply_preferences() -> None:
                state.session_llm.bind_preferences(requested_llm, effort, level, explicit_hosted=explicit_hosted)
                state.auto_retry_preference = None
                state.hosted_level_target = next_hosted_target
                state.agent.thinking_enabled = state.thinking_enabled = target_thinking
                state.reasoning_effort = effort
                state.raccoon_thinking_level = level

        control = state._prompt_control
        target_llm = prepared_model.switch_llm if prepared_model is not None else None
        if target_llm is not None:
            target_summary = prepared_model.summary_llm
            requested_context_window = target_llm.context_window
            requested_max_output_tokens = target_llm.max_output_tokens
            requested_token_limit = prepared_model.token_limit

            def apply_model_binding() -> None:
                apply_preferences()
                state.summary_llm = target_summary
                state.session_llm.context_window = requested_context_window
                state.session_llm.max_output_tokens = requested_max_output_tokens
                state.session_llm.set_auto_model_candidates(target_llm.auto_model_candidates)
                state.agent.token_limit = requested_token_limit
                changed = state.llm_binding != requested_llm_binding
                state.llm_binding = requested_llm_binding
                state.pending_model = None
                state.remember_model_binding(changed=changed)
                log.info(
                    "session/model_binding",
                    session_id=session_id,
                    source=requested_llm_binding["source"],
                    model=requested_llm_binding["model"],
                    context_window=requested_context_window,
                    max_tokens=requested_max_output_tokens,
                    context_token_limit=requested_token_limit,
                )

            target_llm.bind_preferences(requested_llm, effort, level, explicit_hosted=explicit_hosted)
            if requested_token_limit < state.agent.token_limit:
                pending_llm = target_llm

        def commit_prepared_model() -> None:
            # Smaller budgets still need kernel preflight before committing.
            if prepared_model is None or pending_llm is not None:
                return
            if state.prompt_stop_requested or (control and control.cancelled):
                return
            if target_llm is not None:
                apply_model_binding()
            else:
                apply_preferences()
                state.remember_thinking_preferences()

        if state.turn_counter == 0 and not state.continuation_applied:
            raw_continuation = prompt_meta.get("session_continuation")
            continuation = parse_session_continuation(raw_continuation)
            if (
                continuation is not None
                and continuation.product_session_id == state.upstream_session_id
            ):
                if self._input_policy is not None and not state.utility_session:
                    continuation = self._input_policy.apply_to_continuation(
                        continuation, state.agent.workspace_dir, ui_language,
                    )
                if any(message.image_refs for message in continuation.messages):
                    destination_log = state.agent.session_log
                    if destination_log is None:
                        raise ValueError("CONTINUATION_IMAGE_DESTINATION_REQUIRED")
                    source_log = next((
                        existing.agent.session_log for existing in self._sessions.values()
                        if existing.upstream_session_id == continuation.source_session_id
                        and existing.agent.session_log is not None
                    ), None)
                    if source_log is not None:
                        imported = await run_session_write(
                            source_log, import_continuation_images, continuation,
                            source_log=source_log, destination_log=destination_log,
                        )
                    else:
                        def import_from_disk():
                            source = SessionLog.open(
                                _session_storage_root(continuation.source_session_id),
                                session_id=continuation.source_session_id,
                                cwd=destination_log.header["cwd"], recover=False,
                            )
                            try:
                                return import_continuation_images(
                                    continuation, source_log=source, destination_log=destination_log,
                                )
                            finally:
                                source.close()

                        imported = await run_session_write(destination_log, import_from_disk)
                    seeded_count = await run_session_write(
                        destination_log, state.agent.seed_continuation_messages,
                        imported.messages, model_round=imported.model_round,
                    )
                else:
                    seeded_count = await run_session_write(
                        state.agent.session_log, state.agent.seed_continuation_messages, continuation.messages,
                    )
                seeded_chars = sum(
                    len(message.content) for message in continuation.messages
                )
                if seeded_count:
                    state.auto_title_pending = False
                log.info(
                    "session/continuation_applied",
                    session_id=session_id,
                    count=seeded_count,
                    chars=seeded_chars,
                    truncated=continuation.truncated,
                    reason=continuation.reason,
                    source_task_id=continuation.source_task_id,
                    target_task_id=continuation.target_task_id,
                )
                if state.trace_writer is not None:
                    state.trace_writer.write(
                        "session.continuation",
                        data={
                            "message_count": seeded_count,
                            "chars": seeded_chars,
                            "truncated": continuation.truncated,
                            "reason": continuation.reason,
                            "source_task_id": continuation.source_task_id,
                            "target_task_id": continuation.target_task_id,
                        },
                    )
            state.continuation_applied = True
        state.turn_counter += 1
        if policy_reply is not None:
            await run_session_write(
                state.agent.session_log, record_input_reply, state.agent, prepared_input, policy_reply,
            )
            commit_prepared_model()
            if pending_llm is not None and not (control and control.cancelled):
                # Local replies never run context preflight. Keep the latest
                # choice for the next model turn without changing the active route.
                state.auto_retry_preference = None
                state.pending_model = _PendingModel(
                    requested_llm_binding, effort, level, target_thinking, next_hosted_target,
                    route_fingerprint=_model_route_fingerprint(requested_llm),
                )
            state.current_turn_id = turn_id
            await self._send(session_id, turn_id, update_agent_message(text_block(policy_reply)))
            return PromptResponse(stop_reason="end_turn", field_meta={
                "historyRevisionId": state.agent.session_log.current_revision() if state.agent.session_log else "initial",
            })
        provided_turn_id = _meta_string(prompt_meta, "turn_id")
        provided_task_id = normalize_task_id(
            prompt_meta.get("task_id")
        )
        task_id = (
            provided_task_id
            or state.current_task_id
            or state.upstream_session_id
            or turn_id
        )
        if task_id != (state.current_task_id or state.upstream_session_id):
            state.remember_binding_change(task_id=task_id)
        state.current_task_id = task_id
        task_context = TaskContext(
            session_id=state.upstream_session_id or session_id,
            task_id=task_id,
            turn_id=turn_id,
        )
        state._registered_task = task_context
        try:
            begin_task(
                state.agent.workspace_dir,
                task_context,
            )
        except Exception as exc:
            log.warn(
                "task_registry/begin_failed",
                session_id=session_id,
                task_id=task_id,
                error=str(exc),
            )
        provided_title = _meta_string(
            prompt_meta,
            "title",
            "session_title",
        )
        if provided_title:
            if provided_title != state.upstream_title:
                state.remember_binding_change(title=provided_title)
            state.upstream_title = provided_title
        billing_session_id = state.upstream_session_id or session_id
        state.current_turn_id = turn_id
        if state.trace_writer is not None and not device_wake:
            state.trace_writer.write(
                "turn.input",
                turn_id=turn_id,
                data={
                    "content": user_text,
                    "prompt": _prompt_blocks_for_trace(params.prompt),
                    "title": state.upstream_title,
                    "task_id": task_id,
                },
            )
        if state.session_llm is not None:
            state.session_llm.set_request_context(
                session_id=billing_session_id,
                turn_id=turn_id,
                title=state.upstream_title,
            )
        if state.session_llm is not None and (target_summary is None or pending_llm is not None):
            state.summary_llm = self._summary_llm_for_session(
                session_llm=state.session_llm,
                session_id=billing_session_id,
                title=state.upstream_title,
                client_info=self._client_info,
                required_input_tokens=state.agent.token_limit,
            )
        summary_for_turn = state.summary_llm if pending_llm is not None else target_summary or state.summary_llm
        if summary_for_turn is not None:
            summary_for_turn.set_request_context(
                session_id=billing_session_id,
                turn_id=turn_id,
                title=state.upstream_title,
                call_kind="context_summary",
            )
        initial_context_transition = None
        turn_llm = target_llm
        if prepared_model is not None and turn_llm is None:
            # A preference-only turn also needs an isolated view until dispatch.
            turn_llm = SessionBoundLLM(requested_llm, reasoning_effort=effort,
                                       raccoon_thinking_level=level, explicit_hosted=explicit_hosted)
            turn_llm.context_window = state.session_llm.context_window
            turn_llm.max_output_tokens = state.session_llm.max_output_tokens
            turn_llm.set_auto_model_candidates(state.session_llm.auto_model_candidates)
        if turn_llm is not None:
            turn_llm.set_request_context(
                session_id=billing_session_id, turn_id=turn_id, title=state.upstream_title,
                client_info=self._client_info,
            )
        if pending_llm is not None:
            target_summary.set_request_context(
                session_id=billing_session_id, turn_id=turn_id, title=state.upstream_title,
            )

            def reject_model_switch() -> None:
                if (
                    pending is not None
                    and state.pending_model is pending
                    and pending.matches_model(requested_llm_binding)
                ):
                    if _same_cloud_auto_choice(pending, requested_llm_binding, requested_target):
                        state.auto_retry_preference = pending
                    state.pending_model = None

            # Keep the accepted choice available to cancellation snapshots until preflight decides.
            initial_context_transition = InitialContextTransition(
                token_limit=requested_token_limit,
                previous_token_limit=state.agent.token_limit,
                summary_llm=state.summary_llm or state.session_llm,
                commit=apply_model_binding,
                thinking_enabled=target_thinking,
                on_rejected=reject_model_switch,
            )
        elif prepared_model is not None:
            initial_context_transition = InitialContextTransition(
                token_limit=prepared_model.token_limit if target_llm is not None else state.agent.token_limit,
                previous_token_limit=state.agent.token_limit,
                summary_llm=summary_for_turn,
                commit=commit_prepared_model,
                thinking_enabled=target_thinking,
            )
        if state.memory_extractor is not None and hasattr(state.memory_extractor, "set_turn_id"):
            state.memory_extractor.set_turn_id(turn_id)
        plan_approval = None if cloud_handoff else _plan_approval_from_meta(prompt_meta)
        if plan_approval is None and not cloud_handoff:
            plan_approval = _plan_approval_from_pending_text(
                state.pending_plan_approval,
                plan_detection_text,
            )
        holds_pending_plan = (
            not cloud_handoff
            and state.pending_plan_approval is not None
            and (
                text_declines_plan_execution(plan_detection_text)
                or text_requests_plan_revision(plan_detection_text)
                or str((plan_approval or {}).get("decision", "")).strip().lower()
                in {"deny", "denied", "reject", "rejected", "cancel", "cancelled", "no"}
            )
        )
        if holds_pending_plan:
            plan_approval = None
        plan_approval_approved = _plan_approval_is_approved(plan_approval)
        auto_approve_plan = not cloud_handoff and not holds_pending_plan and _meta_bool(
            prompt_meta,
            "auto_approve_plan",
            "skip_plan_approval",
        )
        session_force_plan_start = state.force_plan_start
        if session_force_plan_start and not cloud_handoff:
            state.force_plan_start = False
        prompt_force_plan_hint = _meta_bool(
            prompt_meta,
            "force_plan_start",
        )
        host_plan_hint = session_force_plan_start or prompt_force_plan_hint
        force_plan_start = (
            not cloud_handoff
            and not plan_approval_approved
            and (holds_pending_plan or text_requests_plan_start(plan_detection_text))
        )
        require_plan_approval = force_plan_start and not auto_approve_plan
        prompt_goal_request = _goal_request_from_meta(prompt_meta)
        if prompt_goal_request is not None:
            goal_result = await run_session_write(
                state.agent.session_log, self._apply_goal_action, state.agent, prompt_goal_request,
            )
            if "error" in goal_result:
                log.warn(
                    "session/goal_prompt_error",
                    session_id=session_id,
                    message=str(goal_result["error"]),
                )
            else:
                log.info(
                    "session/goal_prompt",
                    session_id=session_id,
                    status=(goal_result.get("goal") or {}).get("status"),
                )

        log.info(
            "session/prompt",
            session_id=session_id,
            message=user_text,
            upstream_session_id=state.upstream_session_id,
            task_id=task_id,
            turn_id=turn_id,
            turn_id_source="host" if provided_turn_id else "fallback",
            title=state.upstream_title,
            plan_detection_text=redact_diagnostic_text(plan_detection_text)[:500],
            host_plan_hint=host_plan_hint,
            force_plan_start=force_plan_start,
            require_plan_approval=require_plan_approval,
            plan_approval_approved=plan_approval_approved,
            auto_approve_plan=auto_approve_plan,
        )

        prompt_start = perf_counter()
        attachment_meter_token = start_token_meter()
        resource_paths = resource_image_paths(prepared_input) if prepared_input else []
        try:
            legacy_paths = _meta_string_list(prompt_meta, "image_attachment_paths", limit=MAX_INPUT_IMAGES)
            if legacy_paths and prepared_input is not None:
                tool = state.agent.tools.get("inspect_images")
                legacy_paths = await run_session_io(
                    register_legacy_image_paths, prepared_input, legacy_paths, state.agent.workspace_dir,
                    state.permission_engine, state.grant_store, getattr(state.agent, "_input_allow_full_access", False),
                    resolve_image=getattr(tool, "_resolve_from_active_root", None),
                )
            if resource_paths or "image_attachment_paths" in prompt_meta:
                paths = list(dict.fromkeys([*legacy_paths, *resource_paths]))[:MAX_INPUT_IMAGES]
                prompt_meta = {**prompt_meta, "image_attachment_paths": paths}
            image_attachment_context = await self._run_image_attachment_tool(
                state=state,
                session_id=session_id,
                turn_id=turn_id,
                user_text=user_text,
                prompt_meta=prompt_meta,
                target_llm=target_llm,
                target_thinking=target_thinking if target_llm is not None else False,
            )
            attachment_meter = get_token_meter()
        finally:
            reset_token_meter(attachment_meter_token)

        try:
            await self._ensure_mcp_loaded()
            if state.expert_context is None:
                await self._ensure_skills_loaded()
        except asyncio.CancelledError:
            if not state.cancelled:
                raise
            return PromptResponse(stop_reason="cancelled", field_meta={"ok": True})

        requested_host_skills = _meta_string_list(prompt_meta, "selected_skill_names")
        try:
            explicit_skill = await prepare_skill_invocation(
                state.skill_loader, plan_detection_text, tuple(requested_host_skills),
            )
        except Exception as exc:
            log.warn("skills/reload_error", session_id=session_id, message=str(exc))
            explicit_skill = resolve_explicit_skill_invocation(state.skill_loader, plan_detection_text)
        if (
            explicit_skill is not None
            and getattr(explicit_skill, "source", None) == "connector"
        ):
            explicit_skill = None
        host_selected_skill_names = tuple(
            name
            for name in requested_host_skills
            if state.skill_loader is not None
            and (skill := state.skill_loader.get_skill(name)) is not None
            and getattr(skill, "source", None) != "connector"
        )
        explicitly_selected_skill_names = tuple(
            dict.fromkeys(
                (
                    *((explicit_skill.name,) if explicit_skill else ()),
                    *host_selected_skill_names,
                )
            )
        )
        state.explicitly_allowed_skill_names.clear()
        if explicit_skill is not None:
            state.explicitly_allowed_skill_names.add(explicit_skill.name)
        state.explicitly_allowed_skill_names.update(host_selected_skill_names)
        if explicit_skill is not None:
            log.info(
                "skill/invocation",
                session_id=session_id,
                skill=explicit_skill.name,
                source=explicit_skill.source,
            )
        if host_selected_skill_names:
            log.info(
                "skill/host_selected",
                session_id=session_id,
                skills=",".join(host_selected_skill_names),
            )

        # Resolve current-turn selection before applying execution-policy visibility.
        if state.skill_selector is not None:
            try:
                from box_agent.tools.skill_loader import SKILL_SLOT_SENTINEL
                current_system = state.agent.messages[0].content
                if SKILL_SLOT_SENTINEL in current_system:
                    state.skill_selector.bind(current_system)
                update_catalog = getattr(state.agent, "update_skill_catalog", None)
                if callable(update_catalog):
                    update_catalog(state.skill_selector, skill_selection_text, refresh=False)
                else:
                    new_prompt = state.skill_selector.update(skill_selection_text, refresh=False)
                    if new_prompt is not None:
                        self._set_agent_system_prompt(state.agent, new_prompt)
                        log.info(
                            "skills/filtered",
                            session_id=session_id,
                            matched=",".join(state.skill_selector.matched_skill_names),
                            query_chars=len(state.skill_selector.cumulative_query),
                            prompt_chars=len(new_prompt),
                        )
                self._sync_cache_fingerprint_context(state)
            except Exception as exc:
                log.warn("skills/filter_error", session_id=session_id, message=str(exc))

        matched_skill_names = (
            state.skill_selector.matched_skill_names
            if state.skill_selector is not None
            else ()
        )
        if state.skill_loader is not None:
            for skill_name in matched_skill_names:
                skill = state.skill_loader.get_skill(skill_name)
                if skill is not None and getattr(skill, "source", None) == "connector" and _connector_skill_is_available(
                    skill, state.selected_connector_ids, getattr(state.agent, "connector_discovery", None)
                ):
                    state.connector_skill_grants.add(skill.name)

        if state.agent.skill_runtime is not None:
            state.agent.skill_runtime.select(explicitly_selected_skill_names)
        # Compatibility views describe only successful delivery in this turn;
        # selection and directory matches do not own a second loading state.
        state.preloaded_skill_names.clear()
        state.preloaded_skill_hashes.clear()
        state.preloaded_skill_attributions.clear()
        self._sync_cache_fingerprint_context(state)

        input_value = UserInput(tuple(params.prompt), context,
                                turn_id)
        if prepared_input is None:
            prepared_input, _ = prepare_user_input(
                input_value, state.agent.workspace_dir, state.permission_engine,
                attachment_grants=state.grant_store,
                allow_full_access=getattr(state.agent, "_input_allow_full_access", False),
            )
        prepared_input["policy"] = {"ui_language": ui_language,
                                    "user_decision_response": user_decision_response,
                                    "turn_hints": not state.utility_session}
        if image_attachment_context:
            prepared_input["image_result"] = image_attachment_context.text
            if getattr(image_attachment_context, "tool_result", None) is not None:
                prepared_input["image_tool"] = image_attachment_context.tool_result
        attachment_images = image_attachment_context.image_content if image_attachment_context else None
        eligible = image_attachment_context.image_context_eligible if image_attachment_context else True
        image_content, eligible = combine_attachment_images(
            prepared_input, prompt_images, attachment_images or [],
            _meta_string_list(prompt_meta, "image_attachment_paths", limit=MAX_INPUT_IMAGES), eligible,
        )
        image_kwargs = (
            {
                "image_content": image_content,
                "image_source": "user_upload",
                "image_context_eligible": eligible,
            }
            if image_content else {}
        )
        input_kind = prepared_input.get("kind")
        runtime_input = (
            device_wake or input_kind in _DEVICE_RUNTIME_INPUT_KINDS
            or (input_kind == "device_delegation_continuation" and user_decision_response is not None
                and user_decision_response["trigger"] == "timeout")
        )
        if state.device_delegations is not None:
            source_device = _meta_string(prompt_meta, "sourceDeviceId")
            interactive = (not runtime_input and input_kind not in _DEVICE_INPUT_KINDS
                           and not any(prompt_meta.get(k) for k in ("auto_recovery", "scheduleTaskId", "billing_resume")))
            state.device_delegations.bind_grant_turn(
                turn_id, source_device if interactive else "",
                partial(self._ask_device_grant, session_id, ui_language) if interactive else None,
                lookup_unlisted=bool(self._device_approval_relay or source_device),
            )
        if device_wake:
            broker = state.device_delegations
            async with session_write_lock(broker.log):
                if not state.prompt_stop_requested:
                    broker.admit_wake(turn_id)
        else:
            if runtime_input:
                image_kwargs["input_source"] = "runtime"
            title_input = None
            if state.auto_title_pending:
                prepared_input["policy"]["session_title"] = "deferred"
                if (not self._closing and input_kind not in _DEVICE_INPUT_KINDS and not cloud_handoff
                        and not user_decision_response and not prompt_meta.get("auto_recovery")
                        and not prompt_meta.get("history_edit")):
                    files = context.get("files") or []
                    name = files[0].get("name", "") if files else ""
                    if not name and prompt_images:
                        name = {"zh": "图片", "ja": "画像"}.get(ui_language, "Image")
                    if request_text.strip() or name:
                        title_input = SessionTitle(turn_id, request_text, name)
                        prepared_input["policy"]["session_title"] = {"attachmentName": name} if name else {}
            await state.agent.aadd_user_message(
                input_value, input_facts=prepared_input,
                host_connector_status=host_connector_status, **image_kwargs,
            )
            if title_input:
                state.auto_title_pending = False
                state.session_title = title_input
            if state.session_title and state.session_title.title is None:
                self._start_session_title(session_id, state, target_llm)

        if not cloud_handoff and state.pending_plan_approval is not None:
            if not (plan_approval_approved or holds_pending_plan):
                await run_session_write(
                    state.agent.session_log, CompletionChecks.close_pending, state.agent.tools,
                    CompletionContext(
                        (), lambda: state.cancelled, state.agent.session_log, turn_id,
                        resume_scope=state.agent.messages,
                    ),
                )
            if not holds_pending_plan:
                state.pending_plan_approval = None

        # Drain any stale injections from a previous turn
        for stale in state.inject_queue.begin_run(discard_pending=True):
            log.warn("session/inject_stale", session_id=session_id,
                     text=redact_diagnostic_text(_inject_item_text(stale))[:80])
        skillhub_search_tool = state.agent.tools.get("search_skillhub")
        if isinstance(skillhub_search_tool, SkillHubSearchTool):
            skillhub_search_tool.reset_turn()

        state.mcp_runtime_updates_requested = False
        cancelled_during_preparation = state.prompt_stop_requested
        state.turn_active = not cancelled_during_preparation
        meter_token = start_token_meter()
        turn_meter = get_token_meter()
        if turn_meter is not None:
            turn_meter.merge(attachment_meter)
        browser_owner = f"{session_id}:{turn_id}"
        browser_owner_token = set_browser_runtime_owner(browser_owner)
        # Per-session BrowserContext routing: every Playwright call made by
        # this turn (including nested sub-agent runs after they rebind the key)
        # starts from the MCP client owned by this session.
        browser_session_token = set_browser_session_key(session_id)
        browser_host_token = set_browser_host_binding(
            _meta_string(prompt_meta, "browser_host_binding") or None
        )
        auto_enabled = (
            not cloud_handoff
            and state.config.agent.goal_autopilot_enabled
            and state.config.agent.goal_autopilot_max_turns > 0
        )
        message_display = MessageDisplay()
        autopilot = GoalAutopilotController(
            max_turns=state.config.agent.goal_autopilot_max_turns,
            no_progress_limit=state.config.agent.goal_autopilot_no_progress_turns,
        )
        try:
            if cancelled_during_preparation:
                stop_reason = StopReason.CANCELLED.value
            else:
                memory_scope = nullcontext()
                if not runtime_input:
                    input_id = prepared_input["id"]
                    current_input = next((
                        message for message in reversed(state.agent.messages)
                        if message.role == "user" and message.source == "user"
                        and (message.input_facts or {}).get("id") == input_id
                    ), None)
                    memory_scope = memory_user_turn(
                        state, user_text=plan_detection_text, logged_user_text=user_text,
                        preload_receipt=preload_receipt, input_context=context, user_message=current_input,
                        session_id=state.upstream_session_id or session_id, turn_id=turn_id,
                    )
                async with memory_scope:
                    stop_reason = await self._run_turn(
                        state,
                        session_id,
                        message_display=message_display,
                        task_context=task_context,
                        turn_id=turn_id,
                        billing_session_id=billing_session_id,
                        force_plan_start=force_plan_start,
                        require_plan_approval=require_plan_approval,
                        plan_approval=plan_approval,
                        plan_start_text=plan_detection_text,
                        explicitly_selected_skill_names=explicitly_selected_skill_names,
                        ui_language=ui_language,
                        clear_prompt_grants=False,
                        pending_llm=turn_llm,
                        pending_summary_llm=target_summary,
                        initial_context_transition=initial_context_transition,
                        max_tool_calls=0 if cloud_handoff else None,
                        completion_checks_enabled=not cloud_handoff,
                    )
                    while (
                        auto_enabled
                        and not state.wrap_up_requested
                        and state.pending_plan_approval is None
                        and should_continue_goal_autopilot(state.agent, stop_reason)
                    ):
                        if autopilot.check_turn_limit():
                            break
                        if state.cancelled or state.agent.goal is None:
                            break
                        autopilot.begin_continuation()
                        continuation = goal_autopilot_prompt(
                            state.agent.goal,
                            autopilot.continuations,
                            state.config.agent.goal_autopilot_max_turns,
                        )
                        log.info(
                            "goal_autopilot/continue",
                            session_id=session_id,
                            continuation=autopilot.continuations,
                            max_continuations=state.config.agent.goal_autopilot_max_turns,
                        )
                        await state.agent.aadd_user_message(continuation)
                        before_signature = goal_autopilot_progress_signature(state.agent.goal)
                        stop_reason = await self._run_turn(
                            state,
                            session_id,
                            message_display=message_display,
                            task_context=task_context,
                            turn_id=turn_id,
                            billing_session_id=billing_session_id,
                            plan_start_text=plan_detection_text,
                            clear_prompt_grants=False,
                        )
                        after_signature = goal_autopilot_progress_signature(state.agent.goal)
                        if should_continue_goal_autopilot(state.agent, stop_reason):
                            if autopilot.record_progress(before_signature, after_signature):
                                break
        except asyncio.CancelledError as exc:
            if state.trace_writer is not None:
                state.trace_writer.write(
                    "turn.error",
                    turn_id=turn_id,
                    data={
                        "message": str(exc),
                        "error_type": type(exc).__name__,
                        "unexpected": not state.cancelled,
                    },
                )
            if state.cancelled:
                raise
            state.last_error = "Agent execution was interrupted unexpectedly."
            stop_reason = StopReason.ERROR.value
        except BaseException as exc:
            if state.trace_writer is not None:
                state.trace_writer.write(
                    "turn.error",
                    turn_id=turn_id,
                    data={
                        "message": str(exc),
                        "error_type": type(exc).__name__,
                        "unexpected": True,
                    },
                )
            raise
        finally:
            state.turn_active = False
            state.inject_queue.end_run()
            for identifier, status in state.inject_queue.terminal_receipts():
                update = update_agent_message(text_block(""))
                update.field_meta = {"inputStatus": {"injectionId": identifier, "status": status}}
                try:
                    await self._send(session_id, turn_id, update)
                except Exception:
                    log.warn("session/input_status_delivery_failed", session_id=session_id,
                             injection_id=identifier, status=status)
            bash_tool = state.agent.tools.get("bash")
            write_tool = state.agent.tools.get("write_file")

            def _log_cleanup_success(kind: str, values: list[str]) -> None:
                if kind == "bash" and values:
                    log.info(
                        "bash/session_cleanup",
                        session_id=session_id,
                        turn_id=turn_id,
                        lifetime=BASH_LIFETIME_TURN,
                        count=len(values),
                        bash_ids=values,
                    )
                elif kind == "write_file" and values:
                    log.info(
                        "write_file/session_cleanup",
                        session_id=session_id,
                        turn_id=turn_id,
                        count=len(values),
                        paths=values,
                    )

            def _log_cleanup_error(kind: str, error: Exception) -> None:
                log.error(
                    {
                        "bash": "bash/session_cleanup_failed",
                        "write_file": "write_file/session_cleanup_failed",
                        "browser": "browser/session_cleanup_failed",
                    }.get(kind, "session_cleanup_failed"),
                    session_id=session_id,
                    turn_id=turn_id,
                    error=str(error),
                )

            try:
                cleanup_result = await cleanup_turn_resources(
                    bash_tool=bash_tool if isinstance(bash_tool, BashTool) else None,
                    write_tool=write_tool if isinstance(write_tool, WriteTool) else None,
                    browser_owner=browser_owner,
                    bash_lifetime=BASH_LIFETIME_TURN,
                    release_browser=release_browser_runtime,
                    on_success=_log_cleanup_success,
                    on_error=_log_cleanup_error,
                )
            finally:
                reset_browser_runtime_owner(browser_owner_token)
                reset_browser_session_key(browser_session_token)
                reset_browser_host_binding(browser_host_token)
            turn_meter = get_token_meter()
            reset_token_meter(meter_token)
        cloud_handoff_ready = False
        if (
            cloud_handoff
            and stop_reason == StopReason.END_TURN.value
            and not state.cancelled
        ):
            try:
                validate_cloud_handoff(message_display.final_content)
            except ValueError as exc:
                cause = exc.__cause__
                logger.warning(
                    "Invalid cloud handoff: %s (json_offset=%s, chars=%d)",
                    exc, getattr(cause, "pos", None), len(message_display.final_content),
                )
                state.last_error = str(exc)
                state.last_error_code = "invalid_cloud_handoff"
                stop_reason = StopReason.ERROR.value
            else:
                cloud_handoff_ready = True
        waiting_for_user = stop_reason == StopReason.WAITING_FOR_USER.value
        if not cancelled_during_preparation:
            state.waiting_for_user_input = waiting_for_user
        wrap_up_incomplete = bool(
            state.wrap_up_requested
            and state.agent.goal is not None
            and state.agent.goal.status != "complete"
        )
        failed = stop_reason in {StopReason.ERROR.value, StopReason.INTERRUPTED.value}
        execution_status = (
            "cancelled"
            if state.cancelled or stop_reason == StopReason.CANCELLED.value
            else "waiting_for_user"
            if waiting_for_user
            else "error"
            if failed
            else "incomplete"
            if wrap_up_incomplete
            else "completed"
        )
        if not state.cancelled:
            await state.finish_execution(execution_status)
        turn_total_tokens = turn_meter.total_tokens if turn_meter else 0
        duration_ms = int((perf_counter() - prompt_start) * 1000)

        if state.trace_writer is not None:
            usage = {
                "input_tokens": turn_meter.prompt_tokens if turn_meter else 0,
                "output_tokens": turn_meter.completion_tokens if turn_meter else 0,
                "total_tokens": turn_total_tokens,
                "calls": turn_meter.calls if turn_meter else 0,
            }
            if turn_meter and turn_meter.cache_usage_reported_calls:
                usage["cached_tokens"] = turn_meter.cached_tokens
            state.trace_writer.write(
                "turn.end",
                turn_id=turn_id,
                data={
                    "stop_reason": stop_reason,
                    "duration_ms": duration_ms,
                    "usage": usage,
                    "goal_autopilot_continuations": autopilot.continuations,
                    "task_id": task_id,
                },
            )

        log.info(
            "session/done",
            session_id=session_id,
            upstream_session_id=state.upstream_session_id,
            turn_id=turn_id,
            stop_reason=stop_reason,
            duration_ms=duration_ms,
            total_tokens=turn_total_tokens,
            cached_tokens=turn_meter.cached_tokens if turn_meter else 0,
            cache_usage_reported_calls=(
                turn_meter.cache_usage_reported_calls if turn_meter else 0
            ),
            goal_autopilot_continuations=autopilot.continuations,
            goal_autopilot_budget_exhausted=autopilot.budget_exhausted,
            goal_autopilot_no_progress_exhausted=autopilot.no_progress_exhausted,
            goal_autopilot_no_progress_turns=autopilot.no_progress_turns,
        )
        # Map box-agent stop reasons to ACP-valid StopReason values.
        # ACP only accepts: "end_turn", "max_tokens", "max_turn_requests", "refusal", "cancelled"
        _ACP_STOP_REASON_MAP = {
            "end_turn": "end_turn",
            "cancelled": "cancelled",
            "max_steps": "max_turn_requests",
            "max_tokens": "max_tokens",
            "waiting_for_user": "end_turn",
            "error": "end_turn",
        }
        acp_stop_reason = _ACP_STOP_REASON_MAP.get(stop_reason, "end_turn")
        if stop_reason == StopReason.ERROR.value and state.last_error_category == "content_filter":
            acp_stop_reason = "refusal"
        elif (
            (autopilot.budget_exhausted or autopilot.no_progress_exhausted)
            and state.agent.goal is not None
            and state.agent.goal.status == "active"
        ):
            acp_stop_reason = "max_turn_requests"
        if wrap_up_incomplete and stop_reason == StopReason.END_TURN.value:
            acp_stop_reason = "max_turn_requests"
        # ACP has no generic error stop reason. Keep stopReason protocol-valid
        # and expose the internal outcome in stable response metadata instead.
        response_meta: dict[str, Any] = {
            "turnId": turn_id,
            "ok": not failed,
            "error": (state.last_error or "Agent execution failed.") if failed else None,
            "lastStopReason": stop_reason,
            "runStatus": execution_status,
            "completed": execution_status == "completed",
            "paused": False,
            "usage": {
                "totalTokens": turn_total_tokens,
                "sessionId": billing_session_id,
                "taskId": task_id,
                "turnId": turn_id,
            }
        }
        # 只在最外层用户请求结束时发布一次最终回答回执，不在每个内部 DoneEvent 时发布。
        # 自动续跑可能替换阶段性回答，资源清理失败也可能改变最终状态。
        # 因此必须在这些步骤完成后确认；等待审批、失败或预算耗尽都不触发成功折叠。
        response_meta["history_revision_id"] = state.agent.session_log.current_revision() if state.agent.session_log else "initial"
        if state.wrap_up_requested:
            response_meta["wrapUp"] = {"requested": True, "goalIncomplete": wrap_up_incomplete}
        if cloud_handoff:
            response_meta["cloudHandoff"] = (
                cloud_handoff_ready
                and not failed
                and not state.cancelled
                and stop_reason == StopReason.END_TURN.value
                and acp_stop_reason == "end_turn"
                and not wrap_up_incomplete
            )
        response_meta["messageDisplay"] = message_display.receipt(
            completed=(
                not failed
                and not waiting_for_user
                and (response_meta["cloudHandoff"] if cloud_handoff else state.pending_plan_approval is None)
                and stop_reason == StopReason.END_TURN.value
                and not autopilot.budget_exhausted
                and not autopilot.no_progress_exhausted
                and not wrap_up_incomplete
            ),
            duration_ms=duration_ms,
            include_previous=not cloud_handoff,
        )
        if state.agent.goal is not None or autopilot.continuations > 0:
            response_meta["goalAutopilot"] = {
                "enabled": auto_enabled,
                "continuations": autopilot.continuations,
                "budgetExhausted": autopilot.budget_exhausted,
                "noProgressExhausted": autopilot.no_progress_exhausted,
                "noProgressTurns": autopilot.no_progress_turns,
                "lastStopReason": stop_reason,
            }
        if state.completion_unverified:
            response_meta["completionUnverified"] = state.completion_unverified
        if failed and state.last_error_code is not None:
            response_meta["errorCode"] = state.last_error_code
        if failed and state.last_error_category:
            response_meta["errorCategory"] = state.last_error_category
        if failed and state.last_error_details:
            response_meta["errorDetails"] = state.last_error_details
        # Per-turn token total (multi-step loop + summarization + in-turn
        # memory extraction) for host-side telemetry. Best-effort: fire-and-
        # forget memory extractions that finish after this point are not
        # reflected. See box_agent.llm.token_meter.
        if (
            state.device_delegations is not None and not state.cancelled
            and not failed and not waiting_for_user and acp_stop_reason == "end_turn"
        ):
            async with session_write_lock(state.device_delegations.log):
                state.device_delegations.end(turn_id)
        return PromptResponse(
            stop_reason=acp_stop_reason,
            field_meta=response_metadata(response_meta),
        )

    def _device_cancel_enabled(self, session_id: str) -> bool:
        state = self._sessions.get(session_id)
        binding = self._dormant.get(session_id)
        return (self._device_delegation_receiver
                or (state is not None and state.device_delegations is not None)
                or (binding is not None and binding.params is not None and _device_enabled(binding.params.field_meta)))

    async def cancel(self, session_id: str, **meta: Any) -> None:
        meta = request_metadata(meta)
        targeted_cancel = self._device_cancel_enabled(session_id)
        user_stop = meta.get("cancelReason") == "user"
        target = _meta_string(meta, "turn_id") if targeted_cancel or user_stop else ""
        if targeted_cancel and not target and "turn_id" in meta:
            return
        await self._cancel_turn(session_id, target, targeted_cancel=targeted_cancel, user_stop=user_stop)

    async def _cancel_turn(
        self, session_id: str, target: str, *, targeted_cancel: bool, user_stop: bool = False,
    ) -> bool:
        waking = self._waking_prompts.get(session_id)
        if waking is not None:
            turn_id, cancelled = waking
            if target and target != turn_id:
                return False
            cancelled.set()
            return True
        state = self._sessions.get(session_id)
        if state is None:
            return False
        active_turn = (state.prompt_target_turn or state._prompt_turn_id) if state._prompt_in_progress else ""
        if not active_turn and state.turn_active:
            active_turn = state.current_turn_id
        if user_stop and target and target != (state._prompt_turn_id or state.current_turn_id):
            return False
        if target and target != active_turn:
            return False
        if user_stop and state.turn_active and not state.cancelled and not state.utility_session:
            state._user_stop_requested = True
        if targeted_cancel and state._prompt_in_progress:
            state.prompt_stop_requested = True
        if state._history_edit_in_progress:
            state._history_cancel_requested = True
        if state.trace_writer is not None:
            state.trace_writer.write(
                "turn.cancel_requested",
                turn_id=active_turn if targeted_cancel else state.current_turn_id,
            )
        state.request_cancel()
        for watch in self._mcp_apps.observations.watches.values():
            if watch.session_id == session_id:
                self._mcp_apps.observations.stop(watch, "cancelled")
        pending_suggestions = state.follow_up_suggestions_task
        if pending_suggestions is not None and not pending_suggestions.done():
            pending_suggestions.cancel()
        if state.device_delegations is not None and active_turn:
            state.device_delegations.interrupt_waits(active_turn)
            async with session_write_lock(state.device_delegations.log):
                state.device_delegations.stop(active_turn)
        log.info("session/cancel", session_id=session_id, message="Cancel requested")
        return True

    def _apply_goal_action(self, agent: Agent, params: dict[str, Any]) -> dict[str, Any]:
        action = str(params.get("action") or "get").strip().lower()
        if action == "status":
            action = "get"
        if action == "create":
            action = "set"
        evidence = params.get("evidence")
        progress = params.get("progress")
        blocked_reason = params.get("blockedReason")
        completed_by = params.get("completedBy")

        if action == "get":
            return {"ok": True, "goal": _goal_payload(agent)}

        if action == "set":
            objective = params.get("objective")
            if not isinstance(objective, str) or not objective.strip():
                return {"error": "empty_objective"}
            try:
                agent.set_goal(
                    objective,
                    evidence=evidence,
                    progress=progress,
                    blocked_reason=blocked_reason,
                    completed_by=completed_by,
                )
            except ValueError:
                return {"error": "empty_objective"}

            raw_status = params.get("status")
            status = raw_status.strip().lower() if isinstance(raw_status, str) else "active"
            if status == "paused":
                agent.pause_goal()
            elif status == "complete":
                agent.complete_goal(evidence=evidence, progress=progress, completed_by=completed_by)
            elif status == "blocked":
                reason = blocked_reason if isinstance(blocked_reason, str) else ""
                if not reason.strip():
                    return {"error": "empty_blocked_reason"}
                agent.block_goal(reason, evidence=evidence, progress=progress)
            elif status not in ("", "active"):
                return {"error": f"invalid_status: {status}"}
            return {"ok": True, "goal": _goal_payload(agent)}

        if action == "pause":
            if agent.pause_goal() is None:
                return {"error": "goal_not_found"}
            return {"ok": True, "goal": _goal_payload(agent)}

        if action == "resume":
            if agent.resume_goal() is None:
                return {"error": "goal_not_found"}
            return {"ok": True, "goal": _goal_payload(agent)}

        if action == "complete":
            if agent.complete_goal(evidence=evidence, progress=progress, completed_by=completed_by) is None:
                return {"error": "goal_not_found"}
            return {"ok": True, "goal": _goal_payload(agent)}

        if action == "progress":
            if agent.update_goal_progress(progress, evidence=evidence) is None:
                return {"error": "goal_not_found"}
            return {"ok": True, "goal": _goal_payload(agent)}

        if action == "block":
            reason = blocked_reason if isinstance(blocked_reason, str) else ""
            if not reason.strip():
                return {"error": "empty_blocked_reason"}
            try:
                goal = agent.block_goal(reason, evidence=evidence, progress=progress)
            except ValueError:
                return {"error": "empty_blocked_reason"}
            if goal is None:
                return {"error": "goal_not_found"}
            return {"ok": True, "goal": _goal_payload(agent)}

        if action == "clear":
            agent.clear_goal()
            return {"ok": True, "goal": None}

        return {"error": f"unknown_action: {action}"}

    async def _notify_history_import_progress(self, progress: dict[str, Any]) -> None:
        notify = getattr(self._conn, "ext_notification", None)
        if notify is not None:
            await notify("history/import_progress", progress)

    async def ext_method(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        """Handle custom ACP extension methods (called as ``_<method>``)."""
        handle = params.get("sessionId")
        mcp_app = method.startswith("mcp/apps/")
        if method == "mcp/apps/view" and isinstance(handle, str) and handle not in self._sessions:
            # Optional view cleanup must not wake a dormant/retired session.
            return {}
        device_event = method == "device/event"
        session_method = method in {"goal", "inject", "cancel_inject", "request_wrap_up",
                                    "memory_proposal_list", "memory_proposal_apply"} or mcp_app or device_event
        if not session_method or not isinstance(handle, str):
            return await self._dispatch_ext_method(method, params)
        # Explicit rebinding revokes admission and settles MCP interaction receipts.
        # Preserve the MCP-specific rejection while its previous owner is retiring.
        state = self._sessions.get(handle)
        if mcp_app and state is not None and state._mcp_apps_closing and handle not in self._retirements:
            return await self._dispatch_ext_method(method, params)
        state = await self._bound_session(handle, device_event=device_event)
        if state is None:
            if not device_event and self._is_session_handle(handle):
                raise RequestError(-32012, "SESSION_RESUME_REQUIRED", {"code": "SESSION_RESUME_REQUIRED"})
            return await self._dispatch_ext_method(method, params)
        if mcp_app:
            state.mcp_app_calls += 1
        else:
            state.extension_calls += 1
        try:
            return await self._dispatch_ext_method(method, params)
        finally:
            if mcp_app:
                state.mcp_app_calls -= 1
            else:
                state.extension_calls -= 1
            state.last_used = perf_counter()
            self._trim_idle_sessions()

    async def _dispatch_ext_method(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        if method in {"inject", "llm/prompt", "memory_proposal_list"} and isinstance(params.get("_meta"), dict):
            params = {**params, "_meta": request_metadata(params["_meta"])}
        if method == "session/ping":
            nonce = params.get("nonce")
            if not isinstance(nonce, str) or not 1 <= len(nonce) <= 128:
                raise RequestError(-32602, "Invalid ping nonce")
            return {"nonce": nonce, "accepting": not self._closing}
        if method == "session/retry_cleanup":
            self._require_accepting_requests()
            handle, turn_id = params.get("sessionId"), params.get("turn_id")
            if (not isinstance(handle, str) or not 1 <= len(handle) <= 4096
                    or not isinstance(turn_id, str) or not 1 <= len(turn_id) <= 512):
                raise RequestError(-32602, "Cleanup retry requires sessionId and turn_id")
            record = self._retired_cleanups.get((handle, turn_id))
            identity = memory_identity(self._config.agent.memory_tenant_id, self._config.agent.memory_user_id)
            if record is None or record.identity != identity:
                raise RequestError(-32012, "UNKNOWN_CANCELLED_TURN", {"code": "UNKNOWN_CANCELLED_TURN"})
            if record.complete:
                return {"status": "complete", "sessionId": handle, "turn_id": turn_id}
            if record.requested_attempt is None or record.requested_attempt.done():
                assert record.retry is not None
                task = record.requested_attempt = asyncio.create_task(
                    record.retry(), name="acp-requested-cleanup-retry",
                )
                self._cancelled_session_cleanup.add(task)

                def finished_retry(done: asyncio.Task) -> None:
                    self._cancelled_session_cleanup.discard(done)
                    if not done.cancelled() and (error := done.exception()) is not None:
                        log.warn("session/cancel_cleanup_failed", session_id=handle,
                                 turn_id=turn_id, error_type=type(error).__name__)
                task.add_done_callback(finished_retry)
            return {"status": "running", "sessionId": handle, "turn_id": turn_id}
        if method in {"history/import", "history/import_cancel"}:
            from box_agent.session_import_jobs import HistoryImportJobError

            self._require_accepting_requests()
            try:
                if method == "history/import_cancel":
                    return await self._history_imports.cancel(params.get("token"), params.get("attemptId"))
                return await self._history_imports.run(params.get("token"), params.get("attemptId"))
            except HistoryImportJobError as exc:
                raise RequestError(-32602 if exc.code == "HISTORY_IMPORT_FAILED" else -32000,
                                   exc.code, {"code": exc.code}) from exc
            except (OSError, ValueError, TypeError, KeyError) as exc:
                raise RequestError(-32602, "HISTORY_IMPORT_FAILED") from exc
        if method == "cancel_session_replay":
            session_id, request_id = params.get("sessionId"), params.get("requestId")
            if not isinstance(session_id, str) or not _valid_replay_request_id(request_id):
                raise RequestError(-32602, "Invalid replay cancellation")
            replay = self._session_replays.get(session_id)
            if replay is not None and replay.request_id == request_id:
                replay.cancel()
                await asyncio.gather(asyncio.shield(replay.task), return_exceptions=True)
                if self._session_replays.get(session_id) is replay:
                    self._session_replays.pop(session_id)
            return {"settled": True}
        if method.startswith("mcp/apps/"):
            self._require_accepting_requests()
            if method == "mcp/apps/call":
                with _request_org_scope(params.get("_meta")):
                    return await self._mcp_apps.dispatch(method, params)
            return await self._mcp_apps.dispatch(method, params)
        if method == "device/cancel_turn":
            sid, turn = params.get("sessionId"), params.get("turnId")
            if not isinstance(sid, str) or not isinstance(turn, str) or not turn.strip():
                raise ValueError("sessionId and target turnId are required")
            if not self._device_cancel_enabled(sid):
                return {"accepted": False}
            return {"accepted": await self._cancel_turn(sid, turn, targeted_cancel=True)}
        if method == "device/event":
            sid = params.get("sessionId", "")
            if not isinstance(sid, str):
                raise ValueError("invalid device sessionId")
            if any(sid in binding.handles for binding in self._session_bindings_in_progress.values()):
                raise _session_busy_error(sid, rebinding=True)
            state = self._sessions.get(sid)
            if state is None or state.device_delegations is None:
                raise ValueError("device capability is not enabled for this session")
            async with session_write_lock(state.device_delegations.log):
                if state.device_wake_closed:
                    raise _session_busy_error(sid, rebinding=True)
                receipt = state.device_delegations.event(params)
            self._schedule_device_wake(sid, state)
            return receipt
        if method == "request_wrap_up":
            state = self._sessions.get(params.get("sessionId", ""))
            if state is None:
                return {"error": "session_not_found"}
            if not state.turn_active or state.cancelled:
                return {"error": "no_active_turn"}
            if params.get("turnId") and params["turnId"] != state.current_turn_id:
                return {"error": "turn_mismatch"}
            remaining = params.get("remainingSeconds")
            if (
                isinstance(remaining, bool)
                or not isinstance(remaining, int)
                or not 0 < remaining <= 10800
            ):
                return {"error": "invalid_remaining_seconds"}
            if state.wrap_up_requested:
                return {"ok": True, "deduplicated": True}
            state.wrap_up_requested = True
            state.inject_queue.submit(MessageInjection(
                InjectionKind.BUDGET,
                f"The host execution time budget has about {remaining} seconds remaining. "
                "Begin wrapping up the current task now. Do not expand scope or start new research. "
                "Use the remaining time for necessary saves/exports and bounded verification "
                "against the user's requirements, pending work, and expected deliverables. "
                "Check that produced files exist and are usable when applicable; retain existing "
                "workflow quality gates. Report what is completed and verified, file locations, "
                "unchecked or unfinished items, and a concrete continuation point. "
                "Do not claim success solely because a file was created or time is running out. "
                "Do not mark an unfinished goal complete. Finish with a concise final response "
                "in the user's language before the deadline; no automatic goal continuation "
                "will follow this run.",
                injection_id=f"wrap-up:{uuid4()}",
            ))
            return {"ok": True}
        if method == "inject":
            session_id = params.get("sessionId", "")
            state = self._sessions.get(session_id)
            if not state:
                return {"error": "session_not_found"}
            structured = "prompt" in params
            if structured == ("text" in params):
                return {"error": "INVALID_INJECTION_INPUT:provide_exactly_one_of_text_and_prompt"}
            injection_id = params.get("injectionId")
            if structured and (not isinstance(injection_id, str) or not injection_id.strip()):
                return {"error": "INVALID_INJECTION_ID"}
            injection_id = injection_id or str(uuid4())
            try:
                blocks = params["prompt"] if structured else [
                    {"type": "text", "text": params["text"]}, *params.get("resources", []),
                ]
                if not isinstance(blocks, list) or (structured and "resources" in params):
                    raise ValueError("INVALID_INPUT_BLOCKS")
                host_meta = params.get("_meta") or {}
                input_engine, preview = _preview_input_grants(state, host_meta)
                value = UserInput(tuple(blocks), params.get("_meta") or {}, injection_id)
                local_reply = (self._input_policy.reply_for(
                    original_request(value.user_text, value.context),
                    _meta_string(params.get("_meta") or {}, "ui_language", "uiLanguage").lower(),
                ) if self._input_policy is not None and not state.utility_session else None)
                from box_agent.injections import submit_user_input
                receipt = submit_user_input(
                    value, agent=state.agent, queue=state.inject_queue,
                    # A handoff owns one JSON response. Keep receipt lookup for
                    # retries, but leave new input with the host for its next turn.
                    active=state.turn_active and not state._cloud_handoff_active,
                    local_reply=local_reply, permission_engine=input_engine,
                    attachment_grants=preview or state.grant_store,
                )
                if preview is not None and not receipt.get("deduplicated"):
                    state.grant_store.accept_attachment_files(preview)
                return receipt
            except (ValueError, TypeError) as exc:
                return {"error": str(exc), "injectionId": injection_id}
        if method == "cancel_inject":
            session_id = params.get("sessionId", "")
            injection_id = params.get("injectionId", "")
            state = self._sessions.get(session_id)
            if not state:
                return {"error": "session_not_found"}
            if not injection_id:
                return {"error": "empty_injection_id"}
            removed = state.inject_queue.cancel(injection_id)
            log.info(
                "session/inject_cancel",
                session_id=session_id,
                injection_id=injection_id,
                removed=removed,
            )
            return {"ok": removed}
        if method == "plugins/catalog":
            # Live read for the composer and header. Management is a separate native-host command.
            if params:
                raise RequestError(-32602, "Invalid plugin catalog query")
            try:
                return await live_plugin_catalog()
            except (OSError, ValueError, RuntimeError, asyncio.TimeoutError) as exc:
                raise RequestError(-32000, "Plugin catalog unavailable") from exc
        if method == "list_skills":
            if "standardPluginLifecycle" in params:
                version = params["standardPluginLifecycle"]
                names = params.get("names")
                if (type(version) is not int or version != 1 or not isinstance(names, list) or len(names) > 256
                        or not all(isinstance(n, str) and 0 < len(n) <= 256 for n in names)):
                    raise RequestError(-32602, "Invalid standard plugin catalog query")
                if not standard_plugins_enabled() or self._skill_loader is None or not self._config.tools.enable_mcp:
                    return {"skills": []}  # No lifecycle capability on this target.
                try:
                    if not self._skills_loaded:
                        await asyncio.wait_for(self._ensure_skills_loaded(), self._skill_loader.validation_timeout_seconds)
                    claims = await self._skill_loader.standard_plugin_claims(names)
                except asyncio.TimeoutError as exc:
                    raise RequestError(-32000, "Skill catalog refresh timed out", {
                        "code": "SKILL_VALIDATION_TIMEOUT",
                    }) from exc
                return {"standardPluginLifecycle": 1, "skills": claims}
            skills = self._skills_meta()
            if skills is None:
                return {"skills": []}
            log.info("skills/list", count=len(skills))
            return response_metadata({"skills": skills})
        if method == "goal":
            session_id = params.get("sessionId", "")
            state = self._sessions.get(session_id)
            if not state:
                return {"error": "session_not_found"}
            result = await run_session_write(state.agent.session_log, self._apply_goal_action, state.agent, params)
            log.info(
                "session/goal",
                session_id=session_id,
                action=str(params.get("action") or "get"),
                status=(result.get("goal") or {}).get("status") if isinstance(result.get("goal"), dict) else None,
                error=result.get("error"),
            )
            return result
        if method == "memory_proposal_list":
            return await self._memory_proposal_list(params)
        if method == "memory_proposal_apply":
            return await self._memory_proposal_apply(params)
        if method == "llm/prompt":
            return await self._llm_prompt(params)
        if method == "workspace/list":
            try:
                registry = WorkspaceRegistry()
                return {
                    "workspaces": [_workspace_payload(profile) for profile in registry.list()],
                    "configPath": str(registry.path),
                }
            except WorkspaceRegistryError as exc:
                return {"error": str(exc)}
        if method == "workspace/get":
            workspace_path = params.get("path", "")
            if not isinstance(workspace_path, str) or not workspace_path.strip():
                return {"error": "path is required"}
            try:
                registry = WorkspaceRegistry()
                profile = registry.get(workspace_path)
                return {
                    "workspace": _workspace_payload(profile) if profile is not None else None,
                    "configPath": str(registry.path),
                }
            except WorkspaceRegistryError as exc:
                return {"error": str(exc)}
        if method == "workspace/set":
            workspace_path = params.get("path", "")
            task_type = params.get("taskType")
            if not isinstance(workspace_path, str) or not workspace_path.strip():
                return {"error": "path is required"}
            try:
                registry = WorkspaceRegistry()
                profile = registry.set(workspace_path, task_type)
                return {
                    "workspace": _workspace_payload(profile),
                    "configPath": str(registry.path),
                }
            except WorkspaceRegistryError as exc:
                return {"error": str(exc)}
        if method == "mcp/network_state":
            self._require_accepting_requests()
            online = params.get("online")
            if not isinstance(online, bool):
                raise RequestError(-32602, "online must be a boolean")
            from box_agent.tools.mcp_loader import update_mcp_network_state
            count = await update_mcp_network_state(
                online, self._notify_mcp_status_changed, initial=params.get("initial") is True,
            )
            return {"reconnected": count}
        if method == "mcp/status":
            from box_agent.tools.mcp_loader import (
                get_browser_isolation_status,
                get_mcp_config_path,
                get_mcp_config_paths,
                get_mcp_status,
                is_mcp_loading,
            )

            paths = get_mcp_config_paths()
            cloud = None
            version = params.get("standardPluginLifecycle")
            if (type(version) is int and version == 1 and standard_plugins_enabled()
                    and "user" in paths and "system" in paths):
                from box_agent.tools.standard_plugin_cloud import bounded_cloud_capabilities

                # A timed-out filesystem call still owns its worker. Share it, never cache a grant.
                if self._mcp_cloud_probe is None or self._mcp_cloud_probe[1].done():
                    self._mcp_cloud_probe = paths, asyncio.create_task(
                        asyncio.to_thread(bounded_cloud_capabilities, paths)
                    )
                target, probe = self._mcp_cloud_probe
                if target == paths:
                    try:
                        cloud = await asyncio.wait_for(asyncio.shield(probe), timeout=2)
                    except asyncio.TimeoutError:
                        pass  # A stalled optional probe must not suppress the registry.
            servers = get_mcp_status()
            loading = is_mcp_loading()
            browser = get_browser_isolation_status()
            log.info("mcp/status", count=len(servers), loading=loading)
            response = {
                "servers": servers,
                "loading": loading,
                "configPath": get_mcp_config_path(),
                "configPaths": get_mcp_config_paths(),
            }
            if cloud is not None and paths == response["configPaths"]:
                response["standardPluginCloud"] = cloud
            if browser is not None:
                response["browser"] = browser
            return response
        if method == "mcp/credential/set":
            credential_ref = params.get("credentialRef", "")
            headers = params.get("headers", {})
            if not isinstance(credential_ref, str) or not isinstance(headers, dict):
                return {"success": False, "error": "credentialRef and headers are required"}
            from box_agent.tools.mcp_loader import set_mcp_runtime_credential
            try:
                target = params.get("target")
                affected = (
                    set_mcp_runtime_credential(credential_ref, headers, target=target)
                    if target is not None else set_mcp_runtime_credential(credential_ref, headers)
                )
            except ValueError as error:
                return {"success": False, "error": str(error)}
            log.info("mcp/credential/set", affected_servers=len(affected))
            response = {"success": True, "affectedServers": affected}
            if target is not None:
                response["target"] = {"owner": "user", "name": target["name"]}
            return response
        if method == "mcp/credential/clear":
            credential_ref = params.get("credentialRef", "")
            if not isinstance(credential_ref, str) or not credential_ref.strip():
                return {"success": False, "error": "credentialRef is required"}
            from box_agent.tools.mcp_loader import clear_mcp_runtime_credential
            try:
                target = params.get("target")
                affected = (clear_mcp_runtime_credential(credential_ref, target=target)
                            if target is not None else clear_mcp_runtime_credential(credential_ref))
            except ValueError as error:
                return {"success": False, "error": str(error)}
            log.info("mcp/credential/clear", affected_servers=len(affected))
            return {"success": True, "affectedServers": affected}
        if method in {"mcp/reconcile", "mcp/source/replace"}:
            source = params.get("source")
            if source is not None and not isinstance(source, str):
                return {"success": False, "error": "source must be a string"}
            from box_agent.tools.mcp_loader import (
                bind_mcp_recovery_notifications,
                get_all_mcp_tools,
                get_mcp_tools_for_server,
                reconcile_mcp_sources,
                replace_mcp_source,
            )
            if method == "mcp/source/replace":
                config = params.get("config")
                if not isinstance(source, str) or not isinstance(config, dict):
                    return {"success": False, "error": "source and config are required"}
                connector_ids = params.get("connectorIds")
                if connector_ids is not None:
                    update = replace_mcp_source(source, config, connector_ids)
                else:
                    update = replace_mcp_source(source, config)
            elif source == "standard-plugin" and "serverNames" in params:
                names = params["serverNames"]
                if (not isinstance(names, list) or not 1 <= len(names) <= 64
                        or not all(isinstance(name, str) and name.strip() and len(name) <= 128 for name in names)):
                    return {"success": False, "error": "Invalid standard plugin serverNames"}
                update = reconcile_mcp_sources(source, server_names=frozenset(names))
            else:
                update = reconcile_mcp_sources(source)
            with bind_mcp_recovery_notifications(self._notify_mcp_status_changed):
                result = await update
            if not self._config.tools.mcp.deferred_loading_enabled:
                self._sync_mcp_registries(get_all_mcp_tools())
            injected = 0
            for item in result.get("results", []):
                name = item.get("name", "")
                if not name:
                    continue
                tools = get_mcp_tools_for_server(name)
                action = item.get("action")
                if action in {"removed", "disabled"}:
                    state = "disconnected"
                elif item.get("success"):
                    state = "connected"
                else:
                    state = "failed"
                injected += self._inject_mcp_runtime_update(
                    name=name,
                    state=state,
                    tool_count=len(tools),
                    always_load_count=sum(
                        bool(getattr(tool, "mcp_always_load", False)) for tool in tools
                    ),
                )
            log.info(
                method,
                source=source,
                success=result.get("success"),
                changed=len(result.get("results", [])),
                context_injected_sessions=injected,
            )
            return result
        if method == "mcp/reconnect":
            name = params.get("name", "")
            if not name:
                return {"success": False, "error": "name is required"}
            from box_agent.tools.mcp_loader import (
                get_all_mcp_tools,
                get_mcp_tools_for_server,
                reconnect_mcp_server,
            )
            result = await reconnect_mcp_server(name)
            if result.get("busy"):
                return result
            if not self._config.tools.mcp.deferred_loading_enabled:
                all_mcp_tools = get_all_mcp_tools()
                self._sync_mcp_registries(all_mcp_tools)
            if result.get("success"):
                new_tools = get_mcp_tools_for_server(name)
                injected = self._inject_mcp_runtime_update(
                    name=name,
                    state="connected",
                    tool_count=len(new_tools),
                    always_load_count=sum(
                        bool(getattr(tool, "mcp_always_load", False))
                        for tool in new_tools
                    ),
                )
            else:
                injected = self._inject_mcp_runtime_update(
                    name=name,
                    state="failed",
                )
            log.info(
                "mcp/reconnect",
                server=name,
                success=result.get("success"),
                error=result.get("error"),
                context_injected_sessions=injected,
            )
            return result
        if method == "mcp/disconnect":
            name = params.get("name", "")
            if not name:
                return {"success": False, "error": "name is required"}
            from box_agent.tools.mcp_loader import (
                disconnect_mcp_server,
                get_all_mcp_tools,
            )
            result = await disconnect_mcp_server(name)
            if result.get("busy"):
                return result
            removed = set(result.get("removedTools", []))
            if not self._config.tools.mcp.deferred_loading_enabled:
                all_mcp_tools = get_all_mcp_tools()
                self._sync_mcp_registries(all_mcp_tools)
            injected = self._inject_mcp_runtime_update(
                name=name,
                state="disconnected",
                tool_count=len(removed),
            )
            log.info(
                "mcp/disconnect",
                server=name,
                removed=len(removed),
                context_injected_sessions=injected,
            )
            return result
        return {"error": f"unknown_method: {method}"}

    def _inject_mcp_runtime_update(
        self,
        *,
        name: str,
        state: str,
        tool_count: int = 0,
        always_load_count: int = 0,
    ) -> int:
        """Notify active turns that have started MCP discovery, configuration or use."""
        injected = 0
        update_id = uuid4().hex
        for session_id, session in self._sessions.items():
            if (
                session.utility_session
                or not session.turn_active
                or not session.mcp_runtime_updates_requested
            ):
                continue
            stable = getattr(session.agent, "stable_prefix", False)
            guidance = discovery_guidance(getattr(session.agent, "tool_interface_version", 2)) if stable else ""
            if state == "ready" and stable:
                content = (
                    f"[MCP runtime update] Initial MCP catalog discovery is complete "
                    f"with {tool_count} registered tools. Retry tool_search if an earlier "
                    f"search reported loading. {guidance}"
                    "alwaysLoad tool descriptions will be delivered in runtime messages."
                )
            elif state == "ready":
                visibility = (
                    f" {always_load_count} alwaysLoad tool(s) are already visible;"
                    if always_load_count
                    else ""
                )
                content = (
                    f"[MCP runtime update] Initial MCP catalog discovery is complete "
                    f"with {tool_count} registered tools. Retry tool_search now if an "
                    f"earlier search reported that the catalog was still loading.{visibility} "
                    "ordinary deferred schemas remain hidden until selected by tool_search."
                )
            elif state == "connected":
                if stable:
                    detail = (
                        f"{tool_count} tools are registered in the catalog. Use tool_search "
                        f"to discover a tool. {guidance}"
                        "alwaysLoad tool descriptions will be delivered in runtime messages."
                    )
                elif session.agent.mcp_tool_exposure is not None:
                    visibility = (
                        f"{always_load_count} alwaysLoad tool(s) are already visible. "
                        if always_load_count
                        else ""
                    )
                    detail = (
                        f"{tool_count} tools are registered in the deferred catalog. "
                        f"{visibility}Ordinary deferred schemas were not bulk-injected. "
                        "Use tool_search now to "
                        "discover and activate only the capability needed; an activated "
                        "tool becomes callable by its real name on the next step."
                    )
                else:
                    detail = (
                        f"{tool_count} tools are registered and available to the next "
                        "model step."
                    )
                content = (
                    f"[MCP runtime update] Server '{name}' is connected and its tools "
                    f"are registered. {detail} This runtime update, not the preceding "
                    "mcp_config file write, is connection confirmation."
                )
            elif state == "failed":
                content = (
                    f"[MCP runtime update] Server '{name}' did not connect, so its tools "
                    "are not newly available. Do not describe the mcp_config write as a "
                    "successful connection."
                )
            else:
                content = (
                    f"[MCP runtime update] Server '{name}' is disconnected and "
                    f"{tool_count} registered tools were removed. Do not call them."
                )
            session.inject_queue.put_nowait(
                {
                    "id": f"mcp-runtime-{update_id}-{session_id}",
                    "content": content,
                    "user_visible": False,
                    "source": "runtime",
                }
            )
            injected += 1
        return injected

    async def _llm_prompt(self, params: dict[str, Any]) -> dict[str, Any]:
        with (_request_org_scope(params.get("_meta")),
              private_payload_scope(self._config.agent.memory_backend_type == "desktop")):
            return await self._run_llm_prompt(params)

    async def _run_llm_prompt(self, params: dict[str, Any]) -> dict[str, Any]:
        """Run a single tool-free completion (titles/summaries/rewrites).

        Bypasses ``newSession``: no MCP wait, no skills metadata, no tools, no
        memory recall/extraction, no conversation history. Errors are returned
        as structured ``{"error": {code, message}}`` so callers can fall back
        without parsing free-form text.
        """
        from box_agent.llm.lightweight import (
            LightweightContentFiltered,
            LightweightInvalidArgs,
            LightweightPromptError,
            LightweightTimeout,
            run_lightweight_prompt,
        )

        prompt = params.get("prompt", "")
        system_prompt = params.get("systemPrompt") or None
        timeout_ms = params.get("timeoutMs")
        raw_meta = params.get("_meta")
        meta = raw_meta if isinstance(raw_meta, dict) else {}
        client_info = (
            ClientInfo.from_meta(meta.get("host_client_info"))
            if isinstance(meta, dict)
            else None
        ) or getattr(self, "_client_info", None)
        purpose = meta.get("purpose") or params.get("purpose") or ""
        normalized_purpose = str(purpose).strip().lower()
        if "title" in normalized_purpose:
            call_kind = "title_generate"
        elif "context_summary" in normalized_purpose:
            call_kind = "context_summary"
        else:
            call_kind = "utility"
        raw_session_id = params.get("sessionId")
        session_id = raw_session_id.strip() if isinstance(raw_session_id, str) else ""
        turn_id = _meta_string(meta, "turn_id")
        title = (
            _meta_string(meta, "title", "session_title")
            or str(purpose).strip()
            or str(params.get("workspaceLabel") or "").strip()
            or _DEFAULT_AGENT_TITLE
        )
        workspace_label = params.get("workspaceLabel") or ""

        if not isinstance(prompt, str) or not prompt.strip():
            return {"error": {"code": "invalid_args", "message": "prompt must be a non-empty string"}}
        if system_prompt is not None and not isinstance(system_prompt, str):
            return {"error": {"code": "invalid_args", "message": "systemPrompt must be a string"}}

        if not session_id:
            session_id = f"local-agent-utility-{uuid4()}"
        if not turn_id:
            turn_id = new_turn_id()

        timeout: float = 30.0
        if timeout_ms is not None:
            try:
                timeout = max(0.001, float(timeout_ms) / 1000.0)
            except (TypeError, ValueError):
                return {"error": {"code": "invalid_args", "message": "timeoutMs must be a number"}}

        max_output_tokens_cap = lightweight_output_budget(str(purpose), prompt)
        if "title" in normalized_purpose:
            routing_tags = ("summary", "rewrite", "fast")
            routing_ability = 1
            max_output_tokens_cap = _TITLE_MAX_OUTPUT_TOKENS
        elif "summary" in normalized_purpose:
            routing_tags = ("summary", "fast")
            routing_ability = 1
        elif "expert" in normalized_purpose:
            routing_tags = ("analysis", "reasoning")
            routing_ability = 3
        else:
            routing_tags = None
            routing_ability = None

        utility_llm = self._utility_llm_for_meta(meta, session_id)
        utility_llm, routing_diagnostic = resolve_model_client(
            utility_llm,
            task=" ".join(
                part
                for part in (
                    str(purpose).strip(),
                    str(workspace_label).strip(),
                    prompt[:2_000],
                )
                if part
            ),
            strategy="utility",
            task_tags=routing_tags,
            required_ability_level=routing_ability,
            max_output_tokens_cap=max_output_tokens_cap,
        )
        bound_state = self._sessions.get(session_id) if session_id else None
        utility_llm.set_request_context(
            session_id=bound_state.upstream_session_id if bound_state else session_id,
            turn_id=turn_id,
            title=title,
            call_kind=call_kind,
            client_info=client_info,
        )
        provider = getattr(utility_llm, "provider", None)
        model = getattr(utility_llm, "model", "")
        log.info(
            "llm/prompt_model_routing",
            purpose=purpose,
            workspace=workspace_label,
            model=model,
            routing=routing_diagnostic,
        )
        try:
            with scoped_client_info(client_info):
                result = await run_lightweight_prompt(
                    utility_llm,
                    prompt,
                    system_prompt=system_prompt,
                    session_id=session_id,
                    turn_id=turn_id,
                    title=title,
                    call_kind=call_kind,
                    timeout=timeout,
                )
        except LightweightInvalidArgs as exc:
            return {"error": {"code": exc.code, "message": str(exc)}}
        except LightweightContentFiltered as exc:
            # Model refusal, not a failure: log at info and hand the host a
            # stable `content_filter` code so it can fall back to a neutral
            # default (e.g. a generic title) instead of showing this message.
            log.info(
                "llm/prompt_content_filter",
                purpose=purpose,
                workspace=workspace_label,
                provider=str(provider),
                model=model,
            )
            return {"error": {"code": exc.code, "message": str(exc)}}
        except LightweightTimeout as exc:
            log.warn(
                "llm/prompt_timeout",
                purpose=purpose,
                workspace=workspace_label,
                timeout_ms=int(timeout * 1000),
                input_chars=len(prompt),
                provider=str(provider),
                model=model,
            )
            return {"error": {"code": exc.code, "message": str(exc)}}
        except LightweightPromptError as exc:
            log.warn(
                "llm/prompt_error",
                purpose=purpose,
                workspace=workspace_label,
                code=exc.code,
                message=str(exc),
                provider=str(provider),
                model=model,
            )
            return {"error": {"code": exc.code, "message": str(exc)}}

        log.info(
            "llm/prompt_ok",
            purpose=purpose,
            workspace=workspace_label,
            duration_ms=result.duration_ms,
            input_chars=len(prompt),
            output_chars=len(result.text),
            input_tokens=result.input_tokens,
            output_tokens=result.output_tokens,
            finish_reason=result.finish_reason,
            provider=str(provider),
            model=model,
        )
        return {
            "text": result.text,
            "finishReason": result.finish_reason,
            "usage": {
                "inputTokens": result.input_tokens,
                "outputTokens": result.output_tokens,
            },
            "durationMs": result.duration_ms,
        }

    async def _memory_proposal_list(self, params: dict[str, Any]) -> dict[str, Any]:
        """Return v2 experience entries eligible for promotion to core.

        Request: ``{sessionId, includeCooldown?: bool, includePlan?: bool}``.
        When ``includeCooldown`` is true, cooldown filtering is bypassed
        (mirrors the CLI ``/memory review`` behaviour). When ``includePlan``
        is true and there is at least one eligible candidate, the response
        also carries a ``plan`` field shaped like the reverse-RPC push
        payload — letting the host's memory review UI render the plan card
        synchronously without waiting for an auto-push. The plan call is
        best-effort: any planner failure (LLM error, bad JSON, oversized
        shrink) is logged and yields a plan-less response.
        """
        session_id = params.get("sessionId", "")
        if session_id and session_id not in self._sessions:
            return {"error": "session_not_found"}
        config = (
            self._config_for_session(self._sessions[session_id])
            if session_id else self._config
        )
        memory = (self._sessions[session_id].memory_manager or self._memory) if session_id else self._memory
        if not uses_local_memory(memory):
            return {"candidates": []}
        cooldown_days = (
            0
            if bool(params.get("includeCooldown"))
            else config.agent.memory_promotion_cooldown_days
        )
        entries = await asyncio.to_thread(
            memory.list_promotion_candidates,
            hit_threshold=config.agent.memory_promotion_hit_threshold,
            cooldown_days=cooldown_days,
        )
        candidates = [
            {
                "id": e.id,
                "content": e.content,
                "hits": e.hits,
                "confidence": e.confidence,
                "created": e.created,
                "lastUsed": e.last_used,
                "lastProposed": e.last_proposed,
            }
            for e in entries
        ]

        plan_payload: dict[str, Any] | None = None
        include_plan = bool(params.get("includePlan"))
        if include_plan and entries:
            wanted = {e.id for e in entries}
            try:
                context_entries = await asyncio.to_thread(
                    memory.read_all_context_entries,
                )
                full_entries = [
                    e for e in context_entries if e.id in wanted
                ]
            except Exception as exc:
                log.warn(
                    "memory/proposal_list_plan_skipped",
                    session_id=session_id,
                    reason=f"read_context_entries failed: {exc}",
                )
                full_entries = []
            if full_entries:
                planning_llm = None
                if session_id:
                    state = self._sessions.get(session_id)
                    if state is not None:
                        planning_llm = state.session_llm
                if planning_llm is None:
                    planning_id = f"local-agent-memory-review-{uuid4()}"
                    planning_llm = self._utility_llm_for_meta(params.get("_meta") or {})
                    planning_llm.set_request_context(
                        session_id=planning_id,
                        turn_id=planning_id,
                        title="本地 Agent 记忆整理",
                    )
                try:
                    plan = await memory.plan_promotion(full_entries, planning_llm)
                except Exception as exc:
                    log.warn(
                        "memory/proposal_list_plan_skipped",
                        session_id=session_id,
                        reason=f"plan_promotion raised: {exc}",
                    )
                    plan = None
                if plan is not None:
                    plan_payload = {
                        "currentCore": plan.current_core,
                        "newCore": plan.new_core,
                        "consumedEntryIds": list(plan.consumed_entry_ids),
                        "rationale": plan.rationale,
                    }
                else:
                    log.info(
                        "memory/proposal_list_plan_skipped",
                        session_id=session_id,
                        reason="plan_promotion returned None",
                    )

        log.info(
            "memory/proposal_list",
            session_id=session_id,
            count=len(candidates),
            include_cooldown=bool(params.get("includeCooldown")),
            include_plan=include_plan,
            has_plan=plan_payload is not None,
        )
        response: dict[str, Any] = {"candidates": candidates}
        if plan_payload is not None:
            response["plan"] = plan_payload
        return response

    async def _memory_proposal_apply(self, params: dict[str, Any]) -> dict[str, Any]:
        """Apply user decisions to promotion candidates.

        Two schemas are accepted:

        **Legacy (per-candidate)** —
        ``{sessionId, decisions: {id: "pin"|"skip"|"reject"}}``.
        Returns ``{pinned, rejected, skipped, core}``.

        **Plan-mode (delayed decision)** —
        ``{sessionId, plan: {currentCore, newCore, consumedEntryIds,
        rationale}, decision: "apply"|"reject"|"skip"}``.
        Returns ``{applied|rejected|skipped: int, consumed?: int, core}``.
        ``sessionId`` may be an empty string for orphan applies (after
        the originating session has closed) — the server-level memory
        manager is shared across sessions.
        """
        session_id = params.get("sessionId", "")
        if session_id and session_id not in self._sessions:
            return {"error": "session_not_found"}
        memory = (self._sessions[session_id].memory_manager or self._memory) if session_id else self._memory
        if not uses_local_memory(memory):
            return {"error": "memory_unavailable"}

        # ── Plan-mode branch ──────────────────────────────
        raw_plan = params.get("plan")
        if isinstance(raw_plan, dict):
            from ..events import MemoryPromotionPlan

            decision = str(params.get("decision", "")).lower()
            if decision not in ("apply", "reject", "skip"):
                return {"error": "invalid_decision"}

            raw_ids = raw_plan.get("consumedEntryIds") or []
            if not isinstance(raw_ids, list):
                return {"error": "invalid_plan"}
            new_core = str(raw_plan.get("newCore", ""))
            current_core = str(raw_plan.get("currentCore", ""))
            rationale = str(raw_plan.get("rationale", ""))
            consumed = tuple(str(x) for x in raw_ids)

            if decision in ("apply", "reject") and not consumed:
                return {"error": "invalid_plan"}
            if decision == "apply" and not new_core.strip():
                return {"error": "invalid_plan"}

            plan = MemoryPromotionPlan(
                current_core=current_core,
                new_core=new_core,
                consumed_entry_ids=consumed,
                rationale=rationale,
            )

            if decision == "apply":
                def _apply_plan() -> tuple[dict[str, int], str]:
                    with memory.context_transaction():
                        counts = memory.apply_promotion_plan(plan)
                        return counts, memory.read_core()

                counts, core = await asyncio.to_thread(_apply_plan)
                log.info(
                    "memory/plan_apply",
                    session_id=session_id,
                    consumed=counts.get("consumed", 0),
                )
                return {
                    "applied": counts.get("applied", 1),
                    "consumed": counts.get("consumed", 0),
                    "core": core,
                }
            if decision == "reject":
                def _reject_plan() -> tuple[dict[str, int], str]:
                    with memory.context_transaction():
                        counts = memory.reject_promotion_plan(plan)
                        return counts, memory.read_core()

                counts, core = await asyncio.to_thread(_reject_plan)
                log.info(
                    "memory/plan_reject",
                    session_id=session_id,
                    rejected=counts.get("rejected", 0),
                )
                return {
                    "rejected": counts.get("rejected", 0),
                    "core": core,
                }
            # skip: host is just dropping its cache; nothing to do here.
            log.info("memory/plan_skip", session_id=session_id)
            core = await asyncio.to_thread(memory.read_core)
            return {"skipped": 1, "core": core}

        # ── Legacy per-candidate branch ───────────────────
        raw = params.get("decisions") or {}
        if not isinstance(raw, dict):
            return {"error": "invalid_decisions"}
        decisions: dict[str, str] = {
            str(entry_id): value
            for entry_id, value in raw.items()
            if isinstance(value, str) and value in ("pin", "skip", "reject")
        }
        def _consume_proposal() -> tuple[dict[str, int], str]:
            with memory.context_transaction():
                counts = memory.consume_core_proposal(decisions)
                return counts, memory.read_core()

        counts, core = await asyncio.to_thread(_consume_proposal)
        log.info(
            "memory/proposal_apply",
            session_id=session_id,
            **counts,
        )
        return {
            "pinned": counts["pinned"],
            "rejected": counts["rejected"],
            "skipped": counts["skipped"],
            "core": core,
        }

    async def _run_turn(
        self,
        state: SessionState,
        session_id: str,
        *,
        task_context: TaskContext | None = None,
        turn_id: str = "",
        billing_session_id: str = "",
        force_plan_start: bool = False,
        require_plan_approval: bool = False,
        plan_approval: dict[str, Any] | None = None,
        plan_start_text: str | None = None,
        explicitly_selected_skill_names: tuple[str, ...] = (),
        ui_language: str = "zh",
        clear_prompt_grants: bool = True,
        message_display: MessageDisplay | None = None,
        pending_llm: SessionBoundLLM | None = None,
        pending_summary_llm: SessionBoundLLM | None = None,
        initial_context_transition: InitialContextTransition | None = None,
        max_tool_calls: int | None = None,
        completion_checks_enabled: bool = True,
    ) -> str:
        """Consume the shared execution core and translate events to ACP updates."""
        message_display = message_display or MessageDisplay()
        message_display.begin_run()
        self._config_for_session(state)
        if task_context is None:
            fallback_turn_id = turn_id or state.run_handle.current_turn_id or session_id
            task_context = TaskContext(
                session_id=state.upstream_session_id or session_id,
                task_id=state.current_task_id or fallback_turn_id,
                turn_id=fallback_turn_id,
            )
        turn_id = task_context.turn_id
        agent = state.agent
        run_handle = state.run_handle
        state.last_error = None
        state.last_error_code = None
        state.last_error_category = None
        state.last_error_details = None
        state.completion_unverified = None

        # Clear prompt-level grants at the start of each prompt
        if clear_prompt_grants and state.grant_store:
            state.grant_store.clear_prompt_grants()

        # Build permission negotiator if engine is available
        negotiator = None
        if state.grant_store:
            negotiator = _PermissionNegotiator(
                conn=self._conn,
                session_id=session_id,
                grant_store=state.grant_store,
            )

        if state.expert_context:
            team_progress = state.expert_context.team_progress_payload()
            if team_progress:
                progress_id = f"expert-team-progress-{uuid4().hex[:8]}"
                log.debug("expert_team/progress", session_id=session_id, progress=team_progress)
                try:
                    await self._send(
                        session_id, turn_id,
                        update_tool_call(progress_id, raw_output=expert_progress(team_progress)),
                    )
                except Exception as exc:
                    log.exception("expert_team/progress_send_error", exc, session_id=session_id)

        skill_name_by_tool_call_id: dict[str, str] = {}
        used_skill_names: list[str] = []
        skill_invocations: list[dict[str, Any]] = []
        recorded_skill_invocation_ids: set[str] = set()
        used_tool_counts: dict[str, int] = {}
        used_mcp_tool_counts: dict[tuple[str, str], int] = {}
        observer = RunObserver(
            trace_writer=state.trace_writer,
            turn_id=turn_id,
        )
        artifact_observer = ArtifactObserver(
            workspace_dir=state.agent.workspace_dir,
            task_context=task_context,
            register_revision=register_artifact_revision,
        )
        usage_tool_call_id = f"turn-usage-{uuid4().hex[:8]}"

        def _get_skill_name_from_args(args: Any) -> str | None:
            if not isinstance(args, dict):
                return None
            value = args.get("skill_name") or args.get("skillName") or args.get("name")
            if not isinstance(value, str):
                return None
            value = value.strip()
            return value or None

        def _record_skill_invocation(
            skill_name: str,
            activation_source: str,
            *,
            usage_role: str = "primary",
            dependency_of: str | None = None,
            metadata: dict[str, Any] | None = None,
        ) -> dict[str, Any] | None:
            invocation_key = "\x1f".join(
                (
                    billing_session_id or state.upstream_session_id or session_id,
                    turn_id,
                    skill_name,
                )
            )
            invocation_id = f"skill_{sha256(invocation_key.encode('utf-8')).hexdigest()[:32]}"
            if invocation_id in recorded_skill_invocation_ids:
                return None

            invocation: dict[str, Any] = {
                "invocationId": invocation_id,
                "skillName": skill_name,
                "activationSource": activation_source,
                "status": "succeeded",
                "usageRole": usage_role,
            }
            if usage_role == "dependency" and dependency_of:
                invocation["dependencyOf"] = dependency_of

            if metadata:
                for field, key in (("skillSource", "source"),
                                   ("skillVersion", "skill_version"),
                                   ("instructionDigest", "instruction_digest")):
                    value = metadata.get(key)
                    if isinstance(value, str) and value:
                        invocation[field] = value
            elif state.skill_loader is not None:
                skill = state.skill_loader.get_skill(
                    skill_name,
                    include_disabled=False,
                )
                # A broken SKILL.md returns a diagnostic from get_skill but does
                # not activate usable instructions, so it is not a billable fact.
                if skill is not None and skill.broken:
                    return None
                if skill is not None:
                    invocation["skillSource"] = skill.source
                    raw_version = (
                        skill.metadata.get("version")
                        if isinstance(skill.metadata, dict)
                        else None
                    )
                    if isinstance(raw_version, (str, int, float)) and not isinstance(
                        raw_version, bool
                    ):
                        skill_version = str(raw_version).strip()
                        if skill_version:
                            invocation["skillVersion"] = skill_version
                    if skill.skill_path is not None:
                        try:
                            invocation["instructionDigest"] = sha256(
                                skill.skill_path.read_bytes()
                            ).hexdigest()
                        except OSError:
                            # Identity enrichment is best-effort. The successful
                            # runtime activation remains the source of truth.
                            pass

            expert_context = state.expert_context
            if expert_context is not None:
                if expert_context.expert is not None:
                    invocation["contextExpertId"] = expert_context.expert.id
                if expert_context.team is not None:
                    invocation["contextTeamId"] = expert_context.team.id

            recorded_skill_invocation_ids.add(invocation_id)
            skill_invocations.append(invocation)
            return invocation

        def _skill_usage_attribution(skill_name: str, metadata: dict[str, Any]) -> tuple[str, str | None]:
            if skill_name in explicitly_selected_skill_names:
                return "primary", None
            if metadata.get("usage_role") == "dependency" and metadata.get("dependency_of"):
                return "dependency", metadata["dependency_of"]
            runtime = agent.skill_runtime
            deliveries = runtime.turn_deliveries if runtime is not None else {}
            parents = {
                dependency: parent
                for parent, delivery in deliveries.items()
                for dependency in delivery.get("required_skills", ())
                if dependency not in explicitly_selected_skill_names
            }
            parent = parents.get(skill_name)
            if parent is None:
                return "primary", None
            visited = {skill_name}
            while parent in parents and parent not in visited:
                visited.add(parent)
                parent = parents[parent]
            return "dependency", parent

        def _record_skill_usage(skill_name: str | None, raw_output: Any = None) -> dict[str, Any] | None:
            if not skill_name:
                return None
            metadata = raw_output.get("skill_reference", {}) if isinstance(raw_output, dict) else {}
            runtime = agent.skill_runtime
            if not metadata and runtime is not None:
                metadata = runtime.turn_deliveries.get(skill_name, {})
            # Real Skill reads must carry a successful reference, not merely
            # ToolResult.success on a diagnostic. Legacy custom Skill tools
            # without a loader retain their existing event contract.
            if not metadata and getattr(agent.tools.get("get_skill"), "skill_loader", None) is not None:
                return None
            if skill_name not in used_skill_names:
                used_skill_names.append(skill_name)
            role, dependency = _skill_usage_attribution(skill_name, metadata)
            _record_skill_invocation(skill_name, "get_skill", usage_role=role,
                                     dependency_of=dependency, metadata=metadata)
            return {
                "type": "skills_usage",
                "skills": list(used_skill_names),
                "current": skill_name,
            }

        def _record_token_usage(usage: Any) -> bool:
            return observer.record_usage(usage)

        def _mcp_tool_info(tool_name: str) -> tuple[str, str] | None:
            tool = agent.tools.get(tool_name)
            server_name = ""
            mcp_tool_name = tool_name
            if tool is not None:
                raw_server = getattr(tool, "server_name", None) or getattr(tool, "_server_name", None)
                raw_tool_name = getattr(tool, "tool_name", None) or getattr(tool, "_mcp_tool_name", None)
                if isinstance(raw_server, str):
                    server_name = raw_server.strip()
                if isinstance(raw_tool_name, str) and raw_tool_name.strip():
                    mcp_tool_name = raw_tool_name.strip()

            if not server_name and tool_name.startswith("mcp__"):
                parts = tool_name.split("__", 2)
                if len(parts) == 3 and parts[1] and parts[2]:
                    server_name = parts[1]
                    mcp_tool_name = parts[2]

            if not server_name:
                return None
            return server_name, mcp_tool_name

        def _record_tool_usage(
            tool_name: str, *, user_visible: bool, server_name: str | None = None,
        ) -> dict[str, Any] | None:
            mcp_info = _mcp_tool_info(tool_name)
            if tool_name in {"tool_search", "mcp_config"} or server_name or mcp_info is not None:
                state.mcp_runtime_updates_requested = True
            if not user_visible or not tool_name or tool_name == "get_skill":
                return None
            if mcp_info is not None:
                used_mcp_tool_counts[mcp_info] = used_mcp_tool_counts.get(mcp_info, 0) + 1
                server_name, mcp_tool_name = mcp_info
                return {
                    "type": "mcp",
                    "name": f"{server_name}.{mcp_tool_name}",
                    "server": server_name,
                    "tool": mcp_tool_name,
                }

            used_tool_counts[tool_name] = used_tool_counts.get(tool_name, 0) + 1
            return {
                "type": "tool",
                "name": tool_name,
            }

        def _turn_usage_payload(current: dict[str, Any] | None = None) -> dict[str, Any]:
            meter = get_token_meter()
            token_usage = (
                {
                    "promptTokens": meter.prompt_tokens,
                    "completionTokens": meter.completion_tokens,
                    "totalTokens": meter.total_tokens,
                    "calls": meter.calls,
                }
                if meter is not None and meter.total_tokens > 0
                else observer.usage.as_payload()
            )
            if meter is not None and meter.total_tokens > 0 and meter.cache_usage_reported_calls:
                token_usage["cachedTokens"] = meter.cached_tokens
            payload: dict[str, Any] = {
                "type": "turn_usage",
                "version": 3,
                "sessionId": billing_session_id or state.upstream_session_id or session_id,
                "acpSessionId": session_id,
                "taskId": task_context.task_id,
                "turnId": turn_id,
                "skills": list(used_skill_names),
                "skillInvocations": list(skill_invocations),
                "tools": [
                    {"name": name, "count": count}
                    for name, count in used_tool_counts.items()
                ],
                "mcp": [
                    {
                        "server": server_name,
                        "tool": tool_name,
                        "name": f"{server_name}.{tool_name}",
                        "count": count,
                    }
                    for (server_name, tool_name), count in used_mcp_tool_counts.items()
                ],
                "tokenUsage": token_usage,
            }
            if current:
                payload["current"] = current
            return payload

        progress_suspended_until: float | None = None

        async def _send_progress(update: Any) -> None:
            # Bound the work of a slow progress consumer. A timeout suspends
            # display-only progress for a cooldown, then the next update probes
            # the host again instead of staying silent for the whole run.
            nonlocal progress_suspended_until
            loop = asyncio.get_running_loop()
            if progress_suspended_until is not None:
                if loop.time() < progress_suspended_until:
                    return
                progress_suspended_until = None
                log.info("session/progress_resumed", session_id=session_id)
            if not await self._send(session_id, turn_id, update, best_effort=True):
                progress_suspended_until = loop.time() + self._SESSION_PROGRESS_RETRY_SECONDS

        async def _send_turn_usage(current: dict[str, Any] | None = None) -> None:
            payload = _turn_usage_payload(current)
            log.debug(
                "turn/usage",
                session_id=session_id,
                turn_id=turn_id,
                payload=payload,
            )
            await _send_progress(update_tool_call(usage_tool_call_id, raw_output=payload))

        async def _send_skill_usage(
            tool_call_id: str,
            payload: dict[str, Any],
        ) -> None:
            log.debug(
                "skills/usage",
                session_id=session_id,
                tool_call_id=tool_call_id,
                payload=payload,
            )
            await self._send(
                session_id, turn_id,
                update_tool_call(tool_call_id, raw_output=payload),
            )

        delivered_explicit_names: set[str] = set()

        async def _sync_explicit_skill_deliveries() -> None:
            runtime = agent.skill_runtime
            if runtime is None:
                return
            for name in explicitly_selected_skill_names:
                metadata = runtime.turn_deliveries.get(name)
                if name in delivered_explicit_names or not metadata or metadata.get("reason") != "explicit":
                    continue
                delivered_explicit_names.add(name)
                if name not in used_skill_names:
                    used_skill_names.append(name)
                role, dependency = _skill_usage_attribution(name, metadata)
                _record_skill_invocation(name, "preloaded", usage_role=role,
                                         dependency_of=dependency, metadata=metadata)
                state.preloaded_skill_names.append(name)
                state.preloaded_skill_hashes[name] = metadata["revision"]
                state.preloaded_skill_attributions[name] = SkillPreloadAttribution(
                    skill_name=name, usage_role=role, dependency_of=dependency,
                )
                await _send_skill_usage(f"explicit-skill-{uuid4().hex[:8]}", {
                    "type": "skills_usage", "skills": list(used_skill_names),
                    "current": name, "activationSource": "explicit",
                })
            self._sync_cache_fingerprint_context(state)

        async def _generate_follow_up_suggestions(
            latest_user_request: str,
            final_content: str,
            suggestion_turn_id: str,
        ) -> list[str]:
            if not latest_user_request or not final_content.strip():
                return []

            suggestion_llm, routing_diagnostic = resolve_model_client(
                state.session_llm or state.agent.llm,
                task="根据本轮回答生成简短的下一步建议",
                strategy="utility",
                task_tags=("general", "chat", "fast"),
                required_ability_level=1,
                max_output_tokens_cap=SMALL_TASK_MAX_OUTPUT_TOKENS,
            )
            try:
                result = await run_lightweight_prompt(
                    suggestion_llm,
                    build_follow_up_suggestions_generation_prompt(
                        latest_user_request,
                        final_content,
                    ),
                    system_prompt=build_follow_up_suggestions_generation_system_prompt(),
                    session_id=state.upstream_session_id,
                    turn_id=suggestion_turn_id,
                    title=state.upstream_title,
                    call_kind="utility",
                    timeout=8.0,
                )
            except LightweightPromptError as exc:
                log.info(
                    "follow_up_suggestions/skipped",
                    session_id=session_id,
                    reason=exc.code,
                )
                return []

            suggestions = parse_follow_up_suggestions_response(result.text)
            log.info(
                "follow_up_suggestions/generated",
                session_id=session_id,
                count=len(suggestions),
                duration_ms=result.duration_ms,
                model=str(getattr(suggestion_llm, "model", "") or ""),
                routing=routing_diagnostic,
            )
            return suggestions

        async def _generate_and_send_follow_up_suggestions(
            latest_user_request: str,
            final_content: str,
            expected_turn_id: str,
        ) -> None:
            try:
                suggestions = await _generate_follow_up_suggestions(
                    latest_user_request,
                    final_content,
                    expected_turn_id,
                )
                if (
                    run_handle.current_turn_id != expected_turn_id
                    or run_handle.cancelled
                    or not suggestions
                ):
                    return
                await self._send(
                    session_id, turn_id,
                    update_tool_call(
                        f"follow-up-suggestions-{uuid4().hex[:8]}",
                        raw_output={
                            "type": "follow_up_suggestions",
                            "turnId": expected_turn_id,
                            "suggestions": suggestions,
                        },
                    ),
                )
            except asyncio.CancelledError:
                log.info(
                    "follow_up_suggestions/cancelled",
                    session_id=session_id,
                    turn_id=expected_turn_id,
                )
            except Exception as exc:
                log.exception(
                    "follow_up_suggestions/error",
                    exc,
                    session_id=session_id,
                    turn_id=expected_turn_id,
                )

        def _schedule_follow_up_suggestions(final_content: str) -> None:
            latest_user_request = ""
            for message in reversed(agent.messages):
                if (message.role == "user" and message.source != "runtime"
                        and isinstance(message.content, str)
                        and not isinstance((message.input_facts or {}).get("policy", {}).get("local_reply"), str)):
                    latest_user_request = message.content
                    break
            task = asyncio.create_task(
                _generate_and_send_follow_up_suggestions(
                    latest_user_request,
                    final_content,
                    turn_id,
                ),
                name=f"follow-up-suggestions:{session_id}:{turn_id}",
            )
            state.follow_up_suggestions_task = task

            def _clear_finished_task(completed: asyncio.Task[None]) -> None:
                if state.follow_up_suggestions_task is completed:
                    state.follow_up_suggestions_task = None
                    self._trim_idle_sessions()

            task.add_done_callback(_clear_finished_task)

        llm: Any = _ActionHintNormalizingLLM(pending_llm or agent.llm)
        if state.follow_up_suggestions_enabled:
            llm = _FollowUpSuggestionsExtractingLLM(llm)

        run_options = run_handle.build_run_options(
            llm=llm,
            user_stop_requested=lambda: state._user_stop_requested,
            summary_llm=pending_summary_llm or state.summary_llm,
            initial_context_transition=initial_context_transition,
            logger=None,  # ACP uses its own logging via the connection
            permission_negotiator=negotiator,
            hooks=self._hooks,
            # Utility sessions deliberately omit memory during assembly. Do not
            # restore the process backend at run time (including promotion).
            memory_manager=None if state.utility_session else state.memory_manager or self._memory,
            memory_turn_id=turn_id,
            session_id=state.upstream_session_id,
            turn_id=turn_id,
            title=state.upstream_title,
            force_plan_start=force_plan_start,
            require_plan_approval=require_plan_approval,
            plan_approval=plan_approval,
            plan_start_text=plan_start_text,
            web_search_total_limit=web_search_total_limit_for_active_skills(
                (
                    run_handle.skill_selector.matched_skill_names
                    if run_handle.skill_selector is not None
                    else ()
                ),
                # Explicit user policy is independent of whether its reference
                # fits in the next request. Ordinary reads do not raise quotas.
                tuple(sorted(run_handle.explicitly_allowed_skill_names)),
                tool_limits=run_handle.config.tool_limits,
                execution_profile=state.execution_profile,
            ),
            artifact_detection_enabled=True,
            cache_fingerprint_sink=lambda fingerprint: self._log_cache_fingerprint(
                session_id,
                fingerprint,
            ),
            current_turn_text=plan_start_text,
            completion_checks_enabled=completion_checks_enabled,
        )
        if max_tool_calls is not None:
            # A summary-only request must reject model tool calls at execution,
            # including when the model ignores the handoff instruction.
            run_options = replace(run_options, max_tool_calls=max_tool_calls)
        # start() creates the producer task. Bind its trace before task creation;
        # wrapping only the event consumer cannot propagate ContextVars to it.
        trace_token = (
            set_session_trace_writer(observer.trace_writer, turn_id=turn_id)
            if observer.trace_writer is not None else None
        )
        from box_agent.tools.billing import confirmation
        from box_agent.acp.billing import BillingConfirmation
        from box_agent.llm.request_context import scoped_request_context
        control = state._prompt_control or RunControl()
        billing_turn_id = turn_id or state.current_turn_id
        billing_token = confirmation.set(BillingConfirmation(
            self._conn, session_id, billing_turn_id,
            lambda: not state.cancelled and state.current_turn_id == billing_turn_id,
            control=control,
        ))
        from box_agent.tools.mcp_apps import set_mcp_app_capture, reset_mcp_app_capture
        from box_agent.tools.mcp_loader import bind_mcp_recovery_notifications
        app_capture_token = set_mcp_app_capture(self._mcp_apps.capture(state), state.agent.session_log)
        try:
            with scoped_request_context(
                session_id=billing_session_id or state.upstream_session_id or session_id,
                turn_id=billing_turn_id,
                title=state.upstream_title,
            ), bind_mcp_recovery_notifications(self._notify_mcp_status_changed):
                protocol_handle = await AgentService().start(
                    RunRequest(
                        run_id=turn_id or state.current_turn_id or f"acp-run-{uuid4().hex}",
                        session_id=session_id,
                    ),
                    session=state,
                    options=run_options,
                    control=control,
                )
        finally:
            confirmation.reset(billing_token)
            reset_mcp_app_capture(app_capture_token)
            if trace_token is not None:
                reset_session_trace_writer(trace_token)
        run_handle = protocol_handle
        events = protocol_handle.events()
        if observer.trace_writer is not None:
            events = scoped_session_trace(
                events,
                writer=observer.trace_writer,
                turn_id=turn_id,
            )
        async with aclosing(events):
            async for envelope in events:
                event = envelope.payload
                # 为本次正文事件保留稳定身份，原始正文和发送顺序保持不变。
                display_meta = message_display.observe(event)
                try:
                    await _sync_explicit_skill_deliveries()
                    match event:
                        case ThinkingEvent() if event._streaming:
                            # Stream thinking deltas in real-time
                            if not event._header and event.content:
                                log.debug("thinking_stream", session_id=session_id, chars=len(event.content))
                                await self._send(session_id, turn_id, update_agent_thought(text_block(event.content)))

                        case ThinkingEvent(content=text):
                            log.debug("thinking", session_id=session_id, content=text)
                            await self._send(session_id, turn_id, update_agent_thought(text_block(text)))

                        case ContentEvent() if event._streaming:
                            # Stream content deltas in real-time
                            if not event._header and event.content:
                                # Credential labels and values can arrive in different deltas.
                                # llm/output and the session trace log the assembled text.
                                log.debug("content/stream", session_id=session_id, chars=len(event.content))
                                update = update_agent_message(text_block(event.content))
                                update.field_meta = {"messageDisplay": display_meta}
                                await self._send(session_id, turn_id, update)

                        case ContentEvent(content=text):
                            log.debug("content/final", session_id=session_id, chars=len(text), content=text)
                            log.debug("content", session_id=session_id, content=text)
                            update = update_agent_message(text_block(text))
                            update.field_meta = {"messageDisplay": display_meta}
                            await self._send(session_id, turn_id, update)

                        case SummarizationEvent():
                            # Emitted only after the compacted surface is committed.
                            # A bounded, display-only notification must not delay the run.
                            await _send_progress(update_tool_call(
                                f"context-compaction-{envelope.event_id}",
                                status="completed",
                                raw_output={
                                    "type": "context_compaction",
                                    "version": 1,
                                    "status": "completed",
                                },
                            ))

                        case ProgressEvent(step=s, content=text, activity=activity):
                            payload = {
                                "type": "agent_progress",
                                "step": s,
                                "content": text,
                            }
                            if activity:
                                payload["activity"] = activity
                            log.debug("progress", session_id=session_id, step=s, content=text)
                            await _send_progress(
                                update_tool_call(f"agent-progress-{s}", raw_output=payload),
                            )

                        case LLMOutputEvent(
                            step=s,
                            content=content,
                            thinking=thinking,
                            tool_calls=tool_calls,
                            finish_reason=finish_reason,
                            usage=usage,
                            provider_request_id=provider_request_id,
                        ):
                            payload = {
                                "type": "llm_output",
                                # 完整输出与流式片段共用身份，客户端补回正文时据此去重。
                                "messageDisplay": display_meta,
                                "step": s,
                                "content": content,
                                "thinking": thinking,
                                "toolCalls": tool_calls,
                                "finishReason": finish_reason,
                                "usage": llm_usage(usage),
                                "providerRequestId": provider_request_id,
                            }
                            log.debug(
                                "llm/output",
                                session_id=session_id,
                                step=s,
                                finish_reason=finish_reason,
                                payload=payload,
                            )
                            await self._send(
                                session_id, turn_id,
                                update_tool_call(f"llm-output-{s}", raw_output=payload),
                            )
                            if _record_token_usage(usage):
                                await _send_turn_usage()

                        case LLMActivityEvent(step=s, payload=activity):
                            payload = {
                                **activity_output(activity),
                                "type": "agent_activity_v1",
                                "step": s,
                            }
                            await self._send(
                                session_id, turn_id,
                                update_tool_call(
                                    f"agent-activity-{s}",
                                    raw_output=payload,
                                ),
                            )

                        case ToolCallStartEvent(
                            tool_call_id=tid,
                            tool_name=name,
                            arguments=args,
                            user_visible=user_visible,
                            tool_id=tool_id,
                            server_name=server_name,
                        ):
                            log.info(
                                "tool/start",
                                session_id=session_id,
                                tool_call_id=tid,
                                tool_name=name,
                                arguments=args,
                                user_visible=user_visible,
                                tool_id=tool_id,
                                server_name=server_name,
                            )
                            if name == "get_skill":
                                skill_name = _get_skill_name_from_args(args)
                                if skill_name:
                                    skill_name_by_tool_call_id[tid] = skill_name
                            tool_usage_current = _record_tool_usage(
                                name, user_visible=user_visible, server_name=server_name,
                            )
                            if tool_usage_current:
                                await _send_turn_usage(tool_usage_current)
                            if not user_visible:
                                continue
                            if name == "sub_agent" and isinstance(args, dict):
                                sub_title = " ".join(str(args.get("task") or "").split())[:50]
                                label = f"🔧 sub_agent: {sub_title}" if sub_title else "🔧 sub_agent()"
                            else:
                                args_preview = (
                                    ", ".join(f"{k}={repr(v)[:50]}" for k, v in list(args.items())[:2])
                                    if isinstance(args, dict) else ""
                                )
                                label = f"🔧 {name}({args_preview})" if args_preview else f"🔧 {name}()"
                            start_update = start_tool_call(
                                tid, label, kind="other" if name == "mcp_app_followup" else "execute", raw_input=args,
                            )
                            start_update.field_meta = {
                                "toolName": name,
                                "toolId": tool_id,
                                "serverName": server_name,
                                "taskId": task_context.task_id,
                            }
                            await self._send(session_id, turn_id, start_update)

                        case ToolCallResultEvent(
                            tool_call_id=tid,
                            tool_name=tname,
                            success=ok,
                            content=text,
                            error=err,
                            raw_output=raw_output,
                            user_visible=user_visible,
                            policy_decision=policy_decision,
                            tool_id=tool_id,
                            server_name=server_name,
                        ):
                            if ok:
                                log.info(
                                    "tool/end",
                                    session_id=session_id,
                                    tool_call_id=tid,
                                    tool_name=tname,
                                    tool_id=tool_id,
                                    server_name=server_name,
                                    result=text,
                                    user_visible=user_visible,
                                )
                            else:
                                log.warn(
                                    "tool/fail",
                                    session_id=session_id,
                                    tool_call_id=tid,
                                    tool_name=tname,
                                    tool_id=tool_id,
                                    server_name=server_name,
                                    error=err,
                                    user_visible=user_visible,
                                )
                            skill_usage_payload = (
                                _record_skill_usage(skill_name_by_tool_call_id.get(tid), raw_output)
                                if tname == "get_skill" and ok
                                else None
                            )
                            if not user_visible:
                                if skill_usage_payload:
                                    await _send_skill_usage(tid, skill_usage_payload)
                                    await _send_turn_usage(
                                        {"type": "skill", "name": skill_usage_payload["current"]}
                                    )
                                continue
                            status = "completed" if ok else "failed"
                            prefix = "[OK]" if ok else "[ERROR]"
                            detail = text if ok else err or "Tool execution failed"
                            if tname == "execute_code" and not ok and text and text != detail:
                                detail = f"{text}\n{detail}"
                            result_text = f"{prefix} {detail}"
                            output = _tool_result_raw_output(
                                raw_output,
                                result_text,
                                policy_decision,
                                session_id=state.upstream_session_id,
                                task_id=task_context.task_id,
                                turn_id=task_context.turn_id,
                                workspace_dir=state.agent.workspace_dir,
                            )
                            result_update = update_tool_call(
                                tid, status=status, content=[tool_content(text_block(result_text))], raw_output=output,
                            )
                            app_marker = self._mcp_apps.marker(state, tid)
                            if app_marker is not None:
                                result_update.field_meta = {"mcpApp": app_marker}
                            if server_name:
                                result_update.field_meta = {
                                    **(result_update.field_meta or {}),
                                    "tool_name": tname, "server_name": server_name,
                                }
                            if (tname == "mcp_app_followup" and ok and isinstance(raw_output, dict)
                                    and raw_output.get("type") == "mcp_app_followup"):
                                result_update.field_meta = {
                                    **(result_update.field_meta or {}), "mcpAppFollowup": raw_output,
                                }
                            await self._send(session_id, turn_id, result_update)
                            if skill_usage_payload:
                                await _send_skill_usage(tid, skill_usage_payload)
                                await _send_turn_usage(
                                    {"type": "skill", "name": skill_usage_payload["current"]}
                                )

                        case ArtifactEvent() as art:
                            log.info(
                                "artifact",
                                session_id=session_id,
                                tool_call_id=art.tool_call_id,
                                kind=art.kind,
                                rel_path=art.rel_path,
                                size=art.size,
                                sha256=art.sha256,
                            )
                            # ACP SessionUpdate has no native "artifact" variant —
                            # we ride on tool_call_update.rawOutput, with a stable
                            # ``type: "artifact"`` discriminator the host dispatches on.
                            artifact_observation = artifact_observer.observe(art)
                            lineage = artifact_observation.lineage
                            if artifact_observation.error is not None:
                                exc = artifact_observation.error
                                log.warn(
                                    "task_registry/artifact_failed",
                                    session_id=session_id,
                                    task_id=task_context.task_id,
                                    rel_path=art.rel_path,
                                    error=str(exc),
                                )
                            artifact_meta = _artifact_envelope(
                                art,
                                session_id=state.upstream_session_id,
                                task_id=task_context.task_id,
                                turn_id=task_context.turn_id,
                                lineage=lineage,
                            )
                            log.debug("artifact/payload", session_id=session_id, tool_call_id=art.tool_call_id, payload=artifact_meta)
                            try:
                                await self._send(
                                    session_id, turn_id,
                                    update_tool_call(art.tool_call_id, raw_output=artifact_meta),
                                )
                            except Exception as exc:
                                log.exception("artifact/send_error", exc, session_id=session_id, tool_call_id=art.tool_call_id, payload=artifact_meta)

                        case WebSearchEvent(tool_call_id=tid, payload=payload):
                            web_search_payload = {**payload, "type": "web_search"}
                            log.debug("web_search/payload", session_id=session_id, tool_call_id=tid, payload=web_search_payload)
                            await self._send(session_id, turn_id, update_tool_call(tid, raw_output=web_search_payload))

                        case ErrorEvent(message=msg, is_fatal=False, error_code="COMPLETION_GATE_UNSATISFIED"):
                            # The reply stands; hosts learn which checks went unmet.
                            log.info("completion/unverified", session_id=session_id, message=msg)
                            state.completion_unverified = msg

                        case ErrorEvent(
                            message=msg,
                            is_fatal=is_fatal,
                            exception=exc,
                            error_code=error_code,
                            error_category=error_category,
                            error_details=error_details,
                        ) if is_fatal or isinstance(exc, StreamInterrupted):
                            log.error("error", session_id=session_id, message=msg, is_fatal=is_fatal)
                            state.last_error = msg
                            state.last_error_code = error_code
                            state.last_error_category = error_category
                            state.last_error_details = error_details
                            observer.trace(
                                "turn.error",
                                data={
                                    "message": msg,
                                    "error_code": error_code,
                                    "error_category": error_category,
                                    "error_details": error_details,
                                },
                            )
                            # The refusal is reported in the terminal metadata.
                            if error_category != "content_filter":
                                await self._send(session_id, turn_id, update_agent_message(text_block(f"Error: {msg}")))
                            # Don't return yet — let the loop consume the subsequent DoneEvent
                            # so the async generator is properly exhausted.

                        case InjectedMessageEvent(content=text, injection_id=injection_id, user_visible=user_visible, status=status, local_reply=local_reply):
                            if status != "injected":
                                update = update_agent_message(text_block(""))
                                update.field_meta = {"inputStatus": {"injectionId": injection_id, "status": status}}
                                await self._send(session_id, turn_id, update)
                                continue
                            diagnostic_text = None
                            if event.kind == InjectionKind.TEXT_CONTINUATION.value:
                                diagnostic_text = diagnostic_continuation_quote(text, message_display.last_text)
                            log.info(
                                "session/injected",
                                session_id=session_id,
                                injection_id=injection_id,
                                user_visible=user_visible,
                                text=(diagnostic_text or redact_diagnostic_text(text))[:80],
                            )
                            if not user_visible:
                                continue
                            update = update_agent_message(text_block(_injected_marker(text, injection_id)))
                            if injection_id:
                                update.field_meta = {"inputStatus": {"injectionId": injection_id, "status": "injected"}}
                            await self._send(session_id, turn_id, update)
                            if local_reply is not None:
                                await self._send(session_id, turn_id, update_agent_message(text_block(local_reply)))

                        case StepEnd(step=s, elapsed_seconds=el, total_elapsed_seconds=tot):
                            log.debug("step/end", session_id=session_id, step=s, duration_ms=int(el * 1000), total_ms=int(tot * 1000))

                        case DoneEvent(stop_reason=reason, final_content=final_content):
                            log.debug("done", session_id=session_id, stop_reason=reason.value)
                            if pending := run_options.pending_plan_approval(event):
                                # A written proposal still waits for consent and suppresses goal autopilot.
                                state.pending_plan_approval = pending
                            observer.trace(
                                "turn.output",
                                data={
                                    "content": final_content,
                                    "stop_reason": reason.value,
                                },
                            )
                            suggestions = getattr(llm, "follow_up_suggestions", [])
                            if (
                                state.follow_up_suggestions_enabled
                                and not state.wrap_up_requested
                                and reason == StopReason.END_TURN
                                and state.pending_plan_approval is None
                                and (state.agent.goal is None or state.agent.goal.status != "active")
                            ):
                                if suggestions:
                                    await self._send(
                                        session_id, turn_id,
                                        update_tool_call(
                                            f"follow-up-suggestions-{uuid4().hex[:8]}",
                                            raw_output={
                                                "type": "follow_up_suggestions",
                                                "suggestions": suggestions,
                                            },
                                        ),
                                    )
                                else:
                                    _schedule_follow_up_suggestions(final_content)
                            await _send_turn_usage()
                            break

                        case SubAgentEvent(parent_tool_call_id=tid, task_preview=preview, event=inner, sub_agent_id=sub_agent_id, title=sub_title):
                            if (
                                isinstance(inner, ToolCallStartEvent)
                                and inner.tool_name == "get_skill"
                            ):
                                skill_name = _get_skill_name_from_args(inner.arguments)
                                if skill_name:
                                    skill_name_by_tool_call_id[inner.tool_call_id] = skill_name
                            if isinstance(inner, ToolCallStartEvent):
                                tool_usage_current = _record_tool_usage(
                                    inner.tool_name,
                                    user_visible=inner.user_visible,
                                    server_name=inner.server_name,
                                )
                                if tool_usage_current:
                                    await _send_turn_usage(tool_usage_current)

                            if (
                                isinstance(inner, ToolCallResultEvent)
                                and inner.tool_name == "get_skill"
                                and inner.success
                            ):
                                skill_usage_payload = _record_skill_usage(
                                    skill_name_by_tool_call_id.get(inner.tool_call_id), inner.raw_output,
                                )
                                if skill_usage_payload:
                                    await _send_skill_usage(tid, skill_usage_payload)
                                    await _send_turn_usage(
                                        {"type": "skill", "name": skill_usage_payload["current"]}
                                    )

                            if isinstance(inner, LLMOutputEvent) and _record_token_usage(inner.usage):
                                await _send_turn_usage()

                            if getattr(inner, "user_visible", True) is False:
                                continue
                            if isinstance(inner, WebSearchEvent):
                                web_search_payload = {**inner.payload, "type": "web_search"}
                                log.debug("sub_agent/web_search", session_id=session_id, tool_call_id=tid, payload=web_search_payload)
                                await self._send(session_id, turn_id, update_tool_call(tid, raw_output=web_search_payload))
                                continue

                            # Send structured progress so officev3 can render sub-agent activity
                            progress: dict = {
                                "type": "sub_agent_progress",
                                "parentToolCallId": tid,
                                "subAgentId": sub_agent_id,
                                "taskPreview": preview,
                                "title": sub_title or preview,
                            }
                            match inner:
                                case StepStart(step=s, max_steps=mx):
                                    progress["event"] = "step_start"
                                    progress["step"] = s
                                    progress["maxSteps"] = mx
                                case ToolCallStartEvent(tool_name=name):
                                    progress["event"] = "tool_start"
                                    progress["toolName"] = name
                                    progress.update(toolCallId=inner.tool_call_id, toolId=inner.tool_id, serverName=inner.server_name)
                                case ToolCallResultEvent(tool_name=name, success=ok, raw_output=child_output):
                                    progress["event"] = "tool_result"
                                    progress["toolName"] = name
                                    progress["success"] = ok
                                    if isinstance(child_output, dict) and child_output.get("file_changes_version") in (1, 2):
                                        receipt = _tool_result_raw_output(
                                            {"file_changes_version": child_output["file_changes_version"], "file_changes": child_output.get("file_changes")},
                                            "", None, session_id=state.upstream_session_id,
                                            task_id=task_context.task_id, turn_id=task_context.turn_id,
                                        )
                                        progress.update(receipt)
                                case ArtifactEvent() as art:
                                    progress["event"] = "artifact"
                                    artifact_observation = artifact_observer.observe(art)
                                    lineage = artifact_observation.lineage
                                    if artifact_observation.error is not None:
                                        exc = artifact_observation.error
                                        log.warn(
                                            "task_registry/sub_agent_artifact_failed",
                                            session_id=session_id,
                                            task_id=task_context.task_id,
                                            rel_path=art.rel_path,
                                            error=str(exc),
                                        )
                                    progress["artifact"] = _artifact_envelope(
                                        art,
                                        session_id=state.upstream_session_id,
                                        task_id=task_context.task_id,
                                        turn_id=task_context.turn_id,
                                        lineage=lineage,
                                    )
                                case ErrorEvent(message=msg):
                                    progress["event"] = "error"
                                    progress["message"] = msg
                                case ProgressEvent(step=s, content=content, activity=activity):
                                    progress["event"] = "agent_progress"
                                    progress["step"] = s
                                    progress["content"] = content
                                    if activity:
                                        progress["activity"] = activity
                                case LLMOutputEvent(
                                    step=s,
                                    content=content,
                                    thinking=thinking,
                                    tool_calls=tool_calls,
                                    finish_reason=finish_reason,
                                    usage=usage,
                                    provider_request_id=provider_request_id,
                                ):
                                    progress["event"] = "llm_output"
                                    progress["step"] = s
                                    progress["content"] = content
                                    progress["thinking"] = thinking
                                    progress["toolCalls"] = tool_calls
                                    progress["finishReason"] = finish_reason
                                    progress["usage"] = llm_usage(usage)
                                    progress["providerRequestId"] = provider_request_id
                                case _:
                                    progress["event"] = type(inner).__name__
                            log.debug("sub_agent/progress", session_id=session_id, tool_call_id=tid, progress=progress)
                            try:
                                await self._send(
                                    session_id, turn_id,
                                    update_tool_call(tid, raw_output=progress),
                                )
                            except Exception as exc:
                                log.exception("sub_agent/send_error", exc, session_id=session_id, tool_call_id=tid)

                        # PermissionRequestEvent: handled inline in core.py via negotiator.
                        # Falls through to case _: pass (no ACP notification sent).

                        case MemoryProposalEvent():
                            if uses_local_memory(state.memory_manager or self._memory):
                                negotiator_mem = _MemoryProposalNegotiator(
                                    conn=self._conn,
                                    session_id=session_id,
                                    memory_manager=state.memory_manager or self._memory,
                                )
                                try:
                                    await negotiator_mem.negotiate(event)
                                except Exception as exc:
                                    log.exception("memory/proposal_unhandled", exc, session_id=session_id)

                        case _:
                            pass  # StepStart, PermissionRequestEvent, etc.

                except Exception as exc:
                    if isinstance(exc, TimeoutError):
                        raise
                    log.exception("event/error", exc, session_id=session_id, event_type=type(event).__name__)
                    # Don't break the loop — continue processing events

        # Exiting the stream settles producer cleanup, including cancellation
        # when the host closes after DoneEvent. Its final result may have been
        # replaced by a cleanup failure after the terminal event was published.
        result = await protocol_handle.result()
        if result.status is RunStatus.FAILED:
            state.last_error = str(
                (result.error or {}).get("message")
                or state.last_error
                or "Agent execution failed."
            )
            return StopReason.ERROR.value
        return result.stop_reason

    def _start_session_title(self, session_id: str, state: SessionState, llm: Any = None) -> None:
        work = state.session_title
        if self._closing or work is None or work.title == "" or state.title_delivered or session_id in self._session_title_tasks:
            return
        owner_token = _prompt_owner.set(None)
        try:
            self._session_title_tasks[session_id] = asyncio.create_task(self._publish_session_title(
                session_id, state.upstream_session_id, work, llm or state.session_llm or state.agent.llm,
            ), name=f"session-title:{session_id}")
        finally:
            _prompt_owner.reset(owner_token)

    async def _publish_session_title(self, session_id: str, business_id: str, work: SessionTitle, llm: Any) -> None:
        try:
            title = work.title
            if title is None:
                title = await generate_session_title(llm, work.request, session_id=business_id or session_id,
                                                     turn_id=work.turn_id, attachment_name=work.attachment_name)
            # A same-process resume replaces the SessionLog writer while the model is in flight.
            while binding := self._session_bindings_in_progress.get(business_id):
                await binding.done.wait()
            state = self._sessions.get(session_id)
            if state is None or state.session_title != work:
                return
            if work.title is None:
                store = state.agent.session_log
                if store is not None:
                    await run_session_write(store, save_title, store, work.turn_id, title)
                state.session_title = SessionTitle(work.turn_id, title=title)
            if title:
                delivered = await self._send(session_id, work.turn_id, SessionInfoUpdate(
                    session_update="session_info_update", title=title,
                ), best_effort=True)
                current = self._sessions.get(session_id)
                if delivered and current and current.session_title == state.session_title:
                    current.title_delivered = True
        except Exception as exc:
            log.warn("session/title_failed", session_id=session_id, error=type(exc).__name__)
        finally:
            self._session_title_tasks.pop(session_id, None)
            self._trim_idle_sessions()

    async def _send(self, session_id: str, turn_id: str, update: Any, *, best_effort: bool = False) -> bool:
        owner = _prompt_owner.get()
        if owner is not None and owner[0] == session_id:
            _, state, owner_turn_id = owner
            if (state._retired_after_cancel or self._sessions.get(session_id) is not state
                    or state._last_prompt_turn_id != owner_turn_id):
                return False
            wake_turn = (state.device_delegations.current_wake_turn()
                         if state.device_delegations is not None else None)
            turn_id = wake_turn or owner_turn_id
        metadata = dict(getattr(update, "field_meta", None) or {})
        metadata.pop("turn_id", None)
        update = update.model_copy(update={"field_meta": {**metadata, "turnId": turn_id}})
        timeout = self._SESSION_UPDATE_TIMEOUT_SECONDS
        update_type = getattr(update, "session_update", type(update).__name__)
        warning = None
        slow = False
        if best_effort:
            timeout = min(timeout, self._SESSION_PROGRESS_TIMEOUT_SECONDS)
        elif timeout > self._SESSION_UPDATE_SLOW_SECONDS:
            loop = asyncio.get_running_loop()
            started = loop.time()

            def report_stall() -> None:
                nonlocal slow
                slow = True
                log.warn(
                    "session/update_slow", session_id=session_id, update_type=update_type,
                    elapsed_ms=round((loop.time() - started) * 1000), timeout_seconds=timeout,
                )

            warning = loop.call_later(self._SESSION_UPDATE_SLOW_SECONDS, report_stall)
        try:
            await asyncio.wait_for(
                self._conn.session_update(session_id=session_id, update=update, turnId=turn_id),
                timeout=timeout,
            )
        except asyncio.TimeoutError as exc:
            raw = getattr(update, "raw_output", None)
            log.warn(
                "session/update_timeout",
                session_id=session_id,
                timeout_seconds=timeout,
                update_type=update_type,
                payload_type=raw.get("type") if best_effort and isinstance(raw, dict) else None,
                best_effort=best_effort,
            )
            if best_effort:
                return False
            raise TimeoutError(f"ACP session update timed out after {timeout:g}s") from exc
        except Exception as exc:
            if not best_effort:
                raise
            # Display-only updates must never end the run: a broken pipe or a
            # serialization error surfaces on the next required update instead.
            log.warn(
                "session/update_failed",
                session_id=session_id,
                update_type=update_type,
                error=f"{type(exc).__name__}: {exc}",
                best_effort=True,
            )
            return False
        finally:
            if warning is not None:
                warning.cancel()
        if slow:
            log.warn(
                "session/update_recovered", session_id=session_id, update_type=update_type,
                elapsed_ms=round((loop.time() - started) * 1000),
            )
        return True

    async def _request_host_tool(
        self, method: str, request: dict[str, Any], *, cancellable: bool = False,
    ) -> dict[str, Any]:
        """Cancel one reverse RPC operation, without cancelling a shared host service."""
        send_ext = getattr(self._conn, "ext_method", None)
        if send_ext is None:
            return {"status": "unavailable"}
        operation_id = uuid4().hex if cancellable else None
        if operation_id is not None:
            request = {**request, "operationId": operation_id}
        try:
            return await send_ext(method, request)
        except asyncio.CancelledError:
            notify = getattr(self._conn, "ext_notification", None)
            if operation_id is not None and notify is not None:
                # Optional cleanup must neither swallow cancellation nor block another session.
                with suppress(Exception, asyncio.CancelledError):
                    await asyncio.wait_for(notify("session/host_operation_cancel", {
                        "sessionId": request["sessionId"], "operationId": operation_id,
                    }), timeout=1)
            raise

    async def _request_skillhub_search(
        self,
        session_id: str,
        payload: dict[str, Any],
        *, cancellable: bool = False,
    ) -> dict[str, Any]:
        """Search the host-owned Skill marketplace without exposing credentials."""

        request = {
            "sessionId": session_id,
            "query": payload.get("query"),
            "gapType": payload.get("gapType"),
            "limit": payload.get("limit", 3),
        }
        try:
            response = await self._request_host_tool(SKILLHUB_SEARCH_METHOD, request, cancellable=cancellable)
        except Exception as exc:
            log.warn(
                "skillhub/search_error",
                session_id=session_id,
                error=type(exc).__name__,
                message="Host Skill marketplace search failed",
            )
            return {"status": "unavailable"}
        return response if isinstance(response, dict) else {"status": "unavailable"}

    async def _request_skillhub_install(
        self,
        session_id: str,
        payload: dict[str, Any],
        *, cancellable: bool = False,
    ) -> dict[str, Any]:
        """Ask the authenticated host to install one confirmed market candidate."""

        request = {
            "sessionId": session_id,
            "skillId": payload.get("skillId"),
            "slug": payload.get("slug"),
            "displayName": payload.get("name"),
            "publisherDisplayName": payload.get("publisherDisplayName"),
            "version": payload.get("version"),
        }
        try:
            response = await self._request_host_tool(SKILLHUB_INSTALL_METHOD, request, cancellable=cancellable)
        except Exception as exc:
            log.warn(
                "skillhub/install_error",
                session_id=session_id,
                error=type(exc).__name__,
                message="Host Skill marketplace installation failed",
            )
            return {"status": "unavailable"}
        return response if isinstance(response, dict) else {"status": "unavailable"}


class _PermissionNegotiator:
    """In-band permission negotiation via ACP ``session/request_permission`` reverse RPC.

    Wraps the ACP ``AgentSideConnection.request_permission()`` call with:
    - Grant-table deduplication for filesystem/memory escalation
    - One-shot, non-cached approval for safety confirmations
    - 120-second timeout (timeout treated as denial)
    - Grant-scope mapping: optionId → "prompt" or "session"
    """

    _OPTION_TO_SCOPE: dict[str, str] = {
        "approve": "prompt",
        "approve_session": "session",
    }

    def __init__(
        self,
        conn: AgentSideConnection,
        session_id: str,
        grant_store: GrantStore,
    ) -> None:
        self._conn = conn
        self._session_id = session_id
        self._store = grant_store
        self._inflight_lock = asyncio.Lock()
        self._prompt_lock = asyncio.Lock()
        self._inflight: dict[tuple[str, str, str], asyncio.Task[bool]] = {}
        self._inflight_waiters: dict[tuple[str, str, str], int] = {}

    async def negotiate(self, permission_request: dict) -> bool:
        """Coalesce identical requests and serialize host approval prompts."""
        if approval_turn_id() or permission_request.get("scope") == "safety":
            async with self._prompt_lock:
                return await self._negotiate_once(permission_request.copy())

        # Register identical waiters before any filesystem I/O. Otherwise a
        # cancellation can retire their shared RPC while a peer resolves its path.
        key = (
            str(permission_request.get("scope", "")),
            str(permission_request.get("requested_scope", "")),
            str(permission_request.get("path") or ""),
        )
        async with self._inflight_lock:
            task = self._inflight.get(key)
            if task is None:
                task = asyncio.create_task(
                    self._negotiate_serialized(permission_request.copy())
                )
                self._inflight[key] = task
                task.add_done_callback(
                    lambda completed, request_key=key: self._clear_inflight(
                        request_key,
                        completed,
                    )
                )
            self._inflight_waiters[key] = self._inflight_waiters.get(key, 0) + 1
        try:
            return await asyncio.shield(task)
        finally:
            async with self._inflight_lock:
                remaining = self._inflight_waiters.get(key, 1) - 1
                if remaining > 0:
                    self._inflight_waiters[key] = remaining
                else:
                    self._inflight_waiters.pop(key, None)
                    if not task.done():
                        task.cancel()
                    if self._inflight.get(key) is task:
                        self._inflight.pop(key, None)

    def _clear_inflight(
        self,
        key: tuple[str, str, str],
        task: asyncio.Task[bool],
    ) -> None:
        if self._inflight.get(key) is task:
            self._inflight.pop(key, None)

    async def _negotiate_serialized(self, permission_request: dict) -> bool:
        target = None
        if permission_request.get("scope") == "filesystem":
            target = await asyncio.to_thread(GrantStore.filesystem_target, permission_request)
        async with self._prompt_lock:
            return await self._negotiate_once(permission_request, target)

    async def _negotiate_once(self, permission_request: dict, target: Path | None = None) -> bool:
        """Negotiate one permission request. Returns ``True`` if granted."""
        scope = permission_request.get("scope", "")
        requested_scope = permission_request.get("requested_scope", "")
        path_hint = permission_request.get("path", "")
        is_safety_request = scope == "safety"
        # Dedup: filesystem requests check the directory grant table; other
        # capabilities (memory) use the legacy (scope, requested_scope) key.
        # Safety requests are intentionally never cached: every dangerous
        # command needs an explicit one-shot decision.
        if scope == "filesystem" and path_hint:
            if target is not None and self._store.prompt_path_denied(target):
                return False
            if target is not None and self._store.has_filesystem_dir_grant(target):
                log.info(
                    "permission/grant_hit",
                    scope=scope,
                    path=path_hint,
                    message="Filesystem dir grant hit — skipping RPC",
                )
                return True
        elif not is_safety_request and self._store.has_grant(scope, requested_scope):
            log.info(
                "permission/grant_hit",
                scope=scope,
                requested_scope=requested_scope,
                message="Grant table hit — skipping RPC",
            )
            return True

        # Build ACP RequestPermissionRequest
        from acp.schema import (
            AllowedOutcome,
            DeniedOutcome,
            PermissionOption,
            ToolCallUpdate,
        )

        reason = permission_request.get("reason", "")
        description = reason + (f": {path_hint}" if path_hint else "")
        temporary_supported = permission_request.get("temporary_supported", True) is not False
        persistent_supported = permission_request.get("persistent_supported", True) is not False
        tool_call = ToolCallUpdate(
            tool_call_id=f"perm-{scope}-{requested_scope}",
            title=(f"授权目录 {permission_request['grant_directory']}" if "grant_directory" in permission_request else None),
            raw_input=permission_input({**permission_request, "deviceApprovalTurnId": approval_turn_id()}
                                       if approval_turn_id() else permission_request),
        )
        options = []
        if temporary_supported:
            options.append(PermissionOption(option_id="approve", name="仅本次允许", kind="allow_once"))
        if persistent_supported:
            persistent_name = permission_request.get("persistent_label") or "始终允许"
            options.append(
                PermissionOption(
                    option_id="approve_session",
                    name=str(persistent_name),
                    kind="allow_always",
                )
            )
        options.append(PermissionOption(option_id="reject", name="拒绝", kind="reject_once"))

        log.info(
            "permission/request",
            scope=scope,
            requested_scope=requested_scope,
            description=description,
        )

        try:
            response = await asyncio.wait_for(
                self._conn.request_permission(
                    session_id=self._session_id, tool_call=tool_call, options=options,
                ),
                timeout=120.0,
            )
        except asyncio.TimeoutError:
            log.warn(
                "permission/timeout",
                scope=scope,
                requested_scope=requested_scope,
                message="Timed out waiting for user decision — treating as denial",
            )
            return False
        except Exception as exc:
            log.warn(
                "permission/error",
                scope=scope,
                requested_scope=requested_scope,
                message=f"request_permission failed: {exc}",
            )
            return False

        # Desktop maps the Reject button to ACP cancelled. A transport
        # failure, timeout or cancelled coroutine has no such host decision.
        if target is not None and (
            isinstance(response.outcome, DeniedOutcome)
            or isinstance(response.outcome, AllowedOutcome) and response.outcome.option_id == "reject"
        ):
            self._store.deny_prompt_path(target)

        if isinstance(response.outcome, AllowedOutcome):
            if response.outcome.option_id == "reject":
                log.info(
                    "permission/denied",
                    scope=scope,
                    requested_scope=requested_scope,
                )
                return False
            grant_scope = self._OPTION_TO_SCOPE.get(response.outcome.option_id)
            if grant_scope is None:
                return False
            granted = self._store.apply_permission_grant(permission_request, grant_scope)
            log.info(
                "permission/granted" if granted else "permission/denied",
                scope=scope,
                requested_scope=requested_scope,
                grant_scope="one_shot" if is_safety_request else grant_scope,
            )
            return granted

        log.info(
            "permission/denied",
            scope=scope,
            requested_scope=requested_scope,
        )
        return False



class _MemoryProposalNegotiator:
    """Reverse-RPC bridge for ``MemoryProposalEvent`` over ACP.

    Sends ``_session/memory_proposal`` (ext method) to the host with a
    list of candidates; awaits a per-candidate decision map; applies
    decisions via ``MemoryManager.consume_core_proposal``.

    Hosts that don't implement the method get a ``method_not_found``
    response — we treat that as "skip all" so the turn still ends
    cleanly. ``last_proposed`` was already bumped at emit time, so the
    cooldown carries the user past the unanswered batch.
    """

    _VALID_DECISIONS = {"pin", "skip", "reject"}
    _VALID_PLAN_DECISIONS = {"apply", "reject", "skip"}

    def __init__(
        self,
        conn: AgentSideConnection,
        session_id: str,
        memory_manager: Any,
    ) -> None:
        self._conn = conn
        self._session_id = session_id
        self._mgr = memory_manager

    async def negotiate(self, event: Any) -> None:
        candidates = getattr(event, "candidates", ()) or ()
        if not candidates:
            return

        plan = getattr(event, "plan", None)
        payload: dict[str, Any] = {
            "sessionId": self._session_id,
            "proposals": [
                {
                    "id": c.entry_id,
                    "content": c.content,
                    "hits": c.hits,
                    "confidence": c.confidence,
                }
                for c in candidates
            ],
        }
        if plan is not None:
            payload["plan"] = {
                "currentCore": plan.current_core,
                "newCore": plan.new_core,
                "consumedEntryIds": list(plan.consumed_entry_ids),
                "rationale": plan.rationale,
            }

        log.info(
            "memory/proposal_request",
            count=len(candidates),
            has_plan=plan is not None,
            message="Sending memory promotion proposals to host",
        )

        send_ext = getattr(self._conn, "ext_method", None)
        if send_ext is None:
            log.warn(
                "memory/proposal_error",
                count=len(candidates),
                message="conn does not expose ext_method; "
                "host does not support session/memory_proposal",
            )
            return

        try:
            response = await asyncio.wait_for(
                send_ext("session/memory_proposal", payload),
                timeout=120.0,
            )
        except asyncio.TimeoutError:
            log.warn(
                "memory/proposal_timeout",
                count=len(candidates),
                message="Host did not respond — treating as skip-all",
            )
            return
        except Exception as exc:
            log.warn(
                "memory/proposal_error",
                count=len(candidates),
                message=f"ext_method failed (host may not support session/memory_proposal): {exc}",
            )
            return

        if not isinstance(response, dict):
            return

        # Plan-mode response: {"decision": "apply"|"reject"|"skip"}
        if plan is not None and "decision" in response:
            decision_raw = response.get("decision")
            decision = decision_raw.lower() if isinstance(decision_raw, str) else ""
            if decision not in self._VALID_PLAN_DECISIONS:
                return
            try:
                if decision == "apply":
                    counts = await asyncio.to_thread(
                        self._mgr.apply_promotion_plan,
                        plan,
                    )
                    log.info("memory/plan_applied", consumed=counts.get("consumed", 0))
                elif decision == "reject":
                    counts = await asyncio.to_thread(
                        self._mgr.reject_promotion_plan,
                        plan,
                    )
                    log.info("memory/plan_rejected", rejected=counts.get("rejected", 0))
                else:
                    log.info("memory/plan_skipped")
            except Exception as exc:
                log.warn("memory/plan_apply_error", error=str(exc))
            return

        # Legacy per-candidate response
        raw_decisions = response.get("decisions") or {}
        if not isinstance(raw_decisions, dict):
            return

        valid_ids = {c.entry_id for c in candidates}
        decisions: dict[str, str] = {}
        for entry_id, decision in raw_decisions.items():
            if entry_id not in valid_ids:
                continue
            if not isinstance(decision, str):
                continue
            d = decision.lower()
            if d not in self._VALID_DECISIONS:
                continue
            decisions[entry_id] = d

        if not decisions:
            return

        try:
            counts = await asyncio.to_thread(
                self._mgr.consume_core_proposal,
                decisions,
            )
            log.info(
                "memory/proposal_applied",
                pinned=counts.get("pinned", 0),
                rejected=counts.get("rejected", 0),
                skipped=counts.get("skipped", 0),
            )
        except Exception as exc:
            log.warn(
                "memory/proposal_apply_error",
                message=f"consume_core_proposal failed: {exc}",
            )


async def _close_acp_connection(
    connection: AgentSideConnection, writer: asyncio.StreamWriter, *, timeout: float = 1.0,
) -> None:
    """Allow final messages to drain, then stop a backpressured SDK sender.

    Cancelling the SDK close interrupts its sender wait and lets it continue
    cancelling request tasks. Aborting the pipe also discards buffered output
    that a disconnected host may never read. No SDK private tasks are accessed.
    """
    closing = asyncio.create_task(connection.close())
    try:
        done, _ = await asyncio.wait({closing}, timeout=timeout)
        if not done:
            log.warn("server/stdio_close_timeout", timeout=timeout,
                     message="Host is not draining stdout; aborting protocol output")
            closing.cancel()
            writer.transport.abort()
            with suppress(asyncio.CancelledError):
                await closing
        else:
            await closing
    finally:
        # If server shutdown itself is cancelled, retain ownership of this task.
        if not closing.done():
            closing.cancel()
            writer.transport.abort()
            await asyncio.gather(closing, return_exceptions=True)


_WIN_CTRL_C_EVENT = 0
_WIN_CTRL_BREAK_EVENT = 1
_windows_console_ctrl_handler: Any = None


def _install_windows_console_ctrl_handler() -> bool:
    """Register a process-lifetime Win32 console handler ignoring Ctrl+C/Break.

    Windows delivers CTRL_BREAK_EVENT to every process on the console and
    UCRT's ``signal(SIGBREAK, SIG_IGN)`` does not stop the default console
    handler from terminating the process. A registered ``SetConsoleCtrlHandler``
    routine swallows Ctrl+C and Ctrl+Break while allowing CLOSE/LOGOFF/SHUTDOWN
    to proceed normally.
    """
    global _windows_console_ctrl_handler
    if _windows_console_ctrl_handler is not None:
        return True
    import ctypes

    handler_type = ctypes.WINFUNCTYPE(ctypes.c_int, ctypes.c_uint32)
    handler = handler_type(
        lambda ctrl_type: 1 if ctrl_type in (_WIN_CTRL_C_EVENT, _WIN_CTRL_BREAK_EVENT) else 0
    )
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    set_handler = kernel32.SetConsoleCtrlHandler
    set_handler.argtypes = (handler_type, ctypes.c_int)
    set_handler.restype = ctypes.c_int
    if not set_handler(handler, 1):
        return False
    _windows_console_ctrl_handler = handler
    return True


def _ignore_windows_console_interrupts() -> bool:
    """Keep console control events from stopping a pipe-hosted Windows ACP.

    Windows delivers Ctrl+C / Ctrl+Break to every process attached to a console,
    and asyncio cannot route them to the shutdown event there, so one tool's
    interrupt would cancel every session in this process. A host that drives
    ACP over pipes stops it by closing stdin or terminating the process tree;
    an interactive console keeps its keyboard interrupt.
    Return whether the native handler was installed or any signal was set to SIG_IGN.
    """
    if sys.platform != "win32":
        return False
    stdin = sys.stdin
    try:
        if stdin is not None and stdin.isatty():
            return False
    except (OSError, ValueError):
        pass
    try:
        enabled = _install_windows_console_ctrl_handler()
    except (AttributeError, OSError):
        enabled = False
    if current_thread() is not main_thread():
        return enabled

    for console_signal in (signal.SIGINT, signal.SIGBREAK):
        try:
            signal.signal(console_signal, signal.SIG_IGN)
        except ValueError:
            # A subinterpreter's main thread also cannot set process-wide signals.
            continue
        enabled = True
    return enabled


async def _stop_background_shells(server_adapter: BoxACPAgent | None) -> None:
    terminated_bash_ids: list[str] = []
    registries = server_adapter._job_registries.values() if server_adapter is not None else ()
    for reg in [*registries, default_job_registry()]:
        terminated_bash_ids.extend(await reg.cancel_all(cause="shutdown"))
    if terminated_bash_ids:
        log.info(
            "bash/runtime_cleanup", count=len(terminated_bash_ids),
            bash_ids=terminated_bash_ids,
        )


async def run_acp_server(config: Config | None = None) -> None:
    """Run Box-Agent as an ACP-compatible stdio server."""
    _ignore_windows_console_interrupts()
    config = config or Config.load()
    from ..desktop_memory.launch import desktop_launch_agent

    config = config.model_copy(update={"agent": desktop_launch_agent(config.agent)})

    # ── Playwright default cache path ──────────────────────
    # Host (e.g. officev3) can override by exporting PLAYWRIGHT_BROWSERS_PATH
    # before launching box-agent-acp. Otherwise we default to the shared
    # ~/.box-agent/browsers/ directory — same location `box-agent install-browser`
    # populates — so CLI installs are reusable from ACP.
    import os as _os
    # Browser binaries are a relocatable tool cache, not owned session/config data.
    # In particular, a Windows junction to another drive must not prevent ACP
    # startup. Keep host overrides (including Playwright's special "0" value)
    # and leave browser availability/preparation to the browser tooling.
    _os.environ["PLAYWRIGHT_BROWSERS_PATH"] = browser_cache_path()

    # ── Stdout guard ────────────────────────────────────────
    # ACP protocol owns stdout exclusively.  Redirect sys.stdout to
    # stderr so stray print() calls don't corrupt the ACP stream.
    # Use sys.__stdout__ (the interpreter-original fd 1) because
    # runtime_entry.py may have already set sys.stdout = sys.stderr
    # before we get here, so sys.stdout would be stderr at this point.
    _real_stdout = sys.__stdout__  # always fd 1, even if pre-guarded
    sys.stdout = sys.stderr

    # Route stdlib logging to stderr only (never stdout)
    # Clear any pre-existing handlers first to prevent stdout leaks
    logging.root.handlers.clear()
    stderr_handler = logging.StreamHandler(sys.stderr)
    from box_agent.payload_privacy import DiagnosticFormatter

    stderr_handler.setFormatter(DiagnosticFormatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s"))
    logging.root.addHandler(stderr_handler)
    logging.root.setLevel(logging.INFO)

    log.info("server/start", message=f"Box-Agent ACP server starting v{__version__}")

    # Redirect tool-loading status messages to stderr (stdout is ACP-only)
    def _stderr_print(msg: str) -> None:
        sys.stderr.write(msg + "\n")
        sys.stderr.flush()

    shutdown_event = asyncio.Event()
    connection: AgentSideConnection | None = None
    server_adapter: BoxACPAgent | None = None
    llm = lite_llm = None
    mcp_task = skill_task = None
    loop = asyncio.get_running_loop()
    installed_signal_handlers: list[signal.Signals] = []
    for shutdown_signal in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(shutdown_signal, shutdown_event.set)
        except (NotImplementedError, RuntimeError, ValueError):
            continue
        installed_signal_handlers.append(shutdown_signal)

    from ..desktop_proxy import desktop_resolver, share_pending_lookups

    async def resolve_proxy(origin: str) -> dict:
        if connection is None:
            raise RuntimeError("Desktop proxy resolver not connected")
        return await connection.ext_method("network/resolve_proxy", {"origin": origin})

    proxy_token = desktop_resolver.set(
        share_pending_lookups(resolve_proxy) if _os.environ.pop("BOX_AGENT_DESKTOP_PROXY", None) == "1" else None
    )
    try:
        rcfg = config.llm.retry
        provider = LLMProvider.ANTHROPIC if config.llm.provider.lower() == "anthropic" else LLMProvider.OPENAI
        llm = build_llm_client(
            client_factory=LLMClient,
            api_key=config.llm.api_key,
            provider=provider,
            api_base=config.llm.api_base,
            model=config.llm.model,
            retry_config=RetryConfigBase(
                enabled=rcfg.enabled,
                max_retries=rcfg.max_retries,
                initial_delay=rcfg.initial_delay,
                max_delay=rcfg.max_delay,
                exponential_base=rcfg.exponential_base,
            ),
            max_output_tokens=config.llm.max_output_tokens,
            context_window=config.llm.context_window,
            max_request_body_bytes=config.llm.max_request_body_bytes,
            auth_file=config.llm.auth_file,
            timeout=config.llm.timeout,
            reasoning_effort_when_disabled=config.llm.reasoning_effort_when_disabled,
            image_input=config.llm.image_input,
        )

        # Kept as a constructor compatibility alias only. Internal calls now
        # resolve from the session binding and its host-provided auto pool.
        lite_llm = llm

        # Create memory manager if enabled
        memory_mgr = None
        if config.agent.enable_memory:
            memory_mgr = build_memory_manager(
                memory_dir=config.agent.memory_dir,
                dedup_jaccard_threshold=config.agent.memory_dedup_jaccard,
                manager_factory=MemoryManager,
                settings=config.agent,
            )

        # Skills discovery is deferred: a directory full of malformed
        # SKILL.md (a downstream host regularly ships dozens) used to run
        # a synchronous rglob + yaml.safe_load per file *before* stdio was
        # set up, so the host's `initialize` timeout fired before we could
        # answer. The task fills the loader's catalog in the background;
        # BoxACPAgent awaits it before the first turn's SkillSelector runs.
        # Do not even spawn MCP subprocesses until the ACP transport and
        # AgentSideConnection are ready. A cold `npx` server can take tens of
        # seconds to initialize; it must not compete with the protocol
        # handshake or make MCP connection logs look like the readiness gate.
        from box_agent.tools.mcp_loader import bind_mcp_recovery_notifications

        def server_started() -> None:
            # The MCP task inherits this context and starts after adapter creation.
            if server_adapter is not None:
                server_adapter._notify_mcp_status_changed()

        mcp_start_gate = asyncio.Event()
        with bind_mcp_recovery_notifications(server_started):
            base_tools, skill_loader, mcp_task, skill_task = await initialize_base_tools(
                config,
                output=_stderr_print,
                memory_manager=memory_mgr,
                llm=llm,
                defer_skills=True,
                mcp_start_gate=mcp_start_gate,
            )
        prompt_path = Config.find_prompt_file(config.agent.system_prompt_path, "system_prompt.md")
        if prompt_path and prompt_path.exists():
            # Keep {{.CurrentDate}} unrendered: build_acp_session_prompt renders
            # it per session, so a server that outlives midnight stays correct.
            system_prompt = prompt_path.read_text(encoding="utf-8")
        else:
            system_prompt = "You are a helpful AI assistant."

        # SANDBOX_INFO is injected per session so every session gets the same
        # cwd-rooted file and sandbox contract.

        # NOTE: actual skill list is injected per-turn via SkillSelector
        # (keyword-filtered against the cumulative user query). Here we keep a
        # sentinel that the selector replaces with a filtered catalog.
        if skill_loader:
            from box_agent.tools.skill_loader import SKILL_SLOT_SENTINEL
            system_prompt = system_prompt.replace("{SKILLS_METADATA}", SKILL_SLOT_SENTINEL)
        else:
            system_prompt = system_prompt.replace("{SKILLS_METADATA}", "")

        log.info("server/start", message=f"LLM: {config.llm.model}, provider: {config.llm.provider}")
        log.info(
            "server/start",
            message="Internal LLM routing: session binding / host auto model pool",
        )
        log.info("server/start", message=f"Tools loaded: {len(base_tools)} base tools")

        # Restore real stdout for ACP transport, then re-guard sys.stdout
        sys.stdout = _real_stdout
        reader, writer = await stdio_streams_largebuf(on_eof=shutdown_event.set)

        from box_agent.hooks import load_hooks
        _hooks = load_hooks(config.hooks.hooks) if config.hooks.hooks else None

        sys.stdout = sys.stderr
        def create_adapter(conn):
            nonlocal server_adapter
            server_adapter = BoxACPAgent(
                conn, config, llm, base_tools, system_prompt,
                memory_manager=memory_mgr, hooks=_hooks, skill_loader=skill_loader,
                mcp_task=mcp_task, skill_task=skill_task, lite_llm=lite_llm,
            )
            return server_adapter

        connection = AgentSideConnection(
            create_adapter, StdioTransport(reader, writer, on_disconnect=shutdown_event.set),
            # SDK 0.12.1 gates session/resume and session/close behind this flag. Other
            # gated lifecycle methods have no handler on BoxACPAgent.
            use_unstable_protocol=True,
        )

        release_received_frames(connection._conn)

        log.info("server/ready", message="ACP server ready, listening on stdio")
        _stderr_print("✅ ACP protocol ready; MCP loading continues in background")
        mcp_start_gate.set()
        await shutdown_event.wait()

    except Exception as exc:
        log.exception("server/error", exc, message="ACP server failed to start")
        raise
    finally:
        desktop_resolver.reset(proxy_token)
        from box_agent.session_assembly import close_owned_clients
        from box_agent.tools.mcp_loader import cleanup_mcp_connections
        from box_agent.tools.jupyter_tool import JupyterSandboxTool

        async def stop_background_task(task):
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)

        from box_agent.session_assembly import attach_cleanup_error

        primary_error = sys.exc_info()[1]
        try:
            # ExitStack runs all releases even when an earlier resource fails.
            async with AsyncExitStack() as shutdown:
                for shutdown_signal in installed_signal_handlers:
                    shutdown.callback(loop.remove_signal_handler, shutdown_signal)
                shutdown.push_async_callback(_stop_background_shells, server_adapter)
                shutdown.push_async_callback(close_owned_clients, (llm, lite_llm))
                shutdown.push_async_callback(cleanup_mcp_connections)
                shutdown.push_async_callback(JupyterSandboxTool.shutdown_all)
                for task in (mcp_task, skill_task):
                    if task is not None:
                        shutdown.push_async_callback(stop_background_task, task)
                if connection is not None:
                    shutdown.push_async_callback(_close_acp_connection, connection, writer)
                if server_adapter is not None:
                    # Settle owned runs while the SDK sender is still live:
                    # prompt cancellation can emit final protocol updates.
                    shutdown.push_async_callback(server_adapter.aclose)
        except BaseException as cleanup_error:
            if primary_error is None:
                raise
            attach_cleanup_error(primary_error, cleanup_error)


def main() -> None:
    asyncio.run(run_acp_server())


__all__ = ["BoxACPAgent", "run_acp_server", "main"]
