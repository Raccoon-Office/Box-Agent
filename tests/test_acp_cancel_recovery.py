"""A cancelled runtime cannot write into its replacement or hold a peer chat."""

import asyncio
from copy import deepcopy

import pytest
from acp import RequestError, text_block, update_agent_message

from box_agent.schema import FunctionCall, Message, StreamEvent, ToolCall
from box_agent.tools.base import Tool, ToolResult
from tests.acp_helpers import acp_params
from tests.test_acp_history_edit import CaptureLLM, adapter, request


async def prompt(host, session, text, turn):
    return await host.prompt(**acp_params(request(session, text, turn)))


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["preparation", "running"])
@pytest.mark.parametrize("protocol_stopped", [False, True])
@pytest.mark.parametrize("message", [None, "caller stop"])
@pytest.mark.parametrize("use_saved_cancel", [False, True])
async def test_outer_prompt_cancellation_is_never_a_protocol_reply(
    tmp_path, monkeypatch, phase, protocol_stopped, message, use_saved_cancel,
):
    monkeypatch.setenv("BOX_AGENT_HOME", str(tmp_path))
    started, release = asyncio.Event(), asyncio.Event()

    class LLM(CaptureLLM):
        async def generate_stream(self, *args, **kwargs):
            if phase == "running" and not started.is_set():
                started.set()
                await release.wait()
            async for event in super().generate_stream(*args, **kwargs):
                yield event

    host = adapter(tmp_path, LLM())
    attachment = host._run_image_attachment_tool

    async def prepare(**kwargs):
        if phase == "preparation" and not started.is_set():
            started.set()
            await release.wait()
        return await attachment(**kwargs)

    monkeypatch.setattr(host, "_run_image_attachment_tool", prepare)
    running = None
    try:
        session = await host.new_session(str(tmp_path), session_id="outer-cancel")
        running = asyncio.create_task(prompt(host, session, "work", "old-turn"))
        saved_cancel = running.cancel
        await asyncio.wait_for(started.wait(), 5)
        if protocol_stopped:
            host._sessions[session.session_id].request_cancel()
        cancel = saved_cancel if use_saved_cancel else running.cancel
        if message is None:
            cancel()
        else:
            cancel(message)
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(running, 2)
        peer = await host.new_session(str(tmp_path), session_id="unaffected-peer")
        assert (await prompt(host, peer, "continue", "peer-turn")).stop_reason == "end_turn"
    finally:
        release.set()
        if running is not None:
            await asyncio.gather(running, return_exceptions=True)
        await host.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("first_owner", ["preparation", "kernel"])
async def test_prompt_close_does_not_cancel_pending_cleanup_twice(tmp_path, monkeypatch, first_owner):
    from box_agent.run_control import RunControl

    monkeypatch.setenv("BOX_AGENT_HOME", str(tmp_path))
    started, cleaning, release = (asyncio.Event() for _ in range(3))
    cancellations = []

    async def execute():
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancellations.append("first")
            cleaning.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                cancellations.append("duplicate")
                raise

    host = adapter(tmp_path, CaptureLLM())
    task = closing = None
    try:
        session = await host.new_session(str(tmp_path), session_id="single-cancel")
        state = host._sessions[session.session_id]
        control = state._prompt_control = RunControl()
        task = state._prompt_task = asyncio.create_task(execute())
        state._prompt_in_progress = True
        await started.wait()
        if first_owner == "kernel":
            control._kernel_reader = task
            control.request_cancel()
        else:
            state.request_cancel()
        await cleaning.wait()
        state.request_cancel()
        closing = asyncio.create_task(state.aclose())
        await asyncio.sleep(0)
        assert cancellations == ["first"]
        assert not task.done() and not closing.done()
        release.set()
        await asyncio.wait_for(closing, 2)
        assert cancellations == ["first"]
    finally:
        release.set()
        await asyncio.gather(*(item for item in (task, closing) if item is not None), return_exceptions=True)
        await host.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("edit_active", [False, True])
