"""File operation tools."""

from __future__ import annotations

import asyncio
import codecs
from copy import copy
import hashlib
import json
import logging
import math
import os
import re
import sys
import threading
import time
import uuid
from contextvars import ContextVar
from dataclasses import dataclass, field
from fnmatch import fnmatch
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Iterator

from ..events import ProgressEvent
from ..model_history import is_model_history_placeholder
from ..session_log import run_session_io
from .file_change_receipts import (
    FileChangeReceiptMixin,
    abefore_write,
    acapture_before_bytes,
    file_change_result,
    file_hash,
)
from .base import EventEmittingTool, Tool, ToolInvocationContext, ToolInvocationRejected, ToolResult, check_tool_cancellation
from .completion_checks import CompletionContext, CompletionIssue
from .argument_limits import MAX_GENERATED_BODY_CHARS
from .file.atomic_write import draft_bytes, open_draft, replace_preserving_access
from .file.path_candidates import home_relative_path_candidates
from .pptx_safety import detect_pptx_self_check_bypass
from .safety import backup_file, builtin_skill_write_error, validate_path_in_workspace

if TYPE_CHECKING:
    from .permissions import PermissionEngine


_log = logging.getLogger(__name__)


MAX_FILE_TOOL_CONTENT_CHARS = MAX_GENERATED_BODY_CHARS
MAX_FILE_TOOL_CONTENT_CHARS_DISPLAY = f"{MAX_FILE_TOOL_CONTENT_CHARS:,}"
MAX_WRITE_FILE_BYTES = 10 * 1024 * 1024
MAX_WRITE_FILE_CHUNKS = 2_048
DEFAULT_SEARCH_LIMIT = 50
MAX_SEARCH_RESULTS = 200
MAX_SEARCH_OFFSET = 10_000
MAX_SEARCH_OUTPUT_CHARS = 50_000
SEARCH_OUTPUT_HINT_RESERVE_CHARS = 1_000
DEFAULT_SEARCH_TIMEOUT_SECONDS = 60.0
SEARCH_HEARTBEAT_SECONDS = 10.0
_BINARY_EXTENSIONS = {
    ".7z", ".avi", ".bin", ".bmp", ".class", ".dll", ".dmg", ".doc",
    ".docx", ".exe", ".gif", ".gz", ".ico", ".jar", ".jpeg", ".jpg",
    ".mov", ".mp3", ".mp4", ".pdf", ".png", ".ppt", ".pptx", ".pyc",
    ".so", ".tar", ".tif", ".tiff", ".webp", ".xls", ".xlsx", ".zip",
}
def _normalize_search_pagination(offset: int | None, limit: int | None) -> tuple[int, int]:
    normalized_offset = offset if isinstance(offset, int) and not isinstance(offset, bool) else 0
    normalized_limit = limit if isinstance(limit, int) and not isinstance(limit, bool) else DEFAULT_SEARCH_LIMIT
    return max(0, normalized_offset), max(1, min(normalized_limit, MAX_SEARCH_RESULTS))


def _binary_file_error(file_path: Path) -> str | None:
    """Return an actionable error for binary files, otherwise None."""
    suffix = file_path.suffix.casefold()
    if suffix in _BINARY_EXTENSIONS:
        if suffix in {".docx", ".xlsx", ".pptx", ".pdf"}:
            return (
                f"Cannot read structured binary file '{file_path.name}' with read_file. "
                "Use execute_code with the appropriate document library."
            )
        return f"Cannot read binary file '{file_path.name}' with read_file."
    try:
        with file_path.open("rb") as stream:
            sample = stream.read(8_192)
    except OSError:
        return None
    if b"\x00" in sample:
        return f"Cannot read binary file '{file_path.name}' with read_file."
    return None


def _resolve_from_active_root(
    path: str,
    *,
    workspace_dir: Path,
    relative_root_dir: Path,
) -> Path:
    """Resolve canonical artifact paths and legacy workspace-relative paths."""
    file_path = Path(path).expanduser()
    if file_path.is_absolute():
        return file_path

    try:
        root_from_workspace = relative_root_dir.relative_to(workspace_dir)
    except ValueError:
        root_from_workspace = None
    if (
        root_from_workspace
        and file_path.parts[: len(root_from_workspace.parts)] == root_from_workspace.parts
    ):
        return workspace_dir / file_path
    return relative_root_dir / file_path


def _model_history_placeholder_error(*values: str) -> str | None:
    """Reject internal history placeholders before they reach real files."""
    for value in values:
        if is_model_history_placeholder(value):
            return (
                "Refusing to write a model-history placeholder to disk. "
                "Regenerate the real file content, or read the existing file with read_file before editing."
            )
    return None


def _oversized_file_tool_argument_error(tool_name: str, argument_name: str, value: str) -> str | None:
    """Reject large generated bodies before they encourage provider-side truncation."""
    if len(value) <= MAX_FILE_TOOL_CONTENT_CHARS:
        return None
    return (
        f"FILE_TOOL_ARGUMENT_TOO_LARGE: {tool_name}.{argument_name} is "
        f"{len(value)} characters; limit is {MAX_FILE_TOOL_CONTENT_CHARS}. "
        "Split this append/edit operation into smaller calls. To replace a complete "
        "large artifact atomically, use ordered write_file chunks and validate with "
        "read_file or a render check."
    )


def __getattr__(name: str) -> Any:
    """Preserve legacy imports while file tool implementations live in a package."""
    if name == "ReadTool":
        from .file.read_tool import ReadTool

        return ReadTool
    if name == "JsonlQueryTool":
        from .file.jsonl_tool import JsonlQueryTool

        return JsonlQueryTool
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


