"""Direct behavior tests for kernel-owned tool invocation mechanics."""

from __future__ import annotations

import asyncio
import gc
import hashlib
from typing import Any
from unittest.mock import AsyncMock

import pytest

from box_agent.kernel.tool_engine import (
    ToolBatchCompleted,
    ToolEngine,
    ToolEngineActivity,
    ToolEngineProgress,
    ToolInvocationCompleted,
    ToolInvocationRequest,
)
from box_agent.run_control import RunControl
from box_agent.session_log import SessionLogDurabilityError
from box_agent.tools.base import EventEmittingTool, Tool, ToolInvocationContext, ToolResult, current_tool_run_control


class _TestTool(Tool):
    @property
    def description(self) -> str:
        return "deterministic test tool"

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "value": {"type": "string"},
                "delay": {"type": "number"},
            },
            "additionalProperties": False,
        }


def _engine(
    tools: dict[str, Tool],
    *,
    is_cancelled=lambda: False,
    run_control=None,
    activity_interval_seconds: float = 0.005,
    cancel_grace_seconds: float = 0.02,
    max_parallel_tools: int = 2,
    batch_timeout_seconds: float | None = 0.1,
    web_search_concurrency: int = 1,
) -> ToolEngine:
    return ToolEngine(
        tools=tools,
        is_cancelled=is_cancelled,
        run_control=run_control,
        activity_interval_seconds=activity_interval_seconds,
        event_poll_interval_seconds=0.002,
        cancel_grace_seconds=cancel_grace_seconds,
        max_parallel_tools=max_parallel_tools,
        batch_timeout_seconds=batch_timeout_seconds,
        web_search_concurrency=web_search_concurrency,
        web_search_tool_name="web_search",
        passthrough_exceptions=(SessionLogDurabilityError,),
    )


@pytest.mark.asyncio
async def test_serial_ordinary_invocation_relays_activity_before_real_result() -> None:
    release = asyncio.Event()
    expected = ToolResult(
        success=True,
        content="ordinary complete",
        raw_output={"kind": "ordinary"},
    )

    class OrdinaryTool(_TestTool):
        finished = False

        @property
        def name(self) -> str:
            return "ordinary"

        async def execute(self, **_kwargs: Any) -> ToolResult:
            await release.wait()
            self.finished = True
            return expected

    tool = OrdinaryTool()
    records = []
    activity_observed_while_running = False
    async for record in _engine({"ordinary": tool}).invoke_serial(
        ToolInvocationRequest(
            call_id="ordinary-1",
            tool_name="ordinary",
            arguments={},
        )
    ):
        records.append(record)
        if isinstance(record, ToolEngineActivity):
            activity_observed_while_running = (
                activity_observed_while_running or not tool.finished
            )
            release.set()

    assert activity_observed_while_running is True
    assert records[0] == ToolEngineActivity(tool_name="ordinary")
    assert isinstance(records[-1], ToolInvocationCompleted)
    assert records[-1].call_id == "ordinary-1"
    assert records[-1].index == 0
    assert records[-1].result is expected


@pytest.mark.asyncio
async def test_serial_event_tool_relays_queued_event_before_completion() -> None:
    progress_event = {"phase": "halfway", "call_id": "event-1"}
    expected = ToolResult(success=True, content="event complete")

    class ProgressTool(EventEmittingTool, _TestTool):
        def __init__(self) -> None:
            super().__init__()
            self.finished = False

        @property
        def name(self) -> str:
            return "event_tool"

        async def execute(self, **_kwargs: Any) -> ToolResult:
            assert self._event_queue is not None
            self._event_queue.put_nowait(progress_event)
            await asyncio.sleep(0.01)
            self.finished = True
            return expected

    tool = ProgressTool()
    records = []
    progress_was_live = False
    async for record in _engine(
        {"event_tool": tool},
        activity_interval_seconds=1.0,
    ).invoke_serial(
        ToolInvocationRequest(
            call_id="event-1",
            tool_name="event_tool",
            arguments={},
        )
    ):
        records.append(record)
        if isinstance(record, ToolEngineProgress):
            progress_was_live = not tool.finished

    assert progress_was_live is True
    assert records[0] == ToolEngineProgress(event=progress_event)
    assert isinstance(records[-1], ToolInvocationCompleted)
    assert records[-1].result is expected


