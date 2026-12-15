"""Recognize Python string literals in shell payloads that are not file paths.

Two kinds are masked:

* PDF dictionary keys read from pypdf/PyPDF2 reader-derived objects. Real
  path strings, unknown mappings, shell expansions and programs whose bindings
  are ambiguous remain visible to the existing permission checks.
* Literals whose own syntax rules out a filesystem path: XML/HTML markup
  (OOXML ``PartName="/ppt/..."`` attributes) and queries passed to ``xpath``. Markup stays visible in any program that
  can run a shell, start a process or evaluate code, since the literal may
  reach such a call through a variable.

The executed command is never changed; callers receive a same-length view for
path inspection only.
"""
from __future__ import annotations

import ast
import re
from pathlib import Path

from .shell_inspection import inspect_shell_command

_PDF_MODULES = {"pypdf", "PyPDF2"}
_SAFE_CALLS = {"print", "str", "repr", "len", "bool", "set", "list", "tuple", "sorted"}
_PDF_READS = {"get", "get_object", "items", "values", "keys", "extract_text"}
_DYNAMIC_CALLS = {"eval", "exec", "compile", "globals", "locals", "vars", "getattr", "setattr", "delattr", "__import__"}
_KEY = re.compile(r"/[A-Za-z][A-Za-z0-9_.+-]*\Z")
_PYTHON = re.compile(r"python(?:\d+(?:\.\d+)*)?(?:\.exe)?\Z", re.I)
_HOST_PYTHON = {"$BOX_AGENT_PYTHON", "${BOX_AGENT_PYTHON}", "$BOX_AGENT_PYTHON3", "${BOX_AGENT_PYTHON3}", "$BOX_AGENT_SANDBOX_PYTHON", "${BOX_AGENT_SANDBOX_PYTHON}"}


def _assigned(nodes):
    return {node.id for root in nodes for node in ast.walk(root)
            if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store)}