class SearchFilesTool(EventEmittingTool):
    """Search file names or text content without routing through a shell."""

    parallel_safe = True
    max_result_size_chars = math.inf

    def __init__(
        self,
        workspace_dir: str = ".",
        allow_full_access: bool = True,
        permission_engine: PermissionEngine | None = None,
        relative_root_dir: str | None = None,
        search_timeout_seconds: float = DEFAULT_SEARCH_TIMEOUT_SECONDS,
        heartbeat_seconds: float = SEARCH_HEARTBEAT_SECONDS,
    ):
        super().__init__()
        self.workspace_dir = Path(workspace_dir).absolute()
        self.relative_root_dir = (
            Path(relative_root_dir).absolute() if relative_root_dir else self.workspace_dir
        )
        self.allow_full_access = allow_full_access
        self._perm = permission_engine
        self.search_timeout_seconds = max(0.01, float(search_timeout_seconds))
        self.heartbeat_seconds = max(0.01, float(heartbeat_seconds))

    @property
    def name(self) -> str:
        return "search_files"

    @property
    def description(self) -> str:
        return (
            "Search file contents or find files by name. Use this instead of grep/rg/find/ls "
            "in bash. target='content' performs a regular-expression text search; "
            "target='files' finds files by glob pattern and is the correct way to inspect "
            "a directory. Results are bounded by count and total characters and support "
            "offset/limit pagination."
        )

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "pattern": {
                    "type": "string",
                    "description": "Regex for content search or glob pattern for file search",
                },
                "target": {
                    "type": "string",
                    "enum": ["content", "files"],
                    "default": "content",
                },
                "path": {
                    "type": "string",
                    "description": "Directory or file to search (default: active workspace root)",
                    "default": ".",
                },
                "file_glob": {
                    "type": "string",
                    "description": "Optional glob limiting files during content search",
                },
                "limit": {
                    "type": "integer",
                    "default": DEFAULT_SEARCH_LIMIT,
                    "minimum": 1,
                    "maximum": MAX_SEARCH_RESULTS,
                },
                "offset": {
                    "type": "integer",
                    "default": 0,
                    "minimum": 0,
                    "maximum": MAX_SEARCH_OFFSET,
                },
                "output_mode": {
                    "type": "string",
                    "enum": ["content", "files_only", "count"],
                    "default": "content",
                },
                "context": {
                    "type": "integer",
                    "description": "Context lines before and after content matches (max: 10)",
                    "default": 0,
                    "minimum": 0,
                    "maximum": 10,
                },
            },
            "required": ["pattern"],
        }

    def _resolve_path(self, path: str) -> Path:
        search_path = _resolve_from_active_root(
            path,
            workspace_dir=self.workspace_dir,
            relative_root_dir=self.relative_root_dir,
        )
        if not search_path.exists() and not Path(path).is_absolute():
            workspace_candidate = self.workspace_dir / path
            if workspace_candidate.exists():
                return workspace_candidate
        return search_path

    def _permission_error(self, search_path: Path) -> ToolResult | None:
        if self._perm:
            decision = self._perm.check(
                capability="filesystem.read",
                resource={"path": str(search_path)},
                tool_name=self.name,
            )
            if not decision.allowed:
                return ToolResult(
                    success=False,
                    error=decision.reason,
                    permission_request=decision.permission_request,
                )
        elif not self.allow_full_access:
            error = validate_path_in_workspace(search_path, self.workspace_dir)
            if error:
                return ToolResult(success=False, error=error)
        return None

    def _can_inspect_home_path_candidates(self) -> bool:
        """Return whether the current policy already permits reading Home."""

        return self._permission_error(Path.home().resolve()) is None

    async def execute_with_event_context(
        self,
        *,
        event_queue: asyncio.Queue,
        parent_tool_call_id: str,
        **kwargs: Any,
    ) -> ToolResult:
        """Use per-call event state so parallel searches cannot race."""
        return await self.execute(
            **kwargs,
            _event_queue=event_queue,
            _parent_tool_call_id=parent_tool_call_id,
        )

    def _iter_files(
        self,
        search_path: Path,
        *,
        stop_event: threading.Event,
        deadline: float,
    ) -> Iterator[Path]:
        if search_path.is_file():
            if not stop_event.is_set() and time.monotonic() < deadline:
                yield search_path
            return
        for current_root, directories, filenames in os.walk(search_path, followlinks=False):
            if stop_event.is_set() or time.monotonic() >= deadline:
                return
            directories[:] = sorted(
                directory
                for directory in directories
                if directory not in {".git", ".hg", ".svn", "node_modules", "__pycache__"}
            )
            root_path = Path(current_root)
            for filename in sorted(filenames):
                if stop_event.is_set() or time.monotonic() >= deadline:
                    return
                yield root_path / filename

    def _file_allowed(self, file_path: Path) -> bool:
        if not self._perm:
            return True
        return self._perm.check(
            capability="filesystem.read",
            resource={"path": str(file_path)},
            tool_name=self.name,
        ).allowed

    @staticmethod
    def _line_text(line: str) -> str:
        return line if len(line) <= 2_000 else line[:2_000] + "... [line truncated]"

    def _search_sync(
        self,
        *,
        pattern: str,
        target: str,
        search_path: Path,
        file_glob: str | None,
        limit: int,
        offset: int,
        output_mode: str,
        context: int,
        result_char_budget: int,
        stop_event: threading.Event,
        deadline: float,
    ) -> dict[str, Any]:
        """Run a cooperative, streaming search outside the asyncio loop."""
        expression = re.compile(pattern) if target == "content" else None
        base = search_path if search_path.is_dir() else search_path.parent
        matches: list[str] = []
        selected_chars = 0
        scanned_files = 0
        matched_results = 0
        has_more = False
        output_limited = False

        def stopped() -> bool:
            return stop_event.is_set() or time.monotonic() >= deadline

        def add_result(value: str) -> bool:
            """Discard skipped matches and retain only one bounded result page."""
            nonlocal matched_results, has_more, output_limited, selected_chars
            matched_results += 1
            if matched_results <= offset:
                return False
            if len(matches) >= limit:
                has_more = True
                return True

            separator_chars = 1 if matches else 0
            remaining = result_char_budget - selected_chars - separator_chars
            if len(value) > remaining:
                output_limited = True
                has_more = True
                if not matches and remaining > 0:
                    marker = "\n...[match truncated to search_files output budget]"
                    keep = max(0, remaining - len(marker))
                    matches.append(value[:keep] + marker)
                    selected_chars += separator_chars + len(matches[-1])
                return True

            matches.append(value)
            selected_chars += separator_chars + len(value)
            return False

        for file_path in self._iter_files(
            search_path,
            stop_event=stop_event,
            deadline=deadline,
        ):
            if stopped():
                break
            if not self._file_allowed(file_path):
                continue
            scanned_files += 1
            relative = file_path.relative_to(base).as_posix()

            if target == "files":
                if fnmatch(file_path.name, pattern) or fnmatch(relative, pattern):
                    if add_result(relative):
                        break
                continue

            if file_glob and not (
                fnmatch(file_path.name, file_glob) or fnmatch(relative, file_glob)
            ):
                continue
            if _binary_file_error(file_path):
                continue

            file_match_count = 0
            try:
                if context > 0:
                    # Context rendering needs neighbouring lines, but remains
                    # bounded to one file rather than retaining the whole tree.
                    lines = file_path.read_text(
                        encoding="utf-8", errors="replace"
                    ).splitlines()
                    line_source = enumerate(lines)
                else:
                    lines = None
                    stream = file_path.open(encoding="utf-8", errors="replace")
                    line_source = enumerate(stream)

                try:
                    for line_index, raw_line in line_source:
                        if stopped():
                            break
                        line = raw_line.rstrip("\r\n")
                        if expression is None or not expression.search(line):
                            continue
                        file_match_count += 1
                        if output_mode == "count":
                            continue
                        if output_mode == "files_only":
                            add_result(relative)
                            break

                        if lines is None:
                            rendered = f"{relative}:{line_index + 1}:>{self._line_text(line)}"
                        else:
                            first = max(0, line_index - context)
                            last = min(len(lines), line_index + context + 1)
                            rendered_lines = []
                            for context_index in range(first, last):
                                marker = ">" if context_index == line_index else " "
                                rendered_lines.append(
                                    f"{relative}:{context_index + 1}:{marker}"
                                    f"{self._line_text(lines[context_index])}"
                                )
                            rendered = "\n".join(rendered_lines)
                        if add_result(rendered):
                            break
                finally:
                    if lines is None:
                        stream.close()
            except OSError:
                continue

            if output_mode == "count" and file_match_count and not stopped():
                add_result(f"{relative}:{file_match_count}")

            if has_more:
                break

        timed_out = not stop_event.is_set() and time.monotonic() >= deadline
        exact_total = not has_more and not timed_out

        return {
            "selected": matches,
            "matched_results": matched_results,
            "scanned_files": scanned_files,
            "has_more": has_more,
            "output_limited": output_limited,
            "timed_out": timed_out,
            "cancelled": stop_event.is_set(),
            "exact_total": exact_total,
        }

    async def execute(
        self,
        pattern: str,
        target: str = "content",
        path: str = ".",
        file_glob: str | None = None,
        limit: int | None = None,
        offset: int | None = None,
        output_mode: str = "content",
        context: int = 0,
        *,
        _event_queue: asyncio.Queue | None = None,
        _parent_tool_call_id: str | None = None,
    ) -> ToolResult:
        """Execute a bounded file-name or content search."""
        try:
            if not isinstance(pattern, str) or not pattern:
                return ToolResult(success=False, error="search_files requires a non-empty pattern")
            if target not in {"content", "files"}:
                return ToolResult(success=False, error="target must be 'content' or 'files'")
            if output_mode not in {"content", "files_only", "count"}:
                return ToolResult(success=False, error="Invalid output_mode")
            if (
                isinstance(offset, int)
                and not isinstance(offset, bool)
                and offset > MAX_SEARCH_OFFSET
            ):
                return ToolResult(
                    success=False,
                    error=(
                        f"offset must be at most {MAX_SEARCH_OFFSET:,}; narrow the path or "
                        "pattern instead of skipping an unbounded result set"
                    ),
                )
            offset, limit = _normalize_search_pagination(offset, limit)
            context = max(0, min(context if isinstance(context, int) else 0, 10))
            search_path = self._resolve_path(path)
            user_home = Path.home().resolve()
            if (
                search_path.resolve() == user_home
                and self.workspace_dir.resolve() != user_home
            ):
                return ToolResult(
                    success=False,
                    error=(
                        "BROAD_HOME_SEARCH_BLOCKED: Recursive search from the entire user "
                        "home is not allowed. Do not retry the same scope with another tool. "
                        "Use the project directory or the location named by the user "
                        "(for example ~/Desktop); ask for the location only if it is unknown."
                    ),
                )
            denied = self._permission_error(search_path)
            if denied:
                return denied
            if not search_path.exists():
                candidates = (
                    home_relative_path_candidates(
                        path,
                        active_roots=(self.relative_root_dir, self.workspace_dir),
                    )
                    if self._can_inspect_home_path_candidates()
                    else []
                )
                error = f"Search path not found: {path}"
                if candidates:
                    rendered = "\n".join(
                        f"- `{candidate['path']}` ({candidate['basis']})"
                        for candidate in candidates
                    )
                    error += (
                        "\nStructurally matching existing path candidate(s):\n"
                        f"{rendered}\n"
                        "If a candidate matches the user's intent, retry search_files "
                        "with this absolute path. Permissions will be checked on that call."
                    )
                return ToolResult(
                    success=False,
                    error=error,
                    raw_output={
                        "code": "PATH_NOT_FOUND",
                        "path": path,
                        "path_candidates": candidates,
                    },
                )

            if target == "content":
                try:
                    re.compile(pattern)
                except re.error as exc:
                    return ToolResult(success=False, error=f"Invalid search regex: {exc}")

            stop_event = threading.Event()
            deadline = time.monotonic() + self.search_timeout_seconds
            worker = asyncio.create_task(
                asyncio.to_thread(
                    self._search_sync,
                    pattern=pattern,
                    target=target,
                    search_path=search_path,
                    file_glob=file_glob,
                    limit=limit,
                    offset=offset,
                    output_mode=output_mode,
                    context=context,
                    result_char_budget=(
                        MAX_SEARCH_OUTPUT_CHARS - SEARCH_OUTPUT_HINT_RESERVE_CHARS
                    ),
                    stop_event=stop_event,
                    deadline=deadline,
                )
            )
            queue = _event_queue if _event_queue is not None else self._event_queue
            try:
                scan: dict[str, Any] | None = None
                while not worker.done():
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        stop_event.set()
                        worker.cancel()
                        scan = {
                            "selected": [],
                            "matched_results": 0,
                            "scanned_files": 0,
                            "has_more": False,
                            "output_limited": False,
                            "timed_out": True,
                            "cancelled": False,
                            "exact_total": False,
                        }
                        break
                    done, _pending = await asyncio.wait(
                        {worker}, timeout=min(self.heartbeat_seconds, remaining)
                    )
                    if done:
                        break
                    if queue is not None:
                        queue.put_nowait(
                            ProgressEvent(
                                step=0,
                                activity={"code": "searchScanning", "name": str(search_path)},
                                content=(
                                    f"search_files is still scanning {search_path}; "
                                    "the search remains cancellable."
                                ),
                            )
                        )
                if scan is None:
                    scan = await worker
            except asyncio.CancelledError:
                stop_event.set()
                await asyncio.gather(worker, return_exceptions=True)
                raise

            selected = scan["selected"]
            output_limited = bool(scan.get("output_limited", False))
            truncated = scan["has_more"] or scan["timed_out"]
            content = "\n".join(selected)
            matched = scan["matched_results"]
            if not selected and matched:
                if target == "files" or output_mode in {"files_only", "count"}:
                    unit = "matching file" if matched == 1 else "matching files"
                else:
                    unit = "match" if matched == 1 else "matches"
                if scan["exact_total"]:
                    content = f"Found {matched} {unit} in total. This page is empty (offset={offset})."
                else:
                    content = f"Found at least {matched} {unit}. No results returned for offset={offset}."
            elif not selected and scan["exact_total"]:
                content = "No matches found."
            if scan["has_more"]:
                next_offset = offset + len(selected)
                limit_label = (
                    "output budget reached; " if output_limited else ""
                )
                content += (
                    f"\n\n[Hint: {limit_label}showing results "
                    f"{offset + 1}-{offset + len(selected)} with more available. "
                    f"Use offset={next_offset}, limit={limit} to continue.]"
                )
            if scan["timed_out"] and selected:
                content += (
                    f"\n\n[Warning: search timed out after {self.search_timeout_seconds:g} seconds. "
                    "Partial results are shown; narrow the search before retrying.]"
                )
            elif scan["timed_out"]:
                detail = content or "No results were returned."
                content = (
                    f"Search timed out after {self.search_timeout_seconds:g} seconds. "
                    f"{detail} Narrow the path, pattern, or file_glob."
                )
            if len(content) > MAX_SEARCH_OUTPUT_CHARS:
                content = content[:MAX_SEARCH_OUTPUT_CHARS]

            limit_reason = None
            if scan["timed_out"]:
                limit_reason = "search_timeout"
            elif output_limited:
                limit_reason = "output_budget"
            elif scan["has_more"]:
                limit_reason = "result_limit"

            return ToolResult(
                success=True,
                content=content,
                raw_output={
                    "target": target,
                    "path": str(search_path),
                    "total_matches": matched if scan["exact_total"] else None,
                    "matched_through": matched,
                    "total_is_exact": scan["exact_total"],
                    "returned_matches": len(selected),
                    "truncated": truncated,
                    "next_offset": offset + len(selected) if truncated else None,
                    "scanned_files": scan["scanned_files"],
                    "timed_out": scan["timed_out"],
                    "output_limited": output_limited,
                    "output_chars": len(content),
                    "max_output_chars": MAX_SEARCH_OUTPUT_CHARS,
                    "limit_reason": limit_reason,
                },
            )
        except Exception as exc:
            return ToolResult(success=False, content="", error=str(exc))


