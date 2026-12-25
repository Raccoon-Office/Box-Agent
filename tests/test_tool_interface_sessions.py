"""Session-level protocol pinning and runtime-message compatibility."""
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from box_agent.agent import Agent
from box_agent.agent_session import AgentSession
from box_agent.config import AgentConfig, Config, LLMConfig, ToolsConfig
from box_agent.schema import FunctionCall, Message, StreamEvent, ToolCall
from box_agent.session_log import SessionLog, SessionLogIncompatible
from box_agent.tools.browser_intent import BrowserToolIntentPolicy
from box_agent.tools.engine.preparation import prepare_tools
from box_agent.tools.file_tools import AppendTool, WriteTool


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path / "home"))


@pytest.mark.asyncio
async def test_new_sessions_default_to_named_calls_with_compact_results(tmp_path):
    config = Config(llm=LLMConfig(api_key="test"), agent=AgentConfig(workspace_dir=str(tmp_path)),
                    tools=ToolsConfig())
    assert "tool_search_call_examples" not in config.agent.model_dump()
    def tools():
        return [AppendTool(workspace_dir=str(tmp_path), allow_full_access=False)]
    session = AgentSession.create(config=config, llm_client=SimpleNamespace(),
                                  system_prompt="system", tools=tools())
    public = Agent(SimpleNamespace(), "system", tools(), workspace_dir=str(tmp_path))
    for agent in (session.agent, public):
        assert agent.tool_interface_version == 3
        assert agent.tools["call_tool"].parameters["required"] == ["name", "arguments"]
        prepare_tools(agent.tools.values(), tool_exposure=agent.mcp_tool_exposure)
        result = await agent.tools["tool_search"].execute(tool_names=["append_file"])
        payload = json.loads(result.content)
        assert set(payload) == {"tools"}
        assert "call_tool(name, arguments)" in agent.system_prompt
        assert "<available_deferred_tools>" in agent.system_prompt
        assert "call_examples" not in payload and "tool_ref" not in result.content


def test_named_discovery_distinguishes_catalog_names_from_directly_callable_tools(tmp_path):
    from tests.test_local_tool_search import LocalTool

    agent = Agent(SimpleNamespace(), "system", [LocalTool("generate_image")], workspace_dir=str(tmp_path))
    guidance = agent.system_prompt.split("## Discoverable tools\n", 1)[1]
    assert "Tools listed in the latest <available_deferred_tools> catalog are for discovery only." in guidance
    assert "directly only if their full definitions are in the request's tools array" in guidance


def test_named_discovery_keeps_routing_and_hints_but_leaves_parameters_to_search(tmp_path):
    from tests.test_local_tool_search import LocalTool

    agent = Agent(SimpleNamespace(), "system", [LocalTool("generate_image")], workspace_dir=str(tmp_path))
    guidance = agent.system_prompt.split("## Discoverable tools\n", 1)[1]
    assert "Call tools listed in the current request directly" in guidance
    assert "call_tool(name, arguments)" in guidance
    assert "unless their full input_schema is already available" in guidance
    assert guidance.count("<available_deferred_tools>") == 1
    assert "→ generate_image" in guidance
    search_fields = agent.tools["tool_search"].parameters["properties"]
    for field in ("queries", "tool_names", "top_k"):
        assert search_fields[field]["description"]
        assert field not in guidance


@pytest.mark.parametrize("version", [1, 2, 3])
def test_session_keeps_pinned_tool_protocol_after_config_change_and_reopen(tmp_path, version):
    config_path = tmp_path / "config.yaml"
    config_path.write_text(f"api_key: test\nagent:\n  tool_interface_version: {version}\n")
    assert Config.from_yaml(config_path).agent.tool_interface_version == version
    other_version = 3 if version != 3 else 2
    log = SessionLog.create(tmp_path / "logs", session_id="session", cwd=tmp_path)
    try:
        assert log.bind_tool_interface_version(version) == version
        assert log.bind_tool_interface_version(other_version) == version
    finally:
        log.close()
    log = SessionLog.open(tmp_path / "logs", session_id="session", cwd=tmp_path)
    try:
        agent = Agent(SimpleNamespace(), "system", [], workspace_dir=str(tmp_path),
                      session_log=log, tool_interface_version=other_version)
        assert agent.tool_interface_version == version
        assert len([event for event in log.events if event["type"] == "tools/contract"]) == int(version != 1)
    finally:
        log.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("recorded, effective", [(1, 1), (2, 2), (3, 3), (4, 3)])
async def test_history_reopens_without_rewriting_the_original_contract(tmp_path, recorded, effective):
    log = SessionLog.create(tmp_path / "logs", session_id="past", cwd=tmp_path)
    if recorded != 1:
        log.append("tools/contract", {"version": recorded})
    log.flush()
    log.close()
    log = SessionLog.open(tmp_path / "logs", session_id="past", cwd=tmp_path)
    try:
        agent = Agent(SimpleNamespace(), "system", [AppendTool(workspace_dir=str(tmp_path))],
                      workspace_dir=str(tmp_path), session_log=log)
        assert agent.tool_interface_version == effective
        contracts = [e["data"]["version"] for e in log.events if e["type"] == "tools/contract"]
        assert contracts == ([] if recorded == 1 else [recorded])
        if effective == 1:
            assert "call_tool" not in agent.tools and not agent.stable_prefix
            return
        prepare_tools(agent.tools.values(), tool_exposure=agent.mcp_tool_exposure)
        payload = json.loads((await agent.tools["tool_search"].execute(tool_names=["append_file"])).content)
        if effective == 2:
            assert "call_examples" not in payload and payload["activated"][0]["tool_ref"]
            assert agent.tools["call_tool"].parameters["required"] == ["tool_ref", "arguments_json"]
        else:
            assert set(payload) == {"tools"} and "call_tool(name, arguments)" in agent.system_prompt
            assert agent.tools["call_tool"].parameters["required"] == ["name", "arguments"]
    finally:
        log.close()


