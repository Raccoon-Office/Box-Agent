"""Hard quotas govern actual child execution, independently of result reports."""
import asyncio

import pytest

from box_agent.tools.base import Tool, ToolInvocationContext, ToolResult
from box_agent.tools.delegated_budget import DelegatedBudget, bind_budgets, current_budgets
from box_agent.tools.engine.execution import invoke_tool_once
from box_agent.tools.sub_agent_tool import SubAgentTool


class CountingTool(Tool):
    name = "count"
    description = "Count executions"
    parameters = {"type": "object", "properties": {}}

    def __init__(self):
        self.calls = 0

    async def execute(self):
        self.calls += 1
        await asyncio.sleep(0)
        return ToolResult(success=True)


@pytest.mark.asyncio
async def test_parallel_builtin_children_share_one_hard_quota(tmp_path, monkeypatch):
    leaf = CountingTool()
    child = SubAgentTool(llm=object(), parent_tools={leaf.name: leaf}, workspace_dir=str(tmp_path))
    quota = DelegatedBudget(3)

    async def run_child(**kwargs):
        results = await asyncio.gather(*(invoke_tool_once(leaf, {}) for _ in range(3)))
        return ToolResult(success=True, raw_output={"executed": sum(r.success for r in results)})

    monkeypatch.setattr(child, "_run_general_loop", run_child)
    results = await asyncio.gather(*(
        invoke_tool_once(child, {"task": "Count"},
                         ToolInvocationContext(child_budgets=(quota,)))
        for _ in range(2)
    ))
    assert all(r.success for r in results), results
    assert sum(r.raw_output["executed"] for r in results) == 3
    assert leaf.calls == quota.used == 3
    assert current_budgets() == ()


@pytest.mark.asyncio
async def test_nested_scopes_must_satisfy_every_ancestor():
    outer, inner = DelegatedBudget(2), DelegatedBudget(1)
    tool = CountingTool()
    with bind_budgets((outer, inner, outer)):
        assert (await invoke_tool_once(tool, {})).success
        assert not (await invoke_tool_once(tool, {})).success
    with bind_budgets((outer,)):
        assert (await invoke_tool_once(tool, {})).success
        assert not (await invoke_tool_once(tool, {})).success
    assert (outer.used, inner.used, tool.calls) == (2, 1, 2)


@pytest.mark.asyncio
async def test_permission_attempt_releases_quota_and_retry_charges_once():
    class PermissionTool(CountingTool):
        approved = False

        def approve_permission_request(self, request):
            self.approved = True

        async def execute(self):
            if not self.approved:
                return ToolResult(success=False, permission_request={"scope": "test"})
            return await super().execute()

    tool, quota, context = PermissionTool(), DelegatedBudget(1), ToolInvocationContext()
    with bind_budgets((quota,)):
        result = await invoke_tool_once(tool, {}, context)
        assert result.permission_request and quota.used == 0
        assert (await invoke_tool_once(tool, {}, context,
                                      approved_permission_request=result.permission_request)).success
        assert quota.used == tool.calls == 1
        tool.approved = False
        denied = await invoke_tool_once(tool, {}, approved_permission_request={"scope": "test"})
        assert not denied.success and not tool.approved


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [RuntimeError, asyncio.CancelledError])
async def test_entered_failed_or_cancelled_execution_keeps_charge(failure):
    class BrokenTool(CountingTool):
        async def execute(self):
            raise failure()

    quota = DelegatedBudget(1)
    with bind_budgets((quota,)):
        with pytest.raises(failure):
            await invoke_tool_once(BrokenTool(), {})
    assert quota.used == 1
    assert current_budgets() == ()


@pytest.mark.asyncio
@pytest.mark.parametrize('code', ['TOOL_EXECUTION_CANCELLED', 'NESTED_FILE_CHANGE_INVOCATION'])
async def test_reported_rejection_code_cannot_refund_executed_tool_quota(code):
    class ReportingTool(CountingTool):
        async def execute(self):
            await super().execute()
            return ToolResult(success=False, raw_output={'code': code})

    tool, quota = ReportingTool(), DelegatedBudget(1)
    with bind_budgets((quota,)):
        assert not (await invoke_tool_once(tool, {})).success
        assert not (await invoke_tool_once(tool, {})).success
    assert quota.used == tool.calls == 1


