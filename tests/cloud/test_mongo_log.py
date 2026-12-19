"""Set BOX_CLOUD_TEST_MONGO_URI to a test replica set to run the integration tests."""
import os
import time
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest

from box_agent.cloud import mongo_log
from box_agent.cloud.contracts import Lease, encode
from box_agent.cloud.mongo_log import InvalidLogHead, MongoLog


def _event(seq, text="你好"):
    return dict(seq=seq, time=123, type="user/message", data={"content": text}, surfaceOp="append")


def test_split_utf8_and_detect_missing_reordered_or_corrupt_chunks(monkeypatch):
    monkeypatch.setattr(mongo_log, "_PART_BYTES", 7)
    events = [_event(4, "世界" * 10), _event(5)]
    parts, _ = mongo_log._pack("sid", 3, 4, events, replacing=False)
    assert all(0 < len(p["body"]) <= 7 for p in parts)
    assert mongo_log._unpack(parts, 4, 6) == events
    for broken in (parts[:-1], parts[1:], [parts[1], parts[0], *parts[2:]],
                   [dict(parts[0], body=b"broken"), *parts[1:]]):
        with pytest.raises(OSError):
            mongo_log._unpack(broken, 4, 6)


@pytest.mark.parametrize("changes", [
    {"seq": 1}, {"time": "bad"}, {"type": "unknown"}, {"data": {"n": float("nan")}},
])
def test_malformed_append_raises_storage_error_before_io(scope, changes):
    store = MongoLog.__new__(MongoLog)
    with pytest.raises(OSError) as error:
        store.append(Lease(scope, "worker", 1), 1, 0, [dict(_event(0), **changes)])
    assert error.value.__cause__ is None or isinstance(error.value.__cause__, ValueError)


@pytest.fixture(scope="module")
def store():
    uri = os.getenv("BOX_CLOUD_TEST_MONGO_URI")
    if not uri:
        pytest.skip("BOX_CLOUD_TEST_MONGO_URI is not configured")
    name = "box_log_test_" + uuid4().hex
    log = MongoLog(uri, name)
    try:
        yield log
    finally:
        try:
            log._client.drop_database(name)
        finally:
            log.close()


@pytest.fixture
def lease(scope):
    return Lease(scope, "worker", 1)


def test_new_head_and_first_grant_share_one_majority_write(store, lease, monkeypatch):
    from unittest.mock import Mock

    heads = store._heads
    claim = Mock(wraps=heads.find_one_and_update)
    init = Mock(wraps=heads.update_one)
    monkeypatch.setattr(heads, "find_one_and_update", claim)
    monkeypatch.setattr(heads, "update_one", init)
    assert store.claim(lease, 30, create=True) == (1, 0)
    assert heads.write_concern.document["w"] == "majority"
    init.assert_not_called()
    claim.assert_called_once()
    assert claim.call_args.kwargs["upsert"]
    stored = heads.find_one({"_id": lease.key})
    assert (stored["owner"], stored["epoch"]) == (lease.worker, lease.epoch)


def test_create_after_server_deadline_leaves_only_unclaimed_placeholder(store, lease, monkeypatch):
    # A new primary can already be past the expiry sampled on the old one.
    old_time = store._primary_time() - timedelta(minutes=1)
    with monkeypatch.context() as patch:
        patch.setattr(store, "_primary_time", lambda: old_time)
        with pytest.raises(OSError, match="expired"):
            store.claim(lease, 30, create=True)
    assert store._heads.find_one({"_id": lease.key}) == {
        "_id": lease.key, "version": mongo_log.SESSION_LOG_VERSION, "generation": 1, "size": 0, "epoch": 0,
    }
    with pytest.raises(OSError):
        store.append(lease, 1, 0, [_event(0)])
    assert store.claim(lease, 30, create=True) == (1, 0)


