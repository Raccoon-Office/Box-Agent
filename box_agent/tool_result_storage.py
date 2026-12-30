"""Persist oversized tool results and bound their model/host representations."""

from __future__ import annotations

import filecmp
import hashlib
import json
import logging
import math
import re
from contextlib import suppress
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Iterator, Mapping
from uuid import uuid4

from .schema import Message
from .tools.base import Tool
from .tools.output_capture import OUTPUT_REPLY_BYTES, RAW_OUTPUT_NOTICE, bound_output_text
from .tools.web_search_preview import SearchDelivery, SearchPreview
from .tools.web_search_runtime import _normalize_web_search_query


_log = logging.getLogger(__name__)
DEFAULT_MAX_RESULT_SIZE_CHARS = 20_000
DEFAULT_TOOL_RESULTS_BUDGET_CHARS = 50_000
# Do not expand exploratory multi-file reads with the model context window.
DEFAULT_READ_BATCH_BUDGET_CHARS = 48_000
PREVIEW_SIZE_CHARS = 2_000
# Leave room for both the start of a log and the final failure/exit status.
# A large aggregate overage can otherwise leave only the very last character.
MIN_FAILURE_PREVIEW_CHARS = 512
CONTEXT_RESULT_LIMIT_RATIO = 0.25
CONTEXT_AGGREGATE_BUDGET_RATIO = 0.50
PERSISTED_OUTPUT_TAG = "<persisted-output>"
PERSISTED_OUTPUT_CLOSING_TAG = "</persisted-output>"
# Preserve valid read_file pages (up to 100k Unicode characters) and existing
# semantic model projections. The final budget also accounts for JSON escaping.
MAX_INLINE_OUTPUT_BYTES = 512 * 1024
MAX_RAW_OUTPUT_BYTES = 64 * 1024
MAX_TOOL_RESULT_BYTES = 1024 * 1024


def _json_chunks(value: Any, *, ascii_only: bool = False) -> Iterator[str]:
    """Encode JSON in bounded string chunks, rejecting cycles/invalid values.

    JSONEncoder.iterencode still constructs one huge string for a huge leaf.
    Escape string leaves in pieces instead, so persistence and size checks do
    not allocate another copy of an unbounded tool payload.
    """
    parents: set[int] = set()

    def encode(item: Any, depth: int) -> Iterator[str]:
        if depth > 100:
            raise ValueError("tool output nesting exceeds serialization limit")
        if isinstance(item, str):
            yield '"'
            for offset in range(0, len(item), 8192):
                yield json.dumps(item[offset:offset + 8192], ensure_ascii=ascii_only)[1:-1]
            yield '"'
        elif item is None or isinstance(item, (bool, int, float)):
            yield json.dumps(item, allow_nan=False)
        elif isinstance(item, (dict, list, tuple)):
            identity = id(item)
            if identity in parents:
                raise ValueError("circular tool output")
            parents.add(identity)
            try:
                mapping = isinstance(item, dict)
                yield "{" if mapping else "["
                for index, entry in enumerate(item.items() if mapping else item):
                    if index:
                        yield ","
                    if mapping:
                        key, child = entry
                        if not isinstance(key, str):
                            raise TypeError("tool output JSON keys must be strings")
                        yield from encode(key, depth + 1)
                        yield ":"
                    else:
                        child = entry
                    yield from encode(child, depth + 1)
                yield "}" if mapping else "]"
            finally:
                parents.remove(identity)
        else:
            raise TypeError("tool output is not JSON serializable")

    yield from encode(value, 0)


def _json_fits(value: Any, limit: int) -> bool:
    try:
        size = 0
        for chunk in _json_chunks(value):
            size += len(chunk.encode("utf-8"))
            if size > limit:
                return False
        return True
    except Exception:
        return False


@dataclass(frozen=True, slots=True)
class ToolResultDelivery:
    content: str
    error: str | None
    raw_output: dict[str, Any] | None
    model_content: str
    raw_path_only: bool = False


@dataclass(frozen=True, slots=True)
class PersistedToolResult:
    """Metadata needed to render a stable model-facing persisted preview."""

    path: Path
    original_size: int
    is_json: bool
    preview: str
    has_more: bool


@dataclass(frozen=True, slots=True)
class ToolResultBudgetOutcome:
    """Observable result of one aggregate fresh-result budget pass."""

    fresh_count: int = 0
    persisted_count: int = 0
    original_chars: int = 0
    remaining_chars: int = 0
    edits: dict[int, dict[str, Any]] = field(default_factory=dict)


