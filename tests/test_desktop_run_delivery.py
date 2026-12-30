"""Public desktop adapter paths exercise bounded shared delivery."""

from tests.acp_helpers import acp_params, initialize_display_host
from acp.schema import RequestPermissionRequest, SessionNotification
import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

import box_agent.acp as acp_module
import box_agent.composition as composition
from box_agent.agent_service import AgentService
from box_agent.api import RunDeliveryOptions
from box_agent.config import Config, LLMConfig, AgentConfig, ToolsConfig
from box_agent.events import ContentEvent, DoneEvent, ProgressEvent, StopReason
from box_agent.run_events import EventTooLargeError
from tests.test_acp import DoneLLM, DummyConn


async def make_adapter(tmp_path, monkeypatch, kernel, conn, **limits):
    monkeypatch.delenv("BOX_AGENT_HOME", raising=False)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    class SmallService(AgentService):
        async def start(self, *args, **kwargs):
            return await super().start(*args, **kwargs, delivery_options=RunDeliveryOptions(**limits))

    monkeypatch.setattr(acp_module, "AgentService", SmallService)
    monkeypatch.setattr(composition, "AgentLoopKernel", kernel)
    config = Config(
        llm=LLMConfig(api_key="test"),
        agent=AgentConfig(workspace_dir=str(tmp_path), enable_memory=False,
                          enable_memory_extraction=False, memory_maintainer_enabled=False),
        tools=ToolsConfig(enable_file_tools=False, enable_bash=False, enable_todo=False,
                          enable_sub_agent=False, enable_mcp=False,
                          enable_skills=False),
    )
    adapter = acp_module.BoxACPAgent(conn, config, DoneLLM(), [], "system")
    await initialize_display_host(adapter)
    session = await adapter.new_session(**acp_params(SimpleNamespace(cwd=str(tmp_path), field_meta={"session_mode": "general"})))
    request = SimpleNamespace(sessionId=session.sessionId, prompt=[{"text": "hello"}])
    return adapter, request


class BurstKernel:
    def __init__(self, **kwargs):
        self.args = kwargs

    async def run(self):
        for index in range(40):
            yield ContentEvent(content=f"piece-{index}")
        yield DoneEvent(stop_reason=StopReason.END_TURN, final_content="done")


@pytest.mark.asyncio
async def test_slow_acp_send_preserves_all_events_with_small_buffer(tmp_path, monkeypatch):
    class SlowConn(DummyConn):
        async def session_update(self, session_id, update, **meta):
            payload = SessionNotification(session_id=session_id, update=update, field_meta=meta or None)
            await asyncio.sleep(0)
            await super().session_update(**acp_params(payload))

    conn = SlowConn()
    adapter, request = await make_adapter(tmp_path, monkeypatch, BurstKernel, conn, max_events=2)
    try:
        response = await asyncio.wait_for(adapter.prompt(**acp_params(request)), 5)
        assert response.stopReason == "end_turn"
        texts = [p.update.content.text for p in conn.updates
                 if getattr(p.update, "sessionUpdate", "") == "agent_message_chunk"]
        assert texts == [f"piece-{i}" for i in range(40)]
        assert (await adapter._sessions[request.sessionId]._run_handle.result()).status == "completed"
    finally:
        await adapter.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [False, True])
async def test_acp_permission_reverse_request_settles_on_response_or_cancel(tmp_path, monkeypatch, cancel):
    from acp.schema import AllowedOutcome, RequestPermissionResponse

    asked, released, stopped = asyncio.Event(), asyncio.Event(), asyncio.Event()
    decisions = []

    class PermissionConn(DummyConn):
        async def request_permission(self, session_id, tool_call, options, **meta):
            request = RequestPermissionRequest(session_id=session_id, tool_call=tool_call, options=options, field_meta=meta or None)
            assert request.sessionId
            asked.set()
            try:
                await released.wait()
                return RequestPermissionResponse(outcome=AllowedOutcome(outcome="selected", optionId="approve"))
            finally:
                stopped.set()

    class PermissionKernel(BurstKernel):
        async def run(self):
            decision = await self.args["_services"].permission_gateway.negotiate({
                "scope": "safety", "requested_scope": "test", "reason": "test approval",
            })
            decisions.append(decision)
            yield DoneEvent(stop_reason=StopReason.CANCELLED if cancel else StopReason.END_TURN, final_content="")

    adapter, request = await make_adapter(tmp_path, monkeypatch, PermissionKernel, PermissionConn(), max_events=1)
    task = asyncio.create_task(adapter.prompt(**acp_params(request)))
    try:
        await asyncio.wait_for(asked.wait(), 5)
        if cancel:
            await adapter.cancel(**acp_params(SimpleNamespace(sessionId=request.sessionId)))
        else:
            released.set()
        response = await asyncio.wait_for(task, 5)
        assert decisions == [not cancel]
        assert stopped.is_set()
        assert response.stopReason == ("cancelled" if cancel else "end_turn")
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await adapter.aclose()


