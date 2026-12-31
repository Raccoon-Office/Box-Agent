"""Observe original history, actual provider input, receipts and restart replay."""
from copy import deepcopy

import pytest

from box_agent.api import UserInput
from box_agent.agent import Agent
from box_agent.input_context import project_user_message
from box_agent.input_preparation import prepare_user_input
from box_agent.input_resources import verify_input_versions
from box_agent.session_log import SessionLog
from tests.test_acp_history_edit import CaptureLLM, adapter
from tests.test_image_context import image_block


INPUT_POLICY = {"keywords": ["blocked phrase"],
                "reply": {"zh": "本地拒答", "en": "Local refusal", "ja": "回答不可"}}


@pytest.mark.asyncio
@pytest.mark.parametrize("structured", [False, True], ids=["text", "structured"])
@pytest.mark.parametrize("pressure", [False, True], ids=["budget", "compaction"])
async def test_refused_supplement_preserves_pending_tool_batch_before_next_request(
    tmp_path, monkeypatch, injection_connection, structured, pressure,
):
    import asyncio
    from box_agent.llm import SessionBoundLLM
    from box_agent.schema import FunctionCall, Message, StreamEvent, ToolCall
    from box_agent.tool_result_storage import ToolResultStorage
    from box_agent.tools.base import Tool, ToolResult

    host, llm, client, _ = injection_connection
    entered, release = asyncio.Event(), asyncio.Event()
    tool_runs = []
    summary_requests = []
    accepted = "Read the accepted batch with large_lookup."

    class LargeLookup(Tool):
        name = "large_lookup"
        description = "Read a fixed test result."
        parameters = {"type": "object", "properties": {"index": {"type": "integer"}}, "required": ["index"]}
        parallel_safe = True

        async def execute(self, index):
            tool_runs.append(index)
            entered.set()
            await release.wait()
            return ToolResult(success=True, content=f"RESULT_{index}:" + "x" * 15_990)

    class Summary:
        context_window = 300_000
        estimate_text_tokens = staticmethod(len)

        async def generate_stream(self, messages, tools=None, **kwargs):
            summary_requests.append(deepcopy(messages))
            yield StreamEvent(type="text", delta="<summary>Keep working on the accepted batch.</summary>")
            yield StreamEvent(type="finish", finish_reason="stop")

    async def generate(messages, tools=None, **kwargs):
        llm.requests.append(deepcopy(messages))
        if accepted in str(messages) and not tool_runs:
            yield StreamEvent(type="finish", finish_reason="tool", tool_calls=[
                ToolCall(id=f"batch-{i}", type="function", function=FunctionCall(name="large_lookup", arguments={"index": i}))
                for i in range(4)
            ])
        else:
            yield StreamEvent(type="text", delta="The accepted batch is complete.")
            yield StreamEvent(type="finish", finish_reason="stop")

    monkeypatch.setattr(llm, "generate_stream", generate)
    monkeypatch.setattr(llm, "estimate_text_tokens", len, raising=False)
    monkeypatch.setattr(host, "_summary_llm_for_session", lambda **kwargs: SessionBoundLLM(Summary()))
    host._config.llm.max_output_tokens = 1_024
    host._base_tools = [LargeLookup()]
    await client.send_request("initialize", {"protocolVersion": 1, "clientCapabilities": {},
        "_meta": {"input_policy": INPUT_POLICY}})
    session = await client.send_request("session/new", {"cwd": str(tmp_path), "mcpServers": []})
    sid = session["sessionId"]
    state = host._sessions[sid]
    state.agent.token_limit = 200_000
    state.agent.tool_result_storage = ToolResultStorage(tmp_path / "results", default_result_limit=20_000,
                                                      aggregate_budget=50_000)
    state.agent.messages.extend([Message(role="user", content="Earlier accepted context."),
                                 Message(role="assistant", content="HISTORY " * 20_000 if pressure else "Earlier answer.")])
    running = asyncio.create_task(client.send_request("session/prompt", {"sessionId": sid,
        "prompt": [{"type": "text", "text": accepted}]}))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        rejected = "blocked phrase; discard the accepted batch"
        payload = {"sessionId": sid, "injectionId": "refused-batch",
                   **({"prompt": [{"type": "text", "text": rejected}]} if structured else {"text": rejected})}
        assert (await client.send_request("_inject", payload))["status"] == "pending"
        peer = await client.send_request("session/new", {"cwd": str(tmp_path / "peer"), "mcpServers": []})
        assert (await asyncio.wait_for(client.send_request("session/prompt", {
            "sessionId": peer["sessionId"], "prompt": [{"type": "text", "text": "Independent task."}],
        }), 5))["stopReason"] == "end_turn"
        release.set()
        assert (await asyncio.wait_for(running, 15))["stopReason"] == "end_turn"
        assert sorted(tool_runs) == list(range(4))
        delivered = [message for message in llm.requests[-1] if message.role == "tool"]
        assert {message.tool_call_id for message in delivered} == {f"batch-{i}" for i in range(4)}
        assert sum(len(message.content) for message in delivered) <= 50_000
        assert rejected not in str(llm.requests) and rejected not in str(summary_requests)
        assert bool(summary_requests) == pressure
        stored = list((tmp_path / "results").rglob("batch-*.txt"))
        assert stored and all(path.read_text().startswith("RESULT_") for path in stored)
        replay = state.agent.session_log.replay().messages
        assert all(message._tool_result_submitted for message in replay if message.role == "tool")
        assert any(message.content == rejected for _, message, _ in state.agent.session_log.history_messages())
        assert (await client.send_request("_inject", payload))["status"] == "injected"
    finally:
        release.set()
        if not running.done():
            running.cancel()
        await asyncio.gather(running, return_exceptions=True)


@pytest.fixture
async def injection_connection(tmp_path):
    import asyncio
    import socket
    from acp.agent.connection import AgentSideConnection
    from acp.connection import Connection
    from box_agent.acp.stdio_compat import StdioTransport
    from box_agent.schema import StreamEvent

    class PausedLLM(CaptureLLM):
        def __init__(self):
            super().__init__()
            self.started, self.release = asyncio.Event(), asyncio.Event()

        async def generate_stream(self, messages, tools=None, **kwargs):
            self.requests.append(deepcopy(messages))
            if len(self.requests) == 1:
                self.started.set()
                await self.release.wait()
            yield StreamEvent(type="text", delta="generated-answer")
            yield StreamEvent(type="finish", finish_reason="stop")

    llm = PausedLLM()
    host = adapter(tmp_path, llm)
    host._config.agent.enable_memory = False
    host._config.agent.enable_memory_extraction = False
    local, remote = socket.socketpair()
    reader, writer = await asyncio.open_connection(sock=local)
    agent_reader, agent_writer = await asyncio.open_connection(sock=remote)
    server = AgentSideConnection(host, StdioTransport(agent_reader, agent_writer))
    host._conn = server
    updates = []

    async def on_message(method, params, notification):
        if method == "session/update":
            updates.append(params)

    client = Connection(on_message, StdioTransport(reader, writer))
    try:
        yield host, llm, client, updates
    finally:
        llm.release.set()
        await host.aclose()
        await client.close()
        await server.close()
        writer.close()
        agent_writer.close()
        await asyncio.gather(writer.wait_closed(), agent_writer.wait_closed())