def _read_page_preview(message: Message, max_chars: int = PREVIEW_SIZE_CHARS) -> str | None:
    """Keep whole numbered rows and point at the actual gap, never the next page."""
    page = message._default_file_read
    if not page or not isinstance(message.content, str):
        return None
    end, total = page
    # ReadTool prefixes even blank lines. A blank separator starts the tool's
    # original pagination hint or EOF note, not a line from the user's file.
    body, _, notes = message.content.partition("\n\n")
    lines = body.split("\n")
    if end < 3 or len(lines) < end or total < end:
        return None
    header, rows = lines[:-end], lines[-end:]
    if not all(row.startswith(f"{i:6d}|") for i, row in enumerate(rows, 1)):
        return None

    def gap(start: int, stop: int) -> str:
        return (
            f"[Omitted lines {start}-{stop}. Re-read the original path with a smaller offset/limit: "
            f"offset={start}, limit={stop - start + 1}.]"
        )

    footer = []
    if end < total:
        footer.append(f"[Lines {end + 1}-{total} have not been read.]")
    eof = notes.split("\n\n")[-1]
    if eof.startswith("[File EOF newline:"):
        footer.append(eof)
    # Reserve the labels and enough digits for any missing range on this page.
    overhead = len("\n".join([*header, gap(end, end), *footer])) + len(str(end)) - 1

    def fit(sequence: Iterator[str]) -> int:
        left = (max_chars - overhead) // 2
        count = 0
        for row in sequence:
            left -= len(row) + 1
            if left < 0:
                break
            count += 1
        return count

    head, tail = fit(iter(rows)), fit(reversed(rows))
    if not head or not tail or head + tail >= end:
        return None
    return "\n".join([*header, *rows[:head], gap(head + 1, end - tail), *rows[-tail:], *footer])


def generate_preview(
    content: str,
    max_chars: int = PREVIEW_SIZE_CHARS,
) -> tuple[str, bool]:
    """Return a bounded head-and-tail preview of one persisted result."""

    if len(content) <= max_chars:
        return content, False
    if max_chars <= 0:
        return "", True

    marker = "\n...[middle omitted from preview]...\n"
    if max_chars <= len(marker) + 1:
        head_chars = max_chars // 2
        tail_chars = max_chars - head_chars
        return content[:head_chars] + content[-tail_chars:], True

    available = max_chars - len(marker)
    head_chars = available // 2
    tail_chars = available - head_chars
    head = content[:head_chars]
    tail = content[-tail_chars:]

    last_newline = head.rfind("\n")
    if last_newline > len(head) * 0.5:
        head = head[:last_newline]
    first_newline = tail.find("\n")
    if 0 <= first_newline < len(tail) * 0.5:
        tail = tail[first_newline + 1 :]
    return f"{head}{marker}{tail}", True


# A tool may opt in (``Tool.preview_pinned_field``) to keep one short top-level
# JSON string field whole when its large result is saved and previewed, e.g. the
# usage rules of a follow-up receipt. Only that tool's results are affected.
PINNED_PREVIEW_MAX_CHARS = 4_000


def _pinned_split(content: str, field: str | None) -> tuple[str, str] | None:
    """Return (pinned text, remaining JSON) when ``content`` pins ``field``."""

    if not field or not content.lstrip().startswith("{"):
        return None
    try:
        value = json.loads(content)
    except (ValueError, RecursionError):
        return None
    pinned = value.get(field) if isinstance(value, dict) else None
    if not isinstance(pinned, str) or not pinned or len(pinned) > PINNED_PREVIEW_MAX_CHARS:
        return None
    rest = json.dumps({key: item for key, item in value.items() if key != field}, ensure_ascii=False)
    return f"{field} (kept whole):\n{pinned}\n\nResult:\n", rest


def generate_pinned_preview(
    content: str,
    max_chars: int = PREVIEW_SIZE_CHARS,
    *,
    field: str | None = None,
    total_limit: int | None = None,
) -> tuple[str, bool]:
    """Preview ``content``, keeping an opted-in pinned field whole.

    ``max_chars`` bounds the previewed result part. ``total_limit``, when given,
    bounds the whole preview including the pinned text; if the pinned text does
    not fit, the plain head/tail preview is used so budgets are never exceeded.
    """

    split = _pinned_split(content, field) if len(content) > max_chars else None
    if split is None:
        return generate_preview(content, max_chars if total_limit is None else min(max_chars, total_limit))
    prefix, rest = split
    if total_limit is not None:
        if total_limit - len(prefix) < 1:
            return generate_preview(content, total_limit)
        max_chars = min(max_chars, total_limit - len(prefix))
    preview, _ = generate_preview(rest, max_chars)
    return prefix + preview, True


def build_persisted_output(
    result: PersistedToolResult,
    *,
    preview_label: str | None = None,
    size_label: str | None = None,
) -> str:
    """Build the stable preview shown to the model for a persisted result."""

    message = (
        f"{PERSISTED_OUTPUT_TAG}\n"
        f"Output too large ({size_label or _format_size(result.original_size)}). "
        f"Full output saved to: {result.path}\n"
    )
    if result.preview:
        label = preview_label or (
            f"Preview (head + tail, up to {_format_size(PREVIEW_SIZE_CHARS)})"
        )
        message += f"\n{label}:\n{result.preview}"
        message += "\n"
    return message + PERSISTED_OUTPUT_CLOSING_TAG


def _format_size(size: int) -> str:
    value = float(size)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{int(value)}B" if unit == "B" else f"{value:.1f}{unit}"
        value /= 1024
    return f"{size}B"


