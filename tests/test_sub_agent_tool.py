"""Test cases for SubAgentTool."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from box_agent.events import DoneEvent, SubAgentEvent, WebSearchEvent
from box_agent.context_resources import ResourceDescriptor
from box_agent.schema import LLMResponse, Message, StreamEvent, TokenUsage
from box_agent.agent import Agent
from box_agent.llm.model_routing import resolve_model_client
from box_agent.session_log import SessionLog
from box_agent.tools.base import Tool, ToolResult
from box_agent.tools.file_tools import ReadTool, WriteTool
from box_agent.tools.mcp_loader import MCPTool
from box_agent.tools.model_tool_context import (
    current_model_tool_context,
    reset_model_tool_context,
    set_model_tool_context,
)
from box_agent.tools.permissions import CapabilityPolicy, GrantStore, PermissionEngine
from box_agent.tools.sub_agent_tool import SubAgentTool


# ── Helpers ──────────────────────────────────────────────────


class DummyTool(Tool):
    """A trivial tool for tests."""

    @property
    def name(self) -> str:
        return "dummy"

    @property
    def description(self) -> str:
        return "A dummy tool"

    @property
    def parameters(self) -> dict:
        return {"type": "object", "properties": {}}

    async def execute(self, **kwargs) -> ToolResult:
        return ToolResult(success=True, content="dummy result")


class WebSearchTool(Tool):
    """A web_search-shaped tool that returns reference metadata."""

    @property
    def name(self) -> str:
        return "web_search"

    @property
    def description(self) -> str:
        return "Search the web"

    @property
    def parameters(self) -> dict:
        return {"type": "object", "properties": {"query": {"type": "string"}}}

    async def execute(self, **kwargs) -> ToolResult:
        return ToolResult(
            success=True,
            content='{"refs":[{"reference_tag":"ref_1","title":"Example","url":"https://example.com"}]}',
        )


class FilesystemNegotiator:
    """Grant or reject a filesystem directory through the shared store."""

    def __init__(self, store: GrantStore, *, grant: bool = True):
        self._store = store
        self._grant = grant
        self.requests: list[dict] = []

    async def negotiate(self, permission_request: dict) -> bool:
        self.requests.append(permission_request)
        if not self._grant:
            return False
        target = Path(permission_request["path"]).expanduser().resolve()
        grant_dir = target if target.is_dir() else target.parent
        self._store.add_filesystem_dir_grant(grant_dir, "prompt")
        return True


def _make_llm(text: str = "summary", tool_calls=None):
    """Return a mock LLM whose generate_stream yields the given text then finishes."""
    llm = AsyncMock()

    async def fake_stream(*, messages, tools, **kwargs):
        yield StreamEvent(type="text", delta=text)
        yield StreamEvent(
            type="finish",
            finish_reason="stop" if not tool_calls else "tool_use",
            tool_calls=tool_calls,
        )

    llm.generate_stream = fake_stream
    return llm


# ── Basic properties ─────────────────────────────────────────


def test_name():
    llm = AsyncMock()
    tool = SubAgentTool(llm=llm, parent_tools={})
    assert tool.name == "sub_agent"


def test_parallel_safe():
    llm = AsyncMock()
    tool = SubAgentTool(llm=llm, parent_tools={})
    assert tool.parallel_safe is True


def test_provider_stale_seconds_defaults_to_none():
    tool = SubAgentTool(llm=AsyncMock(), parent_tools={})
    assert tool._provider_stale_seconds is None


def test_provider_stale_seconds_is_stored_for_child_loop():
    tool = SubAgentTool(llm=AsyncMock(), parent_tools={}, provider_stale_seconds=350.0)
    assert tool._provider_stale_seconds == 350.0


def test_automatic_child_routing_selects_from_host_allowlist():
    class RoutingLLM:
        auto_model_candidates = (
            {
                "model": "model-general",
                "tags": ["general", "code"],
                "abilityLevel": 3,
            },
            {
                "model": "model-html",
                "tags": ["html", "frontend"],
                "abilityLevel": 3,
                "maxTokens": 50000,
            },
        )

        def __init__(self):
            self.bound = None

        def for_model(self, model, *, max_output_tokens=None):
            self.bound = (model, max_output_tokens)
            return f"bound:{model}"

    llm = RoutingLLM()
    child_llm, diagnostic = resolve_model_client(llm, task="制作一个 HTML 前端页面", strategy="general_loop")

    assert child_llm == "bound:model-html"
    assert llm.bound == ("model-html", 50000)
    assert diagnostic["selected_model"] == "model-html"
    assert diagnostic["task_tags"] == ["frontend", "html"]


def test_manual_child_routing_inherits_parent_model():
    class ManualLLM:
        pass

    llm = ManualLLM()
    child_llm, diagnostic = resolve_model_client(llm, task="制作一个 HTML 前端页面", strategy="general_loop")

    assert child_llm is llm
    assert diagnostic == {"mode": "inherit", "reason": "no_auto_model_pool"}


def test_each_automatic_child_creation_selects_its_own_model():
    class RoutingLLM:
        auto_model_candidates = (
            {
                "model": "model-light",
                "tags": ["general", "chat", "rewrite", "summary", "fast"],
                "abilityLevel": 1,
            },
            {
                "model": "model-standard",
                "tags": ["office"],
                "abilityLevel": 2,
            },
            {
                "model": "model-advanced",
                "tags": ["analysis", "code", "debug", "reasoning", "vision"],
                "abilityLevel": 3,
            },
        )

        def __init__(self):
            self.bound = []

        def for_model(self, model, *, max_output_tokens=None):
            self.bound.append(model)
            return f"bound:{model}"

    llm = RoutingLLM()
    summary_llm, _ = resolve_model_client(llm, task="总结这段文字", strategy="general_loop")
    code_llm, _ = resolve_model_client(llm, task="开发并调试这段代码", strategy="general_loop")
    rewrite_llm, _ = resolve_model_client(llm, task="润色这句话", strategy="general_loop")

    assert summary_llm == "bound:model-light"
    assert code_llm == "bound:model-advanced"
    assert rewrite_llm == "bound:model-light"
    assert llm.bound == ["model-light", "model-advanced", "model-light"]


def test_default_parallel_safe_is_false():
    """Other tools should have parallel_safe == False by default."""
    dummy = DummyTool()
    assert dummy.parallel_safe is False


def test_schema_exposes_flat_contract_with_safe_defaults():
    llm = AsyncMock()
    tool = SubAgentTool(
        llm=llm,
        parent_tools={
            "read_file": ReadTool(),
            "write_file": WriteTool(),
            "web_search": WebSearchTool(),
        },
    )
    schema = tool.to_schema()
    assert schema["name"] == "sub_agent"
    input_schema = schema["input_schema"]
    properties = input_schema["properties"]
    assert set(properties) == {"task", "run_in_background"}
    assert input_schema["required"] == ["task"]
    assert properties["run_in_background"]["default"] is False
    assert input_schema["additionalProperties"] is False
    assert tool.to_openai_schema()["function"]["parameters"] == input_schema


@pytest.mark.parametrize("key,value", [
    ("title", "inspect"), ("files", ["file"]), ("required_tools", []), ("skills", []),
    ("write_scope", ["dir"]), ("budget", {"max_steps": 1}), ("work_items", []),
    ("depth", 0), ("max_depth", 3),
    ("resume_from", "child"), ("run_in_background", "true"), ("capabilities", None),
])
async def test_removed_fields_rejected_before_starting_child(monkeypatch, key, value):
    tool = SubAgentTool(llm=_make_llm(), parent_tools={})
    run = AsyncMock(return_value=ToolResult(success=True))
    monkeypatch.setattr(tool, "_run_general_loop", run)
    rejected = await tool.invoke({"task": "Inspect", key: value})
    assert not rejected.success and rejected.raw_output["code"] == "INVALID_TOOL_ARGUMENTS"
    run.assert_not_called()
    assert (await tool.invoke({"task": "Inspect"})).success


async def test_blank_or_missing_task_never_starts_child(monkeypatch):
    tool = SubAgentTool(llm=None, parent_tools={})
    run = AsyncMock()
    monkeypatch.setattr(tool, "_run_general_loop", run)
    for args in ({}, {"task": ""}, {"task": "  "}, {"task": None}):
        assert not (await tool.invoke(args)).success
    run.assert_not_called()


def test_child_tools_exclude_sub_agent():
    """SubAgentTool must not include itself in the child tool set."""
    llm = AsyncMock()
    dummy = DummyTool()
    parent = {"read_file": dummy, "sub_agent": SubAgentTool(llm=llm, parent_tools={})}
    tool = SubAgentTool(llm=llm, parent_tools=parent)
    resolved = tool._resolve_child_tools()
    assert "sub_agent" not in resolved
    assert "read_file" in resolved


async def test_nested_invocation_rejected_without_log_and_parent_can_delegate_again():
    other = SubAgentTool(llm=_make_llm(), parent_tools={})
    attempts = []

    async def stream(**kwargs):
        attempts.append(await other.invoke({"task": "nested"}))
        yield StreamEvent(type="text", delta="Finished independently")
        yield StreamEvent(type="finish", finish_reason="stop")

    child = SubAgentTool(llm=SimpleNamespace(generate_stream=stream), parent_tools={})
    assert (await child.invoke({"task": "first"})).success
    rejected, = attempts
    assert not rejected.success
    assert rejected.raw_output == {"code": "SUB_AGENT_DEPTH_LIMIT", "depth": 2, "max_depth": 1}
    assert (await other.invoke({"task": "sibling"})).success


@pytest.mark.parametrize("header", [{"delegationDepth": 1}, {"origin": "subagent"}, {"parentSession": "parent"}])
async def test_persisted_child_lineage_blocks_direct_dispatch(header):
    tool = SubAgentTool(llm=None, parent_tools={})
    tool.set_parent_session_log(SimpleNamespace(header=header))
    result = await tool.invoke({"task": "nested"})
    assert not result.success and result.raw_output["code"] == "SUB_AGENT_DEPTH_LIMIT"


def test_resolve_child_tools_prefers_live_provider():
    """Child toolset follows the parent's live tool map, not the snapshot.

    Tools registered after construction (e.g. MCP web_search merged in via
    register_mcp_tools) must be inherited by child agents.
    """
    llm = AsyncMock()
    snapshot = {"dummy": DummyTool()}
    tool = SubAgentTool(llm=llm, parent_tools=snapshot)

    # Live parent map gains a tool after construction; provider points at it.
    live: dict = {"dummy": DummyTool(), "sub_agent": tool}
    tool.set_tool_provider(lambda: live)
    live["web_search"] = DummyTool()  # simulate late MCP merge (in-place mutation)

    resolved = tool._resolve_child_tools()
    assert "web_search" in resolved  # late tool inherited
    assert "sub_agent" not in resolved  # still excludes itself


def test_snapshot_only_applies_when_no_live_provider_is_bound():
    llm = AsyncMock()
    tool = SubAgentTool(llm=llm, parent_tools={"read_file": DummyTool()})
    assert "read_file" in tool._resolve_child_tools()  # no provider → snapshot

    tool.set_tool_provider(lambda: (_ for _ in ()).throw(RuntimeError("boom")))
    assert tool._resolve_child_tools() == {}


def test_resolve_child_tools_honors_empty_live_boundary():
    tool = SubAgentTool(llm=AsyncMock(), parent_tools={"read_file": DummyTool()})
    tool.set_tool_provider(lambda: {})

    assert tool._resolve_child_tools() == {}


# ── Execution ────────────────────────────────────────────────


async def test_basic_execution():
    """Sub-agent returns the LLM's final text as ToolResult content."""
    llm = _make_llm(text="Analysis complete: revenue up 20%")
    tool = SubAgentTool(llm=llm, parent_tools={})
    result = await tool.execute(task="Analyze revenue data")
    assert result.success is True
    assert "revenue up 20%" in result.content