class _PdfKeys(ast.NodeVisitor):
    def __init__(self):
        self.modules = set()
        self.constructors = set()
        self.bindings = {}
        self.keys = []

    def kind(self, node):
        if isinstance(node, ast.Name):
            return self.bindings.get(node.id)
        if isinstance(node, ast.Attribute) and node.attr == "pages" and self.kind(node.value) == "reader":
            return "pages"
        if isinstance(node, ast.Subscript) and self.kind(node.value) in {"pages", "pdf"}:
            return "pdf"
        if isinstance(node, ast.BoolOp) and isinstance(node.op, ast.Or):
            if self.kind(node.values[0]) == "pdf" and all(isinstance(n, ast.Dict) for n in node.values[1:]):
                return "pdf"
        if isinstance(node, ast.Call):
            f = node.func
            if isinstance(f, ast.Name) and f.id in self.constructors:
                return "reader"
            if isinstance(f, ast.Attribute):
                if isinstance(f.value, ast.Name) and f.value.id in self.modules and f.attr == "PdfReader":
                    return "reader"
                if self.kind(f.value) == "pdf":
                    return {"get": "pdf", "get_object": "pdf", "items": "items", "values": "values"}.get(f.attr)
        return None

    def bind(self, target, kind):
        for name in _assigned([target]):
            self.bindings.pop(name, None)
            self.modules.discard(name)
            self.constructors.discard(name)
        if isinstance(target, ast.Name) and kind:
            self.bindings[target.id] = kind

    def visit_Import(self, node):
        for item in node.names:
            name = item.asname or item.name.split('.')[0]
            self.bind(ast.Name(id=name, ctx=ast.Store()), None)
            if item.name in _PDF_MODULES:
                self.modules.add(name)

    def visit_ImportFrom(self, node):
        for item in node.names:
            name = item.asname or item.name
            self.bind(ast.Name(id=name, ctx=ast.Store()), None)
            if node.module in _PDF_MODULES and item.name == "PdfReader" and not node.level:
                self.constructors.add(name)

    def visit_Assign(self, node):
        self.visit(node.value)
        kind = self.kind(node.value)
        for target in node.targets:
            self.bind(target, kind)

    def visit_For(self, node):
        self.visit(node.iter)
        kind = self.kind(node.iter)
        changed = _assigned(node.body) | _assigned([node.target])
        for name in changed:
            self.bind(ast.Name(id=name, ctx=ast.Store()), None)
        self.bind(node.target, "pdf" if kind in {"pages", "values"} else None)
        if kind == "items" and isinstance(node.target, (ast.Tuple, ast.List)) and len(node.target.elts) == 2:
            self.bind(node.target.elts[1], "pdf")
        for child in node.body:
            self.visit(child)
        for name in changed:
            self.bind(ast.Name(id=name, ctx=ast.Store()), None)
        for child in node.orelse:
            self.visit(child)

    def record(self, node):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and _KEY.fullmatch(node.value):
            self.keys.append(node)

    def visit_Subscript(self, node):
        if self.kind(node.value) == "pdf":
            self.record(node.slice)
        self.generic_visit(node)

    def references_pdf(self, node):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in {"str", "repr", "len", "bool"}:
            return False
        if isinstance(node, ast.Name) and (self.bindings.get(node.id) or node.id in self.modules or node.id in self.constructors):
            return True
        return any(self.references_pdf(child) for child in ast.iter_child_nodes(node))

    def visit_Call(self, node):
        f = node.func
        pdf_receiver = isinstance(f, ast.Attribute) and self.kind(f.value) == "pdf"
        if pdf_receiver and f.attr == "get" and node.args:
            self.record(node.args[0])
        self.generic_visit(node)
        safe = (isinstance(f, ast.Name) and f.id in _SAFE_CALLS | self.constructors
                or isinstance(f, ast.Attribute) and (pdf_receiver and f.attr in _PDF_READS
                    or isinstance(f.value, ast.Name) and f.value.id in self.modules and f.attr == "PdfReader"))
        # An unknown callback receiving a reader/module could mutate its type.
        arguments = [*node.args, *(keyword.value for keyword in node.keywords)]
        if not safe and (any(self.references_pdf(arg) for arg in arguments)
                         or isinstance(f, ast.Attribute) and self.references_pdf(f.value)):
            self.bindings.clear()
            self.modules.clear()
            self.constructors.clear()


def _key_spans(code):
    if len(code) > 65536:
        return []
    try:
        tree = ast.parse(code)
    except (SyntaxError, ValueError, RecursionError):
        return []
    unsupported = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda,
                   ast.NamedExpr, ast.Delete, ast.AugAssign, ast.AnnAssign, ast.Global, ast.Nonlocal,
                   ast.With, ast.AsyncWith, ast.AsyncFor, ast.ListComp, ast.SetComp,
                   ast.DictComp, ast.GeneratorExp, ast.Match)
    for node in ast.walk(tree):
        if isinstance(node, unsupported):
            return []
        if isinstance(node, ast.ExceptHandler) and node.name:
            return []
        if isinstance(node, ast.ImportFrom) and any(item.name == "*" for item in node.names):
            return []
        if isinstance(node, (ast.If, ast.While, ast.Try)) and _assigned([node]):
            return []
        if isinstance(node, ast.Call) and (
            isinstance(node.func, ast.Name) and node.func.id in _DYNAMIC_CALLS
            or isinstance(node.func, ast.Attribute) and (node.func.attr.startswith('__') or node.func.attr in {"update", "setdefault", "clear", "pop", "popitem"})
        ):
            return []
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if any(isinstance(t, (ast.Attribute, ast.Subscript)) for target in targets for t in ast.walk(target)):
                return []
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store) and node.id in _SAFE_CALLS:
            return []
        if isinstance(node, ast.alias) and (node.asname or node.name) in _SAFE_CALLS:
            return []
    visitor = _PdfKeys()
    try:
        visitor.visit(tree)
    except RecursionError:
        return []
    return _spans(code, visitor.keys)


