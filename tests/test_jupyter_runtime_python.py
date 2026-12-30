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
    ExecutionStatus,
    KernelResult,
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
    monkeypatch.setattr(session, "execute", lambda *args: KernelResult(ExecutionStatus.COMPLETED, "", []))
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
    start.assert_called_once_with(
        env={"BOX_AGENT_TEST": "1"}, stdout=jupyter_tool.subprocess.DEVNULL, creationflags=0x08000000,
    )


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
        result = await asyncio.to_thread(
            session.execute,
            "import numpy, sandbox_fallback_example\n"
            "assert numpy.arange(3).sum() == 3\n"
            "print(sandbox_fallback_example.VALUE)",
            30,
        )
        assert result.error is None
        assert "fallback" in result.output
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
@pytest.mark.parametrize("standalone", [False, True])
async def test_sandbox_python_uses_uv_when_ensurepip_is_unavailable(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    standalone: bool,
) -> None:
    python_path = tmp_path / "sandbox" / "venv" / "bin" / "python"
    monkeypatch.setenv("EXPECT_STANDALONE", str(int(standalone)))
    _write_python_executable(python_path, """
import os, sys
from pathlib import Path
args = sys.argv[1:]
if os.environ["EXPECT_STANDALONE"] == "1":
    assert args.pop(0) == "-I"
if args == ["-c", "import pip"]:
    sys.exit(0 if (Path(__file__).parent / "pip-ready").exists() else 1)
print("No module named ensurepip", file=sys.stderr)
sys.exit(1)
""", monkeypatch)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    uv_path = tmp_path / ".local" / "bin" / ("uv.exe" if os.name == "nt" else "uv")
    _write_python_executable(uv_path, """
import os, sys
from pathlib import Path
if os.environ["EXPECT_STANDALONE"] == "1":
    assert sys.argv.pop(1) == "--no-config"
assert sys.argv[1:3] == ["pip", "install"]
python = Path(sys.argv[sys.argv.index("--python") + 1])
(python.parent / "pip-ready").touch()
""", monkeypatch)
    uv_path.chmod(uv_path.stat().st_mode | 0o111)
    monkeypatch.setattr(
        jupyter_tool.shutil,
        "which",
        lambda *_args, **_kwargs: None if standalone else str(uv_path),
    )
    env = SandboxEnvironment(base_dir=tmp_path / "sandbox", standalone=standalone)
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
async def test_import_probe_uses_one_process_and_reports_missing_and_broken_together(tmp_path, monkeypatch):
    """All required modules are imported in one process, on every call, with no cache."""
    _clear_python_runtime_env(monkeypatch)
    pkgs = tmp_path / "pkgs"
    pkgs.mkdir()
    (pkgs / "bench_mod_a.py").write_text("A = 1\n")
    (pkgs / "bench_mod_b.py").write_text("B = 1\n")
    monkeypatch.setattr(
        SandboxEnvironment, "_REQUIRED_MODULES",
        {"bench_mod_a": "a-pkg", "bench_mod_b": "b-pkg", "bench_mod_absent": "absent-pkg"},
    )
    env = SandboxEnvironment(base_dir=tmp_path / "sandbox", runtime_env={"BOX_AGENT_SANDBOX_PYTHON": sys.executable})
    spawned = []
    original = jupyter_tool._create_sandbox_process

    async def spy(*args, **kwargs):
        spawned.append(args)
        return await original(*args, **kwargs)

    monkeypatch.setattr(jupyter_tool, "_create_sandbox_process", spy)
    subprocess_env = {**jupyter_tool.os.environ, "PYTHONPATH": str(pkgs)}

    assert await env._missing_required_packages(subprocess_env) == ["absent-pkg"]
    assert len(spawned) == 1

    # A missing module does not hide a broken one, and nothing is reused from
    # the earlier successful imports: the change is seen on the next call.
    (pkgs / "bench_mod_b.py").write_text("raise ImportError('broken upgrade')\n")
    assert sorted(await env._missing_required_packages(subprocess_env)) == ["absent-pkg", "b-pkg"]
    assert len(spawned) == 2
    assert not list((tmp_path / "sandbox").glob(".import-probe*"))