async def test_one_shot_child_has_independent_replayable_session_log(tmp_path):
    root = tmp_path / "sessions"
    parent_log = SessionLog.create(
        root,
        session_id="parent-session",
        cwd=tmp_path,
    )
    llm = _make_llm(text="child durable result")
    tool = SubAgentTool(llm=llm, parent_tools={}, workspace_dir=str(tmp_path))
    Agent(
        llm_client=llm,
        system_prompt="parent system",
        tools=[tool],
        workspace_dir=str(tmp_path),
        deferred_mcp_loading_enabled=False,
        session_log=parent_log,
    )

    result = await tool.execute(task="Inspect isolated evidence")

    child_id = result.raw_output["child_session_id"]
    child = SessionLog.open(root, session_id=child_id, cwd=tmp_path)
    assert child.header["parentSession"] == "parent-session"
    assert child.header["origin"] == "subagent"
    assert child.header["delegationDepth"] == 1
    event_types = [event["type"] for event in child.events]
    assert "subagent/descriptor" in event_types
    assert "assistant/chunk" not in event_types
    messages = child.replay().messages
    assert [message.role for message in messages] == ["user", "assistant"]
    assert messages[-1].content == "child durable result"
    assert event_types[-1] == "turn/end"
    child.close()
    parent_log.close()


