import asyncio
import errno
import socket
import threading
from copy import deepcopy
from pathlib import Path

import pytest
from acp import RequestError

from box_agent.schema import FunctionCall, StreamEvent, ToolCall
from box_agent.session_log import SessionLog, SessionLogDurabilityError, SessionLogInUseError
from tests.acp_helpers import acp_params
from tests.test_acp_history_edit import CaptureLLM, adapter, request


@pytest.mark.asyncio
@pytest.mark.parametrize("checkpoint", ["turn/binding", "user/message", "assistant/message", "turn/end", "job/settled"])
async def test_another_session_can_finish_while_a_checkpoint_is_on_disk(tmp_path, monkeypatch, checkpoint):
    from acp.agent.connection import AgentSideConnection
    from acp.connection import Connection
    from box_agent import session_log
    from box_agent.acp.stdio_compat import StdioTransport

    monkeypatch.setenv("BOX_AGENT_HOME", str(tmp_path))
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    loop = asyncio.get_running_loop()
    loop_thread = threading.get_ident()
    entered = asyncio.Event()
    release = threading.Event()
    flush_threads = []
    updates = []

    async def on_message(method, params, notification):
        if method == "session/update":
            updates.append(params)

    host = adapter(workspace, CaptureLLM())
    local, remote = socket.socketpair()
    client_reader, client_writer = await asyncio.open_connection(sock=local)
    agent_reader, agent_writer = await asyncio.open_connection(sock=remote)
    server = AgentSideConnection(host, StdioTransport(agent_reader, agent_writer))
    host._conn = server
    client = Connection(on_message, StdioTransport(client_reader, client_writer))

    async def prompt(session, turn):
        return await client.send_request("session/prompt", {
            "sessionId": session, "prompt": [{"type": "text", "text": turn}], "_meta": {"turnId": turn},
        })

    first = None
    try:
        await client.send_request("initialize", {"protocolVersion": 1, "clientCapabilities": {}})
        sessions = []
        for name in ("slow", "independent"):
            response = await client.send_request("session/new", {
                "cwd": str(workspace), "mcpServers": [], "_meta": {},
            })
            sessions.append(response["sessionId"])
        slow, independent = sessions
        log = host._sessions[slow].agent.session_log
        if checkpoint == "job/settled":
            registry = host._sessions[slow].job_registry
            job = registry.register_job(kind="bash", label="service", lifetime="runtime")
            registry.settle(job.job_id, status="completed", cause="producer", exit_code=0)
        slow_fd = log._handle.fileno()
        fsync = session_log._timed_fsync

        def slow_fsync(fd):
            if fd == slow_fd and not flush_threads and log.events[-1]["type"] == checkpoint:
                flush_threads.append(threading.get_ident())
                loop.call_soon_threadsafe(entered.set)
                if flush_threads[0] != loop_thread:
                    assert release.wait(10), "independent session did not finish during fsync"
            fsync(fd)

        monkeypatch.setattr(session_log, "_timed_fsync", slow_fsync)
        first = asyncio.create_task(prompt(slow, "slow-turn"))
        await asyncio.wait_for(entered.wait(), 8)
        assert flush_threads != [loop_thread], "session fsync ran on the ACP event loop"
        if checkpoint == "user/message":
            # A retry must not receive a durable acceptance receipt while the
            # input is only in the writer's in-memory history.
            assert not log.has_committed_input("slow-turn")
            with pytest.raises(RequestError) as busy:
                await asyncio.wait_for(prompt(slow, "slow-turn"), 3)
            assert busy.value.data["code"] == "SESSION_BUSY"
        second = await asyncio.wait_for(prompt(independent, "second-turn"), 8)
        assert second["stopReason"] == "end_turn"
        assert any(item["sessionId"] == independent and
                   item["update"]["sessionUpdate"] == "agent_message_chunk" for item in updates)
        assert not first.done()
        release.set()
        assert (await asyncio.wait_for(first, 8))["stopReason"] == "end_turn"
        assert log.has_committed_input("slow-turn")
        assert [event["seq"] for event in log.events] == list(range(len(log.events)))
        assert log.replay().messages[-1].content == "generated-answer"
    finally:
        release.set()
        if first is not None:
            await asyncio.gather(first, return_exceptions=True)
        await host.aclose()
        await client.close()
        await server.close()
        client_writer.close()
        agent_writer.close()
        await asyncio.gather(client_writer.wait_closed(), agent_writer.wait_closed())


@pytest.mark.asyncio
async def test_recovered_id_created_by_older_agent_resumes_from_legacy_directory(tmp_path, monkeypatch):
    import box_agent.acp as acp

    session_id = "desktop-recovery-90eb2590-5c6f-473c-9178-5caf9f6bd821"
    profile = tmp_path / "profile"
    workspace = profile / "workspace"
    workspace.mkdir(parents=True)
    monkeypatch.setenv("BOX_AGENT_HOME", str(profile))
    old = adapter(workspace, CaptureLLM())
    try:
        with monkeypatch.context() as legacy:
            legacy.setattr(acp, "_session_storage_root", lambda _: profile / "sessions")
            import base64
            from acp.schema import NewSessionRequest

            handle = "acp-v1-" + base64.urlsafe_b64encode(session_id.encode()).decode().rstrip("=")
            created = await old._new_session(
                NewSessionRequest(cwd=str(workspace), mcp_servers=[]), session_id, handle,
            )
            await old.prompt(**acp_params(request(created, "old runtime context", "previous")))
            path = old._sessions[created.sessionId].agent.session_log.path
    finally:
        await old.aclose()

    llm = CaptureLLM()
    current = adapter(workspace, llm)
    try:
        await current.resume_session(str(workspace), created.sessionId)
        assert current._sessions[created.sessionId].agent.session_log.path == path
        await current.prompt(**acp_params(request(created, "new message", "next")))
        assert len(llm.requests) == 1
        assert "old runtime context" in repr(llm.requests[0])
        assert not (profile / "recovered-sessions").exists()
    finally:
        await current.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["sharing", "lock_access", "log_read", "log_write"])