@pytest.mark.asyncio
async def test_acp_oversized_delivery_raises_instead_of_normal_completion(tmp_path, monkeypatch):
    class LargeKernel(BurstKernel):
        async def run(self):
            yield ContentEvent(content="x" * 2000)
            yield DoneEvent(stop_reason=StopReason.END_TURN, final_content="")

    adapter, request = await make_adapter(tmp_path, monkeypatch, LargeKernel, DummyConn(), max_bytes=512)
    try:
        with pytest.raises(EventTooLargeError):
            await asyncio.wait_for(adapter.prompt(**acp_params(request)), 5)
        handle = adapter._sessions[request.sessionId]._run_handle
        assert (await handle.result()).error["code"] == "RUN_EVENT_TOO_LARGE"
        assert not handle.is_active
    finally:
        await adapter.aclose()


@pytest.mark.asyncio
async def test_acp_cancel_wakes_producer_while_host_send_is_blocked(tmp_path, monkeypatch):
    sending, release = asyncio.Event(), asyncio.Event()

    class BlockedConn(DummyConn):
        async def session_update(self, session_id, update, **meta):
            payload = SessionNotification(session_id=session_id, update=update, field_meta=meta or None)
            if getattr(payload.update, "sessionUpdate", "") == "agent_message_chunk":
                sending.set()
                await release.wait()
            await super().session_update(**acp_params(payload))

    adapter, request = await make_adapter(tmp_path, monkeypatch, BurstKernel, BlockedConn(), max_events=1)
    task = asyncio.create_task(adapter.prompt(**acp_params(request)))
    try:
        await asyncio.wait_for(sending.wait(), 5)
        handle = adapter._sessions[request.sessionId]._run_handle
        await adapter.cancel(**acp_params(SimpleNamespace(sessionId=request.sessionId)))
        result = await asyncio.wait_for(handle.result(), 1)
        assert result.status == "cancelled"
        release.set()
        response = await asyncio.wait_for(task, 5)
        assert response.stop_reason == "cancelled"
        assert not handle.is_active
    finally:
        release.set()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await adapter.aclose()


@pytest.mark.asyncio
async def test_acp_display_progress_timeout_preserves_text_and_completion(tmp_path, monkeypatch):
    class ProgressKernel(BurstKernel):
        async def run(self):
            yield ProgressEvent(step=1, content="working")
            yield ContentEvent(content="answer")
            yield ProgressEvent(step=2, content="finishing")
            yield DoneEvent(stop_reason=StopReason.END_TURN, final_content="answer")

    attempts = []

    class BlockedProgress(DummyConn):
        async def session_update(self, session_id, update, **meta):
            raw = getattr(update, "raw_output", None)
            if isinstance(raw, dict) and raw.get("type") == "agent_progress":
                attempts.append(raw["step"])
                await asyncio.Event().wait()
            await super().session_update(session_id=session_id, update=update, **meta)

    conn = BlockedProgress()
    adapter, request = await make_adapter(tmp_path, monkeypatch, ProgressKernel, conn, max_events=1)
    monkeypatch.setattr(adapter, "_SESSION_UPDATE_TIMEOUT_SECONDS", 0.02)
    try:
        response = await asyncio.wait_for(adapter.prompt(**acp_params(request)), 5)
        assert response.stopReason == "end_turn"
        assert response.field_meta["completed"] is True
        assert attempts == [1]
        assert [event.update.content.text for event in conn.updates
                if event.update.session_update == "agent_message_chunk"] == ["answer"]
    finally:
        await adapter.aclose()


