from __future__ import annotations

import asyncio
import gc
import weakref

import pytest

from box_agent.api import ControlCommand
from box_agent.core import run_agent_loop
from box_agent.events import DoneEvent, StopReason
from box_agent.hooks import BaseHook
from box_agent.run_control import PermissionBroker, RunControl
from box_agent.schema import Message, StreamEvent
from box_agent.tools.permissions import GrantStore


@pytest.mark.asyncio
async def test_pause_waits_at_checkpoint_and_resume_releases_same_run() -> None:
    control = RunControl()
    control.request_pause()

    checkpoint = asyncio.create_task(control.checkpoint())
    await asyncio.sleep(0)

    assert control.state == "paused"
    assert not checkpoint.done()

    control.request_resume()

    assert await checkpoint is True
    assert control.state == "running"


@pytest.mark.asyncio
async def test_cancel_releases_a_paused_checkpoint() -> None:
    control = RunControl()
    control.request_pause()
    checkpoint = asyncio.create_task(control.checkpoint())
    await asyncio.sleep(0)

    control.request_cancel()

    assert await checkpoint is False
    assert control.cancelled is True


@pytest.mark.asyncio
async def test_cancelled_host_operation_retains_cleanup_without_holding_its_result(caplog) -> None:
    control = RunControl()
    started, cleaning, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    cancellations = []

    async def operation():
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancellations.append("cancel")
            cleaning.set()
            await release.wait()
            raise RuntimeError("late cleanup failure")

    runner = asyncio.create_task(control.run_until_cancelled(operation, cancelled_result=False))
    try:
        await asyncio.wait_for(started.wait(), 1)
        control.request_cancel()
        assert await asyncio.wait_for(runner, 0.5) is False
        await asyncio.wait_for(cleaning.wait(), 1)
        assert control.has_pending_cleanup
        assert not await control.wait_cleanup(timeout=0.01)
        await asyncio.wait_for(control.finish_cancelled_turn(), 0.5)
        assert control.has_pending_cleanup
        control.request_cancel()
        assert cancellations == ["cancel"]
        release.set()
        assert await control.wait_cleanup(timeout=1)
        assert not control.has_pending_cleanup
        assert "late cleanup failure" in caplog.text
        assert control.cleanup_failed
        assert not control.cleanup_confirmed
        assert control.needs_runtime_replacement
    finally:
        release.set()
        await asyncio.gather(runner, return_exceptions=True)
        await control.wait_cleanup(timeout=1)


@pytest.mark.asyncio
async def test_cleanup_remains_owned_after_the_logical_run_is_discarded() -> None:
    release = asyncio.Event()
    finished = asyncio.Event()

    async def cleanup():
        await release.wait()
        finished.set()

    control = RunControl()
    task = asyncio.create_task(cleanup())
    task_ref, control_ref = weakref.ref(task), weakref.ref(control)
    control.retain_cleanup_task(task)
    del task, control
    gc.collect()
    try:
        assert task_ref() is not None
        assert control_ref() is not None
        release.set()
        await asyncio.wait_for(finished.wait(), 1)
        await asyncio.sleep(0)
        gc.collect()
        assert task_ref() is None
        assert control_ref() is None
    finally:
        release.set()


@pytest.mark.asyncio
async def test_a_finished_operation_does_not_leave_pending_cleanup() -> None:
    control = RunControl()

    async def operation():
        return "done"

    assert await control.run_until_cancelled(operation, cancelled_result="stopped") == "done"
    assert not control.has_pending_cleanup
    assert await control.wait_cleanup(timeout=0)
    assert control.cleanup_confirmed
    assert not control.needs_runtime_replacement


@pytest.mark.asyncio
async def test_finished_cleanup_failure_never_briefly_reports_confirmation():
    async def failure():
        raise RuntimeError("cleanup failed before registration")

    task = asyncio.create_task(failure())
    await asyncio.wait((task,))
    control = RunControl()
    control.retain_cleanup_task(task)
    assert not control.has_pending_cleanup
    assert control.cleanup_failed
    assert not control.cleanup_confirmed
    assert control.needs_runtime_replacement


def test_cleanup_retry_clears_only_the_confirmed_resource_failure():
    control = RunControl()
    first, second = object(), object()
    control.mark_cleanup_failed(first)
    control.mark_cleanup_failed(second)
    control.clear_cleanup_failure(object())
    assert control.cleanup_failed
    control.clear_cleanup_failure(first)
    assert control.cleanup_failed
    assert not control.cleanup_confirmed
    control.clear_cleanup_failure(second)
    assert not control.cleanup_failed
    assert control.cleanup_confirmed
    assert not control.needs_runtime_replacement


def test_cleanup_retry_cannot_clear_an_unowned_failure():
    control = RunControl()
    owner = object()
    control.mark_cleanup_failed()
    control.mark_cleanup_failed(owner)
    control.clear_cleanup_failure(owner)
    assert control.cleanup_failed
    assert not control.cleanup_confirmed
    with pytest.raises(ValueError, match="explicit cleanup owner"):
        control.clear_cleanup_failure(None)
    assert control.cleanup_failed


