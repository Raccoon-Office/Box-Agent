"""A file-producing turn is asked for, and can reach, one execution receipt."""

from __future__ import annotations

import pytest

from box_agent.events import ArtifactEvent
from box_agent.schema import FunctionCall, LLMResponse, StreamEvent, ToolCall
from box_agent.tools.execution_result_tool import (
    EXECUTION_RESULT_TOOL_NAME,
    ReportExecutionResultTool,
    build_execution_result_prompt,
)
from box_agent.tools.file_tools import WriteTool


def test_prompt_names_the_receipt_tool_only_when_it_is_registered():
    assert f"`{EXECUTION_RESULT_TOOL_NAME}`" in build_execution_result_prompt(None)
    assert f"`{EXECUTION_RESULT_TOOL_NAME}`" in build_execution_result_prompt({EXECUTION_RESULT_TOOL_NAME})
    assert build_execution_result_prompt({"write_file", "read_file"}) == ""


def test_prompt_limits_the_receipt_to_turns_that_change_files():
    prompt = build_execution_result_prompt(None)
    assert "creates or modifies files" in prompt
    assert "only answers questions and changes no files" in prompt


class _ToolRecordingLLM:
    def __init__(self, responses):
        self._responses = list(responses)
        self.offered: list[set[str]] = []

    def estimate_text_tokens(self, text):
        return len(text.encode("utf-8")) // 3

    async def generate_stream(self, messages, tools=None, **_):
        names = set()
        for tool in tools or []:
            name = getattr(tool, "name", None)
            if name is None and isinstance(tool, dict):
                name = tool.get("name") or (tool.get("function") or {}).get("name")
            names.add(name)
        self.offered.append(names)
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


async def _run(tmp_path, responses):
    from box_agent.agent import Agent

    llm = _ToolRecordingLLM(responses)
    agent = Agent(
        llm_client=llm, system_prompt="sys", workspace_dir=str(tmp_path),
        tools=[WriteTool(workspace_dir=str(tmp_path)), ReportExecutionResultTool()],
    )
    agent.add_user_message("write it")
    events = [event async for event in agent.run_events()]
    return llm, events


@pytest.mark.asyncio
async def test_delivered_file_makes_the_receipt_tool_direct_for_the_next_request(tmp_path):
    llm, events = await _run(tmp_path, [_write("report.md"), LLMResponse(content="done", finish_reason="stop")])

    assert any(isinstance(event, ArtifactEvent) for event in events)
    assert EXECUTION_RESULT_TOOL_NAME not in llm.offered[0]
    assert EXECUTION_RESULT_TOOL_NAME in llm.offered[1]


@pytest.mark.asyncio
async def test_answer_without_files_keeps_the_receipt_tool_deferred(tmp_path):
    llm, events = await _run(tmp_path, [LLMResponse(content="56.1%", finish_reason="stop")])

    assert not any(isinstance(event, ArtifactEvent) for event in events)
    assert all(EXECUTION_RESULT_TOOL_NAME not in offered for offered in llm.offered)


@pytest.mark.asyncio
@pytest.mark.parametrize("command", [
    "printf 'y = 2\\n' >> app.py",
    "printf 'y = 2\\n' >> app.py && exit 1",  # changed the file, then failed
])
async def test_in_place_shell_edit_also_makes_the_receipt_tool_direct(tmp_path, command):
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
        llm_client=llm, system_prompt="sys", workspace_dir=str(tmp_path),
        tools=[BashTool(workspace_dir=str(tmp_path)), ReportExecutionResultTool()],
    )
    agent.add_user_message("append a line")
    events = [event async for event in agent.run_events()]

    assert not any(isinstance(event, ArtifactEvent) for event in events)
    assert (tmp_path / "app.py").read_text() == "x = 1\ny = 2\n"
    assert EXECUTION_RESULT_TOOL_NAME not in llm.offered[0]
    assert EXECUTION_RESULT_TOOL_NAME in llm.offered[1]


def _call(name: str, **arguments) -> LLMResponse:
    return LLMResponse(content="", finish_reason="tool", tool_calls=[ToolCall(
        id=f"{name}-1", type="function", function=FunctionCall(name=name, arguments=arguments),
    )])