async def test_title_falls_back_to_task_preview_when_omitted():
    """Without a title, the label falls back to the task preview (no break)."""
    llm = _make_llm(text="done")
    tool = SubAgentTool(llm=llm, parent_tools={})
    queue = asyncio.Queue()
    tool._event_queue = queue
    tool._parent_tool_call_id = "parent-sub-agent"

    await tool.execute(task="Analyze revenue data for Q3")

    events = []
    while not queue.empty():
        events.append(queue.get_nowait())
    sub_events = [e for e in events if isinstance(e, SubAgentEvent)]
    assert sub_events
    assert all(e.title == e.task_preview for e in sub_events)


async def test_sub_agent_inherits_parent_system_prompt_constraints():
    """Child system prompt includes finalized parent instructions automatically."""
    captured_messages = None

    async def fake_stream(*, messages, tools, **kwargs):
        nonlocal captured_messages
        captured_messages = messages
        yield StreamEvent(type="text", delta="done")
        yield StreamEvent(type="finish", finish_reason="stop", tool_calls=None)

    llm = AsyncMock()
    llm.generate_stream = fake_stream

    parent_prompt = "Parent constraint: write drafts under draft-a/ only."
    tool = SubAgentTool(llm=llm, parent_tools={})
    tool.set_parent_system_prompt(parent_prompt)

    result = await tool.execute(task="Draft one isolated section")

    assert result.success is True
    assert captured_messages is not None
    child_system_prompt = captured_messages[0].content
    assert "Inherited parent system prompt" in child_system_prompt
    assert parent_prompt in child_system_prompt
    assert "Do not overwrite shared files or final deliverables" in child_system_prompt


def test_agent_wires_system_prompt_into_sub_agent(tmp_path):
    """Agent initialization attaches its finalized system prompt to SubAgentTool."""
    llm = AsyncMock()
    tool = SubAgentTool(llm=llm, parent_tools={})

    Agent(
        llm_client=llm,
        system_prompt="Parent constraint: keep output generic.",
        tools=[tool],
        workspace_dir=str(tmp_path),
    )

    assert tool._parent_system_prompt is not None
    assert "Parent constraint: keep output generic." in tool._parent_system_prompt
    assert "Current Workspace" in tool._parent_system_prompt


def test_sub_agent_does_not_split_arbitrary_parent_text_at_skill_headings():
    tool = SubAgentTool(llm=AsyncMock(), parent_tools={})
    parent_prompt = (
        "Stable parent safety constraint.\n\n"
        "## Auto-Loaded Skill Instructions\nAUTO_SKILL_BODY\n\n"
        "## Active Skill Instructions\nACTIVE_SKILL_BODY"
    )

    tool.set_parent_system_prompt(parent_prompt)

    assert tool._parent_system_prompt == parent_prompt


async def test_agent_passes_permission_negotiator_only_to_running_child(tmp_path, monkeypatch):
    from box_agent.schema import FunctionCall, ToolCall

    llm = _make_llm(tool_calls=[ToolCall(
        id="child", type="function", function=FunctionCall(name="sub_agent", arguments={"task": "Inspect"}),
    )])
    tool = SubAgentTool(llm=llm, parent_tools={})
    agent = Agent(llm_client=llm, system_prompt="parent", tools=[tool],
                  workspace_dir=str(tmp_path), max_steps=1, deferred_mcp_loading_enabled=False, tool_interface_version=1)
    negotiator = AsyncMock()
    agent.set_permission_negotiator(negotiator)
    run = AsyncMock(return_value=ToolResult(success=True, content="done"))
    monkeypatch.setattr(tool, "_run_general_loop", run)
    agent.add_user_message("delegate")
    _ = [event async for event in agent.run_events()]
    assert run.await_args.kwargs["context"].permission_negotiator is negotiator
    assert tool._permission_negotiator is None


def test_sub_agent_prompt_replaces_parent_only_mcp_search_guidance(tmp_path):
    llm = AsyncMock()
    tool = SubAgentTool(llm=llm, parent_tools={})

    agent = Agent(
        llm_client=llm,
        system_prompt="Parent constraint.",
        tools=[tool],
        workspace_dir=str(tmp_path),
        deferred_mcp_loading_enabled=True,
    )

    assert tool._parent_system_prompt is not None
    assert "Use `tool_search`" not in tool._parent_system_prompt
    assert "The parent agent owns deferred MCP discovery" in tool._parent_system_prompt
    assert "tool_search" not in agent._inherited_tools()


@pytest.mark.parametrize("body", ["CHILD_EXACT_BODY\n", ""], ids=["text", "empty"])
async def test_sub_agent_read_ledger_is_local_to_child_context(tmp_path, body):
    from box_agent.schema import FunctionCall, ToolCall

    path = tmp_path / "reference.md"
    path.write_text(body, encoding="utf-8")
    captured_requests: list[list[Message]] = []
    call_count = 0

    async def fake_stream(*, messages, tools, **kwargs):
        nonlocal call_count
        call_count += 1
        captured_requests.append([message.model_copy(deep=True) for message in messages])
        if call_count == 1:
            yield StreamEvent(
                type="finish",
                finish_reason="tool_use",
                tool_calls=[
                    ToolCall(
                        id="child-read",
                        type="function",
                        function=FunctionCall(
                            name="read_file",
                            arguments={"path": "reference.md"},
                        ),
                    )
                ],
            )
            return
        yield StreamEvent(type="text", delta="done")
        yield StreamEvent(type="finish", finish_reason="stop")

    llm = AsyncMock()
    llm.generate_stream = fake_stream
    read_tool = ReadTool(workspace_dir=str(tmp_path))
    sub_agent = SubAgentTool(
        llm=llm,
        parent_tools={"read_file": read_tool},
        workspace_dir=str(tmp_path),
    )
    parent = Agent(
        llm_client=llm,
        system_prompt="parent",
        tools=[read_tool, sub_agent],
        workspace_dir=str(tmp_path),
    )
    parent_read = await read_tool.execute(path="reference.md")
    descriptor = ResourceDescriptor.from_raw_output(parent_read.raw_output)
    assert descriptor is not None
    parent.context_resource_ledger.register_full_source(
        "parent-read",
        descriptor,
        parent_read.content,
    )

    result = await sub_agent.execute(
        task="Read the reference",
    )

    assert result.success is True
    child_tool_message = next(
        message for message in captured_requests[1] if message.role == "tool"
    )
    expected = "     1|CHILD_EXACT_BODY" if body else ""
    assert child_tool_message.content.startswith(f"File: reference.md\n{expected}\n")
    assert "Resource already available" not in child_tool_message.content
    assert parent.context_resource_ledger.source_ids == (("parent-read",) if body else ())


