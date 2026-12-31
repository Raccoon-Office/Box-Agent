"""A file-producing turn is asked for, and can reach, one execution receipt."""

from __future__ import annotations

import json

import pytest

from box_agent.events import ArtifactEvent
from box_agent.schema import FunctionCall, LLMResponse, StreamEvent, ToolCall
from box_agent.tools.execution_result_tool import (
    EXECUTION_RESULT_TOOL_NAME,
    ReportExecutionResultTool,
    build_execution_result_prompt,
)
from box_agent.tools.file_tools import ReadTool, WriteTool


def test_prompt_names_the_receipt_tool_only_when_it_is_registered():
    assert f"`{EXECUTION_RESULT_TOOL_NAME}`" in build_execution_result_prompt(None)
    assert f"`{EXECUTION_RESULT_TOOL_NAME}`" in build_execution_result_prompt({EXECUTION_RESULT_TOOL_NAME})
    assert build_execution_result_prompt({"write_file", "read_file"}) == ""


def test_prompt_limits_the_receipt_to_turns_that_change_files():
    prompt = build_execution_result_prompt(None)
    assert "creates or modifies files" in prompt
    assert "only answers questions and changes no files" in prompt


def test_final_receipt_reuses_evidence_and_names_completed_fields():
    prompt = build_execution_result_prompt({EXECUTION_RESULT_TOOL_NAME})
    assert "existing evidence for the current files" in prompt
    assert "once with your final reply" in prompt
    assert "For completed, include changes, checks and criteria_evaluations" in prompt
    assert "criterion_index, status, summary and evidence" in prompt


class _ToolRecordingLLM:
    def __init__(self, responses):
        self._responses = list(responses)
        self.requests = []
        self.definitions = []

    @property
    def offered(self):
        return [{tool.name for tool in tools} for tools in self.definitions]

    def estimate_text_tokens(self, text):
        return len(text.encode("utf-8")) // 3

    async def generate_stream(self, messages, tools=None, **_):
        self.requests.append(list(messages))
        self.definitions.append(list(tools or []))
        resp = self._responses.pop(0)
        if resp.content:
            yield StreamEvent(type="text", delta=resp.content)
        yield StreamEvent(type="finish", finish_reason=resp.finish_reason, tool_calls=resp.tool_calls)


def _write(path: str) -> LLMResponse:
    return LLMResponse(
        content="writing",
        tool_calls=[ToolCall(id="w1", type="function", function=FunctionCall(
            name="write_file", arguments={"path": path, "content": "# report\n"},
        ))],
        finish_reason="tool",
    )


async def _run(tmp_path, responses, version=1):
    from box_agent.agent import Agent

    llm = _ToolRecordingLLM(responses)
    agent = Agent(
        llm_client=llm, system_prompt="sys", workspace_dir=str(tmp_path), tool_interface_version=version,
        tools=[WriteTool(workspace_dir=str(tmp_path)), ReadTool(workspace_dir=str(tmp_path)),
               ReportExecutionResultTool()],
    )
    agent.add_user_message("write it")
    events = [event async for event in agent.run_events()]
    return llm, events


@pytest.mark.asyncio
@pytest.mark.parametrize("version", [1, 2, 3])
async def test_receipt_is_native_before_and_after_writing_a_file(tmp_path, version):
    llm, events = await _run(tmp_path, [_write("report.md"), LLMResponse(content="done", finish_reason="stop")], version)

    assert any(isinstance(event, ArtifactEvent) for event in events)
    assert len(llm.requests) == 2
    for messages, tools in zip(llm.requests, llm.definitions, strict=True):
        receipt, = [tool for tool in tools if tool.name == EXECUTION_RESULT_TOOL_NAME]
        assert receipt.parameters == ReportExecutionResultTool().parameters
        assert "criteria_evaluations with evidence" in receipt.description
        assert not any(EXECUTION_RESULT_TOOL_NAME in m.content for m in messages
                       if m.source == "runtime" and m.name == "tool_descriptions")


