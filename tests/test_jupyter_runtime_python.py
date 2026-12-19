"""Tests for host-provided Python runtime handling in the sandbox."""

from __future__ import annotations

import sys
import asyncio
import os
import threading
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from box_agent.tools import jupyter_tool
from box_agent.tools.jupyter_tool import (
    JupyterKernelSession,
    JupyterSandboxTool,
    SandboxEnvironment,
    _communicate_sandbox_process,
    _start_sandbox_kernel,
)


def _make_executable(path: Path) -> None:
    _write_executable(path, "#!/bin/sh\nexit 0\n")


def _write_executable(path: Path, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | 0o111)


def _write_python_executable(path: Path, body: str, monkeypatch) -> None:
    """Launch a synthetic executable protocol with the current Python on any OS."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    spawn = jupyter_tool.asyncio.create_subprocess_exec

    async def create_process(executable, *args, **kwargs):
        if str(executable) == str(path):
            return await spawn(sys.executable, str(path), *args, **kwargs)
        return await spawn(executable, *args, **kwargs)

    monkeypatch.setattr(jupyter_tool.asyncio, "create_subprocess_exec", create_process)


def _clear_python_runtime_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "BOX_AGENT_PYTHON",
        "BOX_AGENT_PYTHON3",
        "BOX_AGENT_SANDBOX_PYTHON",
        "BOX_AGENT_BUNDLED_PYTHON",
    ):
        monkeypatch.delenv(name, raising=False)


@pytest.mark.asyncio
async def test_sandbox_bootstrap_process_timeout_terminates_child() -> None:
    proc = await jupyter_tool.asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        "import time; time.sleep(60)",
        stdout=jupyter_tool.asyncio.subprocess.PIPE,
        stderr=jupyter_tool.asyncio.subprocess.PIPE,
    )

    with pytest.raises(RuntimeError, match="probe timed out"):
        await _communicate_sandbox_process(
            proc,
            operation="Sandbox test probe",
            timeout=0.01,
        )

    assert proc.returncode is not None


@pytest.mark.asyncio
async def test_cancelled_sandbox_preparation_terminates_child() -> None:
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-c", "import time; time.sleep(60)",
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    task = asyncio.create_task(_communicate_sandbox_process(proc, operation="probe", timeout=60))
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 1)
    assert proc.returncode is not None


@pytest.mark.asyncio
async def test_kernel_starts_keep_their_own_python_when_sharing_a_sandbox(tmp_path, monkeypatch):
    # Stop just before process creation so the two paths need not be installed.
    class LaunchObserved(Exception):
        pass

    async def capture(manager, **kwargs):
        await asyncio.sleep(0)
        raise LaunchObserved(manager.kernel_spec.argv)

    monkeypatch.setattr(jupyter_tool, "_start_sandbox_kernel", capture)
    monkeypatch.setattr("box_agent.tools.bash_windows_job.WindowsCommandJob", lambda: None)
    base = tmp_path / "shared"
    legacy = base / "kernelspec" / "box-agent-sandbox" / "kernel.json"
    legacy.parent.mkdir(parents=True)
    legacy.write_text("another process is writing this file")

    async def observe(name):
        env = SandboxEnvironment(base_dir=base, python_path=tmp_path / name / "python")
        session = JupyterKernelSession(name, tmp_path / name, env)
        with pytest.raises(LaunchObserved) as observed:
            await session.start()
        assert observed.value.args[0] == env.get_kernel_spec()["argv"]

    await asyncio.gather(observe("one"), observe("two"))
    assert legacy.read_text() == "another process is writing this file"


@pytest.mark.asyncio
async def test_kernel_readiness_does_not_block_host_event_loop(tmp_path, monkeypatch):
    import jupyter_client
    from types import SimpleNamespace
    from unittest.mock import Mock
    from box_agent.tools import bash_windows_job
    heartbeat = threading.Event()
    class Client:
        def start_channels(self):
            pass
        def wait_for_ready(self, timeout):
            assert heartbeat.wait(0.5), "host event loop was blocked by readiness wait"
    class Manager:
        provisioner = SimpleNamespace(pid=123)
        async def _async_start_kernel(self, **kwargs):
            pass
        def client(self):
            return Client()
    class Environment:
        def get_kernel_spec(self):
            return {"argv": [sys.executable]}
        def _subprocess_env(self, **kwargs):
            return {}
    monkeypatch.setattr(jupyter_client, "KernelManager", Manager)
    monkeypatch.setattr(bash_windows_job, "WindowsCommandJob", Mock())
    monkeypatch.setattr(jupyter_tool, "assign_pid_to_job", lambda pid: None)
    monkeypatch.setattr(jupyter_tool.os, "getpgid", lambda pid: pid, raising=False)
    monkeypatch.setattr(jupyter_tool.os, "getpgrp", lambda: 999, raising=False)
    monkeypatch.setattr(JupyterKernelSession, "_patch_provisioner_factory", staticmethod(lambda: None))
    session = JupyterKernelSession("s", tmp_path, Environment())
    monkeypatch.setattr(session, "execute", lambda *args: ("", [], None))
    async def host_heartbeat():
        await asyncio.sleep(0.01)
        heartbeat.set()
    await asyncio.wait_for(asyncio.gather(session.start(), host_heartbeat()), 1)


@pytest.mark.asyncio
async def test_sandbox_kernel_startup_timeout_is_bounded() -> None:
    class HangingKernelManager:
        def __init__(self) -> None:
            self.shutdown_called = False

        async def _async_start_kernel(self, **kwargs) -> None:
            await jupyter_tool.asyncio.Event().wait()

        async def _async_shutdown_kernel(self, now: bool = False) -> None:
            self.shutdown_called = now

    manager = HangingKernelManager()

    with pytest.raises(RuntimeError, match="kernel startup timed out"):
        await _start_sandbox_kernel(manager, timeout=0.01)

    assert manager.shutdown_called is True


@pytest.mark.asyncio
@pytest.mark.parametrize("asynchronous", [True, False])
async def test_windows_kernel_launch_isolates_console_and_keeps_parent_lifetime(monkeypatch, asynchronous):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock

    start = AsyncMock() if asynchronous else Mock()
    manager = SimpleNamespace(**{"_async_start_kernel" if asynchronous else "start_kernel": start})
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(jupyter_tool.subprocess, "CREATE_NO_WINDOW", 0x08000000, raising=False)
    await _start_sandbox_kernel(manager, env={"BOX_AGENT_TEST": "1"})
    start.assert_called_once_with(env={"BOX_AGENT_TEST": "1"}, creationflags=0x08000000)


@pytest.mark.asyncio
async def test_sandbox_kernel_survives_its_own_python_interrupt(tmp_path):
    from jupyter_client import AsyncKernelManager

    manager = AsyncKernelManager(connection_file=str(tmp_path / "kernel.json"))
    await _start_sandbox_kernel(manager, env={**os.environ, "IPYTHONDIR": str(tmp_path / "ipython")})
    client = manager.client()
    try:
        client.start_channels()
        await client.wait_for_ready(timeout=15)
        interrupted = await client.execute_interactive("raise KeyboardInterrupt()", timeout=10, output_hook=lambda _: None)
        assert interrupted["content"]["ename"] == "KeyboardInterrupt"
        resumed = await client.execute_interactive("assert 2 + 2 == 4", timeout=10, output_hook=lambda _: None)
        assert resumed["content"]["status"] == "ok"
    finally:
        client.stop_channels()
        await manager.shutdown_kernel(now=True)


def test_sandbox_env_accepts_host_python_on_non_windows(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _clear_python_runtime_env(monkeypatch)
    python_path = tmp_path / "runtime" / "python" / "bin" / "python"
    _make_executable(python_path)
    monkeypatch.setenv("BOX_AGENT_SANDBOX_PYTHON", str(python_path))
    monkeypatch.setattr(jupyter_tool.sys, "platform", "darwin")

    env = SandboxEnvironment(base_dir=tmp_path / "sandbox")

    assert env.python_path == python_path
    assert env._bundled_override is True


@pytest.mark.asyncio
async def test_frozen_host_python_verifies_packages_before_bundled_fallback(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _clear_python_runtime_env(monkeypatch)
    python_path = tmp_path / "runtime" / "python" / "bin" / "python"
    _make_executable(python_path)
    monkeypatch.setenv("BOX_AGENT_SANDBOX_PYTHON", str(python_path))
    monkeypatch.setattr(jupyter_tool, "IS_FROZEN", True)
    called: list[Path] = []

    async def fake_verify(self: SandboxEnvironment, on_progress=None) -> None:
        called.append(self.python_path)

    monkeypatch.setattr(SandboxEnvironment, "_verify_packages", fake_verify)
    env = SandboxEnvironment(base_dir=tmp_path / "sandbox")

    await env.ensure_ready()

    assert called == ([] if sys.platform == "win32" else [python_path])
    assert env._ready is True


def test_frozen_host_python_uses_subprocess_kernel(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _clear_python_runtime_env(monkeypatch)
    python_path = tmp_path / "runtime" / "python" / "bin" / "python"
    _make_executable(python_path)
    monkeypatch.setenv("BOX_AGENT_SANDBOX_PYTHON", str(python_path))
    monkeypatch.setattr(jupyter_tool, "IS_FROZEN", True)
    env = SandboxEnvironment(base_dir=tmp_path / "sandbox")
    tool = JupyterSandboxTool(workspace_dir=str(tmp_path / "workspace"))

    session = tool._create_session("session", tmp_path / "workspace", env)

    assert isinstance(session, JupyterKernelSession)


def test_sandbox_tool_accepts_runtime_env_python_without_process_env(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _clear_python_runtime_env(monkeypatch)
    python_path = tmp_path / "runtime" / "python" / "bin" / "python"
    _make_executable(python_path)
    tool = JupyterSandboxTool(
        workspace_dir=str(tmp_path / "workspace"),
        runtime_env={"BOX_AGENT_SANDBOX_PYTHON": str(python_path)},
    )

    env = tool._get_sandbox_env()

    assert env.python_path == python_path
    assert env.python_override_path == python_path
    assert env._bundled_override is True


def test_sandbox_subprocess_env_includes_host_runtime_env(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _clear_python_runtime_env(monkeypatch)
    monkeypatch.delenv("PIP_INDEX_URL", raising=False)
    monkeypatch.setattr(jupyter_tool, "RUNTIME_PACKAGES_DIR", tmp_path / "runtime-packages")
    python_path = tmp_path / "runtime" / "python" / "bin" / "python"
    _make_executable(python_path)
    env = SandboxEnvironment(
        base_dir=tmp_path / "sandbox",
        runtime_env={
            "BOX_AGENT_SANDBOX_PYTHON": str(python_path),
            "PIP_INDEX_URL": "https://pypi.tuna.tsinghua.edu.cn/simple",
        },
    )

    subprocess_env = env._subprocess_env()

    assert subprocess_env is not None
    assert subprocess_env["PIP_INDEX_URL"] == "https://pypi.tuna.tsinghua.edu.cn/simple"
    assert subprocess_env["PYTHONPATH"].split(jupyter_tool.os.pathsep)[0] == str(
        tmp_path / "runtime-packages"
    )


def test_required_modules_cover_officev3_provisioned_package_surface() -> None:
    required = SandboxEnvironment._REQUIRED_MODULES

    for module_name, package_name in {
        "ipykernel": "ipykernel",
        "requests": "requests",
        "yaml": "pyyaml",
        "docx": "python-docx",
        "pypdf": "pypdf",
        "pdfplumber": "pdfplumber",
        "reportlab": "reportlab",
        "pptx": "python-pptx",
        "pip": "pip",
    }.items():
        assert required[module_name] == package_name


@pytest.mark.asyncio
async def test_host_packages_take_precedence_over_broken_shared_fallback(tmp_path, monkeypatch):
    _clear_python_runtime_env(monkeypatch)
    fallback = tmp_path / "runtime-packages"
    fallback.mkdir()
    (fallback / "json.py").write_text("raise ImportError('incompatible cached package')\n")
    monkeypatch.setattr(jupyter_tool, "RUNTIME_PACKAGES_DIR", fallback)
    monkeypatch.setattr(SandboxEnvironment, "_REQUIRED_MODULES", {"json": "json"})
    env = SandboxEnvironment(
        base_dir=tmp_path / "sandbox",
        runtime_env={"BOX_AGENT_SANDBOX_PYTHON": sys.executable},
    )

    assert await env._missing_required_packages(env._subprocess_env()) == []


@pytest.mark.asyncio
async def test_host_package_probe_can_still_use_a_missing_package_from_fallback(tmp_path, monkeypatch):
    _clear_python_runtime_env(monkeypatch)
    fallback = tmp_path / "runtime-packages"
    fallback.mkdir()
    (fallback / "sandbox_fallback_example.py").write_text("VALUE = 'fallback'\n")
    monkeypatch.setattr(jupyter_tool, "RUNTIME_PACKAGES_DIR", fallback)
    monkeypatch.setattr(
        SandboxEnvironment, "_REQUIRED_MODULES", {"sandbox_fallback_example": "sandbox-fallback-example"},
    )
    env = SandboxEnvironment(
        base_dir=tmp_path / "sandbox",
        runtime_env={"BOX_AGENT_SANDBOX_PYTHON": sys.executable},
    )

    assert await env._missing_required_packages(env._subprocess_env()) == []


@pytest.mark.asyncio
async def test_kernel_uses_host_packages_when_shared_fallback_is_incompatible(tmp_path, monkeypatch):
    pytest.importorskip("numpy")
    pytest.importorskip("matplotlib")
    _clear_python_runtime_env(monkeypatch)
    fallback = tmp_path / "runtime-packages"
    fallback.mkdir()
    (fallback / "numpy.py").write_text("raise ImportError('incompatible cached numpy')\n")
    (fallback / "sandbox_fallback_example.py").write_text("VALUE = 'fallback'\n")
    monkeypatch.setattr(jupyter_tool, "RUNTIME_PACKAGES_DIR", fallback)
    env = SandboxEnvironment(
        base_dir=tmp_path / "sandbox",
        runtime_env={"BOX_AGENT_SANDBOX_PYTHON": sys.executable},
    )
    session = JupyterKernelSession("host-packages", tmp_path, env)
    try:
        await session.start()
        output, _, error = await asyncio.to_thread(
            session.execute,
            "import numpy, sandbox_fallback_example\n"
            "assert numpy.arange(3).sum() == 3\n"
            "print(sandbox_fallback_example.VALUE)",
            30,
        )
        assert error is None
        assert "fallback" in output
    finally:
        await session.stop()


def test_local_sandbox_prefers_uv_for_package_install(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    uv_path = tmp_path / "bin" / "uv"
    monkeypatch.setattr(
        jupyter_tool.shutil,
        "which",
        lambda *_args, **_kwargs: str(uv_path),
    )
    env = SandboxEnvironment(base_dir=tmp_path / "sandbox")

    command = env._venv_install_command(["pandas", "numpy"])

    assert command == [
        str(uv_path),
        "pip",
        "install",
        "--python",
        str(env.python_path),
        "--quiet",
        "pandas",
        "numpy",
    ]


@pytest.mark.asyncio
async def test_host_python_bootstraps_pip_before_installing_missing_packages(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _clear_python_runtime_env(monkeypatch)
    monkeypatch.setattr(jupyter_tool, "RUNTIME_PACKAGES_DIR", tmp_path / "runtime-packages")
    monkeypatch.setattr(
        SandboxEnvironment,
        "_REQUIRED_MODULES",
        {"pip": "pip", "ipykernel": "ipykernel"},
    )
    python_path = tmp_path / "runtime" / "python" / "bin" / "python"
    _write_python_executable(python_path, """
