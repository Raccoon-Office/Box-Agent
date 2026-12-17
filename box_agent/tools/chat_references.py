"""Preserve files exposed to chat, including their local dependency closure.

Session Log owns reference/release facts. Artifact sidecars are only a derived
cross-tool cache; they never establish that a file is disposable.
"""

from __future__ import annotations

import ast
import asyncio
import codecs
from collections.abc import Iterable
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import hashlib
from heapq import merge
from html import unescape as _html_unescape
from html.parser import HTMLParser
import json
import logging
import os
from pathlib import Path
import re
from stat import S_ISREG
from typing import Any
from urllib.parse import unquote, urlsplit
import zipfile
import zlib
from xml.etree import ElementTree

from ..artifact_metadata import read_metadata as read_file_metadata, legacy_metadata_path, remove_metadata
from ..artifact_publication import (
    retain_chat_file, retained_chat_file_in,
    retained_chat_files_in, is_publication_metadata,
)
from ..session_log import SessionLogDurabilityError, run_session_io, run_session_write
from .base import ToolResult
from .shell_inspection import inspect_shell_command
from .skill_scratch import SKILL_SCRATCH_DIR_NAME, protect_scratch_reference, release_scratch_reference


_CURRENT: ContextVar[tuple["ChatReferences", frozenset[Path]] | None] = ContextVar(
    "chat_references", default=None,
)
_log = logging.getLogger(__name__)
_CSS_URL = re.compile(r'''(?:url\(\s*|@import\s+(?!url\())(?:"([^"]+)"|'([^']+)'|([^\s)"';]+))''', re.I)
_JS_IMPORT = re.compile(r'''(?:\bfrom\s*|\bimport\s*\(?\s*|\brequire\s*\(\s*|\bfetch\s*\(\s*|new\s+(?:URL|Worker)\s*\(\s*)["']([^"']+)["']''')
_MARKDOWN_LINK = re.compile(r'''!?\[[^\]\n]*\]\(\s*<?([^>\n]+?)>?(?:\s+["'][^\n]*["'])?\s*\)''')
_MARKDOWN_REFERENCE = re.compile(r"^\s*\[[^\]]+\]:\s*<?([^\n>]+)>?\s*$", re.M)
# The standard deck player assigns iframe.src from this JSON list at runtime.
_PLAYER_SLIDES = re.compile(r"\bconst\s+S\s*=\s*(\[[^\r\n]*?\])\s*;")
# Above this size a document is scanned in bounded chunks instead of parsed whole.
_FULL_PARSE_LIMIT = 8 * 1024 * 1024
_STREAMED_SCAN_LIMIT = 64 * 1024 * 1024
_STREAMED_SCAN_CHUNK = 1024 * 1024
# Links shorter than this survive a chunk boundary intact in the overlap window.
_STREAMED_SCAN_OVERLAP = 64 * 1024
_STREAMED_SCAN_CONTEXT = 64
_HTML_LINK_ATTRIBUTE = re.compile(
    r'''(?<![\w:.-])(xlink:href|src|href|poster|data|srcset)\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'=<>`]+))''',
    re.I,
)
_HTML_BASE = re.compile(r'''<base\b[^>]*?\bhref\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'>]+))''', re.I)


def _css_links(text: str) -> list[str]:
    return [next(value for value in match if value) for match in _CSS_URL.findall(text)]


# Publication must not treat comments or quoted examples as runtime dependencies.
_CSS_RESOURCE = re.compile(
    r'''/\*.*?(?:\*/|\Z)|"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|'''
    r'''(?:@import\s+(?=["'])|(?<![\w-])url\(\s*)(?:"([^"]+)"|'([^']+)'|([^\s()"']+)\s*\))''',
    re.I | re.S,
)


def _style_resources(text: str) -> Iterable[str]:
    for match in _CSS_RESOURCE.finditer(text):
        if match.lastindex:
            yield match[match.lastindex]