@pytest.mark.parametrize("module", ["pandas", "pytesseract", "evil;rm"])
@pytest.mark.parametrize("frozen", [False, True])
async def test_missing_module_never_installs_or_replays_a_partially_executed_cell(tmp_path, monkeypatch, module, frozen):
    from types import SimpleNamespace

    monkeypatch.setattr(jupyter_tool, "IS_FROZEN", frozen)
    tool = JupyterSandboxTool(workspace_dir=str(tmp_path), process_owner_id="once")
    env = tool._get_sandbox_env()
    monkeypatch.setattr(env, "ensure_ready", AsyncMock())
    installer = AsyncMock(return_value=(True, "installed"))
    monkeypatch.setattr(env, "install_packages", installer)
    calls = []
    error = f"ModuleNotFoundError: No module named '{module}'"

    def execute(code, timeout):
        calls.append(code)
        return KernelResult(ExecutionStatus.FAILED, "first write", [], error)

    session = SimpleNamespace(workspace=tmp_path, sandbox_env=env, is_alive=lambda: True, execute=execute)
    monkeypatch.setattr(tool, "_sessions", {tool._session_key("data"): session})
    result = await tool.invoke({"code": "import pandas", "session_id": "data"})
    assert calls == ["import pandas"]
    installer.assert_not_called()
    assert not result.success and result.content == "first write"
    assert result.error == error


@pytest.mark.asyncio
async def test_warm_kernel_serializes_calls_and_isolates_local_owners(tmp_path, monkeypatch):
    import asyncio

    runtime_env = {"BOX_AGENT_SANDBOX_PYTHON": sys.executable}
    tool = JupyterSandboxTool(workspace_dir=str(tmp_path), runtime_env=runtime_env)
    peer = JupyterSandboxTool(workspace_dir=str(tmp_path), runtime_env=runtime_env)
    probe = AsyncMock()
    monkeypatch.setattr(SandboxEnvironment, "_verify_packages", probe)
    try:
        setup = await tool.execute("values = []", session_id="analysis")
        assert setup.success, setup.error
        tool.runtime_preparer = AsyncMock(side_effect=RuntimeError("offline"))
        first, second = await asyncio.gather(
            tool.execute("import time; time.sleep(.1); values.append(1); print(values)"),
            tool.execute("values.append(2); print(values)"),
        )
        assert first.content == "[1]" and second.content == "[1, 2]"
        tool.runtime_preparer.assert_not_called()
        isolated = await peer.execute("'values' in globals()", session_id="analysis")
        assert isolated.content == "False"
        assert tool.get_status()["total_sessions"] == peer.get_status()["total_sessions"] == 1
        await peer.shutdown_owned_sessions()
        assert (await tool.execute("sum(values)")).content == "3"
        probe.assert_not_called()
    finally:
        await JupyterSandboxTool.shutdown_all()


@pytest.mark.asyncio
async def test_cold_execution_does_not_provision_a_missing_standalone_sandbox(tmp_path, monkeypatch):
    _clear_python_runtime_env(monkeypatch)
    monkeypatch.setattr(jupyter_tool, "IS_FROZEN", False)
    env = SandboxEnvironment(base_dir=tmp_path / "sandbox")
    provision = AsyncMock(side_effect=AssertionError("implicit installation"))
    monkeypatch.setattr(env, "_create_venv", provision)
    tool = JupyterSandboxTool(workspace_dir=str(tmp_path))
    monkeypatch.setattr(tool, "_get_sandbox_env", lambda: env)
    result = await tool.execute("2 + 2")
    assert not result.success and "RUNTIME_NOT_READY" in result.error
    assert not tool.has_live_kernel
    provision.assert_not_called()


@pytest.mark.asyncio
async def test_standalone_preparation_is_atomic_offline_and_reusable(tmp_path, monkeypatch):
    _clear_python_runtime_env(monkeypatch)
    root = tmp_path / "standalone with spaces"
    monkeypatch.setattr(jupyter_tool, "standalone_python_candidates", lambda: [tmp_path / "missing", Path(sys.executable)])
    monkeypatch.setenv("PYTHONPATH", str(tmp_path))
    (tmp_path / "ipykernel_launcher.py").write_text("raise RuntimeError('untrusted import')")
    installer = AsyncMock(side_effect=AssertionError("implicit package installation"))
    monkeypatch.setattr(SandboxEnvironment, "_install_defaults", installer)
    first, second = (SandboxEnvironment(root, standalone=True) for _ in range(2))
    await asyncio.gather(first.ensure_ready(provision=False), second.ensure_ready(provision=False))
    assert first.python_path == second.python_path and first.python_path.is_file()
    assert list(root.iterdir()) == [first.venv_dir]
    assert "-I" in first.get_kernel_spec()["argv"]
    assert "PYTHONPATH" not in first._subprocess_env(for_kernel=True)
    monkeypatch.setattr(jupyter_tool, "standalone_python_candidates", lambda: pytest.fail("rediscovered Python"))
    third = SandboxEnvironment(root, standalone=True)
    await third.ensure_ready(provision=False)
    assert third.python_path == first.python_path
    installer.assert_not_called()


