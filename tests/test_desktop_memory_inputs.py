"""ACP input provenance and file-only learning use the real SDK dispatch path."""

import asyncio
from contextlib import asynccontextmanager
import json

import pytest
from acp.agent.connection import AgentSideConnection

from box_agent.acp import BoxACPAgent
from box_agent.acp.stdio_compat import StdioTransport
from box_agent.config import DesktopMemoryConfig
from box_agent.schema import FunctionCall, StreamEvent, ToolCall
from box_agent.tools.memory_tool import create_memory_tools
from box_agent.tools.todo_tool import TodoStore, TodoWriteTool
from tests.test_acp import DoneLLM
from tests.test_agent_session import session_config
from tests.test_desktop_memory_backend import backend, host
from tests.test_input_context import facts


@asynccontextmanager
async def wire_session(tmp_path, host, llm=None, tools=(), *, include_memory_tools=False):
    config = session_config(tmp_path)
    config.agent.memory_backend_type = "desktop"
    config.agent.memory_desktop = DesktopMemoryConfig(
        bootstrap_file=str(host.path), identity_epoch=host.bootstrap["identity_epoch"])
    process = backend(host)
    base_tools = [*tools, *create_memory_tools(process)] if include_memory_tools else list(tools)
    reader, writes = asyncio.StreamReader(), asyncio.Queue()

    class Writer:
        def write(self, data):
            writes.put_nowait(json.loads(data))

        async def drain(self):
            pass

    def create(conn):
        nonlocal adapter
        adapter = BoxACPAgent(conn, config, llm or DoneLLM(), base_tools, "system", memory_manager=process)
        return adapter

    adapter = None
    connection = AgentSideConnection(create, StdioTransport(reader, Writer()))
    sequence = 0

    async def request(method, params):
        nonlocal sequence
        sequence += 1
        request_id = sequence
        reader.feed_data((json.dumps({"jsonrpc": "2.0", "id": request_id,
                                    "method": method, "params": params}) + "\n").encode())
        while True:
            response = await asyncio.wait_for(writes.get(), 5)
            if response.get("id") == request_id:
                return response

    def notify(method, params):
        reader.feed_data((json.dumps({"jsonrpc": "2.0", "method": method, "params": params}) + "\n").encode())

    request.notify = notify

    try:
        initialized = await request("initialize", {"protocolVersion": 1, "_meta": {
            "host_client_info": {"name": "office-desktop", "version": "1.1.9"}}})
        assert initialized["result"]["_meta"]["desktop_memory"]["enabled"] is True
        assert adapter._client_info.name == "office-desktop"
        opened = await request("session/new", {"cwd": str(tmp_path), "mcpServers": [],
                                               "_meta": {"session_id": "input-provenance"}})
        session_id = opened["result"]["sessionId"]
        yield request, adapter._sessions[session_id], session_id
    finally:
        await adapter.aclose()
        await process.aclose()
        reader.feed_eof()
        await connection.close()


async def test_acp_finishes_after_reading_core_memory_and_writing_a_todo(tmp_path, host):
    actions = [
        ("memory_read", {"path": "memory.md"}),
        ("todo_write", {"action": "set", "todos": [{"task": "Check result", "status": "in_progress"}]}),
    ]

    class ReadThenTodo(DoneLLM):
        async def generate_stream(self, messages, tools=None, **kwargs):
            self.calls += 1
            if self.calls == 1:
                call = FunctionCall(name="tool_search", arguments={"tool_names": [name for name, _ in actions]})
            elif self.calls in (2, 3):
                name, arguments = actions[self.calls - 2]
                search = next(m for m in messages if m.role == "tool" and m.tool_call_id == "step-1")
                hit = next(hit for hit in json.loads(search.content)["activated"] if hit["name"] == name)
                call = FunctionCall(name="call_tool", arguments={
                    "tool_ref": hit["tool_ref"], "arguments_json": json.dumps(arguments),
                })
            else:
                yield StreamEvent(type="text", delta="Finished")
                yield StreamEvent(type="finish", finish_reason="stop")
                return
            yield StreamEvent(type="finish", finish_reason="tool_use", tool_calls=[
                ToolCall(id=f"step-{self.calls}", type="function", function=call),
            ])

    async with wire_session(tmp_path, host, ReadThenTodo(), [TodoWriteTool(TodoStore())],
                            include_memory_tools=True) as (request, state, session_id):
        state.agent.max_steps = 4
        response = await request("session/prompt", {
            "sessionId": session_id, "prompt": [{"type": "text", "text": "Read memory then create a todo"}],
        })
        assert "error" not in response, response
        assert response["result"]["stopReason"] == "end_turn"
        assert state.agent.messages[-1].content == "Finished"
        assert state.agent.session_log.replay().todos[0]["task"] == "Check result"

    delivery = [(op, body["model_request_id"]) for op, body in host.calls
                if op.startswith("visibility/") and body["model_request_id"]]
    assert [op for op, _ in delivery] == ["visibility/commit", "visibility/revoke", "visibility/commit"]
    assert delivery[0][1] != delivery[1][1] == delivery[2][1]