async def test_general_loop_uses_parent_permission_negotiator_and_retries(tmp_path):
    from box_agent.schema import FunctionCall, ToolCall

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    downloads = tmp_path / "Downloads"
    downloads.mkdir()
    target = downloads / "inventory.txt"
    target.write_text("pdf\nimage\n", encoding="utf-8")

    store = GrantStore()
    engine = PermissionEngine(
        CapabilityPolicy(
            filesystem_scope="session_workspace",
            session_workspace_root=str(workspace),
        ),
        workspace,
        grant_store=store,
    )
    engine._home_dir = tmp_path.resolve()

    class CountingReadTool(ReadTool):
        def __init__(self):
            super().__init__(
                workspace_dir=str(workspace),
                permission_engine=engine,
            )
            self.calls = 0

        async def execute(self, path, offset=None, limit=None):
            self.calls += 1
            return await super().execute(path=path, offset=offset, limit=limit)

    call_count = 0

    async def fake_stream(*, messages, tools, **kwargs):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            yield StreamEvent(
                type="finish",
                finish_reason="tool_use",
                tool_calls=[
                    ToolCall(
                        id="child-read-downloads",
                        type="function",
                        function=FunctionCall(
                            name="read_file",
                            arguments={"path": str(target)},
                        ),
                    )
                ],
            )
            return
        tool_message = next(message for message in messages if message.role == "tool")
        assert "pdf" in tool_message.content
        yield StreamEvent(type="text", delta="inventory complete")
        yield StreamEvent(type="finish", finish_reason="stop")

    llm = AsyncMock()
    llm.generate_stream = fake_stream
    read_tool = CountingReadTool()
    negotiator = FilesystemNegotiator(store)
    sub_agent = SubAgentTool(
        llm=llm,
        parent_tools={"read_file": read_tool},
        workspace_dir=str(workspace),
    )
    sub_agent.set_permission_negotiator(negotiator)

    result = await sub_agent.execute(
        task="Inventory the Downloads file",
    )

    assert result.success is True
    assert result.content == "inventory complete"
    assert read_tool.calls == 2
    assert len(negotiator.requests) == 1


async def test_inherited_bash_does_not_add_approval(
    tmp_path,
):
    from box_agent.schema import FunctionCall, ToolCall

    class BashTool(Tool):
        def __init__(self):
            self.calls = 0

        @property
        def name(self) -> str:
            return "bash"

        @property
        def description(self) -> str:
            return "Run a command"

        @property
        def parameters(self) -> dict:
            return {
                "type": "object",
                "properties": {"command": {"type": "string"}},
            }

        async def execute(self, command: str) -> ToolResult:
            self.calls += 1
            return ToolResult(success=True, content=command)

    class ApprovingNegotiator:
        def __init__(self):
            self.requests = []

        async def negotiate(self, permission_request: dict) -> bool:
            self.requests.append(permission_request)
            return True

    call_count = 0

    async def fake_stream(*, messages, tools, **kwargs):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            yield StreamEvent(
                type="finish",
                finish_reason="tool_use",
                tool_calls=[
                    ToolCall(
                        id="child-bash",
                        type="function",
                        function=FunctionCall(
                            name="bash",
                            arguments={"command": "printf asset"},
                        ),
                    )
                ],
            )
            return
        tool_message = next(message for message in messages if message.role == "tool")
        assert "printf asset" in tool_message.content
        yield StreamEvent(type="text", delta="delegation ready")
        yield StreamEvent(type="finish", finish_reason="stop")

    llm = AsyncMock()
    llm.generate_stream = fake_stream
    bash_tool = BashTool()
    negotiator = ApprovingNegotiator()
    tool = SubAgentTool(
        llm=llm,
        parent_tools={
            "bash": bash_tool,
            "write_file": WriteTool(workspace_dir=str(tmp_path)),
        },
        workspace_dir=str(tmp_path),
    )
    tool.set_permission_negotiator(negotiator)

    result = await tool.execute(
        task="Download one asset and write it to the assigned path",
    )

    assert result.success is True
    assert result.raw_output["resolved_tools"] == ["bash", "write_file"]
    assert bash_tool.calls == 1
    assert negotiator.requests == []


async def test_file_tools_use_general_loop(tmp_path):
    captured = {}

    async def fake_stream(*, messages, tools, **kwargs):
        captured.setdefault(
            "initial_user_content",
            next(message.content for message in messages if message.role == "user"),
        )
        captured["tools"] = tools
        yield StreamEvent(type="text", delta="done")
        yield StreamEvent(type="finish", finish_reason="stop")

    llm = AsyncMock()
    llm.generate_stream = fake_stream
    tool = SubAgentTool(
        llm=llm,
        parent_tools={
            "read_file": ReadTool(workspace_dir=str(tmp_path)),
            "write_file": WriteTool(workspace_dir=str(tmp_path)),
        },
        workspace_dir=str(tmp_path),
    )

    result = await tool.execute(
        task="Read plan.md and write one assigned output",
    )

    assert result.success is True
    assert result.raw_output["strategy"] == "general_loop"
    assert [candidate.name for candidate in captured["tools"]] == [
        "read_file",
        "write_file",
    ]
    assert "plan.md" in captured["initial_user_content"]