class _HTMLLinks(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.links: list[str] = []
        self.resources: list[tuple[str, str]] = []
        self._style = False
        self.base: str | None = None
        self._inert = 0

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag in {"template", "noscript"}:
            self._inert += 1
        if tag == "script" and not self._inert and attrs.get("src"):
            kind = (attrs.get("type") or "").strip().lower().split(";", 1)[0]
            if kind in {"", "module", "text/javascript", "application/javascript"}:
                self.resources.append(("script", attrs["src"]))
        if not self._inert:
            if tag == "style":
                self._style = (attrs.get("type") or "text/css").lower() == "text/css"
            if tag == "link" and "stylesheet" in (attrs.get("rel") or "").lower().split() and attrs.get("href"):
                self.resources.append(("stylesheet", attrs["href"]))
            if tag in {"img", "video", "audio"} and attrs.get("src"):
                self.resources.append(("media", attrs["src"]))
            if tag == "video" and attrs.get("poster"):
                self.resources.append(("media", attrs["poster"]))
            self.resources.extend(("asset", url) for url in _style_resources(attrs.get("style") or ""))
        if tag == "base" and not self._inert and self.base is None and "href" in attrs:
            self.base = attrs["href"] or ""
        for key in ("src", "href", "poster", "data", "xlink:href"):
            if attrs.get(key):
                self.links.append(attrs[key])
        if attrs.get("srcset"):
            self.links.extend(part.strip().split()[0] for part in attrs["srcset"].split(",") if part.strip())
        self.links.extend(_css_links(attrs.get("style") or ""))

    def handle_endtag(self, tag):
        if tag == "style":
            self._style = False
        if tag in {"template", "noscript"} and self._inert:
            self._inert -= 1

    def handle_data(self, data):
        if self._style:
            self.resources.extend(("asset", url) for url in _style_resources(data))


def _local_path(value: str, base: Path, root: Path) -> Path | None:
    value = value.strip().strip("<>")
    if value.startswith("local-file://"):
        value = value[len("local-file://"):]
    if os.name == "nt" and re.match(r"^[A-Za-z]:[/\\]", value):
        path = Path(os.path.abspath(value))
        return path if path.name else None
    try:
        parsed = urlsplit(value)
    except ValueError:
        return None
    if parsed.scheme and parsed.scheme.lower() != "file":
        return None
    if parsed.netloc not in ("", "localhost") or not parsed.path:
        return None
    decoded = unquote(parsed.path)
    if os.name == "nt" and re.match(r"^/[A-Za-z]:/", decoded):
        decoded = decoded[1:]
    path = Path(decoded)
    if "\x00" in decoded or any(len(os.fsencode(part)) > 255 for part in path.parts):
        return None
    path = Path(os.path.abspath(path if path.is_absolute() else base / path))
    return path if path.name and path != root else None


def _text_reference_paths(content: str, root: Path, *, require_file: bool = True) -> set[Path]:
    links = _MARKDOWN_LINK.findall(content)
    links += re.findall(r'''(?:local-file|file)://[^\s<>"'`\)\]]+''', content)
    links += re.findall(re.escape(str(root)) + r'''/[^\n<>"'`]{1,512}?\.[a-zA-Z0-9]{1,10}(?=[\s\]\)},;]|$)''', content)
    paths: set[Path] = set()
    for link in links:
        try:
            path = _local_path(link, root, root)
            if path is not None and (not require_file or path.is_file()):
                paths.add(path)
        except (OSError, RuntimeError, ValueError):
            continue
    return paths


def _resolve_reference_path(path: Path) -> Path | None:
    try:
        resolved = path.resolve()
    except (OSError, RuntimeError, ValueError):
        return None
    # Filesystem roots must not reach the per-file metadata writer.
    return resolved if resolved.name else None


def retain_scratch_chat_references(
    workspace: str | Path, content: str, session_log=None,
) -> None:
    """Record chat links before the host can clean session scratch."""
    root = Path(workspace).resolve()
    paths = _text_reference_paths(content, root, require_file=False)
    if paths:
        # Deduplicate against durable reference facts without replaying messages
        # or rebuilding unrelated caches at the end of the turn.
        references = ChatReferences(root, session_log=session_log, restore_history=False)
        references._retain_paths(paths, scratch_only=True)


def _declared_dependencies(path: Path, root: Path, *, base: Path | None = None) -> set[Path]:
    explicit = read_file_metadata(path, root).get("dependencies", [])
    if not isinstance(explicit, list):
        return set()
    return {
        candidate for link in explicit if isinstance(link, str)
        if (candidate := _local_path(link, base or path.parent, root)) is not None
    }


def _player_links(text: str) -> list[str]:
    if "e.src=S[n]" not in text:
        return []
    match = _PLAYER_SLIDES.search(text)
    if not match:
        return []
    slides = json.loads(match[1])
    return [slide for slide in slides if isinstance(slide, str)]


def _script_and_markdown_links(text: str, suffix: str) -> list[str]:
    links = _css_links(text) + _JS_IMPORT.findall(text)
    if suffix in {".html", ".htm"}:
        links.extend(_player_links(text))
    if suffix == ".md":
        links.extend(_MARKDOWN_LINK.findall(text))
        links.extend(_MARKDOWN_REFERENCE.findall(text))
    return links


def _first_group(match: tuple[str, ...]) -> str:
    return next((value for value in match if value), "")


def _streamed_text_links(path: Path, suffix: str) -> tuple[list[str], str | None]:
    """Scan a large text document in bounded, overlapping windows.

    Attribute patterns replace the HTML parser here: it rescans an unclosed
    comment on every chunk. Matching links inside comments or scripts only
    retains more files, which is the safe direction for cleanup.
    """
    html = suffix in {".html", ".htm", ".svg"}
    patterns = [_CSS_URL, _JS_IMPORT]
    if suffix == ".md":
        patterns += [_MARKDOWN_LINK, _MARKDOWN_REFERENCE]
    if html:
        patterns.append(_HTML_LINK_ATTRIBUTE)
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    links: list[str] = []
    html_base: str | None = None
    pending = ""
    # Characters kept before each window so look-behind and line anchors see context.
    context = 0
    read = 0
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(_STREAMED_SCAN_CHUNK)
            read += len(chunk)
            if read > _STREAMED_SCAN_LIMIT:
                raise ValueError(f"CHAT_REFERENCE_DEPENDENCIES_TOO_LARGE: {path}")
            final = not chunk
            window = pending + decoder.decode(chunk, final=final)
            # A match starting before the cut lies wholly inside this window
            # unless it is longer than the overlap; later starts wait for more text.
            cut = len(window) if final else max(context, len(window) - _STREAMED_SCAN_OVERLAP)
            if html:
                links.extend(_player_links(window))
            for pattern in patterns:
                for match in pattern.finditer(window, context):
                    if match.start() >= cut:
                        break
                    if pattern is _HTML_LINK_ATTRIBUTE:
                        # Attribute values carry character references, as HTMLParser decodes.
                        value = _html_unescape(_first_group(match.groups()[1:]))
                        if match[1].lower() == "srcset":
                            links.extend(part.strip().split()[0] for part in value.split(",") if part.strip())
                        elif value:
                            links.append(value)
                    elif value := _first_group(match.groups()):
                        links.append(value)
                        # CSS in a style attribute is decoded; text in <style> is not.
                        if html and (decoded := _html_unescape(value)) != value:
                            links.append(decoded)
            if html and html_base is None:
                base_match = _HTML_BASE.search(window, context)
                if base_match is not None and base_match.start() < cut:
                    html_base = _html_unescape(_first_group(base_match.groups())) or None
            if final:
                return links, html_base
            context = min(cut, _STREAMED_SCAN_CONTEXT)
            pending = window[cut - context:]


def _relative_html_base(href: str, directory: Path) -> Path | None:
    """Resolve a local document base without assuming a deployment origin."""
    try:
        url = urlsplit(href.strip().replace("\\", "/"))
    except ValueError:
        return None
    path = unquote(url.path)
    if url.scheme or url.netloc or path.startswith(("/", "\\")) or any(c in path for c in "{}<>\x00"):
        return None
    # A trailing slash or a dot segment denotes a directory. Otherwise the
    # last component is a document name, regardless of its extension.
    if path.rsplit("/", 1)[-1] not in {"", ".", ".."}:
        path = path.rpartition("/")[0]
    return directory / path


def check_web_resources(source: Path, target: Path, root: Path) -> None:
    """Check explicit relative resources at their final location without running the page."""
    if source.stat().st_size > _FULL_PARSE_LIMIT:
        return  # A partial parse cannot reliably establish the base URL.
    text = source.read_text(encoding="utf-8", errors="replace")
    if target.suffix.lower() == ".css":
        pending = [(target.parent, "asset", link) for link in _style_resources(text)]
    else:
        parser = _HTMLLinks()
        parser.feed(text)
        parser.close()
        base = _relative_html_base(parser.base or "", target.parent)
        if base is None:
            return
        pending = [(base, kind, src) for kind, src in dict.fromkeys(parser.resources)]
    remaining = _FULL_PARSE_LIMIT
    styles = {target} if target.suffix.lower() == ".css" else set()
    while pending:
        directory, kind, src = pending.pop()
        value = src.strip()
        if value.startswith(("/", "#")) or any(c in value for c in ("{", "}", "<", ">", "\\")):
            continue
        resource = _local_path(value, directory, root)
        if resource is None or (kind == "script" and resource.suffix.lower() not in {".js", ".mjs"}):
            continue
        if resource in styles or not resource.is_relative_to(root) or not resource.resolve().is_relative_to(root):
            continue
        if not resource.is_file():
            raise ValueError(
                f"Missing local {kind} {resource.relative_to(root).as_posix()} referenced by "
                f"{target.relative_to(root).as_posix()}. Preserve the relative directory layout "
                "or correct the URL, then recheck the final page and publish again."
            )
        if kind == "stylesheet" or (kind == "asset" and resource.suffix.lower() == ".css"):
            if len(styles) >= 64 or resource.stat().st_size > remaining:
                continue
            styles.add(resource)
            css = resource.read_bytes()
            remaining -= len(css)
            pending.extend(
                (resource.parent, "asset", url)
                for url in _style_resources(css.decode("utf-8", errors="replace"))
            )


def local_dependencies(path: Path, root: Path) -> set[Path]:
    """Read local links only; never execute delivered HTML, JS or documents."""
    links: list[str] = []
    base = path.parent
    suffix = path.suffix.lower()
    if suffix in {".html", ".htm", ".svg", ".css", ".js", ".mjs", ".md"}:
        html_base: str | None = None
        size = path.stat().st_size
        if size > _STREAMED_SCAN_LIMIT:
            raise ValueError(f"CHAT_REFERENCE_DEPENDENCIES_TOO_LARGE: {path}")
        if size > _FULL_PARSE_LIMIT:
            streamed, html_base = _streamed_text_links(path, suffix)
            links.extend(streamed)
        else:
            text = path.read_text(encoding="utf-8", errors="replace")
            if suffix in {".html", ".htm", ".svg"}:
                parser = _HTMLLinks()
                parser.feed(text)
                links.extend(parser.links)
                html_base = parser.base
            links.extend(_script_and_markdown_links(text, suffix))
        if html_base:
            relative_base = _relative_html_base(html_base, base)
            if relative_base is not None:
                base = relative_base
            elif (resolved := _local_path(html_base, base, root)) is not None:
                base = resolved if html_base.endswith("/") else resolved.parent
    elif suffix in {".docx", ".xlsx", ".pptx"} and zipfile.is_zipfile(path):
        with zipfile.ZipFile(path) as archive:
            for info in archive.infolist():
                if info.filename.endswith(".rels"):
                    if info.file_size > 1024 * 1024:
                        raise ValueError("CHAT_REFERENCE_RELATIONSHIPS_TOO_LARGE")
                    for node in ElementTree.fromstring(archive.read(info)).iter():
                        if node.attrib.get("TargetMode") == "External" and node.attrib.get("Target"):
                            links.append(node.attrib["Target"])
    # Generated pages repeat links heavily; resolve each distinct one once.
    embedded = {candidate for link in set(links) if (candidate := _local_path(link, base, root)) is not None}
    return embedded | _declared_dependencies(path, root, base=base)


@dataclass(frozen=True)
class Mutation:
    path: Path
    operation: str


def _iter_top_level_nodes(node: ast.AST) -> Iterable[ast.AST]:
    """Walk module-level executable AST nodes, skipping unexecuted def/class/lambda bodies."""
    # A call on the RHS still sees the previous binding (doc = Document(doc)).
    assignment = isinstance(node, (ast.Assign, ast.AnnAssign))
    if not assignment:
        yield node
    for child in ast.iter_child_nodes(node):
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            continue
        yield from _iter_top_level_nodes(child)
    if assignment:
        yield node


def _python_file_calls(code: str):
    """Resolve literal and assigned paths without executing user code."""
    try:
        tree = ast.parse(code)
    except (SyntaxError, ValueError, RecursionError):
        return
    values: dict[str, str] = {}
    path_objects: set[str] = set()
    filesystem_modules = {"os", "shutil"}
    imported_calls: dict[str, str] = {}
    nodes = list(_iter_top_level_nodes(tree))
    for node in nodes:
        if isinstance(node, ast.Import):
            filesystem_modules.update(alias.asname or alias.name for alias in node.names if alias.name in {"os", "shutil"})
        elif isinstance(node, ast.ImportFrom) and node.module in {"os", "shutil", "docx", "openpyxl", "pandas", "zipfile", "pptx"}:
            imported_calls.update((alias.asname or alias.name, alias.name) for alias in node.names)

    def is_path(node):
        return (
            isinstance(node, ast.Name) and node.id in path_objects
            or isinstance(node, ast.Call) and (
                isinstance(node.func, ast.Name) and node.func.id == "Path"
                or isinstance(node.func, ast.Attribute) and (
                    node.func.attr == "Path"
                    or (node.func.attr == "home" and getattr(node.func.value, "id", "") == "Path")
                    or (node.func.attr == "expanduser" and is_path(node.func.value))
                )
            )
            or isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div) and is_path(node.left)
        )

    def value(node):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value
        if isinstance(node, ast.Name):
            return values.get(node.id)
        if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.Div)):
            left, right = value(node.left), value(node.right)
            if left is not None and right is not None:
                return left + right if isinstance(node.op, ast.Add) else str(Path(left) / right)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if node.func.attr == "home" and getattr(node.func.value, "id", "") == "Path":
                return str(Path.home())
            if node.func.attr == "expanduser":
                raw = value(node.args[0] if node.args else node.func.value)
                return os.path.expanduser(raw) if raw else None
        if isinstance(node, ast.Call) and node.args:
            name = node.func.id if isinstance(node.func, ast.Name) else getattr(node.func, "attr", "")
            if name in {"Path", "str", "join"}:
                parts = [value(arg) for arg in node.args]
                if all(part is not None for part in parts):
                    return str(Path(*parts))
        return None

    for node in nodes:
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            if node.value is None:  # A bare annotation leaves the binding intact.
                continue
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                if isinstance(target, ast.Name):
                    if (resolved := value(node.value)) is not None:
                        values[target.id] = resolved
                    else:
                        values.pop(target.id, None)
                    if is_path(node.value):
                        path_objects.add(target.id)
                    else:
                        path_objects.discard(target.id)
        if not isinstance(node, ast.Call):
            continue
        name = node.func.id if isinstance(node.func, ast.Name) else getattr(node.func, "attr", "")
        if isinstance(node.func, ast.Name):
            name = imported_calls.get(name, name)
        receiver = value(node.func.value) if isinstance(node.func, ast.Attribute) and is_path(node.func.value) else None
        if name in {"remove", "rename", "replace", "move"} and isinstance(node.func, ast.Attribute):
            # Lists, strings and DataFrames have remove/replace/rename methods.
            # They are not filesystem mutations merely because names coincide.
            owner = node.func.value
            if not is_path(owner) and not (isinstance(owner, ast.Name) and owner.id in filesystem_modules):
                continue
        args = [value(arg) for arg in node.args]
        kwargs = {kw.arg: value(kw.value) for kw in node.keywords}
        yield name, receiver, args, kwargs


