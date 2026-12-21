"""Model-facing rendering of Jupyter chart output."""

from __future__ import annotations

import json
import re
import stat
from collections.abc import Set
from pathlib import Path


_PLOT_DATA_RE = re.compile(r"^<!--PLOT_DATA:([^\r\n]+)-->(?:\r?\n|\Z)", re.MULTILINE)


def _png_versions(files: set[Path]) -> dict[str, tuple[int, int, int]]:
    """Track saves to existing chart names as well as new files."""
    versions = {}
    for path in files:
        if path.suffix.lower() != ".png":
            continue
        try:
            info = path.lstat()
        except OSError:
            continue
        if stat.S_ISREG(info.st_mode) and info.st_size:
            versions[path.name] = (info.st_ino, info.st_size, info.st_mtime_ns)
    return versions


def _strip_plot_data(text: str, *, generated_pngs: Set[str] = frozenset()) -> str:
    """Hide only standalone chart records backed by a PNG from this cell."""
    if not generated_pngs or "<!--PLOT_DATA:" not in text:
        return text

    def project(match: re.Match[str]) -> str:
        try:
            payload = json.loads(match[1])
        except (ValueError, RecursionError):
            return match[0]
        if (
            isinstance(payload, dict)
            and isinstance(payload.get("type"), str)
            and payload["type"].strip()
            and isinstance(payload.get("filename"), str)
            and payload["filename"] in generated_pngs
        ):
            return ""
        return match[0]

    cleaned = _PLOT_DATA_RE.sub(project, text)
    if cleaned == text:
        return text
    return cleaned.rstrip("\r\n") if cleaned.strip() else "图表已生成"