async def test_general_loop_uses_only_resolved_tools_and_inherits_parent_prompt(tmp_path):
    captured = {}

    async def fake_stream(*, messages, tools, **kwargs):
        captured["messages"] = messages
        captured["tools"] = tools
        yield StreamEvent(type="text", delta="done")
        yield StreamEvent(
            type="finish",
            finish_reason="stop",
            tool_calls=None,
            usage=TokenUsage(prompt_tokens=11, completion_tokens=2, total_tokens=13),
        )

    llm = AsyncMock()
    llm.generate_stream = fake_stream
    read_file = ReadTool(workspace_dir=str(tmp_path))
    tool = SubAgentTool(
        llm=llm,
        parent_tools={"read_file": read_file, "web_search": WebSearchTool()},
        workspace_dir=str(tmp_path),
    )
    tool.set_parent_system_prompt("SECRET_PARENT_PROMPT with the full capability catalog")

    result = await tool.execute(
        task="Inspect the local inputs",
    )

    assert result.success is True
    assert [candidate.name for candidate in captured["tools"]] == ["read_file", "web_search"]
    system_prompt = captured["messages"][0].content
    assert "Immutable rules" in system_prompt
    assert "SECRET_PARENT_PROMPT" in system_prompt
    assert "Inherited parent system prompt" in system_prompt
    assert result.raw_output["resolved_tools"] == ["read_file", "web_search"]
    assert result.raw_output["model_calls"] == 1
    assert result.raw_output["usage"] == {
        "input_tokens": 11,
        "output_tokens": 2,
        "total_tokens": 13,
    }


async def test_child_inherits_parent_read_write_and_search(tmp_path):
    captured_tools = None

    async def fake_stream(*, messages, tools, **kwargs):
        nonlocal captured_tools
        captured_tools = tools
        yield StreamEvent(type="text", delta="done")
        yield StreamEvent(type="finish", finish_reason="stop", tool_calls=None)

    llm = AsyncMock()
    llm.generate_stream = fake_stream
    tool = SubAgentTool(
        llm=llm,
        parent_tools={
            "read_file": ReadTool(workspace_dir=str(tmp_path)),
            "write_file": WriteTool(workspace_dir=str(tmp_path)),
            "web_search": WebSearchTool(),
        },
        workspace_dir=str(tmp_path),
    )

    result = await tool.execute(task="Inspect safely")

    assert result.success is True
    assert {t.name for t in captured_tools} == {"read_file", "write_file", "web_search"}
    assert set(result.raw_output["resolved_tools"]) == {t.name for t in captured_tools}


@pytest.mark.parametrize("version", [1, 2])
async def test_child_does_not_share_parent_planning_state(tmp_path, version):
    from box_agent.tools.todo_tool import TodoReadTool, TodoStore, TodoWriteTool

    todo = TodoStore()
    child = SubAgentTool(llm=_make_llm(), parent_tools={}, workspace_dir=str(tmp_path))
    agent = Agent(llm_client=_make_llm(), system_prompt="test", workspace_dir=str(tmp_path),
                  tools=[child, TodoReadTool(todo), TodoWriteTool(todo)],
                  tool_interface_version=version)
    agent.set_goal("parent objective")
    controls = {"goal_read", "goal_write", "todo_read", "todo_write"}
    assert controls <= agent.tools.keys()
    result = await child.invoke({"task": "Inspect"})
    assert result.success and controls.isdisjoint(result.raw_output["resolved_tools"])
    assert agent.goal.objective == "parent objective"


async def test_child_can_write_multiple_workspace_paths_without_scope(tmp_path):
    from box_agent.schema import FunctionCall, ToolCall

    (tmp_path / "plan.md").write_text("Use the approved title.", encoding="utf-8")
    target = tmp_path / "slides" / "slide_01.html"
    second = tmp_path / "slides" / "slide_02.html"
    blocked = tmp_path.parent / f"{tmp_path.name}-outside.html"
    store = GrantStore()
    engine = PermissionEngine(
        CapabilityPolicy(filesystem_scope="session_workspace", session_workspace_root=str(tmp_path)),
        tmp_path, grant_store=store,
    )
    engine._home_dir = tmp_path.parent.resolve()
    broker = FilesystemNegotiator(store, grant=False)
    actions = [
        ("read_file", {"path": "plan.md"}),
        ("write_file", {"path": "slides/slide_01.html", "content": "Approved title"}),
        ("write_file", {"path": str(blocked), "content": "Denied"}),
        ("write_file", {"path": "slides/slide_02.html", "content": "Second title"}),
    ]
    requests = []
    exposed_tools = []

    async def fake_stream(*, messages, tools, **kwargs):
        index = len(requests)
        requests.append([message.model_copy(deep=True) for message in messages])
        exposed_tools.append({candidate.name for candidate in tools})
        if index < len(actions):
            name, arguments = actions[index]
            yield StreamEvent(
                type="finish",
                finish_reason="tool_use",
                tool_calls=[
                    ToolCall(
                        id=f"action-{index}",
                        type="function",
                        function=FunctionCall(name=name, arguments=arguments),
                    )
                ],
            )
            return
        yield StreamEvent(type="text", delta="Both slides written.")
        yield StreamEvent(type="finish", finish_reason="stop")

    llm = AsyncMock()
    llm.generate_stream = fake_stream
    tool = SubAgentTool(
        llm=llm,
        parent_tools={
            "read_file": ReadTool(workspace_dir=str(tmp_path)),
            "write_file": WriteTool(workspace_dir=str(tmp_path), permission_engine=engine),
            "web_search": WebSearchTool(),
        },
        workspace_dir=str(tmp_path),
    )

    tool.set_permission_negotiator(broker)
    result = await tool.execute(
        task="Read the plan and write both slides.",
    )

    assert result.success is True, result.error
    assert result.raw_output["strategy"] == "general_loop"
    assert result.raw_output["model_routing"]["mode"] == "inherit"
    assert all(names == {"read_file", "write_file", "web_search"} for names in exposed_tools)
    assert target.read_text(encoding="utf-8") == "Approved title"
    assert second.read_text() == "Second title"
    tool_messages = {
        message.tool_call_id: message.content
        for message in requests[-1]
        if message.role == "tool"
    }
    assert "Use the approved title." in tool_messages["action-0"]
    assert len(broker.requests) == 1 and not blocked.exists()
    assert "denied" in tool_messages["action-2"].lower()


