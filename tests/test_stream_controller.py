"""Provider read tasks remain owned when completion races with cancellation."""

import asyncio
from contextlib import aclosing
import gc
import weakref

import pytest

from box_agent.kernel import stream_controller
from box_agent.run_control import RunControl
from box_agent.schema import StreamEvent


@pytest.mark.asyncio
async def test_one_reader_streams_a_bounded_prefix_and_stops_at_metadata():
    readers = set()
    emitted = []
    ended = asyncio.Event()

    async def provider():
        try:
            for i in range(100):
                readers.add(asyncio.current_task())
                emitted.append(i)
                yield StreamEvent(type="text", delta=str(i))
            yield StreamEvent(type="activity", activity={"phase": "tool_arguments"})
            emitted.append(100)
            yield StreamEvent(type="finish", finish_reason="stop")
        finally:
            ended.set()

    async with aclosing(stream_controller.stream_with_activity(
        provider(), stale_seconds=10, activity_interval_seconds=1,
    )) as stream:
        assert (await anext(stream)).delta == "0"
        await asyncio.sleep(0)
        assert 1 < len(emitted) <= 32
        for i in range(1, 100):
            assert (await anext(stream)).delta == str(i)
        assert emitted[-1] == 99
        assert (await anext(stream)).type == "activity"
        assert (await anext(stream)).finish_reason == "stop"
    assert len(readers) == 1 and ended.is_set()


@pytest.mark.asyncio
async def test_plain_delta_batches_preserve_fragment_order_and_control_boundaries():
    metadata = StreamEvent(type="text", delta="special", provider_request_id="id")
    activity = StreamEvent(type="activity", activity={"phase": "provider_stream"})
    final = StreamEvent(type="finish", finish_reason="length")
    original = [
        *(StreamEvent(type="thinking", delta=str(i)) for i in range(48)),
        *(StreamEvent(type="text", delta=str(i)) for i in range(48)),
        metadata, activity, final,
    ]

    async def provider():
        for chunk in original:
            yield chunk

    events = [event async for event in stream_controller.stream_with_activity(
        provider(), stale_seconds=10, activity_interval_seconds=1, batch_deltas=True,
    )]
    assert events[0] is original[0]
    assert events[-3:] == [metadata, activity, final]
    batches = [e for e in events if isinstance(e, stream_controller.DeltaBatch)]
    assert {e.type for e in batches} == {"text", "thinking"}
    assert max(len(e.parts) for e in batches) <= 32
    flattened = [(event.type, part) for event in events
                 for part in (event.parts if isinstance(event, stream_controller.DeltaBatch) else (event.delta,))]
    assert flattened == [(e.type, e.delta) for e in original]


@pytest.mark.asyncio
async def test_large_fragment_is_not_joined_to_adjacent_deltas():
    large = "文" * 16385

    async def provider():
        for text in [*"12345678", "part", large, "tail"]:
            yield StreamEvent(type="text", delta=text)

    events = [event async for event in stream_controller.stream_with_activity(
        provider(), stale_seconds=10, activity_interval_seconds=1, batch_deltas=True,
    )]
    assert [e.delta for e in events[-3:]] == ["part", large, "tail"]


@pytest.mark.asyncio
async def test_simultaneous_handles_respect_individual_delivery_budgets():
    from types import SimpleNamespace

    from box_agent.agent_run import AgentRunHandle
    from box_agent.api import RunDeliveryOptions
    from box_agent.events import DoneEvent, StopReason, ThinkingEvent

    async def provider():
        for _ in range(24):
            yield StreamEvent(type="thinking", delta="x" * 64)

    async def run():
        async for event in stream_controller.stream_with_activity(
            provider(), stale_seconds=10, activity_interval_seconds=1, batch_deltas=True,
        ):
            text = "".join(event.parts) if isinstance(event, stream_controller.DeltaBatch) else event.delta
            yield ThinkingEvent(content=text, _streaming=True)
        yield DoneEvent(stop_reason=StopReason.END_TURN, final_content="")

    async def collect(options):
        handle = AgentRunHandle.for_run(
            state=SimpleNamespace(), run_id="r", events_factory=run, delivery_options=options,
        )
        return [e.payload.content async for e in handle.events() if isinstance(e.payload, ThinkingEvent)]

    small, normal = await asyncio.gather(collect(RunDeliveryOptions(max_bytes=512)), collect(None))
    assert small == ["x" * 64] * 24
    assert "".join(normal) == "".join(small)
    assert len(normal) < len(small)