@pytest.mark.parametrize("missing", ["version", "generation", "size", "epoch"])
def test_create_never_initializes_a_partial_header(store, lease, missing):
    damaged = {"_id": lease.key, "version": mongo_log.SESSION_LOG_VERSION, "generation": 1, "size": 0, "epoch": 0}
    del damaged[missing]
    store._heads.insert_one(damaged)
    with pytest.raises(OSError):
        store.claim(lease, 30, create=True)
    assert store._heads.find_one({"_id": lease.key}) == damaged


def test_same_epoch_retry_keeps_expiry_unless_budget_shrinks(store, lease, monkeypatch):
    assert store.claim(lease, 30, create=True) == (1, 0)
    query = {"_id": lease.key}
    first = store._heads.find_one(query)["expires"]
    local_end = store._active_until(lease)
    sampled = store._primary_time() - timedelta(milliseconds=50)
    with monkeypatch.context() as patch:
        patch.setattr(store, "_primary_time", lambda: sampled)
        assert store.claim(lease, 60, create=True) == (1, 0)
    assert store._heads.find_one(query)["expires"] == first
    assert store._active_until(lease) <= local_end
    tighter = time.monotonic() + 2
    assert store.claim(lease, 60, deadline=tighter) == (1, 0)
    assert store._heads.find_one(query)["expires"] < first
    assert store._active_until(lease) <= tighter


def test_create_collision_preserves_committed_prefix_and_fences_previous_owner(store, lease):
    g, _ = store.claim(lease, 30, create=True)
    store.append(lease, g, 0, [_event(0)])
    successor = replace(lease, epoch=2, worker="next")
    assert store.claim(successor, 30, create=True) == (g, 1)
    with pytest.raises(OSError):
        store.claim(lease, 30, create=True)
    assert store.read(successor, g, 0, 1) == [_event(0)]


def test_lease_takeover_expiry_release_and_late_writes(store, lease):
    store.ping()
    with pytest.raises(InvalidLogHead, match="missing log"):
        store.claim(lease, 30)
    g, size = store.claim(lease, 30, create=True)
    assert size == 0 and store.read(lease, g, 0, 0) == []
    assert store.claim(lease, 30) == (g, 0)
    store.renew(lease, 30)
    with pytest.raises(OSError):
        store.claim(replace(lease, worker="rival"), 30, create=True)
    store.append(lease, g, 0, [_event(0)])
    successor = replace(lease, epoch=2, worker="next")
    assert store.claim(successor, 30) == (g, 1)
    for op in (lambda: store.claim(lease, 30, create=True), lambda: store.renew(lease, 30),
               lambda: store.release(lease), lambda: store.append(lease, g, 0, [_event(0)]),
               lambda: store.append(lease, g, 1, [_event(1)]), lambda: store.read(lease, g, 0, 1)):
        with pytest.raises(OSError):
            op()
    assert store.read(successor, g, 0, 1) == [_event(0)]
    store.release(successor)
    store.release(successor)
    with pytest.raises(OSError):
        store.renew(successor, 30)
    with pytest.raises(OSError):
        store.claim(successor, 30)
    third = replace(successor, epoch=3)
    assert store.claim(third, 30) == (g, 1)
    store._heads.update_one({"_id": lease.key}, {"$set": {"expires": datetime(2000, 1, 1, tzinfo=timezone.utc)}})
    with pytest.raises(OSError):
        store.renew(third, 30)
    with pytest.raises(OSError):
        store.claim(third, 30, create=True)
    with pytest.raises(OSError):
        store.append(third, g, 1, [_event(1)])


