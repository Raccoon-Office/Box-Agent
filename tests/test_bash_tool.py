"""Test cases for Bash Tool."""

import asyncio
import json
import logging
import math
import os
import shlex
import shutil
import subprocess
import sys
import unittest.mock
from pathlib import Path

import pytest

import box_agent.tools.bash_tool as bash_tool_module
from box_agent.tools.bash_tool import (
    BASH_LIFETIME_RUNTIME,
    BASH_LIFETIME_TURN,
    MAX_BASH_OUTPUT_CHARS,
    BackgroundShellManager,
    BashTool,
    _truncate_bash_output,
    _truncate_bash_streams,
    _query_exit_outcome,
)
from box_agent.tools.jobs import BackgroundJobRegistry, JobKillTool, JobOutputTool
from box_agent.tools.argument_limits import MAX_BASH_COMMAND_CHARS
from box_agent.tools.file_result_adapter import _tool_message_content_for_model
from box_agent.tools.pptx_safety import (
    _SYNC_IMAGE_STATUS_SCRIPT,
    detect_pptx_image_status_command_bypass,
)


@pytest.mark.parametrize("command", [
    "exit 1", "python -c 'raise SystemExit(1)'", "git diff --exit-code",
    "grep missing a && echo done", "false | grep missing", "diff a b | cat",
    "cd missing && grep x a", "env grep x a", "! grep x a", "grep x a 2>/dev/null",
    "grep $(false) a", "grep `false` a", "grep x <(false)", "bash -c 'grep x a'",
    "grep () { return 1; }; grep x a", "$QUERY x a", "grep x a; exit 1",
    "\ngrep x a\nfalse\n", "\ndiff a b | cat\n",
])
def test_query_exit_does_not_reclassify_ambiguous_or_unrelated_failure(command):
    assert _query_exit_outcome(command, 1, "") is None


@pytest.mark.parametrize(("command", "outcome"), [
    ("grep 'a|b' a.txt", "no_matches"), ("rg 'a;b' a.txt", "no_matches"),
    ("diff a.txt b.txt", "differences"),
])
@pytest.mark.parametrize("padding", ["", "\n", " \n\t"])
def test_query_exit_recognizes_only_normal_exit_one(command, outcome, padding):
    command = f"{padding}{command}{padding}"
    assert _query_exit_outcome(command, 1, "") == outcome
    assert _query_exit_outcome(command, 2, "") is None
    assert _query_exit_outcome(command, 1, "read error") is None


@pytest.mark.skipif(sys.platform == "win32", reason="Local POSIX tools; Windows mode tested separately")
@pytest.mark.asyncio
@pytest.mark.parametrize(("command", "exit_code", "success", "outcome"), [
    ("grep absent a.txt", 1, True, "no_matches"),
    ("grep absent a.txt\n", 1, True, "no_matches"),
    ("\ngrep absent a.txt", 1, True, "no_matches"),
    ("grep -c absent a.txt", 1, True, "no_matches"),
    ("diff a.txt b.txt", 1, True, "differences"),
    ("\ndiff a.txt b.txt\n", 1, True, "differences"),
    ("grep alpha a.txt", 0, True, None),
    ("diff a.txt a.txt", 0, True, None),
    ("grep x missing.txt", 2, False, None),
    ("diff a.txt missing.txt", 2, False, None),
    ("diff a.txt b.txt | cat", 1, False, None),
    ("grep absent a.txt && echo SHOULD_NOT_RUN", 1, False, None),
    ("grep absent a.txt; echo CONTINUED", 0, True, None),
    ("printf prior_output; printf error_output >&2; exit 1", 1, False, None),
])
async def test_query_results_keep_native_exit_codes_and_model_diagnostics(tmp_path, command, exit_code, success, outcome):
    (tmp_path / "a.txt").write_text("alpha\n")
    (tmp_path / "b.txt").write_text("beta\n")
    result = await BashTool(workspace_dir=str(tmp_path), non_interactive=True).execute(command=command)
    assert result.exit_code == exit_code
    assert result.success is success, result.error
    assert (result.raw_output or {}).get("command_outcome") == outcome
    model_content = _tool_message_content_for_model(
        tool_name="bash", arguments={"command": command}, result=result,
        visible_content=result.content, visible_error=result.error,
    )
    if command.startswith("diff a.txt b.txt"):
        assert "< alpha" in model_content and "> beta" in model_content
    if "SHOULD_NOT_RUN" in command:
        assert "SHOULD_NOT_RUN" not in result.stdout
    if "CONTINUED" in command:
        assert "CONTINUED" in result.stdout
    if "prior_output" in command:
        assert model_content.count("prior_output") == model_content.count("error_output") == 1
        assert result.error == "Command failed with exit code 1"
    if outcome:
        assert "normal query result" in model_content
        assert not model_content.startswith("Error:")


@pytest.mark.asyncio
@pytest.mark.parametrize(("windows", "bundled", "stderr", "expected"), [
    (True, False, b"", False), (True, True, b"", True),
    pytest.param(False, False, b"warning" * 10000, False, id="long-stderr"),
])
async def test_query_exit_respects_shell_mode_and_stderr_before_truncation(tmp_path, monkeypatch, windows, bundled, stderr, expected):
    tool = BashTool(workspace_dir=str(tmp_path), non_interactive=True)
    tool.is_windows = windows
    tool._bundled_win_bash = Path("bash.exe") if bundled else None
    class Process:
        returncode = 1
        async def communicate(self):
            return b"", stderr
    async def create(*args, **kwargs):
        return Process()
    monkeypatch.setattr(tool, "_create_subprocess", create)
    result = await tool.execute(command="grep absent a.txt")
    assert result.exit_code == 1
    assert result.success is expected


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX process-group integration")
@pytest.mark.asyncio
async def test_cancelled_foreground_command_reaps_process_before_returning(tmp_path, monkeypatch):
    started = tmp_path / "started"
    script = tmp_path / "waiting.py"
    script.write_text(
        "from pathlib import Path\nimport time\n"
        f"Path({str(started)!r}).write_text('started')\ntime.sleep(30)\n"
    )
    tool = BashTool(workspace_dir=str(tmp_path), allow_full_access=False, non_interactive=True)
    processes = []

    async def create_process(command, *, merge_stderr=False):
        process = await asyncio.create_subprocess_exec(
            sys.executable, str(script), stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE, start_new_session=True,
        )
        processes.append(process)
        return process

    monkeypatch.setattr(tool, "_create_subprocess", create_process)
    task = asyncio.create_task(tool.invoke({"command": "python waiting.py"}))

    async def wait_started():
        # Child readiness can precede create_subprocess_exec returning to us.
        while not processes or not started.exists():
            await asyncio.sleep(0.01)

    try:
        await asyncio.wait_for(wait_started(), timeout=5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert processes[0].returncode is not None
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        for process in processes:
            if process.returncode is None:
                await tool._kill_process_tree(process)


@pytest.mark.asyncio
async def test_repeated_cancellation_waits_for_foreground_cleanup(tmp_path, monkeypatch):
    started = asyncio.Event()
    cleanup_started = asyncio.Event()
    finish_cleanup = asyncio.Event()
    communicated = asyncio.Event()

    class Process:
        returncode = None

        async def communicate(self):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                communicated.set()

    process = Process()
    tool = BashTool(workspace_dir=str(tmp_path), non_interactive=True)

    async def create_process(*args, **kwargs):
        return process

    async def kill_process(target):
        assert target is process
        cleanup_started.set()
        await finish_cleanup.wait()
        target.returncode = -9

    monkeypatch.setattr(tool, "_create_subprocess", create_process)
    monkeypatch.setattr(tool, "_kill_process_tree", kill_process)
    task = asyncio.create_task(tool.invoke({"command": "echo cleanup"}))
    try:
        await started.wait()
        task.cancel()
        await cleanup_started.wait()
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        finish_cleanup.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert process.returncode == -9
        assert communicated.is_set()
    finally:
        finish_cleanup.set()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


def test_bash_tools_opt_out_of_shared_result_compression():
    assert math.isinf(BashTool.max_result_size_chars)
    assert math.isinf(JobOutputTool.max_result_size_chars)
    assert math.isinf(JobKillTool.max_result_size_chars)


@pytest.mark.parametrize(
    ("bundled_bash", "expected_shell_style"),
    [(None, "powershell"), (Path(r"C:\PortableGit\usr\bin\bash.exe"), "posix")],
)
@pytest.mark.asyncio
async def test_windows_bash_tool_reports_actual_shell_style_to_pptx_guard(
    monkeypatch: pytest.MonkeyPatch,
    bundled_bash: Path | None,
    expected_shell_style: str,
):
    observed: dict[str, str] = {}

    def fake_guard(command: str, **kwargs):
        observed["command"] = command
        observed["shell_style"] = kwargs["shell_style"]
        return "blocked for test"

    monkeypatch.setattr(bash_tool_module.platform, "system", lambda: "Windows")
    monkeypatch.setattr(bash_tool_module, "bundled_win_bash", lambda: bundled_bash)
    monkeypatch.setattr(
        bash_tool_module,
        "detect_pptx_image_status_command_bypass",
        fake_guard,
    )
    tool = BashTool(workspace_dir=".")

    result = await tool.execute(command="sync_image_manifest_status.js")

    assert result.success is False
    assert observed == {
        "command": "sync_image_manifest_status.js",
        "shell_style": expected_shell_style,
    }


@pytest.mark.asyncio
async def test_rejects_oversized_command_before_execution():
    bash_tool = BashTool()

    result = await bash_tool.execute(command="x" * (MAX_BASH_COMMAND_CHARS + 1))

    assert result.success is False
    assert result.error is not None
    assert result.error.startswith("BASH_ARGUMENT_TOO_LARGE")
    assert result.model_context == f"Error: {result.error}"
    assert bash_tool.parameters["properties"]["command"]["maxLength"] == MAX_BASH_COMMAND_CHARS
    assert bash_tool.parameters["additionalProperties"] is False


@pytest.mark.asyncio
async def test_bash_permission_check_filters_the_logged_command_preview(tmp_path, caplog):
    from box_agent.tools.permissions import CapabilityPolicy, GrantStore, PermissionEngine

    policy = CapabilityPolicy(filesystem_scope="session_workspace", session_workspace_root=str(tmp_path))
    permissions = PermissionEngine(policy, tmp_path, grant_store=GrantStore())
    tool = BashTool(workspace_dir=str(tmp_path), permission_engine=permissions, non_interactive=True)
    userinfo = "https://user:fixture-boundary"
    command = "echo /fixture-outside".ljust(200 - len(userinfo)) + userinfo + "@host.invalid"
    with caplog.at_level(logging.DEBUG, logger=bash_tool_module.__name__):
        result = await tool.execute(command=command)
    assert not result.success
    assert "bash/perm/extracted" in caplog.text and "bash/perm/denied" in caplog.text
    assert "https://<redacted>@" in caplog.text and "fixture-boundary" not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("bundled", [False, True])
async def test_windows_spawn_logs_filter_command_before_the_preview_cut(tmp_path, monkeypatch, caplog, bundled):
    tool = BashTool(workspace_dir=str(tmp_path))
    tool.is_windows = True
    monkeypatch.setattr(subprocess, "CREATE_NO_WINDOW", 0x08000000, raising=False)
    tool._bundled_win_bash = "bash.exe" if bundled else None
    tool._bundled_win_path_dirs = []
    tool._powershell_executable = "powershell.exe"
    userinfo = "https://user:fixture-boundary"
    command = "echo".ljust(500 - len(userinfo)) + userinfo + "@host.invalid"
    path_entry = "https://user:fixture-path-boundary"
    path = "bin;".ljust(200 - len(path_entry)) + path_entry + "@host.invalid"
    spawn = unittest.mock.AsyncMock()
    monkeypatch.setattr(bash_tool_module, "create_owned_windows_subprocess", spawn)
    with caplog.at_level(logging.INFO, logger=bash_tool_module.__name__):
        await tool._spawn_subprocess(command, environment={"PATH": path})
    assert command in spawn.call_args.args[-1]
    assert spawn.call_args.kwargs["creationflags"] == subprocess.CREATE_NO_WINDOW
    assert spawn.call_args.kwargs["stdin"] == subprocess.DEVNULL
    assert spawn.call_args.kwargs["env"]["PATH"] == path
    assert "https://<redacted>@" in caplog.text and "fixture-boundary" not in caplog.text
    assert "fixture-path-boundary" not in caplog.text


@pytest.mark.asyncio
async def test_windows_existing_tool_refreshes_shell_after_host_install(tmp_path, monkeypatch):
    from box_agent.tools.engine.contracts import ToolDefinitionView

    monkeypatch.setattr(bash_tool_module.platform, "system", lambda: "Windows")
    monkeypatch.setattr(bash_tool_module, "bundled_win_bash", lambda: None)
    binary = tmp_path / "O'Neill" / "PortableGit" / "usr" / "bin" / "bash.exe"
    tool = BashTool(workspace_dir=str(tmp_path), runtime_env={
        "BOX_AGENT_BUNDLED_BASH": str(binary), "PATH": "",
    })
    spawn = unittest.mock.AsyncMock()
    monkeypatch.setattr(bash_tool_module, "create_owned_windows_subprocess", spawn)
    await tool._create_subprocess("Write-Output OK")
    assert spawn.call_args.args[0].lower().endswith(r"\windowspowershell\v1.0\powershell.exe")
    assert bash_tool_module.ntpath.isabs(spawn.call_args.args[0])
    assert tool.shell_name == "PowerShell"
    offered = ToolDefinitionView.from_tool(tool)

    binary.parent.mkdir(parents=True)
    binary.write_bytes(b"test fixture; never executed")
    tool.update_runtime_env({"BOX_AGENT_BUNDLED_BASH": str(binary), "PATH": "new-path"})
    assert tool.shell_name == "bash"
    assert "Execute bash commands" in tool.description
    assert offered.matches_target(tool)
    await tool._create_subprocess("printf OK")
    assert spawn.call_args.args == ("bash.exe", "-c", "set -o pipefail\nprintf OK")
    assert spawn.call_args.kwargs["executable"] == str(binary)
    assert str(binary.parent) in spawn.call_args.kwargs["env"]["PATH"]
    assert "new-path" in spawn.call_args.kwargs["env"]["PATH"]

    # A host refresh reporting a missing executable must not retain the old selection.
    tool.update_runtime_env({"BOX_AGENT_BUNDLED_BASH": str(tmp_path / "missing.exe")})
    assert tool.shell_name == "PowerShell"
    await tool._create_subprocess("Write-Output OK")
    assert spawn.call_args.args[0] == tool._powershell_executable


@pytest.mark.skipif(sys.platform != "win32", reason="Git for Windows integration")
@pytest.mark.asyncio
async def test_windows_bash_in_apostrophe_path_returns_real_output_and_exit_code(tmp_path, posix_shell):
    import _winapi

    binary = bash_tool_module.bundled_win_bash()
    link = tmp_path / "O'Neill"
    _winapi.CreateJunction(str(binary.parents[2]), str(link))
    try:
        tool = BashTool(workspace_dir=str(tmp_path), runtime_env={
            "BOX_AGENT_BUNDLED_BASH": str(link / "usr" / "bin" / "bash.exe"),
        })
        failed = await tool.invoke({"command": "printf ran; exit 7", "timeout": 7})
        assert not failed.success and failed.exit_code == 7 and failed.stdout == "ran"
        ok = await tool.invoke({"command": "printf next", "timeout": 7})
        assert ok.success and ok.stdout == "next"
    finally:
        link.rmdir()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows PowerShell integration")
@pytest.mark.asyncio
async def test_windows_powershell_starts_with_empty_path(tmp_path, monkeypatch):
    monkeypatch.setattr(bash_tool_module, "bundled_win_bash", lambda: None)
    tool = BashTool(workspace_dir=str(tmp_path), runtime_env={"PATH": "", "BOX_AGENT_BUNDLED_BASH": ""})
    process = await tool._create_subprocess("Write-Output 'POWERSHELL_OK'")
    stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=15)
    assert process.returncode == 0, stderr
    assert b"POWERSHELL_OK" in stdout


