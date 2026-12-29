"""Render the durable tool catalog as a model-facing runtime reference."""

from html import escape
from typing import Any


def _text(value: str) -> str:
    # Keep provider-supplied metadata on one line, inside the reminder.
    return escape(" ".join(value.splitlines()), quote=False)


def _group(label: str, data: dict[str, Any] | list[str]) -> str:
    # Older session logs have arrays of names instead of service summaries.
    if isinstance(data, list):
        data = {"tools": dict.fromkeys(data, "")}
    tools = data.get("tools", {})
    count = data.get("tool_count", len(tools))
    details = [_text(data[key]) for key in ("kind", "status") if data.get(key)]
    details.append(f"{count} tool" if count == 1 else f"{count} tools")
    header = f"{label} ({', '.join(details)})"
    if data.get("description"):
        header += " — " + _text(data["description"])
    lines = [header]
    for name, purpose in tools.items():
        lines.append("- " + _text(name) + (" — " + _text(purpose) if purpose else ""))
    return "\n".join(lines)


def deferred_tools_reminder(payload: dict[str, Any]) -> str:
    """Use identical text for token budgeting and both provider adapters."""
    catalog = payload["tool_catalog"]
    sections = []
    if catalog.get("local"):
        sections.append(_group("Local", catalog["local"]))
    for server, group in catalog.get("mcp", {}).items():
        sections.append(_group(f"MCP {_text(server)}", group))
    for key, group in catalog.get("connectors", {}).items():
        label = f"Connector {_text(key)}"
        if isinstance(group, dict) and group.get("name") and group["name"] != key:
            label += " · " + _text(group["name"])
        sections.append(_group(label, group))
    for field, label in (("omitted_groups", "service groups"), ("omitted_local_tools", "local tools"),
                         ("omitted_count", "tools")):
        if payload.get(field):
            sections.append(f"{payload[field]} {label} omitted. Use tool_search for details.")
    if payload.get("error"):
        sections.append(_text(payload["error"]))
    body = "\n\n".join(sections) or "No deferred tools available."
    return (
        "<system-reminder>\n<available_deferred_tools>\n"
        f"{body}\n"
        "</available_deferred_tools>\n</system-reminder>"
    )