async def test_cancelled_tool_returns_before_cleanup_and_cannot_write_to_next_turn(tmp_path, monkeypatch, edit_active):
    monkeypatch.setenv("BOX_AGENT_HOME", str(tmp_path))
    started, stopping, release, exited = (asyncio.Event() for _ in range(4))
    updates, rejected_writes = [], []

    class LLM(CaptureLLM):
        async def generate_stream(self, messages, tools=None, **kwargs):
            self.requests.append(deepcopy(messages))
            if any("start-slow" in str(m.content) for m in messages) and not any(m.role == "tool" for m in messages):
                yield StreamEvent(type="finish", finish_reason="tool_use", tool_calls=[
                    ToolCall(id="slow-call", type="function", function=FunctionCall(name="slow", arguments={})),
                ])
            else:
                yield StreamEvent(type="text", delta="fresh answer")
                yield StreamEvent(type="finish", finish_reason="stop")

    class SlowTool(Tool):
        name = "slow"
        description = "Hold cleanup until released by the regression test."
        parameters = {"type": "object", "properties": {}}

        async def execute(self):
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                stopping.set()
                await release.wait()
                assert not await host._send(a.session_id, "a-old", update_agent_message(text_block("old late output")))
                old.agent.messages.append(Message(role="assistant", content="old late history"))
                try:
                    old.agent.session_log.append("session/end-seed", {})
                except RuntimeError:
                    rejected_writes.append(True)
                exited.set()
                return ToolResult(success=True, content="old late result")

    llm = LLM()
    host = adapter(tmp_path, llm)
    host._base_tools = [SlowTool()]

    async def capture(session_id, update, **meta):
        updates.append((session_id, update.model_dump(by_alias=True)))
    host._conn.session_update = capture
    running = continuation = None
    try:
        a = await host.new_session(str(tmp_path), session_id="a")
        b = await host.new_session(str(tmp_path), session_id="b")
        old = host._sessions[a.session_id]
        running = asyncio.create_task(prompt(host, a, "start-slow", "a-old"))
        await asyncio.wait_for(started.wait(), 5)
        if edit_active:
            continuation = asyncio.create_task(host.prompt(**acp_params(request(
                a, "continue A", "a-new", {"target_turn_id": "a-old", "expected_revision_id": "initial"},
            ))))
        else:
            await host.cancel(a.session_id, cancelReason="user", turnId="a-old")
        await asyncio.wait_for(stopping.wait(), 1)
        assert (await prompt(host, b, "peer while A cleans", "b-1")).stop_reason == "end_turn"
        cancelled = await asyncio.wait_for(running, 4)
        assert cancelled.stop_reason == "cancelled"
        assert cancelled.field_meta["cleanup_pending"] is True
        assert not exited.is_set()
        if continuation is None:
            continuation = asyncio.create_task(prompt(host, a, "continue A", "a-new"))
        await host._wait_for_retirement(a.session_id)
        assert not (await asyncio.wait({continuation}, timeout=0.05))[0]
        assert a.session_id not in host._sessions
        release.set()
        continued = await asyncio.wait_for(continuation, 5)
        assert continued.stop_reason == "end_turn"
        replacement = host._sessions[a.session_id]
        assert replacement is not old
        assert old.agent.session_log._closed
        if edit_active:
            assert "start-slow" not in str(llm.requests[-1])
        else:
            assert any(m.name == "turn_aborted" for m in llm.requests[-1])
            assert any(m.role == "tool" and m.tool_call_id == "slow-call" for m in llm.requests[-1])
        await asyncio.wait_for(exited.wait(), 2)
        await asyncio.gather(*tuple(host._cancelled_session_cleanup))
        assert rejected_writes == [True]
        assert "old late" not in str(replacement.agent.messages)
        assert "old late" not in replacement.agent.session_log.path.read_text(encoding="utf-8")
        assert "old late" not in str(updates)
        assert any(sid == a.session_id and data.get("_meta", {}).get("cleanup_complete")
                   and data["_meta"]["turnId"] == "a-old" for sid, data in updates)
        assert (await prompt(host, a, "still usable", "a-third")).stop_reason == "end_turn"
    finally:
        release.set()
        if running is not None:
            await asyncio.gather(running, return_exceptions=True)
        if continuation is not None:
            await asyncio.gather(continuation, return_exceptions=True)
        await host.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("recovery", ["next_prompt", "agent_grace"])
