"""Session-scoped local/MCP discovery and deferred tool exposure."""

from __future__ import annotations

import asyncio
import json
import re
import secrets
import unicodedata
from collections import OrderedDict
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from ..tool_interface import discovery_guidance, is_tool_catalog
from ..tool_result_storage import DEFAULT_MAX_RESULT_SIZE_CHARS
from .base import Tool, ToolInvocationContext, ToolResult, build_tool_name_index
from .local_tool_exposure import v2_capability_hints
from .mcp_apps import mcp_tool_allows
from .mcp_tool_catalog import MCPToolCatalog, MCPToolEntry, _normalize, get_mcp_tool_catalog

if TYPE_CHECKING:
    from ..schema import Message
    from .engine.contracts import PreparedTools, ToolDefinitionView

TOOL_SEARCH_NAME = "tool_search"
_NAMED_SCHEMA_LIMIT = 10
_UNMATCHED_NAMES_BUDGET_CHARS = 4_096
_DISCOVERY_ENTRY_BUDGET_CHARS = 48_000
_SERVER_INSTRUCTIONS_FIELD = "mcp_server_instructions"
_SERVER_INSTRUCTIONS_BUDGET_CHARS = 4_096
_TOOL_CATALOG_BUDGET_CHARS = 8_000
_TOOL_PURPOSE_CHARS = 160
_USER_MCP_STATUS_LIMIT = 3
_USER_MCP_EXPLICIT_QUERIES = frozenset({
    "mcp",
    "custom mcp",
    "user mcp",
    "自定义mcp",
    "自定义 mcp",
})
_USER_MCP_DESCRIPTION_STOPWORDS = frozenset({
    "mcp", "tool", "tools", "server", "servers", "service", "services",
    "helper", "plugin", "plugins", "data", "file", "files", "app", "api",
    "client", "system", "custom",
    "工具", "插件", "服务", "数据", "文件", "系统", "助手", "应用",
})
_ACTIVATION_COMPANIONS: dict[str, tuple[str, ...]] = {
    # Playwright navigation returns metadata before the page-body snapshot.
    # Exposing one without the other creates a runtime state the model cannot
    # complete once a workflow requires exact-page evidence.
    "managed_browser_navigate": ("managed_browser_snapshot",),
}
# A market install needs a candidate from this session. Either tool can
# rank first, and discovery returns just one match by default.
_LOCAL_ACTIVATION_COMPANIONS = {
    "search_skillhub": "install_skillhub_skill",
    "install_skillhub_skill": "search_skillhub",
}


def _unmatched_names(names: list[str]) -> str:
    """Echo complete names within the JSON text budget and account for any omissions."""
    kept = []
    remaining = _UNMATCHED_NAMES_BUDGET_CHARS
    for name in names:
        if len(name) > remaining:
            continue
        size = len(json.dumps(name, ensure_ascii=False)) - 2 + (2 if kept else 0)
        if size <= remaining:
            kept.append(name)
            remaining -= size
    omitted = len(names) - len(kept)
    if not kept:
        return f"{omitted} tool name(s) omitted due to size"
    return ", ".join(kept) + (f" and {omitted} more (omitted due to size)" if omitted else "")


def _bounded_summaries(items: list[dict], remaining: int) -> list[dict]:
    """Keep full descriptions when possible, then use catalog-length summaries."""
    for shorten in (False, True):
        kept = []
        available = remaining
        for item in items:
            if shorten and len(item["description"]) > _TOOL_PURPOSE_CHARS:
                item = {**item, "description": item["description"][:_TOOL_PURPOSE_CHARS - 1] + "…"}
            size = len(json.dumps(item, ensure_ascii=False, separators=(",", ":"))) + 1
            if size > available:
                break
            kept.append(item)
            available -= size
        if len(kept) == len(items):
            return kept
    return kept


def _status_terms(text: str) -> set[str]:
    terms: set[str] = set()
    normalized = unicodedata.normalize("NFKC", text).casefold()[:512]
    for term in re.findall(r"[a-z0-9]+|[\u3040-\u9fff]+", normalized):
        if re.fullmatch(r"[\u3040-\u9fff]+", term):
            if len(term) == 1:
                terms.add(term)
            else:
                terms.update(term[index:index + 2] for index in range(len(term) - 1))
        elif term not in {"the", "a", "an", "and", "or", "to", "of", "in", "for", "with", "my"}:
            terms.add(term)
    return terms


def _normalize_user_mcp_status(raw: Mapping[str, Any]) -> dict[str, Any] | None:
    """Project one user MCP runtime status into a credential-free discovery summary."""
    owner = raw.get("owner", "user")
    if owner != "user":
        return None
    name = str(raw.get("name") or "").strip()
    if not name:
        return None
    state = str(raw.get("state") or "unknown").strip().lower()
    auth_status = raw.get("auth_status", raw.get("authStatus"))
    awaiting_credential = bool(raw.get("awaiting_credential", False))
    raw_tool_count = raw.get("tool_count", raw.get("toolCount", 0))
    tool_count = raw_tool_count if type(raw_tool_count) is int else 0
    if state == "connected" and tool_count > 0:
        return None
    reason_code: str | None = None
    if state == "connecting" and awaiting_credential:
        status, reason_code, action = "authorizing", "AUTH_REQUIRED", "reauthorize"
    elif state == "connecting":
        status, action = "connecting", "wait"
    elif state == "disabled":
        status, action = "disabled", "enable"
    elif state == "failed" and auth_status in {401, 403}:
        status, reason_code, action = "unauthorized", "AUTH_REQUIRED", "reauthorize"
    elif state == "failed":
        status, reason_code, action = "error", "CONNECTION_FAILED", "retry"
    elif state == "connected":
        status, reason_code, action = "connected", "EXECUTION_UNAVAILABLE", "retry"
    else:
        status, reason_code, action = "unknown", "STATUS_UNAVAILABLE", "recheck"
    item: dict[str, Any] = {
        "server_name": name[:128],
        "owner": "user",
        "status": status,
        "action": action,
    }
    if reason_code is not None:
        item["reason_code"] = reason_code
    raw_description = raw.get("description")
    if isinstance(raw_description, str) and raw_description.strip():
        item["description"] = " ".join(raw_description.split())[:_TOOL_PURPOSE_CHARS]
    return item


def _server_instructions_payload(
    tools: Iterable[Tool],
    seen: set[tuple[str, str]],
    *,
    max_chars: int,
) -> dict[str, list[dict[str, str]]]:
    """Render optional server-supplied hints for tools already offered to this request."""
    notes: list[dict[str, str]] = []
    remaining = min(max_chars, _SERVER_INSTRUCTIONS_BUDGET_CHARS) - len(
        json.dumps({_SERVER_INSTRUCTIONS_FIELD: []})
    )
    if remaining <= 0:
        return {}
    emitted = set(seen)
    for tool in tools:
        instructions = getattr(tool, "mcp_server_instructions", "")
        server_name = getattr(tool, "server_name", "")
        if (not isinstance(instructions, str) or not instructions
                or not isinstance(server_name, str) or not server_name
                or (server_name, instructions) in emitted):
            continue
        note = {"server_name": server_name, "source": "mcp_server", "instructions": instructions}
        size = len(json.dumps(note, ensure_ascii=False)) + (2 if notes else 0)
        if size <= remaining:
            notes.append(note)
            emitted.add((server_name, instructions))
            remaining -= size
    return {_SERVER_INSTRUCTIONS_FIELD: notes} if notes else {}


def _server_instruction_keys(content: str) -> set[tuple[str, str]]:
    if _SERVER_INSTRUCTIONS_FIELD not in content:
        return set()
    try:
        payload = json.loads(content)
    except (ValueError, RecursionError):
        return set()
    notes = payload.get(_SERVER_INSTRUCTIONS_FIELD) if isinstance(payload, dict) else None
    if not isinstance(notes, list):
        return set()
    return {
        (note["server_name"], note["instructions"])
        for note in notes
        if isinstance(note, dict) and note.get("source") == "mcp_server"
        and isinstance(note.get("server_name"), str) and isinstance(note.get("instructions"), str)
    }


def _visible_server_instruction_keys(messages: Iterable[Message]) -> set[tuple[str, str]]:
    visible: set[tuple[str, str]] = set()
    for message in messages:
        if isinstance(message.content, str) and (
            (message.role == "tool" and message.name == TOOL_SEARCH_NAME)
            or (message.role == "user" and message.source == "runtime" and message.name == "tool_descriptions")
        ):
            visible.update(_server_instruction_keys(message.content))
    return visible


def _script_invocation(tool: Tool, mode: str | None, *, routed: bool, by_name: bool = False) -> dict:
    if mode is None:
        return {}
    from .engine.nested import script_route
    from .run_code import script_return_help

    route = script_route(tool, mode, routed=routed, by_name=by_name)
    if not route:
        return {}
    details = {
        "callable_function": "run_code",
        "invocation": (f"Only inside run_code use {route}. Do not call directly or via outer call_tool."
                       + script_return_help(tool.name)),
    }
    if tool.script_description:
        details["description"] = tool.script_description
    return details