@pytest.mark.asyncio
async def test_batch_flushes_before_provider_heartbeat_and_propagates_late_error():
    release = asyncio.Event()

    async def provider():
        for i in range(8):
            yield StreamEvent(type="text", delta=str(i))
        await asyncio.sleep(.001)
        yield StreamEvent(type="text", delta="tail")
        await release.wait()
        yield StreamEvent(type="text", delta="more")
        raise ValueError("provider error")

    async with aclosing(stream_controller.stream_with_activity(
        provider(), stale_seconds=5, activity_interval_seconds=2, batch_deltas=True,
    )) as stream:
        assert [(await anext(stream)).delta for _ in range(8)] == list("01234567")
        assert (await asyncio.wait_for(anext(stream), 1)).delta == "tail"
        release.set()
        assert (await anext(stream)).delta == "more"
        with pytest.raises(ValueError, match="provider error"):
            await anext(stream)


@pytest.mark.asyncio
async def test_close_cancels_prefetch_blocked_by_a_full_buffer():
    closed = asyncio.Event()

    async def provider():
        try:
            while True:
                yield StreamEvent(type="text", delta="x" * 8192)
        finally:
            closed.set()

    async with aclosing(stream_controller.stream_with_activity(
        provider(), stale_seconds=10, activity_interval_seconds=1, batch_deltas=True,
    )) as stream:
        assert len((await anext(stream)).delta) == 8192
    assert closed.is_set()


@pytest.mark.asyncio
async def test_slow_consumer_does_not_spend_next_provider_read_deadline(monkeypatch):
    now = 0.0
    monkeypatch.setattr(stream_controller, "perf_counter", lambda: now)

    async def provider():
        yield StreamEvent(type="text", delta="first")
        await asyncio.sleep(.001)
        yield StreamEvent(type="text", delta="second")
        yield StreamEvent(type="finish", finish_reason="stop")

    async with aclosing(stream_controller.stream_with_activity(
        provider(), stale_seconds=10, activity_interval_seconds=1,
    )) as stream:
        assert (await anext(stream)).delta == "first"
        now += 20  # Slow output consumer, no read in flight.
        assert (await anext(stream)).delta == "second"
        assert (await anext(stream)).finish_reason == "stop"