async def test_resume_storage_failure_allows_text_in_a_separate_session(tmp_path, monkeypatch, failure):
    profile = tmp_path / "profile"
    workspace = profile / "workspace"
    workspace.mkdir(parents=True)
    monkeypatch.setenv("BOX_AGENT_HOME", str(profile))
    source = adapter(workspace, CaptureLLM())
    try:
        original = await source.new_session(cwd=str(workspace))
        await source.prompt(**acp_params(request(original, "prior request", "previous-turn")))
        original_path = source._sessions[original.sessionId].agent.session_log.path
        original_bytes = original_path.read_bytes()
        task_record = workspace / ".box-agent/task-registry/tasks" / f"{original.sessionId}.json"
        task_bytes = task_record.read_bytes()
    finally:
        await source.aclose()

    llm = CaptureLLM()
    host = adapter(workspace, llm)
    open_projection = SessionLog.open_with_projection
    flush = SessionLog.flush

    def open_log(root, **options):
        if options["session_id"] == original.sessionId:
            if failure in {"sharing", "lock_access"}:
                error = PermissionError(errno.EACCES, "open failed", str(original_path.with_name(".writer.lock")))
                error.winerror = 32 if failure == "sharing" else 5
                if failure == "sharing":
                    raise SessionLogInUseError("busy") from error
                raise error
            if failure == "log_read":
                raise PermissionError(errno.EACCES, "read failed", str(original_path))
        return open_projection(root, **options)

    def flush_log(log):
        if log.path == original_path and failure == "log_write":
            raise SessionLogDurabilityError("fsync failed") from OSError(errno.ENOSPC, "disk full")
        return flush(log)

    monkeypatch.setattr(SessionLog, "open_with_projection", staticmethod(open_log))
    monkeypatch.setattr(SessionLog, "flush", flush_log)
    try:
        with pytest.raises(RequestError) as caught:
            await host.resume_session(cwd=str(workspace), session_id=original.sessionId)
        assert caught.value.code == -32012
        data = caught.value.data
        if failure == "sharing":
            assert data == {"code": "SESSION_BUSY", "resource": "writer_lock", "winerror": 32}
        else:
            assert data["code"] == "SESSION_STORAGE_UNAVAILABLE"
            assert data["operation"] == ("restore" if failure == "log_write" else "open")
        if failure == "lock_access":
            assert (data["reason"], data["resource"], data["winerror"]) == ("access_denied", "writer_lock", 5)
        assert llm.requests == []

        unchanged_since_failure = original_path.read_bytes()
        assert unchanged_since_failure.startswith(original_bytes)
        replacement = await host.new_session(cwd=str(workspace), recoverSessionStorage=True)
        replacement_id = replacement.sessionId
        prompt = request(replacement, "new request", "next-turn")
        prompt.field_meta["session_continuation"] = {
            "schema_version": "officev3-session-continuation/v1",
            "product_session_id": replacement_id,
            "messages": [{"role": "user", "content": "prior request"}],
        }
        response = await host.prompt(**acp_params(prompt))
        assert response.stopReason == "end_turn"
        assert len(llm.requests) == 1
        assert "prior request" in repr(llm.requests[0])
        assert "new request" in repr(llm.requests[0])
        assert "artifacts and outcomes before repeating earlier actions" in repr(llm.requests[0])
        assert original_path.read_bytes() == unchanged_since_failure
        assert task_record.read_bytes() == task_bytes
        assert task_record.with_name(f"{replacement_id}.json").exists()
        path = host._sessions[replacement.sessionId].agent.session_log.path
        assert path.is_relative_to(profile / "recovered-sessions")
        await host.resume_session(cwd=str(workspace), session_id=replacement.sessionId)
        assert host._sessions[replacement.sessionId].agent.session_log.path == path
        assert len(llm.requests) == 1
    finally:
        await host.aclose()


