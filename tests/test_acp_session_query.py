"""Read-only ACP discovery and backward pagination over persisted user turns."""

import asyncio
import socket

import pytest
from acp import RequestError
from acp.agent.connection import AgentSideConnection
from acp.connection import Connection

from box_agent.acp.stdio_compat import StdioTransport
from tests.acp_helpers import acp_params
from tests.test_acp_history_edit import CaptureLLM, adapter, edit, request


async def page(host, session, **params):
    return await host.ext_method("session/history", {"sessionId": session.sessionId, **params})


@pytest.mark.asyncio
async def test_pages_survive_restart_and_do_not_repair_partial_tail(tmp_path, monkeypatch):
    host = adapter(tmp_path, CaptureLLM())
    try:
        session = await host.new_session(cwd=str(tmp_path))
        empty = await host.new_session(cwd=str(tmp_path))
        assert not (await page(host, empty))["turns"]
        for i in range(1, 36):
            await host.prompt(**acp_params(request(session, f"question {i}", f"T{i}")))
        log = host._sessions[session.sessionId].agent.session_log
        assert len((await host.list_sessions()).sessions) == 1
    finally:
        await host.aclose()

    with log.path.open("ab") as stream:
        stream.write(b'{"seq":')
    original = log.path.read_bytes()
    llm = CaptureLLM()
    host = adapter(tmp_path, llm)
    try:
        info, = (await host.list_sessions(cwd=str(tmp_path))).sessions
        assert info.session_id == session.sessionId and info.title == "question 1"
        assert not (await host.list_sessions(cwd=str(tmp_path.parent))).sessions
        params = {}
        for first, last in [(26, 35), (16, 25), (6, 15), (1, 5)]:
            result = await page(host, session, **params)
            assert result == await page(host, session, **params)
            assert [t["turnId"] for t in result["turns"]] == [f"T{i}" for i in range(first, last + 1)]
            for i, turn in enumerate(result["turns"], first):
                assert turn["turnStatus"] == "complete"
                assert [u["content"]["text"] for u in turn["updates"]] == [f"question {i}", "generated-answer"]
                assert all(u["_meta"]["turnId"] == f"T{i}" and u["_meta"]["replay"] for u in turn["updates"])
            assert result["hasMore"] == (first > 1)
            if first > 1:
                params = {"beforeTurnId": result["nextBeforeTurnId"], "historyRevisionId": result["historyRevisionId"]}
        assert "nextBeforeTurnId" not in result
        assert not (await page(host, session, beforeTurnId="T1"))["turns"]
        assert not host._sessions and not llm.requests and original == log.path.read_bytes()
    finally:
        await host.aclose()

    monkeypatch.setenv("BOX_AGENT_HOME", str(tmp_path / "other-user"))
    host = adapter(tmp_path / "other-user" / "workspace", CaptureLLM())
    try:
        assert not (await host.list_sessions()).sessions
        with pytest.raises(RequestError, match="UNKNOWN_SESSION_ID"):
            await page(host, session)
    finally:
        await host.aclose()


@pytest.mark.asyncio
async def test_edited_page_and_invalid_requests(tmp_path):
    host = adapter(tmp_path, CaptureLLM())
    try:
        session = await host.new_session(cwd=str(tmp_path))
        for args in [("keep", "T1"), ("discard", "T2"), ("replace", "T3", edit("T2"))]:
            await host.prompt(**acp_params(request(session, *args)))
        result = await page(host, session, limit=1)
        assert result["historyRevisionId"] == result["nextBeforeTurnId"] == "T3"
        assert "discard" not in str(result)
        await host.prompt(**acp_params(request(session, "later", "T4")))
        previous = await page(host, session, beforeTurnId=result["nextBeforeTurnId"], historyRevisionId="T3")
        assert [t["turnId"] for t in previous["turns"]] == ["T1"]
        with pytest.raises(RequestError, match="INVALID_LIST_CURSOR"):
            await host.list_sessions(cursor="unused")
        with pytest.raises(RequestError, match="INVALID_CWD"):
            await host.list_sessions(cwd="../")

        for params, error in [
            ({"limit": True}, "INVALID_HISTORY_LIMIT"), ({"limit": 51}, "INVALID_HISTORY_LIMIT"),
            ({"beforeTurnId": ""}, "INVALID_HISTORY_CURSOR"), ({"beforeTurnId": "T2"}, "HISTORY_CURSOR_NOT_FOUND"),
            ({"historyRevisionId": "initial"}, "HISTORY_REVISION_CONFLICT"),
        ]:
            with pytest.raises(RequestError, match=error):
                await page(host, session, **params)
    finally:
        await host.aclose()


