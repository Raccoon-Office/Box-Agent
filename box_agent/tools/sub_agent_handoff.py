"""Child-owned progress used when a delegated call reaches its deadline."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Any

from ..events import ArtifactEvent, ContentEvent, LLMOutputEvent, ToolCallResult
from .base import ToolResult

_PARTIAL_ANSWER_CHARS = 2_000


@dataclass(slots=True)
class SubAgentHandoff:
    """Preserve known outputs even if a timed-out child cannot be promoted."""

    artifacts: dict[str, str] = field(default_factory=dict)
    checkpoints: list[str] = field(default_factory=list)
    partial_answer: str = ""
    _stream_preview: str = ""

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

    def discard_stream_preview(self) -> None:
        self._stream_preview = ""

    def note_partial_answer(self, content: str) -> None:
        if content.strip():
            self.partial_answer = content.strip()[:_PARTIAL_ANSWER_CHARS]

    def observe(self, event: ArtifactEvent | ToolCallResult | LLMOutputEvent | ContentEvent) -> None:
        if isinstance(event, ContentEvent):
            if event._streaming and len(self._stream_preview) < _PARTIAL_ANSWER_CHARS:
                self._stream_preview += event.content[:_PARTIAL_ANSWER_CHARS - len(self._stream_preview)]
            return
        if isinstance(event, LLMOutputEvent):
            if self._stream_preview and not event.tool_calls and event.finish_reason in (
                "stop", "end_turn", "provider_stale", "missing_finish", "length", "max_tokens",
            ):
                self._stream_preview = event.content[:_PARTIAL_ANSWER_CHARS]
            else:
                self.discard_stream_preview()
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

    def result(self, code: str, message: str, *, child_id: str, answer: str = "") -> ToolResult:
        partial = answer[:_PARTIAL_ANSWER_CHARS] or self.partial_answer
        if code == "SUB_AGENT_TIMEOUT" and self._stream_preview.strip():
            partial = self._stream_preview
        payload = {
            "type": "sub_agent_handoff", "code": code, "message": message,
            "sub_agent_id": child_id,
            "artifacts": [{"path": path, "sha256": sha} for path, sha in self.artifacts.items()],
            "next_step": "Verify saved files before delegating any remaining work.",
        }
        if self.checkpoints or partial:
            payload["next_step"] = (
                "Treat these child notes as incomplete. Verify findings and files before continuing remaining work."
            )
            if self.checkpoints:
                payload["checkpoints"] = list(self.checkpoints)
            if partial:
                payload["partial_answer"] = partial
        full = None
        if len(answer) > _PARTIAL_ANSWER_CHARS:
            full = json.dumps({**payload, "partial_answer": answer}, ensure_ascii=False)
        return ToolResult(success=False, error=json.dumps(payload, ensure_ascii=False),
                          raw_output=payload, persistence_content=full)
