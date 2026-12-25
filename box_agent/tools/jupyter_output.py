"""Model-facing rendering of Jupyter streams, exceptions and displays."""

from __future__ import annotations

import base64
import io
import json
import re
import stat
from collections.abc import Callable, Iterator, Set
from pathlib import Path
from typing import TextIO
from uuid import uuid4

from .output_capture import OUTPUT_PREVIEW_BYTES, CapturedOutput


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


# Keep numerical diagnostics and repeated data rows verbatim. Font fallback
# changes rendering, so preserve the selected font/weight as well as its count.
_FONT_WEIGHT = re.compile(r"findfont: Failed to find font weight (.+?) for (.+?), now using (.+?)\.")
_FONT_GLYPH = re.compile(
    r"(?:(.{1,512}:\d+): )?UserWarning: Glyph (\d{1,7}) \([^\r\n]*\) "
    r"missing from ((?:current )?font(?:\(s\))?(?: [^\r\n]+)?)\."
)
_PLOT_SOURCE = re.compile(r"  [\w.]+\.(?:savefig|tight_layout|draw|show)\(.*\)")
_PIL_REPR = re.compile(r"<PIL\.Image\.Image image mode=(\S+) size=(\d+x\d+) at 0x[\da-fA-F]+>")
_IMAGE_DATA = re.compile(
    r"(?:data:image/[\w.+-]+;base64,|iVBORw0KGgo|/9j/|R0lGOD[lh])"
    r"[a-zA-Z0-9+/]{40,}={0,2}"
)
_BASE64_CONTINUATION = re.compile(r"[a-zA-Z0-9+/]*={0,2}")
_SIGNALS = ("findfont:", "Glyph ", "<PIL.Image.Image ", "data:image/", "iVBORw0KGgo", "/9j/", "R0lGOD", "<!--PLOT_DATA:")


def _font_counts(stream: TextIO) -> dict[str, int]:
    """Count bounded diagnostic keys first so the summary stays at its first occurrence."""
    counts: dict[str, int] = {}
    while chunk := stream.readline(65536):
        if len(chunk) >= 2048 or "findfont:" not in chunk:
            continue
        line = chunk.rstrip("\r\n")
        if line.startswith(("findfont: ", "WARNING:matplotlib.font_manager:findfont: ")):
            if line in counts or len(counts) < 32:
                counts[line] = counts.get(line, 0) + 1
    stream.seek(0)
    return counts


def _font_lines(stream: TextIO) -> Iterator[str]:
    """Count repeated fallback messages and group missing glyphs at each call site."""
    location = font = source = first = ""
    glyphs: list[str] = []
    counts = _font_counts(stream)
    after_warning = False
    while True:
        chunk = stream.readline(65536)
        line = chunk.rstrip("\r\n")
        if line in counts:
            count = counts[line]
            if not count:
                continue
            if count > 1:
                counts[line] = 0
                if weight := _FONT_WEIGHT.fullmatch(line):
                    summary = f"Font fallback ×{count:,}: {weight[2]} {weight[1]} → {weight[3]}"
                else:
                    summary = f"{line} (×{count:,})"
                chunk = summary + chunk[len(line):]
                line = summary
        match = _FONT_GLYPH.fullmatch(line) if "UserWarning: Glyph " in line and len(line) < 2048 else None
        if after_warning and (not source or source == chunk) and _PLOT_SOURCE.fullmatch(line):
            after_warning = False
            source = chunk
            continue
        if glyphs and (not match or len(glyphs) >= 256 or (match[1], match[3]) != (location, font)):
            if len(glyphs) == 1:
                yield first
            else:
                prefix = f"{location}: " if location else ""
                if location and re.search(r"[/\\]ipykernel_\d+[/\\]\d+\.py:\d+$", location):
                    prefix = f"Line {location.rsplit(':', 1)[1]}: "
                yield f"{prefix}Missing glyphs ×{len(glyphs)} in {font}: {''.join(glyphs)}\n"
            if source:
                yield source
            glyphs.clear()
            source = ""
        if not chunk:
            return
        after_warning = match is not None
        if match:
            location, number, font = match.groups()
            first = chunk
            value = int(number)
            glyphs.append(chr(value) if value <= 0x10FFFF and chr(value).isprintable() else f"U+{value:04X}")
        else:
            yield chunk