def _content_text(content: str | list[dict[str, Any]]) -> tuple[str, bool] | None:
    """Return serialized persistable content and whether it is JSON."""

    if isinstance(content, str):
        return content, False
    if not isinstance(content, list):
        return None
    if any(
        not isinstance(block, dict)
        or block.get("type") != "text"
        or not isinstance(block.get("text"), str)
        for block in content
    ):
        return None
    return json.dumps(content, ensure_ascii=False, indent=2), True


def _content_size(content: str | list[dict[str, Any]]) -> int:
    serialized = _content_text(content)
    return len(serialized[0]) if serialized is not None else 0


def is_persisted_output(content: str | list[dict[str, Any]]) -> bool:
    """Recognize a storage receipt, including receipts from older logs."""
    if not isinstance(content, str):
        return False
    prefix = PERSISTED_OUTPUT_TAG + "\nOutput too large ("
    return (content.startswith((prefix, "Error: " + prefix))
            and "\n" + PERSISTED_OUTPUT_CLOSING_TAG in content)


def _bounded_diagnostic(content: str, limit: int = PREVIEW_SIZE_CHARS) -> str:
    # Keep a short final diagnostic intact, even if it follows a long log.
    output, separator, error = content.rpartition("\n\nError: ")
    diagnostic = separator + error if separator and len(error) <= 1_000 else ""
    preview, _ = generate_preview(
        output if diagnostic else content, max(MIN_FAILURE_PREVIEW_CHARS, limit - len(diagnostic)),
    )
    return preview + diagnostic


_UNSAVED_NOTICE = "Full output unavailable (storage failed). Only a preview follows.\n"


def _unsaved_preview(content: str, target_size: int | None = None) -> str:
    limit = PREVIEW_SIZE_CHARS
    if target_size is not None:
        limit = min(limit, target_size - len(_UNSAVED_NOTICE))
    return _UNSAVED_NOTICE + _bounded_diagnostic(content.removeprefix(_UNSAVED_NOTICE), limit)


def _shorten_receipt(content: str, reduction: int) -> tuple[str, str] | None:
    """Shrink only the preview we emitted. Never save a receipt as a new log."""
    header, _, body = content.partition("\n\n")
    _, _, path = header.partition("Full output saved to: ")
    label, _, body = body.partition("\n")
    footer = "\n" + PERSISTED_OUTPUT_CLOSING_TAG
    if not path or not body.endswith(footer):
        return None
    preview = body.removesuffix(footer)
    shortened = _bounded_diagnostic(preview, min(PREVIEW_SIZE_CHARS, len(preview) - reduction))
    return f"{header}\n\n{label}\n{shortened}{footer}", path


def _content_is_empty(content: str | list[dict[str, Any]]) -> bool:
    if isinstance(content, str):
        return not content.strip()
    if not content:
        return True
    for block in content:
        if not isinstance(block, dict) or block.get("type") != "text":
            return False
        text = block.get("text")
        if not isinstance(text, str) or text.strip():
            return False
    return True


