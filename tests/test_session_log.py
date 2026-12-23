"""Behavior tests for the durable append-only Session Log."""

import asyncio
import json
import errno
import ntpath
import os
import posixpath
import subprocess
import sys
import threading
from contextlib import nullcontext
from types import SimpleNamespace

import pytest

import box_agent.session_log as session_log_module
from box_agent.schema import FunctionCall, Message, TokenUsage, ToolCall
from box_agent.session_log import (
    SessionLog,
    SessionLogCorrupted,
    SessionLogDurabilityError,
    SessionLogInUseError,
    SessionLogWorkspaceMismatch,
    run_session_write,
)


@pytest.mark.parametrize("failure_phase", ["before", "after"])
def test_failed_stream_close_retains_writer_until_explicit_retry(tmp_path, failure_phase):
    log = SessionLog.create(tmp_path, session_id="retry-close", cwd=tmp_path)
    original = log._handle

    class FailingClose:
        attempts = 0

        def __getattr__(self, name):
            return getattr(original, name)

        def close(self):
            self.attempts += 1
            if self.attempts == 1:
                if failure_phase == "after":
                    original.close()
                raise OSError(errno.EIO, "temporary stream close failure")
            original.close()

    handle = log._handle = FailingClose()
    try:
        with pytest.raises(OSError, match="temporary stream close failure"):
            log.close()
        assert not log._closed
        assert log.failed
        assert original.closed == (failure_phase == "after")
        with pytest.raises(SessionLogInUseError):
            SessionLog.open(tmp_path, session_id="retry-close", cwd=tmp_path)
        with pytest.raises(SessionLogDurabilityError):
            log.stage_ignorable("input/context", {})
        with pytest.raises(SessionLogDurabilityError):
            log.append("goal/change", {})
        log.close()
        log.close()
        assert log._closed and original.closed and handle.attempts == 2
        SessionLog.open(tmp_path, session_id="retry-close", cwd=tmp_path).close()
    finally:
        log.close()


@pytest.mark.parametrize("release_first", [False, True])
def test_failed_lock_close_can_be_retried_without_releasing_twice(tmp_path, monkeypatch, release_first):
    log = SessionLog.create(tmp_path, session_id="retry-unlock", cwd=tmp_path)
    release = session_log_module._release_writer_lock
    attempts = []

    def fail_once(handle):
        attempts.append(handle)
        if len(attempts) == 1:
            if release_first:
                release(handle)
            raise OSError(errno.EIO, "temporary lock close failure")
        release(handle)

    monkeypatch.setattr(session_log_module, "_release_writer_lock", fail_once)
    try:
        with pytest.raises(OSError, match="temporary lock close failure"):
            log.close()
        assert not log._closed and log._handle.closed
        log.close()
        log.close()
        assert log._closed and len(attempts) == 2
    finally:
        log.close()


@pytest.mark.asyncio
async def test_cancelled_checkpoint_keeps_its_place_until_disk_write_finishes(tmp_path, monkeypatch):
    log = SessionLog.create(tmp_path, session_id="ordered", cwd=tmp_path)
    entered = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()
    fsync = session_log_module._timed_fsync
    started = []

    def hold_first(fd):
        if started == ["first"]:
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(5)
        fsync(fd)

    def record(name):
        started.append(name)
        log.append("assistant/chunk", {"turn": 1, "step": 1, "kind": "text", "content": name})
        log.flush()

    monkeypatch.setattr(session_log_module, "_timed_fsync", hold_first)
    pending = []
    try:
        first = asyncio.create_task(run_session_write(log, record, "first"))
        pending.append(first)
        await asyncio.wait_for(entered.wait(), 3)
        for name in ("second", "cancelled in queue", "third"):
            pending.append(asyncio.create_task(run_session_write(log, record, name)))
        await asyncio.sleep(0)
        first.cancel()
        pending[2].cancel()
        await asyncio.sleep(0)
        first.cancel()
        await asyncio.sleep(0)
        assert not first.done()
        assert started == ["first"]
        release.set()
        results = await asyncio.gather(*pending, return_exceptions=True)
        assert isinstance(results[0], asyncio.CancelledError)
        assert isinstance(results[2], asyncio.CancelledError)
        assert results[1] is results[3] is None
    finally:
        release.set()
        await asyncio.gather(*pending, return_exceptions=True)
        log.close()

    reopened = SessionLog.open(tmp_path, session_id="ordered", cwd=tmp_path)
    try:
        assert [(e["seq"], e["data"]["content"]) for e in reopened.events] == [
            (0, "first"), (1, "second"), (2, "third"),
        ]
    finally:
        reopened.close()


