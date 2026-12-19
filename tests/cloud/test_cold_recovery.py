"""Use BOX_CLOUD_TEST_MONGO_URI and pytest -s to measure long-session cold opens.

BOX_CLOUD_COLD_EVENTS and BOX_CLOUD_COLD_CONCURRENCY increase the history and
number of independent sessions. Timings exclude seeding and the initial claim.
"""
import os
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import pytest

from box_agent.cloud import database
from box_agent.cloud.database import SessionStore
from test_mongo_log import store as store

_PAGE = 256


def _message(scope, seq):
    return dict(seq=seq, time=seq, type="user/message", surfaceOp="append",
                data={"role": "user", "content": f"{scope.session_id}/{seq}"})


def _seed(db, enqueue, scope, count):
    enqueue(target=scope)
    lease = db.claim("seed", 300)
    assert lease.scope == scope
    batch = db.start(lease, 1)
    sink = SessionStore(db, lease)
    for start in range(0, count, 512):
        sink.commit(start, [_message(scope, i) for i in range(start, min(start + 512, count))])
    db.finish(batch, "completed", {})
    db.release(lease)


def test_long_cold_open_replays_the_original_range_in_bounded_pages(db, enqueue, scope, store, monkeypatch):
    count = int(os.getenv("BOX_CLOUD_COLD_EVENTS", "8193"))
    concurrency = int(os.getenv("BOX_CLOUD_COLD_CONCURRENCY", "1"))
    assert count >= 8193 and concurrency >= 1
    db.mongo = store
    scopes = [replace(scope, session_id=f"cold-{i}") for i in range(concurrency)]
    for target in scopes:
        _seed(db, enqueue, target, count)
    for target in scopes:
        enqueue(target=target)
    leases = [db.claim(f"replacement-{i}", 300) for i in range(concurrency)]
    assert {lease.scope for lease in leases} == set(scopes)
    sources = {lease: SessionStore(db, lease) for lease in leases}
    pages = {lease: [] for lease in leases}
    read = store.read

    def bounded_read(lease, generation, start, end):
        if end - start > _PAGE:
            raise TimeoutError(f"oversized Mongo read [{start}, {end})")
        pages[lease].append((generation, start, end))
        records = read(lease, generation, start, end)
        if len(pages[lease]) == 1:
            # The head moves during the scan. Only the next open may see this tail.
            sources[lease].commit(count, [_message(lease.scope, count)])
        return records

    monkeypatch.setattr(store, "read", bounded_read)

    def print_memory(stage):
        # Process-wide values include pytest, the interpreter and all workers.
        status = Path("/proc/self/status")
        if status.is_file():
            values = [line.split() for line in status.read_text().splitlines()
                      if line.startswith(("VmRSS:", "VmHWM:"))]
            print(stage, {key.rstrip(":") + "_KiB": int(value) for key, value, _ in values})

    def recover(lease):
        source = sources[lease]
        generation = source.generation
        for size in (count, count + 1):
            before = len(pages[lease])
            started = time.perf_counter()
            with closing(source.open()) as log:
                opened = time.perf_counter()
                messages = log.replay().messages
                replayed = time.perf_counter()
                assert log.event_count == len(messages) == size
                assert all(m.content == f"{lease.scope.session_id}/{i}" for i, m in enumerate(messages))
            calls = pages[lease][before:]
            assert calls == [(generation, start, min(start + _PAGE, size)) for start in range(0, size, _PAGE)]
            print(f"{lease.scope.session_id} events={size} pages={len(calls)} "
                  f"open_ms={(opened - started) * 1000:.1f} replay_ms={(replayed - opened) * 1000:.1f}")

    print_memory("after_seed")
    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        list(pool.map(recover, leases))
    print_memory("after_replays")
    for lease in leases:
        db.release(lease)


def test_generation_switch_during_cold_open_rejects_the_partial_history(db, enqueue, scope, store, monkeypatch):
    db.mongo = store
    enqueue()
    lease = db.claim("reader", 60)
    source = SessionStore(db, lease)
    events = [_message(scope, i) for i in range(_PAGE + 2)]
    source.commit(0, events)
    read = store.read
    calls = []

    def switch_generation(lease, generation, start, end):
        calls.append((generation, start, end))
        page = read(lease, generation, start, end)
        if start == 0:
            store.replace(lease, generation, len(events), events[:-1])
        return page

    monkeypatch.setattr(store, "read", switch_generation)
    with pytest.raises(OSError, match="invalid read boundary"):
        source.open()
    assert calls == [(source.generation, 0, _PAGE), (source.generation, _PAGE, len(events))]
    db.release(lease)


def test_cold_open_times_out_across_individually_fast_pages(db, enqueue, scope, store):
    db.mongo = store
    db.cold_read_seconds = 10
    enqueue()
    lease = db.claim("reader", 60)
    source = SessionStore(db, lease)
    source.commit(0, [_message(scope, i) for i in range(2 * _PAGE + 1)])
    # A local clock leaves PyMongo and the server's own lease timers untouched.
    with patch.object(database, "time", wraps=time) as clock, patch.object(store, "read", wraps=store.read) as pages:
        clock.monotonic.side_effect = [0, 6, 12]
        with pytest.raises(TimeoutError, match="total budget"):
            source.open()
        assert pages.call_count == 2
    db.release(lease)
