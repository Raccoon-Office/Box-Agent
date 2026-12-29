"""Message identities remain additive across ordinary and exceptional outputs."""

import pytest

from box_agent.acp.message_display import MessageDisplay
from box_agent.events import ContentEvent, DoneEvent, InjectedMessageEvent, LLMOutputEvent, StopReason
from box_agent.injections import InjectionKind, MessageInjection


def test_final_receipt_matches_stream_without_output_snapshot():
    display = MessageDisplay()
    first = display.observe(ContentEvent(content="Hello ", _streaming=True))
    assert display.observe(ContentEvent(content="world", _streaming=True)) == first
    display.observe(DoneEvent(stop_reason=StopReason.END_TURN, final_content="Hello world"))
    assert display.receipt(completed=True, duration_ms=0)["finalMessageIds"] == [first["messageId"]]
    assert display.final_content == "Hello world"


def test_snapshot_only_continuation_preserves_answer_and_changes_output_identity():
    display = MessageDisplay()
    first = display.observe(LLMOutputEvent(step=1, content="Hello wor"))
    display.observe(MessageInjection(InjectionKind.TEXT_CONTINUATION, "continue").apply([]))
    second = display.observe(LLMOutputEvent(step=2, content="ld"))
    assert first["messageId"] == second["messageId"]
    assert first["outputId"] != second["outputId"]
    display.observe(DoneEvent(stop_reason=StopReason.END_TURN, final_content="ld"))
    assert display.receipt(completed=True, duration_ms=2)["finalMessageIds"] == [second["messageId"]]
    assert display.final_content == "Hello world"


@pytest.mark.parametrize("final_snapshot", [False, True])
def test_final_content_combines_continuations_without_duplicating_stream_snapshots(final_snapshot):
    display = MessageDisplay()
    first = display.observe(ContentEvent(content="Hello wor", _streaming=True))
    display.observe(LLMOutputEvent(step=1, content="Hello wor"))
    display.observe(MessageInjection(InjectionKind.TEXT_CONTINUATION, "continue").apply([]))
    second = display.observe(ContentEvent(content="ld", _streaming=True))
    if final_snapshot:
        display.observe(LLMOutputEvent(step=2, content="ld"))
    display.observe(DoneEvent(stop_reason=StopReason.END_TURN, final_content="ld"))
    assert first["messageId"] == second["messageId"]
    assert display.final_content == "Hello world"
    assert display.receipt(completed=True, duration_ms=2)["finalMessageIds"] == [first["messageId"]]
    display.begin_run()
    assert display.final_content == ""


@pytest.mark.parametrize("kind", [InjectionKind.BUDGET, InjectionKind.NO_PROGRESS])
def test_runtime_advice_preserves_pending_text_continuation(kind):
    display = MessageDisplay()
    first = display.observe(LLMOutputEvent(step=1, content="Hello wor"))
    display.observe(MessageInjection(InjectionKind.TEXT_CONTINUATION, "continue").apply([]))
    display.observe(MessageInjection(kind, "wrap up soon").apply([]))
    second = display.observe(LLMOutputEvent(step=2, content="ld"))
    assert first["messageId"] == second["messageId"]
    assert first["outputId"] != second["outputId"]


@pytest.mark.parametrize("kind", [
    InjectionKind.USER_SUPPLEMENT,
    InjectionKind.TASK_CONTINUATION,
    InjectionKind.OUTPUT_RECOVERY,
    InjectionKind.STREAM_RECOVERY,
    InjectionKind.REQUEST_RECOVERY,
])
def test_new_task_or_recovery_cancels_pending_text_continuation(kind):
    display = MessageDisplay()
    first = display.observe(LLMOutputEvent(step=1, content="Hello wor"))
    display.observe(MessageInjection(InjectionKind.TEXT_CONTINUATION, "continue").apply([]))
    display.observe(MessageInjection(kind, "new answer").apply([]))
    second = display.observe(LLMOutputEvent(step=2, content="Replacement"))
    assert first["messageId"] != second["messageId"]
    display.observe(DoneEvent(stop_reason=StopReason.END_TURN, final_content="Replacement"))
    assert display.receipt(completed=True, duration_ms=1)["finalMessageIds"] == [second["messageId"]]
    assert display.final_content == "Replacement"


