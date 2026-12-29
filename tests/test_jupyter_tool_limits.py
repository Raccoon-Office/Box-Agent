"""Regression tests for generic execute_code input limits."""

from __future__ import annotations

import pytest

from box_agent.tools.argument_limits import RECOMMENDED_WRITE_FILE_CHUNK_CHARS
from box_agent.tools.jupyter_tool import MAX_EXECUTE_CODE_CHARS, JupyterSandboxTool


def test_execute_code_advertises_code_timeout_and_background():
    tool = JupyterSandboxTool()
    expected = {
        "type": "object",
        "properties": {
            "code": {
                "type": "string", "maxLength": 24000,
                "description": "Python code, up to 24000 characters. For longer scripts, "
                               "use write_file and run the saved script.",
            },
            "run_in_background": {
                "type": "boolean", "default": False,
                "description": "Optional: set true to run this cell asynchronously as a turn-scoped background job and return a job_id immediately. Wait for completion before reusing this kernel.",
            },
            "timeout": {
                "type": "integer", "minimum": 1, "maximum": 600, "default": 300,
                "description": "Execution timeout in seconds.",
            },
        },
        "required": ["code"],
    }
    assert tool.to_schema()["input_schema"] == expected
    assert tool.to_openai_schema()["function"]["parameters"] == expected


def test_execute_code_fits_recommended_write_file_chunk():
    assert MAX_EXECUTE_CODE_CHARS <= RECOMMENDED_WRITE_FILE_CHUNK_CHARS


@pytest.mark.asyncio
@pytest.mark.parametrize("timeout", [0, 601, 1.5, True, "300"])
async def test_execute_code_rejects_invalid_timeout_before_execution(timeout):
    result = await JupyterSandboxTool().invoke({"code": "1 + 1", "timeout": timeout})
    assert not result.success
    assert result.raw_output["code"] == "INVALID_TOOL_ARGUMENTS"
    assert result.raw_output["issues"][0]["path"] == "/timeout"


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["python_path", "session_id"])
async def test_legacy_kernel_options_still_require_strings(field):
    result = await JupyterSandboxTool().invoke({"code": "1 + 1", field: 42})
    assert not result.success
    assert result.raw_output["code"] == "INVALID_TOOL_ARGUMENTS"
    assert result.raw_output["issues"][0]["path"] == f"/{field}"


@pytest.mark.asyncio
async def test_execute_code_rejects_oversized_code_before_kernel_start(monkeypatch):
    def fail_if_sandbox_requested(self):
        raise AssertionError("oversized code should be rejected before sandbox startup")

    monkeypatch.setattr(JupyterSandboxTool, "_get_sandbox_env", fail_if_sandbox_requested)
    tool = JupyterSandboxTool()
    code = "x = 1\n" + ("print(x)\n" * MAX_EXECUTE_CODE_CHARS)

    result = await tool.execute(code=code)

    assert result.success is False
    assert result.error is not None
    assert result.error.startswith("EXECUTE_CODE_TOO_LARGE")
    assert "Split the work into multiple execute_code calls" in result.error
    assert "ordered write_file chunks" in result.error
    assert "chunk_index/final" in result.error


@pytest.mark.asyncio
async def test_long_script_fits_stream_and_schema_but_limit_is_enforced(monkeypatch):
    import json

    from box_agent.tools.argument_limits import streamed_argument_limit
    from box_agent.tools.base import ToolResult

    calls = []

    async def record(self, code, **kwargs):
        calls.append(code)
        return ToolResult(success=True)

    monkeypatch.setattr(JupyterSandboxTool, "execute", record)
    tool = JupyterSandboxTool()
    for length in (8392, 10149, 15102, 24000):
        code = ("print('ok')\n" * (length // 12)) + "#" * (length % 12)
        assert len(code) == length
        assert len(json.dumps({"code": code})) < streamed_argument_limit("execute_code")
        assert (await tool.invoke({"code": code})).success
        assert calls[-1] == code
    assert not (await tool.invoke({"code": code + " "})).success
    assert len(calls) == 4
