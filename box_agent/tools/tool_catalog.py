"""Model-facing catalog of visible services and on-demand tools."""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping, Sequence
from itertools import islice

from ..llm.token_estimator import estimate_text_tokens
from ..schema.deferred_tools import deferred_tools_reminder
from .mcp_tool_catalog import MCPToolEntry

CATALOG_BUDGET_TOKENS = 2_000


def _brief(text: str, limit: int = 80) -> str:
    """Keep one short line of provider metadata, without examples or schemas."""
    first_line = (text or "")[:512].strip().partition("\n")[0]
    line = " ".join(first_line.split())
    return line if len(line) <= limit else line[:limit - 1].rstrip() + "…"


def render_tool_catalog(
    local: Sequence[str],
    entries: Iterable[MCPToolEntry],
    *,
    connectors: Mapping[str, dict[str, str]],
    server_descriptions: Mapping[str, str],
    error: str | None = None,
) -> str:
    """Reserve service summaries first, then expand whole groups within the request budget."""
    groups: dict[tuple[str, str], dict[str, str]] = {("connectors", key): {} for key in connectors}
    connector_names = {}
    for entry in entries:
        if entry.connector_id:
            key = ("connectors", entry.connector_id)
            if entry.connector_name:
                connector_names[entry.connector_id] = entry.connector_name
        else:
            key = ("mcp", entry.server_name)
        groups.setdefault(key, {})[entry.model_name] = _brief(entry.description)

    catalog = {}
    payload = {"tool_catalog": catalog}
    if error:
        payload["error"] = error

    def fits() -> bool:
        return estimate_text_tokens(deferred_tools_reminder(payload)) <= CATALOG_BUDGET_TOKENS

    summaries = []
    for (kind, key), tools in sorted(groups.items()):
        if kind == "connectors":
            meta = connectors.get(key, {})
            group = {"name": meta.get("name") or connector_names.get(key) or key,
                     "status": meta.get("status", "connected")}
            if meta.get("kind") == "cli":
                group["kind"] = "cli"
            purpose = meta.get("description")
        else:
            group = {}
            purpose = server_descriptions.get(key)
        if not purpose:
            # Only use descriptions of tools that passed the session's visibility checks.
            examples = (tools[name] for name in sorted(tools) if tools[name])
            purpose = " / ".join(dict.fromkeys(islice(examples, 3)))
        group["description"] = _brief(purpose or group.get("name", key))
        group["tool_count"] = len(tools)
        summaries.append((kind, key, group, tools))

    # A large service must not displace another service's summary. If even headers
    # overflow, shorten purposes before omitting whole groups and report the gap.
    for limit in (80, 32, 12):
        catalog.clear()
        for kind, key, group, _ in summaries:
            group["description"] = _brief(group["description"], limit)
            catalog.setdefault(kind, {})[key] = group
        if fits():
            break
    else:
        summaries.sort(key=lambda item: not item[3])
        catalog.clear()
        payload["omitted_groups"] = len(summaries)
        for kind, key, group, _ in summaries:
            section = catalog.setdefault(kind, {})
            section[key] = group
            if not fits():
                del section[key]
                if not section:
                    del catalog[kind]
                break
            payload["omitted_groups"] -= 1

    if local:
        catalog["local"] = local
        if not fits():
            del catalog["local"]
            payload["omitted_local_tools"] = len(local)
            if not fits():
                del payload["omitted_local_tools"]

    # Small groups first. Never send a partial list that looks complete.
    for kind, key, group, tools in sorted(summaries, key=lambda row: len(row[3])):
        if not tools or key not in catalog.get(kind, {}) or len(tools) > CATALOG_BUDGET_TOKENS:
            continue
        group["tools"] = dict(sorted(tools.items()))
        if not fits():
            del group["tools"]
    return json.dumps(payload, ensure_ascii=False)
