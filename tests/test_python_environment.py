from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from box_agent.tools import python_environment as runtime
from box_agent.tools import jupyter_tool as jupyter
from box_agent.tools.runtime_environment_tool import RuntimeEnvironmentTool


def test_standalone_discovery_ignores_project_interpreters_and_frozen_agent(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv("VIRTUAL_ENV", str(tmp_path / ".venv"))
    for name in ("python3", "python", "python.exe", ".venv/bin/python", ".venv/Scripts/python.exe"):
        executable = tmp_path / name
        executable.parent.mkdir(exist_ok=True, parents=True)
        executable.touch(mode=0o755)
    agent_python = tmp_path / "agent-python"
    agent_python.touch(mode=0o755)
    monkeypatch.setattr(sys, "executable", str(agent_python))
    assert [p for p in runtime.standalone_python_candidates() if p.is_relative_to(tmp_path)] == [agent_python]
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    assert not any(p.is_relative_to(tmp_path) for p in runtime.standalone_python_candidates())


@pytest.mark.asyncio
async def test_missing_python_has_specific_error_without_spawning(tmp_path, monkeypatch):
    spawn = AsyncMock()
    monkeypatch.setattr(runtime.asyncio, "create_subprocess_exec", spawn)
    result = await runtime.probe_python(str(tmp_path / "missing.exe"))
    assert result["error_code"] == "PYTHON_NOT_FOUND"
    spawn.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("missing,expected", [([], None), (["ipykernel_launcher"], "IPYKERNEL_UNAVAILABLE"),
                                             (["PIL"], "PYTHON_PACKAGES_UNAVAILABLE")])
async def test_probe_reports_interpreter_and_missing_imports(tmp_path, monkeypatch, missing, expected):
    path = tmp_path / "python.exe"
    path.touch()
    proc = SimpleNamespace(returncode=0, communicate=AsyncMock(return_value=(
        json.dumps({"version": "3.12.13", "missing_modules": missing}).encode(), b"")))
    spawn = AsyncMock(return_value=proc)
    monkeypatch.setattr(runtime.asyncio, "create_subprocess_exec", spawn)
    result = await runtime.probe_python(str(path), ["PIL"])
    assert result["error_code"] == expected
    assert result["version"] == "3.12.13"
    assert spawn.call_args.args[:3] == (str(path), "-E", "-B")
    assert "shell" not in spawn.call_args.kwargs


@pytest.mark.asyncio
@pytest.mark.parametrize("error,code", [(asyncio.TimeoutError(), "PYTHON_PROBE_TIMEOUT"),
                                        (OSError(), "PYTHON_UNRUNNABLE")])
async def test_probe_cleanup_and_errors_are_bounded(tmp_path, monkeypatch, error, code):
    path = tmp_path / "python.exe"
    path.touch()
    proc = SimpleNamespace(returncode=None, communicate=AsyncMock(side_effect=error),
                           kill=Mock(), wait=AsyncMock())
    monkeypatch.setattr(runtime.asyncio, "create_subprocess_exec", AsyncMock(return_value=proc))
    result = await runtime.probe_python(str(path))
    assert result["error_code"] == code
    proc.kill.assert_called_once()
    proc.wait.assert_awaited_once()


@pytest.mark.asyncio
async def test_probe_cancellation_kills_child(tmp_path, monkeypatch):
    path = tmp_path / "python.exe"
    path.touch()
    proc = SimpleNamespace(returncode=None, communicate=AsyncMock(side_effect=asyncio.CancelledError),
                           kill=Mock(), wait=AsyncMock())
    monkeypatch.setattr(runtime.asyncio, "create_subprocess_exec", AsyncMock(return_value=proc))
    with pytest.raises(asyncio.CancelledError):
        await runtime.probe_python(str(path))
    proc.kill.assert_called_once()


def test_discovery_is_bounded_and_deduplicates_paths(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime.os, "environ", {})
    python = tmp_path / "python.exe"
    monkeypatch.setattr(runtime.shutil, "which", lambda *args, **kwargs: str(python))
    candidates = runtime.python_candidates({"BOX_AGENT_SANDBOX_PYTHON": str(python),
                                            "BOX_AGENT_BUNDLED_PYTHON": str(python)})
    assert candidates == [{"path": str(python), "source": "host"}]


@pytest.mark.asyncio
async def test_load_finds_alternative_while_host_installs_without_ensure(tmp_path, monkeypatch):
    import box_agent.tools.runtime_environment_tool as environment_tool
    # macOS temporary paths contain /private; that is not a leaked credential.
    path = str(tmp_path / "private" / "python.exe")
    secret = "test-only-host-token-must-not-leak"
    requester = AsyncMock(return_value={"status": "installing", "progress": [], "env": {"TOKEN": secret}})
    probe = AsyncMock(return_value={"path": path, "status": "ready", "kernel_ready": True})
    monkeypatch.setattr(environment_tool, "probe_python", probe)
    result = await RuntimeEnvironmentTool(requester).execute("python", "load", path, ["matplotlib"])
    body = json.loads(result.content)
    assert result.success and body["status"] == "installing"
    assert body["environments"][0]["source"] == "explicit"
    assert body["environments"][0]["path"] == path
    assert "env" not in body
    assert secret not in result.content
    requester.assert_awaited_once_with({"capability": "python", "action": "status"})
    probe.assert_awaited_once_with(path, ["matplotlib"])


@pytest.fixture
def execution(tmp_path, monkeypatch):
    path = tmp_path / "python.exe"
    path.touch()
    monkeypatch.setattr(jupyter.JupyterSandboxTool, "_sessions", {})
    monkeypatch.setattr(jupyter, "probe_python", AsyncMock(return_value={"status": "ready"}))
    tool = jupyter.JupyterSandboxTool(workspace_dir=str(tmp_path))
    tool.runtime_preparer = AsyncMock(side_effect=RuntimeError("host installing"))
    monkeypatch.setattr(tool, "_get_workspace", lambda key: tmp_path)

    def create(key, workspace, env):
        return SimpleNamespace(sandbox_env=env, workspace=workspace, start=AsyncMock(),
                               is_alive=lambda: True, stop=AsyncMock())

    monkeypatch.setattr(tool, "_create_session", create)
    monkeypatch.setattr(tool, "_execute_session_code", lambda *args: jupyter.KernelResult(jupyter.ExecutionStatus.COMPLETED, "2", []))
    return tool, path


@pytest.mark.asyncio
async def test_python_cleans_font_noise_without_previewing_or_saving(execution, monkeypatch, tmp_path):
    tool, path = execution
    warning = "findfont: Failed to find font weight bold for PingFang SC, now using 600.\n"
    table = "\n".join(f"SKU {i:03}: stock={i}" for i in range(165))
    stdout = warning * 5 + table + "\n"
    monkeypatch.setattr(tool, "_execute_session_code", lambda *args: jupyter.KernelResult(
        jupyter.ExecutionStatus.COMPLETED, stdout, [],
    ))

    result = await tool.execute("print(inventory)", python_path=str(path))

    assert result.content == stdout.rstrip("\n")
    assert result.model_context == f"Font fallback ×5: PingFang SC bold → 600\n{table}"
    assert not list(tmp_path.rglob("stdout-*.txt"))


@pytest.mark.asyncio
@pytest.mark.parametrize("records,warnings", [(1, 1000), (6000, 1000), (6000, 0)])
async def test_spilled_python_output_is_budgeted_after_cleaning(execution, monkeypatch, tmp_path, records, warnings):
    from box_agent.tool_result_storage import ToolResultStorage
    from box_agent.tools.engine.results import ToolResultPipelineInput, process_tool_result
    from box_agent.tools.file.read_tool import ReadTool
    from box_agent.tools.output_capture import OutputCapture

    tool, path = execution
    warning = "findfont: Font family 'PingFang SC' not found.\n"
    # Repeated observations are data. Only the font diagnostic can be combined.
    data = "库存,10,90\n" * records + "合计已核对"
    expected = f"{warning.rstrip()} (×1,000)\n{data}" if warnings else data
    capture = OutputCapture(tmp_path / ".box-agent" / "tool-results")
    capture.append(warning * warnings + data)
    output = capture.finish(with_reference=True)
    monkeypatch.setattr(tool, "_execute_session_code", lambda *args: jupyter.KernelResult(
        jupyter.ExecutionStatus.COMPLETED, output, [],
    ))
    result = await tool.execute("print(report)", python_path=str(path))
    assert output.complete_path.read_text() == warning * warnings + data
    storage = ToolResultStorage(tmp_path / "sessions")
    delivered = process_tool_result(ToolResultPipelineInput(
        messages=[], tool_call_id="stock", tool_name=tool.name, tool=tool, arguments={},
        result=result, visible_content=result.content, visible_error=result.error,
        result_storage=storage, session_id="run",
    ))
    if records == 1:
        assert result.model_context == delivered.model_content == expected
        assert not (tmp_path / "sessions").exists()
        return
    stored = tmp_path / "sessions/run/tool-results/stock.txt"
    assert str(stored) in delivered.model_content
    assert stored.read_text() == expected
    assert delivered.model_content.count("Full output saved to:") == 1
    offset = 0
    parts = []
    while offset is not None:
        page = await ReadTool(str(tmp_path)).execute(str(stored), byte_offset=offset)
        assert page.success, page.error
        parts.append(page.content.partition("\n")[2].rpartition("\n[Hint:")[0])
        offset = page.raw_output["next_byte_offset"]
    assert "".join(parts) == expected


@pytest.mark.asyncio
async def test_chart_data_stays_in_the_host_result_while_the_model_gets_text_and_files(
    execution, monkeypatch, tmp_path,
):
    tool, path = execution
    marker = '<!--PLOT_DATA:{"type":"bar","filename":"chart.png","series":[{"data":[1,2]}]}-->'

    def plot(*args):
        (tmp_path / "chart.png").write_bytes(b"png")
        return jupyter.KernelResult(jupyter.ExecutionStatus.COMPLETED, f"Found two rows\n{marker}\nSaved chart.png\n", [])

    monkeypatch.setattr(tool, "_execute_session_code", plot)
    result = await tool.execute("plot()", python_path=str(path))
    assert result.success, result.error
    assert result.content == f"Found two rows\n{marker}\nSaved chart.png\n[chart.png]"
    assert result.model_context == "Found two rows\nSaved chart.png"


@pytest.mark.asyncio
async def test_chart_only_output_requires_a_png_written_in_this_cell(execution, monkeypatch, tmp_path):
    tool, path = execution
    marker = '<!--PLOT_DATA:{"type":"bar","filename":"chart.png"}-->'
    chart = tmp_path / "chart.png"
    chart.write_bytes(b"old")

    def run_cell(session, code, timeout):
        if code == "plot()":
            chart.write_bytes(b"updated")
        return jupyter.KernelResult(jupyter.ExecutionStatus.COMPLETED, marker, [])

    monkeypatch.setattr(tool, "_execute_session_code", run_cell)
    printed = await tool.execute("print(marker)", python_path=str(path))
    assert printed.success and printed.model_context is None and printed.content == marker
    saved = await tool.execute("plot()", python_path=str(path))
    assert saved.success and saved.content == marker
    assert saved.model_context == "图表已生成"


@pytest.mark.asyncio
async def test_plot_preserves_source_examples_and_unconfirmed_records(execution, monkeypatch, tmp_path):
    tool, path = execution
    marker = '<!--PLOT_DATA:{"type":"bar","filename":"chart.png"}-->'
    examples = "\n".join([
        f"print('{marker}')",
        "<!--PLOT_DATA:invalid JSON-->",
        '<!--PLOT_DATA:{"filename":"chart.png"}-->',
        '<!--PLOT_DATA:{"type":"bar","filename":[]}-->',
        '<!--PLOT_DATA:{"type":"bar","filename":"other.png"}-->',
        '<!--PLOT_DATA:{"type":"bar",\n"filename":"chart.png"}-->',
    ])

    def plot(*args):
        (tmp_path / "chart.png").write_bytes(b"png")
        return jupyter.KernelResult(jupyter.ExecutionStatus.COMPLETED, f"{examples}\n{marker}", [])

    monkeypatch.setattr(tool, "_execute_session_code", plot)
    result = await tool.execute("plot()", python_path=str(path))
    assert result.success, result.error
    assert result.model_context == f"{examples}\n[chart.png]"


@pytest.mark.asyncio
async def test_failed_save_keeps_printed_chart_record_and_error(execution, monkeypatch):
    tool, path = execution
    marker = '<!--PLOT_DATA:{"type":"bar","filename":"chart.png"}-->'
    error = "OSError: save failed"
    monkeypatch.setattr(tool, "_execute_session_code", lambda *args: jupyter.KernelResult(jupyter.ExecutionStatus.FAILED, marker, [], error))
    result = await tool.execute("plot()", python_path=str(path))
    assert not result.success and result.content == marker
    assert error in result.error and result.model_context is None


@pytest.mark.asyncio
async def test_failed_cell_keeps_stdout_separate_from_the_exception(execution, monkeypatch):
    tool, path = execution
    monkeypatch.setattr(tool, "_execute_session_code", lambda *args: jupyter.KernelResult(jupyter.ExecutionStatus.FAILED, "row 1\n", [], "ValueError: bad row"))
    result = await tool.execute("print('row 1'); raise ValueError('bad row')", python_path=str(path))
    assert not result.success
    assert result.content == "row 1"
    assert "ValueError: bad row" in result.error and "row 1" not in result.error


@pytest.mark.asyncio
@pytest.mark.parametrize("python_path", [None, "", " \t\n"])
async def test_explicit_python_bypasses_host_and_persists_in_session(execution, python_path):
    tool, path = execution
    first = await tool.execute("print(1+1)", session_id="chosen", python_path=str(path))
    second = await tool.execute("print(2)", session_id="chosen", python_path=python_path)
    assert first.success and second.success
    assert tool._sessions[tool._session_key("chosen")].sandbox_env.python_path == path
    tool.runtime_preparer.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("python_path", ["", " \t\n"])
@pytest.mark.parametrize("ready", [False, True])
async def test_blank_python_path_uses_host_readiness_and_managed_runtime(
    execution, monkeypatch, python_path, ready,
):
    tool, path = execution

    async def prepare():
        if not ready:
            raise RuntimeError("host installing")
        tool.update_runtime_env({"BOX_AGENT_SANDBOX_PYTHON": str(path)})

    tool.runtime_preparer = AsyncMock(side_effect=prepare)
    monkeypatch.setattr(jupyter.SandboxEnvironment, "ensure_ready", AsyncMock())
    monkeypatch.setattr(jupyter.JupyterSandboxTool, "_sandbox_env", None)
    monkeypatch.setattr(jupyter.JupyterSandboxTool, "_sandbox_env_key", None)

    result = await tool.execute("print(2)", session_id="managed", python_path=python_path)

    tool.runtime_preparer.assert_awaited_once()
    assert result.success is ready
    if ready:
        assert result.content == "2"
        assert tool._sessions[tool._session_key("managed")].sandbox_env.python_path == path
    else:
        assert "RUNTIME_NOT_READY" in result.error
        assert result.content == ""
        assert tool._sessions == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("ready", [False, True])
async def test_child_python_checks_host_readiness_and_uses_refreshed_managed_path(
    execution, monkeypatch, ready,
):
    parent, path = execution

    async def prepare():
        if not ready:
            raise RuntimeError("host installing")
        parent.update_runtime_env({"BOX_AGENT_SANDBOX_PYTHON": str(path)})

    parent.runtime_preparer = AsyncMock(side_effect=prepare)
    monkeypatch.setattr(jupyter.SandboxEnvironment, "ensure_ready", AsyncMock())
    monkeypatch.setattr(jupyter.JupyterSandboxTool, "_sandbox_env", None)
    monkeypatch.setattr(jupyter.JupyterSandboxTool, "_sandbox_env_key", None)
    child = parent.fork_for_child("child")
    for name in ("_create_session", "_execute_session_code", "_get_workspace"):
        monkeypatch.setattr(child, name, getattr(parent, name))

    result = await child.execute("print(2)", session_id="child")

    parent.runtime_preparer.assert_awaited_once()
    assert result.success is ready
    if ready:
        session = child._sessions[child._session_key("child")]
        assert session.sandbox_env.python_path == path
        assert child.runtime_env is not parent.runtime_env
        assert child.runtime_env["BOX_AGENT_SANDBOX_PYTHON"] == str(path)
    else:
        assert "RUNTIME_NOT_READY" in result.error
        assert child._sessions == {}


@pytest.mark.asyncio
async def test_changing_python_requires_new_session_not_silent_state_loss(execution, tmp_path):
    tool, path = execution
    other = tmp_path / "other.exe"
    other.touch()
    assert (await tool.execute("print(1)", session_id="one", python_path=str(path))).success
    rejected = await tool.execute("print(1)", session_id="one", python_path=str(other))
    assert "PYTHON_ENVIRONMENT_CHANGED" in rejected.error
    assert (await tool.execute("print(1)", session_id="two", python_path=str(other))).success
    assert tool._sessions[tool._session_key("one")].sandbox_env.python_path == path


@pytest.mark.asyncio
async def test_missing_ipykernel_never_attempts_kernel_or_host_install(execution, monkeypatch):
    tool, path = execution
    monkeypatch.setattr(jupyter, "probe_python", AsyncMock(return_value={
        "status": "missing_packages", "error_code": "IPYKERNEL_UNAVAILABLE", "path": str(path),
    }))
    create = Mock()
    monkeypatch.setattr(tool, "_create_session", create)
    result = await tool.execute("print(1)", python_path=str(path))
    assert not result.success and "IPYKERNEL_UNAVAILABLE" in result.error
    create.assert_not_called()
    tool.runtime_preparer.assert_not_called()


@pytest.mark.asyncio
async def test_invalid_explicit_python_does_not_fall_back_to_host(execution, tmp_path):
    tool, _ = execution
    result = await tool.execute("print(1)", python_path=str(tmp_path / "gone.exe"))
    assert result.error.startswith("PYTHON_NOT_FOUND")
    tool.runtime_preparer.assert_not_called()


@pytest.mark.asyncio
async def test_explicit_python_never_uses_shared_fallback_packages(execution, monkeypatch):
    tool, path = execution
    assert (await tool.execute("print(1)", python_path=str(path), session_id="one")).success
    env = tool._sessions[tool._session_key("one")].sandbox_env
    monkeypatch.setenv("PYTHONPATH", "unrelated/site-packages")
    spec = env.get_kernel_spec()
    assert spec["argv"][:2] == [str(path), "-E"]
    assert "env" not in spec
    assert "PYTHONPATH" not in env._subprocess_env()


@pytest.mark.asyncio
async def test_missing_business_package_does_not_modify_user_environment_automatically(execution, monkeypatch):
    tool, path = execution
    monkeypatch.setattr(tool, "_execute_session_code", lambda *args: jupyter.KernelResult(jupyter.ExecutionStatus.FAILED, "", [], "ModuleNotFoundError: No module named 'pandas'"))
    install = AsyncMock()
    monkeypatch.setattr(jupyter.SandboxEnvironment, "install_packages", install)
    result = await tool.execute("import pandas", python_path=str(path))
    assert not result.success and "pandas" in result.error
    install.assert_not_called()


@pytest.mark.asyncio
async def test_real_selected_python_executes_and_retains_variables_without_host(tmp_path, monkeypatch):
    import sys

    pytest.importorskip("ipykernel")
    monkeypatch.setattr(jupyter, "SANDBOX_BASE_DIR", tmp_path / "sandbox")
    monkeypatch.setattr(jupyter.JupyterSandboxTool, "_sessions", {})
    tool = jupyter.JupyterSandboxTool(workspace_dir=str(tmp_path), process_owner_id="probe")
    tool.runtime_preparer = AsyncMock(side_effect=RuntimeError("host not ready"))
    try:
        first = await tool.execute("import sys\nvalue = 40\nprint(value + 2)\nprint(sys.executable)", python_path=sys.executable,
                                   session_id="real")
        assert first.success, first.error
        assert "42" in first.content
        assert sys.executable.lower() in first.content.lower()
        second = await tool.execute("print(value + 3)", session_id="real")
        assert second.success, second.error
        assert "43" in second.content
        tool.runtime_preparer.assert_not_called()
    finally:
        await tool._discard_session("real")


@pytest.mark.asyncio
@pytest.mark.parametrize("explicit", [False, True])
async def test_child_kernel_receives_refreshed_host_environment(tmp_path, monkeypatch, explicit):
    import sys

    pytest.importorskip("ipykernel")
    monkeypatch.setattr(jupyter, "SANDBOX_BASE_DIR", tmp_path / "sandbox")
    monkeypatch.setattr(jupyter, "RUNTIME_PACKAGES_DIR", tmp_path / "packages")
    monkeypatch.setattr(jupyter.JupyterSandboxTool, "_sessions", {})
    monkeypatch.setattr(jupyter.JupyterSandboxTool, "_sandbox_env", None)
    monkeypatch.setattr(jupyter.JupyterSandboxTool, "_sandbox_env_key", None)
    monkeypatch.setattr(jupyter.SandboxEnvironment, "_verify_packages", AsyncMock())
    parent = jupyter.JupyterSandboxTool(
        workspace_dir=str(tmp_path / "workspace"),
        runtime_env={"BOX_AGENT_SANDBOX_PYTHON": sys.executable},
        process_owner_id="parent",
    )
    parent._get_sandbox_env()
    node = str(tmp_path / "managed-node")
    parent.update_runtime_env({"BOX_AGENT_NODE": node})
    child = parent.fork_for_child("child")
    try:
        result = await child.execute(
            "import os\nprint(os.environ.get('BOX_AGENT_NODE', 'missing-runtime'))",
            session_id="runtime",
            **({"python_path": sys.executable} if explicit else {}),
        )
        assert result.success, result.error
        assert node in result.content
        session = child._sessions[child._session_key("runtime")]
        assert "BOX_AGENT_NODE" not in session._km.kernel_spec.to_json()
        assert not (tmp_path / "sandbox" / "kernelspec" / "box-agent-sandbox" / "kernel.json").exists()
    finally:
        await child.shutdown_owned_sessions()


@pytest.mark.asyncio
async def test_explicit_missing_interpreter_never_resolves_host_fallback(tmp_path):
    host = tmp_path / "host.exe"
    host.touch()
    missing = tmp_path / "deleted.exe"
    env = jupyter.SandboxEnvironment(
        runtime_env={"BOX_AGENT_SANDBOX_PYTHON": str(host)}, python_path=missing,
    )
    assert env.python_path == missing
    with pytest.raises(RuntimeError, match="PYTHON_NOT_FOUND"):
        await env.ensure_ready()
    env._ready = True
    with pytest.raises(RuntimeError, match="PYTHON_NOT_FOUND"):
        await env.ensure_ready()


@pytest.mark.asyncio
async def test_load_does_not_probe_host_files_while_installer_is_writing(tmp_path, monkeypatch):
    import box_agent.tools.runtime_environment_tool as environment_tool
    candidate = {"path": str(tmp_path / "host.exe"), "source": "host"}
    monkeypatch.setattr(environment_tool, "python_candidates", lambda *args: [candidate])
    probe = AsyncMock()
    monkeypatch.setattr(environment_tool, "probe_python", probe)
    result = await RuntimeEnvironmentTool(AsyncMock(return_value={"status": "installing"})).execute("python", "load")
    assert json.loads(result.content)["environments"][0]["status"] == "installing"
    probe.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("failed", [True, False])
async def test_optional_file_discovery_failure_preserves_cell_outcome(execution, tmp_path, monkeypatch, failed):
    tool, path = execution
    calls = 0
    original = Path.iterdir

    def unavailable(directory):
        nonlocal calls
        if directory == tmp_path:
            calls += 1
            if calls == 2:
                raise PermissionError("no scan")
        return original(directory)

    monkeypatch.setattr(Path, "iterdir", unavailable)
    result = jupyter.KernelResult(
        jupyter.ExecutionStatus.FAILED if failed else jupyter.ExecutionStatus.COMPLETED,
        "42", [], "ValueError: row 21" if failed else None,
    )
    monkeypatch.setattr(tool, "_execute_session_code", lambda *args: result)
    reply = await tool.execute("print(42)", python_path=str(path))
    assert reply.success != failed and reply.error == result.error
    assert reply.content.startswith("42\nWarning: File discovery failed")
    assert tool.has_live_kernel