def _compact_stream(stream: TextIO, generated_pngs: Set[str]) -> Iterator[str]:
    """Yield cleaned text in order without replacing data rows with a preview."""
    in_image = False
    carry = ""
    for chunk in _font_lines(stream):
        split = len(chunk) == 65536 and not chunk.endswith(("\r", "\n"))
        chunk = carry + chunk
        carry = ""
        if in_image:
            chunk = chunk[_BASE64_CONTINUATION.match(chunk).end():]
            if not chunk:
                continue
            in_image = False
        if generated_pngs and chunk.startswith("<!--PLOT_DATA:"):
            if not chunk.endswith(("\r", "\n")):
                chunk += stream.readline(1024 * 1024)
            if _strip_plot_data(chunk, generated_pngs=generated_pngs) != chunk:
                continue
        if "<PIL.Image.Image " in chunk:
            chunk = _PIL_REPR.sub(r"<PIL.Image \1 \2>", chunk)
        # Retain delimiters, captions and other fields even on long image lines.
        # Hold enough of a split line to recognize an image header spanning reads.
        end = max(0, len(chunk) - 128) if split else len(chunk)
        last = 0
        for match in _IMAGE_DATA.finditer(chunk):
            if match.start() >= end:
                break
            yield chunk[last:match.start()] + "[image data]"
            last = match.end()
        in_image = last == len(chunk)
        if last < end:
            yield chunk[last:end]
        carry = chunk[max(end, last):]
    if carry:
        yield carry


def _clean_text(text: str, generated_pngs: Set[str]) -> Iterator[str]:
    if isinstance(text, CapturedOutput):
        with text.open_text() as stream:
            yield from _compact_stream(stream, generated_pngs)
    elif any(signal in text for signal in _SIGNALS):
        yield from _compact_stream(io.StringIO(text, newline=""), generated_pngs)
    elif text:
        yield text


_TRACE_HEADER = re.compile(r"([\w.]+)\s+Traceback \(most recent call last\)")
_TRACE_FRAME = re.compile(r"(?:Cell In\[\d+\], line (\d+)|File (.+):(\d+))(?:, in (.+))?")
_LIBRARY_PATH = re.compile(r"(?:^|/)(?:site-packages|dist-packages|lib/python\d+\.\d+|pandas/_libs)/")


def _script_name(path: str, workspace: Path, scratch: str | None) -> str | None:
    """Expose only workspace/scratch Python files without looking them up on disk."""
    if not path.endswith(".py") or _LIBRARY_PATH.search(path):
        return None
    source = Path(path)
    if source.parts[:1] == ("~",):
        source = Path.home().joinpath(*source.parts[1:])
    if ".." in source.parts:
        return None
    if source.is_absolute() and not (
        source.is_relative_to(workspace) or (scratch and source.is_relative_to(scratch))
    ):
        return None
    return source.name[:96]


def _model_traceback(error: str, workspace: Path, scratch: str | None) -> str:
    """Project ordinary IPython frames only. Preserve unfamiliar diagnostics verbatim."""
    if not isinstance(error, CapturedOutput) and "Traceback (most recent call last)" not in error:
        return error
    with (error.open_text() if isinstance(error, CapturedOutput) else io.StringIO(error)) as stream:
        header = _TRACE_HEADER.fullmatch(stream.readline(1024).rstrip())
        if not header:
            return error
        locations: list[str] = []
        scripts: list[str] = []
        script = None
        internal = False
        frame_line = None
        size = 0
        # Bound the projection even when the raw capture spilled to disk.
        while size <= OUTPUT_PREVIEW_BYTES and (chunk := stream.readline(OUTPUT_PREVIEW_BYTES + 1)):
            if len(chunk) > OUTPUT_PREVIEW_BYTES:
                return error
            line = chunk.rstrip()
            if not line:
                continue
            if line.startswith(header[1] + ":") and locations:
                remainder = stream.read(OUTPUT_PREVIEW_BYTES + 1)
                if len(remainder) > OUTPUT_PREVIEW_BYTES or "Traceback (most recent call last)" in remainder:
                    return error
                if "During handling of the above exception" in remainder or "direct cause of the following" in remainder:
                    return error
                reason = header[1] if line == header[1] + ":" else line
                return "\n".join([reason + remainder.rstrip(), *locations, *scripts])
            frame = _TRACE_FRAME.fullmatch(line)
            if frame:
                number, path, file_line, function = frame.groups()
                frame_line = number or file_line
                if path:
                    path = path.replace("\\", "/")
                    script = _script_name(path, workspace, scratch)
                    internal = not script
                else:
                    script = None
                    internal = bool(locations) and (function or "").partition("(")[0] in {
                        "_box_agent_write_audit", "_box_agent_check_read", "_box_agent_require_writable",
                    }
                if number and not internal:
                    locations.append(f"Line {number}" if not locations and not function else line)
                    size += len(locations[-1])
                continue
            arrow = re.fullmatch(r"\s*-*>\s*(\d+)\s+(.+)", line)
            if arrow and arrow[1] == frame_line:
                if script:
                    scripts.append(f"{script}:{frame_line}: {arrow[2][:220]}")
                    scripts = scripts[-2:]
                elif not internal:
                    locations[-1] += ": " + arrow[2]
                    size += len(arrow[2]) + 2
                frame_line = None
            elif re.fullmatch(r"\s+(?:\(\.\.\.\)\s+)?\d+(?:\s+.*)?", line):
                continue
            else:
                # A library call can repeat a verified location from a nested cell.
                caller = re.fullmatch(r"Line (\d+): (.+)", line)
                if not caller or not any(
                    line == location or (
                        re.match(rf"Cell In\[\d+\], line {caller[1]}\b", location)
                        and location.endswith(": " + caller[2])
                    ) for location in locations
                ):
                    return error
        return error