@pytest.mark.asyncio
async def test_serial_stop_returns_while_retaining_cleanup_past_grace_boundary() -> None:
    control = RunControl()
    class CancellationTool(_TestTool):
        def __init__(self) -> None:
            super().__init__()
            self.started = False
            self.cancel_count = 0
            self.release = asyncio.Event()
            self.stopped = asyncio.Event()

        @property
        def name(self) -> str:
            return "cancellable"

        async def execute(self, **_kwargs: Any) -> ToolResult:
            self.started = True
            while not self.release.is_set():
                try:
                    await self.release.wait()
                except asyncio.CancelledError:
                    self.cancel_count += 1
            self.stopped.set()
            return ToolResult(success=True, content="late completion")

    tool = CancellationTool()
    grace_seconds = 0.02
    async def collect_records():
        return [
            record
            async for record in _engine(
                {"cancellable": tool},
                is_cancelled=lambda: control.cancelled,
                run_control=control,
                activity_interval_seconds=15.0,
                cancel_grace_seconds=grace_seconds,
            ).invoke_serial(
                ToolInvocationRequest(
                    call_id="cancel-1",
                    tool_name="cancellable",
                    arguments={},
                )
            )
        ]

    runner = asyncio.create_task(collect_records())
    try:
        while not tool.started:
            await asyncio.sleep(0)
        control.request_cancel()
        records = await asyncio.wait_for(asyncio.shield(runner), 0.5)
        assert tool.cancel_count == 1
        assert not tool.stopped.is_set()
        assert control.has_pending_cleanup
        assert not await control.wait_cleanup(timeout=0.01)

        completion = records[-1]
        assert isinstance(completion, ToolInvocationCompleted)
        assert completion.result == ToolResult(
            success=False,
            content="",
            error="Tool execution cancelled before completion.",
        )
        assert tool.cancel_count == 1
        tool.release.set()
        assert await control.wait_cleanup(timeout=1)
        assert tool.stopped.is_set()
        assert not control.has_pending_cleanup
    finally:
        tool.release.set()
        if not runner.done():
            await asyncio.wait_for(runner, timeout=0.1)
        await asyncio.wait_for(tool.stopped.wait(), timeout=0.1)


@pytest.mark.asyncio
async def test_parallel_batch_caps_concurrency_and_is_addressable_in_call_order() -> None:
    heartbeat_seen = asyncio.Event()

    class ParallelTool(_TestTool):
        parallel_safe = True

        def __init__(self) -> None:
            self.current = 0
            self.peak = 0
            self.completed = 0
            self.finish_order: list[str] = []
            self.release_first = asyncio.Event()

        @property
        def name(self) -> str:
            return "parallel"

        async def execute(
            self,
            value: str = "",
            delay: float = 0.0,
        ) -> ToolResult:
            self.current += 1
            self.peak = max(self.peak, self.current)
            try:
                if value == "0":
                    await self.release_first.wait()
                elif value == "1":
                    await heartbeat_seen.wait()
                elif value == "3":
                    self.release_first.set()
                else:
                    await asyncio.sleep(delay)
                return ToolResult(success=True, content=f"ok:{value}")
            finally:
                self.current -= 1
                self.completed += 1
                self.finish_order.append(value)

    tool = ParallelTool()
    delays = (0.0, 0.012, 0.0, 0.0)
    requests = tuple(
        ToolInvocationRequest(
            call_id=f"parallel-{index}",
            tool_name="parallel",
            arguments={"value": str(index), "delay": delays[index]},
        )
        for index in range(4)
    )
    completion: ToolBatchCompleted | None = None
    activity_was_live = False
    async for record in _engine(
        {"parallel": tool},
        max_parallel_tools=2,
        batch_timeout_seconds=0.2,
    ).invoke_parallel(requests):
        if isinstance(record, ToolEngineActivity):
            heartbeat_seen.set()
            activity_was_live = (
                activity_was_live or tool.completed < len(requests)
            )
        elif isinstance(record, ToolBatchCompleted):
            completion = record

    assert activity_was_live is True
    assert tool.peak == 2
    assert tool.finish_order == ["1", "2", "3", "0"]
    assert completion is not None
    assert [outcome.call_id for outcome in completion.outcomes] == [
        "parallel-0",
        "parallel-1",
        "parallel-2",
        "parallel-3",
    ]
    assert [outcome.index for outcome in completion.outcomes] == [0, 1, 2, 3]
    assert [outcome.result.content for outcome in completion.outcomes] == [
        "ok:0",
        "ok:1",
        "ok:2",
        "ok:3",
    ]
    assert completion.outcomes_by_id["parallel-2"] is completion.outcomes[2]