def _safe_path_segment(value: str, fallback: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", value).strip("._")
    return safe[:180] or fallback


def _save_result_text(path: Path, text: str | Iterator[str]) -> Path:
    """Publish complete files without overwriting a previous use of the call ID."""
    path.parent.mkdir(parents=True, exist_ok=True)
    # Keep temporary names independent of caller-supplied IDs so publishing a
    # valid destination does not require another 33 characters of path budget.
    pending = path.with_name(f".{uuid4().hex}{path.suffix}")
    digest = hashlib.sha256()
    stream = pending.open("xb")
    keep_pending = False
    try:
        with stream:
            for part in (text,) if isinstance(text, str) else text:
                for offset in range(0, len(part), 8192):
                    chunk = part[offset:offset + 8192].encode("utf-8")
                    stream.write(chunk)
                    digest.update(chunk)
        alternate = path.with_name(f"{path.stem}-{digest.hexdigest()[:12]}{path.suffix}")
        for candidate in (path, alternate):
            try:
                candidate.hardlink_to(pending)
                return candidate
            except FileExistsError:
                if filecmp.cmp(candidate, pending, shallow=False):
                    return candidate
            except OSError:
                # Some filesystems have no hard links. The unique, complete
                # file is already a usable receipt on those volumes.
                break
        keep_pending = True
        return pending
    finally:
        if not keep_pending:
            with suppress(OSError):
                pending.unlink()


class ToolResultStorage:
    """Own oversized-result persistence and the first-send tool budget.

    Model budgets keep their existing policy. prepare_delivery applies a final
    shared output budget before model history, public events and trace commit.
    """

    def __init__(
        self,
        root_dir: str | Path,
        *,
        default_result_limit: int | None = None,
        aggregate_budget: int | None = None,
    ) -> None:
        self.root_dir = Path(root_dir)
        self._contextual_result_limit = default_result_limit is None
        self._contextual_aggregate_budget = aggregate_budget is None
        self.default_result_limit = (
            DEFAULT_MAX_RESULT_SIZE_CHARS
            if default_result_limit is None
            else default_result_limit
        )
        self.aggregate_budget = (
            DEFAULT_TOOL_RESULTS_BUDGET_CHARS
            if aggregate_budget is None
            else aggregate_budget
        )
        self._default_session_id = f"local-{uuid4().hex}"

    def set_context_token_limit(self, token_limit: int) -> None:
        """Scale default result budgets to the active model's safe input window."""

        if token_limit <= 0:
            raise ValueError("token_limit must be positive")
        if self._contextual_result_limit:
            self.default_result_limit = max(
                DEFAULT_MAX_RESULT_SIZE_CHARS,
                int(token_limit * CONTEXT_RESULT_LIMIT_RATIO),
            )
        if self._contextual_aggregate_budget:
            self.aggregate_budget = max(
                DEFAULT_TOOL_RESULTS_BUDGET_CHARS,
                int(token_limit * CONTEXT_AGGREGATE_BUDGET_RATIO),
            )

    def initialize_history(self, messages: list[Message]) -> None:
        """Compatibility hook for store plugins. Freshness follows the message order."""

    def output_directory(self, session_id: str) -> Path:
        """Private result directory shared by direct and streaming capture."""
        return self.root_dir / _safe_path_segment(session_id or self._default_session_id, "local") / "tool-results"

    def save_full_result(self, text: str, tool_call_id: str, *, session_id: str, label: str) -> Path | None:
        """Save a complete result whose model copy omits parts, for on-demand reads."""
        identifier = _safe_path_segment(f"{tool_call_id}-{label}", "tool-result")
        try:
            return _save_result_text(self.output_directory(session_id) / f"{identifier}.json", text)
        except OSError:
            return None

    def preview_log(self, text: str, call_id: str, *, session_id: str,
                    preview_chars: int = PREVIEW_SIZE_CHARS) -> str:
        saved = self._persist_content(text, call_id, session_id=session_id)
        if saved is None:
            return text
        if preview_chars < PREVIEW_SIZE_CHARS:
            preview, more = generate_preview(text, preview_chars)
            saved = replace(saved, preview=preview, has_more=more)
        diagnostics = []
        for line in text.splitlines():
            if re.search(r"\b(error|failed|warning|exception|traceback)\b|错误|失败|警告", line, re.I):
                excerpt = line[:180]
                if excerpt not in saved.preview and excerpt not in diagnostics:
                    diagnostics.append(excerpt)
                    if len(diagnostics) == 5:
                        break
        if diagnostics:
            saved = replace(saved, preview=saved.preview + "\n" + "\n".join(diagnostics))
        return build_persisted_output(saved, preview_label="Partial log (head, tail, diagnostics). "
                                      "Read exact ranges from the saved output before relying on omitted data")

    def _python_receipt(self, chunks: Iterator[str], call_id: str, *, session_id: str) -> str:
        """Save the entire cleaned output, retaining more room for the final result."""
        head_limit, tail_limit = 800, 1200
        head = tail = ""
        size = 0

        def measured() -> Iterator[str]:
            nonlocal size, head, tail
            for chunk in chunks:
                size += len(chunk)
                if len(head) < head_limit:
                    head += chunk[:head_limit - len(head)]
                tail = (tail + chunk[-tail_limit:])[-tail_limit:]
                yield chunk

        path = _save_result_text(self._result_path(session_id, call_id), measured())
        # Prefer whole lines unless that would discard most of a long row.
        end = head.rfind("\n")
        if end > head_limit // 2:
            head = head[:end].removesuffix("\r")
        start = tail.find("\n")
        if 0 <= start < tail_limit // 2:
            tail = tail[start + 1:]
        omitted = size - len(head) - len(tail)
        preview = f"{head}\n... [{omitted:,} characters omitted] ...\n{tail}"
        return build_persisted_output(
            PersistedToolResult(path, size, False, preview, True),
            preview_label="Preview (head + tail)", size_label=f"{size:,} characters",
        )

    def prepare_delivery(
        self,
        *,
        tool_call_id: str,
        session_id: str,
        content: str,
        error: str | None,
        raw_output: dict[str, Any] | None,
        model_content: str,
        original_model_content: str,
        event_metadata: dict[str, Any],
        raw_output_preview: dict[str, Any] | None = None,
        raw_output_notice_in_model: bool = True,
    ) -> ToolResultDelivery:
        """Bound all tool results without changing execution/commit semantics."""
        directory = self.output_directory(session_id)
        label = _safe_path_segment(tool_call_id, "result")
        # Reuse an existing model-side file instead of persisting stdout twice.
        if (
            content == original_model_content
            and model_content.startswith(PERSISTED_OUTPUT_TAG)
            and not _json_fits(content, MAX_INLINE_OUTPUT_BYTES)
        ):
            content = model_content
        elif (
            error and original_model_content == f"Error: {error}"
            and model_content.startswith(PERSISTED_OUTPUT_TAG)
            and not _json_fits(error, MAX_INLINE_OUTPUT_BYTES)
        ):
            if content == error:
                content = model_content
            error = model_content
        original_content = content
        content = bound_output_text(content, directory, label, inline_limit=MAX_INLINE_OUTPUT_BYTES)
        if error == original_content:
            error = content
        elif error is not None:
            error = bound_output_text(error, directory, label + "-error", inline_limit=MAX_INLINE_OUTPUT_BYTES)
        raw_path_only = False
        incoming_model_content = model_content
        model_content = (
            content if model_content == original_content else
            bound_output_text(model_content, directory, label + "-model", inline_limit=MAX_INLINE_OUTPUT_BYTES)
        )
        if raw_output is not None and not _json_fits(raw_output, MAX_RAW_OUTPUT_BYTES):
            raw_output, notice = self._externalize_raw_output(raw_output, directory, label, raw_output_preview)
            content += "\n\n" + notice
            if raw_output_notice_in_model:
                raw_path_only = (
                    model_content == incoming_model_content and raw_output["_persisted_output"]["file_complete"]
                )
                model_content += "\n\n" + notice
            if error is not None:
                error += "\n\n" + notice

        fields = {**event_metadata, "content": content, "error": error, "raw_output": raw_output}
        if not _json_fits(fields, MAX_TOOL_RESULT_BYTES):
            # Aggregate/escaping fallback. It uses the same full-file + preview
            # representation, rather than rejecting the completed invocation.
            previous_content = content
            content = bound_output_text(content, directory, label + "-event", inline_limit=OUTPUT_REPLY_BYTES)
            if error == previous_content:
                error = content
            elif error is not None:
                error = bound_output_text(error, directory, label + "-event-error", inline_limit=OUTPUT_REPLY_BYTES)
        return ToolResultDelivery(content, error, raw_output, model_content, raw_path_only=raw_path_only)

    def _externalize_raw_output(
        self, raw_output: dict[str, Any], directory: Path, label: str,
        tool_preview: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any], str]:
        path: Path | None = None
        try:
            directory.mkdir(parents=True, exist_ok=True)
            candidate = directory / f"{label}-raw-{uuid4().hex[:12]}.json"
            with candidate.open("x", encoding="utf-8", newline="\n") as stream:
                path = candidate
                # ASCII escapes preserve even malformed Unicode in a valid JSON
                # file, without permitting it in the UTF-8 public event itself.
                for chunk in _json_chunks(raw_output, ascii_only=True):
                    stream.write(chunk)
            reference = {"path": str(path), "format": "json", "file_complete": True, "output_truncated": True}
            notice = (
                f"{RAW_OUTPUT_NOTICE}{path}\n"
                "Inline metadata is incomplete. Inspect selected fields or bounded ranges; do not print the whole file."
            )
        except Exception as exc:
            reference = {"format": "json", "file_complete": False, "output_truncated": True, "error": type(exc).__name__}
            if path is not None:
                reference["partial_path"] = str(path)
            notice = (
                f"Full structured output unavailable ({type(exc).__name__}); "
                "only bounded metadata is retained. Omitted fields cannot be recovered."
            )
        projected: dict[str, Any] = {"_persisted_output": reference}
        # The capability owns business-field semantics. The common boundary only
        # validates its preview; it never recursively rewrites arbitrary data.
        if tool_preview is not None:
            projected.update({key: value for key, value in tool_preview.items() if key != "_persisted_output"})
            if _json_fits(projected, MAX_RAW_OUTPUT_BYTES):
                return projected, notice
            projected = {"_persisted_output": reference}
        # Unknown result shapes get a file receipt and only verbatim small
        # fields. No inferred schema or string/list-to-object substitutions.
        for containers in (False, True):
            for key, value in raw_output.items():
                if isinstance(value, (dict, list, tuple)) != containers:
                    continue
                if not isinstance(key, str) or key == "_persisted_output" or len(key) > 256 or not _json_fits(key, 2048):
                    continue
                if len(projected) >= 65:
                    break
                if _json_fits(value, 4096):
                    projected[key] = value
                if not _json_fits(projected, MAX_RAW_OUTPUT_BYTES):
                    del projected[key]
                    break
        return projected, notice

    def process_message(
        self,
        message: Message,
        *,
        tool: Tool | None,
        session_id: str = "",
        persistence_content: str | list[dict[str, Any]] | Iterator[str] | None = None,
        content_already_processed: bool = False,
    ) -> Message:
        """Keep the store port independent of tool-specific call arguments."""
        return self.process_message_with_context(
            message, tool=tool, session_id=session_id, persistence_content=persistence_content,
            content_already_processed=content_already_processed, search_context=None,
        )

    def process_message_with_context(
        self,
        message: Message,
        *,
        tool: Tool | None,
        session_id: str,
        persistence_content: str | list[dict[str, Any]] | Iterator[str] | None,
        content_already_processed: bool,
        search_context: SearchDelivery | None,
    ) -> Message:
        """Apply empty-result and immediate per-tool persistence policy.

        ``persistence_content`` lets a tool keep a bounded host-facing result
        while handing the complete text to this single persistence owner. It
        is never used as a second model-facing representation. For a spill
        the iterator supplies the complete text including any diagnostic.

        ``content_already_processed`` exempts an already bounded projection
        from both limits. A failure's ``model_context`` can still be a full
        diagnostic, even for tools that normally return unlimited pages.
        """

        if message.role != "tool" or not message.tool_call_id:
            return message
        model_content = message.content
        if _content_is_empty(model_content):
            display_name = message.name or (tool.name if tool is not None else "Tool")
            if display_name.casefold() == "bash":
                display_name = "Bash"
            return message.model_copy(
                update={"content": f"({display_name} completed with no output)"}
            )

        require_budget = message.tool_result_budget_exempt is False
        stream = persistence_content if isinstance(persistence_content, Iterator) else None
        if persistence_content is not None and stream is None:
            persisted = self._persist_content(
                persistence_content,
                message.tool_call_id,
                session_id=session_id,
                model_content=model_content,
            )
            if persisted is None:
                if require_budget and isinstance(model_content, str):
                    return message.model_copy(update={"content": _unsaved_preview(model_content)})
                return message.model_copy(update={"tool_result_budget_exempt": True})
            replacement = build_persisted_output(
                persisted, preview_label="Tool-bounded output" if _content_text(model_content) is not None else None,
            )
            return message.model_copy(update={"content": replacement, "tool_result_budget_exempt": not require_budget})

        if content_already_processed and stream is None:
            return message.model_copy(update={"tool_result_budget_exempt": True})

        declared_limit = getattr(tool, "max_result_size_chars", None)
        if isinstance(declared_limit, (int, float)) and math.isinf(declared_limit):
            # An unbounded output page does not imply an unbounded diagnostic.
            if not require_budget:
                return message
            declared_limit = None
        threshold = self.default_result_limit
        if isinstance(declared_limit, (int, float)):
            threshold = min(int(declared_limit), threshold)
        if stream is None and _content_size(model_content) <= threshold:
            return message

        if stream is not None or (message.name == "execute_code" and isinstance(model_content, str)
                                  and len(model_content) > PREVIEW_SIZE_CHARS):
            try:
                replacement = self._python_receipt(
                    stream if stream is not None else iter((model_content,)),
                    message.tool_call_id, session_id=session_id,
                )
            except (OSError, ValueError) as exc:
                # A spill already has a bounded capture reference. Preserve that recovery path.
                replacement = (f"{model_content}\nClean output storage failed ({type(exc).__name__})."
                               if stream is not None else _unsaved_preview(model_content))
            return message.model_copy(update={"content": replacement, "tool_result_budget_exempt": False})

        if message.name == "web_search" and isinstance(model_content, str):
            search = SearchPreview.parse(model_content, search_context.query if search_context else "")
            if search is not None:
                saved = self._save_search(message, session_id, search)
                if saved is None:
                    return message
                limit = min(threshold, search.minimum_chars(saved) + PREVIEW_SIZE_CHARS, len(model_content) - 1)
                if search_context is not None:
                    search_context.preview = search
                    search_context.path = saved
                    search_context.limit = limit
                return message.model_copy(update={
                    "content": search.render(saved, limit), "tool_result_budget_exempt": False,
                })

        persisted = self._persist_content(
            model_content,
            message.tool_call_id,
            session_id=session_id,
            pinned_field=getattr(tool, "preview_pinned_field", None),
        )
        if persisted is None:
            if require_budget and isinstance(model_content, str) and len(model_content) > PREVIEW_SIZE_CHARS:
                # Returning a huge error here can prevent the next model call.
                return message.model_copy(update={"content": _unsaved_preview(model_content)})
            return message
        replacement = build_persisted_output(persisted)
        return message.model_copy(update={"content": replacement, "tool_result_budget_exempt": not require_budget})

    def _result_path(self, session_id: str, tool_use_id: str, is_json: bool = False) -> Path:
        session = _safe_path_segment(session_id or self._default_session_id, "local")
        identifier = _safe_path_segment(tool_use_id, "tool-result")
        suffix = ".json" if is_json else ".txt"
        return self.root_dir / session / "tool-results" / (identifier + suffix)

    def _search_path(self, message: Message, session_id: str, search: SearchPreview) -> Path | None:
        call_id = message.tool_call_id or "tool-result"
        path = self._result_path(session_id, call_id)
        full = search.full_path
        if full is None:
            return path
        # Only reuse the full-result writer's in-session paths, including its
        # collision fallbacks. Never publish an excerpt as the missing original.
        expected = path if search.is_draft and full.suffix == ".txt" else self._result_path(
            session_id, f"{call_id}-full", is_json=True,
        )
        if full.parent != path.parent or not re.fullmatch(
            rf"(?:{re.escape(expected.stem)}(?:-[0-9a-f]{{12}})?|\.[0-9a-f]{{32}}){re.escape(expected.suffix)}",
            full.name,
        ):
            return None
        try:
            return full if not full.is_symlink() and full.is_file() else None
        except OSError:
            return None

    def _save_search(self, message: Message, session_id: str, search: SearchPreview) -> Path | None:
        assert isinstance(message.content, str) and message.tool_call_id
        path = self._search_path(message, session_id, search)
        if path is None:
            return None
        if search.minimum_chars(path) >= len(message.content):
            return None
        if search.full_path is not None:
            return path
        try:
            saved = _save_result_text(path, message.content)
        except OSError:
            return None
        return saved if search.minimum_chars(saved) < len(message.content) else None

    def enforce_fresh_budget(
        self,
        messages: list[Message],
        *,
        tools: Mapping[str, Tool],
        session_id: str = "",
    ) -> ToolResultBudgetOutcome:
        """Persist largest fresh results until their aggregate fits the budget."""

        candidates: list[tuple[int, int, Message]] = []
        original_chars = 0
        reads_only = True
        # User/host injections can follow a tool batch before it is first sent.
        # Only a model response closes that batch; a local reply has not sent it.
        last_assistant = next(
            (i for i in range(len(messages) - 1, -1, -1) if messages[i].is_model_response), -1,
        )
        for index in range(last_assistant + 1, len(messages)):
            message = messages[index]
            if message.role != "tool":
                continue
            # A write, script or plugin in this step could have replaced an
            # earlier source. A saved copy may be outside the tool's grants.
            if message._default_file_read is None:
                reads_only = False
            if not message.tool_call_id or message._tool_result_submitted:
                continue
            size = _content_size(message.content)
            # Protected text still consumes context even when it cannot be rewritten.
            original_chars += size
            # Legacy receipts stay frozen. New failure previews explicitly allow
            # the batch to shorten them while keeping the path to the full log.
            if message.tool_result_budget_exempt is None and is_persisted_output(message.content):
                continue
            if size and not message.tool_result_budget_exempt:
                candidates.append((size, index, message))

        searches: dict[int, tuple[SearchPreview, int]] = {}
        reducible = 0
        if original_chars > self.aggregate_budget:
            # Match each result to its own call, even when parallel calls finish
            # out of order or a user injection follows the batch.
            calls = (messages[last_assistant].tool_calls or []) if last_assistant >= 0 else []
            queries = {
                call.id: _normalize_web_search_query(call.function.arguments)
                for call in calls if call.function.name == "web_search"
            }
            for size, index, message in candidates:
                if message.name != "web_search" or not isinstance(message.content, str):
                    continue
                query = queries.get(message.tool_call_id or "", "")
                search = SearchPreview.parse(
                    message.content, query, allow_draft=message.tool_result_budget_exempt is False,
                )
                if search is not None:
                    path = self._search_path(message, session_id, search)
                    capacity = max(0, size - search.minimum_chars(path)) if path is not None else 0
                    searches[index] = search, capacity
                    reducible += capacity

        # A single read, explicit pagination and caller-supplied batch limits
        # retain their existing policy. Never shrink other tools to fund reads.
        read_excess = 0
        if reads_only and self._contextual_aggregate_budget and original_chars > DEFAULT_READ_BATCH_BUDGET_CHARS:
            reads = [size for size, _, message in candidates if message._default_file_read]
            if len(reads) > 1:
                read_excess = sum(reads) - DEFAULT_READ_BATCH_BUDGET_CHARS

        remaining_chars = original_chars
        edits: dict[int, dict[str, Any]] = {}
        for size, index, message in sorted(candidates, key=lambda item: -item[0]):
            if remaining_chars <= self.aggregate_budget and read_excess <= 0:
                break
            required_reduction = remaining_chars - self.aggregate_budget
            if message._default_file_read:
                # When several large pages must shrink, keep a useful head
                # and tail on each unless the general budget is tighter.
                required_reduction = max(required_reduction, min(read_excess, size - PREVIEW_SIZE_CHARS))
            if required_reduction <= 0:
                continue
            target_replacement_size = max(1, size - required_reduction)
            if index in searches:
                search, capacity = searches[index]
                # Reserve all source records. Share the required reduction in
                # proportion to removable text and reallocate after each edit.
                if not capacity:
                    continue
                reduction = (required_reduction * capacity + reducible - 1) // reducible
                target_replacement_size = size - reduction
                reducible -= capacity
                path = self._save_search(message, session_id, search)
                if path is None:
                    continue
                replacement = search.render(path, target_replacement_size)
            else:
                preview = None
                if read_excess > 0 and message._default_file_read:
                    preview = _read_page_preview(message)
                    if preview is None and remaining_chars <= self.aggregate_budget:
                        continue  # No safe whole-line split. Retain the original page.
                proposal = self._budget_replacement(
                    message, target_replacement_size, session_id=session_id, read_preview=preview,
                    pinned_field=getattr(tools.get(message.name or ""), "preview_pinned_field", None),
                )
                if proposal is None:
                    continue
                replacement, path = proposal
            replacement_size = len(replacement)
            if replacement_size >= size:
                continue
            messages[index] = message.model_copy(update={"content": replacement, "tool_result_budget_exempt": True})
            remaining_chars += replacement_size - size
            if message._default_file_read:
                read_excess -= size - replacement_size
            edits[index] = {"reason": "tool_result_budget", "originalChars": size}
            if path is not None:
                edits[index]["persistedPath"] = str(path)

        # A later write can fail or require a longer path. Reclaim space from
        # this pass's drafts only, before any edits reach the Session Log.
        if remaining_chars > self.aggregate_budget and searches:
            for index, edit in edits.items():
                if index not in searches:
                    continue
                search, _ = searches[index]
                path = Path(edit["persistedPath"])
                draft = messages[index]
                size = len(draft.content)
                if size <= search.minimum_chars(path):
                    continue
                replacement = search.render(path, size - (remaining_chars - self.aggregate_budget))
                messages[index] = draft.model_copy(update={"content": replacement})
                remaining_chars += len(replacement) - size
                if remaining_chars <= self.aggregate_budget:
                    break

        if remaining_chars > self.aggregate_budget and searches:
            _log.info(
                "Search batch exceeds budget after preserving sources and protected or unsaved results "
                "(remaining=%d, budget=%d)", remaining_chars, self.aggregate_budget,
            )
        return ToolResultBudgetOutcome(
            fresh_count=len(candidates),
            persisted_count=len(edits),
            original_chars=original_chars,
            remaining_chars=remaining_chars,
            edits=edits,
        )

    def _budget_replacement(
        self, message: Message, target_replacement_size: int, *, session_id: str, pinned_field: str | None,
        read_preview: str | None = None,
    ) -> tuple[str, str | None] | None:
        if isinstance(message.content, str) and is_persisted_output(message.content):
            return _shorten_receipt(message.content, len(message.content) - target_replacement_size)
        failure_text = message.content if message.tool_result_budget_exempt is False else None
        if isinstance(failure_text, str) and failure_text.startswith(_UNSAVED_NOTICE):
            # Never save a previous preview as if it were the complete output.
            return _unsaved_preview(failure_text, target_replacement_size), None
        persisted = self._persist_content(
            message.content, message.tool_call_id or "tool-result", session_id=session_id,
            pinned_field=pinned_field,
        )
        if persisted is None:
            if isinstance(failure_text, str):
                return _unsaved_preview(failure_text, target_replacement_size), None
            return None
        if read_preview is not None:
            label = "Partial first page"
            # Tight aggregate limits include the receipt itself. Re-fit whole
            # rows before consuming the next result to pay for that receipt.
            replacement = build_persisted_output(replace(persisted, preview=read_preview), preview_label=label)
            if len(replacement) > target_replacement_size:
                available = target_replacement_size - (len(replacement) - len(read_preview))
                preview = _read_page_preview(message, available) or (
                    "[Page omitted. Re-read the original path from offset=1 with a smaller limit.]"
                )
                replacement = build_persisted_output(replace(persisted, preview=preview), preview_label=label)
            return replacement, str(persisted.path)
        recovery = ""
        if message.name == "read_file":
            recovery = (
                "\nRe-read the original path from the matching read_file call with "
                "a smaller offset/limit to recover exact content."
            )
        elif message.name == "read_email":
            recovery = (
                "\nThis email page is incomplete in this preview. Do not advance next_offset "
                "until the full page is recovered. Re-read the original email at the same "
                "offset with a smaller limit and expected_sha256 from the matching call/result, "
                "or read the complete persisted output."
            )
        replacement = build_persisted_output(persisted) + recovery
        if len(replacement) > target_replacement_size:
            preview_limit = max(
                MIN_FAILURE_PREVIEW_CHARS if message.tool_result_budget_exempt is False else 1,
                len(persisted.preview) - (len(replacement) - target_replacement_size),
            )
            serialized = _content_text(message.content)
            assert serialized is not None  # Persisted above.
            # The pinned text counts toward this budget, not on top of it.
            preview, has_more = generate_pinned_preview(
                serialized[0], preview_limit, field=pinned_field, total_limit=preview_limit,
            )
            replacement = build_persisted_output(
                replace(persisted, preview=preview, has_more=has_more),
                preview_label=f"Preview (head + tail, up to {_format_size(preview_limit)})",
            ) + recovery
        return replacement, str(persisted.path)

    def _persist_content(
        self,
        content: str | list[dict[str, Any]],
        tool_use_id: str,
        *,
        session_id: str,
        model_content: str | list[dict[str, Any]] | None = None,
        pinned_field: str | None = None,
    ) -> PersistedToolResult | None:
        serialized = _content_text(content)
        if serialized is None:
            return None
        content_text, is_json = serialized
        path = self._result_path(session_id, tool_use_id, is_json)

        try:
            path = _save_result_text(path, content_text)
        except OSError:
            return None
        projected = _content_text(model_content) if model_content is not None else None
        if projected is None:
            preview, has_more = generate_pinned_preview(content_text, field=pinned_field)
        else:
            preview, has_more = projected[0], False
        return PersistedToolResult(
            path=path, original_size=len(content_text), is_json=is_json,
            preview=preview, has_more=has_more,
        )