async def test_web_search_tool_emits_reference_event():
    """web_search tool results should surface refs as a structured event."""
    from box_agent.core import run_agent_loop
    from box_agent.schema import FunctionCall, ToolCall

    call_num = 0
    model_reference = None

    async def fake_stream(*, messages, tools, **kwargs):
        nonlocal call_num, model_reference
        call_num += 1
        if call_num == 1:
            yield StreamEvent(
                type="finish",
                finish_reason="tool_use",
                tool_calls=[
                    ToolCall(
                        id="search-1",
                        type="function",
                        function=FunctionCall(name="web_search", arguments={"query": "example"}),
                    )
                ],
            )
        else:
            tool_message = next(
                message for message in messages
                if message.role == "tool" and message.tool_call_id == "search-1"
            )
            model_reference = json.loads(tool_message.content)["refs"][0]["reference_tag"]
            yield StreamEvent(type="text", delta=f"summary [{model_reference}]")
            yield StreamEvent(type="finish", finish_reason="stop", tool_calls=None)

    llm = AsyncMock()
    llm.generate_stream = fake_stream

    events = []
    async for event in run_agent_loop(
        llm=llm,
        messages=[Message(role="user", content="search")],
        tools={"web_search": WebSearchTool()},
        max_steps=3,
    ):
        events.append(event)

    web_events = [event for event in events if isinstance(event, WebSearchEvent)]
    assert len(web_events) == 1
    assert web_events[0].tool_call_id == "search-1"
    reference = web_events[0].payload["refs"][0]
    assert reference["reference_tag"].startswith("ref_web_")
    assert reference["reference_tag"] == model_reference
    assert reference["url"] == "https://example.com"
    done = next(event for event in events if isinstance(event, DoneEvent))
    assert done.final_content == f"summary [{model_reference}]"


async def test_sub_agent_forwards_web_search_reference_event():
    """Sub-agent child web_search refs should be forwarded to the parent stream."""
    from box_agent.schema import FunctionCall, ToolCall

    call_num = 0
    model_reference = None

    async def fake_stream(*, messages, tools, **kwargs):
        nonlocal call_num, model_reference
        call_num += 1
        if call_num == 1:
            yield StreamEvent(
                type="finish",
                finish_reason="tool_use",
                tool_calls=[
                    ToolCall(
                        id="child-search-1",
                        type="function",
                        function=FunctionCall(name="web_search", arguments={"query": "example"}),
                    )
                ],
            )
        else:
            tool_message = next(
                message for message in messages
                if message.role == "tool" and message.tool_call_id == "child-search-1"
            )
            model_reference = json.loads(tool_message.content)["refs"][0]["reference_tag"]
            yield StreamEvent(type="text", delta=f"child summary [{model_reference}]")
            yield StreamEvent(type="finish", finish_reason="stop", tool_calls=None)

    llm = AsyncMock()
    llm.generate_stream = fake_stream

    tool = SubAgentTool(llm=llm, parent_tools={"web_search": WebSearchTool()})

    queue = asyncio.Queue()
    tool._event_queue = queue
    tool._parent_tool_call_id = "parent-sub-agent"

    result = await tool.execute(
        task="search in child",
    )

    forwarded = []
    while not queue.empty():
        forwarded.append(queue.get_nowait())

    assert result.success is True
    web_events = [
        event
        for event in forwarded
        if isinstance(event, SubAgentEvent) and isinstance(event.event, WebSearchEvent)
    ]
    assert len(web_events) == 1
    assert web_events[0].parent_tool_call_id == "parent-sub-agent"
    assert web_events[0].sub_agent_id.startswith("subagent-")
    reference = web_events[0].event.payload["refs"][0]
    assert reference["url"] == "https://example.com"
    assert reference["reference_tag"].startswith("ref_web_")
    assert reference["reference_tag"] == model_reference
    assert result.content == f"child summary [{model_reference}]"


async def test_sub_agent_web_extract_uses_child_model_and_parent_turn():
    """Child web extraction must not inherit the surrounding parent model."""
    from box_agent.schema import FunctionCall, ToolCall

    class FakeSession:
        arguments = None

        async def call_tool(self, name, arguments, *, meta=None):
            self.meta = meta
            assert name == "web_extract"
            self.arguments = arguments
            return SimpleNamespace(
                content=[SimpleNamespace(text="page content")],
                isError=False,
            )

    class ChildLLM:
        model = "child-model"
        max_output_tokens = 222

        def __init__(self):
            self.calls = 0

        async def generate_stream(self, *, messages, tools, **kwargs):
            self.calls += 1
            if self.calls == 1:
                yield StreamEvent(
                    type="finish",
                    finish_reason="tool_use",
                    tool_calls=[
                        ToolCall(
                            id="child-extract-1",
                            type="function",
                            function=FunctionCall(
                                name="web_extract",
                                arguments={"url": "https://example.com"},
                            ),
                        )
                    ],
                )
                return
            yield StreamEvent(type="text", delta="child summary")
            yield StreamEvent(type="finish", finish_reason="stop", tool_calls=None)

    session = FakeSession()
    web_extract = MCPTool(
        name="web_extract",
        description="extract",
        parameters={
            "type": "object",
            "properties": {"url": {"type": "string"}},
            "required": ["url"],
        },
        session=session,
        server_name="box-agent-web-extract",
    )
    child_llm = ChildLLM()
    tool = SubAgentTool(llm=child_llm, parent_tools={"web_extract": web_extract})

    parent_token = set_model_tool_context(
        model="parent-model",
        max_output_tokens=111,
        session_id="parent-session",
        turn_id="parent-turn",
    )
    try:
        result = await tool.execute(
            task="Extract and summarize the page",
        )
        restored_context = current_model_tool_context()
        assert restored_context is not None
        assert restored_context.model == "parent-model"
        assert restored_context.max_output_tokens == 111
        assert restored_context.session_id == "parent-session"
        assert restored_context.turn_id == "parent-turn"
    finally:
        reset_model_tool_context(parent_token)

    assert result.success is True
    assert session.meta == {
        "box_agent_session_id": "parent-session",
        "box_agent_turn_id": "parent-turn",
    }
    assert session.arguments == {
        "url": "https://example.com",
        "model": "child-model",
        "max_output_tokens": 222,
    }


async def test_empty_output_returns_error():
    """If the LLM produces no content, the tool should report failure."""
    llm = _make_llm(text="")
    tool = SubAgentTool(llm=llm, parent_tools={})
    result = await tool.execute(task="Do something")
    assert result.success is False
    assert "without producing output" in result.error


