"""Cloud model, HTTP and device waits preserve stream and grant semantics."""
import asyncio
from contextlib import AsyncExitStack, aclosing
from inspect import signature

import httpx
import pytest

from box_agent.cloud.application import AssistantProfile
from box_agent.cloud.context import AssistantContextBuilder, ContextClient, RunContext
from box_agent.cloud.delegation import SessionExecutor
from box_agent.cloud.rpc import grant_wait
from box_agent.kernel import stream_controller
from box_agent.llm.task_budgets import cap_auxiliary_client
from box_agent.schema import StreamEvent
from test_acp_exchange import packets, send
from test_reverse_acp import SupportingServices, accepted, answer, outbound
from test_runtime import Model
from tests.cloud.conftest import directory


class Slow(Model):
    def __init__(self):
        super().__init__()
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.closed = asyncio.Event()

    async def generate_stream(self, *, messages, tools=None, **kwargs):
        self.requests.append((messages, tools, kwargs))
        self.started.set()
        try:
            await self.release.wait()
            for text in ("a", "b", "c"):
                yield StreamEvent(type="text", delta=text)
        finally:
            self.closed.set()


@pytest.mark.parametrize("early_close", [False, True])
async def test_model_stream_closes_at_eof_or_after_partial_text(early_close):
    model = Slow()
    client = ContextClient(model, RunContext())
    async with aclosing(client.generate_stream(messages=[], turn_id="turn")) as stream:
        first = asyncio.create_task(anext(stream))
        await asyncio.wait_for(model.started.wait(), 2)
        model.release.set()
        assert (await asyncio.wait_for(first, 1)).delta == "a"
        if not early_close:
            assert [event.delta async for event in stream] == ["b", "c"]
    assert model.closed.is_set() and model.requests[0][2] == {"turn_id": "turn"}


async def test_context_stream_preserves_events_and_errors_without_read_ahead():
    reads = []
    activity = StreamEvent(type="activity", activity={"phase": "tool_arguments"})

    class Provider(Model):
        async def generate_stream(self, **kwargs):
            for event in [StreamEvent(type="text", delta="one"), activity]:
                reads.append(event.type)
                yield event
            raise RuntimeError("provider error")

    async with aclosing(ContextClient(Provider(), RunContext()).generate_stream(messages=[])) as stream:
        assert (await anext(stream)).delta == "one"
        await asyncio.sleep(0)
        assert reads == ["text"]
        assert await anext(stream) is activity
        with pytest.raises(RuntimeError, match="provider error"):
            await anext(stream)


@pytest.mark.parametrize("cancel", [False, True])
async def test_pending_model_closes_on_provider_timeout_or_run_cancellation(monkeypatch, cancel):
    now = 0.0
    monkeypatch.setattr(stream_controller, "perf_counter", lambda: now)
    model = Slow()
    cancelled = asyncio.Event()
    source = ContextClient(model, RunContext()).generate_stream(messages=[])
    async with aclosing(stream_controller.stream_with_activity(
        source, stale_seconds=10, activity_interval_seconds=.02, wait_cancelled=cancelled.wait,
    )) as events:
        assert (await asyncio.wait_for(anext(events), 2)).type == "activity"
        if cancel:
            cancelled.set()
            with pytest.raises(StopAsyncIteration):
                await asyncio.wait_for(anext(events), 1)
        else:
            now += 11
            assert (await asyncio.wait_for(anext(events), 1)).finish_reason == "provider_stale"
    assert model.closed.is_set() and len(model.requests) == 1


@pytest.mark.parametrize("background", [False, True])
async def test_summary_uses_selected_client_and_preserves_clone_arguments(db, batch, background):
    clone = Slow()

    class Clonable(Slow):
        def for_model(self, model, *, max_output_tokens):
            assert model == self.model and max_output_tokens == 1024
            return clone

    api = SupportingServices(db)
    batch.events[0]["acp"] = {"background": True} if background else {"turnId": "turn"}
    executor = SessionExecutor(api, batch)
    model = Clonable()
    async with AsyncExitStack() as stack:
        stack.push_async_callback(api.close)
        host = AssistantProfile(AssistantContextBuilder()).bind(executor, None, model, RunContext(), stack)
        assert host.summary_llm is model
        capped = cap_auxiliary_client(host.summary_llm, 1024)
        assert signature(capped.generate_stream) == signature(clone.generate_stream)
        params = dict(max_output_tokens=920, call_kind="context_summary", thinking_enabled=False)
        async with aclosing(capped.generate_stream(messages=[], tools=[], **params)) as stream:
            clone.release.set()
            assert (await anext(stream)).delta == "a"
        assert clone.closed.is_set() and clone.requests == [([], [], params)]