def _spans(code, nodes):
    lines = code.splitlines(keepends=True)
    def offset(line, column):
        return sum(map(len, lines[:line - 1])) + len(lines[line - 1].encode('utf-8')[:column].decode('utf-8'))
    return [(offset(n.lineno, n.col_offset), offset(n.end_lineno, n.end_col_offset)) for n in nodes]


# Methods whose first argument is an XPath query, never a filesystem path.
# ElementTree ``find*`` is left out: absolute ElementPath queries are invalid
# there, and other libraries use the same names for real paths (fsspec).
_QUERY_METHODS = {"xpath"}
# Libraries whose element objects provide ``xpath``. A query is masked only in
# a program that imports one of them.
_XPATH_MODULES = {"lxml", "docx", "pptx", "openpyxl"}
# Calls that write or parse their string argument as document content. A
# markup literal is masked only when it reaches one of them unchanged.
_MARKUP_SINKS = {"writestr", "write", "writelines", "fromstring", "XML", "parseString", "feed"}
# Names that run a shell, start a process or execute generated code. A program
# that mentions any of them keeps its markup literals visible, because a
# literal assigned to a variable may reach such a call later.
_EXECUTING_NAMES = {"system", "popen", "Popen", "check_call", "check_output", "getoutput",
                    "getstatusoutput", "spawnl", "spawnle", "spawnlp", "spawnlpe", "spawnv",
                    "spawnve", "spawnvp", "spawnvpe", "posix_spawn", "posix_spawnp", "execl",
                    "execle", "execlp", "execlpe", "execv", "execve", "execvp", "execvpe",
                    "startfile", "create_subprocess_shell", "create_subprocess_exec",
                    *_DYNAMIC_CALLS}
_EXECUTING_MODULES = {"subprocess", "pty", "pexpect", "sh", "plumbum", "importlib", "runpy",
                      "ctypes", "commands", "multiprocessing", "concurrent"}


def _text(node):
    return isinstance(node, ast.Constant) and isinstance(node.value, str)


def _is_markup(node):
    if _text(node):
        return node.value.lstrip().startswith("<")
    if isinstance(node, ast.JoinedStr) and node.values and _text(node.values[0]):
        return node.values[0].value.lstrip().startswith("<")
    return False


def _simple_expression(node):
    if isinstance(node, (ast.Name, ast.Constant)):
        return True
    if isinstance(node, ast.Attribute):
        return _simple_expression(node.value)
    return isinstance(node, ast.Subscript) and _simple_expression(node.value) and _simple_expression(node.slice)


def _may_execute(tree):
    """Whether the program can hand a string to a shell, a process or eval."""
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            if any(item.name.split(".")[0] in _EXECUTING_MODULES for item in node.names):
                return True
        elif isinstance(node, ast.ImportFrom):
            if (node.module or "").split(".")[0] in _EXECUTING_MODULES:
                return True
            if any(item.name in _EXECUTING_NAMES or item.name == "*" for item in node.names):
                return True
        elif isinstance(node, ast.Name) and node.id in _EXECUTING_NAMES:
            return True
        elif isinstance(node, ast.Attribute) and node.attr in _EXECUTING_NAMES:
            return True
    return False


def _imports(tree, modules):
    for node in ast.walk(tree):
        if isinstance(node, ast.Import) and any(item.name.split(".")[0] in modules for item in node.names):
            return True
        if isinstance(node, ast.ImportFrom) and (node.module or "").split(".")[0] in modules:
            return True
    return False


def _may_rebind(tree, names):
    """Whether a method name could refer to something other than the library's.

    A program that binds, defines, imports or spells out one of ``names``, or
    reaches attributes dynamically, could route a masked literal to ``open``
    or a shell (``SimpleNamespace(xpath=open)``, ``os.__dict__[...]``).
    """
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and (
            node.attr.startswith("__") or node.attr in names and not isinstance(node.ctx, ast.Load)
        ):
            return True
        if isinstance(node, ast.Name) and (node.id in names or node.id in _DYNAMIC_CALLS):
            return True
        if isinstance(node, (ast.keyword, ast.arg)) and node.arg in names:
            return True
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.name in names:
            return True
        if isinstance(node, ast.alias) and (node.asname or node.name.split(".")[-1]) in names:
            return True
        if _text(node) and node.value in names:
            return True
    return False


