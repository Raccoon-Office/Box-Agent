"""Parent session thinking reaches both child execution strategies."""

from pathlib import Path

import pytest

from box_agent.agent import Agent
from box_agent.schema import FunctionCall, LLMResponse, StreamEvent, ToolCall
from box_agent.tools.file.read_tool import ReadTool
from box_agent.tools.sub_agent_tool import SubAgentTool


class DelegatingLLM:
    model = "test-model"
    max_output_tokens = 128

    def __init__(self, files=()):
        self.files = list(files)
        self.child_thinking = []

    async def generate(self, messages=None, **kwargs):
        if kwargs.get("call_kind") != "subagent_step":
            return LLMResponse(content='{"continue": false}', finish_reason="stop")
        self.child_thinking.append(kwargs["thinking_enabled"])
        return LLMResponse(content="child finished", finish_reason="stop")

    async def generate_stream(self, *, messages, **kwargs):
        if kwargs.get("call_kind") == "subagent_step":
            self.child_thinking.append(kwargs["thinking_enabled"])
            yield StreamEvent(type="text", delta="child finished")
            yield StreamEvent(type="finish", finish_reason="stop")
        elif messages[-1].role == "user":
            yield StreamEvent(type="finish", finish_reason="tool_use", tool_calls=[
                ToolCall(id=f"child-{len(self.child_thinking)}", type="function", function=FunctionCall(
                    name="sub_agent", arguments={"task": "Summarize the assigned material",
                                                  **({"files": self.files} if self.files else {})},
                )),
            ])
        else:
            yield StreamEvent(type="text", delta="parent finished")
            yield StreamEvent(type="finish", finish_reason="stop")


@pytest.mark.asyncio
@pytest.mark.parametrize("batch", [False, True], ids=["general_loop", "batch_files"])
@pytest.mark.parametrize("initial", [True, False])
async def test_direct_agent_passes_current_thinking_to_children_across_turns(tmp_path, monkeypatch, batch, initial):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path / "home"))
    source = tmp_path / "input.txt"
    source.write_text("Revenue is 42.")
    llm = DelegatingLLM([str(source)] if batch else [])
    read = ReadTool(workspace_dir=str(tmp_path))
    child = SubAgentTool(llm=llm, parent_tools={"read_file": read}, workspace_dir=str(tmp_path))
    agent = Agent(llm_client=llm, system_prompt="Be concise", tools=[read, child], tool_interface_version=1,
                  workspace_dir=str(tmp_path), thinking_enabled=initial, max_steps=3)
    for enabled in (initial, not initial):
        agent.thinking_enabled = enabled
        agent.add_user_message("Delegate this summary")
        events = [event async for event in agent.run_events()]
        assert events[-1].final_content == "parent finished"
    assert llm.child_thinking == [initial, not initial]


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [True, False])
async def test_standalone_subagent_accepts_explicit_thinking(tmp_path, enabled):
    llm = DelegatingLLM()
    child = SubAgentTool(llm=llm, parent_tools={}, thinking_enabled=enabled)
    result = await child.execute(task="Summarize", required_tools=[])
    assert result.success
    assert llm.child_thinking == [enabled]


@pytest.mark.asyncio
async def test_sub_agent_reads_back_persisted_results(tmp_path, monkeypatch):
    """A child sharing the parent's read_file can recover its own full result."""
    import re

    from box_agent.schema import Message
    from box_agent.tools.base import Tool, ToolResult
    from box_agent.tools.permissions import CapabilityPolicy, PermissionEngine

    monkeypatch.delenv("BOX_AGENT_HOME", raising=False)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    workspace = tmp_path / "ws"
    workspace.mkdir()
    sessions = tmp_path / ".box-agent" / "sessions"
    theirs = sessions / "other-session" / "tool-results" / "r.txt"
    theirs.parent.mkdir(parents=True)
    theirs.write_text("their result")
    engine = PermissionEngine(CapabilityPolicy(), workspace).with_session_scratch(
        tmp_path / ".box-agent" / "scratch" / "abc", session_id="parent-session")
    read = ReadTool(workspace_dir=str(workspace), permission_engine=engine)

    class LongSearch(Tool):
        name = "grep"  # a read-only built-in name, as in a delegated code search
        description = "Return many matches"
        parameters = {"type": "object", "properties": {}}
        parallel_safe = True

        async def execute(self, **kwargs):
            return ToolResult(success=True, content="".join(f"match-{i}\n" for i in range(60000)) + "LAST-MATCH")

    class ChildLLM:
        steps = 0
        reads: list[str] = []

        async def generate_stream(self, *, messages, **kwargs):
            self.steps += 1
            text = "\n".join(str(m.content) for m in messages if isinstance(m, Message))
            if self.steps == 1:
                calls = [("s", "grep", {})]
            elif self.steps == 2:
                saved = re.search(r"Full output saved to: (\S+)", text)
                assert saved, "long result was not persisted"
                calls = [("mine", "read_file", {"path": saved.group(1), "offset": 60000, "limit": 5}),
                         ("theirs", "read_file", {"path": str(theirs)})]
            else:
                self.reads = [str(m.content) for m in messages
                              if isinstance(m, Message) and m.role == "tool"][-2:]
                yield StreamEvent(type="text", delta="done")
                yield StreamEvent(type="finish", finish_reason="stop")
                return
            yield StreamEvent(type="finish", finish_reason="tool_use", tool_calls=[
                ToolCall(id=i, type="function", function=FunctionCall(name=n, arguments=a)) for i, n, a in calls])

    llm = ChildLLM()
    child = SubAgentTool(llm=llm, parent_tools={"read_file": read, "grep": LongSearch()},
                         workspace_dir=str(workspace))
    result = await child.execute(task="Search and read the full result",
                                 required_tools=["grep", "read_file"])
    assert result.success, result.error
    mine, other = llm.reads
    assert "LAST-MATCH" in mine and "denied" not in mine.lower()
    assert "their result" in other  # reads are never refused by session isolation
