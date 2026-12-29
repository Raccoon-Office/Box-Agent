"""Bounded text-file reading tool."""

from __future__ import annotations

import asyncio
import codecs
import hashlib
import math
import os
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, BinaryIO

from ...context_resources import (
    CONTEXT_RESOURCE_RAW_KEY,
    ResourceDescriptor,
    classify_read_resource,
)
from ...session_log import run_session_io
from ..base import Tool, ToolInvocationContext, ToolResult
from ..file_tools import (
    _binary_file_error, _decode_text, _encoding_parameter, _file_stamp, _resolve_from_active_root, child_file_versions,
)
from ..safety import validate_path_in_workspace

if TYPE_CHECKING:
    from ..attachment_versions import AttachmentVersions
    from ..permissions import PermissionEngine
    from ..schema_validation import ToolArgumentIssue


DEFAULT_READ_LIMIT = 500
MAX_READ_LINES = 2_000
MAX_READ_CHARS = 100_000
READ_BLOCK_BYTES = 64 * 1024
READ_FRAGMENT_BYTES = 16 * 1024
_program_read_window: ContextVar[tuple[str, int] | None] = ContextVar("program_read_window", default=None)
_BLOCKED_POSIX_DEVICES = {
    "/dev/full", "/dev/null", "/dev/random", "/dev/stdin", "/dev/tty",
    "/dev/urandom", "/dev/zero",
}
_BLOCKED_WINDOWS_DEVICE_NAMES = {
    "aux", "clock$", "con", "nul", "prn",
    *(f"com{i}" for i in range(1, 10)),
    *(f"lpt{i}" for i in range(1, 10)),
}


def _normalize_read_pagination(
    offset: int | None,
    limit: int | None,
) -> tuple[int, int]:
    """Return bounded 1-indexed pagination values."""
    normalized_offset = offset if isinstance(offset, int) and not isinstance(offset, bool) else 1
    normalized_limit = limit if isinstance(limit, int) and not isinstance(limit, bool) else DEFAULT_READ_LIMIT
    return max(1, normalized_offset), max(1, min(normalized_limit, MAX_READ_LINES))


@dataclass
class _ReadPage:
    lines: list[str]
    source_chars: int
    selected_chars: int
    selected_lines: int
    total_lines: int
    start_byte: int
    content_version: str
    replacement_seen: bool
    eof_newline: str
    encoding: str


def _sample_encoding(stream: BinaryIO, start: int = 0, *, byte_offset: int | None = None) -> str:
    """Use bounded samples, including the requested fragment past an ASCII prefix."""
    size = os.fstat(stream.fileno()).st_size
    stream.seek(start)
    sample = stream.read(READ_BLOCK_BYTES)
    if byte_offset is not None and sample.isascii() and byte_offset + READ_FRAGMENT_BYTES > len(sample):
        stream.seek(byte_offset)
        sample = stream.read(READ_BLOCK_BYTES)
    try:
        _, encoding = _decode_text(sample, final=stream.tell() >= size)
        return "gbk" if encoding == "gbk" else "utf-8"
    except UnicodeError:
        return "utf-8"