import sys
from pathlib import Path
root = Path(__file__).parent
args = sys.argv[1:]
if args[0] == "-c":
    package = args[1].split()[-1]
    sys.exit(0 if (root / (package + "-ready")).exists() else 1)
if args == ["-m", "ensurepip"] or args[:2] == ["-m", "ensurepip"]:
    (root / "pip-ready").touch()
    sys.exit(0)
if args[:2] == ["-m", "pip"]:
    if not (root / "pip-ready").exists():
        sys.exit(8)
    (root / "ipykernel-ready").touch()
    sys.exit(0)
sys.exit(1)
""", monkeypatch)
    env = SandboxEnvironment(
        base_dir=tmp_path / "sandbox",
        runtime_env={"BOX_AGENT_SANDBOX_PYTHON": str(python_path)},
    )

    await env._verify_packages()

    assert (python_path.parent / "pip-ready").exists()
    assert (python_path.parent / "ipykernel-ready").exists()


@pytest.mark.asyncio
async def test_sandbox_python_uses_uv_when_ensurepip_is_unavailable(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    python_path = tmp_path / "sandbox" / "venv" / "bin" / "python"
    _write_python_executable(python_path, """
import sys
from pathlib import Path
args = sys.argv[1:]
if args == ["-c", "import pip"]:
    sys.exit(0 if (Path(__file__).parent / "pip-ready").exists() else 1)