@pytest.mark.asyncio
async def test_prompt_write_failure_has_a_terminal_storage_result_without_replaying(tmp_path, monkeypatch):
    llm = CaptureLLM()
    host = adapter(tmp_path, llm)
    try:
        session = await host.new_session(cwd=str(tmp_path))
        log = host._sessions[session.sessionId].agent.session_log
        append = log.append

        def write(event_type, *args, **kwargs):
            if event_type == "turn/end":
                log._failed = True
                raise SessionLogDurabilityError("write failed") from OSError(errno.ENOSPC, "disk full")
            return append(event_type, *args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(log, "append", write)
            with pytest.raises(RequestError) as caught:
                await host.prompt(**acp_params(request(session, "user request", "current")))
        assert caught.value.data["code"] == "SESSION_STORAGE_UNAVAILABLE"
        assert caught.value.data["operation"] == "prompt"
        assert len(llm.requests) == 1
        assert not host._sessions[session.sessionId]._prompt_in_progress
    finally:
        await host.aclose()


@pytest.mark.asyncio
async def test_denied_scratch_keeps_tools_running_and_acp_serving(tmp_path, monkeypatch):
    from acp.agent.connection import AgentSideConnection
    from acp.connection import Connection
    from box_agent.acp.stdio_compat import StdioTransport
    from box_agent.tools import skill_scratch

    class ScratchLLM(CaptureLLM):
        request_scratch = False

        async def generate_stream(self, messages, tools=None, **kwargs):
            if self.request_scratch:
                self.request_scratch = False
                self.requests.append(deepcopy(messages))
                yield StreamEvent(type="finish", finish_reason="tool_calls", tool_calls=[
                    ToolCall(
                        id="scratch-tool", type="function",
                        function=FunctionCall(name="bash", arguments={"command": "echo scratch-$((1+1))"}),
                    ),
                ])
            else:
                async for event in super().generate_stream(messages, tools, **kwargs):
                    yield event

    profile = tmp_path / "profile"
    workspace = profile / "workspace"
    workspace.mkdir(parents=True)
    monkeypatch.setenv("BOX_AGENT_HOME", str(profile))
    loop = asyncio.get_running_loop()
    loop_thread = threading.get_ident()
    started = asyncio.Event()
    release = threading.Event()
    attempts = []

    def deny_scratch(root, relative_path):
        attempts.append(root / relative_path)
        if threading.get_ident() != loop_thread:
            loop.call_soon_threadsafe(started.set)
            assert release.wait(10), "scratch preparation was not released"
        fail_at(root / relative_path)

    monkeypatch.setattr(skill_scratch, "_prepare_real_directory_chain", deny_scratch)
    llm = ScratchLLM()
    host = adapter(workspace, llm)
    local, remote = socket.socketpair()
    client_reader, client_writer = await asyncio.open_connection(sock=local)
    agent_reader, agent_writer = await asyncio.open_connection(sock=remote)
    server = AgentSideConnection(host, StdioTransport(agent_reader, agent_writer))
    host._conn = server

    async def on_message(method, params, notification):
        pass

    client = Connection(on_message, StdioTransport(client_reader, client_writer))

    async def new_session(name):
        result = await client.send_request("session/new", {
            "cwd": str(workspace), "mcpServers": [], "_meta": {},
        })
        return result["sessionId"]

    async def prompt(session_id, turn_id):
        response = await client.send_request("session/prompt", {
            "sessionId": session_id, "prompt": [{"type": "text", "text": turn_id}],
            "_meta": {"turnId": turn_id},
        })
        assert response["stopReason"] == "end_turn"

    failed_tool_turn = None
    try:
        await client.send_request("initialize", {"protocolVersion": 1, "clientCapabilities": {}})
        first = await asyncio.wait_for(new_session("first"), 5)
        await asyncio.wait_for(prompt(first, "plain-text"), 5)
        assert not attempts
        assert not (workspace / ".box-agent-scratch").exists()

        llm.request_scratch = True
        failed_tool_turn = asyncio.create_task(prompt(first, "try-scratch"))
        await asyncio.wait_for(started.wait(), 5)
        second = await asyncio.wait_for(new_session("second"), 5)
        await asyncio.wait_for(prompt(second, "independent-text"), 5)
        assert not failed_tool_turn.done()

        release.set()
        await asyncio.wait_for(failed_tool_turn, 5)
        # Non-fatal: the command still ran and the model is not told about scratch.
        assert "scratch-2" in repr(llm.requests[-1])
        assert "SKILL_SCRATCH_UNAVAILABLE" not in repr(llm.requests[-1])
        await asyncio.wait_for(prompt(first, "text-after-the-error"), 5)
        assert "text-after-the-error" in repr(llm.requests[-1])
        assert len(attempts) == 1
    finally:
        release.set()
        if failed_tool_turn is not None:
            await asyncio.gather(failed_tool_turn, return_exceptions=True)
        await host.aclose()
        await client.close()
        await server.close()
        client_writer.close()
        agent_writer.close()
        await asyncio.gather(client_writer.wait_closed(), agent_writer.wait_closed())


def fail_at(path: Path):
    raise PermissionError(errno.EACCES, "workspace denied", str(path))


@pytest.mark.asyncio
@pytest.mark.parametrize("host_restores", [True, False])
async def test_idle_sessions_release_writers_and_resume_in_the_original_workspace(tmp_path, monkeypatch, host_restores):
    monkeypatch.setenv("BOX_AGENT_HOME", str(tmp_path))
    work = tmp_path / "work"
    llm = CaptureLLM()
    host = adapter(work, llm)
    host._MAX_IDLE_SESSIONS = 2
    try:
        first = await host.new_session(str(work), idleSessionResume=host_restores)
        await host.prompt(**acp_params(request(first, "preserve this message", "initial")))
        store = host._sessions[first.session_id].agent.session_log
        for _ in range(8):
            await host.new_session(str(work), idleSessionResume=host_restores)
        await asyncio.gather(*tuple(host._retirements.values()))
        assert len(host._sessions) == 2
        assert store._handle.closed
        SessionLog.open(store.path.parent.parent, session_id=first.session_id, cwd=work).close()
        assert len(llm.requests) == 1
        if host_restores:
            # Keep the default model's budget without retaining host-owned restore parameters.
            assert first.session_id in host._dormant
            assert all(snapshot.params is None for snapshot in host._dormant.values())
            with pytest.raises(RequestError) as cold:
                await host.prompt(**acp_params(request(first, "follow-up", "followup")))
            assert cold.value.data["code"] == "SESSION_RESUME_REQUIRED"
            with pytest.raises(RequestError) as mismatch:
                await host.resume_session(str(tmp_path / "different"), first.session_id)
            assert mismatch.value.data["code"] == "SESSION_WORKSPACE_MISMATCH"
            await host.resume_session(str(work), first.session_id, idleSessionResume=True)
        answer = await host.prompt(**acp_params(request(first, "follow-up", "followup")))
        assert answer.stop_reason == "end_turn" and len(llm.requests) == 2
        assert "preserve this message" in repr(llm.requests[-1])
        assert host._sessions[first.session_id].agent.session_log.path == store.path
        await host.close_session(first.session_id)
        await host.close_session(first.session_id)
        assert first.session_id not in host._sessions and first.session_id not in host._dormant
        assert store.path.is_file()
    finally:
        await host.aclose()


@pytest.mark.asyncio
async def test_device_events_survive_idle_session_retirement(tmp_path, monkeypatch):
    monkeypatch.setenv("BOX_AGENT_HOME", str(tmp_path))
    llm = CaptureLLM()
    host = adapter(tmp_path, llm)
    host._MAX_IDLE_SESSIONS = 1

    async def unexpected_device_request(method, params):
        pytest.fail(f"Unexpected outgoing device request: {method}")

    monkeypatch.setattr(host._conn, "ext_method", unexpected_device_request, raising=False)
    try:
        session = await host.new_session(str(tmp_path), device={"version": 1}, idleSessionResume=True)
        session_id = session.session_id
        state = host._sessions[session_id]
        broker = state.device_delegations
        target = {"operationId": "operation", "deviceId": "device", "sessionId": "child", "turnId": "child-turn"}
        broker.save({**target, "parentTurnId": "parent-turn", "seq": 0, "status": "running"})

        for _ in range(2):
            await host.new_session(str(tmp_path))
        await asyncio.gather(*tuple(host._retirements.values()))
        assert host._sessions[session_id] is state
        assert not broker.log._handle.closed

        event = {"version": 1, "sessionId": session_id, "event": {**target, "seq": 1, "status": "succeeded"}}
        assert await host.ext_method("device/event", event) == {"recorded": True}
        if state.device_wake_task is not None:
            await state.device_wake_task
        await host.new_session(str(tmp_path))
        await asyncio.gather(*tuple(host._retirements.values()))
        assert session_id not in host._sessions
        assert broker.log._handle.closed
        with pytest.raises(RequestError) as cold:
            await host.prompt(**acp_params(request(session, "unsubmitted", "next-turn")))
        assert cold.value.data["code"] == "SESSION_RESUME_REQUIRED"

        assert await host.ext_method("device/event", event) == {"recorded": True}
        reopened = host._sessions[session_id].device_delegations
        assert reopened.operations["operation"]["seq"] == 1
        assert not llm.requests
    finally:
        await host.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["builtin", "user"])