@dataclass(slots=True)
class _PendingTextWrite:
    """One path-keyed write transaction hidden from the model interface."""

    target: Path
    temporary: Path
    next_index: int = 0
    size_bytes: int = 0
    chunk_hashes: dict[int, str] = field(default_factory=dict)
    conflict_batch: object | None = None
    conflicted_chunks: set[int] = field(default_factory=set)
    source_version: tuple[int, int, str] | None = None

    def replay_instruction(self) -> str:
        return (
            f"In a later response, replay the original accepted content at chunk_index={min(self.conflicted_chunks)} "
            "with final=false before appending. If replacing the draft or unsure of the "
            "original, first call write_file on the same path with content='' and "
            "cancel=true, then restart at chunk_index=0. Do not delete the target."
        )

    def commit_retry_instruction(self, *, temporary: bool) -> str:
        retained = f"Chunk {self.next_index - 1} was retained."
        if self.next_index >= MAX_WRITE_FILE_CHUNKS:
            return (
                f"{retained} The chunk limit prevents another commit attempt. "
                "Keep a copy of the full content before cancelling and restarting with fewer chunks."
            )
        options = ", temporary=true" if temporary else ""
        return (
            f"{retained} Retry the commit with "
            f'chunk_index={self.next_index}, content="", final=true{options}.'
        )


@dataclass(slots=True)
class _CommittedTextWrite:
    """Terminal receipt retained for idempotent final-chunk replay."""

    final_chunk_index: int
    final_chunk_sha256: str
    file_sha256: str
    result: ToolResult


_active_write_context: ContextVar[ToolInvocationContext | None] = ContextVar(
    "write_file_context", default=None
)


class _WriteCompletionCheck:
    """Require writes attempted in this run to reach an atomic commit or explicit cancel."""

    def __init__(self, tool: WriteTool):
        self.tool = tool
        self.uncommitted: set[str] = set()

    def snapshot(self) -> dict:
        return {"version": 1, "uncommitted": sorted(self.uncommitted)}

    def observe(self, result: ToolResult) -> None:
        output = result.raw_output or {}
        raw_path = output.get("path")
        if not isinstance(raw_path, str):
            return
        norm_path = str(self.tool._target(raw_path))
        state = output.get("transaction_state")
        if state in {"committed", "cancelled"} and result.success:
            self.uncommitted.discard(norm_path)
        elif state in {"active", "discarded", "none"}:
            self.uncommitted.add(norm_path)

    async def check(self) -> CompletionIssue | None:
        if not self.uncommitted:
            return None
        instructions = []
        for path in sorted(self.uncommitted):
            state = self.tool._pending.get(self.tool._target(path))
            if state is not None and state.conflicted_chunks:
                instructions.append(f"{path}: {state.replay_instruction()}")
                continue
            index = state.next_index if state is not None else 0
            instructions.append(f"{path}: continue with chunk_index={index}")
        return CompletionIssue(
            "WRITE_FILE_UNCOMMITTED",
            "Uncommitted write_file output. Finish the remaining content and set "
            "final=true on the last chunk, or pass content='' and cancel=true "
            "to abandon or replace the pending draft; "
            + "; ".join(instructions),
        )


