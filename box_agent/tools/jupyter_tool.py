"""Python code execution sandbox with persistent kernel via Jupyter.

This module provides a sandboxed Python execution environment using a persistent
Jupyter kernel with its own isolated virtual environment. Variables and imports
persist between executions. The sandbox venv is separate from box-agent's own
environment, so user-installed packages don't pollute the tool's dependencies.
"""

import asyncio
import json
import logging
import os
import platform
import re
import signal
import shutil
import subprocess
import sys
import tempfile
import uuid
from functools import partial
from time import monotonic
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any, Mapping, Optional

from ._win_job import assign_pid_to_job
from .base import (
    CancelScope,
    JobAwareTool,
    Tool,
    ToolInvocationContext,
    ToolResult,
    bind_tool_cancellation,
    current_tool_run_control,
)
from .jobs import BackgroundJobRegistry, format_promoted_notice
from .jupyter_output import _png_versions, _strip_plot_data
from .kernel_attachment_guard import (
    ATTACHMENT_UPDATES_MIME, KERNEL_ATTACHMENT_STATE, accept_kernel_versions, kernel_attachment_setup,
)
from .output_capture import CapturedOutput, OutputCapture, bound_output_text
from .permissions import FILESYSTEM_READ, PermissionEngine
from .python_environment import probe_python
from .runtime_environment_tool import PythonRuntimeNotReady
from .process_cleanup import await_cleanup, start_cleanup
from .skill_scratch import (
    SKILL_SCRATCH_ENV,
    SessionSkillScratch,
    SkillScratchUnavailable,
    try_prepare_scratch,
)

from box_agent.user_paths import state_path

# True when running inside a PyInstaller frozen binary
IS_FROZEN = getattr(sys, "frozen", False)

# Error sentinel returned by a kernel session's execute() when the IOPub idle
# message never arrives within the per-call timeout (the kernel is still busy
# running the code). The outer JupyterSandboxTool.execute treats this as a hard
# timeout: it discards the (now busy, un-reusable) session so a fresh kernel is
# built next time, instead of silently returning success with partial/no output.
KERNEL_EXEC_TIMEOUT = "KERNEL_EXEC_TIMEOUT"
_SANDBOX_PREPARE_TIMEOUT_SECONDS = 60.0
_KERNEL_START_TIMEOUT_SECONDS = 60.0
_BACKGROUND_CELL_MAX_TIMEOUT_SECONDS = 600
_KERNEL_STOP_TIMEOUT_SECONDS = 5.0

# Environment bootstrap runs before a tool call can return anything to the
# model or TUI, so every child process needs a hard upper bound. Pip also gets
# short network retries below; this outer timeout covers resolver/build hangs.
_SANDBOX_PROBE_TIMEOUT_SECONDS = 30
_SANDBOX_INSTALL_TIMEOUT_SECONDS = 120
# One process imports every required module. A cold first import (fresh venv,
# .pyc compilation, OS binary scanning) can take far longer than a warm one.
_SANDBOX_IMPORT_PROBE_TIMEOUT_SECONDS = 120

# Runs inside the sandbox interpreter: imports every required module in one
# process (instead of one process per module) and reports the ones that fail.
# A missing module does not stop the others, so one repair pass gets them all.
_SANDBOX_IMPORT_PROBE_SCRIPT = r"""
import importlib, json, sys
missing = []
for name in json.loads(sys.argv[1]):
    try:
        importlib.import_module(name)
    except BaseException:
        missing.append(name)
print(json.dumps({"missing": missing}))
"""

# Default packages installed in the sandbox venv on first startup
SANDBOX_DEFAULT_PACKAGES = [
    "pandas",
    "numpy",
    "matplotlib",
    "seaborn",
    "requests",
    "openpyxl",         # .xlsx support for pandas
    "xlrd",             # .xls support for pandas
    "pyarrow",          # Parquet support for large tabular files
    "scikit-learn",     # ML/data analysis
    "python-docx",      # Word (.docx) read/write
    "pypdf",            # PDF read/merge/split
    "pymupdf>=1.24.3,<2",  # PDF text & rasterization
    "pdfplumber",       # PDF table/text extraction
    "reportlab",        # PDF creation
    "python-pptx",      # PowerPoint (.pptx) read/write
    "beautifulsoup4",   # HTML parsing (scraping, doc cleanup)
    "lxml",             # fast XML/HTML parser, backend for bs4/pandas
    "pillow",           # image I/O (matplotlib, pandas plotting deps)
    "pyyaml",           # YAML config/data parsing
    "python-dateutil",  # robust date parsing
    "chardet",          # encoding detection for text/CSV
]

SANDBOX_BASE_DIR = state_path('sandbox')

# Keep generated tool-call JSON below provider completion caps. Match the file
# chunk size so large static bodies do not migrate into Python string literals.
MAX_EXECUTE_CODE_CHARS = 8_000
MAX_EXECUTE_CODE_CHARS_DISPLAY = f"{MAX_EXECUTE_CODE_CHARS:,}"

# User-level directory for packages installed at runtime in frozen mode.
# Survives across sessions; kept separate from the frozen binary itself.
RUNTIME_PACKAGES_DIR = state_path('runtime-packages')


async def _close_sandbox_process(proc: asyncio.subprocess.Process) -> None:
    if getattr(proc, "_box_agent_sandbox_owned", False):
        from .bash_tool import BashTool

        await BashTool._kill_process_tree(proc)
    else:
        # Compatibility for callers that supplied an existing process handle.
        try:
            proc.kill()
        except ProcessLookupError:
            pass
    await proc.communicate()


async def _create_sandbox_process(*args, **kwargs) -> asyncio.subprocess.Process:
    """Own bootstrap descendants before any package/build code can execute."""
    async def launch():
        if sys.platform == "win32":
            from .bash_windows_job import create_owned_windows_subprocess

            kwargs["creationflags"] = kwargs.get("creationflags", 0) | subprocess.CREATE_NO_WINDOW
            proc = await create_owned_windows_subprocess(*args, **kwargs)
        else:
            proc = await asyncio.create_subprocess_exec(*args, **kwargs, start_new_session=True)
        proc._box_agent_sandbox_owned = True
        return proc

    launching = asyncio.create_task(launch())
    try:
        return await asyncio.shield(launching)
    except asyncio.CancelledError:
        async def close_spawned():
            await _close_sandbox_process(await launching)

        cleanup = start_cleanup(
            close_spawned(), name="sandbox-process-launch-stop", owner=("sandbox-launch", id(launching)),
        )
        try:
            await await_cleanup(cleanup, timeout=_KERNEL_STOP_TIMEOUT_SECONDS)
        except TimeoutError:
            pass
        raise


async def _communicate_sandbox_process(
    proc: asyncio.subprocess.Process,
    *,
    operation: str,
    timeout: float,
) -> tuple[bytes, bytes]:
    """Collect a sandbox bootstrap process without allowing an infinite wait."""
    try:
        output = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except BaseException as exc:
        cleanup = start_cleanup(
            _close_sandbox_process(proc), name="sandbox-process-stop", owner=("sandbox-process", id(proc)),
        )
        try:
            await await_cleanup(cleanup, timeout=_KERNEL_STOP_TIMEOUT_SECONDS)
        except TimeoutError:
            # Cleanup remains owned; report the original operation's timeout.
            pass
        if isinstance(exc, asyncio.TimeoutError):
            raise RuntimeError(
                f"{operation} timed out after {timeout:g} seconds"
            ) from exc
        raise
    # The command has finished. Release its handle without waiting for stop cleanup.
    job = getattr(proc, "_box_agent_windows_job", None)
    if job is not None:
        job.close()
    return output


async def _start_sandbox_kernel(
    kernel_manager: Any,
    *,
    timeout: float = 30,
    env: Mapping[str, str] | None = None,
    creationflags: int = 0,
) -> None:
    """Start a Jupyter kernel without blocking the host event loop forever."""
    async_start = getattr(kernel_manager, "_async_start_kernel", None)
    start_kwargs: dict[str, Any] = {"env": dict(env)} if env is not None else {}
    if sys.platform == "win32":
        # Give the kernel its own hidden console so its console control events
        # never reach ACP. Jupyter interrupts through its own Win32 event.
        start_kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW | creationflags
    try:
        if callable(async_start):
            await asyncio.wait_for(async_start(**start_kwargs), timeout=timeout)
        else:
            await asyncio.wait_for(
                asyncio.to_thread(kernel_manager.start_kernel, **start_kwargs),
                timeout=timeout,
            )
    except asyncio.TimeoutError as exc:
        async_shutdown = getattr(kernel_manager, "_async_shutdown_kernel", None)
        if callable(async_shutdown):
            try:
                await asyncio.wait_for(async_shutdown(now=True), timeout=5)
            except Exception:
                pass
        raise RuntimeError(
            f"Sandbox kernel startup timed out after {timeout:g} seconds"
        ) from exc
    except Exception as exc:
        raise RuntimeError(f"Sandbox kernel startup failed: {exc}") from exc


def _kernel_write_guard_setup_code(
    workspace: Path, *, scratch_dir: str | None = None, attachment_versions=None, reuse_selection=False,
) -> str:
    """Build kernel code that confines user writes to artifact/internal roots."""
    roots = (
        workspace.resolve(),
        Path(tempfile.gettempdir()).resolve(),
        SANDBOX_BASE_DIR.resolve(),
        RUNTIME_PACKAGES_DIR.resolve(),
    )
    if scratch_dir is not None:
        roots += (Path(scratch_dir),)
    encoded_roots = json.dumps([str(root) for root in roots])
    attachment_setup = kernel_attachment_setup(attachment_versions, reuse_selection=reuse_selection)
    return f"""
import os as _box_guard_os
import sys as _box_guard_sys
{attachment_setup}
if not getattr(_box_guard_sys, "_box_agent_write_guard_installed", False):
    def _box_agent_audit_path(path, directory=-1):
        if directory in (-1, None):
            return path
        try:
            raw = _box_guard_os.fsdecode(path)
        except TypeError:
            return path
        if _box_guard_os.path.isabs(raw):
            return raw
        if _box_guard_sys.platform == "darwin":
            import fcntl as _box_guard_fcntl
            base = _box_guard_os.fsdecode(_box_guard_fcntl.fcntl(directory, 50, b"\\0" * 1024).split(b"\\0", 1)[0])
        elif _box_guard_sys.platform.startswith("linux"):
            base = _box_guard_os.readlink("/proc/self/fd/" + str(directory))
        else:
            raise PermissionError("EXECUTE_CODE_WRITE_OUTSIDE_WORKSPACE: cannot resolve dir_fd")
        return _box_guard_os.path.join(base, raw)

    def _box_agent_path_is_writable(path):
        try:
            raw_path = _box_guard_os.fspath(path)
        except TypeError:
            return True
        if isinstance(raw_path, bytes):
            raw_path = _box_guard_os.fsdecode(raw_path)
        if not isinstance(raw_path, str):
            return True
        resolved = _box_guard_os.path.realpath(_box_guard_os.path.abspath(raw_path))
        if resolved in _box_guard_sys._box_attachment_selected:
            return True
        for root in getattr(_box_guard_sys, "_box_agent_write_roots", ()):
            try:
                if _box_guard_os.path.commonpath((resolved, root)) == root:
                    return True
            except ValueError:
                continue
        return False

    def _box_agent_require_writable(path):
        _box_attachment_check_write(path)
        if not _box_agent_path_is_writable(path):
            raise PermissionError(
                "EXECUTE_CODE_WRITE_OUTSIDE_WORKSPACE: writes are limited to "
                f"{{getattr(_box_guard_sys, '_box_agent_write_roots', ())}}; "
                f"rejected {{path!r}}"
            )

    def _box_agent_write_audit(event, args):
        if not getattr(_box_guard_sys, "_box_agent_write_guard_enabled", False):
            return
        if event == "open" and args:
            mode = args[1] if len(args) > 1 else None
            flags = args[2] if len(args) > 2 else 0
            writes = (
                isinstance(mode, str) and any(char in mode for char in "wax+")
            ) or _box_open_flags_write(flags)
            if writes:
                _box_agent_require_writable(args[0])
                _box_attachment_require_tracked_open(args[0])
        elif event == "mmap.__new__" and len(args) >= 3:
            if args[0] in getattr(_box_guard_sys, "_box_attachment_write_fds", {{}}) and args[2] not in (1, 3):
                raise PermissionError("ATTACHMENT_HANDLE_UNTRACKED: Writable mappings of originals can outlive a cell. Use file writes in one execute_code call; read-only or copy-on-write mappings remain available.")
        elif event == "fcntl.fcntl" and len(args) >= 2:
            module = _box_guard_sys.modules.get("fcntl")
            duplicates = (getattr(module, "F_DUPFD", None), getattr(module, "F_DUPFD_CLOEXEC", None))
            if args[0] in getattr(_box_guard_sys, "_box_attachment_write_fds", {{}}) and args[1] in duplicates:
                raise PermissionError("ATTACHMENT_HANDLE_UNTRACKED: Duplicate original file descriptors with os.dup or os.dup2 so they are finalized with this execute_code call.")
        elif event == "os.mkdir" and args:
            path = _box_agent_audit_path(args[0], args[2] if len(args) > 2 else -1)
            if not _box_agent_path_is_writable(path):
                _box_agent_require_writable(path)
        elif event in {{"os.remove", "os.rmdir", "os.unlink", "os.truncate"}} and args:
            if event == "os.truncate":
                _box_agent_require_writable(args[0])
            else:
                path = _box_agent_audit_path(args[0], args[1] if len(args) > 1 else -1)
                _box_agent_require_writable(path)
        elif event in {{"os.rename", "os.replace"}} and len(args) >= 2:
            _box_agent_require_writable(_box_agent_audit_path(args[0], args[2] if len(args) > 2 else -1))
            _box_agent_require_writable(_box_agent_audit_path(args[1], args[3] if len(args) > 3 else -1))
        elif event in {{"shutil.copyfile", "shutil.copymode", "shutil.copystat"}} and len(args) >= 2:
            _box_agent_require_writable(args[1])
        elif event == "shutil.rmtree" and args:
            _box_agent_require_writable(args[0])

    _box_guard_sys.addaudithook(_box_agent_write_audit)
    _box_guard_sys._box_agent_write_guard_installed = True

_box_guard_sys._box_agent_write_roots = tuple(
    _box_guard_os.path.realpath(root) for root in {encoded_roots}
)
_box_guard_sys._box_agent_write_guard_enabled = True
"""