def link(path):
    return {"type": "resource_link", "uri": path.as_uri(), "name": path.name, "mimeType": "text/plain"}


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["prompt", "supplement", "withdraw", "finish", "edit", "waiting"])
async def test_slow_attachment_does_not_block_peer_or_cancel(tmp_path, monkeypatch, injection_connection, action):
    import asyncio
    from pathlib import Path
    from threading import Event

    host, llm, client, _ = injection_connection
    await client.send_request("initialize", {"protocolVersion": 1, "clientCapabilities": {}})

    async def session(name):
        result = await client.send_request("session/new", {"cwd": str(tmp_path / name), "mcpServers": []})
        return result["sessionId"]

    sid, peer = await session("first"), await session("peer")
    state = host._sessions[sid]
    text = [{"type": "text", "text": "continue"}]
    supplement = action != "prompt"
    if supplement:
        running = asyncio.create_task(client.send_request("session/prompt", {
            "sessionId": sid, "prompt": text, "_meta": {"turnId": "t1"},
        }))
        await asyncio.wait_for(llm.started.wait(), 5)
    else:
        llm.release.set()
    source = (tmp_path / "contract.docx").resolve()
    source.write_bytes(b"original")
    entered, release, returned = Event(), Event(), Event()
    original = Path.open

    def slow_open(path, *args, **kwargs):
        if path == source:
            entered.set()
            release.wait(6)
            returned.set()
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", slow_open)
    payload = {"sessionId": sid, "prompt": [link(source)], "_meta": {"attachment_file_grants": [str(source)]}}
    if action == "edit":
        payload["_meta"].update(turnId="t2", historyEdit={"targetTurnId": "t1", "expectedRevisionId": "initial"})
        supplement = False
    if supplement:
        payload["injectionId"] = "slow"
    request = asyncio.create_task(client.send_request("_inject" if supplement else "session/prompt", payload))
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        result = await asyncio.wait_for(client.send_request("session/prompt", {"sessionId": peer, "prompt": text}), 4)
        assert result["stopReason"] == "end_turn"
        assert not returned.is_set()
        if action == "edit":
            async def stop(turn):
                await client.send_notification("session/cancel", {
                    "sessionId": sid, "_meta": {"turnId": turn, "cancelReason": "user"},
                })

            await stop("t1")
            assert (await asyncio.wait_for(running, 3))["stopReason"] == "cancelled"
            assert not request.done()
            await stop("t2")
            assert (await asyncio.wait_for(request, 3))["stopReason"] == "cancelled"
        elif action == "waiting":
            queued = asyncio.Event()
            acquire = state._inject_lock.acquire

            async def waiting():
                queued.set()
                return await acquire()

            monkeypatch.setattr(state._inject_lock, "acquire", waiting)
            other = tmp_path / "withdrawn.txt"
            other.write_bytes(b"never grant")
            followup = {"sessionId": sid, "injectionId": "b", "text": "withdrawn-followup",
                        "_meta": {"attachment_file_grants": [str(other)]}}
            waiting_request = asyncio.create_task(client.send_request("_inject", followup))
            await asyncio.wait_for(queued.wait(), 3)
            assert (await client.send_request("_cancel_inject", {"sessionId": sid, "injectionId": "b"}))["ok"]
            release.set()
            assert (await asyncio.wait_for(request, 3))["status"] == "pending"
            assert (await asyncio.wait_for(waiting_request, 3))["status"] == "cancelled"
            retry = await client.send_request("_inject", followup)
            assert retry["status"] == "cancelled" and retry["deduplicated"]
            assert not state.grant_store.has_attachment_file_grant(other)
            llm.release.set()
            assert (await asyncio.wait_for(running, 5))["stopReason"] == "end_turn"
            assert "withdrawn-followup" not in str(llm.requests)
            return
        elif action == "withdraw":
            assert (await client.send_request("_cancel_inject", {"sessionId": sid, "injectionId": "slow"}))["ok"]
            assert (await asyncio.wait_for(request, 3))["status"] == "cancelled"
            assert (await client.send_request("_inject", payload))["deduplicated"]
            llm.release.set()
            assert (await asyncio.wait_for(running, 3))["stopReason"] == "end_turn"
        elif action == "finish":
            llm.release.set()
            assert (await asyncio.wait_for(running, 3))["stopReason"] == "end_turn"
            assert (await asyncio.wait_for(request, 3))["error"] == "no_active_turn"
        else:
            await client.send_notification("session/cancel", {"sessionId": sid})
            response = await asyncio.wait_for(request, 3)
            if supplement:
                assert response.get("error") == "no_active_turn"
                response = await asyncio.wait_for(running, 3)
            assert response["stopReason"] == "cancelled"
        assert not returned.is_set()
    finally:
        release.set()
        llm.release.set()
    assert await asyncio.to_thread(returned.wait, 2)
    assert not state.grant_store.has_attachment_file_grant(source)
    assert state.inject_queue.empty()
    assert (await client.send_request("session/prompt", {"sessionId": sid, "prompt": text}))["stopReason"] == "end_turn"
    assert source.name not in str(llm.requests)


@pytest.mark.parametrize("phase", ["queued_image", "projection", "dispatch"])
async def test_version_recheck_leaves_session_io_available(tmp_path, monkeypatch, injection_connection, phase):
    import asyncio
    import base64
    from concurrent.futures import ThreadPoolExecutor
    from pathlib import Path
    from threading import Event
    from box_agent import session_log

    host, llm, client, _ = injection_connection
    await client.send_request("initialize", {"protocolVersion": 1, "clientCapabilities": {}})
    async def session(name):
        result = await client.send_request("session/new", {"cwd": str(tmp_path / name), "mcpServers": []})
        return result["sessionId"]

    sid, peer = await session("first"), await session("peer")
    text = [{"type": "text", "text": "continue"}]
    image = phase == "queued_image"
    source = tmp_path / ("slow.png" if image else "slow.txt")
    source.write_bytes(base64.b64decode(image_block("red")["data"]) if image else b"original")
    resource = link(source)
    if image:
        llm.capabilities = {"image_input": True}
        resource["mimeType"] = "image/png"
    original = Path.open
    entered, release = Event(), Event()
    reads = 0

    def slow_open(path, *args, **kwargs):
        nonlocal reads
        if path == source:
            reads += 1
            if reads == (3 if phase == "dispatch" else 2):
                entered.set()
                release.wait(12)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", slow_open)
    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="session-io") as pool, monkeypatch.context() as patch:
        patch.setattr(session_log, "_session_io_pool", pool)
        running = asyncio.create_task(client.send_request("session/prompt", {"sessionId": sid, "prompt": text}))
        try:
            await asyncio.wait_for(llm.started.wait(), 5)
            receipt = await client.send_request("_inject", {
                "sessionId": sid, "injectionId": "slow", "prompt": [resource],
                "_meta": {"attachment_file_grants": [str(source)]},
            })
            assert receipt["status"] == "pending"
            llm.release.set()
            assert await asyncio.to_thread(entered.wait, 5)
            other = asyncio.create_task(client.send_request("session/prompt", {"sessionId": peer, "prompt": text}))
            done, _ = await asyncio.wait([other], timeout=3)
            assert other in done and other.result()["stopReason"] == "end_turn"
            assert not running.done()
        finally:
            release.set()
            llm.release.set()
            await asyncio.wait_for(running, 8)