async def test_completed_ordinary_skill_sessions_release_their_writers(tmp_path, monkeypatch, source):
    from box_agent.tools.skill_loader import SkillLoader, SKILL_SLOT_SENTINEL

    monkeypatch.setenv("BOX_AGENT_HOME", str(tmp_path))
    directory = tmp_path / "skills" / "pptx"
    directory.mkdir(parents=True)
    (directory / "SKILL.md").write_text(
        "---\nname: pptx\ndescription: Create editable PowerPoint slide decks.\n"
        "keywords: [pptx, powerpoint, slide]\n---\n# Slides\nCreate editable slides.\n"
    )
    loader = SkillLoader([(directory.parent, source)])
    loader.discover_skills()
    llm = CaptureLLM()
    host = adapter(tmp_path / "workspace", llm)
    host._skill_loader = loader
    host._system_prompt = f"system\n{SKILL_SLOT_SENTINEL}"
    host._MAX_IDLE_SESSIONS = 2
    stores = []
    try:
        for index in range(4):
            session = await host.new_session(str(tmp_path / "workspace"))
            await host.prompt(**acp_params(request(session, "create a pptx slide deck", f"turn-{index}")))
            state = host._sessions[session.session_id]
            assert "pptx" in state.skill_selector.matched_skill_names
            stores.append(state.agent.session_log)
        for _ in range(4):
            await host.new_session(str(tmp_path / "workspace"))
        await asyncio.gather(*tuple(host._retirements.values()))
        assert len(host._sessions) == 2
        assert all(store._handle.closed for store in stores)
        await host.prompt(**acp_params(request(session, "continue the original slide deck", "continued")))
        assert len(llm.requests) == 5
        assert "create a pptx slide deck" in repr(llm.requests[-1])
    finally:
        await host.aclose()


@pytest.mark.asyncio
async def test_failed_idle_close_keeps_ownership_until_explicit_close_succeeds(tmp_path, monkeypatch):
    monkeypatch.setenv("BOX_AGENT_HOME", str(tmp_path))
    host = adapter(tmp_path, CaptureLLM())
    host._MAX_IDLE_SESSIONS = 1
    try:
        first = await host.new_session(str(tmp_path))
        store = host._sessions[first.session_id].agent.session_log
        handle = store._handle
        attempts = []

        class FailingClose:
            def __getattr__(self, name):
                return getattr(handle, name)

            def close(self):
                attempts.append(True)
                if len(attempts) == 1:
                    raise PermissionError(errno.EACCES, "temporary close failure")
                handle.close()

        monkeypatch.setattr(store, "_handle", FailingClose())
        await host.new_session(str(tmp_path))
        results = await asyncio.gather(*tuple(host._retirements.values()), return_exceptions=True)
        assert any(isinstance(result, RequestError) for result in results)
        assert not store._handle.closed
        with pytest.raises(SessionLogInUseError):
            SessionLog.open(store.path.parent.parent, session_id=first.session_id, cwd=tmp_path)
        peer = await host.new_session(str(tmp_path))
        await asyncio.gather(*tuple(host._retirements.values()))
        assert len(attempts) == 1
        assert len(host._sessions) == 2
        assert (await host.prompt(**acp_params(request(peer, "independent reply", "peer-turn")))).stop_reason == "end_turn"
        await host.close_session(first.session_id)
        assert len(attempts) == 2 and store._handle.closed
        assert first.session_id not in host._sessions
        SessionLog.open(store.path.parent.parent, session_id=first.session_id, cwd=tmp_path).close()
    finally:
        await host.aclose()