@pytest.mark.asyncio
async def test_foreground_command():
    """Test executing a simple foreground command."""
    print("\n=== Testing Foreground Command ===")

    bash_tool = BashTool()
    result = await bash_tool.execute(command="echo 'Hello from foreground'")

    assert result.success
    assert "Hello from foreground" in result.stdout
    assert result.exit_code == 0
    print(f"Output: {result.content}")


@pytest.mark.asyncio
async def test_foreground_command_with_stderr():
    """Test command that outputs to both stdout and stderr."""
    print("\n=== Testing Stdout/Stderr Separation ===")

    bash_tool = BashTool()
    import platform
    if platform.system() == "Windows":
        command = "Write-Output 'stdout message'; [Console]::Error.WriteLine('stderr message')"
    else:
        command = "echo 'stdout message' && echo 'stderr message' >&2"
    result = await bash_tool.execute(command=command)

    assert result.success
    assert "stdout message" in result.stdout
    assert "stderr message" in result.stderr
    print(f"Stdout: {result.stdout}")
    print(f"Stderr: {result.stderr}")


@pytest.mark.asyncio
async def test_command_failure():
    """Test command that fails with non-zero exit code."""
    print("\n=== Testing Command Failure ===")

    bash_tool = BashTool()
    result = await bash_tool.execute(command="ls /nonexistent_directory_12345")

    assert not result.success
    assert result.exit_code != 0
    assert result.error is not None
    print(f"Error: {result.error}")


@pytest.mark.asyncio
@pytest.mark.skipif(os.name == "nt", reason="PowerShell has different pipeline semantics")
async def test_pipeline_propagates_upstream_failure():
    bash_tool = BashTool()

    result = await bash_tool.execute(command="false | tail -1")

    assert result.success is False
    assert result.exit_code != 0


@pytest.mark.asyncio
async def test_blocks_pptx_self_check_bypass_command():
    bash_tool = BashTool()
    command = (
        "node -e \"const fs=require('fs'); const src='html_to_editable_pptx.js'; "
        "fs.writeFileSync('export_skipcheck.js', fs.readFileSync(src,'utf8').replace('runSelfCheck(htmlPath, opts.width, opts.height, selfCheckReport);',''));\""
    )

    result = await bash_tool.execute(command=command)

    assert not result.success
    assert result.exit_code == 1
    assert "PPTX HTML self-check bypass blocked" in result.error


def _image_status_command(
    artifact_root: Path,
    *,
    node_token: str = "node",
    script_path: Path = _SYNC_IMAGE_STATUS_SCRIPT,
    manifest_path: Path | None = None,
) -> str:
    manifest = manifest_path or (
        artifact_root / "assets" / "generated" / "manifest.json"
    )
    return (
        f"{node_token} {shlex.quote(str(script_path))} "
        f"{shlex.quote(str(manifest))}"
    )


def test_allows_exact_pptx_image_status_command(tmp_path: Path):
    command = _image_status_command(tmp_path, node_token="${BOX_AGENT_NODE:-node}")

    assert (
        detect_pptx_image_status_command_bypass(
            command,
            workspace_dir=str(tmp_path),
            runtime_env={"BOX_AGENT_OUTPUT_DIR": str(tmp_path)},
        )
        is None
    )


def test_allows_exact_artifact_relative_pptx_image_status_command(tmp_path: Path):
    command = (
        f'"$BOX_AGENT_NODE" {shlex.quote(str(_SYNC_IMAGE_STATUS_SCRIPT))} '
        "assets/generated/manifest.json"
    )

    assert (
        detect_pptx_image_status_command_bypass(
            command,
            workspace_dir=str(tmp_path),
            runtime_env={"BOX_AGENT_OUTPUT_DIR": str(tmp_path)},
        )
        is None
    )


def test_allows_powershell_pptx_image_status_command(tmp_path: Path):
    windows_script = str(_SYNC_IMAGE_STATUS_SCRIPT).replace("/", "\\")
    command = (
        f'& "$env:BOX_AGENT_NODE" {shlex.quote(windows_script)} '
        + shlex.quote(r"assets\generated\manifest.json")
    )

    assert (
        detect_pptx_image_status_command_bypass(
            command,
            workspace_dir=str(tmp_path),
            runtime_env={"BOX_AGENT_OUTPUT_DIR": str(tmp_path)},
            shell_style="powershell",
        )
        is None
    )


@pytest.mark.parametrize("node_token", ['"node"', "'node'", '"node.exe"', "'node.exe'"])
@pytest.mark.parametrize("use_call_operator", [True, False])
def test_powershell_image_status_quoted_node_requires_call_operator(
    tmp_path: Path, node_token: str, use_call_operator: bool,
):
    call = "& " if use_call_operator else ""
    command = (
        f"{call}{node_token} '{_SYNC_IMAGE_STATUS_SCRIPT}' "
        "'assets/generated/manifest.json'"
    )
    error = detect_pptx_image_status_command_bypass(
        command, workspace_dir=str(tmp_path), runtime_env=None, shell_style="powershell",
    )

    if use_call_operator:
        assert error is None
    else:
        assert error is not None
        assert "PPTX_IMAGE_STATUS_COMMAND_SHAPE" in error


@pytest.mark.parametrize("node_token", ["'$env:BOX_AGENT_NODE'", "'python'", "'C:/runtime/node.exe'"])
def test_powershell_image_status_rejects_untrusted_quoted_executable(
    tmp_path: Path, node_token: str,
):
    command = (
        f"& {node_token} '{_SYNC_IMAGE_STATUS_SCRIPT}' "
        "'assets/generated/manifest.json'"
    )
    assert detect_pptx_image_status_command_bypass(
        command, workspace_dir=str(tmp_path), runtime_env=None, shell_style="powershell",
    ) is not None


def _powershell_image_status_command(presentation_dir: Path, script_path: Path) -> str:
    def literal(value: Path | str) -> str:
        return "'" + str(value).replace("'", "''") + "'"

    return (
        f"Set-Location -LiteralPath {literal(presentation_dir)} -ErrorAction Stop; "
        f'& "$env:BOX_AGENT_NODE" {literal(script_path)} '
        "'assets/generated/manifest.json'"
    )


@pytest.mark.parametrize("directory", ["deck-task", "deck [draft] $5%; O'Brien `v1"])
def test_allows_powershell_image_status_in_literal_task_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, directory: str,
):
    script = tmp_path / "runtime O'Brien $5 `v1" / "sync_image_manifest_status.js"
    monkeypatch.setattr("box_agent.tools.pptx_safety._SYNC_IMAGE_STATUS_SCRIPT", script)
    error = detect_pptx_image_status_command_bypass(
        _powershell_image_status_command(tmp_path / directory, script),
        workspace_dir=str(tmp_path),
        runtime_env={"BOX_AGENT_OUTPUT_DIR": str(tmp_path / "ignored")},
        shell_style="powershell",
    )

    assert error is None


@pytest.mark.parametrize(
    "replacement",
    [
        "-ErrorAction Continue;",
        ";",
        "-ErrorAction Stop; Write-Output bypass;",
        "-ErrorAction Stop &&",
    ],
)
def test_rejects_powershell_image_status_directory_switch_without_stop(
    tmp_path: Path, replacement: str,
):
    command = _powershell_image_status_command(tmp_path / "deck-task", _SYNC_IMAGE_STATUS_SCRIPT)
    command = command.replace("-ErrorAction Stop;", replacement)
    error = detect_pptx_image_status_command_bypass(
        command, workspace_dir=str(tmp_path), runtime_env=None, shell_style="powershell",
    )

    assert error is not None
    assert "PPTX_IMAGE_STATUS_COMMAND_SHAPE" in error