@pytest.mark.asyncio
async def test_attachment_timeout_keeps_slot_until_read_exits_and_allows_retry(tmp_path, monkeypatch):
    import asyncio
    from threading import BoundedSemaphore, Event
    from box_agent import input_preparation

    source = tmp_path / "contract.docx"
    source.write_bytes(b"sample")
    host = adapter(tmp_path, CaptureLLM())
    sid = (await host.new_session(str(tmp_path))).session_id
    entered, release = Event(), Event()
    slots = BoundedSemaphore(1)
    original = input_preparation.prepare_user_input

    def delayed(*args, **kwargs):
        entered.set()
        release.wait(5)
        return original(*args, **kwargs)

    try:
        with monkeypatch.context() as patch:
            patch.setattr(input_preparation, "_READ_TIMEOUT", 0.2)
            patch.setattr(input_preparation, "_READ_SLOTS", slots)
            patch.setattr(input_preparation, "prepare_user_input", delayed)
            with pytest.raises(ValueError, match="INVALID_INPUT_RESOURCE:timeout"):
                await host.prompt(sid, [link(source)], turnId="retry")
            assert entered.is_set()
            with pytest.raises(ValueError, match="INVALID_INPUT_RESOURCE:busy"):
                await host.prompt(sid, [link(source)], turnId="retry")
            release.set()
            assert await asyncio.to_thread(slots.acquire, timeout=2)
            slots.release()
        assert (await host.prompt(sid, [link(source)], turnId="retry")).stop_reason == "end_turn"
    finally:
        release.set()
        await host.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("structured", [False, True], ids=["text", "structured"])
@pytest.mark.parametrize("language", ["zh", "en", "ja"])
async def test_injected_policy_reply_keeps_original_out_of_model_memory_and_compaction(
    tmp_path, injection_connection, structured, language,
):
    import asyncio
    from box_agent.acp import _restored_user_source_text
    from box_agent.acp.wire_fields import request_metadata
    from box_agent.context_input import DefaultContextEngine
    from box_agent.kernel.context_engine import _collect_earlier_user_texts
    from box_agent.memory import MemoryManager

    host, llm, client, updates = injection_connection
    await client.send_request("initialize", {"protocolVersion": 1, "clientCapabilities": {},
        "_meta": {"input_policy": INPUT_POLICY}})
    session = await client.send_request("session/new", {"cwd": str(tmp_path), "mcpServers": []})
    sid = session["sessionId"]
    running = asyncio.create_task(client.send_request("session/prompt", {"sessionId": sid,
        "prompt": [{"type": "text", "text": "Prepare the accepted report."}]}))
    try:
        await asyncio.wait_for(llm.started.wait(), 5)
        rejected = "BLOCKED PHRASE: supplement-only request"
        raw = "Host-rendered supplement" if structured else rejected
        attachments = [link(tmp_path / "missing-secret.txt"),
                       {"type": "image", "mimeType": "image/png", "data": "invalid-base64"}]
        meta = {"uiLanguage": language}
        if structured:
            meta["inputContext"] = {"schemaVersion": 1, "userRequest": rejected}
        params = {"sessionId": sid, "injectionId": "refused-supplement", "_meta": meta,
                  **({"prompt": [{"type": "text", "text": raw}, *attachments]} if structured else
                     {"text": raw, "resources": attachments})}
        accepted = await client.send_request("_inject", deepcopy(params))
        assert accepted == {"ok": True, "injectionId": "refused-supplement", "status": "pending"}
        assert (await client.send_request("_inject", deepcopy(params))) == {
            **accepted, "deduplicated": True}
        changed = deepcopy(params)
        changed["prompt" if structured else "resources"][-1]["data"] = "different-invalid-image"
        assert (await client.send_request("_inject", changed))["error"] == "INJECTION_IDEMPOTENCY_CONFLICT"
        peer = await client.send_request("session/new", {"cwd": str(tmp_path), "mcpServers": []})
        response = await asyncio.wait_for(client.send_request("session/prompt", {
            "sessionId": peer["sessionId"], "prompt": [{"type": "text", "text": "Independent report."}]}), 5)
        assert response["stopReason"] == "end_turn"
        llm.release.set()
        assert (await asyncio.wait_for(running, 10))["stopReason"] == "end_turn"
        assert len(llm.requests) == 2
        reply = INPUT_POLICY["reply"][language]
        state = host._sessions[sid]
        messages = state.agent.session_log.replay().messages
        original = next(message for message in messages if message.input_facts and
                        message.input_facts["id"] == "refused-supplement")
        assert original.content == raw
        assert original.input_facts["context"] == UserInput(
            tuple(params.get("prompt", [{"type": "text", "text": raw}, *attachments])), request_metadata(meta),
        ).context
        assert original.input_facts["policy"]["local_reply"] == reply
        assert messages[messages.index(original) + 1].content == reply
        assert original.input_facts["blocks"] == [{"type": "text", "text": raw}]
        assert not state.agent.image_context.images
        texts = [item["update"].get("content", {}).get("text") for item in updates
                 if item.get("sessionId") == sid]
        marker = texts.index(f"[Injected:refused-supplement] {raw}")
        assert texts[marker + 1] == reply
        assert (await client.send_request("_inject", deepcopy(params)))["status"] == "injected"
        assert (await client.send_request("_inject", changed))["error"] == "INJECTION_IDEMPOTENCY_CONFLICT"
        await client.send_request("session/prompt", {"sessionId": sid,
            "prompt": [{"type": "text", "text": "Continue the accepted report."}]})
        assert len(llm.requests) == 3
        consumers = [str(llm.requests[-1]), MemoryManager._build_transcript(messages),
                     str(DefaultContextEngine().prepare_summary(messages, llm)),
                     str(_collect_earlier_user_texts(state.agent.messages, len(state.agent.messages), None)),
                     _restored_user_source_text(state.agent.session_log), state.source_text]
        for consumed in consumers:
            assert rejected not in consumed and raw not in consumed
            assert "missing-secret.txt" not in consumed
        assert reply in str(llm.requests[-1])
    finally:
        llm.release.set()
        if not running.done():
            running.cancel()
        await asyncio.gather(running, return_exceptions=True)


