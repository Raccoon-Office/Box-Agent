"""A controlled recovery ticket separates external latency from scheduler latency."""
import asyncio
import time
from contextlib import AsyncExitStack, aclosing
from inspect import signature

import httpx
import pytest

from box_agent.cloud.application import AssistantProfile
from box_agent.cloud.context import AssistantContextBuilder, ContextClient, RunContext
from box_agent.cloud.delegation import SessionExecutor
from box_agent.cloud.remote_io import SummaryClient, model_chunks
from box_agent.cloud.rpc import grant_wait
from box_agent.cloud.wait_capacity import remote_wait
from box_agent.kernel import stream_controller
from box_agent.llm.task_budgets import cap_auxiliary_client
from box_agent.schema import StreamEvent
from test_acp_relay import send
from test_reverse_acp import SupportingServices, accepted, answer, outbound
from test_runtime import Model
from tests.cloud.conftest import directory


class Gate:
    def __init__(self):
        self.calls = []
        self.parked = asyncio.Event()
        self.ready = asyncio.Event()
        self.ticket = asyncio.Event()

    def __call__(self, kind, change):
        if change:
            self.calls.append((kind, change))
            (self.parked if change > 0 else self.ready).set()
        if self.ready.is_set() and not self.ticket.is_set():
            return self.ticket


@pytest.fixture
def gate():
    signal = Gate()
    token = remote_wait.set(signal)
    try:
        yield signal
    finally:
        signal.ticket.set()
        remote_wait.reset(token)


class Slow(Model):
    def __init__(self, kind="text"):
        super().__init__()
        self.kind = kind
        self.release = asyncio.Event()
        self.closed = asyncio.Event()

    async def generate_stream(self, *, messages, tools=None, **kwargs):
        self.requests.append((messages, tools, kwargs))
        try:
            await self.release.wait()
            for text in ("a", "b", "c"):
                yield StreamEvent(type=self.kind, delta=text)
        finally:
            self.closed.set()


async def test_streamed_text_keeps_one_loan_until_eof_even_without_finish(gate):
    model = Slow()
    client = ContextClient(model, RunContext())
    async with aclosing(client.generate_stream(messages=[], turn_id="turn")) as stream:
        first = asyncio.create_task(anext(stream))
        await asyncio.wait_for(gate.parked.wait(), 2)
        model.release.set()
        assert (await asyncio.wait_for(first, 1)).delta == "a"
        assert [(await anext(stream)).delta for _ in range(2)] == ["b", "c"]
        assert gate.calls == [("model", 1)]
        eof = asyncio.create_task(anext(stream))
        await asyncio.wait_for(gate.ready.wait(), 2)
        assert not eof.done()
        gate.ticket.set()
        with pytest.raises(StopAsyncIteration):
            await eof
    await asyncio.sleep(.05)
    assert gate.calls == [("model", 1), ("model", -1)]
    assert model.closed.is_set() and model.requests[0][2] == {"turn_id": "turn"}


@pytest.mark.parametrize("boundary", [
    StreamEvent(type="finish", finish_reason="stop"),
    StreamEvent(type="activity", activity={"phase": "tool_arguments"}),
    StreamEvent(type="thinking", delta="internal"),
    StreamEvent(type="text", delta="mixed", finish_reason="stop"),
    None,
], ids=["finish", "tool", "thinking", "mixed", "error"])
async def test_fast_first_text_can_lend_during_stream_and_must_resume_at_boundary(gate, boundary):
    reads = []

    async def provider():
        for text in ("one", "two"):
            reads.append(text)
            yield StreamEvent(type="text", delta=text)
        if boundary is None:
            raise RuntimeError("provider error")
        yield boundary

    async with aclosing(model_chunks(provider(), stream_text=True)) as stream:
        assert (await anext(stream)).delta == "one"
        assert not gate.calls
        await asyncio.wait_for(gate.parked.wait(), 1)
        assert reads == ["one"]
        assert (await anext(stream)).delta == "two"
        assert gate.calls == [("model", 1)]
        read = asyncio.create_task(anext(stream))
        await asyncio.wait_for(gate.ready.wait(), 1)
        assert not read.done()
        gate.ticket.set()
        if boundary is None:
            with pytest.raises(RuntimeError, match="provider error"):
                await read
        else:
            assert await read is boundary
    assert gate.calls == [("model", 1), ("model", -1)]