@pytest.mark.asyncio
async def test_prompt_error_confirms_writes_stopped_only_after_its_cleanup(tmp_path, monkeypatch):
    monkeypatch.setenv("BOX_AGENT_HOME", str(tmp_path))
    host = adapter(tmp_path, CaptureLLM())
    try:
        session = await host.new_session(str(tmp_path))

        async def rejected(*args):
            raise RequestError(-32099, "custom handler failure", {"code": "CUSTOM_FAILURE"})

        monkeypatch.setattr(host, "_prompt_for_session", rejected)
        with pytest.raises(RequestError) as error:
            await host.prompt(**acp_params(request(session, "rejected", "error-turn")))
        assert error.value.code == -32099
        assert error.value.data == {"code": "CUSTOM_FAILURE", "sessionWritesStopped": True}
        assert not host._sessions[session.session_id]._prompt_in_progress

        entered, release = asyncio.Event(), asyncio.Event()

        async def waiting(*args):
            entered.set()
            await release.wait()
            return await rejected()

        monkeypatch.setattr(host, "_prompt_for_session", waiting)
        active = asyncio.create_task(host.prompt(**acp_params(request(session, "running", "active-turn"))))
        await entered.wait()
        try:
            with pytest.raises(RequestError) as conflict:
                await host.prompt(**acp_params(request(session, "edit", "edit-turn", {
                    "target_turn_id": "active-turn", "expected_revision_id": "stale-revision",
                })))
            assert conflict.value.data["code"] == "HISTORY_REVISION_CONFLICT"
            assert "sessionWritesStopped" not in conflict.value.data
            assert not active.done()
        finally:
            release.set()
            await asyncio.gather(active, return_exceptions=True)
    finally:
        await host.aclose()


@pytest.mark.asyncio
async def test_slow_idle_close_times_out_only_the_retiring_handle(tmp_path, monkeypatch):
    monkeypatch.setenv("BOX_AGENT_HOME", str(tmp_path))
    host = adapter(tmp_path, CaptureLLM())
    host._MAX_IDLE_SESSIONS = 1
    entered, release = asyncio.Event(), asyncio.Event()
    pending = None
    try:
        old = await host.new_session(str(tmp_path), idleSessionResume=True)
        original = host._release_session

        async def slow_close(handle, state, **options):
            if handle == old.session_id:
                entered.set()
                await release.wait()
            await original(handle, state, **options)

        monkeypatch.setattr(host, "_release_session", slow_close)
        peer = await host.new_session(str(tmp_path))
        await asyncio.wait_for(entered.wait(), 5)
        pending = asyncio.create_task(host.prompt(**acp_params(request(old, "unsubmitted", "one"))))
        reply = await asyncio.wait_for(host.prompt(**acp_params(request(peer, "independent", "two"))), 3)
        assert reply.stop_reason == "end_turn" and not pending.done()
        with pytest.raises(RequestError) as busy:
            await asyncio.wait_for(pending, 7)
        assert busy.value.data["code"] == "SESSION_BUSY"
        assert not host._retirements[old.session_id].done()
    finally:
        release.set()
        if pending is not None:
            await asyncio.gather(pending, return_exceptions=True)
        await host.aclose()


@pytest.mark.asyncio
async def test_concurrent_history_loads_release_their_writers_after_replay(tmp_path, monkeypatch):
    monkeypatch.setenv("BOX_AGENT_HOME", str(tmp_path))
    host = adapter(tmp_path, CaptureLLM())
    host._MAX_IDLE_SESSIONS = 2
    try:
        handles = []
        for _ in range(12):
            session = await host.new_session(str(tmp_path))
            handles.append(session.session_id)
            await host.close_session(session.session_id)
        await asyncio.gather(*(host.load_session(str(tmp_path), handle) for handle in handles))
        await asyncio.gather(*tuple(host._retirements.values()))
        assert len(host._sessions) == 2
        assert set(host._sessions) | set(host._dormant) == set(handles)
    finally:
        await host.aclose()


@pytest.mark.asyncio
async def test_cancel_while_reopening_keeps_peer_responsive_and_connector_revoked(tmp_path, monkeypatch):
    monkeypatch.setenv("BOX_AGENT_HOME", str(tmp_path))
    llm = CaptureLLM()
    host = adapter(tmp_path, llm)
    host._MAX_IDLE_SESSIONS = 1
    entered, release = asyncio.Event(), asyncio.Event()
    pending = None
    try:
        first = await host.new_session(str(tmp_path), idleSessionResume=True,
                                       selectedConnectorIds=["files"])
        await host.prompt(**acp_params(request(first, "revoke access", "one")),
                          selectedConnectorIds=[], taskId="continued-task")
        peer = await host.new_session(str(tmp_path))
        await asyncio.gather(*tuple(host._retirements.values()))
        assert first.session_id in host._dormant
        original = host._new_session_with_binding

        async def gated_restore(params, **kwargs):
            if kwargs.get("stored_id") == first.session_id:
                entered.set()
                await release.wait()
            return await original(params, **kwargs)

        monkeypatch.setattr(host, "_new_session_with_binding", gated_restore)
        pending = asyncio.create_task(host.prompt(**acp_params(request(first, "cancelled text", "two"))))
        await asyncio.wait_for(entered.wait(), 5)
        await host.cancel(first.session_id)
        answer = await asyncio.wait_for(host.prompt(**acp_params(request(peer, "peer reply", "three"))), 5)
        assert answer.stop_reason == "end_turn"
        release.set()
        assert (await asyncio.wait_for(pending, 5)).stop_reason == "cancelled"
        assert len(llm.requests) == 2
        await asyncio.wait_for(asyncio.gather(*tuple(host._session_creation_tasks)), 5)
        state = host._sessions[first.session_id]
        assert state.selected_connector_ids == set() and state.current_task_id == "continued-task"
    finally:
        release.set()
        if pending is not None:
            await asyncio.gather(pending, return_exceptions=True)
        await host.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["retiring", "dormant"])
