import pytest

from box_agent.tools.completion_checks import CompletionChecks, CompletionContext, CompletionIssue
from box_agent.tools.base import Tool


class GatedTool(Tool):
    name = "gated"

    async def create_completion_gate(self, context):
        class Gate:
            passed = False

            async def check(self):
                return None if self.passed else CompletionIssue("MISSING", "Run the check")
        return Gate()


@pytest.mark.asyncio
async def test_completion_proof_is_private_to_each_run_and_aliases_share_one_gate():
    tool = GatedTool()
    context = CompletionContext((), lambda: False)
    first = await CompletionChecks.create({"gated": tool, "alias": tool}, context)
    second = await CompletionChecks.create({"gated": tool}, context)
    assert len(first.gates) == 1
    first.gates["gated"].passed = True
    # Supplements can arrive through an alias without replacing the receipt or
    # asking ordinary tools to implement completion-specific properties.
    await first.include_inputs({"alias": tool, "ordinary": Tool(), "gated": tool}, context)
    assert await first.check() == []
    assert (await second.check())[0].code == "MISSING"


@pytest.mark.asyncio
async def test_ordinary_tool_has_no_completion_requirement():
    checks = await CompletionChecks.create({"ordinary": Tool()}, CompletionContext((), lambda: False))
    assert checks.gates == {} and await checks.check() == []


@pytest.mark.asyncio
async def test_uncommitted_write_requirement_survives_pause_and_does_not_leak_to_new_task(tmp_path):
    from box_agent.tools.base import ToolInvocationContext
    from box_agent.tools.file_tools import WriteTool

    tool, scope = WriteTool(str(tmp_path)), []
    context = CompletionContext((), lambda: False, resume_scope=scope)
    original = await CompletionChecks.create({tool.name: tool}, context)
    await tool.invoke(
        {"path": "result.json", "content": '{"rows":[', "final": False},
        context=ToolInvocationContext(completion_gate=original.gates[tool.name]),
    )
    original.suspend()
    tool.cleanup_pending_writes()

    unrelated = await CompletionChecks.create(
        {tool.name: tool}, CompletionContext((), lambda: False, resume_scope=[]),
    )
    assert await unrelated.check() == []
    resumed = await CompletionChecks.create({tool.name: tool}, context)
    issue = (await resumed.check())[0]
    assert issue.code == "WRITE_FILE_UNCOMMITTED"
    assert "chunk_index=0" in issue.message
    await tool.invoke(
        {"path": "result.json", "content": '{"rows":[]}'},
        context=ToolInvocationContext(completion_gate=resumed.gates[tool.name]),
    )
    assert await resumed.check() == []
    resumed.close()
    assert await (await CompletionChecks.create({tool.name: tool}, context)).check() == []


@pytest.mark.asyncio
@pytest.mark.parametrize("existing_target", [False, True])
@pytest.mark.parametrize("damaged", [False, True])
async def test_uncommitted_write_can_be_abandoned_without_deleting_target(tmp_path, existing_target, damaged):
    from box_agent.tools.base import ToolInvocationContext
    from box_agent.tools.file_tools import WriteTool

    target = tmp_path / "build.js"
    if existing_target:
        target.write_text("existing script")
    tool = WriteTool(str(tmp_path))
    checks = await CompletionChecks.create({tool.name: tool}, CompletionContext((), lambda: False))
    context = ToolInvocationContext(completion_gate=checks.gates[tool.name])
    await tool.invoke({"path": "build.js", "content": "first", "final": False}, context=context)
    if damaged:
        next(tmp_path.glob(".build.js.box-agent-*.part")).write_text("truncated")
    rejected = await tool.invoke(
        {"path": "build.js", "content": "replacement", "chunk_index": 0, "final": False},
        context=context,
    )
    assert not rejected.success
    assert rejected.raw_output["transaction_state"] == ("discarded" if damaged else "active")
    issue, = await checks.check()
    assert issue.code == "WRITE_FILE_UNCOMMITTED"
    if damaged:
        assert "continue with chunk_index=0" in issue.message
    else:
        assert "replay" in issue.message.lower() and "chunk_index=0" in issue.message
        assert "cancel=true" in issue.message

    cancelled = await tool.invoke(
        {"path": "build.js", "content": "", "cancel": True}, context=context,
    )

    assert cancelled.success
    assert await checks.check() == []
    if existing_target:
        assert target.read_text() == "existing script"
    else:
        assert not target.exists()
    assert not list(tmp_path.glob(".build.js.box-agent-*.part"))


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["creation", "check"])
async def test_failed_completion_check_is_fatal_not_silent_success(stage):
    class BrokenTool(GatedTool):
        async def create_completion_gate(self, context):
            if stage == "creation":
                raise ValueError("failed factory")
            return self

        async def check(self):
            raise ValueError("failed check")
    checks = await CompletionChecks.create({"gated": BrokenTool()}, CompletionContext((), lambda: False))
    issues = await checks.check()
    assert len(issues) == 1 and not issues[0].repairable
    assert issues[0].code == "COMPLETION_CHECK_FAILED"