async def test_llm_exception_returns_error():
    """If the LLM raises, ToolResult should contain the error info."""
    from box_agent.tools.file_result_adapter import _tool_message_content_for_model

    llm = AsyncMock()

    async def boom(*, messages, tools, **kwargs):
        raise RuntimeError("API timeout")
        yield  # make it an async generator  # noqa: E501

    llm.generate_stream = boom
    tool = SubAgentTool(llm=llm, parent_tools={})
    result = await tool.execute(task="Try this")
    # The error is humanized via classify_llm_error: "API timeout" classifies as a
    # timeout, so the friendly Chinese message is surfaced rather than the raw string.
    assert result.success is False
    # No work was completed. The diagnostic belongs in error, once in model history.
    assert result.content == ""
    assert "超时" in result.error
    reply = _tool_message_content_for_model(
        tool_name=tool.name, arguments={}, result=result,
        visible_content=result.content, visible_error=result.error,
    )
    assert reply == f"Error: {result.error}"
    assert result.raw_output["stop_reason"] == "error"


# ── Parallel execution in core ───────────────────────────────


async def test_parallel_execution_in_core():
    """Multiple parallel_safe tool calls should be gathered concurrently."""
    import asyncio
    from box_agent.core import run_agent_loop
    from box_agent.schema import FunctionCall, ToolCall

    execution_order = []

    class SlowSubAgent(Tool):
        parallel_safe = True

        @property
        def name(self) -> str:
            return "sub_agent"

        @property
        def description(self) -> str:
            return "test"

        @property
        def parameters(self) -> dict:
            return {"type": "object", "properties": {"task": {"type": "string"}}, "required": ["task"]}

        async def execute(self, task: str) -> ToolResult:
            execution_order.append(f"start:{task}")
            await asyncio.sleep(0.05)
            execution_order.append(f"end:{task}")
            return ToolResult(success=True, content=f"Done: {task}")

    # LLM: first call returns 2 sub_agent tool calls, second call ends
    call_num = 0

    async def fake_stream(*, messages, tools, **kwargs):
        nonlocal call_num
        call_num += 1
        if call_num == 1:
            yield StreamEvent(type="text", delta="Delegating")
            yield StreamEvent(
                type="finish",
                finish_reason="tool_use",
                tool_calls=[
                    ToolCall(id="tc-1", type="function", function=FunctionCall(name="sub_agent", arguments={"task": "A"})),
                    ToolCall(id="tc-2", type="function", function=FunctionCall(name="sub_agent", arguments={"task": "B"})),
                ],
            )
        else:
            yield StreamEvent(type="text", delta="All done")
            yield StreamEvent(type="finish", finish_reason="stop", tool_calls=None)

    llm = AsyncMock()
    llm.generate_stream = fake_stream

    messages = [
        Message(role="system", content="You are helpful."),
        Message(role="user", content="Do two things"),
    ]
    tools = {"sub_agent": SlowSubAgent()}

    events = []
    async for event in run_agent_loop(llm=llm, messages=messages, tools=tools, max_steps=5):
        events.append(event)

    # Both starts should appear before either result (parallel execution)
    start_events = [e for e in events if hasattr(e, "tool_name") and hasattr(e, "arguments") and not hasattr(e, "success")]
    result_events = [e for e in events if hasattr(e, "success") and hasattr(e, "tool_name")]

    sub_starts = [e for e in start_events if e.tool_name == "sub_agent"]
    sub_results = [e for e in result_events if e.tool_name == "sub_agent"]

    assert len(sub_starts) == 2
    assert len(sub_results) == 2

    # Verify parallel execution: both starts happen before both ends
    assert execution_order[0].startswith("start:")
    assert execution_order[1].startswith("start:")


@pytest.mark.asyncio
async def test_parallel_sub_agent_progress_keeps_parent_tool_call_id():
    class TaskEchoLLM:
        async def generate(self, messages, tools=None):
            return LLMResponse(content=f"done {messages[-1].content}", finish_reason="stop")

        async def generate_stream(self, messages, tools=None, **kwargs):
            task = messages[-1].content
            await asyncio.sleep(0.02 if task == "A" else 0.01)
            yield StreamEvent(type="text", delta=f"done {task}")
            yield StreamEvent(type="finish", finish_reason="stop", tool_calls=None)

    tool = SubAgentTool(llm=TaskEchoLLM(), parent_tools={})
    queue: asyncio.Queue[SubAgentEvent] = asyncio.Queue()

    result_a, result_b = await asyncio.gather(
        tool.execute_with_event_context(
            event_queue=queue,
            parent_tool_call_id="parent-a",
            task="A",
        ),
        tool.execute_with_event_context(
            event_queue=queue,
            parent_tool_call_id="parent-b",
            task="B",
        ),
    )

    assert result_a.success is True
    assert result_b.success is True

    events: list[SubAgentEvent] = []
    while not queue.empty():
        events.append(queue.get_nowait())

    assert events
    assert {event.title for event in events} == {"A", "B"}
    assert {
        event.parent_tool_call_id
        for event in events
        if event.title == "A"
    } == {"parent-a"}
    assert {
        event.parent_tool_call_id
        for event in events
        if event.title == "B"
    } == {"parent-b"}


# ── Browser context isolation ────────────────────────────────


class _KeyObservingLLM:
    """Record the browser session key visible inside each child run."""

    def __init__(self, delay: float = 0.0):
        self.observed: list[str | None] = []
        self._delay = delay

    async def generate_stream(self, messages, tools=None, **kwargs):
        from box_agent.tools.browser_runtime_scope import current_browser_session_key

        self.observed.append(current_browser_session_key())
        if self._delay:
            await asyncio.sleep(self._delay)
        yield StreamEvent(type="text", delta="done")
        yield StreamEvent(type="finish", finish_reason="stop", tool_calls=None)


async def test_sub_agent_binds_derived_browser_session_key():
    """A child run sees `<parent>:<sub_agent_id>` and the parent key is restored."""
    from box_agent.tools.browser_runtime_scope import (
        current_browser_session_key,
        reset_browser_session_key,
        set_browser_session_key,
    )

    llm = _KeyObservingLLM()
    tool = SubAgentTool(llm=llm, parent_tools={})
    token = set_browser_session_key("sess-1")
    try:
        result = await tool.execute(task="browse something")
        assert current_browser_session_key() == "sess-1"
    finally:
        reset_browser_session_key(token)

    assert result.success is True
    assert len(llm.observed) == 1
    child_key = llm.observed[0]
    assert child_key is not None and child_key.startswith("sess-1:subagent-")
    assert child_key != "sess-1"


