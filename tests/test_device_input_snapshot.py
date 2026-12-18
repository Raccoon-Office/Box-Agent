"""Native Ask User cards retain only the fields needed to answer the original device turn."""

from copy import deepcopy

import pytest

from box_agent.device_delegation import current_snapshot, input_request_snapshot
from box_agent.tools.request_user_decision_tool import RequestUserDecisionTool, matches_input_response
from box_agent.tools.request_user_input_tool import RequestUserInputTool


def envelope(raw):
    return {
        "question": raw["question"], "toolCallId": "call-4", "continuationOfTurnId": "actual-turn",
        "rawOutput": raw, "private": "drop",
    }


def decision():
    return {
        "type": "user_decision_request", "schemaVersion": 1, "status": "waiting", "requestId": "req",
        "question": "Which format?", "decisionKind": "delivery_format", "allowFreeform": True,
        "options": [{"id": "pdf", "label": "PDF"}, {"id": "doc", "label": "Word"}],
    }


def test_legacy_question_does_not_create_a_reply_target():
    assert input_request_snapshot({"question": "Project?", "private": "drop"}) == {"question": "Project?"}


async def test_input_uses_original_tool_id_and_survives_replay():
    result = await RequestUserInputTool().execute("Project?", ["project_code"], "Needed for export.")
    raw = result.raw_output
    request = envelope({**raw, "extra": "drop", "autoSubmit": {"allowed": True}})
    expected = {**raw, "requestId": "call-4"}
    clean = input_request_snapshot(request)
    assert clean == {"question": "Project?", "toolCallId": "call-4", "continuationOfTurnId": "actual-turn",
                     "rawOutput": expected}
    request["rawOutput"]["missingFields"].append("mutated")
    assert clean["rawOutput"]["missingFields"] == ["project_code"]
    assert current_snapshot({"status": "waiting_input", "inputRequest": clean})["inputRequest"] == clean
    assert matches_input_response("request_user_input", clean["rawOutput"], {
        "request_type": "input", "request_id": "call-4", "decision_kind": "missing_input",
        "tool_call_id": "call-4", "trigger": "user", "custom_text": "RC12",
    })


@pytest.mark.parametrize("multiple", [False, True])
async def test_decision_retains_choices_without_private_fields_or_automatic_consent(multiple):
    settings = ({"multiple": True, "preview": "Review the data"} if multiple else {
        "default_option_id": "pdf", "requested_auto_submit_seconds": 10, "risk_level": "low",
        "preserves_user_intent": True, "reversible": True,
    })
    outcome = await RequestUserDecisionTool(rich_cards=True).execute(
        question="Which format?", decision_kind="delivery_format", options=decision()["options"], **settings)
    raw = outcome.raw_output
    assert raw["autoSubmit"]["allowed"] is not multiple
    request = envelope(deepcopy(raw))
    request["rawOutput"].update(private="drop", deviceId="wrong-device", taskId="other-task")
    request["rawOutput"]["options"][0]["private"] = "drop"
    projected = input_request_snapshot(request)
    assert projected["rawOutput"] == {**raw, "autoSubmit": {"allowed": False}}
    assert projected == input_request_snapshot(projected)
    assert "drop" not in str(projected)
    reply = {"request_type": "decision", "request_id": raw["requestId"], "decision_kind": "delivery_format",
             "trigger": "user", "tool_call_id": "call-4"}
    reply.update({"selected_option_ids": ["doc", "pdf"]} if multiple else {"selected_option_id": "pdf"})
    assert matches_input_response("request_user_decision", projected["rawOutput"], reply)
    assert not matches_input_response("request_user_decision", projected["rawOutput"], {**reply, "trigger": "timeout"})


@pytest.mark.parametrize("patch", [
    {"type": "permission_request"}, {"status": "auto_submitted"}, {"question": "Another question"},
    {"requestId": ""}, {"schemaVersion": True}, {"decisionKind": None}, {"decisionKind": "unsafe-id"},
    {"selectionMode": "unknown"}, {"allowFreeform": "yes"}, {"options": [{}]},
    {"defaultOptionId": "unknown"}, {"preview": ["hidden"]}, {"reason": {"secret": "value"}},
    {"options": [{"id": "a", "label": "1"}, {"id": "a", "label": "2"}]},
    {"options": [{"id": "a", "label": "1"}, {"id": "b", "label": {"secret": "value"}}]},
    {"options": [{"id": "a", "label": "1"}, {"id": "b", "label": "2", "description": ["x"]}]},
])
def test_invalid_or_mismatched_decision_is_rejected(patch):
    request = envelope(decision())
    request["rawOutput"].update(patch)
    with pytest.raises(ValueError):
        input_request_snapshot(request)


@pytest.mark.parametrize("fields", [None, [], [""], [None], ["field"] * 7])
def test_invalid_input_fields_are_rejected(fields):
    with pytest.raises(ValueError):
        input_request_snapshot(envelope({
            "type": "user_input_request", "version": 1, "status": "waiting",
            "question": "Project?", "missingFields": fields,
        }))


@pytest.mark.parametrize("key", ["toolCallId", "continuationOfTurnId", "rawOutput"])
def test_partial_reply_binding_is_rejected(key):
    request = envelope(decision())
    del request[key]
    with pytest.raises(ValueError):
        input_request_snapshot(request)
