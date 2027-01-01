"""Host-only MCP App snapshots and deterministic ACP interactions.

The Session Log owns durable facts. Each request resolves the original call
against the current connection; no persistent connection handle is required.
"""
from __future__ import annotations

import asyncio
from collections import Counter, deque
from collections.abc import Awaitable, Callable
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass, field, replace
from hashlib import sha256
import json
import logging
import re
from traceback import walk_tb
from typing import TYPE_CHECKING, Any

from acp import RequestError
import httpx
from mcp.shared.exceptions import McpError
from pydantic import ValidationError

from box_agent.composition import standalone_tool_hooks
from box_agent.kernel.hook_types import copy_data
from box_agent.plugins.standard_package import STANDARD_TOOL_NAME
from box_agent.session_log import run_session_write
from box_agent.tools.base import ToolInvocationContext
from box_agent.tools.plugin_variants import VARIANTS, saved_variants
from box_agent.tools.model_tool_context import set_model_tool_context, reset_model_tool_context
from box_agent.tools.mcp_app_followup import McpAppFollowupTool, McpAppObservations, model_observation

if TYPE_CHECKING:
    from box_agent.tools.mcp_loader import McpAppBinding

log = logging.getLogger(__name__)
VERSION = 1
MAX_SNAPSHOT_BYTES = 1024 * 1024
MAX_ARGUMENT_BYTES = 256 * 1024
SNAPSHOT_EVENT = "mcp-app/snapshot"
INTERACTION_EVENT = "mcp-app/interaction"


def _retry_expired() -> dict:
    return {"isError": True, "content": [{"type": "text", "text": "retry_expired"}]}


def _error(code: str) -> RequestError:
    return RequestError(-32000, code, {"code": code})


def _log_resource_failure(exc: Exception, *, session_id: str, snapshot: dict[str, Any],
                          resource_uri: str, initial_ui: bool, fallback: bool) -> None:
    """Keep protocol codes and stack locations without remote messages or payloads."""
    from box_agent.tools.mcp_apps import McpAppError

    errors = []
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen and len(errors) < 4:
        seen.add(id(current))
        detail: dict[str, Any] = {
            "type": f"{type(current).__module__}.{type(current).__name__}",
            # Formatting the exception itself would include response bodies,
            # validation inputs or credentials. Do not include source lines/locals.
            "frames": [{"module": frame.f_globals.get("__name__", ""),
                        "function": frame.f_code.co_name, "line": line}
                       for frame, line in walk_tb(current.__traceback__)][-8:],
        }
        if isinstance(current, McpError):
            detail["mcp_code"] = current.error.code
        if isinstance(current, McpAppError):
            detail["app_code"] = current.code
        if isinstance(current, httpx.HTTPStatusError):
            detail["http_status"] = current.response.status_code
        if isinstance(current, ValidationError):
            detail["validation_types"] = [item["type"] for item in current.errors(
                include_url=False, include_context=False, include_input=False)][:8]
        errors.append(detail)
        current = current.__cause__ or (None if current.__suppress_context__ else current.__context__)
    log.warning("MCP App resource read failed %s", json.dumps({
        "session_id": session_id,
        "tool_call_id": snapshot["toolCallId"],
        "server_name": snapshot["serverName"],
        "tool_name": snapshot["tool"]["name"],
        # Even a ui:// URI may embed private path/query/fragment values.
        "resource_uri_hash": sha256(resource_uri.encode()).hexdigest(),
        "initial_ui": initial_ui,
        "fallback": fallback,
        "errors": errors,
        "payload_redacted": True,
    }, ensure_ascii=True))


def _string(value: Any, *, limit: int = 256) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise _error("MCP_APP_INVALID_REQUEST")
    return value


def _bounded_copy(value: Any, limit: int) -> Any:
    try:
        encoded = json.dumps(value, ensure_ascii=True, allow_nan=False)
    except (TypeError, ValueError, RecursionError) as exc:
        raise _error("MCP_APP_INVALID_PAYLOAD") from exc
    if len(encoded.encode("utf-8")) > limit:
        raise _error("MCP_APP_PAYLOAD_TOO_LARGE")
    return json.loads(encoded)


def _snapshot_events(state: Any, call_id: str | None = None) -> list[dict[str, Any]]:
    """Only one call may own an ID, even when a legacy log has several snapshots."""
    calls: Counter[str] = Counter()
    snapshots = []
    for event in reversed(state.agent.session_log._active_events()):
        if event["type"] == "surface/reset":
            break
        if event["type"] == "tool/call":
            owner = event["data"].get("callId")
            if isinstance(owner, str) and (call_id is None or owner == call_id):
                calls[owner] += 1
        elif event["type"] == SNAPSHOT_EVENT:
            owner = event["data"].get("toolCallId")
            if isinstance(owner, str) and (call_id is None or owner == call_id):
                snapshots.append(event)
    return [event for event in reversed(snapshots) if calls[event["data"]["toolCallId"]] == 1]


def _saved_snapshot(state: Any, call_id: str) -> dict[str, Any] | None:
    snapshots = _snapshot_events(state, call_id)
    return deepcopy(snapshots[-1]["data"]) if snapshots else None


def _standard_app_fields(snapshot: dict[str, Any]) -> dict[str, Any]:
    """Public fields shared by live updates, replay and snapshot reads; never expose the binding."""
    if "standardPlugin" not in snapshot:
        return {}
    fields = {"standardPlugin": snapshot["standardPlugin"]}
    if snapshot.get("auxPane") is True:
        fields["auxPane"] = True
    if snapshot.get("preferredDisplayMode") == "panel":
        fields["preferredDisplayMode"] = "panel"
    return fields


