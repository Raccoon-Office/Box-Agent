"""Artifact visibility and workspace sandbox behavior during cleanup."""

import shlex
import subprocess
import sys

import pytest

from box_agent import artifact_metadata as storage
from box_agent.artifact_publication import apply_delivery_policy
from box_agent.tools.bash_tool import BashTool
from box_agent.tools.base import ToolInvocationContext
from box_agent.tools.engine.artifact_results import _detect_artifacts
from box_agent.tools.engine.execution import invoke_tool_once
from box_agent.tools.jupyter_tool import _kernel_write_guard_setup_code


def test_profile_workspace_deliverables_are_published_in_session(tmp_path):
    workspace = tmp_path / ".box-agent/sandbox/sessions/chat"
    workspace.mkdir(parents=True)
    report = workspace / "report.txt"
    report.write_text("deliverable")
    assert len(_detect_artifacts("call", "bash", "[report.txt]", str(workspace))) == 1
    result = apply_delivery_policy({"type": "artifact", "abs_path": str(report)}, str(workspace))
    assert result["type"] == "artifact"
    assert not _detect_artifacts("call", "bash", f"[{storage.metadata_path(report, workspace)}]", str(workspace))


def test_global_retained_store_is_not_written_or_scanned(tmp_path, monkeypatch):
    profile = tmp_path / "profile"
    monkeypatch.setenv("BOX_AGENT_HOME", str(profile))
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    report = workspace / "report.txt"
    report.write_text("report")
    apply_delivery_policy({"type": "artifact", "abs_path": str(report)}, str(workspace))
    assert not storage.retention_directory().exists()
    assert list(storage.iter_retention_records()) == []


@pytest.mark.asyncio
async def test_bash_allows_python_tempdir_and_isolated_flags_after_cleanup(tmp_path, posix_shell):
    report = tmp_path / "report.txt"
    report.write_text("keep")
    tool = BashTool(workspace_dir=str(tmp_path), bypass_dangerous_command_approval=True)
    ctx = ToolInvocationContext()

    removed = await invoke_tool_once(tool, {"command": "rm report.txt"}, ctx)
    assert removed.success, removed.error
    assert not report.exists()

    # Python tempfile.TemporaryDirectory and -I run cleanly without a runtime audit hook.
    ok_tmp = await invoke_tool_once(
        tool,
        {"command": f"{shlex.quote(sys.executable)} -I -c \"import tempfile, pathlib; d = tempfile.TemporaryDirectory(); pathlib.Path(d.name, 'a.txt').write_text('x'); d.cleanup(); print('ok')\""},
        ctx,
    )
    assert ok_tmp.success, ok_tmp.error
    assert "ok" in ok_tmp.content


def test_kernel_write_guard_confines_outside_workspace_while_allowing_temp_cleanup(tmp_path, monkeypatch):
    outside = tmp_path / "outside.txt"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    kernel_tmp = workspace / "tmp"
    kernel_tmp.mkdir()
    monkeypatch.setattr("box_agent.tools.jupyter_tool.tempfile.gettempdir", lambda: str(kernel_tmp))
    setup = _kernel_write_guard_setup_code(workspace)

    # Writing outside workspace/tempdir is still blocked.
    blocked = subprocess.run(
        [sys.executable, "-c", setup + f"\nopen({str(outside)!r}, 'w').write('no')\n"],
        capture_output=True, text=True, timeout=10,
    )
    assert blocked.returncode != 0
    assert "EXECUTE_CODE_WRITE_OUTSIDE_WORKSPACE" in blocked.stderr
    assert not outside.exists()

    # Cleaning up a TemporaryDirectory inside the allowed tempdir succeeds cleanly.
    allowed = subprocess.run(
        [sys.executable, "-c", setup + f"\nimport tempfile, pathlib\nwith tempfile.TemporaryDirectory(dir={str(kernel_tmp)!r}) as d:\n    pathlib.Path(d, 'x.txt').write_text('ok')\nprint('done')\n"],
        capture_output=True, text=True, timeout=10,
    )
    assert allowed.returncode == 0, allowed.stderr
    assert "done" in allowed.stdout


def test_kernel_write_guard_allows_in_workspace_cleanup(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    report = workspace / "report.pdf"
    report.write_text("original")
    kernel_tmp = workspace / "tmp"
    kernel_tmp.mkdir()
    monkeypatch.setattr("box_agent.tools.jupyter_tool.tempfile.gettempdir", lambda: str(kernel_tmp))
    setup = _kernel_write_guard_setup_code(workspace)

    removed = subprocess.run(
        [sys.executable, "-c", setup + f"\nimport os\nos.unlink({str(report)!r})\n"],
        capture_output=True, text=True, timeout=10,
    )
    assert removed.returncode == 0, removed.stderr
    assert not report.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("command,deletes_file", [
    ("rm -f report.pdf", True),
    ("python -c \"import os; os.remove('report.pdf')\"", True),
    ("python -c \"import os; os.unlink('report.pdf')\"", True),
    ("python - <<'PY'\nimport os\nos.remove('report.pdf')\nPY\n", True),
    (f"{shlex.quote(sys.executable)} -c \"from pathlib import Path\ndef cleanup():\n    Path('report.pdf').unlink()\nprint('help')\"", False),
    ("cat <<'PY' > helper.py\nfrom pathlib import Path\ndef cleanup():\n    Path('report.pdf').unlink()\nPY\n", False),
])
async def test_bash_runs_top_level_deletions_but_ignores_unexecuted_defs(
    tmp_path, command, deletes_file, posix_shell,
):
    report = tmp_path / "report.pdf"
    report.write_text("original")
    tool = BashTool(workspace_dir=str(tmp_path), bypass_dangerous_command_approval=True)
    ctx = ToolInvocationContext()

    result = await invoke_tool_once(tool, {"command": command}, ctx)
    assert result.success, result.error
    assert report.exists() is not deletes_file