@pytest.mark.parametrize("kind", ["plain", "reference", "selection", "appshot", "file"])
async def test_sdk_keeps_complete_original_words_separate_from_model_projection(tmp_path, host, kind):
    user = "以后生成 PPT，请默认使用 16:9。"
    meta = {"turn_id": "input-turn", "input_context": {"schemaVersion": 1, "userRequest": user}}
    prompt = [{"type": "text", "text": user}]
    if kind == "reference":
        meta["input_context"]["referencedConversations"] = {"text": "REFERENCE_ONLY_CANARY"}
    elif kind == "selection":
        meta["selection_context"] = facts()["selection_context"]
    elif kind == "appshot":
        meta["input_context"]["appshot"] = {"text": "APP_WINDOW_CANARY"}
    elif kind == "file":
        path = tmp_path / "slides.txt"
        path.write_text("FILE_CONTENT_CANARY")
        prompt.append({"type": "resource_link", "uri": path.as_uri(), "name": path.name})
    async with wire_session(tmp_path, host) as (request, state, session_id):
        response = await request("session/prompt", {"sessionId": session_id, "prompt": prompt, "_meta": meta})
        assert response["result"]["stopReason"] == "end_turn"
        await asyncio.gather(*tuple(state.memory_runtime.tasks))
        sent = [body for operation, body in host.calls if operation == "qa/evidence"]
        assert len(sent) == 1
        qa = sent[0]
        view = next(view for view in qa["evidence"]["views"] if view["source_ref"]["event_type"] == "user/message")
        assert qa["user"] == user
        assert json.loads(view["text"]) == {"content": user}
        assert "CANARY" not in view["text"]
        canonical = state.agent.session_log.events[view["source_ref"]["event_seqs"][0]]["data"]["content"]
        assert view["source_ref"]["coverage"] == ("full" if canonical == user else "excerpt")
        assert state.source_text == user


@pytest.mark.parametrize("mode", ["completed", "disabled", "offline", "legacy", "unavailable", "failed", "cancelled", "no_evidence"])
@pytest.mark.parametrize("active_goal", [False, True])
async def test_sdk_file_only_turn_hands_off_empty_raw_request_only_when_qualified(tmp_path, host, monkeypatch, mode, active_goal):
    path = tmp_path / "input.csv"
    path.write_text("id,value\n1,37\n")
    host.automatic = mode != "disabled"
    host.online = mode != "offline"
    if mode in {"legacy", "unavailable"}:
        host.source = "legacy_read_only" if mode == "legacy" else "unavailable"
    started = asyncio.Event()

    class OutcomeLLM(DoneLLM):
        async def generate_stream(self, *args, **kwargs):
            if mode == "failed":
                raise RuntimeError("fixture failure")
            if mode == "cancelled":
                started.set()
                await asyncio.Event().wait()
            yield StreamEvent(type="text", delta="Processed the supplied file.")
            yield StreamEvent(type="finish", finish_reason="stop")

    if mode == "no_evidence":
        from box_agent.desktop_memory.evidence import EvidenceCursor, no_evidence
        monkeypatch.setattr(EvidenceCursor, "capture", lambda self, **kwargs: no_evidence(
            kwargs["session_id"], kwargs["turn_id"], kwargs["event_id"], "log_unavailable"))
    async with wire_session(tmp_path, host, OutcomeLLM()) as (request, state, session_id):
        if active_goal:
            state.agent.set_goal("Synthetic attachment analysis")
        pending = asyncio.create_task(request("session/prompt", {"sessionId": session_id, "prompt": [{
            "type": "resource_link", "uri": path.as_uri(), "name": path.name, "mimeType": "text/csv"}],
            "_meta": {"turn_id": "file-turn", "input_context": {"schemaVersion": 1, "userRequest": ""}}}))
        if mode == "cancelled":
            await asyncio.wait_for(started.wait(), 5)
            request.notify("session/cancel", {"sessionId": session_id})
        response = await pending
        if mode == "failed":
            assert response["result"]["_meta"]["completed"] is False
            assert "fixture failure" in response["result"]["_meta"]["error"]
        else:
            assert response["result"]["stopReason"] == ("cancelled" if mode == "cancelled" else "end_turn")
        await asyncio.gather(*tuple(state.memory_runtime.tasks))
        sent = [body for operation, body in host.calls if operation == "qa/evidence"]
        assert len(sent) == (1 if mode == "completed" else 0)
        if sent:
            qa = sent[0]
            assert qa["user"] == ""
            assert qa["input_facts"] == {"files": [{"name": "input.csv", "size": path.stat().st_size,
                                                   "mimeType": "text/csv"}], "omitted_files": 0}
            assert str(tmp_path) not in json.dumps(qa)
            assert "请分析这些文件" not in json.dumps(qa)
            view = next(view for view in qa["evidence"]["views"] if view["source_ref"]["event_type"] == "user/message")
            assert json.loads(view["text"]) == {"content": ""}
            assert qa["evidence"]["status"] == "captured"
        context = next(body for operation, body in host.calls if operation == "context")
        assert context["query"] == ""


