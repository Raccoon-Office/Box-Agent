"""Bounded ripgrep-backed search tools for code-agent sessions."""

from __future__ import annotations

import asyncio
import base64
import json
import math
import os
import shutil
import time
from collections.abc import AsyncIterator
from contextlib import aclosing, suppress
from dataclasses import dataclass
from fnmatch import fnmatchcase
from functools import lru_cache
from pathlib import Path
from subprocess import list2cmdline
from typing import TYPE_CHECKING, Any, Mapping

from .base import Tool, ToolResult
from .process_cleanup import await_cleanup, start_cleanup
from .safety import validate_path_in_workspace

if TYPE_CHECKING:
    from .permissions import PermissionEngine


DEFAULT_RESULT_LIMIT = 100
MAX_RESULT_LIMIT = 200
MAX_OUTPUT_CHARS = 50_000
MAX_LINE_CHARS = 2_000
MAX_RECORD_BYTES = 1024 * 1024
MAX_STDERR_BYTES = 8 * 1024
DEFAULT_TIMEOUT_SECONDS = 60.0
_FILTER_TYPE = "boxagent"
_MAX_GLOB_ALTERNATIVES = 256
_MAX_SEARCH_TARGETS = 128
_MAX_SEARCH_TARGET_BYTES = 16 * 1024
_MAX_SEARCH_COMMAND_CHARS = 32_767 if os.name == "nt" else None
_DISCOVERY_BATCH_WAIT_SECONDS = 0.05
_PROCESS_CLEANUP_TIMEOUT = 5.0


def _unescaped(value: str, start: int = 0):
    """Yield ``(index, character)`` pairs, skipping backslash-escaped characters."""

    index = start
    while index < len(value):
        if value[index] == "\\":
            index += 2
            continue
        yield index, value[index]
        index += 1


def _brace_choices(value: str) -> list[str]:
    choices: list[str] = []
    depth = 0
    start = 0
    for index, character in _unescaped(value):
        if character == "{":
            depth += 1
        elif character == "}":
            depth = max(0, depth - 1)
        elif character == "," and depth == 0:
            choices.append(value[start:index])
            start = index + 1
    choices.append(value[start:])
    return choices


def _expand_braces(pattern: str) -> tuple[str, ...]:
    """Expand ripgrep-style brace alternatives with a defensive size bound."""

    pending = [pattern]
    expanded: list[str] = []
    while pending:
        if len(pending) + len(expanded) > _MAX_GLOB_ALTERNATIVES:
            raise ValueError(
                f"glob pattern exceeds {_MAX_GLOB_ALTERNATIVES} brace alternatives"
            )
        value = pending.pop()
        search_from = 0
        while True:
            opening = next(
                (i for i, ch in _unescaped(value, search_from) if ch == "{"), -1
            )
            if opening < 0:
                expanded.append(value)
                break
            depth = 0
            closing = -1
            for index, character in _unescaped(value, opening):
                if character == "{":
                    depth += 1
                elif character == "}":
                    depth -= 1
                    if depth == 0:
                        closing = index
                        break
            if closing < 0:
                expanded.append(value)
                break
            choices = _brace_choices(value[opening + 1 : closing])
            if len(choices) < 2:
                search_from = closing + 1
                continue
            replacements = [
                value[:opening] + choice + value[closing + 1 :]
                for choice in choices
            ]
            if (
                len(pending) + len(expanded) + len(replacements)
                > _MAX_GLOB_ALTERNATIVES
            ):
                raise ValueError(
                    f"glob pattern exceeds {_MAX_GLOB_ALTERNATIVES} brace alternatives"
                )
            pending.extend(reversed(replacements))
            break
    return tuple(expanded)


def _normalize_glob_pattern(pattern: str) -> str:
    while pattern.startswith("./"):
        pattern = pattern[2:]
    return pattern


def _to_fnmatch(part: str) -> str:
    """Translate ripgrep character classes and escapes to fnmatch syntax."""

    translated: list[str] = []
    index = 0
    while index < len(part):
        character = part[index]
        if character == "[":
            start = index + 1
            negated = start < len(part) and part[start] in "!^"
            first_member = start + int(negated)
            search_from = first_member + int(part[first_member:first_member + 1] == "]")
            # Backslashes inside rg character classes are literal members,
            # not escapes. Preserve them instead of applying the outer rule.
            closing = part.find("]", search_from)
            if closing >= 0:
                members = part[start:closing]
                if members.startswith("^"):
                    members = "!" + members[1:]
                translated.append("[" + members + "]")
                index = closing + 1
                continue
        if character == "\\" and index + 1 < len(part):
            escaped = part[index + 1]
            translated.append(f"[{escaped}]" if escaped in "*?[" else escaped)
            index += 2
            continue
        translated.append(character)
        index += 1
    return "".join(translated)