@pytest.mark.asyncio
async def test_refused_and_allowed_injections_keep_order_without_extra_model_calls(tmp_path, injection_connection):
    import asyncio

    host, llm, client, updates = injection_connection
    await client.send_request("initialize", {"protocolVersion": 1, "clientCapabilities": {},
        "_meta": {"input_policy": INPUT_POLICY}})
    session = await client.send_request("session/new", {"cwd": str(tmp_path), "mcpServers": []})
    sid = session["sessionId"]
    running = asyncio.create_task(client.send_request("session/prompt", {"sessionId": sid,
        "prompt": [{"type": "text", "text": "Prepare the report."}]}))
    supplements = [("refused-first", "blocked phrase first"),
                   ("accepted", "Keep the appendix."), ("refused-last", "blocked phrase last")]
    try:
        await asyncio.wait_for(llm.started.wait(), 5)
        for identifier, text in supplements:
            assert (await client.send_request("_inject", {"sessionId": sid,
                "injectionId": identifier, "text": text}))["status"] == "pending"
        llm.release.set()
        assert (await asyncio.wait_for(running, 10))["stopReason"] == "end_turn"
        assert len(llm.requests) == 2
        assert "Keep the appendix." in str(llm.requests[-1])
        assert "blocked phrase" not in str(llm.requests[-1])
        messages = host._sessions[sid].agent.session_log.replay().messages
        assert [message.input_facts["id"] for message in messages if message.input_facts and
                message.input_facts.get("kind") == "user_supplement"] == [item[0] for item in supplements]
        texts = [item["update"].get("content", {}).get("text", "") for item in updates
                 if item.get("sessionId") == sid]
        assert [text for text in texts if text.startswith("[Injected:")] == [
            f"[Injected:{identifier}] {text}" for identifier, text in supplements]
        assert texts.count(INPUT_POLICY["reply"]["zh"]) == 2
    finally:
        llm.release.set()
        if not running.done():
            running.cancel()
        await asyncio.gather(running, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["no_policy", "utility", "unmatched_request"])
async def test_input_policy_preserves_allowed_injections(tmp_path, injection_connection, case):
    import asyncio

    host, llm, client, updates = injection_connection
    await client.send_request("initialize", {"protocolVersion": 1, "clientCapabilities": {},
        **({"_meta": {"input_policy": INPUT_POLICY}} if case != "no_policy" else {})})
    session = await client.send_request("session/new", {"cwd": str(tmp_path), "mcpServers": [],
        "_meta": {"utility": case == "utility"}})
    running = asyncio.create_task(client.send_request("session/prompt", {"sessionId": session["sessionId"],
        "prompt": [{"type": "text", "text": "hello"}]}))
    try:
        await asyncio.wait_for(llm.started.wait(), 5)
        raw = "Historical blocked phrase. Current request is safe."
        meta = ({"inputContext": {"schemaVersion": 1, "userRequest": "Safe supplement"}}
                if case == "unmatched_request" else {})
        receipt = await client.send_request("_inject", {"sessionId": session["sessionId"],
            "text": raw, "injectionId": "allowed-supplement", "_meta": meta})
        assert receipt["status"] == "pending"
        llm.release.set()
        response = await asyncio.wait_for(running, 10)
        assert len(llm.requests) == 2 and raw in str(llm.requests[-1])
        follow_up = next(m for m in llm.requests[-1] if m.role == "user" and raw in m.content)
        assert "Mid-turn user message:" not in follow_up.content
        answer_ids = [
            item["update"]["_meta"]["messageDisplay"]["messageId"]
            for item in updates
            if item["update"].get("content", {}).get("text") == "generated-answer"
        ]
        assert len(set(answer_ids)) == 2
        assert response["_meta"]["messageDisplay"]["finalMessageIds"] == answer_ids
        messages = host._sessions[session["sessionId"]].agent.session_log.replay().messages
        supplement = next(message for message in messages if message.input_facts and
                          message.input_facts["id"] == "allowed-supplement")
        assert "local_reply" not in supplement.input_facts["policy"]
        assert supplement.content == raw
        assert project_user_message(supplement).content == follow_up.content
    finally:
        llm.release.set()
        if not running.done():
            running.cancel()
        await asyncio.gather(running, return_exceptions=True)


def test_correction_memory_queries_last_accepted_request_after_refused_supplement(tmp_path):
    from box_agent.context_input import DefaultContextEngine
    from box_agent.schema import Message
    from box_agent.tools.engine.contracts import PreparedTools

    queries = []

    class MemoryLookup:
        def recall_corrections(self, subjects, *, query, **kwargs):
            queries.append(query)
            return []

    accepted = "Prepare the accepted report."
    facts, _ = prepare_user_input("blocked phrase supplement", tmp_path)
    facts["policy"]["local_reply"] = INPUT_POLICY["reply"]["zh"]
    messages = [Message(role="system", content="system"), Message(role="user", content=accepted),
                Message(role="user", content="blocked phrase supplement", input_facts=facts),
                Message(role="assistant", content=INPUT_POLICY["reply"]["zh"])]
    context = DefaultContextEngine()
    context.bind_memory(MemoryLookup())
    context.prepare_request(messages, prepared_tools=PreparedTools((), {}, {}, {}), token_limit=50_000)
    assert queries == [accepted]


@pytest.mark.asyncio
async def test_follow_up_suggestions_use_accepted_request_after_refused_supplement(
    tmp_path, injection_connection, monkeypatch,
):
    import asyncio
    from types import SimpleNamespace

    _, llm, client, _ = injection_connection
    called, prompts = asyncio.Event(), []

    async def capture_suggestions(model, prompt, **kwargs):
        prompts.append(prompt)
        called.set()
        return SimpleNamespace(text='{"suggestions":[]}', duration_ms=0)

    monkeypatch.setattr("box_agent.acp.run_lightweight_prompt", capture_suggestions)
    await client.send_request("initialize", {"protocolVersion": 1,
        "clientCapabilities": {"_meta": {"boxAgentDisplayUpdates": {"version": 1}}},
        "_meta": {"input_policy": INPUT_POLICY}})
    session = await client.send_request("session/new", {"cwd": str(tmp_path), "mcpServers": [],
        "_meta": {"followUpSuggestions": True}})
    accepted = "Prepare the accepted report."
    running = asyncio.create_task(client.send_request("session/prompt", {"sessionId": session["sessionId"],
        "prompt": [{"type": "text", "text": accepted}]}))
    try:
        await asyncio.wait_for(llm.started.wait(), 5)
        assert (await client.send_request("_inject", {"sessionId": session["sessionId"],
            "injectionId": "refused-suggestions", "text": "blocked phrase supplement"}))["status"] == "pending"
        llm.release.set()
        await asyncio.wait_for(running, 10)
        await asyncio.wait_for(called.wait(), 5)
        assert len(llm.requests) == 1
        assert len(prompts) == 1 and accepted in prompts[0]
        assert "blocked phrase" not in prompts[0]
    finally:
        llm.release.set()
        if not running.done():
            running.cancel()
        await asyncio.gather(running, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["load_session", "resume_session"])
