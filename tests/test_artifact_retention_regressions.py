"""In-session chat references and workspace sandbox remain intact without global retention or Python audit guards."""

import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest

from box_agent import artifact_metadata as storage
from box_agent.artifact_publication import apply_delivery_policy, retained_chat_file_in
from box_agent.tools.bash_tool import BashTool
from box_agent.tools.base import ToolInvocationContext
from box_agent.tools.chat_references import ChatReferences, bind_chat_references, chat_mutation_error
from box_agent.tools.engine.artifact_results import _detect_artifacts
from box_agent.tools.engine.execution import invoke_tool_once
from box_agent.tools.jupyter_tool import _kernel_write_guard_setup_code


def test_profile_workspace_deliverables_are_published_and_retained_in_session(tmp_path):
    workspace = tmp_path / ".box-agent/sandbox/sessions/chat"
    workspace.mkdir(parents=True)
    report = workspace / "report.txt"
    report.write_text("deliverable")
    assert len(_detect_artifacts("call", "bash", "[report.txt]", str(workspace))) == 1
    result = apply_delivery_policy({"type": "artifact", "abs_path": str(report)}, str(workspace))
    assert result["type"] == "artifact"
    guard = ChatReferences(workspace)
    guard.retain(report)
    assert report in guard.paths
    with bind_chat_references(guard):
        assert chat_mutation_error(report, "delete", workspace) is not None
    assert not _detect_artifacts("call", "bash", f"[{storage.metadata_path(report, workspace)}]", str(workspace))


def test_global_retained_store_is_not_written_or_scanned(tmp_path, monkeypatch):
    profile = tmp_path / "profile"
    monkeypatch.setenv("BOX_AGENT_HOME", str(profile))
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    report = workspace / "report.txt"
    report.write_text("report")
    ChatReferences(workspace).retain(report)
    assert not storage.retention_directory().exists()
    assert list(storage.iter_retention_records()) == []
    assert retained_chat_file_in(workspace, workspace) is None


def test_session_log_restores_in_session_chat_references(tmp_path):
    path = tmp_path / "report.txt"
    path.write_text("report")
    log = SimpleNamespace(events=[{"type": "chat/reference", "data": {"paths": [str(path)]}}])
    guard = ChatReferences(tmp_path, session_log=log)
    assert path.resolve() in guard.paths
    with bind_chat_references(guard):
        assert chat_mutation_error(path, "delete", tmp_path) is not None


@pytest.mark.asyncio
async def test_bash_allows_python_tempdir_and_isolated_flags_while_blocking_rm_of_chat_ref(tmp_path):
    report = tmp_path / "report.txt"
    report.write_text("keep")
    guard = ChatReferences(tmp_path)
    guard.retain(report)
    tool = BashTool(workspace_dir=str(tmp_path), bypass_dangerous_command_approval=True)
    ctx = ToolInvocationContext(chat_references=guard)

    # Static rm of a referenced file in the current session is still blocked.
    denied = await invoke_tool_once(tool, {"command": "rm report.txt"}, ctx)
    assert not denied.success
    assert "CHAT_REFERENCE_PROTECTED" in (denied.error or "")
    assert report.read_text() == "keep"

    # Python tempfile.TemporaryDirectory and -I run cleanly without a runtime audit hook.
    ok_tmp = await invoke_tool_once(
        tool,
        {"command": f"{sys.executable} -I -c \"import tempfile, pathlib; d = tempfile.TemporaryDirectory(); pathlib.Path(d.name, 'a.txt').write_text('x'); d.cleanup(); print('ok')\""},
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


def test_kernel_write_guard_still_protects_in_session_chat_paths(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    report = workspace / "report.pdf"
    report.write_text("original")
    kernel_tmp = workspace / "tmp"
    kernel_tmp.mkdir()
    monkeypatch.setattr("box_agent.tools.jupyter_tool.tempfile.gettempdir", lambda: str(kernel_tmp))
    setup = _kernel_write_guard_setup_code(workspace, ([str(report.resolve())], []))

    denied = subprocess.run(
        [sys.executable, "-c", setup + f"\nimport os\nos.unlink({str(report)!r})\n"],
        capture_output=True, text=True, timeout=10,
    )
    assert denied.returncode != 0
    assert "CHAT_REFERENCE_PROTECTED" in denied.stderr
    assert report.read_text() == "original"

    # Unrelated tempdir cleanup still succeeds without scanning any disk retention store.
    ok_tmp = subprocess.run(
        [sys.executable, "-c", setup + f"\nimport tempfile, pathlib\nwith tempfile.TemporaryDirectory(dir={str(kernel_tmp)!r}) as d:\n    pathlib.Path(d, 'x.txt').write_text('ok')\nprint('ok')\n"],
        capture_output=True, text=True, timeout=10,
    )
    assert ok_tmp.returncode == 0, ok_tmp.stderr
    assert "ok" in ok_tmp.stdout


@pytest.mark.asyncio
@pytest.mark.parametrize("command,should_block", [
    ("rm -f report.pdf", True),
    ("python -c \"import os; os.remove('report.pdf')\"", True),
    ("python -c \"import os; os.unlink('report.pdf')\"", True),
    ("python - <<'PY'\nimport os\nos.remove('report.pdf')\nPY\n", True),
    (f"{sys.executable} -c \"from pathlib import Path\ndef cleanup():\n    Path('report.pdf').unlink()\nprint('help')\"", False),
    ("cat <<'PY' > helper.py\nfrom pathlib import Path\ndef cleanup():\n    Path('report.pdf').unlink()\nPY\n", False),
])
async def test_bash_static_top_level_python_checks_block_deletions_and_allow_unexecuted_defs(
    tmp_path, command, should_block,
):
    report = tmp_path / "report.pdf"
    report.write_text("original")
    guard = ChatReferences(tmp_path)
    guard.retain(report)
    tool = BashTool(workspace_dir=str(tmp_path), bypass_dangerous_command_approval=True)
    ctx = ToolInvocationContext(chat_references=guard)

    result = await invoke_tool_once(tool, {"command": command}, ctx)
    if should_block:
        assert not result.success
        assert "CHAT_REFERENCE_PROTECTED" in (result.error or "")
    else:
        assert result.success, result.error
    assert report.read_text() == "original"