@pytest.mark.asyncio
async def test_parallel_timeout_keeps_completed_result_and_synthesizes_missing(monkeypatch) -> None:
    class PartlyHangingTool(_TestTool):
        parallel_safe = True

        def __init__(self) -> None:
            self.cancelled = False
            self.fast_completed = False

        @property
        def name(self) -> str:
            return "partial"

        async def execute(
            self,
            value: str = "",
            delay: float = 0.0,
        ) -> ToolResult:
            if value == "hang":
                try:
                    await asyncio.Event().wait()
                finally:
                    self.cancelled = True
            await asyncio.sleep(delay)
            self.fast_completed = True
            return ToolResult(success=True, content=f"ok:{value}")

    tool = PartlyHangingTool()
    # Advance past the deadline only after the fast sibling has completed.
    # Real event-loop delays must not turn the intended success into a timeout.
    monkeypatch.setattr(
        "box_agent.tools.engine.scheduler.perf_counter",
        lambda: 0.03 if tool.fast_completed else 0.0,
    )
    records = [
        record
        async for record in _engine(
            {"partial": tool},
            activity_interval_seconds=1.0,
            max_parallel_tools=2,
            batch_timeout_seconds=0.02,
        ).invoke_parallel(
            (
                ToolInvocationRequest(
                    call_id="fast",
                    tool_name="partial",
                    arguments={"value": "fast", "delay": 0.005},
                ),
                ToolInvocationRequest(
                    call_id="hang",
                    tool_name="partial",
                    arguments={"value": "hang"},
                ),
            )
        )
    ]

    completion = records[-1]
    assert isinstance(completion, ToolBatchCompleted)
    assert completion.timed_out is True
    assert completion.cancelled is False
    assert completion.outcomes_by_id["fast"].result == ToolResult(
        success=True,
        content="ok:fast",
    )
    assert completion.outcomes_by_id["hang"].result == ToolResult(
        success=False,
        content="",
        error=(
            "Tool execution timed out after 0.02s; "
            "continuing with partial parallel results."
        ),
    )
    assert tool.cancelled is True


@pytest.mark.asyncio
@pytest.mark.parametrize("limit, wrapup_at", [(1800, 1500), (900, 750), (0, None)])
async def test_parallel_wrapup_uses_the_configured_limit_and_defers_queued_work(
    monkeypatch, limit, wrapup_at,
):
    now = 0.0
    started = asyncio.Event()
    release = asyncio.Event()
    notified = asyncio.Event()
    calls = []
    monkeypatch.setattr("box_agent.tools.engine.scheduler.perf_counter", lambda: now)

    class ChildTool(_TestTool):
        name = "child"
        supports_parallel_handoff = True
        uses_invocation_context = True

        async def _invoke_validated(self, arguments, *, context):
            value = arguments["value"]
            calls.append(value)
            if value == "first":
                window = context.parallel_window
                if window is not None:
                    window.on_wrapup = notified.set
                started.set()
                await release.wait()
            return ToolResult(success=True, content=value)

    async def collect():
        return [
            record async for record in _engine(
                {"child": ChildTool()}, max_parallel_tools=1, batch_timeout_seconds=limit,
            ).invoke_parallel([
                ToolInvocationRequest(call_id=value, tool_name="child", arguments={"value": value})
                for value in ("first", "queued")
            ])
        ]

    task = asyncio.create_task(collect())
    try:
        await asyncio.wait_for(started.wait(), timeout=2)
        now = wrapup_at if wrapup_at is not None else 1800
        if wrapup_at is not None:
            await asyncio.wait_for(notified.wait(), timeout=2)
        release.set()
        records = await asyncio.wait_for(task, timeout=2)
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    batch = records[-1]
    assert isinstance(batch, ToolBatchCompleted)
    assert batch.outcomes_by_id["first"].result.success
    queued = batch.outcomes_by_id["queued"].result
    if wrapup_at is None:
        assert calls == ["first", "queued"]
        assert queued.success
        assert not notified.is_set()
    else:
        assert calls == ["first"]
        assert queued.raw_output["code"] == "PARALLEL_BATCH_NOT_STARTED"


@pytest.mark.asyncio
async def test_user_stop_after_parallel_deadline_does_not_rejoin_unfinished_cleanup():
    control = RunControl()
    cleaning, release = asyncio.Event(), asyncio.Event()

    class DelayedTool(_TestTool):
        name = "slow"

        async def execute(self):
            while not release.is_set():
                try:
                    await release.wait()
                except asyncio.CancelledError:
                    cleaning.set()
            return ToolResult(success=False, error="stopped")

    engine = _engine({"slow": DelayedTool()}, is_cancelled=lambda: control.cancelled,
                     run_control=control, batch_timeout_seconds=0.02)
    try:
        records = [record async for record in engine.invoke_parallel([
            ToolInvocationRequest("slow", "slow", {})
        ])]
        assert records[-1].timed_out and cleaning.is_set()
        control.request_cancel()
        await asyncio.wait_for(control.finish_cancelled_turn(), 0.5)
        assert control.has_pending_cleanup
        assert not await control.wait_cleanup(timeout=0.01)
        release.set()
        assert await control.wait_cleanup(timeout=1)
    finally:
        release.set()
        await control.wait_cleanup(timeout=1)


