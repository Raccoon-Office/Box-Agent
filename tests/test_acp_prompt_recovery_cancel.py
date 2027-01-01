"""A new prompt can stop while an old cancelled runtime is being replaced."""

import asyncio
import threading

import pytest

from box_agent.acp import RequestError
from box_agent.run_control import RunControl
from box_agent.schema import StreamEvent
from tests.test_acp_history_edit import CaptureLLM, adapter


async def prompt(host, session, text, turn):
    return await host.prompt(session.session_id, [{"type": "text", "text": text}], turnId=turn)


@pytest.mark.asyncio
@pytest.mark.parametrize("already_retiring", [False, True])
async def test_cancel_during_runtime_recovery_returns_without_waiting_or_sending_prompt(
    tmp_path, monkeypatch, already_retiring,
):
    monkeypatch.setenv("BOX_AGENT_HOME", str(tmp_path))
    llm = CaptureLLM()
    host = adapter(tmp_path, llm)
    closing, close_release = threading.Event(), threading.Event()
    cleanup_release = asyncio.Event()
    running = None
    try:
        a = await host.new_session(str(tmp_path), session_id="a")
        b = await host.new_session(str(tmp_path), session_id="b")
        await prompt(host, a, "original", "old-turn")
        old = host._sessions[a.session_id]
        old.cancelled = True
        control = old.run_handle._control = RunControl()
        control.retain_cleanup_task(asyncio.create_task(cleanup_release.wait()))
        close = old.agent.session_log.close

        def gated_close():
            closing.set()
            assert close_release.wait(10)
            close()

        monkeypatch.setattr(old.agent.session_log, "close", gated_close)
        if already_retiring:
            host._start_cancelled_retirement(a.session_id, old)
        running = asyncio.create_task(prompt(host, a, "must never reach the model", "new-turn"))
        assert await asyncio.to_thread(closing.wait, 2)
        with pytest.raises(RequestError) as active:
            await prompt(host, a, "duplicate", "duplicate-turn")
        assert "promptAccepted" not in active.value.data
        await host.cancel(a.session_id, cancelReason="user", turnId="old-turn")
        await asyncio.sleep(0)
        assert not running.done(), "A late stop for the old turn must not stop the new prompt"
        await host.cancel(a.session_id, cancelReason="user", turnId="new-turn")
        done, _ = await asyncio.wait({running}, timeout=0.5)
        assert running in done, "Stopping the new prompt must not wait for the old history writer"
        response = running.result()
        assert response.stop_reason == "cancelled"
        assert response.field_meta["turnId"] == "new-turn"
        assert len(llm.requests) == 1
        assert not close_release.is_set()
        # The adapter owns the ongoing restore; a duplicate cannot start a
        # second initializer or become a replacement for the stopped request.
        with pytest.raises(RequestError) as rejected:
            await prompt(host, a, "duplicate", "duplicate-turn")
        assert rejected.value.code == -32010
        assert rejected.value.data == {
            "code": "SESSION_BUSY", "sessionId": a.session_id, "promptAccepted": False,
        }
        assert (await prompt(host, b, "peer while A restores", "peer-turn")).stop_reason == "end_turn"

        close_release.set()
        cleanup_release.set()
        await asyncio.wait_for(asyncio.gather(*tuple(host._session_creation_tasks)), 5)
        assert a.session_id not in host._waking_prompts
        assert host._sessions[a.session_id] is not old
        assert (await prompt(host, a, "continue after restore", "next-turn")).stop_reason == "end_turn"
        assert "must never reach the model" not in str(llm.requests)
        assert "duplicate" not in str(llm.requests)
        assert "must never reach the model" not in host._sessions[a.session_id].agent.session_log.path.read_text(encoding="utf-8")
    finally:
        close_release.set()
        cleanup_release.set()
        if running is not None:
            await asyncio.gather(running, return_exceptions=True)
        await asyncio.gather(*tuple(host._session_creation_tasks), return_exceptions=True)
        await asyncio.gather(*tuple(host._cancelled_session_cleanup), return_exceptions=True)
        await host.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("restore_fails", [False, True])