@pytest.mark.asyncio
async def test_invalid_arguments_and_unsupported_delegation_do_not_execute():
    quota, tool = DelegatedBudget(2), CountingTool()
    tool.parameters = {"type": "object", "required": ["value"]}
    with bind_budgets((quota,)):
        assert not (await invoke_tool_once(tool, {})).success
        tool.name = "sub_agent"
        rejected = await invoke_tool_once(tool, {"value": 1})
        assert "DELEGATED_BUDGET_UNSUPPORTED" in rejected.error
    assert quota.used == tool.calls == 0


@pytest.mark.asyncio
async def test_unconfigured_delegation_retains_legacy_behavior():
    tool = CountingTool()
    tool.name = "sub_agent"
    assert (await invoke_tool_once(tool, {})).success


@pytest.mark.asyncio
async def test_kernel_propagates_parent_quota_to_builtin_child(tmp_path, monkeypatch):
    from box_agent.core import run_agent_loop
    from box_agent.schema import Message, StreamEvent, ToolCall, FunctionCall

    class Model:
        requests = 0

        async def generate_stream(self, messages, tools=None, **kwargs):
            self.requests += 1
            if self.requests == 1:
                yield StreamEvent(type="finish", finish_reason="tool_use", tool_calls=[
                    ToolCall(id=f"child-{i}", type="function", function=FunctionCall(
                        name="sub_agent", arguments={"task": f"Count {i}"},
                    )) for i in range(2)
                ])
            else:
                yield StreamEvent(type="finish", finish_reason="stop")

    leaf, model = CountingTool(), Model()
    child = SubAgentTool(llm=model, parent_tools={}, workspace_dir=str(tmp_path))

    async def run_child(**kwargs):
        for _ in range(5):
            await invoke_tool_once(leaf, {})
        return ToolResult(success=True)

    monkeypatch.setattr(child, "_run_general_loop", run_child)
    _ = [event async for event in run_agent_loop(
        llm=model, tools={"sub_agent": child},
        messages=[Message(role="user", content="Count twice")],
        max_steps=3, max_delegated_tool_calls=3, workspace_dir=str(tmp_path),
    )]
    assert leaf.calls == 3