# Reader names map to the parameter used when the path is passed by keyword.
_PYTHON_READERS = {
    "Document": "docx", "load_workbook": "filename", "Presentation": "pptx",
    "ZipFile": "file", "PdfReader": "stream", "open": "file",
    "read_excel": "io", "ExcelFile": "path_or_buffer",
    "read_csv": "filepath_or_buffer", "read_table": "filepath_or_buffer",
    "read_json": "path_or_buf", "read_parquet": "path",
}


def python_read_paths(code: str, root: Path) -> Iterable[Path]:
    """Preflight statically identifiable reads before a retryable kernel call."""
    for name, receiver, args, kwargs in _python_file_calls(code):
        if receiver and name in {"read_bytes", "read_text", "open"}:
            path = receiver
        elif name in _PYTHON_READERS:
            path = args[0] if args else kwargs.get(_PYTHON_READERS[name])
        else:
            continue
        if not path or "\x00" in path:
            continue
        if name in {"open", "ZipFile"}:
            index = 0 if receiver else 1
            mode = args[index] if len(args) > index else kwargs.get("mode")
            if mode and mode.startswith(("w", "x", "a")):
                continue
        if path.lower().startswith("file:"):
            if local := _local_path(path, root, root):
                yield local
        elif not re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", path):
            yield root / path