class WriteTool(FileChangeReceiptMixin, Tool):
    """Atomically write a UTF-8 file in one call or ordered chunks."""

    aliases = ("write",)
    uses_invocation_context = True

    async def create_completion_gate(self, context: CompletionContext) -> _WriteCompletionCheck:
        return _WriteCompletionCheck(self)

    async def restore_completion_gate(self, context: CompletionContext, state: dict) -> _WriteCompletionCheck:
        if state.get("version") != 1 or not isinstance(state.get("uncommitted"), list):
            raise ValueError("Invalid write_file completion checkpoint")
        if not all(isinstance(path, str) for path in state["uncommitted"]):
            raise ValueError("Invalid write_file completion paths")
        gate = _WriteCompletionCheck(self)
        gate.uncommitted.update(str(self._target(path)) for path in state["uncommitted"])
        return gate

    async def _invoke_validated(self, arguments: dict, *, context: ToolInvocationContext | None):
        gate = (
            context.completion_gate
            if context is not None and isinstance(context.completion_gate, _WriteCompletionCheck)
            else None
        )
        token = _active_write_context.set(context)
        try:
            result = await super()._invoke_validated(arguments, context=context)
        finally:
            _active_write_context.reset(token)
        if gate is not None:
            gate.observe(result)
        return result

    def __init__(
        self,
        workspace_dir: str = ".",
        allow_full_access: bool = True,
        permission_engine: PermissionEngine | None = None,
        relative_root_dir: str | None = None,
        builtin_skills_dir: Path | None = None,
    ):
        """Initialize WriteTool with workspace directory.

        Args:
            workspace_dir: Security boundary for filesystem access
            allow_full_access: If False, restrict writes to workspace directory
            permission_engine: If provided, use capability-based permission checks
            relative_root_dir: Optional base directory for resolving relative paths
        """
        self.workspace_dir = Path(workspace_dir).absolute()
        self.relative_root_dir = (
            Path(relative_root_dir).absolute() if relative_root_dir else self.workspace_dir
        )
        self.allow_full_access = allow_full_access
        self._perm = permission_engine
        self._builtin_skills_dir = builtin_skills_dir
        self._pending: dict[Path, _PendingTextWrite] = {}
        self._committed: dict[Path, _CommittedTextWrite] = {}

    @property
    def name(self) -> str:
        return "write_file"

    @property
    def description(self) -> str:
        return (
            "Atomically write UTF-8 text to a file, replacing any existing file. "
            "Small files need only path and content. For a large file, send ordered "
            "chunks to the same path. Start a new transaction with chunk_index=0 and "
            "final=false; after an accepted chunk, continue from the next_chunk_index "
            "returned by that successful result. Set final=true on the last chunk. "
            "The target remains unchanged until the final chunk commits. Transactions "
            f"support at most {MAX_WRITE_FILE_CHUNKS:,} chunks and "
            f"{MAX_WRITE_FILE_BYTES:,} total UTF-8 bytes."
        )

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": (
                        "Prefer a path relative to the active file root "
                        "(the configured working root). Absolute paths are used exactly "
                        "as supplied."
                    ),
                },
                "content": {
                    "type": "string",
                    "description": "Complete file content or the current ordered chunk.",
                },
                "chunk_index": {
                    "type": "integer",
                    "minimum": 0,
                    "default": 0,
                    "description": "Zero-based chunk sequence number (default: 0).",
                },
                "final": {
                    "type": "boolean",
                    "default": True,
                    "description": (
                        "Commit after this content. Omit or use true for a complete "
                        "small file; use false until the last chunk of a large file."
                    ),
                },
                "temporary": {
                    "type": "boolean",
                    "default": False,
                    "description": "On the final chunk, explicitly mark a new disposable file for later approval-free exact rm. Does not grant cleanup rights over existing files or published deliverables.",
                },
                "cancel": {
                    "type": "boolean",
                    "default": False,
                    "description": (
                        "Discard an uncommitted transaction for path when that target "
                        "was intentionally abandoned; pass content=''."
                    ),
                },
            },
            "required": ["path", "content"],
            "additionalProperties": False,
        }

    def _target(self, path: str) -> Path:
        return _resolve_from_active_root(
            path,
            workspace_dir=self.workspace_dir,
            relative_root_dir=self.relative_root_dir,
        ).resolve(strict=False)

    def fork_for_child(self) -> WriteTool:
        # Keep the live permission engine, never share a partial write or a replay receipt.
        child = copy(self)
        child._pending = {}
        child._committed = {}
        return child

    def _permission_error(self, target: Path) -> ToolResult | None:
        from .attachment_versions import guard_unrestricted_tool
        if error := guard_unrestricted_tool(self, target, write=True):
            return ToolResult(success=False, error=error)
        if error := builtin_skill_write_error(target, self._builtin_skills_dir):
            return ToolResult(success=False, error=error)
        if self._perm:
            decision = self._perm.check(
                capability="filesystem.write",
                resource={"path": str(target)},
                tool_name=self.name,
            )
            if not decision.allowed:
                return ToolResult(
                    success=False,
                    error=decision.reason,
                    permission_request=decision.permission_request,
                )
        elif not self.allow_full_access:
            error = validate_path_in_workspace(target, self.workspace_dir)
            if error:
                return ToolResult(success=False, error=error)
        return check_child_write(target)

    @staticmethod
    def _write_bytes(path: Path, data: bytes, *, append: bool) -> None:
        with open_draft(path, append=append) as stream:
            written = stream.write(data)
            if written != len(data):
                raise OSError(
                    f"short write: expected {len(data)} bytes, wrote {written}"
                )
            stream.flush()
            os.fsync(stream.fileno())

    @staticmethod
    def _restore_temporary_size(path: Path, size: int) -> None:
        """Roll a failed append back to the last accepted byte boundary."""
        with path.open("r+b") as stream:
            stream.truncate(size)
            stream.flush()
            os.fsync(stream.fileno())

    @staticmethod
    def _sha256_file(path: Path) -> str:
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(block)
        return digest.hexdigest()

    def _start(self, target: Path) -> _PendingTextWrite:
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary = target.parent / f".{target.name}.box-agent-{uuid.uuid4().hex}.part"
        open_draft(temporary).close()
        from .attachment_versions import attachment_baseline
        state = _PendingTextWrite(target=target, temporary=temporary, source_version=attachment_baseline(self, target))
        self._committed.pop(target, None)
        self._pending[target] = state
        return state

    def _discard(self, state: _PendingTextWrite) -> str | None:
        """End a transaction even when its internal temp file cannot be removed."""
        cleanup_error: str | None = None
        try:
            state.temporary.unlink(missing_ok=True)
        except OSError as exc:
            cleanup_error = str(exc)
            _log.warning(
                "write_file/transaction_temp_cleanup_failed path=%s error=%s",
                state.temporary,
                exc,
            )
        finally:
            self._pending.pop(state.target, None)
        return cleanup_error

    @staticmethod
    def _active_transaction_output(
        state: _PendingTextWrite,
        *,
        output_type: str = "write_file_transaction_active",
    ) -> dict[str, Any]:
        return {
            "type": output_type,
            "path": str(state.target),
            "transaction_state": "active",
            "next_chunk_index": state.next_index,
            "size_bytes": state.size_bytes,
            "chunks": state.next_index,
            "final": False,
        }

    def _active_result(
        self,
        state: _PendingTextWrite,
        result: ToolResult,
    ) -> ToolResult:
        """Attach the authoritative retained-transaction state to a result."""
        raw_output = (
            dict(result.raw_output) if isinstance(result.raw_output, dict) else {}
        )
        transaction_output = self._active_transaction_output(state)
        transaction_output.update(raw_output)
        transaction_output["transaction_state"] = "active"
        transaction_output["path"] = str(state.target)
        transaction_output["next_chunk_index"] = state.next_index
        transaction_output["size_bytes"] = state.size_bytes
        transaction_output["chunks"] = state.next_index
        transaction_output["final"] = False
        return result.model_copy(update={"raw_output": transaction_output})

    def _retained_write_failure(
        self, state: _PendingTextWrite, exc: OSError, guidance: str,
    ) -> ToolResult:
        """Report an I/O failure with a known, recoverable draft."""
        error = f"WRITE_FILE_FAILED: {exc}"
        # A failed replacement can remove the draft if restoring its private
        # permissions also fails. Never advise appending to a missing draft.
        try:
            intact = state.temporary.stat().st_size == state.size_bytes
        except OSError:
            intact = False
        if not intact:
            return self._active_result(state, ToolResult(success=False, error=error))
        unit = "byte" if state.size_bytes == 1 else "bytes"
        return self._active_result(
            state,
            ToolResult(
                success=False,
                error=error,
                model_context=(
                    f"Error: {error}\nThe target file has not been committed. "
                    f"The active draft retains {state.size_bytes} {unit}.\n{guidance}"
                ),
            ),
        )

    def _discarded_result(
        self,
        state: _PendingTextWrite,
        error: str,
        *,
        reason: str,
        final: bool = True,
    ) -> ToolResult:
        """Discard a terminally invalid write and expose the transaction outcome."""
        raw_output = {
            "type": "write_file_transaction_discarded",
            "path": str(state.target),
            "transaction_state": "discarded",
            "transaction_discarded": True,
            "target_written": False,
            "reason": reason,
            "next_chunk_index": state.next_index,
            "size_bytes": state.size_bytes,
            "chunks": state.next_index,
            "final": final,
        }
        cleanup_error = self._discard(state)
        if cleanup_error is not None:
            raw_output["cleanup_error"] = cleanup_error
        return ToolResult(
            success=False,
            error=(
                f"{error} This transaction did not write the target. "
                "Do not delete the target to recover or restart. "
                "To abandon this output, call write_file for the same path "
                "with content='' and cancel=true."
            ),
            raw_output=raw_output,
        )

    def _conflict_result(
        self, state: _PendingTextWrite, *, changed_index: int | None = None,
    ) -> ToolResult:
        output: dict[str, Any] = {
            "action": "replay",
            "replay_chunk_index": min(state.conflicted_chunks),
            "restart_required": False,
            "target_written": False,
        }
        if changed_index is not None:
            error = f"WRITE_FILE_CHUNK_CONFLICT: chunk_index={changed_index} already has different content. "
            output.update(reason="chunk_conflict", chunk_index=changed_index)
        else:
            error = "WRITE_FILE_PRIOR_CHUNK_CONFLICT: an earlier conflict is unresolved. "
        return self._active_result(
            state, ToolResult(success=False, error=error + state.replay_instruction(), raw_output=output),
        )

    def _append_chunk(
        self,
        state: _PendingTextWrite,
        chunk_index: int,
        data: bytes,
        *,
        final: bool,
    ) -> ToolResult | None:
        try:
            temporary_size = state.temporary.stat().st_size
        except OSError as exc:
            return self._discarded_result(
                state,
                f"WRITE_FILE_TRANSACTION_TEMPORARY_UNAVAILABLE: {exc}",
                reason="transaction_temporary_unavailable",
                final=final,
            )
        if temporary_size != state.size_bytes:
            return self._discarded_result(
                state,
                (
                    "WRITE_FILE_TRANSACTION_SIZE_MISMATCH: expected "
                    f"{state.size_bytes} bytes, found {temporary_size}."
                ),
                reason="transaction_size_mismatch",
                final=final,
            )
        context = _active_write_context.get()
        batch = context.batch_token if context is not None else None
        if 0 <= chunk_index < state.next_index:
            if state.chunk_hashes[chunk_index] != hashlib.sha256(data).hexdigest():
                state.conflicted_chunks.add(chunk_index)
                state.conflict_batch = batch
                return self._conflict_result(state, changed_index=chunk_index)

            # A replay planned before the model saw the conflict cannot resolve it.
            if chunk_index in state.conflicted_chunks:
                if final or (batch is not None and state.conflict_batch is batch):
                    return self._conflict_result(state)
                state.conflicted_chunks.remove(chunk_index)
            receipt: dict[str, Any] = {
                "duplicate": True, "next_chunk_index": state.next_index, "action": "continue",
            }
            if state.conflicted_chunks:
                receipt.update(
                    action="replay",
                    replay_chunk_index=min(state.conflicted_chunks),
                    instruction=state.replay_instruction(),
                )
            return self._active_result(
                state,
                ToolResult(
                    success=True,
                    content=json.dumps(receipt),
                    raw_output={"type": "write_file_chunk", "chunk_index": chunk_index, **receipt},
                ),
            )
        if state.conflicted_chunks:
            return self._conflict_result(state)
        if chunk_index != state.next_index:
            return self._active_result(
                state,
                ToolResult(
                    success=False,
                    error=(
                        f"WRITE_FILE_CHUNK_OUT_OF_ORDER: expected {state.next_index}, "
                        f"got {chunk_index}."
                    ),
                ),
            )
        if not data and not final:
            return self._active_result(
                state,
                ToolResult(
                    success=False,
                    error=(
                        "WRITE_FILE_EMPTY_CHUNK: a non-final chunk must contain "
                        f"content. Retry chunk_index={state.next_index} with content."
                    ),
                    raw_output={"action": "continue", "restart_required": False},
                ),
            )
        if state.next_index >= MAX_WRITE_FILE_CHUNKS:
            return self._discarded_result(
                state,
                (
                    "WRITE_FILE_TOO_MANY_CHUNKS: limit is "
                    f"{MAX_WRITE_FILE_CHUNKS:,} chunks."
                ),
                reason="chunk_limit_reached",
                final=final,
            )
        if state.size_bytes + len(data) > MAX_WRITE_FILE_BYTES:
            return self._active_result(
                state,
                ToolResult(
                    success=False,
                    error=(
                        "WRITE_FILE_TOTAL_SIZE_EXCEEDED: limit is "
                        f"{MAX_WRITE_FILE_BYTES:,} UTF-8 bytes."
                    ),
                ),
            )
        try:
            self._write_bytes(state.temporary, data, append=True)
        except OSError as exc:
            try:
                self._restore_temporary_size(state.temporary, state.size_bytes)
            except OSError as rollback_exc:
                return self._discarded_result(
                    state,
                    (
                        f"WRITE_FILE_FAILED: {exc}; transaction rollback failed: "
                        f"{rollback_exc}"
                    ),
                    reason="chunk_write_rollback_failed",
                    final=final,
                )
            return self._retained_write_failure(
                state, exc,
                f"Chunk {chunk_index} was rolled back. Retry chunk_index={state.next_index} "
                f"with the original content and final={str(final).lower()}.",
            )
        state.chunk_hashes[chunk_index] = hashlib.sha256(data).hexdigest()
        state.next_index += 1
        state.size_bytes += len(data)
        return None

    async def _commit(self, state: _PendingTextWrite, *, temporary: bool = False) -> ToolResult:
        if error := await asyncio.to_thread(self._permission_error, state.target):
            return self._active_result(state, error)
        try:
            assembled_content = state.temporary.read_text(encoding="utf-8")
        except UnicodeError as exc:
            return self._discarded_result(
                state,
                f"WRITE_FILE_TRANSACTION_INVALID_UTF8: {exc}",
                reason="transaction_content_invalid_utf8",
            )
        placeholder_error = _model_history_placeholder_error(assembled_content)
        if placeholder_error:
            return self._discarded_result(
                state,
                placeholder_error,
                reason="model_history_placeholder",
            )
        bypass_error = detect_pptx_self_check_bypass(
            str(state.target), assembled_content
        )
        if bypass_error:
            return self._discarded_result(
                state,
                bypass_error,
                reason="pptx_self_check_bypass",
            )
        digest = self._sha256_file(state.temporary)
        try:
            before = await abefore_write(state.target)
        except ToolInvocationRejected:
            self._discard(state)
            raise
        backup_path = backup_file(state.target)
        if error := await asyncio.to_thread(self._permission_error, state.target):
            return self._active_result(state, error)
        from .attachment_versions import check_pinned_version
        if error := await asyncio.to_thread(check_pinned_version, state.target, state.source_version):
            return self._active_result(state, ToolResult(success=False, error=error))
        check_tool_cancellation()
        created = False
        try:
            # Exclusive creation distinguishes our new file from a concurrent
            # task's existing target. Unsupported hard links fall back to the
            # normal atomic replacement without granting cleanup ownership.
            os.link(state.temporary, state.target)
        except OSError:
            try:
                replace_preserving_access(state.temporary, state.target)
            except OSError as exc:
                return self._retained_write_failure(
                    state, exc, state.commit_retry_instruction(temporary=temporary),
                )
        else:
            state.temporary.unlink()
            created = True
        self._pending.pop(state.target, None)
        record_child_write(state.target)
        from .attachment_versions import record_unrestricted_write
        await asyncio.to_thread(record_unrestricted_write, self, state.target, digest)
        if self._perm:
            await asyncio.to_thread(self._perm.record_attachment_write, state.target, digest)
        result = ToolResult(
            success=True,
            content=(
                f"Successfully wrote {state.target} "
                f"({state.size_bytes} bytes, sha256={digest})."
            ),
            raw_output={
                "type": "intermediate_asset" if temporary else "artifact",
                "path": str(state.target),
                "transaction_state": "committed",
                "created": created,
                "temporary": temporary,
                "size_bytes": state.size_bytes,
                "sha256": digest,
                "chunks": state.next_index,
                "final": True,
                "backup_path": str(backup_path) if backup_path is not None else None,
            },
        )
        result = file_change_result(result, self.workspace_dir.resolve(), state.target, before, digest)
        final_chunk_index = state.next_index - 1
        self._committed[state.target] = _CommittedTextWrite(
            final_chunk_index=final_chunk_index,
            final_chunk_sha256=state.chunk_hashes[final_chunk_index],
            file_sha256=digest,
            result=result.model_copy(deep=True),
        )
        return result

    def _committed_replay(
        self,
        target: Path,
        chunk_index: int,
        data: bytes,
        *,
        final: bool,
    ) -> ToolResult | None:
        if not final:
            return None
        receipt = self._committed.get(target)
        if receipt is None or chunk_index != receipt.final_chunk_index:
            return None
        digest = hashlib.sha256(data).hexdigest()
        if digest == receipt.final_chunk_sha256:
            target_matches = (
                target.is_file()
                and self._sha256_file(target) == receipt.file_sha256
            )
            if not target_matches:
                if chunk_index > 0:
                    return ToolResult(
                        success=False,
                        error=(
                            "WRITE_FILE_COMMITTED_STATE_CHANGED: the committed target "
                            "no longer matches the final receipt."
                        ),
                        raw_output={
                            "type": "write_file_committed_state_changed",
                            "path": str(target),
                            "transaction_state": "none",
                            "final": True,
                        },
                    )
                return None
            replay = receipt.result.model_copy(deep=True)
            replay._external_file_changed = False
            raw = dict(replay.raw_output or {})
            raw.pop("file_changes_version", None)
            raw.pop("file_changes", None)
            raw["replayed"] = True
            return replay.model_copy(update={"raw_output": raw})
        if chunk_index > 0:
            return ToolResult(
                success=False,
                error=(
                    "WRITE_FILE_FINAL_CHUNK_CONFLICT: committed chunk_index="
                    f"{chunk_index} had different content. No transaction is active; "
                    "restart from chunk_index=0. restart_required=true."
                ),
                raw_output={
                    "type": "write_file_final_chunk_conflict",
                    "path": str(target),
                    "transaction_state": "none",
                    "next_chunk_index": 0,
                    "restart_required": True,
                    "action": "restart",
                    "final": True,
                },
            )
        return None

    async def execute(
        self,
        path: str,
        content: str,
        chunk_index: int | None = None,
        final: bool = True,
        temporary: bool = False,
        cancel: bool = False,
    ) -> ToolResult:
        """Write one complete file or advance a path-keyed chunk transaction."""
        state: _PendingTextWrite | None = None
        try:
            target = self._target(path)
            state = self._pending.get(target)
            # Cancelling only discards our own draft or restored checkpoint.
            # A conflict or revoked grant must not prevent abandoning the write.
            if cancel:
                if content != "":
                    err = ToolResult(
                        success=False,
                        error=(
                            "WRITE_FILE_CANCEL_WITH_CONTENT: cancel=true requires "
                            "empty content ('')."
                        ),
                    )
                    return self._active_result(state, err) if state is not None else err
                if temporary:
                    err = ToolResult(
                        success=False,
                        error=(
                            "WRITE_FILE_CANCEL_INVALID_OPTIONS: cancel=true cannot "
                            "be combined with temporary=true."
                        ),
                    )
                    return self._active_result(state, err) if state is not None else err
                context = _active_write_context.get()
                gate = context.completion_gate if context is not None else None
                has_gate_uncommitted = isinstance(gate, _WriteCompletionCheck) and str(target) in gate.uncommitted
                if state is None and not has_gate_uncommitted:
                    return ToolResult(
                        success=False,
                        error=(
                            "WRITE_FILE_TRANSACTION_NOT_FOUND: no uncommitted write "
                            f"for {target} to cancel."
                        ),
                        raw_output={
                            "type": "write_file_transaction_cancel_missing",
                            "path": str(target),
                            "cancelled": False,
                        },
                    )
                raw_output: dict[str, Any] = {
                    "type": "write_file_transaction_cancelled",
                    "path": str(target),
                    "transaction_state": "cancelled",
                    "cancelled": True,
                }
                if state is not None:
                    cleanup_error = self._discard(state)
                    if cleanup_error is not None:
                        raw_output["cleanup_error"] = cleanup_error
                return ToolResult(
                    success=True,
                    content=f"Cancelled uncommitted write_file transaction for {target}.",
                    raw_output=raw_output,
                )
            if error := await asyncio.to_thread(self._permission_error, target):
                return self._active_result(state, error) if state is not None else error
            if chunk_index is None:
                if state is not None and state.conflicted_chunks:
                    return self._conflict_result(state)
                if state is not None:
                    return self._active_result(
                        state,
                        ToolResult(
                            success=False,
                            error=(
                                "WRITE_FILE_CHUNK_INDEX_REQUIRED: an active transaction "
                                f"requires chunk_index={state.next_index}. "
                                "Accepted chunks were retained; retry with that index."
                            ),
                            raw_output={"action": "continue", "restart_required": False},
                        ),
                    )
                chunk_index = 0
            data = content.encode("utf-8")
            if state is None:
                replay = self._committed_replay(
                    target,
                    chunk_index,
                    data,
                    final=final,
                )
                if replay is not None:
                    return replay
                if chunk_index != 0 or (not data and not final):
                    reason = (
                        "A non-final chunk must contain content."
                        if not data
                        else "No active write transaction exists."
                    )
                    return ToolResult(
                        success=False,
                        error=(
                            "WRITE_FILE_TRANSACTION_NOT_FOUND: no active write for "
                            f"{target}. {reason} Restart with chunk_index=0; "
                            "non-final chunks need content. restart_required=true."
                        ),
                        raw_output={
                            "type": "write_file_transaction_missing",
                            "path": str(target),
                            "transaction_state": "none",
                            "next_chunk_index": 0,
                            "restart_required": True,
                            "action": "restart",
                            "final": final,
                        },
                    )
                state = self._start(target)
                started = True
            else:
                started = False

            append_result = self._append_chunk(
                state,
                chunk_index,
                data,
                final=final,
            )
            if append_result is not None:
                if (
                    started
                    and state.next_index == 0
                    and self._pending.get(state.target) is state
                ):
                    return self._discarded_result(
                        state,
                        append_result.error or "The initial write chunk was rejected.",
                        reason="initial_chunk_rejected",
                        final=final,
                    )
                return append_result
            if final:
                return await self._commit(state, temporary=temporary)
            return ToolResult(
                success=True,
                content=(
                    f"Accepted chunk {chunk_index} for {target}; "
                    "not committed. The target does not contain this draft yet. "
                    f"Continue write_file on the same path with chunk_index={state.next_index}. "
                    'Send the remaining text, or content="" if complete, with final=true on the last chunk. '
                    "Wait for commit before reading or running the file. Do not use internal staging files."
                ),
                raw_output={
                    "type": "write_file_chunk",
                    "path": str(target),
                    "transaction_state": "active",
                    "chunk_index": chunk_index,
                    "next_chunk_index": state.next_index,
                    "size_bytes": state.size_bytes,
                    "duplicate": False,
                    "final": False,
                },
            )
        except (OSError, UnicodeError) as exc:
            result = ToolResult(success=False, error=f"WRITE_FILE_FAILED: {exc}")
            if state is not None and self._pending.get(state.target) is state:
                return self._active_result(state, result)
            return result

    def discard_pending_writes(self, *, reason: str) -> list[dict[str, Any]]:
        """Discard live transactions and return structured lifecycle records."""
        discarded: list[dict[str, Any]] = []
        for state in list(self._pending.values()):
            raw_output = {
                "type": "write_file_transaction_discarded",
                "path": str(state.target),
                "transaction_state": "discarded",
                "transaction_discarded": True,
                "reason": reason,
                "next_chunk_index": state.next_index,
                "size_bytes": state.size_bytes,
                "chunks": state.next_index,
                "final": False,
            }
            cleanup_error = self._discard(state)
            if cleanup_error is not None:
                raw_output["cleanup_error"] = cleanup_error
            discarded.append(raw_output)
        return discarded

    def cleanup_pending_writes(self) -> list[str]:
        """Discard incomplete chunk transactions at the end of a session turn."""
        cleaned = [
            str(record["path"])
            for record in self.discard_pending_writes(reason="turn_cleanup")
        ]
        self._committed.clear()
        return cleaned


