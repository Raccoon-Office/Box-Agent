"""A stale provider read can close concurrently without releasing the retry's session slot."""
import asyncio
from contextlib import aclosing
from dataclasses import replace

import pytest

from box_agent.cloud.context import ContextClient, RunContext
from box_agent.kernel import stream_controller
from box_agent.schema import StreamEvent
from test_wait_capacity import scheduler, until


@pytest.mark.asyncio
async def test_retry_keeps_its_slot_while_the_old_read_closes(
        db, scope, enqueue, monkeypatch):
    peer = replace(scope, user_id="peer", session_id="peer")
    reading, closing, retire = (asyncio.Event() for _ in range(3))
    occupied, release_peer, finish = (asyncio.Event() for _ in range(3))
    now = 0.0
    monkeypatch.setattr(stream_controller, "perf_counter", lambda: now)
    retained, results = [], []

    class Provider:
        calls = 0

        async def generate_stream(self, *, messages):
            self.calls += 1
            if self.calls == 1:
                yield StreamEvent(type="text", delta="A")
                reading.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    closing.set()
                    await retire.wait()
            yield StreamEvent(type="text", delta="B")
            await finish.wait()
            yield StreamEvent(type="finish", finish_reason="stop")

    provider = Provider()
    client = ContextClient(provider, RunContext())

    async def process(batch):
        if batch.lease.scope == peer:
            occupied.set()
            await release_peer.wait()
        else:
            async with aclosing(stream_controller.stream_with_activity(
                client.generate_stream(messages=[]), stale_seconds=10, activity_interval_seconds=.01,
                retain_cleanup=retained.append, cleanup_grace_seconds=.001,
            )) as events:
                async for event in events:
                    if event.type != "activity":
                        results.append(event.finish_reason or event.delta)
            async for event in client.generate_stream(messages=[]):
                results.append(event.finish_reason or event.delta)
        db.finish(batch, "completed", {})

    enqueue()
    async with scheduler(db, monkeypatch, process, scope) as worker:
        try:
            await until(lambda: reading.is_set() and results == ["A"])
            enqueue(target=peer)
            worker.offer(peer.key)
            now = 11.0
            await until(lambda: closing.is_set() and results[-1] == "B")
            assert not retained[0].done()
            assert results == ["A", "provider_stale", "B"]
            assert provider.calls == 2 and worker.free == 0
            assert not occupied.is_set()

            # Cleanup belongs to the first read, not to the session.
            retire.set()
            await asyncio.wait_for(asyncio.gather(*retained), 2)
            with pytest.raises(asyncio.TimeoutError):
                await asyncio.wait_for(occupied.wait(), .15)
            assert worker.free == 0 and not finish.is_set()
            finish.set()
            await until(occupied.is_set)
            assert results == ["A", "provider_stale", "B", "stop"]
            assert provider.calls == 2
        finally:
            retire.set()
            release_peer.set()
            finish.set()