@pytest.mark.asyncio
@pytest.mark.parametrize("version, field", [(2, "activated"), (3, "tools")])
async def test_old_receipt_definitions_are_hidden_only_in_model_requests(tmp_path, version, field):
    from box_agent.agent import Agent
    from box_agent.schema import Message

    receipt = ReportExecutionResultTool()
    llm = _ToolRecordingLLM([LLMResponse(content="done", finish_reason="stop")])
    agent = Agent(llm_client=llm, system_prompt="sys", workspace_dir=str(tmp_path),
                  tools=[receipt], tool_interface_version=version)
    descriptor = {"name": receipt.name, "description": "old", "input_schema": receipt.parameters}
    other = {"name": "append_file", "input_schema": {"type": "object"}}
    catalog = json.dumps({"tool_catalog": {"local": [receipt.name, "append_file"]}})
    found = json.dumps({field: [descriptor, other]})
    agent.add_user_message("start")
    agent.messages.extend([
        Message(role="user", source="runtime", name="tool_descriptions", content=catalog),
        Message(role="user", source="runtime", name="tool_descriptions", content=json.dumps(descriptor)),
        Message(role="assistant", content="", tool_calls=_call("tool_search", tool_names=[receipt.name]).tool_calls),
        Message(role="tool", name="tool_search", tool_call_id="tool_search-1", content=found),
    ])
    agent.add_user_message(json.dumps(descriptor))
    _ = [event async for event in agent.run_events()]
    request, = llm.requests
    assert not any(receipt.name in m.content for m in request
                   if m.source == "runtime" and m.name == "tool_descriptions")
    search = next(m for m in request if m.tool_call_id == "tool_search-1" and m.role == "tool")
    assert json.loads(search.content)[field] == [{"name": receipt.name}, other]
    assert any(m.content == json.dumps(descriptor) and m.source != "runtime" for m in request)
    assert any(m.content == json.dumps(descriptor) and m.source == "runtime" for m in agent.messages)
    assert any(m.content == found for m in agent.messages)
    assert any(m.content == catalog for m in agent.messages)


