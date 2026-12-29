"""Prepare one request through the existing exposure and visibility policies."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from typing import TYPE_CHECKING

from ..base import Tool, build_tool_name_index, tool_call_name_variants
from ..model_tool_context import current_model_tool_context
from ..mcp_tool_catalog import legacy_mcp_call_names
from ..schedule_policy import schedule_tool_blocked
from ..web_search_policy import web_search_blocked
from .contracts import PreparedTools, ToolDefinitionView

if TYPE_CHECKING:
    from ..mcp_tool_search import MCPToolExposureManager


def prepare_tools(
    candidates: Iterable[Tool],
    *,
    tool_exposure: MCPToolExposureManager | None = None,
    is_tool_visible: Callable[[Tool], bool] | None = None,
    excluded: frozenset[str] = frozenset(),
) -> PreparedTools:
    """Freeze offered definitions and bind calls to their actual tool objects."""

    offered = list(candidates)
    context = current_model_tool_context()
    delegate = None
    if "sub_agent" not in excluded and context and context.activity and context.activity.has_progress_channels:
        parent = next((t for t in offered if t.name == "sub_agent"), None)
        delegate = getattr(parent, "plugin_delegate", None)
        if delegate and not build_tool_name_index(offered).keys().isdisjoint(tool_call_name_variants(delegate.name)):
            delegate = None
    if tool_exposure is not None and getattr(tool_exposure, "stable_prefix", False):
        from ..local_tool_exposure import V2_DISCOVERABLE_LOCAL_NAMES
        from ..browser_intent import _BROWSER_CONTEXT_TOOLS
        candidates_by_name = {tool.name: tool for tool in offered}
        tool_exposure._stable_candidates = candidates_by_name
        if not tool_exposure._deferred_mcp and tool_exposure._scope_parent is None:
            groups = {}
            for tool in offered:
                if getattr(tool, "mcp_tool_id", None) is not None:
                    server = getattr(tool, "server_name", None) or getattr(tool, "_server_name", "")
                    groups.setdefault(server, []).append(tool)
            existing = {entry.server_name for entry in tool_exposure._catalog.snapshot()}
            delegated_servers = {
                tool.server_name for tool in offered
                if getattr(tool, "reserved_mcp_entrypoint", False)
            }
            for server in existing - groups.keys() - delegated_servers:
                tool_exposure._catalog.remove_server(server)
            for server, members in groups.items():
                current = [entry.tool for entry in tool_exposure._catalog.snapshot() if entry.server_name == server]
                if sorted(map(id, current)) != sorted(map(id, members)):
                    tool_exposure._catalog.replace_server(server, members)
        # The concrete target is already available for discovery and execution.
        # Avoid rebuilding the full MCP snapshot for each visible catalog name.
        tool_exposure._stable_visibility = is_tool_visible
        if tool_exposure._stable_direct is None:
            direct_tools = {
                tool.name: tool for tool in candidates_by_name.values()
                if getattr(tool, "mcp_tool_id", None) is None
                and (tool.name not in V2_DISCOVERABLE_LOCAL_NAMES or getattr(tool, "_model_exposure_direct", False))
                and tool.name not in _BROWSER_CONTEXT_TOOLS
            }
            tool_exposure._stable_direct = {
                name: (tool, ToolDefinitionView.from_tool(tool)) for name, tool in direct_tools.items()
            }
        direct = {name: pair for name, pair in tool_exposure._stable_direct.items()
                  if name not in excluded and tool_exposure.is_model_tool_allowed(pair[0])}
        # Keep plugin capabilities out of the cached session prefix.
        if delegate and tool_exposure.is_model_tool_allowed(parent) and tool_exposure.is_model_tool_allowed(delegate):
            if "sub_agent" in direct:
                direct[delegate.name] = (delegate, ToolDefinitionView.from_tool(delegate))
            elif tool_exposure.is_discoverable(parent):
                candidates_by_name[delegate.name] = delegate
        # A turn-scoped capability is offered on the next request only. Never
        # mutate the session's cached prefix or a previously issued definition.
        for name, (target, _) in direct.items():
            if getattr(target, "turn_scoped_schema", False):
                direct[name] = (target, ToolDefinitionView.from_tool(target))
        route_refs, routed_targets, routed_definitions = {}, {}, {}
        generations = dict(tool_exposure._direct_generations)
        for ref in tool_exposure.delivered_refs():
            tool, definition, generation = tool_exposure._stable_refs[ref]
            if (tool.name in direct or tool.name in excluded
                    or not tool_exposure.is_model_tool_allowed(tool)
                    or not tool_exposure.is_current_target(tool.name, tool)
                    or definition.description != tool.description or not definition.matches_target(tool)
                    or (getattr(tool, "mcp_tool_id", None) is not None
                        and tool_exposure.validate_call(tool.name, generation, tool) is not None)):
                continue
            if not tool_exposure.by_name:
                route_refs[ref] = tool.name
            routed_targets[tool.name] = tool
            routed_definitions[tool.name] = definition
            if isinstance(generation, int) and getattr(tool, "mcp_tool_id", None) is not None:
                generations[tool.name] = generation
        targets = {name: pair[0] for name, pair in direct.items()}
        # Native exposure changes the provider view only. Direct calls and
        # call_tool both keep the original routed target and live permission checks.
        definitions = tuple(pair[1] for pair in direct.values())
        if tool_exposure.by_name:
            definitions += tool_exposure.native_definitions(routed_definitions)
        return PreparedTools(
            definitions=definitions, targets=targets,
            call_names={name: tool.name for name, tool in build_tool_name_index(targets.values()).items()},
            mcp_generations=generations, routed_targets=routed_targets,
            routed_definitions=routed_definitions, route_refs=route_refs,
            route_visible=lambda name: (tool_exposure._stable_visibility is None
                                        or tool_exposure._stable_visibility(routed_targets[name])),
            _tool_exposure=tool_exposure,
            _registered_names=frozenset(tool_exposure._stable_candidates),
        )
    if excluded:
        offered = [tool for tool in offered if tool.name not in excluded]
    registered = list(offered)
    registered_names = frozenset(tool.name for tool in registered)
    generations: dict[str, int] = {}
    if tool_exposure is not None:
        exposure = tool_exposure.prepare_tools(offered)
        offered = exposure.tools
        generations = dict(exposure.mcp_generations)
    else:
        offered = [tool for tool in offered if not schedule_tool_blocked(tool) and not web_search_blocked(tool)]
        generations = {
            tool.name: tool.mcp_generation
            for tool in offered
            if getattr(tool, "mcp_tool_id", None) is not None
            and isinstance(getattr(tool, "mcp_generation", None), int)
        }
    if is_tool_visible is not None:
        offered = [tool for tool in offered if is_tool_visible(tool)]
    if (delegate and parent in offered and not any(t.name == delegate.name for t in offered)
            and (is_tool_visible is None or is_tool_visible(delegate))
            and (tool_exposure is None or tool_exposure.is_model_tool_allowed(delegate))):
        offered.append(delegate)
    name_index = build_tool_name_index(offered)
    targets = {tool.name: tool for tool in offered}
    available = [*registered, *offered]
    if tool_exposure is not None:
        available.extend(entry.tool for entry in tool_exposure._catalog.snapshot())
    call_names = legacy_mcp_call_names(available, offered)
    call_names.update({name: tool.name for name, tool in name_index.items()})
    return PreparedTools(
        definitions=tuple(ToolDefinitionView.from_tool(tool) for tool in offered),
        targets=targets,
        call_names=call_names,
        mcp_generations={
            name: generation
            for name, generation in generations.items()
            if name in targets
        },
        _tool_exposure=tool_exposure,
        _registered_names=registered_names,
    )
