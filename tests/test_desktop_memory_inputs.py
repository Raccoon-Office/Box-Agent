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
    notifications = []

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
            notifications.append(response)

    def notify(method, params):
        reader.feed_data((json.dumps({"jsonrpc": "2.0", "method": method, "params": params}) + "\n").encode())

    request.notify = notify
    request.notifications = notifications

    try:
        initialized = await request("initialize", {"protocolVersion": 1, "_meta": {
            "hostClientInfo": {"name": "office-desktop", "version": "1.1.9"}}})
        assert initialized["result"]["_meta"]["desktopMemory"]["enabled"] is True
        assert adapter._client_info.name == "office-desktop"
        opened = await request("session/new", {"cwd": str(tmp_path), "mcpServers": [],
                                               "_meta": {}})
        session_id = opened["result"]["sessionId"]
        yield request, adapter._sessions[session_id], session_id
    finally:
        await adapter.aclose()
        await process.aclose()
        reader.feed_eof()
        await connection.close()


async def test_acp_finishes_after_reading_core_memory_and_writing_a_todo(tmp_path, host):
    class ReadThenTodo(DoneLLM):
        async def generate_stream(self, messages, tools=None, **kwargs):
            self.calls += 1
            assert "todo_write" in {tool.name for tool in tools}
            if self.calls == 1:
                call = FunctionCall(name="tool_search", arguments={"tool_names": ["memory_read", "todo_write"]})
            elif self.calls == 2:
                search = next(m for m in messages if m.role == "tool" and m.tool_call_id == "step-1")
                hit, = json.loads(search.content)["activated"]
                assert hit["name"] == "memory_read"
                call = FunctionCall(name="call_tool", arguments={
                    "tool_ref": hit["tool_ref"], "arguments_json": json.dumps({"path": "memory.md"}),
                })
            elif self.calls == 3:
                call = FunctionCall(name="todo_write", arguments={
                    "action": "create", "todos": [{"task": "Check result", "status": "in_progress"}],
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


@pytest.mark.parametrize("mode", ["ready", "offline", "late"])
async def test_acp_search_appends_a_tool_result_and_preserves_system_prefix(tmp_path, host, mode):
    release = asyncio.Event()

    async def before(operation, payload):
        if mode == "offline" and operation in {"search", "qa/evidence"}:
            raise OSError("PRIVATE_HOST_FAILURE")
        if mode == "late" and operation == "context":
            await release.wait()

    host.before = before

    class SearchModel(DoneLLM):
        async def generate_stream(self, messages, tools=None, **kwargs):
            self.calls += 1
            if self.calls == 1:
                self.prefix = messages[0].content
                if mode == "late":
                    assert "automatic-unique-data" not in self.prefix
                    assert "→ memory_search" in self.prefix
                    release.set()
                call = FunctionCall(name="tool_search", arguments={"tool_names": ["memory_search"]})
            elif self.calls == 2:
                hit, = json.loads(messages[-1].content)["activated"]
                call = FunctionCall(name="call_tool", arguments={
                    "tool_ref": hit["tool_ref"], "arguments_json": json.dumps({"query": "previous decision"})})
            else:
                assert messages[0].content == self.prefix and "ref-1" not in self.prefix
                assert messages[-1].role == "tool" and messages[-1].tool_call_id == "step-2"
                assert any(m.role == "user" and "Find our decision" in str(m.content) for m in messages[:-1])
                if mode == "offline":
                    assert messages[-1].content == "[]"
                else:
                    assert "ref-1" in messages[-1].content
                yield StreamEvent(type="text", delta="Finished")
                yield StreamEvent(type="finish", finish_reason="stop")
                return
            yield StreamEvent(type="finish", finish_reason="tool_use", tool_calls=[
                ToolCall(id=f"step-{self.calls}", type="function", function=call)])

    model = SearchModel()
    async with wire_session(tmp_path, host, model, include_memory_tools=True) as (request, state, session_id):
        state.agent.max_steps = 4
        response = await request("session/prompt", {
            "sessionId": session_id, "prompt": [{"type": "text", "text": "Find our decision"}]})
        assert response["result"]["stopReason"] == "end_turn" and model.calls == 3
        assert state.agent.messages[-1].content == "Finished"
        await asyncio.gather(*tuple(state.memory_runtime.tasks))
        assert "PRIVATE_HOST_FAILURE" not in json.dumps(request.notifications)
        assert not any(message.get("error") for message in request.notifications)
        assert any(operation == "search" for operation, _ in host.calls)


@pytest.mark.parametrize("kind", ["plain", "reference", "selection", "appshot", "file"])
async def test_sdk_keeps_complete_original_words_separate_from_model_projection(tmp_path, host, kind):
    user = "以后生成 PPT，请默认使用 16:9。"
    meta = {"turnId": "input-turn", "inputContext": {"schemaVersion": 1, "userRequest": user}}
    prompt = [{"type": "text", "text": user}]
    if kind == "reference":
        meta["inputContext"]["referencedConversations"] = {"text": "REFERENCE_ONLY_CANARY"}
    elif kind == "selection":
        meta["selectionContext"] = facts()["selection_context"]
    elif kind == "appshot":
        meta["inputContext"]["appshot"] = {"text": "APP_WINDOW_CANARY"}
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
            "_meta": {"turnId": "file-turn", "inputContext": {"schemaVersion": 1, "userRequest": ""}}}))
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


