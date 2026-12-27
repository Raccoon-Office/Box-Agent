"""ACP preparation and finalization share the same cancellation owner as tools."""

import asyncio
import base64
import json
import threading

import httpx
import pytest
from acp import PromptResponse

from box_agent.tools.base import Tool, ToolResult, current_tool_run_control
from box_agent.tools.image_inspection_tool import ImageInspectionTool
from tests.test_acp_history_edit import CaptureLLM, adapter


async def _prompt(host, session, text, turn, **meta):
    return await host.prompt(session.session_id, [{"type": "text", "text": text}], turnId=turn, **meta)


@pytest.mark.asyncio
async def test_followup_waits_for_cancelled_task_record_before_reusing_task_id(tmp_path, monkeypatch):
    from box_agent import acp

    monkeypatch.setenv("BOX_AGENT_HOME", str(tmp_path))
    host = adapter(tmp_path, CaptureLLM())
    monkeypatch.setattr(host, "_CANCEL_REPLY_GRACE_SECONDS", 0.05)
    entered, release = threading.Event(), threading.Event()
    finish = acp.finish_task

    def delayed_finish(workspace, context, *, execution_status):
        if context.turn_id == "old":
            entered.set()
            release.wait(5)
        return finish(workspace, context, execution_status=execution_status)

    monkeypatch.setattr(acp, "finish_task", delayed_finish)
    try:
        session = await host.new_session(str(tmp_path))
        first = asyncio.create_task(_prompt(host, session, "first", "old", taskId="same"))
        assert await asyncio.to_thread(entered.wait, 3)
        await host.cancel(session.session_id, cancelReason="user", turnId="old")
        cancelled = await asyncio.wait_for(first, 2)
        assert cancelled.stop_reason == "cancelled" and cancelled.field_meta["cleanup_pending"]
        following = asyncio.create_task(_prompt(host, session, "continue", "new", taskId="same"))
        assert not (await asyncio.wait({following}, timeout=0.1))[0]
        record, = (tmp_path / ".box-agent/task-registry/tasks").glob("*.json")
        assert json.loads(record.read_text())["current_turn_id"] == "old"
        release.set()
        assert (await asyncio.wait_for(following, 3)).stop_reason == "end_turn"
        final = json.loads(record.read_text())
        assert (final["current_turn_id"], final["execution_status"]) == ("new", "completed")
    finally:
        release.set()
        await host.aclose()


@pytest.mark.asyncio
async def test_shutdown_settles_running_task_before_closing_session(tmp_path, monkeypatch):
    monkeypatch.setenv("BOX_AGENT_HOME", str(tmp_path))
    host = adapter(tmp_path, CaptureLLM())
    entered = asyncio.Event()

    async def running_turn(*args, **kwargs):
        entered.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(host, "_run_turn", running_turn)
    session = await host.new_session(str(tmp_path), session_id="disconnect")
    pending = asyncio.create_task(_prompt(host, session, "work", "active"))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        record, = (tmp_path / ".box-agent/task-registry/tasks").glob("*.json")
        assert json.loads(record.read_text())["execution_status"] == "running"
    finally:
        await host.aclose()
    response = await asyncio.wait_for(pending, 2)
    assert json.loads(record.read_text())["execution_status"] == "cancelled"
    assert response.stop_reason == response.field_meta["runStatus"] == "cancelled"
    assert response.field_meta["completed"] is False


