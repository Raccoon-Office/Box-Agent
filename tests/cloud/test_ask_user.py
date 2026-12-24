"""Cloud Ask User with real agent runs and ACP packets. No LLM or desktop required."""
import json
from dataclasses import replace
from types import SimpleNamespace

import pytest

from box_agent.cloud.models import run_model
from box_agent.cloud.tool_updates import tool_update
from box_agent.events import ToolCallResult
from box_agent.schema import FunctionCall, ToolCall
from test_acp_exchange import packets, prompt, send
from test_models import bound_executor, config
from test_runtime import Model
from test_worker import setup


def ask(name="request_user_decision", **kwargs):
    args = dict(question="Which format?", decision_kind="delivery_format",
                options=[{"id": "pdf", "label": "PDF"}, {"id": "doc", "label": "Word"}])
    if name == "request_user_input":
        args = dict(question="Project number?", missing_fields=["project_code"])
    return [ToolCall(id="choose", type="function", function=FunctionCall(name=name, arguments={**args, **kwargs}))]


def cards(db):
    return [update["rawOutput"] for p in packets(db)
            if (update := p.get("params", {}).get("update", {})).get("rawOutput")]


def answer(db, scope, index, raw, payer="p", *, snake=False, **fields):
    data = {"requestId": raw["requestId"], "decisionKind": raw.get("decisionKind", "missing_input"),
            "toolCallId": "choose", "trigger": "user", **fields}
    meta = {"turnId": f"T{index}", "user_decision" if snake else "userDecision": data}
    return send(db, scope, index, prompt(scope, index, _meta=meta), payer=payer)


@pytest.mark.asyncio
async def test_choice_survives_cold_restart_and_first_valid_answer_wins(db, scope):
    model = Model()
    model.responses = [ask(), "Exporting PDF", "other reply"]
    worker = setup(db, model)
    send(db, scope, 1)
    assert await worker.once()
    [card] = cards(db)
    assert card["status"] == "waiting" and card["options"][0]["label"] == "PDF"
    assert packets(db)[-1]["result"]["stopReason"] == "end_turn"
    assert not any("agent_message_chunk" in str(p) for p in packets(db))
    worker.runtime.cache.evict(all_logs=True)
    await worker.application.api.close()
    worker = setup(db, model)
    try:
        answer(db, scope, 2, card, selectedOptionId="unknown")
        answer(db, scope, 3, card, payer="other", selectedOptionId="pdf")
        answer(db, scope, 4, card, toolCallId="wrong", selectedOptionId="pdf")
        answer(db, scope, 5, card, selectedOptionId="pdf", selected_option_id="doc")
        answer(db, scope, 6, card, selectedOptionId="pdf", selectedOptionLabel="fake-label")
        answer(db, scope, 7, card, selectedOptionId="doc")
        send(db, scope, 8)
        assert [p["id"] for p in packets(db) if "error" in p] == [f"web/{n}" for n in (2, 3, 4, 5, 7)]
        assert await worker.once()
        reply = model.requests[-1][0][-1].content
        assert "HOST_USER_DECISION_RESPONSE" in reply and "PDF" in reply and "fake-label" not in reply
        assert "question-8" not in reply
        assert await worker.once() and not await worker.once()
        assert model.requests[-1][0][-1].content == "question-8"
    finally:
        worker.runtime.cache.evict(all_logs=True)
        await worker.application.api.close()


@pytest.mark.asyncio
async def test_text_answer_is_bound_to_the_original_card_even_with_reused_tool_call_ids(db, scope):
    model = Model()
    model.responses = [ask("request_user_input"), ask("request_user_input")]
    worker = setup(db, model)
    try:
        for i in (1, 2):
            send(db, scope, i)
            assert await worker.once()
        first, second = cards(db)
        assert first["requestId"] != second["requestId"]
        answer(db, scope, 3, first, customText="X", missingFields=["other"])
        answer(db, scope, 4, second, customText="Y", trigger="timeout")
        assert len([p for p in packets(db) if "error" in p]) == 2
        answer(db, scope, 5, second, snake=True, custom_text="Project 8")
        answer(db, scope, 6, first, customText="Project 9")
        for raw, value in ((second, "Project 8"), (first, "Project 9")):
            assert await worker.once()
            text = model.requests[-1][0][-1].content
            assert raw["requestId"] in text and value in text and "project_code" in text
    finally:
        worker.runtime.cache.evict(all_logs=True)
        await worker.application.api.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("sensitive", [True, False])