def test_frozen_standalone_kernel_requires_the_session_to_opt_in(tmp_path, monkeypatch):
    _clear_python_runtime_env(monkeypatch)
    monkeypatch.setattr(jupyter_tool, "IS_FROZEN", True)
    env = SandboxEnvironment(tmp_path, standalone=True)
    tool = JupyterSandboxTool()
    with pytest.raises(RuntimeError, match="ISOLATED_KERNEL_UNAVAILABLE"):
        tool._create_session("managed", tmp_path, env)
    tool.auto_prepare_python = True
    assert isinstance(tool._create_session("standalone", tmp_path, env), JupyterKernelSession)


@pytest.mark.asyncio
async def test_first_explicit_install_targets_only_the_standalone_venv(tmp_path, monkeypatch):
    _clear_python_runtime_env(monkeypatch)
    monkeypatch.setattr(jupyter_tool, "SANDBOX_BASE_DIR", tmp_path)
    monkeypatch.setattr(jupyter_tool, "standalone_python_candidates", lambda: [Path(sys.executable)])
    tool = JupyterSandboxTool()
    tool.auto_prepare_python = True
    installed = []

    async def install(env, packages):
        assert env.standalone and env.is_created
        assert env.venv_dir == tmp_path / "standalone" / "venv"
        installed.append(packages)
        return True, ""

    monkeypatch.setattr(SandboxEnvironment, "install_packages", install)
    result = await jupyter_tool.InstallPythonPackagesTool(tool).execute(["example"])
    assert result.success and installed == [["example"]]


@pytest.mark.asyncio
async def test_standalone_skips_broken_kernel_and_recovers_without_replacing_live_files(tmp_path, monkeypatch):
    import venv

    _clear_python_runtime_env(monkeypatch)
    broken = SandboxEnvironment(tmp_path / "broken")
    venv.EnvBuilder(with_pip=False, symlinks=os.name != "nt").create(broken.venv_dir)
    launcher = next(broken.venv_dir.rglob("site-packages")) / "ipykernel_launcher.py"
    launcher.write_text("if __name__ == '__main__': import ipykernel.kernelapp")
    monkeypatch.setattr(jupyter_tool, "standalone_python_candidates", lambda: [broken.python_path, Path(sys.executable)])
    for root in (tmp_path / "fresh", broken.base_dir):
        env = SandboxEnvironment(root, standalone=True)
        await env.ensure_ready(provision=False)
        check = await jupyter_tool.probe_python(str(env.python_path), ["ipykernel.kernelapp"], isolated=True)
        assert check["status"] == "ready"
        assert env.venv_dir != broken.venv_dir
        with monkeypatch.context() as patch:
            patch.setattr(jupyter_tool, "standalone_python_candidates", lambda: pytest.fail("unexpected rebuild"))
            reused = SandboxEnvironment(root, standalone=True)
            await reused.ensure_ready(provision=False)
            assert reused.python_path == env.python_path
    assert launcher.read_text() == "if __name__ == '__main__': import ipykernel.kernelapp"
    if os.name != "nt":
        alias = tmp_path / "alias"
        alias.symlink_to(broken.base_dir, target_is_directory=True)
        via_alias = SandboxEnvironment(alias, standalone=True)
        await via_alias.ensure_ready(provision=False)
        assert via_alias.venv_dir.samefile(env.venv_dir)


