"""Bounded model view of read-only memory snapshots."""

from __future__ import annotations

from bisect import bisect_right
from dataclasses import dataclass
from datetime import date
import re

from ..memory import memsense_content_overhead, render_memsense_content
from .transport import MemoryProxyError


_SECTIONS = (("user_items", "用户维护记忆", 6000), ("profile", "用户画像", 2000),
             ("automatic", "自动长期记忆", 3000), ("dates", "近期日期内容（UTC）", 2000),
             ("experience", "本轮相关经验", 3000))
_MEMSENSE_SLOTS = {"profile": "{USER_PROFILE}", "automatic": "{LONG_TERM_MEMORY}",
                   "dates": "{DATE_MEMORY_BLOCK}", "user_items": "{USER_ITEMS}"}
_PATHS = {"user_items": "memory.md", "profile": "user.md", "automatic": "memory.md"}
_OLD_ENTRY = re.compile(r"(?:\A|\n\n)\[[0-9a-f]{64} @ core-v1:[0-9a-f]{64}\]\n")


def date_path(day: str) -> str:
    try:
        if date.fromisoformat(day).isoformat() == day:
            return f"date-memory/{day}.md"
    except (TypeError, ValueError):
        pass
    raise MemoryProxyError("INVALID_ARGUMENT")


@dataclass
class Part:
    key: str
    header: str
    weight: int
    text: str
    ends: list[int]
    truncated: bool
    partial: bool
    path: str
    offline: bool = False

    def notice(self, partial: bool, *, include_path: bool = True) -> str:
        label = "本条内容已截断" if partial else "另有内容未展示"
        if include_path and self.path:
            when = "联网后" if self.offline else ""
            label += f"，{when}按 memory-guide 读取 memory://{self.path}"
        return f"\n[{label}]"

    def render(self, limit: int) -> str:
        if self.truncated:
            full = self.text + self.notice(self.partial)
        else:
            full = self.text
        if len(full) <= limit:
            return full
        omission = self.notice(False)
        complete = bisect_right(self.ends, limit - len(omission))
        if self.partial:
            complete = min(complete, max(0, len(self.ends) - 1))
        if complete:
            return self.text[:self.ends[complete - 1]] + omission
        # A single entry exceeds this section's entire allowance. Preserve a
        # prefix only if the complete warning and its read path also fit.
        suffix = self.notice(True)
        room = limit - len(suffix)
        return self.text[:room] + suffix if room >= 0 else ""


def _part(view, key, label, weight, path):
    if (not isinstance(view, dict) or not isinstance(view.get("content"), str)
            or view.get("status", "ok") not in ("ok", "stale", "missing", "error")
            or not isinstance(view.get("revision", ""), str) or len(view.get("revision", "")) > 256
            or type(view.get("partial", False)) is not bool or type(view.get("truncated", False)) is not bool
            or view.get("partial") and not view.get("truncated")
            or type(view.get("original_length", 0)) is not int
            or view.get("original_length", len(view["content"])) < len(view["content"])
            or not isinstance(view.get("continuation", {}), dict)):
        raise MemoryProxyError("MEMORY_PROXY_INVALID_RESPONSE")
    content = view["content"]
    ends = view.get("entry_ends")
    if ends is None:
        # Compatibility with already persisted snapshots and older hosts.
        entries = []
        if key == "user_items" and _OLD_ENTRY.match(content):
            entries = _OLD_ENTRY.split(content)[1:]
        elif key in ("automatic", "profile") and re.fullmatch(r"<mem>.*?</mem>(?:\n<mem>.*?</mem>)*", content, re.S):
            entries = re.findall(r"<mem>(.*?)</mem>", content, re.S)
        if entries:
            content = "\n\n".join(entries)
            end = -2
            ends = []
            for entry in entries:
                end += 2 + len(entry)
                ends.append(end)
        else:
            ends = [len(content)] if content else []
    if (not isinstance(ends, list) or any(type(n) is not int or n <= 0 for n in ends)
            or any(a >= b for a, b in zip(ends, ends[1:])) or (ends[-1] if ends else 0) != len(content)):
        raise MemoryProxyError("MEMORY_PROXY_INVALID_RESPONSE")
    if (not content and not view.get("truncated")) or view.get("status") in ("missing", "error"):
        return None
    header = "## " + label + (" [stale]" if view.get("status") == "stale" else "") + "\n"
    return Part(key, header, weight, content, ends, view.get("truncated", False),
                view.get("partial", view.get("truncated", False)), path)