async def test_timeout_only_after_effective_deadline_for_the_allowed_default(db, scope, sensitive):
    model = Model()
    model.responses = [ask(decision_kind="payment" if sensitive else "delivery_format", risk_level="low",
                           reversible=True, preserves_user_intent=True, default_option_id="pdf",
                           requested_auto_submit_seconds=30)]
    worker = setup(db, model)
    try:
        send(db, scope, 1)
        await worker.once()
        [raw] = cards(db)
        assert raw["autoSubmit"]["allowed"] is not sensitive
        answer(db, scope, 2, raw, trigger="timeout", selectedOptionId="pdf")
        with db.tx() as tx:
            tx.execute("UPDATE agent_questions SET opened=opened-31")
        answer(db, scope, 3, raw, trigger="timeout", selectedOptionId="doc")
        answer(db, scope, 4, raw, trigger="timeout", selectedOptionId="pdf")
        assert sum("error" in p for p in packets(db)) == (3 if sensitive else 2)
        if sensitive:
            answer(db, scope, 5, raw, selectedOptionId="doc")
        assert await worker.once()
        assert ("timeout" in model.requests[-1][0][-1].content) is not sensitive
    finally:
        worker.runtime.cache.evict(all_logs=True)
        await worker.application.api.close()


@pytest.mark.asyncio
async def test_multiple_choice_preview_and_legacy_validation(db, scope):
    model = Model()
    model.responses = [ask(multiple=True, preview="Title")]
    worker = setup(db, model)
    try:
        send(db, scope, 1, richCards=True)
        await worker.once()
        [raw] = cards(db)
        assert raw["preview"] == "Title" and raw["selectionMode"] == "multiple"
        for i, choices in enumerate([["pdf", "pdf"], [], ["other"], "pdf"], 2):
            answer(db, scope, i, raw, selectedOptionIds=choices)
        answer(db, scope, 6, raw, selectedOptionIds=["doc", "pdf"])
        assert sum("error" in p for p in packets(db)) == 4
        assert await worker.once()
        assert '["Word", "PDF"]' in model.requests[-1][0][-1].content
    finally:
        worker.runtime.cache.evict(all_logs=True)
        await worker.application.api.close()


@pytest.mark.asyncio
async def test_background_wait_opens_a_card_without_blocking_another_session(db, scope):
    model = Model()
    model.responses = [ask(), "another user"]
    worker = setup(db, model)
    frame = dict(jsonrpc="2.0", method="_session/event", params={
        "sessionId": scope.session_id, "type": "timer.triggered",
        "payload": {"scheduleId": "s", "scheduledAt": "2030-01-01"}})
    try:
        send(db, scope, 1, frame, source="system")
        assert await worker.once()
        [card] = cards(db)
        assert [p["method"] for p in packets(db)] == ["_session/state_update", "session/update",
                                                       "session/update", "_session/state_update"]
        peer = replace(scope, tenant_id="other")
        answer(db, peer, 2, card, selectedOptionId="pdf")
        assert any(p.get("id") == "web/2" and p["error"]["code"] == -32602 for p in packets(db))
        send(db, peer, 3)
        assert await worker.once()
        assert "another user" in json.dumps(packets(db))
        answer(db, scope, 4, card, payer="other", selectedOptionId="pdf")
        assert any(p.get("id") == "web/4" and p["error"]["code"] == -32602 for p in packets(db))
        answer(db, scope, 5, card, selectedOptionId="doc")
        assert await worker.once()
        assert "Word" in model.requests[-1][0][-1].content
    finally:
        worker.runtime.cache.evict(all_logs=True)
        await worker.application.api.close()