def _compile_file_patterns(pattern: str) -> tuple[tuple[str, ...], ...]:
    return tuple(
        tuple(
            part if part == "**" else _to_fnmatch(part)
            for part in expanded.split("/")
            if part
        )
        for expanded in _expand_braces(_normalize_glob_pattern(pattern))
    )


def _file_filter_args(
    pattern: str, compiled_patterns: tuple[tuple[str, ...], ...]
) -> list[str]:
    """Let ripgrep filter name globs; path globs are filtered during discovery.

    Escaped patterns are also post-filtered only: ripgrep treats ``\\`` as a
    path separator rather than an escape on Windows.
    """

    if "\\" in pattern or any(len(parts) > 1 for parts in compiled_patterns):
        return []
    return [
        f"--type-add={_FILTER_TYPE}:{_normalize_glob_pattern(pattern)}",
        f"--type={_FILTER_TYPE}",
    ]


def _recursive_file_filter_args(pattern: str) -> list[str]:
    """Compile literal-prefix/**/simple-name globs without whitelisting paths."""
    if "\\" in pattern or len(pattern) > _MAX_SEARCH_TARGET_BYTES:
        return []
    prefix: tuple[str, ...] | None = None
    names: list[str] = []
    for alternative in _expand_braces(_normalize_glob_pattern(pattern)):
        parts = tuple(part for part in alternative.split("/") if part)
        if len(parts) < 2 or parts[-2] != "**":
            return []
        directories, name = parts[:-2], parts[-1]
        if any(
            part in {".", ".."}
            or any(not ch.isascii() or not (ch.isalnum() or ch in "._-") for ch in part)
            for part in directories
        ):
            return []
        if "**" in name or any(
            not ch.isascii() or not (ch.isalnum() or ch in "._-*") for ch in name
        ):
            return []
        if prefix is not None and directories != prefix:
            return []
        prefix = directories
        names.append(name)
    assert prefix is not None
    # Prefix components must be directories. Otherwise the type filter could
    # admit a same-named file when a directory disappears during the search.
    if any(fnmatchcase(directory, name) for directory in prefix for name in names):
        return []

    filters = [f"--type-add={_FILTER_TYPE}:{name}" for name in dict.fromkeys(names)]
    filters.append(f"--type={_FILTER_TYPE}")
    filter_bytes = sum(len(arg) + 1 for arg in filters)

    def append(arg: str) -> bool:
        nonlocal filter_bytes
        filter_bytes += len(arg) + 1
        if filter_bytes > _MAX_SEARCH_TARGET_BYTES:
            return False
        filters.append(arg)
        return True

    parent = "/"
    for directory in prefix:
        # Exclude shorter names, different characters and longer names at
        # this depth. Negative globs prune siblings without overriding ignores.
        for index, char in enumerate(directory):
            if index and not append(f"--glob=!{parent}{directory[:index]}"):
                return []
            if not append(f"--glob=!{parent}{directory[:index]}[!{char}]*"):
                return []
        if not append(f"--glob=!{parent}{directory}?*"):
            return []
        parent += directory + "/"
    return filters if filter_bytes <= _MAX_SEARCH_TARGET_BYTES else []


def _matches_file_pattern(
    raw_path: str, compiled_patterns: tuple[tuple[str, ...], ...]
) -> bool:
    path_parts = tuple(
        part
        for part in raw_path.replace("\\", "/").removeprefix("./").split("/")
        if part
    )
    if not path_parts:
        return False

    for pattern_parts in compiled_patterns:
        if not pattern_parts:
            continue
        if len(pattern_parts) == 1:
            if fnmatchcase(path_parts[-1], pattern_parts[0]):
                return True
            continue

        @lru_cache(maxsize=None)
        def matches(pattern_index: int, path_index: int) -> bool:
            if pattern_index == len(pattern_parts):
                return path_index == len(path_parts)
            part = pattern_parts[pattern_index]
            if part == "**":
                return matches(pattern_index + 1, path_index) or (
                    path_index < len(path_parts)
                    and matches(pattern_index, path_index + 1)
                )
            return (
                path_index < len(path_parts)
                and fnmatchcase(path_parts[path_index], part)
                and matches(pattern_index + 1, path_index + 1)
            )

        if matches(0, 0):
            return True
    return False