def test_standalone_installer_retains_mirror_and_proxy_but_not_install_destinations(tmp_path, monkeypatch):
    _clear_python_runtime_env(monkeypatch)
    settings = {"PIP_INDEX_URL": "https://mirror.invalid/simple", "HTTPS_PROXY": "http://proxy.invalid"}
    env = SandboxEnvironment(tmp_path, runtime_env=settings, standalone=True)
    for name in ("PIP_PREFIX", "PIP_ROOT", "PIP_PYTHON", "PIP_USER", "UV_TARGET", "UV_PREFIX"):
        monkeypatch.setenv(name, "external")
    install = env._standalone_install_env()
    assert settings.items() <= install.items()
    assert install["PIP_CONFIG_FILE"] == os.devnull
    assert not {"PIP_PREFIX", "PIP_ROOT", "PIP_PYTHON", "PIP_USER", "UV_TARGET", "UV_PREFIX"} & install.keys()


@pytest.mark.asyncio
@pytest.mark.parametrize("frozen", [False, True])
async def test_standalone_explicit_install_bootstraps_missing_pip_offline(tmp_path, monkeypatch, frozen):
    import venv
    import zipfile

    _clear_python_runtime_env(monkeypatch)
    monkeypatch.setattr(jupyter_tool, "SANDBOX_BASE_DIR", tmp_path / "sandbox")
    monkeypatch.setattr(jupyter_tool, "IS_FROZEN", frozen)
    # A minimal candidate supplies the kernel entry point but no site-wide pip.
    seed = SandboxEnvironment(tmp_path / "中文 'seed'")
    venv.EnvBuilder(with_pip=False, symlinks=os.name != "nt").create(seed.venv_dir)
    packages = next(seed.venv_dir.rglob("site-packages"))
    (packages / "ipykernel_launcher.py").touch()
    (packages / "ipykernel").mkdir()
    (packages / "ipykernel" / "kernelapp.py").touch()
    monkeypatch.setattr(jupyter_tool, "standalone_python_candidates", lambda: [seed.python_path])
    monkeypatch.setenv("PIP_NO_INDEX", "1")
    outside = tmp_path / "outside"
    config = tmp_path / "pip.conf"
    config.write_text(f"[install]\ntarget = {outside}\n")
    monkeypatch.setenv("PIP_CONFIG_FILE", str(config))
    if frozen:
        monkeypatch.setenv("PIP_TARGET", str(outside))
    monkeypatch.setenv("PIP_FIND_LINKS", str(tmp_path))
    with zipfile.ZipFile(tmp_path / "tabulate-0.1-py3-none-any.whl", "w") as wheel:
        wheel.writestr("tabulate.py", "marker = 42\n")
        wheel.writestr("tabulate-0.1.dist-info/METADATA", "Metadata-Version: 2.1\nName: tabulate\nVersion: 0.1\n")
        wheel.writestr("tabulate-0.1.dist-info/WHEEL", "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n")
        wheel.writestr("tabulate-0.1.dist-info/RECORD", "")

    tool = JupyterSandboxTool()
    tool.auto_prepare_python = True
    env = tool._get_sandbox_env()
    await env.ensure_ready(provision=False)
    pth = next(env.venv_dir.rglob("box-agent.pth")).read_bytes()
    # Older Python reads .pth using the locale even when the source path is Unicode.
    assert pth.decode("gbk") == pth.decode("utf-8") == pth.decode("ascii")
    initial = await jupyter_tool.probe_python(str(env.python_path), ["pip"], isolated=True)
    assert initial["missing_modules"] == ["pip"]
    installer = jupyter_tool.InstallPythonPackagesTool(tool)
    if frozen:
        denied = await installer.execute(["not-allowed"])
        assert not denied.success and "PACKAGE_NOT_ALLOWED" in denied.error
        assert not list(env.venv_dir.rglob("pip/__init__.py"))
    else:
        with monkeypatch.context() as patch:
            patch.setattr(SandboxEnvironment, "_ensure_pip_available", AsyncMock(side_effect=RuntimeError("failed")))
            failed = await installer.execute(["tabulate"])
            assert not failed.success and "PIP_UNAVAILABLE" in failed.error
    result = await installer.execute(["tabulate"])
    assert result.success, result.error
    installed = await jupyter_tool.probe_python(str(env.python_path), ["pip", "tabulate"], isolated=True)
    original = await jupyter_tool.probe_python(str(seed.python_path), ["pip", "tabulate"], isolated=True)
    assert not outside.exists()
    assert installed["status"] == "ready"
    assert original["missing_modules"] == ["pip", "tabulate"]