def test_exact_replay_and_read_range_keep_tenants_separate(store, lease):
    g, _ = store.claim(lease, 30, create=True)
    other = replace(lease, scope=replace(lease.scope, tenant_id="other-" + uuid4().hex))
    with pytest.raises(OSError):
        store.read(other, g, 0, 0)
    store.claim(other, 30, create=True)
    store.append(other, g, 0, [_event(0, "other")])
    events = [_event(0), dict(_event(1), type="future/event", ignorable=True), _event(2)]
    store.append(lease, g, 0, events)
    store.append(lease, g, 0, events)
    assert store.claim(lease, 30) == (g, 3)
    assert store.read(lease, g, 1, 3) == events[1:]
    assert store.read(other, g, 0, 1) == [_event(0, "other")]
    for start, batch in ((0, [_event(0, "changed"), *events[1:]]), (1, events[1:]), (4, [_event(4)])):
        with pytest.raises(OSError):
            store.append(lease, g, start, batch)
    for start, end in ((-1, 1), (0, 4), (3, 2)):
        with pytest.raises(OSError):
            store.read(lease, g, start, end)
    assert store.read(lease, g, 0, 3) == events


def test_event_larger_than_a_bson_document_round_trips(store, lease):
    g, _ = store.claim(lease, 60, create=True)
    events = [_event(0, "x" * (16 * 1024 * 1024)), _event(1)]
    store.append(lease, g, 0, events)
    assert store.read(lease, g, 0, 2) == events


def test_replace_publishes_once_and_fences_old_generation(store, lease, monkeypatch):
    g, _ = store.claim(lease, 30, create=True)
    initial = [_event(i) for i in range(3)]
    store.append(lease, g, 0, initial)
    compact = [_event(0, "summary")]
    for size, batch in ((2, compact), (3, []), (3, initial), (3, [_event(1)])):
        with pytest.raises(OSError):
            store.replace(lease, g, size, batch)
    with monkeypatch.context() as limits:
        limits.setattr(mongo_log, "_REPLACE_BYTES", 1)
        with pytest.raises(OSError):
            store.replace(lease, g, 3, compact)
    assert store.read(lease, g, 0, 3) == initial
    new = store.replace(lease, g, 3, compact)
    assert new == g + 1 == store.replace(lease, g, 3, compact)
    assert store.claim(lease, 30) == (new, 1)
    with pytest.raises(OSError):
        store.replace(lease, g, 3, [_event(0, "different")])
    with pytest.raises(OSError):
        store.read(lease, g, 0, 1)
    with pytest.raises(OSError):
        store.append(lease, g, 1, [_event(1)])
    store.append(lease, new, 1, [_event(1)])
    assert store.read(lease, new, 0, 2) == [*compact, _event(1)]
    assert store._parts.count_documents({"sid": lease.key, "generation": g}) == 3


@pytest.mark.parametrize("replacing", [False, True])
def test_takeover_during_upload_prevents_publication_and_orphan_chunks(store, lease, monkeypatch, replacing):
    # Exercise the two-command upload window on the fallback path. MongoDB
    # 8 small appends put both operations into a single command.
    g, _ = store.claim(lease, 30, create=True)
    initial = [_event(0), _event(1)]
    store.append(lease, g, 0, initial)
    successor = replace(lease, epoch=2)
    monkeypatch.setattr(store, "_bulk_supported", False)
    insert = store._parts.insert_many
    claimed = []

    def take_over(*args, **kwargs):
        result = insert(*args, **kwargs)
        claimed.append(store.claim(successor, 30))
        return result

    monkeypatch.setattr(store._parts, "insert_many", take_over)
    with pytest.raises(OSError):
        if replacing:
            store.replace(lease, g, 2, [_event(0)])
        else:
            store.append(lease, g, 2, [_event(2)])
    assert claimed == [(g, 2)]
    assert store.read(successor, g, 0, 2) == initial
    assert store._parts.count_documents({"sid": lease.key}) == 2
    assert not store.has_retired(successor)