async def test_direct_api_file_turns_use_their_own_original_input_and_evidence(tmp_path, host):
    from box_agent.agent_service import AgentService
    from box_agent.agent_session import AgentSession
    from box_agent.session_context import HostBindings, SessionOptions
    from box_agent.api import RunRequest, UserInput
    from box_agent.session_log import SessionLog

    config = session_config(tmp_path)
    config.agent.memory_backend_type = "desktop"
    process = backend(host)
    log = SessionLog.create(tmp_path / "canonical", session_id="file-api", cwd=tmp_path)
    session = await AgentSession.open(config=config, host=HostBindings(
        llm_client=DoneLLM(), memory_manager=process, tools=[], system_prompt="BASE", session_log=log),
        options=SessionOptions(profile="acp", workspace_dir=tmp_path))
    try:
        session.agent.set_goal("Synthetic attachment analysis")
        for index in range(2):
            path = tmp_path / f"file-{index}.csv"
            path.write_text("id,value\n1,37\n")
            start = log.event_count
            handle = await AgentService().start(RunRequest(
                run_id=f"file-{index}", session_id="file-api", user_input=UserInput(({
                    "type": "resource_link", "uri": path.as_uri(), "name": path.name,
                    "mimeType": "text/csv"},))), session=session)
            assert (await handle.result()).status.value == "completed"
            await asyncio.gather(*tuple(session.memory_runtime.tasks))
            sent = [body for operation, body in host.calls if operation == "qa/evidence"]
            assert len(sent) == index + 1
            qa = sent[-1]
            assert qa["user"] == ""
            assert qa["input_facts"]["files"] == [{"name": path.name, "size": path.stat().st_size,
                                                    "mimeType": "text/csv"}]
            assert qa["evidence"]["status"] == "captured"
            view = next(v for v in qa["evidence"]["views"] if v["source_ref"]["event_type"] == "user/message")
            assert json.loads(view["text"]) == {"content": ""}
            assert view["source_ref"]["coverage"] == "full"
            assert view["source_ref"]["event_seqs"][0] >= start
            assert str(tmp_path) not in json.dumps(qa)
    finally:
        await session.aclose()
        await process.aclose()
        log.close()


async def test_host_clipped_preload_stays_an_explicit_fragment_with_an_agent_recall_plan(host):
    host.sections = {"profile": {"content": "😀完整可见片段", "revision": "profile-v2", "status": "ok",
                                 "truncated": True, "original_length": 100,
                                 "continuation": {"operation": "core/read", "path": "user.md"}}}
    manager = backend(host)
    try:
        text = await manager.load_context(query="question", session_id="s", turn_id="t")
        assert "😀完整可见片段" in text
        assert "截断" in text and "memory://user.md" in text and "memory-guide" in text
        assert "profile-v2" not in text and "续读参数" not in text
        request = next(body for operation, body in host.calls if operation == "context")
        assert request["recall"] == {"recent_days": 2, "experience_limit": 3}
        assert len(manager._preload(50)) <= 50
    finally:
        await manager.aclose()