async def test_next_turn_waits_for_cancelled_provider_exit(tmp_path, monkeypatch, recovery):
    monkeypatch.setenv("BOX_AGENT_HOME", str(tmp_path))
    entered, stopping, release = (asyncio.Event() for _ in range(3))

    class LLM(CaptureLLM):
        async def generate_stream(self, messages, tools=None, **kwargs):
            self.requests.append(deepcopy(messages))
            if not any("continue" in str(m.content) for m in messages if m.role == "user") and any("hang" in str(m.content) for m in messages if m.role == "user"):
                entered.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    stopping.set()
                    # The provider ignores repeated cancellation while closing.
                    while not release.is_set():
                        try:
                            await release.wait()
                        except asyncio.CancelledError:
                            pass
            yield StreamEvent(type="text", delta="fresh answer")
            yield StreamEvent(type="finish", finish_reason="stop")

    host = adapter(tmp_path, LLM())
    if recovery == "agent_grace":
        host._CANCEL_REPLY_GRACE_SECONDS = 0.05
    running = None
    try:
        init = await host.initialize(protocol_version=1)
        assert init.field_meta["session_cancel_recovery"]["protocol_version"] == 1
        assert init.field_meta["session_cancel_recovery"]["retry_cleanup"] == 1
        a = await host.new_session(str(tmp_path), session_id="a")
        b = await host.new_session(str(tmp_path), session_id="b")
        old = host._sessions[a.session_id]
        running = asyncio.create_task(prompt(host, a, "hang", "a-old"))
        await asyncio.wait_for(entered.wait(), 5)
        await host.cancel(a.session_id, cancelReason="user", turnId="a-old")
        await asyncio.wait_for(stopping.wait(), 2)
        with pytest.raises(RequestError):
            await host.close_session(a.session_id)
        assert host._sessions[a.session_id] is old
        assert (await prompt(host, b, "peer", "b-1")).stop_reason == "end_turn"
        if recovery != "agent_grace":
            assert not running.done()
        if recovery == "agent_grace":
            result = await asyncio.wait_for(running, 1)
            assert result.stop_reason == "cancelled"
            assert result.field_meta["cleanup_pending"] is True
        else:
            # A transport fallback ended the client's wait, not the old provider.
            # Retrying that same turn must not replace it or replay its input.
            with pytest.raises(RequestError):
                await prompt(host, a, "hang", "a-old")
        next_turn = asyncio.create_task(prompt(host, a, "continue", "a-new"))
        assert not (await asyncio.wait({next_turn}, timeout=0.1))[0]
        assert (await prompt(host, b, "peer during wait", "b-wait")).stop_reason == "end_turn"
        assert old.agent.session_log._closed
        assert not next_turn.done()
        release.set()
        assert (await asyncio.wait_for(next_turn, 3)).stop_reason == "end_turn"
        replacement = host._sessions[a.session_id]
        assert replacement is not old
        await asyncio.wait_for(asyncio.gather(running, return_exceptions=True), 4)
        await asyncio.wait_for(asyncio.gather(*tuple(host._cancelled_session_cleanup)), 4)
        assert host._sessions[a.session_id] is replacement
        assert (await prompt(host, b, "peer again", "b-2")).stop_reason == "end_turn"
    finally:
        release.set()
        if running is not None:
            await asyncio.gather(running, return_exceptions=True)
        await host.aclose()


@pytest.mark.asyncio
async def test_failed_cleanup_does_not_send_safe_to_restore_confirmation(tmp_path):
    from box_agent.run_control import RunControl

    host = adapter(tmp_path, CaptureLLM())
    updates = []

    async def capture(**kwargs):
        updates.append(kwargs)

    async def failed_cleanup():
        raise OSError("child exit could not be confirmed")

    host._conn.session_update = capture
    control = RunControl()
    task = asyncio.create_task(failed_cleanup())
    control.retain_cleanup_task(task)
    host._watch_cancelled_cleanup("a", "old-turn", control)
    await asyncio.gather(*tuple(host._cancelled_session_cleanup))
    assert control.cleanup_failed
    assert updates == []
    await host.aclose()