def compact_output(
    stdout: str, workspace: Path, *, generated_pngs: Set[str] = frozenset(),
    extra: list[str] | None = None, error: str | None = None, scratch: str | None = None,
) -> str | Callable[[], Iterator[str]] | None:
    """Supply the complete model text. Only a memory spill needs a lazy handoff."""
    extra = extra or []
    verified = {f"[{name}]" for name in generated_pngs}
    listing = (repr(sorted(Path(name).name for name in generated_pngs))
               if verified and verified.issubset(extra) else None)

    paths = {v[1:-1] for v in extra if v.startswith("[") and v.endswith("]")}
    targets = paths | {str(workspace / name) for name in paths} | {f"[{name}]" for name in paths}

    def chunks() -> Iterator[str]:
        printed = set()
        has_text = False
        ends_line = False
        for part in _clean_text(stdout, generated_pngs):
            line = part.rstrip("\r\n")
            if line == listing:
                continue
            if targets:
                printed.update(targets.intersection(line.split()))
                if line in targets:
                    printed.add(line)
            yield part
            has_text = True
            ends_line = part.endswith(("\r", "\n"))
        for item in extra:
            if item.startswith("[") and item.endswith("]"):
                name = item[1:-1]
                if item in printed or name in printed or str(workspace / name) in printed:
                    continue
            if has_text and not ends_line:
                yield "\n"
            yield item
            has_text, ends_line = True, False
        if not has_text and generated_pngs and stdout:
            yield "图表已生成"
            has_text = True
        if error:
            if has_text:
                yield "\n" if ends_line else "\n\n"
            yield "Error: "
            yield from _clean_text(_model_traceback(error, workspace, scratch), frozenset())

    parts: list[str] = []
    size = 0
    try:
        for part in chunks():
            size += len(part)
            if size > OUTPUT_PREVIEW_BYTES:
                return chunks
            parts.append(part)
    except (OSError, ValueError) as exc:
        # Retain the capture preview and the kernel outcome, including diagnostics.
        original = "\n".join([str(stdout), *extra]).strip("\r\n")
        if error:
            original += f"\n\nError: {error}"
        return f"{original}\nUnable to read full capture ({type(exc).__name__})."
    cleaned = "".join(parts).rstrip("\r\n")
    original = "\n".join(([stdout.rstrip("\r\n")] if stdout.strip() else []) + extra)
    if error:
        original = (original + "\n\n" if original else "") + f"Error: {error}"
    return cleaned if cleaned != original else None


def render_display(data: dict, directory: Path, images: list[str]) -> str:
    """Select one representation. Never inline image bytes in a model message."""
    for mime, suffix in (
        ("image/png", "png"), ("image/jpeg", "jpg"), ("image/webp", "webp"), ("image/gif", "gif"),
    ):
        if mime not in data:
            continue
        try:
            directory.mkdir(parents=True, exist_ok=True)
            path = directory / f"display-{uuid4().hex}.{suffix}"
            with path.open("xb") as stream:
                stream.write(base64.b64decode(data[mime]))
        except (OSError, TypeError, ValueError) as exc:
            return f"Image unavailable ({type(exc).__name__}). {data.get('text/plain', '')}"
        reference = path.relative_to(directory.parent.parent).as_posix()
        images.append(reference)
        return f"[{reference}]"
    for key in ("text/plain", "text/markdown", "text/html"):
        if isinstance(data.get(key), str):
            return data[key]
    if "application/json" in data:
        return json.dumps(data["application/json"], ensure_ascii=False)
    return f"Unsupported display format: {', '.join(data)}" if data else ""