@pytest.mark.asyncio
@pytest.mark.parametrize("delayed_cleanup", [False, True])
async def test_turn_stop_keeps_finished_parallel_result_and_never_starts_queued_sibling(delayed_cleanup):
    control = RunControl()
    both_running = asyncio.Event()
    cleanup_release = asyncio.Event()
    entered, stopped = [], []

    class ParallelTool(_TestTool):
        name = "parallel"

        async def execute(self, value):
            entered.append(value)
            if value == "finished":
                return ToolResult(success=True, content=value)
            if len(entered) == 3:
                both_running.set()
            try:
                await asyncio.Event().wait()
            finally:
                if delayed_cleanup:
                    await cleanup_release.wait()
                stopped.append(value)

    engine = _engine({"parallel": ParallelTool()}, is_cancelled=lambda: control.cancelled,
                     run_control=control, max_parallel_tools=2, batch_timeout_seconds=None)

    async def collect():
        return [event async for event in engine.invoke_parallel([
            ToolInvocationRequest(value, "parallel", {"value": value})
            for value in ("finished", "left", "right", "queued")
        ])]

    task = asyncio.create_task(collect())
    try:
        await asyncio.wait_for(both_running.wait(), 2)
        control.request_cancel()
        records = await asyncio.wait_for(task, 2)
        completion = records[-1]
        assert completion.cancelled
        assert entered == ["finished", "left", "right"]
        assert sorted(stopped) == ([] if delayed_cleanup else ["left", "right"])
        assert control.has_pending_cleanup is delayed_cleanup
        assert [item.result.success for item in completion.outcomes] == [True, False, False, False]
        cleanup_release.set()
        assert await control.wait_cleanup(timeout=1)
        assert sorted(stopped) == ["left", "right"]
    finally:
        cleanup_release.set()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await control.wait_cleanup(timeout=1)


@pytest.mark.asyncio
async def test_stopped_delegation_keeps_child_cleanup_visible_to_the_parent_run():
    control = RunControl()
    started, cleaning, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    child_controls = []

    class ChildTool(_TestTool):
        name = "child"

        async def execute(self):
            child_controls.append(current_tool_run_control())
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                cleaning.set()
                await release.wait()

    class DelegationTool(_TestTool):
        name = "delegation"

        async def execute(self):
            # Like a child agent, the nested scheduler inherits the current
            # run through its invocation context rather than creating a run.
            async for _record in _engine({"child": ChildTool()}).invoke_serial(
                ToolInvocationRequest("child-1", "child", {}),
            ):
                pass
            return ToolResult(success=True, content="child finished")

    async def collect():
        return [record async for record in _engine(
            {"delegation": DelegationTool()},
            is_cancelled=lambda: control.cancelled, run_control=control,
        ).invoke_serial(ToolInvocationRequest("parent-1", "delegation", {}))]

    task = asyncio.create_task(collect())
    try:
        await asyncio.wait_for(started.wait(), 1)
        control.request_cancel()
        records = await asyncio.wait_for(asyncio.shield(task), 0.5)
        assert child_controls == [control]
        assert cleaning.is_set()
        assert not records[-1].result.success
        assert control.has_pending_cleanup
        assert not await control.wait_cleanup(timeout=0.01)
        release.set()
        assert await control.wait_cleanup(timeout=1)
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
        await control.wait_cleanup(timeout=1)


@pytest.mark.asyncio
@pytest.mark.parametrize("parallel", [False, True])
async def test_cleanup_failure_during_grace_does_not_confirm_resource_shutdown(parallel):
    control = RunControl()
    started = asyncio.Event()

    class FailingCleanupTool(_TestTool):
        name = "failure"

        async def execute(self):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                raise RuntimeError("resource cleanup failed")

    engine = _engine({"failure": FailingCleanupTool()},
                     is_cancelled=lambda: control.cancelled, run_control=control)
    request = ToolInvocationRequest("failure", "failure", {})

    async def collect():
        stream = engine.invoke_parallel([request]) if parallel else engine.invoke_serial(request)
        return [record async for record in stream]

    task = asyncio.create_task(collect())
    await asyncio.wait_for(started.wait(), 1)
    control.request_cancel()
    records = await asyncio.wait_for(task, 1)
    outcome = records[-1].outcomes[0] if parallel else records[-1]
    assert not outcome.result.success
    assert not control.has_pending_cleanup
    assert control.cleanup_failed
    assert not control.cleanup_confirmed
    assert control.needs_runtime_replacement