def _literal_file_glob(path: str) -> str:
    """Anchor one discovered filename without giving glob metacharacters meaning."""
    escapes = {
        "[": "[[]", "]": "[]]", "*": "[*]", "?": "[?]",
        "{": "[{]", "}": "[}]", "\\": "[\\]",
    }
    relative = Path(path).as_posix().removeprefix("./")
    return "/" + "".join(escapes.get(char, char) for char in relative)


def _content_search_args(pattern: str, filters: list[str], targets: list[str]) -> list[str]:
    return [
        "--no-config", "--no-messages", "--color=never", "--hidden",
        "--json", *filters, "--glob=!**/.git/**", "--", pattern, *targets,
    ]


def _windows_command_chars(args: list[str]) -> int:
    """Count CreateProcess UTF-16 code units, including quoting and the final NUL."""
    return len(list2cmdline(args).encode("utf-16-le")) // 2 + 1


def _json_data_bytes(value: Any) -> bytes | None:
    """Return raw bytes for ripgrep's ``{"text": ...}`` / ``{"bytes": ...}`` data."""

    if not isinstance(value, dict):
        return None
    if isinstance(value.get("text"), str):
        return value["text"].encode("utf-8")
    if isinstance(value.get("bytes"), str):
        try:
            return base64.b64decode(value["bytes"], validate=True)
        except (ValueError, TypeError):
            return None
    return None


@dataclass
class _SearchStatus:
    timed_out: bool = False
    partial: bool = False
    oversized_record: bool = False
    undecodable_paths: bool = False
    has_results: bool = False
    error: ToolResult | None = None


def resolve_ripgrep_executable(
    runtime_env: Mapping[str, str] | None = None,
) -> str | None:
    """Resolve the OfficeV3-injected or system ripgrep executable."""

    configured = (runtime_env or {}).get("BOX_AGENT_RG") or os.environ.get(
        "BOX_AGENT_RG"
    )
    if configured:
        candidate = Path(configured).expanduser()
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate.resolve())
    return shutil.which("rg")