@pytest.mark.asyncio
async def test_standalone_cancel_during_directory_creation_cleans_late_result(tmp_path, monkeypatch):
    _clear_python_runtime_env(monkeypatch)
    monkeypatch.setattr(jupyter_tool, "standalone_python_candidates", lambda: [Path(sys.executable)])
    original = jupyter_tool.tempfile.mkdtemp
    created = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()

    def delayed_create(**kwargs):
        directory = original(**kwargs)
        loop.call_soon_threadsafe(created.set)
        assert release.wait(timeout=10)
        return directory

    env = SandboxEnvironment(tmp_path, standalone=True)
    monkeypatch.setattr(jupyter_tool.tempfile, "mkdtemp", delayed_create)
    task = asyncio.create_task(env.ensure_ready(provision=False))
    try:
        await asyncio.wait_for(created.wait(), timeout=5)
        task.cancel()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not list(tmp_path.iterdir())


@pytest.mark.asyncio
async def test_standalone_candidate_failure_and_cancellation_leave_no_partial_runtime(tmp_path, monkeypatch):
    _clear_python_runtime_env(monkeypatch)
    monkeypatch.setattr(jupyter_tool, "standalone_python_candidates", lambda: [Path(sys.executable)])
    root = tmp_path / "standalone"
    env = SandboxEnvironment(root, standalone=True)
    with monkeypatch.context() as patch:
        probe = AsyncMock(return_value={"status": "unavailable"})
        patch.setattr(jupyter_tool, "probe_python", probe)
        with pytest.raises(RuntimeError, match="RUNTIME_NOT_READY"):
            await env.ensure_ready(provision=False)
        assert not list(root.iterdir())
        probe.side_effect = asyncio.CancelledError
        with pytest.raises(asyncio.CancelledError):
            await env.ensure_ready(provision=False)
        assert not list(root.iterdir())
    await env.ensure_ready(provision=False)
    assert env.is_created


@pytest.mark.parametrize("setting", ["BOX_AGENT_SANDBOX_PYTHON", "BOX_AGENT_BUNDLED_PYTHON"])
def test_standalone_discovery_respects_explicit_and_prepared_pythons(tmp_path, monkeypatch, setting):
    _clear_python_runtime_env(monkeypatch)
    monkeypatch.setattr(jupyter_tool, "SANDBOX_BASE_DIR", tmp_path)
    monkeypatch.setattr(JupyterSandboxTool, "_sandbox_env", None)
    tool = JupyterSandboxTool()
    tool.auto_prepare_python = True
    assert tool.fork_for_child("child")._get_sandbox_env().standalone
    override = tmp_path / "custom-python"
    monkeypatch.setenv(setting, str(override))
    assert not tool._get_sandbox_env().standalone  # Even a broken explicit setting is authoritative.
    _make_executable(override)
    assert tool._get_sandbox_env().python_path == override
    monkeypatch.delenv(setting)
    prepared = SandboxEnvironment(tmp_path).python_path
    _make_executable(prepared)
    assert tool._get_sandbox_env().python_path == prepared


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform not in {"linux", "darwin"}, reason="ipykernel FD capture on POSIX")
async def test_kernel_child_output_reaches_tool_but_not_protocol_stdout(tmp_path, capfd):
    from jupyter_client import AsyncKernelManager

    env = {**os.environ, "IPYTHONDIR": str(tmp_path / "ipython")}
    env.pop("PYTEST_CURRENT_TEST", None)  # Enable ipykernel's normal descriptor forwarding.
    manager = AsyncKernelManager(connection_file=str(tmp_path / "kernel.json"))
    await _start_sandbox_kernel(manager, env=env)
    client = manager.client()
    messages = []
    try:
        client.start_channels()
        await client.wait_for_ready(timeout=15)
        reply = await client.execute_interactive(
            "import subprocess, sys, time\n"
            "subprocess.run([sys.executable, '-c', \"print('child-debug')\"], check=True)\n"
            "time.sleep(0.25)\nprint('cell-finished')",
            timeout=10, output_hook=messages.append,
        )
        assert reply["content"]["status"] == "ok"
        output = "".join(m["content"].get("text", "") for m in messages)
        assert "child-debug" in output and "cell-finished" in output
        assert "child-debug" not in capfd.readouterr().out
    finally:
        client.stop_channels()
        await manager.shutdown_kernel(now=True)
