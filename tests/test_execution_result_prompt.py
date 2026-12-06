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