@pytest.mark.asyncio
async def test_model_wait_deadline_does_not_wait_for_a_longer_activity_interval():
    closed = asyncio.Event()

    async def provider():
        try:
            await asyncio.Event().wait()
            yield StreamEvent(type="text", delta="unreachable")
        finally:
            closed.set()

    async with aclosing(stream_controller.stream_with_activity(
        provider(), stale_seconds=0.02, activity_interval_seconds=15,
    )) as stream:
        event = await asyncio.wait_for(anext(stream), 0.5)
        assert event.finish_reason == "provider_stale"
    assert closed.is_set()


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["empty", "chunks", "provider_error", "close_after_chunk"])
@pytest.mark.parametrize("managed_cleanup", [False, True])
async def test_finished_stream_releases_request_and_read_tasks_without_gc(outcome, managed_cleanup):
    closed = asyncio.Event()
    control = RunControl()
    requests = []
    reads = []

    class Request:
        pass

    async def provider():
        try:
            if outcome != "empty":
                for text in ("first", "second"):
                    reads.append(weakref.ref(asyncio.current_task()))
                    yield StreamEvent(type="text", delta=text)
            reads.append(weakref.ref(asyncio.current_task()))
            if outcome == "provider_error":
                raise ValueError("fixture provider failure")
        finally:
            closed.set()

    async def consume():
        # Model the caller's request/session state. An exhausted read must not
        # keep this caller frame alive through its exception traceback.
        request = Request()
        requests.append(weakref.ref(request))
        received = []
        try:
            async with aclosing(stream_controller.stream_with_activity(
                provider(), stale_seconds=60, activity_interval_seconds=1,
                retain_cleanup=control.retain_cleanup_task if managed_cleanup else None,
            )) as stream:
                async for event in stream:
                    received.append(event.delta)
                    if outcome == "close_after_chunk":
                        break
        except ValueError as error:
            assert outcome == "provider_error"
            assert str(error) == "fixture provider failure"
        else:
            assert outcome != "provider_error"
        return received

    was_enabled = gc.isenabled()
    gc.disable()
    try:
        expected = {
            "empty": [], "close_after_chunk": ["first"],
            "chunks": ["first", "second"], "provider_error": ["first", "second"],
        }
        assert await consume() == expected[outcome]
        # Allow asyncio's completed-task callbacks to release their references;
        # no cyclic collection is allowed to hide a retained request here.
        await asyncio.sleep(0)
        assert closed.is_set()
        assert not control.has_pending_cleanup
        assert reads and all(ref() is None for ref in reads)
        assert all(ref() is None for ref in requests)
    finally:
        if was_enabled:
            gc.enable()


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_consumer", [False, True])
@pytest.mark.parametrize("cleanup_error", [False, True])
async def test_managed_cancel_returns_while_provider_cleanup_remains_owned(cancel_consumer, cleanup_error, caplog):
    control = RunControl()
    started, cleaning, release, closed = (asyncio.Event() for _ in range(4))
    cancellations = []

    async def provider():
        try:
            started.set()
            await asyncio.Event().wait()
            yield StreamEvent(type="text", delta="unreachable")
        except asyncio.CancelledError:
            cancellations.append("cancel")
            cleaning.set()
            await release.wait()
            if cleanup_error:
                raise ValueError("late provider cleanup failure")
            raise
        finally:
            closed.set()

    async def collect():
        return [event async for event in stream_controller.stream_with_activity(
            provider(), stale_seconds=60, activity_interval_seconds=15,
            wait_cancelled=control.wait_cancelled,
            retain_cleanup=control.retain_cleanup_task,
            cleanup_grace_seconds=0.02,
        )]

    consumer = asyncio.create_task(collect())
    try:
        await asyncio.wait_for(started.wait(), 1)
        if cancel_consumer:
            consumer.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(asyncio.shield(consumer), 0.5)
        else:
            control.request_cancel()
            assert await asyncio.wait_for(asyncio.shield(consumer), 0.5) == []
        assert cleaning.is_set()
        assert not closed.is_set()
        assert control.has_pending_cleanup
        assert not await control.wait_cleanup(timeout=0.01)
        assert cancellations == ["cancel"]
        release.set()
        assert await control.wait_cleanup(timeout=1)
        assert closed.is_set()
        assert ("late provider cleanup failure" in caplog.text) is cleanup_error
        assert control.cleanup_confirmed is not cleanup_error
        assert control.needs_runtime_replacement is cleanup_error
    finally:
        release.set()
        await asyncio.gather(consumer, return_exceptions=True)
        await control.wait_cleanup(timeout=1)


@pytest.mark.asyncio
async def test_provider_close_still_runs_after_a_cancelled_read_cleanup_fails():
    control = RunControl()
    started, release, closed = asyncio.Event(), asyncio.Event(), asyncio.Event()

    class Provider:
        def __aiter__(self):
            return self

        async def __anext__(self):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                await release.wait()
                raise ValueError("read cleanup failed")

        async def aclose(self):
            closed.set()

    async def collect():
        return [event async for event in stream_controller.stream_with_activity(
            Provider(), stale_seconds=60, activity_interval_seconds=15,
            wait_cancelled=control.wait_cancelled,
            retain_cleanup=control.retain_cleanup_task, cleanup_grace_seconds=0.02,
        )]

    consumer = asyncio.create_task(collect())
    try:
        await asyncio.wait_for(started.wait(), 1)
        control.request_cancel()
        assert await asyncio.wait_for(consumer, 0.5) == []
        assert control.has_pending_cleanup
        release.set()
        assert await control.wait_cleanup(timeout=1)
        assert closed.is_set()
        assert control.cleanup_failed
        assert not control.cleanup_confirmed
    finally:
        release.set()
        await asyncio.gather(consumer, return_exceptions=True)
        await control.wait_cleanup(timeout=1)