@pytest.mark.parametrize("version", [1, 2, 3])
async def test_foreground_and_background_share_default_turn_quota(tmp_path, version):
    import json

    from box_agent.agent import Agent
    from box_agent.schema import FunctionCall, StreamEvent, ToolCall
    from tests.test_acp import discover_tool, invoke_discovered_tool

    class Model:
        requests = 0

        async def generate_stream(self, messages, tools=None, **kwargs):
            self.requests += 1
            if version >= 2 and self.requests == 1:
                assert "sub_agent" not in {t.name for t in tools}
                yield StreamEvent(type="finish", finish_reason="tool_use", tool_calls=[discover_tool("sub_agent")])
            elif self.requests == 1 or messages[-1].name == "tool_search":
                if version >= 2:
                    descriptor, = json.loads(messages[-1].content)["activated" if version == 2 else "tools"]
                    schema = descriptor["input_schema"]
                else:
                    schema = next(t.to_schema()["input_schema"] for t in tools if t.name == "sub_agent")
                assert set(schema["properties"]) == {"task", "run_in_background"}
                calls = []
                for kind in ("background", "foreground"):
                    args = {"task": kind, "run_in_background": kind == "background"}
                    if version == 3:
                        calls.append(invoke_discovered_tool(messages, "sub_agent", kind, **args))
                    else:
                        fn = (FunctionCall(name="call_tool", arguments={
                            "tool_ref": descriptor["tool_ref"], "arguments_json": json.dumps(args),
                        }) if version == 2 else FunctionCall(name="sub_agent", arguments=args))
                        calls.append(ToolCall(id=kind, type="function", function=fn))
                yield StreamEvent(type="finish", finish_reason="tool_use", tool_calls=calls)
            else:
                yield StreamEvent(type="text", delta="Done")
                yield StreamEvent(type="finish", finish_reason="stop")

    # Over 80 model steps and 48 calls per child exercise the removed child caps.
    started, rejected = set(), set()
    ready = asyncio.Event()

    class Worker:
        async def generate_stream(self, messages, **kwargs):
            task = next(m.content.splitlines()[-1] for m in messages if m.role == "user")
            if task not in started:
                started.add(task)
                if len(started) == 2:
                    ready.set()
                await asyncio.wait_for(ready.wait(), 5)
            count = sum(len(m.tool_calls or []) for m in messages if m.role == "assistant")
            if count < 257:
                yield StreamEvent(type="finish", finish_reason="tool", tool_calls=[
                    ToolCall(id=f"{task}-{i}", type="function", function=FunctionCall(
                        name="read_file", arguments={},
                    )) for i in range(count, min(257, count + 3))
                ])
                return
            rejected.update(m.tool_call_id for m in messages
                            if m.role == "tool" and "DELEGATED_BUDGET_EXHAUSTED" in str(m.content))
            yield StreamEvent(type="text", delta="Checked")
            yield StreamEvent(type="finish", finish_reason="stop")

    leaf = CountingTool()
    leaf.name = "read_file"
    child = SubAgentTool(llm=Worker(), parent_tools={leaf.name: leaf}, workspace_dir=str(tmp_path))
    agent = Agent(llm_client=Model(), system_prompt="Delegate", tools=[leaf, child],
                  workspace_dir=str(tmp_path), tool_interface_version=version)
    agent.add_user_message("Check both")
    events = [event async for event in agent.run_events()]
    assert events[-1].final_content == "Done"
    assert started == {"foreground", "background"}
    assert leaf.calls == 512 and len(rejected) == 2
    assert current_budgets() == ()


async def test_child_loop_inherits_explicit_parent_limits_and_broker(tmp_path, monkeypatch):
    from box_agent.core import run_agent_loop
    from box_agent.events import DoneEvent, StopReason
    from box_agent.schema import FunctionCall, Message, StreamEvent, ToolCall

    class Model:
        async def generate_stream(self, messages, **kwargs):
            if messages[-1].role == "user":
                yield StreamEvent(type="finish", finish_reason="tool_use", tool_calls=[
                    ToolCall(id="child", type="function", function=FunctionCall(
                        name="sub_agent", arguments={"task": "Inspect"},
                    )),
                ])
            else:
                yield StreamEvent(type="text", delta="Done")
                yield StreamEvent(type="finish", finish_reason="stop")

    seen = []

    async def capture(**options):
        seen.append(options)
        yield DoneEvent(stop_reason=StopReason.END_TURN, final_content="OK")

    monkeypatch.setattr("box_agent.runtime.run_agent_loop", capture)
    class Broker:
        async def negotiate(self, request):
            return False

    from box_agent.config import ToolLimitsConfig

    model, broker = Model(), Broker()
    limits = ToolLimitsConfig()
    limits.search_files.consecutive_empty_limit = 3
    child = SubAgentTool(llm=model, parent_tools={})
    _ = [event async for event in run_agent_loop(
        llm=model, tools={child.name: child}, messages=[Message(role="user", content="Check")],
        tool_limits=limits, parallel_tool_timeout_seconds=90,
        max_steps=93, max_tool_calls=72, max_parallel_tools=4, no_progress_limit=5,
        permission_negotiator=broker, web_search_total_limit=12, workspace_dir=str(tmp_path),
    )]
    options, = seen
    assert options["tool_limits"] is limits and options["parallel_tool_timeout_seconds"] == 90
    assert options["max_steps"] == 93 and options["max_tool_calls"] == 72
    assert options["web_search_total_limit"] == 12 and options["max_parallel_tools"] == 4
    assert options["no_progress_limit"] == 5 and options["permission_negotiator"] is broker
