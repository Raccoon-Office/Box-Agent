"""A retained provider read cannot hand its old foreground loan to a retry."""
import asyncio
from contextlib import aclosing
from dataclasses import replace

import pytest

from box_agent.cloud import remote_io
from box_agent.cloud.context import ContextClient, RunContext
from box_agent.kernel import stream_controller
from box_agent.schema import StreamEvent
from test_wait_capacity import scheduler, until


@pytest.mark.asyncio
async def test_retry_waits_for_peer_even_when_stale_read_is_still_closing(
        db, scope, enqueue, monkeypatch):
    peer = replace(scope, session_id="peer")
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
    async with scheduler(db, monkeypatch, process) as worker:
        try:
            await until(lambda: reading.is_set() and worker.stats["waiting_model"] == 1)
            enqueue(target=peer)
            worker.offer(peer.key)
            await until(occupied.is_set)
            now = 11.0  # Expire only after the peer owns the sole foreground slot.
            await until(lambda: closing.is_set() and (worker.stats["resuming"] or provider.calls > 1))
            assert not retained[0].done()
            assert results == ["A", "provider_stale"]
            assert provider.calls == 1 and worker.stats["resuming"] == 1

            release_peer.set()
            await until(lambda: results[-1] == "B")
            # A second slow read must not lend again while the first is draining.
            await asyncio.sleep(remote_io._DELAY * 2)
            assert worker.stats["model_yields"] == 1 and worker.free == 0
            assert provider.calls == 2 and worker.stats["resumed"] == 1

            # The old read now returns its loan while the retry owns the slot.
            retire.set()
            await asyncio.wait_for(asyncio.gather(*retained), 2)
            assert worker.free == 0 and not worker._waiting and not worker._resuming
            assert worker.stats["resumed"] == 1
            finish.set()
            await until(lambda: results[-1] == "stop")
            assert results == ["A", "provider_stale", "B", "stop"]
        finally:
            retire.set()
            release_peer.set()
            finish.set()