def _python_mutations(code: str, root: Path) -> list[Mutation]:
    result = []
    for name, receiver, args, _ in _python_file_calls(code):
        targets: list[tuple[str | None, str]] = []
        if name in {"unlink", "rmdir", "remove", "rmtree"}:
            targets = [(receiver or (args[0] if args else None), "delete")]
        elif name in {"rename", "replace", "move"}:
            targets = [(receiver or (args[0] if args else None), "move")]
        for target, operation in targets:
            if target:
                result.append(Mutation((root / target).absolute(), operation))
    return result


def _javascript_mutations(code: str, root: Path) -> list[Mutation]:
    result = []
    methods = r"unlink|rm|rmdir|rename"
    calls = list(re.finditer(r"\b(" + methods + r")(?:Sync)?\s*\(", code))
    literals = list(re.finditer(r"\b(" + methods + r")(?:Sync)?\s*\(\s*(['\"])(.*?)\2(?:\s*,\s*(['\"])(.*?)\4)?", code))
    if len(calls) != len(literals):
        result.append(Mutation(root, "unresolved"))
    for match in literals:
        method, _, source, _, _ = match.groups()
        result.append(Mutation((root / source).absolute(), "move" if method == "rename" else "delete"))
    return result


def mutations(tool_name: str, arguments: dict, root: Path, *, python_runtime=False) -> list[Mutation]:
    if tool_name == "execute_code":
        return _python_mutations(arguments.get("code", ""), root)
    if tool_name != "bash":
        return []
    from .permissions import expand_inline_shell_path_variables
    import glob

    command = expand_inline_shell_path_variables(arguments.get("command", ""))
    inspection = inspect_shell_command(command)
    cwd = root
    directories = {root}
    result = []
    for invocation in inspection.invocations:
        name = Path(invocation.executable.replace("\\", "/")).name.lower()
        args = list(invocation.arguments)
        if name in {"cd", "set-location"} and args:
            cwd = (cwd / args[-1]).resolve()
            directories.add(cwd)
            continue
        targets: list[tuple[str, str]] = []
        separator = args.index("--") if "--" in args else len(args)
        positional = [arg for i, arg in enumerate(args) if i > separator or not arg.startswith("-")]
        if name in {"rm", "rmdir", "remove-item", "del", "erase", "unlink"}:
            targets = [(arg, "delete") for arg in positional]
        elif name in {"mv", "move", "move-item", "rename", "rename-item"} and len(positional) >= 2:
            targets = [(arg, "move") for arg in positional[:-1]]
        elif name == "find" and "-delete" in args:
            targets = [(arg, "delete") for arg in args[:next((i for i, arg in enumerate(args) if arg.startswith("-")), len(args))]] or [(".", "delete")]
        elif name in {"node", "nodejs"}:
            if any(option in args for option in ("-e", "--eval")):
                index = next(args.index(option) for option in ("-e", "--eval") if option in args)
                if index + 1 < len(args):
                    for directory in directories:
                        result.extend(_javascript_mutations(args[index + 1], directory))
            elif positional:
                for directory in directories:
                    script = (directory / positional[0]).resolve()
                    if script.is_file() and script.stat().st_size <= 1024 * 1024:
                        for execution_dir in directories:
                            result.extend(_javascript_mutations(script.read_text(errors="replace"), execution_dir))
        elif name.startswith(("python", "pypy")) and "-c" in args:
            index = args.index("-c")
            if index + 1 < len(args):
                for directory in directories:
                    result.extend(_python_mutations(args[index + 1], directory))
        for target, operation in targets:
            if any(char in target for char in "$`{}"):
                result.append(Mutation(root, "unresolved"))
                continue
            for directory in directories:
                path = directory / target
                candidates = [path, *glob.glob(str(path))] if glob.has_magic(str(path)) else [path]
                result.extend(Mutation(Path(candidate).absolute(), operation) for candidate in candidates)
    for match in re.finditer(
        r"(?:^|[;&|()]\s*)(?:\S*/)?(?:python[\d.]*|pypy[\d.]*)\b[^\n]*<<-?\s*['\"]?(\w+)['\"]?[^\n]*\n(.*?)\n\1(?:\n|$)",
        command,
        re.S | re.M,
    ):
        for directory in directories:
            result.extend(_python_mutations(match[2], directory))
    return result


