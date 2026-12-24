"""A new prompt can stop while an old cancelled runtime is being replaced."""

import asyncio
import base64
import threading

import pytest

from box_agent.acp import RequestError
from box_agent.run_control import RunControl
from box_agent.schema import StreamEvent
from tests.test_acp_history_edit import CaptureLLM, adapter


async def prompt(host, session, text, turn):
    return await host.prompt(session.session_id, [{"type": "text", "text": text}], turnId=turn)


@pytest.mark.parametrize("cancel", [True, False])
@pytest.mark.parametrize("switch", [True, False])
async def test_implicit_prompt_owns_legacy_handle_through_default_profile_lookup(
    tmp_path, monkeypatch, cancel, switch,
):
    from tests.test_acp_org_billing import new, prompt as send, wire_agent

    entered, release = threading.Event(), threading.Event()
    reads = []

    def profile(binding, *, fallback_client, allow_revision_recovery=True):
        reads.append(binding["profileRevision"])
        if len(reads) == 1:
            entered.set()
            assert release.wait(10)
        return fallback_client.for_model(binding["model"])

    monkeypatch.setattr("box_agent.acp.client_for_model_profile", profile)
    async with wire_agent(tmp_path) as (rpc, host, requests, _):
        peer = await new(rpc, tmp_path)
        host._default_llm_binding = {
            "version": 2, "source": "profile", "profileId": "host", "routingMode": "manual",
            "model": "default", "contextWindow": 300000, "profileRevision": "r1",
        }
        meta = {"turnId": "original"}
        if switch:
            meta.update(llmBinding={"source": "builtin", "model": "new", "contextWindow": 350000},
                        raccoonThinkingLevel="off")
        running = asyncio.create_task(send(rpc, "legacy", **meta))
        try:
            assert await asyncio.to_thread(entered.wait, 3)
            if cancel:
                await rpc("session/cancel", {"sessionId": "legacy", "_meta": {
                    "cancelReason": "user", "turnId": "original",
                }}, notify=True)
                assert (await asyncio.wait_for(asyncio.shield(running), 2))["stopReason"] == "cancelled"
            with pytest.raises(RequestError) as busy:
                await asyncio.wait_for(send(rpc, "legacy", **meta), 2)
            assert busy.value.code == -32010
            assert not requests
            assert (await asyncio.wait_for(send(rpc, peer), 3))["_meta"]["ok"]
            requests.clear()
        finally:
            release.set()
            await asyncio.gather(running, return_exceptions=True)
            await asyncio.wait_for(asyncio.gather(*tuple(host._session_creation_tasks), return_exceptions=True), 5)
        assert reads == ["r1"] and "legacy" not in host._waking_prompts
        if cancel:
            assert not requests and set(host._sessions) == {peer}
            assert (await send(rpc, "legacy", **meta))["_meta"]["ok"]
        else:
            assert running.result()["_meta"]["ok"]
        assert sum(s.agent.session_log.has_turn_binding("original") for s in host._sessions.values()) == 1


@pytest.mark.parametrize("method", ["session/resume", "session/load"])
async def test_waking_prompt_reserves_retired_session_across_handles(tmp_path, monkeypatch, method):
    from tests.test_acp_org_billing import new, prompt as send, wire_agent

    async with wire_agent(tmp_path) as (rpc, host, requests, _):
        handle = await new(rpc, tmp_path)
        legacy = "acp-v1-" + base64.urlsafe_b64encode(handle.encode()).decode().rstrip("=")
        peer = await new(rpc, tmp_path)
        entered, release = asyncio.Event(), asyncio.Event()
        original = host._new_session_with_binding

        async def pause_internal_restore(params, *, session_id, **kwargs):
            if session_id == handle and handle in host._dormant:
                entered.set()
                await release.wait()
            return await original(params, session_id=session_id, **kwargs)

        monkeypatch.setattr(host, "_new_session_with_binding", pause_internal_restore)
        retirement = host._start_retirement(handle, host._sessions[handle], idle=True)
        running = asyncio.create_task(send(rpc, handle, turnId="wake"))
        try:
            await asyncio.wait_for(entered.wait(), 3)
            await retirement
            assert handle in host._waking_prompts and handle not in host._sessions
            assert handle not in host._session_bindings_in_progress
            with pytest.raises(RequestError) as busy:
                await rpc(method, {"sessionId": legacy, "cwd": str(tmp_path), "mcpServers": []})
            assert busy.value.code == -32010 and busy.value.data["code"] == "SESSION_BUSY"
            assert (await send(rpc, peer))["_meta"]["ok"]
        finally:
            release.set()
            await asyncio.gather(running, return_exceptions=True)
        assert running.result()["_meta"]["ok"]
        assert host._sessions[handle].agent.session_log.has_turn_binding("wake")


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
        with pytest.raises(RequestError):
            await prompt(host, a, "duplicate", "duplicate-turn")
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
        with pytest.raises(RequestError):
            await prompt(host, a, "duplicate", "duplicate-turn")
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
        with pytest.raises(RequestError):
            await prompt(host, a, "duplicate", "duplicate-turn")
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