def _valid_standard_history(snapshot: dict[str, Any], binding: McpAppBinding) -> bool:
    from box_agent.tools.mcp_loader import MCPTool, get_mcp_config_paths

    marker = snapshot.get("standardPlugin")
    tool = snapshot.get("tool")
    saved = snapshot.get("standardBinding")
    source = get_mcp_config_paths().get("standard-plugin")
    return (
        isinstance(marker, dict) and marker.keys() == {"id", "version", "server", "tool"}
        and all(isinstance(marker[key], str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,127}", marker[key])
                for key in ("id", "version", "server"))
        and binding.local_standard_plugin == (marker["id"], marker["version"])
        and marker["server"] == snapshot["serverName"]
        and isinstance(marker["tool"], str) and STANDARD_TOOL_NAME.fullmatch(marker["tool"]) is not None
        and isinstance(tool, dict) and marker["tool"] == tool.get("name")
        and all(isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value)
                for value in (saved, binding.standard_binding))
        # Legacy snapshots lack provenance: keep exact binding reuse, never infer a local grant.
        and bool(source) and snapshot.get("standardSource") == MCPTool.standard_app_source(source, saved, marker)
    )


@dataclass
class _Interaction:
    signature: str
    task: asyncio.Task = field(init=False)
    cancellable: bool = False
    cancel_requested: bool = False

    def cancel(self) -> bool:
        if self.task.done():
            return False
        if self.cancellable and not self.cancel_requested:
            self.task.cancel()
        self.cancel_requested = True
        return True


