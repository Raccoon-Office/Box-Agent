"""Verify scheduled-turn isolation on a shared ACP connection."""

import asyncio
import socket

import pytest
from acp.agent.connection import AgentSideConnection
from acp.connection import Connection

from box_agent.acp.stdio_compat import StdioTransport
from box_agent.injections import InjectionKind, InjectionManager, MessageInjection
from box_agent.tools.engine.preparation import prepare_tools
from box_agent.tools.mcp_loader import MCPTool
from box_agent.tools.schedule_policy import scheduled_turn
from tests.test_acp_history_edit import CaptureLLM, adapter


@pytest.mark.asyncio
@pytest.mark.parametrize("remote_name", ["run_schedule", "clone_schedule"])
async def test_schedule_marker_is_scoped_to_one_acp_turn(tmp_path, remote_name):
    tool = MCPTool("alias", "run", {"type": "object"}, object(),
                   server_name="schedule", remote_name=remote_name, system_mcp=True)
    started, release = asyncio.Event(), asyncio.Event()
    visible = []

    class Probe(CaptureLLM):
        async def generate_stream(self, *args, **kwargs):
            if not started.is_set():
                started.set()
                await release.wait()
            visible.append(tool.name in prepare_tools([tool]).targets)
            async for event in super().generate_stream(*args, **kwargs):
                yield event

    updates = []

    async def on_message(method, params, notification):
        if method == "session/update":
            updates.append(params["update"])

    llm = Probe()
    host = adapter(tmp_path, llm)
    local, remote = socket.socketpair()
    reader, writer = await asyncio.open_connection(sock=local)
    agent_reader, agent_writer = await asyncio.open_connection(sock=remote)
    server = AgentSideConnection(host, StdioTransport(agent_reader, agent_writer), use_unstable_protocol=True)
    host._conn = server
    client = Connection(on_message, StdioTransport(reader, writer))

    async def call(method, params):
        return await asyncio.wait_for(client.send_request(method, params), 10)

    async def prompt(sid, **meta):
        return await call("session/prompt", {"sessionId": sid, "_meta": meta,
                                             "prompt": [{"type": "text", "text": "report"}]})

    try:
        await call("initialize", {"protocolVersion": 1, "clientCapabilities": {}})
        params = {"cwd": str(tmp_path), "mcpServers": []}
        first = (await call("session/new", {**params, "_meta": {"scheduleTaskId": "task-a"}}))["sessionId"]
        peer = (await call("session/new", params))["sessionId"]
        pending = asyncio.create_task(prompt(
            first, scheduleTaskId="task-a", selectedSkillNames=[" daily ", "daily", "chart"],
        ))
        await asyncio.wait_for(started.wait(), 5)
        await prompt(peer)
        release.set()
        await pending
        await prompt(first)
        await call("session/resume", {**params, "sessionId": first, "_meta": {"scheduleTaskId": "other"}})
        await prompt(first)
        await prompt(first, scheduleTaskId="task-a")
        attachment = tmp_path / "input.csv"
        attachment.write_text("col\n1\n", encoding="utf-8")
        await call("session/prompt", {
            "sessionId": peer, "_meta": {"scheduleTaskId": "task-b"},
            "prompt": [{"type": "text", "text": "分析本次附件"},
                       {"type": "resource_link", "uri": attachment.as_uri(), "name": attachment.name}],
        })
        assert visible == [True, False, True, True, False, False]
        await call("session/resume", {**params, "sessionId": first, "_meta": {
            "replayFrom": {"type": "cursor"}, "replayRequestId": "page",
        }})
        replay = [u for u in updates if u.get("_meta", {}).get("replayRequestId") == "page"]
        assert [u["content"]["text"] for u in replay if u["sessionUpdate"] == "user_message_chunk"] == ["report"] * 4
        assert "你正在执行一个已经创建并触发的定时任务。" not in str(updates)
        for sid in (first, peer):
            log = host._sessions[sid].agent.session_log.path.read_text(encoding="utf-8")
            assert "turn_instruction" not in log and "你正在执行一个已经创建并触发的定时任务。" not in log
        assert [str(req).count("你正在执行一个已经创建并触发的定时任务。") for req in llm.requests] == [0, 1, 0, 0, 1, 1]
        instructions = [m.content for req in llm.requests for m in req if m.name == "turn_instruction"]
        assert len(instructions) == 3
        skills, plain, files = instructions
        for instruction in instructions:
            assert "create_scheduled_task" not in instruction
            assert "不要创建、修改、启停、删除或重新触发定时任务" in instruction
        assert "必须先调用 get_skill" in skills and skills.count("- daily") == 1
        assert "- daily\n- chart" in skills and "某个 Skill 不存在" in skills
        assert "资源链接" not in skills
        assert "get_skill" not in plain and "数据源" not in plain and "资源链接" not in plain
        assert "不要追问执行时间、频率或推送时间" in plain
        assert "不要编造文件内容" in files and "通过可用工具读取实际内容" in files
        assert "存储 key" not in files and "input.csv" not in files
        assert sum(str(m.model_content()).count("分析本次附件") for m in llm.requests[-1]) == 1
        assert "分析本次附件" not in files and "用户任务：" not in files
        listed = await call("session/list", {"cwd": str(tmp_path)})
        sessions = {item["sessionId"]: item for item in listed["sessions"]}
        assert sessions[first]["_meta"] == {"scheduleTaskId": "task-a"}
        assert "_meta" not in sessions[peer]
    finally:
        release.set()
        await host.aclose()
        await client.close()
        await server.close()
        writer.close()
        agent_writer.close()
        await asyncio.gather(writer.wait_closed(), agent_writer.wait_closed())