def _scan_read_page(
    stream: BinaryIO, offset: int, limit: int, encoding: str = "utf-8",
) -> _ReadPage:
    """Keep at most one normal page while hashing/counting in bounded pieces."""
    hasher = hashlib.sha256()
    auto = encoding == "auto"
    encoding = "utf-8" if auto else encoding
    decoder = codecs.getincrementaldecoder(encoding)(errors="strict" if encoding == "gbk" else "replace")
    source_chars = selected_chars = selected_lines = total_lines = 0
    start_byte = 0
    byte_offset = 0
    lines: list[str] = []
    line_parts: list[str] = []
    pending_cr = ""
    replacement_seen = False
    last_bytes = b""
    selected_started = False
    raw = stream.readline(READ_BLOCK_BYTES)
    while raw:
        if auto and not raw.isascii():
            # ASCII already counted has the same offsets in both encodings.
            # Sample once at the first non-ASCII block, then resume this pass.
            auto = False
            resume = stream.tell()
            encoding = _sample_encoding(stream, byte_offset)
            stream.seek(resume)
            if encoding == "gbk":
                decoder = codecs.getincrementaldecoder("gbk")()
        following = stream.readline(READ_BLOCK_BYTES)
        line_end = raw.endswith(b"\n") or not following
        text = pending_cr + decoder.decode(raw, final=line_end)
        if source_chars == 0:
            text = text.removeprefix("\ufeff")
        pending_cr = ""
        if not line_end and text.endswith("\r"):
            text, pending_cr = text[:-1], "\r"
        text = text.replace("\r\n", "\n")
        if line_end and text.endswith("\r"):
            text = text[:-1] + "\n"
        source_chars += len(text)
        replacement_seen |= "\ufffd" in text
        hasher.update(raw)
        last_bytes = (last_bytes + raw)[-2:]
        line_number = total_lines + 1
        if offset <= line_number < offset + limit:
            if not selected_started:
                start_byte = byte_offset
                selected_started = True
            selected_chars += len(text)
            if selected_chars <= MAX_READ_CHARS:
                line_parts.append(text)
            else:
                # Even an unselected or unterminated huge line must not collect
                # in memory. Byte mode will seek back to the selected start.
                lines.clear()
                line_parts.clear()
            if line_end:
                selected_lines += 1
                if selected_chars <= MAX_READ_CHARS:
                    lines.append("".join(line_parts))
                line_parts.clear()
        if line_end:
            total_lines += 1
            decoder.reset()
        byte_offset += len(raw)
        raw = following
    eof_newline = next(
        (ending for ending in ("\r\n", "\n", "\r") if last_bytes.endswith(ending.encode())), "",
    )
    return _ReadPage(
        lines, source_chars, selected_chars, selected_lines, total_lines,
        start_byte, hasher.hexdigest(), replacement_seen, eof_newline, encoding,
    )


def _plugin_usage_page(path: Path, lines: list[str]) -> int | None:
    """An installed CLI can opt into a short first page with its usage docstring."""
    if path.suffix != ".py" or path.parent.name != "scripts" or not lines:
        return None
    if not lines[0].startswith('"""Plugin usage: ') or '"""' in lines[0][3:]:
        return None
    from ...skill_paths import host_plugin_skills_dir

    try:
        root = host_plugin_skills_dir()
        if root is None or not path.resolve().is_relative_to(root):
            return None
        if root.name == "packages":
            from ..standard_plugin_projection import enabled_desktop_skills

            if path.resolve().parent.parent / "SKILL.md" not in enabled_desktop_skills(root):
                return None
    except (OSError, RuntimeError, ValueError):
        return None
    for n, line in enumerate(lines[1:16], start=2):
        if line.rstrip() == '"""':
            return n
    return None


def _blocked_device_error(file_path: Path) -> str | None:
    """Reject special device paths before performing any I/O."""
    normalized = file_path.as_posix().casefold()
    if normalized in _BLOCKED_POSIX_DEVICES or normalized.startswith("/dev/fd/"):
        return f"Cannot read device file: {file_path}"
    device_name = file_path.name.split(".", 1)[0].casefold().rstrip(":")
    if device_name in _BLOCKED_WINDOWS_DEVICE_NAMES:
        return f"Cannot read Windows device path: {file_path}"
    return None


def _similar_file_suggestions(file_path: Path, limit: int = 5) -> list[str]:
    """Return deterministic nearby filename suggestions for a missing path."""
    parent = file_path.parent
    try:
        candidates = [candidate for candidate in parent.iterdir() if candidate.is_file()]
    except OSError:
        return []
    wanted_name = file_path.name.casefold()
    wanted_stem = file_path.stem.casefold()

    def score(candidate: Path) -> tuple[int, str]:
        name = candidate.name.casefold()
        stem = candidate.stem.casefold()
        value = 0
        if stem == wanted_stem:
            value = 90
        elif name.startswith(wanted_name) or wanted_name.startswith(name):
            value = 70
        elif wanted_name in name or name in wanted_name:
            value = 60
        else:
            overlap = len(set(wanted_stem) & set(stem))
            value = overlap
        return value, candidate.name

    ranked = sorted(candidates, key=lambda candidate: (-score(candidate)[0], score(candidate)[1]))
    return [str(candidate) for candidate in ranked[:limit] if score(candidate)[0] > 0]