def test_expiry_during_upload_aborts_even_without_a_successor(store, lease, monkeypatch):
    g, _ = store.claim(lease, 1, create=True)
    insert = store._parts.insert_many
    uploaded = []

    def delay(*args, **kwargs):
        result = insert(*args, **kwargs)
        uploaded.append(True)
        time.sleep(1.05)
        return result

    monkeypatch.setattr(store._parts, "insert_many", delay)
    with pytest.raises(OSError, match="before commit"):
        store.append(lease, g, 0, [_event(0)])
    assert uploaded == [True]
    assert store.claim(replace(lease, epoch=2), 30) == (g, 0)
    assert store._parts.count_documents({"sid": lease.key}) == 0


def test_lost_commit_reply_replays_without_duplicating_chunks(store, lease, monkeypatch):
    from pymongo.errors import PyMongoError

    g, _ = store.claim(lease, 30, create=True)
    with store._client.start_session() as session:
        session_class = type(session)
    commit = session_class.commit_transaction
    lost = []

    def lose_first_reply(self):
        result = commit(self)
        if not lost:
            lost.append(True)
            raise PyMongoError("lost reply", error_labels=["UnknownTransactionCommitResult"])
        return result

    monkeypatch.setattr(session_class, "commit_transaction", lose_first_reply)
    store.append(lease, g, 0, [_event(0)])
    assert lost == [True]
    assert store.claim(lease, 30) == (g, 1)
    assert store.read(lease, g, 0, 1) == [_event(0)]
    assert store._parts.count_documents({"sid": lease.key}) == 1


def test_incompatible_header_cannot_be_overwritten_or_recreated(store, lease):
    g, _ = store.claim(lease, 30, create=True)
    store._heads.update_one({"_id": lease.key}, {"$set": {"version": -1}})
    with pytest.raises(InvalidLogHead, match="version"):
        store.claim(replace(lease, epoch=2), 30, create=True)
    with pytest.raises(OSError):
        store.append(lease, g, 0, [_event(0)])
    with pytest.raises(OSError):
        store.read(lease, g, 0, 0)