_KERNEL_WRITE_GUARD_DISABLE_CODE = """
import sys as _box_guard_sys
try:
    if '_box_attachment_finalize_writers' in globals():
        _box_attachment_finalize_writers()
finally:
    _box_guard_sys._box_agent_write_guard_enabled = False
    if '_box_attachment_restore_openers' in globals():
        _box_attachment_restore_openers()
"""


class _MissingModuleError(str):
    """Carry the missing import separately from model-facing diagnostics."""

    module: str

    def __new__(cls, text: str, module: str):
        error = super().__new__(cls, text)
        error.module = module
        return error


def _missing_module(content: Mapping[str, Any]) -> str | None:
    message = content.get("evalue")
    if content.get("ename") != "ModuleNotFoundError" or not isinstance(message, str):
        return None
    match = re.match(r"""No module named (['"])([^'"\r\n]+)\1""", message)
    return match[2].split(".")[0] if match else None


def _error_location(content: Mapping[str, Any], code: str) -> str:
    """Show only the innermost failing line traceable to the submitted cell."""
    frames = content.get("traceback")
    if not isinstance(frames, list):
        return ""

    lines = code.split("\n")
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
    content: Mapping[str, Any], workspace: Path, scratch: str | None = None,
) -> str:
    """Keep the last two user script frames supplied by IPython, without file reads."""
    frames = content.get("traceback")
    if not isinstance(frames, list):
        return ""
    roots = [workspace]
    if scratch:
        roots.append(Path(scratch))
    rows = []
    for frame in reversed(frames):
        if not isinstance(frame, str):
            continue
        text = re.sub(r"\x1b\[[0-9;]*m", "", frame)
        match = re.match(r'\s*File (.+?\.py):(\d{1,9})\b', text)
        if not match:
            continue
        path = Path(match[1])
        if path.parts[:1] == ("~",):
            path = Path.home().joinpath(*path.parts[1:])
        if ".." in path.parts or "site-packages" in path.parts:
            continue
        if path.is_absolute() and not any(path.is_relative_to(root) for root in roots):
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
            rows.append(f"{path.name[:96]}:{number}: {line[:220]}\n")
            if len(rows) == 2:
                break
    return "".join(reversed(rows))


def _execute_with_kernel_write_guard(
    session: "JupyterKernelSession",
    code: str,
    timeout: int,
    scratch_dir: str | None = None,
    attachment_versions=None,
) -> tuple[str, list[str], Optional[str]]:
    guard_disabled = False
    try:
        snapshot = attachment_versions.snapshot() if attachment_versions else None
        selected = snapshot.selected if snapshot else None
        # Grant replacement publishes a new set. Reuse the index in this
        # kernel only after a successful setup with the very same selection.
        reuse = bool(selected) and getattr(session, "_attachment_selection", None) is selected
        session._attachment_selection = None
        setup = _kernel_write_guard_setup_code(
            session.workspace, scratch_dir=scratch_dir, attachment_versions=snapshot, reuse_selection=reuse,
        )
        if scratch_dir is None:
            setup += f"\n_box_guard_os.environ.pop({SKILL_SCRATCH_ENV!r}, None)\n"
        elif scratch_dir != session.sandbox_env.runtime_env.get(SKILL_SCRATCH_ENV):
            # A cleanup handoff can retire the directory inherited at kernel startup.
            setup += f"\n_box_guard_os.environ[{SKILL_SCRATCH_ENV!r}] = {scratch_dir!r}\n"
        setup_result = session.execute(setup, timeout=min(timeout, 10))
        if setup_result[2] is not None:
            return setup_result
        session._attachment_selection = selected
        result = session.execute(code, timeout)
        if selected:
            updates = {}
            if result[2] == KERNEL_EXEC_TIMEOUT:
                state = ("", [], result[2])
            else:
                state = session.execute(
                    _KERNEL_WRITE_GUARD_DISABLE_CODE + KERNEL_ATTACHMENT_STATE,
                    timeout=5, attachment_updates=updates,
                )
                guard_disabled = True
            if state[2]:
                # A busy or failed kernel cannot confirm which writers closed.
                updates = dict.fromkeys(snapshot.observed)
            accept_kernel_versions(attachment_versions, snapshot, updates)
            if state[2] and result[2] != KERNEL_EXEC_TIMEOUT:
                result = (result[0], result[1], '\n'.join(filter(None, (result[2], state[2]))))
        return result
    finally:
        if not guard_disabled:
            session.execute(_KERNEL_WRITE_GUARD_DISABLE_CODE, timeout=5)

# Whitelist of pip package names allowed for on-demand installation in
# frozen/runtime mode.  Packages NOT in this set are rejected with a clear
# error.  The set uses **lowercased** names for case-insensitive matching.
ALLOWED_RUNTIME_PACKAGES: set[str] = {
    # Core data science
    "pandas", "numpy", "scipy", "statsmodels",
    # Visualization
    "matplotlib", "seaborn", "plotly", "bokeh", "altair",
    # ML
    "scikit-learn", "scikit-image", "joblib",
    # Excel / tabular I/O
    "openpyxl", "xlrd", "xlsxwriter", "pyarrow", "fastparquet", "tabulate",
    # Document processing
    "python-docx", "pypdf", "pymupdf", "pdfplumber", "reportlab", "python-pptx",
    # Web / scraping
    "requests", "beautifulsoup4", "lxml",
    # Images
    "pillow", "opencv-python",
    # Utilities
    "python-dateutil", "python-dotenv", "pyyaml", "chardet", "tqdm", "rich",
    # Database
    "sqlalchemy",
    # Network / graph
    "networkx", "sympy",
}