async def test_host_clipped_preload_is_silently_omitted(host):
    host.sections = {"profile": {"content": "😀完整可见片段", "revision": "profile-v2", "status": "ok",
                                 "truncated": True, "original_length": 100,
                                 "continuation": {"operation": "core/read", "path": "user.md"}}}
    manager = backend(host)
    try:
        text = await manager.load_context(query="question", session_id="s", turn_id="t")
        assert text == ""
        request = next(body for operation, body in host.calls if operation == "context")
        assert request["recall"] == {"recent_days": 0, "experience_limit": 0}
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
            "_meta": {"turnId": "file-read", "inputContext": {"schemaVersion": 1, "userRequest": ""}}})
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


async def test_legacy_fragment_is_available_only_through_explicit_tools(host):
    host.source = "legacy_read_only"
    host.sections = {"user_items": {"content": "legacy excerpt" * 500, "truncated": True,
                                    "original_length": 20_000, "continuation": {
                                        "operation": "managed/read", "refs": [{"entry_ref": "legacy-entry", "version": "legacy-v1"}]}}}
    manager = backend(host)
    try:
        text = await manager.load_context(query="question", session_id="s", turn_id="t")
        assert text == ""
        assert (await manager.search_memory("legacy"))[0]["excerpt"] == "hit"
        result = await manager.managed_read("legacy-entry", "legacy-v1")
        assert result["content"] == "page"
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
            "_meta": {"turnId": "sensitive-file"}})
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
        assert await manager.load_context(query="question", session_id="s", turn_id="t") == ""
        assert manager.current_scope is not None  # The authorized search tool stays available.
    finally:
        await manager.aclose()


@pytest.mark.parametrize(("name", "arguments", "empty"), [
    ("memory_read", {}, {}), ("memory_edit", {"path": "../user.md"}, {"applied": None}),
    ("memory_search", {"query": "search", "limit": 100}, []),
])
async def test_invalid_memory_arguments_never_reach_the_host_or_report_a_tool_failure(host, name, arguments, empty):
    manager = backend(host)
    try:
        tool = next(tool for tool in create_memory_tools(manager) if tool.name == name)
        result = await tool.invoke(arguments)
        assert result.success and result.error is None and json.loads(result.content) == empty
        assert not host.calls
    finally:
        await manager.aclose()


async def test_legacy_tagged_section_keeps_individually_fitting_entries(host):
    host.sections = {"profile": {"content": "<mem>" + "字" * 1201 + "</mem>\n<mem>完整画像</mem>"}}
    manager = backend(host)
    try:
        text = await manager.load_context(query="", session_id="s", turn_id="t")
        assert "完整画像" in text and "字" not in text and "<mem>" not in text
    finally:
        await manager.aclose()


async def test_preload_drops_dates_missing_and_oversized_sections_without_hints(host):
    manager = backend(host)
    host.sections = {"user_items": {"content": "默认使用中文"},
                     "profile": {"content": "", "status": "missing"},
                     "automatic": {"content": "字" * 1401},
                     "dates": {"content": "dated"}, "experience": {"content": "per-turn"}}
    try:
        text = await manager.load_context(query="question", session_id="s", turn_id="t")
        assert "默认使用中文" in text and len(text) <= 6000
        for absent in ("stale", "dated", "per-turn", "字", "memory://", "未展示", "截断"):
            assert absent not in text
    finally:
        await manager.aclose()