@pytest.mark.asyncio
async def test_retired_log_preserves_completed_direct_calls_and_uses_wrapper_for_new_work(tmp_path):
    path = tmp_path / "shift.txt"
    path.write_text("first\n")
    history = [
        Message(role="user", content="Write first"),
        Message(role="assistant", content="", tool_calls=[ToolCall(
            id="old", type="function", function=FunctionCall(
                name="append_file", arguments={"path": "shift.txt", "content": "first\n"},
            ),
        )]),
        Message(role="tool", name="append_file", tool_call_id="old", content="old result"),
        Message(role="assistant", content="done"),
    ]
    root = tmp_path / "logs"
    log = SessionLog.create(root, session_id="upgrade", cwd=tmp_path)
    try:
        log.append("tools/contract", {"version": 4})
        log.append("turn/start", {"turn": 1})
        log.append_unlogged_messages(history, turn=1, step=1)
        log.append("turn/end", {"turn": 1})
    finally:
        log.close()

    class Model:
        async def generate_stream(self, messages, tools=None, **kwargs):
            names = {tool.name for tool in tools}
            assert "call_tool" in names and "append_file" not in names
            prior = next(m for m in messages if m.tool_call_id == "old")
            assert prior.content == "old result"
            if any(m.tool_call_id == "new" for m in messages):
                yield StreamEvent(type="text", delta="ok")
                yield StreamEvent(type="finish", finish_reason="stop")
                return
            if any(m.tool_call_id == "find" for m in messages):
                step, name, args = "new", "call_tool", {
                    "name": "append_file", "arguments": {"path": "shift.txt", "content": "second\n"},
                }
            else:
                step, name, args = "find", "tool_search", {"tool_names": ["append_file"]}
            yield StreamEvent(type="finish", finish_reason="tool_use", tool_calls=[ToolCall(
                id=step, type="function", function=FunctionCall(name=name, arguments=args),
            )])

    log = SessionLog.open(root, session_id="upgrade", cwd=tmp_path)
    try:
        agent = Agent(Model(), "system", [AppendTool(workspace_dir=str(tmp_path), allow_full_access=False)],
                      workspace_dir=str(tmp_path), session_log=log, max_steps=4)
        await agent.aadd_user_message("Append second")
        _ = [event async for event in agent.run_events()]
        assert agent.tool_interface_version == 3
        assert path.read_text() == "first\nsecond\n"
        assert [e["data"]["version"] for e in log.events if e["type"] == "tools/contract"] == [4]
        calls = [(tc.id, tc.function.name) for m in log.replay().messages for tc in m.tool_calls or []]
        assert calls == [("old", "append_file"), ("find", "tool_search"), ("new", "call_tool")]
    finally:
        log.close()


def test_retired_settings_cannot_select_direct_discovery(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text("api_key: test\nagent:\n  tool_interface_version: 4\n  tool_search_call_examples: false\n")
    assert Config.from_yaml(path).agent.tool_interface_version == 3
    with pytest.raises(ValueError, match="tool interface"):
        Agent(SimpleNamespace(), "system", [], tool_interface_version=4)


def test_unmarked_historical_session_stays_legacy_even_when_empty(tmp_path):
    log = SessionLog.create(tmp_path / "logs", session_id="session", cwd=tmp_path)
    log.close()
    log = SessionLog.open(tmp_path / "logs", session_id="session", cwd=tmp_path)
    try:
        assert log.bind_tool_interface_version(2) == 1
        assert not log.events
    finally:
        log.close()


def test_unknown_tool_protocol_is_rejected_without_recovery(tmp_path):
    log = SessionLog.create(tmp_path / "logs", session_id="session", cwd=tmp_path)
    log.append("tools/contract", {"version": 999})
    log.flush()
    log.close()
    with pytest.raises(SessionLogIncompatible, match="tool interface"):
        SessionLog.open(tmp_path / "logs", session_id="session", cwd=tmp_path, recover=True)


def test_runtime_catalog_does_not_change_bound_browser_target():
    binding = "dddddddd-aaaa-4444-9999-000000000001:17"
    messages = [Message(role="user", content="Look at the current browser tab"),
                Message(role="user", source="runtime", content="Skill catalog"),
                Message(role="tool", name="user_browser_snapshot", tool_call_id="tabs", content="Success",
                        user_browser_tab=binding),
                Message(role="assistant", content="Here is the current tab."),
                Message(role="user", content="Continue"),
                Message(role="user", source="runtime", content="New catalog")]
    policy = BrowserToolIntentPolicy.for_turn(current_turn_text=None, messages=messages)
    arguments, expected = policy.prepare_call(
        "user_browser_snapshot", {}, {"properties": {"expected_tab": {"type": "string"}}},
    )
    assert arguments == {"expected_tab": binding} and expected == binding


def test_write_tool_root_changes_do_not_mutate_its_schema(tmp_path):
    tool = WriteTool(workspace_dir=str(tmp_path))
    before = tool.to_schema()
    tool.relative_root_dir = tmp_path / "other"
    assert tool.to_schema() == before
