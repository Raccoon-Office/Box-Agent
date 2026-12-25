"""Session-pinned discovery protocols shared by hosts and the tool engine."""
import json
from typing import TYPE_CHECKING, Literal, get_args

if TYPE_CHECKING:
    from .schema import Message

ToolInterfaceVersion = Literal[1, 2, 3]
DEFAULT_TOOL_INTERFACE: ToolInterfaceVersion = 3
SUPPORTED_TOOL_INTERFACES = get_args(ToolInterfaceVersion)


# Retired experimental logs keep their original marker. Future requests use
# the named wrapper, which can still resolve a previously discovered name.
RETIRED_DIRECT_INTERFACE = 4


def is_tool_catalog(content: object) -> bool:
    """Recognize the runtime directory, as distinct from a callable definition."""
    return isinstance(content, str) and content.startswith('{"tool_catalog":')


def without_native_descriptions(messages: list["Message"], native: frozenset[str]) -> list["Message"]:
    """Hide redundant runtime records in a retained suffix without editing the Session Log."""
    projected = []
    rebuilt_catalog = False
    for message in reversed(messages):
        if (message.role == "user" and message.source == "runtime" and message.name == "tool_descriptions"
                and isinstance(message.content, str)):
            if is_tool_catalog(message.content):
                # A compacted snapshot supersedes even counts-only catalogs.
                # Preserve subsequent updates in place to keep the prefix stable.
                if rebuilt_catalog:
                    continue
                rebuilt_catalog = message.compaction_node == "appended"
            elif native:
                try:
                    data = json.loads(message.content)
                except (ValueError, RecursionError):
                    data = None
                if (isinstance(data, dict) and "input_schema" in data
                        and isinstance(data.get("name"), str) and data["name"] in native):
                    continue
        projected.append(message)
    projected.reverse()
    return projected


def discovery_guidance(version: int) -> str:
    if version == 2:
        return "Use the returned tool_ref with call_tool on the next model step. "
    return (
        "Tools listed in the latest <available_deferred_tools> catalog are for discovery only. "
        "Their names do not grant permission to call them. "
        "Always use tool_search before calling deferred tools unless their full input_schema is already available. "
        "Call tools listed in the current request directly only if their full definitions "
        "are in the request's tools array. "
        "Use call_tool(name, arguments) for other discovered tools. "
    )