async def test_closing_in_the_middle_of_text_needs_no_ticket_and_closes_provider(gate):
    model = Slow()
    client = ContextClient(model, RunContext())
    stream = client.generate_stream(messages=[])
    first = asyncio.create_task(anext(stream))
    await asyncio.wait_for(gate.parked.wait(), 1)
    model.release.set()
    assert (await asyncio.wait_for(first, 1)).delta == "a"
    await asyncio.wait_for(stream.aclose(), 1)
    assert model.closed.is_set() and gate.calls == [("model", 1), ("model", -1)]


@pytest.mark.parametrize("cancel", [False, True])
async def test_local_backpressure_cannot_expire_or_hide_a_provider_timeout(gate, monkeypatch, cancel):
    now = 0.0
    monkeypatch.setattr(stream_controller, "perf_counter", lambda: now)
    model = Slow("thinking")
    cancelled = asyncio.Event()
    source = ContextClient(model, RunContext()).generate_stream(messages=[])
    async with aclosing(stream_controller.stream_with_activity(
        source, stale_seconds=10, activity_interval_seconds=.02, wait_cancelled=cancelled.wait,
    )) as events:
        first = asyncio.create_task(anext(events))
        await asyncio.wait_for(gate.parked.wait(), 2)
        model.release.set()
        await asyncio.wait_for(gate.ready.wait(), 2)
        now = 30.0
        assert (await first).type == "activity"
        event = await asyncio.wait_for(anext(events), 1)
        assert event.type == "activity" and event.activity["seconds_since_provider_chunk"] == 0
        if cancel:
            cancelled.set()
            with pytest.raises(StopAsyncIteration):
                await asyncio.wait_for(anext(events), 1)
        else:
            gate.ticket.set()
            assert [e.delta async for e in events] == ["a", "b", "c"]
    assert model.closed.is_set() and len(model.requests) == 1

    # The following read has its own deadline, even with an old ticket outstanding.
    gate.ticket.set()
    model = Slow()
    source = ContextClient(model, RunContext()).generate_stream(messages=[])
    async with aclosing(stream_controller.stream_with_activity(
        source, stale_seconds=10, activity_interval_seconds=.02,
    )) as events:
        assert (await anext(events)).type == "activity"
        now += 11
        assert (await anext(events)).finish_reason == "provider_stale"
    assert model.closed.is_set()


@pytest.mark.parametrize("during_resume", [False, True])
async def test_interrupted_model_closes_and_next_request_observes_old_ticket(gate, during_resume):
    model = Slow("thinking")
    client = ContextClient(model, RunContext())
    stream = client.generate_stream(messages=[])
    first = asyncio.create_task(anext(stream))
    await asyncio.wait_for(gate.parked.wait(), 2)
    if during_resume:
        model.release.set()
        await asyncio.wait_for(gate.ready.wait(), 2)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(first, 2)
    assert model.closed.is_set() and gate.calls == [("model", 1), ("model", -1)]
    model.release.set()
    async with aclosing(client.generate_stream(messages=[])) as retry:
        second = asyncio.create_task(anext(retry))
        await asyncio.sleep(0)
        assert len(model.requests) == 1
        gate.ticket.set()
        assert (await second).delta == "a"
        assert len(model.requests) == 2