def _tool_call_description(
    tool_ref: str | None, parameters: dict, *, tool: Tool, mode: str | None, by_name: bool,
) -> dict:
    """Pair a capability schema with its actual provider-facing entry point."""
    descriptor = {} if tool_ref is None else {"tool_ref": tool_ref}
    descriptor["input_schema"] = parameters
    descriptor.update(_script_invocation(tool, mode, routed=True, by_name=by_name))
    if "callable_function" in descriptor:
        return descriptor
    optional = ""
    if mode:
        from .engine.nested import script_signature
        from .run_code import script_return_help

        if route := script_signature(tool, routed=True, by_name=by_name):
            optional = f" In run_code use {route}." + script_return_help(tool.name)
    if tool_ref is None:
        if mode:
            descriptor.update(callable_function="call_tool", invocation="Use call_tool(name, arguments)." + optional)
        return descriptor
    example = getattr(tool, "call_example_arguments", None)
    descriptor["callable_function"] = "call_tool"
    descriptor["invocation"] = (
        "This capability is available now. Call call_tool with tool_ref and "
        "arguments_json matching input_schema. Do not call the display name directly."
    ) + optional
    if example is not None:
        descriptor["call_example"] = {
            "tool_ref": tool_ref,
            "arguments_json": json.dumps(example, ensure_ascii=False),
        }
    return descriptor


@dataclass(frozen=True, slots=True)
class ActivatedMCPTool:
    tool_id: str
    model_name: str
    generation: int


@dataclass(frozen=True, slots=True)
class ToolExposure:
    tools: list[Tool]
    offered_names: frozenset[str]
    mcp_generations: dict[str, int]


