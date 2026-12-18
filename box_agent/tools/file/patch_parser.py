"""Parse update-only patches and locate all changes against the original text."""

from __future__ import annotations

import re
from dataclasses import dataclass

from ..argument_limits import MAX_PATCH_CHARS


class PatchError(ValueError):
    def __init__(self, code: str, reason: str, path: str = "", hunk: int = 0):
        super().__init__(reason)
        self.code = code
        self.path = path
        self.hunk = hunk


@dataclass(frozen=True)
class Hunk:
    anchor: str
    lines: tuple[str, ...]
    eof: bool


def parse_patch(patch: str) -> dict[str, list[Hunk]]:
    if not isinstance(patch, str) or not patch or "\x00" in patch:
        raise PatchError("INVALID_PATCH", "Expected non-empty patch text without NUL bytes.")
    if len(patch) > MAX_PATCH_CHARS:
        raise PatchError("PATCH_TOO_LARGE", "Split the patch into smaller calls.")
    lines = patch.strip().replace("\r\n", "\n").replace("\r", "\n").split("\n")
    if lines[0] in ("~~~", "```", "```diff", "```patch") and lines[-1] == lines[0][:3]:
        lines = lines[1:-1]
    if len(lines) < 3 or lines[0] != "*** Begin Patch" or lines[-1] != "*** End Patch":
        raise PatchError("INVALID_PATCH", "Expected *** Begin Patch through *** End Patch.")
    files: dict[str, list[Hunk]] = {}
    i, end = 1, len(lines) - 1
    prefix = "*** Update File: "
    while i < end:
        if not lines[i].startswith(prefix) or not (path := lines[i][len(prefix):].strip()):
            raise PatchError("INVALID_PATCH", "Only *** Update File: path is supported. Use write_file to create files.")
        hunks = files.setdefault(path, [])
        i += 1
        if i == end or not lines[i].startswith("@@"):
            raise PatchError("INVALID_PATCH", "Expected @@ before the changes.", path)
        while i < end and lines[i].startswith("@@"):
            header = lines[i]
            number = len(hunks) + 1
            if header != "@@" and not header.startswith("@@ "):
                raise PatchError("INVALID_PATCH", "Expected @@ or @@ anchor.", path, number)
            anchor = header[3:]
            if re.fullmatch(r"-\d+(,\d+)? \+\d+(,\d+)? @@.*", anchor):
                anchor = ""  # Line numbers are hints, never a way to resolve ambiguity.
            i += 1
            body = []
            while i < end and not lines[i].startswith(("@@", "*** ")):
                line = lines[i] or " "
                if line[0] not in " +-":
                    raise PatchError("INVALID_PATCH", "Prefix each line with space, - or +.", path, number)
                body.append(line)
                i += 1
            eof = lines[i] == "*** End of File"
            i += int(eof)
            if not any(line[0] in "+-" for line in body) or not any(line[0] != "+" for line in body):
                raise PatchError("INVALID_PATCH", "Include a change and at least one original line.", path, number)
            hunks.append(Hunk(anchor, tuple(body), eof))
    return files


def _unique_line(lines: list[str], expected: list[str], start: int, eof: bool) -> int:
    """Try exact text first, then ignore only trailing horizontal whitespace."""
    if eof:
        start = max(start, len(lines) - len(expected))
    if start + len(expected) <= len(lines):
        # Frame with newlines to match whole lines and include overlapping matches.
        # str.find avoids quadratic rescans of long runs of repeated context.
        original = expected
        for relaxed in (False, True):
            source = lines[start:]
            if relaxed:
                source = [line.rstrip(" \t") for line in source]
                expected = [line.rstrip(" \t") for line in expected]
            haystack = "\n" + "\n".join(source) + "\n"
            needle = "\n" + "\n".join(expected) + "\n"
            match = haystack.find(needle)
            if match < 0:
                continue
            if haystack.find(needle, match + 1) >= 0:
                raise PatchError("AMBIGUOUS_MATCH", "Multiple matches. Include more surrounding lines.")
            return start + haystack.count("\n", 0, match)
        # Diagnose partial lines only after both whole-line searches have failed.
        fragment = "\n".join(original)
        if fragment.strip() and fragment in "\n".join(lines[start:]):
            raise PatchError(
                "NO_MATCH",
                "Partial line match. Use edit_file for a substring "
                "or supply complete lines including indentation.",
            )
    raise PatchError("NO_MATCH", "Original lines not found. Use read_file and retry with current context.")


def _line_breaks(text: str) -> int:
    return text.count("\n") + text.count("\r") - text.count("\r\n")


def apply_hunks(text: str, hunks: list[Hunk]) -> str:
    # Keep original line endings, including mixed endings and an unterminated last line.
    if _line_breaks(text) > 250_000:
        raise PatchError("FILE_TOO_LARGE", "Too many lines for apply_patch.")
    rows = re.findall(r"([^\r\n]*)(\r\n|\n|\r|$)", text)[:-1]
    lines = [line for line, _ in rows]
    default = next((eol for _, eol in rows if eol), "\n")
    dependencies: list[tuple[int, int, int]] = []
    edits: list[tuple[int, int, list[str], int]] = []
    for number, hunk in enumerate(hunks, 1):
        old = [line[1:] for line in hunk.lines if line[0] != "+"]
        try:
            start = 0
            if hunk.anchor:
                anchor = _unique_line(lines, [hunk.anchor], 0, False)
                dependencies.append((anchor, anchor + 1, number))
                start = anchor + 1
            pos = _unique_line(lines, old, start, hunk.eof)
        except PatchError as exc:
            exc.hunk = number
            raise
        dependencies.append((pos, pos + len(old), number))
        # Context may be shared. Only contiguous runs of +/- lines mutate text.
        begin = pos
        added: list[str] = []
        for line in (*hunk.lines, " "):
            if line[0] == " ":
                if begin != pos or added:
                    edits.append((begin, pos, added, number))
                pos += 1
                begin, added = pos, []
            elif line[0] == "-":
                pos += 1
            else:
                added.append(line[1:])

    starts = set()
    for begin, end, _, number in edits:
        if begin in starts or any(
            other != number and begin < right and end > left
            for left, right, other in dependencies
        ):
            raise PatchError("OVERLAPPING_HUNKS", "Overlapping changes. Combine the hunks.", hunk=number)
        starts.add(begin)
    for begin, end, added, _ in sorted(edits, key=lambda item: item[0], reverse=True):
        local = rows[begin - 1][1] if begin else default
        if begin < len(rows):
            local = rows[begin][1] or local
        rows[begin:end] = [
            (value, (rows[i][1] if i < end else "") or local or default)
            for i, value in enumerate(added, begin)
        ]
    # An empty final row needs its own terminator, even in an originally
    # unterminated file. Otherwise deleting the last line can erase two rows.
    if rows and rows[-1][0] and not text.endswith(("\n", "\r")):
        rows[-1] = (rows[-1][0], "")
    result = "".join(line + (eol or (default if i < len(rows) - 1 else "")) for i, (line, eol) in enumerate(rows))
    # A bare CR followed by an empty LF row would be decoded as a single CRLF.
    expected_breaks = len(rows)
    if rows and not rows[-1][1]:
        expected_breaks -= 1
    if _line_breaks(result) != expected_breaks:
        raise PatchError("UNSAFE_NEWLINES", "Change would merge line endings. Include adjacent lines in the edit.")
    return result
