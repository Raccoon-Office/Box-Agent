from __future__ import annotations

from box_agent.goal_runtime import (
    GoalAutopilotController,
    record_goal_autopilot_progress,
)


def test_record_goal_autopilot_progress_resets_or_increments_stall_count() -> None:
    assert record_goal_autopilot_progress(
        before_signature=("active",),
        after_signature=("active",),
        no_progress_turns=1,
        no_progress_limit=2,
    ) == (2, True)
    assert record_goal_autopilot_progress(
        before_signature=("active",),
        after_signature=("complete",),
        no_progress_turns=1,
        no_progress_limit=2,
    ) == (0, False)


def test_goal_autopilot_controller_tracks_budget_and_progress() -> None:
    controller = GoalAutopilotController(
        max_turns=2,
        no_progress_limit=2,
    )

    assert controller.begin_continuation() == 1
    assert not controller.check_turn_limit()
    assert not controller.record_progress(("active",), ("active",))
    assert controller.no_progress_turns == 1
    assert controller.record_progress(("active",), ("active",))
    assert controller.no_progress_exhausted is True

    assert controller.begin_continuation() == 2
    assert controller.check_turn_limit()
    assert controller.budget_exhausted is True