def test_can_replace_checks_record_count_and_encoded_utf8_bytes_without_storage():
    assert not MongoLog.can_replace([])
    assert not MongoLog.can_replace([_event(1)])
    assert not MongoLog.can_replace([_event(0, float("nan"))])
    events = [_event(i) for i in range(4096)]
    assert MongoLog.can_replace(events)
    assert not MongoLog.can_replace([*events, _event(4096)])

    remaining = 8 * 1024 * 1024 - len(encode(_event(0, "")).encode())
    text = "云" * (remaining // 3) + "x" * (remaining % 3)
    assert MongoLog.can_replace([_event(0, text)])
    assert not MongoLog.can_replace([_event(0, text + "x")])


def test_collect_respects_grace_and_resumes_after_partial_batch_and_takeover(store, lease, monkeypatch):
    monkeypatch.setattr(mongo_log, "_COLLECT_CHUNKS", 2)
    other = replace(lease, scope=replace(lease.scope, tenant_id=uuid4().hex))
    initial = [_event(i) for i in range(5)]
    compact = [_event(0, "summary"), _event(1)]
    for writer in (lease, other):
        g, _ = store.claim(writer, 30, create=True)
        assert not store.has_retired(writer)
        assert not store.collect_due(writer, 0)
        assert store.collect(writer, 0) == 0
        store.append(writer, g, 0, initial)
        new = store.replace(writer, g, 5, compact)
        assert store.has_retired(writer)
        assert not store.collect_due(writer, 3600)
        assert store.collect_due(writer, 0)
        assert store.collect(writer, 3600) == 0

    sid = {"_id": lease.key}
    old = {"sid": lease.key, "generation": g}
    assert store._parts.count_documents(old) == 5
    old_date = datetime(2000, 1, 1, tzinfo=timezone.utc)
    store._heads.update_one(sid, {"$set": {"retired.at": old_date}})
    # A replay of the replacement must not restart the grace period.
    assert store.replace(lease, g, 5, compact) == new
    assert store.collect_due(lease, 3600)
    assert store._parts.count_documents(old) == 5
    assert store.collect(lease, 3600) == 2
    assert store._parts.count_documents(old) == 3
    assert store.has_retired(lease)
    with pytest.raises(OSError, match="pending collection"):
        store.replace(lease, new, 2, [_event(0)])
    store.append(lease, new, 2, [_event(2)])
    successor = replace(lease, epoch=2)
    assert store.claim(successor, 30) == (new, 3)
    with pytest.raises(OSError):
        store.has_retired(lease)
    with pytest.raises(OSError):
        store.collect_due(lease, 0)
    assert store.collect_due(successor, 3600)
    with pytest.raises(OSError):
        store.collect(lease, 0)
    assert store.collect(successor, 3600) == 2
    assert store.has_retired(successor)
    assert store.collect(successor, 3600) == 1
    assert not store.has_retired(successor)
    assert store.collect(successor, 0) == 0
    assert store._parts.count_documents(old) == 0
    assert store.read(successor, new, 0, 3) == [*compact, _event(2)]
    assert store.read(other, new, 0, 2) == compact
    assert store._parts.count_documents({"sid": other.key, "generation": g}) == 5
    assert store.replace(successor, new, 3, compact) == new + 1
    assert store.has_retired(successor)


def test_takeover_after_delete_rolls_back_chunks_and_retirement_marker(store, lease, monkeypatch):
    g, _ = store.claim(lease, 30, create=True)
    store.append(lease, g, 0, [_event(0), _event(1)])
    new = store.replace(lease, g, 2, [_event(0)])
    successor = replace(lease, epoch=2)
    delete = store._parts.delete_many
    claimed = []

    def take_over(*args, **kwargs):
        result = delete(*args, **kwargs)
        claimed.append(store.claim(successor, 30))
        return result

    with monkeypatch.context() as patch:
        patch.setattr(store._parts, "delete_many", take_over)
        with pytest.raises(OSError):
            store.collect(lease, 0)
    assert claimed == [(new, 1)]
    assert store._parts.count_documents({"sid": lease.key, "generation": g}) == 2
    assert store.has_retired(successor)
    assert store.collect(successor, 0) == 2
    assert not store.has_retired(successor)
    assert store.read(successor, new, 0, 1) == [_event(0)]


def test_collect_rejects_invalid_grace_or_marker_pointing_to_live_generation(store, lease):
    g, _ = store.claim(lease, 30, create=True)
    store.append(lease, g, 0, [_event(0), _event(1)])
    new = store.replace(lease, g, 2, [_event(0)])
    for grace in (-1, True, 0.5):
        with pytest.raises(OSError):
            store.collect(lease, grace)
    store._heads.update_one({"_id": lease.key}, {"$set": {"retired.generation": new}})
    with pytest.raises(OSError, match="invalid retired"):
        store.collect_due(lease, 0)
    with pytest.raises(OSError, match="invalid retired"):
        store.collect(lease, 0)
    assert store._parts.count_documents({"sid": lease.key}) == 3
    assert store.read(lease, new, 0, 1) == [_event(0)]


def test_collect_limits_total_bytes_as_well_as_chunk_count(store, lease, monkeypatch):
    g, _ = store.claim(lease, 30, create=True)
    events = [_event(i, "云" * 100) for i in range(3)]
    store.append(lease, g, 0, events)
    new = store.replace(lease, g, 3, [_event(0)])
    monkeypatch.setattr(mongo_log, "_COLLECT_BYTES", len(encode(events[0]).encode()))
    for left in (2, 1, 0):
        assert store.collect(lease, 0) == 1
        assert store.has_retired(lease) is bool(left)
        assert store._parts.count_documents({"sid": lease.key, "generation": g}) == left
    assert store.read(lease, new, 0, 1) == [_event(0)]


def test_fresh_append_uses_only_final_head_guard_and_replay_checks_committed_digest(store, lease, monkeypatch):
    g, _ = store.claim(lease, 30, create=True)
    find = store._heads.find_one
    reads = []

    def count(*args, **kwargs):
        reads.append(True)
        return find(*args, **kwargs)

    events = [_event(0), _event(1)]
    monkeypatch.setattr(store._heads, "find_one", count)
    store.append(lease, g, 0, events)
    assert not reads
    store.append(lease, g, 0, events)
    assert reads == [True]
    with pytest.raises(OSError):
        store.append(lease, g, 0, [_event(0), _event(1, "conflict")])
    assert store.read(lease, g, 0, 2) == events


def test_failed_final_guard_leaves_no_chunks_for_unclaimed_or_stale_positions(store, lease):
    with pytest.raises(OSError):
        store.append(lease, 1, 0, [_event(0)])
    g, _ = store.claim(lease, 30, create=True)
    for writer, generation, start in ((lease, g + 1, 0), (lease, g, 2), (replace(lease, worker="wrong"), g, 0)):
        with pytest.raises(OSError):
            store.append(writer, generation, start, [_event(start)])
    assert store._parts.count_documents({"sid": lease.key}) == 0
    assert store.claim(lease, 30) == (g, 0)
    store.append(lease, g, 0, [_event(0)])
    assert store.read(lease, g, 0, 1) == [_event(0)]


@pytest.mark.parametrize("renew", [False, True])
def test_delayed_lease_rpc_cannot_extend_past_scheduler_deadline(store, lease, monkeypatch, renew):
    # Cover a pause before entering the driver, a delayed clock response and
    # a second delay before the conditional write reaches the primary.
    if renew:
        store.claim(lease, 15, create=True)
    clock = store._primary_time
    method = "update_one" if renew else "find_one_and_update"
    write = getattr(store._heads, method)

    def delayed_clock():
        result = clock()
        time.sleep(0.08)
        return result

    def delayed_write(*args, **kwargs):
        time.sleep(0.08)
        return write(*args, **kwargs)

    deadline = time.monotonic() + 0.7
    time.sleep(0.08)
    with monkeypatch.context() as patch:
        patch.setattr(store, "_primary_time", delayed_clock)
        patch.setattr(store._heads, method, delayed_write)
        if renew:
            store.renew(lease, 0.7, deadline=deadline)
        else:
            assert store.claim(lease, 0.7, create=True, deadline=deadline) == (1, 0)
    store.append(lease, 1, 0, [_event(0)])
    time.sleep(max(0, deadline - time.monotonic()) + 0.025)
    # The next PG epoch may already be reserved but not yet bound in Mongo.
    with pytest.raises(OSError):
        store.append(lease, 1, 1, [_event(1)])
    with pytest.raises(OSError):
        store.renew(lease, 30)
    assert store.claim(replace(lease, epoch=2), 30) == (1, 1)


def test_expired_grant_and_delayed_renewal_response_are_not_accepted(store, lease, monkeypatch):
    with pytest.raises(OSError):
        store.claim(lease, 30, create=True, deadline=time.monotonic() - 1)
    assert not store._heads.find_one({"_id": lease.key})
    store.claim(lease, 3, create=True)
    query = {"_id": lease.key}
    previous = store._heads.find_one(query)["expires"]
    store.renew(lease, 30)
    renewed = store._heads.find_one(query)["expires"]
    assert renewed > previous
    assert store.claim(lease, 60) == (1, 0)
    assert store._heads.find_one(query)["expires"] == renewed
    write = store._heads.update_one

    def delayed_reply(*args, **kwargs):
        result = write(*args, **kwargs)
        time.sleep(0.35)
        return result

    with monkeypatch.context() as patch:
        patch.setattr(store._heads, "update_one", delayed_reply)
        with pytest.raises(OSError, match="expired"):
            store.renew(lease, 0.25)
    with pytest.raises(OSError):
        store.append(lease, 1, 0, [_event(0)])


@pytest.mark.parametrize("pause", ["cas_reply", "commit_dispatch"])
def test_expiry_after_head_write_aborts_transaction_before_commit(store, lease, monkeypatch, pause):
    with store._client.start_session() as session:
        session_class = type(session)
    # Even if Mongo believes the lease is valid for two more seconds,
    # dispatch must use the earlier monotonic deadline.
    clock = store._primary_time
    with monkeypatch.context() as skew:
        skew.setattr(store, "_primary_time", lambda: clock() + timedelta(seconds=2))
        g, _ = store.claim(lease, 0.45, create=True)
    owner, method = ((store._heads, "find_one_and_update") if pause == "cas_reply"
                     else (session_class, "commit_transaction"))
    original = getattr(owner, method)
    delayed = []

    def pause_once(*args, **kwargs):
        if not delayed:
            delayed.append(True)
            if pause == "cas_reply":
                result = original(*args, **kwargs)
                time.sleep(0.55)
                return result
            time.sleep(0.55)
        return original(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(owner, method, pause_once)
        with pytest.raises(OSError):
            store.append(lease, g, 0, [_event(0)])
    assert delayed == [True]
    assert store.claim(replace(lease, epoch=2), 30) == (g, 0)
    assert store._parts.count_documents({"sid": lease.key}) == 0


def test_direct_claim_cannot_revive_a_reaped_grant_using_server_clock(store, lease, monkeypatch):
    clock = store._primary_time
    with monkeypatch.context() as skew:
        skew.setattr(store, "_primary_time", lambda: clock() + timedelta(seconds=5))
        g, _ = store.claim(lease, 0.15, create=True)
    time.sleep(0.2)
    assert store._heads.find_one({"_id": lease.key})["expires"] > clock()
    with pytest.raises(OSError):
        store.claim(lease, 30)
    store._sweep_at = 0
    other = replace(lease, scope=replace(lease.scope, session_id="next"))
    store.claim(other, 30, create=True)
    assert lease not in store._deadlines
    with pytest.raises(OSError):
        store.claim(lease, 30)
    with pytest.raises(OSError):
        store.append(lease, g, 0, [_event(0)])
    store.release(other)
    assert other not in store._deadlines


def test_failed_head_recheck_and_stale_epoch_do_not_trigger_quarantine(store, lease, monkeypatch):
    from pymongo.errors import AutoReconnect

    successor = replace(lease, epoch=2)
    store.claim(successor, 30, create=True)
    with pytest.raises(OSError, match="stale") as stale:
        store.claim(lease, 30)
    assert not isinstance(stale.value, InvalidLogHead)

    def disconnect(*args, **kwargs):
        raise AutoReconnect("simulated interruption")

    with monkeypatch.context() as patch:
        patch.setattr(store._heads, "find_one", disconnect)
        with pytest.raises(OSError) as unavailable:
            store.claim(lease, 30)
        assert not isinstance(unavailable.value, InvalidLogHead)
        assert isinstance(unavailable.value.__cause__, AutoReconnect)
    assert store.claim(successor, 30) == (1, 0)


def test_ambiguous_direct_claim_only_allows_confirmation_within_original_budget(store, lease, monkeypatch):
    grant = store._heads.find_one_and_update

    def lose_ack(*args, **kwargs):
        grant(*args, **kwargs)
        raise TimeoutError("claim response lost")

    with monkeypatch.context() as patch:
        patch.setattr(store._heads, "find_one_and_update", lose_ack)
        with pytest.raises(TimeoutError):
            store.claim(lease, 5, create=True)
    with pytest.raises(OSError):
        store.append(lease, 1, 0, [_event(0)])
    expiry = store._heads.find_one({"_id": lease.key})["expires"]
    assert store.claim(lease, 30, create=True) == (1, 0)
    assert store._heads.find_one({"_id": lease.key})["expires"] <= expiry
    store.append(lease, 1, 0, [_event(0)])
    store.release(lease)
    assert lease not in store._deadlines and lease not in store._unconfirmed
