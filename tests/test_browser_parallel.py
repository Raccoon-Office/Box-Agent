"""Exercise browser execution isolation independently of model and UI policy."""

import asyncio
from unittest.mock import AsyncMock

import pytest

from box_agent.browser_host import capabilities, model, server
from tests.test_browser_host_execution import browser, invoke, params, prepare


def model_request(data):
    return {**data, "messages": [{"role": "user", "content": "test"}]}


@pytest.mark.asyncio
async def test_stalled_session_does_not_block_a_second_session_or_share_cancellation(browser, monkeypatch):
    host, client = browser
    a = params(host, "one", "same-id")
    b = params(host, "two", "same-id")
    started, closed = asyncio.Event(), asyncio.Event()

    async def generate(*args, session_id, **kwargs):
        if session_id == "one":
            try:
                yield {"type": "text", "delta": "partial"}
                started.set()
                await asyncio.Event().wait()
            finally:
                closed.set()
        else:
            yield {"type": "text", "delta": session_id}

    monkeypatch.setattr(server, "generate", generate)
    await prepare(client, a)
    task = asyncio.create_task(client.post("/api/model/stream", json=model_request(a)))
    try:
        await asyncio.wait_for(started.wait(), 3)
        await prepare(client, b)
        for endpoint in ("finish", "release", "prepare", "choose"):
            reply = await client.post("/api/" + endpoint, json={**a, "turnId": "other"})
            assert reply.status_code == 409
        assert (await client.post("/api/cancel", json={"turnId": "same-id"})).status_code == 409
        assert not task.done()
        second = await client.post("/api/model/stream", json=model_request(b))
        assert second.json()["delta"] == "two"
        assert (await client.post("/api/cancel", json=a)).status_code == 200
        assert (await asyncio.wait_for(task, 3)).json()["delta"] == "partial"
        assert closed.is_set()
        assert (await client.post("/api/model/stream", json=model_request(a))).status_code == 409
        assert (await client.post("/api/finish", json=a)).status_code == 200
        (host.root / "b.txt").write_text("isolated")
        result, = await invoke(client, b, "read_file", path="b.txt")
        assert "isolated" in result["result"]["content"]
        assert (await client.post("/api/finish", json=b)).status_code == 200
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_prepare_fences_only_its_session_and_shares_one_capability_discovery(browser, monkeypatch):
    host, client = browser
    entered, proceed = asyncio.Event(), asyncio.Event()
    a = params(host)
    b = params(host, "two", "second")
    discover = AsyncMock(wraps=capabilities.prepare_capabilities)
    monkeypatch.setattr(capabilities, "prepare_capabilities", discover)

    async def select(auth, fallback, data):
        if data["sessionId"] == "one":
            entered.set()
            await proceed.wait()
        return {"model": "qa"}

    monkeypatch.setattr(model, "validate_selection", select)
    first = asyncio.create_task(prepare(client, a))
    try:
        await asyncio.wait_for(entered.wait(), 3)
        assert (await client.post("/api/choose", json={})).status_code == 409
        assert (await client.post("/api/prepare", json={**a, "turnId": "new"})).status_code == 409
        await prepare(client, b)
    finally:
        proceed.set()
        await asyncio.wait_for(first, 5)
    discover.assert_awaited_once()
    assert host.executor.resolve(a).session is not host.executor.resolve(b).session
    assert (await client.post("/api/release", json=a)).status_code == 200
    assert host.executor.resolve(b).turn_id == "second"


@pytest.mark.asyncio
async def test_disconnected_stream_can_be_reclaimed_without_late_finish_closing_replacement(browser, monkeypatch):
    host, client = browser
    old = params(host)
    new = params(host, turn="replacement")
    closed = asyncio.Event()

    async def generate(*args, **kwargs):
        try:
            yield {"type": "text", "delta": "partial"}
        finally:
            closed.set()

    monkeypatch.setattr(server, "generate", generate)
    await prepare(client, old)
    previous = host.executor.resolve(old)
    response = await host.api("/api/model/stream", model_request(old))
    await anext(response.body_iterator)
    await response.body_iterator.aclose()
    assert closed.is_set() and not host.running
    close = AsyncMock(wraps=previous.close)
    monkeypatch.setattr(previous, "close", close)
    await prepare(client, new)
    close.assert_awaited_once()
    assert (await client.post("/api/prepare", json=old)).status_code == 409
    for endpoint in ("finish", "cancel"):
        assert (await client.post("/api/" + endpoint, json=old)).status_code == 200
    assert (await client.post("/api/model/stream", json=model_request(old))).status_code == 409
    assert (await client.post("/api/model/stream", json=model_request(new))).json()["delta"] == "partial"


@pytest.mark.asyncio
async def test_workspace_switch_releases_idle_sessions_and_fences_pending_responses(browser, monkeypatch):
    host, client = browser
    a, b = params(host), params(host, "other")
    await asyncio.gather(prepare(client, a), prepare(client, b))
    old = await host.api("/api/model/stream", model_request(a))
    new = host.root.parent / "another"
    new.mkdir()
    monkeypatch.setattr(server, "pick_folder", AsyncMock(return_value=str(new)))
    assert (await client.post("/api/choose", json={})).json()["workspace"] == str(new)
    assert not host.executor.sessions and not host.executor.prepared
    assert '"error"' in await anext(old.body_iterator)
    await old.body_iterator.aclose()
    for data in (a, b):
        assert (await client.post("/api/model/stream", json=model_request(data))).status_code == 409
    await prepare(client, params(host, turn="new"))