@pytest.mark.parametrize(
    "mutation",
    [
        lambda value: value + "; Write-Output bypass",
        lambda value: value + " 2>&1",
        lambda value: value.replace("-LiteralPath", "-Path"),
        lambda value: value.replace("'deck-task'", '"$(Write-Output deck-task)"'),
        lambda value: value.replace("'deck-task'", '"deck`-task"'),
        lambda value: value.replace("'deck-task'", "'deck-task’; Write-Output bypass; '"),
        lambda value: value.replace("'assets/generated/manifest.json'", "'../assets/generated/manifest.json'"),
    ],
)
def test_rejects_powershell_image_status_unsafe_directory_command(
    tmp_path: Path, mutation,
):
    command = _powershell_image_status_command(Path("deck-task"), _SYNC_IMAGE_STATUS_SCRIPT)
    error = detect_pptx_image_status_command_bypass(
        mutation(command), workspace_dir=str(tmp_path), runtime_env=None, shell_style="powershell",
    )

    assert error is not None


@pytest.mark.parametrize("directory_exists", [False, True])
def test_powershell_image_status_runs_only_after_successful_directory_switch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, directory_exists: bool,
):
    shell = shutil.which("pwsh") or shutil.which("powershell")
    if shell is None:
        pytest.skip("PowerShell is required for the directory-switch runtime probe")
    task_dir = tmp_path / "deck [draft] $5%; O'Brien `v1"
    if directory_exists:
        task_dir.mkdir()
    marker = tmp_path / "called-from.txt"
    script = tmp_path / "sync_image_manifest_status.js"
    # Python acts as the invoked executable so this test needs no Node install.
    script.write_text(
        "from pathlib import Path\n"
        f"Path({str(marker)!r}).write_text(str(Path.cwd()))\n",
        encoding="utf-8",
    )
    monkeypatch.setattr("box_agent.tools.pptx_safety._SYNC_IMAGE_STATUS_SCRIPT", script)
    command = _powershell_image_status_command(task_dir, script)
    assert detect_pptx_image_status_command_bypass(
        command, workspace_dir=str(tmp_path), runtime_env=None, shell_style="powershell",
    ) is None
    result = subprocess.run(
        [shell, "-NoProfile", "-NonInteractive", "-Command", command],
        cwd=tmp_path, env={**os.environ, "BOX_AGENT_NODE": sys.executable},
        # This checks shell semantics, not startup latency. Shared CI runners
        # can take over 15 seconds to launch PowerShell and the child Python.
        capture_output=True, text=True, timeout=60, check=False,
    )

    if directory_exists:
        assert result.returncode == 0, result.stderr
        assert Path(marker.read_text()) == task_dir
    else:
        assert result.returncode != 0
        assert not marker.exists()


def test_allows_windows_separators_for_exact_pptx_image_status_command(
    tmp_path: Path,
):
    def windows_path(path: Path) -> Path:
        return Path(str(path).replace("/", "\\"))

    command = _image_status_command(
        windows_path(tmp_path),
        script_path=windows_path(_SYNC_IMAGE_STATUS_SCRIPT),
        manifest_path=windows_path(
            tmp_path / "assets" / "generated" / "manifest.json"
        ),
    )
    command = f"cd {shlex.quote(str(windows_path(tmp_path)))} && {command}"

    assert (
        detect_pptx_image_status_command_bypass(
            command,
            workspace_dir=str(tmp_path),
            runtime_env={"BOX_AGENT_OUTPUT_DIR": str(tmp_path)},
        )
        is None
    )


@pytest.mark.parametrize(
    "node_token",
    [
        "nodeBOX_AGENT_NODE",
        "./nodeBOX_AGENT_NODE",
        "$(touch${IFS}/tmp/pwn_BOX_AGENT_NODE)",
        "`touch${IFS}/tmp/pwn_BOX_AGENT_NODE`",
    ],
)
@pytest.mark.asyncio
async def test_blocks_disguised_pptx_image_status_node_tokens(
    tmp_path: Path,
    node_token: str,
):
    bash_tool = BashTool(
        workspace_dir=str(tmp_path),
        runtime_env={"BOX_AGENT_OUTPUT_DIR": str(tmp_path)},
    )

    result = await bash_tool.execute(
        command=_image_status_command(tmp_path, node_token=node_token)
    )

    assert result.success is False
    assert result.exit_code == 1
    assert "PPTX image-status synchronization blocked" in result.error
    reason = (
        "PPTX_IMAGE_STATUS_COMMAND_SHAPE" if os.name == "nt"
        else "PPTX_IMAGE_STATUS_NODE_FORM"
    )
    assert f"reason_code={reason}" in result.error
    assert result.permission_request is None


@pytest.mark.parametrize(
    "command_suffix",
    [
        " && echo bypass",
        " | cat",
        "\nnode --version",
        ' 2>&1; echo "EXIT=$?"',
    ],
)
@pytest.mark.asyncio
async def test_blocks_pptx_image_status_command_chaining(
    tmp_path: Path,
    command_suffix: str,
):
    bash_tool = BashTool(
        workspace_dir=str(tmp_path),
        runtime_env={"BOX_AGENT_OUTPUT_DIR": str(tmp_path)},
    )

    result = await bash_tool.execute(
        command=f"{_image_status_command(tmp_path)}{command_suffix}"
    )

    assert result.success is False
    assert result.exit_code == 1
    assert "PPTX image-status synchronization blocked" in result.error
    assert "reason_code=PPTX_IMAGE_STATUS_COMMAND_SHAPE" in result.error


def test_rejects_unexpanded_output_dir_in_image_status_manifest(tmp_path: Path):
    command = (
        f'"$BOX_AGENT_NODE" {shlex.quote(str(_SYNC_IMAGE_STATUS_SCRIPT))} '
        '"$BOX_AGENT_OUTPUT_DIR/assets/generated/manifest.json"'
    )

    error = detect_pptx_image_status_command_bypass(
        command,
        workspace_dir=str(tmp_path),
        runtime_env={"BOX_AGENT_OUTPUT_DIR": str(tmp_path)},
    )

    assert error is not None
    assert "reason_code=PPTX_IMAGE_STATUS_MANIFEST_SCOPE" in error
    assert str(tmp_path) not in error


def test_rejects_powershell_node_variable_without_call_operator(tmp_path: Path):
    command = (
        f'"$env:BOX_AGENT_NODE" {shlex.quote(str(_SYNC_IMAGE_STATUS_SCRIPT))} '
        "assets/generated/manifest.json"
    )

    error = detect_pptx_image_status_command_bypass(
        command,
        workspace_dir=str(tmp_path),
        runtime_env={"BOX_AGENT_OUTPUT_DIR": str(tmp_path)},
        shell_style="powershell",
    )

    assert error is not None
    assert "reason_code=PPTX_IMAGE_STATUS_COMMAND_SHAPE" in error


def test_reports_image_status_parse_error_without_echoing_command(tmp_path: Path):
    command = 'node "sync_image_manifest_status.js assets/generated/manifest.json'

    error = detect_pptx_image_status_command_bypass(
        command,
        workspace_dir=str(tmp_path),
        runtime_env={"BOX_AGENT_OUTPUT_DIR": str(tmp_path)},
    )

    assert error is not None
    assert "reason_code=PPTX_IMAGE_STATUS_PARSE_ERROR" in error
    assert command not in error


def test_reports_missing_image_status_runtime_context() -> None:
    command = _image_status_command(Path("unused"))

    error = detect_pptx_image_status_command_bypass(
        command,
        workspace_dir=None,
        runtime_env=None,
    )

    assert error is not None
    assert "reason_code=PPTX_IMAGE_STATUS_RUNTIME_CONTEXT" in error


def test_allows_explicit_presentation_directory_and_ignores_legacy_env(tmp_path: Path):
    presentation_dir = tmp_path / "deck-task"
    command = _image_status_command(
        presentation_dir,
        manifest_path=Path("assets/generated/manifest.json"),
    )
    command = f"cd {shlex.quote(str(presentation_dir))} && {command}"

    error = detect_pptx_image_status_command_bypass(
        command,
        workspace_dir=str(tmp_path),
        runtime_env={"BOX_AGENT_OUTPUT_DIR": str(tmp_path / "ignored")},
    )

    assert error is None


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell quoting integration")
@pytest.mark.parametrize("shell_name", ["sh", "bash", "zsh"])
@pytest.mark.parametrize(
    ("directory_word", "directory_name"),
    [
        ("growth50%", "growth50%"),
        ('"growth50%"', "growth50%"),
        ("'deck $5 `v1'", "deck $5 `v1"),
        (r"deck\ \$5\ \`v1", "deck $5 `v1"),
        (r'"deck \$5 \`v1"', "deck $5 `v1"),
        ("'deck O'\"'\"'Brien'", "deck O'Brien"),
        (
            "'deck $5; $(touch NEVER) [draft] O'\"'\"'Brien'",
            "deck $5; $(touch NEVER) [draft] O'Brien",
        ),
        (r'deck\ \"quote\"', 'deck "quote"'),
    ],
)
def test_posix_image_status_literal_paths_match_shell_arguments(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    shell_name: str,
    directory_word: str,
    directory_name: str,
):
    shell = shutil.which(shell_name)
    if shell is None:
        pytest.skip(f"{shell_name} is required for the shell-argument probe")
    task_dir = tmp_path / directory_name
    task_dir.mkdir()
    script = tmp_path / "runtime O'Brien $5 `v1" / "sync_image_manifest_status.js"
    script.parent.mkdir()
    marker = tmp_path / "called.json"
    # Python acts as Node so the test inspects the shell's cwd and argv without
    # depending on Node or executing the real manifest synchronizer.
    script.write_text(
        "import json, sys\nfrom pathlib import Path\n"
        f"Path({str(marker)!r}).write_text(json.dumps([str(Path.cwd()), sys.argv[1:]]))\n",
        encoding="utf-8",
    )
    monkeypatch.setattr("box_agent.tools.pptx_safety._SYNC_IMAGE_STATUS_SCRIPT", script)
    command = (
        f"cd {shlex.quote(str(tmp_path))}/{directory_word} && "
        f'"$BOX_AGENT_NODE" {shlex.quote(str(script))} '
        "assets/generated/manifest.json"
    )

    assert detect_pptx_image_status_command_bypass(
        command, workspace_dir=str(tmp_path), runtime_env=None,
    ) is None
    result = subprocess.run(
        [shell, "-c", command],
        cwd=tmp_path,
        env={**os.environ, "BOX_AGENT_NODE": sys.executable},
        capture_output=True, text=True, timeout=15, check=False,
    )

    assert result.returncode == 0, result.stderr
    assert json.loads(marker.read_text()) == [
        str(task_dir), ["assets/generated/manifest.json"],
    ]
    assert not (tmp_path / "NEVER").exists()
    assert not (task_dir / "NEVER").exists()


@pytest.mark.parametrize(
    "directory_word",
    [
        "$TASK_DIR", '"$TASK_DIR"', "${TASK_DIR}", '"${TASK_DIR}"',
        "${TASK_DIR:-deck}", "$(printf deck)", '"$(printf deck)"',
        "`printf deck`", '"`printf deck`"',
        "deck*", "deck?", "deck[12]", "deck{1,2}", "~",
        "deck;echo bypass", "deck>redirected", "'deck' || true",
    ],
)
def test_posix_image_status_rejects_nonliteral_directory_words(
    tmp_path: Path, directory_word: str,
):
    command = (
        f"cd {directory_word} && node {shlex.quote(str(_SYNC_IMAGE_STATUS_SCRIPT))} "
        "assets/generated/manifest.json"
    )

    assert detect_pptx_image_status_command_bypass(
        command, workspace_dir=str(tmp_path), runtime_env=None,
    ) is not None


@pytest.mark.parametrize(
    "node_word",
    [
        "'$BOX_AGENT_NODE'", r"\$BOX_AGENT_NODE", r'"\$BOX_AGENT_NODE"',
        "$CUSTOM_NODE", '"$(printf node)"', "`printf node`",
    ],
)
def test_posix_image_status_rejects_untrusted_executable_expansion(
    tmp_path: Path, node_word: str,
):
    command = _image_status_command(tmp_path, node_token=node_word)

    assert detect_pptx_image_status_command_bypass(
        command, workspace_dir=str(tmp_path), runtime_env=None,
    ) is not None