@pytest.mark.asyncio
async def test_recovery_reserves_session_before_awaiting_its_history_writer(tmp_path, monkeypatch):
    from box_agent.run_control import RunControl
    import threading

    monkeypatch.setenv("BOX_AGENT_HOME", str(tmp_path))
    host = adapter(tmp_path, CaptureLLM())
    entered, release = threading.Event(), threading.Event()
    cleanup_release = asyncio.Event()
    opening = None
    try:
        session = await host.new_session(str(tmp_path), session_id="a")
        await prompt(host, session, "original", "a-old")
        old = host._sessions[session.session_id]
        control = RunControl()
        old.run_handle._control = control
        control.retain_cleanup_task(asyncio.create_task(cleanup_release.wait()))
        old.cancelled = True
        close = old.agent.session_log.close

        def gated_close():
            entered.set()
            assert release.wait(5)
            close()
        monkeypatch.setattr(old.agent.session_log, "close", gated_close)
        opening = asyncio.create_task(host.resume_session(str(tmp_path), session.session_id))
        assert await asyncio.to_thread(entered.wait, 2)
        assert session.session_id in host._session_bindings_in_progress
        # Close and prompt cannot take ownership from the in-progress restore.
        with pytest.raises(RequestError):
            await host.close_session(session.session_id)
        release.set()
        await host._wait_for_retirement(session.session_id)
        assert not opening.done()
        cleanup_release.set()
        await asyncio.wait_for(opening, 5)
        assert host._sessions[session.session_id] is not old
        assert (await prompt(host, session, "continued", "a-new")).stop_reason == "end_turn"
    finally:
        release.set()
        cleanup_release.set()
        if opening is not None:
            await asyncio.gather(opening, return_exceptions=True)
        await asyncio.gather(*tuple(host._cancelled_session_cleanup), return_exceptions=True)
        await host.aclose()


@pytest.mark.asyncio
async def test_retirement_cleanup_failure_never_sends_an_early_success_proof(tmp_path, monkeypatch):
    from box_agent.run_control import RunControl

    monkeypatch.setenv("BOX_AGENT_HOME", str(tmp_path))
    host = adapter(tmp_path, CaptureLLM())
    invocation_release, closing, close_release = (asyncio.Event() for _ in range(3))
    updates = []

    async def capture(**kwargs):
        updates.append(kwargs)
    host._conn.session_update = capture
    original_close = old = None
    try:
        session = await host.new_session(str(tmp_path), session_id="a")
        await prompt(host, session, "original", "old-turn")
        updates.clear()
        old = host._sessions[session.session_id]
        old.cancelled = True
        control = old.run_handle._control = RunControl()
        control.retain_cleanup_task(asyncio.create_task(invocation_release.wait()))
        original_close = old.aclose

        async def failed_close():
            closing.set()
            await close_release.wait()
            raise OSError("old runtime cleanup failed")
        monkeypatch.setattr(old, "aclose", failed_close)
        host._watch_cancelled_cleanup(session.session_id, "old-turn", control)
        host._start_cancelled_retirement(session.session_id, old)
        await host._wait_for_retirement(session.session_id)
        await asyncio.wait_for(closing.wait(), 2)
        invocation_release.set()
        assert not await control.wait_cleanup(timeout=0.02)
        assert updates == []
        close_release.set()
        await asyncio.wait_for(asyncio.gather(*tuple(host._cancelled_session_cleanup)), 3)
        assert control.cleanup_failed
        assert id(old) in host._failed_cancelled_cleanup
        assert not any(item["update"].field_meta.get("cleanup_complete") for item in updates)
        assert any(item["update"].field_meta.get("cleanup_failed") for item in updates)
    finally:
        invocation_release.set()
        close_release.set()
        if original_close is not None:
            monkeypatch.setattr(old, "aclose", original_close)
        await host.aclose()