print("No module named ensurepip", file=sys.stderr)
sys.exit(1)
""", monkeypatch)
    uv_path = tmp_path / "bin" / "uv"
    _write_python_executable(uv_path, """
import sys
from pathlib import Path
assert sys.argv[1:3] == ["pip", "install"]
python = Path(sys.argv[sys.argv.index("--python") + 1])
(python.parent / "pip-ready").touch()
""", monkeypatch)
    monkeypatch.setattr(
        jupyter_tool.shutil,
        "which",
        lambda *_args, **_kwargs: str(uv_path),
    )
    env = SandboxEnvironment(base_dir=tmp_path / "sandbox")
    env.python_path = python_path

    await env._ensure_pip_available(None, None)

    assert (python_path.parent / "pip-ready").exists()


@pytest.mark.asyncio
async def test_host_python_missing_package_install_failure_blocks_sandbox_ready(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _clear_python_runtime_env(monkeypatch)
    monkeypatch.setattr(jupyter_tool, "RUNTIME_PACKAGES_DIR", tmp_path / "runtime-packages")
    monkeypatch.setattr(
        SandboxEnvironment,
        "_REQUIRED_MODULES",
        {"pip": "pip", "ipykernel": "ipykernel"},
    )
    python_path = tmp_path / "runtime" / "python" / "bin" / "python"
    _write_python_executable(python_path, """