@pytest.mark.parametrize("target", ["old-turn", "new-turn"])
@pytest.mark.parametrize("cancel_path", ["user", "desktop", "cloud"])
async def test_targeted_cancel_only_stops_the_matching_reopening_turn(tmp_path, monkeypatch, phase, target, cancel_path):
    from unittest.mock import AsyncMock

    monkeypatch.setenv("BOX_AGENT_HOME", str(tmp_path))
    llm = CaptureLLM()
    host = adapter(tmp_path, llm)
    host._MAX_IDLE_SESSIONS = 1
    closing, close_release = asyncio.Event(), asyncio.Event()
    waking, wake_release = asyncio.Event(), asyncio.Event()
    pending = None
    try:
        if cancel_path == "desktop":
            await host.initialize(1, deviceDelegationReceiver={"version": 1})
        device = {}
        if cancel_path == "cloud":
            monkeypatch.setattr(host._conn, "ext_method", AsyncMock(), raising=False)
            device = {"device": {"version": 1}}
        first = await host.new_session(str(tmp_path), **device)
        await host.prompt(**acp_params(request(first, "initial input", "old-turn")))
        original_close = host._release_session

        async def gated_close(handle, state, **kwargs):
            if handle == first.session_id:
                closing.set()
                await close_release.wait()
            await original_close(handle, state, **kwargs)

        monkeypatch.setattr(host, "_release_session", gated_close)
        peer = await host.new_session(str(tmp_path))
        await asyncio.wait_for(closing.wait(), 5)
        if phase == "dormant":
            close_release.set()
            await asyncio.gather(*tuple(host._retirements.values()))
            assert first.session_id not in host._sessions
        original_bound = host._bound_session

        async def gated_bound(handle, **kwargs):
            if handle == first.session_id:
                waking.set()
                await wake_release.wait()
            return await original_bound(handle, **kwargs)

        monkeypatch.setattr(host, "_bound_session", gated_bound)
        pending = asyncio.create_task(host.prompt(**acp_params(request(first, "new input", "new-turn"))))
        await asyncio.wait_for(waking.wait(), 5)
        if cancel_path == "cloud":
            result = await host.ext_method("device/cancel_turn", {"sessionId": first.session_id, "turnId": target})
            assert result == {"accepted": target == "new-turn"}
        else:
            meta = {"cancelReason": "user"} if cancel_path == "user" else {}
            await host.cancel(first.session_id, turnId=target, **meta)
        assert (await host.prompt(**acp_params(request(peer, "peer input", "peer-turn")))).stop_reason == "end_turn"
        close_release.set()
        wake_release.set()
        response = await asyncio.wait_for(pending, 5)
        assert response.stop_reason == ("cancelled" if target == "new-turn" else "end_turn")
        assert len(llm.requests) == (2 if target == "new-turn" else 3)
        await asyncio.wait_for(asyncio.gather(*tuple(host._session_creation_tasks)), 5)
        assert not host._waking_prompts
    finally:
        close_release.set()
        wake_release.set()
        if pending is not None:
            await asyncio.gather(pending, return_exceptions=True)
        await host.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("fail_once", [False, True])
@pytest.mark.parametrize("implementation", ["async", "sync", "in-process"])
async def test_explicit_close_stops_only_owned_kernels_and_can_retry(tmp_path, monkeypatch, fail_once, implementation):
    from box_agent.tools.jupyter_tool import JupyterKernelSession, JupyterSandboxTool, InProcessKernelSession

    monkeypatch.setenv("BOX_AGENT_HOME", str(tmp_path))
    monkeypatch.setattr(JupyterSandboxTool, "_sessions", {})
    host = adapter(tmp_path, CaptureLLM())
    stopped = []

    class Manager:
        def __init__(self, name):
            self.name = name
            self.attempts = 0
            self.alive = True

        def shutdown_kernel(self, now=True):
            self.attempts += 1
            if fail_once and self.name == "first" and self.attempts == 1:
                raise OSError("kernel stop failed")
            self.alive = False
            stopped.append(self.name)

    class AsyncManager(Manager):
        async def _async_shutdown_kernel(self, now=True):
            self.shutdown_kernel(now)

    managers = {}

    def kernel(name):
        session = (InProcessKernelSession(name, tmp_path) if implementation == "in-process"
                   else JupyterKernelSession(name, tmp_path, object()))
        manager = managers[name] = (AsyncManager(name) if implementation == "async" else Manager(name))
        session._km = manager
        return session

    try:
        first = await host.new_session(str(tmp_path))
        peer = await host.new_session(str(tmp_path))
        state = host._sessions[first.session_id]
        tool = JupyterSandboxTool(workspace_dir=str(tmp_path), process_owner_id="owned")
        state.agent.tools["execute_code"] = tool
        kernels = JupyterSandboxTool._sessions
        kernels.update({"owned::a": kernel("first"), "owned::b": kernel("second"),
                        "other::a": kernel("peer")})
        first_kernel = kernels["owned::a"]
        store = state.agent.session_log
        if fail_once:
            with pytest.raises(OSError, match="kernel stop failed"):
                await host.close_session(first.session_id)
            assert host._sessions[first.session_id] is state
            assert not store._handle.closed and "owned::a" in kernels
            assert first_kernel._km is managers["first"] and managers["first"].alive
            assert (await host.prompt(**acp_params(request(peer, "still usable", "peer")))).stop_reason == "end_turn"
        await host.close_session(first.session_id)
        assert sorted(stopped) == ["first", "second"]
        assert list(kernels) == ["other::a"] and managers["peer"].attempts == 0
        assert managers["peer"].alive and not managers["first"].alive
        assert first_kernel._km is None
        assert store._handle.closed and first.session_id not in host._sessions
        await host.resume_session(str(tmp_path), first.session_id)
        assert not host._sessions[first.session_id].agent.tools.get("execute_code", tool).has_live_kernel
    finally:
        await host.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("implementation", ["sync", "in-process"])
