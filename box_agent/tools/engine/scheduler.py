"""Async scheduling for prepared tool invocations."""

from __future__ import annotations

import asyncio
import logging
import traceback
import weakref
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from contextlib import asynccontextmanager, nullcontext
from dataclasses import dataclass, field, replace
from time import perf_counter
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from ...run_control import RunControl

from ..billing import confirmation
from ..base import (
    CancelScope,
    EventEmittingTool,
    ParallelToolWindow,
    Tool,
    ToolInvocationContext,
    ToolInterruptionReceipt,
    ToolResult,
    bind_parallel_tool_window,
    bind_tool_cancellation,
    current_parallel_tool_window,
    current_tool_run_control,
)
from ...session_log import SessionLogDurabilityError
from .execution import invoke_tool_once


_log = logging.getLogger("box_agent.core")
MAX_BATCH_WRAPUP_SECONDS = 300.0
_retained_tool_tasks: set[asyncio.Task[Any]] = set()


class _BatchProgressQueue(asyncio.Queue):
    """Stop accepting progress once the batch hands off its remaining calls."""

    closed = False

    def put_nowait(self, item: Any) -> None:
        if not self.closed:
            super().put_nowait(item)


@dataclass(slots=True)
class ToolExecutionState:
    """Mutable timing and cancellation state for one invocation or batch."""

    last_activity_at: float
    timed_out: bool = False
    cancellation_observed: bool = False
    cancellation_event: asyncio.Event = field(default_factory=asyncio.Event)


@dataclass(frozen=True, slots=True)
class ToolInvocationRequest:
    """A core-prepared invocation, optionally carrying an immediate result."""

    call_id: str
    tool_name: str
    arguments: dict[str, Any]
    immediate_result: ToolResult | None = None
    invocation_context: ToolInvocationContext | None = None
    approved_permission_request: dict[str, Any] | None = None
    on_invoke: Callable[[], None] | None = None
    admission_check: Callable[[], str | None] | None = None


@dataclass(frozen=True, slots=True)
class ToolEngineProgress:
    """One event emitted by an ``EventEmittingTool`` while it is running."""

    event: Any


@dataclass(frozen=True, slots=True)
class ToolEngineActivity:
    """A liveness heartbeat to be translated by the core event adapter."""

    tool_name: str


@dataclass(frozen=True, slots=True)
class ToolInvocationCompleted:
    """The outcome of one invocation at its original request index."""

    call_id: str
    index: int
    result: ToolResult


@dataclass(frozen=True, slots=True)
class ToolBatchCompleted:
    """One complete, original-order view of a parallel batch."""

    outcomes: tuple[ToolInvocationCompleted, ...]
    outcomes_by_id: Mapping[str, ToolInvocationCompleted]
    timed_out: bool = False
    cancelled: bool = False


ToolEngineRecord = (
    ToolEngineProgress
    | ToolEngineActivity
    | ToolInvocationCompleted
    | ToolBatchCompleted
)