class _RipgrepTool(Tool):
    parallel_safe = True
    max_result_size_chars = math.inf

    def __init__(
        self,
        *,
        workspace_dir: str,
        executable: str,
        allow_full_access: bool = True,
        permission_engine: PermissionEngine | None = None,
        relative_root_dir: str | None = None,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    ) -> None:
        self.workspace_dir = Path(workspace_dir).absolute()
        self.relative_root_dir = (
            Path(relative_root_dir).absolute()
            if relative_root_dir
            else self.workspace_dir
        )
        self.executable = executable
        self.allow_full_access = allow_full_access
        self._perm = permission_engine
        self.timeout_seconds = max(0.01, float(timeout_seconds))

    def _resolve_path(self, raw_path: str) -> Path:
        path = Path(raw_path).expanduser()
        return path.absolute() if path.is_absolute() else self.relative_root_dir / path

    def _is_git_metadata(self, path: Path) -> bool:
        """Whether ``path`` (or the real path a symlink points to) is inside ``.git``."""

        workspace = self.workspace_dir
        if ".git" in workspace.parts or ".git" in workspace.resolve().parts:
            return False
        return (
            ".git" in Path(os.path.normpath(path)).parts
            or ".git" in path.resolve().parts
        )

    def _permission_error(self, path: Path) -> ToolResult | None:
        if self._perm:
            decision = self._perm.check(
                capability="filesystem.read",
                resource={"path": str(path)},
                tool_name=self.name,
            )
            if not decision.allowed:
                return ToolResult(
                    success=False,
                    error=decision.reason,
                    permission_request=decision.permission_request,
                )
        elif not self.allow_full_access:
            error = validate_path_in_workspace(path, self.workspace_dir)
            if error:
                return ToolResult(success=False, error=error)
        return None

    def _validate_search_path(
        self, raw_path: str, *, require_directory: bool
    ) -> tuple[Path | None, ToolResult | None]:
        search_path = self._resolve_path(raw_path)
        user_home = Path.home().resolve()
        if (
            search_path.resolve() == user_home
            and self.workspace_dir.resolve() != user_home
        ):
            return None, ToolResult(
                success=False,
                error=(
                    "BROAD_HOME_SEARCH_BLOCKED: Recursive search from the entire user "
                    "home is not allowed. Do not retry the same scope with another tool. "
                    "Use the project directory or the location named by the user "
                    "(for example ~/Desktop); ask for the location only if it is unknown."
                ),
            )
        if self._is_git_metadata(search_path):
            return None, ToolResult(
                success=False,
                error=(
                    "Searching Git metadata (.git) is not supported; use git "
                    "commands through bash instead."
                ),
            )
        denied = self._permission_error(search_path)
        if denied:
            return None, denied
        if not search_path.exists():
            return None, ToolResult(
                success=False, error=f"Search path not found: {raw_path}"
            )
        if require_directory and not search_path.is_dir():
            return None, ToolResult(
                success=False, error=f"glob path must be a directory: {raw_path}"
            )
        return search_path, None

    def _display_path(self, cwd: Path, raw_path: str) -> str:
        absolute = (cwd / raw_path).absolute()
        try:
            return absolute.relative_to(self.relative_root_dir).as_posix()
        except ValueError:
            return str(absolute)

    @staticmethod
    def _normalize_limit(limit: int) -> int:
        if not isinstance(limit, int):
            return DEFAULT_RESULT_LIMIT
        return max(1, min(limit, MAX_RESULT_LIMIT))

    @staticmethod
    async def _read_stderr(stream: asyncio.StreamReader) -> str:
        retained = bytearray()
        truncated = False
        while True:
            chunk = await stream.read(4096)
            if not chunk:
                break
            remaining = MAX_STDERR_BYTES - len(retained)
            if remaining > 0:
                retained.extend(chunk[:remaining])
            if len(chunk) > remaining:
                truncated = True
        suffix = "\n...[stderr truncated]" if truncated else ""
        return bytes(retained).decode("utf-8", errors="replace") + suffix

    @staticmethod
    async def _stop_process(process: asyncio.subprocess.Process, *readers: asyncio.Task) -> None:
        owned_readers = getattr(process, "_box_agent_cleanup_readers", None)
        if owned_readers is None:
            owned_readers = process._box_agent_cleanup_readers = set()
        owned_readers.update(readers)

        async def stop() -> None:
            async def drain_stdout() -> None:
                if process.stdout is not None:
                    while await process.stdout.read(64 * 1024):
                        pass

            # A paused stdout pipe can keep wait() pending after the child exits.
            drain_task = asyncio.create_task(drain_stdout())
            try:
                try:
                    if process.returncode is None:
                        with suppress(ProcessLookupError):
                            process.terminate()
                    await asyncio.wait_for(process.wait(), timeout=1.0)
                except asyncio.TimeoutError:
                    with suppress(ProcessLookupError):
                        process.kill()
                    await process.wait()
                await drain_task
            finally:
                for reader in (*owned_readers, drain_task):
                    reader.cancel()
                await asyncio.gather(*owned_readers, drain_task, return_exceptions=True)

        task = getattr(process, "_box_agent_cleanup_task", None)
        if task is None:
            task = process._box_agent_cleanup_task = start_cleanup(
                stop(), name="ripgrep-process-cleanup", owner=("ripgrep", id(process)),
            )
        await await_cleanup(task, timeout=_PROCESS_CLEANUP_TIMEOUT)

    @staticmethod
    def _exit_status(
        returncode: int | None, *, has_results: bool, stderr: str
    ) -> tuple[ToolResult | None, bool]:
        """Map ripgrep's exit code to ``(error, partial)``.

        Exit code 2 also covers per-path I/O errors (unreadable directories,
        locked files), which ``--no-messages`` keeps silent. Keep whatever was
        found in that case instead of discarding it as a failed search.
        """
        if returncode in {0, 1}:
            return None, False
        if returncode == 2 and (has_results or not stderr.strip()):
            return None, True
        return (
            ToolResult(
                success=False,
                error=stderr.strip() or f"ripgrep failed with exit code {returncode}",
            ),
            False,
        )

    async def _spawn(
        self, *, cwd: Path, args: list[str]
    ) -> tuple[asyncio.subprocess.Process | None, ToolResult | None]:
        try:
            process = await asyncio.create_subprocess_exec(
                self.executable,
                *args,
                cwd=str(cwd),
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                limit=MAX_RECORD_BYTES,
            )
        except (FileNotFoundError, OSError) as exc:
            return None, ToolResult(
                success=False, error=f"ripgrep is unavailable: {exc}"
            )
        return process, None