async def test_slow_real_kernel_stop_leaves_another_conversation_responsive(tmp_path, monkeypatch, implementation):
    from box_agent.tools.jupyter_tool import JupyterKernelSession, JupyterSandboxTool, InProcessKernelSession

    monkeypatch.setenv("BOX_AGENT_HOME", str(tmp_path))
    monkeypatch.setattr(JupyterSandboxTool, "_sessions", {})
    host = adapter(tmp_path, CaptureLLM())
    entered, release = threading.Event(), threading.Event()
    closing = None

    class Manager:
        def shutdown_kernel(self, now=True):
            entered.set()
            assert release.wait(2), "another conversation did not finish during kernel shutdown"

    try:
        first = await host.new_session(str(tmp_path))
        peer = await host.new_session(str(tmp_path))
        tool = JupyterSandboxTool(workspace_dir=str(tmp_path), process_owner_id="slow-kernel")
        session = (InProcessKernelSession("a", tmp_path) if implementation == "in-process"
                   else JupyterKernelSession("a", tmp_path, object()))
        session._km = Manager()
        tool._sessions["slow-kernel::a"] = session
        host._sessions[first.session_id].agent.tools["execute_code"] = tool
        closing = asyncio.create_task(host.close_session(first.session_id))
        assert await asyncio.to_thread(entered.wait, 1)
        assert not closing.done()
        response = await asyncio.wait_for(host.prompt(**acp_params(request(peer, "peer reply", "peer"))), 1)
        assert response.stop_reason == "end_turn" and not closing.done()
        release.set()
        await asyncio.wait_for(closing, 3)
        assert not tool._sessions
    finally:
        release.set()
        if closing is not None:
            await asyncio.gather(closing, return_exceptions=True)
        await host.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("host_restores", [False, True])
@pytest.mark.parametrize("edited", [False, True])
async def test_reopening_preserves_only_effective_user_source_facts(tmp_path, monkeypatch, host_restores, edited):
    import base64
    from box_agent.schema import Message

    monkeypatch.setenv("BOX_AGENT_HOME", str(tmp_path))
    host = adapter(tmp_path, CaptureLLM())
    host._MAX_IDLE_SESSIONS = 1
    try:
        first = await host.new_session(str(tmp_path), idleSessionResume=host_restores)
        await host.prompt(**acp_params(request(first, "host-rendered input", "first")),
                          inputContext={"schemaVersion": 1, "userRequest": "Annual revenue is 120 million."})
        await host.prompt(**acp_params(request(first, "Discarded revenue is 999 million.", "second")))
        if edited:
            await host.prompt(**acp_params(request(first, "Keep the original revenue.", "replacement",
                                                   {"target_turn_id": "second", "expected_revision_id": "initial"})))
        state = host._sessions[first.session_id]
        await state.agent.aadd_user_message("synthetic-continuation")
        # Model compaction cannot replace the original user's provenance.
        state.agent.session_log.replace_surface(
            [Message(role="user", content="synthetic-summary")], turn=3, step=1,
        )
        await host.new_session(str(tmp_path), idleSessionResume=host_restores)
        await asyncio.gather(*tuple(host._retirements.values()))
        assert first.session_id not in host._sessions
        if host_restores:
            await host.resume_session(str(tmp_path), first.session_id, idleSessionResume=True)
        await host.prompt(**acp_params(request(first, "Continue with the original figures.", "followup")))
        state = host._sessions[first.session_id]
        assert "Annual revenue is 120 million." in state.source_text
        assert ("999 million" in state.source_text) is not edited
        assert "Continue with the original figures." in state.source_text
        assert all(text not in state.source_text for text in (
            "generated-answer", "host-rendered input", "synthetic-summary", "synthetic-continuation",
        ))
        bash = state.agent.tools["bash"]
        assert base64.b64decode(bash._subprocess_env["BOX_AGENT_SOURCE_TEXT_B64"]).decode() == state.source_text
    finally:
        await host.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["load_session", "resume_session"])
@pytest.mark.parametrize("accepted_first", [False, True])
async def test_refused_input_survives_restart_without_entering_restored_sources(tmp_path, monkeypatch, method, accepted_first):
    import base64
    from box_agent.memory import MemoryManager

    monkeypatch.setenv("BOX_AGENT_HOME", str(tmp_path))
    policy = {"keywords": ["blocked phrase"],
              "reply": {"zh": "本地拒答", "en": "Local refusal", "ja": "回答不可"}}
    accepted = "Remember that I prefer CSV reports." if accepted_first else ""
    llm = CaptureLLM()
    host = adapter(tmp_path, llm)
    try:
        await host.initialize(1, input_policy=policy)
        session = await host.new_session(str(tmp_path))
        if accepted:
            await host.prompt(**acp_params(request(session, accepted, "accepted")))
        calls = len(llm.requests)
        await host.prompt(**acp_params(request(session, "blocked phrase", "refused")))
        assert len(llm.requests) == calls
    finally:
        await host.aclose()

    restored = adapter(tmp_path, llm)
    updates = []

    async def update(session_id, update, **meta):
        updates.append(update.model_dump(by_alias=True, exclude_none=True))

    restored._conn.session_update = update
    try:
        await restored.initialize(1, input_policy=policy)
        meta = {"replayFromTurnId": "refused"} if method == "resume_session" else {}
        await getattr(restored, method)(str(tmp_path), session.session_id, **meta)
        assert len(llm.requests) == calls
        assert any(item.get("content", {}).get("text") == "blocked phrase" for item in updates)
        assert any(item.get("content", {}).get("text") == "本地拒答" for item in updates)
        state = restored._sessions[session.session_id]
        replay = state.agent.session_log.replay().messages
        refused = next(message for message in replay if message.input_facts and
                       message.input_facts["id"] == "refused")
        assert refused.content == "blocked phrase"
        assert refused.input_facts["policy"]["local_reply"] == "本地拒答"
        assert "blocked phrase" not in MemoryManager._build_transcript(replay)
        assert state.source_text == accepted
        env = state.agent.tools["bash"]._subprocess_env
        assert base64.b64decode(env.get("BOX_AGENT_SOURCE_TEXT_B64", "")).decode() == accepted
        await restored.prompt(session.session_id, [{"type": "text", "text": "Continue with the report."}], turnId="followup")
        assert len(llm.requests) == calls + 1
        assert "blocked phrase" not in str(llm.requests[-1])
    finally:
        await restored.aclose()