@pytest.mark.asyncio
async def test_parallel_cancellation_synthesizes_existing_error() -> None:
    class BlockingTool(_TestTool):
        parallel_safe = True

        def __init__(self) -> None:
            self.started = False

        @property
        def name(self) -> str:
            return "blocking"

        async def execute(self, **_kwargs: Any) -> ToolResult:
            self.started = True
            await asyncio.Event().wait()
            return ToolResult(success=True, content="unreachable")

    tool = BlockingTool()
    records = [
        record
        async for record in _engine(
            {"blocking": tool},
            is_cancelled=lambda: tool.started,
            activity_interval_seconds=1.0,
            batch_timeout_seconds=None,
        ).invoke_parallel(
            (
                ToolInvocationRequest(
                    call_id="blocking-1",
                    tool_name="blocking",
                    arguments={},
                ),
            )
        )
    ]

    completion = records[-1]
    assert isinstance(completion, ToolBatchCompleted)
    assert completion.timed_out is False
    assert completion.cancelled is True
    assert completion.outcomes_by_id["blocking-1"].result == ToolResult(
        success=False,
        content="",
        error="Tool execution cancelled before completion.",
    )


@pytest.mark.asyncio
async def test_configured_durability_exception_propagates_from_invocation() -> None:
    failure = SessionLogDurabilityError("disk full")

    class DurabilityFailureTool(_TestTool):
        @property
        def name(self) -> str:
            return "durability_failure"

        async def execute(self, **_kwargs: Any) -> ToolResult:
            raise failure

    engine = _engine({"durability_failure": DurabilityFailureTool()})

    with pytest.raises(SessionLogDurabilityError) as captured:
        async for _record in engine.invoke_serial(
            ToolInvocationRequest(
                call_id="durability-1",
                tool_name="durability_failure",
                arguments={},
            )
        ):
            pass

    assert captured.value is failure


@pytest.mark.asyncio
async def test_serial_cancellation_propagates_durability_failure_during_grace() -> None:
    failure = SessionLogDurabilityError("cancel cleanup flush failed")

    class CancelCleanupFailureTool(EventEmittingTool, _TestTool):
        def __init__(self) -> None:
            super().__init__()
            self.started = False

        @property
        def name(self) -> str:
            return "cancel_cleanup_failure"

        async def execute(self, **_kwargs: Any) -> ToolResult:
            self.started = True
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                raise failure

    tool = CancelCleanupFailureTool()

    with pytest.raises(SessionLogDurabilityError) as captured:
        async for _record in _engine(
            {"cancel_cleanup_failure": tool},
            is_cancelled=lambda: tool.started,
            activity_interval_seconds=1.0,
            cancel_grace_seconds=0.05,
        ).invoke_serial(
            ToolInvocationRequest(
                call_id="cancel-cleanup-1",
                tool_name="cancel_cleanup_failure",
                arguments={},
            )
        ):
            pass

    assert captured.value is failure


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["append_file", "generate_image"])
async def test_cancellation_at_final_verification_preserves_committed_receipt(tmp_path, monkeypatch, name):
    from box_agent.tools import file_tools, image_generation_tool

    if name == "append_file":
        module = file_tools
        tool = file_tools.AppendTool(workspace_dir=str(tmp_path))
        target = tmp_path / "a.txt"
        target.write_bytes(b"a")
        args = {"path": target.name, "content": "b"}
        before, expected = hashlib.sha256(b"a").hexdigest(), b"ab"
    else:
        module = image_generation_tool
        tool = image_generation_tool.GenerateImageTool(
            workspace_dir=str(tmp_path), endpoint="https://example.test/generate",
        )
        monkeypatch.setattr(tool, "_request_image", AsyncMock(return_value=(b"image", "image/png")))
        target = tmp_path / "a.png"
        args = {"prompt": "image", "output_path": target.name, "watermark": False}
        before, expected = None, b"image"

    control = RunControl()
    engine = _engine({name: tool}, is_cancelled=lambda: control.cancelled, run_control=control)
    loop = asyncio.get_running_loop()
    verify = module.file_change_result

    def cancel_during_verification(*args, **kwargs):
        assert target.read_bytes() == expected
        loop.call_soon_threadsafe(control.request_cancel)
        return verify(*args, **kwargs)

    monkeypatch.setattr(module, "file_change_result", cancel_during_verification)
    events = [event async for event in engine.invoke_serial(ToolInvocationRequest("write", name, args))]
    result = events[-1].result
    assert control.cancelled and target.read_bytes() == expected
    assert result.success, result.error
    assert result.raw_output["file_changes_version"] == 2
    assert result.raw_output["file_changes"] == [{
        "path": target.name, "before_sha256": before, "after_sha256": hashlib.sha256(expected).hexdigest(),
    }]


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["record", "verify", "scoped_verify"])
async def test_cancel_during_slow_external_append_keeps_committed_result(tmp_path, monkeypatch, phase):
    import threading
    from box_agent.tools import attachment_versions, file_change_receipts, file_tools

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    target = tmp_path / "outside.txt"
    target.write_bytes(b"a")
    tool = file_tools.AppendTool(workspace_dir=str(workspace))
    if phase == "scoped_verify":
        from box_agent.tools.background_delegation import _WriteScopedTool
        tool = _WriteScopedTool(tool, str(workspace), (str(target),))
    control = RunControl()
    engine = _engine({tool.name: tool}, is_cancelled=lambda: control.cancelled, run_control=control)
    loop = asyncio.get_running_loop()
    loop_thread = threading.get_ident()
    release = threading.Event()
    module, name = ((attachment_versions, "record_unrestricted_write") if phase == "record"
                    else (file_change_receipts, "file_hash"))
    original = getattr(module, name)

    def cancel_after_commit(*args):
        assert target.read_bytes() == b"ab"
        loop.call_soon_threadsafe(control.request_cancel)
        if threading.get_ident() != loop_thread:
            assert release.wait(10)
        return original(*args)

    monkeypatch.setattr(module, name, cancel_after_commit)
    request = ToolInvocationRequest("append", tool.name, {"path": str(target), "content": "b"})
    try:
        events = [event async for event in engine.invoke_serial(request)]
        result = events[-1].result
        assert control.cancelled and control.has_pending_cleanup
        assert result.success and result.raw_output == {"type": "artifact", "path": str(target)}
        assert not result._external_file_changed  # The version is not verified yet.
    finally:
        release.set()
        await control.wait_cleanup(timeout=5)
    assert control.cleanup_confirmed and target.read_bytes() == b"ab"
    assert not result._external_file_changed  # A late worker must not mutate an emitted result.