def format_sections(sections, scope, *, max_chars=15400, trim_priority=False, memsense_prompt=False):
    if not isinstance(sections, dict) or sections.keys() - {item[0] for item in _SECTIONS}:
        raise MemoryProxyError("MEMORY_PROXY_INVALID_RESPONSE")
    if not scope.binding["automaticAtStart"] or scope.binding["source"] == "unavailable":
        return ""
    parts = []
    for key, label, weight in _SECTIONS:
        view = sections.get(key)
        if memsense_prompt and (key not in _MEMSENSE_SLOTS or key == "user_items" and isinstance(view, dict) and view.get("status") == "stale"):
            continue
        if view is None or key == "experience" and (scope.binding["source"] != "cloud" or not scope.binding["onlineAtStart"]):
            continue
        if key == "dates" and isinstance(view, dict) and "days" in view:
            days = view["days"]
            if not isinstance(days, list) or len(days) > 7:
                raise MemoryProxyError("MEMORY_PROXY_INVALID_RESPONSE")
            for day in reversed(days):
                if not isinstance(day, dict):
                    raise MemoryProxyError("MEMORY_PROXY_INVALID_RESPONSE")
                path = date_path(day.get("date"))
                part = _part({**day, "status": day.get("status", view.get("status", "ok"))}, key,
                             f"{label} {day['date']}", weight // len(days), path)
                if part:
                    parts.append(part)
        else:
            part = _part(view, key, label, weight, _PATHS.get(key, ""))
            if part:
                parts.append(part)
    if not parts:
        return ""
    overhead = (memsense_content_overhead({_MEMSENSE_SLOTS[p.key] for p in parts})
                + sum(len(p.header) for p in parts if p.key == "dates") + 2 * max(0, sum(p.key == "dates" for p in parts) - 1)
                if memsense_prompt else sum(len(p.header) for p in parts) + 2 * (len(parts) - 1))
    available = max(0, max_chars - overhead)
    for part in parts:
        part.offline = scope.binding["source"] == "cloud" and not scope.binding["onlineAtStart"]
    lengths = [len(p.text) + (len(p.notice(p.partial)) if p.truncated else 0) for p in parts]
    def render(budget):
        return _render_parts(parts, lengths, budget, trim_priority, memsense_prompt)

    result = render(available)
    if len(result) <= max_chars:
        return result
    # The final Markdown fences depend on the visible body. Fit the fully
    # rendered sections, including notices, without silently dropping a slot.
    low, high = 0, available - 1
    best = ""
    while low <= high:
        mid = (low + high) // 2
        candidate = render(mid)
        if len(candidate) <= max_chars:
            best = candidate
            low = mid + 1
        else:
            high = mid - 1
    return best


def _render_parts(parts, lengths, available, trim_priority, memsense_prompt):
    sizes = [min(length, p.weight if trim_priority else available * p.weight // 16000)
             for p, length in zip(parts, lengths)]
    excess = max(0, sum(sizes) - available)
    for i in reversed(range(len(parts))):
        removed = min(excess, sizes[i])
        sizes[i] -= removed
        excess -= removed
    remaining = available - sum(sizes)
    for index, length in enumerate(lengths):
        extra = min(remaining, length - sizes[index])
        sizes[index] += extra
        remaining -= extra
    # Both protected and automatic sections can point at the same file.
    # Keep their completeness labels and print the guide/path only once.
    shown_paths = set()
    result = []
    for part, size in reversed(list(zip(parts, sizes))):
        body = part.render(size)
        if not body:
            continue
        if part.path and (part.truncated or len(part.text) > size):
            if part.path in shown_paths:
                for partial in (True, False):
                    hint = part.notice(partial)
                    if body.endswith(hint):
                        body = body[:-len(hint)] + part.notice(partial, include_path=False)
                        break
            shown_paths.add(part.path)
        result.append((part, body))
    if memsense_prompt:
        values = {}
        for part, body in reversed(result):
            slot = _MEMSENSE_SLOTS[part.key]
            text = (part.header if part.key == "dates" else "") + body
            values[slot] = values.get(slot, "") + ("\n\n" if slot in values else "") + text
        return render_memsense_content(values, limit=None)
    return "\n\n".join(part.header + body for part, body in reversed(result))