@pytest.mark.parametrize("field", ["script", "manifest"])
@pytest.mark.parametrize("unsafe_word", ['"$FILE"', '"$(printf file)"', "`printf file`"])
def test_posix_image_status_rejects_expansion_in_file_arguments(
    tmp_path: Path, field: str, unsafe_word: str,
):
    # Keep the synchronizer name visible even when replacing its argument.
    script = (
        unsafe_word + "/sync_image_manifest_status.js"
        if field == "script"
        else shlex.quote(str(_SYNC_IMAGE_STATUS_SCRIPT))
    )
    manifest = unsafe_word if field == "manifest" else "assets/generated/manifest.json"

    assert detect_pptx_image_status_command_bypass(
        f"node {script} {manifest}", workspace_dir=str(tmp_path), runtime_env=None,
    ) is not None


@pytest.mark.parametrize("suffix", [">redirected", "2>redirected", ";echo bypass", "|cat"])
def test_posix_image_status_rejects_attached_shell_operators(tmp_path: Path, suffix: str):
    command = _image_status_command(tmp_path) + suffix

    assert detect_pptx_image_status_command_bypass(
        command, workspace_dir=str(tmp_path), runtime_env=None,
    ) is not None


def test_rejects_unexpanded_output_dir_in_image_status_cd(tmp_path: Path):
    command = _image_status_command(
        tmp_path,
        manifest_path=Path("assets/generated/manifest.json"),
    )
    command = f'cd "$BOX_AGENT_OUTPUT_DIR" && {command}'

    error = detect_pptx_image_status_command_bypass(
        command,
        workspace_dir=str(tmp_path),
        runtime_env={"BOX_AGENT_OUTPUT_DIR": str(tmp_path)},
    )

    assert error is not None
    assert "reason_code=PPTX_IMAGE_STATUS_PRESENTATION_DIR" in error
    assert str(tmp_path) not in error


@pytest.mark.parametrize("wrong_target", ["script", "manifest"])
@pytest.mark.asyncio
async def test_blocks_untrusted_pptx_image_status_paths(
    tmp_path: Path,
    wrong_target: str,
):
    script_path = (
        tmp_path / "sync_image_manifest_status.js"
        if wrong_target == "script"
        else _SYNC_IMAGE_STATUS_SCRIPT
    )
    manifest_path = (
        tmp_path / "manifest.json"
        if wrong_target == "manifest"
        else tmp_path / "assets" / "generated" / "manifest.json"
    )
    bash_tool = BashTool(
        workspace_dir=str(tmp_path),
        runtime_env={"BOX_AGENT_OUTPUT_DIR": str(tmp_path)},
    )

    result = await bash_tool.execute(
        command=_image_status_command(
            tmp_path,
            script_path=script_path,
            manifest_path=manifest_path,
        )
    )

    assert result.success is False
    assert result.exit_code == 1
    assert "PPTX image-status synchronization blocked" in result.error
    expected_reason = (
        "PPTX_IMAGE_STATUS_SCRIPT_IDENTITY"
        if wrong_target == "script"
        else "PPTX_IMAGE_STATUS_MANIFEST_SCOPE"
    )
    assert f"reason_code={expected_reason}" in result.error


def test_image_status_rejection_does_not_disclose_local_paths(tmp_path: Path):
    untrusted_script = tmp_path / "private" / "sync_image_manifest_status.js"
    command = _image_status_command(tmp_path, script_path=untrusted_script)

    error = detect_pptx_image_status_command_bypass(
        command,
        workspace_dir=str(tmp_path),
        runtime_env={"BOX_AGENT_OUTPUT_DIR": str(tmp_path)},
    )

    assert error is not None
    assert "reason_code=PPTX_IMAGE_STATUS_SCRIPT_IDENTITY" in error
    assert str(untrusted_script) not in error
    assert str(_SYNC_IMAGE_STATUS_SCRIPT) not in error


@pytest.mark.asyncio
async def test_command_timeout():
    """Test command timeout when background promotion is disabled."""
    print("\n=== Testing Command Timeout ===")

    bash_tool = BashTool(promote_on_timeout=False)
    result = await bash_tool.execute(command="sleep 10", timeout=1)

    assert not result.success
    assert "timed out" in result.error.lower()
    assert result.exit_code == -1
    print(f"Timeout error: {result.error}")


@pytest.mark.asyncio
async def test_background_command():
    """Test running a command in the background."""
    print("\n=== Testing Background Command ===")

    bash_tool = BashTool()
    result = await bash_tool.execute(
        command="for i in 1 2 3; do echo 'Line '$i; sleep 0.5; done", run_in_background=True
    )

    assert result.success
    assert result.bash_id is not None
    assert "Background job started" in result.stdout

    bash_id = result.bash_id
    print(f"Background job started with ID: {bash_id}")

    # Wait a bit for output
    await asyncio.sleep(1)

    # Check output
    job_output_tool = JobOutputTool()
    output_result = await job_output_tool.execute(job_id=bash_id)

    assert output_result.success
    print(f"Output:\n{output_result.content}")

    # Clean up - terminate the background process
    job_kill_tool = JobKillTool()
    kill_result = await job_kill_tool.execute(job_id=bash_id)
    assert kill_result.success
    print("Background process terminated")


@pytest.mark.asyncio
async def test_background_processes_are_scoped_and_cleaned_by_owner():
    owner_a = BashTool(process_owner_id="session-a")
    owner_b = BashTool(process_owner_id="session-b")
    started = await owner_a.execute(command="sleep 100", run_in_background=True)
    assert started.success
    assert started.bash_id is not None

    try:
        hidden = await JobOutputTool(process_owner_id="session-b").execute(
            job_id=started.bash_id
        )
        assert hidden.success is False
        assert "Available: none" in hidden.error

        cleaned = await owner_a.cleanup_background_processes()
        assert cleaned == [started.bash_id]
        assert BackgroundShellManager.get(started.bash_id) is None
        assert await owner_a.cleanup_background_processes() == []
    finally:
        await owner_a.cleanup_background_processes()
        await owner_b.cleanup_background_processes()


@pytest.mark.asyncio
@pytest.mark.parametrize("owner", ["a", "b", None])
async def test_job_kill_missing_job_lists_only_callers_available_ids(owner):
    registry = BackgroundJobRegistry()
    registry.register_job(kind="bash", label="a", owner_id="a", job_id="a-shell")
    registry.register_job(kind="bash", label="b", owner_id="b", job_id="b-shell")
    result = await JobKillTool(job_registry=registry, process_owner_id=owner).execute(job_id="missing")

    assert not result.success
    expected = ["a-shell", "b-shell"] if owner is None else [f"{owner}-shell"]
    assert result.error == f"Job not found: missing. Available: {expected}"


@pytest.mark.asyncio
async def test_turn_cleanup_preserves_runtime_background_process():
    tool = BashTool(process_owner_id="session-lifetimes")
    turn_process = await tool.execute(
        command="sleep 100",
        run_in_background=True,
    )
    runtime_process = await tool.execute(
        command="sleep 100",
        run_in_background=True,
        lifetime=BASH_LIFETIME_RUNTIME,
    )

    try:
        assert turn_process.lifetime == BASH_LIFETIME_TURN
        assert runtime_process.lifetime == BASH_LIFETIME_RUNTIME
        assert "[will_survive_turn_end]:\nfalse" in turn_process.content
        assert "[will_survive_turn_end]:\ntrue" in runtime_process.content

        cleaned = await tool.cleanup_background_processes(
            lifetime=BASH_LIFETIME_TURN
        )

        assert cleaned == [turn_process.bash_id]
        assert BackgroundShellManager.get(turn_process.bash_id) is None
        assert BackgroundShellManager.get(runtime_process.bash_id) is not None

        output = await JobOutputTool(
            process_owner_id="session-lifetimes"
        ).execute(job_id=runtime_process.bash_id)
        assert output.success is True
        assert output.raw_output["job"]["lifetime"] == BASH_LIFETIME_RUNTIME
    finally:
        await tool.cleanup_background_processes()


@pytest.mark.asyncio
async def test_runtime_lifetime_requires_background_execution():
    tool = BashTool()

    result = await tool.execute(
        command="echo no",
        lifetime=BASH_LIFETIME_RUNTIME,
    )

    assert result.success is False
    assert "requires run_in_background=true" in result.error
    assert tool.parameters["properties"]["lifetime"]["enum"] == [
        BASH_LIFETIME_TURN,
        BASH_LIFETIME_RUNTIME,
    ]


@pytest.mark.asyncio
async def test_runtime_cleanup_terminates_all_background_lifetimes():
    owner_a = BashTool(process_owner_id="runtime-owner-a")
    owner_b = BashTool(process_owner_id="runtime-owner-b")
    first = await owner_a.execute(
        command="sleep 100",
        run_in_background=True,
        lifetime=BASH_LIFETIME_RUNTIME,
    )
    second = await owner_b.execute(
        command="sleep 100",
        run_in_background=True,
    )

    try:
        terminated = await BackgroundShellManager.terminate_all()

        assert set(terminated) == {first.bash_id, second.bash_id}
        assert BackgroundShellManager.get_available_ids() == []
    finally:
        await BackgroundShellManager.terminate_all()


@pytest.mark.asyncio
@pytest.mark.skipif(os.name == "nt", reason="process-group assertion is POSIX-specific")
async def test_owner_cleanup_kills_grandchild_after_shell_wrapper_exits():
    tool = BashTool(process_owner_id="session-grandchild")
    started = await tool.execute(command="sleep 100 &", run_in_background=True)
    assert started.success
    shell = BackgroundShellManager.get(started.bash_id)
    assert shell is not None
    process_group_id = shell.process.pid

    try:
        await asyncio.sleep(0.1)
        assert await tool.cleanup_background_processes() == [started.bash_id]
        with pytest.raises(ProcessLookupError):
            os.killpg(process_group_id, 0)
    finally:
        await tool.cleanup_background_processes()


@pytest.mark.asyncio
async def test_job_output_monitoring():
    """Test monitoring background command output."""
    print("\n=== Testing Output Monitoring ===")

    bash_tool = BashTool()

    # Start background command
    result = await bash_tool.execute(
        command="for i in 1 2 3 4 5; do echo 'Line '$i; sleep 0.5; done", run_in_background=True
    )

    assert result.success
    bash_id = result.bash_id
    print(f"Started background command: {bash_id}")

    job_output_tool = JobOutputTool()

    # Check output multiple times (incremental output)
    for i in range(3):
        await asyncio.sleep(1)
        output_result = await job_output_tool.execute(job_id=bash_id)
        assert output_result.success
        print(f"\n--- Check #{i + 1} ---")
        print(f"Output:\n{output_result.content}")

    # Clean up
    job_kill_tool = JobKillTool()
    await job_kill_tool.execute(job_id=bash_id)


@pytest.mark.asyncio
async def test_job_output_with_filter():
    """Test job_output with regex filter."""
    print("\n=== Testing Output Filter ===")

    bash_tool = BashTool()

    # Start background command
    result = await bash_tool.execute(
        command="for i in 1 2 3 4 5; do echo 'Line '$i; sleep 0.3; done", run_in_background=True
    )

    assert result.success
    bash_id = result.bash_id

    # Wait for some output
    await asyncio.sleep(2)

    # Get filtered output (only lines with "Line 2" or "Line 4")
    job_output_tool = JobOutputTool()
    output_result = await job_output_tool.execute(job_id=bash_id, filter_str="Line [24]")

    assert output_result.success
    print(f"Filtered output:\n{output_result.content}")

    # Clean up
    job_kill_tool = JobKillTool()
    await job_kill_tool.execute(job_id=bash_id)