@pytest.fixture
async def tools(db, scope):
    send(db, scope, 1)
    batch = db.start(db.claim("test", 60), 1)
    api = SupportingServices(db)
    executor = SessionExecutor(api, batch)
    async with AsyncExitStack() as stack:
        stack.push_async_callback(api.close)
        profile = AssistantProfile(AssistantContextBuilder())
        host = profile.bind(executor, None, Model(), RunContext(), stack)
        yield {t.name: t for t in host.tools}, executor


async def discover(tools, db, scope, devices):
    task = asyncio.create_task(tools["device_list"].invoke({}))
    answer(db, scope, 2, await outbound(db, "_device/request"), devices)
    assert (await task).success


@pytest.mark.parametrize("cancel", [False, True])
async def test_shielded_device_start_records_one_receipt_even_after_cancellation(tools, db, scope, cancel):
    tools, executor = tools
    await discover(tools, db, scope, directory())
    task = asyncio.create_task(tools["session_start"].invoke(
        {"title": "Report", "deviceName": "办公电脑", "instruction": "work"}))
    request = await outbound(db, "_device/request", 1)
    if cancel:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 2)
    answer(db, scope, 3, request, accepted(request))
    if cancel:
        await asyncio.wait_for(asyncio.gather(*executor.devices.pending), 3)
    else:
        result = await asyncio.wait_for(task, 2)
        assert result.success and result.raw_output["turnId"] == "worker-turn"
    child = executor.store.child(executor.batch.lease, request["params"]["operationId"])
    assert child["turnId"] == "worker-turn"
    assert sum(p.get("params", {}).get("operation") == "session.start" for p in packets(db)) == 1


@pytest.mark.parametrize("count", [1, 2])
@pytest.mark.parametrize("approved", [False, True])
async def test_session_wait_keeps_its_slot_during_permission_and_restores_grant_handler(
    tools, db, scope, count, approved,
):
    tools, executor = tools
    denied = directory()
    denied["devices"][1]["authorization"]["execute"] = False
    await discover(tools, db, scope, denied)
    targets = [dict(deviceName="办公电脑", sessionId="child", turnId=str(n)) for n in range(count)]
    changes = []

    def grant(lease, change):
        assert lease == executor.batch.lease
        changes.append(change)

    async def invoke():
        token = grant_wait.set(grant)
        try:
            result = await tools["session_wait"].invoke({"targets": targets})
            assert grant_wait.get() is grant
            return result
        finally:
            grant_wait.reset(token)

    task = asyncio.create_task(invoke())
    try:
        check = await outbound(db, "_device/request", 1)
        assert check["params"]["operation"] == "list"
        answer(db, scope, 3, check, denied)
        card = await outbound(db, "session/request_permission")
        choice = "grant" if approved else "decline"
        answer(db, scope, 4, card, {"outcome": {"outcome": "selected", "optionId": choice}})
        if approved:
            recheck = await outbound(db, "_device/request", 2)
            assert recheck["params"]["operation"] == "list"
            answer(db, scope, 5, recheck, directory())
            wait = await outbound(db, "_device/request", 3)
            assert wait["params"]["operation"] == "session.wait"
            states = [dict(deviceId="d1", sessionId="child", turnId=str(n), status="running", source="device")
                      for n in range(count)]
            answer(db, scope, 6, wait, {"timedOut": True, "results": [], "states": states})
        result = await asyncio.wait_for(task, 2)
        assert changes == []
        if approved:
            assert result.success and result.raw_output["timedOut"]
            assert len(result.raw_output["states"]) == count
        else:
            assert not result.success and "DEVICE_PERMISSION_DENIED" in result.error
            assert all(p.get("params", {}).get("operation") != "session.wait" for p in packets(db))
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_cancelled_http_tool_releases_the_request_without_retry(tools, monkeypatch):
    tools, executor = tools
    started = asyncio.Event()
    closed = asyncio.Event()

    async def slow(*args, **kwargs):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            closed.set()

    monkeypatch.setattr(executor.backend.http, "post", slow)
    task = asyncio.create_task(tools["schedule_list"].invoke({}))
    await asyncio.wait_for(started.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 2)
    assert closed.is_set()


async def test_transient_http_read_retries_the_same_operation(tools, monkeypatch):
    tools, executor = tools
    api = executor.backend
    api.callback = lambda op: {"schedules": []}
    attempts = []
    post = api.http.post

    async def flaky(*args, **kwargs):
        attempts.append(kwargs["content"])
        if len(attempts) == 1:
            raise httpx.ReadTimeout("transient")
        return await post(*args, **kwargs)

    monkeypatch.setattr(api.http, "post", flaky)
    assert (await asyncio.wait_for(tools["schedule_list"].invoke({}), 2)).success
    assert len(attempts) == 2 and attempts[0] == attempts[1]