class ChatReferences:
    def __init__(
        self, workspace: str | Path, messages=(), session_log=None, *, restore_history: bool = True,
    ) -> None:
        self.root = Path(workspace).resolve()
        self._scratch_root = self.root / SKILL_SCRATCH_DIR_NAME
        self.messages = messages
        self.log = session_log
        parent = _CURRENT.get()
        self._authority = parent[0] if parent else None
        self.paths: set[Path] = self._authority.paths.copy() if self._authority else set()
        self._deliveries: dict[Path, frozenset[Path]] = self._authority._deliveries.copy() if self._authority else {}
        self.denials: set[tuple[str, str]] = self._authority.denials if self._authority else set()
        self._restore(restore_history=restore_history)
        self._seen_assistant_messages = {id(message) for message in self.messages if getattr(message, "role", "") == "assistant"}
        self._check_lock = asyncio.Lock()

    def _append(self, kind: str, data: dict) -> None:
        if self.log is not None and callable(getattr(self.log, "append", None)):
            self.log.append(kind, data, ignorable=True)
            self.log.flush()

    def _cache_reference(self, path: Path, *, scratch_reference: bool) -> None:
        if scratch_reference:
            protect_scratch_reference(path)

    def _references_in_text(self, content) -> set[Path]:
        if isinstance(content, list):
            paths: set[Path] = set()
            for block in content:
                if isinstance(block, dict):
                    if block.get("type") == "text":
                        paths.update(self._references_in_text(block.get("text", "")))
                    for key in ("image_url", "file_url", "resource", "source"):
                        value = block.get(key)
                        if isinstance(value, dict):
                            value = value.get("url") or value.get("uri") or value.get("path")
                        if isinstance(value, str) and (path := _local_path(value, self.root, self.root)) and path.is_file():
                            paths.add(path)
            return paths
        if not isinstance(content, str):
            return set()
        return _text_reference_paths(content, self.root)

    def _restore_events(self, restore_history: bool) -> Iterable[dict]:
        events_of_type = getattr(self.log, "events_of_type", None)
        if not restore_history and callable(events_of_type):
            try:
                yield from merge(
                    events_of_type("chat/reference"),
                    events_of_type("chat/reference_deleted"),
                    key=lambda event: event["seq"],
                )
            except SessionLogDurabilityError:
                # Let the subsequent append surface the error after protecting the files.
                pass
            return
        events = getattr(self.log, "events", ()) if self.log is not None else ()
        if isinstance(events, (list, tuple)):
            yield from events

    def _restore(self, *, restore_history: bool) -> None:
        legacy: set[Path] = set()
        deleted: set[Path] = set()
        scratch_references: set[Path] = set()
        temporary_calls: set[str] = set()
        for event in self._restore_events(restore_history):
            data = event.get("data", {})
            if event.get("type") == "chat/reference":
                recorded: set[Path] = set()
                for value in data.get("paths", []):
                    if not isinstance(value, str):
                        continue
                    path = Path(os.path.abspath(value))
                    if not path.name:
                        continue
                    if restore_history:
                        try:
                            if path.exists() and not path.resolve().name:
                                continue
                        except OSError:
                            # Temporary inspection failure cannot discard a recorded path.
                            pass
                    recorded.add(path)
                self.paths.update(recorded)
                if isinstance(data.get("root"), str):
                    root = Path(data["root"])
                    if root in recorded and (data.get("delivered") or root.suffix.lower() in {".pptx", ".html", ".htm"}):
                        self._deliveries[root] = frozenset(recorded)
                if restore_history and any(path.is_relative_to(self._scratch_root) for path in recorded):
                    scratch_references.update(recorded)
            elif event.get("type") == "chat/reference_deleted":
                # The original symlink target and its alias are recorded separately.
                # A later file at the same path must not reinterpret the deletion.
                released = {
                    Path(os.path.abspath(value)) for value in data.get("paths", [])
                    if isinstance(value, str)
                }
                self._release(released)
                scratch_references.difference_update(released)
                deleted.update(released)
            elif restore_history and event.get("type") in {"tool/result", "assistant/message", "user/message"}:
                message = data if event.get("type") == "user/message" else data.get("message", {})
                result = data.get("result", {})
                raw = result.get("raw_output") or {}
                if raw.get("temporary") is True:
                    temporary_calls.add(data.get("tool_call_id", message.get("tool_call_id", "")))
                    continue
                if result.get("user_visible", True):
                    legacy.update(self._references_in_text(message.get("content")))
                    if raw.get("type") == "artifact":
                        for key in ("abs_path", "absolute_path", "path", "uri"):
                            if isinstance(raw.get(key), str):
                                path = _local_path(raw[key], self.root, self.root)
                                if path and path.is_file():
                                    legacy.add(path)
        if not restore_history:
            return
        # Older sessions logged the player without its dynamically loaded slides.
        for path, files in list(self._deliveries.items()):
            if path.name == "present.html" and not any(p.parent == path.parent / "slides" for p in files):
                self._retain_paths((path,), exclude=deleted)
        for message in self.messages:
            if getattr(message, "role", "") in {"assistant", "tool", "user"} and getattr(message, "tool_call_id", None) not in temporary_calls:
                legacy.update(self._references_in_text(message.content))
        recorded_references = self.paths.copy()
        for path in legacy - self.paths - deleted:
            self.retain(path)
        # Rebuild missing caches from durable facts, including after compaction.
        for path in recorded_references:
            in_scratch = path.is_relative_to(self._scratch_root)
            if in_scratch and not self._is_shared_scratch_directory(path):
                # exists() can hide a temporary access failure during cache rebuild.
                protect_scratch_reference(path)
            self._cache_reference(path, scratch_reference=in_scratch or path in scratch_references)

    def retain_text(self, content) -> None:
        for path in self._references_in_text(content):
            self.retain(path)

    def retain_output(self, raw) -> None:
        if isinstance(raw, dict) and raw.get("type") == "artifact":
            for key in ("abs_path", "absolute_path", "path", "uri"):
                if isinstance(raw.get(key), str):
                    path = _local_path(raw[key], self.root, self.root)
                    if path is not None:
                        self.retain(path)

    def retain(self, path: Path) -> None:
        self._retain_paths((path,))

    def _retain_paths(self, paths: Iterable[Path], *, scratch_only: bool = False, exclude: set[Path] | None = None) -> None:
        absolute_paths = (Path(os.path.abspath(path)) for path in paths)
        references = [
            (path, self._reference_closure(path, scratch_only=scratch_only))
            for path in absolute_paths
        ]
        scratch_paths = {
            candidate for _, closure in references for candidate in closure
            if candidate.is_relative_to(self._scratch_root)
        }
        # Cleanup needs the paths used in chat. Cache keys follow symlinks,
        # and a failed log write must leave every already exposed preview intact.
        for candidate in scratch_paths:
            protect_scratch_reference(candidate)
        for path, closure in references:
            scratch_reference = not scratch_paths.isdisjoint(closure)
            if scratch_only and not scratch_reference:
                continue
            if exclude:
                closure.difference_update(exclude)
            delivered = path in closure and (
                path.suffix.lower() in {".pptx", ".html", ".htm"}
                or read_file_metadata(path, self.root).get("type") == "artifact"
            )
            if closure - self.paths or (delivered and self._deliveries.get(path) != closure):
                record: dict[str, Any] = {"root": str(path), "paths": sorted(map(str, closure))}
                if delivered:
                    record["delivered"] = True
                self._append("chat/reference", record)
                if delivered:
                    self._deliveries[path] = frozenset(closure)
                self.paths.update(closure)
            for candidate in closure:
                self._cache_reference(candidate, scratch_reference=scratch_reference)

    def _is_shared_scratch_directory(
        self, path: Path, *, include_ancestors: bool = True, include_session_dirs: bool = True,
    ) -> bool:
        return (
            (include_session_dirs and path.parent == self._scratch_root) or path == self._scratch_root
            or (include_ancestors and self._scratch_root.is_relative_to(path))
        )

    def _reference_closure(self, path: Path, *, scratch_only: bool) -> set[Path]:
        pending, closure = [path], set()
        bundle_parents: set[Path] = set()
        workspace_only = scratch_only and not path.is_relative_to(self._scratch_root)
        while pending:
            candidate = pending.pop()
            if candidate in closure or is_publication_metadata(candidate, self.root):
                continue
            resolved = None
            try:
                resolved = candidate.resolve()
                if not resolved.name or is_publication_metadata(resolved, self.root):
                    continue
                if workspace_only:
                    if candidate == path and resolved.is_relative_to(self._scratch_root):
                        workspace_only = False
                    elif not (resolved.is_relative_to(self.root) or candidate.is_relative_to(self._scratch_root)):
                        continue
                try:
                    is_file = S_ISREG(candidate.stat().st_mode)
                except (FileNotFoundError, NotADirectoryError):
                    is_file = False
            except (OSError, RuntimeError, ValueError):
                # Keep known scratch entries without caching an unverified file.
                for known in (candidate, resolved):
                    if (known is not None and known.is_relative_to(self._scratch_root)
                            and not self._is_shared_scratch_directory(known)):
                        protect_scratch_reference(known)
                continue
            if candidate == path and not is_file:
                return set()
            if not is_file and any(self._is_shared_scratch_directory(item) for item in (candidate, resolved)):
                continue
            closure.update((candidate, resolved))
            if len(closure) > 2048:
                bundle_parents.update(item.parent for item in pending)
                bundle_parents.add(candidate.parent)
                break
            if is_file:
                try:
                    pending.extend(local_dependencies(candidate, self.root) - closure)
                except (OSError, RuntimeError, ValueError, ElementTree.ParseError, zipfile.BadZipFile, zlib.error):
                    # An unreadable/oversized dependency manifest must fail
                    # closed. Retain its bundle directory rather than guessing
                    # that the unresolved neighboring files are disposable.
                    bundle_parents.add(candidate.parent)
                    try:
                        pending.extend(_declared_dependencies(candidate, self.root) - closure)
                    except (OSError, RuntimeError, ValueError):
                        pass
        scratch_related = scratch_only or any(item.is_relative_to(self._scratch_root) for item in closure)
        for parent in bundle_parents:
            resolved = _resolve_reference_path(parent)
            if resolved is None:
                continue
            # An incomplete scan fails closed. A session scratch directory may be
            # retained whole; the root shared by every session never is.
            if any(
                self._is_shared_scratch_directory(
                    candidate, include_ancestors=scratch_related, include_session_dirs=False,
                )
                for candidate in (parent, resolved)
            ):
                continue
            closure.add(parent)
        return closure

    def affected(self, path: Path) -> set[Path]:
        lexical = Path(os.path.abspath(path))
        path = path.resolve()
        if path.name.startswith(".") and path.name.endswith(".artifact.json"):
            path = path.with_name(path.name[1:-len(".artifact.json")])
        result = {ref for ref in self.paths if any(ref == target or ref.is_relative_to(target) or ref.is_dir() and target.is_relative_to(ref) for target in (path, lexical))}
        if path.is_file():
            identity = path.stat()
            if identity.st_nlink > 1:
                for ref in self.paths:
                    if ref.is_file() and ref.samefile(path):
                        result.add(ref)
        if not path.name:
            return result
        return result

    def _user_request(self) -> str:
        if self._authority is not None:
            return self._authority._user_request()
        # A refused supplement neither grants deletion nor revokes an accepted request.
        for message in reversed(self.messages):
            if message.is_user_request:
                content = message.content
                if isinstance(content, str):
                    return content
                return "\n".join(block.get("text", "") for block in content if block.get("type") == "text")
        return ""

    def _prepare_check(self) -> None:
        if self._authority is not None:
            self.paths.update(self._authority.paths)
            self._deliveries.update(self._authority._deliveries)
        # Assistant links can be emitted between tools in the same run, without
        # going through artifact discovery. Capture them before any mutation.
        for message in self.messages:
            if getattr(message, "role", "") == "assistant" and id(message) not in self._seen_assistant_messages:
                self.retain_text(message.content)
                self._seen_assistant_messages.add(id(message))

    def _release(self, paths: set[Path]) -> None:
        self.paths.difference_update(paths)
        for root, files in list(self._deliveries.items()):
            if root in paths:
                del self._deliveries[root]
            elif not files.isdisjoint(paths):
                self._deliveries[root] = files - paths

    def delivery_risk(self, paths: set[Path] | frozenset[Path]) -> str:
        def display(path: Path) -> str:
            return str(path.relative_to(self.root) if path.is_relative_to(self.root) else path)

        impacts = []
        for root, files in sorted(self._deliveries.items()):
            if root in paths:
                impacts.append(f"将删除已交付的 {display(root)}，原文件将无法打开。")
            elif affected := files & paths:
                sample = "、".join(display(path) for path in sorted(affected)[:3])
                suffixes = {path.suffix.lower() for path in affected}
                consequence = "缺少运行依赖，可能无法正常显示"
                if suffixes & {".html", ".htm"}:
                    consequence = "无法加载对应页面"
                elif suffixes & {".png", ".jpg", ".jpeg", ".webp", ".svg", ".gif"}:
                    consequence = "丢失图片"
                elif suffixes & {".woff", ".woff2", ".ttf", ".otf"}:
                    consequence = "无法加载指定字体"
                impacts.append(f"删除 {sample} 会使 {display(root)} {consequence}。")
        return " ".join(impacts)

    def check(self, name: str, arguments: dict, approval: dict | None = None) -> tuple[ToolResult | None, frozenset[Path]]:
        self._prepare_check()
        return self._check_mutations(name, arguments, approval)

    def _check_mutations(self, name: str, arguments: dict, approval: dict | None) -> tuple[ToolResult | None, frozenset[Path]]:
        impacted = []
        try:
            changes = list(dict.fromkeys(mutations(name, arguments, self.root)))
            for change in changes:
                refs = self.paths.copy() if change.operation == "unresolved" else self.affected(change.path)
                if refs:
                    impacted.append((change, refs))
        except (OSError, ValueError, RuntimeError) as exc:
            return ToolResult(success=False, error=(
                f"Could not check chat references: {exc}. This tool call did not run. "
                "Continue with independent work."
            )), frozenset()
        if not impacted:
            return None, frozenset()
        request_hash = hashlib.sha256(self._user_request().encode()).hexdigest()
        if any((request_hash, str(ref)) in self.denials for _, refs in impacted for ref in refs):
            return ToolResult(success=False, error=(
                "CHAT_REFERENCE_DELETE_DENIED: Permission was declined. Stop deletion attempts "
                "for these paths and continue with independent work."
            )), frozenset()
        if any(change.operation != "delete" for change, _ in impacted):
            paths = sorted({str(ref) for _, refs in impacted for ref in refs})
            return ToolResult(success=False, error=(
                "CHAT_REFERENCE_PROTECTED: No part of this tool call ran. "
                "Submit unrelated work in a separate call. Preserved files used by chat: "
                + ", ".join(paths[:5])
                + (" (and more)" if len(paths) > 5 else "")
                + ". Stop cleanup retries, including alternate tools or parent-directory deletion, "
                "and continue the task. Normal edits and appends are allowed. "
                "Put future disposable scripts in $BOX_AGENT_SCRATCH_DIR and let the session "
                "clean them."
            )), frozenset()
        paths = {ref for _, refs in impacted for ref in refs}
        if name == "bash":
            # Bash uses the same references for the impact prompt and release.
            return None, frozenset(paths)
        # execute_code has no shell approval step. Bind consent to this invocation.
        impact = self.delivery_risk(paths)
        paths.update(change.path for change, _ in impacted)
        command = arguments.get("command", f"{name} " + json.dumps(arguments, sort_keys=True, ensure_ascii=False))
        fingerprints = {}
        for path in paths:
            if path.is_file():
                digest = hashlib.sha256()
                with path.open("rb") as stream:
                    for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                        digest.update(chunk)
                fingerprints[str(path)] = digest.hexdigest()
        request = {
            "type": "permission_request", "scope": "safety", "requested_scope": "dangerous_command",
            "reason": impact or "本次操作将删除聊天引用的文件，历史文件或页面依赖可能不可用。",
            "risk": impact or "deletes chat-referenced files", "command": command, "path": "; ".join(sorted(map(str, paths))),
            "temporary_supported": True, "persistent_supported": False,
            "chat_reference_delete": {
                "paths": sorted(map(str, paths)), "fingerprints": fingerprints,
                "invocation": hashlib.sha256(json.dumps([name, arguments], sort_keys=True, ensure_ascii=False).encode()).hexdigest(),
                "request": request_hash,
            },
        }
        if isinstance(approval, dict) and approval.get("chat_reference_delete") == request["chat_reference_delete"]:
            return None, frozenset(paths)
        return ToolResult(success=False, error="CHAT_REFERENCE_DELETE_CONFIRMATION_REQUIRED", permission_request=request), frozenset()

    async def acheck(self, name: str, arguments: dict, approval: dict | None = None) -> tuple[ToolResult | None, frozenset[Path]]:
        """Keep cleanup scans off the event loop and serialize guard state."""
        async with self._check_lock:
            await run_session_write(self.log, self._prepare_check)
            task = asyncio.create_task(asyncio.to_thread(self._check_mutations, name, arguments, approval))
            try:
                return await asyncio.shield(task)
            except asyncio.CancelledError:
                # A cancelled scan must settle before another check mutates the
                # same reference cache; it never authorizes tool execution.
                await asyncio.shield(task)
                raise

    async def adeleted(self, paths: frozenset[Path]) -> None:
        async with self._check_lock:
            if self.log is None:
                await run_session_io(self.deleted, paths)
            else:
                await run_session_write(self.log, self.deleted, paths)

    def deleted(self, paths: frozenset[Path]) -> None:
        gone = set()
        for path in paths:
            try:
                path.lstat()
            except (FileNotFoundError, NotADirectoryError):
                gone.add(path)
        if gone:
            self._append("chat/reference_deleted", {"paths": sorted(map(str, gone))})
            self._release(gone)
            # The release is durable before removing its derived cache. Do not
            # leave an orphan marker that would protect a future unrelated file.
            for path in gone:
                remove_metadata(path, self.root)
                # Release existing legacy caches only after durable deletion.
                legacy_metadata_path(path).unlink(missing_ok=True)
                release_scratch_reference(path)

    def denied(self, request: dict, paths: frozenset[Path] = frozenset()) -> None:
        if paths:
            request_hash = hashlib.sha256(self._user_request().encode()).hexdigest()
            self.denials.update((request_hash, str(path)) for path in paths)
        data = request.get("chat_reference_delete", {})
        self.denials.update((data.get("request", ""), path) for path in data.get("paths", []))


