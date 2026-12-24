"""Match sandbox ACP terminal metadata on both user and autonomous assistant turns."""
import pytest

from test_acp_exchange import packets, send
from test_ask_user import answer, ask, cards
from test_runtime import Model
from test_worker import setup


@pytest.mark.asyncio
@pytest.mark.parametrize("background", [False, True])
async def test_waiting_card_precedes_explicit_wait_status_and_answer_completes_a_new_turn(db, scope, background):
    model = Model()
    model.responses = [ask(), "Exported PDF"]
    worker = setup(db, model)
    try:
        if background:
            send(db, scope, 1, dict(jsonrpc="2.0", method="_session/event", params={
                "sessionId": scope.session_id, "type": "timer.triggered",
                "payload": {"scheduleId": "s", "scheduledAt": "2030-01-01"},
            }), source="system")
        else:
            send(db, scope, 1)
        assert await worker.once()
        card, = cards(db)
        frames = packets(db)
        assert frames[-2]["params"]["update"]["rawOutput"] == card
        if background:
            start, *_, idle = frames
            assert start["method"] == idle["method"] == "_session/state_update"
            assert start["params"]["update"]["state"] == "running"
            assert idle["params"]["update"]["state"] == "idle"
            assert idle["params"]["update"]["stopReason"] == "end_turn"
            # 2c reads the notification's outer metadata when synthesizing its prompt result.
            meta = idle["params"]["_meta"]
            assert all(frame["params"]["_meta"]["turnId"] == meta["turnId"] for frame in frames)
        else:
            assert frames[-1]["id"] == "web/1" and frames[-1]["result"]["stopReason"] == "end_turn"
            meta = frames[-1]["result"]["_meta"]
            assert meta["turnId"] == meta["primaryTurnId"] == "T1"
        assert meta["runStatus"] == meta["lastStopReason"] == "waiting_for_user"
        assert meta["ok"] is True and meta["completed"] is False and meta["paused"] is False

        answer(db, scope, 2, card, selectedOptionId="pdf")
        assert await worker.once()
        final = packets(db)[-1]["result"]
        assert final["stopReason"] == "end_turn" and final["_meta"]["turnId"] == "T2"
        assert final["_meta"]["runStatus"] == "completed" and final["_meta"]["completed"] is True
    finally:
        worker.runtime.cache.evict(all_logs=True)
        await worker.application.api.close()


@pytest.mark.parametrize("kind,internal,wire", [
    ("completed", "end_turn", "end_turn"),
    ("completed", "max_steps", "max_turn_requests"),
    ("completed", "max_tokens", "max_tokens"),
    ("cancelled", "cancelled", "cancelled"),
])
def test_each_merged_prompt_preserves_its_identity_and_original_stop_reason(db, scope, kind, internal, wire):
    send(db, scope, 1)
    send(db, scope, 2)
    batch = db.start(db.claim("worker", 30), 8)
    db.finish(batch, kind, {"stopReason": internal})
    results = packets(db)
    assert [p["id"] for p in results] == ["web/1", "web/2"]
    for number, packet in enumerate(results, 1):
        result = packet["result"]
        assert result["stopReason"] == wire
        meta = result["_meta"]
        assert meta["turnId"] == f"T{number}" and meta["primaryTurnId"] == "T1"
        assert meta["lastStopReason"] == internal and meta["runStatus"] == kind
        assert meta["completed"] is (kind == "completed")