async def test_refused_injection_receipts_survive_cancellation_and_restart(tmp_path, method):
    params = {"injectionId": "refused-receipt", "prompt": [
        {"type": "text", "text": "blocked phrase"}, link(tmp_path / "never-created.txt")],
        "_meta": {"uiLanguage": "en"}}
    llm = CaptureLLM()
    host = adapter(tmp_path, llm)
    try:
        await host.initialize(1, input_policy=INPUT_POLICY)
        created = await host.new_session(str(tmp_path))
        params["sessionId"] = created.session_id
        state = host._sessions[created.session_id]
        state.turn_active = True
        cancelled = {**params, "injectionId": "cancelled-refusal"}
        await host.ext_method("inject", deepcopy(cancelled))
        assert (await host.ext_method("cancel_inject", {
            "sessionId": created.session_id, "injectionId": cancelled["injectionId"]})) == {"ok": True}
        receipt = await host.ext_method("inject", deepcopy(cancelled))
        assert receipt["deduplicated"] and receipt["status"] == "cancelled"
        assert not state.agent.session_log.replay().messages
        await host.ext_method("inject", deepcopy(params))

        def commit():
            state.agent.session_log.append_unlogged_messages(state.agent.messages[1:], turn=1, step=1)
            state.agent.session_log.flush()

        await state.inject_queue.aapply_next(state.agent.messages, commit=commit)
        state.turn_active = False
    finally:
        await host.aclose()
    restored = adapter(tmp_path, llm)
    try:
        await restored.initialize(1, input_policy=INPUT_POLICY)
        await getattr(restored, method)(str(tmp_path), created.session_id)
        receipt = await restored.ext_method("inject", deepcopy(params))
        assert receipt["deduplicated"] and receipt["status"] == "injected"
        changed = deepcopy(params)
        changed["prompt"][-1]["name"] = "changed-attachment.txt"
        assert (await restored.ext_method("inject", changed))["error"] == "INJECTION_IDEMPOTENCY_CONFLICT"
        assert restored._sessions[created.session_id].inject_queue.empty()
        assert not llm.requests
    finally:
        await restored.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["linked", "inline", "mixed"])
async def test_twenty_images_reach_model_and_twenty_one_are_rejected_before_history(tmp_path, kind):
    import base64
    images = []
    for index in range(21):
        block = image_block()
        if kind == "inline" or (kind == "mixed" and index % 2 == 0):
            images.append({"type": "image", "mimeType": block["media_type"], "data": block["data"]})
        else:
            picture = tmp_path / f"image-{index}.png"
            picture.write_bytes(base64.b64decode(block["data"]))
            images.append({**link(picture), "mimeType": "image/png"})
    llm = CaptureLLM()
    llm.capabilities = {"image_input": True}
    host = adapter(tmp_path, llm)
    try:
        session = await host.new_session(str(tmp_path))
        await host.prompt(session.session_id, images[:20], turnId="accepted")
        projected = [block for message in llm.requests[-1] if isinstance(message.content, list)
                     for block in message.content if block.get("type") == "input_image"]
        assert len(projected) == 20
        log = host._sessions[session.session_id].agent.session_log
        original, calls = log.path.read_bytes(), len(llm.requests)
        with pytest.raises(Exception, match="INVALID_INPUT_IMAGE_COUNT"):
            await host.prompt(session.session_id, images, turnId="rejected")
        assert len(llm.requests) == calls
        assert log.path.read_bytes() == original
    finally:
        await host.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize('method', ['load_session', 'resume_session'])
async def test_resource_image_preparation_result_is_durable_and_replayed_without_execution(tmp_path, method):
    import base64
    picture = tmp_path / "图片.png"
    picture.write_bytes(base64.b64decode(image_block()["data"]))
    llm = CaptureLLM()
    llm.capabilities = {"image_input": True}
    host = adapter(tmp_path, llm)
    created = await host.new_session(str(tmp_path))
    await host.prompt(created.session_id, [{**link(picture), "mimeType": "image/png"}], turnId="image-turn")
    store = host._sessions[created.session_id].agent.session_log
    message = next(message for message in store.replay().messages if message.input_facts)
    result = message.input_facts["image_tool"]
    assert result["success"] is True
    assert result["arguments"]["image_paths"] == [str(picture)]
    assert image_block()["data"] not in store.path.read_text(encoding="utf-8")
    await host.aclose()
    picture.unlink()
    restored = adapter(tmp_path, llm)
    updates = []
    async def update(session_id, update, **meta):
        updates.append(update.model_dump(by_alias=True, exclude_none=True))
    restored._conn.session_update = update
    calls = len(llm.requests)
    try:
        meta = {'replayFromTurnId': 'image-turn'} if method == 'resume_session' else {}
        await getattr(restored, method)(str(tmp_path), created.session_id, **meta)
        tool = [item for item in updates if item.get("toolCallId") == result["toolCallId"]]
        assert [item["sessionUpdate"] for item in tool] == ["tool_call", "tool_call_update"]
        assert tool[-1]["status"] == "completed"
        assert len(llm.requests) == calls
    finally:
        await restored.aclose()


@pytest.mark.asyncio
async def test_file_only_prompt_replays_without_sending_or_rewriting_empty_text(tmp_path):
    path = tmp_path / "sample.pdf"
    path.write_bytes(b"%PDF-1.4")
    blocks = [{"type": "text", "text": ""}, {**link(path), "mimeType": "application/pdf"}]
    llm = CaptureLLM()
    host = adapter(tmp_path, llm)
    try:
        session = await host.new_session(str(tmp_path))
        await host.prompt(session.session_id, blocks, turnId="file")
        log = host._sessions[session.session_id].agent.session_log
        original = next(message.input_facts for message in log.replay().messages if message.input_facts)
        assert original["blocks"] == blocks
    finally:
        await host.aclose()

    restored = adapter(tmp_path, llm)
    try:
        await restored.load_session(str(tmp_path), session.session_id)
        await restored.prompt(session.session_id, [{"type": "text", "text": "continue"}])
        log = restored._sessions[session.session_id].agent.session_log
        restored_facts = next(message.input_facts for message in log.replay().messages if message.input_facts)
        assert restored_facts == original
        for request in (llm.requests[0], llm.requests[-1]):
            content = next(message.model_content() for message in request if message.input_facts == original)
            assert all(block.get("text") != "" for block in content)
            assert any("sample.pdf" in block.get("text", "") for block in content)
            assert any("请分析这些文件。" in block.get("text", "") for block in content)
    finally:
        await restored.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("language,display", [("en", "English"), ("zh-TW", "Traditional Chinese")])
