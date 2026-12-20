"""--task with --permission-mode full_access can delete files the user asked to delete.

Regression for the benchmark S10 scenario: after the agent listed a.log/b.log/sub/c.log
they became chat-referenced, and "把所有的 .log 文件删掉" was refused with
CHAT_REFERENCE_PROTECTED because the request named the files by extension only.
"""

from pathlib import Path

import pytest

from box_agent.tools.chat_references import ChatReferences


from box_agent.cli_permissions import FullAccessTaskNegotiator
from box_agent.schema import Message
from box_agent.tools.base import ToolInvocationContext
from box_agent.tools.bash_tool import BashTool
from box_agent.tools.engine.execution import invoke_tool_once


def _listed_logs(tmp_path: Path, request: str) -> ChatReferences:
    for name in ("a.log", "b.log", "sub/c.log", "keep.txt"):
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text("x")
    guard = ChatReferences(tmp_path, [Message(role="user", content=request)])
    for name in ("a.log", "b.log", "sub/c.log", "keep.txt"):
        guard.retain(tmp_path / name)
    return guard


@pytest.mark.parametrize("request_text", [
    "把当前工作区里所有的 .log 文件删掉（包括子目录里的）",
    "Please delete all .log files in the workspace",
    "删掉 *.log",
])
def test_delete_request_by_extension_asks_for_confirmation_instead_of_refusing(tmp_path, request_text):
    guard = _listed_logs(tmp_path, request_text)
    denied, _ = guard.check("bash", {"command": "rm -- a.log b.log sub/c.log"})
    assert denied is not None and denied.error == "CHAT_REFERENCE_DELETE_CONFIRMATION_REQUIRED"
    # A pattern never authorizes files it does not match, nor a whole-tree delete.
    for command in ("rm keep.txt", "find . -name '*.log' -delete"):
        other, _ = guard.check("bash", {"command": command})
        assert other is not None and other.error.startswith("CHAT_REFERENCE_PROTECTED")


@pytest.mark.parametrize("request_text", [
    "把 keep.txt 之外的文件整理一下",
    "删除所有文件",                       # no pattern: too broad to imply each chat file
    "不要删掉 .log 文件",
    "如果有 .log 文件，删除它们会怎样？",
])
def test_requests_without_a_matching_delete_pattern_stay_protected(tmp_path, request_text):
    guard = _listed_logs(tmp_path, request_text)
    denied, _ = guard.check("bash", {"command": "rm -- a.log b.log sub/c.log"})
    assert denied is not None and denied.error.startswith("CHAT_REFERENCE_PROTECTED")


@pytest.mark.asyncio
async def test_full_access_task_negotiator_only_grants_chat_reference_deletes(tmp_path):
    negotiator = FullAccessTaskNegotiator()
    assert await negotiator.negotiate({"chat_reference_delete": {"paths": []}})
    assert not await negotiator.negotiate({"scope": "filesystem", "path": "/etc"})
    assert not await negotiator.negotiate({"scope": "safety", "requested_scope": "dangerous_command"})


@pytest.mark.asyncio
async def test_full_access_task_deletes_logs_the_user_asked_for_and_keeps_the_rest(tmp_path):
    guard = _listed_logs(tmp_path, "把当前工作区里所有的 .log 文件删掉（包括子目录里的）")
    tool = BashTool(workspace_dir=str(tmp_path), non_interactive=True)
    tool.bypass_dangerous_command_approval = True
    command = {"command": "rm -- a.log b.log sub/c.log"}
    first = await invoke_tool_once(tool, command, ToolInvocationContext(chat_references=guard))
    assert first.error == "CHAT_REFERENCE_DELETE_CONFIRMATION_REQUIRED"
    assert await FullAccessTaskNegotiator().negotiate(first.permission_request)
    second = await invoke_tool_once(tool, command, ToolInvocationContext(chat_references=guard),
                                    approved_permission_request=first.permission_request)
    assert second.success, second.error
    assert not any(tmp_path.rglob("*.log"))
    assert (tmp_path / "keep.txt").exists()


def test_glob_authority_keeps_the_literal_prefix(tmp_path):
    """"Delete report-*.log" authorizes report-1.log only, never other.log."""
    for name in ("report-1.log", "other.log"):
        (tmp_path / name).write_text("x")
    guard = ChatReferences(tmp_path, [Message(role="user", content="Delete report-*.log")])
    for name in ("report-1.log", "other.log"):
        guard.retain(tmp_path / name)
    asked, _ = guard.check("bash", {"command": "rm report-1.log"})
    assert asked is not None and asked.error == "CHAT_REFERENCE_DELETE_CONFIRMATION_REQUIRED"
    denied, _ = guard.check("bash", {"command": "rm other.log"})
    assert denied is not None and denied.error.startswith("CHAT_REFERENCE_PROTECTED")


@pytest.mark.parametrize("request_text", ["删除 logs/*.log", "删掉 report-.log 文件", "把 a.log.bak 删掉"])
def test_unsupported_or_partial_patterns_fail_closed(tmp_path, request_text):
    guard = _listed_logs(tmp_path, request_text)
    denied, _ = guard.check("bash", {"command": "rm -- a.log"})
    assert denied is not None and denied.error.startswith("CHAT_REFERENCE_PROTECTED")