class AppendTool(FileChangeReceiptMixin, Tool):
    """Append content to a file."""

    uses_invocation_context = True

    async def _invoke_validated(self, arguments: dict, *, context: ToolInvocationContext | None):
        token = _active_write_context.set(context)
        try:
            return await super()._invoke_validated(arguments, context=context)
        finally:
            _active_write_context.reset(token)

    def __init__(
        self,
        workspace_dir: str = ".",
        allow_full_access: bool = True,
        permission_engine: PermissionEngine | None = None,
        relative_root_dir: str | None = None,
        builtin_skills_dir: Path | None = None,
    ):
        """Initialize AppendTool with workspace directory."""
        self.workspace_dir = Path(workspace_dir).absolute()
        self.relative_root_dir = (
            Path(relative_root_dir).absolute() if relative_root_dir else self.workspace_dir
        )
        self.allow_full_access = allow_full_access
        self._perm = permission_engine
        self._builtin_skills_dir = builtin_skills_dir

    @property
    def name(self) -> str:
        return "append_file"

    @property
    def description(self) -> str:
        return (
            "Append content to a file, creating it if it does not exist. "
            f"Keep each content chunk under {MAX_FILE_TOOL_CONTENT_CHARS_DISPLAY} "
            "characters; use multiple append calls when needed. To atomically replace "
            "a complete large artifact, use ordered write_file chunks."
        )

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "Absolute or relative path to the file",
                },
                "content": {
                    "type": "string",
                    "maxLength": MAX_FILE_TOOL_CONTENT_CHARS,
                    "description": (
                        "Content chunk to append. Keep this under "
                        f"{MAX_FILE_TOOL_CONTENT_CHARS_DISPLAY} characters. "
                        "Use multiple append calls when needed, or ordered write_file "
                        "chunks to atomically replace a complete artifact."
                    ),
                },
            },
            "required": ["path", "content"],
        }

    async def execute(self, path: str, content: str) -> ToolResult:
        """Execute append file."""
        try:
            file_path = _resolve_from_active_root(
                path,
                workspace_dir=self.workspace_dir,
                relative_root_dir=self.relative_root_dir,
            )

            if error := builtin_skill_write_error(file_path, self._builtin_skills_dir):
                return ToolResult(success=False, error=error)

            from .attachment_versions import guard_unrestricted_tool
            if error := await asyncio.to_thread(guard_unrestricted_tool, self, file_path, write=True):
                return ToolResult(success=False, error=error)

            if self._perm:
                decision = await asyncio.to_thread(self._perm.check,
                    capability="filesystem.write",
                    resource={"path": str(file_path)},
                    tool_name=self.name,
                )
                if not decision.allowed:
                    return ToolResult(
                        success=False,
                        error=decision.reason,
                        permission_request=decision.permission_request,
                    )
            elif not self.allow_full_access:
                error = validate_path_in_workspace(file_path, self.workspace_dir)
                if error:
                    return ToolResult(success=False, content="", error=error)

            placeholder_error = _model_history_placeholder_error(content)
            if placeholder_error:
                return ToolResult(success=False, content="", error=placeholder_error)

            size_error = _oversized_file_tool_argument_error(self.name, "content", content)
            if size_error:
                return ToolResult(success=False, content="", error=size_error)

            if error := check_child_write(file_path):
                return error
            existed = file_path.exists()
            from .attachment_versions import attachment_baseline, check_pinned_version
            source_version = attachment_baseline(self, file_path)
            prepared = await run_session_io(self._prepare_append, file_path, existed, content)
            if isinstance(prepared, ToolResult):
                return prepared
            original, expected, before, digest = prepared

            await acapture_before_bytes(file_path, original if existed else None)
            await run_session_io(backup_file, file_path)
            file_path.parent.mkdir(parents=True, exist_ok=True)
            if self._perm:
                decision = await asyncio.to_thread(self._perm.check, "filesystem.write", {"path": str(file_path)}, tool_name=self.name)
                if not decision.allowed:
                    return ToolResult(success=False, error=decision.reason, permission_request=decision.permission_request)
            if error := await asyncio.to_thread(guard_unrestricted_tool, self, file_path, write=True):
                return ToolResult(success=False, error=error)
            if error := await asyncio.to_thread(check_pinned_version, file_path, source_version):
                return ToolResult(success=False, error=error)
            external = not file_path.resolve().is_relative_to(self.workspace_dir.resolve())
            result = ToolResult(
                success=True,
                content=f"Successfully appended to {file_path}",
                raw_output={"type": "artifact", "path": str(file_path)},
            )
            context = _active_write_context.get()

            def record_commit() -> None:
                # The write is committed even if version bookkeeping outlasts
                # cancellation. Only final verification can claim a file change.
                if context is not None and context.interruption_receipt is not None:
                    context.interruption_receipt.committed_result = result.model_copy()

            check_tool_cancellation()
            if child_file_versions.get() is not None:
                if error := await run_session_io(
                    _replace_child_file, file_path.resolve(), expected, on_commit=record_commit,
                ):
                    return error
            else:
                with file_path.open("a", encoding="utf-8") as f:
                    f.write(content)
                if external:
                    record_commit()
            from .attachment_versions import record_unrestricted_write
            await run_session_io(record_unrestricted_write, self, file_path, digest)
            if self._perm:
                await run_session_io(self._perm.record_attachment_write, file_path, digest)
            if external:
                return await run_session_io(
                    file_change_result, result, self.workspace_dir, file_path, before, digest, verify_current=True,
                )
            # No cancellation point during the workspace version-2 receipt handoff.
            return file_change_result(result, self.workspace_dir, file_path, before, digest, verify_current=True)
        except ToolInvocationRejected:
            raise
        except Exception as e:
            return ToolResult(success=False, content="", error=str(e))

    @staticmethod
    def _prepare_append(
        file_path: Path, existed: bool, content: str,
    ) -> tuple[bytes, bytes, str | None, str] | ToolResult:
        original = file_path.read_bytes() if existed else b""
        existing = original.decode("utf-8")
        if error := detect_pptx_self_check_bypass(str(file_path), f"{existing}\n{content}"):
            return ToolResult(success=False, error=error)
        if existed and not content:
            return ToolResult(success=True, content=f"Successfully appended to {file_path}")
        expected = original + content.replace("\n", os.linesep).encode("utf-8")
        before = hashlib.sha256(original).hexdigest() if existed else None
        return original, expected, before, hashlib.sha256(expected).hexdigest()