_CHILD_DONE = LLMResponse(content="The delegated part is ready.", finish_reason="stop")  # names no file


@pytest.mark.asyncio
@pytest.mark.parametrize("version", [1, 2])
@pytest.mark.parametrize("child, delegation, expected", [
    pytest.param([_call("write_file", path="report.md", content="# r\n"), _CHILD_DONE],
                 {"write_scope": ["."]}, True, id="new-file"),
    pytest.param([_call("bash", command="printf 'y = 2\\n' >> app.py"), _CHILD_DONE],
                 {"required_tools": ["bash"]}, True, id="shell-edit"),
    pytest.param([_call("write_file", path="report.md", content="# r\n"), RuntimeError("provider down")],
                 {"write_scope": ["."]}, True, id="child-fails-after-writing"),
    pytest.param([_call("read_file", path="app.py"), _CHILD_DONE], {}, False, id="read-only"),
])
async def test_child_agent_file_changes_make_the_receipt_tool_direct_for_the_parent(
    tmp_path, version, child, delegation, expected,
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
            if any(message.name == "tool_descriptions" and EXECUTION_RESULT_TOOL_NAME in str(message.content)
                   for message in messages):
                self.offered[-1].add(EXECUTION_RESULT_TOOL_NAME)  # v2 delivers it as a message

    (tmp_path / "app.py").write_text("x = 1\n")
    root = str(tmp_path)
    tools = [ReadTool(workspace_dir=root), WriteTool(workspace_dir=root), BashTool(workspace_dir=root),
             ReportExecutionResultTool()]
    delegate = SubAgentTool(llm=ScriptedLLM(child), parent_tools={tool.name: tool for tool in tools},
                            workspace_dir=root)
    llm = ScriptedLLM([_call("sub_agent", task="Do the delegated part", **delegation),
                       LLMResponse(content="done", finish_reason="stop")])
    agent = Agent(llm_client=llm, system_prompt="sys", workspace_dir=root, tools=[*tools, delegate],
                  tool_interface_version=version)
    agent.add_user_message("delegate it")
    events = [event async for event in agent.run_events()]

    assert not any(isinstance(event, ArtifactEvent) for event in events)
    changed = (tmp_path / "report.md").exists() or (tmp_path / "app.py").read_text() != "x = 1\n"
    assert changed is expected
    assert EXECUTION_RESULT_TOOL_NAME not in llm.offered[0]
    assert (EXECUTION_RESULT_TOOL_NAME in llm.offered[1]) is expected


def test_step_triggers_name_only_registered_situational_tools():
    from types import SimpleNamespace

    from box_agent.tools.local_tool_exposure import triggered_local_tools

    available = {"report_execution_result": object(), "mcp_app_followup": object()}
    app_tool = SimpleNamespace(name="mcp__flights__search", mcp_ui_resource_uri="ui://flights/card")
    plain_mcp = SimpleNamespace(name="mcp__docs__lookup", mcp_ui_resource_uri=None)
    reader = SimpleNamespace(name="read_file")

    assert triggered_local_tools([reader, plain_mcp], available) == ()
    assert triggered_local_tools([app_tool], available) == ("mcp_app_followup", "report_execution_result")
    assert triggered_local_tools([SimpleNamespace(name="execute_code"), app_tool, reader], available) == (
        "report_execution_result", "mcp_app_followup",
    )
    assert triggered_local_tools([app_tool, SimpleNamespace(name="bash")], {}) == ()


@pytest.mark.parametrize("on_demand", [True, False])
def test_host_owned_receipt_follows_the_on_demand_switch(tmp_path, on_demand):
    from box_agent.config import AgentConfig, Config, LLMConfig, ToolsConfig
    from box_agent.tools.setup import add_workspace_tools

    config = Config(
        llm=LLMConfig(api_key="test-key"),
        agent=AgentConfig(workspace_dir=str(tmp_path)),
        tools=ToolsConfig(on_demand_tool_exposure=on_demand, enable_sub_agent=False),
    )
    tools: list = []
    add_workspace_tools(tools, config, tmp_path, process_owner_id="acp-runtime-test")
    receipt = next(tool for tool in tools if tool.name == EXECUTION_RESULT_TOOL_NAME)
    assert getattr(receipt, "_model_exposure_direct", False) is (not on_demand)
