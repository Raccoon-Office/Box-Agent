"""Only the first live text write requires a durable marker."""

import pytest

from box_agent.cloud.database import LostLease
from box_agent.cloud.live import LiveSender, LiveTurn
from test_acp_exchange import packets, send
from test_ask_user import answer, ask, cards
from test_runtime import Model
from test_worker import setup


class Socket:
    def __init__(self):
        self.writes = []
        self.lose_at = None

    async def send_live(self, sid, binding, packet, floor, expires):
        self.writes.append((sid, binding, packet, floor, expires))
        if len(self.writes) == self.lose_at:
            raise TimeoutError("connection lost after write")


def text(value):
    return dict(delta=value, display=dict(version=1, messageId="message", outputId="output"))


@pytest.mark.asyncio
async def test_only_first_text_marks_stream_and_takeover_never_replays_it(db, scope):
    send(db, scope, 1)
    socket = Socket()
    sender = LiveSender(socket, db)
    old = LiveTurn(sender, db.start(db.claim("A", 60), 1))
    await old.open()
    await old.send("tool.start", {"toolCallId": "d", "tool": "lookup"})
    assert db.stream_state(old.batch) == "ready"
    await old.send("text", text("abc"))
    assert db.stream_state(old.batch) == "started"
    await old.send("text", text("def"))
    await old.send("tool.end", dict(toolCallId="d", tool="lookup", success=True))
    assert not db.unsent(1)
    with pytest.raises(LostLease):
        db.mark_stream_started(old.batch)
    db.release(old.batch.lease)
    replacement = LiveTurn(sender, db.start(db.claim("B", 60), 1))
    await replacement.open()
    assert replacement.prior == "started"
    with pytest.raises(LostLease):
        await replacement.send("text", text("duplicate"))
    with pytest.raises(LostLease):
        db.mark_stream_started(old.batch)
    assert len(socket.writes) == 4


@pytest.mark.asyncio
async def test_expired_packet_cannot_change_ready_marker(db, scope):
    send(db, scope, 1)
    socket = Socket()
    turn = LiveTurn(LiveSender(socket, db), db.start(db.claim("A", 60), 1))
    await turn.open()
    turn.expires = 1
    with pytest.raises(LostLease):
        await turn.send("text", text("late"))
    assert not socket.writes
    assert db.stream_state(turn.batch) == "ready"


@pytest.mark.asyncio
@pytest.mark.parametrize("lose_at", [1, 2])
async def test_ambiguous_socket_write_does_not_replay_text_on_recovery(db, scope, lose_at):
    send(db, scope, 1)
    socket = Socket()
    sender = LiveSender(socket, db)
    turn = LiveTurn(sender, db.start(db.claim("A", 60), 1))
    await turn.open()
    socket.lose_at = lose_at
    if lose_at == 2:
        await turn.send("text", text("a"))
    with pytest.raises(TimeoutError):
        await turn.send("text", text("b"))
    db.release(turn.batch.lease)
    model = Model()
    worker = setup(db, model)
    worker.coordinator.sender = sender
    try:
        assert await worker.once()
        assert not model.requests and len(socket.writes) == lose_at
        assert packets(db)[-1]["error"]["code"] == -32603
    finally:
        worker.runtime.cache.evict(all_logs=True)
        await worker.application.api.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("before", ["no_open", "ready", "tool"])
async def test_only_unstarted_replies_can_begin_on_replacement(db, scope, before):
    send(db, scope, 1)
    socket = Socket()
    sender = LiveSender(socket, db)
    old = LiveTurn(sender, db.start(db.claim("A", 60), 1))
    if before != "no_open":
        await old.open()
    if before == "tool":
        await old.send("tool.start", {"toolCallId": "d", "tool": "lookup"})
    db.release(old.batch.lease)
    model = Model()
    worker = setup(db, model)
    worker.coordinator.sender = sender
    try:
        assert await worker.once()
        terminal, = packets(db)
        assert terminal["result"]["stopReason"] == "end_turn" and len(model.requests) == 1
        assert len(socket.writes) == 1 + int(before == "tool")
    finally:
        worker.runtime.cache.evict(all_logs=True)
        await worker.application.api.close()


@pytest.mark.asyncio
async def test_committed_waiting_card_survives_interrupted_stream_and_can_be_answered(db, scope, monkeypatch):
    from box_agent.schema import StreamEvent

    class Asking(Model):
        async def generate_stream(self, **kwargs):
            if not self.requests:
                yield StreamEvent(type="text", delta="Let me check")
            async for event in super().generate_stream(**kwargs):
                yield event

    send(db, scope, 1)
    model = Asking()
    model.responses = [ask(), "Done"]
    worker = setup(db, model)
    finish = db.finish
    attempts = []

    def lose_after_log(batch, kind, payload, **kwargs):
        attempts.append(kind)
        if len(attempts) == 1:
            raise LostLease("before recording card")
        return finish(batch, kind, payload, **kwargs)

    monkeypatch.setattr(db, "finish", lose_after_log)
    socket = Socket()
    sender = LiveSender(socket, db)
    worker.coordinator.sender = sender
    try:
        assert await worker.once()
        assert not cards(db)
        assert await worker.once()
        assert attempts == ["waiting", "waiting"] and len(model.requests) == 1
        card, = cards(db)
        assert packets(db)[-1]["result"]["_meta"]["runStatus"] == "waiting_for_user"
        answer(db, scope, 2, card, selectedOptionId="pdf")
        # Simulate publication of the reliable card before the next prompt.
        db.mark_sent(db.unsent(100))
        assert await worker.once()
        assert packets(db)[-1]["result"]["_meta"]["runStatus"] == "completed"
        assert len(model.requests) == 2
        assert len(socket.writes) == 3
    finally:
        worker.runtime.cache.evict(all_logs=True)
        await worker.application.api.close()