def _edit_destination(path: Path) -> Path:
    """Use the existing entry's spelling for Edit/Patch, including parent directories."""
    if sys.platform != "darwin":
        return path.resolve() if os.name == "nt" else path

    # On macOS resolve() follows symlinks but preserves the caller's case.
    # Ask the filesystem for the actual name, without reading any file data.
    import fcntl

    if not path.is_file():
        return path
    fd = os.open(path, os.O_EVTONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        name = fcntl.fcntl(fd, fcntl.F_GETPATH, bytes(1024)).split(b"\0", 1)[0]
        actual = Path(os.fsdecode(name))
        if actual != path and not actual.samefile(path):
            raise OSError("File changed while resolving its name. Retry the edit.")
        return actual
    finally:
        os.close(fd)


def _file_stamp(info: os.stat_result) -> tuple[int, ...]:
    # On Windows, stat and fstat can report creation and change time respectively
    # as ctime after another name is added. Compare the same clock on both sides.
    stamp = getattr(info, "st_birthtime_ns", info.st_ctime_ns) if os.name == "nt" else info.st_ctime_ns
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, stamp)


# A fresh observation map follows each delegated run, including its I/O workers.
child_file_versions: ContextVar[dict[Path, tuple[int, ...]] | None] = ContextVar("child_file_versions", default=None)