@pytest.mark.asyncio
async def test_job_kill():
    """Test terminating a background command."""
    print("\n=== Testing Job Kill ===")

    bash_tool = BashTool()

    # Start a long-running background command
    result = await bash_tool.execute(command="sleep 100", run_in_background=True)

    assert result.success
    bash_id = result.bash_id
    print(f"Started long-running command: {bash_id}")

    # Verify it's running
    await asyncio.sleep(0.5)
    bg_shell = BackgroundShellManager.get(bash_id)
    assert bg_shell is not None
    assert bg_shell.status == "running"

    # Kill it
    job_kill_tool = JobKillTool()
    kill_result = await job_kill_tool.execute(job_id=bash_id)

    assert kill_result.success
    assert kill_result.raw_output["job"]["jobId"] == bash_id
    print(f"Kill result:\n{kill_result.content}")

    # Verify it's removed from manager
    bg_shell = BackgroundShellManager.get(bash_id)
    assert bg_shell is None


@pytest.mark.asyncio
async def test_job_kill_nonexistent():
    """Test killing a non-existent job."""
    print("\n=== Testing Kill Non-existent Job ===")

    job_kill_tool = JobKillTool()
    result = await job_kill_tool.execute(job_id="nonexistent123")

    assert not result.success
    assert "not found" in result.error.lower()
    print(f"Expected error: {result.error}")


@pytest.mark.asyncio
async def test_job_output_nonexistent():
    """Test getting output from non-existent job."""
    print("\n=== Testing Output From Non-existent Job ===")

    job_output_tool = JobOutputTool()
    result = await job_output_tool.execute(job_id="nonexistent123")

    assert not result.success
    assert "not found" in result.error.lower()
    print(f"Expected error: {result.error}")


@pytest.mark.asyncio
async def test_multiple_background_commands():
    """Test running multiple background commands simultaneously."""
    print("\n=== Testing Multiple Background Commands ===")

    bash_tool = BashTool()

    # Start multiple background commands
    bash_ids = []
    for i in range(3):
        result = await bash_tool.execute(
            command=f"for j in 1 2 3; do echo 'Command {i + 1} Line '$j; sleep 0.5; done", run_in_background=True
        )
        assert result.success
        bash_ids.append(result.bash_id)
        print(f"Started command {i + 1}: {result.bash_id}")

    # Wait and check all commands
    await asyncio.sleep(1)

    job_output_tool = JobOutputTool()
    for bash_id in bash_ids:
        output_result = await job_output_tool.execute(job_id=bash_id)
        assert output_result.success
        print(f"\nOutput for {bash_id}:\n{output_result.content[:100]}...")

    # Clean up all
    job_kill_tool = JobKillTool()
    for bash_id in bash_ids:
        await job_kill_tool.execute(job_id=bash_id)

    print("All background processes cleaned up")


@pytest.mark.asyncio
async def test_timeout_validation():
    """Test timeout parameter validation."""
    print("\n=== Testing Timeout Validation ===")

    bash_tool = BashTool(default_timeout_seconds=300, max_timeout_seconds=1200)

    # Test with timeout above the configured maximum (should be capped).
    result = await bash_tool.execute(command="echo 'test'", timeout=5000)
    assert result.success
    print("Timeout above configured maximum handled correctly")

    # Test with timeout < 1 (should use the configured default).
    result = await bash_tool.execute(command="echo 'test'", timeout=0)
    assert result.success
    print("Timeout < 1 handled correctly")


def test_timeout_schema_uses_configured_bounds():
    bash_tool = BashTool(default_timeout_seconds=450, max_timeout_seconds=1800)

    timeout_schema = bash_tool.parameters["properties"]["timeout"]
    assert timeout_schema["default"] == 450
    assert timeout_schema["minimum"] == 1
    assert timeout_schema["maximum"] == 1800
    assert "default: 450, max: 1800" in bash_tool.description


def test_timeout_constructor_rejects_inverted_bounds():
    with pytest.raises(
        ValueError,
        match="max_timeout_seconds cannot be lower than default_timeout_seconds",
    ):
        BashTool(default_timeout_seconds=600, max_timeout_seconds=300)


@pytest.mark.asyncio
async def test_unix_login_shell_attribute():
    """On Unix, BashTool should have _login_shell from $SHELL."""
    import platform
    if platform.system() == "Windows":
        pytest.skip("Unix-only test")

    bash_tool = BashTool()
    assert hasattr(bash_tool, "_login_shell")
    assert bash_tool._login_shell  # non-empty


@pytest.mark.asyncio
async def test_unix_login_shell_execution():
    """On Unix, commands should run through the login shell."""
    import os
    import platform
    if platform.system() == "Windows":
        pytest.skip("Unix-only test")

    bash_tool = BashTool()
    # The login shell should provide a functional environment
    result = await bash_tool.execute(command="echo ok")
    assert result.success
    assert "ok" in result.stdout


def test_resolve_login_shell_posix():
    """An interactive shell never changes the advertised Bash contract."""
    import os
    import platform
    if platform.system() == "Windows":
        pytest.skip("Unix-only test")

    from box_agent.tools.bash_tool import _resolve_login_shell

    # Only test shells that actually exist on this system
    for shell in ("/bin/bash", "/bin/zsh", "/usr/bin/zsh", "/bin/sh", "/bin/dash"):
        if os.access(shell, os.X_OK):
            with unittest.mock.patch.dict(os.environ, {"SHELL": shell}):
                assert Path(_resolve_login_shell()).name == "bash"


def test_resolve_login_shell_non_posix_falls_back():
    """Non-POSIX shells (fish, csh, etc.) should fall back."""
    import os
    import platform
    if platform.system() == "Windows":
        pytest.skip("Unix-only test")

    from box_agent.tools.bash_tool import _resolve_login_shell

    for shell in ("/usr/bin/fish", "/bin/csh", "/bin/tcsh"):
        with unittest.mock.patch.dict(os.environ, {"SHELL": shell}):
            result = _resolve_login_shell()
            assert result in ("/bin/bash", "/bin/sh")


def test_resolve_login_shell_stale_path_falls_back():
    """Stale/nonexistent $SHELL path should fall back to /bin/bash or /bin/sh."""
    import os
    import platform
    if platform.system() == "Windows":
        pytest.skip("Unix-only test")

    from box_agent.tools.bash_tool import _resolve_login_shell

    with unittest.mock.patch.dict(os.environ, {"SHELL": "/nix/store/xxx-bash-5.2/bin/bash"}):
        result = _resolve_login_shell()
        assert result in ("/bin/bash", "/bin/sh")


def test_sandbox_venv_skips_login_shell():
    """When sandbox_venv_path is set, login shell flag must be disabled."""
    import platform
    import tempfile
    if platform.system() == "Windows":
        pytest.skip("Unix-only test")

    with tempfile.TemporaryDirectory() as venv_dir:
        # Create a fake bin dir so the path looks real
        import os
        os.makedirs(os.path.join(venv_dir, "bin"), exist_ok=True)

        tool = BashTool(sandbox_venv_path=venv_dir)
        assert tool._use_login_shell is False
        assert tool._subprocess_env is not None
        assert tool._subprocess_env["VIRTUAL_ENV"] == venv_dir
        assert tool._subprocess_env["PATH"].split(os.pathsep)[0] == os.path.join(venv_dir, "bin")


def test_sandbox_runtime_env_injected_when_python_exists():
    """Runtime env exposes the sandbox Python vars without changing venv behavior."""
    import os
    import platform
    import tempfile
    if platform.system() == "Windows":
        pytest.skip("Unix-only test")

    with tempfile.TemporaryDirectory() as venv_dir:
        bin_dir = os.path.join(venv_dir, "bin")
        os.makedirs(bin_dir, exist_ok=True)
        python_path = os.path.join(bin_dir, "python")
        with open(python_path, "w", encoding="utf-8") as f:
            f.write("#!/bin/sh\nexit 0\n")
        os.chmod(python_path, 0o755)

        tool = BashTool(
            sandbox_venv_path=venv_dir,
            runtime_env={
                "BOX_AGENT_PYTHON": python_path,
                "BOX_AGENT_PYTHON3": python_path,
            },
        )

        assert tool._subprocess_env is not None
        assert tool._subprocess_env["BOX_AGENT_PYTHON"] == python_path
        assert tool._subprocess_env["BOX_AGENT_PYTHON3"] == python_path
        assert tool._subprocess_env["PATH"].split(os.pathsep)[0] == bin_dir


def test_empty_runtime_env_does_not_inject_python_vars():
    tool = BashTool(runtime_env={})
    if tool._subprocess_env is not None:
        assert "BOX_AGENT_PYTHON" not in tool._subprocess_env
        assert "BOX_AGENT_PYTHON3" not in tool._subprocess_env


def test_legacy_output_env_is_removed_from_bash_subprocesses(monkeypatch, tmp_path):
    monkeypatch.setenv("BOX_AGENT_OUTPUT_DIR", str(tmp_path / "ignored"))

    inherited = BashTool()
    supplied = BashTool(runtime_env={"BOX_AGENT_OUTPUT_DIR": str(tmp_path / "also-ignored")})

    assert inherited._subprocess_env is not None
    assert "BOX_AGENT_OUTPUT_DIR" not in inherited._subprocess_env
    assert supplied._subprocess_env is not None
    assert "BOX_AGENT_OUTPUT_DIR" not in supplied._subprocess_env


def test_posix_description_uses_injected_python_and_explains_temporary_files(monkeypatch):
    monkeypatch.setattr(bash_tool_module.platform, "system", lambda: "Linux")
    monkeypatch.setattr(bash_tool_module, "_resolve_login_shell", lambda: "/bin/bash")
    description = BashTool(
        runtime_env={"BOX_AGENT_PYTHON": "/runtime/python"}
    ).description

    assert '"$BOX_AGENT_PYTHON" -u -m http.server' in description
    assert "Outside scratch, declare temporary_files before creation" in description
    assert "Use only application-managed Python, Node and Git" in description
    assert "prepare the managed Python through local_environment" in description
    assert "otherwise check for an available Python executable" not in description
    assert '"${BOX_AGENT_PYTHON:-python3}" -u -m http.server' not in description


@pytest.mark.parametrize("system", ["Darwin", "Linux", "Windows"])
def test_model_schemas_explain_strings_encoding_only_on_macos(monkeypatch, system):
    monkeypatch.setattr(bash_tool_module.platform, "system", lambda: system)
    monkeypatch.setattr(bash_tool_module, "bundled_win_bash", lambda: None)
    monkeypatch.setattr(bash_tool_module, "_resolve_login_shell", lambda: "/bin/bash")
    tool = BashTool()

    for description in (
        tool.to_schema()["description"],
        tool.to_openai_schema()["function"]["description"],
    ):
        if system == "Darwin":
            assert "macOS system strings" in description
            assert "-e, -el, -e l or --encoding" in description
            assert "execute_code or application-managed Python" in description
            assert "lose Unicode text" in description
            assert "do not establish document structure or page order" in description
        else:
            assert "macOS system strings" not in description
        assert ("Execute PowerShell commands" in description) == (system == "Windows")


@pytest.mark.skipif(sys.platform != "darwin", reason="Checks the actual macOS strings implementation")
@pytest.mark.asyncio
async def test_macos_strings_failure_keeps_encoding_option_and_diagnostics(tmp_path):
    source = tmp_path / "text.bin"
    payload = "Unicode marker \u4e2d\u6587\u65e5\u672c\u8a9e".encode("utf-16le")
    source.write_bytes(payload)

    result = await BashTool(workspace_dir=str(tmp_path), non_interactive=True).execute(
        command="/usr/bin/strings -a -e l text.bin | head -10"
    )

    assert result.success is False
    assert result.exit_code == 1
    assert "unknown flag: -e" in result.stderr
    assert result.error == "Command failed with exit code 1"
    assert result.model_context.count("unknown flag: -e") == 1
    assert result.error in result.model_context
    assert source.read_bytes() == payload