@pytest.mark.parametrize("reason", [StopReason.CANCELLED, StopReason.ERROR, StopReason.MAX_TOKENS])
def test_non_successful_done_cannot_classify_partial_text(reason):
    display = MessageDisplay()
    display.observe(ContentEvent(content="partial", _streaming=True))
    display.observe(LLMOutputEvent(step=1, content="partial"))
    display.observe(DoneEvent(stop_reason=reason, final_content="partial"))
    assert display.receipt(completed=True, duration_ms=1)["finalMessageIds"] == []
    assert display.final_content == ""


def test_tool_preamble_is_distinct_from_snapshot_only_final_answer():
    display = MessageDisplay()
    preamble = display.observe(ContentEvent(content="Checking", _streaming=True))
    display.observe(LLMOutputEvent(step=1, content="Checking", tool_calls=[{"name": "read_file"}]))
    final = display.observe(LLMOutputEvent(step=2, content="Answer"))
    assert preamble["messageId"] != final["messageId"]
    display.observe(DoneEvent(stop_reason=StopReason.END_TURN, final_content="Answer"))
    assert display.receipt(completed=True, duration_ms=1)["finalMessageIds"] == [final["messageId"]]
    assert display.final_content == "Answer"


def test_user_supplements_retain_completed_answers_once_across_later_tools():
    display = MessageDisplay()
    first = display.observe(ContentEvent(content="First", _streaming=True))
    display.observe(LLMOutputEvent(step=1, content="First"))
    supplement = MessageInjection(InjectionKind.USER_SUPPLEMENT, "Next question").apply([], after_answer=True)
    display.observe(supplement)
    display.observe(supplement)
    display.observe(LLMOutputEvent(step=2, content="Checking", tool_calls=[{"name": "search"}]))
    second = display.observe(LLMOutputEvent(step=3, content="Second", finish_reason="end_turn"))
    display.observe(supplement)
    last = display.observe(ContentEvent(content="Last", _streaming=True))
    assert display.receipt(completed=True, duration_ms=1)["finalMessageIds"] == []
    display.observe(DoneEvent(stop_reason=StopReason.END_TURN, final_content="Last"))
    assert display.receipt(completed=True, duration_ms=1)["finalMessageIds"] == [
        first["messageId"], second["messageId"], last["messageId"],
    ]
    assert display.final_content == "Last"
    assert display.receipt(completed=True, duration_ms=1, include_previous=False)["finalMessageIds"] == [
        last["messageId"],
    ]
    assert display.receipt(completed=False, duration_ms=1)["finalMessageIds"] == []
    display.begin_run()
    fresh = display.observe(LLMOutputEvent(step=1, content="Fresh"))
    display.observe(DoneEvent(stop_reason=StopReason.END_TURN, final_content="Fresh"))
    assert display.receipt(completed=True, duration_ms=1)["finalMessageIds"] == [fresh["messageId"]]


@pytest.mark.parametrize("output", [
    LLMOutputEvent(step=1, content="Searching", tool_calls=[{"name": "search"}]),
    LLMOutputEvent(step=1, content="Partial", finish_reason="length"),
    LLMOutputEvent(step=1, content="   "),
])
def test_supplement_before_a_complete_answer_keeps_only_the_last_answer(output):
    display = MessageDisplay()
    display.observe(output)
    display.observe(MessageInjection(InjectionKind.USER_SUPPLEMENT, "More").apply([]))
    last = display.observe(LLMOutputEvent(step=2, content="Combined"))
    display.observe(DoneEvent(stop_reason=StopReason.END_TURN, final_content="Combined"))
    assert display.receipt(completed=True, duration_ms=1)["finalMessageIds"] == [last["messageId"]]


@pytest.mark.parametrize("injection", [
    InjectedMessageEvent(content="More", kind=InjectionKind.USER_SUPPLEMENT.value,
                         status="cancelled", after_answer=True),
    InjectedMessageEvent(content="More", kind=InjectionKind.USER_SUPPLEMENT.value, local_reply="Refused"),
    MessageInjection(InjectionKind.RUNTIME_STATE, "Update").apply([]),
])
def test_internal_or_unapplied_input_does_not_promote_an_answer(injection):
    display = MessageDisplay()
    display.observe(LLMOutputEvent(step=1, content="Draft"))
    display.observe(injection)
    last = display.observe(LLMOutputEvent(step=2, content="Last"))
    display.observe(DoneEvent(stop_reason=StopReason.END_TURN, final_content="Last"))
    assert display.receipt(completed=True, duration_ms=1)["finalMessageIds"] == [last["messageId"]]