@pytest.mark.asyncio
async def test_retained_cleanup_errors_belong_to_the_resource_being_retried():
    control = RunControl()
    first, second = object(), object()

    async def fail():
        raise OSError("resource close failed")

    for owner in (first, second):
        task = asyncio.create_task(fail())
        control.retain_cleanup_task(task, owner=owner)
    assert await control.wait_cleanup(timeout=1)
    assert control.cleanup_failed
    control.clear_cleanup_failure(first)
    assert not control.cleanup_confirmed

    release = asyncio.Event()
    retry = asyncio.create_task(release.wait())
    control.retain_cleanup_task(retry, owner=second)
    # Clearing an already-known failure cannot hide an in-flight cleanup.
    control.clear_cleanup_failure(second)
    assert not control.cleanup_confirmed
    release.set()
    assert await control.wait_cleanup(timeout=1)
    assert control.cleanup_confirmed


@pytest.mark.asyncio
async def test_successful_retry_can_confirm_a_previously_failed_retained_resource():
    control = RunControl()
    owner = object()

    async def fail():
        raise OSError("first close failed")

    first = asyncio.create_task(fail())
    await asyncio.wait((first,))
    control.retain_cleanup_task(first, owner=owner)
    assert control.cleanup_failed
    retry = asyncio.create_task(asyncio.sleep(0))
    control.retain_cleanup_task(retry, owner=owner)
    assert await control.wait_cleanup(timeout=1)
    # Completion alone is not evidence that a retry repaired the old failure.
    assert control.cleanup_failed
    control.clear_cleanup_failure(owner)
    assert control.cleanup_confirmed
    assert not control.needs_runtime_replacement


@pytest.mark.asyncio
async def test_late_failed_retry_restores_its_own_failure_record():
    control = RunControl()
    owner = object()
    release = asyncio.Event()

    async def fail_later():
        await release.wait()
        raise OSError("retry also failed")

    control.mark_cleanup_failed(owner)
    task = asyncio.create_task(fail_later())
    control.retain_cleanup_task(task, owner=owner)
    control.clear_cleanup_failure(owner)
    assert not control.cleanup_confirmed
    release.set()
    assert await control.wait_cleanup(timeout=1)
    assert control.cleanup_failed
    assert not control.cleanup_confirmed
    control.clear_cleanup_failure(owner)
    assert control.cleanup_confirmed


@pytest.mark.asyncio
@pytest.mark.parametrize("result_only", [False, True])
async def test_permission_cancel_returns_before_a_host_callback_finishes_cleanup(result_only):
    started, cleaning, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    control = RunControl()
    cancellations = []

    async def on_request(_request):
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancellations.append("cancel")
            cleaning.set()
            await release.wait()

    broker = PermissionBroker(run_id="permission-run", on_request=on_request)
    broker.bind_run(run_id="permission-run", grant_store=None, control=control)
    if result_only:
        broker.use_result_only()
    task = asyncio.create_task(broker.negotiate({"scope": "safety"}))
    try:
        await asyncio.wait_for(started.wait(), 1)
        broker.cancel()
        assert await asyncio.wait_for(asyncio.shield(task), 0.5) is False
        await asyncio.wait_for(broker.aclose(), 0.5)
        assert cleaning.is_set()
        assert cancellations == ["cancel"]
        assert control.has_pending_cleanup
        assert not control.cancelled
        release.set()
        assert await control.wait_cleanup(timeout=1)
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
        await broker.aclose()
        await control.wait_cleanup(timeout=1)


