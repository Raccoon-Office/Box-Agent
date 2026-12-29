"""Python diagnostics printed before a failure must reach the next model call."""

from __future__ import annotations

import queue
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from box_agent.tools.file_result_adapter import _tool_message_content_for_model
from box_agent.tools.jupyter_tool import (
    InProcessKernelSession,
    JupyterKernelSession,
    JupyterSandboxTool,
)


class _DiagnosticKernelClient:
    def __init__(self, outcome):
        self.outcome = outcome
        self.pending = []

    def execute(self, code, silent=False):
        if "_box_guard_sys" in code:
            self.pending = [{"msg_type": "status", "content": {"execution_state": "idle"}}]
            return "guard"
        self.pending = [
            {"msg_type": "stream", "content": {"name": "stdout", "text": "buffer length: 0\n"}},
            {"msg_type": "stream", "content": {"name": "stderr", "text": "warning: empty input\n"}},
        ]
        if self.outcome == "error":
            self.pending.append({
                "msg_type": "error",
                "content": {"ename": "ValueError", "evalue": "missing record"},
            })
        if self.outcome != "timeout":
            self.pending.append({"msg_type": "status", "content": {"execution_state": "idle"}})
        return "msg-1"

    def get_iopub_msg(self, timeout=None):
        if not self.pending:
            raise queue.Empty()
        return self.pending.pop(0)

    def stop_channels(self):
        pass


@pytest.mark.parametrize("session_type", [JupyterKernelSession, InProcessKernelSession])
@pytest.mark.parametrize("outcome", ["success", "error", "timeout"])
async def test_execute_code_retains_diagnostics_in_model_history(
    tmp_path, monkeypatch, session_type, outcome,
):
    class ReadySandbox:
        _explicit_python = False

        async def ensure_ready(self, on_progress=None, *, provision=True):
            pass

    env = ReadySandbox()
    workspace = tmp_path / "workspace"
    session = (
        session_type("s1", workspace, env)
        if session_type is JupyterKernelSession
        else session_type("s1", workspace)
    )
    session._kc = _DiagnosticKernelClient(outcome)
    session._km = SimpleNamespace(is_alive=lambda: True, shutdown_kernel=lambda **kwargs: None)
    tool = JupyterSandboxTool(workspace_dir=str(workspace))
    monkeypatch.setattr(JupyterSandboxTool, "_sessions", {tool._session_key("s1"): session})
    monkeypatch.setattr(tool, "_get_sandbox_env", lambda: env)

    result = await tool.execute("print('buffer length:', 0)", session_id="s1", timeout=1)

    assert result.success is (outcome == "success")
    assert "buffer length: 0" in result.content
    assert "warning: empty input" in result.content
    model_content = _tool_message_content_for_model(
        tool_name="execute_code", arguments={}, result=result,
        visible_content=result.content, visible_error=result.error,
    )
    assert "buffer length: 0" in model_content
    assert "warning: empty input" in model_content
    if outcome == "error":
        assert "ValueError: missing record" in model_content
        assert tool._session_key("s1") in tool._sessions
    elif outcome == "timeout":
        assert "timed out" in model_content
        assert tool._session_key("s1") not in tool._sessions


@pytest.mark.parametrize("session_type", [JupyterKernelSession, InProcessKernelSession])
@pytest.mark.parametrize(
    ("ename", "frames", "expected"),
    [
        ("AssertionError", [
            "Cell In[3], line 3\n----> 3 check()",
            "\033[32mCell In[3], line 2\033[0m, in check()\n----> 2     assert n == 4",
            "File /other.py:6\n----> 6 internal()",
        ], "Line 2: assert n == 4"),
        ("ValueError", [
            "Cell In[3], line 3\n----> 3 check()",
            "Cell In[1], line 2\n----> 2     old_code()",
        ], "Line 3: check()"),
        ("SyntaxError", ["  Cell In[3], line 2\n    assert n == 4\n    ^\n"],
         "Line 2: assert n == 4"),
        ("RuntimeError", [None, "Cell In[4], line 800\n----> 800 other()"], ""),
        ("RuntimeError", "not a frame list", ""),
    ],
)
def test_kernel_error_reports_only_matching_submitted_line(
    session_type, ename, frames, expected, tmp_path,
):
    class Client(_DiagnosticKernelClient):
        def execute(self, code, silent=False):
            msg_id = super().execute(code, silent=silent)
            self.pending[-2]["content"] = {"ename": ename, "evalue": "", "traceback": frames}
            return msg_id

    session = (
        session_type("s1", tmp_path, SimpleNamespace())
        if session_type is JupyterKernelSession
        else session_type("s1", tmp_path)
    )
    session._kc = Client("error")
    result = session.execute("def check():\n    assert n == 4\ncheck()")
    stdout, error = result.output, result.error
    assert "buffer length: 0" in stdout
    if ename == "SyntaxError":
        assert "^" in error and "line 2" in error and "assert n == 4" in error
    else:
        assert error == (f"{ename}: \n" + expected).strip()