@pytest.mark.asyncio
@pytest.mark.parametrize("external", [False, True])
@pytest.mark.parametrize("committed", [False, True])
async def test_child_append_cancellation_at_atomic_replace(tmp_path, monkeypatch, external, committed):
    import threading
    from box_agent.tools import file_tools
    from box_agent.tools.background_delegation import _WriteScopedTool

    root = tmp_path / "workspace"
    root.mkdir()
    target = (tmp_path if external else root) / "note.txt"
    target.write_bytes(b"a")
    tool = _WriteScopedTool(file_tools.AppendTool(workspace_dir=str(root)), str(root), (str(target),))
    control = RunControl()
    engine = _engine({tool.name: tool}, is_cancelled=lambda: control.cancelled, run_control=control)
    request = ToolInvocationRequest("append", tool.name, {"path": str(target), "content": "b"})
    loop, release = asyncio.get_running_loop(), threading.Event()
    loop_thread = threading.get_ident()
    token = file_tools.child_file_versions.set({})
    try:
        file_tools.record_child_write(target.resolve())
        # Stop at the worker's final version check or immediately after its atomic replace.
        name = "record_child_write" if committed else "check_child_write"
        original = getattr(file_tools, name)

        def cancel_in_worker(path):
            if threading.get_ident() != loop_thread:
                loop.call_soon_threadsafe(control.request_cancel)
                assert release.wait(10)
            return original(path)

        monkeypatch.setattr(file_tools, name, cancel_in_worker)
        try:
            events = [event async for event in engine.invoke_serial(request)]
            result = events[-1].result
            assert control.cancelled and control.has_pending_cleanup
            assert target.read_bytes() == (b"ab" if committed else b"a")
            assert result.success is committed
            if committed:
                assert result.raw_output == {"type": "artifact", "path": str(target)}
                assert not result._external_file_changed
        finally:
            release.set()
            assert await control.wait_cleanup(5)
        assert target.read_bytes() == (b"ab" if committed else b"a")
        assert file_tools.check_child_write(target) is None
    finally:
        file_tools.child_file_versions.reset(token)


@pytest.mark.asyncio
async def test_serial_cancellation_return_during_grace_keeps_synthetic_result() -> None:
    class CancelCleanupReturnsTool(EventEmittingTool, _TestTool):
        def __init__(self) -> None:
            super().__init__()
            self.started = False
            self.completed_during_grace = False

        @property
        def name(self) -> str:
            return "cancel_cleanup_returns"

        async def execute(self, **_kwargs: Any) -> ToolResult:
            self.started = True
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                await asyncio.sleep(0.005)
                self.completed_during_grace = True
                return ToolResult(success=True, content="late success")

    tool = CancelCleanupReturnsTool()
    loop = asyncio.get_running_loop()
    previous_handler = loop.get_exception_handler()
    loop_contexts: list[dict[str, Any]] = []
    loop.set_exception_handler(
        lambda _loop, context: loop_contexts.append(context)
    )
    stream = _engine(
        {"cancel_cleanup_returns": tool},
        is_cancelled=lambda: tool.started,
        activity_interval_seconds=1.0,
        cancel_grace_seconds=0.05,
    ).invoke_serial(
        ToolInvocationRequest(
            call_id="cancel-cleanup-return-1",
            tool_name="cancel_cleanup_returns",
            arguments={},
        )
    )

    try:
        records = [record async for record in stream]
        await stream.aclose()
        del stream
        gc.collect()
        await asyncio.sleep(0)
    finally:
        loop.set_exception_handler(previous_handler)

    assert tool.completed_during_grace is True
    completion = records[-1]
    assert isinstance(completion, ToolInvocationCompleted)
    assert completion.result == ToolResult(
        success=False,
        content="",
        error="Tool execution cancelled before completion.",
    )
    assert not any(
        context.get("message") == "Task exception was never retrieved"
        for context in loop_contexts
    )


