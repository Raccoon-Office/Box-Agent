"""Search is opt-in on each ACP prompt, including shared connections."""

import asyncio
import socket
from unittest.mock import AsyncMock

import pytest
from acp.agent.connection import AgentSideConnection
from acp.connection import Connection

from box_agent.acp import RequestError
from box_agent.acp.stdio_compat import StdioTransport
from box_agent.injections import InjectionManager
from box_agent.tools import mcp_loader, web_tools
from box_agent.tools.mcp_tool_catalog import MCPToolCatalog
from box_agent.tools.web_search_policy import web_search_turn
from box_agent.tools.web_tools import FirstPartyWebTool
from tests.test_acp_history_edit import CaptureLLM, adapter
from tests.test_mcp_tool_search import FakeMCPTool


@pytest.mark.asyncio
@pytest.mark.parametrize("extract", [False, True])
async def test_search_requested_without_registered_search_tool(tmp_path, extract):
    llm = CaptureLLM()
    host = adapter(tmp_path, llm)
    if extract:
        host._base_tools.append(FirstPartyWebTool("web_extract"))
    try:
        session = await host.new_session(cwd=str(tmp_path), mcp_servers=[])
        for meta in ({"webSearchEnable": True}, {}):
            await host.prompt(session_id=session.sessionId, prompt=[{"type": "text", "text": "report"}], **meta)
        first, second = llm.requests
        instruction, = [m.content for m in first if m.name == "turn_instruction"]
        assert "联网搜索工具暂不可用" in instruction
        assert "本轮已开启联网搜索" not in instruction
        assert "用户明确指定的网址" not in instruction or extract
        assert [m.name for m in second if m.name == "turn_instruction"] == (["turn_instruction"] if extract else [])
        assert "联网搜索工具暂不可用" not in str(second)
    finally:
        await host.aclose()


@pytest.mark.asyncio
async def test_web_search_is_scoped_to_one_acp_prompt(tmp_path, monkeypatch):
    started, release = asyncio.Event(), asyncio.Event()
    peer_started, first_checked = asyncio.Event(), asyncio.Event()
    offered = []
    search = FirstPartyWebTool("web_search")
    backend = FakeMCPTool(search.name, search.server_name)
    catalog = MCPToolCatalog()
    catalog.replace_server(search.server_name, [backend])
    monkeypatch.setattr(web_tools, "get_mcp_tool_catalog", lambda: catalog)
    wait = AsyncMock()
    monkeypatch.setattr(mcp_loader, "wait_for_mcp_server", wait)
    attempts = {}

    class Probe(CaptureLLM):
        async def generate_stream(self, messages, tools=None, **kwargs):
            if not started.is_set():
                started.set()
                # Recheck the same live tool while both prompt scopes are active.
                await asyncio.wait_for(peer_started.wait(), 5)
                attempts["first"] = await search.execute(query="first")
                first_checked.set()
                await release.wait()
            elif not peer_started.is_set():
                peer_started.set()
                await asyncio.wait_for(first_checked.wait(), 5)
                attempts["peer"] = await search.execute(query="peer")
            offered.append({tool.name for tool in tools or []})
            async for event in super().generate_stream(messages, tools=tools, **kwargs):
                yield event

    updates = []

    async def on_message(method, params, notification):
        if method == "session/update":
            updates.append(params["update"])

    llm = Probe()
    host = adapter(tmp_path, llm)
    host._base_tools.extend([search, FirstPartyWebTool("web_extract")])
    local, remote = socket.socketpair()
    reader, writer = await asyncio.open_connection(sock=local)
    agent_reader, agent_writer = await asyncio.open_connection(sock=remote)
    server = AgentSideConnection(host, StdioTransport(agent_reader, agent_writer), use_unstable_protocol=True)
    host._conn = server
    client = Connection(on_message, StdioTransport(reader, writer))

    async def call(method, params):
        return await asyncio.wait_for(client.send_request(method, params), 10)

    async def prompt(sid, **meta):
        return await call("session/prompt", {
            "sessionId": sid, "_meta": meta, "prompt": [{"type": "text", "text": "report"}],
        })

    try:
        await call("initialize", {"protocolVersion": 1, "clientCapabilities": {}})
        params = {"cwd": str(tmp_path), "mcpServers": []}
        first = (await call("session/new", params))["sessionId"]
        peer = (await call("session/new", params))["sessionId"]
        pending = asyncio.create_task(prompt(first, webSearchEnable=True))
        await asyncio.wait_for(started.wait(), 5)
        await prompt(peer)
        release.set()
        await pending
        assert attempts["first"].success
        assert not attempts["peer"].success
        assert attempts["peer"].raw_output == {"code": "WEB_SEARCH_DISABLED"}
        assert backend.calls == 1
        wait.assert_awaited_once_with(search.server_name)
        await prompt(first)
        await prompt(first, webSearchEnable=True, scheduleTaskId="scheduled")
        await prompt(first, webSearchEnable=False, scheduleTaskId="scheduled")
        await prompt(first, scheduleTaskId="scheduled")
        for value in ("false", 1, None):
            with pytest.raises(RequestError) as error:
                await prompt(first, webSearchEnable=value)
            assert error.value.code == -32602
        await prompt(peer, webSearchEnable=True)
        await call("session/resume", {**params, "sessionId": peer})
        await prompt(peer)
        assert ["web_search" in names for names in offered] == [False, True, False, True, False, False, True, False]
        assert all("web_extract" in names for names in offered)
        for index, (request, names) in enumerate(zip(llm.requests, offered, strict=True)):
            assert all("action_hint" not in str(m.content) and "open_settings" not in str(m.content) for m in request)
            instruction, = [m.content for m in request if m.name == "turn_instruction"]
            assert ("本轮已开启联网搜索" in instruction) == ("web_search" in names)
            assert ("本轮未开启联网搜索" in instruction) == ("web_search" not in names)
            assert ("仅用自然语言建议用户开启联网搜索后重新提问" in instruction) == ("web_search" not in names)
            assert ("你正在执行一个已经创建并触发的定时任务" in instruction) == (index in (3, 4, 5))
        assert "本轮已开启联网搜索" not in str(updates) and "本轮未开启联网搜索" not in str(updates)
        for sid in (first, peer):
            assert host._sessions[sid].inject_queue.turn_instruction is None
            log = host._sessions[sid].agent.session_log.path.read_text(encoding="utf-8")
            assert "本轮已开启联网搜索" not in log and "本轮未开启联网搜索" not in log
    finally:
        release.set()
        await host.aclose()
        await client.close()
        await server.close()
        writer.close()
        agent_writer.close()
        await asyncio.gather(writer.wait_closed(), agent_writer.wait_closed())


def test_search_instruction_preserves_existing_context_and_restores_on_cancel():
    queue = InjectionManager()
    queue.turn_instruction = "existing instruction"
    with pytest.raises(asyncio.CancelledError), web_search_turn(False, queue, tools={"web_extract"}):
        for _ in range(2):
            messages, events = queue.prepare_request_context([])
            assert not events
            message, = messages
            assert "existing instruction" in message.content
            assert message.content.count("本轮未开启联网搜索") == 1
            assert "不得自行构造网址" in message.content and "可以读取用户明确指定的网址" in message.content
        raise asyncio.CancelledError
    assert queue.turn_instruction == "existing instruction"
