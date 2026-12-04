"""Resume's inclusive turn cursor shares load's effective-history wire format."""

import asyncio
from threading import Event
from uuid import UUID

import pytest

from box_agent.acp import RequestError
from box_agent.session_log import SessionLog, SessionLogInUseError
from tests.test_acp_history_edit import CaptureLLM, adapter


async def seeded(tmp_path):
    llm = CaptureLLM()
    host = adapter(tmp_path, llm)
    session = await host.new_session(str(tmp_path))
    for turn in ("t1", "t2", "t3"):
        await host.prompt(session.session_id, [{"type": "text", "text": turn}], turnId=turn)
    updates = []

    async def collect(session_id, update, **meta):
        updates.append(update.model_dump(by_alias=True, exclude_none=True))

    host._conn.session_update = collect
    return host, llm, session.session_id, updates


@pytest.mark.asyncio
@pytest.mark.parametrize("cursor", ["t1", "t2", "t3"])
async def test_resume_replays_exact_load_suffix_without_running_model(tmp_path, cursor):
    host, llm, session_id, updates = await seeded(tmp_path)
    try:
        await host.load_session(str(tmp_path), session_id)
        start = next(i for i, update in enumerate(updates) if update['_meta']['turnId'] == cursor)
        expected = updates[start:]
        updates.clear()
        count = len(llm.requests)
        for _ in range(2):
            result = await host.resume_session(str(tmp_path), session_id, replayFromTurnId=cursor)
            assert result.field_meta['replayed'] is True
            assert result.field_meta['replayFromTurnId'] == cursor
            assert updates == expected
            assert updates[0]['sessionUpdate'] == 'user_message_chunk'
            assert len(llm.requests) == count
            updates.clear()
        await host.resume_session(str(tmp_path), session_id)
        assert not updates
        await host.prompt(session_id, [{'type': 'text', 'text': 'next'}], turnId='t4')
        assert len(llm.requests) == count + 1
        # Filtering the replay never truncates the restored model context.
        assert {'t1', 't2', 't3'} <= {
            m.input_facts['id'] for m in llm.requests[-1] if m.input_facts
        }
    finally:
        await host.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize('cursor', [None, '', '   ', 123, True, {}, []])
async def test_malformed_cursor_preserves_session_without_sending_history(tmp_path, cursor):
    host, llm, session_id, updates = await seeded(tmp_path)
    state = host._sessions[session_id]
    try:
        with pytest.raises(RequestError, match='non-empty string'):
            await host.resume_session(str(tmp_path), session_id, replayFromTurnId=cursor)
        assert host._sessions[session_id] is state
        assert not updates
        assert len(llm.requests) == 3
    finally:
        await host.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize('kind', ['unknown', 'revised', 'reset'])
async def test_unavailable_cursor_never_sends_partial_history_and_allows_retry(tmp_path, kind):
    host, llm, session_id, updates = await seeded(tmp_path)
    try:
        cursor = 'absent' if kind == 'unknown' else 't2'
        if kind == 'revised':
            await host.prompt(session_id, [{'type': 'text', 'text': 'replacement'}], turnId='t4',
                              historyEdit={'targetTurnId': 't2', 'expectedRevisionId': 'initial'})
        if kind == 'reset':
            host._sessions[session_id].agent.session_log.append('surface/reset', {})
            host._sessions[session_id].agent.session_log.flush()
        updates.clear()
        count = len(llm.requests)
        with pytest.raises(RequestError, match='REPLAY_CURSOR_NOT_FOUND'):
            await host.resume_session(str(tmp_path), session_id, replayFromTurnId=cursor)
        assert not updates
        assert len(llm.requests) == count
        # Error cleanup releases the writer lock; full recovery remains possible.
        await host.load_session(str(tmp_path), session_id)
    finally:
        await host.aclose()


@pytest.mark.asyncio
async def test_active_session_rejects_cursor_resume_without_replacing_state(tmp_path):
    host, llm, session_id, updates = await seeded(tmp_path)
    state = host._sessions[session_id]
    try:
        state.turn_active = True
        with pytest.raises(RequestError, match='active task'):
            await host.resume_session(str(tmp_path), session_id, replayFromTurnId='t2')
        assert host._sessions[session_id] is state
        assert not updates
        assert len(llm.requests) == 3
    finally:
        state.turn_active = False
        await host.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("conflict", [
    "_history_edit_in_progress", "extension_calls", "_closing", "_mcp_apps_closing",
])
async def test_active_resume_preserves_conflicting_operation_guards(tmp_path, conflict):
    host, llm, session_id, updates = await seeded(tmp_path)
    state = host._sessions[session_id]
    try:
        state.turn_active = True
        setattr(state, conflict, True)
        with pytest.raises(RequestError) as busy:
            await host.resume_session(str(tmp_path), session_id)
        assert busy.value.code == -32010
        assert busy.value.data == {"code": "SESSION_BUSY", "sessionId": session_id}
        assert host._sessions[session_id] is state
        assert not updates
        assert len(llm.requests) == 3
    finally:
        setattr(state, conflict, False)
        state.turn_active = False
        await host.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("meta", [
    {"reasoningEffort": None}, {"reasoningEffort": "invalid"},
    {"reasoningEffort": "high", "raccoonThinkingLevel": "high"},
])
async def test_active_resume_rejects_invalid_thinking_options_without_replacing_state(tmp_path, meta):
    host, llm, session_id, updates = await seeded(tmp_path)
    state = host._sessions[session_id]
    try:
        state.turn_active = True
        with pytest.raises(RequestError) as invalid:
            await host.resume_session(str(tmp_path), session_id, **meta)
        assert invalid.value.code == -32602
        assert host._sessions[session_id] is state
        assert not updates
        assert len(llm.requests) == 3
    finally:
        state.turn_active = False
        await host.aclose()