async def test_stopped_dormant_prompt_owns_background_restore_and_allows_later_retry(
    tmp_path, monkeypatch, restore_fails,
):
    monkeypatch.setenv("BOX_AGENT_HOME", str(tmp_path))
    llm = CaptureLLM()
    host = adapter(tmp_path, llm)
    entered, release, cleanup_release = (asyncio.Event() for _ in range(3))
    running = None
    try:
        a = await host.new_session(str(tmp_path), session_id="a")
        b = await host.new_session(str(tmp_path), session_id="b")
        await prompt(host, a, "original", "old-turn")
        old = host._sessions[a.session_id]
        old.cancelled = True
        control = old.run_handle._control = RunControl()
        control.retain_cleanup_task(asyncio.create_task(cleanup_release.wait()))
        host._start_cancelled_retirement(a.session_id, old)
        await host._wait_for_retirement(a.session_id)
        assert a.session_id in host._dormant
        cleanup_release.set()
        original = host._new_session_with_binding
        restoring = []

        async def gated_restore(*args, **kwargs):
            if not restoring:
                restoring.append(asyncio.current_task())
                entered.set()
                await release.wait()
                if restore_fails:
                    raise OSError("fixture restore failure")
            return await original(*args, **kwargs)

        monkeypatch.setattr(host, "_new_session_with_binding", gated_restore)
        running = asyncio.create_task(prompt(host, a, "never sent", "new-turn"))
        await asyncio.wait_for(entered.wait(), 2)
        await host.cancel(a.session_id, cancelReason="user", turnId="new-turn")
        done, _ = await asyncio.wait({running}, timeout=0.5)
        assert running in done
        assert running.result().stop_reason == "cancelled"
        assert restoring[0] in host._session_creation_tasks
        assert not restoring[0].cancelled()
        with pytest.raises(RequestError) as rejected:
            await prompt(host, a, "early retry", "duplicate-turn")
        assert rejected.value.data == {
            "code": "SESSION_BUSY", "sessionId": a.session_id, "promptAccepted": False,
        }
        assert (await prompt(host, b, "peer", "peer-turn")).stop_reason == "end_turn"
        release.set()
        await asyncio.wait_for(asyncio.gather(*restoring, return_exceptions=True), 5)
        assert a.session_id not in host._waking_prompts
        assert restoring[0] not in host._session_creation_tasks
        assert (await prompt(host, a, "continue", "next-turn")).stop_reason == "end_turn"
        assert "never sent" not in str(llm.requests)
    finally:
        release.set()
        cleanup_release.set()
        if running is not None:
            await asyncio.gather(running, return_exceptions=True)
        await asyncio.gather(*tuple(host._session_creation_tasks), return_exceptions=True)
        await asyncio.gather(*tuple(host._cancelled_session_cleanup), return_exceptions=True)
        await host.aclose()


@pytest.mark.asyncio
async def test_retry_after_cancelled_binding_times_out_does_not_own_old_cleanup(tmp_path, monkeypatch):
    monkeypatch.setenv("BOX_AGENT_HOME", str(tmp_path))
    llm = CaptureLLM()
    host = adapter(tmp_path, llm)
    release = asyncio.Event()
    try:
        session = await host.new_session(str(tmp_path))
        sid = session.session_id
        await prompt(host, session, "original", "A")
        old = host._sessions[sid]
        old.cancelled = True
        control = old.run_handle._control = RunControl()
        control.retain_cleanup_task(asyncio.create_task(release.wait()))
        host._start_cancelled_retirement(sid, old)
        await host._wait_for_retirement(sid)

        running = asyncio.create_task(prompt(host, session, "stop while binding", "B"))
        await asyncio.sleep(0)
        assert sid in host._waking_prompts
        await host.cancel(sid, cancelReason="user", turnId="B")
        assert (await asyncio.wait_for(running, 1)).stop_reason == "cancelled"
        # Let the real cleanup deadline expire, including the cancelled binding's callback.
        await asyncio.wait_for(asyncio.gather(*tuple(host._session_creation_tasks), return_exceptions=True), 10)
        assert sid not in host._waking_prompts
        with pytest.raises(RequestError) as rejected:
            await prompt(host, session, "too early", "C")
        assert rejected.value.code == -32010
        assert rejected.value.data == {"code": "SESSION_BUSY", "sessionId": sid, "promptAccepted": False}
        assert len(llm.requests) == 1
        assert not host._retired_cleanups[(sid, "A")].complete

        release.set()
        await asyncio.wait_for(asyncio.gather(*tuple(host._cancelled_cleanup_retries.values())), 10)
        assert (await prompt(host, session, "retry", "D")).stop_reason == "end_turn"
        assert "too early" not in str(llm.requests)
    finally:
        release.set()
        await host.aclose()


@pytest.mark.asyncio
async def test_duplicate_prompt_does_not_take_cancellation_from_the_active_turn(tmp_path, monkeypatch):
    monkeypatch.setenv("BOX_AGENT_HOME", str(tmp_path))
    entered = asyncio.Event()

    class BlockingLLM(CaptureLLM):
        async def generate_stream(self, messages, tools=None, **kwargs):
            self.requests.append(messages)
            if len(self.requests) == 1:
                entered.set()
                await asyncio.Event().wait()
            yield StreamEvent(type="text", delta="answer")
            yield StreamEvent(type="finish", finish_reason="stop")

    host = adapter(tmp_path, BlockingLLM())
    running = None
    try:
        a = await host.new_session(str(tmp_path), session_id="a")
        running = asyncio.create_task(prompt(host, a, "original", "active-turn"))
        await asyncio.wait_for(entered.wait(), 2)
        with pytest.raises(RequestError) as active:
            await prompt(host, a, "duplicate", "duplicate-turn")
        assert "promptAccepted" not in active.value.data
        assert a.session_id not in host._waking_prompts
        await host.cancel(a.session_id, cancelReason="user", turnId="active-turn")
        assert (await asyncio.wait_for(running, 3)).stop_reason == "cancelled"
        assert (await prompt(host, a, "continue", "next-turn")).stop_reason == "end_turn"
    finally:
        if running is not None and not running.done():
            running.cancel()
        if running is not None:
            await asyncio.gather(running, return_exceptions=True)
        await host.aclose()