def check_child_write(target: Path) -> ToolResult | None:
    versions = child_file_versions.get()
    if versions is None:
        return None
    target = target.resolve()
    try:
        current = _file_stamp(target.stat())
    except FileNotFoundError:
        current = None
    if versions.get(target) != current:
        return ToolResult(
            success=False, raw_output={"code": "FS_STALE_VERSION", "path": str(target)},
            error=f"FS_STALE_VERSION: Read {target} with read_file and reconcile the latest contents before writing.",
        )
    return None


def record_child_write(target: Path) -> None:
    versions = child_file_versions.get()
    if versions is not None:
        versions[target] = _file_stamp(target.stat())


def _replace_child_file(
    target: Path, data: bytes, *, on_commit: Callable[[], None] | None = None,
) -> ToolResult | None:
    with draft_bytes(target, data) as draft:
        if error := check_child_write(target):
            return error
        check_tool_cancellation()
        replace_preserving_access(draft, target)
        if on_commit is not None:
            on_commit()
        record_child_write(target)
    return None


@dataclass(frozen=True, slots=True)
class _PreparedEdit:
    original: bytes
    encoded: bytes
    before_sha256: str
    stamp: tuple[int, ...]
    replacements: int
    remaining: int


def _decode_text(data: bytes, *, final: bool = True, encoding: str = "auto") -> tuple[str, str]:
    """Prefer UTF-8. Only infer GBK from reversible Chinese text."""
    utf = "utf-8-sig" if data.startswith(codecs.BOM_UTF8) else "utf-8"
    try:
        if encoding != "gbk" or utf == "utf-8-sig":
            return codecs.getincrementaldecoder(utf)().decode(data, final=final), utf
    except UnicodeDecodeError as error:
        # A truncated UTF-8 character can also be valid GBK. Require an
        # explicit encoding for ambiguous input rather than silently writing it.
        if utf == "utf-8-sig" or error.reason == "unexpected end of data":
            raise
    decoder = codecs.getincrementaldecoder("gbk")()
    text = decoder.decode(data, final=final)
    if (encoding != "gbk" and not re.search(r"[\u3400-\u9fff]", text)) or (
        text.encode("gbk") + decoder.getstate()[0] != data
    ):
        raise UnicodeError("Cannot identify text encoding")
    return text, "gbk"


def _encoding_parameter() -> dict[str, Any]:
    return {
        "type": "string", "enum": ["auto", "gbk"], "default": "auto",
        "description": "Use gbk only for known GBK files when automatic detection is ambiguous.",
    }