class ResumableTool(GatedTool):
    async def create_completion_gate(self, context):
        gate = await super().create_completion_gate(context)
        gate.snapshot = lambda: {"passed": gate.passed}
        return gate

    async def restore_completion_gate(self, context, state):
        gate = await self.create_completion_gate(context)
        gate.passed = state["passed"]
        return gate


@pytest.mark.asyncio
async def test_in_memory_checkpoint_is_scoped_and_ends_with_the_task():
    tool, scope = ResumableTool(), []
    context = CompletionContext((), lambda: False, resume_scope=scope)
    original = await CompletionChecks.create({"gated": tool}, context)
    original.gates["gated"].passed = True
    original.suspend()
    other_context = CompletionContext((), lambda: False, resume_scope=[])
    unrelated = await CompletionChecks.create({"gated": tool}, other_context)
    assert (await unrelated.check())[0].code == "MISSING"
    unrelated.gates["gated"].passed = True
    unrelated.suspend()
    resumed = await CompletionChecks.create({"alias": tool}, context)
    assert await resumed.check() == []
    resumed.close()
    fresh = await CompletionChecks.create({"gated": tool}, context)
    assert (await fresh.check())[0].code == "MISSING"
    other_resumed = await CompletionChecks.create({"gated": tool}, other_context)
    assert await other_resumed.check() == []


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["missing_tool", "unknown_version"])
async def test_unrestorable_checkpoint_blocks_completion(tmp_path, failure):
    from box_agent.session_log import SessionLog
    log = SessionLog.create(tmp_path / "logs", session_id="check", cwd=tmp_path)
    context = CompletionContext((), lambda: False, log)
    try:
        tool = ResumableTool()
        checks = await CompletionChecks.create({"gated": tool}, context)
        checks.suspend()
        if failure == "unknown_version":
            context.record("completion.paused", {"version": 999, "checks": {}})
        restored = await CompletionChecks.create({}, context)
        assert (await restored.check())[0].code == "COMPLETION_RESTORE_FAILED"
    finally:
        log.close()


@pytest.mark.asyncio
async def test_paused_checkpoint_keeps_the_v1_issue_shape(tmp_path):
    """A rolled-back runtime (CompletionIssue without ``advisory``) must restore it."""
    from dataclasses import dataclass

    from box_agent.session_log import SessionLog
    from box_agent.tools.completion_checks import CompletionIssue

    @dataclass
    class V1Issue:
        code: str
        message: str
        repairable: bool = True

    log = SessionLog.create(tmp_path / "logs", session_id="v1", cwd=tmp_path)
    context = CompletionContext((), lambda: False, log)
    try:
        checks = await CompletionChecks.create({"gated": ResumableTool()}, context)
        checks.failures.append(CompletionIssue("COMPLETION_RESTORE_FAILED", "boom", False, advisory=True))
        checks.suspend()
        state = next(e for e in reversed(log.events) if e["type"] == "completion.paused")["data"]
        assert [set(issue) for issue in state["failures"]] == [{"code", "message", "repairable"}]
        assert V1Issue(**state["failures"][0]).code == "COMPLETION_RESTORE_FAILED"
        restored = await CompletionChecks.create({"gated": ResumableTool()}, context)
        assert restored.failures[0].code == "COMPLETION_RESTORE_FAILED"
    finally:
        log.close()