@pytest.mark.asyncio
async def test_serial_cancellation_cancelled_error_during_grace_keeps_synthetic_result() -> None:
    class CancelCleanupCancelsTool(EventEmittingTool, _TestTool):
        def __init__(self) -> None:
            super().__init__()
            self.started = False
            self.completed_during_grace = False

        @property
        def name(self) -> str:
            return "cancel_cleanup_cancels"

        async def execute(self, **_kwargs: Any) -> ToolResult:
            self.started = True
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                await asyncio.sleep(0)
                self.completed_during_grace = True
                raise

    tool = CancelCleanupCancelsTool()
    loop = asyncio.get_running_loop()
    previous_handler = loop.get_exception_handler()
    loop_contexts: list[dict[str, Any]] = []
    loop.set_exception_handler(
        lambda _loop, context: loop_contexts.append(context)
    )
    stream = _engine(
        {"cancel_cleanup_cancels": tool},
        is_cancelled=lambda: tool.started,
        activity_interval_seconds=1.0,
        cancel_grace_seconds=0.05,
    ).invoke_serial(
        ToolInvocationRequest(
            call_id="cancel-cleanup-cancelled-1",
            tool_name="cancel_cleanup_cancels",
            arguments={},
        )
    )

    try:
        records = [record async for record in stream]
        await stream.aclose()
        del stream
        gc.collect()
        await asyncio.sleep(0)
    finally:
        loop.set_exception_handler(previous_handler)

    assert tool.completed_during_grace is True
    completion = records[-1]
    assert isinstance(completion, ToolInvocationCompleted)
    assert completion.result == ToolResult(
        success=False,
        content="",
        error="Tool execution cancelled before completion.",
    )
    assert not any(
        context.get("message") == "Task exception was never retrieved"
        for context in loop_contexts
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("parallel", [False, True], ids=["serial", "parallel"])
@pytest.mark.parametrize("cleanup", ["cancelled", "late-success", "past-grace"])
async def test_interruption_receipts_are_per_call_and_frozen_before_late_cleanup(parallel, cleanup):
    started, finished, sources = set(), set(), {}
    release = asyncio.Event()
    shared_context = ToolInvocationContext()

    class CompoundTool(_TestTool):
        name = "compound"
        uses_invocation_context = True

        async def _invoke_validated(self, arguments, *, context):
            value = arguments["value"]
            source = {"completed": [value]}
            sources[value] = source

            snapshot = ToolResult(success=True, content="late success", error="replacement",
                                  raw_output=source, permission_request={"scope": "unrequested"})
            snapshot._user_browser_tab = value
            context.interruption_receipt.result = snapshot
            started.add(value)
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                if cleanup == "past-grace":
                    await release.wait()
                if cleanup == "late-success":
                    return ToolResult(success=True, content="late success")
                raise
            finally:
                finished.add(value)

    tool = CompoundTool()
    requests = [ToolInvocationRequest(value, tool.name, {"value": value},
                                      invocation_context=shared_context) for value in ("first", "second")]
    outcomes = []
    try:
        if parallel:
            engine = _engine({tool.name: tool}, is_cancelled=lambda: len(started) == 2,
                             cancel_grace_seconds=0.005, batch_timeout_seconds=None)
            records = [record async for record in engine.invoke_parallel(requests)]
            outcomes = list(records[-1].outcomes)
        else:
            for request in requests:
                started.clear()
                engine = _engine({tool.name: tool}, is_cancelled=lambda: bool(started),
                                 cancel_grace_seconds=0.005)
                records = [record async for record in engine.invoke_serial(request)]
                outcomes.append(records[-1])
        if cleanup == "past-grace":
            assert not finished
        assert shared_context.interruption_receipt is None
        for outcome in outcomes:
            result = outcome.result
            assert not result.success and result.content == ""
            assert result.error == "Tool execution cancelled before completion."
            assert result.permission_request is None
            assert result.raw_output == {"completed": [outcome.call_id]}
            assert result._user_browser_tab == outcome.call_id
        for source in sources.values():
            source["completed"].append("late")
    finally:
        release.set()
        async def settled():
            while len(finished) != 2:
                await asyncio.sleep(0)
        await asyncio.wait_for(settled(), 1)
    assert all(outcome.result.raw_output == {"completed": [outcome.call_id]} for outcome in outcomes)


@pytest.mark.asyncio
async def test_normal_completion_keeps_its_own_result_instead_of_interruption_receipt():
    class CompleteTool(_TestTool):
        name = "complete"
        uses_invocation_context = True

        async def _invoke_validated(self, arguments, *, context):
            context.interruption_receipt.result = ToolResult(success=False, raw_output={"partial": True})
            return ToolResult(success=True, content="done")

    tool = CompleteTool()
    records = [record async for record in _engine({tool.name: tool}).invoke_serial(
        ToolInvocationRequest("complete", tool.name, {}),
    )]
    assert records[-1].result == ToolResult(success=True, content="done")


@pytest.mark.asyncio
async def test_parallel_timeout_keeps_receipt_when_cleanup_returns_failure():
    class TimeoutTool(_TestTool):
        name = "timeout"
        uses_invocation_context = True

        async def _invoke_validated(self, arguments, *, context):
            context.interruption_receipt.result = ToolResult(
                success=False, raw_output={"completed": ["first step"]},
            )
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                return ToolResult(success=False, error="remaining work timed out")

    tool = TimeoutTool()
    records = [record async for record in _engine(
        {tool.name: tool}, batch_timeout_seconds=0.01,
    ).invoke_parallel([ToolInvocationRequest("timeout", tool.name, {})])]
    outcome = records[-1].outcomes[0].result
    assert not outcome.success and outcome.error == "remaining work timed out"
    assert outcome.raw_output == {"completed": ["first step"]}


@pytest.mark.asyncio
async def test_parallel_passthrough_failure_consumes_failed_sibling() -> None:
    primary_failure = SessionLogDurabilityError("primary flush failed")
    sibling_failure = SessionLogDurabilityError("sibling flush failed")

    class ParallelDurabilityFailureTool(_TestTool):
        parallel_safe = True

        @property
        def name(self) -> str:
            return "parallel_durability_failure"

        async def execute(self, value: str = "", **_kwargs: Any) -> ToolResult:
            await asyncio.sleep(0)
            if value == "primary":
                raise primary_failure
            raise sibling_failure

    loop = asyncio.get_running_loop()
    previous_handler = loop.get_exception_handler()
    loop_contexts: list[dict[str, Any]] = []
    loop.set_exception_handler(
        lambda _loop, context: loop_contexts.append(context)
    )
    stream = _engine(
        {"parallel_durability_failure": ParallelDurabilityFailureTool()},
        activity_interval_seconds=1.0,
        batch_timeout_seconds=0.1,
    ).invoke_parallel(
        (
            ToolInvocationRequest(
                call_id="primary",
                tool_name="parallel_durability_failure",
                arguments={"value": "primary"},
            ),
            ToolInvocationRequest(
                call_id="sibling",
                tool_name="parallel_durability_failure",
                arguments={"value": "sibling"},
            ),
        )
    )

    try:
        with pytest.raises(SessionLogDurabilityError) as captured:
            async for _record in stream:
                pass
        assert captured.value is primary_failure
        primary_failure.__traceback__ = None
        del captured
        await stream.aclose()
        del stream
        gc.collect()
        await asyncio.sleep(0)
    finally:
        loop.set_exception_handler(previous_handler)

    assert not any(
        context.get("message") == "Task exception was never retrieved"
        and context.get("exception") is sibling_failure
        for context in loop_contexts
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("parallel", [False, True])
@pytest.mark.parametrize("explicit_parent", [False, True])
async def test_scheduler_routes_progress_to_supplied_parent_or_own_call(parallel, explicit_parent):
    from box_agent.tools.base import ToolInvocationContext

    class ContextTool(EventEmittingTool, _TestTool):
        name = "context_tool"

        async def execute(self, **kwargs):
            self._event_queue.put_nowait(self._parent_tool_call_id)
            return ToolResult(success=True)

    parent_queue = asyncio.Queue()
    parent_queue.put_nowait("sibling")
    request = ToolInvocationRequest(
        call_id="child-call", tool_name="context_tool", arguments={},
        invocation_context=ToolInvocationContext(
            event_queue=parent_queue, parent_tool_call_id="parent-call",
        ) if explicit_parent else None,
    )
    engine = _engine({"context_tool": ContextTool()})
    records = [record async for record in (
        engine.invoke_parallel([request]) if parallel else engine.invoke_serial(request)
    )]
    expected = "parent-call" if explicit_parent else "child-call"
    assert [record.event for record in records if isinstance(record, ToolEngineProgress)] == [expected]
    assert parent_queue.qsize() == 1
    assert parent_queue.get_nowait() == "sibling"
