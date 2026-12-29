from __future__ import annotations

import pytest

from box_agent.agent import Agent, Colors as AgentColors
from box_agent.cli_renderer import CliRenderer, Colors, _format_size
from box_agent.events import (
    ContentEvent,
    DoneEvent,
    StepEnd,
    StepStart,
    StopReason,
    ToolCallResult,
    ToolCallStart,
)


def test_unbounded_step_has_no_total(capsys) -> None:
    renderer = CliRenderer()
    renderer.render(StepStart(step=301, max_steps=None))
    output = capsys.readouterr().out
    assert "Step 301" in output
    assert "Step 301/" not in output


@pytest.mark.parametrize("streaming", [False, True])
def test_step_limit_does_not_repeat_rendered_summary(capsys, streaming) -> None:
    renderer = CliRenderer()
    summary = "Saved partial results; two checks remain."
    renderer.render(ContentEvent(summary, _streaming=streaming))
    renderer.render(StepEnd(step=2, elapsed_seconds=1, total_elapsed_seconds=2))
    renderer.render(DoneEvent(StopReason.MAX_STEPS, summary))

    output = capsys.readouterr().out
    assert output.count(summary) == 1
    assert "Step limit reached" in output


@pytest.mark.parametrize("boundary", [StepStart(step=2, max_steps=2), DoneEvent(StopReason.END_TURN, "earlier")])
def test_step_limit_preserves_fallback_after_earlier_output(capsys, boundary) -> None:
    renderer = CliRenderer()
    renderer.render(ContentEvent("earlier"))
    renderer.render(boundary)
    renderer.render(ContentEvent("", _streaming=True, _header=True))
    fallback = "Task couldn't be completed after 1 steps."
    renderer.render(DoneEvent(StopReason.MAX_STEPS, fallback))

    output = capsys.readouterr().out
    assert output.count(fallback) == 1
    assert "Step limit reached" not in output


def test_cli_renderer_preserves_basic_content_and_cancellation_output(capsys) -> None:
    renderer = CliRenderer()

    renderer.render(ContentEvent("hello"))
    renderer.render(DoneEvent(StopReason.CANCELLED, "ignored"))

    assert capsys.readouterr().out == (
        f"\n{Colors.BOLD}{Colors.BRIGHT_BLUE}🤖 Assistant:{Colors.RESET}\n"
        "hello\n"
        f"\n{Colors.BRIGHT_YELLOW}⚠️  Task cancelled by user.{Colors.RESET}\n"
    )


def test_cli_renderer_preserves_stream_flush_and_tool_visibility(capsys) -> None:
    renderer = CliRenderer()

    renderer.render(ContentEvent("stream", _streaming=True))
    assert renderer.streaming_active is True
    renderer.render(ToolCallStart("hidden", "bash", {"cmd": "pwd"}, user_visible=False))
    renderer.render(ToolCallStart("visible", "bash", {"cmd": "pwd"}))

    output = capsys.readouterr().out
    assert output.startswith("stream\n")
    assert "hidden" not in output
    assert f"{Colors.BRIGHT_YELLOW}🔧 Tool Call:{Colors.RESET}" in output
    assert '"cmd": "pwd"' in output
    assert renderer.streaming_active is False


def test_cli_renderer_renders_memory_search_results_and_size_labels(capsys) -> None:
    renderer = CliRenderer()

    renderer.render(
        ToolCallResult(
            "memory-1",
            "memory_search",
            True,
            "matched",
            raw_output={
                "type": "memory_search",
                "query": "preference",
                "matched_memories": [{"text": "Concise responses"}],
            },
        )
    )

    output = capsys.readouterr().out
    assert "✓ Result:" in output
    assert "🧠 Matched memories:" in output
    assert "Concise responses" in output
    assert _format_size(0) == "0B"
    assert _format_size(1024) == "1.0KB"
    assert _format_size(-1) == "?"


def test_agent_legacy_renderer_entrypoint_delegates_to_cli_renderer(capsys) -> None:
    agent = object.__new__(Agent)
    agent._streaming_active = False

    agent._render_event(ContentEvent("compatibility"))

    assert "compatibility" in capsys.readouterr().out
    assert AgentColors is Colors


def test_non_fatal_error_renders_as_warning_and_fatal_as_error(capsys):
    from box_agent.cli_renderer import CliRenderer
    from box_agent.events import ErrorEvent

    renderer = CliRenderer()
    renderer.render(ErrorEvent(message="Completion not verified: TABLE_VALIDATION_MISSING", is_fatal=False,
                               error_code="COMPLETION_GATE_UNSATISFIED"))
    notice = capsys.readouterr().out
    assert "Warning:" in notice and "❌" not in notice
    renderer.render(ErrorEvent(message="boom", is_fatal=True))
    failure = capsys.readouterr().out
    assert "❌ Error:" in failure


def test_failed_python_keeps_result_before_the_error(capsys):
    CliRenderer().render(ToolCallResult("py", "execute_code", False, "row 21", error="ValueError: bad row"))
    text = capsys.readouterr().out
    assert text.index("row 21") < text.index("ValueError: bad row")