@pytest.mark.parametrize("session_type", [JupyterKernelSession, InProcessKernelSession])
def test_error_in_script_includes_only_nearest_user_frames(session_type, tmp_path):
    scratch = tmp_path / "scratch"
    workspace = tmp_path / "workspace"
    root = scratch if session_type is JupyterKernelSession else workspace

    class Client(_DiagnosticKernelClient):
        def execute(self, code, silent=False):
            msg_id = super().execute(code, silent=silent)
            self.pending[-2]["content"]["traceback"] = [
                "Cell In[3], line 3\n----> 3     raise",
                f"File {root}/outer.py:4\n----> 4 run()",
                f"File {root}/report.py:9\n----> 9 check()",
                f"File {root}/report.py:2, in check()\n----> 2     assert total == 42",
                f"File {root}/site-packages/lib.py:2\n----> 2 internal()",
                f"File {tmp_path}/elsewhere.py:4\n----> 4 unrelated()",
            ]
            return msg_id

    session = (
        session_type("s1", workspace, SimpleNamespace(runtime_env={"BOX_AGENT_SCRATCH_DIR": str(scratch)}))
        if session_type is JupyterKernelSession
        else session_type("s1", workspace)
    )
    session._kc = Client("error")
    error = session.execute("try: run()\nexcept Exception:\n    raise").error
    assert error == (
        "ValueError: missing record\nLine 3: raise\n"
        "report.py:9: check()\nreport.py:2: assert total == 42"
    )


def test_script_trace_handles_syntax_errors_and_missing_source(tmp_path):
    from box_agent.tools.jupyter_output import _script_trace

    error = {"ename": "SyntaxError", "traceback": [
        None, "File ../other.py:2\n    wrong",
        "  File build.py:7\n    if 3 x\n         ^\nSyntaxError: invalid syntax",
        "File missing.py:8",
    ]}
    assert _script_trace(error, tmp_path) == "build.py:7: if 3 x\n"


def test_model_traceback_scopes_scripts_and_preserves_previous_cell_identity(tmp_path):
    from box_agent.tools.jupyter_output import compact_output

    workspace, scratch = tmp_path / "work", tmp_path / "scratch"
    trace = (
        "AssertionError                      Traceback (most recent call last)\n"
        "Cell In[8], line 3\n----> 3 check()\n"
        "Cell In[2], line 1, in check()\n----> 1 run()\n"
        "File outer.py:4\n----> 4 run()\n"
        f"File {workspace}/report.py:9\n----> 9 check()\n"
        f"File {scratch}/total.py:2\n----> 2 assert total == 42\n"
        "File ../other.py:8\n----> 8 unrelated()\n"
        f"File {tmp_path}/elsewhere.py:4\n----> 4 unrelated()\n"
        "Line 3: check()\nAssertionError:"
    )
    assert compact_output("", workspace, error=trace, scratch=str(scratch)) == (
        "Error: AssertionError\nLine 3: check()\nCell In[2], line 1, in check(): run()\n"
        "report.py:9: check()\ntotal.py:2: assert total == 42"
    )


@pytest.mark.parametrize("session_type", [JupyterKernelSession, InProcessKernelSession])
@pytest.mark.parametrize(
    ("ename", "evalue", "missing_import"),
    [
        ("AssertionError", "", False),
        ("ValueError", "unexpected output\nModuleNotFoundError: No module named 'pandas'", False),
        ("ModuleNotFoundError", "custom import failed", False),
        ("ModuleNotFoundError", "No module named 'pandas'", True),
        ("ModuleNotFoundError", "No module named 'sklearn.ensemble'", True),
    ],
)
async def test_kernel_errors_never_install_or_replay(
    tmp_path, monkeypatch, session_type, ename, evalue, missing_import,
):
    code = """assert "ModuleNotFoundError: No module named 'pandas'" in log"""
    if missing_import:
        code = "import " + evalue.split("'")[1]
    attempts = []

    class Client(_DiagnosticKernelClient):
        def execute(self, source, silent=False):
            self.outcome = "success"
            if source == code:
                attempts.append(source)
                if len(attempts) == 1:
                    self.outcome = "error"
            msg_id = super().execute(source, silent=silent)
            if self.outcome == "error":
                self.pending[-2]["content"] = {
                    "ename": ename, "evalue": evalue,
                    "traceback": [
                        f"Cell In[1], line 1\n----> 1 {code}",
                        "File report.py:3\n----> 3 assert \"ModuleNotFoundError: No module named 'numpy'\" in log",
                    ],
                }
            return msg_id

    env = SimpleNamespace(
        _explicit_python=False, ensure_ready=AsyncMock(),
        install_packages=AsyncMock(return_value=(True, "")),
    )
    session = (
        session_type("s1", tmp_path, env)
        if session_type is JupyterKernelSession
        else session_type("s1", tmp_path)
    )
    session._kc = Client("success")
    session._km = SimpleNamespace(is_alive=lambda: True)
    tool = JupyterSandboxTool(workspace_dir=str(tmp_path))
    monkeypatch.setattr(JupyterSandboxTool, "_sessions", {tool._session_key("s1"): session})
    monkeypatch.setattr(tool, "_get_sandbox_env", lambda: env)

    result = await tool.execute(code, session_id="s1")
    env.install_packages.assert_not_awaited()
    assert not result.success and attempts == [code]
    assert f"Line 1: {code}" in result.error
    assert "report.py:3: assert" in result.error
    assert result.error.startswith(f"{ename}:")
    assert (await tool.execute("print(123)", session_id="s1")).success
