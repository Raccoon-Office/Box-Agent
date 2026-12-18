"""Exercise the same full JSON-RPC packets as the authenticated 2c relay."""
import asyncio
import json

import pytest

from box_agent.cloud.acp import decode
from box_agent.cloud.relay import admit
from test_worker import Gate, setup


def route(scope, number, **extra):
    return dict(scope=scope.wire(), agentKind="assistant", eventId=f"event-{number}", **extra)


def prompt(scope, number, **extra):
    return {"jsonrpc": "2.0", "id": f"web/{number}", "method": "session/prompt", "params": {
        "sessionId": scope.session_id, "prompt": [{"type": "text", "text": f"question-{number}"}],
        "_meta": {"turnId": f"T{number}", "_cloud_turn_payer": "private-marker"}, **extra,
    }}


def send(db, scope, number, frame=None, payer="p", **extra):
    event = decode(route(scope, number, payerKey=payer, **extra), json.dumps(frame or prompt(scope, number)))
    admit(db, scope, [(f"{number:020d}", event)])
    return event


def packets(db):
    return [item["packet"] for item in db.unsent(100)]


def test_late_cancel_cannot_escape_the_acp_turn_or_stop_a_followup(db, scope):
    send(db, scope, 1)
    batch = db.start(db.claim("worker", 30), 8)
    cancel = dict(jsonrpc="2.0", method="session/cancel", params={"sessionId": scope.session_id})
    send(db, scope, 2, cancel, turnId="T1")
    send(db, scope, 3)
    db.finish(batch, "completed", {"text": "done"})
    following = db.start(batch.lease, 8)
    assert following.events[0]["acp"]["turnId"] == "T3"
    assert not db.controls(following)
    assert len(packets(db)) == 2


def test_pending_acp_recovery_blocks_only_its_session_and_preserves_ids(db, scope):
    from dataclasses import replace

    send(db, scope, 1)
    batch = db.start(db.claim("original", 30), 8)
    for _ in range(3):
        db.record_failure(batch)
    db.release(batch.lease)
    send(db, scope, 2)
    other = replace(scope, session_id="other")
    send(db, other, 3)
    assert db.claim("peer", 30).scope == other
    assert db.claim("too-early", 30) is None
    assert packets(db)[0]["params"]["type"] == "run.interrupted"
    assert db.resume(scope, batch.run_id)
    recovered = db.start(db.claim("replacement", 30), 8)
    assert recovered.run_id == batch.run_id
    db.finish(recovered, "completed", {"text": "ok"})
    assert packets(db)[-1]["id"] == "web/1"
    assert db.start(recovered.lease, 8).events[0]["acp"]["turnId"] == "T2"


def test_lifecycle_rejects_cross_session_and_unapproved_resources_without_starting_runs(db, scope):
    create = dict(jsonrpc="2.0", id=1, method="session/new",
                  params={"cwd": "/workspace", "mcpServers": [], "_meta": {"agentKind": "assistant"}})
    send(db, scope, 1, create)
    send(db, scope, 1, create)
    send(db, scope, 2, dict(jsonrpc="2.0", id=2, method="session/resume", params={"sessionId": scope.session_id}))
    send(db, scope, 3, prompt(scope, 3, sessionId="sibling"))
    send(db, scope, 4, prompt(scope, 4, prompt=[{"type": "resource_link", "uri": "file:///tmp/test", "name": "x"}]))
    send(db, scope, 5, prompt(scope, 5, _meta={"turnId": "t", "agentKind": "execution"}))
    send(db, scope, 6, prompt(scope, 6, prompt=[{"type": "image", "data": "aGk=", "mimeType": "image/png"}]))
    out = packets(db)
    assert len(out) == 6
    assert out[0]["result"]["sessionId"] == scope.session_id and out[1]["result"] == {}
    assert [p["error"]["code"] for p in out[2:]] == [-32602] * 4
    assert db.claim("no-agent", 3) is None
    with pytest.raises(ValueError):
        decode({**route(scope, 1), "agentKind": "execution"}, json.dumps(create))