@pytest.mark.asyncio
async def test_stopping_preparatory_image_http_closes_request_and_keeps_both_chats_usable(tmp_path, monkeypatch):
    monkeypatch.setenv("BOX_AGENT_HOME", str(tmp_path))
    entered, disconnected = asyncio.Event(), asyncio.Event()
    seen_controls = []

    async def stalled_http(reader, writer):
        try:
            await reader.readuntil(b"\r\n\r\n")
            entered.set()
            assert await reader.read() == b""
            disconnected.set()
        finally:
            writer.close()
            await writer.wait_closed()

    server = await asyncio.start_server(stalled_http, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]

    class Vision:
        async def generate(self, messages, tools=None, **kwargs):
            seen_controls.append(current_tool_run_control())
            async with httpx.AsyncClient(timeout=None, trust_env=False) as client:
                await client.get(f"http://127.0.0.1:{port}/vision")
            raise AssertionError("The stalled server must not produce an image result")

    image = tmp_path / "image.png"
    image.write_bytes(base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/p9sAAAAASUVORK5CYII="
    ))
    llm = CaptureLLM()
    host = adapter(tmp_path, llm)
    running = None
    try:
        a = await host.new_session(str(tmp_path), session_id="a")
        b = await host.new_session(str(tmp_path), session_id="b")
        state = host._sessions[a.session_id]
        state.agent.tools["inspect_images"] = ImageInspectionTool(Vision(), workspace_dir=str(tmp_path))
        running = asyncio.create_task(_prompt(host, a, "read image", "a-old", imageAttachmentPaths=[str(image)]))
        await asyncio.wait_for(entered.wait(), 5)
        assert not state.run_handle.is_active, "The HTTP request is before the model/tool loop"
        control = state._prompt_control
        assert seen_controls == [control]
        await host.cancel(a.session_id, cancelReason="user", turnId="a-old")
        assert (await _prompt(host, b, "peer", "b-1")).stop_reason == "end_turn"
        stopped = await asyncio.wait_for(running, 4)
        assert stopped.stop_reason == "cancelled"
        await asyncio.wait_for(disconnected.wait(), 2)
        assert len(llm.requests) == 1, "A's stopped preparation must not call the main provider"
        assert (await _prompt(host, a, "continue", "a-new")).stop_reason == "end_turn"
        assert control.cancelled
        assert host._sessions[a.session_id]._prompt_control is not control
    finally:
        if running is not None and not running.done():
            running.cancel()
        if running is not None:
            await asyncio.gather(running, return_exceptions=True)
        server.close()
        await server.wait_closed()
        await host.aclose()


@pytest.mark.asyncio
async def test_stopping_preparatory_permission_wait_dismisses_only_that_prompt(tmp_path, monkeypatch):
    monkeypatch.setenv("BOX_AGENT_HOME", str(tmp_path))
    entered, exited = asyncio.Event(), asyncio.Event()

    class NeedsPermission(Tool):
        name = "inspect_images"
        description = "An image preparation tool requiring host permission."
        parameters = {"type": "object", "properties": {
            "image_paths": {"type": "array", "items": {"type": "string"}},
            "instruction": {"type": "string"},
        }}

        async def execute(self, **kwargs):
            return ToolResult(success=False, error="permission needed", permission_request={
                "scope": "filesystem", "requested_scope": "user_home", "reason": "read image",
            })

    async def permission(**kwargs):
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            exited.set()

    llm = CaptureLLM()
    host = adapter(tmp_path, llm)
    host._conn.request_permission = permission
    running = None
    try:
        a = await host.new_session(str(tmp_path), session_id="permission-a")
        b = await host.new_session(str(tmp_path), session_id="permission-b")
        state = host._sessions[a.session_id]
        state.agent.tools["inspect_images"] = NeedsPermission()
        running = asyncio.create_task(_prompt(host, a, "read image", "a-old", imageAttachmentPaths=["image.png"]))
        await asyncio.wait_for(entered.wait(), 5)
        assert not state.run_handle.is_active
        await host.cancel(a.session_id, cancelReason="user", turnId="a-old")
        assert (await asyncio.wait_for(running, 3)).stop_reason == "cancelled"
        assert exited.is_set()
        assert not llm.requests
        assert (await _prompt(host, b, "peer", "b-1")).stop_reason == "end_turn"
        assert (await _prompt(host, a, "continue", "a-new")).stop_reason == "end_turn"
    finally:
        if running is not None and not running.done():
            running.cancel()
        if running is not None:
            await asyncio.gather(running, return_exceptions=True)
        await host.aclose()


@pytest.mark.asyncio
async def test_stopping_postprocessing_uses_the_same_prompt_owner(tmp_path, monkeypatch):
    monkeypatch.setenv("BOX_AGENT_HOME", str(tmp_path))
    entered, exited = asyncio.Event(), asyncio.Event()
    host = adapter(tmp_path, CaptureLLM())
    original = host._prompt_for_session

    async def slow_finalization(params, session_id, state, turn_id, context, prepared_input):
        response = await original(params, session_id, state, turn_id, context, prepared_input)
        if turn_id == "old":
            assert current_tool_run_control() is state._prompt_control is state.run_handle._control
            assert not state.run_handle.is_active
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                exited.set()
        return response

    monkeypatch.setattr(host, "_prompt_for_session", slow_finalization)
    running = None
    try:
        a = await host.new_session(str(tmp_path), session_id="post-a")
        running = asyncio.create_task(_prompt(host, a, "first", "old"))
        await asyncio.wait_for(entered.wait(), 5)
        await host.cancel(a.session_id, cancelReason="user", turnId="old")
        assert (await asyncio.wait_for(running, 3)).stop_reason == "cancelled"
        assert exited.is_set()
        record, = (tmp_path / ".box-agent/task-registry/tasks").glob("*.json")
        assert json.loads(record.read_text())["execution_status"] == "cancelled"
        assert (await _prompt(host, a, "continue", "new")).stop_reason == "end_turn"
    finally:
        if running is not None and not running.done():
            running.cancel()
        if running is not None:
            await asyncio.gather(running, return_exceptions=True)
        await host.aclose()