async def test_capped_summary_preserves_clone_signature_and_original_request(gate):
    clone = Slow()

    class Clonable(Slow):
        def for_model(self, model, *, max_output_tokens):
            assert model == self.model and max_output_tokens == 1024
            return clone

    capped = cap_auxiliary_client(SummaryClient(Clonable()), 1024)
    assert signature(capped.generate_stream) == signature(clone.generate_stream)
    assert not hasattr(capped, "for_model")
    params = dict(max_output_tokens=920, call_kind="context_summary", thinking_enabled=False)
    async with aclosing(capped.generate_stream(messages=[], tools=[], **params)) as stream:
        read = asyncio.create_task(anext(stream))
        await asyncio.wait_for(gate.parked.wait(), 2)
        clone.release.set()
        await asyncio.wait_for(gate.ready.wait(), 2)
        assert not read.done() and clone.requests == [([], [], params)]
        gate.ticket.set()
        assert (await read).delta == "a"
    assert clone.closed.is_set()


@pytest.fixture
async def tools(db, scope, gate):
    send(db, scope, 1)
    batch = db.start(db.claim("test", 60), 1)
    api = SupportingServices(db)
    executor = SessionExecutor(api, batch)
    async with AsyncExitStack() as stack:
        stack.push_async_callback(api.close)
        profile = AssistantProfile(AssistantContextBuilder())
        host = profile.bind(executor, None, Model(), RunContext(), stack)
        yield {t.name: t for t in host.tools}, executor


async def discover(tools, db, scope):
    listing = tools["device_list"]
    token = remote_wait.set(None)
    try:
        task = asyncio.create_task(listing.invoke({}))
        answer(db, scope, 2, await outbound(db, "_device/request"), directory())
        assert (await task).success
    finally:
        remote_wait.reset(token)


async def test_device_acceptance_is_committed_before_the_tool_regains_capacity(tools, gate, db, scope):
    tools, executor = tools
    await discover(tools, db, scope)
    task = asyncio.create_task(tools["session_start"].invoke(
        {"title": "Report", "deviceName": "办公电脑", "instruction": "work"}))
    request = await outbound(db, "_device/request", 1)
    await asyncio.wait_for(gate.parked.wait(), 2)
    answer(db, scope, 3, request, accepted(request))
    await asyncio.wait_for(gate.ready.wait(), 2)
    op = request["params"]["operationId"]
    for _ in range(200):
        if await asyncio.to_thread(executor.store.child, executor.batch.lease, op):
            break
        await asyncio.sleep(.01)
    else:
        pytest.fail("acceptance blocked on foreground ticket")
    assert not task.done()
    gate.ticket.set()
    result = await asyncio.wait_for(task, 2)
    assert result.success and result.raw_output["turnId"] == "worker-turn"
    assert gate.calls == [("tool", 1), ("tool", -1)]


@pytest.mark.parametrize("count", [1, 2])
async def test_only_single_target_wait_can_lend_capacity(tools, gate, db, scope, count):
    tools, executor = tools
    await discover(tools, db, scope)
    seen = []
    original = executor.devices.check_grant

    async def check(*args, **kwargs):
        seen.append(grant_wait.get())
        return await original(*args, **kwargs)

    executor.devices.check_grant = check
    targets = [dict(deviceName="办公电脑", sessionId="child", turnId=str(n)) for n in range(count)]
    def grant(lease, change):
        return None

    token = grant_wait.set(grant)
    try:
        task = asyncio.create_task(tools["session_wait"].invoke({"targets": targets}))
        request = await outbound(db, "_device/request", 1)
        assert request["params"]["operation"] == "session.wait"
        if count == 1:
            await asyncio.wait_for(gate.parked.wait(), 2)
        else:
            await asyncio.sleep(.08)
        states = [dict(deviceId="d1", sessionId="child", turnId=str(n), status="running", source="device")
                  for n in range(count)]
        answer(db, scope, 3, request, {"timedOut": True, "results": [], "states": states})
        if count == 1:
            await asyncio.wait_for(gate.ready.wait(), 2)
            assert not task.done()
        gate.ticket.set()
        result = await asyncio.wait_for(task, 2)
        assert result.success, result.error
        assert gate.calls == ([("tool", 1), ("tool", -1)] if count == 1 else [])
        assert seen == [grant if count == 1 else None] and grant_wait.get() is grant
    finally:
        grant_wait.reset(token)


