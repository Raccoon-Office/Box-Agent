"""Bounded text previews and best-effort streaming output persistence."""

from __future__ import annotations

import codecs
import os
import re
import tempfile
from pathlib import Path
from typing import BinaryIO, TextIO
from uuid import uuid4


OUTPUT_PREVIEW_BYTES = 32 * 1024
OUTPUT_REPLY_BYTES = 64 * 1024
RAW_OUTPUT_NOTICE = "Structured output externalized. Full JSON saved to: "
_CHUNK_CHARS = 8 * 1024
_OMITTED = b"\n...[middle omitted from preview]...\n"

_HEAD_BYTES = OUTPUT_PREVIEW_BYTES // 5
_TAIL_BYTES = OUTPUT_PREVIEW_BYTES - _HEAD_BYTES - len(_OMITTED)


class CapturedOutput(str):
    """A bounded reply with an internal reference to its complete output."""

    def __new__(cls, value: str, path: Path):
        instance = super().__new__(cls, value)
        instance.complete_path = path
        return instance

    def open_text(self) -> TextIO:
        """Read a complete spill without treating its host preview as the log."""
        if self.complete_path.is_symlink() or not self.complete_path.is_file():
            raise OSError("Original capture is unavailable")
        return self.complete_path.open(encoding="utf-8", newline="")


class OutputCapture:
    """Keep a bounded head/tail; spill the complete text only on overflow.

    Storage failures never interrupt kernel output draining. A failed or partial
    file is explicitly distinguished from a complete output file in the reply.
    """

    def __init__(self, directory: Path, label: str = "stdout") -> None:
        self.directory = directory
        self.label = label
        self.total_bytes = 0
        self._preview = b""
        self._stream: BinaryIO | None = None
        self._path: Path | None = None
        self._storage_error: str | None = None

    def append(self, text: str) -> None:
        # A single IOPub message may itself be huge. Do not encode or retain a
        # second complete copy of it while updating the preview/writing the file.
        for offset in range(0, len(text), _CHUNK_CHARS):
            chunk = text[offset:offset + _CHUNK_CHARS].encode("utf-8", errors="replace")
            previous_size = self.total_bytes
            self.total_bytes += len(chunk)
            if self.total_bytes > OUTPUT_PREVIEW_BYTES:
                if previous_size <= OUTPUT_PREVIEW_BYTES and self._storage_error is None:
                    try:
                        self.directory.mkdir(parents=True, exist_ok=True)
                        path = self.directory / f"{self.label}-{uuid4().hex}.txt"
                        self._stream = path.open("xb")
                        self._path = path
                        self._stream.write(self._preview)
                    except Exception as exc:
                        self._fail_storage(exc)
                if self._stream is not None:
                    try:
                        self._stream.write(chunk)
                    except Exception as exc:
                        self._fail_storage(exc)
            combined = self._preview + chunk
            if len(combined) <= OUTPUT_PREVIEW_BYTES:
                self._preview = combined
            else:
                self._preview = combined[:_HEAD_BYTES] + _OMITTED + combined[-_TAIL_BYTES:]

    def _fail_storage(self, exc: Exception) -> None:
        # Exception reprs may contain the entire offending output. Record only
        # the type; never let the diagnostic reproduce the original problem.
        self._storage_error = type(exc).__name__
        if self._stream is not None:
            try:
                self._stream.close()
            except Exception:
                pass
            self._stream = None

    def finish(self, *, with_reference: bool = False, preview_chars: int | None = None) -> str:
        if self._stream is not None:
            try:
                self._stream.close()
                self._stream = None
            except Exception as exc:
                self._fail_storage(exc)
        # Head/tail byte cuts can fall within a UTF-8 character. Dropping only
        # the incomplete boundary bytes keeps the preview valid and bounded.
        preview = self._preview.decode("utf-8", errors="ignore")
        if self.total_bytes <= OUTPUT_PREVIEW_BYTES:
            return preview
        if preview_chars is not None and len(preview) > preview_chars:
            head = preview_chars * 3 // 10
            preview = preview[:head] + _OMITTED.decode() + preview[-(preview_chars - head):]
        if self._storage_error is None and self._path is not None:
            status = (
                f"Full output saved to: {self._path}\n"
                "Read this file in bounded pages to recover omitted content."
            )
        else:
            status = (
                f"Full output unavailable (output persistence failed: {self._storage_error}). "
                "Only a head/tail preview is retained; omitted content cannot be recovered. "
                "Re-run a narrower diagnostic if needed; do not blindly repeat side effects."
            )
            if self._path is not None:
                status += f"\nPartial output file (not complete): {self._path}"
        reply = (
            f"<persisted-output>\nOutput too large ({self.total_bytes} UTF-8 bytes). "
            f"{status}\n\nPreview (head + tail):\n{preview}\n</persisted-output>"
        )
        if with_reference and self._storage_error is None and self._path is not None:
            return CapturedOutput(reply, self._path)
        return reply


def utf8_size(text: str) -> int:
    """Count bytes without allocating a second full copy of a large result."""
    return sum(
        len(text[offset:offset + _CHUNK_CHARS].encode("utf-8", errors="replace"))
        for offset in range(0, len(text), _CHUNK_CHARS)
    )