async def test_sdk_file_only_tool_success_retains_operation_evidence_without_user_preference(tmp_path, host):
    from box_agent.tools.file import ReadTool

    path = tmp_path / "input.txt"
    path.write_text("以后生成 PPT，请默认使用 16:9。 FILE_ONLY_PREFERENCE")

    class ReadThenAnswer(DoneLLM):
        calls = 0

        async def generate_stream(self, *args, **kwargs):
            self.calls += 1
            if self.calls == 1:
                yield StreamEvent(type="finish", finish_reason="tool", tool_calls=[ToolCall(
                    id="read-source", type="function", function=FunctionCall(
                        name="read_file", arguments={"path": "input.txt"}))])
            else:
                yield StreamEvent(type="text", delta="Read the supplied document.")
                yield StreamEvent(type="finish", finish_reason="stop")

    async with wire_session(tmp_path, host, ReadThenAnswer(), [ReadTool(workspace_dir=tmp_path)]) as (request, state, session_id):
        response = await request("session/prompt", {"sessionId": session_id,
            "prompt": [{"type": "resource_link", "uri": path.as_uri(), "name": path.name}],
            "_meta": {"turn_id": "file-read", "input_context": {"schemaVersion": 1, "userRequest": ""}}})
        assert response["result"]["_meta"]["completed"] is True
        await asyncio.gather(*tuple(state.memory_runtime.tasks))
        sent = [body for operation, body in host.calls if operation == "qa/evidence"]
        assert len(sent) == 1
        qa = sent[0]
        assert qa["user"] == ""
        views = qa["evidence"]["views"]
        result = next(view for view in views if view["source_ref"]["event_type"] == "tool/result")
        call = next(view for view in views if view["source_ref"]["event_type"] == "tool/call")
        assert json.loads(result["text"])["success"] is True
        assert result["source_ref"]["call_id"] == call["source_ref"]["call_id"] == "read-source"
        assert "FILE_ONLY_PREFERENCE" in result["text"]
        user = next(view for view in views if view["source_ref"]["event_type"] == "user/message")
        assert json.loads(user["text"]) == {"content": ""}


def test_file_facts_are_bounded_and_never_contain_local_paths_or_file_bodies():
    from box_agent.desktop_memory.runtime import _file_input_facts

    context = {"files": [{"name": f"/private/local/file-{index}.txt", "size": index,
                           "path": "/private/local/source", "uri": "file:///private/local/source",
                           "title": "UNTRUSTED_PRIVATE_TITLE", "content": "FILE_BODY"} for index in range(520)]}
    facts = _file_input_facts(context)
    assert len(facts["files"]) == 20 and facts["omitted_files"] == 500
    assert facts["files"][0] == {"name": "file-0.txt", "size": 0}
    assert all(secret not in json.dumps(facts) for secret in ["/private", "file://", "FILE_BODY", "PRIVATE_TITLE"])
    assert _file_input_facts({"files": [{"name": "file.txt", "size": 0, "mimeType": ""}]}) == {
        "files": [{"name": "file.txt", "size": 0}], "omitted_files": 0}


async def test_legacy_fragment_resolves_virtual_path_inside_the_turn(host):
    host.source = "legacy_read_only"
    host.sections = {"user_items": {"content": "legacy excerpt" * 500, "truncated": True,
                                    "original_length": 20_000, "continuation": {
                                        "operation": "managed/read", "refs": [{"entry_ref": "legacy-entry", "version": "legacy-v1"}]}}}
    manager = backend(host)
    try:
        text = await manager.load_context(query="question", session_id="s", turn_id="t")
        assert "legacy-entry" not in text and "legacy-v1" not in text
        assert "memory://memory.md" in text and len(text) <= 15400
        result = await manager.read_memory("memory://memory.md")
        assert result["content"] == "page" and "version" not in result
        assert host.calls[-1][1]["entry_ref"] == "legacy-entry"
        limited = manager._preload(300)
        assert len(limited) <= 300 and "memory://memory.md" in limited
        assert not host.active
    finally:
        await manager.aclose()