@pytest.mark.asyncio
async def test_slow_preparation_cleanup_precedes_runtime_replacement(tmp_path, monkeypatch):
    monkeypatch.setenv("BOX_AGENT_HOME", str(tmp_path))
    entered, stopping, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    host = adapter(tmp_path, CaptureLLM())
    original = host._prompt_for_session
    old_controls = []

    async def slow_preparation(params, session_id, state, turn_id, context, prepared_input):
        if turn_id == "old":
            old_controls.append(current_tool_run_control())
            entered.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                stopping.set()
                await release.wait()
                assert current_tool_run_control() is old_controls[0]
                assert current_tool_run_control().cancelled
                # Retirement intentionally rejects an old continuation's writes.
                # This is expected request cancellation, not failed OS cleanup.
                state.agent.session_log.append("session/end-seed", {})
                return PromptResponse(stop_reason="cancelled")
        return await original(params, session_id, state, turn_id, context, prepared_input)

    monkeypatch.setattr(host, "_prompt_for_session", slow_preparation)
    running = None
    try:
        a = await host.new_session(str(tmp_path), session_id="slow-a")
        b = await host.new_session(str(tmp_path), session_id="slow-b")
        old_state = host._sessions[a.session_id]
        running = asyncio.create_task(_prompt(host, a, "first", "old"))
        await asyncio.wait_for(entered.wait(), 5)
        await host.cancel(a.session_id, cancelReason="user", turnId="old")
        await asyncio.wait_for(stopping.wait(), 2)
        assert old_controls[0].has_pending_cleanup
        assert (await _prompt(host, b, "peer while A cleans", "peer")).stop_reason == "end_turn"
        following = asyncio.create_task(_prompt(host, a, "continue", "new"))
        assert not (await asyncio.wait({following}, timeout=0.05))[0]
        release.set()
        assert (await asyncio.wait_for(running, 3)).stop_reason == "cancelled"
        assert (await asyncio.wait_for(following, 3)).stop_reason == "end_turn"
        assert host._sessions[a.session_id] is not old_state
        await asyncio.wait_for(asyncio.gather(*tuple(host._cancelled_session_cleanup)), 3)
        assert old_controls[0].cleanup_confirmed
    finally:
        release.set()
        if running is not None:
            await asyncio.gather(running, return_exceptions=True)
        await host.aclose()


@pytest.mark.asyncio
async def test_cancel_while_finishing_persists_cancelled_without_followup(tmp_path, monkeypatch):
    from box_agent import acp

    monkeypatch.setenv("BOX_AGENT_HOME", str(tmp_path))
    host = adapter(tmp_path, CaptureLLM())
    entered, release = threading.Event(), threading.Event()
    finish = acp.finish_task

    def delayed_finish(workspace, context, *, execution_status):
        if context.turn_id == "stopping" and execution_status == "completed":
            entered.set()
            release.wait(5)
        return finish(workspace, context, execution_status=execution_status)

    monkeypatch.setattr(acp, "finish_task", delayed_finish)
    try:
        session = await host.new_session(str(tmp_path))
        pending = asyncio.create_task(_prompt(host, session, "work", "stopping"))
        assert await asyncio.to_thread(entered.wait, 3)
        await host.cancel(session.session_id, cancelReason="user", turnId="stopping")
        release.set()
        response = await asyncio.wait_for(pending, 3)
        assert response.stop_reason == response.field_meta["runStatus"] == "cancelled"
        assert response.field_meta["completed"] is False
        record, = (tmp_path / ".box-agent/task-registry/tasks").glob("*.json")
        assert json.loads(record.read_text())["execution_status"] == "cancelled"
    finally:
        release.set()
        await host.aclose()