def _error_location(content: dict, code: str) -> str:
    """Show only the innermost failing line traceable to the submitted cell."""
    frames = content.get("traceback")
    if not isinstance(frames, list):
        return ""

    lines = code.lstrip("\r\n").split("\n")
    for frame in reversed(frames):
        if not isinstance(frame, str):
            continue
        text = re.sub(r"\x1b\[[0-9;]*m", "", frame)
        match = re.match(r"\s*Cell In\[\d+\], line (\d{1,9})\b", text)
        if not match:
            continue
        number = int(match[1])
        if not 1 <= number <= len(lines):
            continue
        # A persistent kernel can also show functions defined in older cells.
        # Verify the source instead of trusting a line number from another cell.
        source = lines[number - 1].strip()
        arrow = re.search(rf"(?m)^[ \t]*-+> +{number} +(.*)$", text)
        if arrow:
            shown = arrow[1].strip()
        elif content.get("ename") in {"SyntaxError", "IndentationError", "TabError"}:
            shown = text.partition("\n")[2].partition("\n")[0].strip()
        else:
            continue
        if source and shown == source:
            return f"Line {number}: {source}\n"
    return ""


def _script_trace(
    content: dict, workspace: Path, scratch: str | None = None,
) -> str:
    """Keep the last two user script frames supplied by IPython, without file reads."""
    frames = content.get("traceback")
    if not isinstance(frames, list):
        return ""
    rows = []
    for frame in reversed(frames):
        if not isinstance(frame, str):
            continue
        text = re.sub(r"\x1b\[[0-9;]*m", "", frame)
        match = re.match(r'\s*File (.+?\.py):(\d{1,9})\b', text)
        if not match:
            continue
        name = _script_name(match[1].replace("\\", "/"), workspace, scratch)
        if name is None:
            continue
        number = int(match[2])
        arrow = re.search(rf"(?m)^[ \t]*-+> +{number} +(.*)$", text)
        if arrow:
            line = arrow[1].strip()
        elif content.get("ename") in {"SyntaxError", "IndentationError", "TabError"}:
            line = text.partition("\n")[2].partition("\n")[0].strip()
        else:
            continue
        if line:
            rows.append(f"{name}:{number}: {line[:220]}\n")
            if len(rows) == 2:
                break
    return "".join(reversed(rows))


def append_exception(
    capture, content: dict, code: str, *, workspace: Path | None = None, scratch: str | None = None,
) -> None:
    """Capture the traceback with the cell output for the shared result budget."""
    ansi = re.compile(r"\x1b\[[0-9;]*m")
    summary = ansi.sub("", f"{content.get('ename')}: {content.get('evalue')}")
    frames = content.get("traceback")
    if not isinstance(frames, list) or not frames:
        capture.append(summary + "\n")
        return
    location = _error_location(content, code)
    # Frame-only replies have no traceback header. Keep their scoped locations
    # without trusting unrelated cells or reading scripts from the filesystem.
    syntax = content.get("ename") in {"SyntaxError", "IndentationError", "TabError"}
    if workspace is not None and not syntax and all(
        not isinstance(frame, str) or re.match(
            r"\s*(?:Cell In\[\d+\], line \d+|File .+?\.py:\d+)", ansi.sub("", frame),
        ) for frame in frames
    ):
        capture.append(summary + "\n" + location + _script_trace(content, workspace, scratch))
        return
    summary = summary.rstrip()
    trace = ansi.sub("", "\n".join(map(str, frames))).rstrip()
    trace = re.sub(r"^-{10,}\n", "", trace, count=1)
    # IPython normally includes the final exception. Emit it once, at the tail.
    if trace == summary or trace.endswith("\n" + summary):
        trace = trace.removesuffix(summary).rstrip("\n")
    elif content.get("ename") == "SyntaxError" and summary.startswith(trace.rsplit("\n", 1)[-1] + " ("):
        # IPython can omit the filename and line number from the rendered message.
        trace = trace.rpartition("\n")[0]
    if trace:
        capture.append(trace + "\n")
    if location:
        statement = location.partition(": ")[2].rstrip()
        if trace.find(statement, max(0, trace.rfind("\nFile "))) < 0:
            capture.append(location)
    capture.append(summary + "\n")


def changed_files(workspace: Path, writes: dict) -> tuple[set[str], set[str]]:
    """Check only this cell's write targets, including nested files and revisions."""
    files, charts = set(), set()
    for name, before in writes.items():
        if name == "...":
            continue
        path = Path(name)
        if not path.is_absolute() or not path.is_relative_to(workspace):
            continue
        relative = path.relative_to(workspace)
        if any(part.startswith((".", "~")) for part in relative.parts) or path.suffix == ".tmp":
            continue
        try:
            if path.resolve(strict=True) != path:
                continue
            info = path.stat()
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(info.st_mode) or before == [info.st_ino, info.st_size, info.st_mtime_ns]:
            continue
        files.add(relative.as_posix())
        if path.suffix.lower() == ".png" and info.st_size:
            charts.add(relative.as_posix())
    return files, charts