@pytest.mark.asyncio
async def test_multiple_prompts_one_reply_distinct_rpc_results_and_payer_boundary(db, scope):
    model = Gate()
    model.open.set()
    worker = setup(db, model)
    blocks = [{"type": "text", "text": "report", "_meta": {"sensitive": "private-marker"}},
              {"type": "resource_link", "name": "data.xlsx", "uri": "asset://ref"},
              {"type": "text", "text": "end of input"}]
    send(db, scope, 1, prompt(scope, 1, prompt=blocks), resources={"asset://ref": "asset-1"})
    send(db, scope, 2)
    send(db, scope, 2)
    send(db, scope, 3, {**prompt(scope, 3), "id": 0})
    send(db, scope, 4, payer="other")
    try:
        assert await worker.once()
        assert len(model.requests) == 1
        text = str(model.requests[0])
        assert text.index("report") < text.index("asset-1") < text.index("end of input")
        assert "question-2" in text and "question-3" in text and "question-4" not in text
        assert "private-marker" not in text
        chunk, *results = packets(db)
        assert chunk["method"] == "session/update"
        assert chunk["params"]["_meta"]["turnId"] == "T1"
        assert chunk["params"]["update"]["_meta"]["turnId"] == "T1"
        assert chunk["params"]["update"]["content"]["text"] == "model reply"
        assert [r["id"] for r in results] == ["web/1", "web/2", 0]
        assert all(r["result"]["_meta"]["primaryTurnId"] == "T1" for r in results)
        assert await worker.once()
        assert len(model.requests) == 2 and "model reply" in str(model.requests[1])
        assert packets(db)[-1]["id"] == "web/4"
        assert not await worker.once()
    finally:
        worker.runtime.cache.evict(all_logs=True)
        await worker.application.api.close()


def test_background_output_uses_existing_agent_turn_without_streaming_drafts(db, scope):
    timer = dict(jsonrpc="2.0", method="_session/event", params=dict(
        sessionId=scope.session_id, type="timer.triggered", payload={"scheduleId": "schedule", "scheduledAt": "now"}))
    with pytest.raises(ValueError):
        send(db, scope, 1, timer)
    send(db, scope, 2, timer, source="system")
    batch = db.start(db.claim("worker", 30), 8)
    db.emit(batch, "text", {"delta": "draft"})
    assert not packets(db)
    db.finish(batch, "completed", {"text": "final"})
    start, msg, end = packets(db)
    assert start["method"] == end["method"] == "_session/state_update"
    assert [p["params"]["update"]["state"] for p in (start, end)] == ["running", "idle"]
    assert all(p["params"]["_meta"]["turnId"] == batch.run_id for p in packets(db))
    assert msg["params"]["update"]["content"]["text"] == "final"


@pytest.mark.asyncio
async def test_inflight_control_targets_original_turn_only_and_followup_is_queued(db, scope):
    model = Gate()
    worker = setup(db, model)
    send(db, scope, 1)
    running = asyncio.create_task(worker.once())
    try:
        await asyncio.wait_for(model.requested.wait(), 8)
        send(db, scope, 2)
        cancel = dict(jsonrpc="2.0", method="session/cancel", params={"sessionId": scope.session_id})
        send(db, scope, 3, cancel, turnId="stale")
        assert not running.done()
        inject = dict(jsonrpc="2.0", id="i", method="_inject",
                      params=dict(sessionId=scope.session_id, injectionId="additional", text="extra"))
        send(db, scope, 4, inject, turnId="T1")
        send(db, scope, 5, dict(jsonrpc="2.0", id="w", method="_cancel_inject",
                                params=dict(sessionId=scope.session_id, injectionId="additional")), turnId="T1")
        for _ in range(100):
            if len(packets(db)) >= 2:
                break
            await asyncio.sleep(.02)
        assert [r["result"]["ok"] for r in packets(db) if "result" in r] == [True, True]
        assert packets(db)[-1]["params"]["update"]["_meta"]["inputStatus"] == {
            "injectionId": "additional", "status": "cancelled",
        }
        send(db, scope, 6, cancel, turnId="T1")
        assert await asyncio.wait_for(running, 5)
        assert packets(db)[-1]["result"]["stopReason"] == "cancelled"
        model.open.set()
        assert await worker.once()
        assert packets(db)[-1]["id"] == "web/2"
        assert "extra" not in model.requests[-1]
        assert not await worker.once()
    finally:
        model.open.set()
        await asyncio.gather(running, return_exceptions=True)
        worker.runtime.cache.evict(all_logs=True)
        await worker.application.api.close()