@pytest.mark.asyncio
async def test_real_kernel_close_failure_keeps_writer_and_peer_usable_over_acp(tmp_path, monkeypatch):
    from acp.agent.connection import AgentSideConnection
    from acp.connection import Connection
    from ipykernel.inprocess.manager import InProcessKernelManager
    from box_agent.acp.stdio_compat import StdioTransport
    from box_agent.tools.jupyter_tool import InProcessKernelSession, JupyterSandboxTool

    monkeypatch.setenv("BOX_AGENT_HOME", str(tmp_path))
    monkeypatch.setattr(JupyterSandboxTool, "_sessions", {})
    host = adapter(tmp_path, CaptureLLM())
    local, remote = socket.socketpair()
    reader, writer = await asyncio.open_connection(sock=local)
    server_reader, server_writer = await asyncio.open_connection(sock=remote)
    server = AgentSideConnection(host, StdioTransport(server_reader, server_writer), use_unstable_protocol=True)
    host._conn = server

    async def update(*args):
        pass

    client = Connection(update, StdioTransport(reader, writer))
    manager = InProcessKernelManager()
    manager.start_kernel()
    shutdown = manager.shutdown_kernel
    attempts = 0

    def fail_once():
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise OSError("kernel stop failed")
        shutdown()

    monkeypatch.setattr(manager, "shutdown_kernel", fail_once)
    try:
        await client.send_request("initialize", {"protocolVersion": 1, "clientCapabilities": {}})
        sessions = [await client.send_request("session/new", {
            "cwd": str(tmp_path), "mcpServers": [],
        }) for _ in range(2)]
        first, peer = [response["sessionId"] for response in sessions]
        state = host._sessions[first]
        store = state.agent.session_log
        kernel = InProcessKernelSession("a", tmp_path)
        kernel._km = manager
        kernel._kc = manager.client()
        kernel._kc.start_channels()
        tool = JupyterSandboxTool(workspace_dir=str(tmp_path), process_owner_id="real-kernel")
        tool._sessions["real-kernel::a"] = kernel
        state.agent.tools["execute_code"] = tool
        with pytest.raises(RequestError) as failure:
            await client.send_request("session/close", {"sessionId": first})
        assert failure.value.code == -32603
        assert host._sessions[first] is state and not store._handle.closed
        assert kernel._km is manager and manager.has_kernel and tool.has_live_kernel
        with pytest.raises(SessionLogInUseError):
            SessionLog.open(store.path.parent.parent, session_id=first, cwd=tmp_path)
        reply = await asyncio.wait_for(client.send_request("session/prompt", {
            "sessionId": peer, "prompt": [{"type": "text", "text": "peer continues"}],
        }), 3)
        assert reply["stopReason"] == "end_turn"
        await client.send_request("session/close", {"sessionId": first})
        assert attempts == 2 and not manager.has_kernel
        assert kernel._km is None and not tool.has_live_kernel
        assert first not in host._sessions and store._handle.closed
        SessionLog.open(store.path.parent.parent, session_id=first, cwd=tmp_path).close()
    finally:
        shutdown()
        await host.aclose()
        await client.close()
        await server.close()
        writer.close()
        server_writer.close()
        await asyncio.gather(writer.wait_closed(), server_writer.wait_closed(), return_exceptions=True)


@pytest.mark.asyncio
async def test_idle_retirement_keeps_stalled_prompt_and_peer_independent(tmp_path, monkeypatch):
    from acp.agent.connection import AgentSideConnection
    from acp.connection import Connection
    from box_agent.acp.stdio_compat import StdioTransport

    monkeypatch.setenv("BOX_AGENT_HOME", str(tmp_path))
    entered, release = asyncio.Event(), asyncio.Event()

    class GatedLLM(CaptureLLM):
        async def generate_stream(self, messages, tools=None, **kwargs):
            if any("hold open" in str(message.content) for message in messages):
                entered.set()
                await release.wait()
            async for event in super().generate_stream(messages, tools, **kwargs):
                yield event

    host = adapter(tmp_path, GatedLLM())
    host._MAX_IDLE_SESSIONS = 1
    local, remote = socket.socketpair()
    cr, cw = await asyncio.open_connection(sock=local)
    ar, aw = await asyncio.open_connection(sock=remote)
    server = AgentSideConnection(host, StdioTransport(ar, aw), use_unstable_protocol=True)
    host._conn = server

    async def updates(method, params, notification):
        pass

    client = Connection(updates, StdioTransport(cr, cw))
    async def bind():
        result = await client.send_request("session/new", {"cwd": str(tmp_path), "mcpServers": [],
                                           "_meta": {"idleSessionResume": True}})
        return result["sessionId"]

    async def prompt(handle, text):
        return await client.send_request("session/prompt", {"sessionId": handle, "prompt": [{"type":"text","text":text}]})

    held = None
    try:
        info = await client.send_request("initialize", {"protocolVersion": 1, "clientCapabilities": {}})
        assert info["agentCapabilities"]["sessionCapabilities"]["close"] == {}
        first = await bind()
        held = asyncio.create_task(prompt(first, "hold open"))
        await asyncio.wait_for(entered.wait(), 5)
        with pytest.raises(RequestError) as busy:
            await client.send_request("session/close", {"sessionId": first})
        assert busy.value.data["code"] == "SESSION_BUSY"
        old = await bind()
        peer = await bind()
        assert (await asyncio.wait_for(prompt(peer, "independent"), 5))["stopReason"] == "end_turn"
        assert not held.done()
        with pytest.raises(RequestError) as cold:
            await prompt(old, "rejected before dispatch")
        assert cold.value.data["code"] == "SESSION_RESUME_REQUIRED"
        release.set()
        assert (await asyncio.wait_for(held, 5))["stopReason"] == "end_turn"
    finally:
        release.set()
        if held is not None:
            await asyncio.gather(held, return_exceptions=True)
        await host.aclose()
        await client.close()
        await server.close()
        cw.close()
        aw.close()
        await asyncio.gather(cw.wait_closed(), aw.wait_closed())