class ToolEngine:
    """Invoke already-approved tools while preserving live async progress."""

    def __init__(
        self,
        *,
        tools: Mapping[str, Tool],
        is_cancelled: Callable[[], bool],
        run_control: RunControl | None = None,
        activity_interval_seconds: float,
        event_poll_interval_seconds: float,
        cancel_grace_seconds: float,
        max_parallel_tools: int,
        batch_timeout_seconds: float | None,
        tool_concurrency_limits: Mapping[str, int] | None = None,
        web_search_concurrency: int | None = None,
        web_search_tool_name: str = "web_search",
        passthrough_exceptions: tuple[type[BaseException], ...] = (),
        adopt_job: Callable[
            [ToolInvocationRequest, asyncio.Task[Any], CancelScope, ToolInterruptionReceipt],
            ToolResult | None,
        ] | None = None,
    ) -> None:
        self._tools = tools
        self._is_cancelled = is_cancelled
        self._run_control = run_control or current_tool_run_control()
        self._activity_interval_seconds = activity_interval_seconds
        self._event_poll_interval_seconds = event_poll_interval_seconds
        self._cancel_grace_seconds = cancel_grace_seconds
        self._max_parallel_tools = max_parallel_tools
        self._batch_timeout_seconds = batch_timeout_seconds
        self._tool_concurrency_limits = dict(tool_concurrency_limits or {})
        # The public kernel.ToolEngine constructor also accepts the old search-only settings.
        if web_search_concurrency is not None:
            self._tool_concurrency_limits[web_search_tool_name] = web_search_concurrency
        self._adopt_job = adopt_job
        self._passthrough_exceptions = (
            SessionLogDurabilityError, *passthrough_exceptions,
        )
        self._cancelled_invocations: weakref.WeakSet[asyncio.Task] = weakref.WeakSet()

    def _cancel_invocation(self, task: asyncio.Task) -> None:
        if not task.done() and task not in self._cancelled_invocations:
            self._cancelled_invocations.add(task)
            if self._run_control is not None:
                self._run_control.cancel_task(task)
            else:
                task.cancel()

    @staticmethod
    def _consume_late_task(task: asyncio.Task[Any]) -> None:
        _retained_tool_tasks.discard(task)
        try:
            task.result()
        except BaseException:
            pass

    def _retain_cleanup_task(self, task: asyncio.Task[Any]) -> None:
        if self._run_control is not None:
            self._run_control.retain_cleanup_task(task)
        else:
            _retained_tool_tasks.add(task)
            task.add_done_callback(self._consume_late_task)

    def _failed_result(self, exc: Exception) -> ToolResult:
        task = asyncio.current_task()
        if self._run_control is not None and task in self._cancelled_invocations:
            self._run_control.mark_cleanup_failed()
        if isinstance(exc, self._passthrough_exceptions):
            raise exc
        detail = f"{type(exc).__name__}: {exc!s}"
        trace = traceback.format_exc()
        return ToolResult(
            success=False,
            content="",
            error_kind="internal",
            error=f"Tool execution failed: {detail}\n\nTraceback:\n{trace}",
        )

    @staticmethod
    def _with_interruption_receipt(
        request: ToolInvocationRequest, receipt: ToolInterruptionReceipt | None = None,
    ) -> tuple[ToolInvocationRequest, ToolInterruptionReceipt]:
        receipt = receipt or ToolInterruptionReceipt()
        context = request.invocation_context or ToolInvocationContext(parent_tool_call_id=request.call_id)
        context = replace(context, interruption_receipt=receipt)
        return replace(request, invocation_context=context), receipt

    async def invoke_background(self, request: ToolInvocationRequest, tool: Tool) -> ToolResult:
        """Detached work uses the same admission and cancellation path as foreground calls."""
        return await self._invoke_with_optional_events(request, None, prepared_target=tool)

    async def _invoke_with_optional_events(
        self,
        request: ToolInvocationRequest,
        event_queue: asyncio.Queue[Any] | None,
        parallel_window: ParallelToolWindow | None = None,
        cancel_scope: CancelScope | None = None,
        prepared_target: Tool | None = None,
    ) -> ToolResult:
        if self._is_cancelled():
            return ToolResult(
                success=False, content="", error="Tool execution cancelled before invocation.",
            )
        if request.admission_check is not None:
            error = request.admission_check()
            if error:
                return ToolResult(success=False, error=error)
        context = request.invocation_context
        if event_queue is not None:
            context = replace(
                context or ToolInvocationContext(parent_tool_call_id=request.call_id),
                event_queue=event_queue,
                parallel_window=parallel_window,
            )
        # Detached calls may start after the next step has replaced the target map.
        tool = prepared_target if prepared_target is not None else self._tools[request.tool_name]
        parent_window = current_parallel_tool_window()

        def admission_check() -> str | None:
            if (parent_window is not None and parent_window.wrapping_up()
                    and not getattr(tool, "allowed_during_wrapup", False)):
                return "The delegated call is wrapping up. No new work was started."
            return request.admission_check() if request.admission_check is not None else None

        def is_cancelled() -> bool:
            return self._is_cancelled() or (
                parallel_window is not None and parallel_window.seconds_remaining() <= 0
            )

        effective_cancel: Callable[[], bool] = cancel_scope if cancel_scope is not None else is_cancelled
        with (
            bind_tool_cancellation(effective_cancel, self._run_control),
            bind_parallel_tool_window(None if cancel_scope else parallel_window),
        ):
            return await invoke_tool_once(
                tool, request.arguments, context=context, prepared=prepared_target is not None,
                approved_permission_request=request.approved_permission_request,
                on_invoke=request.on_invoke,
                admission_check=admission_check if parent_window is not None else request.admission_check,
            )

    @asynccontextmanager
    async def _own_invocations(
        self,
        tasks: Sequence[asyncio.Task],
        state: ToolExecutionState,
        adopted: set[asyncio.Task[Any]] | None = None,
    ):
        """Deliver one stop to every sibling and retain unfinished cleanup."""
        interrupted = set()
        adopted_tasks = adopted if adopted is not None else set()

        def stop():
            state.cancellation_observed = True
            state.cancellation_event.set()
            for task in tasks:
                if task in adopted_tasks:
                    continue
                if not task.done() and task not in interrupted:
                    interrupted.add(task)
                    self._cancel_invocation(task)

        async def watch_legacy_checker():
            while not self._is_cancelled():
                await asyncio.sleep(self._event_poll_interval_seconds)
            stop()

        control = self._run_control
        watcher = None if control is not None else asyncio.create_task(watch_legacy_checker())
        cancelled = asyncio.create_task(state.cancellation_event.wait())
        ownership = control.own_invocations(stop) if control is not None else nullcontext()
        with ownership:
            try:
                yield interrupted, cancelled
            finally:
                cancelled.cancel()
                await asyncio.gather(cancelled, return_exceptions=True)
                if watcher is not None:
                    watcher.cancel()
                    await asyncio.gather(watcher, return_exceptions=True)
                remaining_owned = [task for task in tasks if task not in adopted_tasks]
                if state.cancellation_observed or self._is_cancelled():
                    stop()
                    for task in remaining_owned:
                        if task.done() and task not in interrupted:
                            self._consume_late_task(task)
                        else:
                            self._retain_cleanup_task(task)
                else:
                    await self._cancel_tasks(remaining_owned, wait=not state.timed_out)

    async def _wait_for_progress(
        self,
        queue: asyncio.Queue[Any] | None,
        tasks: Sequence[asyncio.Task],
        cancelled: asyncio.Task,
        timeout: float,
    ) -> ToolEngineProgress | None:
        """Wake on cancellation even when a tool emits no events or heartbeats."""
        event = asyncio.create_task(queue.get()) if queue is not None else None
        waiting = {task for task in tasks if not task.done()}
        waiting.add(cancelled)
        if event is not None:
            waiting.add(event)
        try:
            await asyncio.wait(waiting, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
            if event is not None and event.done():
                return ToolEngineProgress(event=event.result())
            return None
        finally:
            if event is not None:
                if not event.done():
                    event.cancel()
                await asyncio.gather(event, return_exceptions=True)

    async def invoke_serial(
        self,
        request: ToolInvocationRequest,
        *, receipt: ToolInterruptionReceipt | None = None,
    ) -> AsyncIterator[ToolEngineRecord]:
        """Invoke one request and yield progress before its completion record."""
        if request.immediate_result is not None:
            yield ToolInvocationCompleted(request.call_id, 0, request.immediate_result)
            return

        # A nested caller may need the receipt even when cancellation closes
        # this iterator before it can yield ToolInvocationCompleted.
        request, receipt = self._with_interruption_receipt(request, receipt)
        emits_events = isinstance(self._tools[request.tool_name], EventEmittingTool)
        queue = asyncio.Queue() if emits_events else None
        state = ToolExecutionState(last_activity_at=perf_counter())
        task = asyncio.create_task(self._invoke_with_optional_events(request, queue))
        async with self._own_invocations((task,), state) as (interrupted, cancelled):
            while not task.done() and not state.cancellation_observed:
                progress = await self._wait_for_progress(
                    queue, (task,), cancelled,
                    self._event_poll_interval_seconds if queue is not None else self._activity_interval_seconds,
                )
                if state.cancellation_observed:
                    break
                if progress is not None:
                    yield progress
                    state.last_activity_at = perf_counter()
                if not task.done() and perf_counter() - state.last_activity_at >= self._activity_interval_seconds:
                    yield ToolEngineActivity(tool_name=request.tool_name)
                    state.last_activity_at = perf_counter()
            if state.cancellation_observed and not task.done():
                await asyncio.wait((task,), timeout=self._cancel_grace_seconds)
            while queue is not None and not queue.empty() and not state.cancellation_observed:
                yield ToolEngineProgress(event=queue.get_nowait())
            if not task.done():
                result = self._cancelled_result(timed_out=False, timeout_seconds=None)
            else:
                try:
                    result = task.result()
                except asyncio.CancelledError:
                    if task not in interrupted:
                        raise
                    result = self._cancelled_result(timed_out=False, timeout_seconds=None)
                except Exception as exc:
                    result = self._failed_result(exc)
            if task in interrupted and result.success:
                result = self._cancelled_result(timed_out=False, timeout_seconds=None)
            if task in interrupted:
                result = receipt.capture(result)
        yield ToolInvocationCompleted(request.call_id, 0, result)

    async def invoke_parallel(
        self,
        requests: Sequence[ToolInvocationRequest],
        *,
        wait_for_host_approval: bool = False,
        apply_batch_timeout: bool = True,
    ) -> AsyncIterator[ToolEngineRecord]:
        """Run a bounded batch and retain all completed sibling results."""
        event_queue = _BatchProgressQueue()
        prepared = [self._with_interruption_receipt(request) for request in requests]
        requests = tuple(request for request, _ in prepared)
        receipts = tuple(receipt for _, receipt in prepared)
        parallel_semaphore = asyncio.Semaphore(max(1, self._max_parallel_tools))
        quotas = {name: asyncio.Semaphore(limit) for name, limit in self._tool_concurrency_limits.items()}
        state = ToolExecutionState(last_activity_at=perf_counter())

        # A trusted hosted image batch uses per-request approval and HTTP timeouts.
        timeout_seconds = self._batch_timeout_seconds if apply_batch_timeout and not wait_for_host_approval else None
        windows: dict[int, ParallelToolWindow] = {}
        cancel_scopes: dict[int, CancelScope] = {}
        timed_out_invocations: set[int] = set()
        adopted: set[asyncio.Task[Any]] = set()
        promoted_results: dict[int, ToolResult] = {}
        timeout_deadline = None
        if timeout_seconds is not None and timeout_seconds > 0:
            timeout_deadline = state.last_activity_at + timeout_seconds

            # A child can request consent after it starts. Pause the batch clock
            # only during host interaction, including overlapping sibling waits.
            confirm = confirmation.get()
            pending_approvals = 0
            paused_at = 0.0

            async def confirm_in_batch(capability: str) -> bool:
                nonlocal timeout_deadline, pending_approvals, paused_at
                if state.timed_out or self._is_cancelled():
                    return False  # A promoted child cannot open an interactive request.
                if not pending_approvals:
                    paused_at = perf_counter()
                pending_approvals += 1
                try:
                    return await confirm(capability)
                finally:
                    pending_approvals -= 1
                    if not pending_approvals:
                        timeout_deadline += perf_counter() - paused_at

            def seconds_remaining() -> float:
                return timeout_deadline - (paused_at if pending_approvals else perf_counter())

            for index, request in enumerate(requests):
                if request.immediate_result is not None or not getattr(
                    self._tools.get(request.tool_name), "supports_parallel_handoff", False
                ):
                    continue
                # Keep the existing checkpoint callback even when adoption fails.
                # An adoptable call has no foreground wrap-up deadline.
                if self._adopt_job is not None:
                    cancel_scopes[index] = CancelScope(self._is_cancelled)
                windows[index] = ParallelToolWindow(
                    seconds_remaining if self._adopt_job is None else lambda: float("inf"),
                    min(MAX_BATCH_WRAPUP_SECONDS, timeout_seconds / 6), timeout_seconds,
                )

        async def run_one(
            index: int,
            request: ToolInvocationRequest,
        ) -> ToolInvocationCompleted:
            if request.immediate_result is not None:
                return ToolInvocationCompleted(
                    call_id=request.call_id,
                    index=index,
                    result=request.immediate_result,
                )
            try:
                # Waiting for a tool's quota must not consume a shared slot.
                quota = quotas.get(request.tool_name) or nullcontext()
                async with quota, parallel_semaphore:
                    window = windows.get(index)
                    if window is not None and confirm is not None:
                        # run_one has its own task context, also retained on promotion.
                        confirmation.set(confirm_in_batch)
                    if window is not None and window.wrapping_up():
                        return ToolInvocationCompleted(
                            call_id=request.call_id,
                            index=index,
                            result=ToolResult(
                                success=False,
                                error="The parallel batch is wrapping up. This work item did not start and remains pending.",
                                raw_output={"code": "PARALLEL_BATCH_NOT_STARTED"},
                            ),
                        )
                    result = await self._invoke_with_optional_events(
                        request, event_queue, window, cancel_scope=cancel_scopes.get(index),
                    )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                result = self._failed_result(exc)
            return ToolInvocationCompleted(
                call_id=request.call_id,
                index=index,
                result=result,
            )

        tasks = tuple(
            asyncio.create_task(run_one(index, request))
            for index, request in enumerate(requests)
        )
        async with self._own_invocations(tasks, state, adopted) as (interrupted, cancelled):
            while True:
                if state.cancellation_observed:
                    break
                all_done = all(task.done() for task in tasks)
                if all_done and event_queue.empty():
                    break
                if (
                    not state.cancellation_observed and not self._is_cancelled()
                    and timeout_deadline is not None
                    and not all_done
                    and not pending_approvals and seconds_remaining() <= 0
                ):
                    state.timed_out = True
                    _log.warning(
                        "parallel tool batch timed out after %.1fs; "
                        "continuing with partial results",
                        timeout_seconds,
                    )
                    for index, task in enumerate(tasks):
                        if not task.done():
                            req = requests[index]
                            if index in cancel_scopes:
                                assert self._adopt_job is not None
                                promoted = self._adopt_job(
                                    req, task, cancel_scopes[index], receipts[index],
                                )
                                if promoted is not None:
                                    adopted.add(task)
                                    promoted_results[index] = promoted
                                    continue
                            window = windows.get(index)
                            if window is not None and window.timeout_result is not None:
                                timed_out_invocations.add(index)
                            self._cancel_invocation(task)
                    if adopted:
                        event_queue.closed = True
                    break
                for index, window in windows.items():
                    if not tasks[index].done() and window.on_wrapup is not None and window.wrapping_up():
                        window.notify_wrapup()
                progress = await self._wait_for_progress(
                    event_queue, tasks, cancelled, self._event_poll_interval_seconds,
                )
                if state.cancellation_observed:
                    break
                if progress is not None:
                    yield progress
                    state.last_activity_at = perf_counter()
                now = perf_counter()
                if (
                    not all_done
                    and now - state.last_activity_at
                    >= self._activity_interval_seconds
                ):
                    yield ToolEngineActivity(tool_name="parallel_tools")
                    state.last_activity_at = now

            while not event_queue.empty() and not state.cancellation_observed:
                yield ToolEngineProgress(event=event_queue.get_nowait())

            if (state.timed_out or state.cancellation_observed) and tasks:
                unadopted = [task for task in tasks if task not in adopted]
                if unadopted:
                    _done, pending_tasks = await asyncio.wait(
                        unadopted,
                        timeout=self._cancel_grace_seconds,
                    )
                    for task in pending_tasks:
                        self._retain_cleanup_task(task)
                while not event_queue.empty() and not state.cancellation_observed:
                    yield ToolEngineProgress(event=event_queue.get_nowait())

            outcomes_by_id: dict[str, ToolInvocationCompleted] = {}
            for index, request in enumerate(requests):
                task = tasks[index]
                if index in promoted_results:
                    outcomes_by_id[request.call_id] = ToolInvocationCompleted(
                        call_id=request.call_id,
                        index=index,
                        result=promoted_results[index],
                    )
                    continue
                if not task.done():
                    outcome = ToolInvocationCompleted(
                        call_id=request.call_id,
                        index=index,
                        result=self._missing_result(
                            state=state,
                            timeout_seconds=timeout_seconds,
                        ),
                    )
                else:
                    try:
                        outcome = task.result()
                    except asyncio.CancelledError:
                        outcome = ToolInvocationCompleted(
                            call_id=request.call_id,
                            index=index,
                            result=self._cancelled_result(
                                timed_out=state.timed_out,
                                timeout_seconds=timeout_seconds,
                            ),
                        )
                    except BaseException as exc:
                        if isinstance(exc, self._passthrough_exceptions):
                            raise
                        outcome = ToolInvocationCompleted(
                            call_id=request.call_id,
                            index=index,
                            result=ToolResult(
                                success=False,
                                content="",
                                error=(
                                    "Tool execution failed: "
                                    f"{type(exc).__name__}: {exc!s}"
                                ),
                            ),
                        )
                if task in interrupted and outcome.result.success:
                    outcome = replace(outcome, result=self._cancelled_result(timed_out=False, timeout_seconds=None))
                if index in timed_out_invocations:
                    timeout_result = windows[index].timeout_result
                    if timeout_result is not None:
                        outcome = replace(outcome, result=timeout_result(task.done()))
                if not outcome.result.success and (
                    not task.done() or task.cancelled() or task in self._cancelled_invocations
                    or index in timed_out_invocations
                ):
                    outcome = replace(outcome, result=receipts[index].capture(outcome.result))
                outcomes_by_id[outcome.call_id] = outcome

            for index, request in enumerate(requests):
                if request.call_id not in outcomes_by_id:
                    outcomes_by_id[request.call_id] = ToolInvocationCompleted(
                        call_id=request.call_id,
                        index=index,
                        result=ToolResult(
                            success=False,
                            content="",
                            error=(
                                "Tool execution interrupted — no result returned."
                            ),
                        ),
                    )

            outcomes = tuple(
                outcomes_by_id[request.call_id]
                for request in requests
            )
            yield ToolBatchCompleted(
                outcomes=outcomes,
                outcomes_by_id=outcomes_by_id,
                timed_out=state.timed_out,
                cancelled=state.cancellation_observed,
            )

    async def _cancel_tasks(
        self, tasks: Sequence[asyncio.Task], *, wait: bool = True,
    ) -> None:
        """Wait once for owned task cleanup, then observe any detached results."""
        pending = []
        for task in tasks:
            if task.done():
                self._consume_late_task(task)
            else:
                self._cancel_invocation(task)
                pending.append(task)
        if pending and wait:
            done, pending = await asyncio.wait(
                pending, timeout=self._cancel_grace_seconds,
            )
            for task in done:
                self._consume_late_task(task)
        for task in pending:
            self._retain_cleanup_task(task)

    @staticmethod
    def _cancelled_result(
        *,
        timed_out: bool,
        timeout_seconds: float | None,
    ) -> ToolResult:
        if timed_out and timeout_seconds:
            error = (
                f"Tool execution timed out after {timeout_seconds:g}s; "
                "continuing with partial parallel results."
            )
        else:
            error = "Tool execution cancelled before completion."
        return ToolResult(success=False, content="", error=error)

    @classmethod
    def _missing_result(
        cls,
        *,
        state: ToolExecutionState,
        timeout_seconds: float | None,
    ) -> ToolResult:
        if state.timed_out and timeout_seconds:
            return cls._cancelled_result(
                timed_out=True,
                timeout_seconds=timeout_seconds,
            )
        if state.cancellation_observed:
            return cls._cancelled_result(
                timed_out=False,
                timeout_seconds=timeout_seconds,
            )
        return ToolResult(
            success=False,
            content="",
            error="Tool execution interrupted — no result returned.",
        )