@pytest.mark.asyncio
async def test_stale_schedule_call_does_not_stop_independent_work(monkeypatch):
    from collections import OrderedDict

    from box_agent.events import ToolCallResult
    from box_agent.runtime import run_agent_loop
    from box_agent.schema import FunctionCall, LLMResponse, Message, ToolCall
    from box_agent.tools.mcp_tool_catalog import MCPToolCatalog
    from box_agent.tools.mcp_tool_search import MCPToolExposureManager
    from box_agent.kernel.compact_engine import DefaultCompactEngine
    from tests.test_mcp_tool_search import FakeMCPTool, MockLLM

    catalog = MCPToolCatalog()
    blocked = FakeMCPTool("old_alias", "schedule", always_load=True, remote_name="run_schedule")
    blocked.system_mcp = True
    other = FakeMCPTool("lookup", "crm", always_load=True)
    for tool in (blocked, other):
        catalog.replace_server(tool.server_name, [tool])
    manager = MCPToolExposureManager(catalog, OrderedDict())

    def attempt(name):
        call = ToolCall(id=name, type="function", function=FunctionCall(name=name, arguments={}))
        return LLMResponse(content="", tool_calls=[call], finish_reason="tool")

    requests = []
    compactions = []
    compact = DefaultCompactEngine.compact_if_needed

    async def capture(self, inputs):
        compactions.append(inputs)
        return await compact(self, inputs)

    monkeypatch.setattr(DefaultCompactEngine, "compact_if_needed", capture)

    class Probe(MockLLM):
        async def generate_stream(self, messages, **kwargs):
            requests.append(str(messages))
            async for event in super().generate_stream(messages, **kwargs):
                yield event

    llm = Probe([
        attempt(blocked.name), attempt(other.name),
        LLMResponse(content="done", tool_calls=[], finish_reason="stop"),
    ])
    queue = InjectionManager()
    with scheduled_turn(True, queue):
        events = [event async for event in run_agent_loop(
            llm=llm, messages=[Message(role="system", content="test")], inject_queue=queue,
            tools={t.name: t for t in (blocked, other)}, max_steps=3,
            tool_exposure_manager=manager,
        )]
    assert all(blocked.name not in names for names in llm.offered_names)
    assert blocked.calls == 0 and other.calls == 1
    assert [req.count("你正在执行一个已经创建并触发的定时任务。") for req in requests] == [1, 1, 1]
    assert compactions
    for inputs in compactions:
        assert "你正在执行一个已经创建并触发的定时任务。" not in str((inputs.history, inputs.durable_history, inputs.summary_request_history))
    assert any(isinstance(e, ToolCallResult) and e.tool_call_id == blocked.name and e.error for e in events)


def test_schedule_instruction_preserves_device_updates_and_cleans_up_on_cancel():
    queue = InjectionManager()

    def device(history):
        yield MessageInjection(InjectionKind.RUNTIME_STATE, "status", user_visible=False, message_name="device")

    queue.request_injections = device
    with pytest.raises(asyncio.CancelledError), scheduled_turn(True, queue):
        messages, events = queue.prepare_request_context([])
        assert [m.name for m in messages] == ["device", "turn_instruction"]
        assert [e.content for e in events] == ["status"]
        raise asyncio.CancelledError
    assert queue.request_injections is device
    assert queue.turn_instruction is None


def test_scheduled_connector_only_requires_real_data_without_file_instructions():
    queue = InjectionManager()
    with scheduled_turn(True, queue, has_connectors=True):
        messages, events = queue.prepare_request_context([])
        assert not events and len(messages) == 1
        assert "通过可用工具读取实际内容" in messages[0].content
        assert "资源链接" not in messages[0].content
    assert queue.prepare_request_context([]) == ([], [])