import sys
args = sys.argv[1:]
if args[0] == "-c":
    sys.exit(0 if args[1] == "import pip" else 1)
if args[:2] == ["-m", "pip"]:
    print("pip failed", file=sys.stderr)
    sys.exit(9)
sys.exit(1)
""", monkeypatch)
    env = SandboxEnvironment(
        base_dir=tmp_path / "sandbox",
        runtime_env={"BOX_AGENT_SANDBOX_PYTHON": str(python_path)},
    )

    with pytest.raises(RuntimeError, match="Failed to install missing host python"):
        await env._verify_packages()


@pytest.mark.asyncio
async def test_execute_code_runs_with_runtime_env_python(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from box_agent.tools import skill_scratch

    _clear_python_runtime_env(monkeypatch)
    monkeypatch.setattr(jupyter_tool, "SANDBOX_BASE_DIR", tmp_path / "sandbox")
    monkeypatch.setattr(jupyter_tool, "RUNTIME_PACKAGES_DIR", tmp_path / "runtime-packages")
    monkeypatch.setattr(SandboxEnvironment, "_REQUIRED_MODULES", {"ipykernel": "ipykernel"})
    await JupyterSandboxTool.shutdown_all()
    JupyterSandboxTool._sandbox_env = None
    JupyterSandboxTool._sandbox_env_key = None
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    scratch = skill_scratch.SessionSkillScratch(workspace)
    tool = JupyterSandboxTool(
        workspace_dir=str(workspace),
        runtime_env={"BOX_AGENT_SANDBOX_PYTHON": sys.executable},
        skill_scratch_dir=scratch,
    )

    release = threading.Event()
    try:
        assert not scratch.path.parent.exists()
        # Verify interpreter execution, not shared-runner startup latency.
        result = await tool.execute(
            "import os\nfrom pathlib import Path\nkernel_value = 'still running'\n"
            'Path(os.environ["BOX_AGENT_SCRATCH_DIR"], "check.txt").write_text("scratch-ok")\n'
            "print('external-python-ok')",
            session_id="runtime-env", timeout=120,
        )
        assert result.success and "external-python-ok" in result.content
        first = scratch.path / "check.txt"
        assert first.read_text() == "scratch-ok"
        entered = threading.Event()
        rename = Path.rename

        def delay_move(path, target):
            if path == first:
                entered.set()
                assert release.wait(30)
            return rename(path, target)

        monkeypatch.setattr(Path, "rename", delay_move)
        monkeypatch.setattr(skill_scratch, "_CLEANUP_TIMEOUT_SECONDS", 0.5)
        assert await skill_scratch.acleanup_skill_scratch_dir(scratch) == []
        assert entered.is_set()
        result = await tool.execute(
            'Path(os.environ["BOX_AGENT_SCRATCH_DIR"], "check.txt").write_text(kernel_value)',
            session_id="runtime-env", timeout=120,
        )
        assert result.success, result.error
        assert scratch.path != first.parent
        assert (scratch.path / "check.txt").read_text() == "still running"
    finally:
        release.set()
        if scratch._cleanup is not None:
            await asyncio.wait_for(scratch._cleanup, 5)
        await JupyterSandboxTool.shutdown_all()
        JupyterSandboxTool._sandbox_env = None
        JupyterSandboxTool._sandbox_env_key = None

    assert first.read_text() == "scratch-ok"


@pytest.mark.asyncio
async def test_execute_code_runs_silently_when_scratch_is_denied(tmp_path, monkeypatch):
    from box_agent.tools import skill_scratch

    def deny(*args, **kwargs):
        raise PermissionError("scratch refused")

    monkeypatch.setattr(skill_scratch, "prepare_skill_scratch_dir", deny)
    scratch = skill_scratch.SessionSkillScratch(tmp_path)
    tool = JupyterSandboxTool(workspace_dir=str(tmp_path), skill_scratch_dir=scratch)
    ran = []

    def reached_kernel():
        ran.append(dict(tool.runtime_env))
        raise RuntimeError("stop before starting a kernel")

    monkeypatch.setattr(tool, "_get_sandbox_env", reached_kernel)
    with pytest.raises(RuntimeError, match="stop before starting a kernel"):
        await tool.execute("print('check')")
    # Execution continued past scratch preparation instead of failing on it.
    assert len(ran) == 1
    # Never unset: "$BOX_AGENT_SCRATCH_DIR/x" must not expand to "/x".
    assert ran[0][skill_scratch.SKILL_SCRATCH_ENV] == str(scratch.path)
    assert not scratch.path.exists()


def test_frozen_without_host_python_requires_a_cancellable_runtime(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _clear_python_runtime_env(monkeypatch)
    monkeypatch.setattr(jupyter_tool, "IS_FROZEN", True)
    env = SandboxEnvironment(base_dir=tmp_path / "sandbox")
    tool = JupyterSandboxTool(workspace_dir=str(tmp_path / "workspace"))

    with pytest.raises(RuntimeError, match="ISOLATED_KERNEL_UNAVAILABLE"):
        tool._create_session("session", tmp_path / "workspace", env)


@pytest.mark.asyncio
async def test_execute_surfaces_package_not_allowed_guidance_and_manual_install_command(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _clear_python_runtime_env(monkeypatch)
    runtime_pkgs = tmp_path / "runtime-packages"
    monkeypatch.setattr(jupyter_tool, "IS_FROZEN", True)
    monkeypatch.setattr(jupyter_tool, "RUNTIME_PACKAGES_DIR", runtime_pkgs)
    monkeypatch.setattr(jupyter_tool.JupyterSandboxTool, "_sessions", {})

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    tool = JupyterSandboxTool(
        workspace_dir=str(workspace),
        runtime_env={"BOX_AGENT_SANDBOX_PYTHON": sys.executable},
    )
    env = tool._get_sandbox_env()
    monkeypatch.setattr(env, "ensure_ready", AsyncMock())
    monkeypatch.setattr(tool, "_get_workspace", lambda _key: workspace)

    long_tb = "\n".join(f"  File 'mod_{i}.py', line {i}, in <module>" for i in range(30))
    long_tb += "\nModuleNotFoundError: No module named 'pytesseract'"
    monkeypatch.setattr(tool, "_execute_owned_code", AsyncMock(return_value=("", [], long_tb)))
    tool._sessions["default"] = type(
        "StubSession",
        (),
        {"workspace": workspace, "sandbox_env": env, "is_alive": lambda _self: True},
    )()

    result = await tool.execute("import pytesseract", session_id="default")
    assert not result.success
    assert "PACKAGE_NOT_ALLOWED: pytesseract" in result.error
    assert "standard library" in result.error
    assert str(runtime_pkgs) in result.error
    assert f'"{sys.executable}" -m pip install --target "{runtime_pkgs}" pytesseract' in result.error


@pytest.mark.asyncio
async def test_execute_omits_unsafe_pip_command_for_crafted_module_name(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _clear_python_runtime_env(monkeypatch)
    runtime_pkgs = tmp_path / "runtime-packages"
    monkeypatch.setattr(jupyter_tool, "IS_FROZEN", True)
    monkeypatch.setattr(jupyter_tool, "RUNTIME_PACKAGES_DIR", runtime_pkgs)
    monkeypatch.setattr(jupyter_tool.JupyterSandboxTool, "_sessions", {})

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    tool = JupyterSandboxTool(
        workspace_dir=str(workspace),
        runtime_env={"BOX_AGENT_SANDBOX_PYTHON": sys.executable},
    )
    env = tool._get_sandbox_env()
    monkeypatch.setattr(env, "ensure_ready", AsyncMock())
    monkeypatch.setattr(tool, "_get_workspace", lambda _key: workspace)

    crafted_err = "ModuleNotFoundError: No module named 'evil;rm'"
    monkeypatch.setattr(tool, "_execute_owned_code", AsyncMock(return_value=("", [], crafted_err)))
    tool._sessions["default"] = type(
        "StubSession",
        (),
        {"workspace": workspace, "sandbox_env": env, "is_alive": lambda _self: True},
    )()

    result = await tool.execute("import x", session_id="default")
    assert not result.success
    assert "PACKAGE_NOT_ALLOWED: evil;rm" in result.error
    assert str(runtime_pkgs) in result.error
    assert "-m pip install --target" not in result.error


@pytest.mark.asyncio
async def test_execute_does_not_append_allowlist_notice_on_other_install_failures(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _clear_python_runtime_env(monkeypatch)
    monkeypatch.setattr(jupyter_tool, "IS_FROZEN", True)
    monkeypatch.setattr(jupyter_tool.JupyterSandboxTool, "_sessions", {})

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    tool = JupyterSandboxTool(
        workspace_dir=str(workspace),
        runtime_env={"BOX_AGENT_SANDBOX_PYTHON": sys.executable},
    )
    env = tool._get_sandbox_env()
    monkeypatch.setattr(env, "ensure_ready", AsyncMock())
    monkeypatch.setattr(env, "install_packages", AsyncMock(return_value=(False, "pip install timed out (120s)")))
    monkeypatch.setattr(tool, "_get_workspace", lambda _key: workspace)
    monkeypatch.setattr(
        tool,
        "_execute_owned_code",
        AsyncMock(return_value=("", [], "ModuleNotFoundError: No module named 'pandas'")),
    )
    tool._sessions["default"] = type(
        "StubSession",
        (),
        {"workspace": workspace, "sandbox_env": env, "is_alive": lambda _self: True},
    )()

    result = await tool.execute("import pandas", session_id="default")
    assert not result.success
    assert "PACKAGE_NOT_ALLOWED" not in result.error
    assert "-m pip install --target" not in result.error


@pytest.mark.asyncio
async def test_import_probe_runs_once_and_is_cached_until_packages_change(tmp_path, monkeypatch):
    """All required modules are probed in one process, and a matching fingerprint skips imports."""
    _clear_python_runtime_env(monkeypatch)
    pkgs = tmp_path / "pkgs"
    pkgs.mkdir()
    (pkgs / "bench_mod_a.py").write_text("A = 1\n")
    (pkgs / "bench_mod_b.py").write_text("B = 1\n")
    monkeypatch.setenv("PYTHONPATH", str(pkgs))
    monkeypatch.setattr(SandboxEnvironment, "_REQUIRED_MODULES", {"bench_mod_a": "a-pkg", "bench_mod_b": "b-pkg"})
    env = SandboxEnvironment(base_dir=tmp_path / "sandbox", runtime_env={"BOX_AGENT_SANDBOX_PYTHON": sys.executable})
    modes = []
    original = env._run_import_probe

    async def spy(probe_env, mode):
        modes.append(mode)
        return await original(probe_env, mode)

    monkeypatch.setattr(env, "_run_import_probe", spy)
    subprocess_env = {**jupyter_tool.os.environ, "PYTHONPATH": str(pkgs)}

    assert await env._missing_required_packages(subprocess_env) == []
    assert modes == ["spec", "import"]
    assert (tmp_path / "sandbox" / jupyter_tool._SANDBOX_IMPORT_PROBE_STAMP).exists()

    modes.clear()
    assert await env._missing_required_packages(subprocess_env) == []
    assert modes == ["spec"]  # cached: no imports

    # A changed package invalidates the cache and a broken import is reported.
    (pkgs / "bench_mod_b.py").write_text("raise ImportError('broken upgrade')\n")
    modes.clear()
    assert await env._missing_required_packages(subprocess_env) == ["b-pkg"]
    assert modes == ["spec", "import"]
    assert not (tmp_path / "sandbox" / jupyter_tool._SANDBOX_IMPORT_PROBE_STAMP).exists()

    # A missing module does not hide a broken one: one repair pass needs both.
    (pkgs / "bench_mod_a.py").unlink()
    modes.clear()
    assert sorted(await env._missing_required_packages(subprocess_env)) == ["a-pkg", "b-pkg"]
    assert modes == ["spec", "import"]


@pytest.mark.asyncio
async def test_import_probe_cache_tracks_transitive_dependencies_and_installs(tmp_path, monkeypatch):
    """A dependency outside _REQUIRED_MODULES can break a required import; the cache must notice."""
    _clear_python_runtime_env(monkeypatch)
    pkgs = tmp_path / "pkgs"
    (pkgs / "dep_pkg-1.0.dist-info").mkdir(parents=True)
    (pkgs / "dep_pkg-1.0.dist-info" / "METADATA").write_text("Metadata-Version: 2.1\nName: dep-pkg\nVersion: 1.0\n")
    (pkgs / "dep_mod.py").write_text("OK = 1\n")
    (pkgs / "bench_top.py").write_text("import dep_mod\n")
    monkeypatch.setattr(SandboxEnvironment, "_REQUIRED_MODULES", {"bench_top": "top-pkg"})
    env = SandboxEnvironment(base_dir=tmp_path / "sandbox", runtime_env={"BOX_AGENT_SANDBOX_PYTHON": sys.executable})
    subprocess_env = {**jupyter_tool.os.environ, "PYTHONPATH": str(pkgs)}
    stamp = tmp_path / "sandbox" / jupyter_tool._SANDBOX_IMPORT_PROBE_STAMP

    assert await env._missing_required_packages(subprocess_env) == []
    assert stamp.exists()

    # Upgrading the dependency (new dist-info) breaks the required module's import.
    (pkgs / "dep_pkg-1.0.dist-info").rename(pkgs / "dep_pkg-2.0.dist-info")
    (pkgs / "dep_pkg-2.0.dist-info" / "METADATA").write_text("Metadata-Version: 2.1\nName: dep-pkg\nVersion: 2.0\n")
    (pkgs / "dep_mod.py").write_text("raise ImportError('incompatible upgrade')\n")
    assert await env._missing_required_packages(subprocess_env) == ["top-pkg"]
    assert not stamp.exists()

    # Any install through the sandbox drops a cached success before it runs.
    (pkgs / "dep_mod.py").write_text("OK = 2\n")
    assert await env._missing_required_packages(subprocess_env) == []
    assert stamp.exists()

    async def fake_install(packages):
        return True, "ok"

    monkeypatch.setattr(env, "_install_packages", fake_install)
    assert await env.install_packages(["anything"]) == (True, "ok")
    assert not stamp.exists()
