"""Transactional fast-path checks against an isolated MongoDB replica set."""
import os
import time
from uuid import uuid4

import pytest

from box_agent.cloud import mongo_log
from box_agent.cloud.contracts import Lease, checked, encode
from box_agent.cloud.mongo_log import MongoLog
from test_mongo_log import _event, lease as lease, store as store


@pytest.mark.parametrize("fields", [
    {"seq": True}, {"type": ""}, {"type": None}, {"time": "0"},
    {"surfaceOp": []}, {"data": "invalid"}, {"sourceEventSeqs": [None]},
    {"ignorable": 1}, {"trace": 0},
])
def test_fast_record_validation_still_rejects_malformed_records(fields):
    event = dict(_event(0), **fields)
    with pytest.raises((OSError, ValueError)):
        mongo_log._record(event, 0)


def test_fast_and_extended_records_match_session_schema():
    for event in [_event(0), dict(_event(0), surfaceOp={"op": "append"}),
                  dict(_event(0), sourceEventSeqs=[1, 4]), dict(_event(0), type="future", ignorable=True)]:
        checked("session_event", dict(schemaVersion=1, sequence=1, record=event))
        assert mongo_log._record(event, 0) == event


def test_one_bulk_then_majority_commit_and_one_transaction_per_flush(lease, monkeypatch):
    uri = os.getenv("BOX_CLOUD_TEST_MONGO_URI")
    if not uri:
        pytest.skip("BOX_CLOUD_TEST_MONGO_URI is not configured")
    import pymongo
    from pymongo import monitoring

    class Trace(monitoring.CommandListener):
        def __init__(self):
            self.commands = []

        def started(self, event):
            self.commands.append((event.command_name, event.command))

        def succeeded(self, event):
            pass

        def failed(self, event):
            pass

    log = Trace()
    client = pymongo.MongoClient
    monkeypatch.setattr(pymongo, "MongoClient", lambda *a, **kw: client(*a, event_listeners=[log], **kw))
    name = "cloud_fast_" + uuid4().hex
    backend = MongoLog(uri, name)
    try:
        generation, _ = backend.claim(lease, 30, create=True)
        if not backend._bulk_supported:
            pytest.skip("requires MongoDB 8")
        log.commands.clear()
        backend.append(lease, generation, 0, [_event(0), _event(1)])
        assert [cmd for cmd, _ in log.commands] == ["bulkWrite", "commitTransaction"]
        (_, write), (_, commit) = log.commands
        assert write["startTransaction"] and write["autocommit"] is False
        assert write["readConcern"]["level"] == "snapshot"
        assert write["txnNumber"] == commit["txnNumber"]
        assert commit["writeConcern"]["w"] == "majority"
        assert backend.read(lease, generation, 0, 2) == [_event(0), _event(1)]
    finally:
        backend._client.drop_database(name)
        backend.close()


def test_bulk_commit_expiry_rolls_back_on_late_response(store, lease, monkeypatch):
    g, _ = store.claim(lease, 30, create=True)
    if not store._bulk_supported:
        pytest.skip("requires MongoDB 8")
    from pymongo.database import Database

    command = Database.command
    late = []

    def expire_on_reply(self, document, *args, **kwargs):
        result = command(self, document, *args, **kwargs)
        if isinstance(document, dict) and "bulkWrite" in document:
            late.append(True)
            store._deadlines[lease] = time.monotonic() - 1
        return result

    monkeypatch.setattr(Database, "command", expire_on_reply)
    with pytest.raises(OSError):
        store.append(lease, g, 0, [_event(0)])
    assert late == [True]
    assert store._heads.find_one({"_id": lease.key})["size"] == 0
    assert store._parts.count_documents({"sid": lease.key}) == 0


