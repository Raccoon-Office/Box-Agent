"""Render only complete, readable long-term memory entries."""

from __future__ import annotations

import re

from ..memory import LONG_TERM_SECTIONS, format_long_term

_LEGACY_HEADER = re.compile(r"(?:^|\n\n)\[[\w-]+ @ core-v1:[\w-]+\]\n")


def format_sections(sections, scope, *, max_chars=6000):
    if not isinstance(sections, dict) or not scope.binding["automaticAtStart"] or scope.binding["source"] == "unavailable":
        return ""
    entries = {}
    for key, _, _ in LONG_TERM_SECTIONS:
        view = sections.get(key)
        if view is None or (isinstance(view, dict) and view.get("status") == "missing"):
            continue
        if not isinstance(view, dict) or view.get("status", "ok") != "ok":
            return ""
        if view.get("partial") is True or view.get("truncated") is True:
            continue
        body = view.get("content")
        if (not isinstance(body, str) or not isinstance(view.get("continuation", {}), dict)
                or view.get("partial", False) is not False or view.get("truncated", False) is not False
                or type(view.get("original_length", 0)) is not int
                or view.get("original_length", len(body)) != len(body)):
            return ""
        if key == "user_items":
            entries[key] = [entry.strip() for entry in _LEGACY_HEADER.split(body)]
        elif body.startswith("<mem>") and body.endswith("</mem>"):
            entries[key] = re.split(r"</mem>\s*<mem>", body[5:-6])
        else:
            entries[key] = [body]
    return format_long_term(entries, max_chars)