@contextmanager
def bind_chat_references(guard: ChatReferences | None, allowed: frozenset[Path] = frozenset()) -> Any:
    parent = _CURRENT.get()
    if parent is not None and guard is not None:
        guard.paths.update(parent[0].paths)
    token = _CURRENT.set((guard, allowed) if guard is not None else _CURRENT.get())
    try:
        yield
    finally:
        _CURRENT.reset(token)


def has_referenced_deletions() -> bool:
    current = _CURRENT.get()
    return bool(current and current[1])


def delivery_deletion_risk() -> str:
    current = _CURRENT.get()
    return current[0].delivery_risk(current[1]) if current and current[1] else ""


async def release_background_deletions() -> None:
    # The monitor task inherits the launching invocation's bound references.
    current = _CURRENT.get()
    if current and current[1]:
        guard, paths = current
        try:
            await guard.adeleted(paths)
        except (OSError, ValueError, RuntimeError) as exc:
            _log.warning("Could not update chat references after background execution: %s", exc)


def current_chat_policy() -> tuple[list[str], list[str]]:
    current = _CURRENT.get()
    return (sorted(map(str, current[0].paths)), sorted(map(str, current[1]))) if current else ([], [])


def chat_mutation_error(path: Path, operation="write", workspace: str | Path | None = None) -> ToolResult | None:
    if operation == "write":
        return None
    path = path.resolve()
    current = _CURRENT.get()
    protected = current[0].affected(path) if current else set()
    if not protected:
        return None
    if operation == "delete" and current and protected <= current[1]:
        return None
    return ToolResult(success=False, error=f"CHAT_REFERENCE_PROTECTED: No part of this tool call ran. Submit unrelated work in a separate call. Keep {path} available to chat; do not {operation} it as cleanup. Stop cleanup retries and continue the task. Normal edits and appends are allowed. Put future disposable scripts in $BOX_AGENT_SCRATCH_DIR and let the session clean them.")


def bash_chat_mutation_error(command: str, workspace: Path, *, python_runtime=False, retention_workspace: str | Path | None = None) -> ToolResult | None:
    for mutation in dict.fromkeys(mutations("bash", {"command": command}, workspace, python_runtime=python_runtime)):
        if denied := chat_mutation_error(mutation.path, mutation.operation, retention_workspace or workspace):
            return denied
    return None