@pytest.mark.asyncio
async def test_recovery_between_session_log_and_outbox_reuses_question_without_model_retry(db, scope):
    model = Model()
    model.responses = [ask()]
    worker = setup(db, model)
    try:
        send(db, scope, 1)
        batch = db.start(db.claim("one", 30), 8)
        from box_agent.cloud.delegation import SessionExecutor
        ex = SessionExecutor(worker.application.api, batch)
        status, payload = await worker.runtime.run(ex, await worker.runtime.contexts.build(ex))
        assert status == "waiting" and not cards(db)
        db.release(batch.lease)
        worker.runtime.cache.evict(all_logs=True)
        worker.application.api.callback = lambda op: pytest.fail("committed card must not need a fresh grant")
        assert await worker.once()
        assert cards(db) == [payload["cards"][0]["receipt"]]
        assert len(model.requests) == 1
    finally:
        worker.runtime.cache.evict(all_logs=True)
        await worker.application.api.close()


@pytest.mark.asyncio
async def test_authorization_references_only_the_trusted_background_event():
    ex = bound_executor({"accessToken": "token", "orgCode": None})
    ex.batch = SimpleNamespace(events=[{"acp": {"background": True}, "eventId": "source",
                                        "payload": {"payerKey": "fake", "eventId": "fake"}}])
    async with run_model(None, config(), ex):
        pass
    ex.backend.call.assert_awaited_once_with(ex.batch, "model.authorize",
                                             {"model": "test-chat", "triggerEventId": "source"})


@pytest.mark.asyncio
async def test_cancel_before_answer_enters_the_log_reopens_the_request(db, scope):
    model = Model()
    model.responses = [ask()]
    worker = setup(db, model)
    try:
        send(db, scope, 1)
        assert await worker.once()
        [raw] = cards(db)
        answer(db, scope, 2, raw, selectedOptionId="doc")
        send(db, scope, 3, dict(jsonrpc="2.0", method="session/cancel",
                                params={"sessionId": scope.session_id}), turnId="T2")
        assert await worker.once()
        assert packets(db)[-1]["result"]["stopReason"] == "cancelled"
        answer(db, scope, 4, raw, selectedOptionId="pdf")
        assert await worker.once()
        assert len(model.requests) == 2 and "PDF" in model.requests[-1][0][-1].content
    finally:
        worker.runtime.cache.evict(all_logs=True)
        await worker.application.api.close()


@pytest.mark.asyncio
async def test_legacy_tools_and_background_without_trusted_payer_cannot_open_unanswerable_cards(db, scope):
    from box_agent.cloud.acp import decode
    from box_agent.cloud.exchange import admit
    from test_acp_exchange import context

    model = Model()
    worker = setup(db, model)
    try:
        send(db, scope, 1)
        assert await worker.once()
        legacy = str(model.requests[-1][1])
        assert "request_user_decision" in legacy and "'multiple':" not in legacy
        frame = dict(jsonrpc="2.0", method="_session/event", params={
            "sessionId": scope.session_id, "type": "timer.triggered",
            "payload": {"scheduleId": "s", "scheduledAt": "2030-01-01", "payerKey": "untrusted"}})
        event = decode(scope, context(2, source="system"), frame)
        admit(db, scope, [("2", event)])
        assert await worker.once()
        assert "request_user_decision" not in str(model.requests[-1][1])
        assert "request_user_input" not in str(model.requests[-1][1])
    finally:
        worker.runtime.cache.evict(all_logs=True)
        await worker.application.api.close()


def test_draft_receipt_does_not_expose_internal_details():
    event = ToolCallResult("draft", "schedule_update", True, "", raw_output={
        "draftId": "d", "secret": "hidden", "draft": {"name": "job", "secret": "private"}})
    _, data = tool_update(event, None)
    assert data["receipt"] == {"draftId": "d", "kind": "officev3_schedule_draft", "draft": {"name": "job"}}


@pytest.mark.asyncio
async def test_device_model_grant_uses_the_resolved_operation_and_sequence():
    from box_agent.cloud.contracts import digest

    ex = bound_executor({"accessToken": "token", "orgCode": None})
    ex.batch = SimpleNamespace(events=[{"acp": {"background": True}, "type": "session.updated",
                                        "eventId": "incoming", "payload": {"operationId": "op", "seq": 7}}])
    async with run_model(None, config(), ex):
        pass
    ex.backend.call.assert_awaited_once_with(ex.batch, "model.authorize", {
        "model": "test-chat", "triggerEventId": digest("device", "op", 7),
    })