class _NonPathLiterals(ast.NodeVisitor):
    def __init__(self, tree, markup, query):
        self.markup = markup
        self.query = query
        self.literals = []
        self.parents = {child: parent for parent in ast.walk(tree) for child in ast.iter_child_nodes(parent)}
        self.names = {}
        for node in ast.walk(tree):
            if isinstance(node, ast.Name):
                self.names.setdefault(node.id, []).append(node)

    def reaches_sink(self, node, depth=0):
        """Whether ``node`` flows unchanged into a document write or parse.

        Lists, list comprehensions, ``"sep".join(...)`` and a variable that is
        assigned once and only used that way pass the literal along. Anything
        else (slicing, string methods, concatenation, ``open``) keeps it
        visible.
        """
        if depth > 8:
            return False
        parent = self.parents.get(node)
        if isinstance(parent, ast.keyword):
            node, parent = parent, self.parents.get(parent)
        if isinstance(parent, ast.Call) and node is not parent.func:
            f = parent.func
            if not isinstance(f, ast.Attribute):
                return False
            if f.attr in _MARKUP_SINKS:
                return True
            return f.attr == "join" and _text(f.value) and self.reaches_sink(parent, depth + 1)
        if isinstance(parent, (ast.List, ast.Tuple)):
            return self.reaches_sink(parent, depth + 1)
        if isinstance(parent, ast.ListComp) and node is parent.elt:
            return self.reaches_sink(parent, depth + 1)
        if (isinstance(parent, ast.Assign) and node is parent.value and len(parent.targets) == 1
                and isinstance(parent.targets[0], ast.Name)):
            uses = self.names.get(parent.targets[0].id, [])
            stores = [use for use in uses if not isinstance(use.ctx, ast.Load)]
            loads = [use for use in uses if isinstance(use.ctx, ast.Load)]
            return len(stores) == 1 and bool(loads) and all(self.reaches_sink(use, depth + 1) for use in loads)
        return False

    def visit_Call(self, node):
        f = node.func
        if (self.query and isinstance(f, ast.Attribute) and f.attr in _QUERY_METHODS
                and node.args and _text(node.args[0])):
            self.literals.append(node.args[0])
        self.generic_visit(node)

    def visit_Constant(self, node):
        if self.markup and _is_markup(node) and self.reaches_sink(node):
            self.literals.append(node)

    def visit_JoinedStr(self, node):
        values = [v.value for v in node.values if isinstance(v, ast.FormattedValue)]
        if (self.markup and _is_markup(node) and all(_simple_expression(v) for v in values)
                and self.reaches_sink(node)):
            self.literals.append(node)
            return
        # Before Python 3.12 the literal parts of an f-string carry the
        # position of the whole f-string, so only the expressions are visited.
        for value in values:
            self.visit(value)


def _literal_spans(code):
    if len(code) > 65536:
        return []
    try:
        tree = ast.parse(code)
    except (SyntaxError, ValueError, RecursionError):
        return []
    visitor = _NonPathLiterals(
        tree,
        markup=not _may_execute(tree) and not _may_rebind(tree, _MARKUP_SINKS),
        query=_imports(tree, _XPATH_MODULES) and not _may_rebind(tree, _QUERY_METHODS),
    )
    try:
        visitor.visit(tree)
    except RecursionError:
        return []
    return _spans(code, visitor.literals)


def _python_invocation(invocation, inspection):
    if invocation.indirect or invocation.shell_depth:
        return False
    executable = invocation.executable
    if executable in _HOST_PYTHON:
        name = executable.lstrip('$').strip('{}')
        return name not in inspection.assigned_variables
    return bool(_PYTHON.fullmatch(executable.rsplit('/', 1)[-1])) and 'PATH' not in inspection.assigned_variables


