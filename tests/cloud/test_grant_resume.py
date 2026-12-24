"""The human reply and the post-grant directory read have separate deadlines."""
import asyncio

import pytest

from box_agent import device_delegation
from box_agent.cloud.delegation import SessionExecutor
from box_agent.cloud.profile import assistant_tools
from box_agent.cloud.rpc import grant_wait
from test_acp_exchange import packets, send
from test_reverse_acp import SupportingServices, accepted, answer, outbound
from tests.cloud.conftest import directory


@pytest.mark.parametrize("outcome", ["granted", "revoked", "declined", "cancel"])
async def test_timely_card_reply_does_not_spend_its_last_milliseconds_waiting_for_capacity(
        db, scope, monkeypatch, outcome):
    send(db, scope, 1)
    batch = db.start(db.claim("worker", 60), 1)
    api = SupportingServices(db)
    executor = SessionExecutor(api, batch)
    tools = {tool.name: tool for tool in assistant_tools(executor)}
    denied = directory()
    denied["devices"][0]["authorization"]["execute"] = False
    ready, ticket, card_returned = asyncio.Event(), asyncio.Event(), asyncio.Event()
    signals = []

    def notify(lease, change):
        assert lease == batch.lease
        signals.append(change)
        if change < 0:
            ready.set()
            return ticket

    class NearDeadline:
        def __getattr__(self, name):
            return getattr(asyncio, name)

        async def wait_for(self, task, timeout):
            if timeout != 120:
                return await asyncio.wait_for(task, timeout)
            # Leave 30ms of the real card budget after receiving the reply.
            await asyncio.wait_for(ready.wait(), 3)
            try:
                return await asyncio.wait_for(task, .03)
            finally:
                card_returned.set()

    monkeypatch.setattr(device_delegation, "asyncio", NearDeadline())
    token = grant_wait.set(notify)
    task = None
    try:
        listing = asyncio.create_task(tools["device_list"].invoke({}))
        answer(db, scope, 2, await outbound(db, "_device/request"), denied)
        assert (await listing).success
        task = asyncio.create_task(tools["session_start"].invoke(
            {"deviceName": "云沙盒", "title": "Report", "instruction": "work"}))
        answer(db, scope, 3, await outbound(db, "_device/request", 1), denied)
        card = await outbound(db, "session/request_permission")
        choice = "decline" if outcome == "declined" else "grant"
        answer(db, scope, 4, card, {"outcome": {"outcome": "selected", "optionId": choice}})
        await asyncio.wait_for(card_returned.wait(), 3)
        await asyncio.sleep(.06)
        assert signals == [1, -1] and not task.done()
        assert len([p for p in packets(db) if p.get("method") == "_device/request"]) == 2
        if outcome == "cancel":
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 2)
        else:
            ticket.set()
            if outcome != "declined":
                check = await outbound(db, "_device/request", 2)
                assert check["params"]["operation"] == "list"
                answer(db, scope, 5, check, denied if outcome == "revoked" else directory())
            if outcome == "granted":
                start = await outbound(db, "_device/request", 3)
                assert start["params"]["operation"] == "session.start"
                answer(db, scope, 6, start, accepted(start))
            result = await asyncio.wait_for(task, 2)
            if outcome == "granted":
                assert result.success and result.raw_output["turnId"] == "worker-turn"
            else:
                expected = "DEVICE_PERMISSION_DENIED" if outcome == "declined" else "DEVICE_GRANT_NOT_APPLIED"
                assert not result.success and expected in result.error
        assert sum(p.get("params", {}).get("operation") == "session.start"
                   for p in packets(db)) == int(outcome == "granted")
    finally:
        grant_wait.reset(token)
        ticket.set()
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await executor.devices.aclose()
        await api.close()
