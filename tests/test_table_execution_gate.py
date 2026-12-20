"""Table validation state never blocks execution, including restored gates.

Validation is evidence for completion; Python, Shell and sub-agent execution
stay available before, during and after it, whatever the data quality.
"""
import json

import pytest

from box_agent.schema import LLMResponse, Message
from box_agent.events import ToolCallResult
from box_agent.runtime import run_agent_loop
from box_agent.tools.base import Tool, ToolInvocationContext, ToolResult
from box_agent.tools.engine.execution import invoke_tool_once
from box_agent.tools.file.validate_table_tool import TableCompletionGate
from tests.test_validate_table_tool import setup_gate, ScriptedLLM, scripted_call
from tests.test_table_validation import FIELDS, row, write_table


class Executor(Tool):
    description = "Test execution with an observable side effect."
    parameters = {"type": "object", "properties": {}}

    def __init__(self, name="execute_code"):
        self._name = name
        self.calls = 0

    @property
    def name(self):
        return self._name

    async def execute(self):
        self.calls += 1
        return ToolResult(success=True, content="executed")


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["execute_code", "bash", "sub_agent"])
async def test_execution_is_never_blocked_by_validation_state(tmp_path, name):
    validator, gate, path = await setup_gate(tmp_path)
    other = tmp_path / "other.csv"
    write_table(other, [row(3)])
    gate.sources[other] = None
    executor = Executor(name)
    context = ToolInvocationContext(capability_gates=(gate,))
    assert (await invoke_tool_once(executor, {}, context)).success  # before any validation
    for source in (path, other):
        validated = await validator.invoke({"path": str(source), "fields": FIELDS},
                                          context=ToolInvocationContext(completion_gate=gate))
        assert validated.success
        assert (await invoke_tool_once(executor, {}, context)).success
    write_table(path, [row(9)])
    assert (await invoke_tool_once(executor, {}, context)).success  # changed input is a completion matter
    assert executor.calls == 4
    assert (await gate.check()).code == "TABLE_SOURCE_UNVERIFIED"


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["read_file", "get_skill", "list_skills", "tool_search", "sales_reference_rates"])
async def test_reading_and_capability_discovery_are_available_before_validation(tmp_path, name):
    _, gate, _ = await setup_gate(tmp_path)
    executor = Executor(name)
    assert (await invoke_tool_once(executor, {}, ToolInvocationContext(capability_gates=(gate,)))).success
    assert executor.calls == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("purpose,mode,allowed", [
    ("computation", "input", True), ("diagnosis", "input", True),
    ("computation", "edit_target", True),
])
async def test_invalid_originals_never_block_execution(tmp_path, purpose, mode, allowed):
    validator, gate, path = await setup_gate(tmp_path, rows=[row(1, amount="NaN")])
    await validator.invoke({"path": str(path), "fields": FIELDS, "purpose": purpose, "source_mode": mode},
                           context=ToolInvocationContext(completion_gate=gate))
    # Checkpoint round trip uses the same trusted receipts, not public result JSON.
    restored = TableCompletionGate.restore(validator, gate.context, json.loads(json.dumps(gate.snapshot())))
    executor = Executor()
    result = await invoke_tool_once(executor, {}, ToolInvocationContext(capability_gates=(restored,)))
    assert result.success is allowed and executor.calls == int(allowed)


@pytest.mark.asyncio
async def test_missing_or_disabled_gate_preserves_execution_and_gate_errors_fail_closed():
    executor = Executor()
    assert (await invoke_tool_once(executor, {})).success
    class Broken:
        async def check_invocation(self, name, arguments):
            raise ValueError("unavailable evidence")
    result = await invoke_tool_once(executor, {}, ToolInvocationContext(capability_gates=(Broken(),)))
    assert not result.success and "CAPABILITY_CHECK_FAILED" in result.error
    assert executor.calls == 1


@pytest.mark.asyncio
async def test_real_engine_runs_execution_before_and_after_validation(tmp_path, monkeypatch):
    validator, _, path = await setup_gate(tmp_path)
    executor = Executor()
    responses = [scripted_call(executor.name, {}, "early"),
                 scripted_call(validator.name, {"path": str(path), "fields": FIELDS}, "validate"),
                 scripted_call(executor.name, {}, "ready"),
                 LLMResponse(content="done", finish_reason="stop")]
    events = [e async for e in run_agent_loop(
        llm=ScriptedLLM(responses), messages=[Message(role="user", content=f"Process {path}")],
        tools={validator.name: validator, executor.name: executor}, max_steps=5, workspace_dir=str(tmp_path),
    )]
    results = {e.tool_call_id: e for e in events if isinstance(e, ToolCallResult)}
    assert results["early"].success
    assert results["validate"].success and results["ready"].success
    assert executor.calls == 2


@pytest.mark.asyncio
async def test_discovered_executor_runs_through_call_tool_before_validation(tmp_path, monkeypatch):
    from collections import OrderedDict
    from box_agent.schema import FunctionCall, StreamEvent, ToolCall
    from box_agent.tools.mcp_tool_catalog import MCPToolCatalog
    from box_agent.tools.mcp_tool_search import MCPToolExposureManager, ToolSearchTool
    from box_agent.tools.tool_call_tool import CallTool
    from box_agent.tools import local_tool_exposure
    monkeypatch.setattr(local_tool_exposure, "V2_DISCOVERABLE_LOCAL_NAMES",
                        local_tool_exposure.V2_DISCOVERABLE_LOCAL_NAMES | {"execute_code"})
    validator, _, path = await setup_gate(tmp_path)
    executor = Executor("execute_code")
    catalog, active = MCPToolCatalog(), OrderedDict()
    search = ToolSearchTool(catalog, active)
    exposure = MCPToolExposureManager(catalog, active)
    exposure.enable_stable_prefix(search)
    tools = {t.name: t for t in [validator, executor, search, CallTool()]}
    class LLM:
        step = 0
        async def generate_stream(self, messages, tools=None, **kwargs):
            self.step += 1
            if self.step == 1:
                name, arguments = "tool_search", {"tool_names": [executor.name, validator.name]}
            elif self.step in (2, 3, 4):
                result = next(m for m in messages if m.tool_call_id == "1" and m.role == "tool")
                refs = {item["name"]: item["tool_ref"] for item in json.loads(result.content)["activated"]}
                # The validator is discoverable too; both routes share one gate.
                target, payload = ((validator.name, {"path": str(path), "fields": FIELDS})
                                   if self.step == 3 else (executor.name, {}))
                name, arguments = "call_tool", {"tool_ref": refs[target], "arguments_json": json.dumps(payload)}
            else:
                yield StreamEvent(type="text", delta="done")
                yield StreamEvent(type="finish", finish_reason="stop")
                return
            yield StreamEvent(type="finish", finish_reason="tool_use", tool_calls=[
                ToolCall(id=str(self.step), type="function", function=FunctionCall(name=name, arguments=arguments))])
    events = [e async for e in run_agent_loop(
        llm=LLM(), messages=[Message(role="user", content=f"Process {path}")],
        tools=tools, max_steps=5, workspace_dir=str(tmp_path), tool_exposure_manager=exposure,
    )]
    results = {e.tool_call_id: e for e in events if isinstance(e, ToolCallResult)}
    assert results["2"].tool_name == "execute_code" and results["2"].success
    assert results["3"].tool_name == "validate_table" and results["3"].success
    assert results["4"].success and executor.calls == 2