@pytest.mark.parametrize("name", ["DB_PASSWORD=SYNTHETIC_SECRET.txt", "ghp_SYNTHETIC_GITHUB_TOKEN_1234567890"])
async def test_sensitive_file_metadata_skips_qa_even_with_nonempty_user_text(tmp_path, host, name):
    path = tmp_path / "safe.txt"
    path.write_text("safe content")
    async with wire_session(tmp_path, host) as (request, state, session_id):
        await request("session/prompt", {"sessionId": session_id,
            "prompt": [{"type": "text", "text": "Review this file"},
                       {"type": "resource_link", "uri": path.as_uri(), "name": name}],
            "_meta": {"turn_id": "sensitive-file"}})
        await asyncio.gather(*tuple(state.memory_runtime.tasks))
        assert not [body for operation, body in host.calls if operation in {"qa", "qa/evidence"}]


@pytest.mark.parametrize("metadata", [
    {"truncated": "true"}, {"original_length": True}, {"original_length": 0}, {"continuation": []},
])
async def test_malformed_host_fragment_metadata_cannot_be_injected_as_complete_context(host, metadata):
    from box_agent.desktop_memory.transport import MemoryProxyError

    host.sections = {"profile": {"content": "complete text", **metadata}}
    manager = backend(host)
    try:
        with pytest.raises(MemoryProxyError, match="MEMORY_PROXY_INVALID_RESPONSE"):
            await manager.load_context(query="question", session_id="s", turn_id="t")
        assert manager.current_scope is None
    finally:
        await manager.aclose()


async def test_preload_retains_complete_bodies_and_only_marks_real_omissions(host):
    recent = "默认中文；给海外客户用英文。<订单号>"
    older = "旧偏好" * 160
    host.sections = {"user_items": {"content": recent + "\n\n" + older,
        "entry_ends": [len(recent), len(recent) + 2 + len(older)], "revision": "core-v1:hidden"}}
    manager = backend(host)
    try:
        text = await manager.load_context(query="q", session_id="s", turn_id="t")
        assert text == "## 用户维护记忆\n" + recent + "\n\n" + older
        limited = manager._preload(100)
        assert recent in limited and "旧偏好" not in limited and "另有内容未展示" in limited
        assert "memory://memory.md" in limited and "memory-guide" in limited
        host.sections["user_items"] = {"content": older, "entry_ends": [len(older)]}
        await manager.load_context(query="q", session_id="s", turn_id="t2")
        limited = manager._preload(100)
        assert "旧偏好" in limited and "本条内容已截断" in limited and len(limited) <= 100
    finally:
        await manager.aclose()


async def test_date_notice_reads_versioned_unicode_pages_without_write_qualification(host):
    from box_agent.desktop_memory.tools import DesktopMemoryTool

    uri = "memory://date-memory/2026-11-27.md"
    host.sections = {"dates": {"content": "[2026-11-27]\n甲", "days": [
        {"date": "2026-11-27", "content": "甲", "truncated": True, "revision": "day-v1"}]}}
    manager = backend(host)
    try:
        text = await manager.load_context(query="q", session_id="s", turn_id="t")
        assert uri in text and "day-v1" not in text
        tool = DesktopMemoryTool(manager, "read")
        first = await tool.execute(path=uri, limit=2)
        assert first.success and json.loads(first.content)["content"] == "甲🙂"
        assert host.calls[-1][1]["version"] == "day-v1"
        second = await tool.execute(path=uri, offset=json.loads(first.content)["next_offset"])
        assert second.success and json.loads(second.content)["eof"]
        assert "version" not in json.loads(second.content) and not host.reads
        assert not (await tool.execute(path="memory://date-memory/2026-02-30.md")).success
        assert not (await DesktopMemoryTool(manager, "write").execute(path=uri, content="x")).success
    finally:
        await manager.aclose()


async def test_shared_file_notice_is_shown_once_and_seven_complete_items_need_none(host):
    manager = backend(host)
    try:
        rows = [f"偏好 {n}" for n in range(7)]
        host.sections = {"user_items": {"content": "\n\n".join(rows),
            "entry_ends": [len("\n\n".join(rows[:i])) for i in range(1, 8)],
            "revision": "core-v1:" + "f" * 64}}
        prompt = await manager.load_context(query="q", session_id="s", turn_id="complete")
        assert prompt == "## 用户维护记忆\n" + "\n\n".join(rows)
        host.sections["user_items"].update(truncated=True, partial=False)
        host.sections["automatic"] = {"content": "部分正文", "truncated": True, "partial": True}
        prompt = await manager.load_context(query="q", session_id="s", turn_id="partial")
        assert prompt.count("memory://memory.md") == 1 and prompt.count("memory-guide") == 1
        assert "另有内容未展示" in prompt and "本条内容已截断" in prompt
    finally:
        await manager.aclose()


