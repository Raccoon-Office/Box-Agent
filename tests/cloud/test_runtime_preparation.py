"""Exercise the real lease, SessionStore, runtime and log cache with an in-memory Mongo peer."""
import asyncio
import threading
from unittest.mock import Mock, patch

import pytest

from box_agent.cloud.backend import BackendError
from box_agent.cloud.database import SessionStore
from box_agent.cloud.delegation import SessionExecutor
from box_agent.session_log import SessionLogDurabilityError
from test_acp_exchange import send
from test_runtime import Model, backend_for, host


@pytest.fixture
async def chat(db, enqueue):
    records = []
    db.mongo = Mock()
    db.mongo.claim.side_effect = lambda *a, **kw: (1, len(records))
    db.mongo.read.side_effect = lambda lease, generation, start, end: records[start:end]

    def append(lease, generation, start, events):
        assert generation == 1 and start == len(records)
        records.extend(events)

    db.mongo.append.side_effect = append
    runtime = host(db, Model())
    api = backend_for(db, [])
    try:
        enqueue(text="first")
        first = db.start(db.claim("first", 60), 1)
        status, result = await runtime.run(SessionExecutor(api, first))
        assert status == "completed"
        db.finish(first, status, result)
        db.release(first.lease)
        runtime.cache.evict(all_logs=True)
        runtime.llm.requests.clear()
        db.mongo.reset_mock()
        enqueue(text="follow-up")
        batch = db.start(db.claim("next", 60), 1)
        yield runtime, SessionExecutor(api, batch)
    finally:
        runtime.cache.evict(all_logs=True)
        await api.close()


def block_read(db):
    loop = asyncio.get_running_loop()
    entered, release = asyncio.Event(), threading.Event()
    read = db.mongo.read.side_effect

    def blocked(*args):
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(5)
        return read(*args)

    db.mongo.read.side_effect = blocked
    return entered, release


async def test_cold_history_is_read_during_context_build_and_revocation_precedes_binding(chat, db, enqueue):
    runtime, executor = chat
    entered, release = block_read(db)
    original = runtime.contexts.build

    async def build(current):
        try:
            ctx = await original(current)
            assert ctx.memory
            await asyncio.wait_for(entered.wait(), 3)
            enqueue("memory.revoked", reason="privacy")
            return ctx
        finally:
            release.set()

    with patch.object(runtime.contexts, "build", build):
        status, result = await runtime.run(executor)
    assert status == "completed" and not executor.memory_allowed
    db.mongo.read.assert_called_once()
    messages = [m.content for m in runtime.llm.requests[0][0]]
    assert "first" in messages and "hello back" in messages and "follow-up" in messages
    assert "private-memory-marker" not in str(messages)
    db.finish(executor.batch, status, result)
    db.release(executor.batch.lease)
    enqueue(text="warm")
    warm = db.start(db.claim("warm", 60), 1)
    assert (await runtime.run(SessionExecutor(executor.backend, warm)))[0] == "completed"
    db.mongo.read.assert_called_once()


@pytest.mark.parametrize("reason", ["permission_denied", "stop", "cancel"])
async def test_unclaimed_reads_drain_and_close_without_grant_or_write(chat, db, enqueue, reason):
    runtime, executor = chat
    entered, release = block_read(db)
    built = asyncio.Event()
    opened = []
    original = SessionStore.open
    original_build = runtime.contexts.build

    def probe(store):
        log = original(store)
        opened.append(log)
        return log

    async def build(current):
        await asyncio.wait_for(entered.wait(), 3)
        if reason == "permission_denied":
            built.set()
            raise BackendError(reason)
        ctx = await original_build(current)
        built.set()
        return ctx

    with patch.object(SessionStore, "open", probe), patch.object(runtime.contexts, "build", build), \
            patch("box_agent.cloud.runtime.run_model") as grant:
        task = asyncio.create_task(runtime.run(executor))
        try:
            await asyncio.wait_for(built.wait(), 4)
            if reason == "cancel":
                # Both the normal wait and its cleanup can be cancelled.
                for _ in range(2):
                    task.cancel()
                    await asyncio.sleep(0)
                    assert not task.done()
            elif reason == "stop":
                enqueue("run.cancel", runId=executor.batch.run_id)
        finally:
            release.set()
        if reason == "stop":
            assert (await task)[0] == "cancelled"
        elif reason == "cancel":
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            with pytest.raises(BackendError, match=reason):
                await task
        grant.assert_not_called()
    assert len(opened) == 1 and opened[0]._closed
    assert not runtime.cache.items and not runtime._opening
    db.mongo.append.assert_not_called()


async def test_stop_before_build_skips_the_log_entirely(chat, db, enqueue):
    runtime, executor = chat
    enqueue("run.cancel", runId=executor.batch.run_id)
    assert (await runtime.run(executor))[0] == "cancelled"
    db.mongo.read.assert_not_called()
    db.mongo.append.assert_not_called()