@pytest.mark.asyncio
async def test_managed_provider_close_error_does_not_confirm_cleanup():
    control = RunControl()

    class Provider:
        def __aiter__(self):
            return self

        async def __anext__(self):
            raise StopAsyncIteration

        async def aclose(self):
            raise RuntimeError("provider connection did not close")

    with pytest.raises(RuntimeError, match="provider connection did not close"):
        async for _event in stream_controller.stream_with_activity(
            Provider(), stale_seconds=60, activity_interval_seconds=15,
            retain_cleanup=control.retain_cleanup_task,
        ):
            pass
    assert control.cleanup_failed
    assert not control.cleanup_confirmed


@pytest.mark.asyncio
@pytest.mark.parametrize("shutdown", ["close_after_activity", "provider_stale"])
async def test_closing_waiting_stream_releases_read_task_without_gc(shutdown):
    closed = asyncio.Event()
    reads = []

    async def provider():
        try:
            reads.append(weakref.ref(asyncio.current_task()))
            await asyncio.Event().wait()
            yield StreamEvent(type="text", delta="unreachable")
        finally:
            closed.set()

    was_enabled = gc.isenabled()
    gc.disable()
    try:
        async with aclosing(stream_controller.stream_with_activity(
            provider(), stale_seconds=0 if shutdown == "provider_stale" else 60,
            activity_interval_seconds=0.001,
        )) as stream:
            event = await asyncio.wait_for(anext(stream), 2)
            if shutdown == "provider_stale":
                assert event.finish_reason == "provider_stale"
            else:
                assert event.type == "activity"
        await asyncio.sleep(0)
        assert closed.is_set()
        assert len(reads) == 1 and reads[0]() is None
    finally:
        if was_enabled:
            gc.enable()


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["exhausted", "provider_error", "chunk"])
async def test_cancel_after_provider_read_finishes_retrieves_its_outcome(monkeypatch, outcome):
    loop = asyncio.get_running_loop()
    unhandled = []
    previous_handler = loop.get_exception_handler()
    closed = asyncio.Event()
    real_wait = asyncio.wait

    async def provider():
        try:
            if outcome == "provider_error":
                raise ValueError("fixture provider failure")
            if outcome == "chunk":
                yield StreamEvent(type="text", delta="ready")
        finally:
            closed.set()

    async def cancel_before_consuming_result(tasks, **kwargs):
        # asyncio.wait observes completion without retrieving the result. Cancel
        # the consumer at precisely that boundary, independently of scheduling.
        done, pending = await real_wait(tasks, **kwargs)
        assert done and not pending
        asyncio.current_task().cancel()
        await asyncio.sleep(0)
        raise AssertionError("consumer cancellation was not delivered")

    monkeypatch.setattr(stream_controller.asyncio, "wait", cancel_before_consuming_result)
    stream = stream_controller.stream_with_activity(
        provider(), stale_seconds=60, activity_interval_seconds=1,
    )
    loop.set_exception_handler(lambda loop, context: unhandled.append(context))
    try:
        consumer = asyncio.create_task(anext(stream))
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(consumer, 2)
        await stream.aclose()
        del consumer
        # Let wait_for's completion callbacks release their references before
        # checking the loop's report for an unobserved provider task exception.
        await asyncio.sleep(0)
        gc.collect()
        assert closed.is_set()
        assert not unhandled, [
            (context.get("message"), repr(context.get("exception"))) for context in unhandled
        ]
    finally:
        loop.set_exception_handler(previous_handler)