async def test_original_and_order_survive_restart_while_model_gets_projection(tmp_path, language, display):
    path = tmp_path / "中文.txt"
    path.write_text("CEDAR-719")
    llm = CaptureLLM()
    host = adapter(tmp_path, llm)
    response = await host.new_session(str(tmp_path))
    blocks = [{"type": "text", "text": "first"}, link(path), {"type": "text", "text": "last"}]
    await host.prompt(response.session_id, blocks, turnId="t1", uiLanguage=language)
    state = host._sessions[response.session_id]
    messages = state.agent.session_log.replay().messages
    user = next(message for message in messages if message.input_facts)
    assert user.content == "first\nlast"
    assert user.input_facts["blocks"] == blocks
    assert "Host UI language" not in user.content
    request = next(message for message in llm.requests[-1] if message.input_facts)
    assert request.content[0]["text"].startswith(f"[Host UI language: {display}.")
    assert "unless the user explicitly requests another language" in request.content[0]["text"]
    assert str(request.content).index("first") < str(request.content).index("中文.txt") < str(request.content).index("last")
    assert any(event["type"] == "input/adopted" for event in state.agent.session_log.events)
    await host.aclose()
    replay = adapter(tmp_path, llm)
    updates = []
    async def update(session_id, update, **meta):
        if update.session_update != "session_info_update":
            updates.append(update)
    replay._conn.session_update = update
    calls = len(llm.requests)
    await replay.load_session(str(tmp_path), response.session_id)
    first = [item.model_dump() for item in updates]
    updates.clear()
    await replay.load_session(str(tmp_path), response.session_id)
    assert [item.model_dump() for item in updates] == first
    assert len(llm.requests) == calls
    await replay.prompt(response.session_id, [{"type": "text", "text": "請用英文回答"}], uiLanguage="ja")
    assert len(llm.requests) == calls + 1
    old, current = [m for m in llm.requests[-1] if m.input_facts]
    assert old.content[0]["text"].startswith(f"[Host UI language: {display}.")
    assert "[Host UI language: Japanese." in str(current.content)
    assert "請用英文回答" in str(current.content)
    await replay.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("mutation", ["resize", "same_size", "delete"])
async def test_lost_injection_response_retry_reports_prior_receipt(tmp_path, mutation):
    path = tmp_path / "file.txt"
    path.write_text("one")
    host = adapter(tmp_path, CaptureLLM())
    response = await host.new_session(str(tmp_path))
    state = host._sessions[response.session_id]
    state.turn_active = True
    params = {"sessionId": response.session_id, "injectionId": "i1", "prompt": [link(path)]}
    accepted = await host.ext_method("inject", deepcopy(params))
    assert accepted["ok"]
    if mutation == "delete":
        path.unlink()
    else:
        path.write_text("two" if mutation == "same_size" else "changed length")
    retry = await host.ext_method("inject", deepcopy(params))
    assert retry == {"ok": True, "injectionId": "i1", "deduplicated": True, "status": "pending"}
    changed = deepcopy(params)
    changed["prompt"].append({"type": "text", "text": "different request"})
    assert (await host.ext_method("inject", changed))["error"] == "INJECTION_IDEMPOTENCY_CONFLICT"
    assert state.inject_queue.qsize() == 1
    state.turn_active = False
    await host.aclose()


def test_same_size_resource_replacement_is_detected_before_adoption(tmp_path):
    path = tmp_path / "file.txt"
    path.write_text("one")
    record, _ = prepare_user_input(UserInput((link(path),)), tmp_path)
    path.write_text("two")
    assert verify_input_versions(record["context"]["files"], tmp_path) == [str(path)]


@pytest.mark.asyncio
async def test_direct_api_keeps_text_image_text_order_and_no_pixels_in_log(tmp_path):
    image = image_block()
    blocks = ({"type": "text", "text": "before-image"},
              {"type": "image", "mimeType": image["media_type"], "data": image["data"]},
              {"type": "text", "text": "after-image"})
    llm = CaptureLLM()
    llm.capabilities = {"image_input": True}
    log = SessionLog.create(tmp_path / "sessions", session_id="ordered-image", cwd=tmp_path)
    agent = Agent(llm_client=llm, system_prompt="system", tools=[], workspace_dir=str(tmp_path), session_log=log)
    await agent.aadd_user_input(UserInput(blocks))
    await agent.run()
    projected = next(message for message in llm.requests[-1] if message.input_facts)
    assert [block["type"] for block in projected.content] == ["text", "input_image", "text"]
    assert image["data"] not in log.path.read_text(encoding="utf-8")
    assert log.replay().messages[0].content == "before-image\nafter-image"
    log.close()


@pytest.mark.asyncio
async def test_unknown_load_never_creates_a_new_log(tmp_path):
    host = adapter(tmp_path, CaptureLLM())
    with pytest.raises(Exception):
        await host.load_session(str(tmp_path), "acp-v1-bWlzc2luZw")
    assert not host._sessions
    await host.aclose()


@pytest.mark.asyncio
async def test_corrupt_load_preserves_original_log_and_does_not_call_provider(tmp_path):
    llm = CaptureLLM()
    host = adapter(tmp_path, llm)
    created = await host.new_session(str(tmp_path))
    await host.prompt(created.session_id, [{"type": "text", "text": "saved"}])
    path = host._sessions[created.session_id].agent.session_log.path
    await host.aclose()
    with path.open("ab") as stream:
        stream.write(b"not-json\n")
    original, calls = path.read_bytes(), len(llm.requests)
    restored = adapter(tmp_path, llm)
    try:
        with pytest.raises(Exception, match="SESSION_LOG_CORRUPTED"):
            await restored.load_session(str(tmp_path), created.session_id)
        assert path.read_bytes() == original
        assert len(llm.requests) == calls
        assert not restored._sessions
    finally:
        await restored.aclose()


@pytest.mark.asyncio
async def test_taken_cancel_and_failed_commit_never_acknowledge_effective_input(tmp_path):
    import asyncio
    from box_agent.injections import InjectionStatus
    from box_agent.api import UserInput
    log = SessionLog.create(tmp_path / 'sessions', session_id='cancel-commit', cwd=tmp_path)
    agent = Agent(llm_client=CaptureLLM(), system_prompt='system', tools=[], workspace_dir=str(tmp_path), session_log=log)
    queue = agent.inject_queue
    entered, release = asyncio.Event(), asyncio.Event()
    async def prepare(*_):
        entered.set()
        await release.wait()
    queue.prepare_input = prepare
    agent.inject(UserInput.text('cancelled original', input_id='cancel'))
    history = []
    applying = asyncio.create_task(queue.aapply_next(history, commit=lambda: pytest.fail('cancelled input committed')))
    await entered.wait()
    assert queue.status('cancel') is InjectionStatus.TAKEN
    assert queue.cancel('cancel')
    release.set()
    _, event = await applying
    assert event.status == 'cancelled'
    assert history == []
    queue.prepare_input = None
    agent.inject(UserInput.text('failed original', input_id='failed'))
    def fail():
        raise OSError('disk full')
    with pytest.raises(OSError, match='disk full'):
        await queue.aapply_next(history, commit=fail)
    assert queue.status('failed') is InjectionStatus.DISCARDED
    assert not history and not log.replay().messages
    log.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("pause_at", ["preparation", "permission"])
