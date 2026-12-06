"""Recognize Python string literals in shell payloads that are not file paths.

Two kinds are masked:

* PDF dictionary keys read from pypdf/PyPDF2 reader-derived objects. Real
  path strings, unknown mappings, shell expansions and programs whose bindings
  are ambiguous remain visible to the existing permission checks.
* Literals whose own syntax rules out a filesystem path: XML/HTML markup
  (OOXML ``PartName="/ppt/..."`` attributes), queries passed to
  ``xpath``/``find*``/``select`` and suffixes appended to an environment
  variable or the working directory (``os.environ["X"] + "/out.pdf"``).
  Literals reaching a shell-running call stay visible.

The executed command is never changed; callers receive a same-length view for
path inspection only.
"""
from __future__ import annotations

import ast
import re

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


# Methods whose first argument is a query (XPath, ElementPath, CSS selector),
# never a filesystem path.
_QUERY_METHODS = {"xpath", "find", "findall", "iterfind", "findtext", "select", "select_one"}
# Calls that hand a string to a shell or to a new process.
_SHELL_CALLS = {"system", "popen", "run", "call", "check_call", "check_output", "Popen",
                "getoutput", "getstatusoutput", "spawnl", "spawnlp", "spawnv", "spawnvp",
                "execl", "execlp", "execv", "execvp", "create_subprocess_shell", "create_subprocess_exec"}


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


class _NonPathLiterals(ast.NodeVisitor):
    def __init__(self, os_module):
        self.os_module = os_module
        self.shell_depth = 0
        self.literals = []

    def record(self, node):
        if not self.shell_depth:
            self.literals.append(node)

    def os_attribute(self, node, *names):
        return (self.os_module and isinstance(node, ast.Attribute) and node.attr in names
                and isinstance(node.value, ast.Name) and node.value.id == "os")

    def runtime_root(self, node):
        """Whether *node* evaluates to an environment value or the cwd."""
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            return self.runtime_root(node.left)
        if isinstance(node, ast.Subscript):
            return self.os_attribute(node.value, "environ")
        if isinstance(node, ast.Call):
            f = node.func
            if isinstance(f, ast.Name) and f.id == "str" and len(node.args) == 1:
                return self.runtime_root(node.args[0])
            if isinstance(f, ast.Attribute) and f.attr == "get" and self.os_attribute(f.value, "environ"):
                return True
            return self.os_attribute(f, "getenv", "getcwd")
        return False

    def visit_Call(self, node):
        f = node.func
        name = f.attr if isinstance(f, ast.Attribute) else f.id if isinstance(f, ast.Name) else None
        if name in _QUERY_METHODS and isinstance(f, ast.Attribute) and node.args and _text(node.args[0]):
            self.record(node.args[0])
        shell = name in _SHELL_CALLS
        self.shell_depth += shell
        self.generic_visit(node)
        self.shell_depth -= shell

    def visit_BinOp(self, node):
        if (isinstance(node.op, ast.Add) and _text(node.right) and node.right.value.startswith("/")
                and self.runtime_root(node.left)):
            self.record(node.right)
        self.generic_visit(node)

    def visit_Constant(self, node):
        if _is_markup(node):
            self.record(node)

    def visit_JoinedStr(self, node):
        values = [v.value for v in node.values if isinstance(v, ast.FormattedValue)]
        if _is_markup(node) and all(_simple_expression(v) for v in values):
            self.record(node)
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
    imports_os = rebinds_os = False
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for item in node.names:
                imports_os |= item.name.split(".")[0] == "os" and item.asname is None
                rebinds_os |= item.asname == "os" and item.name != "os"
        elif isinstance(node, ast.ImportFrom):
            rebinds_os |= any((item.asname or item.name) == "os" for item in node.names)
        elif isinstance(node, ast.Name) and node.id == "os" and not isinstance(node.ctx, ast.Load):
            rebinds_os = True
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            arguments = node.args
            rebinds_os |= any(a.arg == "os" for a in [*arguments.posonlyargs, *arguments.args,
                              *arguments.kwonlyargs, arguments.vararg, arguments.kwarg] if a)
    visitor = _NonPathLiterals(imports_os and not rebinds_os)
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
