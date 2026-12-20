"""--task with --permission-mode full_access deletes the files the user asked to delete.

Regression for the benchmark S10 scenario: after the agent listed a.log/b.log/sub/c.log,
"把所有的 .log 文件删掉" was refused because listing them had made them chat-referenced.
Chat references no longer gate deletion; full_access skips dangerous-command approval,
and the deletion backup still runs.
"""

from pathlib import Path

import pytest

from box_agent.tools.base import ToolInvocationContext
from box_agent.tools.bash_tool import BashTool
from box_agent.tools.engine.execution import invoke_tool_once


def _workspace(tmp_path: Path) -> None:
    for name in ("a.log", "b.log", "sub/c.log", "keep.txt"):
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text("x")


@pytest.mark.asyncio
@pytest.mark.skipif(not Path("/bin/bash").exists(), reason="POSIX shell command")
async def test_full_access_task_deletes_requested_logs_and_keeps_the_rest(tmp_path):
    _workspace(tmp_path)
    tool = BashTool(workspace_dir=str(tmp_path), non_interactive=True)
    tool.bypass_dangerous_command_approval = True
    listed = await invoke_tool_once(tool, {"command": "find . -name '*.log' | sort"}, ToolInvocationContext())
    assert listed.success and "sub/c.log" in listed.content
    deleted = await invoke_tool_once(tool, {"command": "rm -- a.log b.log sub/c.log"}, ToolInvocationContext())
    assert deleted.success, deleted.error
    assert not any(tmp_path.rglob("*.log"))
    assert (tmp_path / "keep.txt").exists()


@pytest.mark.asyncio
@pytest.mark.skipif(not Path("/bin/bash").exists(), reason="POSIX shell command")
async def test_default_task_mode_still_refuses_the_delete(tmp_path):
    _workspace(tmp_path)
    tool = BashTool(workspace_dir=str(tmp_path), non_interactive=True)
    refused = await invoke_tool_once(tool, {"command": "rm -- a.log b.log sub/c.log"}, ToolInvocationContext())
    assert not refused.success
    assert (tmp_path / "a.log").exists()