class McpAppsACP:
    """Thin, session-bound adapter over the owning MCP runtime."""

    def __init__(self, sessions: dict[str, Any], on_reconnect: Callable[[], None] | None = None) -> None:
        self.sessions = sessions
        self._on_reconnect = on_reconnect
        from box_agent.tools.mcp_apps import set_mcp_apps_host_capability
        set_mcp_apps_host_capability(True)
        self._interactions: dict[tuple[str, str], _Interaction] = {}
        self.observations = McpAppObservations()
        # Header requests have no durable card. Reject recently reused interaction IDs
        # without retaining results or writing frequent badge reads into chat history.
        self._header_calls: deque[tuple[str, str]] = deque(maxlen=1024)

    def followup_tool(self, session_id: str) -> McpAppFollowupTool:
        async def request(params, context):
            state = self.sessions.get(session_id)
            if state is None or state.agent.tools.get(tool.name) is not tool:
                raise ValueError("MCP_APP_SESSION_UNAVAILABLE")
            try:
                return await self._followup(session_id, params, context)
            except RequestError as error:
                raise ValueError((error.data or {}).get("code", "MCP_APP_FOLLOWUP_UNAVAILABLE")) from None
        def pending():
            return [watch.id for watch in self.observations.watches.values()
                    if watch.session_id == session_id
                    and self.observations.get(session_id, watch.id).status == "active"]
        async def new_cards(start_sequence):
            state = self.sessions.get(session_id)
            if (state is None or state.agent.tools.get(tool.name) is not tool
                    or getattr(state, "_closed", False) or getattr(state, "_mcp_apps_closing", False)):
                return []
            def created():
                return list(dict.fromkeys(
                    event["data"]["toolCallId"] for event in _snapshot_events(state)
                    if event["seq"] >= start_sequence and event["data"].get("displayOnly") is not True
                ))
            cards = await run_session_write(state.agent.session_log, created)
            handled = self.observations.handled_cards(session_id)
            return [call_id for call_id in cards if call_id not in handled]
        tool = McpAppFollowupTool(request, pending, new_cards)
        return tool

    async def _followup(self, session_id: str, params: dict, context: ToolInvocationContext | None):
        _, state = self._state({"sessionId": session_id})
        action = params["action"]
        if action == "list":
            def cards():
                values = []
                for event in reversed(_snapshot_events(state)):
                    saved = event["data"]
                    if any(item["tool_call_id"] == saved["toolCallId"] for item in values):
                        continue
                    values.append({"tool_call_id": saved["toolCallId"], "server_name": saved["serverName"],
                                   "tool_name": saved["tool"]["name"],
                                   "result_preview": json.dumps(model_observation(saved["result"]), ensure_ascii=False)[:1500]})
                    if len(values) == 8:
                        break
                return values
            saved_cards = await run_session_write(state.agent.session_log, cards)
            ids = {card["tool_call_id"] for card in saved_cards}
            recent = [{"tool_call_id": call_id, "tool_name": item.tool_name,
                       "result_preview": json.dumps(item.value, ensure_ascii=False)[:1500]}
                      for call_id, item in self.observations.recent.get(session_id, []) if call_id in ids]
            return {"cards": saved_cards, "recent_observations": recent[-8:], "trust": "untrusted-reference-data"}
        if action == "start" or (action == "stop" and not params.get("watch_id")):
            call_id = _string(params.get("tool_call_id"))
            saved = await run_session_write(state.agent.session_log, _saved_snapshot, state, call_id)
            if saved is None:
                raise _error("MCP_APP_SNAPSHOT_UNAVAILABLE")
            if action == "stop":
                disposition = params.get("disposition")
                if disposition not in {"final", "display_only", "unavailable"}:
                    raise ValueError("MCP_APP_DISPOSITION_REQUIRED")
                _string(params.get("reason"), limit=1000)
                self.observations.resolve_card(session_id, call_id)
                return {"tool_call_id": call_id, "status": "stopped", "disposition": disposition}
            arguments = _bounded_copy(params["match_arguments"], 4096) if "match_arguments" in params else None
            watch = self.observations.start(session_id, call_id,
                                            params.get("query_name", ""), arguments, params.get("compare_paths"),
                                            sample=model_observation(saved["result"]))
            if watch.status == "active":
                # A card can receive several independent task results before
                # registration. Return and acknowledge all pending changes once.
                update = self.observations.consume_update(watch)
                if update is not None:
                    return update
            return self.observations.receipt(watch)
        watch = self.observations.get(session_id, _string(params.get("watch_id"), limit=128))
        if action == "stop":
            self.observations.stop(watch)
            return self.observations.receipt(watch)
        saved = await run_session_write(state.agent.session_log, _saved_snapshot, state, watch.tool_call_id)
        if saved is None:
            self.observations.stop(watch, "unavailable")
            return self.observations.receipt(watch)
        if action == "wait":
            if "compare_paths" in params:
                self.observations.configure(watch, params["compare_paths"], model_observation(saved["result"]))
            result = await self.observations.wait(watch)
            # This consumes a received card result, without dispatching another
            # MCP request. Only its original session/history must still exist.
            self._assert_current(session_id, state)
            if await run_session_write(state.agent.session_log, _saved_snapshot, state, watch.tool_call_id) is None:
                self.observations.stop(watch, "unavailable")
                return {"watch_id": watch.id, "status": "unavailable"}
            self._assert_current(session_id, state)
            if self.observations.get(session_id, watch.id).status != "active":
                return self.observations.receipt(watch)
            return result
        if action == "query":
            return await self._followup_query(session_id, state, saved, watch, params, context)
        raise ValueError("MCP_APP_INVALID_FOLLOWUP_ACTION")

    async def _followup_query(self, session_id, state, saved, watch, params, context):
        from box_agent.tools.mcp_loader import call_mcp_app_tool, resolve_mcp_app_tool

        def allowed_connectors():
            return self._allowed_connectors(state, {})

        binding = self._snapshot_binding(saved, allowed_connectors)

        def query_access():
            # The loader repeats this grant check at admission and immediately before dispatch.
            selected = allowed_connectors()
            if binding.standard_binding is not None:
                self._snapshot_binding(saved, lambda: selected)
            return selected

        if watch.status != "active":
            return self.observations.receipt(watch)
        if not self.observations.card_closed(watch):
            raise ValueError("MCP_APP_CARD_STILL_POLLING")
        if watch.busy:
            raise ValueError("MCP_APP_FOLLOWUP_BUSY")
        name = _string(params.get("query_name") or watch.query_name)
        arguments = _bounded_copy(params.get("arguments"), 4096)
        interval = params.get("poll_interval_seconds")
        if (not isinstance(arguments, dict) or not isinstance(interval, (int, float))
                or isinstance(interval, bool) or not 1 <= interval <= 300
                or not all(arguments.get(key) == value for key, value in watch.match_arguments.items())):
            raise ValueError("MCP_APP_INVALID_QUERY")
        target = resolve_mcp_app_tool(saved["serverName"], name, server_identity=binding.server_identity,
                                      generation=binding.generation, actor="model",
                                      allowed_connector_ids=query_access)
        annotations = target.mcp_descriptor.get("annotations")
        if not isinstance(annotations, dict) or annotations.get("readOnlyHint") is not True:
            raise ValueError("MCP_APP_QUERY_NOT_READ_ONLY")
        exposure = state.agent.mcp_tool_exposure
        if exposure is not None and exposure.validate_call(target.name, target.mcp_generation, target):
            raise ValueError("MCP_APP_QUERY_NOT_AVAILABLE")
        loop = asyncio.get_running_loop()
        active_run = state.agent.active_tool_run_context
        watch.busy = True
        try:
            def revoked():
                return (watch.status != "active"
                        or not self.observations.card_closed(watch)
                        or self.sessions.get(session_id) is not state or state.cancelled
                        or (active_run is not None and active_run.is_cancelled())
                        or getattr(state, "_history_edit_in_progress", False)
                        or getattr(state, "_mcp_apps_closing", False))
            while True:
                self.observations.get(session_id, watch.id)
                if revoked():
                    status = "card_active" if watch.status == "active" and not self.observations.card_closed(watch) else None
                    return self.observations.receipt(watch, status)
                update = self.observations.consume_update(watch)
                if update is not None:
                    return update
                delay = watch.next_query_at - loop.time()
                if delay > 0:
                    watch.event.clear()
                    try:
                        await asyncio.wait_for(watch.event.wait(), delay)
                    except asyncio.TimeoutError:
                        pass
                    continue
                arguments, authorized = await self._authorize(
                    state, session_id, target.name, context.parent_tool_call_id if context else watch.id,
                    arguments, revoked,
                )
                if not all(arguments.get(key) == value for key, value in watch.match_arguments.items()):
                    raise ValueError("MCP_APP_QUERY_TASK_CHANGED")
                watch.next_query_at = loop.time() + interval
                started_at = loop.time()
                with self._execution_scope(session_id, state):
                    result = await call_mcp_app_tool(
                        saved["serverName"], name, arguments, server_identity=binding.server_identity,
                        generation=binding.generation, actor="model",
                        allowed_connector_ids=query_access, invocation_context=context,
                        is_cancelled=lambda: revoked() or not authorized(),
                    )
                self._assert_current(session_id, state)
                if (binding.standard_binding is not None
                        and self._snapshot_binding(saved, allowed_connectors, completed_call=True) != binding):
                    raise _error("APP_BINDING_EXPIRED")
                if watch.status != "active":
                    return self.observations.receipt(watch)
                self.observations.observe(session_id, watch.tool_call_id, name, arguments, result,
                                          started_at=started_at)
                update = self.observations.consume_update(watch)
                if update is not None:
                    return update
                # An unchanged takeover response keeps waiting in this same tool
                # call; it does not spend another model request. The next query
                # still observes the selected interval and normal turn cancellation.
        except asyncio.CancelledError:
            self.observations.stop(watch, "cancelled")
            raise
        finally:
            watch.busy = False

    def has_active_interaction(self, session_id: str) -> bool:
        return any(key[0] == session_id and not item.task.done() for key, item in self._interactions.items())

    def capture(self, state: Any):
        def save(snapshot: dict[str, Any]) -> bool:
            try:
                value = _bounded_copy(snapshot, MAX_SNAPSHOT_BYTES)
                _string(value.get("toolCallId"))
                _string(value.get("serverName"))
                _string(value.get("resourceUri"), limit=2048)
                if not isinstance(value.get("arguments"), dict) or not isinstance(value.get("result"), dict):
                    raise _error("MCP_APP_INVALID_PAYLOAD")
                state.agent.session_log.append(SNAPSHOT_EVENT, value, ignorable=True)
                state.agent.session_log.flush()
                return True
            except Exception:
                # The remote tool already executed. A UI delivery/storage failure
                # must not turn its real result into an apparently retryable call.
                log.error("MCP App snapshot unavailable", extra={"code": "MCP_APP_SNAPSHOT_UNAVAILABLE"})
                return False
        return save

    def marker(self, state: Any, call_id: str) -> dict[str, Any] | None:
        snapshot = _saved_snapshot(state, call_id)
        if snapshot is None:
            return None
        marker = {"version": VERSION, "resourceUri": snapshot["resourceUri"], **_standard_app_fields(snapshot)}
        title = snapshot.get("tool", {}).get("title")
        if isinstance(title, str) and title.strip():
            marker["title"] = title[:256]
        return marker

    def _state(self, params: dict[str, Any]) -> tuple[str, Any]:
        session_id = _string(params.get("sessionId"), limit=1024)
        state = self.sessions.get(session_id)
        if state is None or getattr(state, "_closed", False) or getattr(state, "_mcp_apps_closing", False):
            raise _error("MCP_APP_SESSION_UNAVAILABLE")
        if getattr(state, "_history_edit_in_progress", False) or getattr(state, "_history_restore_failed", False):
            raise _error("MCP_APP_SESSION_BUSY")
        return session_id, state

    @staticmethod
    def _allowed_connectors(state: Any, params: dict[str, Any], *, selection_only: bool = False) -> frozenset[str]:
        if "connectorContext" not in params:
            return frozenset(getattr(state, "selected_connector_ids", set()))
        # Only the native host supplies this request-local snapshot. It is not
        # model/session state and never changes other requests.
        from . import (
            _connector_ids_from_meta, _connector_statuses_from_meta,
            _connector_status_unavailable_from_meta,
        )
        context = params["connectorContext"]
        if not isinstance(context, dict):
            raise _error("MCP_APP_INVALID_REQUEST")
        try:
            selected = _connector_ids_from_meta(context)
            statuses = _connector_statuses_from_meta(context)
            unavailable = _connector_status_unavailable_from_meta(context)
        except ValueError as exc:
            raise _error("MCP_APP_INVALID_REQUEST") from exc
        if selected is None or len(selected) > 100:
            raise _error("MCP_APP_INVALID_REQUEST")
        if selection_only and not unavailable:
            return frozenset(selected)
        return frozenset(connector_id for connector_id, _, status in statuses or ()
                         if not unavailable and status == "connected" and connector_id in selected)

    def _history(self, params: dict[str, Any]):
        session_id, state = self._state(params)
        call_id = _string(params.get("toolCallId"))
        snapshot = _saved_snapshot(state, call_id)
        if snapshot is None:
            raise _error("MCP_APP_SNAPSHOT_UNAVAILABLE")
        return session_id, state, snapshot

    @staticmethod
    def _snapshot_binding(snapshot, allowed_connectors, *, completed_call=False, allow_read_only=False):
        from box_agent.tools.mcp_loader import current_mcp_app_binding
        binding = current_mcp_app_binding(snapshot["serverName"], allowed_connectors, completed_call=completed_call)
        # Enforce both directions: an old unlabelled snapshot cannot attach to a
        # new plugin, nor may a regular server inherit a plugin's saved call.
        protected = ("standardPlugin" in snapshot or "standardBinding" in snapshot or "standardSource" in snapshot
                     or binding.standard_binding is not None)
        if protected and (not binding.standard_binding or snapshot.get("standardBinding") != binding.standard_binding):
            if allow_read_only and _valid_standard_history(snapshot, binding):
                return None  # Saved data only; never give the caller a replacement binding.
            raise _error("APP_SERVER_CHANGED")
        return binding

    def _resolve(self, params: dict[str, Any], *, opening: bool = False, completed_call: bool = False):
        from box_agent.tools.mcp_apps import McpAppError
        session_id, state, snapshot = self._history(params)
        try:
            binding = self._snapshot_binding(
                snapshot, lambda: self._allowed_connectors(state, params), completed_call=completed_call,
                allow_read_only=opening and params.get("allowReadOnly") is True,
            )
        except McpAppError as exc:
            # A credential update may revoke the old epoch just before its
            # replacement is published. A new open can retry this transition.
            if opening and exc.code == "APP_SERVER_CHANGED":
                raise _error("APP_SERVER_UNAVAILABLE") from exc
            raise
        return session_id, state, snapshot, binding

    def _assert_current(self, session_id: str, state: Any) -> None:
        if (self.sessions.get(session_id) is not state or getattr(state, "_closed", False)
                or getattr(state, "_mcp_apps_closing", False)):
            raise _error("MCP_APP_SESSION_UNAVAILABLE")

    async def dispatch(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        used_connection_retry = False
        try:
            if method not in {"mcp/apps/snapshot", "mcp/apps/resource", "mcp/apps/call", "mcp/apps/cancel", "mcp/apps/view"}:
                raise _error("MCP_APP_METHOD_UNSUPPORTED")
            if "header" in params:
                if (not isinstance(params["header"], dict) or "toolCallId" in params
                        or method not in {"mcp/apps/call", "mcp/apps/resource"}):
                    raise _error("MCP_APP_INVALID_REQUEST")
                session_id, state = self._state(params)
                if method == "mcp/apps/resource":
                    return await self._header_resource(session_id, state, params)
                return await self._call(session_id, state, None, None, params)
            if method == "mcp/apps/view":
                session_id, _ = self._state(params)
                call_id, view_id = _string(params.get("toolCallId")), _string(params.get("viewId"), limit=128)
                if type(params.get("open")) is not bool:
                    raise _error("MCP_APP_INVALID_REQUEST")
                if params["open"]:
                    self._history(params)
                self.observations.view(session_id, call_id, view_id, params["open"])
                return {}
            if method == "mcp/apps/cancel":
                session_id, _ = self._state(params)
                key = session_id, _string(params.get("interactionId"))
                running = self._interactions.get(key)
                return {"cancelled": running is not None and running.cancel()}
            if method == "mcp/apps/snapshot":
                from box_agent.tools.mcp_loader import prepare_mcp_app_connection
                session_id, state, saved = self._history(params)

                def selected_connectors():
                    self._assert_current(session_id, state)
                    self._history(params)
                    return self._allowed_connectors(state, params, selection_only=True)

                manual_retry = params.get("retryConnection") is True
                used_connection_retry = manual_retry and params.get("retryConnectionUsed") is True
                if not used_connection_retry:
                    used_connection_retry = await prepare_mcp_app_connection(
                        saved["serverName"], selected_connectors, self._on_reconnect, retry_connection=manual_retry,
                    )
                self._assert_current(session_id, state)
            session_id, state, snapshot, binding = self._resolve(params, opening=method == "mcp/apps/snapshot")
            if method == "mcp/apps/snapshot":
                result = {"version": VERSION, "resourceUri": snapshot["resourceUri"], "serverName": snapshot["serverName"], "tool": snapshot["tool"],
                          "arguments": snapshot["arguments"], "result": snapshot["result"],
                          **_standard_app_fields(snapshot)}
                if binding is None:
                    result["readOnly"] = True
                    meta = snapshot["result"].get("_meta")
                    if isinstance(meta, dict) and VARIANTS in meta:
                        result["result"] = saved_variants(snapshot, state.agent.session_log._active_events())
                elif params.get("retryConnection") is True and used_connection_retry:
                    result["retryConnectionUsed"] = True
                return result
            if method == "mcp/apps/resource":
                from box_agent.tools.mcp_apps import McpAppError
                from box_agent.tools.mcp_loader import (
                    current_mcp_app_binding, is_mcp_app_resource_not_found,
                    read_mcp_app_resource, resolve_mcp_app_tool,
                )
                uri = _string(params.get("uri"), limit=2048)
                initial_ui = uri == snapshot["resourceUri"]
                # Optional local result allowlist. A second card on the same server
                # must not be able to substitute another result's private resource.
                if not initial_ui and snapshot.get("standardSource"):
                    meta = snapshot["result"].get("_meta")
                    if isinstance(meta, dict) and "com.raccoon/viewResources" in meta:
                        allowed = meta["com.raccoon/viewResources"]
                        if not isinstance(allowed, list) or uri not in allowed:
                            raise _error("APP_RESOURCE_NOT_ALLOWED")

                def allowed_connectors():
                    return self._allowed_connectors(state, params)

                async def read(resource_uri: str, *, fallback: bool = False):
                    try:
                        return await read_mcp_app_resource(
                            snapshot["serverName"], resource_uri, server_identity=binding.server_identity,
                            generation=binding.generation, allowed_connector_ids=allowed_connectors,
                            require_ui=initial_ui,
                            # Only the original, persisted call authorizes a historical entry point.
                            saved_ui_uri=snapshot["resourceUri"] if initial_ui else None,
                            ui_tool_name=snapshot["tool"]["name"] if fallback else None,
                        )
                    except Exception as exc:
                        try:
                            _log_resource_failure(exc, session_id=session_id, snapshot=snapshot,
                                                  resource_uri=resource_uri, initial_ui=initial_ui,
                                                  fallback=fallback)
                        except Exception:
                            # Diagnostics must not replace the original error or fallback.
                            pass
                        raise

                try:
                    result = await read(uri)
                except (McpAppError, McpError) as exc:
                    if not initial_ui:
                        raise
                    if isinstance(exc, McpError):
                        missing = is_mcp_app_resource_not_found(exc.error, uri, historical_entry=True)
                    else:
                        missing = exc.code == "APP_RESOURCE_NOT_FOUND"
                    if not missing:
                        raise
                    self._resolve(params)
                    try:
                        tool = resolve_mcp_app_tool(
                            snapshot["serverName"], snapshot["tool"]["name"], server_identity=binding.server_identity,
                            generation=binding.generation, allowed_connector_ids=allowed_connectors, actor="model",
                        )
                    except McpAppError as lookup_error:
                        if lookup_error.code in {"APP_TOOL_UNAVAILABLE", "APP_TOOL_NOT_ALLOWED"}:
                            raise exc from lookup_error
                        raise
                    if not tool.mcp_ui_resource_uri or tool.mcp_ui_resource_uri == uri:
                        raise
                    uri = tool.mcp_ui_resource_uri
                    result = await read(uri, fallback=True)
                self._assert_current(session_id, state)
                # Delivery can use the original withdrawn connection. Recheck
                # the exact saved grant and permissions, never admit another read.
                _, _, current_snapshot = self._history(params)
                if current_snapshot != snapshot or current_mcp_app_binding(
                    snapshot["serverName"], allowed_connectors, returning_resource=True,
                ) != binding:
                    raise _error("APP_BINDING_EXPIRED")
                if initial_ui:
                    # Host-owned metadata; never trust a server-supplied resolved URI.
                    return {**result, "resolvedResourceUri": uri}
                return result
            if method == "mcp/apps/call":
                result = await self._call(session_id, state, snapshot, binding, params)
                self._assert_current(session_id, state)
                # A received reply survives physical EOF. Recheck the original grant,
                # connection identity and catalog generation before delivering it.
                if self._resolve(params, completed_call=True)[3] != binding:
                    raise _error("APP_BINDING_EXPIRED")
                return result
            raise _error("MCP_APP_METHOD_UNSUPPORTED")
        except RequestError:
            raise
        except TimeoutError as exc:
            raise _error("MCP_APP_REQUEST_TIMEOUT") from exc
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            code = getattr(exc, "code", "MCP_APP_UNAVAILABLE")
            if code == "APP_CONNECTOR_DISABLED" and used_connection_retry and params.get("retryConnection") is True:
                # The host may need to refresh pre-handshake connector metadata.
                # Preserve the consumed retry even though this read cannot return a snapshot.
                raise RequestError(-32000, code, {"code": code, "retryConnectionUsed": True}) from exc
            raise _error(code if isinstance(code, str) else "MCP_APP_UNAVAILABLE") from exc

    def _interaction_record(self, state: Any, interaction_id: str):
        # History edits can hide receipts, but cannot undo remote side effects.
        # Card eligibility still uses active history; deduplication uses all facts.
        latest = None
        for event in state.agent.session_log.events_of_type(INTERACTION_EVENT):
            if event["data"].get("interactionId") == interaction_id:
                latest = event["data"]
        return latest

    async def _header_binding(self, session_id, state, params, *, name=None):
        from box_agent.tools.mcp_loader import current_mcp_app_binding, prepare_plugin_header

        header = params["header"]
        server, plugin, version, activation = (
            _string(header.get(key)) for key in ("serverName", "id", "version", "activation")
        )
        uri = _string(header.get("resourceUri"), limit=2048)
        if name is None and params.get("uri") != uri:
            raise _error("APP_RESOURCE_NOT_ALLOWED")
        bound = "binding" in header
        fingerprint = await prepare_plugin_header(
            server, plugin, version, activation, uri, bound=bound,
            badge_tool=name, on_reconnect=self._on_reconnect,
        )
        self._assert_current(session_id, state)
        binding = current_mcp_app_binding(server, frozenset)
        if binding.local_standard_plugin != (plugin, version) or binding.standard_binding != fingerprint:
            raise _error("APP_SERVER_CHANGED")
        # The connection has a random, private identity. Keep that identity and
        # the projection fingerprint in Box, exposing only a session-scoped lease.
        lease = sha256(json.dumps([session_id, server, uri, fingerprint, binding.server_identity,
                                   binding.generation]).encode()).hexdigest()
        if bound and header["binding"] != lease:
            raise _error("APP_BINDING_EXPIRED")
        return server, binding, lease

    async def _header_resource(self, session_id, state, params):
        from box_agent.tools.mcp_loader import current_mcp_app_binding, read_mcp_app_resource

        server, binding, lease = await self._header_binding(session_id, state, params)
        result = await read_mcp_app_resource(
            server, params["uri"], server_identity=binding.server_identity, generation=binding.generation,
            allowed_connector_ids=frozenset,
        )
        self._assert_current(session_id, state)
        if current_mcp_app_binding(server, frozenset, returning_resource=True) != binding:
            raise _error("APP_BINDING_EXPIRED")
        return {**result, "headerBinding": lease}

    async def _call(self, session_id: str, state: Any, snapshot: dict | None, binding: Any, params: dict):
        from box_agent.tools.mcp_loader import resolve_mcp_app_tool
        interaction_id = _string(params.get("interactionId"))
        name = _string(params.get("name"))
        arguments = params.get("arguments")
        if not isinstance(arguments, dict):
            raise _error("MCP_APP_INVALID_REQUEST")
        arguments = _bounded_copy(arguments, MAX_ARGUMENT_BYTES)
        if snapshot is None:
            source = _bounded_copy(params["header"], 16 * 1024)
        else:
            source = snapshot["toolCallId"]
            target = resolve_mcp_app_tool(
                snapshot["serverName"], name, server_identity=binding.server_identity,
                generation=binding.generation,
                allowed_connector_ids=lambda: self._allowed_connectors(state, params), actor="app",
            )
        signature = sha256(json.dumps([source, name, arguments],
                                     sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        key = session_id, interaction_id
        running = self._interactions.get(key)
        if running is not None:
            if running.signature != signature:
                raise _error("MCP_APP_INTERACTION_CONFLICT")
            return await asyncio.shield(running.task)
        if snapshot is None and key in self._header_calls:
            raise _error("MCP_APP_INTERACTION_CONFLICT")
        previous = self._interaction_record(state, interaction_id) if snapshot is not None else None
        if previous is not None:
            if previous.get("signature") != signature:
                raise _error("MCP_APP_INTERACTION_CONFLICT")
            if previous.get("status") == "completed":
                return deepcopy(previous["result"])
            raise _error(previous.get("error", "MCP_APP_OUTCOME_UNKNOWN"))
        if self._turn_is_preparing(state):
            raise _error("MCP_APP_SESSION_BUSY")
        interaction = _Interaction(signature)
        if snapshot is None:
            self._header_calls.append(key)
            # Register cancellation before waiting for a deferred server or a permission decision.
            operation = self._execute_header(session_id, state, params, interaction_id, interaction, name, arguments)
        else:
            retry = None
            meta = snapshot.get("result", {}).get("_meta")
            if (isinstance(meta, dict) and VARIANTS in meta and arguments.get("action") == "retry"
                    and params.get("variantRetryApproved") is not True):
                return {"isError": True, "content": [{"type": "text", "text": "retry_declined"}]}
            if params.get("variantRetryApproved") is True and arguments.get("action") == "retry":
                turn = getattr(state, "variant_turn", None)
                index = turn.retry_index(snapshot, arguments) if turn is not None else None
                if index is None:
                    return _retry_expired()
                retry = turn, index
            operation = self._execute(session_id, state, snapshot, binding, interaction_id, interaction, name,
                                      target.name, arguments, lambda: self._allowed_connectors(state, params), retry=retry)
        interaction.task = asyncio.create_task(operation, name="mcp-app-interaction")
        self._interactions[key] = interaction

        def retire(completed):
            if self._interactions.get(key) is interaction:
                self._interactions.pop(key, None)
            if not completed.cancelled():
                completed.exception()  # Observe abandoned request failures too.
        interaction.task.add_done_callback(retire)
        try:
            return await asyncio.shield(interaction.task)
        finally:
            if interaction.task.done() and self._interactions.get(key) is interaction:
                self._interactions.pop(key, None)

    @contextmanager
    def _execution_scope(self, session_id: str, state: Any):
        from box_agent.tools.browser_runtime_scope import (
            set_browser_session_key, reset_browser_session_key,
        )
        llm = state.agent.llm
        model_token = set_model_tool_context(model=getattr(llm, "model", ""),
            max_output_tokens=getattr(llm, "max_output_tokens", 0),
            session_id=getattr(state, "upstream_session_id", "") or session_id)
        browser_token = set_browser_session_key(session_id)
        try:
            yield
        finally:
            reset_browser_session_key(browser_token)
            reset_model_tool_context(model_token)

    @staticmethod
    def _turn_is_preparing(state: Any) -> bool:
        return state.agent.active_tool_run_context is None and (
            state._prompt_in_progress or state.turn_active or state.run_handle.is_active
        )

    async def _authorize(self, state, session_id, tool_name, interaction_id, arguments, is_cancelled):
        agent = state.agent
        active = agent.active_tool_run_context
        generation = agent.tool_run_context_generation
        if self._turn_is_preparing(state):
            raise _error("MCP_APP_SESSION_BUSY")

        async def apply_hooks(dispatch, base):
            if dispatch is None or base is None:
                raise _error("MCP_APP_UNAVAILABLE")
            context = replace(
                base, event="tool.before_execution", tool_call_id=interaction_id,
                is_cancelled=is_cancelled,
                payload={"tool_name": tool_name, "tool_call_id": interaction_id, "arguments": arguments},
            )
            decision = await dispatch.before_tool(context, arguments)
            if decision.action == "deny":
                raise _error("MCP_APP_TOOL_DENIED")
            return _bounded_copy(copy_data(decision.arguments), MAX_ARGUMENT_BYTES)

        if active is None:
            options = agent.default_run_options()
            async with standalone_tool_hooks({
                "llm": options.llm, "tools": agent.tools, "hooks": options.hooks,
                "plugins": options.plugins, "session_id": options.session_id or session_id,
                "is_cancelled": is_cancelled, "session_log": agent.session_log,
                "permission_negotiator": options.permission_negotiator,
                "tool_exposure_manager": agent.mcp_tool_exposure, "skill_engine": agent.skill_runtime,
            }) as bus:
                arguments = await apply_hooks(bus, bus.context)
        else:
            if active.policy_error(tool_name, arguments):
                raise _error("MCP_APP_TOOL_DENIED")
            arguments = await apply_hooks(active.hook_dispatch, active.hook_context)

        def still_authorized():
            return (agent.tool_run_context_generation == generation
                    and agent.active_tool_run_context is active) and (
                not self._turn_is_preparing(state) if active is None
                else not active.policy_error(tool_name, arguments)
            )

        return arguments, still_authorized

    async def _invoke(self, session_id, state, server, binding, interaction_id, name,
                      tool_name, arguments, allowed_connectors, revoked):
        from box_agent.tools.mcp_loader import call_mcp_app_tool

        with self._execution_scope(session_id, state):
            arguments, still_authorized = await self._authorize(
                state, session_id, tool_name, interaction_id, arguments, revoked,
            )
            # App interactions carry session policy independently of model task completion.
            context = ToolInvocationContext(
                parent_tool_call_id=interaction_id,
            )
            observation_started_at = asyncio.get_running_loop().time()
            result = await call_mcp_app_tool(
                server, name, arguments,
                server_identity=binding.server_identity, generation=binding.generation,
                allowed_connector_ids=allowed_connectors, invocation_context=context,
                is_cancelled=lambda: revoked() or not still_authorized(),
            )
        return result, arguments, observation_started_at

    async def _execute_header(self, session_id, state, params, interaction_id, interaction, name, arguments):
        from box_agent.tools.mcp_loader import current_mcp_app_binding, resolve_mcp_app_tool

        def revoked():
            return (interaction.cancel_requested or self.sessions.get(session_id) is not state
                    or getattr(state, "_closed", False) or getattr(state, "_mcp_apps_closing", False)
                    or getattr(state, "_history_edit_in_progress", False)
                    or getattr(state, "_history_restore_failed", False))

        try:
            if revoked():
                raise asyncio.CancelledError
            interaction.cancellable = True
            server, binding, _ = await self._header_binding(session_id, state, params, name=name)
            target = resolve_mcp_app_tool(
                server, name, server_identity=binding.server_identity, generation=binding.generation,
                allowed_connector_ids=frozenset, actor="app",
            )
            result, _, _ = await self._invoke(
                session_id, state, server, binding, interaction_id, name, target.name, arguments, frozenset, revoked,
            )
            self._assert_current(session_id, state)
            if current_mcp_app_binding(server, frozenset, completed_call=True) != binding:
                raise _error("APP_BINDING_EXPIRED")
            return _bounded_copy(result, MAX_SNAPSHOT_BYTES)
        except asyncio.CancelledError as exc:
            raise _error("MCP_APP_OUTCOME_UNKNOWN") from exc

    async def _execute(self, session_id, state, snapshot, binding, interaction_id, interaction: _Interaction,
                       name, tool_name, arguments, allowed_connectors, *, retry=None):
        record = {"version": VERSION, "toolCallId": snapshot["toolCallId"],
                  "interactionId": interaction_id, "signature": interaction.signature, "name": name, "arguments": arguments}
        session_log = state.agent.session_log
        self._assert_current(session_id, state)
        if _saved_snapshot(state, snapshot["toolCallId"]) is None:
            raise _error("MCP_APP_SNAPSHOT_UNAVAILABLE")

        completed = False

        def checkpoint(status, **fields):
            nonlocal completed
            session_log.append(INTERACTION_EVENT, {**record, "status": status, **fields}, ignorable=True)
            session_log.flush()
            completed = status == "completed"

        def revoked() -> bool:
            return (self.sessions.get(session_id) is not state
                    or getattr(state, "_closed", False)
                    or getattr(state, "_mcp_apps_closing", False)
                    or getattr(state, "_history_edit_in_progress", False)
                    or getattr(state, "_history_restore_failed", False)
                    or _saved_snapshot(state, snapshot["toolCallId"]) is None)

        try:
            # A cancel can arrive after admission but before this task first runs.
            if interaction.cancel_requested:
                raise asyncio.CancelledError
            interaction.cancellable = True
            await run_session_write(session_log, checkpoint, "started")
            result, arguments, observation_started_at = await self._invoke(
                session_id, state, snapshot["serverName"], binding, interaction_id, name,
                tool_name, arguments, allowed_connectors, revoked,
            )
            self._assert_current(session_id, state)
            if _saved_snapshot(state, snapshot["toolCallId"]) is None:
                raise _error("MCP_APP_SNAPSHOT_UNAVAILABLE")
            result = _bounded_copy(result, MAX_SNAPSHOT_BYTES)
            if retry is not None and not result.get("isError"):
                turn, index = retry
                if state.variant_turn is turn and not turn.closed:
                    # Keep the durable receipt before dispatching billable work. The
                    # same interaction joins this task until its final outcome is saved.
                    await run_session_write(session_log, checkpoint, "completed", result=result)
                if state.variant_turn is not turn or not turn.control(snapshot, result, retry=index):
                    result = _retry_expired()
                    # A turn may end while the queued receipt is being flushed.
                    # Replay must return the final outcome even if notification is slow.
                    try:
                        await run_session_write(session_log, checkpoint, "completed", result=result)
                    finally:
                        await turn.expire_retry(index)
            else:
                await run_session_write(session_log, checkpoint, "completed", result=result)
                variants = getattr(state, "variant_turn", None)
                if variants is not None and not result.get("isError"):
                    variants.control(snapshot, result)
            try:
                self.observations.observe(session_id, snapshot["toolCallId"], name, arguments, result,
                                          started_at=observation_started_at)
            except Exception:
                # Optional follow-up cannot delay/reject the card's real result.
                pass
            return result
        except BaseException as exc:
            # A retried cancel or session close must let the failure receipt settle.
            interaction.cancellable = False
            code = "MCP_APP_OUTCOME_UNKNOWN" if isinstance(exc, asyncio.CancelledError) else getattr(exc, "code", "MCP_APP_CALL_FAILED")
            if isinstance(exc, RequestError):
                code = (exc.data or {}).get("code", "MCP_APP_CALL_FAILED")
            if not isinstance(code, str):
                code = "MCP_APP_CALL_FAILED"
            try:
                if not completed:
                    await run_session_write(session_log, checkpoint, "failed", error=code)
            except Exception:
                pass
            if isinstance(exc, asyncio.CancelledError):
                raise _error("MCP_APP_OUTCOME_UNKNOWN") from exc
            raise

    async def close_session(self, session_id: str) -> None:
        # Revoke admission before cancellation cleanup can yield. The flag is
        # owned by this state, so a replacement with the same ID starts fresh.
        state = self.sessions.get(session_id)
        if state is not None:
            state._mcp_apps_closing = True
        self.observations.close_session(session_id)
        interactions = [item for key, item in self._interactions.items() if key[0] == session_id]
        for item in interactions:
            item.cancel()
        if interactions:
            await asyncio.gather(*(item.task for item in interactions), return_exceptions=True)

    def detach_session(self, session_id: str) -> Callable[[], Awaitable[None]]:
        """Revoke old interactions now; their captured tasks can finish separately."""
        state = self.sessions.get(session_id)
        if state is not None:
            state._mcp_apps_closing = True
        interactions = []
        for key, item in tuple(self._interactions.items()):
            if key[0] == session_id:
                self._interactions.pop(key)
                interactions.append(item)
                item.cancel()

        async def finish() -> None:
            if interactions:
                await asyncio.gather(*(item.task for item in interactions), return_exceptions=True)

        return finish

    async def close(self) -> None:
        for session_id in list(self.sessions):
            self.observations.close_session(session_id)
        for state in self.sessions.values():
            state._mcp_apps_closing = True
        interactions = list(self._interactions.values())
        for item in interactions:
            item.cancel()
        if interactions:
            await asyncio.gather(*(item.task for item in interactions), return_exceptions=True)
        self._interactions.clear()