@pytest.mark.asyncio
async def test_kernel_does_not_start_until_a_paused_run_is_resumed() -> None:
    class Model:
        calls = 0

        async def generate_stream(self, messages, tools=None, **kwargs):
            self.calls += 1
            yield StreamEvent(type="text", delta="done")
            yield StreamEvent(type="finish", finish_reason="stop")

    control = RunControl()
    control.request_pause()
    model = Model()

    async def collect():
        return [event async for event in run_agent_loop(
            llm=model,
            messages=[Message(role="user", content="go")],
            tools={},
            max_steps=1,
            run_control=control,
        )]

    task = asyncio.create_task(collect())
    await asyncio.sleep(0)
    assert control.state == "paused"
    assert model.calls == 0

    control.request_resume()
    events = await asyncio.wait_for(task, timeout=1)

    assert model.calls == 1
    assert any(
        isinstance(event, DoneEvent) and event.stop_reason == StopReason.END_TURN
        for event in events
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("partial_output", [False, True])
async def test_cancel_interrupts_provider_wait_without_a_chunk_or_heartbeat(partial_output):
    started, closed = asyncio.Event(), asyncio.Event()

    class Model:
        async def generate_stream(self, messages, tools=None, **kwargs):
            try:
                if partial_output:
                    yield StreamEvent(type="text", delta="partial")
                started.set()
                await asyncio.Event().wait()
                yield StreamEvent(type="finish", finish_reason="stop")
            finally:
                closed.set()

    control = RunControl()

    async def collect():
        return [event async for event in run_agent_loop(
            llm=Model(), messages=[Message(role="user", content="go")],
            tools={}, max_steps=1, run_control=control,
        )]

    task = asyncio.create_task(collect())
    try:
        await asyncio.wait_for(started.wait(), 2)
        control.request_cancel()
        # Production heartbeat is 15 seconds; cancellation must wake the read.
        events = await asyncio.wait_for(asyncio.shield(task), 1)
        done = [event for event in events if isinstance(event, DoneEvent)]
        assert len(done) == 1
        assert done[0].stop_reason == StopReason.CANCELLED
        assert closed.is_set()
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_stop_interrupts_turn_preparation_before_the_first_model_request():
    started, closed = asyncio.Event(), asyncio.Event()
    control = RunControl()

    class PendingHook(BaseHook):
        async def on_agent_start(self, **kwargs):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                closed.set()

    class Model:
        async def generate_stream(self, *args, **kwargs):
            pytest.fail("stopped turn issued a model request")
            yield

    async def collect():
        return [event async for event in run_agent_loop(
            llm=Model(), tools={}, messages=[Message(role="user", content="go")],
            hooks=[PendingHook()], run_control=control,
        )]

    task = asyncio.create_task(collect())
    try:
        await asyncio.wait_for(started.wait(), 2)
        control.request_cancel()
        control.request_cancel()
        events = await asyncio.wait_for(task, 2)
        assert closed.is_set()
        assert [event.stop_reason for event in events if isinstance(event, DoneEvent)] == [StopReason.CANCELLED]
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_permission_broker_matches_response_by_request_id() -> None:
    requests: asyncio.Queue[dict[str, object]] = asyncio.Queue()
    broker = PermissionBroker(
        run_id="run-1",
        on_request=requests.put,
        grant_store=GrantStore(),
    )
    pending = asyncio.create_task(
        broker.negotiate({"scope": "filesystem", "requested_scope": "workspace"})
    )
    request = await asyncio.wait_for(requests.get(), timeout=0.1)

    assert isinstance(request["request_id"], str)
    assert await broker.respond(
        ControlCommand(
            "permission_response",
            request_id=str(request["request_id"]),
            payload={"option_id": "approve"},
        )
    ) is True
    assert await pending is True


@pytest.mark.asyncio
async def test_permission_broker_cancel_releases_waiters() -> None:
    broker = PermissionBroker(run_id="run-2", on_request=lambda _request: None)
    pending = asyncio.create_task(broker.negotiate({"scope": "safety"}))
    await asyncio.sleep(0)

    broker.cancel()

    assert await pending is False


@pytest.mark.asyncio
async def test_latest_pause_is_honored_after_resume_before_checkpoint():
    control = RunControl()
    control.request_pause()
    control.request_resume()
    control.request_pause()
    checkpoint = asyncio.create_task(control.checkpoint())
    await asyncio.sleep(0)
    try:
        assert not checkpoint.done()
        assert control.state == "paused"
    finally:
        control.request_cancel()
        await checkpoint


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", [
    {"option_id": "garbage"}, {"option_id": "reject_once"}, {"option_id": ""},
    {"approved": True, "option_id": "reject"},
    {"approved": False, "option_id": "approve"},
])
async def test_invalid_permission_response_never_approves(payload):
    requests = asyncio.Queue()
    broker = PermissionBroker(run_id="run", on_request=requests.put)
    pending = asyncio.create_task(broker.negotiate({"scope": "safety"}))
    request = await requests.get()
    try:
        with pytest.raises(ValueError):
            await broker.respond(ControlCommand("permission_response", request["request_id"], payload))
        assert not pending.done()
    finally:
        broker.cancel()
        assert await pending is False


@pytest.mark.asyncio
@pytest.mark.parametrize("option, flags", [
    ("approve", {"temporary_supported": False}),
    ("approve_session", {"persistent_supported": False}),
])
async def test_permission_response_cannot_select_an_unoffered_option(option, flags):
    requests = asyncio.Queue()
    broker = PermissionBroker(run_id="run", on_request=requests.put)
    pending = asyncio.create_task(broker.negotiate({"scope": "safety", **flags}))
    request = await requests.get()
    try:
        with pytest.raises(ValueError, match="not supported"):
            await broker.respond(ControlCommand.permission_response(request["request_id"], option_id=option))
        assert not pending.done()
    finally:
        broker.cancel()
        assert await pending is False


@pytest.mark.asyncio
async def test_owned_cancellation_is_sent_once_while_cleanup_is_pending():
    control = RunControl()
    started, cleaning, release = (asyncio.Event() for _ in range(3))
    cancellations = []

    async def operation():
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancellations.append("first")
            cleaning.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                cancellations.append("duplicate")
                raise

    task = asyncio.create_task(operation())
    try:
        await started.wait()
        control.cancel_task(task)
        await cleaning.wait()
        control.cancel_task(task)
        control.retain_cleanup_task(task)
        await asyncio.sleep(0)
        assert cancellations == ["first"]
        assert not task.done()
        assert not control.cleanup_confirmed
        release.set()
        await task
        assert await control.wait_cleanup(1)
        assert control.cleanup_confirmed
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