@pytest.mark.parametrize("failure", ["unsupported", "mismatch", "replaced"])
def test_bulk_aborts_incomplete_attempt_before_original_guard(store, lease, monkeypatch, failure):
    from pymongo.database import Database
    from pymongo.errors import OperationFailure

    g, _ = store.claim(lease, 30, create=True)
    if not store._bulk_supported:
        pytest.skip("requires MongoDB 8")
    # A capability downgrade now lives past the next ping on this primary.
    monkeypatch.setattr(store, "_bulk_supported", True)
    original = Database.command
    calls = []
    other = Lease(lease.scope, "other", lease.epoch + 1)

    def inject(self, cmd, *args, **kwargs):
        if not isinstance(cmd, dict) or "bulkWrite" not in cmd:
            return original(self, cmd, *args, **kwargs)
        calls.append(True)
        if failure == "unsupported":
            raise OperationFailure("not available", 59)
        if failure == "replaced":
            store.claim(other, 30)
        issued = original(self, cmd, *args, **kwargs)
        return {**issued, "nMatched": 0}

    monkeypatch.setattr(Database, "command", inject)
    if failure == "replaced":
        with pytest.raises(OSError):
            store.append(lease, g, 0, [_event(0)])
        assert store._parts.count_documents({"sid": lease.key}) == 0
    else:
        store.append(lease, g, 0, [_event(0)])
        assert store.read(lease, g, 0, 1) == [_event(0)]
        assert store._parts.count_documents({"sid": lease.key}) == 1
    assert calls == [True]


def test_unsupported_bulk_is_disabled_until_primary_changes(store, lease, monkeypatch):
    from pymongo.database import Database
    from pymongo.errors import OperationFailure

    g, _ = store.claim(lease, 30, create=True)
    if not store._bulk_supported:
        pytest.skip("requires MongoDB 8")
    monkeypatch.setattr(store, "_bulk_supported", True)
    monkeypatch.setattr(store, "_bulk_primary", store._bulk_primary)
    command = Database.command
    calls = []
    changed = False

    def observe(self, cmd, *args, **kwargs):
        if isinstance(cmd, dict) and "bulkWrite" in cmd:
            calls.append(True)
            if not changed:
                raise OperationFailure("unsupported", 115)
        reply = command(self, cmd, *args, **kwargs)
        if cmd == "hello" and changed:
            return {**reply, "me": "replacement-primary"}
        return reply

    monkeypatch.setattr(Database, "command", observe)
    store.append(lease, g, 0, [_event(0)])
    store.ping()
    store.renew(lease, 30)
    assert store.claim(lease, 30) == (g, 1)
    store.append(lease, g, 1, [_event(1)])
    assert len(calls) == 1 and not store._bulk_supported
    changed = True
    store.ping()
    store.append(lease, g, 2, [_event(2)])
    assert len(calls) == 2
    assert store.read(lease, g, 0, 3) == [_event(i) for i in range(3)]


@pytest.mark.parametrize("replacement", [False, True])
@pytest.mark.parametrize("damage", ["missing", "checksum", "different_valid_record"])
def test_ambiguous_commit_requires_intact_original_batch(store, lease, monkeypatch, replacement, damage):
    from hashlib import sha256
    from pymongo.errors import PyMongoError

    g, _ = store.claim(lease, 30, create=True)
    store.append(lease, g, 0, [_event(0), _event(1), _event(2)])
    start = 0 if replacement else 3
    events = [_event(start), _event(start + 1)]
    query = dict(sid=lease.key, generation=g + int(replacement), seq=start + 1)
    with store._client.start_session() as session:
        session_class = type(session)
    commit = session_class.commit_transaction
    lost = []

    def lose_ack(self):
        result = commit(self)
        if lost:
            return result
        lost.append(True)
        if damage == "missing":
            assert store._parts.delete_one(query).deleted_count == 1
        else:
            raw = encode(_event(start + 1, "other")).encode()
            change = {"body": raw}
            if damage == "different_valid_record":
                change["checksum"] = sha256(raw).digest()
            assert store._parts.update_one(query, {"$set": change}).modified_count == 1
        raise PyMongoError("reply lost", error_labels=["UnknownTransactionCommitResult"])

    monkeypatch.setattr(session_class, "commit_transaction", lose_ack)
    write = store.replace if replacement else store.append
    with pytest.raises(mongo_log.InvalidLogData):
        write(lease, g, 3, events)
    assert lost == [True]
    assert store._heads.find_one({"_id": lease.key})["size"] == start + len(events)