@pytest.mark.parametrize("replace_surface", [False, True])
@pytest.mark.parametrize("cache_usage", [False, True])
def test_reopen_preserves_measured_context_and_request_only_fingerprints(tmp_path, replace_surface, cache_usage):
    from box_agent.kernel.context_engine import _fallback_context_estimate, capture_request_usage, request_input_tokens

    llm = SimpleNamespace(model="model", provider="openai", api_base="https://budget.invalid/v1",
                          estimate_text_tokens=lambda text: (len(text.encode("utf-8")) + 1) // 2)
    history = [Message(role="system", content="system"), Message(role="user", content="龘 " * 5_000)]
    overlay = Message(role="user", source="runtime", content="private-request-only-marker " * 20)
    usage = TokenUsage(prompt_tokens=1_000, completion_tokens=10, total_tokens=1_010)
    if cache_usage:
        usage.input_tokens = 800
        usage.cache_creation_input_tokens = 100
        usage.cache_read_input_tokens = 200
        usage.output_tokens = 10
    usage._request_snapshot = capture_request_usage([*history, overlay], len(history), [], llm)
    response = Message(role="assistant", content="answer", usage=usage)
    before = request_input_tokens([*history, response, overlay], {}, llm=llm)
    public_response = response.model_dump(mode="json", exclude_none=True)
    log = SessionLog.create(tmp_path, session_id="measured", cwd=tmp_path)
    if replace_surface:
        log.append_unlogged_messages([Message(role="user", content="old")], turn=1, step=1)
        log.replace_surface([history[1], response], turn=1, step=2)
    else:
        log.append_unlogged_messages([history[1], response], turn=1, step=1)
    path = log.path
    log.close()
    assert "private-request-only-marker" not in path.read_text()

    reopened = SessionLog.open(tmp_path, session_id="measured", cwd=tmp_path)
    try:
        restored = reopened.replay().messages
        assert request_input_tokens([history[0], *restored, overlay], {}, llm=llm) == before
        assert before == (1_110 if cache_usage else 1_010)
        assert request_input_tokens([history[0], *restored], {}, llm=llm) == (
            before - _fallback_context_estimate([overlay], {}, llm=llm)
        )
        assert restored[-1].model_dump(mode="json", exclude_none=True) == public_response
        assert restored[-1].usage._request_snapshot == usage._request_snapshot
        assert reopened.append_unlogged_messages(restored, turn=2, step=1) == []
        changed_system = history[0].model_copy(update={"content": "new policy " * 1_000})
        assert request_input_tokens([changed_system, *restored, overlay], {}, llm=llm) > before + 4_000
        added_tool = SimpleNamespace(to_openai_schema=lambda: {"description": "tool schema " * 1_000})
        assert request_input_tokens([history[0], *restored, overlay], {"new": added_tool}, llm=llm) > before + 4_000
        llm.model = "different-model"
        assert request_input_tokens([history[0], *restored, overlay], {}, llm=llm) > 10_000
    finally:
        reopened.close()


def test_replay_recounts_input_when_legacy_snapshot_cannot_price_a_removed_overlay(tmp_path):
    from dataclasses import replace
    from box_agent.kernel.context_engine import capture_request_usage, request_input_tokens

    route = SimpleNamespace(model="primary")
    user = Message(role="user", content="hello")
    overlay = Message(role="user", source="runtime", content="temporary note " * 10)
    usage = TokenUsage(prompt_tokens=200, completion_tokens=8, total_tokens=208)
    usage._request_snapshot = replace(capture_request_usage([user, overlay], 1, [], route), local_input_tokens=None)
    log = SessionLog.create(tmp_path, session_id="legacy-usage", cwd=tmp_path)
    try:
        log.append_unlogged_messages([user, Message(role="assistant", content="ok", usage=usage)], turn=1, step=1)
        restored = log.replay().messages
        assert restored[-1].usage._request_snapshot.local_input_tokens is None
        assert request_input_tokens(restored, {}, llm=route) == request_input_tokens(
            [user, Message(role="assistant", content="ok")], {}, llm=route,
        )
        assert request_input_tokens([*restored, overlay], {}, llm=route) == 208
    finally:
        log.close()


@pytest.mark.parametrize(("fields", "known_input"), [
    ({"total_tokens": 100}, 0),
    ({"total_tokens": 100, "prompt_tokens": 80, "completion_tokens": 10}, 80),
])
def test_replay_preserves_openai_total_and_known_input_separately(tmp_path, fields, known_input):
    from box_agent.kernel.context_engine import capture_request_usage, reported_input_tokens
    from box_agent.llm.openai_client import _token_usage_from_openai

    route = SimpleNamespace(model="primary")
    history = [Message(role="user", content="hello")]
    usage = _token_usage_from_openai(fields)
    usage._request_snapshot = capture_request_usage(history, len(history), [], route)
    history.append(Message(role="assistant", content="ok", usage=usage))
    log = SessionLog.create(tmp_path, session_id="openai-usage", cwd=tmp_path)
    try:
        log.append_unlogged_messages(history, turn=1, step=1)
        restored = log.replay().messages[-1].usage
        assert restored.context_tokens == usage.context_tokens == 100
        assert reported_input_tokens(restored) == known_input
    finally:
        log.close()


@pytest.mark.parametrize("corruption", [
    "missing", "future_version", "boolean_count", "negative_output", "bad_fingerprint",
    "changed_count", "changed_route", "changed_response", "changed_usage", "invalid_unicode",
])
def test_reopen_ignores_unusable_context_measurements_without_losing_history(tmp_path, corruption):
    from box_agent.kernel.context_engine import capture_request_usage, request_input_tokens

    llm = SimpleNamespace(model="model", estimate_text_tokens=lambda text: len(text))
    user = Message(role="user", content="long history " * 1_000)
    usage = TokenUsage(prompt_tokens=100, completion_tokens=10, total_tokens=110)
    usage._request_snapshot = capture_request_usage([user], 1, [], llm)
    log = SessionLog.create(tmp_path, session_id="invalid-measurement", cwd=tmp_path)
    log.append_unlogged_messages([user, Message(role="assistant", content="answer", usage=usage)], turn=1, step=1)
    path = log.path
    log.close()

    records = [json.loads(line) for line in path.read_text().splitlines()]
    data = next(record["data"] for record in records if record.get("type") == "assistant/message")
    metadata = data["contextUsage"]
    if corruption == "missing":
        del data["contextUsage"]
    elif corruption == "future_version":
        metadata["version"] = 2
    elif corruption == "boolean_count":
        metadata["contextTokens"] = True
    elif corruption == "negative_output":
        metadata["outputTokens"] = -1
    elif corruption == "bad_fingerprint":
        metadata["history"] = ["invalid"]
    elif corruption == "changed_count":
        metadata["contextTokens"] += 1
    elif corruption == "changed_route":
        metadata["route"] = "sha256:" + "0" * 64
    elif corruption == "changed_response":
        data["message"]["content"] = "changed answer"
    elif corruption == "invalid_unicode":
        metadata["extra"] = "\ud800"
    else:
        data["message"]["usage"]["prompt_tokens"] += 1
    path.write_text("".join(json.dumps(record) + "\n" for record in records))

    reopened = SessionLog.open(tmp_path, session_id="invalid-measurement", cwd=tmp_path, recover=True)
    try:
        restored = reopened.replay().messages
        assert len(restored) == 2
        assert restored[0] == user
        assert restored[-1].usage._request_snapshot is None
        assert request_input_tokens(restored, {}, llm=llm) > 10_000
    finally:
        reopened.close()


def test_replay_uses_latest_active_measurement_and_compaction_clears_it(tmp_path):
    from box_agent.kernel.context_engine import capture_request_usage, request_input_tokens

    llm = SimpleNamespace(model="model", estimate_text_tokens=lambda text: len(text))
    messages = [Message(role="user", content="history " * 1_000)]
    log = SessionLog.create(tmp_path, session_id="measurement-timeline", cwd=tmp_path)
    checkpoints = []
    for turn in range(1, 4):
        usage = TokenUsage(prompt_tokens=100 * turn, completion_tokens=10, total_tokens=100 * turn + 10)
        usage._request_snapshot = capture_request_usage(messages, len(messages), [], llm)
        # The live loop retains only its latest snapshot; this must not rewrite
        # older persisted messages merely because their private state changed.
        for message in messages:
            if message.usage is not None:
                message.usage._request_snapshot = None
        messages.append(Message(role="assistant", content=f"answer {turn}", usage=usage))
        appended = log.append_unlogged_messages(messages, turn=turn, step=1)
        assert all(event["surfaceOp"] == "append" for event in appended)
        checkpoints.append(appended[-1]["seq"])
    log.close()

    reopened = SessionLog.open(tmp_path, session_id="measurement-timeline", cwd=tmp_path)
    try:
        restored = reopened.replay().messages
        assert [message.usage._request_snapshot is not None for message in restored[1:]] == [False, False, True]
        assert request_input_tokens(restored, {}, llm=llm) == 310
        assert reopened.append_unlogged_messages(restored, turn=4, step=1) == []
        reopened.append("history/revise", {
            "revision_id": "r2", "previous_revision_id": "initial", "turn_id": "t4",
            "restore_through_seq": checkpoints[0],
        })
        revised = reopened.replay().messages
        assert len(revised) == 2
        assert request_input_tokens(revised, {}, llm=llm) == 110
        assert reopened.append_unlogged_messages(revised, turn=4, step=1) == []
        compacted = [
            Message(role="user", source="runtime", content="summary " * 50),
            revised[-1].model_copy(update={"usage": None, "request_only_input_tokens": 0}),
        ]
        reopened.replace_surface(compacted, turn=4, step=1)
        assert reopened.append_unlogged_messages(compacted, turn=4, step=1) == []
    finally:
        reopened.close()

    compacted_log = SessionLog.open(tmp_path, session_id="measurement-timeline", cwd=tmp_path)
    try:
        restored = compacted_log.replay().messages
        assert restored == compacted
        assert request_input_tokens(restored, {}, llm=llm) > 310
    finally:
        compacted_log.close()


def test_message_reconciliation_leaves_old_measurements_to_session_recovery(tmp_path, monkeypatch):
    from box_agent.kernel.context_engine import capture_request_usage, request_input_tokens

    llm = SimpleNamespace(model="model", estimate_text_tokens=lambda text: len(text))
    question = Message(role="user", content="question")
    usage = TokenUsage(input_tokens=800, output_tokens=10, total_tokens=810)
    usage._request_snapshot = capture_request_usage([question], 1, [], llm)
    answer = Message(role="assistant", content="answer", usage=usage)
    log = SessionLog.create(tmp_path, session_id="reconcile-measurement", cwd=tmp_path)
    try:
        log.append_unlogged_messages([question, answer], turn=1, step=1)
        log.flush()
    finally:
        log.close()

    reopened = SessionLog.open(tmp_path, session_id="reconcile-measurement", cwd=tmp_path)
    restored = reopened.replay().messages
    restore_usage = session_log_module._restore_context_usage
    restored_measurements = []

    def track_restore(message, metadata):
        if metadata is not None:
            restored_measurements.append(message.content)
        restore_usage(message, metadata)

    monkeypatch.setattr(session_log_module, "_restore_context_usage", track_restore)
    followup = Message(role="user", content="follow-up")
    try:
        assert reopened.append_unlogged_messages(restored, turn=2, step=1) == []
        [event] = reopened.append_unlogged_messages([*restored, followup], turn=2, step=1)
        assert event["surfaceOp"] == "append"
        assert restored_measurements == []
        reopened.flush()
    finally:
        reopened.close()

    reloaded = SessionLog.open(tmp_path, session_id="reconcile-measurement", cwd=tmp_path)
    try:
        recovered = reloaded.replay().messages
        assert recovered == [*restored, followup]
        assert recovered[1].usage._request_snapshot == usage._request_snapshot
        assert request_input_tokens(recovered[:2], {}, llm=llm) == 810
        assert "answer" in restored_measurements
    finally:
        reloaded.close()


@pytest.mark.parametrize(("data", "surface_op", "error"), [
    ({"role": "user"}, "append", "invalid message"),
    ({"role": "user", "content": "bad"}, "unknown", "invalid surfaceOp"),
    ({"role": "user", "content": "bad"}, {"op": "replace", "start": 0, "end": 99}, "missing node"),
])
def test_reconciliation_rejects_corrupt_surface_even_after_reset(tmp_path, data, surface_op, error):
    log = SessionLog.create(tmp_path, session_id="malformed-surface", cwd=tmp_path)
    try:
        first = Message(role="user", content="known prefix")
        log.append_unlogged_messages([first], turn=1, step=1)
        assert log.append_unlogged_messages([first], turn=1, step=1) == []
        log.append("user/message", data, surface_op=surface_op)
        log.reset_surface(reason="reset does not hide malformed events")
        # A partial refresh from a valid prefix must also fail on subsequent calls.
        for _ in range(2):
            with pytest.raises(SessionLogCorrupted, match=error):
                log.append_unlogged_messages([], turn=2, step=1)
    finally:
        log.close()


def test_reconciliation_uses_persisted_message_after_caller_mutation(tmp_path):
    log = SessionLog.create(tmp_path, session_id="surface-ownership", cwd=tmp_path)
    first = Message(role="user", content=[{"type": "text", "text": "persisted"}])
    try:
        payload = first.model_dump(mode="json", exclude_none=True)
        event = log.append("user/message", payload, surface_op="append")
        assert log.append_unlogged_messages([first], turn=1, step=1) == []

        event["data"]["content"][0]["text"] = "changed by caller"
        log.history_messages()[0][2]["content"][0]["text"] = "changed by history reader"

        assert log.append_unlogged_messages([first], turn=1, step=1) == []
        assert log.replay().messages == [first]
    finally:
        log.close()


def test_failed_message_append_does_not_enter_recovered_surface(tmp_path, monkeypatch):
    before = Message(role="user", content="committed prefix")
    followup = Message(role="assistant", content="answer")
    log = SessionLog.create(tmp_path, session_id="append-failure", cwd=tmp_path)
    try:
        log.append_unlogged_messages([before], turn=1, step=1)
        log.flush()
        assert log.append_unlogged_messages([before], turn=1, step=1) == []
        original_size = log.path.stat().st_size

        def fail_write(_):
            raise OSError(errno.ENOSPC, "disk full")

        with monkeypatch.context() as patch:
            patch.setattr(log._handle, "write", fail_write)
            with pytest.raises(SessionLogDurabilityError, match="session log append failed"):
                log.append_unlogged_messages([before, followup], turn=1, step=1)
        assert log.failed
        assert log.path.stat().st_size == original_size
    finally:
        log.close()

    reopened = SessionLog.open(tmp_path, session_id="append-failure", cwd=tmp_path)
    try:
        assert reopened.replay().messages == [before]
        [reply] = reopened.append_unlogged_messages([before, followup], turn=1, step=1)
        assert reply["type"] == "assistant/message" and reply["surfaceOp"] == "append"
        reopened.flush()
        assert reopened.replay().messages == [before, followup]
    finally:
        reopened.close()


def test_history_revision_restores_tool_pairs_and_all_prefix_state_after_reopen(tmp_path):
    log = SessionLog.create(tmp_path, session_id="revision", cwd=tmp_path)
    pair = [
        Message(role="user", content="kept"),
        Message(role="assistant", content="", tool_calls=[ToolCall(
            id="call-1", type="function",
            function=FunctionCall(name="read_file", arguments={"path": "a.txt"}),
        )]),
        Message(role="tool", content="kept-result", tool_call_id="call-1"),
        Message(role="assistant", content="kept-answer"),
    ]
    log.append("turn/start", {"turn": 1})
    log.append_unlogged_messages(pair, turn=1, step=1)
    for kind, key, value in [
        ("goal/change", "goal", {"objective": "kept-goal"}),
        ("plan/write", "plan", {"title": "kept-plan"}),
        ("todo/write", "todos", [{"title": "kept-todo"}]),
        ("skill/change", "skills", [{"name": "kept-skill"}]),
    ]:
        log.append(kind, {key: value})
    cutoff = log.append("turn/end", {"turn": 1})["seq"]
    expected = log.replay()
    log.append("turn/start", {"turn": 2})
    log.append_unlogged_messages([*pair, Message(role="user", content="discarded")], turn=2, step=1)
    log.append("goal/change", {"goal": {"objective": "future-goal"}})
    log.append("plan/write", {"plan": None})
    log.append("todo/write", {"todos": []})
    log.append("skill/change", {"skills": []})
    log.replace_surface([Message(role="user", content="future-summary")], turn=2, step=1)
    log.append("turn/end", {"turn": 2})
    log.append("history/revise", {
        "revision_id": "r2", "previous_revision_id": "initial", "turn_id": "t3",
        "restore_through_seq": cutoff,
    })
    replacement = Message(role="user", content="edited")
    log.append("turn/start", {"turn": 3})
    log.append_unlogged_messages([*expected.messages, replacement], turn=3, step=None)
    log.append("turn/end", {"turn": 3})
    log.flush()
    original = log.path.read_text(encoding="utf-8")
    log.close()
    reopened = SessionLog.open(tmp_path, session_id="revision", cwd=tmp_path, recover=True)
    try:
        actual = reopened.replay()
        assert actual.messages == [*expected.messages, replacement]
        assert actual.goal == expected.goal
        assert actual.plan == expected.plan
        assert actual.todos == expected.todos
        assert actual.skills == expected.skills
        assert "future-summary" in original
        assert reopened.next_turn_number() == 4
        assert reopened.repair_interrupted_turn() == []
    finally:
        reopened.close()


def test_invalid_history_revision_cannot_be_recovered_as_an_empty_log(tmp_path):
    log = SessionLog.create(tmp_path, session_id="bad-revision", cwd=tmp_path)
    log.append("history/revise", {
        "revision_id": "r2", "previous_revision_id": "initial", "turn_id": "t2",
        "restore_through_seq": 100,
    })
    log.flush()
    path = log.path
    before = path.read_bytes()
    log.close()
    with pytest.raises(SessionLogCorrupted, match="revision"):
        SessionLog.open(tmp_path, session_id="bad-revision", cwd=tmp_path, recover=True)
    assert path.read_bytes() == before


def test_session_log_rejects_second_writer_until_owner_closes(tmp_path):
    owner = SessionLog.create(tmp_path, session_id="single-writer", cwd=tmp_path)

    with pytest.raises(SessionLogInUseError, match="already has an active writer"):
        SessionLog.open(tmp_path, session_id="single-writer", cwd=tmp_path)

    owner.close()
    successor = SessionLog.open(tmp_path, session_id="single-writer", cwd=tmp_path)
    successor.close()


def test_open_or_create_reports_new_then_resumed_session(tmp_path):
    first = SessionLog.open_or_create(
        tmp_path,
        session_id="open-or-create",
        cwd=tmp_path,
        origin="cli",
    )
    assert first.resumed is False
    first.log.close()

    second = SessionLog.open_or_create(
        tmp_path,
        session_id="open-or-create",
        cwd=tmp_path,
        origin="acp",
    )
    assert second.resumed is True
    assert second.log.header["origin"] == "cli"
    second.log.close()


def test_session_log_writer_ownership_is_released_when_process_exits(tmp_path):
    created = SessionLog.create(
        tmp_path,
        session_id="process-owner",
        cwd=tmp_path,
    )
    created.close()
    script = """
import os
import sys
from box_agent.session_log import SessionLog

log = SessionLog.open(sys.argv[1], session_id="process-owner", cwd=sys.argv[1])
print("ready", flush=True)
sys.stdin.readline()
os._exit(0)
"""
    owner = subprocess.Popen(
        [sys.executable, "-c", script, os.fspath(tmp_path)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert owner.stdout is not None
        assert owner.stdout.readline() == "ready\n"
        with pytest.raises(SessionLogInUseError):
            SessionLog.open(tmp_path, session_id="process-owner", cwd=tmp_path)

        assert owner.stdin is not None
        owner.stdin.write("exit\n")
        owner.stdin.flush()
        assert owner.wait(timeout=30) == 0

        successor = SessionLog.open(tmp_path, session_id="process-owner", cwd=tmp_path)
        successor.close()
    finally:
        if owner.poll() is None:
            owner.kill()
            owner.wait(timeout=30)


def test_session_log_does_not_repair_tail_without_writer_ownership(tmp_path):
    owner = SessionLog.create(tmp_path, session_id="locked-tail", cwd=tmp_path)
    owner.flush()
    with owner.path.open("ab") as external_writer:
        external_writer.write(b'{"type":"turn/start"')
    torn_bytes = owner.path.read_bytes()

    with pytest.raises(SessionLogInUseError):
        SessionLog.open(tmp_path, session_id="locked-tail", cwd=tmp_path)

    assert owner.path.read_bytes() == torn_bytes
    owner.close()
    successor = SessionLog.open(tmp_path, session_id="locked-tail", cwd=tmp_path)
    successor.close()
    assert owner.path.read_bytes().endswith(b"\n")


def test_session_log_replays_a_durable_user_message(tmp_path):
    log = SessionLog.create(
        tmp_path,
        session_id="product-session-1",
        cwd=tmp_path,
    )
    log.append(
        "user/message",
        Message(role="user", content="keep this context").model_dump(
            mode="json",
            exclude_none=True,
        ),
        surface_op="append",
    )
    log.flush()
    path = log.path
    log.close()

    restored = SessionLog.open(
        tmp_path,
        session_id="product-session-1",
        cwd=tmp_path,
    )

    assert path.name == "session.jsonl"
    assert restored.header["id"] == "product-session-1"
    assert restored.replay().messages == [
        Message(role="user", content="keep this context")
    ]
    restored.close()


def test_legacy_assistant_chunks_are_preserved_without_entering_replay_history(tmp_path):
    session_id = "legacy-chunks"
    log = SessionLog.create(tmp_path, session_id=session_id, cwd=tmp_path)
    for kind, content in [("thinking", "older reasoning"), ("text", "older partial text")]:
        log.append("assistant/chunk", {"turn": 1, "step": 1, "kind": kind, "content": content})
    response = Message(role="assistant", content="committed response")
    log.append_unlogged_messages([response], turn=1, step=1)
    log.close()
    original = log.path.read_bytes()

    restored = SessionLog.open(tmp_path, session_id=session_id, cwd=tmp_path)
    try:
        assert [event["type"] for event in restored.events] == [
            "assistant/chunk", "assistant/chunk", "assistant/message",
        ]
        assert restored.replay().messages == [response]
        assert [message for _, message, _ in restored.history_messages()] == [response]
    finally:
        restored.close()
    assert log.path.read_bytes() == original


def test_session_log_rejects_workspace_change_without_mutating_log(tmp_path):
    root = tmp_path / "sessions"
    workspace = tmp_path / "workspace"
    other_workspace = tmp_path / "other-workspace"
    workspace.mkdir()
    other_workspace.mkdir()
    log = SessionLog.create(root, session_id="fixed-cwd", cwd=workspace)
    log.append(
        "user/message",
        Message(role="user", content="keep me").model_dump(mode="json"),
        surface_op="append",
    )
    log.flush()
    path = log.path
    log.close()
    before = path.read_bytes()

    with pytest.raises(SessionLogWorkspaceMismatch, match="immutable workspace"):
        SessionLog.open(root, session_id="fixed-cwd", cwd=other_workspace)

    assert path.read_bytes() == before
    restored = SessionLog.open(root, session_id="fixed-cwd", cwd=workspace)
    assert restored.replay().messages == [Message(role="user", content="keep me")]
    restored.close()


def test_session_log_rejects_symlink_alias_for_same_workspace(tmp_path):
    root = tmp_path / "sessions"
    workspace = tmp_path / "workspace"
    alias = tmp_path / "workspace-alias"
    workspace.mkdir()
    try:
        alias.symlink_to(workspace, target_is_directory=True)
    except OSError as exc:
        if (getattr(exc, "winerror", None) == 1314
                or exc.errno in {errno.EPERM, errno.EACCES, errno.ENOSYS, errno.ENOTSUP}):
            pytest.skip(f"filesystem cannot create directory symlinks: {exc}")
        raise
    log = SessionLog.create(root, session_id="fixed-cwd-alias", cwd=workspace)
    log.close()

    before = log.path.read_bytes()
    with pytest.raises(SessionLogWorkspaceMismatch, match="immutable workspace"):
        SessionLog.open(root, session_id="fixed-cwd-alias", cwd=alias)
    assert log.path.read_bytes() == before


def test_session_log_accepts_only_equivalent_cwd_syntax(tmp_path):
    root = tmp_path / "sessions"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    equivalent = os.path.join(os.fspath(workspace), "unused", os.pardir)
    log = SessionLog.create(root, session_id="normalized-cwd", cwd=equivalent)
    log.close()

    restored = SessionLog.open(root, session_id="normalized-cwd", cwd=workspace)
    assert restored.header["cwd"] == os.path.normcase(os.path.abspath(workspace))
    restored.close()


@pytest.mark.parametrize(
    "path_module,stored_cwd,requested_cwd,matches",
    [
        (ntpath, r"D:\Workspace", r"D:\Workspace", True),
        (ntpath, r"D:\Workspace", r"d:\workspace", True),
        (ntpath, r"d:\workspace", r"D:\Workspace", True),
        (ntpath, r"D:\Workspace", r"D:\Other", False),
        (ntpath, r"D:\Workspace", r"E:\Workspace", False),
        (posixpath, "/Workspace", "/Workspace", True),
        (posixpath, "/Workspace", "/workspace", False),
    ],
)
def test_session_log_restores_legacy_workspace_without_rewriting_header(
    tmp_path, monkeypatch, path_module, stored_cwd, requested_cwd, matches
):
    # Exercise platform path rules while keeping real host filesystem/lock APIs.
    platform_os = SimpleNamespace(**vars(os))
    platform_os.path = path_module
    monkeypatch.setattr(session_log_module, "os", platform_os)
    log = SessionLog.create(tmp_path, session_id="legacy-cwd", cwd=stored_cwd)
    log.header["cwd"] = stored_cwd
    try:
        with nullcontext() if matches else pytest.raises(SessionLogWorkspaceMismatch):
            log.assert_workspace(requested_cwd)
        assert log.header["cwd"] == stored_cwd
    finally:
        log.close()

    # Older releases stored the resolved path without normalizing its case.
    header = json.loads(log.path.read_text(encoding="utf-8"))
    header["cwd"] = stored_cwd
    log.path.write_text(json.dumps(header) + "\n", encoding="utf-8")
    before = log.path.read_bytes()
    with nullcontext() if matches else pytest.raises(SessionLogWorkspaceMismatch):
        restored = SessionLog.open(
            tmp_path, session_id="legacy-cwd", cwd=requested_cwd
        )
        try:
            assert restored.header["cwd"] == stored_cwd
        finally:
            restored.close()
    assert log.path.read_bytes() == before


def test_replay_and_history_preserve_messages_with_legacy_workflow_text(tmp_path):
    log = SessionLog.create(tmp_path, session_id="legacy-workflow", cwd=tmp_path)
    messages = [
        "Please explain [Post-Compaction Workflow Checkpoint] to me.",
        "[Post-Compaction Workflow Checkpoint]\n\nlegacy state",
        (
            "The host runtime supplied the following internal state update while the "
            "current task was running.\n\n"
            "Runtime state update:\nCONTROLLED_PRESENTATION_STAGE=scaffold"
        ),
        (
            "The user sent the following message while the current task was already "
            "running.\n\n"
            "Mid-turn user message:\n[BOX_AGENT_EXTERNAL_SKILL_CHECKPOINT]"
        ),
        (
            "The host runtime supplied the following internal state update while the "
            "current task was running.\n\nRuntime state update:\nordinary generic state"
        ),
    ]
    for content in messages:
        log.append(
            "user/message",
            Message(role="user", content=content).model_dump(mode="json"),
            surface_op="append",
        )
    log.flush()
    log.close()

    restored = SessionLog.open(
        tmp_path,
        session_id="legacy-workflow",
        cwd=tmp_path,
    )

    assert [message.content for message in restored.replay().messages] == messages
    assert [message.content for _, message, _ in restored.history_messages()] == messages
    restored.close()


def test_session_log_truncates_only_an_incomplete_final_record(tmp_path):
    log = SessionLog.create(tmp_path, session_id="crash-tail", cwd=tmp_path)
    log.append(
        "user/message",
        Message(role="user", content="committed").model_dump(
            mode="json",
            exclude_none=True,
        ),
        surface_op="append",
    )
    log.flush()
    path = log.path
    log.close()
    with path.open("ab") as handle:
        handle.write(b'{"type":"assistant/message"')

    restored = SessionLog.open(tmp_path, session_id="crash-tail", cwd=tmp_path)

    assert restored.replay().messages == [Message(role="user", content="committed")]
    restored.close()
    assert path.read_bytes().endswith(b"\n")


def test_session_log_rejects_corruption_before_the_final_record(tmp_path):
    log = SessionLog.create(tmp_path, session_id="middle-corrupt", cwd=tmp_path)
    log.append(
        "user/message",
        Message(role="user", content="first").model_dump(mode="json"),
        surface_op="append",
    )
    log.append(
        "user/message",
        Message(role="user", content="second").model_dump(mode="json"),
        surface_op="append",
    )
    log.flush()
    path = log.path
    log.close()
    lines = path.read_bytes().splitlines(keepends=True)
    path.write_bytes(lines[0] + b"not-json\n" + lines[2])

    for _ in range(2):
        with pytest.raises(SessionLogCorrupted, match="record 1"):
            SessionLog.open(tmp_path, session_id="middle-corrupt", cwd=tmp_path)


def test_session_log_rejects_non_contiguous_seq_and_second_header(tmp_path):
    seq_log = SessionLog.create(tmp_path, session_id="bad-seq", cwd=tmp_path)
    seq_log.append("turn/start", {"turn": 1})
    seq_log.flush()
    seq_path = seq_log.path
    seq_log.close()
    records = seq_path.read_text(encoding="utf-8").splitlines()
    event = json.loads(records[1])
    event["seq"] = 4
    records[1] = json.dumps(event)
    seq_path.write_text("\n".join(records) + "\n", encoding="utf-8")

    with pytest.raises(SessionLogCorrupted, match="non-contiguous seq"):
        SessionLog.open(tmp_path, session_id="bad-seq", cwd=tmp_path)

    header_log = SessionLog.create(tmp_path, session_id="second-header", cwd=tmp_path)
    header_log.append("session", {"id": "second-header"})
    header_log.flush()
    header_log.close()

    with pytest.raises(SessionLogCorrupted, match="unknown required event"):
        SessionLog.open(tmp_path, session_id="second-header", cwd=tmp_path)


def test_surface_replacement_restores_compacted_context_without_deleting_history(
    tmp_path,
):
    log = SessionLog.create(tmp_path, session_id="compacted", cwd=tmp_path)
    first = log.append(
        "user/message",
        Message(role="user", content="large request").model_dump(mode="json"),
        surface_op="append",
    )
    second = log.append(
        "assistant/message",
        {
            "turn": 1,
            "step": 1,
            "message": Message(role="assistant", content="large response").model_dump(
                mode="json"
            ),
        },
        surface_op="append",
    )
    log.append(
        "user/message",
        Message(role="user", content="summary checkpoint").model_dump(mode="json"),
        surface_op={"op": "replace", "start": first["seq"], "end": second["seq"]},
        source_event_seqs=[first["seq"], second["seq"]],
    )
    log.flush()
    log.close()

    restored = SessionLog.open(tmp_path, session_id="compacted", cwd=tmp_path)

    assert restored.replay().messages == [
        Message(role="user", content="summary checkpoint")
    ]
    assert [event["type"] for event in restored.events] == [
        "user/message",
        "assistant/message",
        "user/message",
    ]
    restored.close()


def test_surface_reset_clears_replayed_surface_without_deleting_audit_history(tmp_path):
    log = SessionLog.create(tmp_path, session_id="reset", cwd=tmp_path)
    log.append(
        "user/message",
        Message(role="user", content="before reset").model_dump(mode="json"),
        surface_op="append",
    )
    log.reset_surface(reason="cli_clear")
    log.append(
        "user/message",
        Message(role="user", content="after reset").model_dump(mode="json"),
        surface_op="append",
    )
    log.close()

    restored = SessionLog.open(tmp_path, session_id="reset", cwd=tmp_path)
    assert restored.replay().messages == [
        Message(role="user", content="after reset")
    ]
    assert [event["type"] for event in restored.events] == [
        "user/message",
        "surface/reset",
        "user/message",
    ]
    restored.close()


def test_compaction_replacement_commits_exact_new_surface_and_keeps_old_events(
    tmp_path,
):
    log = SessionLog.create(tmp_path, session_id="exact-compaction", cwd=tmp_path)
    old_messages = [
        Message(role="user", content="large request"),
        Message(role="assistant", content="large response"),
    ]
    log.append_unlogged_messages(old_messages, turn=1, step=1)
    old_event_count = len(log.events)

    new_messages = [
        Message(role="user", content="summary"),
        Message(role="user", content="recent request"),
        Message(role="assistant", content="recent response"),
    ]
    replacement = log.replace_surface(
        new_messages,
        turn=1,
        step=2,
    )
    log.flush()

    assert log.replay().messages == new_messages
    assert len(log.events) == old_event_count + len(new_messages)
    assert replacement[0]["surfaceOp"] == {
        "op": "replace",
        "start": 0,
        "end": 1,
    }
    assert replacement[0]["sourceEventSeqs"] == [0, 1]
    log.close()


def test_user_message_source_is_persisted_and_replayed(tmp_path):
    log = SessionLog.create(tmp_path, session_id="message-source", cwd=tmp_path)
    log.append_unlogged_messages(
        [
            Message(role="user", content="real request", source="user"),
            Message(role="user", content="runtime update", source="runtime"),
        ],
        turn=1,
        step=1,
    )
    log.flush()

    records = [event for event in log.events if event["type"] == "user/message"]
    assert [event["data"]["source"] for event in records] == ["user", "runtime"]
    assert [message.source for message in log.replay().messages] == ["user", "runtime"]
    log.close()


def test_single_surface_edit_uses_projected_position_and_preserves_original_history(tmp_path):
    log = SessionLog.create(tmp_path, session_id="single-edit", cwd=tmp_path)
    legacy = Message(role="user", content="[Post-Compaction Workflow Checkpoint] old")
    first = Message(role="tool", name="read", tool_call_id="reused", content="first result")
    second = first.model_copy(update={"content": "second result"})
    tail = Message(role="user", content="follow up")
    image = {"imageId": "i1", "source": "image_inspect"}
    log.queue_message_images(second, [image])
    _, _, target, _ = log.append_unlogged_messages([legacy, first, second, tail], turn=1, step=1)
    images = log.replay().images
    edit = {"reason": "tool_result_budget", "persistedPath": "results/tool.txt", "originalChars": 13}
    preview = second.model_copy(update={"content": "preview"})
    updated = [legacy, first, preview, tail]
    try:
        event = log.replace_surface_message(2, preview, turn=2, step=3, edit=edit)
        assert event["type"] == "tool/result"
        assert event["surfaceOp"] == {"op": "replace", "start": target["seq"], "end": target["seq"]}
        assert event["sourceEventSeqs"] == [target["seq"]]
        assert event["data"] == {
            "message": preview.model_dump(mode="json", exclude_none=True), "turn": 2, "step": 3,
            "surfaceDerived": True, "images": [image], "edit": edit,
        }
        assert log.replay().messages == updated
        assert log.append_unlogged_messages(updated, turn=2, step=3) == []
        replacement = log.replace_surface_message(2, second, turn=2, step=4, edit={"reason": "undo"})
        assert replacement["sourceEventSeqs"] == [event["seq"]]
        log.flush()
    finally:
        log.close()

    reopened = SessionLog.open(tmp_path, session_id="single-edit", cwd=tmp_path)
    try:
        assert reopened.replay(through_seq=event["seq"]).messages == updated
        assert reopened.replay().messages == [legacy, first, second, tail]
        assert reopened.replay().images == images
        assert [msg for _, msg, _ in reopened.history_messages()] == [legacy, first, second, tail]
    finally:
        reopened.close()


@pytest.mark.parametrize(("index", "update"), [
    (-1, {}), (1, {}), (0, {"role": "assistant"}), (0, {"tool_call_id": "different"}),
    (0, {"name": "other_tool"}),
])
def test_invalid_single_surface_edit_leaves_log_intact(tmp_path, index, update):
    log = SessionLog.create(tmp_path, session_id="invalid-single-edit", cwd=tmp_path)
    original = Message(role="tool", content="raw", name="read", tool_call_id="call")
    try:
        log.append_unlogged_messages([original], turn=1, step=1)
        with pytest.raises(SessionLogCorrupted, match="surface edit"):
            log.replace_surface_message(
                index, original.model_copy(update=update), turn=1, step=2, edit={"reason": "budget"},
            )
        assert len(log.events) == 1
        assert log.replay().messages == [original]
    finally:
        log.close()


def test_live_surface_rewrite_is_reconciled_without_failing_the_task(
    tmp_path,
    caplog,
):
    log = SessionLog.create(tmp_path, session_id="result-budget", cwd=tmp_path)
    original_messages = [
        Message(role="user", content="research"),
        Message(
            role="assistant",
            content="",
            tool_calls=[
                ToolCall(
                    id="search-1",
                    type="function",
                    function=FunctionCall(name="web_search", arguments={"q": "x"}),
                )
            ],
        ),
        Message(
            role="tool",
            name="web_search",
            tool_call_id="search-1",
            content="x" * 1_000,
        ),
    ]
    log.append_unlogged_messages(original_messages, turn=1, step=1)
    original_event_count = len(log.events)
    rewritten_messages = [
        *original_messages[:2],
        original_messages[2].model_copy(
            update={"content": "<persisted-output>tool-results/search-1.txt</persisted-output>"}
        ),
    ]

    with caplog.at_level("ERROR", logger="box_agent.session_log"):
        replacement = log.append_unlogged_messages(
            rewritten_messages,
            turn=1,
            step=2,
        )
    log.flush()

    assert log.replay().messages == rewritten_messages
    assert len(log.events) == original_event_count + len(rewritten_messages)
    assert replacement[0]["surfaceOp"] == {
        "op": "replace",
        "start": 0,
        "end": 2,
    }
    assert "session_log/surface_diverged" in caplog.text
    assert "action=replace_surface" in caplog.text
    log.close()


def test_compaction_recovery_uses_replacement_as_commit_point(tmp_path):
    before = SessionLog.create(tmp_path, session_id="before-replace", cwd=tmp_path)
    before.append_unlogged_messages(
        [Message(role="user", content="old surface")],
        turn=1,
        step=1,
    )
    before.append("compaction/start", {"turn": 1, "step": 2})
    before.append(
        "compaction/summary",
        {"turn": 1, "step": 2, "message": {"role": "user", "content": "new"}},
    )
    before.flush()
    before.close()

    restored_before = SessionLog.open(
        tmp_path,
        session_id="before-replace",
        cwd=tmp_path,
    )
    assert restored_before.replay().messages == [
        Message(role="user", content="old surface")
    ]
    restored_before.close()

    after = SessionLog.create(tmp_path, session_id="after-replace", cwd=tmp_path)
    after.append_unlogged_messages(
        [Message(role="user", content="old surface")],
        turn=1,
        step=1,
    )
    after.append("compaction/start", {"turn": 1, "step": 2})
    after.replace_surface(
        [Message(role="user", content="new surface")],
        turn=1,
        step=2,
    )
    after.flush()
    after.close()

    restored_after = SessionLog.open(
        tmp_path,
        session_id="after-replace",
        cwd=tmp_path,
    )
    assert restored_after.replay().messages == [
        Message(role="user", content="new surface")
    ]
    restored_after.close()


def test_repair_closes_a_dispatched_tool_with_unknown_outcome(tmp_path):
    log = SessionLog.create(tmp_path, session_id="tool-crash", cwd=tmp_path)
    log.append("turn/start", {"turn": 1})
    log.append("step/start", {"turn": 1, "step": 1})
    call = ToolCall(
        id="call-unknown",
        type="function",
        function=FunctionCall(name="write_file", arguments={"path": "x"}),
    )
    log.append(
        "assistant/message",
        {
            "turn": 1,
            "step": 1,
            "message": Message(
                role="assistant",
                content="",
                tool_calls=[call],
            ).model_dump(mode="json"),
        },
        surface_op="append",
    )
    call_event = log.append(
        "tool/call",
        {
            "turn": 1,
            "step": 1,
            "callId": call.id,
            "name": call.function.name,
            "arguments": call.function.arguments,
        },
    )
    log.flush()
    log.close()

    restored = SessionLog.open(tmp_path, session_id="tool-crash", cwd=tmp_path)
    closers = restored.repair_interrupted_turn()
    restored.flush()

    assert [event["type"] for event in closers] == [
        "tool/result",
        "step/end",
        "turn/end",
    ]
    assert closers[0]["data"]["error"]["code"] == "TOOL_OUTCOME_UNKNOWN"
    assert closers[0]["sourceEventSeqs"] == [call_event["seq"]]
    assert closers[-1]["data"]["reason"] == {"kind": "interrupted"}
    assert restored.replay().messages[-1].tool_call_id == "call-unknown"
    restored.close()


def test_repair_marks_an_undispatched_assistant_call_not_started(tmp_path):
    log = SessionLog.create(tmp_path, session_id="tool-not-started", cwd=tmp_path)
    log.append("turn/start", {"turn": 1})
    log.append("step/start", {"turn": 1, "step": 1})
    call = ToolCall(
        id="call-not-started",
        type="function",
        function=FunctionCall(name="write_file", arguments={"path": "x"}),
    )
    log.append(
        "assistant/message",
        {
            "turn": 1,
            "step": 1,
            "message": Message(
                role="assistant",
                content="",
                tool_calls=[call],
            ).model_dump(mode="json"),
        },
        surface_op="append",
    )
    log.flush()
    log.close()

    restored = SessionLog.open(
        tmp_path,
        session_id="tool-not-started",
        cwd=tmp_path,
    )
    closers = restored.repair_interrupted_turn()

    assert closers[0]["data"]["error"]["code"] == "TOOL_NOT_STARTED"
    assert "sourceEventSeqs" not in closers[0]
    restored.close()


def test_prepare_resume_closes_interrupted_prefix_before_end_seed(tmp_path):
    log = SessionLog.create(tmp_path, session_id="resume-boundary", cwd=tmp_path)
    log.append("turn/start", {"turn": 1})
    log.append("step/start", {"turn": 1, "step": 1})
    log.flush()
    log.close()

    restored = SessionLog.open(
        tmp_path,
        session_id="resume-boundary",
        cwd=tmp_path,
    )
    appended = restored.prepare_resume()

    assert [event["type"] for event in appended] == [
        "step/end",
        "turn/end",
        "session/end-seed",
    ]
    assert appended[-2]["data"]["reason"] == {"kind": "interrupted"}
    restored.close()


def test_unknown_required_event_rejects_restore_but_ignorable_event_is_skipped(
    tmp_path,
):
    required = SessionLog.create(tmp_path, session_id="future-required", cwd=tmp_path)
    required.append("future/state-change", {"value": 1})
    required.flush()
    required.close()

    with pytest.raises(SessionLogCorrupted, match="unknown required event"):
        SessionLog.open(tmp_path, session_id="future-required", cwd=tmp_path)

    ignorable = SessionLog.create(tmp_path, session_id="future-info", cwd=tmp_path)
    ignorable.append("future/diagnostic", {"value": 1}, ignorable=True)
    ignorable.flush()
    ignorable.close()

    restored = SessionLog.open(tmp_path, session_id="future-info", cwd=tmp_path)
    assert restored.replay().messages == []
    restored.close()


@pytest.mark.parametrize("damage", ["message", "json"])
def test_recovery_preserves_original_log_before_starting_fresh(tmp_path, damage):
    log = SessionLog.create(tmp_path, session_id="recover", cwd=tmp_path)
    if damage == "message":
        log.append("user/message", {"role": "unknown"}, surface_op="append")
    log.flush()
    path = log.path
    log.close()
    if damage == "json":
        with path.open("ab") as handle:
            handle.write(b'{broken}\n{"partial":')
    original = path.read_bytes()

    restored = SessionLog.open(tmp_path, session_id="recover", cwd=tmp_path, recover=True)
    try:
        assert restored.recovery_source.read_bytes() == original
        assert restored.replay().messages == []
        assert restored.events == ()
        with pytest.raises(SessionLogInUseError):
            SessionLog.open(tmp_path, session_id="recover", cwd=tmp_path, recover=True)
    finally:
        restored.close()
    again = SessionLog.open(tmp_path, session_id="recover", cwd=tmp_path, recover=True)
    assert again.recovery_source == restored.recovery_source
    assert len(list(path.parent.glob("session.recovery-*.jsonl"))) == 1
    again.close()


@pytest.mark.parametrize("mismatch", ["id", "cwd"])
def test_recovery_does_not_replace_a_different_session_or_workspace(tmp_path, mismatch):
    log = SessionLog.create(tmp_path, session_id="bound", cwd=tmp_path)
    path = log.path
    log.close()
    header = json.loads(path.read_text())
    header["version"] = 999
    header[mismatch] = "another-session" if mismatch == "id" else str(tmp_path / "other")
    path.write_text(json.dumps(header) + "\n")
    before = path.read_bytes()
    with pytest.raises(ValueError):
        SessionLog.open(tmp_path, session_id="bound", cwd=tmp_path, recover=True)
    assert path.read_bytes() == before
    assert list(path.parent.glob("session.recovery-*.jsonl")) == []


def test_failed_recovery_keeps_original_and_releases_writer_lock(tmp_path, monkeypatch):
    log = SessionLog.create(tmp_path, session_id="backup-failure", cwd=tmp_path)
    log.append("user/message", {"role": "unknown"}, surface_op="append")
    log.flush()
    path = log.path
    log.close()
    before = path.read_bytes()
    with monkeypatch.context() as patch:
        def fail_replace(*args):
            raise OSError("replacement failed")
        patch.setattr(session_log_module.os, "replace", fail_replace)
        with pytest.raises(OSError, match="replacement failed"):
            SessionLog.open(tmp_path, session_id="backup-failure", cwd=tmp_path, recover=True)
    assert path.read_bytes() == before
    restored = SessionLog.open(tmp_path, session_id="backup-failure", cwd=tmp_path, recover=True)
    restored.close()


def test_session_log_can_be_recreated_in_an_orphaned_directory(tmp_path):
    log = SessionLog.create(tmp_path, session_id="orphan", cwd=tmp_path)
    path = log.path
    log.close()
    path.unlink()
    recreated = SessionLog.create(tmp_path, session_id="orphan", cwd=tmp_path)
    assert recreated.replay().messages == []
    recreated.close()


def test_replay_restores_latest_box_agent_domain_state(tmp_path):
    log = SessionLog.create(tmp_path, session_id="domain-state", cwd=tmp_path)
    log.append("goal/change", {"goal": {"objective": "ship", "status": "active"}})
    log.append("plan/write", {"plan": {"title": "Implementation", "steps": []}})
    log.append("todo/write", {"todos": [{"content": "test", "status": "pending"}]})
    log.append(
        "skill/change",
        {
            "skills": [
                {"name": "pdfs", "sha256": "abc", "loadOrder": 1},
            ]
        },
    )
    log.append("goal/change", {"goal": None})
    log.flush()
    log.close()

    restored = SessionLog.open(tmp_path, session_id="domain-state", cwd=tmp_path)
    projection = restored.replay()

    assert projection.goal is None
    assert projection.plan == {"title": "Implementation", "steps": []}
    assert projection.todos == [{"content": "test", "status": "pending"}]
    assert projection.skills == [
        {"name": "pdfs", "sha256": "abc", "loadOrder": 1}
    ]
    restored.close()


def test_open_or_create_releases_writer_lock_when_resume_repair_fails(tmp_path, monkeypatch):
    log = SessionLog.create(tmp_path / "sessions", session_id="failed-resume", cwd=tmp_path)
    path = log.path
    log.close()
    before = path.read_bytes()

    def failed_prepare(self):
        raise RuntimeError("resume repair failed")

    with monkeypatch.context() as patch:
        patch.setattr(SessionLog, "prepare_resume", failed_prepare)
        with pytest.raises(RuntimeError, match="resume repair failed"):
            SessionLog.open_or_create(tmp_path / "sessions", session_id="failed-resume", cwd=tmp_path)
    reopened = SessionLog.open(tmp_path / "sessions", session_id="failed-resume", cwd=tmp_path)
    reopened.close()
    assert path.read_bytes() == before


def test_reset_then_append_and_compact_preserves_only_the_new_surface_after_reopen(tmp_path):
    log = SessionLog.create(tmp_path, session_id="reset-compact", cwd=tmp_path)
    log.append("goal/change", {"goal": {"objective": "retained goal", "status": "active"}})
    log.append("skill/change", {"skills": [{"name": "method", "sha256": "old", "loadOrder": 1}]})
    log.append_unlogged_messages([Message(role="user", content="cleared history")], turn=1, step=1)
    log.reset_surface(reason="clear")
    log.append_unlogged_messages([
        Message(role="user", content="new request"),
        Message(role="assistant", content="new answer"),
    ], turn=2, step=1)
    log.replace_surface([Message(role="user", content="new summary")], turn=2, step=2)
    log.close()
    reopened = SessionLog.open(tmp_path, session_id="reset-compact", cwd=tmp_path)
    try:
        projection = reopened.replay()
        assert [message.content for message in projection.messages] == ["new summary"]
        assert projection.goal["objective"] == "retained goal"
        assert projection.skills[0]["name"] == "method"
        assert any(event["type"] == "surface/reset" for event in reopened.events)
        assert any(event.get("data", {}).get("content") == "cleared history" for event in reopened.events)
    finally:
        reopened.close()


def test_repeated_request_headers_reuse_memory_and_remain_independent_audit_records(tmp_path):
    log = SessionLog.create(tmp_path, session_id="headers", cwd=tmp_path)
    header = {"system": "instructions", "tools": [{"name": "reader"}]}
    try:
        for turn in (1, 2):
            log.append("request/header", {"turn": turn, "header": header})
        header["tools"][0]["name"] = "writer"
        log.append("request/header", {"turn": 3, "header": header})
        log.flush()
        original = log.path.read_bytes()

        def check(store):
            events = store._events
            assert events[0]["data"]["header"] is events[1]["data"]["header"]
            assert events[1]["data"]["header"] is not events[2]["data"]["header"]
            exported = store.event_page(0)
            exported[0]["data"]["header"]["tools"].clear()
            assert [e["data"]["header"]["tools"][0]["name"] for e in store.events] == ["reader", "reader", "writer"]
            assert exported[1]["data"]["header"]["tools"] == [{"name": "reader"}]

        check(log)
    finally:
        log.close()
    reopened = SessionLog.open(tmp_path, session_id="headers", cwd=tmp_path)
    try:
        check(reopened)
        assert reopened.path.read_bytes() == original
    finally:
        reopened.close()


def test_continuation_replay_preserves_original_cursor_and_ignores_context_edits(tmp_path):
    log = SessionLog.create(tmp_path, session_id="continuation-edit", cwd=tmp_path)
    try:
        original = Message(role="assistant", content="answer with cutoff")
        other = Message(role="assistant", content="another answer")
        first, second = log.append_unlogged_messages([original, other], turn=1, step=1)
        corrected = original.model_copy(update={"content": "answer"})
        log.replace_surface_message(0, corrected, turn=1, step=2, edit={"reason": "response_continuation"})
        preview = other.model_copy(update={"content": "preview"})
        log.replace_surface_message(1, preview, turn=2, step=3, edit={"reason": "compaction"})
        assert log.replay().messages == [corrected, preview]
        for _ in range(2):
            history = log.history_messages()
            assert [(seq, msg) for seq, msg, _ in history] == [(first["seq"], corrected), (second["seq"], other)]
            assert history[0][2]["step"] == 1
            assert history[0][2]["message"]["content"] == "answer"
            assert first["data"]["message"]["content"] == "answer with cutoff"
    finally:
        log.close()


def test_failed_continuation_append_keeps_last_durable_cutoff(tmp_path, monkeypatch):
    log = SessionLog.create(tmp_path, session_id="cutoff", cwd=tmp_path)
    first = Message(role="assistant", content="answer?")
    last = Message(role="assistant", content="!")
    try:
        log.mark_response_text(first, prefix="", pending="?", trims=[])
        log.append_unlogged_messages([first], turn=1, step=1)
        log.flush()
        before = log.path.read_bytes()
        log.mark_response_text(last, prefix="", pending="", trims=[(first, len("answer"))])

        def fail(*args, **kwargs):
            raise OSError("simulated append failure")

        monkeypatch.setattr(log, "append", fail)
        with pytest.raises(OSError, match="simulated append failure"):
            log.append_unlogged_messages([first, last], turn=1, step=2)
        assert log.path.read_bytes() == before
        assert log.replay().messages == [first]
    finally:
        log.close()

    reopened = SessionLog.open(tmp_path, session_id="cutoff", cwd=tmp_path)
    try:
        assert reopened.replay().messages == [first]
        assert [m for _, m, _ in reopened.history_messages()] == [first]
    finally:
        reopened.close()


def test_new_cutoff_after_steering_settles_previous_legacy_tail(tmp_path):
    log = SessionLog.create(tmp_path, session_id="new-cutoff", cwd=tmp_path)
    first = Message(role="assistant", content="first?")
    notice = Message(role="user", source="runtime", content="status changed")
    second = Message(role="assistant", content="second!")
    try:
        log.mark_response_text(first, prefix="", pending="?", trims=[])
        log.append_unlogged_messages([first, notice], turn=1, step=1)
        log.mark_response_text(second, prefix="", pending="!", trims=[])
        log.append_unlogged_messages([first, notice, second], turn=1, step=2)
        log.append("turn/end", {"turn": 1, "reason": {"kind": "cancelled"}})
        log.flush()
        assert log.replay().messages == [first, notice, second]
        assert "".join(e["data"]["message"]["content"] for e in log.events
                       if e["type"] == "assistant/message") == "first?second!"
    finally:
        log.close()