@pytest.mark.asyncio
@pytest.mark.parametrize("managed_cleanup", [False, True])
async def test_repeated_cancellation_during_shutdown_drains_exhausted_read(managed_cleanup):
    loop = asyncio.get_running_loop()
    started, finish, closed = (asyncio.Event() for _ in range(3))
    control = RunControl()
    unhandled = []

    class Provider:
        def __aiter__(self):
            return self

        async def __anext__(self):
            started.set()
            await finish.wait()
            raise StopAsyncIteration

        async def aclose(self):
            closed.set()

    async def wait_cancelled():
        try:
            await asyncio.Event().wait()
        finally:
            # End the read, then cancel the consumer again as it joins this waiter.
            finish.set()
            loop.call_soon(consumer.cancel)

    stream = stream_controller.stream_with_activity(
        Provider(), stale_seconds=60, activity_interval_seconds=15,
        wait_cancelled=wait_cancelled,
        retain_cleanup=control.retain_cleanup_task if managed_cleanup else None,
    )
    previous_handler = loop.get_exception_handler()
    loop.set_exception_handler(lambda loop, context: unhandled.append(context))
    try:
        consumer = asyncio.create_task(anext(stream))
        await asyncio.wait_for(started.wait(), 2)
        consumer.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(consumer, 2)
        assert await control.wait_cleanup(timeout=1)
        del consumer
        await asyncio.sleep(0)
        gc.collect()
        assert not unhandled, [(ctx.get("message"), repr(ctx.get("exception"))) for ctx in unhandled]
        assert closed.is_set()
    finally:
        loop.set_exception_handler(previous_handler)


@pytest.mark.asyncio
async def test_normal_provider_error_reaches_the_consumer():
    closed = asyncio.Event()

    async def provider():
        try:
            yield StreamEvent(type="text", delta="before failure")
            raise ValueError("fixture provider failure")
        finally:
            closed.set()

    stream = stream_controller.stream_with_activity(
        provider(), stale_seconds=60, activity_interval_seconds=1,
    )
    assert (await anext(stream)).delta == "before failure"
    with pytest.raises(ValueError, match="fixture provider failure"):
        await anext(stream)
    assert closed.is_set()


@pytest.mark.asyncio
@pytest.mark.parametrize("cleanup_error", [False, True])
async def test_cancelling_pending_read_awaits_provider_cleanup(cleanup_error):
    started = asyncio.Event()
    closed = asyncio.Event()

    async def provider():
        try:
            started.set()
            await asyncio.Event().wait()
            yield StreamEvent(type="text", delta="unreachable")
        finally:
            closed.set()
            if cleanup_error:
                raise ValueError("fixture cleanup failure")

    stream = stream_controller.stream_with_activity(
        provider(), stale_seconds=60, activity_interval_seconds=1,
    )
    consumer = asyncio.create_task(anext(stream))
    await asyncio.wait_for(started.wait(), 2)
    consumer.cancel()
    expected = ValueError if cleanup_error else asyncio.CancelledError
    with pytest.raises(expected):
        await asyncio.wait_for(consumer, 2)
    await stream.aclose()
    assert closed.is_set()


@pytest.mark.asyncio
@pytest.mark.parametrize("provider_error", [False, True])
async def test_provider_completion_cleans_up_cancellation_waiter(provider_error):
    waiter_closed = asyncio.Event()

    async def wait_cancelled():
        try:
            await asyncio.Event().wait()
        finally:
            waiter_closed.set()

    async def provider():
        if provider_error:
            raise ValueError("fixture provider failure")
        yield StreamEvent(type="text", delta="ready")

    stream = stream_controller.stream_with_activity(
        provider(), stale_seconds=60, activity_interval_seconds=15,
        wait_cancelled=wait_cancelled,
    )
    if provider_error:
        with pytest.raises(ValueError, match="fixture provider failure"):
            await anext(stream)
    else:
        assert [event.delta async for event in stream] == ["ready"]
    assert waiter_closed.is_set()


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["exhausted", "provider_error", "chunk"])
async def test_control_cancel_wins_when_provider_read_also_finishes(monkeypatch, outcome):
    cancelled, closed = asyncio.Event(), asyncio.Event()
    real_wait = asyncio.wait

    async def provider():
        try:
            if outcome == "provider_error":
                raise ValueError("fixture provider failure")
            if outcome == "chunk":
                yield StreamEvent(type="text", delta="must not be delivered")
        finally:
            closed.set()

    async def complete_both(tasks, **kwargs):
        await real_wait(tasks, **kwargs)
        cancelled.set()
        return await real_wait(tasks)

    monkeypatch.setattr(stream_controller.asyncio, "wait", complete_both)
    stream = stream_controller.stream_with_activity(
        provider(), stale_seconds=60, activity_interval_seconds=15,
        wait_cancelled=cancelled.wait,
    )
    assert [event async for event in stream] == []
    assert closed.is_set()