@pytest.mark.asyncio
async def test_replay_rejects_interleaved_prompt_and_resume_then_releases_guard(tmp_path):
    host, llm, session_id, updates = await seeded(tmp_path)
    entered, release = asyncio.Event(), asyncio.Event()

    async def blocked_send(*args, **kwargs):
        entered.set()
        await release.wait()

    host._conn.session_update = blocked_send
    task = asyncio.create_task(host.resume_session(str(tmp_path), session_id, replayFromTurnId='t2'))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        with pytest.raises(RequestError, match='active task'):
            await host.prompt(session_id, [{'type': 'text', 'text': 'must not run'}])
        with pytest.raises(RequestError, match='active task'):
            await host.resume_session(str(tmp_path), session_id, replayFromTurnId='t2')
        with pytest.raises(RequestError, match='active task'):
            await host.resume_session(str(tmp_path), session_id)
        assert len(llm.requests) == 3
        release.set()
        await task
        assert not host._sessions[session_id]._prompt_in_progress
    finally:
        release.set()
        await task
        await host.aclose()


@pytest.mark.asyncio
async def test_interrupted_cursor_replay_can_be_retried(tmp_path):
    host, llm, session_id, updates = await seeded(tmp_path)

    async def disconnect(*args, **kwargs):
        raise ConnectionError('disconnected')

    collect = host._conn.session_update
    host._conn.session_update = disconnect
    try:
        with pytest.raises(ConnectionError):
            await host.resume_session(str(tmp_path), session_id, replayFromTurnId='t2')
        assert session_id not in host._sessions
        host._conn.session_update = collect
        await host.resume_session(str(tmp_path), session_id, replayFromTurnId='t2')
        assert {update['_meta']['turnId'] for update in updates} == {'t2', 't3'}
    finally:
        await host.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(("request_id", "other_id"), [(42, "42"), ("42", 42), ("desktop:epoch:42", 42)])
async def test_cancel_load_by_request_id_releases_writer_before_resume(tmp_path, monkeypatch, request_id, other_id):
    host, llm, session_id, updates = await seeded(tmp_path)
    log = host._sessions[session_id].agent.session_log
    upstream_id = log.header["id"]
    storage_root = log.path.parent.parent
    loop = asyncio.get_running_loop()
    entered = asyncio.Event()
    release = Event()
    history_messages = SessionLog.history_messages

    def wait_before_first_update(log, *, events=None, checkpoint=None):
        if log.header["id"] == upstream_id:
            loop.call_soon_threadsafe(entered.set)
            while not release.wait(0.01):
                if checkpoint is not None:
                    checkpoint()
        return history_messages(log, events=events, checkpoint=checkpoint)

    monkeypatch.setattr(SessionLog, "history_messages", wait_before_first_update)
    replay = asyncio.create_task(host.load_session(str(tmp_path), session_id, replayRequestId=request_id))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        assert await host.ext_method("cancel_session_replay", {
            "sessionId": session_id, "requestId": other_id,
        }) == {"settled": True}
        assert not replay.done()
        with pytest.raises(SessionLogInUseError):
            SessionLog.open(storage_root, session_id=upstream_id, cwd=tmp_path)
        assert not updates

        receipt = await asyncio.wait_for(host.ext_method("cancel_session_replay", {
            "sessionId": session_id, "requestId": request_id, "_meta": {"org": ""},
        }), 5)
        assert receipt == {"settled": True}
        # Acquire the writer immediately after the cancellation receipt.
        SessionLog.open(storage_root, session_id=upstream_id, cwd=tmp_path).close()
        with pytest.raises(RequestError) as cancelled:
            await replay
        assert cancelled.value.data == {"code": "SESSION_REPLAY_CANCELLED"}
        assert not updates

        # Resume now reads original inputs to restore provenance as well.
        # Unblock disk reads only after proving cancellation released the writer.
        release.set()
        await host.resume_session(str(tmp_path), session_id)
        result = await host.prompt(session_id, [{"type": "text", "text": "follow-up"}], turnId="t4")
        assert result.stop_reason == "end_turn"
        assert len(llm.requests) == 4
        assert {"t1", "t2", "t3"} <= {
            message.input_facts["id"] for message in llm.requests[-1] if message.input_facts
        }
    finally:
        release.set()
        await asyncio.gather(replay, return_exceptions=True)
        await host.aclose()

@pytest.mark.asyncio
async def test_every_live_update_can_be_grouped_and_replayed_without_state_notifications(tmp_path):
    host = adapter(tmp_path, CaptureLLM())
    updates = []

    async def collect(session_id, update, **kwargs):
        updates.append(update.model_dump(by_alias=True, exclude_none=True))

    host._conn.session_update = collect
    try:
        sid = (await host.new_session(str(tmp_path))).session_id
        for meta in ({"turnId": "host-turn"}, {}):
            updates.clear()
            response = await host.prompt(sid, [{"type": "text", "text": "hello"}], **meta)
            turn = response.field_meta["usage"]["turnId"]
            if meta:
                assert turn == "host-turn"
            else:
                assert UUID(turn).version == 7
            assert any(u["sessionUpdate"] == "agent_message_chunk" for u in updates)
            assert all(u["_meta"]["turnId"] == turn and "turn_id" not in u["_meta"] for u in updates)
            updates.clear()
            await host.resume_session(str(tmp_path), sid, replayFromTurnId=turn)
            assert updates and all(u["_meta"]["replay"] and u["_meta"]["turnId"] == turn for u in updates)
    finally:
        await host.aclose()