class GlobTool(_RipgrepTool):
    """Find non-ignored files with a native ripgrep glob filter."""

    @property
    def name(self) -> str:
        return "glob"

    @property
    def description(self) -> str:
        return (
            "Find files by glob pattern with ripgrep. Patterns are relative to the selected "
            "search path and support forms such as 'src/**/*.ts' and '*.{ts,tsx}'. "
            "Basename-only patterns match files at any depth; this tool does not return "
            "directories. Do not use glob('*') to inspect a directory; use a read-only, "
            "non-recursive Bash directory listing instead. Includes hidden files, skips "
            ".git, respects ignore files, and returns bounded paths. Put a known "
            "directory in path rather than in the pattern to limit the scan."
        )

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "pattern": {
                    "type": "string",
                    "minLength": 1,
                    "description": (
                        "Glob pattern relative to path, such as '**/*.py', "
                        "'src/**/*.ts', or '*.{ts,tsx}'"
                    ),
                },
                "path": {
                    "type": "string",
                    "default": ".",
                    "description": "Directory to search relative to the active project root",
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": MAX_RESULT_LIMIT,
                    "default": DEFAULT_RESULT_LIMIT,
                },
            },
            "required": ["pattern"],
            "additionalProperties": False,
        }

    async def execute(
        self,
        pattern: str,
        path: str = ".",
        limit: int = DEFAULT_RESULT_LIMIT,
    ) -> ToolResult:
        if not isinstance(pattern, str) or not pattern:
            return ToolResult(success=False, error="glob requires a non-empty pattern")
        search_path, error = self._validate_search_path(path, require_directory=True)
        if error:
            return error
        assert search_path is not None

        try:
            compiled_patterns = _compile_file_patterns(pattern)
        except ValueError as exc:
            return ToolResult(success=False, error=str(exc))
        normalized_limit = self._normalize_limit(limit)
        args = [
            "--no-config",
            "--no-messages",
            "--color=never",
            "--hidden",
            "--null",
            "--files",
            *_file_filter_args(pattern, compiled_patterns),
            "--glob=!**/.git/**",
            ".",
        ]
        process, spawn_error = await self._spawn(cwd=search_path, args=args)
        if spawn_error:
            return spawn_error
        assert process is not None and process.stdout is not None
        assert process.stderr is not None

        stderr_task = asyncio.create_task(self._read_stderr(process.stderr))
        deadline = time.monotonic() + self.timeout_seconds
        files: list[str] = []
        output_chars = 0
        truncated = False
        timed_out = False
        undecodable_paths = False
        try:
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    timed_out = True
                    break
                try:
                    raw_record = await asyncio.wait_for(
                        process.stdout.readuntil(b"\0"), timeout=remaining
                    )
                except asyncio.IncompleteReadError as exc:
                    raw_record = exc.partial
                except asyncio.TimeoutError:
                    timed_out = True
                    break
                if not raw_record:
                    break
                try:
                    relative = raw_record.rstrip(b"\0").decode("utf-8")
                except UnicodeDecodeError:
                    undecodable_paths = True
                    continue
                if not relative:
                    continue
                if not _matches_file_pattern(relative, compiled_patterns):
                    continue
                display_path = self._display_path(search_path, relative)
                if len(files) >= normalized_limit:
                    truncated = True
                    break
                extra_chars = len(display_path) + (1 if files else 0)
                if output_chars + extra_chars > MAX_OUTPUT_CHARS - 200:
                    truncated = True
                    break
                files.append(display_path)
                output_chars += extra_chars

            if truncated or timed_out:
                await self._stop_process(process)
            else:
                await process.wait()
            stderr = await stderr_task
        except asyncio.CancelledError:
            await self._stop_process(process, stderr_task)
            raise
        finally:
            if process.returncode is None:
                await self._stop_process(process, stderr_task)

        partial = False
        if not truncated and not timed_out and process.returncode not in {0, 1}:
            exit_error, partial = self._exit_status(
                process.returncode, has_results=bool(files), stderr=stderr
            )
            if exit_error:
                return exit_error

        content = "\n".join(files) or "No files found."
        if truncated:
            content += (
                "\n\n[Hint: Results are incomplete because the result limit was reached. "
                "Narrow path or pattern before drawing conclusions. Do not retry with '*' "
                "to inspect directory structure.]"
            )
        if timed_out:
            content += (
                f"\n\n[Warning: glob timed out after {self.timeout_seconds:g} seconds; "
                "partial results are shown.]"
            )
        if partial:
            content += (
                "\n\n[Warning: some files or directories could not be read; "
                "results may be incomplete.]"
            )
        if undecodable_paths:
            content += (
                "\n\n[Warning: non-UTF-8 paths were skipped because replacing bytes "
                "would identify a different file; results are incomplete.]"
            )
        model_context = None
        incomplete = truncated or timed_out or partial or undecodable_paths
        if incomplete:
            reason = (
                "timed out"
                if timed_out
                else "result limit reached"
                if truncated
                else "some paths could not be read"
                if partial
                else "non-UTF-8 paths were skipped"
            )
            model_context = (
                f"[Incomplete glob results: {reason}; pattern={pattern}; "
                f"path={search_path}; returned={len(files)}. "
                "These are examples, not all matches. Narrow path or pattern and "
                "search again before drawing conclusions. Do not use '*' for "
                "directory listing.]\n"
                + "\n".join(files[:10])
            )
        return ToolResult(
            success=True,
            content=content,
            model_context=model_context,
            program_data=None if incomplete else files,
            raw_output={
                "path": str(search_path),
                "returned_files": len(files),
                "truncated": incomplete,
                "files": files,
            },
        )