class ToolSearchTool(Tool):
    """Search allowed local/MCP tools and activate usable session hits."""

    reserved_deferred_mcp_search = True
    uses_invocation_context = True

    def __init__(
        self,
        catalog: MCPToolCatalog,
        activated: OrderedDict[str, ActivatedMCPTool],
        *,
        protected_names_provider: Callable[[], frozenset[str]] | None = None,
        allowed_connector_ids_provider: Callable[[], frozenset[str]] | None = None,
        readiness_timeout: float = 15.0,
        local_tools_provider: Callable[[], Iterable[Tool]] | None = None,
        activated_local_tools: OrderedDict[str, Tool] | None = None,
        connector_discovery=None,
        user_mcp_status_provider: Callable[[], Iterable[Mapping[str, Any]]] | None = None,
    ) -> None:
        self._stable_manager = None
        self.model_tool_filter: Callable[[Tool], bool] | None = None
        self._catalog = catalog
        self._activated = activated
        self._protected_names_provider = protected_names_provider
        self._allowed_connector_ids_provider = allowed_connector_ids_provider
        self._connector_catalog = connector_discovery
        # Recommendation-capable hosts handle setup in search_connectors.
        self._connector_discovery = (
            None if connector_discovery is not None and connector_discovery.recommendation_supported
            else connector_discovery
        )
        self._user_mcp_status_provider = user_mcp_status_provider
        self._readiness_timeout = readiness_timeout
        self._local_tools_provider = local_tools_provider
        self._activated_local = (
            activated_local_tools if activated_local_tools is not None else OrderedDict()
        )
        self._delivered_tool_catalogs: dict[
            tuple[str, str], tuple[tuple[tuple[str, int], ...], str]
        ] = {}
        self._seen_server_instructions: set[tuple[str, str]] = set()

    def _connector_grants(self, entries: tuple[MCPToolEntry, ...]) -> tuple[frozenset[str] | None, str | None]:
        """Read grants once per directory or search. Execution checks them again."""
        if self._allowed_connector_ids_provider is None:
            return None, None
        if self._connector_catalog is None and not any(entry.connector_id for entry in entries):
            return frozenset(), None
        try:
            return self._allowed_connector_ids_provider(), None
        except Exception:
            return frozenset(), "Connector status unavailable."

    def _entry_is_allowed(self, entry: MCPToolEntry, allowed_ids: frozenset[str] | None) -> bool:
        if entry.server_name and self._catalog.is_server_refreshing(entry.server_name):
            return False
        if not mcp_tool_allows(entry.tool, "model"):
            return False
        if self.model_tool_filter is not None and not self.model_tool_filter(entry.tool):
            return False
        return entry.connector_id is None or allowed_ids is None or entry.connector_id in allowed_ids

    @staticmethod
    def _plugin_candidates(queries: list[str]) -> list[dict]:
        from .mcp_loader import deferred_plugin_candidates

        terms = _status_terms(" ".join(queries))
        candidates = []
        for row in deferred_plugin_candidates():
            titles = row["titles"]
            identity = _status_terms(" ".join([row["server_name"], row["package"], *titles]))
            tools = [t["name"] for t in row["tools"]
                     if terms & _status_terms(t["name"] + " " + t["description"])]
            if not tools and not terms & (identity | {"plugin", "plugins", "插件"}):
                continue
            candidates.append({
                "server_name": row["server_name"][:128],
                "titles": [title[:80] for title in titles[:2]],
                "cached_tool_names": tools[:4],
            })
            if len(candidates) == 8:
                break
        return candidates

    def _user_mcp_statuses(self) -> list[Mapping[str, Any]]:
        if self._user_mcp_status_provider is None:
            return []
        try:
            return [row for row in self._user_mcp_status_provider() if isinstance(row, Mapping)]
        except Exception:
            return []

    def _matching_user_mcp_statuses(
        self,
        *,
        queries: list[str],
        server_name: str | None,
    ) -> list[dict[str, Any]]:
        """Find unready custom MCP servers matching a search or explicit server lookup."""
        entries = [
            item
            for raw in self._user_mcp_statuses()
            if (item := _normalize_user_mcp_status(raw)) is not None
        ]
        if not entries:
            return []
        if server_name is not None:
            target = _normalize(server_name)
            return [
                item
                for item in entries
                if item["server_name"] == server_name or _normalize(item["server_name"]) == target
            ][:_USER_MCP_STATUS_LIMIT]
        if not queries:
            return []
        query_terms = set().union(*(_status_terms(query) for query in queries[:12]))
        desc_query_terms = query_terms - _USER_MCP_DESCRIPTION_STOPWORDS
        normalized_queries = [_normalize(query) for query in queries[:12] if _normalize(query)]
        ranked: list[tuple[int, str, dict[str, Any]]] = []
        for item in entries:
            name_norm = _normalize(item["server_name"])
            score = 8 * len(query_terms & _status_terms(item["server_name"]))
            if item.get("description") and desc_query_terms:
                desc_terms = _status_terms(item["description"]) - _USER_MCP_DESCRIPTION_STOPWORDS
                score += 2 * len(desc_query_terms & desc_terms)
            if any(q in name_norm for q in normalized_queries if len(q) >= 2):
                score += 6
            if score > 0:
                ranked.append((score, item["server_name"], item))
        if ranked:
            ranked.sort(key=lambda row: (-row[0], row[1]))
            return [item for _, _, item in ranked[:_USER_MCP_STATUS_LIMIT]]
        if any(
            q in _USER_MCP_EXPLICIT_QUERIES
            or ("mcp" in q and ("custom" in q or "自定义" in q))
            for q in normalized_queries
        ):
            return sorted(entries, key=lambda item: item["server_name"])[:_USER_MCP_STATUS_LIMIT]
        return []

    def invocation_may_require_user_input(self, arguments: dict[str, Any]) -> bool:
        # Connector lookups can return a user-action receipt. Keep their batch
        # serial so later calls cannot start before we know whether to wait.
        connector = arguments.get("connector")
        return self._connector_discovery is not None and isinstance(connector, str) and bool(connector.strip())

    def ends_turn_after_success(self, result: ToolResult) -> bool:
        receipt = result.raw_output or {}
        return receipt.get("type") == "connector_action_required" and receipt.get("wait_for_user") is True

    def _searchable_locals(self) -> dict[str, Tool]:
        return {
            tool.name: tool
            for tool in (
                self._local_tools_provider() if self._local_tools_provider is not None else ()
            )
            if getattr(tool, "mcp_tool_id", None) is None and tool.name != TOOL_SEARCH_NAME
            and (self.model_tool_filter is None or self.model_tool_filter(tool))
            and (self._stable_manager is None or self._stable_manager.is_discoverable(tool))
        }

    def _protected_names(self, local_tools: dict[str, Tool]) -> frozenset[str]:
        return frozenset(build_tool_name_index(local_tools.values())) | (
            self._protected_names_provider()
            if self._protected_names_provider is not None
            else frozenset()
        )

    def catalog_description(
        self, entries: tuple[MCPToolEntry, ...], described: set[str], previous: str | None,
        host_status: str | None = None, *, native_names: frozenset[str] = frozenset(),
    ) -> str | None:
        """Combine trusted service metadata with this session's searchable tools."""
        from ..connector_context import legacy_connector_entries
        from .tool_catalog import render_tool_catalog

        local_tools = self._searchable_locals()
        protected = self._protected_names(local_tools)
        local = sorted(local_tools.keys() - described - native_names)
        allowed_ids, error = self._connector_grants(entries)
        discovery = self._connector_catalog
        connectors = {}
        if not error and discovery is not None and discovery.available:
            try:
                connectors = discovery.catalog_entries(lambda: allowed_ids or frozenset())
            except Exception:
                error = "Connector status unavailable."
        elif not error and host_status:
            if discovery is not None or "\nstatus: unavailable\n" in host_status:
                error = "Connector status unavailable."
            else:
                connectors = legacy_connector_entries(host_status)
        visible = []
        for entry in entries:
            if (entry.name_conflict or entry.model_name in protected or entry.model_name in native_names
                    or not self._entry_is_allowed(entry, allowed_ids=allowed_ids)
                    or not self._stable_manager.is_discoverable(entry.tool)):
                continue
            if entry.connector_id:
                service = connectors.get(entry.connector_id)
                if (error or (discovery is not None and service is None)
                        or (service and service["status"] != "connected")):
                    continue
            visible.append(entry)
        if not local and not visible and not connectors and not error and previous is None:
            return None
        descriptions = {
            row["name"]: row["description"] for row in self._user_mcp_statuses()
            if isinstance(row.get("name"), str) and isinstance(row.get("description"), str)
            and row.get("owner", "user") == "user" and row.get("state") == "connected"
        } if any(not entry.connector_id for entry in visible) else {}
        return render_tool_catalog(local, visible, connectors=connectors, server_descriptions=descriptions, error=error)

    def _add_tool_catalogs(
        self, payload: dict, protected_names: frozenset[str], allowed_ids: frozenset[str] | None,
    ) -> None:
        """Append bounded sibling metadata without activating or issuing refs."""
        connector_ids = {
            item["connector_id"] for item in payload["activated"]
            if item.get("connector_id") is not None
        }
        server_names = {
            item["server_name"] for item in payload["activated"]
            if item.get("connector_id") is None and item.get("server_name")
        }
        remaining = _TOOL_CATALOG_BUDGET_CHARS - 2
        snapshot = self._catalog.snapshot() if connector_ids or server_names else ()
        # Preserve connector grouping and budget priority; unowned MCP tools use
        # their own server, never one shared group for all connector_id=None tools.
        for scope, catalog_field, identities in (
            ("connector_id", "connector_catalogs", connector_ids),
            ("server_name", "server_catalogs", server_names),
        ):
            groups = []
            omitted_groups = 0
            for identity in sorted(identities):
                entries = sorted(
                    (entry for entry in snapshot
                     if (entry.connector_id == identity if scope == "connector_id"
                         else entry.connector_id is None and entry.server_name == identity)
                     and self._entry_is_allowed(entry, allowed_ids)
                     and not entry.name_conflict and entry.model_name not in protected_names
                     and entry.model_name != TOOL_SEARCH_NAME
                     and (self._stable_manager is None
                          or self._stable_manager.is_discoverable(entry.tool))),
                    key=lambda entry: entry.tool_id,
                )
                signature = tuple((entry.tool_id, entry.generation) for entry in entries)
                group_key = (scope, identity)
                previous = self._delivered_tool_catalogs.get(group_key)
                if not entries or (previous is not None and previous[0] == signature):
                    continue
                group = {scope: identity, "tool_count": len(entries),
                         "tools": [], "omitted_count": len(entries)}
                available = remaining - len(json.dumps(group, ensure_ascii=False)) - 2
                for entry in entries:
                    item = {"tool_name": entry.model_name,
                            "purpose": " ".join(entry.description.split())[:_TOOL_PURPOSE_CHARS]}
                    size = len(json.dumps(item, ensure_ascii=False)) + 2
                    if size > available:
                        continue
                    group["tools"].append(item)
                    group["omitted_count"] -= 1
                    available -= size
                if not group["tools"]:
                    omitted_groups += 1
                    continue
                groups.append(group)
                remaining -= len(json.dumps(group, ensure_ascii=False)) + 2
                self._delivered_tool_catalogs[group_key] = (
                    signature, json.dumps(group, ensure_ascii=False, sort_keys=True),
                )
            if groups or omitted_groups:
                payload[catalog_field] = groups
                payload[f"{catalog_field}_omitted_count"] = omitted_groups
                label = "Connector" if scope == "connector_id" else "MCP server"
                payload[f"{catalog_field}_notice"] = (
                    f"{label} catalogs contain names and short purposes only; listing a tool "
                    "does not activate it. Search exact tool_names for "
                    "complete schemas. Omitted entries can still be found through tool_search."
                )

    @property
    def name(self) -> str:
        return TOOL_SEARCH_NAME

    @property
    def description(self) -> str:
        route = "Call activated tools by name on the next step."
        if self._stable_manager is not None:
            route = (
                "total counts distinct matches before top_k plus required companions. "
                f"activate counts complete definitions (up to {_NAMED_SCHEMA_LIMIT}). "
                "Request tool_names for hits without input_schema before using call_tool(name, arguments)."
                if self._stable_manager.by_name else
                "Use call_tool with the returned tool_ref and arguments_json matching input_schema."
            )
        return (
            "Find local or MCP tools by exact tool_names, capability queries, server_name or connector. "
            "Search does not execute tools. " + route
        )

    @property
    def parameters(self) -> dict:
        # Avoid provider-incompatible top-level unions. Validate empty searches in execute.
        return {
            "type": "object",
            "properties": {
                "queries": {
                    "type": "array", "items": {"type": "string"}, "minItems": 1,
                    "description": "One or more short capability phrases. Results are merged.",
                },
                "tool_names": {
                    "type": "array", "items": {"type": "string"}, "minItems": 1,
                    "description": "Exact names or IDs. Takes precedence over queries.",
                },
                "server_name": {
                    "type": "string",
                    "description": "Limit to one MCP server. Alone, fetch its tools.",
                },
                "connector": {
                    "type": "string",
                    "description": (
                        "Limit to one connector ID or unique name. Alone, fetch its tools or request setup."
                        if self._connector_discovery is not None else
                        "Limit to one connected connector ID or unique name. Alone, fetch its tools."
                    ),
                },
                "top_k": {
                    "type": "integer", "minimum": 1, "default": 1,
                    "description": "Maximum matches for queries, excluding required companion tools.",
                },
            },
            "additionalProperties": False,
        }

    def normalize_arguments(self, arguments: dict[str, Any]) -> dict[str, Any]:
        """Accept historical singular searches without advertising a second input."""
        if not isinstance(arguments, dict) or "query" not in arguments:
            return arguments
        if "queries" in arguments and (not isinstance(arguments["queries"], list) or not arguments["queries"]):
            return arguments
        normalized = arguments.copy()
        normalized["queries"] = [normalized.pop("query"), *arguments.get("queries", [])]
        return normalized

    async def _invoke_validated(
        self,
        arguments: dict,
        *,
        context: ToolInvocationContext | None,
    ) -> ToolResult:
        issued: dict[str, str] = {}
        result = await self.execute(
            **arguments, _issued=issued,
            managed_browser_click_requested=bool(context and context.managed_browser_click_requested),
            script_exposure_mode=context.script_exposure_mode if context else None,
            script_definitions=context.script_definitions if context else (),
        )
        if issued and context and context.parent_tool_call_id:
            self._stable_manager._issued_search_calls[context.parent_tool_call_id] = issued
        return result

    @staticmethod
    def _named_result(
        payload: dict, *, total: int | None = 0, error: str | None = None, receipt: dict | None = None,
    ) -> ToolResult:
        """Give the model the same compact JSON on both success and failure."""
        result = {}
        notices = []
        tools = payload.get("activated")
        if tools:
            result["tools"] = tools + payload.get("summaries", [])
            if "summaries" in payload:
                limit = "character limit" if payload.get("omitted_for_size_count") else f"{_NAMED_SCHEMA_LIMIT} definitions"
                notices.append(
                    f"Schema budget reached ({limit}). "
                    "Search exact tool_names for entries without input_schema."
                )
                if payload["omitted_summaries"]:
                    notices.append(f"{payload['omitted_summaries']} more matches omitted. Narrow the search.")
            if _SERVER_INSTRUCTIONS_FIELD in payload:
                result[_SERVER_INSTRUCTIONS_FIELD] = payload[_SERVER_INSTRUCTIONS_FIELD]
        else:
            # Setup and lazy-plugin matches are actionable, but have no callable schema yet.
            for field in ("connector_candidates", "plugin_candidates"):
                if payload.get(field):
                    result[field] = payload[field]
            if result:
                notices.append(payload["notice"])
        problems = []
        if payload.get("missing"):
            problems.append("No matching tools for " + _unmatched_names(payload["missing"]) + ".")
        if payload.get("pending_tool_names"):
            problems.append("MCP still loading for " + _unmatched_names(payload["pending_tool_names"]) + ".")
        for conflict in payload.get("conflicts", ()):
            problems.append(f"Name conflict for {conflict['name']} on {conflict['server_name']} ({conflict['error']}).")
        if payload.get("oversized_schema_count"):
            problems.append("A tool schema exceeds the size limit.")
        if not result:
            for status in payload.get("mcp_server_statuses", ()):
                state = "has no tools" if status["status"] == "connected" else "is " + status["status"]
                problems.append(f"MCP server {status['server_name']} {state} ({status['action']}).")
            if not problems:
                problems.append(error or payload.get("notice") or "No matching tools found.")
        success = bool(result)
        if tools and payload.get("state") == "partial_catalog_loading" and not payload.get("pending_tool_names"):
            notices.append("Some MCP servers are still loading. More tools may become available.")
        if notices:
            result["notice"] = " ".join(notices)
        if problems:
            result["error"] = " ".join(problems)
        if total is not None:
            result = {"total": total, "activate": len(tools or ()), **result}
        content = json.dumps(result, ensure_ascii=False, separators=(",", ":"))
        return ToolResult(
            success=success, content=content, error=None if success else result["error"],
            model_context=None if success else content, raw_output=receipt,
        )

    async def execute(
        self,
        queries: list[str] | None = None,
        tool_names: list[str] | None = None,
        server_name: str | None = None,
        connector: str | None = None,
        top_k: int = 1,
        *,
        managed_browser_click_requested: bool = False,
        _issued: dict[str, str] | None = None,
        script_exposure_mode: str | None = None,
        script_definitions: tuple[ToolDefinitionView, ...] = (),
    ) -> ToolResult:
        named = self._stable_manager is not None and self._stable_manager.by_name
        normalized_server_name = (
            server_name.strip()
            if isinstance(server_name, str) and server_name.strip()
            else None
        )
        normalized_queries = [
            item
            for item in queries or []
            if isinstance(item, str) and item.strip()
        ]
        normalized_tool_names = [
            item
            for item in tool_names or []
            if isinstance(item, str) and item.strip()
        ]
        normalized_connector = (
            connector.strip()
            if isinstance(connector, str) and connector.strip()
            else None
        )
        search_input = {
            "queries": normalized_queries,
            "tool_names": normalized_tool_names,
            "server_name": normalized_server_name,
            "connector": normalized_connector,
        }
        connector_direct = bool(
            normalized_connector
            and not normalized_server_name
            and not normalized_queries
            and not normalized_tool_names
        )
        server_direct = bool(
            normalized_server_name and not normalized_queries and not normalized_tool_names
        )
        if (
            not normalized_queries
            and not normalized_tool_names
            and not server_direct
            and not connector_direct
        ):
            if named:
                return self._named_result({}, error="Provide queries, tool_names, server_name or connector.")
            payload = {
                "success": False,
                **search_input,
                "catalog_tool_count": None,
                "matched_count": 0,
                "companion_count": 0,
                "activated_count": 0,
                "activated": [],
                "conflicts": [],
                "missing": [],
                "notice": "Provide queries, exact tool_names, server_name, or connector.",
            }
            error = "Tool search input is empty."
            return ToolResult(
                success=False,
                content=json.dumps(payload, ensure_ascii=False),
                error=error,
                model_context=f"Error: {error} {payload['notice']}",
            )

        local_tools = self._searchable_locals()
        # Exact lookups of already offered methods should point back to the
        # script, without activating another target or issuing a second ref.
        offered_methods = {}
        if normalized_tool_names and not normalized_server_name and not normalized_connector:
            if self._stable_manager is not None and script_exposure_mode is None:
                script_definitions = self._stable_manager.script_definitions()
            offered_methods = {
                _normalize(key): view for view in script_definitions
                for key in (view.name, *view.aliases)
            }
        local_index = {
            _normalize(name): tool
            for name, tool in build_tool_name_index(local_tools.values()).items()
        }
        # Fuzzy discovery is read-only. A named service needs a live schema,
        # but its caller need not wait for unrelated MCP handshakes.
        discover_plugins = normalized_connector is None and self._catalog is get_mcp_tool_catalog()
        selected_plugin = False
        if discover_plugins and (normalized_server_name or normalized_tool_names):
            from .mcp_loader import activate_deferred_plugin, plugin_tool_target

            target = normalized_server_name or plugin_tool_target(normalized_tool_names)
            if target:
                try:
                    selected_plugin = await asyncio.wait_for(
                        activate_deferred_plugin(target), self._readiness_timeout,
                    )
                except (ValueError, asyncio.TimeoutError):
                    error = "Plugin unavailable, changed, or still starting. Check its status and retry tool_search."
                    return self._named_result({}, error=error) if named else ToolResult(success=False, error=error)

        # Desktop discovery always searches already published schemas, even for
        # explicit server and connector lookups. Only legacy MCP-only consumers
        # wait for an empty starting catalog.
        mcp_ready = selected_plugin or not self._catalog.loading
        if (not mcp_ready and self._local_tools_provider is None
                and self._connector_discovery is None and not self._catalog.snapshot()):
            await self._catalog.wait_for_first_tools(self._readiness_timeout)
            mcp_ready = not self._catalog.loading

        entries = self._catalog.snapshot()
        allowed_ids, grant_error = self._connector_grants(entries)
        resolved_connector_id = (
            self._catalog.resolve_connector_id(
                normalized_connector,
                entry_filter=lambda entry: self._entry_is_allowed(entry, allowed_ids),
            )
            if normalized_connector
            else None
        )

        def entry_is_in_scope(entry) -> bool:
            if not self._entry_is_allowed(entry, allowed_ids):
                return False
            if self._stable_manager is not None and not self._stable_manager.is_discoverable(entry.tool):
                return False
            if normalized_connector and (
                resolved_connector_id is None
                or entry.connector_id != resolved_connector_id
            ):
                return False
            return normalized_server_name is None or entry.server_name == normalized_server_name

        search_input["resolved_connector_id"] = resolved_connector_id
        scoped_locals = (
            local_tools if normalized_server_name is None and normalized_connector is None else {}
        )
        hints = v2_capability_hints(scoped_locals)
        local_entries = {
            name: MCPToolEntry(
                tool_id=f"local:{name}", model_name=name, server_name="",
                description=f"{tool.description} {hints.get(name, '')}".rstrip(),
                tool=tool, generation=0, always_load=False,
            )
            for name, tool in scoped_locals.items()
        }
        mcp_entries = tuple(entry for entry in entries if entry_is_in_scope(entry))
        # A connector may still have live tools while one of its servers is restarting.
        if named and not mcp_ready and mcp_entries:
            if normalized_server_name:
                mcp_ready = True
            elif resolved_connector_id:
                mcp_ready = not self._catalog.is_connector_refreshing(resolved_connector_id)
        catalog_tool_count = len(mcp_entries) if mcp_ready else None
        missing: list[str] = []
        pending: list[str] = []
        hits: list[MCPToolEntry] = []
        script_hits = {}
        if connector_direct or server_direct:
            hits = list(mcp_entries)
        elif normalized_tool_names:
            seen_ids = set()
            for requested_name in normalized_tool_names:
                view = offered_methods.get(_normalize(requested_name))
                if view is not None:
                    script_hits[view.name] = {
                        "name": view.name, "already_active": True, "callable_function": "run_code",
                        "invocation": f"Only inside run_code: await tools.{view.name}({{...}}). "
                                      "See its JavaScript signature in the code parameter.",
                    }
                    continue
                local = local_index.get(_normalize(requested_name))
                matches = (
                    [local_entries[local.name]]
                    if local is not None and local.name in local_entries else []
                )
                matches.extend(self._catalog.lookup_exact(
                    [requested_name], server_name=normalized_server_name,
                    entry_filter=entry_is_in_scope,
                )[0])
                if not matches:
                    (missing if mcp_ready else pending).append(requested_name)
                for entry in matches:
                    if entry.tool_id not in seen_ids:
                        hits.append(entry)
                        seen_ids.add(entry.tool_id)
        else:
            hits = self._catalog.search_many(
                normalized_queries, server_name=normalized_server_name, top_k=None,
                entries=(*mcp_entries, *local_entries.values()),
                entry_filter=entry_is_in_scope,
            )
        # Keep the complete, permission-filtered match set for counts only.
        # Only selected hits can issue schemas or pull in required companions.
        matched_ids = {entry.tool_id for entry in hits} if named else set()
        if normalized_queries and not normalized_tool_names:
            hits = hits[:max(1, top_k)]
        query_matched_count = sum(not entry.tool_id.startswith("local:") for entry in hits)
        local_matched_count = len(hits) - query_matched_count + len(script_hits)
        protected_names = self._protected_names(local_tools)
        hit_ids = {entry.tool_id for entry in hits}
        companion_entries = []
        if not server_direct and not connector_direct:
            for entry in tuple(hits):
                if entry.tool_id.startswith("local:"):
                    companion = local_entries.get(_LOCAL_ACTIVATION_COMPANIONS.get(entry.model_name, ""))
                    if companion is not None and companion.tool_id not in hit_ids:
                        hit_ids.add(companion.tool_id)
                        hits.append(companion)
                        companion_entries.append(companion)
                    continue
                managed_browser = self._stable_manager is not None and entry.server_name == "playwright"
                if normalized_tool_names and not managed_browser:
                    continue
                if managed_browser and (entry.name_conflict or entry.model_name in protected_names):
                    continue
                companion_names = _ACTIVATION_COMPANIONS.get(entry.model_name, ())
                # The latest user turn can request a click even if the model
                # searches only for navigation or a snapshot in its first call.
                if (managed_browser and managed_browser_click_requested
                        and entry.model_name in {"managed_browser_navigate", "managed_browser_snapshot"}):
                    companion_names += ("managed_browser_click",)
                for companion_name in companion_names:
                    companions, _ = self._catalog.lookup_exact(
                        [companion_name],
                        server_name=entry.server_name,
                        entry_filter=entry_is_in_scope,
                    )
                    for companion in companions:
                        if companion.tool_id in hit_ids:
                            continue
                        hit_ids.add(companion.tool_id)
                        hits.append(companion)
                        companion_entries.append(companion)
        activated_results = list(script_hits.values())
        summaries = []
        activated_mcp_tools = []
        conflicts = []
        local_activated_count = len(script_hits)
        omitted_count = 0
        oversized_count = 0
        entry_chars = 0
        for entry in hits:
            local = entry.tool_id.startswith("local:")
            if not local and (entry.name_conflict or entry.model_name == TOOL_SEARCH_NAME
                              or entry.model_name in protected_names):
                conflicts.append({
                    "tool_id": entry.tool_id, "name": entry.model_name,
                    "server_name": entry.server_name,
                    "error": ("reserved deferred-search tool name" if entry.model_name == TOOL_SEARCH_NAME
                              else "conflicts with stable core tool" if entry.model_name in protected_names
                              else "duplicate model-facing tool name"),
                })
                continue
            if named:
                item = {"name": entry.model_name, "description": entry.tool.description}
                # Use the public search scope, without echoing an explicit filter
                # or exposing a connector's underlying MCP routing as its identity.
                if entry.connector_id is not None:
                    if not normalized_connector:
                        item["connector"] = entry.connector_id
                elif not local and not normalized_server_name:
                    item["server_name"] = entry.server_name
                if len(activated_results) >= _NAMED_SCHEMA_LIMIT:
                    summaries.append(item)
                    continue
            elif local:
                already_active = self._activated_local.get(entry.model_name) is entry.tool
                item = {"name": entry.model_name, "source": "local",
                        "description": entry.tool.description, "already_active": already_active}
            else:
                previous = self._activated.get(entry.tool_id)
                already_active = previous is not None and previous.generation == entry.generation
                item = {"name": entry.model_name, "server_name": entry.server_name,
                        "connector_id": entry.connector_id, "connector_name": entry.connector_name,
                        "remote_name": entry.remote_name, "description": entry.tool.description,
                        "already_active": already_active}
            if self._stable_manager is not None:
                placeholder = None if self._stable_manager.by_name else "tool:v1:" + "x" * 32
                preview = {**item, **self._stable_manager.call_description(
                    placeholder, entry.tool.to_schema()["input_schema"], entry.tool,
                )}
                size = len(json.dumps(preview, ensure_ascii=False)) + 2
                if size > _DISCOVERY_ENTRY_BUDGET_CHARS:
                    oversized_count += 1
                    continue
                if entry_chars + size > _DISCOVERY_ENTRY_BUDGET_CHARS:
                    omitted_count += 1
                    if named:
                        summaries.append(item)
                    continue
                entry_chars += size
                ref, details = self._stable_manager._describe(entry.tool, entry.generation)
                item.update(details)
                canonical = self._stable_manager._canonical_descriptor(item)
                self._stable_manager._pending_search_descriptors.setdefault(ref, set()).add(canonical)
                if self._stable_manager.by_name and _issued is not None:
                    _issued[canonical] = ref
            elif instruction := _script_invocation(entry.tool, script_exposure_mode, routed=False):
                item.update(instruction)
            if local:
                self._activated_local[entry.model_name] = entry.tool
                local_activated_count += 1
            else:
                self._activated[entry.tool_id] = ActivatedMCPTool(
                    tool_id=entry.tool_id, model_name=entry.model_name, generation=entry.generation,
                )
                if getattr(entry.tool, "mcp_server_instructions", ""):
                    activated_mcp_tools.append(entry.tool)
            activated_results.append(item)
        payload = {
            "activated": activated_results,
            "conflicts": conflicts,
            "missing": missing,
            "notice": "No matching tools found.",
        }
        if self._stable_manager is not None:
            payload["omitted_for_size_count"] = omitted_count
            payload["oversized_schema_count"] = oversized_count
        if not named:
            # Older sessions still consume activation counters and per-hit catalogs.
            payload.update(
                search_input,
                success=not conflicts or bool(activated_results),
                catalog_tool_count=catalog_tool_count,
                matched_count=query_matched_count,
                companion_count=len(companion_entries),
                activated_count=len(activated_results) - local_activated_count,
            )
            if self._local_tools_provider is not None:
                payload.update(
                    local_tool_count=len(scoped_locals),
                    local_matched_count=local_matched_count,
                    local_activated_count=local_activated_count,
                    mcp_state="ready" if mcp_ready else "loading",
                )
            if oversized_count or omitted_count:
                payload["notice"] = (
                    "Some complete tool schemas were omitted due to the size limit. "
                    "Search exact tool_names or use a smaller top_k; an individually oversized schema cannot be delivered."
                )
            elif any(item.get("callable_function") == "run_code" for item in activated_results):
                payload["notice"] = (
                    "Next step: follow each hit's invocation. Script-only tools require run_code."
                    if self._stable_manager is not None else
                    "Next step: use the listed run_code methods for script-only hits. Call other hits directly."
                )
            elif activated_results:
                payload["notice"] = (
                    discovery_guidance(2).strip() if self._stable_manager is not None else
                    f"Activated {len(activated_results)} returned or required companion "
                    "tool(s) for this session. Only these hits, their protocol-required "
                    "companions, and explicit eager tools are callable by their real name "
                    "on the next step; other catalog tools are not activated by these hits."
                )
            elif conflicts:
                payload["notice"] = "Matching tools have conflicting model-facing names."
            elif normalized_tool_names:
                payload["notice"] = "No exact MCP tools found for the requested tool_names."
            else:
                payload["notice"] = "No matching MCP tools found."
        if self._stable_manager is not None:
            # Echoed query and diagnostic metadata must not defeat the result budget.
            for key in ("server_name", "connector", "resolved_connector_id"):
                if isinstance(payload.get(key), str):
                    payload[key] = payload[key][:256]
            for key in (("conflicts",) if named else ("queries", "tool_names", "missing", "conflicts")):
                values = payload.get(key)
                if not isinstance(values, list):
                    continue
                payload[f"{key}_total"] = len(values)
                payload[key] = [
                    {k: v[:256] if isinstance(v, str) else v for k, v in item.items()}
                    if isinstance(item, dict) else item[:256] if isinstance(item, str) else item
                    for item in values[:12]
                ]
        connector_receipt = None
        need_candidates = not named or not activated_results
        if (need_candidates and self._connector_discovery is not None and not grant_error
                and normalized_server_name is None and not normalized_tool_names):
            connector_receipt = self._connector_discovery.augment(
                payload, queries=normalized_queries, connector=normalized_connector,
                exact_request=connector_direct,
                live_mcp_ids=allowed_ids or frozenset(),
            )
        user_mcp_statuses = (
            self._matching_user_mcp_statuses(
                queries=normalized_queries,
                server_name=normalized_server_name,
            )
            if need_candidates and normalized_connector is None and not normalized_tool_names
            else []
        )
        has_actionable_user_mcp_statuses = any(
            item.get("status") != "connecting" for item in user_mcp_statuses
        )
        if user_mcp_statuses:
            payload["mcp_server_statuses"] = user_mcp_statuses
            if not conflicts and (mcp_ready or has_actionable_user_mcp_statuses):
                payload["success"] = True
            if not activated_results and not payload.get("connector_candidates"):
                payload["notice"] = (
                    "Matching custom MCP server(s) are not ready (unauthorized, authorizing, "
                    "connection failed, or disabled), so their tools are unavailable. Report the "
                    "status to the user and guide them to authorize, retry, or enable the server "
                    "in MCP settings."
                    if has_actionable_user_mcp_statuses
                    else "Matching custom MCP server(s) are still connecting. "
                    "Retry tool_search shortly after connection completes."
                )
            if not mcp_ready and has_actionable_user_mcp_statuses:
                payload["state"] = "partial_catalog_loading"
                payload["notice"] = (
                    f"{payload['notice']} Other MCP servers are still loading; retry "
                    "tool_search after the runtime readiness update if you need other tools."
                )
        if (need_candidates and discover_plugins and normalized_queries
                and not normalized_server_name and not normalized_tool_names):
            candidates = self._plugin_candidates(normalized_queries)
            if candidates:
                payload["plugin_candidates"] = candidates
                payload["plugin_notice"] = (
                    "These plugins are idle. Use tool_search with server_name to start one and get live tools."
                )
                if not conflicts and not activated_results:
                    payload["notice"] = payload["plugin_notice"]
        has_candidates = bool(payload.get("connector_candidates") or payload.get("plugin_candidates"))
        if (not mcp_ready and not has_candidates and not has_actionable_user_mcp_statuses
                and not (named and normalized_tool_names and not pending)):
            payload.update(
                success=bool(activated_results),
                state="partial_catalog_loading" if activated_results else "catalog_loading",
                pending_tool_names=([name[:256] for name in pending[:12]]
                                    if self._stable_manager is not None and not named else pending),
                notice=(
                    f"{payload['notice']} Other MCP servers are still loading."
                    if activated_results else
                    "The MCP catalog is still loading. Retry after the runtime readiness update."
                ),
            )
            if not activated_results and not named:
                error = "MCP catalog is still loading; retry tool_search shortly."
                return ToolResult(
                    success=False, content=json.dumps(payload, ensure_ascii=False),
                    error=error, model_context=f"Error: {error}",
                )
        if grant_error and not activated_results and not has_candidates and not user_mcp_statuses:
            payload["notice"] = grant_error
        if not named:
            self._add_tool_catalogs(payload, protected_names, allowed_ids)
        if activated_mcp_tools:
            max_chars = _DISCOVERY_ENTRY_BUDGET_CHARS - entry_chars
            if self._stable_manager is None:
                # Keep optional guidance from turning an inline v1 result into a file reference.
                max_chars = DEFAULT_MAX_RESULT_SIZE_CHARS - len(json.dumps(payload, ensure_ascii=False))
            instructions = _server_instructions_payload(
                activated_mcp_tools, self._seen_server_instructions, max_chars=max_chars,
            )
            payload.update(instructions)
            self._seen_server_instructions.update(
                (note["server_name"], note["instructions"])
                for note in instructions.get(_SERVER_INSTRUCTIONS_FIELD, [])
            )
        if named:
            if summaries:
                # Use spare schema space, with room for a short catalog even
                # when a single definition takes almost the entire budget.
                remaining = _DISCOVERY_ENTRY_BUDGET_CHARS - entry_chars
                payload["summaries"] = _bounded_summaries(summaries, max(remaining, _TOOL_CATALOG_BUDGET_CHARS))
                payload["omitted_summaries"] = len(summaries) - len(payload["summaries"])
            matched_ids.update(entry.tool_id for entry in companion_entries)
            single_local = len(normalized_tool_names) == len(matched_ids) == local_activated_count == 1
            return self._named_result(
                payload, total=None if single_local else len(matched_ids), receipt=connector_receipt,
            )
        conflict_error = None
        if conflicts and not activated_results and not has_candidates and not has_actionable_user_mcp_statuses:
            reported = payload["conflicts"]
            details = "\n".join(
                f"- {item['name']!r} on server {item['server_name']!r} ({item['error']})"
                for item in reported
            )
            conflict_error = f"MCP tool name conflict. These tools could not be activated.\n{details}"
            if len(reported) < len(conflicts):
                conflict_error += f"\nShowing {len(reported)} of {len(conflicts)} conflicts."
        return ToolResult(
            success=conflict_error is None,
            content=json.dumps(payload, ensure_ascii=False),
            error=conflict_error,
            model_context=f"Error: {conflict_error}" if conflict_error else None,
            raw_output=connector_receipt,
        )