async def test_sub_agent_closes_its_browser_context_on_return(monkeypatch):
    """The derived key's BrowserContext is closed once the child returns."""
    from box_agent.tools import mcp_loader
    from box_agent.tools.browser_runtime_scope import (
        reset_browser_session_key,
        set_browser_session_key,
    )

    closed: list[str] = []

    async def fake_close(session_key: str) -> bool:
        closed.append(session_key)
        return True

    monkeypatch.setattr(mcp_loader, "close_browser_session", fake_close)

    llm = _KeyObservingLLM()
    tool = SubAgentTool(llm=llm, parent_tools={})
    token = set_browser_session_key("sess-2")
    try:
        await tool.execute(task="browse something")
    finally:
        reset_browser_session_key(token)

    assert closed == [llm.observed[0]]
    assert closed[0].startswith("sess-2:subagent-")


async def test_parallel_sub_agents_get_distinct_browser_keys():
    """Sibling children in one session never share a browser session key."""
    from box_agent.tools.browser_runtime_scope import (
        reset_browser_session_key,
        set_browser_session_key,
    )

    llm = _KeyObservingLLM(delay=0.01)
    tool = SubAgentTool(llm=llm, parent_tools={})
    token = set_browser_session_key("sess-3")
    try:
        results = await asyncio.gather(
            tool.execute(task="site A"),
            tool.execute(task="site B"),
            tool.execute(task="site C"),
        )
    finally:
        reset_browser_session_key(token)

    assert all(r.success for r in results)
    assert len(llm.observed) == 3
    assert len(set(llm.observed)) == 3
    assert all(k.startswith("sess-3:subagent-") for k in llm.observed)


@pytest.mark.parametrize("token_limit", [None, 12345])
def test_add_workspace_tools_wires_sub_agent_token_limit(tmp_path, token_limit) -> None:
    """Sub-agent config and live capability providers flow through setup."""
    from box_agent.config import AgentConfig, ToolLimitsConfig, ToolsConfig
    from box_agent.tools.setup import add_workspace_tools

    class Config:
        tool_limits = ToolLimitsConfig()
        agent = AgentConfig(sub_agent_token_limit=token_limit)
        tools = ToolsConfig(
            enable_bash=False,
            enable_file_tools=False,
            enable_todo=False,
            enable_sub_agent=True,
        )

    tools: list = []
    skill_loader = object()
    add_workspace_tools(
        tools,
        Config(),
        tmp_path,
        allow_full_access=False,
        llm=AsyncMock(),
        skill_loader=skill_loader,
        output=lambda *_: None,
    )

    sub_agent = next(t for t in tools if t.name == "sub_agent")
    assert sub_agent._token_limit == token_limit
    assert sub_agent._tool_limits.general.max_delegated_tool_calls == 512


@pytest.mark.parametrize("operation", ["write_file", "append_file", "edit_file", "apply_patch"])
async def test_parallel_children_must_reread_before_overwriting_a_peer(tmp_path, monkeypatch, operation):
    from box_agent.tools import ApplyPatchTool
    from box_agent.tools.file_tools import AppendTool, EditTool

    target = tmp_path / "shared.txt"
    target.write_text("base\n", encoding="utf-8")
    tools = {t.name: t for t in (
        cls(workspace_dir=str(tmp_path), allow_full_access=False)
        for cls in (ReadTool, WriteTool, AppendTool, EditTool, ApplyPatchTool)
    )}
    delegate = SubAgentTool(llm=AsyncMock(), parent_tools=tools)
    both_read = asyncio.Event()
    published = asyncio.Event()

    async def child(task, local, *_):
        read = local["read_file"]
        write = local["write_file"]
        path = {"path": target.name}
        assert (await read.invoke(path)).success
        if task == "first":
            await both_read.wait()
            result = await write.invoke({**path, "content": "peer\n"})
            published.set()
            return result
        blocked = tmp_path.parent / f"{tmp_path.name}-outside.txt"
        denied = await write.invoke({"path": str(blocked), "content": "denied"})
        assert not denied.success and not blocked.exists()
        both_read.set()
        await published.wait()
        arguments = {
            "write_file": {**path, "content": "updated\n"},
            "append_file": {**path, "content": "updated\n"},
            "edit_file": {**path, "old_str": "peer", "new_str": "updated"},
            "apply_patch": {"patch": "*** Begin Patch\n*** Update File: shared.txt\n@@\n-peer\n+updated\n*** End Patch"},
        }[operation]
        stale = await local[operation].invoke(arguments)
        assert not stale.success and stale.raw_output["code"] == "FS_STALE_VERSION"
        assert "read_file" in stale.error and target.read_text() == "peer\n"
        assert (await write.invoke({"path": "other.txt", "content": "independent"})).success
        assert "peer" in (await read.invoke(path)).content
        return await local[operation].invoke(arguments)

    monkeypatch.setattr(delegate, "_execute_child", child)
    results = await asyncio.wait_for(asyncio.gather(
        delegate.execute(task="first"), delegate.execute(task="second", run_in_background=True),
    ), 5)
    assert all(r.success for r in results), results
    assert target.read_text() == ("peer\nupdated\n" if operation == "append_file" else "updated\n")
    assert (tmp_path / "other.txt").read_text() == "independent"
    assert (await tools["write_file"].invoke({"path": target.name, "content": "parent"})).success


async def test_child_cannot_blindly_replace_existing_file_or_use_parent_read(tmp_path, monkeypatch):
    target = tmp_path / "existing.txt"
    target.write_text("old")
    tools = {"read_file": ReadTool(str(tmp_path)), "write_file": WriteTool(str(tmp_path))}
    delegate = SubAgentTool(llm=AsyncMock(), parent_tools=tools)
    assert (await tools["read_file"].invoke({"path": target.name})).success

    async def child(task, local, *_):
        write = local["write_file"]
        args = {"path": target.name, "content": "new"}
        assert (await write.invoke(args)).raw_output["code"] == "FS_STALE_VERSION"
        assert (await local["read_file"].invoke({"path": target.name})).success
        replacement = tmp_path / "replacement"
        replacement.write_text("old")
        replacement.replace(target)
        return await write.invoke(args)

    monkeypatch.setattr(delegate, "_execute_child", child)
    result = await delegate.execute(task="update")
    assert result.raw_output["code"] == "FS_STALE_VERSION" and target.read_text() == "old"
