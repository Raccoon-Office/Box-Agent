"""Local web publication checks, Python reads and turn-scoped deletion refusals."""

from __future__ import annotations

import ast
from collections.abc import Iterable
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from html.parser import HTMLParser
import os
from pathlib import Path
import re
from urllib.parse import unquote, urlsplit

from .permissions import GrantStore
from .safety import DELETE_COMMAND_REASONS, _normalized_executable, direct_deletion_targets
from .shell_inspection import inspect_shell_command


_FULL_PARSE_LIMIT = 8 * 1024 * 1024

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
    literals = list(re.finditer(r"\b(" + methods + r")(?:Sync)?\s*\(\s*(['\"])(.*?)\2(?:\s*,\s*(['\"])(.*?)\4)?", code))
    for match in literals:
        method, _, source, _, _ = match.groups()
        result.append(Mutation((root / source).absolute(), "move" if method == "rename" else "delete"))
    return result


def _mutations(tool_name: str, arguments: dict, root: Path) -> list[Mutation]:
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
        name = _normalized_executable(invocation.executable)
        args = list(invocation.arguments)
        if name in {"cd", "set-location"} and args:
            cwd = (cwd / args[-1]).resolve()
            directories.add(cwd)
            continue
        if name in DELETE_COMMAND_REASONS:
            for directory in directories:
                result.extend(
                    Mutation(path.absolute(), "delete")
                    for path in direct_deletion_targets(invocation, directory, skip_dynamic=True)
                )
            continue
        targets: list[tuple[str, str]] = []
        separator = args.index("--") if "--" in args else len(args)
        positional = [arg for i, arg in enumerate(args) if i > separator or not arg.startswith("-")]
        if name in {"mv", "move", "move-item", "rename", "rename-item"} and len(positional) >= 2:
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
                    try:
                        script = (directory / positional[0]).resolve()
                        if not script.is_file() or script.stat().st_size > 1024 * 1024:
                            continue
                        code = script.read_text(errors="replace")
                    except (OSError, RuntimeError, ValueError):
                        continue
                    for execution_dir in directories:
                        result.extend(_javascript_mutations(code, execution_dir))
        elif name.startswith(("python", "pypy")) and "-c" in args:
            index = args.index("-c")
            if index + 1 < len(args):
                for directory in directories:
                    result.extend(_python_mutations(args[index + 1], directory))
        for target, operation in targets:
            if any(char in target for char in "$`{}"):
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


_DECLINED: ContextVar[set[Path] | None] = ContextVar("declined_deletions", default=None)


class DeletionDenials:
    """Remember only refused targets for this turn, including delegated tools."""

    def __init__(self, workspace: str | Path) -> None:
        self.root = Path(workspace).resolve()
        inherited = _DECLINED.get()
        self.paths = inherited if inherited is not None else set()

    def record(self, name: str, arguments: dict, request: dict) -> None:
        scope = request.get("scope")
        if scope not in {"safety", "filesystem"} or name not in {"bash", "execute_code"}:
            return
        target = GrantStore.filesystem_target(request) if scope == "filesystem" else None
        for change in _mutations(name, arguments, self.root):
            if change.operation != "delete":
                continue
            path = change.path.resolve()
            if scope == "safety":
                self.paths.add(path)
            elif target and (path.is_relative_to(target) or target.is_relative_to(path)):
                self.paths.add(target)

    def blocks(self, name: str, arguments: dict) -> bool:
        for change in _mutations(name, arguments, self.root):
            path = change.path.resolve()
            if any(path.is_relative_to(refused) or refused.is_relative_to(path) for refused in self.paths):
                return True
        return False


@contextmanager
def bind_deletion_denials(denials: DeletionDenials | None):
    token = _DECLINED.set(denials.paths if denials is not None else _DECLINED.get())
    try:
        yield
    finally:
        _DECLINED.reset(token)