def _python_sources(command):
    inspection = inspect_shell_command(command)
    if inspection.ambiguous_regions or inspection.substitutions:
        return
    for invocation in inspection.invocations:
        if not _python_invocation(invocation, inspection):
            continue
        words = invocation.words
        index = invocation.executable_index + 1
        while index < len(words) and words[index] in {'-u', '-B', '-I', '-S', '-E'}:
            index += 1
        if index < len(words) and words[index] == '-c' and index + 1 < len(words):
            raw = invocation.raw_words[index + 1]
            if raw and raw[:1] in {"'", '"'} and raw[-1:] == raw[:1] and raw[1:-1] == words[index + 1] and command.count(raw) == 1:
                if raw[0] == "'" or not any(ch in raw for ch in '$`\\'):
                    yield command.index(raw) + 1, words[index + 1]
    heredocs = [r for r in inspection.redirections if r.operator in {'<<', '<<-'}]
    if len(heredocs) != 1:
        return
    redirect = heredocs[0]
    if redirect.operator != '<<' or redirect.shell_depth or not redirect.raw_target:
        return
    if not re.fullmatch(r"(['\"])[A-Za-z_][A-Za-z0-9_]*\1", redirect.raw_target):
        return
    invocation = inspection.invocations[redirect.invocation_index]
    if not _python_invocation(invocation, inspection) or any(arg not in {'-', '-u', '-B', '-I', '-S', '-E'} for arg in invocation.arguments):
        return
    matches = list(re.finditer(r'(?<![0-9<])<<\s*' + re.escape(redirect.raw_target), inspection.shell_text))
    if len(matches) != 1:
        return
    header_end = command.find('\n', matches[0].end())
    if header_end < 0 or command[:header_end].endswith('\\'):
        return
    start = header_end + 1
    end = re.search(r'^' + re.escape(redirect.target) + r'\r?$', command[start:], re.M)
    if end:
        yield start, command[start:start + end.start()]


def mask_python_non_path_literals(command: str) -> str:
    """Mask Python literals that are proven not to be filesystem paths."""
    if "python" not in command.lower():
        return command
    spans = [(start + a, start + b) for start, code in _python_sources(command)
             for a, b in (*_key_spans(code), *_literal_spans(code))]
    for start, end in sorted(set(spans), reverse=True):
        command = command[:start] + ' ' * (end - start) + command[end:]
    return command


def python_argument_literals(command, inspection, invocation):
    """Yield string data only for matching selected attachments, never as general grants."""
    if not _python_invocation(invocation, inspection):
        return
    arguments = invocation.arguments
    if '-c' in arguments:
        index = arguments.index('-c') + 1
        try:
            sources = [invocation.resolve_argument(index, arguments[index])]
        except (IndexError, ValueError):
            return
    elif any(r.operator == '<<' and inspection.invocations[r.invocation_index] is invocation
             for r in inspection.redirections):
        sources = [code for _, code in _python_sources(command)]
    else:
        return
    for code in sources:
        if len(code) > 65536:
            continue
        try:
            tree = ast.parse(code)
        except (ValueError, SyntaxError, RecursionError):
            continue
        for node in ast.walk(tree):
            if _text(node) and node.value and '\x00' not in node.value:
                yield node.value


_ATTACHMENT_IMPORTS = {
    ('docx', 'Document'): 'constructor',
    ('pptx', 'Presentation'): 'constructor',
    ('openpyxl', 'Workbook'): 'constructor',
    ('openpyxl', 'load_workbook'): 'constructor',
    ('pathlib', 'Path'): 'path_constructor',
    ('io', 'open'): 'open',
    ('builtins', 'open'): 'open',
}
_DOCUMENT_EDITS = {
    'add_heading', 'add_paragraph', 'add_table', 'add_page_break', 'add_section',
    'create_sheet', 'remove_sheet',
}