@pytest.mark.asyncio
async def test_answer_without_files_does_not_require_a_receipt(tmp_path):
    llm, events = await _run(tmp_path, [LLMResponse(content="56.1%", finish_reason="stop")])

    assert not any(isinstance(event, ArtifactEvent) for event in events)
    assert len(llm.offered) == 1 and EXECUTION_RESULT_TOOL_NAME in llm.offered[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("command", [
    "printf 'y = 2\\n' >> app.py",
    "printf 'y = 2\\n' >> app.py && exit 1",  # changed the file, then failed
])
async def test_receipt_stays_native_after_in_place_shell_edit(tmp_path, command):
    """bash can change files without an ArtifactEvent, even when it then fails; the receipt still arrives."""
    from box_agent.agent import Agent
    from box_agent.tools.bash_tool import BashTool

    (tmp_path / "app.py").write_text("x = 1\n")
    llm = _ToolRecordingLLM([
        LLMResponse(content="editing", finish_reason="tool", tool_calls=[ToolCall(
            id="b1", type="function",
            function=FunctionCall(name="bash", arguments={"command": command}),
        )]),
        LLMResponse(content="done", finish_reason="stop"),
    ])
    agent = Agent(
        llm_client=llm, system_prompt="sys", workspace_dir=str(tmp_path), tool_interface_version=1,
        tools=[BashTool(workspace_dir=str(tmp_path)), ReportExecutionResultTool()],
    )
    agent.add_user_message("append a line")
    events = [event async for event in agent.run_events()]

    assert not any(isinstance(event, ArtifactEvent) for event in events)
    assert (tmp_path / "app.py").read_text() == "x = 1\ny = 2\n"
    assert EXECUTION_RESULT_TOOL_NAME in llm.offered[0]
    assert EXECUTION_RESULT_TOOL_NAME in llm.offered[1]


def _call(tool_name: str, **arguments) -> LLMResponse:
    return LLMResponse(content="", finish_reason="tool", tool_calls=[ToolCall(
        id=f"{tool_name}-1", type="function", function=FunctionCall(name=tool_name, arguments=arguments),
    )])


_CHILD_DONE = LLMResponse(content="The delegated part is ready.", finish_reason="stop")  # names no file


@pytest.mark.asyncio
@pytest.mark.parametrize("version", [1, 2, 3])
@pytest.mark.parametrize("child, expected", [
    pytest.param([_call("write_file", path="report.md", content="# r\n"), _CHILD_DONE],
                 True, id="new-file"),
    pytest.param([_call("bash", command="printf 'y = 2\\n' >> app.py"), _CHILD_DONE],
                 True, id="shell-edit"),
    pytest.param([_call("write_file", path="report.md", content="# r\n"), RuntimeError("provider down")],
                 True, id="child-fails-after-writing"),
    pytest.param([_call("read_file", path="app.py"), _CHILD_DONE], False, id="read-only"),
])
async def test_parent_receipt_stays_native_across_child_agent_steps(
    tmp_path, version, child, expected,
):
    from box_agent.agent import Agent
    from box_agent.tools.bash_tool import BashTool
    from box_agent.tools.file_tools import ReadTool
    from box_agent.tools.sub_agent_tool import SubAgentTool

    class ScriptedLLM(_ToolRecordingLLM):
        async def generate_stream(self, messages, tools=None, **kwargs):
            if isinstance(self._responses[0], Exception):
                raise self._responses.pop(0)
            async for event in super().generate_stream(messages, tools, **kwargs):
                yield event

    (tmp_path / "app.py").write_text("x = 1\n")
    root = str(tmp_path)
    tools = [ReadTool(workspace_dir=root), WriteTool(workspace_dir=root), BashTool(workspace_dir=root),
             ReportExecutionResultTool()]
    delegate = SubAgentTool(llm=ScriptedLLM(child), parent_tools={tool.name: tool for tool in tools},
                            workspace_dir=root)
    search = [_call("tool_search", tool_names=["sub_agent"])] if version >= 2 else []
    arguments = {"task": "Do the delegated part"}
    invoke = (_call("call_tool", name="sub_agent", arguments=arguments) if version == 3
              else _call("sub_agent", **arguments))
    llm = ScriptedLLM([*search, invoke,
                       LLMResponse(content="done", finish_reason="stop")])
    agent = Agent(llm_client=llm, system_prompt="sys", workspace_dir=root, tools=[*tools, delegate],
                  tool_interface_version=version)
    agent.add_user_message("delegate it")
    events = [event async for event in agent.run_events()]

    assert not any(isinstance(event, ArtifactEvent) for event in events)
    changed = (tmp_path / "report.md").exists() or (tmp_path / "app.py").read_text() != "x = 1\n"
    assert changed is expected
    assert EXECUTION_RESULT_TOOL_NAME in llm.offered[0]
    assert ("sub_agent" in llm.offered[0]) is (version == 1)
    assert EXECUTION_RESULT_TOOL_NAME in llm.offered[1 + len(search)]


def test_step_triggers_name_only_registered_situational_tools():
    from types import SimpleNamespace

    from box_agent.tools.local_tool_exposure import triggered_local_tools

    available = {"report_execution_result": object(), "mcp_app_followup": object()}
    app_tool = SimpleNamespace(name="mcp__flights__search", mcp_ui_resource_uri="ui://flights/card")
    plain_mcp = SimpleNamespace(name="mcp__docs__lookup", mcp_ui_resource_uri=None)
    reader = SimpleNamespace(name="read_file")

    assert triggered_local_tools([reader, plain_mcp], available) == ()
    assert triggered_local_tools([app_tool], available) == ("mcp_app_followup",)
    assert triggered_local_tools([SimpleNamespace(name="execute_code"), app_tool, reader], available) == (
        "mcp_app_followup",
    )
    assert triggered_local_tools([app_tool, SimpleNamespace(name="bash")], {}) == ()


@pytest.mark.parametrize("on_demand", [True, False])
def test_host_owned_receipt_is_native_regardless_of_on_demand_switch(tmp_path, on_demand):
    from box_agent.agent import Agent
    from box_agent.config import AgentConfig, Config, LLMConfig, ToolsConfig
    from box_agent.tools.engine.engine import DefaultToolEngine
    from box_agent.tools.setup import add_workspace_tools

    config = Config(
        llm=LLMConfig(api_key="test-key"),
        agent=AgentConfig(workspace_dir=str(tmp_path)),
        tools=ToolsConfig(on_demand_tool_exposure=on_demand, enable_sub_agent=False),
    )
    tools: list = []
    add_workspace_tools(tools, config, tmp_path, process_owner_id="acp-runtime-test")
    receipt = next(tool for tool in tools if tool.name == EXECUTION_RESULT_TOOL_NAME)

    agent = Agent(llm_client=object(), system_prompt="sys", workspace_dir=str(tmp_path), tools=tools)
    manager = agent.mcp_tool_exposure
    engine = DefaultToolEngine(tools=agent.tools, tool_exposure=manager)
    assert engine.prepare_tools().targets[receipt.name] is receipt
    manager.model_tool_filter = lambda tool: tool.name != receipt.name
    assert receipt.name not in engine.prepare_tools().targets


def _receipt(call_id, *, status="passed", outcome="completed", advisory=False, name="readback"):
    return LLMResponse(
        content="", tool_calls=[ToolCall(id=call_id, type="function", function=FunctionCall(
            name=EXECUTION_RESULT_TOOL_NAME, arguments={
                "outcome": outcome, "summary": "Delivered report",
                "changes": [{"kind": "document", "reference": "report.md", "summary": "Created"}],
                "checks": [{"name": name, "status": status, "summary": "Compared output", "advisory": advisory}],
                "criteria_evaluations": [{"criterion_index": 0, "status": "passed",
                                          "summary": "Saved", "evidence": ["report.md"]}],
                "known_limitations": ["Review still needed"], "questions": [],
            },
        ))], finish_reason="tool",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("version", [1, 2, 3])
async def test_native_receipt_can_correct_missing_evidence_in_one_step(tmp_path, version):
    from box_agent.events import DoneEvent, StopReason, ToolCallResult

    missing = _receipt("missing")
    del missing.tool_calls[0].function.arguments["criteria_evaluations"]
    llm, events = await _run(tmp_path, [_write("report.md"), missing, _receipt("fixed")], version)

    results = [e for e in events if isinstance(e, ToolCallResult) and e.tool_name == EXECUTION_RESULT_TOOL_NAME]
    assert [r.success for r in results] == [False, True]
    assert "criteria_evaluations" in results[0].error and "one correction" in results[0].error
    assert any(m.tool_call_id == "missing" and "criteria_evaluations" in m.content for m in llm.requests[-1])
    assert len(llm.offered) == 3 and all(EXECUTION_RESULT_TOOL_NAME in names for names in llm.offered)
    done = next(e for e in events if isinstance(e, DoneEvent))
    assert done.stop_reason == StopReason.END_TURN and done.final_content == "Delivered report"


@pytest.mark.asyncio
async def test_rejected_check_cannot_be_relabelled_or_removed_without_verification(tmp_path):
    from box_agent.events import ToolCallResult

    _, events = await _run(tmp_path, [
        _write("report.md"), _receipt("failed", status="failed"),
        _receipt("relabelled", advisory=True), _receipt("omitted", name="other"),
        _receipt("partial", outcome="partial", status="failed"),
        LLMResponse(content="draft", finish_reason="stop"),
    ])
    results = [e for e in events if isinstance(e, ToolCallResult)]
    assert [e.success for e in results] == [True, False, False, False, True]
    assert "partial" in results[1].error and "readback" in results[2].error
    assert "readback" in results[1].error and "known_limitations" in results[1].error


@pytest.mark.asyncio
async def test_receipt_recovers_only_after_reading_the_affected_output(tmp_path):
    from box_agent.events import ToolCallResult

    def read(path):
        return LLMResponse(
            content="", finish_reason="tool",
            tool_calls=[ToolCall(id=f"read-{path}", type="function", function=FunctionCall(
                name="read_file", arguments={"path": path},
            ))],
        )

    (tmp_path / "other.md").write_text("unrelated")
    _, events = await _run(tmp_path, [
        _write("report.md"), _receipt("failed", status="failed"),
        read("other.md"), _receipt("early"),
        read("report.md"), _receipt("verified"),
        LLMResponse(content="done", finish_reason="stop"),
    ])
    assert [e.success for e in events if isinstance(e, ToolCallResult)] == [True, False, True, False, True, True]


@pytest.mark.asyncio
async def test_shared_receipt_tool_isolates_runs_and_invalidates_stale_rechecks(tmp_path):
    from box_agent.tools.base import ToolInvocationContext, ToolResult
    from box_agent.tools.execution_result_tool import ExecutionReview

    tool = ReportExecutionResultTool()
    review = ExecutionReview()
    current = ToolInvocationContext(execution_review=review)
    other = ToolInvocationContext(execution_review=ExecutionReview())

    async def report(context=current, **options):
        args = _receipt("result", **options).tool_calls[0].function.arguments
        return (await tool.invoke(args, context=context)).success

    def observe(name="bash", ok=True, unchanged=True, content='{"ok":true,"file":"report.md"}', **metadata):
        result = ToolResult(success=ok, content=content, raw_output=metadata)
        review.observe(name, {"path": str(tmp_path / "report.md")}, result, str(tmp_path), unchanged)

    assert await report(status="failed", advisory=True)
    assert not await report(status="failed")
    assert await report(other)
    assert not await report()
    observe(unchanged=False)
    observe("read_file", has_more=True)
    assert not await report()
    observe()
    observe(ok=False)
    assert not await report()
    observe()
    observe(content='{"ok":false}')
    assert not await report()
    observe()
    observe("edit_file")
    assert not await report()
    observe()
    assert not await report(advisory=True)
    assert await report()


def _command(call_id, command):
    return LLMResponse(content="", finish_reason="tool", tool_calls=[ToolCall(
        id=call_id, type="function", function=FunctionCall(name="bash", arguments={"command": command}),
    )])


@pytest.mark.asyncio
@pytest.mark.parametrize("suffix", ["", " 2>&1 | tail -3"])
async def test_rerunning_the_failed_test_command_answers_the_reported_check(tmp_path, suffix):
    """A plain-text test runner is real evidence, also for outputs too long to read at once."""
    import shlex
    import sys

    from box_agent.events import ToolCallResult
    from box_agent.agent import Agent
    from box_agent.tools.bash_tool import BashTool

    (tmp_path / "test_report.py").write_text(
        "import pathlib, unittest\n"
        "class T(unittest.TestCase):\n"
        "    def test_first_line(self):\n"
        "        self.assertTrue(pathlib.Path('report.md').read_text().startswith('right'))\n"
    )
    run = f"{shlex.quote(sys.executable)} -m unittest -q test_report{suffix}"
    body = "line\n" * 6000

    def write(call_id, text):
        return LLMResponse(content="", finish_reason="tool", tool_calls=[ToolCall(
            id=call_id, type="function",
            function=FunctionCall(name="write_file", arguments={"path": "report.md", "content": text}),
        )])

    llm = _ToolRecordingLLM([
        write("w1", "wrong\n" + body), _command("t1", run), _receipt("r1", status="failed", name="unit tests"),
        write("w2", "right\n" + body), _receipt("r2", name="unit tests"),
        _command("t2", run), _receipt("r3", name="unit tests"),
        LLMResponse(content="done", finish_reason="stop"),
    ])
    agent = Agent(
        llm_client=llm, system_prompt="sys", workspace_dir=str(tmp_path), tool_interface_version=1,
        tools=[WriteTool(workspace_dir=str(tmp_path)), BashTool(workspace_dir=str(tmp_path)),
               ReportExecutionResultTool()],
    )
    agent.add_user_message("write it")
    events = [event async for event in agent.run_events()]
    receipts = [e for e in events if isinstance(e, ToolCallResult) and e.tool_name == EXECUTION_RESULT_TOOL_NAME]
    assert [e.success for e in receipts] == [False, False, True], [e.error for e in receipts]


def _review_harness():
    from box_agent.tools.base import ToolInvocationContext, ToolResult
    from box_agent.tools.execution_result_tool import ExecutionReview

    tool, review = ReportExecutionResultTool(), ExecutionReview()
    context = ToolInvocationContext(execution_review=review)

    async def report(*names, status="passed"):
        args = _receipt("r").tool_calls[0].function.arguments
        args["checks"] = [{"name": n, "status": status, "summary": "Compared output"} for n in names]
        return (await tool.invoke(args, context=context)).success

    def bash(command, ok=True, unchanged=True, content="", **extra):
        review.observe("bash", {"command": command, **extra}, ToolResult(success=ok, content=content), None, unchanged)

    def read(offset=1, next_offset=None):
        review.observe("read_file", {"path": "report.md", "offset": offset}, ToolResult(
            success=True, content="", raw_output={"has_more": next_offset is not None, "next_offset": next_offset},
        ), None, True)

    def edit():
        review.observe("edit_file", {"path": "report.md"}, ToolResult(success=True, content=""), None, True)

    return report, bash, read, edit


@pytest.mark.asyncio
async def test_only_a_fresh_foreground_rerun_of_a_failed_command_counts():
    report, bash, _, edit = _review_harness()
    bash("pytest -q", ok=False)
    assert not await report("tests", status="failed")
    bash("git status")  # never failed, so it proves nothing
    assert not await report("tests")
    bash("pytest -q", run_in_background=True)
    assert not await report("tests")
    bash("pytest -q", unchanged=False)
    assert not await report("tests")
    bash("pytest -q", content="1 failed, 3 passed")
    assert not await report("tests")
    bash("pytest -q", content="4 passed, 0 failed")
    edit()  # stale again
    assert not await report("tests")
    bash("pytest  -q", content="4 passed")
    assert not await report("other")  # renaming the check still fails
    assert await report("tests")


@pytest.mark.asyncio
async def test_one_passing_rerun_does_not_clear_a_second_failed_check():
    report, bash, read, _ = _review_harness()
    bash("pytest -q", ok=False)
    assert not await report("tests", "layout", status="failed")
    bash("pytest -q")
    assert not await report("tests", "layout")
    read()
    assert await report("tests", "layout")


@pytest.mark.asyncio
async def test_a_rerun_before_the_failed_report_cannot_answer_it():
    report, bash, _, _ = _review_harness()
    bash("pytest -q", ok=False)
    bash("pytest -q")
    assert not await report("layout", status="failed")
    assert not await report("layout")


@pytest.mark.asyncio
async def test_paged_reads_count_only_when_they_cover_the_whole_output():
    report, _, read, edit = _review_harness()
    assert not await report("readback", status="failed")
    read(1, 2001)
    read(4001)  # skipped a page
    assert not await report("readback")
    read(2001, 4001)
    edit()
    read(4001)  # earlier pages are stale
    assert not await report("readback")
    for offset, following in ((1, 2001), (2001, 4001), (4001, None)):
        read(offset, following)
    assert await report("readback")


@pytest.mark.asyncio
async def test_stale_named_wrapper_points_to_native_receipt_and_allows_retry(tmp_path):
    from box_agent.events import DoneEvent, ToolCallResult

    report = _receipt("native")
    stale = _call("call_tool", name=EXECUTION_RESULT_TOOL_NAME, arguments=report.tool_calls[0].function.arguments)
    llm, events = await _run(tmp_path, [stale, report], version=3)

    results = [event for event in events if isinstance(event, ToolCallResult)]
    assert [result.success for result in results] == [False, True]
    assert "directly" in results[0].error and "search" not in results[0].error.lower()
    assert len(llm.offered) == 2
    assert next(event for event in events if isinstance(event, DoneEvent)).final_content == "Delivered report"