async def test_stop_committed_during_input_without_a_hint_prevents_kernel_start(chat, enqueue):
    from box_agent.cloud.runtime import AgentSession

    runtime, executor = chat
    append = AgentSession.add_user_input

    async def stop_after_append(session, *args, **kwargs):
        await append(session, *args, **kwargs)
        with patch("cloud_db.wakeup.signal"):
            enqueue("run.cancel", runId=executor.batch.run_id)

    with (patch.object(AgentSession, "add_user_input", stop_after_append),
          patch("box_agent.cloud.runtime.AgentService.start") as start):
        assert (await runtime.run(executor))[0] == "cancelled"
        start.assert_not_called()
    assert not runtime.llm.requests


async def test_read_failure_propagates_without_model_or_partial_cache(chat, db):
    runtime, executor = chat
    db.mongo.read.side_effect = TimeoutError("cold read failed")
    with patch("box_agent.cloud.runtime.run_model") as grant, pytest.raises(TimeoutError, match="cold read failed"):
        await runtime.run(executor)
    grant.assert_not_called()
    assert not runtime._opening and not runtime.cache.items
    db.mongo.append.assert_not_called()


async def test_committed_retry_uses_only_the_log_and_never_rebuilds_context(chat, db):
    runtime, executor = chat
    runtime.cache.size = 0
    assert (await runtime.run(executor))[0] == "completed"
    assert not runtime.cache.items
    db.release(executor.batch.lease)  # Lost after log commit, before PG finish.
    retry = db.start(db.claim("recovery", 60), 1)
    assert retry.attempt == 2
    db.mongo.reset_mock()
    with patch.object(runtime.contexts, "build", side_effect=AssertionError("unexpected context")):
        assert await runtime.run(SessionExecutor(executor.backend, retry)) == (
            "completed", {"text": "hello back", "restored": True})
    db.mongo.read.assert_called_once()
    db.mongo.append.assert_not_called()
    assert len(runtime.llm.requests) == 1


def commits(db):
    return [[event["type"] for event in call.args[-1]] for call in db.mongo.append.call_args_list]


async def test_clean_followups_commit_the_resume_boundary_with_input_cold_and_warm(chat, db, scope):
    runtime, executor = chat
    status, result = await runtime.run(executor)
    assert status == "completed"
    assert commits(db)[0] == ["session/end-seed", "user/message"]
    db.finish(executor.batch, status, result)
    db.release(executor.batch.lease)
    db.mongo.reset_mock()
    event = send(db, scope, 3)
    batch = db.start(db.claim("warm", 60), 1)
    assert (await runtime.run(SessionExecutor(executor.backend, batch)))[0] == "completed"
    db.mongo.read.assert_not_called()
    assert commits(db)[0] == ["session/end-seed", "user/message"]
    seed, message = db.mongo.append.call_args_list[0].args[-1]
    assert message["seq"] == seed["seq"] + 1
    assert message["data"]["input_facts"]["id"] == event["eventId"]


async def test_invalid_followup_preserves_resume_boundary_only(chat, db):
    runtime, executor = chat
    with patch.object(runtime.profile, "input", side_effect=ValueError("invalid input")):
        with pytest.raises(ValueError, match="invalid input"):
            await runtime.run(executor)
    assert commits(db) == [["session/end-seed"]]
    assert not runtime.llm.requests and not runtime.cache.items


@pytest.mark.parametrize("cancelled", [True, False])
async def test_seed_only_flush_failure_preserves_owner_cancellation(chat, db, cancelled):
    runtime, executor = chat
    db.mongo.append.side_effect = TimeoutError("ambiguous")
    error = asyncio.CancelledError("owner cancelled") if cancelled else ValueError("invalid input")
    with patch.object(runtime.profile, "input", side_effect=error):
        with pytest.raises(asyncio.CancelledError if cancelled else SessionLogDurabilityError) as caught:
            await runtime.run(executor)
    if cancelled:
        assert caught.value is error
    assert commits(db) == [["session/end-seed"]]
    assert db._writers[executor.batch.lease].uncertain
    assert not runtime.llm.requests and not runtime.cache.items


async def test_unconfirmed_resume_and_input_commit_cannot_start_model_or_retry(chat, db):
    runtime, executor = chat
    opened = []
    original = SessionStore.open

    def probe(store):
        log = original(store)
        opened.append(log)
        return log

    db.mongo.append.side_effect = TimeoutError("ambiguous")
    with patch.object(SessionStore, "open", probe), pytest.raises(SessionLogDurabilityError):
        await runtime.run(executor)
    assert commits(db) == [["session/end-seed", "user/message"]]
    assert not opened[0].has_committed_input(executor.batch.events[0]["eventId"])
    assert db._writers[executor.batch.lease].uncertain
    assert not runtime.llm.requests and not runtime.cache.items


async def test_interrupted_step_is_repaired_before_followup_input(chat, db):
    runtime, executor = chat
    log = SessionStore(db, executor.batch.lease).open()
    log.append("turn/start", {"turn": 2})
    log.append("step/start", {"turn": 2, "step": 1})
    log.flush()
    log.close()
    db.mongo.reset_mock()
    assert (await runtime.run(executor))[0] == "completed"
    assert commits(db)[:2] == [["step/end", "turn/end", "session/end-seed"], ["user/message"]]