@pytest.mark.asyncio
async def test_history_wire_is_read_only_during_prompt_and_rejection_is_local(tmp_path):
    started, release = asyncio.Event(), asyncio.Event()

    class BlockingLLM(CaptureLLM):
        async def generate_stream(self, *args, **kwargs):
            if not started.is_set():
                started.set()
                await release.wait()
            async for event in super().generate_stream(*args, **kwargs):
                yield event

    updates = []

    async def on_message(method, params, notification):
        if method == "session/update":
            updates.append(params)

    host = adapter(tmp_path, BlockingLLM())
    local, remote = socket.socketpair()
    client_reader, client_writer = await asyncio.open_connection(sock=local)
    agent_reader, agent_writer = await asyncio.open_connection(sock=remote)
    server = AgentSideConnection(host, StdioTransport(agent_reader, agent_writer), use_unstable_protocol=True)
    host._conn = server
    client = Connection(on_message, StdioTransport(client_reader, client_writer))

    async def call(method, params):
        return await asyncio.wait_for(client.send_request(method, params), 10)

    try:
        initialized = await call("initialize", {"protocolVersion": 1, "clientCapabilities": {}})
        assert initialized["agentCapabilities"]["sessionCapabilities"]["list"] == {}
        assert initialized["_meta"]["sessionHistory"] == {"protocolVersion": 1}
        params = {"cwd": str(tmp_path), "mcpServers": []}
        first = (await call("session/new", params))["sessionId"]
        peer = (await call("session/new", params))["sessionId"]

        async def prompt(handle):
            return await call("session/prompt", {"sessionId": handle, "prompt": [{"type": "text", "text": "go"}],
                                                  "_meta": {"turnId": "test-turn"}})

        pending = asyncio.create_task(prompt(first))
        await asyncio.wait_for(started.wait(), 5)
        before = len(updates)
        sessions = await call("session/list", {})
        assert [s["sessionId"] for s in sessions["sessions"]] == [first]
        assert "nextCursor" not in sessions
        result = await call("_session/history", {"sessionId": first})
        assert result["turns"][0]["turnStatus"] == "running"
        assert len(updates) == before
        with pytest.raises(RequestError, match="HISTORY_CURSOR_NOT_FOUND"):
            await call("_session/history", {"sessionId": first, "beforeTurnId": "missing"})
        assert (await prompt(peer))["stopReason"] == "end_turn"
        release.set()
        assert (await pending)["stopReason"] == "end_turn"
    finally:
        release.set()
        await host.aclose()
        await client.close()
        await server.close()
        client_writer.close()
        agent_writer.close()
        await asyncio.gather(client_writer.wait_closed(), agent_writer.wait_closed())


@pytest.mark.asyncio
async def test_legacy_prompt_includes_tool_and_supplement_and_bad_log_is_isolated(tmp_path):
    from box_agent.session_log import SessionLog, default_session_root

    root = default_session_root()
    log = SessionLog.create(root, session_id="legacy", cwd=tmp_path)
    try:
        log.append("user/message", {"role": "user", "content": "old question"}, surface_op="append")
        log.append("assistant/message", {"message": {
            "role": "assistant", "content": "", "tool_calls": [
                {"id": "call", "type": "function", "function": {"name": "example", "arguments": {}}},
            ],
        }}, surface_op="append")
        log.append("tool/result", {"message": {"role": "tool", "content": "unknown", "tool_call_id": "call"},
                                   "error": {"code": "TOOL_OUTCOME_UNKNOWN"}}, surface_op="append")
        log.append("user/message", {"role": "user", "content": "extra", "input_facts": {
            "id": "S1", "kind": "user_supplement", "blocks": [{"type": "text", "text": "extra"}],
        }}, surface_op="append")
        log.append("assistant/message", {"message": {"role": "assistant", "content": "reply"}}, surface_op="append")
        log.flush()
        host = adapter(tmp_path, CaptureLLM())
        try:
            broken = await host.new_session(cwd=str(tmp_path))
            path = host._sessions[broken.sessionId].agent.session_log.path
            await host.close_session(broken.sessionId)
            with path.open("ab") as stream:
                stream.write(b"bad record\n")
            info, = (await host.list_sessions()).sessions
            assert info.session_id == "acp-v1-bGVnYWN5"
            response = await host.ext_method("session/history", {"sessionId": info.session_id, "limit": 1})
            turn, = response["turns"]
            assert not response["hasMore"] and turn["turnStatus"] == "interrupted"
            assert [u["sessionUpdate"] for u in turn["updates"]] == [
                "user_message_chunk", "tool_call", "tool_call_update", "user_message_chunk", "agent_message_chunk",
            ]
            assert turn["updates"][2]["_meta"]["toolOutcomeUnknown"]
            assert turn["updates"][3]["_meta"]["inputId"] == "S1"
            with pytest.raises(RequestError, match="SESSION_LOG_CORRUPTED"):
                await page(host, broken)
        finally:
            await host.aclose()
    finally:
        log.close()