class SandboxEnvironment:
    """Manages an isolated Python virtual environment for the sandbox.

    Creates a venv at ~/.box-agent/sandbox/venv/ with pip and default
    data-science packages. The kernel runs inside this venv so user
    packages are isolated from box-agent itself.
    """

    def __init__(
        self,
        base_dir: Path | None = None,
        runtime_env: Mapping[str, str] | None = None,
        python_path: Path | None = None,
    ):
        self.base_dir = base_dir or SANDBOX_BASE_DIR
        self.runtime_env = dict(runtime_env or {})
        self.runtime_env.pop("BOX_AGENT_OUTPUT_DIR", None)
        self.venv_dir = self.base_dir / "venv"
        # Windows venv lays out python under Scripts/, Unix under bin/.
        if sys.platform == "win32":
            self.python_path = self.venv_dir / "Scripts" / "python.exe"
        else:
            self.python_path = self.venv_dir / "bin" / "python"
        self._ready = False
        self._ready_lock = asyncio.Lock()
        self._bundled_override = False
        self._explicit_python = python_path is not None
        self.python_override_path: Path | None = None

        # Host/runtime override: point at an already-prepared interpreter
        # supplied by the embedding app.  BOX_AGENT_SANDBOX_PYTHON is the
        # cross-platform sandbox contract; BOX_AGENT_BUNDLED_PYTHON is retained
        # for older Windows officev3 builds.  Do NOT use BOX_AGENT_PYTHON here:
        # existing hosts may set it to a system Python for shell skills, and
        # that must not silently replace the isolated execute_code runtime.
        # Do NOT set _ready=True here — let ensure_ready() run _verify_packages
        # so we can fall back to RUNTIME_PACKAGES_DIR when the external
        # interpreter is missing one of our defaults.
        override_path = python_path if python_path is not None else self._resolve_python_override(self.runtime_env)
        if override_path is not None:
            self.python_path = override_path
            self.python_override_path = override_path
            self._bundled_override = True

    @property
    def is_created(self) -> bool:
        """Check if the venv already exists."""
        return self.python_path.exists()

    async def ensure_ready(self, on_progress: Any = None) -> None:
        """Ensure the sandbox venv is created and has default packages.

        Frozen (PyInstaller) execution requires a standalone managed Python;
        kernel creation reports a missing runtime instead of running in-process.

        Args:
            on_progress: Optional callback(message: str) for progress updates.
        """
        async with self._ready_lock:
            await self._ensure_ready(on_progress)

    async def _ensure_ready(self, on_progress: Any = None) -> None:
        if self._explicit_python and not self.python_path.is_file():
            raise RuntimeError(f"PYTHON_NOT_FOUND: {self.python_path}")
        if self._ready:
            return

        if self._explicit_python:
            result = await probe_python(str(self.python_path))
            if result.get("status") != "ready":
                raise RuntimeError(json.dumps(result, ensure_ascii=False))
            self._ready = True
            return

        if self._bundled_override:
            # win32: skip the per-package import probes entirely. Spawning many
            # short-lived "python.exe -c import X" processes deadlocks on
            # Windows under injected security DLLs (e.g. flhhlp.dll) — a single
            # hung probe blocks ensure_ready forever and execute_code never
            # returns. The host runtime (provisioned/bundled) already carries
            # the required packages, and the kernel itself is one long-lived
            # subprocess that starts fine. macOS keeps the full verify path.
            if sys.platform == "win32":
                self._ready = True
                return
            # Host python already exists — skip venv/_install_defaults, but
            # verify required packages and fall back to RUNTIME_PACKAGES_DIR for
            # any that the interpreter is missing.
            if on_progress:
                on_progress("Host python: verifying required packages...")
            await self._verify_packages(on_progress)
            self._ready = True
            return

        if IS_FROZEN:
            if on_progress:
                on_progress("Runtime mode: using bundled packages (no venv).")
            self._ready = True
            return

        if not self.is_created:
            await self._create_venv(on_progress)
            await self._install_defaults(on_progress)
        else:
            # Venv exists, just verify it works
            if on_progress:
                on_progress("Verifying sandbox environment...")

        # Install ipykernel in sandbox venv (needed for kernel)
        await self._ensure_ipykernel(on_progress)

        # Verify all required packages are importable
        await self._verify_packages(on_progress)

        self._ready = True

    async def _create_venv(self, on_progress: Any = None) -> None:
        """Create the sandbox virtual environment."""
        if on_progress:
            on_progress(f"Creating sandbox environment at {self.venv_dir}...")

        self.venv_dir.parent.mkdir(parents=True, exist_ok=True)

        proc = await _create_sandbox_process(
            sys.executable,
            "-m",
            "venv",
            "--without-pip",
            str(self.venv_dir),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await _communicate_sandbox_process(
            proc,
            operation="Sandbox venv creation",
            timeout=_SANDBOX_INSTALL_TIMEOUT_SECONDS,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"Failed to create sandbox venv: {stderr.decode()}")

        # ``uv`` project interpreters may not ship ensurepip. Create the venv
        # independently, then bootstrap pip through ensurepip or uv.
        await self._ensure_pip_available(on_progress, None)

        if on_progress:
            on_progress("Sandbox environment created.")

    async def _install_defaults(self, on_progress: Any = None) -> None:
        """Install default packages into the sandbox venv."""
        await self._ensure_pip_available(on_progress, None)
        if on_progress:
            on_progress(f"Installing default packages: {', '.join(SANDBOX_DEFAULT_PACKAGES)}...")

        proc = await _create_sandbox_process(
            *self._venv_install_command(SANDBOX_DEFAULT_PACKAGES),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, stderr = await _communicate_sandbox_process(
                proc,
                operation="Sandbox default package installation",
                timeout=_SANDBOX_INSTALL_TIMEOUT_SECONDS,
            )
        except RuntimeError as exc:
            if on_progress:
                on_progress(f"Warning: {exc}")
            return
        if proc.returncode != 0:
            # Non-fatal: some packages may fail on some platforms
            if on_progress:
                on_progress(f"Warning: some packages failed to install: {stderr.decode()[:200]}")
        else:
            if on_progress:
                on_progress("Default packages installed.")

    async def _ensure_ipykernel(self, on_progress: Any = None) -> None:
        """Ensure ipykernel is installed in the sandbox venv."""
        # Check if already installed
        proc = await _create_sandbox_process(
            str(self.python_path), "-c", "import ipykernel",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        await _communicate_sandbox_process(
            proc,
            operation="Sandbox ipykernel probe",
            timeout=_SANDBOX_PROBE_TIMEOUT_SECONDS,
        )
        if proc.returncode == 0:
            return

        if on_progress:
            on_progress("Installing ipykernel in sandbox...")

        await self._ensure_pip_available(on_progress, None)

        proc = await _create_sandbox_process(
            *self._venv_install_command(["ipykernel"]),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await _communicate_sandbox_process(
            proc,
            operation="Sandbox ipykernel installation",
            timeout=_SANDBOX_INSTALL_TIMEOUT_SECONDS,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"Failed to install ipykernel in sandbox: {stderr.decode()}")

    # import-name -> pip-name for every package we expect in the sandbox.
    # Keys are what `python -c "import X"` would use.
    _REQUIRED_MODULES = {
        "ipykernel": "ipykernel",
        "pandas": "pandas",
        "numpy": "numpy",
        "matplotlib": "matplotlib",
        "seaborn": "seaborn",
        "requests": "requests",
        "openpyxl": "openpyxl",
        "xlrd": "xlrd",
        "sklearn": "scikit-learn",
        "docx": "python-docx",
        "pypdf": "pypdf",
        "pymupdf": "pymupdf>=1.24.3,<2",
        "pdfplumber": "pdfplumber",
        "reportlab": "reportlab",
        "pptx": "python-pptx",
        "bs4": "beautifulsoup4",
        "lxml": "lxml",
        "PIL": "pillow",
        "yaml": "pyyaml",
        "dateutil": "python-dateutil",
        "chardet": "chardet",
        "pip": "pip",
    }

    def _subprocess_env(self, *, for_kernel: bool = False) -> dict[str, str] | None:
        """Build env for subprocess pip/import checks.

        When a host python override is in use we prepend RUNTIME_PACKAGES_DIR
        to PYTHONPATH so fallback-installed packages are importable.
        Kernel launches reuse runtime values while leaving fallback packages
        to the kernel spec.
        """
        if not self._bundled_override and not for_kernel:
            return None
        env = os.environ.copy()
        env.pop("BOX_AGENT_OUTPUT_DIR", None)
        env.update({key: value for key, value in self.runtime_env.items() if isinstance(value, str)})
        if self._explicit_python:
            env.pop("PYTHONPATH", None)
            env.pop("PYTHONHOME", None)
            return env
        if not for_kernel:
            extra = str(RUNTIME_PACKAGES_DIR)
            existing = env.get("PYTHONPATH", "")
            env["PYTHONPATH"] = extra + (os.pathsep + existing if existing else "")
        return env

    async def _verify_packages(self, on_progress: Any = None) -> None:
        """Verify required packages are importable and auto-install missing ones."""
        env = self._subprocess_env()
        missing = await self._missing_required_packages(env)
        if "pip" in missing:
            await self._ensure_pip_available(on_progress, env)
            missing = [pkg for pkg in missing if pkg != "pip"]

        if not missing:
            return

        if on_progress:
            on_progress(f"Re-installing missing packages: {', '.join(missing)}...")

        # In bundled-override mode the bundled python may live in a read-only
        # location, so install to RUNTIME_PACKAGES_DIR via --target instead.
        if self._bundled_override:
            install_command = [
                str(self.python_path),
                "-m",
                "pip",
                "install",
                "--quiet",
                "--disable-pip-version-check",
                "--timeout",
                "15",
                "--retries",
                "1",
            ]
            RUNTIME_PACKAGES_DIR.mkdir(parents=True, exist_ok=True)
            install_command += [
                "--target",
                str(RUNTIME_PACKAGES_DIR),
                "--no-warn-script-location",
                *missing,
            ]
        else:
            install_command = self._venv_install_command(missing)

        proc = await _create_sandbox_process(
            *install_command,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
        )
        try:
            stdout, stderr = await _communicate_sandbox_process(
                proc,
                operation="Sandbox missing package installation",
                timeout=_SANDBOX_INSTALL_TIMEOUT_SECONDS,
            )
        except RuntimeError:
            if self._bundled_override:
                raise
            if on_progress:
                on_progress(
                    "Warning: sandbox missing package installation timed out"
                )
            return
        if proc.returncode != 0:
            if self._bundled_override:
                raise RuntimeError(
                    "Failed to install missing host python sandbox packages "
                    f"({', '.join(missing)}): {stderr.decode(errors='replace')[:500]}"
                )
            if on_progress:
                on_progress(f"Warning: failed to install some packages: {', '.join(missing)}")
            return

        if self._bundled_override:
            still_missing = await self._missing_required_packages(env)
            if still_missing:
                raise RuntimeError(
                    "Host python sandbox packages are still missing after install: "
                    f"{', '.join(still_missing)}"
                )
        if on_progress:
            on_progress(f"Re-installed: {', '.join(missing)}")

    def _venv_install_command(self, packages: list[str]) -> list[str]:
        """Prefer uv for fast local-venv installs, with pip as a fallback."""
        uv_path = shutil.which("uv")
        if uv_path is not None:
            return [
                uv_path,
                "pip",
                "install",
                "--python",
                str(self.python_path),
                "--quiet",
                *packages,
            ]
        return [
            str(self.python_path),
            "-m",
            "pip",
            "install",
            "--quiet",
            "--disable-pip-version-check",
            "--timeout",
            "15",
            "--retries",
            "1",
            *packages,
        ]

    def _runtime_packages_setup(self) -> str:
        if not self._bundled_override or self._explicit_python:
            return ""
        # Shared fallback packages can belong to a different Python version.
        # Keep the host's working packages ahead of that optional cache.
        extra = repr(str(RUNTIME_PACKAGES_DIR))
        return (
            f"import sys; sys.path[:] = [p for p in sys.path if p != {extra}]; "
            f"sys.path.append({extra}); "
        )

    async def _missing_required_packages_one_by_one(self, env: dict[str, str] | None) -> list[str]:
        missing = []
        for module_name, pip_name in self._REQUIRED_MODULES.items():
            proc = await _create_sandbox_process(
                str(self.python_path), "-c", f"{self._runtime_packages_setup()}import {module_name}",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
            )
            await _communicate_sandbox_process(
                proc,
                operation=f"Sandbox import probe for {module_name}",
                timeout=_SANDBOX_PROBE_TIMEOUT_SECONDS,
            )
            if proc.returncode != 0:
                missing.append(pip_name)
        return missing

    async def _missing_required_packages(self, env: dict[str, str] | None) -> list[str]:
        """Return pip names of required modules the sandbox interpreter cannot import.

        Every startup does a real import of every required module, all in one
        process. Nothing is cached across processes: no fingerprint can prove that
        dependency resolution (path order, transitive files) is unchanged.
        """
        modules = list(self._REQUIRED_MODULES)
        proc = await _create_sandbox_process(
            str(self.python_path), "-c", self._runtime_packages_setup() + _SANDBOX_IMPORT_PROBE_SCRIPT,
            json.dumps(modules),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
        )
        stdout, _ = await _communicate_sandbox_process(
            proc, operation="Sandbox import probe", timeout=_SANDBOX_IMPORT_PROBE_TIMEOUT_SECONDS,
        )
        try:
            missing = json.loads(stdout.decode(errors="replace").strip().splitlines()[-1])["missing"]
        except (IndexError, KeyError, TypeError, ValueError):
            # The probe could not report (an interpreter that cannot run the script,
            # or a native crash in one module): isolate each import in its own process.
            return await self._missing_required_packages_one_by_one(env)
        return [self._REQUIRED_MODULES.get(str(name), str(name)) for name in missing]

    async def _ensure_pip_available(
        self,
        on_progress: Any,
        env: dict[str, str] | None,
    ) -> None:
        proc = await _create_sandbox_process(
            str(self.python_path),
            "-c",
            "import pip",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
        )
        await _communicate_sandbox_process(
            proc,
            operation="Sandbox pip probe",
            timeout=_SANDBOX_PROBE_TIMEOUT_SECONDS,
        )
        if proc.returncode == 0:
            return

        if on_progress:
            on_progress("Sandbox Python: bootstrapping pip...")
        proc = await _create_sandbox_process(
            str(self.python_path), "-m", "ensurepip", "--upgrade",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
        )
        stdout, stderr = await _communicate_sandbox_process(
            proc,
            operation="Sandbox ensurepip bootstrap",
            timeout=_SANDBOX_INSTALL_TIMEOUT_SECONDS,
        )
        ensurepip_error = stderr.decode(errors="replace")[:500]

        if proc.returncode != 0:
            uv_path = shutil.which("uv", path=(env or os.environ).get("PATH"))
            if uv_path is None:
                raise RuntimeError(
                    "Failed to bootstrap pip for sandbox Python with ensurepip, "
                    "and uv is unavailable: "
                    f"{ensurepip_error}"
                )
            proc = await _create_sandbox_process(
                uv_path,
                "pip",
                "install",
                "--python",
                str(self.python_path),
                "pip",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
            )
            _, uv_stderr = await _communicate_sandbox_process(
                proc,
                operation="Sandbox uv pip bootstrap",
                timeout=_SANDBOX_INSTALL_TIMEOUT_SECONDS,
            )
            if proc.returncode != 0:
                raise RuntimeError(
                    "Failed to bootstrap pip for sandbox Python with ensurepip "
                    "or uv: "
                    f"ensurepip={ensurepip_error}; "
                    f"uv={uv_stderr.decode(errors='replace')[:500]}"
                )

        proc = await _create_sandbox_process(
            str(self.python_path), "-c", "import pip",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
        )
        stdout, stderr = await _communicate_sandbox_process(
            proc,
            operation="Sandbox pip verification",
            timeout=_SANDBOX_PROBE_TIMEOUT_SECONDS,
        )
        if proc.returncode != 0:
            raise RuntimeError(
                "pip is still unavailable after bootstrap: "
                f"{stderr.decode(errors='replace')[:500]}"
            )

    def get_kernel_spec(self) -> dict:
        """Get kernel spec that uses the sandbox venv Python."""
        spec: dict = {
            "argv": [
                str(self.python_path),
                *(["-E"] if self._explicit_python else []),
                "-B",  # Kernel imports must not write into shared Skill packages.
                "-m", "ipykernel_launcher",
                "-f", "{connection_file}",
            ],
            "display_name": "Box-Agent Sandbox",
            "language": "python",
        }
        # Add the shared cache after the host's site-packages, matching the
        # import probes instead of masking healthy host packages via PYTHONPATH.
        if self._bundled_override and not self._explicit_python and RUNTIME_PACKAGES_DIR.exists():
            spec["argv"] = [
                str(self.python_path), "-c",
                self._runtime_packages_setup()
                + "import runpy; runpy.run_module('ipykernel_launcher', run_name='__main__', alter_sys=True)",
                "-f", "{connection_file}",
            ]
        return spec

    async def install_packages(self, packages: list[str]) -> tuple[bool, str]:
        """Install additional packages into the sandbox environment.

        In frozen mode a standalone host Python is required, so installs can
        be stopped without terminating the shared Agent. Installs through
        that interpreter expose the target via
        PYTHONPATH.  Frozen-mode installs are whitelisted; others are rejected
        with PACKAGE_NOT_ALLOWED.

        In normal mode, installs into the sandbox venv via subprocess pip.

        Args:
            packages: List of pip package names to install.

        Returns:
            (success, message) tuple.
        """
        if self._bundled_override and not self._explicit_python:
            return await self._runtime_python_install(packages, enforce_allowlist=IS_FROZEN)

        if IS_FROZEN and not self._explicit_python:
            return await self._frozen_install(packages)

        proc = await _create_sandbox_process(
            str(self.python_path), *(["-E"] if self._explicit_python else []), "-m", "pip", "install",
            *packages,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, stderr = await _communicate_sandbox_process(proc, operation="pip install", timeout=120)
        except RuntimeError as exc:
            if not isinstance(exc.__cause__, asyncio.TimeoutError):
                raise
            return False, f"pip install timed out (120s) for: {', '.join(packages)}"
        output = stdout.decode() + stderr.decode()
        if proc.returncode == 0:
            return True, output
        return False, output

    async def _runtime_python_install(
        self,
        packages: list[str],
        *,
        enforce_allowlist: bool,
    ) -> tuple[bool, str]:
        """Install packages through the configured host Python runtime."""
        if enforce_allowlist:
            blocked = self._blocked_runtime_packages(packages)
            if blocked:
                return False, self._package_not_allowed_message(blocked)

        RUNTIME_PACKAGES_DIR.mkdir(parents=True, exist_ok=True)
        proc = await _create_sandbox_process(
            str(self.python_path),
            "-m",
            "pip",
            "install",
            "--target",
            str(RUNTIME_PACKAGES_DIR),
            "--quiet",
            "--disable-pip-version-check",
            "--no-warn-script-location",
            *packages,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=self._subprocess_env(),
        )
        try:
            stdout, stderr = await _communicate_sandbox_process(proc, operation="pip install", timeout=120)
        except RuntimeError as exc:
            if not isinstance(exc.__cause__, asyncio.TimeoutError):
                raise
            return False, f"pip install timed out (120s) for: {', '.join(packages)}"
        output = stdout.decode() + stderr.decode()
        if proc.returncode == 0:
            return True, output or f"Installed {', '.join(packages)} to {RUNTIME_PACKAGES_DIR}"
        return False, output

    async def _frozen_install(self, packages: list[str]) -> tuple[bool, str]:
        """Never run an uninterruptible pip worker inside the shared Agent."""
        blocked = self._blocked_runtime_packages(packages)
        if blocked:
            return False, self._package_not_allowed_message(blocked)

        return False, (
            "ISOLATED_KERNEL_UNAVAILABLE: package installation requires a standalone "
            "runtime Python (BOX_AGENT_SANDBOX_PYTHON). Prepare the managed Python "
            "runtime, then retry the installation."
        )

    @staticmethod
    def _frozen_pip_install_sync(packages: list[str]) -> tuple[bool, str]:
        """Synchronous pip install to RUNTIME_PACKAGES_DIR.

        Uses pip as a library so we don't need a subprocess Python.
        The target directory is added to sys.path so the in-process kernel
        can import newly installed packages immediately.
        """
        target = RUNTIME_PACKAGES_DIR
        target.mkdir(parents=True, exist_ok=True)

        # Ensure the directory is on sys.path for immediate importability
        target_str = str(target)
        if target_str not in sys.path:
            sys.path.insert(0, target_str)

        try:
            from pip._internal.cli.main import main as pip_main
        except ImportError:
            return False, (
                "PACKAGE_NOT_AVAILABLE: pip is not bundled in this runtime. "
                f"Cannot install: {', '.join(packages)}"
            )

        args = [
            "install",
            "--target", target_str,
            "--quiet",
            "--disable-pip-version-check",
            "--no-warn-script-location",
            *packages,
        ]

        try:
            exit_code = pip_main(args)
        except SystemExit as e:
            exit_code = e.code if isinstance(e.code, int) else 1
        except Exception as e:
            return False, f"pip install error: {e}"

        if exit_code == 0:
            return True, f"Installed {', '.join(packages)} to {target}"
        return False, f"pip install failed (exit code {exit_code}) for: {', '.join(packages)}"

    @staticmethod
    def _blocked_runtime_packages(packages: list[str]) -> list[str]:
        allowed_lower = {p.lower() for p in ALLOWED_RUNTIME_PACKAGES}
        return [p for p in packages if p.lower() not in allowed_lower]

    @staticmethod
    def _package_not_allowed_message(blocked: list[str]) -> str:
        return (
            f"PACKAGE_NOT_ALLOWED: {', '.join(blocked)} not in allowed list. "
            f"Allowed packages: {', '.join(sorted(ALLOWED_RUNTIME_PACKAGES))}"
        )

    @staticmethod
    def _resolve_python_override(runtime_env: Mapping[str, str] | None = None) -> Path | None:
        sources: list[Mapping[str, str]] = []
        if runtime_env:
            sources.append(runtime_env)
        sources.append(os.environ)
        for source in sources:
            for env_name in ("BOX_AGENT_SANDBOX_PYTHON", "BOX_AGENT_BUNDLED_PYTHON"):
                override = source.get(env_name)
                if not override:
                    continue
                override_path = Path(override)
                if override_path.is_file():
                    return override_path
        return None


async def _run_kernel_worker(operation: Callable[[], Any], timeout: float) -> Any:
    # Logical cancellation cannot stop a thread talking to a kernel. Preserve
    # its physical lifetime independently of the kernel shutdown operation.
    worker = asyncio.create_task(asyncio.to_thread(operation))
    try:
        return await asyncio.wait_for(asyncio.shield(worker), timeout=timeout)
    finally:
        if not worker.done():
            async def settle():
                while not worker.done():
                    try:
                        await asyncio.shield(worker)
                    except asyncio.CancelledError:
                        continue
                    except Exception:
                        break
                if worker.cancelled():
                    # An unexpectedly cancelled asyncio wrapper proves nothing
                    # about its underlying thread. Do not confirm cleanup.
                    raise asyncio.CancelledError
                # A completed business error has still released its thread.
                worker.exception()

            start_cleanup(settle(), name="jupyter-worker-settle", owner=("jupyter-worker", id(worker)))
        elif not worker.cancelled():
            worker.exception()


async def _wait_for_kernel_stop(session: Any, stop: Callable[[], Awaitable[None]]) -> None:
    task = session._stop_task
    if task is None:
        task = session._stop_task = asyncio.create_task(stop(), name="jupyter-kernel-stop")

        def report_failure(done: asyncio.Task[None]) -> None:
            if not done.cancelled() and (error := done.exception()) is not None:
                logging.getLogger(__name__).warning("Kernel shutdown failed: %s", type(error).__name__)

        task.add_done_callback(report_failure)
    try:
        # A timeout cannot stop a synchronous shutdown worker. Retain the task
        # so a retry joins that same operation rather than starting a second one.
        await asyncio.wait_for(asyncio.shield(task), timeout=_KERNEL_STOP_TIMEOUT_SECONDS)
    finally:
        if task.done() and session._stop_task is task:
            session._stop_task = None


def _poll_kernel_leader(process: Any) -> int | None:
    """Read a child exit status without releasing its PID/process-group identity."""
    if process.returncode is not None:
        return process.returncode
    waitid = getattr(os, "waitid", None)
    options = os.WEXITED | os.WNOHANG | os.WNOWAIT
    if callable(waitid):
        status = waitid(os.P_PID, process.pid, options)
    elif sys.platform == "darwin":
        # CPython exposes WNOWAIT on macOS but not os.waitid. Use Darwin's
        # siginfo_t layout from sys/signal.h; both supported macOS ABIs are 64-bit.
        import ctypes

        class SigInfo(ctypes.Structure):
            _fields_ = [
                ("si_signo", ctypes.c_int), ("si_errno", ctypes.c_int),
                ("si_code", ctypes.c_int), ("si_pid", ctypes.c_int),
                ("si_uid", ctypes.c_uint), ("si_status", ctypes.c_int),
                ("si_addr", ctypes.c_void_p), ("si_value", ctypes.c_void_p),
                ("si_band", ctypes.c_long), ("padding", ctypes.c_ulong * 7),
            ]

        status = SigInfo()
        native = ctypes.CDLL(None, use_errno=True).waitid
        native.argtypes = [ctypes.c_int, ctypes.c_uint, ctypes.POINTER(SigInfo), ctypes.c_int]
        native.restype = ctypes.c_int
        if native(os.P_PID, process.pid, ctypes.byref(status), options) != 0:
            error = ctypes.get_errno()
            raise OSError(error, os.strerror(error))
    else:
        raise RuntimeError("Non-reaping kernel liveness probe is unavailable")
    if status is None or status.si_pid == 0:
        return None
    return status.si_status if status.si_code == os.CLD_EXITED else -status.si_status


class JupyterKernelSession:
    """A persistent Jupyter kernel session with full state persistence.

    Uses jupyter_client to manage a kernel that runs inside the sandbox
    venv, so all packages are isolated from box-agent.
    """

    def __init__(self, session_id: str, workspace: Path, sandbox_env: SandboxEnvironment):
        self.session_id = session_id
        self.workspace = workspace
        self.workspace.mkdir(parents=True, exist_ok=True)
        self.sandbox_env = sandbox_env
        self._context = None  # run_kernel context
        self._kc = None
        self._stop_task: asyncio.Task[None] | None = None
        self._km = None
        self._windows_job = None
        self._process_group_id: int | None = None
        self._process_group_signals_finished = False
        self._cleanup_control = None

    async def start(self):
        """Start kernel using the sandbox venv's Python."""
        import jupyter_client
        from jupyter_client.kernelspec import KernelSpec

        # Concurrent sessions can share a sandbox directory but select different
        # interpreters. A shared kernel.json can be truncated or replaced mid-start.
        kernel_spec = KernelSpec(**self.sandbox_env.get_kernel_spec())

        # Patch provisioner factory BEFORE start_kernel().
        # In PyInstaller packaged runtime, entry-point metadata is missing or
        # broken: the entry point for 'local-provisioner' either doesn't exist
        # or .load() returns the *module* instead of the *class*, causing
        # "local-provisioner is not found" or "TypeError: 'module' object is
        # not callable".  We monkey-patch the factory to bypass entry points.
        self._patch_provisioner_factory()

        # Create KernelManager with our custom spec
        km = jupyter_client.KernelManager()
        km._kernel_spec = kernel_spec  # Override the kernel spec
        self._km = km
        creationflags = 0
        if sys.platform == "win32":
            from .bash_windows_job import WindowsCommandJob
            self._windows_job = WindowsCommandJob()
            # Assign ownership before kernel startup scripts can spawn children.
            creationflags = 0x00000004  # CREATE_SUSPENDED
        await _start_sandbox_kernel(
            km, env=self.sandbox_env._subprocess_env(for_kernel=True), creationflags=creationflags,
        )
        # Register the kernel subprocess PID with the Windows kill-on-close Job
        # Object (no-op off-Windows). jupyter_client 8.x exposes the PID via
        # km.provisioner.pid (populated after start_kernel); older releases used
        # km.kernel_pid. Try both so the orphan-cleanup guard actually receives a
        # real PID instead of silently registering 0.
        _kernel_pid = 0
        _provisioner = getattr(km, "provisioner", None)
        if _provisioner is not None:
            _kernel_pid = getattr(_provisioner, "pid", 0) or 0
        if not _kernel_pid:
            _kernel_pid = getattr(km, "kernel_pid", 0) or 0
        if self._windows_job is not None:
            if not _kernel_pid:
                raise RuntimeError("Sandbox kernel did not expose a process ID")
            self._windows_job.assign(_kernel_pid)
        elif _kernel_pid and hasattr(os, "getpgid"):
            # jupyter_client starts a new POSIX session. Verify that ownership
            # before retaining the group independently of the leader's life.
            pgid = os.getpgid(_kernel_pid)
            if pgid != _kernel_pid or pgid == os.getpgrp():
                raise RuntimeError("Sandbox kernel did not create an isolated process group")
            self._process_group_id = pgid
            self._process_group_signals_finished = False
            process = getattr(_provisioner, "process", None)
            if process is not None:
                original_poll = process.poll

                def poll_owned_leader():
                    if self._process_group_signals_finished:
                        return original_poll()
                    return _poll_kernel_leader(process)

                # KernelClient/KernelManager liveness calls also use this
                # provisioner process. They must not reap ahead of group stop.
                process.poll = poll_owned_leader
        assign_pid_to_job(_kernel_pid)
        if self._windows_job is not None:
            self._windows_job.resume(_kernel_pid)
        self._kc = km.client()
        self._kc.start_channels()
        await _run_kernel_worker(partial(self._kc.wait_for_ready, timeout=30), timeout=45)

        # Run setup code in the kernel
        setup_code = f"""
import os
os.chdir(r'{self.workspace}')

# Set up matplotlib (non-interactive)
try:
    import matplotlib
    matplotlib.use('Agg')
    import matplotlib.pyplot as plt
    plt.rcParams['figure.figsize'] = (10, 6)
    plt.rcParams['savefig.dpi'] = 100
except ImportError:
    pass
"""
        _, _, setup_error = await _run_kernel_worker(partial(self.execute, setup_code, 30), timeout=45)
        if setup_error:
            raise RuntimeError(f"KERNEL_SETUP_FAILED: {setup_error}")

    _provisioner_patched = False

    @classmethod
    def _patch_provisioner_factory(cls):
        """Monkey-patch KernelProvisionerFactory for PyInstaller compatibility.

        In a PyInstaller frozen environment, importlib.metadata entry points
        are missing or broken.  The factory's create_provisioner_instance()
        calls ``self.provisioners['local-provisioner'].load()`` which either
        raises (entry point not found) or returns the *module* object instead
        of the LocalProvisioner *class* (→ TypeError: 'module' object is not
        callable).

        This patch replaces create_provisioner_instance() with a version that
        directly instantiates LocalProvisioner, skipping entry-point lookup.
        The patch is applied once and is a no-op in non-frozen environments
        where the original factory works correctly.
        """
        if cls._provisioner_patched:
            return

        from jupyter_client.provisioning.factory import KernelProvisionerFactory
        from jupyter_client.provisioning.local_provisioner import LocalProvisioner

        factory = KernelProvisionerFactory.instance()

        # Quick check: does the existing factory work?
        try:
            ep = factory.provisioners.get("local-provisioner")
            if ep is not None:
                loaded = ep.load()
                # Verify it loaded the CLASS, not the module.
                # A module object is not a type — isinstance(mod, type) is False.
                if isinstance(loaded, type):
                    cls._provisioner_patched = True
                    return
        except Exception:
            pass

        # Patch: replace create_provisioner_instance entirely
        _orig_create = factory.create_provisioner_instance

        def _patched_create(kernel_id, kernel_spec, parent):
            provisioner_cfg = factory._get_provisioner_config(kernel_spec)
            provisioner_config = provisioner_cfg.get("config", {})
            return LocalProvisioner(
                kernel_id=kernel_id,
                kernel_spec=kernel_spec,
                parent=parent,
                **provisioner_config,
            )

        factory.create_provisioner_instance = _patched_create
        cls._provisioner_patched = True

    def is_alive(self) -> bool:
        """Check if kernel is alive."""
        if self._km is None or self._stop_task is not None:
            return False
        try:
            process = getattr(getattr(self._km, "provisioner", None), "process", None)
            if self._process_group_id is not None and process is not None:
                # Popen.poll()/KernelManager.is_alive() would reap an exited
                # leader. Keep its PID reserved until group signals finish.
                if process.returncode is not None:
                    return False
                return _poll_kernel_leader(process) is None
            return self._km.is_alive()
        except Exception:
            return False

    def execute(
        self, code: str, timeout: int = 60, *, attachment_updates: dict | None = None,
    ) -> tuple[str, list[str], Optional[str]]:
        """Execute code and return (stdout, images, error)."""
        if self._kc is None:
            return "", [], "Kernel not initialized"

        deadline = monotonic() + timeout
        # Draining and receiving output share one wall-clock deadline.
        while monotonic() < deadline:
            try:
                self._kc.get_iopub_msg(timeout=0.1)
            except Exception:
                break

        if monotonic() >= deadline:
            return "", [], KERNEL_EXEC_TIMEOUT

        output_dir = self.workspace / ".box-agent" / "tool-results"
        output = OutputCapture(output_dir)
        errors = OutputCapture(output_dir, "error")
        missing_module = None
        images = []

        try:
            # Execute user code
            msg_id = self._kc.execute(code, silent=False)

            # Collect outputs via IOPub
            idle_received = False
            while not idle_received:
                try:
                    remaining = deadline - monotonic()
                    if remaining <= 0:
                        break
                    msg = self._kc.get_iopub_msg(timeout=remaining)
                    parent_id = msg.get("parent_header", {}).get("msg_id")
                    if parent_id and parent_id != msg_id:
                        continue
                    msg_type = msg.get("msg_type")
                    content = msg.get("content", {})

                    if msg_type == "status":
                        if content.get("execution_state") == "idle":
                            idle_received = True

                    elif msg_type == "stream":
                        name = content.get("name", "")
                        text = content.get("text", "")
                        # Strip ANSI escape codes
                        text = re.sub(r"\x1b\[[0-9;]*m", "", text)
                        if name in ("stdout", "stderr"):
                            # Warnings remain ordinary output, not execution
                            # errors. Both streams share one bounded preview.
                            output.append(text)

                    elif msg_type == "error":
                        missing_module = _missing_module(content)
                        errors.append(str(content.get("ename")))
                        errors.append(": ")
                        errors.append(str(content.get("evalue")))
                        errors.append("\n")
                        errors.append(_error_location(content, code))
                        scratch = getattr(self.sandbox_env, "runtime_env", {}).get(SKILL_SCRATCH_ENV)
                        errors.append(_script_trace(content, self.workspace, scratch))

                    elif msg_type in ("display_data", "execute_result"):
                        data = content.get("data", {})
                        if attachment_updates is not None and isinstance(data.get(ATTACHMENT_UPDATES_MIME), dict):
                            attachment_updates.update(data[ATTACHMENT_UPDATES_MIME])
                        if "image/png" in data:
                            images.append("[PNG Image]")

                except Exception:
                    # No IOPub message within `timeout` and we never saw the
                    # idle status: the kernel is still busy running the code.
                    # Signal a hard timeout so the caller discards this session
                    # (a busy kernel reused next call corrupts output).
                    break

            # Only report errors from explicit error messages (not stderr)
            # stderr often contains warnings, pip notices, etc.
            error = (
                KERNEL_EXEC_TIMEOUT if not idle_received
                else errors.finish().strip() or None
            )
            if idle_received and error and missing_module:
                error = _MissingModuleError(error, missing_module)

        except Exception as e:
            errors.append(f"Execution failed: {str(e)}")
            error = errors.finish()

        errors.finish()  # Also close partial error output on a kernel timeout.
        return output.finish(with_reference=True), images, error

    async def stop(self):
        """Stop the kernel."""
        if self._cleanup_control is None:
            self._cleanup_control = current_tool_run_control()
        await _wait_for_kernel_stop(self, self._stop_kernel)

    async def _stop_kernel(self):
        if self._windows_job is not None:
            # This handle still owns descendants after the kernel PID exits.
            # Retain it on failure so a later stop can finish the same cleanup.
            await self._windows_job.terminate()
            self._windows_job.close()
            self._windows_job = None
        if self._km is not None:
            stop_restarter = getattr(self._km, "stop_restarter", None)
            if callable(stop_restarter):
                stop_restarter()
        if self._process_group_id is not None and not self._process_group_signals_finished:
            # Keep the leader unreaped while signalling its group. A late
            # KernelManager shutdown must not signal a recycled numeric PGID.
            group_stop = start_cleanup(
                self._stop_process_group(), name="jupyter-group-stop", owner=("jupyter-group", id(self)),
                control=self._cleanup_control,
            )
            await asyncio.shield(group_stop)
            self._process_group_signals_finished = True
        try:
            if self._kc:
                await asyncio.to_thread(self._kc.stop_channels)
                self._kc = None
        finally:
            active_error = sys.exc_info()[1]
            try:
                if self._km:
                    provisioner = getattr(self._km, "provisioner", None)
                    if provisioner is not None and getattr(provisioner, "pgid", None) == self._process_group_id:
                        # The group already received its final signals. Let the
                        # provisioner reap only its retained process object.
                        provisioner.pgid = None
                    shutdown = getattr(self._km, "_async_shutdown_kernel", None)
                    if callable(shutdown):
                        await shutdown(now=True)
                    else:
                        await asyncio.to_thread(self._km.shutdown_kernel, now=True)
                    if active_error is None:
                        self._km = None
                await self._confirm_process_group_exit()
            except Exception:
                if active_error is None:
                    raise
                logging.getLogger(__name__).warning("Kernel manager cleanup also failed", exc_info=True)

    async def _stop_process_group(self) -> None:
        pgid = self._process_group_id

        def alive() -> bool | None:
            try:
                os.killpg(pgid, 0)
            except ProcessLookupError:
                return False
            except PermissionError:
                # macOS can report EPERM for an unreaped zombie leader. Reap
                # it before checking again; EPERM is not an exit confirmation.
                return None
            return True

        process = getattr(getattr(self._km, "provisioner", None), "process", None)
        if process is not None and process.returncode is not None:
            raise RuntimeError("Kernel group ownership is unconfirmed: leader was already reaped")
        if process is not None:
            _poll_kernel_leader(process)  # ECHILD also rejects an externally reaped leader.
        try:
            os.killpg(pgid, signal.SIGTERM)
        except ProcessLookupError:
            self._process_group_id = None
            return
        except PermissionError:
            return
        for timeout, force in ((1.0, False), (2.0, True)):
            if force:
                try:
                    os.killpg(pgid, signal.SIGKILL)
                except ProcessLookupError:
                    self._process_group_id = None
                    return
                except PermissionError:
                    return
            deadline = monotonic() + timeout
            while True:
                status = alive()
                if status is not True:
                    if status is False:
                        self._process_group_id = None
                    return
                if monotonic() >= deadline:
                    break
                await asyncio.sleep(0.02)
        # A zombie leader still reserves the PID. KernelManager reaps it next.

    async def _confirm_process_group_exit(self) -> None:
        if self._process_group_id is None:
            return
        deadline = monotonic() + 1.0
        while True:
            try:
                os.killpg(self._process_group_id, 0)
            except ProcessLookupError:
                self._process_group_id = None
                return
            except PermissionError:
                pass
            if monotonic() >= deadline:
                raise TimeoutError("Sandbox kernel process group exit is not confirmed")
            await asyncio.sleep(0.02)


class InProcessKernelSession:
    """A Jupyter in-process kernel session for frozen (PyInstaller) environments.

    Uses ipykernel.inprocess so the kernel runs inside the box-agent process
    itself, avoiding the need for a subprocess, venv, or kernel spec.  The
    public interface mirrors JupyterKernelSession: start(), execute(), stop(),
    is_alive().
    """

    _diagnostics_logged = False

    def __init__(self, session_id: str, workspace: Path):
        self.session_id = session_id
        self.workspace = workspace
        self.workspace.mkdir(parents=True, exist_ok=True)
        self._km = None
        self._kc = None
        self._stop_task: asyncio.Task[None] | None = None

    @classmethod
    def _log_diagnostics(cls):
        """Log one-time diagnostic banner to stderr on first init."""
        if cls._diagnostics_logged:
            return
        cls._diagnostics_logged = True

        try:
            from box_agent import __version__
        except Exception:
            __version__ = "unknown"

        plat = f"{sys.platform}-{platform.machine()}"
        lines = [
            f"[SANDBOX] Runtime: frozen=True, version={__version__}, platform={plat}",
            "[SANDBOX] Mode: in-process kernel (no subprocess, no venv)",
        ]

        # Report bundled package versions
        pkg_versions = []
        for pkg in ("pandas", "numpy", "matplotlib", "seaborn", "openpyxl", "sklearn"):
            try:
                mod = __import__(pkg)
                ver = getattr(mod, "__version__", "?")
                pkg_versions.append(f"{pkg}={ver}")
            except ImportError:
                pkg_versions.append(f"{pkg}=N/A")
        lines.append(f"[SANDBOX] Packages: {', '.join(pkg_versions)}")

        for line in lines:
            print(line, file=sys.stderr)

    async def start(self):
        """Start an in-process kernel."""
        self._log_diagnostics()

        try:
            from ipykernel.inprocess.manager import InProcessKernelManager
        except ImportError as exc:
            raise RuntimeError(
                "KERNEL_START_FAILED: ipykernel.inprocess not available"
            ) from exc

        km = InProcessKernelManager()
        km.start_kernel()
        self._km = km

        kc = km.client()
        kc.start_channels()
        # InProcess wait_for_ready() does not accept timeout
        kc.wait_for_ready()
        self._kc = kc

        # Run setup code — add runtime-packages to path so previously
        # installed packages are importable, then set up workspace + matplotlib
        setup_code = f"""
import sys, os

# Prepend user-installed runtime packages directory
_rt_pkg = r'{RUNTIME_PACKAGES_DIR}'
if _rt_pkg not in sys.path:
    sys.path.insert(0, _rt_pkg)

os.chdir(r'{self.workspace}')

try:
    import matplotlib
    matplotlib.use('Agg')
    import matplotlib.pyplot as plt
    plt.rcParams['figure.figsize'] = (10, 6)
    plt.rcParams['savefig.dpi'] = 100
except ImportError:
    pass
"""
        self._kc.execute(setup_code)
        # Wait for setup to complete
        try:
            while True:
                msg = self._kc.get_iopub_msg(timeout=10)
                if (
                    msg.get("msg_type") == "status"
                    and msg.get("content", {}).get("execution_state") == "idle"
                ):
                    break
        except Exception:
            pass

    def is_alive(self) -> bool:
        """Check if kernel is alive."""
        if self._km is None:
            return False
        try:
            return self._km.is_alive()
        except Exception:
            return False

    def execute(self, code: str, timeout: int = 60) -> tuple[str, list[str], Optional[str]]:
        """Execute code and return (stdout, images, error).

        Same interface as JupyterKernelSession.execute().
        """
        if self._kc is None:
            return "", [], "Kernel not initialized"

        deadline = monotonic() + timeout
        # Match subprocess kernels: output does not reset the execution budget.
        while monotonic() < deadline:
            try:
                self._kc.get_iopub_msg(timeout=0.1)
            except Exception:
                break

        if monotonic() >= deadline:
            return "", [], KERNEL_EXEC_TIMEOUT

        output_dir = self.workspace / ".box-agent" / "tool-results"
        output = OutputCapture(output_dir)
        errors = OutputCapture(output_dir, "error")
        missing_module = None
        images = []

        try:
            msg_id = self._kc.execute(code, silent=False)

            idle_received = False
            while not idle_received:
                try:
                    remaining = deadline - monotonic()
                    if remaining <= 0:
                        break
                    msg = self._kc.get_iopub_msg(timeout=remaining)
                    parent_id = msg.get("parent_header", {}).get("msg_id")
                    if parent_id and parent_id != msg_id:
                        continue
                    msg_type = msg.get("msg_type")
                    content = msg.get("content", {})

                    if msg_type == "status":
                        if content.get("execution_state") == "idle":
                            idle_received = True

                    elif msg_type == "stream":
                        name = content.get("name", "")
                        text = content.get("text", "")
                        text = re.sub(r"\x1b\[[0-9;]*m", "", text)
                        if name in ("stdout", "stderr"):
                            output.append(text)

                    elif msg_type == "error":
                        missing_module = _missing_module(content)
                        errors.append(str(content.get("ename")))
                        errors.append(": ")
                        errors.append(str(content.get("evalue")))
                        errors.append("\n")
                        errors.append(_error_location(content, code))
                        errors.append(_script_trace(content, self.workspace))

                    elif msg_type in ("display_data", "execute_result"):
                        data = content.get("data", {})
                        if "image/png" in data:
                            images.append("[PNG Image]")

                except Exception:
                    # No IOPub message within `timeout` and we never saw the
                    # idle status: the kernel is still busy. Signal a hard
                    # timeout so the caller discards this session.
                    break

            error = (
                KERNEL_EXEC_TIMEOUT if not idle_received
                else errors.finish().strip() or None
            )
            if idle_received and error and missing_module:
                error = _MissingModuleError(error, missing_module)

        except Exception as e:
            errors.append(f"Execution failed: {str(e)}")
            error = errors.finish()

        errors.finish()
        return output.finish(with_reference=True), images, error

    async def stop(self):
        """Stop the in-process kernel."""
        await _wait_for_kernel_stop(self, self._stop_kernel)

    async def _stop_kernel(self):
        if self._kc:
            await asyncio.to_thread(self._kc.stop_channels)
            self._kc = None
        if self._km:
            await asyncio.to_thread(self._km.shutdown_kernel)
            self._km = None


class JupyterSandboxTool(JobAwareTool):
    """Execute Python code in a persistent Jupyter kernel sandbox.

    This tool provides:
    - Isolated venv with pip (separate from box-agent)
    - Default data-science packages (pandas, numpy, matplotlib, etc.)
    - Full state persistence (variables, functions, imports persist)
    - Session-based kernel isolation
    - %pip install support for additional packages
    """

    background_capable = True
    _sessions: dict[str, "JupyterKernelSession | InProcessKernelSession"] = {}
    _busy_kernels: set[str] = set()
    # A discarded busy kernel must never return to the execution pool, even
    # when closing it fails. Retain each instance and its trusted owner for retry.
    _retired_sessions: dict[int, tuple[str, "JupyterKernelSession | InProcessKernelSession"]] = {}
    _sandbox_env: SandboxEnvironment | None = None
    _sandbox_env_key: str | None = None

    def __init__(
        self,
        workspace_dir: str | None = None,
        runtime_env: Mapping[str, str] | None = None,
        process_owner_id: str | None = None,
        skill_scratch_dir: SessionSkillScratch | None = None,
        permission_engine: PermissionEngine | None = None,
        job_registry: BackgroundJobRegistry | None = None,
        promote_on_timeout: bool = True,
    ):
        """Initialize sandbox tool.

        Args:
            workspace_dir: Base workspace directory for sandbox sessions.
            runtime_env: Host runtime environment exported by env_context.
            process_owner_id: Trusted host session identity used to namespace
                persistent kernels. Model-provided session IDs never cross it.
            job_registry: Optional session-scoped registry for timeout promotion.
            promote_on_timeout: When True and a job_registry is available, a
                foreground cell that exceeds ``timeout`` continues in the
                background instead of discarding the kernel.
        """
        self.workspace_dir = workspace_dir
        self._perm = permission_engine
        self.runtime_env = dict(runtime_env or {})
        self.runtime_env.pop("BOX_AGENT_OUTPUT_DIR", None)
        self._skill_scratch_dir = skill_scratch_dir
        self.process_owner_id = (process_owner_id or "").strip()
        self.job_registry = job_registry
        self.promote_on_timeout = promote_on_timeout
        self._session_id: Optional[str] = None
        self._requires_subprocess = False
        # Optional ACP host binding. CLI and older hosts retain their existing behavior.
        self.runtime_preparer: Callable[[], Awaitable[None]] | None = None

    def fork_for_child(self, child_id: str) -> "JupyterSandboxTool":
        """Reuse runtime settings while isolating a trusted child's kernels."""
        child = JupyterSandboxTool(
            workspace_dir=self.workspace_dir,
            runtime_env=self.runtime_env,
            process_owner_id=f"{self.process_owner_id or '__default__'}:{child_id}",
            skill_scratch_dir=self._skill_scratch_dir,
            permission_engine=self._perm,
        )
        child._requires_subprocess = True
        # Kernels are isolated, but attachment grants and read versions belong
        # to the shared conversation, including later refreshes/revocations.
        child._attachment_versions = getattr(self, "_attachment_versions", None)
        if self.runtime_preparer is not None:
            prepare_runtime = self.runtime_preparer

            async def prepare_child_runtime() -> None:
                await prepare_runtime()
                child.update_runtime_env(self.runtime_env)

            child.runtime_preparer = prepare_child_runtime
        return child

    @property
    def has_live_kernel(self) -> bool:
        if self.process_owner_id:
            # Trusted child owners extend their parent's namespace with ':'.
            prefix = f"{self.process_owner_id}:"
            return (any(key.startswith(prefix) for key in self._sessions)
                    or any(key.startswith(prefix) for key, _ in self._retired_sessions.values()))
        return bool(self._session_id and self._session_key(self._session_id) in self._sessions)

    async def shutdown_owned_sessions(self) -> None:
        """Stop only kernels in this tool's trusted owner namespace."""
        if not self.process_owner_id:
            raise ValueError("Kernel cleanup requires a trusted process owner.")
        prefix = f"{self.process_owner_id}:"
        errors = []
        owned = {id(session): (key, session) for key, session in (
            *self._sessions.items(), *self._retired_sessions.values(),
        ) if key.startswith(prefix)}
        for key, session in owned.values():
            try:
                await self._stop_kernel(key, session)
            except Exception as error:
                errors.append(error)
                logging.getLogger(__name__).warning(
                    "Child kernel cleanup failed: %s", key, exc_info=True,
                )
        if errors:
            raise errors[0]
        self._session_id = None
    def update_runtime_env(self, values: Mapping[str, str]) -> None:
        self.runtime_env.update(values)
        self.runtime_env.pop("BOX_AGENT_OUTPUT_DIR", None)
        cached = self.__class__._sandbox_env
        if cached is not None and (
            self.__class__._sandbox_env_key != self._sandbox_env_cache_key()
            or cached.runtime_env != self.runtime_env
            or (
                not cached._bundled_override
                and SandboxEnvironment._resolve_python_override(self.runtime_env)
            )
        ):
            self.__class__._sandbox_env = None
            self.__class__._sandbox_env_key = None

    @property
    def session_id(self) -> str | None:
        """Return the active kernel session id, if one has been created."""
        return self._session_id

    def _get_sandbox_env(self) -> SandboxEnvironment:
        """Get or create the shared sandbox environment."""
        key = self._sandbox_env_cache_key()
        if self.__class__._sandbox_env is None or self.__class__._sandbox_env_key != key:
            self.__class__._sandbox_env = SandboxEnvironment(runtime_env=self.runtime_env)
            self.__class__._sandbox_env_key = key
        return self.__class__._sandbox_env

    def _sandbox_env_cache_key(self) -> str:
        for env_name in ("BOX_AGENT_SANDBOX_PYTHON", "BOX_AGENT_BUNDLED_PYTHON"):
            value = self.runtime_env.get(env_name) or os.environ.get(env_name)
            if value:
                return f"{env_name}={value}"
        return ""

    def get_status(self) -> dict[str, Any]:
        """Get current sandbox status."""
        env = self._get_sandbox_env()
        sessions_info = []
        prefix = f"{self.process_owner_id}::" if self.process_owner_id else ""
        for internal_id, session in self._sessions.items():
            if prefix and not internal_id.startswith(prefix):
                continue
            sid = internal_id[len(prefix) :] if prefix else internal_id
            sessions_info.append({
                "session_id": sid,
                "is_alive": session.is_alive(),
                "workspace": str(session.workspace),
            })

        status: dict[str, Any] = {
            "current_session_id": self._session_id,
            "sessions": sessions_info,
            "total_sessions": len(sessions_info),
            "frozen": IS_FROZEN,
        }
        if not IS_FROZEN:
            status["venv_path"] = str(env.venv_dir)
            status["venv_exists"] = env.is_created
        return status

    async def _discard_session(self, session_id: str) -> None:
        """Tear down and forget a kernel session.

        Used when an execution times out: the synchronous ``session.execute``
        is still blocked inside a thread-pool worker (``run_in_executor`` cannot
        be cancelled), leaving the kernel in a busy state. Reusing it on the
        next call interleaves IOPub messages and corrupts output. Stopping the
        kernel (``shutdown_kernel``) unblocks that worker, and removing the
        session forces a fresh kernel to be built next time. Failed closes
        remain owned outside the execution pool and can be retried at shutdown.
        """
        key = self._session_key(session_id)
        session = self._sessions.pop(key, None)
        if session is None:
            return
        try:
            await self._stop_kernel(key, session)
        except Exception:
            logging.getLogger(__name__).warning("Discarded kernel cleanup failed: %s", key, exc_info=True)

    @classmethod
    async def _stop_kernel(cls, key: str, session: Any) -> None:
        cls._retired_sessions[id(session)] = (key, session)
        control = getattr(session, "_cleanup_control", None)
        if control is None:
            control = current_tool_run_control()
            session._cleanup_control = control
        owner = ("jupyter-kernel", id(session))
        try:
            await session.stop()
        except BaseException:
            if control is not None:
                control.mark_cleanup_failed(owner)
            raise
        else:
            if control is not None:
                control.clear_cleanup_failure(owner)
            cls._retired_sessions.pop(id(session), None)
            if cls._sessions.get(key) is session:
                cls._sessions.pop(key, None)

    def _session_key(self, session_id: str) -> str:
        """Bind a model-facing kernel ID to this trusted host session."""

        if not self.process_owner_id:
            return session_id
        return f"{self.process_owner_id}::{session_id}"

    def _create_session(
        self, session_id: str, workspace: Path, env: SandboxEnvironment
    ) -> "JupyterKernelSession | InProcessKernelSession":
        """Create the appropriate kernel session for the current environment."""
        # When the embedding app supplies a standalone Python, route the kernel
        # through that subprocess on every platform. This keeps frozen ACP from
        # relying on PyInstaller-bundled ipykernel/data packages.
        if env._bundled_override:
            return JupyterKernelSession(session_id, workspace, env)
        if IS_FROZEN:
            raise RuntimeError(
                "ISOLATED_KERNEL_UNAVAILABLE: Python execution requires a standalone "
                "runtime Python (BOX_AGENT_SANDBOX_PYTHON). Prepare the managed Python "
                "runtime, then retry; execution must remain separately cancellable."
            )
        return JupyterKernelSession(session_id, workspace, env)

    @staticmethod
    async def _execute_owned_code(execute_code, session, code: str, timeout: int):
        return await _run_kernel_worker(partial(execute_code, session, code, timeout), timeout=timeout + 15)

    async def _start_session(
        self, session_key: str, workspace: Path, env: SandboxEnvironment
    ) -> "JupyterKernelSession | InProcessKernelSession":
        session = self._create_session(session_key, workspace, env)
        try:
            await asyncio.wait_for(session.start(), timeout=_KERNEL_START_TIMEOUT_SECONDS)
        except BaseException as exc:
            try:
                await self._stop_kernel(session_key, session)
            except Exception:
                logging.getLogger(__name__).warning(
                    "Kernel cleanup after startup failure failed: %s", session_key, exc_info=True,
                )
            if isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
                raise RuntimeError(
                    f"KERNEL_START_TIMEOUT: kernel startup exceeded {_KERNEL_START_TIMEOUT_SECONDS:g}s"
                ) from exc
            raise
        self._sessions[session_key] = session
        return session

    @staticmethod
    def _preparation_timeout_result() -> ToolResult:
        return ToolResult(
            success=False,
            error=f"SANDBOX_PREPARE_TIMEOUT: environment preparation exceeded "
                  f"{_SANDBOX_PREPARE_TIMEOUT_SECONDS:g}s. Use local_environment "
                  "to inspect/prepare the managed Python environment, then retry.",
            raw_output={"phase": "environment_prepare", "timeout_seconds": _SANDBOX_PREPARE_TIMEOUT_SECONDS},
        )

    def _execute_session_code(
        self,
        session: "JupyterKernelSession | InProcessKernelSession",
        code: str,
        timeout: int,
    ) -> tuple[str, list[str], Optional[str]]:
        if isinstance(session, JupyterKernelSession):
            scratch_dir = self.runtime_env.get(SKILL_SCRATCH_ENV) if self._skill_scratch_dir is not None else None
            return _execute_with_kernel_write_guard(session, code, timeout, scratch_dir, getattr(self, "_attachment_versions", None))
        return session.execute(code, timeout)

    @property
    def name(self) -> str:
        return "execute_code"

    @property
    def description(self) -> str:
        return """Execute Python in a persistent Jupyter kernel for analysis, calculations and plots. Variables and imports persist within a session. Use print() for visible results. Read allowed inputs; durable writes are confined to the session cwd. For large static content use ordered write_file chunks.
Read selected originals before editing. Their writable handles are closed at the end of each execute_code call, including on errors. Open, write and close an original in the same call; do not reuse its writable handles across cells. Before another save, close all writers and read the completed content again, even in the same call.
Use only application-managed Python. If needed, call local_environment(action="ensure", capability="python") or wait for its installer. Do not use or install alternate runtimes. Check imports before installing packages; in a shell use that interpreter's `-m pip`.
If the user forbids installation, do not install packages or trigger environment provisioning. Use existing compatible capabilities or report the blocker. An uncaught ModuleNotFoundError may trigger auto-install: use importlib.util.find_spec only for top-level module names (no dots), then catch ImportError without re-raising. Finding a spec does not verify transitive dependencies."""

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "code": {
                    "type": "string",
                    "maxLength": MAX_EXECUTE_CODE_CHARS,
                    "description": (
                        "Python code to execute. Keep this under "
                        f"{MAX_EXECUTE_CODE_CHARS_DISPLAY} characters. For large "
                        "generated static content such as HTML/CSS/JS, shared "
                        "styles, JSON manifests, templates, base64, or file "
                        "bodies, do not inline the body in execute_code; use "
                        "ordered write_file chunks using chunk_index/final unless "
                        "Python processing is actually required. "
                        "Use %pip install <pkg> to install packages."
                    ),
                },
                "session_id": {
                    "type": "string",
                    "description": "Session ID for persistent kernel. Same session_id shares all state. Auto-generated if not provided.",
                },
                "timeout": {
                    "type": "integer",
                    "description": "Execution timeout in seconds (default: 60, max: 300)",
                    "default": 60,
                },
                "python_path": {
                    "type": "string",
                    "description": "Optional absolute path to a verified application-managed Python with ipykernel. Prefer omitting this to use the default managed environment. Do not use this parameter to switch to a system, project or third-party runtime. Retained for this kernel session; a path change requires a new session_id.",
                },
                "run_in_background": {
                    "type": "boolean",
                    "default": False,
                    "description": "Optional: set true to run this cell asynchronously as a turn-scoped background job and return a job_id immediately. Use a distinct session_id if running another cell concurrently.",
                },
            },
            "required": ["code"],
        }

    def _check_file_reads(self, code: str) -> ToolResult | None:
        from .chat_references import python_read_paths

        root = Path(self.workspace_dir).expanduser()
        for path in dict.fromkeys(map(str, python_read_paths(code, root))):
            decision = self._perm.check(FILESYSTEM_READ, {"path": path}, tool_name=self.name)
            if not decision.allowed:
                return ToolResult(
                    success=False, error=decision.reason,
                    permission_request=decision.permission_request,
                )
        return None

    async def _prepare_environment(
        self, code: str, session_id: str, python_path: str | None,
    ) -> SandboxEnvironment | ToolResult:
        if not self._is_valid_code(code):
            return ToolResult(
                success=False,
                content="",
                error="Code appears to be empty or contains only comments.",
            )
        if len(code) > MAX_EXECUTE_CODE_CHARS:
            return ToolResult(
                success=False,
                content="",
                error=(
                    "EXECUTE_CODE_TOO_LARGE: code is "
                    f"{len(code)} characters; limit is {MAX_EXECUTE_CODE_CHARS}. "
                    "Split the work into multiple execute_code calls because "
                    "kernel state persists. Do not inline large generated static "
                    "artifact bodies; use ordered write_file chunks with "
                    "chunk_index/final."
                ),
            )
        if self._looks_like_python_pptx_new_deck(code):
            return ToolResult(
                success=False,
                content="",
                error=(
                    "PYTHON_PPTX_NEW_DECK_BLOCKED: execute_code must not create "
                    "new PPT/PPTX decks with python-pptx. Use the pptx skill's "
                    "HTML-first workflow (deck.html -> screenshots -> images_to_pptx) "
                    "or confirmed PptxGenJS native workflow instead. Python is "
                    "allowed for data preparation, extraction, QA, and narrow edits "
                    "to existing decks. This error does not authorize installing dependencies: "
                    "respect the user's no-install constraints and use an already available "
                    "permitted workflow, or report the blocker."
                ),
            )
        if self._looks_like_controlled_deck_rewrite(code):
            return ToolResult(
                success=False,
                content="",
                error=(
                    "CONTROLLED_DECK_REWRITE_BLOCKED: execute_code must not rewrite "
                    "deck.json or its controlled manifests. Use the pptx skill's "
                    "apply_deck_patch.js for a validated batch update, or edit_file "
                    "for a focused repair. Read-only inspection remains allowed."
                ),
            )

        # Negotiation retries the entire call. Never run a cell to discover
        # a permission request: earlier statements may already have effects.
        if self._perm is not None and self.workspace_dir:
            blocked = await asyncio.to_thread(self._check_file_reads, code)
            if blocked is not None:
                return blocked

        if python_path is not None and not python_path.strip():
            python_path = None

        # A live session owns its interpreter. Never silently migrate variables
        # or switch a user-selected environment back to the host default.
        previous = self._sessions.get(self._session_key(session_id))
        previous_env = getattr(previous, "sandbox_env", None)
        selected_env = previous_env if getattr(previous_env, "_explicit_python", False) else None
        candidate = None
        if python_path is not None:
            candidate = Path(python_path).expanduser()
            if not candidate.is_absolute() or not candidate.is_file():
                return ToolResult(success=False, error=f"PYTHON_NOT_FOUND: {python_path}")
            # Do not resolve symlinks: a venv's python may link to a base interpreter.
            if previous is not None and (
                not getattr(previous_env, "_explicit_python", False)
                or os.path.normcase(str(previous_env.python_path)) != os.path.normcase(str(candidate))
            ):
                return ToolResult(
                    success=False,
                    error="PYTHON_ENVIRONMENT_CHANGED: a managed Python path change requires "
                          "a new session_id; existing variables remain in the old kernel.",
                )
        # Default execution checks host state; the model chooses when to prepare or retry.
        if candidate is None and selected_env is None and self.runtime_preparer is not None:
            try:
                await asyncio.wait_for(self.runtime_preparer(), timeout=_SANDBOX_PREPARE_TIMEOUT_SECONDS)
                if SandboxEnvironment._resolve_python_override(self.runtime_env) is None:
                    raise RuntimeError(
                        "Host reported ready but supplied no usable sandbox Python path."
                    )
            except (asyncio.TimeoutError, TimeoutError):
                return self._preparation_timeout_result()
            except RuntimeError as exc:
                has_status = isinstance(exc, PythonRuntimeNotReady)
                reason = "Managed Python is not ready." if has_status else str(exc)
                error = (
                    f"RUNTIME_NOT_READY: {reason}\n"
                    "Report the current preparation state if relevant. Choose "
                    "local_environment(capability='python', action='ensure') to wait/install, "
                    "then retry with the managed Python. Do not duplicate an active installation. "
                    "If preparation fails, use returned logs to retry or report the cause. "
                    "Do not use or install alternate runtimes or ask the user to switch environments."
                )
                return ToolResult(
                    success=False,
                    content=str(exc) if has_status else "",
                    error=error,
                    model_context=f"{exc.model_diagnostics}\n\nError: {error}" if has_status else None,
                )
        if self._skill_scratch_dir is not None:
            # Scratch is optional for Python code: an access error is logged and
            # the kernel keeps the planned path in its env. A path rejected by a
            # safety check (or not yet validated) is never handed to the kernel.
            try:
                await try_prepare_scratch(self._skill_scratch_dir)
            except SkillScratchUnavailable as exc:
                if SKILL_SCRATCH_ENV in code.upper() or str(self._skill_scratch_dir.path) in code:
                    return ToolResult(success=False, error=str(exc), raw_output={"code": exc.code})
                self.runtime_env.pop(SKILL_SCRATCH_ENV, None)
                self.update_runtime_env({})
            else:
                self.update_runtime_env({SKILL_SCRATCH_ENV: str(self._skill_scratch_dir.path)})
        if candidate is not None:
            selected_env = SandboxEnvironment(runtime_env=self.runtime_env, python_path=candidate)
        env = selected_env or self._get_sandbox_env()
        try:
            await asyncio.wait_for(
                env.ensure_ready(on_progress=lambda msg: logging.getLogger(__name__).info(
                    "sandbox/prepare phase=%s",
                    "dependency_install" if "install" in msg.lower() else "environment_probe",
                )), timeout=_SANDBOX_PREPARE_TIMEOUT_SECONDS,
            )
        except (asyncio.TimeoutError, TimeoutError):
            return self._preparation_timeout_result()
        except RuntimeError as e:
            return ToolResult(
                success=False,
                content="",
                error=f"SANDBOX_INIT_FAILED: {e}",
            )
        return env

    def reserve_kernel(self, session_id: str | None) -> str | ToolResult:
        """Claim the session before permission checks or runtime preparation can yield."""
        if session_id is None:
            session_id = self._session_id or str(uuid.uuid4())[:8]
        session_key = self._session_key(session_id)
        if session_key in self._busy_kernels:
            return ToolResult(
                success=False,
                content="",
                error=(
                    f"KERNEL_BUSY: Jupyter kernel session '{session_id}' is currently busy "
                    "executing another cell (e.g. a background job). Wait for it to finish, "
                    "stop it with job_kill, or specify a different session_id."
                ),
                raw_output={"code": "KERNEL_BUSY", "session_id": session_id},
            )
        self._busy_kernels.add(session_key)
        # Pin the first default immediately. A rejected switch must not replace a live default.
        if self._session_id is None:
            self._session_id = session_id
        return session_id

    def release_kernel(self, session_id: str) -> None:
        self._busy_kernels.discard(self._session_key(session_id))

    async def execute(
        self,
        code: str,
        session_id: Optional[str] = None,
        timeout: int = 60,
        python_path: str | None = None,
        run_in_background: bool = False,
        *,
        _invocation_context: ToolInvocationContext | None = None,
    ) -> ToolResult:
        """Execute Python code in sandbox with persistent kernel.

        Args:
            code: Python code to execute
            session_id: Session ID for persistent kernel
            timeout: Execution timeout in seconds
            python_path: Optional absolute interpreter path for this kernel session

        Returns:
            ToolResult with execution output, images, or errors
        """
        timeout = min(max(1, timeout), 300)

        reserved = _invocation_context.reserved_kernel_id if _invocation_context else None
        kernel = reserved if reserved is not None else self.reserve_kernel(session_id)
        if isinstance(kernel, ToolResult):
            return kernel
        session_id = kernel
        session_key = self._session_key(session_id)
        promoted = False
        cell_task: asyncio.Task[ToolResult] | None = None
        try:
            env = await self._prepare_environment(code, session_id, python_path)
            if isinstance(env, ToolResult):
                return env
            self._session_id = session_id
            session = self._sessions.get(session_key)
            restart = session is not None and not session.is_alive()
            if restart:
                # Retire the old tree before starting a replacement. Keep the
                # reserved ID as the default until the new kernel is ready.
                await self._discard_session(session_id)
                session = None

            if session is None:
                new_id = str(uuid.uuid4())[:8] if restart else session_id
                key = self._session_key(new_id)
                try:
                    session = await self._start_session(key, self._get_workspace(key), env)
                except RuntimeError as e:
                    return ToolResult(
                        success=False,
                        error=f"KERNEL_START_FAILED: {e}",
                        raw_output={"phase": "kernel_start"},
                    )
                if restart:
                    self._session_id = new_id
                    return ToolResult(
                        success=False,
                        error=f"KERNEL_DIED: Sandbox kernel died (old session={session_id}). "
                              f"Auto-restarted with new session={new_id}. Please retry your code.",
                    )

            # Snapshot files in workspace BEFORE execution to detect new ones
            workspace = session.workspace
            pre_files = set(workspace.iterdir()) if workspace.exists() else set()

            # Execute code — run synchronous kernel execute in a thread to avoid
            # blocking the event loop (pip installs inside %pip or auto-install can
            # take minutes).  Wrap with an overall timeout as a safety net.
            execute_code = self._execute_session_code

            registry = self._resolve_registry(_invocation_context)
            can_promote = (
                not run_in_background
                and self.promote_on_timeout
                and registry is not None
                and registry.has_capacity()
            )
            cell_timeout = (
                max(timeout, _BACKGROUND_CELL_MAX_TIMEOUT_SECONDS)
                if (run_in_background or can_promote)
                else timeout
            )
            cell_kwargs = dict(
                session=session,
                session_id=session_id,
                env=env,
                workspace=workspace,
                pre_files=pre_files,
                execute_code=execute_code,
                code=code,
                timeout=cell_timeout,
            )
            if not can_promote:
                return await self._execute_cell(**cell_kwargs)

            assert registry is not None
            cancel_scope = CancelScope(lambda: False)  # Parent cancellation is inherited by the binding.

            async def _run_scoped_cell() -> ToolResult:
                with bind_tool_cancellation(cancel_scope):
                    return await self._execute_cell(**cell_kwargs)

            cell_task = asyncio.create_task(_run_scoped_cell())
            try:
                return await asyncio.wait_for(asyncio.shield(cell_task), timeout=timeout)
            except asyncio.TimeoutError:
                job = registry.adopt_task_job(
                    kind=self.name,
                    label=code,
                    task=cell_task,
                    cancel_scope=cancel_scope,
                    invocation_context=_invocation_context,
                    origin_tool_name=self.name,
                )
                if job is not None:
                    promoted = True
                    cell_task.add_done_callback(lambda _: self.release_kernel(session_id))
                    notice, raw_output = format_promoted_notice(
                        job,
                        timeout_seconds=timeout,
                        detail=(
                            f"(session '{session_id}' remains busy until it finishes; "
                            "use a different session_id for concurrent cells)"
                        ),
                        extra_raw={"session_id": session_id},
                    )
                    return ToolResult(success=True, content=notice, raw_output=raw_output)
                cell_task.cancel()
                await asyncio.gather(cell_task, return_exceptions=True)
                return ToolResult(
                    success=False,
                    content="",
                    error=(
                        f"Code execution timed out ({timeout}s) and background job limit is full. "
                        "The kernel was reset. Stop an unneeded job with job_kill or retry."
                    ),
                )
        finally:
            if not promoted and reserved is None:
                if cell_task is not None and not cell_task.done():
                    cell_task.cancel()
                    await asyncio.gather(cell_task, return_exceptions=True)
                self.release_kernel(session_id)

    async def _execute_cell(
        self,
        *,
        session: "JupyterKernelSession | InProcessKernelSession",
        session_id: str,
        env: SandboxEnvironment,
        workspace: Path,
        pre_files: set[Path],
        execute_code: Callable[..., Any],
        code: str,
        timeout: int,
    ) -> ToolResult:
        pre_pngs = _png_versions(pre_files)
        _EXEC_TIMEOUT = timeout + 15  # write-guard setup (10s) and cleanup (5s)
        try:
            stdout, images, error = await self._execute_owned_code(execute_code, session, code, timeout)

            # Auto-install missing modules and retry once
            install_notice: str | None = None
            if isinstance(error, _MissingModuleError) and not env._explicit_python:
                pkg = error.module
                pip_name = self._MODULE_TO_PIP.get(pkg, pkg)
                ok, install_msg = await env.install_packages([pip_name])
                if ok:
                    stdout, images, error = await self._execute_owned_code(execute_code, session, code, timeout)
                elif isinstance(install_msg, str) and install_msg.startswith("PACKAGE_NOT_ALLOWED:"):
                    install_notice = self._format_package_not_allowed_notice(env, pip_name, install_msg)

            # Hard kernel timeout: the session's IOPub idle never arrived within
            # the per-call timeout, so the kernel is still busy. Discard the
            # session (it would corrupt the next call's output if reused) and
            # surface a timeout, mirroring the outer wait_for timeout branch.
            if error == KERNEL_EXEC_TIMEOUT:
                await self._discard_session(session_id)
                error = (
                    f"Code execution timed out ({timeout}s). The kernel was "
                    "reset. If installing packages, run %pip install "
                    "separately first, or raise the timeout."
                )

            if error:
                # Keep an already-bounded file receipt intact, including the
                # distinction between complete output and persistence failure.
                error = bound_output_text(error, workspace / ".box-agent" / "tool-results", "error")
                if not error.startswith("<persisted-output>"):
                    error = self._simplify_error(error)
                stdout = bound_output_text(stdout, workspace / ".box-agent" / "tool-results")
                output = stdout.strip()
                if install_notice:
                    error += f"\n\n{install_notice}"
                return ToolResult(
                    success=False,
                    content=output,
                    error=error,
                )

            # Detect NEW files created during execution
            evidence_files = []
            if isinstance(stdout, CapturedOutput):
                evidence_files.append(stdout.complete_path)
            post_files = set(workspace.iterdir()) if workspace.exists() else set()
            new_files = post_files - pre_files
            artifact_exts = {
                ".png", ".jpg", ".jpeg", ".gif", ".svg",
                ".pdf", ".csv", ".xlsx", ".xls", ".html",
                ".json", ".txt", ".md", ".zip",
                ".docx", ".pptx",
            }
            for f in sorted(new_files):
                if f.is_file() and f.suffix.lower() in artifact_exts:
                    tag = f"[{f.name}]"
                    if tag not in stdout and not any(tag in image for image in images):
                        images.append(tag)

            content_parts = []
            if stdout.strip():
                content_parts.append(stdout.strip())
            if images:
                content_parts.append("\n".join(images))

            content = "\n".join(content_parts) if content_parts else "(No output)"
            # Also covers custom kernels and many generated file references.
            content = bound_output_text(content, workspace / ".box-agent" / "tool-results", with_reference=True)
            if isinstance(content, CapturedOutput):
                evidence_files.append(content.complete_path)
            model_context = str(content)
            if "<!--PLOT_DATA:" in content:
                generated_pngs = {
                    name for name, version in _png_versions(post_files).items()
                    if pre_pngs.get(name) != version
                }
                model_context = _strip_plot_data(model_context, generated_pngs=generated_pngs)
            result = ToolResult(success=True, content=str(content), model_context=model_context)
            result._artifact_evidence_files = tuple(evidence_files)
            return result

        except asyncio.CancelledError:
            await self._discard_session(session_id)
            raise
        except (asyncio.TimeoutError, TimeoutError):
            # The kernel is still blocked executing this code in a thread-pool
            # worker we cannot cancel. Discard the session so it is NOT reused
            # (a busy kernel would interleave IOPub output on the next call);
            # stopping it also unblocks the orphaned worker thread.
            await self._discard_session(session_id)
            return ToolResult(
                success=False,
                content="",
                error=f"Code execution timed out ({_EXEC_TIMEOUT}s). "
                      "If installing packages, try running %pip install separately first.",
            )
        except Exception as e:
            return ToolResult(
                success=False,
                content="",
                error=f"Execution failed: {str(e)}",
            )

    _MODULE_TO_PIP = {
        "sklearn": "scikit-learn",
        "cv2": "opencv-python",
        "PIL": "Pillow",
        "bs4": "beautifulsoup4",
        "yaml": "PyYAML",
        "skimage": "scikit-image",
        "dateutil": "python-dateutil",
        "lxml": "lxml",
        "xlrd": "xlrd",
        "sqlalchemy": "SQLAlchemy",
        "dotenv": "python-dotenv",
    }

    @staticmethod
    def _looks_like_python_pptx_new_deck(code: str) -> bool:
        """Detect python-pptx code that creates a brand-new presentation."""
        if not code:
            return False
        if not re.search(r"^\s*(?:from\s+pptx\s+import|import\s+pptx\b)", code, re.MULTILINE):
            return False
        # Reading/editing existing decks uses Presentation(path). A bare
        # Presentation() call is the python-pptx new-deck constructor and has
        # repeatedly bypassed the HTML-first PPT workflow in ACP sessions.
        return bool(re.search(r"\bPresentation\s*\(\s*\)", code))

    @staticmethod
    def _looks_like_controlled_deck_rewrite(code: str) -> bool:
        """Reject Python writes that bypass the controlled deck patch contract."""
        if not code:
            return False
        target = (
            r"(?:deck\.json|assets[/\\]generated[/\\]manifest\.json|"
            r"layouts[/\\]manifest\.json)"
        )
        open_write = re.search(
            rf"\bopen\s*\([^\n)]*{target}[^\n)]*,\s*['\"][wax+]",
            code,
            re.IGNORECASE,
        )
        path_write = re.search(
            rf"(?:Path\s*\([^\n)]*{target}[^\n)]*\)|"
            rf"['\"][^'\"]*{target}['\"])[^\n]*\.write_(?:text|bytes)\s*\(",
            code,
            re.IGNORECASE,
        )
        path_open_write = re.search(
            rf"Path\s*\([^\n)]*{target}[^\n)]*\)[^\n]*\.open\s*\(\s*['\"][wax+]",
            code,
            re.IGNORECASE,
        )
        assigned_targets = set(re.findall(
            rf"^\s*([A-Za-z_]\w*)\s*=\s*(?:Path\s*\([^\n)]*{target}[^\n)]*\)|"
            rf"['\"][^'\"]*{target}['\"])",
            code,
            re.IGNORECASE | re.MULTILINE,
        ))
        assigned_targets.update(re.findall(
            rf"^\s*([A-Za-z_]\w*)\s*=\s*[^\n#]*{target}[^\n#]*$",
            code,
            re.IGNORECASE | re.MULTILINE,
        ))
        assigned_write = any(
            re.search(
                rf"\b{re.escape(variable)}\s*\.\s*(?:write_(?:text|bytes)\s*\(|"
                rf"open\s*\(\s*['\"][wax+])",
                code,
                re.IGNORECASE,
            )
            or re.search(
                rf"\bopen\s*\(\s*{re.escape(variable)}\s*,\s*['\"][wax+]",
                code,
                re.IGNORECASE,
            )
            for variable in assigned_targets
        )
        return bool(open_write or path_write or path_open_write or assigned_write)

    def _get_workspace(self, session_id: str) -> Path:
        """Get the directory the kernel chdirs into for a session.

        Generated files land relative to the unchanged session workspace.
        """
        if self.workspace_dir:
            root = Path(self.workspace_dir).expanduser().resolve()
            root.mkdir(parents=True, exist_ok=True)
            return root
        session_root = SANDBOX_BASE_DIR / "sessions" / session_id
        session_root.mkdir(parents=True, exist_ok=True)
        return session_root

    @staticmethod
    def _format_package_not_allowed_notice(
        env: SandboxEnvironment,
        pip_name: str,
        install_msg: str,
    ) -> str:
        """Explain allowlist blocks and how the user can install manually."""
        lines = [
            install_msg,
            (
                f"Auto-install is disabled for `{pip_name}` because it is not in "
                "Box-Agent's default runtime allowlist. Prefer solving the task with "
                "Python's standard library or an already-installed / allowlisted package first."
            ),
            (
                "If no alternative is viable, inform the user that this package is not "
                "in the default auto-install allowlist and that they can install it "
                f"manually into `{RUNTIME_PACKAGES_DIR}` (already on the sandbox sys.path):"
            ),
        ]
        if re.fullmatch(r"[A-Za-z0-9._-]+", pip_name):
            python_cmd = (
                str(env.python_path)
                if (env._bundled_override or env.python_path.is_file())
                else "python"
            )
            lines.append(f'  "{python_cmd}" -m pip install --target "{RUNTIME_PACKAGES_DIR}" {pip_name}')
        return "\n".join(lines)

    def _is_valid_code(self, code: str) -> bool:
        """Check if code is valid."""
        stripped = code.strip()
        if not stripped:
            return False
        lines = stripped.split("\n")
        meaningful_lines = [
            l.strip() for l in lines if l.strip() and not l.strip().startswith("#")
        ]
        return len(meaningful_lines) > 0

    def _simplify_error(self, error: str) -> str:
        """Simplify Python error traceback."""
        error = re.sub(r"\x1b\[[0-9;]*m", "", error)
        lines = error.split("\n")
        relevant_lines = []
        skip_patterns = [
            "/Library/Developer/CommandLineTools",
            "/System/Library/Frameworks",
            "site-packages/jupyter",
            "site-packages/ipykernel",
        ]

        for line in lines:
            stripped = line.strip()
            if not stripped:
                continue
            if any(pattern in stripped for pattern in skip_patterns):
                continue
            relevant_lines.append(stripped)

        result = "\n".join(relevant_lines[:20])
        if len(result) > 1000:
            result = result[:1000] + "\n...(truncated)"
        return result or error

    @classmethod
    async def shutdown_all(cls):
        """Shutdown all kernel sessions."""
        errors = []
        owned = {id(session): (key, session) for key, session in (
            *cls._sessions.items(), *cls._retired_sessions.values(),
        )}
        for key, session in owned.values():
            try:
                await cls._stop_kernel(key, session)
            except Exception as error:
                errors.append(error)
        if errors:
            raise errors[0]


class SandboxStatusTool(Tool):
    """Get status of Jupyter sandbox sessions."""

    _sandbox_tool: Optional[JupyterSandboxTool] = None

    def __init__(self, sandbox_tool: JupyterSandboxTool | None = None) -> None:
        self._bound_sandbox_tool = sandbox_tool

    @classmethod
    def set_sandbox_tool(cls, tool: JupyterSandboxTool):
        """Set the sandbox tool to query status from."""
        cls._sandbox_tool = tool

    @property
    def name(self) -> str:
        return "sandbox_status"

    @property
    def description(self) -> str:
        return """Get the status of Jupyter sandbox sessions.

Shows current session ID, all active sessions, whether each kernel is alive,
and sandbox venv status.
"""

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {},
        }

    async def execute(self) -> ToolResult:
        """Get sandbox status."""
        sandbox_tool = self._bound_sandbox_tool or self._sandbox_tool
        if sandbox_tool is None:
            return ToolResult(success=False, content="", error="Sandbox not initialized")

        status = sandbox_tool.get_status()

        lines = [
            f"Mode: {'in-process (frozen)' if status.get('frozen') else 'subprocess + venv'}",
        ]
        if not status.get("frozen"):
            lines.append(f"Sandbox venv: {status.get('venv_path', 'N/A')}")
            lines.append(f"Venv exists: {status.get('venv_exists', False)}")
        lines.extend([
            f"Current session: {status['current_session_id'] or 'none'}",
            f"Total sessions: {status['total_sessions']}",
        ])

        if status['sessions']:
            lines.append("\nSessions:")
            for s in status['sessions']:
                alive = "alive" if s['is_alive'] else "dead"
                lines.append(f"  - {s['session_id']}: {alive}")

        return ToolResult(success=True, content="\n".join(lines))