@pytest.mark.skipif(sys.platform == "win32", reason="Exercises the POSIX converter denial path")
@pytest.mark.asyncio
async def test_denied_converter_stays_blocked_while_readonly_text_fallback_runs(tmp_path):
    from box_agent.runtime import invoke_tool_with_permissions
    from box_agent.tools.permissions import CapabilityPolicy, GrantStore, PermissionEngine

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    converter = tmp_path / "soffice"
    side_effect = workspace / "converter-ran"
    converter.write_text(f"#!/bin/sh\ntouch {shlex.quote(str(side_effect))}\n")
    converter.chmod(0o755)
    source = workspace / "source.ppt"
    payload = b"\x00" + "Fallback marker \u4e2d\u6587\u65e5\u672c\u8a9e".encode("utf-16le") + b"\x00\x00"
    source.write_bytes(payload)
    helper = (
        Path(__file__).resolve().parents[1] / "box_agent" / "skills"
        / "data-analysis-workflow" / "scripts" / "extract_binary_strings.py"
    )
    shutil.copyfile(helper, workspace / "extract_binary_strings.py")
    permissions = PermissionEngine(
        CapabilityPolicy(filesystem_scope="session_workspace", session_workspace_root=str(workspace)),
        workspace,
        grant_store=GrantStore(),
    )
    # Keep the fixture outside the workspace but within the mock user's home,
    # where the real policy offers a permission request instead of a hard deny.
    permissions._home_dir = tmp_path.resolve()
    tool = BashTool(
        workspace_dir=str(workspace), allow_full_access=False, non_interactive=True,
        permission_engine=permissions, runtime_env={"BOX_AGENT_PYTHON": sys.executable},
    )

    class RejectConverter:
        calls = 0

        async def negotiate(self, request):
            self.calls += 1
            return False

    reject = RejectConverter()
    denied, decision = await invoke_tool_with_permissions(
        tool, {"command": f"{shlex.quote(str(converter))} --headless source.ppt"},
        permission_negotiator=reject,
    )
    assert denied.success is False
    assert decision["decision"] == "denied"
    assert reject.calls == 1
    assert not side_effect.exists()

    recovered = await tool.execute(
        command='"$BOX_AGENT_PYTHON" -I -S extract_binary_strings.py source.ppt'
    )
    assert recovered.success is True, recovered.error
    candidates = json.loads(recovered.stdout)["candidates"]
    assert any(item["text"] == "Fallback marker \u4e2d\u6587\u65e5\u672c\u8a9e" for item in candidates)
    assert source.read_bytes() == payload
    assert not side_effect.exists()


@pytest.mark.parametrize("platform", ["Windows", "Linux"])
def test_shell_installation_advice_respects_user_prohibitions(monkeypatch, platform):
    monkeypatch.setattr("platform.system", lambda: platform)
    tool = BashTool()
    tool._bundled_win_bash = None
    description = tool.description

    assert "If the user forbids installation" in description
    assert "including automatic downloads by npx/uvx" in description
    assert "Read-only version/import/location probes remain allowed" in description
    assert "npm install ; npm test" not in description
    assert "npm install && npm test" not in description


@pytest.mark.parametrize("windows", [False, True])
def test_description_prefers_dedicated_search_tools_over_shell_search(
    monkeypatch, windows
):
    monkeypatch.setattr(
        bash_tool_module.platform, "system", lambda: "Windows" if windows else "Linux"
    )
    monkeypatch.setattr(bash_tool_module, "bundled_win_bash", lambda: None)
    # Description checks must not require a Unix Bash on the host (e.g. Windows CI).
    monkeypatch.setattr(bash_tool_module, "_resolve_login_shell", lambda: "/bin/bash")
    description = BashTool().description

    assert "use glob/grep when available or search_files" in description
    assert "Use bash rg only for specialized operations" in description
    assert "Do NOT use grep/rg/find/ls" not in description
    expected_listing = (
        "Get-ChildItem -Name" if windows else "find . -mindepth 1 -maxdepth 1 -print"
    )
    assert expected_listing in description
    assert "Do NOT use grep/find/ls to search or list files" not in description


@pytest.mark.asyncio
async def test_malformed_runtime_fallback_fails_without_approval():
    tool = BashTool(runtime_env={"BOX_AGENT_PYTHON": "/runtime/python"})

    result = await tool.execute(command='"$BOX_AGENT_PYTHON:-python3" -c "print(1)"')

    assert not result.success
    assert result.exit_code == 1
    assert "BASH_INVALID_RUNTIME_EXECUTABLE" in result.error
    assert '"$BOX_AGENT_PYTHON"' in result.error
    assert result.permission_request is None


@pytest.mark.asyncio
async def test_reserved_scratch_subdirectory_can_be_removed_without_approval(tmp_path):
    scratch = tmp_path / "scratch"
    preview = scratch / "preview_shots"
    preview.mkdir(parents=True)
    (preview / "frame.png").write_bytes(b"frame")
    tool = BashTool(workspace_dir=str(tmp_path), runtime_env={"BOX_AGENT_SCRATCH_DIR": str(scratch)})

    assert preview.resolve().is_relative_to(tmp_path.resolve())
    command = (
        'Remove-Item -LiteralPath "$env:BOX_AGENT_SCRATCH_DIR/preview_shots" -Recurse -Force'
        if os.name == "nt" else 'rm -rf "$BOX_AGENT_SCRATCH_DIR/preview_shots"'
    )
    result = await tool.execute(command=command)

    assert result.success, result.error
    assert result.permission_request is None
    assert not preview.exists()


@pytest.mark.skipif(os.name == "nt", reason="POSIX shell executable fixture")
@pytest.mark.asyncio
async def test_literal_executable_path_runs_repeatedly_without_safety_approval(tmp_path):
    executable = tmp_path / "浏览器 Chrome for Testing"
    executable.write_text("#!/bin/sh\nprintf 'rendered\\n'\n", encoding="utf-8")
    executable.chmod(0o755)
    command = (
        f"cd {shlex.quote(str(tmp_path))} && CH={shlex.quote(str(executable))} "
        '&& "$CH" --headless --screenshot=shot.png'
    )
    tool = BashTool(workspace_dir=str(tmp_path), non_interactive=True)

    for _ in range(2):
        result = await tool.execute(command=command)
        assert result.success, result.error
        assert result.stdout.strip() == "rendered"
        assert result.permission_request is None


@pytest.mark.skipif(os.name == "nt", reason="POSIX shell syntax")
@pytest.mark.asyncio
async def test_home_executable_help_runs_without_safety_approval(tmp_path):
    home_dir = tmp_path / "测试 User"
    executable = home_dir / ".local" / "bin" / "douyin-open-cli"
    executable.parent.mkdir(parents=True)
    executable.write_text('#!/bin/sh\nprintf "%s\\n" "$*"\n', encoding="utf-8")
    executable.chmod(0o755)
    tool = BashTool(
        workspace_dir=str(tmp_path),
        runtime_env={"HOME": str(home_dir)},
        non_interactive=True,
    )
    tool._use_login_shell = False

    result = await tool.execute(command='"$HOME/.local/bin/douyin-open-cli" video list -h 2>&1')

    assert result.success, result.error
    assert result.stdout.strip() == "video list -h"
    assert result.permission_request is None


@pytest.mark.skipif(os.name == "nt", reason="POSIX shell syntax")
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "command",
    [
        '"$HOME/.local/bin/douyin-open-cli" video list -h 2>&1',
        '"${HOME}/.local/bin/douyin-open-cli" video list -h 2>&1',
        '${HOME}/.local/bin/douyin-open-cli video list -h',
        '"${HOME}"/.local/bin/douyin-open-cli video list -h',
        '"$HOME"/.local/bin/douyin-open-cli video list -h',
    ],
)
async def test_home_executable_still_requires_outside_workspace_permission(tmp_path, monkeypatch, command):
    from box_agent.tools.permissions import CapabilityPolicy, GrantStore, PermissionEngine

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setenv("HOME", str(tmp_path))
    engine = PermissionEngine(
        CapabilityPolicy(
            filesystem_scope="session_workspace",
            session_workspace_root=str(workspace),
        ),
        workspace,
        grant_store=GrantStore(),
    )
    engine._home_dir = tmp_path.resolve()
    tool = BashTool(
        workspace_dir=str(workspace),
        allow_full_access=False,
        permission_engine=engine,
        non_interactive=True,
    )
    with (
        unittest.mock.patch("asyncio.create_subprocess_exec", new_callable=unittest.mock.AsyncMock) as launch_exec,
        unittest.mock.patch("asyncio.create_subprocess_shell", new_callable=unittest.mock.AsyncMock) as launch_shell,
    ):
        result = await tool.execute(command=command)

    assert result.permission_request is not None
    assert result.permission_request["scope"] == "filesystem"
    launch_exec.assert_not_called()
    launch_shell.assert_not_called()


@pytest.mark.skipif(os.name == "nt", reason="POSIX shell syntax")
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "command",
    [
        '"$HOME"/.local/bin/douyin-open-cli video list -h',
        '"${HOME}"/.local/bin/douyin-open-cli video list -h',
    ],
)
async def test_split_quoted_home_executable_runs_under_user_home_scope(tmp_path, monkeypatch, command):
    from box_agent.tools.permissions import CapabilityPolicy, GrantStore, PermissionEngine

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    executable = tmp_path / ".local" / "bin" / "douyin-open-cli"
    executable.parent.mkdir(parents=True)
    executable.write_text('#!/bin/sh\nprintf "%s\\n" "$*"\n', encoding="utf-8")
    executable.chmod(0o755)
    monkeypatch.setenv("HOME", str(tmp_path))
    engine = PermissionEngine(
        CapabilityPolicy(
            filesystem_scope="user_home",
            session_workspace_root=str(workspace),
        ),
        workspace,
        grant_store=GrantStore(),
    )
    engine._home_dir = tmp_path.resolve()
    tool = BashTool(
        workspace_dir=str(workspace),
        allow_full_access=False,
        permission_engine=engine,
        non_interactive=True,
    )
    tool._use_login_shell = False

    result = await tool.execute(command=command)

    assert result.success, result.error
    assert result.stdout.strip() == "video list -h"
    assert result.permission_request is None