@pytest.mark.parametrize("cancel", [True, False], ids=["cancelled", "committed"])
async def test_image_supplement_cancel_while_preparing_does_not_reach_model(tmp_path, pause_at, cancel):
    import asyncio
    import base64
    from box_agent.injections import InjectionStatus
    from box_agent.tools.base import ToolResult
    from box_agent.tools.image_inspection_tool import ImageInspectionTool
    from tests.test_image_context import image_blocks

    entered, release = asyncio.Event(), asyncio.Event()
    llm = CaptureLLM()
    llm.capabilities = {"image_input": True}
    kept, supplement = image_block("green"), image_block("red")
    picture = tmp_path / "supplement.png"
    picture.write_bytes(base64.b64decode(supplement["data"]))

    class PausedInspection(ImageInspectionTool):
        calls = 0
        prepared = None

        async def execute(self, image_paths, instruction, strategy=None):
            self.calls += 1
            if pause_at == "preparation":
                entered.set()
                await release.wait()
            elif self.calls == 1:
                return ToolResult(success=False, error="approval required", permission_request={
                    "scope": "filesystem", "operation": "read", "path": str(picture),
                })
            self.prepared = await super().execute(image_paths, instruction, strategy)
            return self.prepared

    class Approver:
        async def negotiate(self, request):
            assert request["path"] == str(picture)
            entered.set()
            await release.wait()
            return True

    tool = PausedInspection(llm=None, workspace_dir=str(tmp_path), native_capability_llm=llm)
    log = SessionLog.create(tmp_path / "sessions", session_id="image-cancel", cwd=tmp_path)
    agent = Agent(llm_client=llm, system_prompt="system", tools=[tool],
                  workspace_dir=str(tmp_path), session_log=log,
                  enable_builtin_tools=False, deferred_mcp_loading_enabled=False)
    agent.set_permission_negotiator(Approver())
    await agent.aadd_user_input(UserInput((
        {"type": "text", "text": "keep the original image"},
        {"type": "image", "mimeType": "image/png", "data": kept["data"]},
    )))
    agent.inject(UserInput((
        {"type": "text", "text": "supplement-only request"},
        {**link(picture), "mimeType": "image/png"},
    ), input_id="image-supplement"))
    running = asyncio.create_task(agent.run())
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        assert agent.inject_queue.status("image-supplement") is InjectionStatus.TAKEN
        assert not llm.requests
        if cancel:
            assert agent.inject_queue.cancel("image-supplement") is True
        release.set()
        await asyncio.wait_for(running, timeout=10)
        assert tool.prepared.success and tool.prepared.image_content
        assert tool.calls == (2 if pause_at == "permission" else 1)
        assert len(llm.requests) == 1
        expected = [kept["data"]] if cancel else [kept["data"], supplement["data"]]
        assert [block["data"] for block in image_blocks(llm.requests[0])] == expected
        assert len(agent.image_context.images) == len(expected)
        assert len(log.replay().images) == len(expected)
        assert ("supplement-only request" in str(llm.requests[0])) is (not cancel)
        assert agent.inject_queue.status("image-supplement") is (
            InjectionStatus.CANCELLED if cancel else InjectionStatus.INJECTED)
    finally:
        release.set()
        if not running.done():
            running.cancel()
        await asyncio.gather(running, return_exceptions=True)
        log.close()


@pytest.mark.asyncio
async def test_committed_supplement_can_be_confirmed_after_restart_and_file_deletion(tmp_path):
    from box_agent.injections import submit_user_input
    path = tmp_path / 'same file.csv'
    path.write_text('code,value\nC,719\n')
    host = adapter(tmp_path, CaptureLLM())
    created = await host.new_session(str(tmp_path))
    state = host._sessions[created.session_id]
    value = UserInput((link(path),), input_id='restart-receipt')
    submit_user_input(value, agent=state.agent, queue=state.inject_queue)
    def commit():
        state.agent.session_log.append_unlogged_messages(state.agent.messages[1:], turn=1, step=1)
        state.agent.session_log.flush()
    await state.inject_queue.aapply_next(state.agent.messages, commit=commit)
    await host.aclose()
    path.unlink()
    restored = adapter(tmp_path, CaptureLLM())
    await restored.load_session(str(tmp_path), created.session_id)
    receipt = await restored.ext_method('inject', {'sessionId': created.session_id,
        'injectionId': value.input_id, 'prompt': list(value.blocks)})
    assert receipt['status'] == 'injected' and receipt['deduplicated']
    assert restored._sessions[created.session_id].inject_queue.empty()
    await restored.aclose()


@pytest.mark.asyncio
async def test_load_rejects_wrong_workspace_active_and_interrupted_replay(tmp_path):
    host = adapter(tmp_path, CaptureLLM())
    created = await host.new_session(str(tmp_path))
    state = host._sessions[created.session_id]
    await host.prompt(created.session_id, [{'type': 'text', 'text': 'original'}])
    state.turn_active = True
    with pytest.raises(Exception, match='active task'):
        await host.load_session(str(tmp_path), created.session_id)
    assert host._sessions[created.session_id] is state
    state.turn_active = False
    with pytest.raises(Exception, match='SESSION_WORKSPACE_MISMATCH'):
        await host.load_session(str(tmp_path / 'other'), created.session_id)
    assert host._sessions[created.session_id] is state
    async def disconnect(*_, **__):
        raise ConnectionError('replay interrupted')
    host._conn.session_update = disconnect
    with pytest.raises(ConnectionError, match='interrupted'):
        await host.load_session(str(tmp_path), created.session_id)
    assert created.session_id not in host._sessions
    restored = adapter(tmp_path, CaptureLLM())
    await restored.load_session(str(tmp_path), created.session_id)
    assert restored._sessions[created.session_id].agent.session_log.replay().messages[0].content == 'original'
    await restored.aclose()
    await host.aclose()


@pytest.mark.asyncio
async def test_over_budget_upload_preserves_input_and_reports_omission_to_provider(tmp_path):
    llm = CaptureLLM()
    llm.capabilities = {'image_input': True}
    log = SessionLog.create(tmp_path / 'sessions', session_id='budget', cwd=tmp_path)
    agent = Agent(llm_client=llm, system_prompt='system', tools=[], workspace_dir=str(tmp_path), session_log=log)
    llm.preflight_image_request = lambda messages, *args, **kwargs: {"fits": not any(
        b.get("type") == "input_image" for m in messages if isinstance(m.content, list) for b in m.content
    )}
    block = image_block()
    await agent.aadd_user_input(UserInput(({'type': 'image', 'mimeType': block['media_type'], 'data': block['data']},)))
    events = [event async for event in agent.run_events()]
    assert llm.requests and "was not delivered" in str(llm.requests[-1])
    assert any(getattr(e, "error_code", None) == "IMAGE_NOT_DELIVERED" for e in events)
    assert any(event['type'] == 'input/adopted' for event in log.events)
    assert log.replay().messages == agent.messages[1:]
    log.close()


@pytest.mark.asyncio
async def test_normal_prompt_retry_uses_original_identity_after_file_deletion(tmp_path):
    path = tmp_path / 'file.txt'
    path.write_text('original')
    host = adapter(tmp_path, CaptureLLM())
    session = await host.new_session(str(tmp_path))
    blocks = [link(path)]
    await host.prompt(session.session_id, blocks, turnId='t')
    path.unlink()
    with pytest.raises(ValueError, match='TURN_ALREADY_ACCEPTED'):
        await host.prompt(session.session_id, blocks, turnId='t')
    await host.aclose()


