"""Track versions of active publication drafts without reading document contents."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ...artifact_publication import STAGING_DIRECTORY
from .convergence import DELIVERABLE_REPAIR_ROUND_LIMIT, file_signature


@dataclass
class _Draft:
    path: Path
    signature: tuple[int, int] | None = None
    revisions: int = 0


@dataclass
class PublicationDrafts:
    drafts: dict[str, _Draft] = field(default_factory=dict)
    needs_flush: bool = False

    def observe(self, name: str, arguments: Mapping[str, Any], result: Any) -> None:
        if name == "publish_artifact" and getattr(result, "success", False):
            action = str(arguments.get("action", "")).casefold()
            if action == "begin":
                receipt = getattr(result, "raw_output", None) or {}
                path, key = receipt.get("staging_path"), receipt.get("write_id")
                if isinstance(path, str) and isinstance(key, str):
                    self.drafts[key] = _Draft(Path(path))
            elif action in {"commit", "abort"}:
                self.drafts.pop(arguments.get("write_id"), None)
                if not self.drafts:
                    self.needs_flush = False
        elif self.drafts and name in {"write_file", "edit_file", "apply_patch", "execute_code", "bash"}:
            self.needs_flush = True

    def flush(self, workspace: str) -> list[str]:
        """Only stat paths returned by active receipts. Never enumerate staging."""
        self.needs_flush = False
        root = Path(workspace).resolve() / STAGING_DIRECTORY
        hints = []
        for draft in self.drafts.values():
            path = draft.path
            try:
                if not path.is_relative_to(root) or path.resolve() != path:
                    continue
            except (OSError, RuntimeError):
                continue
            signature = file_signature(path)
            if signature is None or signature == draft.signature:
                continue
            if draft.signature is not None:
                draft.revisions += 1
                if draft.revisions == DELIVERABLE_REPAIR_ROUND_LIMIT:
                    hints.append(
                        f"{path.name} 暂存稿已多次改写。请集中修复已确认的问题，"
                        "检查后用 publish_artifact 的 commit 提交，并对指定位置的最终版本复验。"
                    )
            draft.signature = signature
        return hints