@pytest.mark.skipif(os.name == "nt", reason="POSIX shell syntax")
@pytest.mark.asyncio
async def test_braced_home_executable_blocked_in_legacy_workspace_scope(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setenv("HOME", str(tmp_path))
    tool = BashTool(
        workspace_dir=str(workspace),
        allow_full_access=False,
        permission_engine=None,
        non_interactive=True,
    )
    with (
        unittest.mock.patch("asyncio.create_subprocess_exec", new_callable=unittest.mock.AsyncMock) as launch_exec,
        unittest.mock.patch("asyncio.create_subprocess_shell", new_callable=unittest.mock.AsyncMock) as launch_shell,
    ):
        result = await tool.execute(command='"${HOME}/.local/bin/douyin-open-cli" video list -h')

    assert not result.success
    assert "Command blocked:" in result.error
    launch_exec.assert_not_called()
    launch_shell.assert_not_called()


@pytest.mark.skipif(os.name == "nt", reason="POSIX shell syntax")
@pytest.mark.asyncio
async def test_dangerous_home_executable_requires_approval_before_launch(tmp_path):
    tool = BashTool(workspace_dir=str(tmp_path), non_interactive=True)
    with (
        unittest.mock.patch("asyncio.create_subprocess_exec", new_callable=unittest.mock.AsyncMock) as launch_exec,
        unittest.mock.patch("asyncio.create_subprocess_shell", new_callable=unittest.mock.AsyncMock) as launch_shell,
    ):
        result = await tool.execute(command='"$HOME/bin/rm" cache.tmp')

    assert result.permission_request is not None
    assert "rm: removes files/directories" in result.error
    launch_exec.assert_not_called()
    launch_shell.assert_not_called()


@pytest.mark.skipif(os.name == "nt", reason="POSIX shell syntax")
@pytest.mark.asyncio
async def test_ambiguous_dynamic_command_approval_remains_one_shot(tmp_path):
    tool = BashTool(workspace_dir=str(tmp_path), non_interactive=True)
    command = 'TOOL=echo; "$TOOL" hello'

    first = await tool.execute(command=command)
    assert first.permission_request is not None
    tool.approve_permission_request(first.permission_request)
    approved = await tool.execute(command=command)
    assert approved.success, approved.error
    assert approved.stdout.strip() == "hello"
    repeated = await tool.execute(command=command)
    assert repeated.permission_request is not None


@pytest.mark.skipif(os.name == "nt", reason="POSIX shell syntax")
@pytest.mark.asyncio
async def test_literal_path_to_dangerous_program_still_requires_approval(tmp_path):
    victim = tmp_path / "victim.txt"
    victim.write_text("keep", encoding="utf-8")
    tool = BashTool(workspace_dir=str(tmp_path), non_interactive=True)

    result = await tool.execute(command='TOOL=/bin/rm && "$TOOL" victim.txt')

    assert result.permission_request is not None
    assert victim.read_text(encoding="utf-8") == "keep"


@pytest.mark.skipif(os.name == "nt", reason="POSIX shell syntax")
@pytest.mark.asyncio
async def test_nested_double_quoted_disk_operation_requires_approval_before_launch(tmp_path):
    tool = BashTool(workspace_dir=str(tmp_path), non_interactive=True)
    # Both launch APIs are mocked so a detector regression cannot run diskutil.
    with (
        unittest.mock.patch("asyncio.create_subprocess_exec", new_callable=unittest.mock.AsyncMock) as launch_exec,
        unittest.mock.patch("asyncio.create_subprocess_shell", new_callable=unittest.mock.AsyncMock) as launch_shell,
    ):
        result = await tool.execute(command='OP=eraseDisk; bash -c "diskutil $OP APFS Scratch disk4"')
    assert result.permission_request is not None
    assert "diskutil erase" in result.error
    launch_exec.assert_not_called()
    launch_shell.assert_not_called()


@pytest.mark.skipif(os.name == "nt", reason="POSIX shell syntax")
@pytest.mark.asyncio
async def test_literal_executable_path_still_checks_outside_workspace(tmp_path):
    from box_agent.tools.permissions import CapabilityPolicy, GrantStore, PermissionEngine

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    executable = workspace / "reader"
    executable.write_text('#!/bin/sh\ncat "$1"\n', encoding="utf-8")
    executable.chmod(0o755)
    outside = tmp_path / "outside.txt"
    outside.write_text("private", encoding="utf-8")
    engine = PermissionEngine(
        CapabilityPolicy(
            filesystem_scope="session_workspace",
            session_workspace_root=str(workspace),
        ),
        workspace,
        grant_store=GrantStore(),
    )
    engine._home_dir = tmp_path.resolve()
    tool = BashTool(
        workspace_dir=str(workspace),
        allow_full_access=False,
        permission_engine=engine,
        non_interactive=True,
    )

    result = await tool.execute(
        command=f'TOOL={shlex.quote(str(executable))} && "$TOOL" {shlex.quote(str(outside))}'
    )

    assert result.permission_request is not None
    assert result.permission_request["scope"] == "filesystem"
    assert "private" not in result.stdout


@pytest.mark.asyncio
async def test_verified_runtime_node_reference_uses_shell_permission_policy(tmp_path):
    node_path = tmp_path / "node"
    node_path.write_text("#!/bin/sh\nprintf 'runtime-node-ok\\n'\n", encoding="utf-8")
    node_path.chmod(0o755)
    # Python provides a real executable fixture on Windows, where shell scripts
    # cannot stand in for node.exe. The contract is trusted executable routing.
    tool = BashTool(runtime_env={"BOX_AGENT_NODE": sys.executable if os.name == "nt" else str(node_path)})

    command = (
        '& "$env:BOX_AGENT_NODE" -c "print(\'runtime-node-ok\')"'
        if os.name == "nt" else "${BOX_AGENT_NODE:-node}"
    )
    result = await tool.execute(command=command)

    if os.name == "nt":
        # PowerShell environment invocations still require explicit approval.
        assert result.permission_request is not None
        tool.approve_permission_request(result.permission_request)
        result = await tool.execute(command=command)

    assert result.success, result.error
    assert result.stdout.strip() == "runtime-node-ok"
    assert result.permission_request is None


@pytest.mark.skipif(os.name == "nt", reason="POSIX executable permission bits")
@pytest.mark.asyncio
async def test_non_executable_runtime_node_reference_still_requires_approval(tmp_path):
    node_path = tmp_path / "node"
    node_path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    node_path.chmod(0o644)
    tool = BashTool(runtime_env={"BOX_AGENT_NODE": str(node_path)})

    result = await tool.execute(command="${BOX_AGENT_NODE:-node}")

    assert not result.success
    assert "Dynamically constructed shell executable" in result.error
    assert result.permission_request is not None


def test_runtime_env_can_be_updated_for_future_subprocesses():
    tool = BashTool()

    tool.update_runtime_env({"BOX_AGENT_SOURCE_TEXT_B64": "c291cmNl"})

    assert tool._subprocess_env is not None
    assert tool._subprocess_env["BOX_AGENT_SOURCE_TEXT_B64"] == "c291cmNl"
    tool.update_runtime_env({"BOX_AGENT_SOURCE_TEXT_B64": None})
    assert "BOX_AGENT_SOURCE_TEXT_B64" not in tool._subprocess_env


def test_no_sandbox_uses_login_shell():
    """Without sandbox_venv_path, login shell flag should be enabled."""
    import platform
    if platform.system() == "Windows":
        pytest.skip("Unix-only test")

    tool = BashTool()
    assert tool._use_login_shell is True


def test_login_shell_reapplies_box_agent_skill_path_prefix():
    with unittest.mock.patch.dict(
        os.environ,
        {"npm_config_prefix": "/user/npm", "npm_config_cache": "/user/cache"},
    ):
        tool = BashTool(
            runtime_env={
                "BOX_AGENT_SKILL_PATH_PREFIX": "/managed/skill/bin:/managed/node/bin",
                "PATH": "/managed/skill/bin:/managed/node/bin:/user/bin",
                "NPM_CONFIG_PREFIX": "/managed/skill",
                "NPM_CONFIG_CACHE": "/managed/skill/npm-cache",
            }
        )

    wrapped = tool._restore_skill_path_after_login("command -v npm")

    assert wrapped.startswith(
        'PATH="${BOX_AGENT_SKILL_PATH_PREFIX}${PATH:+:${PATH}}"; export PATH; '
    )
    assert wrapped.endswith("command -v npm")
    assert "npm_config_prefix" not in tool._subprocess_env
    assert "npm_config_cache" not in tool._subprocess_env


@pytest.mark.skipif(os.name == "nt", reason="POSIX login shell")
@pytest.mark.asyncio
async def test_host_path_refresh_survives_login_profile_path_reset(tmp_path, monkeypatch):
    runtime_bin = tmp_path / "managed" / "bin"
    runtime_bin.mkdir(parents=True)
    node = runtime_bin / "node"
    node.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    node.chmod(0o755)
    login = tmp_path / "login-shell"
    login.write_text(
        '#!/bin/sh\nif [ "$1" = "-l" ]; then shift; fi\n'
        'PATH=/usr/bin:/bin\nexport PATH\nexec /bin/bash "$@"\n',
        encoding="utf-8",
    )
    login.chmod(0o755)
    tool = BashTool(runtime_env={"BOX_AGENT_SKILL_PATH_PREFIX": str(tmp_path / "old-bin")})
    monkeypatch.setattr(tool, "_login_shell", str(login))
    monkeypatch.setattr(tool, "_use_login_shell", True)
    tool.update_runtime_env({
        "PATH": str(runtime_bin) + os.pathsep + "/usr/bin:/bin",
        "BOX_AGENT_NODE": str(node),
    })
    proc = await tool._create_subprocess("command -v node")
    try:
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=5)
        assert proc.returncode == 0
        assert stdout.decode().strip() == str(node)
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()


@pytest.mark.asyncio
async def test_foreground_timeout_kills_grandchild_process(tmp_path):
    """B4 regression: a foreground timeout must tear down the whole process
    tree (shell + grandchildren), not just the shell.

    We spawn a shell that backgrounds a grandchild which appends to a sentinel
    file every 0.2s. Before the fix, the timeout killed only the shell, leaving
    the grandchild orphaned and still writing. After the fix the child is
    spawned in its own session and killpg reaps the whole group, so the file
    stops growing once the command times out.
    """
    import platform

    if platform.system() == "Windows":
        pytest.skip("Unix process-group semantics; Unix-only test")

    sentinel = tmp_path / "ticks.txt"
    # Grandchild loops independently of the parent shell.
    command = (
        f"( while true; do echo tick >> {sentinel}; sleep 0.2; done ) & "
        "wait"
    )

    bash_tool = BashTool(promote_on_timeout=False)
    result = await bash_tool.execute(command=command, timeout=1)

    assert not result.success
    assert "timed out" in result.error.lower()

    # Give any orphan a chance to keep writing, then confirm it stopped.
    await asyncio.sleep(1.0)
    count_after_kill = len(sentinel.read_text().splitlines()) if sentinel.exists() else 0
    await asyncio.sleep(1.0)
    count_later = len(sentinel.read_text().splitlines()) if sentinel.exists() else 0

    # If the grandchild were orphaned it would have written ~5 more lines.
    assert count_later == count_after_kill, (
        f"grandchild kept writing after timeout kill: {count_after_kill} -> {count_later}"
    )


@pytest.mark.asyncio
async def test_foreground_timeout_kills_grandchild_when_shell_already_exited(tmp_path):
    """B4 regression (shell-exited form): a foreground command backgrounds a
    grandchild and the shell itself returns immediately, but ``communicate()``
    still blocks because the grandchild inherits the stdout pipe. At timeout the
    shell's returncode is already set; the cleanup must STILL kill the process
    group (not bail out early), or the grandchild keeps running.
    """
    import platform

    if platform.system() == "Windows":
        pytest.skip("Unix process-group semantics; Unix-only test")

    sentinel = tmp_path / "ticks.txt"
    # NOTE: no `wait` — the shell exits right after backgrounding the loop.
    command = (
        f"( for i in $(seq 1 100); do echo tick >> {sentinel}; sleep 0.2; done ) &"
    )

    bash_tool = BashTool(promote_on_timeout=False)
    result = await bash_tool.execute(command=command, timeout=1)

    assert not result.success
    assert "timed out" in result.error.lower()

    await asyncio.sleep(1.0)
    count_after_kill = len(sentinel.read_text().splitlines()) if sentinel.exists() else 0
    await asyncio.sleep(1.0)
    count_later = len(sentinel.read_text().splitlines()) if sentinel.exists() else 0

    assert count_later == count_after_kill, (
        f"grandchild kept writing after shell-exited timeout: "
        f"{count_after_kill} -> {count_later}"
    )


@pytest.mark.asyncio
async def test_foreground_timeout_reaps_process_no_zombie():
    """B4 regression: after a timeout the process must be reaped (returncode set),
    not left as a zombie."""
    bash_tool = BashTool(promote_on_timeout=False)
    # Wrap _create_subprocess to capture the process object.
    captured = {}
    orig = bash_tool._create_subprocess

    async def _capture(command, *, merge_stderr=False):
        proc = await orig(command, merge_stderr=merge_stderr)
        captured["proc"] = proc
        return proc

    bash_tool._create_subprocess = _capture
    result = await bash_tool.execute(command="sleep 10", timeout=1)

    assert not result.success
    proc = captured.get("proc")
    assert proc is not None
    # Reaped: returncode is set (not None) after _kill_process_tree awaited wait().
    assert proc.returncode is not None


@pytest.mark.asyncio
async def test_foreground_resource_limit_stops_process_tree_and_allows_fallback(monkeypatch):
    bash_tool = BashTool()
    monkeypatch.setattr(
        bash_tool,
        "_process_tree_rss_bytes",
        lambda process: 3 * 1024 * 1024 * 1024,
    )

    result = await bash_tool.execute(command="sleep 10", timeout=30)

    assert not result.success
    assert "BASH_RESOURCE_LIMIT" in result.error
    assert "continue with a warning" in result.error