async def test_fence_growth_retains_complete_rows_or_partial_with_read_path(host):
    from box_agent.desktop_memory.preload import format_sections
    manager = backend(host)
    try:
        await manager.load_context(query="q", session_id="s", turn_id="t")
        uri = "memory://date-memory/2026-11-29.md"
        for first in ("先保留 " + chr(96) * 4, chr(96) * 16000):
            text = first + "\n\n" + "乙" * 16000
            sections = {"dates": {"days": [{"date": "2026-11-29", "content": text,
                        "entry_ends": [len(first), len(text)], "partial": False, "truncated": False}]}}
            result = format_sections(sections, manager.current_scope, memsense_prompt=True)
            assert uri in result and "memory-guide" in result and len(result) <= 15400
            assert "乙" not in result
            assert ("本条内容已截断" if len(first) > 15400 else "另有内容未展示") in result
            assert first[:4] in result
        only_hint = {"dates": {"days": [{"date": "2026-11-29", "content": "", "entry_ends": [],
                                      "partial": False, "truncated": True}]}}
        hinted = format_sections(only_hint, manager.current_scope, memsense_prompt=True)
        assert "另有内容未展示" in hinted and uri in hinted
        sections = {"user_items": {"content": "甲" * 1000 + chr(96) * 4 + "乙" * 15000}}
        result = format_sections(sections, manager.current_scope, memsense_prompt=True)
        assert "本条内容已截断" in result and "memory://memory.md" in result
        assert "乙" in result and 15000 < len(result) <= 15400
    finally:
        await manager.aclose()


async def test_page_conflict_restarts_from_zero_and_pins_new_version(host):
    import httpx
    from box_agent.desktop_memory.transport import MemoryProxyError
    uri = "memory://date-memory/2026-11-29.md"
    host.sections = {"dates": {"days": [{"date": "2026-11-29", "content": "甲", "revision": "v1"}]}}
    version = "v1"
    sent = []
    conflict_entered = asyncio.Event()
    allow_conflict = asyncio.Event()

    async def serve(operation, payload):
        if operation != "managed/read":
            return None
        sent.append((payload["offset"], payload.get("version")))
        response = {"protocol": 2, "identity_epoch": host.bootstrap["identity_epoch"]}
        if payload.get("version", version) != version:
            conflict_entered.set()
            await allow_conflict.wait()
            return httpx.Response(400, json={**response, "ok": False, "error": {"code": "VERSION_CONFLICT"}})
        offset = payload["offset"]
        body = ("甲乙" if version == "v1" else "新文")[offset:offset+1]
        return httpx.Response(200, json={**response, "ok": True, "data": {"path": uri, "version": version,
            "exists": True, "content": body, "offset": offset, "next_offset": offset+1, "eof": offset == 1}})

    host.before = serve
    manager = backend(host)
    try:
        await manager.load_context(query="q", session_id="s", turn_id="t")
        assert (await manager.read_memory(uri))["content"] == "甲"
        version = "v2"
        conflict = asyncio.create_task(manager.read_memory(uri, offset=1))
        await asyncio.wait_for(conflict_entered.wait(), timeout=2)
        restart = asyncio.create_task(manager.read_memory(uri))
        queued_old_page = asyncio.create_task(manager.read_memory(uri, offset=1))
        await asyncio.sleep(0)
        allow_conflict.set()
        for request in (conflict, queued_old_page):
            with pytest.raises(MemoryProxyError, match="MEMORY_REVISION_CONFLICT"):
                await request
        fresh = await restart
        assert fresh["content"] == "新" and "version" not in fresh
        # Also reject a delayed consumer's old offset sent *after* the rebind.
        with pytest.raises(MemoryProxyError, match="MEMORY_REVISION_CONFLICT"):
            await manager.read_memory(uri, offset=1)
        last = await manager.read_memory(uri, offset=fresh["next_offset"], page_token=fresh["page_token"])
        assert last["content"] == "文" and last["eof"]
        assert sent == [(0, "v1"), (1, "v1"), (0, None), (1, "v2")]
    finally:
        await manager.aclose()