class MCPToolExposureManager:
    """Build one step's visible tool set from a session activation store."""

    def __init__(
        self,
        catalog: MCPToolCatalog,
        activated: OrderedDict[str, ActivatedMCPTool],
        *,
        activated_local_tools: OrderedDict[str, Tool] | None = None,
        deferred_local_names_provider: Callable[[], frozenset[str]] | None = None,
        deferred_mcp: bool = True,
        allowed_connector_ids_provider: Callable[[], frozenset[str]] | None = None,
        require_local_tools: Callable[[Iterable[str]], None] | None = None,
    ) -> None:
        self._catalog = catalog
        self._require_local_tools = require_local_tools
        self._activated = activated
        self._activated_local = (
            activated_local_tools if activated_local_tools is not None else OrderedDict()
        )
        self._deferred_local_names_provider = deferred_local_names_provider
        self._deferred_mcp = deferred_mcp
        self._allowed_connector_ids_provider = allowed_connector_ids_provider
        self.stable_prefix = False
        self.interface_version = 1
        self._issued_search_calls: dict[str, dict[str, str]] = {}
        self._bootstrap_refs: dict[str, str] = {}
        self._stable_direct: dict[str, tuple[Tool, ToolDefinitionView]] | None = None
        self._stable_refs: dict[str, tuple[Tool, ToolDefinitionView, int | None]] = {}
        self._native_refs: tuple[str, ...] = ()
        self._search_refs: set[str] = set()
        self._pending_search_descriptors: dict[str, set[str]] = {}
        self._search_result_calls: dict[str, set[tuple[str, str]]] = {}
        self._search_tool: ToolSearchTool | None = None
        self._stable_candidates: dict[str, Tool] = {}
        self._live_candidates: Callable[[], Mapping[str, Tool]] = lambda: self._stable_candidates
        self._stable_visibility: Callable[[Tool], bool] | None = None
        self._bootstrap_acked: set[str] = set()
        self._last_catalog: str | None = None
        self._bootstrap_issued: set[str] = set()
        self._scope_parent: MCPToolExposureManager | None = None
        self._scope_upstreams: dict[str, Tool] = {}
        self._scope_local_tools: dict[str, Tool] = {}
        self._direct_generations: dict[str, int] = {}
        self.model_tool_filter: Callable[[Tool], bool] | None = None

    def is_model_tool_allowed(self, tool: Tool) -> bool:
        """Model-facing policy, separate from internal backend/connector authority."""
        return mcp_tool_allows(tool, "model") and (
            self.model_tool_filter is None or self.model_tool_filter(tool)
        )

    def for_inherited_tools(
        self, child_tools: dict[str, Tool], *, child_local_tools: tuple[Tool, ...] = (),
    ) -> MCPToolExposureManager:
        """Freeze inherited capabilities and explicitly supplied child-local tools."""
        from .engine.contracts import ToolDefinitionView

        allowed = self.inherited_tools(dict(self._live_candidates()))
        scoped = MCPToolExposureManager(
            self._catalog, OrderedDict(), deferred_mcp=self._deferred_mcp,
            allowed_connector_ids_provider=self._allowed_connector_ids_provider,
        )
        scoped.stable_prefix = True
        scoped.interface_version = self.interface_version
        scoped._scope_parent = self
        scoped._stable_direct = {}
        local = {tool.name: tool for tool in child_local_tools}
        for name, tool in child_tools.items():
            if name in {TOOL_SEARCH_NAME, "call_tool"}:
                continue
            if local.get(name) is tool:
                scoped._scope_local_tools[name] = tool
                scoped._stable_direct[name] = (tool, ToolDefinitionView.from_tool(tool))
                continue
            upstream = allowed.get(name)
            if upstream is None:
                continue
            scoped._scope_upstreams[name] = upstream
            scoped._stable_direct[name] = (tool, ToolDefinitionView.from_tool(tool))
            if getattr(upstream, "mcp_tool_id", None) is not None:
                entry = self._catalog.get_by_model_name(name)
                scoped._direct_generations[name] = entry.generation if entry is not None and entry.tool is upstream else -1
        return scoped

    def require_local_tools(self, names: Iterable[str]) -> None:
        """Make discoverable local tools direct for the rest of the session."""
        names = tuple(names)
        if names and self._require_local_tools is not None:
            self._require_local_tools(names)

    def bind_search_tool(self, search_tool: ToolSearchTool) -> None:
        self._search_tool = search_tool

    @property
    def by_name(self) -> bool:
        return self.interface_version == 3

    def enable_stable_prefix(self, search_tool: ToolSearchTool, *, version: int = 2) -> None:
        if version not in (2, 3):
            raise ValueError("unsupported stable tool interface version")
        self.interface_version = version
        self.stable_prefix = True
        self.bind_search_tool(search_tool)
        search_tool._stable_manager = self
        # Do not persist only a truncated description while issuing its reference.
        search_tool.max_result_size_chars = float("inf")
        search_tool._local_tools_provider = lambda: tuple(self._stable_candidates.values())

    def is_discoverable(self, tool: Tool) -> bool:
        return (tool.name not in {"tool_search", "call_tool"}
                and self.is_model_tool_allowed(tool)
                and tool.name not in (self._stable_direct or {})
                and (self._stable_visibility is None or self._stable_visibility(tool)))

    def _script_mode(self) -> str | None:
        runner = self._live_candidates().get("run_code")
        if (runner is None or not self.is_model_tool_allowed(runner)
                or (self._stable_visibility is not None and not self._stable_visibility(runner))):
            return None
        from .run_code import RunCodeTool
        return runner.exposure_mode if type(runner) is RunCodeTool else None

    def script_definitions(self) -> tuple[ToolDefinitionView, ...]:
        """Support exact lookup outside an engine invocation, e.g. agent-side discovery."""
        mode = self._script_mode()
        if mode not in {"hide_all_eligible", "hide_readonly"}:
            return ()
        from .engine.nested import script_route

        return tuple(
            view for name, (tool, view) in (self._stable_direct or {}).items()
            if self.is_current_target(name, tool) and self.is_model_tool_allowed(tool)
            and (self._stable_visibility is None or self._stable_visibility(tool))
            and script_route(tool, mode, routed=False)
        )

    def call_description(self, ref: str | None, parameters: dict, tool: Tool) -> dict:
        # Budget previews, search results and bootstrap descriptors must agree
        # before the exact issued payload is recorded for acknowledgment.
        return _tool_call_description(ref, parameters, tool=tool, mode=self._script_mode(), by_name=self.by_name)

    def _describe(self, tool: Tool, generation: int | None) -> tuple[str, dict]:
        from .engine.contracts import ToolDefinitionView
        definition = ToolDefinitionView.from_tool(tool)
        # Reuse a ref only while both the object and definition remain current.
        for ref, (old_tool, old_definition, old_generation) in self._stable_refs.items():
            if old_tool is tool and old_generation == generation and old_definition.description == tool.description and old_definition.matches_target(tool):
                break
        else:
            ref = str(len(self._stable_refs)) if self.by_name else "tool:v1:" + secrets.token_urlsafe(24)
            self._stable_refs[ref] = (tool, definition, generation)
        return ref, self.call_description(None if self.by_name else ref, definition.to_schema()["input_schema"], tool)

    @staticmethod
    def _canonical_descriptor(item: dict) -> str:
        return json.dumps(item, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)

    def record_search_result(self, call_id: str, content: str) -> None:
        """Bind descriptors to a tool-search call committed by the engine."""
        if not call_id:
            return
        if self._search_tool is not None and self._search_tool._connector_discovery is not None:
            self._search_tool._connector_discovery.record_result(call_id, content)
        issued = self._issued_search_calls.pop(call_id, {})
        self._search_result_calls[call_id] = self._matching_search_descriptors(content, issued)

    def _matching_search_descriptors(self, content: str, issued: dict[str, str]) -> set[tuple[str, str]]:
        # Names alone cannot distinguish a new target with an identical schema.
        # Match only bindings actually produced by this invocation.
        def unique_pairs(pairs):
            output = {}
            for key, value in pairs:
                if key in output:
                    raise ValueError("duplicate key")
                output[key] = value
            return output
        try:
            payload = json.loads(content, object_pairs_hook=unique_pairs,
                                 parse_constant=lambda _: (_ for _ in ()).throw(ValueError("invalid constant")))
            items = payload.get("tools" if self.by_name else "activated") if isinstance(payload, dict) else None
            if not isinstance(items, list):
                return set()
            matched = set()
            for item in items:
                if not isinstance(item, dict):
                    continue
                canonical = self._canonical_descriptor(item)
                ref = issued.get(canonical) if self.by_name else item.get("tool_ref")
                if isinstance(ref, str) and canonical in self._pending_search_descriptors.get(ref, ()):
                    matched.add((ref, canonical))
            return matched
        except (TypeError, ValueError, RecursionError):
            return set()

    def _delivered_descriptors(self, message: Message) -> set[tuple[str, str]]:
        issued = self._search_result_calls.get(message.tool_call_id)
        if not issued:
            return set()
        return self._matching_search_descriptors(message.content, {text: ref for ref, text in issued}) & issued

    def acknowledge_search_results(self, messages: Iterable[Message]) -> None:
        """Acknowledge complete issued descriptions in final projected tool messages.

        Only call IDs recorded when an actual search result was committed qualify.
        Already-prepared request snapshots are immutable and gain no new refs.
        """
        messages = tuple(messages)
        if self._search_tool is not None:
            self._search_tool._seen_server_instructions = _visible_server_instruction_keys(messages)
        if not self.stable_prefix:
            return
        if self._search_tool is not None and self._search_tool._connector_discovery is not None:
            self._search_tool._connector_discovery.acknowledge(messages)
        visible_catalogs: set[str] = set()
        for message in messages:
            if (getattr(message, "role", None) != "tool"
                    or getattr(message, "name", None) != TOOL_SEARCH_NAME
                    or not isinstance(getattr(message, "content", None), str)):
                continue
            matched = self._delivered_descriptors(message)
            for ref, _ in matched:
                self._search_refs.add(ref)
            if matched and not self.by_name:
                payload = json.loads(message.content)
                for catalog_field in ("connector_catalogs", "server_catalogs"):
                    catalogs = payload.get(catalog_field, [])
                    if isinstance(catalogs, list):
                        visible_catalogs.update(
                            json.dumps(group, ensure_ascii=False, sort_keys=True)
                            for group in catalogs if isinstance(group, dict)
                        )
        if self._search_tool is not None:
            delivered = self._search_tool._delivered_tool_catalogs
            # If compaction or projection removed a receipt, the next matching
            # search may return its catalog again. Do not restore it eagerly.
            for group_key, (_, receipt) in tuple(delivered.items()):
                if receipt not in visible_catalogs:
                    del delivered[group_key]

    def resolve_internal_mcp(self, name: str, server: str) -> tuple[Tool, int] | None:
        """Resolve a backend within this session, independently of model discovery."""
        if self._scope_parent is not None:
            return None
        if self._deferred_mcp:
            entry = self._catalog.get_by_model_name(name)
            if entry and entry.server_name == server and not entry.name_conflict and self._entry_is_allowed(entry):
                return entry.tool, entry.generation
        else:
            tool = self._live_candidates().get(name)
            if (getattr(tool, "mcp_tool_id", None) and tool.server_name == server
                    and mcp_tool_allows(tool, "model")
                    and self._connector_is_allowed(getattr(tool, "mcp_connector_id", None))):
                return tool, tool.mcp_generation
        return None

    def is_current_target(self, name: str, tool: Tool) -> bool:
        if self._scope_parent is not None:
            if name in self._scope_local_tools:
                return self._scope_local_tools[name] is tool and self._live_candidates().get(name) is tool
            upstream = self._scope_upstreams.get(name)
            return (self._live_candidates().get(name) is tool and upstream is not None
                    and self._scope_parent.is_model_tool_allowed(upstream)
                    and self._scope_parent.is_current_target(name, upstream))
        if getattr(tool, "mcp_tool_id", None) is not None:
            current = self._catalog.get_by_model_name(name)
            return current is not None and current.tool is tool and self._entry_is_allowed(current)
        live = self._live_candidates()
        if name == "plugin_delegate" and name not in live:
            parent = live.get("sub_agent")
            return (getattr(parent, "plugin_delegate", None) is tool and self.is_model_tool_allowed(parent)
                    and ("sub_agent" in (self._stable_direct or {}) or self._stable_candidates.get(name) is tool))
        return live.get(name) is tool

    def _bootstrap_candidates(
        self, entries: tuple[MCPToolEntry, ...], native_names: frozenset[str] = frozenset(),
    ) -> Iterable[tuple[str, Tool, int]]:
        from .local_tool_exposure import DISCOVERABLE_LOCAL_NAMES

        if self._deferred_local_names_provider is not None:
            deferred = self._deferred_local_names_provider()
            for name, tool in self._stable_candidates.items():
                # JSONL queries always use explicit search in v2, including inside Skills.
                # A plugin can enable background delegation mid-turn. Deliver the
                # current wait/read/cancel schema in history, keeping the prefix stable.
                required = name in DISCOVERABLE_LOCAL_NAMES and name not in deferred
                if (name == "query_jsonl" or not (required or getattr(tool, "turn_scoped_schema", False))
                        or getattr(tool, "mcp_tool_id", None) is not None
                        or not self.is_discoverable(tool) or not self.is_current_target(name, tool)):
                    continue
                yield name, tool, 0
        for entry in entries:
            if ((entry.model_name not in native_names and not self._is_eager_entry(entry)) or entry.name_conflict
                    or not self._entry_is_allowed(entry) or not self.is_discoverable(entry.tool)):
                continue
            yield entry.model_name, entry.tool, entry.generation

    def _bootstrap_batch(
        self, entries: tuple[MCPToolEntry, ...], visible: set[str] | None = None,
        seen_instructions: set[tuple[str, str]] | None = None,
        native_names: frozenset[str] = frozenset(),
    ) -> tuple[list[Tool], list[str]]:
        """Use the same queue for the initial preview and actual delivery.

        Without a history, price the payload with a same-length placeholder.
        Only actual delivery may issue references or change acknowledgments.
        """
        selected = []
        pending = []
        remaining = _DISCOVERY_ENTRY_BUDGET_CHARS - 1024
        omitted = 0

        def queue(text: str) -> bool:
            nonlocal remaining, omitted
            if visible is not None and text in visible:
                return True
            if len(text) > remaining:
                omitted += 1
                return False
            remaining -= len(text)
            if visible is not None:
                pending.append(text)
            return True

        placeholder = None if self.by_name else "tool:v1:" + "x" * 32
        for name, tool, generation in self._bootstrap_candidates(entries, native_names):
            if name in native_names:
                selected.append(tool)
                continue
            details = self.call_description(placeholder, tool.to_schema()["input_schema"], tool)
            text = json.dumps({"name": name, "description": tool.description, **details}, ensure_ascii=False)
            if len(text) > _DISCOVERY_ENTRY_BUDGET_CHARS:
                queue(json.dumps({
                    "name": name[:256],
                    "error": "Tool schema exceeds the discovery size limit and cannot be delivered.",
                }, ensure_ascii=False))
                continue
            if visible is not None:
                ref, details = self._describe(tool, generation)
                text = json.dumps({"name": name, "description": tool.description, **details}, ensure_ascii=False)
                if self._bootstrap_refs.get(text) != ref:
                    # A replacement can have exactly the same model-facing description.
                    self._bootstrap_acked.discard(text)
                    visible.discard(text)
                    self._bootstrap_refs[text] = ref
            if queue(text):
                selected.append(tool)

        if visible is None:
            return selected, pending
        instructions = _server_instructions_payload(
            (tool for tool in selected if getattr(tool, "mcp_tool_id", None) is not None),
            seen_instructions or set(), max_chars=remaining,
        )
        if instructions:
            queue(json.dumps(instructions, ensure_ascii=False))
        if omitted:
            notice = json.dumps({"error": "Some tool descriptions were omitted due to the bootstrap size limit. Search exact tool_names to obtain individual schemas.", "omitted_count": omitted}, ensure_ascii=False)
            if notice not in visible:
                pending.append(notice)
        return selected, pending

    def bootstrap_tools(self) -> Iterable[Tool]:
        """Preview the initial inventory without issuing refs or acknowledging delivery."""
        if not self.stable_prefix or self._scope_parent is not None:
            return
        selected, _ = self._bootstrap_batch(self._catalog.snapshot())
        for tool in selected:
            if not getattr(tool, "turn_scoped_schema", False):
                yield tool

    def pending_bootstrap_descriptions(
        self,
        visible_history: Iterable[Message] | None = None,
        *,
        offered_tools: Iterable[Tool] = (),
        native_names: frozenset[str] = frozenset(),
        preview: bool = False,
    ) -> tuple[str, ...]:
        if self._scope_parent is not None:
            return ()
        if visible_history is not None:
            visible_history = tuple(visible_history)
        visible = (self._bootstrap_acked if visible_history is None else {
            message.content for message in visible_history
            if getattr(message, "role", None) == "user"
            and getattr(message, "source", None) == "runtime"
            and getattr(message, "name", None) == "tool_descriptions"
            and isinstance(getattr(message, "content", None), str)
        })
        if visible_history is not None and not preview:
            self._bootstrap_acked.intersection_update(visible)
        seen_instructions = (
            _visible_server_instruction_keys(visible_history) if visible_history is not None
            else {key for text in visible for key in _server_instruction_keys(text)}
        )
        if not self.stable_prefix:
            instructions = _server_instructions_payload(
                (tool for tool in offered_tools
                 if not self._deferred_mcp or getattr(tool, "mcp_always_load", False)),
                seen_instructions, max_chars=_SERVER_INSTRUCTIONS_BUDGET_CHARS,
            )
            return (json.dumps(instructions, ensure_ascii=False),) if instructions else ()

        entries = self._catalog.snapshot()
        selected, pending = self._bootstrap_batch(entries, visible, seen_instructions, native_names)
        described = {tool.name for tool in selected}
        self._bootstrap_issued.update(pending)
        if self.by_name and self._search_tool is not None:
            # A → B → A must publish A again even if both snapshots remain in history.
            previous = self._last_catalog if visible_history is None else next((
                m.content for m in reversed(visible_history)
                if m.role == "user" and m.source == "runtime" and m.name == "tool_descriptions"
                and is_tool_catalog(m.content)
            ), None)
            host_status = next((
                m.host_connector_status for m in reversed(visible_history or ())
                if m.role == "user" and m.host_connector_status
            ), None)
            current = self._search_tool.catalog_description(
                entries, described, previous, host_status, native_names=native_names,
            )
            # An explicit compaction snapshot replaces the entire retained
            # catalog history, even if its last entry already has these counts.
            if current and (current != previous or (preview and native_names)):
                pending.append(current)
        return tuple(pending)

    def delivered_refs(self) -> set[str]:
        return self._search_refs | set(self._native_refs) | {
            self._bootstrap_refs[text] for text in self._bootstrap_acked if text in self._bootstrap_refs
        }

    def native_definitions(self, routed: Mapping[str, ToolDefinitionView]) -> tuple[ToolDefinitionView, ...]:
        """Keep only the exact bindings still allowed in this request, in committed order."""
        definitions = []
        for ref in self._native_refs:
            tool, definition, _ = self._stable_refs[ref]
            if routed.get(tool.name) is definition and self.is_discoverable(tool):
                definitions.append(definition)
        return tuple(definitions)

    def compaction_candidates(self, prepared: PreparedTools) -> Iterable[tuple[str, ToolDefinitionView]]:
        """Append in discovery order, never in the iteration order of the delivery set."""
        offered = {definition.name for definition in prepared.definitions}
        for ref, (tool, definition, _) in self._stable_refs.items():
            if (tool.name not in offered and tool.name not in prepared.script_routes
                    and prepared.routed_definitions.get(tool.name) is definition
                    and self.is_discoverable(tool) and not getattr(tool, "turn_scoped_schema", False)
                    and prepared.validate_routed_call(tool.name) is None):
                yield ref, definition

    def commit_native_tools(self, refs: tuple[str, ...]) -> None:
        self._native_refs += refs

    def ack_bootstrap_descriptions(self, descriptions: Iterable[str]) -> None:
        for text in descriptions:
            if is_tool_catalog(text):
                self._last_catalog = text
            elif text in self._bootstrap_issued:
                self._bootstrap_acked.add(text)

    def restore_compacted_descriptions(
        self, messages: list[Message], *, names: Iterable[str] | None = None,
    ) -> list[Message]:
        """Replay acknowledged, still-valid discoveries without issuing new refs."""
        from ..schema import Message

        visible: set[str] = set()
        for message in messages:
            if not isinstance(message.content, str):
                continue
            if message.role == "tool" and message.name == TOOL_SEARCH_NAME:
                visible.update(text for _, text in self._delivered_descriptors(message))
            elif message.role == "user" and message.source == "runtime" and message.name == "tool_descriptions":
                visible.add(message.content)
        restored = list(messages)
        for ref, (tool, definition, generation) in self._stable_refs.items():
            mcp_generation = generation if getattr(tool, "mcp_tool_id", None) is not None else None
            if names is not None and tool.name not in names:
                continue
            if (ref not in self._search_refs or not self.is_current_target(tool.name, tool)
                    or not self.is_discoverable(tool) or not definition.matches_target(tool)
                    or definition.description != tool.description
                    or self.validate_call(tool.name, mcp_generation, tool) is not None):
                continue
            descriptions = self._pending_search_descriptors.get(ref, ())
            if any(text in visible for text in descriptions):
                continue
            # Search may have returned the same ref more than once. Deliver
            # one complete, deterministic descriptor, not all search receipts.
            if descriptions:
                restored.append(Message(role="user", source="runtime", name="tool_descriptions",
                                        runtime_kind="tool_descriptions", compaction_node="appended",
                                        content=min(descriptions)))
        return restored

    def _is_eager_entry(self, entry: MCPToolEntry) -> bool:
        # The managed browser stays searchable in v2 after its MCP handshake.
        return entry.always_load and not (self.stable_prefix and entry.server_name == "playwright")

    def _entry_is_allowed(self, entry) -> bool:
        return (not self._catalog.is_server_refreshing(entry.server_name)
                and mcp_tool_allows(entry.tool, "model") and self._connector_is_allowed(entry.connector_id))

    def _connector_is_allowed(self, connector_id: str | None) -> bool:
        if connector_id is None:
            return True
        if self._allowed_connector_ids_provider is None:
            return True
        return connector_id in self._allowed_connector_ids_provider()

    def activate_server(self, server_name: str) -> int:
        """Activate every currently discovered tool owned by one MCP server.

        This is a host-facing capability for opt-in integrations that own a
        whole MCP server (for example a CUA plugin). It changes only the
        session activation map; normal name/conflict/permission checks still
        run when the next tool exposure is prepared.
        """
        activated = 0
        for entry in self._catalog.snapshot():
            if (
                entry.server_name != server_name
                or entry.name_conflict
                or entry.model_name == TOOL_SEARCH_NAME
                or not self._entry_is_allowed(entry)
            ):
                continue
            previous = self._activated.get(entry.tool_id)
            if previous is not None and previous.generation == entry.generation:
                continue
            self._activated[entry.tool_id] = ActivatedMCPTool(
                tool_id=entry.tool_id,
                model_name=entry.model_name,
                generation=entry.generation,
            )
            activated += 1
        return activated

    def prepare_tools(self, candidates: list[Tool]) -> ToolExposure:
        if self._scope_parent is not None:
            available = {tool.name: tool for tool in candidates}
            scoped = [tool for name, (tool, _) in self._stable_direct.items()
                      if available.get(name) is tool and self.is_current_target(name, tool)]
            return ToolExposure(scoped, frozenset(tool.name for tool in scoped),
                                {name: generation for name, generation in self._direct_generations.items()
                                 if name in {tool.name for tool in scoped}})
        # ``candidates`` is the session's stable core-tool registry. Ordinary
        # MCP tools live only in the process catalog and are appended here
        # after an explicit activation (or alwaysLoad). Keeping the two stores
        # separate makes it impossible for a loaded MCP schema to leak into a
        # provider request merely because it was connected successfully.
        visible: OrderedDict[str, Tool] = OrderedDict()
        generations: dict[str, int] = {}
        local_tools = {
            tool.name: tool for tool in candidates
            if getattr(tool, "mcp_tool_id", None) is None
        }
        protected_names = frozenset(build_tool_name_index(local_tools.values()))
        deferred_names = (
            self._deferred_local_names_provider()
            if self._deferred_local_names_provider is not None else frozenset()
        )
        for name, target in tuple(self._activated_local.items()):
            if local_tools.get(name) is not target:
                self._activated_local.pop(name, None)
        for tool in candidates:
            if getattr(tool, "mcp_tool_id", None) is not None:
                if mcp_tool_allows(tool, "model") and not self._deferred_mcp and self._connector_is_allowed(
                    getattr(tool, "mcp_connector_id", None)
                ):
                    visible[tool.name] = tool
                    generation = getattr(tool, "mcp_generation", None)
                    if isinstance(generation, int):
                        generations[tool.name] = generation
            elif tool.name not in deferred_names or self._activated_local.get(tool.name) is tool:
                visible[tool.name] = tool

        for entry in self._catalog.snapshot() if self._deferred_mcp else ():
            if not self._entry_is_allowed(entry):
                continue
            if (
                entry.name_conflict
                or entry.model_name == TOOL_SEARCH_NAME
                or entry.model_name in protected_names
            ):
                continue
            activation = self._activated.get(entry.tool_id)
            activated = activation is not None and activation.generation == entry.generation
            if not self._is_eager_entry(entry) and not activated:
                continue
            visible[entry.model_name] = entry.tool
            generations[entry.model_name] = entry.generation
        tools = [tool for tool in visible.values() if self.is_model_tool_allowed(tool)]
        names = frozenset(tool.name for tool in tools)
        return ToolExposure(tools, names, {name: value for name, value in generations.items() if name in names})

    def inherited_tools(self, tool_map: dict[str, Tool]) -> dict[str, Tool]:
        """Retain allowed local capabilities and only activated/eager remote tools."""
        exposure = self.prepare_tools(list(tool_map.values()))
        if self._scope_parent is not None:
            return {tool.name: tool for tool in exposure.tools}
        return {
            tool.name: tool
            for tool in [*tool_map.values(), *exposure.tools]
            if tool.name not in {TOOL_SEARCH_NAME, "call_tool"} and (
                tool.name in exposure.offered_names
                or (getattr(tool, "mcp_tool_id", None) is None and self.is_model_tool_allowed(tool))
            )
        }

    def validate_call(
        self,
        name: str,
        offered_generation: int | None,
        target_tool: Tool | None = None,
    ) -> str | None:
        target = target_tool
        if target is None:
            entry = self._catalog.get_by_model_name(name)
            target = entry.tool if entry is not None else self._live_candidates().get(name)
        if target is not None and not self.is_model_tool_allowed(target):
            return f"Tool '{name}' is not available to the model in this session."
        if self._scope_parent is not None:
            if name in self._scope_local_tools:
                if target_tool is not None and self.is_current_target(name, target_tool):
                    return None
                return f"Tool '{name}' is no longer available to this child."
            upstream = self._scope_upstreams.get(name)
            if upstream is None or not self._scope_parent.is_current_target(name, upstream):
                return f"Tool '{name}' is no longer available to this child."
            return self._scope_parent.validate_call(name, offered_generation, upstream)
        candidate = target_tool
        if candidate is None:
            entry = self._catalog.get_by_model_name(name)
            candidate = entry.tool if entry is not None else None
        if candidate is not None and not mcp_tool_allows(candidate, "model"):
            return f"MCP tool '{name}' is not callable by the model."
        if target_tool is not None and not self._connector_is_allowed(
            getattr(target_tool, "mcp_connector_id", None)
        ):
            return f"MCP tool '{name}' is not enabled for this conversation; search again."
        if offered_generation is None:
            return None
        current = self._catalog.get_by_model_name(name)
        if current is not None and not self._entry_is_allowed(current):
            return f"MCP tool '{name}' is not enabled for this conversation; search again."
        if not self._deferred_mcp:
            if (
                target_tool is not None
                and getattr(target_tool, "mcp_generation", None) != offered_generation
            ):
                return f"MCP tool '{name}' execution target changed after it was offered; prepare tools again."
            return None
        if current is None:
            return f"MCP tool '{name}' is unavailable or has a name conflict; search again."
        if current.generation != offered_generation:
            return f"MCP tool '{name}' changed after it was offered; search again."
        if (
            target_tool is not None
            and getattr(target_tool, "mcp_generation", None) != offered_generation
        ):
            return f"MCP tool '{name}' execution target changed after it was offered; search again."
        return None