@pytest.mark.asyncio
async def test_shared_run_uses_ordered_input_and_original_facts(tmp_path):
    from box_agent.agent_service import AgentService
    from box_agent.agent_session import AgentSession
    from box_agent.api import RunRequest
    llm = CaptureLLM()
    log = SessionLog.create(tmp_path / 'sessions', session_id='run-input', cwd=tmp_path)
    agent = Agent(llm_client=llm, system_prompt='system', tools=[], workspace_dir=str(tmp_path), session_log=log)
    session = AgentSession(agent)
    value = UserInput.text('original run input', input_id='input-run')
    handle = await AgentService().start(RunRequest('run', 'session', user_input=value), session=session)
    await handle.result()
    assert log.replay().messages[0].content == 'original run input'
    assert llm.requests and 'original run input' in str(llm.requests[-1])
    await session.aclose()


def test_compaction_keeps_original_display_history_and_shared_image_blob(tmp_path):
    from box_agent.schema import Message
    log = SessionLog.create(tmp_path / 'sessions', session_id='history', cwd=tmp_path)
    agent = Agent(llm_client=CaptureLLM(), system_prompt='system', tools=[], workspace_dir=str(tmp_path), session_log=log)
    block = image_block()
    for number in range(2):
        agent.add_user_input(UserInput(({'type': 'image', 'mimeType': block['media_type'], 'data': block['data']},), input_id=f'input-{number}'))
    originals = log.replay().messages
    refs = [message.input_facts['images'][0] for message in originals]
    assert refs[0]['contentRef'] == refs[1]['contentRef']
    log.append('compaction/summary', {'turn': 1})
    log.replace_surface([Message(role='user', content='derived summary')], turn=1, step=1)
    log.append('compaction/end', {'turn': 1})
    log.flush()
    assert [message for _, message, _ in log.history_messages()] == originals
    assert agent.image_context.store.load_block(refs[1])['data'] == block['data']
    log.close()


def test_dispatch_updates_changed_file_list_without_mutating_input(tmp_path):
    from dataclasses import replace
    import weakref
    from box_agent.context_input import DefaultContextEngine, ModelInputGuard
    from box_agent.tools.engine.preparation import prepare_tools

    first, second = tmp_path / "first.txt", tmp_path / "second.txt"
    first.write_text("one")
    second.write_text("two")
    agent = Agent(llm_client=CaptureLLM(), system_prompt="system", tools=[], workspace_dir=str(tmp_path))
    agent.add_user_input(UserInput((link(first), link(second)), input_id="two-files"))
    first.write_text("new")
    class CopyGuard(ModelInputGuard):
        def bind_context(self, context):
            pass

        def prepare_context(self, projection):
            return replace(projection, messages=list(projection.messages))

    engine = DefaultContextEngine()
    engine._input_guard = CopyGuard()
    reference = weakref.ref(engine)
    request = engine.prepare_request(
        agent.messages, prepared_tools=prepare_tools([]), token_limit=20000,
    )
    first.write_text("one")
    second.write_text("new")
    request.on_committed()
    notices = [m.content for m in request.messages if m.name == "file_change_notice"]
    assert len(notices) == 1
    assert "second.txt" in notices[0] and "first.txt" not in notices[0]
    assert not any(m.name == "file_change_notice" for m in agent.messages)
    del request, engine
    assert reference() is None


def test_provider_retry_keeps_input_version_until_a_valid_response(tmp_path):
    from box_agent.context_input import DefaultContextEngine
    from box_agent.tools.engine.preparation import prepare_tools
    path = tmp_path / 'retry.txt'
    path.write_text('one')
    log = SessionLog.create(tmp_path / 'sessions', session_id='retry-version', cwd=tmp_path)
    agent = Agent(llm_client=CaptureLLM(), system_prompt='system', tools=[], workspace_dir=str(tmp_path), session_log=log)
    agent.add_user_input(UserInput((link(path),), input_id='pending'))
    engine = DefaultContextEngine(image_context=agent.image_context)
    engine.configure_run(session_store=log)
    def prepare():
        return engine.prepare_request(agent.messages, prepared_tools=prepare_tools([]), token_limit=20000)
    first = prepare()
    assert not first.blocked_reason
    path.write_text('two')  # Changed between projection and dispatch.
    first.on_committed()
    assert any(m.name == 'file_change_notice' for m in first.messages)
    retry = prepare()  # First request did not produce a valid response.
    assert not retry.blocked_reason
    assert sum(m.name == 'file_change_notice' for m in retry.messages) == 1
    retry.on_committed()
    assert not any(m.name == 'file_change_notice' for m in agent.messages)
    assert verify_input_versions(agent.messages[-1].input_facts['context']['files'], tmp_path) == [str(path)]
    assert len([e for e in log.events if e['type'] == 'input/adopted']) == 1
    retry.on_response()
    path.write_text('three')  # Later tools follow shared-workspace semantics.
    settled = prepare()
    assert not settled.blocked_reason
    assert not any(m.name == 'file_change_notice' for m in settled.messages)
    log.close()


@pytest.mark.asyncio
async def test_failed_input_preparation_does_not_claim_the_turn_was_accepted(tmp_path, monkeypatch):
    host = adapter(tmp_path, CaptureLLM())
    session = await host.new_session(str(tmp_path))
    agent = host._sessions[session.session_id].agent
    add = agent.aadd_user_message
    async def fail(*args, **kwargs):
        raise ValueError('preparation failed')
    monkeypatch.setattr(agent, 'aadd_user_message', fail)
    with pytest.raises(ValueError, match='preparation failed'):
        await host.prompt(session.session_id, [{'type': 'text', 'text': 'original'}], turnId='retry')
    assert not agent.session_log.has_committed_input('retry')
    monkeypatch.setattr(agent, 'aadd_user_message', add)
    result = await host.prompt(session.session_id, [{'type': 'text', 'text': 'original'}], turnId='retry')
    assert result.stop_reason == 'end_turn'
    assert len([e for e in agent.session_log.events if e['type'] == 'turn/binding']) == 1
    await host.aclose()


@pytest.mark.asyncio
async def test_required_image_failure_returns_stable_acp_code_and_original_diagnostics(tmp_path, monkeypatch):
    llm = CaptureLLM()
    llm.capabilities = {'image_input': True}
    host = adapter(tmp_path, llm)
    try:
        session = await host.new_session(str(tmp_path))
        def missing_snapshot(ref):
            raise ValueError("image snapshot unavailable")
        store = host._sessions[session.session_id].agent.image_context.store
        monkeypatch.setattr(store, "load_block", missing_snapshot)
        block = image_block()
        result = await host.prompt(session.session_id, [
            {'type': 'image', 'mimeType': block['media_type'], 'data': block['data']},
        ])
        assert not llm.requests
        assert result.field_meta['ok'] is False
        assert result.field_meta['errorCode'] == 'INPUT_IMAGE_NOT_ADOPTED'
        assert result.field_meta['error'] == 'INPUT_IMAGE_NOT_ADOPTED:required_image_unavailable_or_over_budget'
    finally:
        await host.aclose()