@pytest.mark.asyncio
async def test_acp_display_progress_resumes_after_cooldown(tmp_path, monkeypatch):
    class ProgressKernel(BurstKernel):
        async def run(self):
            yield ProgressEvent(step=1, content="stalled")
            yield ProgressEvent(step=2, content="skipped during cooldown")
            await asyncio.sleep(0.2)
            yield ProgressEvent(step=3, content="host recovered")
            yield DoneEvent(stop_reason=StopReason.END_TURN, final_content="answer")

    attempts = []

    class StallOnce(DummyConn):
        async def session_update(self, session_id, update, **meta):
            raw = getattr(update, "raw_output", None)
            if isinstance(raw, dict) and raw.get("type") == "agent_progress":
                attempts.append(raw["step"])
                if raw["step"] == 1:
                    await asyncio.Event().wait()
            await super().session_update(session_id=session_id, update=update, **meta)

    conn = StallOnce()
    adapter, request = await make_adapter(tmp_path, monkeypatch, ProgressKernel, conn, max_events=1)
    monkeypatch.setattr(adapter, "_SESSION_PROGRESS_TIMEOUT_SECONDS", 0.02)
    monkeypatch.setattr(adapter, "_SESSION_PROGRESS_RETRY_SECONDS", 0.1)
    try:
        response = await asyncio.wait_for(adapter.prompt(**acp_params(request)), 5)
        assert response.stopReason == "end_turn"
        assert attempts == [1, 3]
        delivered = [event.update.raw_output["step"] for event in conn.updates
                     if isinstance(getattr(event.update, "raw_output", None), dict)
                     and event.update.raw_output.get("type") == "agent_progress"]
        assert delivered == [3]
    finally:
        await adapter.aclose()


@pytest.mark.asyncio
async def test_best_effort_send_absorbs_any_write_error(tmp_path, monkeypatch):
    class BrokenConn(DummyConn):
        async def session_update(self, session_id, update, **meta):
            raise ConnectionError("simulated write failure")

    adapter, request = await make_adapter(tmp_path, monkeypatch, BurstKernel, BrokenConn())
    try:
        update = acp_module.update_tool_call("p", raw_output={"type": "agent_progress"})
        # Display-only: never raises, reports non-delivery so the caller backs off.
        assert await adapter._send(request.sessionId, "test-turn", update, best_effort=True) is False
        # Required updates still surface the failure.
        with pytest.raises(ConnectionError):
            await adapter._send(request.sessionId, "test-turn", update)
    finally:
        await adapter.aclose()


@pytest.mark.asyncio
async def test_acp_send_failure_does_not_return_normal_completion(tmp_path, monkeypatch):
    send_error = TimeoutError("simulated host send timeout")
    class FailedConn(DummyConn):
        async def session_update(self, session_id, update, **meta):
            payload = SessionNotification(session_id=session_id, update=update, field_meta=meta or None)
            if getattr(payload.update, "sessionUpdate", "") == "agent_message_chunk":
                raise send_error
            await super().session_update(**acp_params(payload))

    adapter, request = await make_adapter(tmp_path, monkeypatch, BurstKernel, FailedConn(), max_events=1)
    try:
        with pytest.raises(TimeoutError) as caught:
            await asyncio.wait_for(adapter.prompt(**acp_params(request)), 5)
        # Python 3.11 aliases asyncio.TimeoutError to the built-in class, so
        # _send wraps this error there; 3.10 propagates the original instance.
        if asyncio.TimeoutError is TimeoutError:
            assert caught.value.__cause__ is send_error
            assert str(caught.value).startswith("ACP session update timed out after ")
        else:
            assert caught.value is send_error
        assert not adapter._sessions[request.sessionId]._run_handle.is_active
    finally:
        await adapter.aclose()


@pytest.mark.asyncio
async def test_acp_blocked_send_times_out_and_stops_run(tmp_path, monkeypatch):
    send_cancelled = asyncio.Event()

    class BlockedConn(DummyConn):
        async def session_update(self, session_id, update, **meta):
            payload = SessionNotification(session_id=session_id, update=update, field_meta=meta or None)
            if getattr(payload.update, "sessionUpdate", "") == "agent_message_chunk":
                try:
                    await asyncio.Event().wait()
                finally:
                    send_cancelled.set()
            await super().session_update(**acp_params(payload))

    adapter, request = await make_adapter(tmp_path, monkeypatch, BurstKernel, BlockedConn(), max_events=1)
    monkeypatch.setattr(adapter, "_SESSION_UPDATE_SLOW_SECONDS", 0.01)
    monkeypatch.setattr(adapter, "_SESSION_UPDATE_TIMEOUT_SECONDS", 0.05)
    warnings = []
    monkeypatch.setattr(acp_module.log, "warn", lambda event, **kw: warnings.append(event))
    try:
        with pytest.raises(TimeoutError, match="ACP session update timed out after 0.05s"):
            await asyncio.wait_for(adapter.prompt(**acp_params(request)), 5)
        assert send_cancelled.is_set()
        assert [event for event in warnings if event.startswith("session/update_")] == [
            "session/update_slow", "session/update_timeout",
        ]
        assert not adapter._sessions[request.sessionId]._run_handle.is_active
    finally:
        await adapter.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("during_close", [False, True])