async def test_only_bound_tool_http_waits_lend_capacity_and_cancelled_ticket_survives(tools, gate, monkeypatch):
    tools, executor = tools
    api = executor.backend
    original = api.http.post
    release = asyncio.Event()

    async def slow(*args, **kwargs):
        await release.wait()
        return await original(*args, **kwargs)

    api.callback = lambda op: {"schedules": []}
    monkeypatch.setattr(api.http, "post", slow)
    background = asyncio.create_task(api.call(executor.batch, "schedule.list", {}))
    await asyncio.sleep(.06)
    assert not gate.calls
    listing = asyncio.create_task(tools["schedule_list"].invoke({}))
    await asyncio.wait_for(gate.parked.wait(), 2)
    release.set()
    await asyncio.wait_for(gate.ready.wait(), 2)
    assert await background == {"schedules": []}
    listing.cancel()
    with pytest.raises(asyncio.CancelledError):
        await listing
    model = Model()
    async with aclosing(ContextClient(model, RunContext()).generate_stream(messages=[])) as stream:
        first = asyncio.create_task(anext(stream))
        await asyncio.sleep(0)
        assert not model.requests
        gate.ticket.set()
        assert (await first).delta == "hello back"
    assert gate.calls == [("tool", 1), ("tool", -1)]

async def test_cached_reply_slow_database_read_alone_does_not_lend_capacity(tools, gate, monkeypatch):
    tools, executor = tools

    def ready(operation):
        time.sleep(.08)
        return directory()

    monkeypatch.setattr(executor.connection, "_read", ready)
    assert (await asyncio.wait_for(tools["device_list"].invoke({}), 2)).success
    assert gate.calls == []


async def test_cancelled_shielded_start_still_settles_once_without_a_second_resume(tools, gate, db, scope):
    tools, executor = tools
    await discover(tools, db, scope)
    task = asyncio.create_task(tools["session_start"].invoke(
        {"title": "Report", "deviceName": "办公电脑", "instruction": "work"}))
    request = await outbound(db, "_device/request", 1)
    await asyncio.wait_for(gate.parked.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 2)
    assert gate.ready.is_set()
    answer(db, scope, 3, request, accepted(request))
    await asyncio.wait_for(asyncio.gather(*executor.devices.pending), 3)
    child = executor.store.child(executor.batch.lease, request["params"]["operationId"])
    assert child["turnId"] == "worker-turn"
    assert gate.calls == [("tool", 1), ("tool", -1)]


async def test_retry_after_http_failure_waits_for_the_first_ticket(tools, gate, monkeypatch):
    tools, executor = tools
    api = executor.backend
    api.callback = lambda op: {"schedules": []}
    attempts = []
    post = api.http.post

    async def flaky(*args, **kwargs):
        attempts.append(True)
        if len(attempts) == 1:
            await gate.parked.wait()
            raise httpx.ReadTimeout("transient")
        return await post(*args, **kwargs)

    monkeypatch.setattr(api.http, "post", flaky)
    task = asyncio.create_task(tools["schedule_list"].invoke({}))
    await asyncio.wait_for(gate.ready.wait(), 2)
    await asyncio.sleep(.15)
    assert len(attempts) == 1 and not task.done()
    gate.ticket.set()
    assert (await asyncio.wait_for(task, 2)).success
    assert len(attempts) == 2


async def test_background_binding_does_not_borrow_or_consume_a_foreground_ticket(db, batch, gate):
    api = SupportingServices(db)
    batch.events[0]["acp"] = {"background": True}
    executor = SessionExecutor(api, batch)
    model = Slow()
    async with AsyncExitStack() as stack:
        stack.push_async_callback(api.close)
        profile = AssistantProfile(AssistantContextBuilder())
        host = profile.bind(executor, None, model, RunContext(), stack)
        assert host.summary_llm is model
        async with aclosing(host.llm_client.generate_stream(messages=[])) as stream:
            first = asyncio.create_task(anext(stream))
            await asyncio.sleep(.06)
            model.release.set()
            assert (await asyncio.wait_for(first, 2)).delta == "a"
    assert not gate.calls and remote_wait.get() is gate