def bound_output_text(
    text: str, directory: Path, label: str = "result", *, inline_limit: int = OUTPUT_REPLY_BYTES,
    with_reference: bool = False,
) -> str:
    """Last defense for final text, including custom kernels and result hooks."""
    if len(text) <= inline_limit // 4 or (len(text) <= inline_limit and utf8_size(text) <= inline_limit):
        return text.encode("utf-8", errors="replace").decode("utf-8")
    capture = OutputCapture(directory, label)
    capture.append(text)
    return capture.finish(with_reference=with_reference)


MAX_JOB_OUTPUT_CHARS = 50_000
READ_CHUNK_BYTES = 64 * 1024
SPOOL_MEMORY_BYTES = 256 * 1024


def truncate_middle_output(
    text: str,
    label: str = "output",
    limit: int = MAX_JOB_OUTPUT_CHARS,
    *,
    tip: str = "",
) -> tuple[str, int]:
    """Bound text to ``limit`` payload chars using a 40%-head / 60%-tail split."""
    if not text or len(text) <= limit:
        return text, 0
    head_n = limit * 2 // 5
    tail_n = limit - head_n
    dropped = len(text) - limit
    suffix = f" {tip}" if tip else ""
    marker = (
        f"\n\n...[{label} truncated: dropped {dropped:,} chars "
        f"(showing first {head_n:,} + last {tail_n:,} of {len(text):,}).{suffix}]...\n\n"
    )
    return text[:head_n] + marker + text[-tail_n:], dropped


class JobOutputBuffer:
    """Unread bytes, spilling to a private temporary file above the RAM budget."""

    def __init__(self, *, max_memory_bytes: int | None = None) -> None:
        self._max_memory_bytes = SPOOL_MEMORY_BYTES if max_memory_bytes is None else max_memory_bytes
        self._stream: tempfile.SpooledTemporaryFile | None = None
        self.size = 0
        self._readable = 0

    def append(self, data: bytes) -> None:
        if not data:
            return
        if self._stream is None:
            self._stream = tempfile.SpooledTemporaryFile(max_size=self._max_memory_bytes)
        self._stream.seek(0, os.SEEK_END)
        self._stream.write(data)
        last_newline = data.rfind(b"\n")
        if last_newline >= 0:
            self._readable = self.size + last_newline + 1
        self.size += len(data)

    def finish(self) -> None:
        """Expose the final unterminated line once writing has stopped."""
        self._readable = self.size

    def peek_text(self, *, preview: bool = False) -> str:
        """Return currently readable text without consuming the buffer."""
        if not self._readable or self._stream is None:
            return ""
        self._stream.seek(0)
        if preview and self._readable > OUTPUT_PREVIEW_BYTES:
            head = self._stream.read(_HEAD_BYTES)
            self._stream.seek(self._readable - _TAIL_BYTES)
            data = head + _OMITTED + self._stream.read(_TAIL_BYTES)
        else:
            data = self._stream.read(self._readable)
        text = data.decode("utf-8", errors="replace")
        return text[:-1] if text.endswith("\n") else text

    @property
    def spilled(self) -> bool:
        return self._readable > self._max_memory_bytes

    def detach_readable(self) -> JobOutputBuffer | None:
        """Transfer complete lines to a reader, leaving any partial line with the producer."""
        if not self._readable or self._stream is None:
            return None
        snapshot = JobOutputBuffer(max_memory_bytes=self._max_memory_bytes)
        tail = JobOutputBuffer(max_memory_bytes=self._max_memory_bytes)
        if self.size > self._readable:
            self._stream.seek(self._readable)
            try:
                while chunk := self._stream.read(READ_CHUNK_BYTES):
                    tail.append(chunk)
                self._stream.truncate(self._readable)
            except BaseException:
                tail.close()
                raise
        snapshot._stream, snapshot.size = self._stream, self._readable
        self._stream, self.size, self._readable = tail._stream, tail.size, 0
        return snapshot

    def take_lines(self, filter_pattern: str | None = None) -> list[str]:
        snapshot = self.detach_readable()
        return snapshot.consume(filter_pattern) if snapshot else []

    def consume(self, filter_pattern: str | None, directory: Path | None = None) -> list[str]:
        """Read a detached stream. Regex matching requires at most one whole line at a time."""
        assert self._stream is not None
        try:
            pattern = re.compile(filter_pattern) if filter_pattern else None
        except re.error:
            pattern = None
        try:
            self._stream.seek(0)
            raw_lines = iter(self._stream.readline, b"")
            if directory is None:
                lines = (line.decode("utf-8", errors="replace").removesuffix("\n") for line in raw_lines)
                return [line for line in lines if pattern is None or pattern.search(line)]
            capture = OutputCapture(directory, "job")
            if pattern is None:
                decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
                while chunk := self._stream.read(READ_CHUNK_BYTES):
                    capture.append(decoder.decode(chunk))
                capture.append(decoder.decode(b"", final=True))
            else:
                for raw in raw_lines:
                    line = raw.decode("utf-8", errors="replace")
                    if pattern.search(line.removesuffix("\n")):
                        capture.append(line)
            text = capture.finish()
            return [text.removesuffix("\n")] if text else []
        finally:
            self.close()

    def close(self) -> None:
        if self._stream is not None:
            self._stream.close()
        self._stream = None
        self.size = self._readable = 0