def _lf(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _replace_preserving_newlines(text: str, old: str, new: str, count: int) -> str:
    """Match read_file's LF view, leaving all non-matching bytes alone."""
    if "\r" not in text or ("\n" not in old and "\n" not in new):
        return text.replace(old, new, count)
    if "\n" not in text:
        return text.replace(old.replace("\n", "\r"), new.replace("\n", "\r"), count)
    if text.count("\n") == text.count("\r\n") == text.count("\r"):
        return text.replace(old.replace("\n", "\r\n"), new.replace("\n", "\r\n"), count)
    # Don't let two adjacent LF tokens match the two halves of one CRLF.
    newline = r"(?:\r\n|\r(?!\n)|(?<!\r)\n)"
    pattern = newline.join(re.escape(part) for part in old.split("\n"))
    fallback = re.search(newline, text).group()

    def replacement(match: re.Match[str]) -> str:
        endings = iter(re.findall(newline, match.group()))
        return re.sub("\n", lambda _: next(endings, fallback), new)

    return re.sub(pattern, replacement, text, count=0 if count == -1 else count)


class EditTool(FileChangeReceiptMixin, Tool):
    """Edit file by replacing text."""

    aliases = ("edit",)

    def _direct_file_target(self, arguments: dict) -> Path:
        target = super()._direct_file_target(arguments)
        try:
            return _edit_destination(target)
        except OSError as exc:
            raise ToolInvocationRejected("EDIT_PATH_ERROR", str(exc)) from exc

    def __init__(
        self,
        workspace_dir: str = ".",
        allow_full_access: bool = True,
        permission_engine: PermissionEngine | None = None,
        relative_root_dir: str | None = None,
        builtin_skills_dir: Path | None = None,
    ):
        """Initialize EditTool with workspace directory.

        Args:
            workspace_dir: Security boundary for filesystem access
            allow_full_access: If False, restrict edits to workspace directory
            permission_engine: If provided, use capability-based permission checks
            relative_root_dir: Optional base directory for resolving relative paths
        """
        self.workspace_dir = Path(workspace_dir).absolute()
        self.relative_root_dir = (
            Path(relative_root_dir).absolute() if relative_root_dir else self.workspace_dir
        )
        self.allow_full_access = allow_full_access
        self._perm = permission_engine
        self._builtin_skills_dir = builtin_skills_dir

    @property
    def name(self) -> str:
        return "edit_file"

    @property
    def description(self) -> str:
        return (
            "Read first. Replace a non-empty, exact substring (old_str) within or across lines. "
            "Preserve whitespace. Include context for a unique match or set replace_all=true to "
            "change every occurrence. Trust write_verified=true for the exact edit and remaining "
            "old_str count. Do not repeat these checks with shell commands or rereads. "
            "Verify other requirements separately."
        )

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "Absolute or relative path to the file",
                },
                "old_str": {
                    "type": "string",
                    "maxLength": MAX_FILE_TOOL_CONTENT_CHARS,
                    "minLength": 1,
                    "description": "Exact text to replace, unique unless replace_all is true",
                },
                "new_str": {
                    "type": "string",
                    "maxLength": MAX_FILE_TOOL_CONTENT_CHARS,
                    "description": "Replacement string (use for refactoring, renaming, etc.)",
                },
                "replace_all": {
                    "type": "boolean",
                    "default": False,
                    "description": "Replace every non-overlapping occurrence.",
                },
                "encoding": _encoding_parameter(),
            },
            "required": ["path", "old_str", "new_str"],
        }

    async def execute(
        self, path: str, old_str: str, new_str: str, replace_all: bool = False,
        encoding: str = "auto",
    ) -> ToolResult:
        """Execute edit file."""
        try:
            if not isinstance(replace_all, bool):
                return ToolResult(success=False, error="replace_all must be a boolean.")

            # Resolve relative paths from the session cwd.
            file_path = _resolve_from_active_root(
                path,
                workspace_dir=self.workspace_dir,
                relative_root_dir=self.relative_root_dir,
            )
            if not file_path.exists() and not Path(path).is_absolute():
                workspace_candidate = self.workspace_dir / path
                if workspace_candidate.exists():
                    file_path = workspace_candidate

            from .attachment_versions import guard_unrestricted_tool
            if error := await asyncio.to_thread(guard_unrestricted_tool, self, file_path, write=True):
                return ToolResult(success=False, error=error)
            # Path validation
            if error := builtin_skill_write_error(file_path, self._builtin_skills_dir):
                return ToolResult(success=False, error=error)
            if self._perm:
                decision = await asyncio.to_thread(self._perm.check,
                    capability="filesystem.write",
                    resource={"path": str(file_path)},
                    tool_name=self.name,
                )
                if not decision.allowed:
                    return ToolResult(
                        success=False,
                        error=decision.reason,
                        permission_request=decision.permission_request,
                    )
            elif not self.allow_full_access:
                error = validate_path_in_workspace(file_path, self.workspace_dir)
                if error:
                    return ToolResult(success=False, content="", error=error)

            if error := check_child_write(file_path):
                return error
            if not file_path.exists():
                return ToolResult(
                    success=False,
                    content="",
                    error=f"File not found: {path}",
                )

            if not old_str:
                return ToolResult(success=False, error="old_str must not be empty.")

            placeholder_error = _model_history_placeholder_error(old_str, new_str)
            if placeholder_error:
                return ToolResult(success=False, content="", error=placeholder_error)

            for argument_name, value in (("old_str", old_str), ("new_str", new_str)):
                size_error = _oversized_file_tool_argument_error(
                    self.name, argument_name, value
                )
                if size_error:
                    return ToolResult(success=False, content="", error=size_error)

            from .attachment_versions import attachment_baseline
            source_version = await run_session_io(attachment_baseline, self, file_path)
            target = file_path.resolve()
            prepared = await run_session_io(
                self._prepare_edit, target, old_str, new_str, replace_all, encoding,
            )
            if isinstance(prepared, ToolResult):
                return prepared
            await acapture_before_bytes(target, prepared.original)
            return await run_session_io(self._commit_edit, file_path, target, prepared, source_version)
        except ToolInvocationRejected:
            raise
        except Exception as e:
            return ToolResult(success=False, content="", error=str(e))

    @staticmethod
    def _prepare_edit(
        file_path: Path, old_str: str, new_str: str, replace_all: bool, encoding: str,
    ) -> ToolResult | _PreparedEdit:
        if not file_path.is_file():
            return ToolResult(success=False, error="Cannot edit a non-regular file.")
        with file_path.open("rb") as stream:
            stamp = _file_stamp(os.fstat(stream.fileno()))
            original = stream.read()
        before = hashlib.sha256(original).hexdigest()
        if b"\x00" in original:
            return ToolResult(success=False, error="Cannot edit binary or NUL-containing text.")
        try:
            text, encoding = _decode_text(original, encoding=encoding)
        except UnicodeError:
            return ToolResult(success=False, error="Cannot safely decode file. For known GBK text, specify encoding='gbk'.")
        content = _lf(text)
        old_str, new_str = _lf(old_str), _lf(new_str)
        bypass_error = detect_pptx_self_check_bypass(
            str(file_path), f"{content}\n{old_str}\n{new_str}"
        )
        if bypass_error:
            return ToolResult(success=False, content="", error=bypass_error)

        count = content.count(old_str)
        if not count:
            return ToolResult(
                success=False,
                content="",
                error=f"Text not found in file: {file_path}. No changes made. "
                      "Use read_file and copy the exact text, including whitespace. "
                      "For an inline edit, old_str can be a unique substring.",
            )

        if not replace_all and (count > 1 or content.find(old_str) != content.rfind(old_str)):
            matches = f"{count} non-overlapping matches" if count > 1 else "at least 2 overlapping matches"
            return ToolResult(
                success=False,
                error=f"Found {matches} for old_str in {file_path}. No changes made. "
                      "Include surrounding text in old_str and new_str to select one match, "
                      "or set replace_all=true to replace all non-overlapping matches.",
            )
        if old_str == new_str:
            return ToolResult(
                success=True,
                content=f"No write to {file_path}. Replacements: 0. remaining_matches={count}, write_verified=false.",
                raw_output={"replacements": 0, "remaining_matches": count, "write_verified": False},
            )

        byte_limit = max(len(original), MAX_WRITE_FILE_BYTES)
        if replace_all is True and len(new_str) > len(old_str):
            growth = count * (len(new_str) - len(old_str))
            if len(content) + growth > byte_limit:
                return ToolResult(success=False, error="Replacement exceeds the file write size limit.")
        new_content = _replace_preserving_newlines(
            text, old_str, new_str, -1 if replace_all is True else 1,
        )
        normalized = _lf(new_content)
        if "\r" in text and "\n" in text and normalized != content.replace(old_str, new_str, count):
            return ToolResult(
                success=False, error="Change would merge line endings. Include adjacent lines. No changes made.",
            )
        try:
            encoded = new_content.encode(encoding)
        except UnicodeEncodeError:
            return ToolResult(
                success=False, error=f"Replacement cannot be encoded as {encoding.upper()}. File unchanged.",
            )
        if replace_all is True and len(encoded) > byte_limit:
            return ToolResult(success=False, error="Replacement exceeds the file write size limit.")
        # A replacement can introduce old_str again, including across a boundary.
        remaining = normalized.count(old_str)
        return _PreparedEdit(original, encoded, before, stamp, count, remaining)

    def _commit_edit(
        self, file_path: Path, target: Path, edit: _PreparedEdit,
        source_version: tuple[int, int, str] | None,
    ) -> ToolResult:
        from .attachment_versions import check_pinned_version, guard_unrestricted_tool, record_unrestricted_write

        stale = "File changed while editing. No changes made. Read it again with read_file before retrying."
        if file_path.resolve() != target or file_hash(target) != edit.before_sha256:
            return ToolResult(success=False, error=stale)
        check_tool_cancellation()
        backup_file(target)
        if self._perm:
            decision = self._perm.check("filesystem.write", {"path": str(file_path)}, tool_name=self.name)
            if not decision.allowed:
                return ToolResult(success=False, error=decision.reason, permission_request=decision.permission_request)
        if error := guard_unrestricted_tool(self, file_path, write=True):
            return ToolResult(success=False, error=error)
        if error := check_pinned_version(file_path, source_version):
            return ToolResult(success=False, error=error)
        if file_path.resolve() != target or _file_stamp(target.stat()) != edit.stamp:
            return ToolResult(success=False, error=stale)
        check_tool_cancellation()
        if child_file_versions.get() is not None:
            if error := _replace_child_file(target, edit.encoded):
                return error
        else:
            target.write_bytes(edit.encoded)
        digest = hashlib.sha256(edit.encoded).hexdigest()
        record_unrestricted_write(self, file_path, digest)
        if self._perm:
            self._perm.record_attachment_write(file_path, digest)

        count = edit.replacements
        result = file_change_result(
            ToolResult(
                success=True,
                raw_output={"type": "artifact", "path": str(file_path), "replacements": count},
            ),
            self.workspace_dir.resolve(), target, edit.before_sha256,
            digest, verify_current=True,
        )
        # A verified receipt already checks the bytes on disk against the expected edit.
        raw = result.raw_output
        if not raw.get("file_changes"):
            raw.update(write_verified=False, remaining_matches=None)
            result.content = (
                f"Wrote {file_path}. Replacements: {count}. write_verified=false. "
                "Current contents unconfirmed. Read the file before relying on this edit or retrying."
            )
            return result

        raw.update(write_verified=True, remaining_matches=edit.remaining)
        result.content = (
            f"Successfully edited {file_path}. Replacements: {count}. "
            f"remaining_matches={edit.remaining} (old_str), write_verified=true. "
            "On-disk bytes match the exact replacement, including all untouched content."
        )
        return result
