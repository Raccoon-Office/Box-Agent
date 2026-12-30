"""Retry detection across unchanged reads, scoped to the current operation."""

import pytest

from box_agent.events import ToolCallResult
from box_agent.runtime import run_agent_loop
from box_agent.schema import FunctionCall, Message, StreamEvent, ToolCall
from box_agent.tools.base import ToolResult
from box_agent.tools.engine.budget import ToolBudgetState
from box_agent.tools.engine.call_contracts import ToolCallRecord
from box_agent.tools.file_tools import ReadTool


async def test_alternating_missing_read_skips_once_and_keeps_other_work_available(tmp_path):
    (tmp_path / "B").write_text("unrelated")
    (tmp_path / "C").write_text("independent")
    paths = iter("ABABABAAC")
    history = [Message(role="user", content="read")]

    class Sequence:
        async def generate_stream(self, messages, **kwargs):
            path = next(paths, None)
            if path is None:
                yield StreamEvent(type="text", delta="done")
                yield StreamEvent(type="finish", finish_reason="stop")
                return
            call = ToolCall(id=f"op-{len(messages)}", type="function",
                            function=FunctionCall(name="read_file", arguments={"path": path}))
            yield StreamEvent(type="finish", finish_reason="tool", tool_calls=[call])

    results = []
    async for event in run_agent_loop(
        llm=Sequence(), messages=history, tools={"read_file": ReadTool(str(tmp_path), allow_full_access=False)},
        workspace_dir=str(tmp_path), artifact_detection_enabled=False, max_tool_calls=8,
    ):
        if isinstance(event, ToolCallResult):
            results.append(event)
            # No notification of an external creation. Even here only one
            # read may be skipped and the next invocation must see the file.
            if len(results) == 6:
                (tmp_path / "A").write_text("now available")

    assert len(results) == 9
    assert all("File not found" in results[i].error for i in (0, 2, 4))
    assert results[6].raw_output["code"] == "REPEATED_TOOL_FAILURE"
    assert "refresh" in results[6].error
    assert "now available" in results[7].content and "independent" in results[8].content
    assert any(m.role == "tool" and "REPEATED_TOOL_FAILURE" in m.content for m in history)
    assert history[-1].content == "done"


def _attempt(budget, call, result):
    call.allowed, _ = budget.reserve(call.name, call.arguments)
    assert call.allowed
    rejected = budget.reject_repeated_failure(call)
    if rejected is None:
        budget.record_outcome(call, result)
    return rejected


@pytest.mark.parametrize("change", [
    "user", "refresh", "write", "success", "error", "version", "same_path", "permission",
    "poll", "remote", "unbound", "policy", "result", "routed",
])
def test_new_evidence_and_unrelated_operations_do_not_trigger_read_cycle(tmp_path, change):
    budget = ToolBudgetState({}, None, None, 8)
    tool = ReadTool(str(tmp_path), allow_full_access=False)
    failed = ToolCallRecord("a", "read_file", "read_file", {"path": "A"}, tool)
    check = ToolCallRecord("b", "read_file", "read_file", {"path": "B"}, tool)
    failure = ToolResult(success=False, error="File not found: A.")
    success = ToolResult(success=True, content="same")
    if change == "same_path":
        check.arguments = {"path": "A", "limit": 2}
    elif change == "poll":
        failed = ToolCallRecord("poll", "bash_output", "bash_output", {"id": "1"}, None)
    elif change == "remote":
        failed.server_name = "remote"
    elif change == "unbound":
        check.target = None
    elif change == "permission":
        failure = ToolResult(success=False, error="Access denied", permission_request={"scope": "filesystem"})

    for i in range(3):
        if i == 2 and change == "error":
            failure = ToolResult(success=False, error="File not found: A. Did you mean: another file")
        assert _attempt(budget, failed, failure) is None
        version = "b" if change == "version" and i == 2 else "a"
        evidence = ToolResult(
            success=True, content="new" if change == "result" and i == 2 else "same",
            raw_output={"context_resource": {"content_version": version * 64}},
        )
        assert _attempt(budget, check, evidence) is None

    if change == "user":
        budget.sync_user_messages([Message(role="user", content="try again")])
    elif change == "write":
        assert _attempt(budget, ToolCallRecord("w", "write_file", "write_file", {}, None), success) is None
    elif change == "refresh":
        refreshed = ToolCallRecord("r", "read_file", "read_file", {"path": "A", "refresh": True}, tool)
        assert _attempt(budget, refreshed, success) is None
    elif change == "success":
        budget.record_outcome(failed, success)
    elif change == "policy":
        failed.policy_decision = {"decision": "requested"}
    elif change == "routed":
        failed.routed = True
    assert _attempt(budget, failed, success) is None