class MissingFileResult(ToolResult):
    """A checked local path was absent."""


class ReadTool(Tool):
    """Read file content."""

    aliases = ("read",)
    max_result_size_chars = math.inf

    def is_concurrency_safe(self, arguments: dict[str, Any]) -> bool:
        # Subclasses also reuse the file helpers for writes (e.g. attachment
        # extraction). They must opt in independently of the built-in reader.
        if type(self) is ReadTool:
            return isinstance(arguments.get("path"), str)
        return super().is_concurrency_safe(arguments)

    def __init__(
        self,
        workspace_dir: str = ".",
        allow_full_access: bool = True,
        permission_engine: PermissionEngine | None = None,
        relative_root_dir: str | None = None,
        builtin_skills_dir: Path | None = None,
    ):
        """Initialize ReadTool with workspace directory.

        Args:
            workspace_dir: Security boundary for filesystem access
            allow_full_access: If False, restrict reads to workspace directory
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

    def _resolve_file_path(self, path: str) -> Path:
        file_path = _resolve_from_active_root(
            path,
            workspace_dir=self.workspace_dir,
            relative_root_dir=self.relative_root_dir,
        )
        if not file_path.exists() and not Path(path).is_absolute():
            workspace_candidate = self.workspace_dir / path
            if workspace_candidate.exists():
                return workspace_candidate
        return file_path

    def _validate_readable_file(
        self, file_path: Path, requested_path: str, *, text_only: bool = True,
    ) -> ToolResult | None:
        if self._perm:
            decision = self._perm.check(
                capability="filesystem.read",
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

        device_error = _blocked_device_error(file_path)
        if device_error:
            return ToolResult(success=False, content="", error=device_error)
        if not file_path.exists():
            suggestions = _similar_file_suggestions(file_path)
            candidate = self._resolve_file_path(file_path.name)
            if (
                candidate != file_path
                and candidate.is_file()
                and self._validate_readable_file(
                    candidate, str(candidate), text_only=False,
                ) is None
            ):
                # A misplaced helper may already exist in the active directory
                # or workspace. Suggest it without substituting or reading it.
                suggestions = [str(candidate), *(
                    path for path in suggestions if path != str(candidate)
                )][:5]
            suggestion_text = f" Did you mean: {', '.join(suggestions)}" if suggestions else ""
            return MissingFileResult(
                success=False,
                content="",
                error=f"File not found: {requested_path}.{suggestion_text}",
            )
        if not file_path.is_file():
            return ToolResult(
                success=False,
                content="", error_kind="business",
                error=(
                    f"Path is not a file: {requested_path}. Use search_files with "
                    "target='files' to inspect a directory."
                ),
            )
        if text_only:
            binary_error = _binary_file_error(file_path)
            if binary_error:
                return ToolResult(success=False, content="", error=binary_error, error_kind="business")
        return None

    @property
    def name(self) -> str:
        return "read_file"

    _FORMAT_GUIDANCE = (
        "For CSV/TSV calculations take a small header/sample page (limit=10), then use code for "
        "full-file processing and validation. Full-text or semantic review needs all relevant records. "
        "Filter/project JSONL with query_jsonl. Decode .eml with read_email. "
        "Binary and structured documents are rejected. For Word .docx, use python-docx "
    )

    @property
    def description(self) -> str:
        return (
            "Read text instead of cat/head/tail. Output is 1-based LINE_NUMBER|LINE_CONTENT. "
            "Page with offset/limit. Numbered lines normalize endings and report the EOF newline. "
            "For original endings or long lines use byte_offset=0, then next_byte_offset until null. "
            "Oversized pages start byte mode at the requested line. "
            f"{self._FORMAT_GUIDANCE}"
            "(from docx import Document) directly for paragraphs and tables, preferably in execute_code."
        )

    @property
    def script_description(self) -> str | None:
        # Other file tools inherit the reader for path checks but have their own contracts.
        if type(self) is not ReadTool:
            return None
        return (
            "Read plain text without line numbers. Omit offset, limit and byte_offset for the default 256 KiB window. "
            "Use offset/limit for line paging or byte_offset (even 0) for byte paging. "
            f"{self._FORMAT_GUIDANCE}(from docx import Document) outside run_code, "
            "via execute_code or bash when available."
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
                "offset": {
                    "type": "integer",
                    "description": "Starting line number (1-indexed, default: 1)",
                    "default": 1,
                    "minimum": 1,
                },
                "encoding": _encoding_parameter(),
                "limit": {
                    "type": "integer",
                    "description": "Maximum lines to read (default: 500, max: 2000)",
                    "default": DEFAULT_READ_LIMIT,
                    "minimum": 1,
                    "maximum": MAX_READ_LINES,
                },
                "refresh": {
                    "type": "boolean",
                    "description": (
                        "Force the exact page back into model context even when the same "
                        "file version and line range are already available"
                    ),
                    "default": False,
                },
                "byte_offset": {
                    "type": "integer",
                    "minimum": 0,
                    "description": (
                        "Starting byte (zero-based) for a text chunk of up to 16 KiB. "
                        "Use the returned next_byte_offset to continue, including mid-line. "
                        "Overrides offset/limit."
                    ),
                },
            },
            "required": ["path"],
            "additionalProperties": False,
        }

    def _invalid_arguments_result(self, issues: tuple[ToolArgumentIssue, ...]) -> ToolResult:
        result = super()._invalid_arguments_result(issues)
        if self.name == "read_file" and result.error and any(i.keyword == "additionalProperties" for i in issues):
            result.error += (
                '\nRemove all undeclared keys. Keep the original path. Put numbers in values, '
                'not field names (e.g. "offset": 1, "limit": 400). For the first page, path alone is enough.'
            )
        return result

    uses_invocation_context = True

    async def _invoke_validated(
        self, arguments: dict[str, Any], *, context: ToolInvocationContext | None,
    ) -> ToolResult:
        window = _program_read_window.get()
        if (window and context and context.parent_tool_call_id == window[0]
                and arguments.keys() <= {"path", "refresh", "encoding"}):
            return await self._read(**arguments, window=window[1])
        return await super()._invoke_validated(arguments, context=context)

    def _read_fragment_result(
        self, file_path: Path, stream: BinaryIO, byte_offset: int, encoding: str,
        *, window: int | None = None,
    ) -> ToolResult:
        size = os.fstat(stream.fileno()).st_size
        stream.seek(byte_offset)
        raw = stream.read(READ_FRAGMENT_BYTES if window is None else window)
        # Leave an incomplete character for the next chunk. Byte mode
        # preserves original newlines, so CRLF needs no cross-chunk state.
        decoder = codecs.getincrementaldecoder(encoding)(errors="replace")
        text = decoder.decode(raw, final=byte_offset + len(raw) >= size)
        pending = decoder.getstate()[0]
        if pending:
            raw = raw[:-len(pending)]
        end_byte = byte_offset + len(raw)
        next_byte_offset = end_byte if raw and end_byte < size else None
        hint = (
            f"Continue with the same path and byte_offset={next_byte_offset}."
            if next_byte_offset is not None else "End of file."
        )
        if file_path.suffix.casefold() in {".jsonl", ".ndjson"}:
            hint += " For JSONL fields/filtering, use query_jsonl with fields/where."
        elif file_path.suffix.casefold() == ".eml":
            hint += " Use read_email to decode email bodies and attachments."
        if encoding == "gbk":
            hint += " Decoded as GBK."
        if "\ufffd" in text:
            hint += f" Non-{encoding.upper()} bytes were replaced with \\ufffd."
        # A fragment cannot claim full-line resource coverage: doing so would
        # let context deduplication suppress later parts of the same line.
        return ToolResult(
            success=True,
            content=(
                f"[File fragment: bytes {byte_offset}:{end_byte} of {size} "
                "(zero-based, end exclusive; byte mode reads toward EOF).]\n"
                f"{text}\n[Hint: {hint}]"
            ),
            program_data={"text": text, "next_offset": None, "next_byte_offset": next_byte_offset,
                          "has_more": next_byte_offset is not None},
            raw_output={
                "source_size_bytes": size,
                "selected_char_count": len(text),
                "start_byte": byte_offset, "end_byte": end_byte,
                "partial": byte_offset > 0 or next_byte_offset is not None,
                "truncated": False, "has_more": next_byte_offset is not None,
                "next_byte_offset": next_byte_offset,
            },
        )

    async def execute(
        self,
        path: str,
        offset: int | None = None,
        limit: int | None = None,
        refresh: bool = False,
        byte_offset: int | None = None,
        encoding: str = "auto",
    ) -> ToolResult:
        """Execute read file."""
        return await self._read(path, offset, limit, refresh, byte_offset, encoding)

    async def _read(
        self, path: str, offset: int | None = None, limit: int | None = None,
        refresh: bool = False, byte_offset: int | None = None, encoding: str = "auto",
        *, window: int | None = None,
    ) -> ToolResult:
        try:
            default_page = offset is None and limit is None and not refresh
            offset, limit = _normalize_read_pagination(offset, limit)
            file_path = self._resolve_file_path(path)
            validation_error = await asyncio.to_thread(self._validate_readable_file, file_path, path)
            if validation_error:
                if isinstance(validation_error, MissingFileResult):
                    validation_error.error_kind = "business"
                return validation_error

            versions = getattr(self, "_attachment_versions", None)
            if versions is None and self._perm:
                versions = getattr(self._perm, "attachment_versions", None)
            # Publish the observation only when the worker has returned to a live caller.
            observed: dict[str, tuple[int, int, str]] = {}
            versions_read = {}
            result = await run_session_io(
                self._read_page, file_path, path, offset, limit, default_page, byte_offset, encoding,
                versions, observed, versions_read, window,
            )
            child = child_file_versions.get()
            if result.success and child is not None:
                child.update(versions_read)
            if result.success and versions:
                for key, version in observed.items():
                    if key in versions.selected:
                        versions.observed[key] = version
            return result
        except Exception as e:
            return ToolResult(success=False, content="", error=str(e))

    def _read_page(
        self, file_path: Path, path: str, offset: int, limit: int, default_page: bool,
        byte_offset: int | None, encoding: str,
        versions: AttachmentVersions | None, observed: dict[str, tuple[int, int, str]],
        versions_read: dict[Path, tuple[int, ...]], window: int | None = None,
    ) -> ToolResult:
        key = versions.key(str(file_path.resolve())) if versions else None
        track = key is not None
        start = offset - 1
        with open(file_path, "rb") as stream:
            if track or child_file_versions.get() is not None:
                identity = os.fstat(stream.fileno())
                versions_read[file_path.resolve()] = _file_stamp(identity)
            if encoding == "gbk":
                if stream.read(3) == codecs.BOM_UTF8:
                    encoding = "utf-8"
                stream.seek(0)
            if window is not None and os.fstat(stream.fileno()).st_size > window:
                byte_offset = 0
            if byte_offset is not None:
                if not isinstance(byte_offset, int) or isinstance(byte_offset, bool) or byte_offset < 0:
                    return ToolResult(success=False, error="byte_offset must be a non-negative integer.")
                if encoding == "auto":
                    encoding = _sample_encoding(stream, byte_offset=byte_offset)
                result = self._read_fragment_result(file_path, stream, byte_offset, encoding, window=window)
                if track and (result.raw_output["selected_char_count"]
                              or (byte_offset == 0 and not identity.st_size)):
                    # A byte fragment has no full-file digest. Reject a newer
                    # snapshot if the open file changed during the read.
                    from ..attachment_versions import file_version

                    try:
                        version = file_version(file_path)
                    except OSError:
                        return result
                    after = os.fstat(stream.fileno())
                    if (version[:2] == (identity.st_dev, identity.st_ino)
                            and (identity.st_mtime_ns, identity.st_size) == (after.st_mtime_ns, after.st_size)):
                        observed[key] = version
                return result
            try:
                page = _scan_read_page(stream, offset, limit, encoding)
            except UnicodeDecodeError:
                if encoding != "auto":
                    raise
                # Later bytes disproved the GBK guess. Restore UTF-8 warnings.
                stream.seek(0)
                page = _scan_read_page(stream, offset, limit)
            if page.selected_chars > MAX_READ_CHARS or (window is not None and page.total_lines > limit):
                result = self._read_fragment_result(file_path, stream, page.start_byte, page.encoding, window=window)
                if track and result.raw_output["selected_char_count"]:
                    observed[key] = (identity.st_dev, identity.st_ino, page.content_version)
                return result

        selected_lines = page.lines
        selected_char_count = page.selected_chars
        selected_line_count = page.selected_lines
        total_lines = page.total_lines
        usage_lines = _plugin_usage_page(file_path, selected_lines) if default_page else None
        if usage_lines:
            selected_lines = selected_lines[:usage_lines]
            selected_line_count = len(selected_lines)
            selected_char_count = sum(map(len, selected_lines))

        # Format with line numbers (1-indexed)
        numbered_lines: list[str] = []
        for i, line in enumerate(selected_lines, start=start + 1):
            # Remove trailing newline for formatting
            line_content = line.rstrip("\n")
            numbered_lines.append(f"{i:6d}|{line_content}")

        if page.encoding == "gbk":
            numbered_lines.insert(0, "[Decoded as GBK.]")
        if page.replacement_seen:
            numbered_lines.insert(
                0,
                "[Warning: File contains non-UTF-8 bytes; invalid bytes were replaced with \ufffd.]",
            )
        if file_path.suffix.casefold() == ".eml":
            numbered_lines.insert(
                0, "[Raw email source: use read_email to decode headers, body and attachments for analysis.]",
            )
        content = "\n".join(numbered_lines)
        has_more = start + selected_line_count < total_lines
        if has_more:
            next_offset = offset + selected_line_count
            if usage_lines:
                content += (
                    f"\n\n[Plugin usage, lines 1-{usage_lines} of {total_lines}. "
                    f"For debugging or source review use offset={next_offset}, limit={limit}.]"
                )
            else:
                content += (
                    f"\n\n[Hint: showing lines {offset}-{offset + selected_line_count - 1} "
                    f"of {total_lines}. Use offset={next_offset}, limit={limit} to continue.]"
                )

        descriptor = ResourceDescriptor(
            resource_id=str(file_path.resolve()),
            content_version=page.content_version,
            start_line=offset,
            end_line=(offset + selected_line_count - 1),
            total_lines=total_lines,
            resource_class=classify_read_resource(
                str(file_path.resolve()),
                requested_path=path,
                builtin_skills_dir=self._builtin_skills_dir,
            ),
        )
        if track and (selected_line_count or (offset == 1 and not identity.st_size)):
            observed[key] = (identity.st_dev, identity.st_ino, page.content_version)
        program_data = {
            "text": "".join(selected_lines), "next_byte_offset": None, "has_more": has_more,
            "next_offset": offset + selected_line_count if has_more else None,
        }
        warning_count = len(numbered_lines) - selected_line_count
        if warning_count:
            program_data["warning"] = "\n".join(numbered_lines[:warning_count])
        return ToolResult(
            success=True,
            content=content,
            program_data=program_data,
            raw_output={
                "source_char_count": page.source_chars,
                "eof_newline": page.eof_newline,
                "selected_char_count": selected_char_count,
                "selected_line_count": selected_line_count,
                "total_lines": total_lines,
                "truncated": False,
                "has_more": has_more,
                "next_offset": offset + selected_line_count if has_more else None,
                CONTEXT_RESOURCE_RAW_KEY: descriptor.as_raw_output(),
            },
        )