class GrepTool(_RipgrepTool):
    """Search non-ignored file contents with ripgrep regular expressions."""

    # Let shared result storage bound model history and preserve recoverable output.
    max_result_size_chars = None

    @property
    def name(self) -> str:
        return "grep"

    @property
    def description(self) -> str:
        return (
            "Search file contents with ripgrep regular expressions. Optionally filter files "
            "with an include glob relative to the selected search path while retaining "
            "ignore-file semantics. Includes hidden files and skips .git. Supports path "
            "and brace patterns. The include glob selects files before their contents "
            "are searched; put a known directory in path to narrow file discovery."
        )

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "pattern": {
                    "type": "string",
                    "minLength": 1,
                    "description": "Regular expression to search for",
                },
                "path": {
                    "type": "string",
                    "default": ".",
                    "description": "Directory or file relative to the active project root",
                },
                "include": {
                    "type": "string",
                    "minLength": 1,
                    "description": (
                        "Optional file glob relative to path, such as '*.py', "
                        "'src/**/*.ts', or '*.{ts,tsx}'"
                    ),
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": MAX_RESULT_LIMIT,
                    "default": DEFAULT_RESULT_LIMIT,
                },
            },
            "required": ["pattern"],
            "additionalProperties": False,
        }

    def _direct_search_filters(
        self, pattern: str, include: str | None,
        compiled_include: tuple[tuple[str, ...], ...] | None,
    ) -> list[str]:
        if include is None or compiled_include is None:
            return []
        filters = _file_filter_args(include, compiled_include)
        if filters:
            return filters
        filters = _recursive_file_filter_args(include)
        if (filters and _MAX_SEARCH_COMMAND_CHARS is not None
                and _windows_command_chars([
                    self.executable, *_content_search_args(pattern, filters, ["."]),
                ]) > _MAX_SEARCH_COMMAND_CHARS):
            return []
        return filters

    async def _search_batches(
        self,
        search_path: Path,
        pattern: str,
        include: str | None,
        compiled_include: tuple[tuple[str, ...], ...] | None,
        deadline: float,
        status: _SearchStatus,
    ) -> AsyncIterator[list[str]]:
        """Select non-ignored files before searching their contents, in bounded batches."""
        if compiled_include is None:
            yield ["." if search_path.is_dir() else search_path.name]
            return
        assert include is not None
        if not search_path.is_dir():
            yield (
                [search_path.name]
                if _matches_file_pattern(search_path.name, compiled_include) else ["-"]
            )
            return
        if self._direct_search_filters(pattern, include, compiled_include):
            # Equivalent native filters avoid discovery and repeated walks.
            yield ["."]
            return

        process, status.error = await self._spawn(cwd=search_path, args=[
            "--no-config", "--no-messages", "--color=never", "--hidden",
            "--null", "--files",
            "--glob=!**/.git/**", ".",
        ])
        if status.error:
            return
        assert process is not None and process.stdout is not None
        assert process.stderr is not None
        stderr_task = asyncio.create_task(self._read_stderr(process.stderr))
        batch: list[str] = []
        batch_bytes = 0
        batch_chars = 0
        batch_started: float | None = None
        base_chars = _windows_command_chars([
            self.executable, *_content_search_args(pattern, [], ["."]),
        ])
        found = False
        read_task: asyncio.Task[bytes] | None = None
        try:
            while True:
                now = time.monotonic()
                remaining = deadline - now
                if remaining <= 0:
                    status.timed_out = True
                    break
                if batch_started is not None:
                    flush_remaining = batch_started + _DISCOVERY_BATCH_WAIT_SECONDS - now
                    if flush_remaining <= 0:
                        yield batch
                        batch, batch_bytes, batch_chars, batch_started = [], 0, 0, None
                        continue
                    remaining = min(remaining, flush_remaining)
                if read_task is None:
                    read_task = asyncio.create_task(process.stdout.readuntil(b"\0"))
                done, _ = await asyncio.wait({read_task}, timeout=remaining)
                if not done:
                    continue
                try:
                    record = read_task.result()
                except asyncio.IncompleteReadError as exc:
                    record = exc.partial
                finally:
                    read_task = None
                if not record:
                    break
                try:
                    relative = record.rstrip(b"\0").decode("utf-8")
                except UnicodeDecodeError:
                    status.undecodable_paths = True
                    continue
                if not _matches_file_pattern(relative, compiled_include):
                    continue
                # This includes the escaped glob, quoting and its separating space.
                path_chars = _windows_command_chars([f"--glob={_literal_file_glob(relative)}"])
                path_bytes = 2 * len(record) + 2
                if (_MAX_SEARCH_COMMAND_CHARS is not None
                        and base_chars + path_chars > _MAX_SEARCH_COMMAND_CHARS):
                    status.error = ToolResult(
                        success=False,
                        error="Search pattern and file filter exceed the command-line limit; narrow the search.",
                    )
                    return
                if batch and (
                    len(batch) >= _MAX_SEARCH_TARGETS
                    or batch_bytes + path_bytes > _MAX_SEARCH_TARGET_BYTES
                    or (_MAX_SEARCH_COMMAND_CHARS is not None
                        and base_chars + batch_chars + path_chars > _MAX_SEARCH_COMMAND_CHARS)
                ):
                    yield batch
                    batch, batch_bytes, batch_chars, batch_started = [], 0, 0, None
                if batch_started is None:
                    batch_started = time.monotonic()
                batch.append(relative)
                batch_bytes += path_bytes
                batch_chars += path_chars
                found = True
            if status.timed_out:
                return
            await process.wait()
            stderr = await stderr_task
            status.error, partial = self._exit_status(
                process.returncode, has_results=found, stderr=stderr,
            )
            status.partial |= partial
            if status.error:
                return
            if batch:
                yield batch
            elif not found:
                # Validate the regex even when the include selects no files.
                # stdin is DEVNULL, so this never falls back to searching cwd.
                yield ["-"]
        finally:
            if read_task is not None:
                read_task.cancel()
            await self._stop_process(process, stderr_task, *([read_task] if read_task else []))

    async def _search_records(
        self,
        search_path: Path,
        pattern: str,
        include: str | None,
        compiled_include: tuple[tuple[str, ...], ...] | None,
        deadline: float,
        status: _SearchStatus,
    ) -> AsyncIterator[bytes]:
        cwd = search_path if search_path.is_dir() else search_path.parent
        async with aclosing(self._search_batches(
            search_path, pattern, include, compiled_include, deadline, status,
        )) as batches:
            async for targets in batches:
                if time.monotonic() >= deadline:
                    status.timed_out = True
                    return
                filter_args = self._direct_search_filters(pattern, include, compiled_include)
                if (
                    search_path.is_dir() and compiled_include is not None
                    and not filter_args and targets != ["-"]
                ):
                    # Walk recursively so rg keeps its no-follow semantics even
                    # if a discovered file or parent becomes a symlink meanwhile.
                    filter_args = [f"--glob={_literal_file_glob(path)}" for path in targets]
                    targets = ["."]
                process, status.error = await self._spawn(
                    cwd=cwd, args=_content_search_args(pattern, filter_args, targets),
                )
                if status.error:
                    return
                assert process is not None and process.stdout is not None
                assert process.stderr is not None
                stderr_task = asyncio.create_task(self._read_stderr(process.stderr))
                try:
                    while True:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            status.timed_out = True
                            break
                        try:
                            record = await asyncio.wait_for(
                                process.stdout.readline(), timeout=remaining,
                            )
                        except asyncio.TimeoutError:
                            status.timed_out = True
                            break
                        except ValueError:
                            status.oversized_record = True
                            continue
                        if not record:
                            break
                        yield record
                    if status.timed_out:
                        return
                    await process.wait()
                    stderr = await stderr_task
                    status.error, partial = self._exit_status(
                        process.returncode, has_results=status.has_results, stderr=stderr,
                    )
                    status.partial |= partial
                    if status.error:
                        return
                finally:
                    await self._stop_process(process, stderr_task)

    async def execute(
        self,
        pattern: str,
        path: str = ".",
        include: str | None = None,
        limit: int = DEFAULT_RESULT_LIMIT,
    ) -> ToolResult:
        if not isinstance(pattern, str) or not pattern:
            return ToolResult(success=False, error="grep requires a non-empty pattern")
        if include is not None and (not isinstance(include, str) or not include):
            return ToolResult(success=False, error="include must be a non-empty string")
        search_path, error = self._validate_search_path(path, require_directory=False)
        if error:
            return error
        assert search_path is not None

        try:
            compiled_include = (
                _compile_file_patterns(include) if include is not None else None
            )
        except ValueError as exc:
            return ToolResult(success=False, error=str(exc))
        normalized_limit = self._normalize_limit(limit)
        cwd = search_path if search_path.is_dir() else search_path.parent
        deadline = time.monotonic() + self.timeout_seconds
        status = _SearchStatus()
        matches: list[dict[str, Any]] = []
        rendered: list[str] = []
        output_chars = 0
        truncated = False
        async with aclosing(self._search_records(
            search_path, pattern, include, compiled_include, deadline, status,
        )) as records:
            async for raw_line in records:
                try:
                    event = json.loads(raw_line)
                except (UnicodeDecodeError, json.JSONDecodeError):
                    continue
                if event.get("type") != "match":
                    continue
                data = event.get("data", {})
                path_bytes = _json_data_bytes(data.get("path"))
                line_bytes = _json_data_bytes(data.get("lines"))
                line_number = data.get("line_number")
                submatches = data.get("submatches") or []
                if (
                    path_bytes is None
                    or line_bytes is None
                    or not isinstance(line_number, int)
                ):
                    continue
                try:
                    raw_path = path_bytes.decode("utf-8")
                except UnicodeDecodeError:
                    status.undecodable_paths = True
                    continue
                text = line_bytes.decode("utf-8", errors="replace")
                if compiled_include is not None and not _matches_file_pattern(
                    raw_path, compiled_include
                ):
                    continue
                if len(matches) >= normalized_limit:
                    truncated = True
                    break
                first = (
                    submatches[0]
                    if submatches and isinstance(submatches[0], dict)
                    else {}
                )
                start = first.get("start")
                column = (
                    len(line_bytes[:start].decode("utf-8", errors="replace"))
                    + 1
                    if isinstance(start, int)
                    else 1
                )
                preview = text.rstrip("\r\n")
                if len(preview) > MAX_LINE_CHARS:
                    preview_start = max(0, min(
                        column - 1 - MAX_LINE_CHARS // 4,
                        len(preview) - MAX_LINE_CHARS,
                    ))
                    preview = (
                        ("... " if preview_start else "")
                        + preview[preview_start:preview_start + MAX_LINE_CHARS]
                        + "... [line truncated]"
                    )
                display_path = self._display_path(cwd, raw_path)
                line = f"{display_path}:{line_number}:{column}:{preview}"
                extra_chars = len(line) + (1 if rendered else 0)
                if output_chars + extra_chars > MAX_OUTPUT_CHARS - 200:
                    truncated = True
                    break
                matches.append(
                    {
                        "path": display_path,
                        "line": line_number,
                        "column": column,
                        "text": preview,
                    }
                )
                rendered.append(line)
                output_chars += extra_chars
                status.has_results = True

        if status.error:
            return status.error
        timed_out = status.timed_out
        partial = status.partial
        oversized_record = status.oversized_record
        undecodable_paths = status.undecodable_paths

        content = "\n".join(rendered) or "No matches found."
        if truncated:
            content += "\n\n[Hint: result limit reached; more matches available.]"
        if timed_out:
            content += (
                f"\n\n[Warning: grep timed out after {self.timeout_seconds:g} seconds; "
                "partial results are shown.]"
            )
        if partial:
            content += (
                "\n\n[Warning: some files or directories could not be read; "
                "results may be incomplete.]"
            )
        if oversized_record:
            content += "\n\n[Warning: one or more oversized matching lines were skipped.]"
        if undecodable_paths:
            content += (
                "\n\n[Warning: non-UTF-8 paths were skipped because replacing bytes "
                "would identify a different file; results are incomplete.]"
            )
        if truncated or timed_out or partial or undecodable_paths or oversized_record:
            reason = (
                "timed out"
                if timed_out
                else "result limit reached"
                if truncated
                else "some paths could not be read"
                if partial
                else "non-UTF-8 paths were skipped"
                if undecodable_paths
                else "oversized matching lines were skipped"
            )
            content = (
                f"[Incomplete grep results: {reason}; pattern={pattern}; "
                f"path={search_path}; include={include}; returned={len(matches)}. "
                "Search coverage is incomplete. Narrow path or pattern and "
                "search again before drawing conclusions.]\n"
                + content
            )
        return ToolResult(
            success=True,
            content=content,
            raw_output={
                "path": str(search_path),
                "returned_matches": len(matches),
                "truncated": (
                    truncated or timed_out or partial or undecodable_paths or oversized_record
                ),
                "matches": matches,
            },
        )