async def test_acp_reports_post_done_cleanup_failure_and_can_run_again(
    tmp_path, monkeypatch, during_close,
):
    cleanup_started = asyncio.Event()
    fail_next = True

    class CleanupKernel(BurstKernel):
        async def run(self):
            nonlocal fail_next
            if not fail_next:
                yield DoneEvent(stop_reason=StopReason.END_TURN, final_content="recovered")
                return
            fail_next = False
            try:
                yield DoneEvent(stop_reason=StopReason.END_TURN, final_content="answer")
            finally:
                cleanup_started.set()
                try:
                    if during_close:
                        await asyncio.Event().wait()
                finally:
                    raise RuntimeError("post-Done cleanup failed")

    adapter, request = await make_adapter(tmp_path, monkeypatch, CleanupKernel, DummyConn())
    try:
        response = await asyncio.wait_for(adapter.prompt(**acp_params(request)), 5)
        handle = adapter._sessions[request.sessionId]._run_handle
        assert cleanup_started.is_set()
        assert not handle.is_active
        assert (await handle.result()).status == "failed"
        assert response.stopReason == "end_turn"  # ACP has no generic error stop reason.
        assert response.field_meta["ok"] is False
        assert response.field_meta["completed"] is False
        assert response.field_meta["runStatus"] == "error"
        assert response.field_meta["lastStopReason"] == "error"
        assert response.field_meta["error"] == "post-Done cleanup failed"

        recovered = await asyncio.wait_for(adapter.prompt(**acp_params(request)), 5)
        assert recovered.stopReason == "end_turn"
        assert recovered.field_meta["ok"] is True
        assert recovered.field_meta["completed"] is True
        assert recovered.field_meta["error"] is None
    finally:
        await adapter.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("reason,acp_reason", [
    (StopReason.END_TURN, "end_turn"),
    (StopReason.WAITING_FOR_USER, "end_turn"),
    (StopReason.MAX_STEPS, "max_turn_requests"),
])
async def test_acp_closes_pending_cleanup_and_preserves_terminal_reason(
    tmp_path, monkeypatch, reason, acp_reason,
):
    cleanup_cancelled = asyncio.Event()

    class ClosingKernel(BurstKernel):
        async def run(self):
            try:
                yield DoneEvent(stop_reason=reason, final_content="answer")
            finally:
                try:
                    await asyncio.Event().wait()
                finally:
                    cleanup_cancelled.set()

    adapter, request = await make_adapter(tmp_path, monkeypatch, ClosingKernel, DummyConn())
    try:
        response = await asyncio.wait_for(adapter.prompt(**acp_params(request)), 5)
        assert cleanup_cancelled.is_set()
        assert not adapter._sessions[request.sessionId]._run_handle.is_active
        assert response.stopReason == acp_reason
        assert response.field_meta["ok"] is True
        assert response.field_meta["lastStopReason"] == reason.value
        assert response.field_meta["completed"] is (reason != StopReason.WAITING_FOR_USER)
    finally:
        await adapter.aclose()


@pytest.mark.asyncio
async def test_acp_reports_missing_terminal_event_as_failure(tmp_path, monkeypatch):
    class MissingDoneKernel(BurstKernel):
        async def run(self):
            yield ContentEvent(content="partial answer")

    adapter, request = await make_adapter(tmp_path, monkeypatch, MissingDoneKernel, DummyConn())
    try:
        response = await asyncio.wait_for(adapter.prompt(**acp_params(request)), 5)
        assert response.field_meta["ok"] is False
        assert response.field_meta["completed"] is False
        assert response.field_meta["runStatus"] == "error"
        assert response.field_meta["error"] == "run ended without a DoneEvent"
    finally:
        await adapter.aclose()