def python_attachment_readonly(command: str, target: str, workspace_dir: str | None) -> bool:
    """Recognize simple reads and Office saves to a different literal path.

    Only one direct inline invocation is eligible. Track the receiver of each
    call instead of inferring safety from a method name or from missing writes.
    Unknown flow, callbacks and rebinding retain the write check.
    """
    sources = list(_python_sources(command))
    if len(sources) != 1:
        return False
    return python_source_readonly(sources[0][1], target, workspace_dir)


def python_source_readonly(code: str, target: str, workspace_dir: str | None) -> bool:
    """Recognize the same limited read-only forms in inline and local Python."""
    if len(code) > 65536:
        return False
    try:
        tree = ast.parse(code)
        cwd = Path(workspace_dir or Path.cwd()).resolve()
        original = Path(target).resolve()
        return _readonly_statements(tree.body, cwd, original)
    except (SyntaxError, ValueError, OSError, RuntimeError):
        return False


def _readonly_statements(statements: list[ast.stmt], cwd: Path, original: Path) -> bool:
    bindings = {'open': 'open', 'print': 'pure', 'str': 'pure', 'len': 'pure', 'repr': 'pure'}

    def bind(name: str, kind: str | None) -> bool:
        if not kind or name in bindings:
            return False
        bindings[name] = kind
        return True

    def expression(node: ast.expr) -> str | None:
        if isinstance(node, ast.Constant):
            return 'value'
        if isinstance(node, ast.Name):
            return bindings.get(node.id)
        if not isinstance(node, ast.Call) or any(k.arg is None for k in node.keywords):
            return None
        if any(expression(arg) != 'value' for arg in [*node.args, *(k.value for k in node.keywords)]):
            return None

        func = node.func
        kind = bindings.get(func.id) if isinstance(func, ast.Name) else None
        mode_index = 1
        if isinstance(func, ast.Attribute):
            receiver = expression(func.value)
            if receiver in {'io', 'builtins', 'path'} and func.attr == 'open':
                kind = 'open'
                mode_index = 0 if receiver == 'path' else 1
            elif receiver == 'path' and func.attr in {'read_text', 'read_bytes'}:
                return 'value'
            elif receiver == 'reader' and func.attr in {'read', 'readline', 'readlines', 'close'}:
                return 'value'
            elif receiver == 'document':
                if func.attr in _DOCUMENT_EDITS:
                    return 'value'
                if (func.attr == 'save' and len(node.args) == 1 and not node.keywords
                        and _text(node.args[0]) and (cwd / node.args[0].value).resolve() != original):
                    return 'value'
        if kind == 'open':
            modes = node.args[mode_index:mode_index + 1] + [k.value for k in node.keywords if k.arg == 'mode']
            if all(_text(mode) and mode.value in {'r', 'rt', 'tr', 'rb', 'br'} for mode in modes):
                return 'reader'
        return {'constructor': 'document', 'path_constructor': 'path', 'pure': 'value'}.get(kind)

    pending = list(reversed(statements))
    while pending:
        statement = pending.pop()
        if isinstance(statement, ast.Import):
            for alias in statement.names:
                if alias.name not in {'io', 'builtins'} or not bind(alias.asname or alias.name, alias.name):
                    return False
        elif isinstance(statement, ast.ImportFrom) and not statement.level:
            for alias in statement.names:
                if not bind(alias.asname or alias.name, _ATTACHMENT_IMPORTS.get((statement.module, alias.name))):
                    return False
        elif (isinstance(statement, ast.Assign) and len(statement.targets) == 1
              and isinstance(statement.targets[0], ast.Name)):
            kind = expression(statement.value)
            if kind not in {'value', 'document', 'reader', 'path'} or not bind(statement.targets[0].id, kind):
                return False
        elif isinstance(statement, ast.With):
            for item in statement.items:
                if expression(item.context_expr) != 'reader':
                    return False
                if item.optional_vars is not None and (
                    not isinstance(item.optional_vars, ast.Name) or not bind(item.optional_vars.id, 'reader')
                ):
                    return False
            pending.extend(reversed(statement.body))
        elif isinstance(statement, ast.Expr):
            if not expression(statement.value):
                return False
        else:
            return False
    return True