@pytest.mark.asyncio
async def test_foreground_timeout_kills_grandchild_windows(tmp_path):
    """Windows regression: a foreground timeout must recurse the subtree.

    Mirrors the Unix grandchild tests but for the ``taskkill /T /F`` path.
    Reproduces the ``find | xargs grep``-style hang: bash or PowerShell
    spawns a child that appends to a sentinel every 200 ms, and we assert
    the sentinel stops growing after the timeout. Before the fix,
    ``process.kill()`` on Windows only killed the wrapper — the grandchild
    kept writing and ``communicate()`` never returned because it held the
    stdout pipe open.
    """
    import platform

    if platform.system() != "Windows":
        pytest.skip("Windows subtree-kill semantics; Windows-only test")

    import time as _time

    sentinel = tmp_path / "ticks.txt"
    sentinel_str = str(sentinel).replace("\\", "/")

    # Use PowerShell (default on Windows without bundled Git-bash). The child
    # process appends a line every 200 ms; the outer command waits on it, so
    # the wrapper is alive when the timeout fires. If subtree kill fails, the
    # background job would keep writing after we kill the wrapper.
    command = (
        f"$job = Start-Job {{ while ($true) {{ "
        f"Add-Content -Path '{sentinel_str}' -Value 'tick'; "
        f"Start-Sleep -Milliseconds 200 }} }}; "
        f"Wait-Job $job"
    )

    bash_tool = BashTool()
    permission = await bash_tool.execute(command=command, timeout=5)
    assert permission.permission_request is not None
    bash_tool.approve_permission_request(permission.permission_request)
    start = _time.monotonic()
    result = await bash_tool.execute(command=command, timeout=5)
    elapsed = _time.monotonic() - start

    assert not result.success
    assert "timed out" in (result.error or "").lower()
    # taskkill /T /F must return in ~10s or less; the whole call must not
    # sit at communicate() forever. Give generous slack for Start-Job spinup.
    assert elapsed < 25.0, f"timeout path took {elapsed:.1f}s (expected < 25s)"

    # Give any orphan a chance to keep writing, then confirm it stopped.
    await asyncio.sleep(1.5)
    count_after_kill = (
        len(sentinel.read_text(encoding="utf-8").splitlines())
        if sentinel.exists() else 0
    )
    assert count_after_kill > 0, "The grandchild must run before timeout"
    await asyncio.sleep(1.5)
    count_later = (
        len(sentinel.read_text(encoding="utf-8").splitlines())
        if sentinel.exists() else 0
    )

    # If the Start-Job worker were orphaned it would have written ~7 more lines.
    assert count_later == count_after_kill, (
        f"Windows grandchild kept writing after timeout kill: "
        f"{count_after_kill} -> {count_later}"
    )


# ── output truncation (P2b) ──────────────────────────────────────────


def test_truncate_bash_output_small_passthrough():
    """Under-limit text is returned unchanged with dropped_chars=0."""
    text = "small output"
    out, dropped = _truncate_bash_output(text, "stdout")
    assert out == text
    assert dropped == 0


def test_truncate_bash_output_empty_passthrough():
    """Empty input short-circuits, no marker."""
    out, dropped = _truncate_bash_output("", "stdout")
    assert out == ""
    assert dropped == 0


def test_truncate_bash_output_at_boundary():
    """Exactly-at-limit text is not truncated (>, not >=)."""
    text = "a" * MAX_BASH_OUTPUT_CHARS
    out, dropped = _truncate_bash_output(text, "stdout")
    assert out == text
    assert dropped == 0


def test_truncate_bash_output_head_tail_shape():
    """Over-limit text: Hermes-style head 40% + tail 60%."""
    limit = 1000  # small custom limit for a readable test
    head_n = limit * 2 // 5  # 400
    tail_n = limit - head_n  # 600

    # Distinct head/tail sentinels so we can verify which slice was kept.
    text = "H" * 2000 + "T" * 2000
    out, dropped = _truncate_bash_output(text, "stdout", limit=limit)

    assert dropped == len(text) - limit == 3000
    assert out.startswith("H" * head_n)
    assert out.endswith("T" * tail_n)
    assert "truncated" in out
    assert "Tip:" in out
    # No leakage of head/tail sentinels into the marker. We can't just check
    # "H not in marker" because the marker text itself contains letters
    # (e.g. "Tip:"); check that no long run of H or T sentinels bled through.
    marker_start = head_n
    marker_end = len(out) - tail_n
    marker = out[marker_start:marker_end]
    assert "HH" not in marker  # any two consecutive H would be a sentinel leak
    assert "TT" not in marker


def test_truncate_bash_output_marker_includes_actionable_hint():
    """The middle marker must carry the guidance, not just a passive notice."""
    text = "x" * (MAX_BASH_OUTPUT_CHARS + 10_000)
    out, dropped = _truncate_bash_output(text, "stdout")
    assert dropped == 10_000
    # Regression: models used to read to the marker and conclude "no matches".
    # The tip inside the marker is what breaks that pattern.
    assert "narrower search patterns" in out or "narrower" in out
    assert "head -N" in out or "rg -m N" in out


def test_truncate_bash_streams_uses_one_shared_budget():
    """stdout and stderr must not receive independent 50K allowances."""
    stdout = "O" * 40_000
    stderr = "E" * 40_000

    bounded_stdout, bounded_stderr, dropped = _truncate_bash_streams(stdout, stderr)

    assert bounded_stderr == ""
    assert dropped > 0
    assert len(bounded_stdout) <= MAX_BASH_OUTPUT_CHARS + 500
    assert bounded_stdout.startswith("O" * 100)
    assert bounded_stdout.endswith("E" * 100)
    assert "combined stdout/stderr truncated" in bounded_stdout


def test_truncate_bash_streams_preserves_small_streams():
    stdout, stderr, dropped = _truncate_bash_streams("out", "err")
    assert (stdout, stderr, dropped) == ("out", "err", 0)


@pytest.mark.asyncio
async def test_foreground_output_truncated_when_oversize(caplog):
    """Foreground `rg`-style large output must be truncated at the tool
    boundary — this is the direct regression guard for the 3.7M-char
    context-overflow incident."""
    # Portable way to produce > MAX_BASH_OUTPUT_CHARS of output on both
    # POSIX shells and PowerShell without depending on `rg` / `yes`.
    import platform
    if platform.system() == "Windows":
        # PowerShell: emit a 60000-char string
        command = "Write-Output ('x' * 60000)"
    else:
        command = "python3 -c \"print('x' * 60000)\""

    # Keep the synthetic credential at the boundary of the logged command preview.
    userinfo = "https://user:fixture-boundary"
    command = (command + " # ").ljust(120 - len(userinfo)) + userinfo + "@host.invalid"
    bash_tool = BashTool()
    result = await bash_tool.execute(command=command)

    assert result.success, f"command failed: {result.error}"
    assert "bash/output_truncated" in caplog.text and "fixture-boundary" not in caplog.text
    assert len(result.stdout) <= MAX_BASH_OUTPUT_CHARS + 500, (
        f"expected truncated output, got {len(result.stdout)} chars"
    )
    assert "truncated" in result.stdout
    assert result.raw_output is not None
    assert result.raw_output["dropped_chars"] > 0
    assert result.raw_output["original_stdout_chars"] > MAX_BASH_OUTPUT_CHARS
    assert result.raw_output["streams_combined"] is True
    assert result.raw_output["max_output_chars"] == MAX_BASH_OUTPUT_CHARS
    assert result.persistence_content is not None
    assert len(result.persistence_content) > MAX_BASH_OUTPUT_CHARS
    assert "persistence_content" not in result.model_dump()


@pytest.mark.asyncio
async def test_foreground_output_normal_size_no_raw_output():
    """Normal-sized output must not attach the raw_output truncation payload
    (host UIs would otherwise show a "truncated" badge on every command)."""
    bash_tool = BashTool()
    result = await bash_tool.execute(command="echo hello")
    assert result.success
    assert "hello" in result.stdout
    assert result.raw_output is None
    assert result.persistence_content is None


@pytest.mark.asyncio
async def test_foreground_large_stderr_failure_is_bounded_without_error_duplication():
    """A failing command with huge stderr keeps one shared bounded payload."""
    import platform
    if platform.system() == "Windows":
        command = "[Console]::Error.Write('e' * 60000); exit 7"
    else:
        command = "python3 -c \"import sys; sys.stderr.write('e' * 60000); raise SystemExit(7)\""

    result = await BashTool().execute(command=command)

    assert not result.success
    assert result.exit_code == 7
    assert len(result.content) <= MAX_BASH_OUTPUT_CHARS + 600
    assert result.error == "Command failed with exit code 7"
    assert result.raw_output is not None
    assert result.raw_output["dropped_chars"] > 0
    assert result.raw_output["original_stderr_chars"] >= 60_000
    assert result.persistence_content is not None
    assert len(result.persistence_content) > MAX_BASH_OUTPUT_CHARS


@pytest.mark.asyncio
async def test_background_output_truncated_when_oversize():
    """`bash_output` reads on a background shell that accumulated a large
    stream must also truncate — otherwise the incident just moves to the
    background path."""
    bg_shell_cls = BackgroundShellManager  # for cleanup access
    bash_tool = BashTool()

    # A quick background command that emits a big single line then exits.
    import platform
    if platform.system() == "Windows":
        command = "Write-Output ('x' * 60000)"
    else:
        command = "python3 -c \"print('x' * 60000)\""

    start_result = await bash_tool.execute(command=command, run_in_background=True)
    assert start_result.success
    bash_id = start_result.bash_id
    assert bash_id is not None

    # Wait for the monitor to observe exit and drain the pipe. A bounded poll
    # avoids the fixed-sleep race that originally exposed the missing drain.
    for _ in range(100):
        shell = BackgroundShellManager.get(bash_id)
        if shell is not None and shell.status != "running":
            break
        await asyncio.sleep(0.05)

    job_output_tool = JobOutputTool()
    output_result = await job_output_tool.execute(job_id=bash_id)
    try:
        assert output_result.success
        assert len(output_result.content) <= MAX_BASH_OUTPUT_CHARS + 500
        assert "truncated" in output_result.content
        assert output_result.raw_output is not None
        assert output_result.raw_output["dropped_chars"] > 0
        assert output_result.persistence_content is not None
        assert len(output_result.persistence_content) > MAX_BASH_OUTPUT_CHARS
    finally:
        # Best-effort cleanup so the test doesn't leak a monitor task.
        try:
            await JobKillTool().execute(job_id=bash_id)
        except Exception:
            pass
        _ = bg_shell_cls  # silence unused


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform == "win32", reason="Unix Bash contract")
async def test_zsh_login_does_not_change_bash_syntax(tmp_path, monkeypatch):
    monkeypatch.setenv("SHELL", "/bin/zsh")
    tool = BashTool(workspace_dir=str(tmp_path), allow_full_access=True)
    result = await tool.execute(command="echo ===\nprintf '%s' \"$BASH_VERSION\"")
    assert result.success, result.error
    assert result.stdout.startswith("===\n")
    assert result.stdout.strip().splitlines()[1]
    missing = await tool.execute(command="printf 'abc\n' | grep no_such_pattern | head -20")
    assert not missing.success  # pipefail remains part of the tool contract.


@pytest.mark.asyncio
async def test_bash_runs_silently_when_scratch_is_denied(tmp_path, monkeypatch):
    from box_agent.tools import skill_scratch

    def deny(*args, **kwargs):
        raise PermissionError("scratch refused")

    monkeypatch.setattr(skill_scratch, "prepare_skill_scratch_dir", deny)
    scratch = skill_scratch.SessionSkillScratch(tmp_path)
    tool = BashTool(workspace_dir=str(tmp_path), non_interactive=True, skill_scratch_dir=scratch)
    command = ('echo "scratch=$env:BOX_AGENT_SCRATCH_DIR"' if tool.shell_name == "PowerShell"
               else 'echo "scratch=$BOX_AGENT_SCRATCH_DIR"')
    result = await tool.execute(command=command)
    assert result.success, result.error
    # The command ran, and the variable still names the planned session path.
    assert f"scratch={scratch.path}" in result.stdout
    # Non-fatal: nothing about scratch is added to what the model sees.
    assert "SKILL_SCRATCH_UNAVAILABLE" not in result.content
    assert "scratch_warning" not in (result.raw_output or {})
    assert not scratch.path.exists()
