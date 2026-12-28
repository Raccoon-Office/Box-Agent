"""Child-owned progress used when a delegated call reaches its deadline."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Any

from ..events import ArtifactEvent, LLMOutputEvent, ToolCallResult
from .base import ToolResult


@dataclass(slots=True)
class SubAgentHandoff:
    """Preserve known outputs even if a timed-out child cannot be promoted."""

    artifacts: dict[str, str] = field(default_factory=dict)
    checkpoints: list[str] = field(default_factory=list)
    partial_answer: str = ""

    def _note_file(self, path: Any, sha256: Any) -> None:
        if not isinstance(path, str) or not path or len(path) > 320 or "\\" in path:
            return
        relative = PurePosixPath(path)
        if relative.is_absolute() or ".." in relative.parts or ":" in path:
            return
        if path in self.artifacts or len(self.artifacts) < 16:
            digest = sha256 if isinstance(sha256, str) and len(sha256) <= 64 else ""
            if digest or path not in self.artifacts:
                self.artifacts[path] = digest

    def note_partial_answer(self, content: str) -> None:
        if content.strip():
            self.partial_answer = content.strip()[:2000]

    def observe(self, event: ArtifactEvent | ToolCallResult | LLMOutputEvent) -> None:
        if isinstance(event, LLMOutputEvent):
            # Never promote private reasoning, tool arguments, or raw tool output.
            if event.tool_calls and event.finish_reason in ("tool", "tool_use", "tool_calls", "stop"):
                for line in event.content.splitlines():
                    if line.startswith("Checkpoint:") and (note := line[len("Checkpoint:"):].strip()):
                        self.checkpoints.append(note[:400])
                        self.checkpoints = self.checkpoints[-5:]
            elif event.finish_reason in ("length", "max_tokens") and not event.tool_calls:
                self.note_partial_answer(event.content)
            return
        if isinstance(event, ArtifactEvent):
            self._note_file(event.rel_path, event.sha256)
            return
        if not event.success or not isinstance(event.raw_output, dict):
            return
        if event.tool_name in {"write_file", "append_file", "edit_file", "apply_patch"} and event.raw_output.get("file_changes_version") == 2:
            changes = event.raw_output.get("file_changes")
            if not isinstance(changes, list):
                return
            for change in changes:
                if isinstance(change, dict) and change.get("after_sha256"):
                    self._note_file(change.get("path"), change["after_sha256"])

    def result(self, code: str, message: str, *, child_id: str) -> ToolResult:
        payload = {
            "type": "sub_agent_handoff", "code": code, "message": message,
            "sub_agent_id": child_id,
            "artifacts": [{"path": path, "sha256": sha} for path, sha in self.artifacts.items()],
            "next_step": "Verify saved files before delegating any remaining work.",
        }
        if self.checkpoints or self.partial_answer:
            payload["next_step"] = (
                "Treat these child notes as incomplete. Verify findings and files before continuing remaining work."
            )
            if self.checkpoints:
                payload["checkpoints"] = list(self.checkpoints)
            if self.partial_answer:
                payload["partial_answer"] = self.partial_answer
        return ToolResult(success=False, error=json.dumps(payload, ensure_ascii=False), raw_output=payload)
