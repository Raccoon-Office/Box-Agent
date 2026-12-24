"""Exercise the gap between a new PostgreSQL reservation and the MongoDB bind."""
import time
from contextlib import closing
from datetime import timedelta
from unittest.mock import patch

import pytest

from cloud_db import LocalDatabase as Database
from test_mongo_log import store as store


@pytest.mark.parametrize(("binding_seconds", "renewals"), [(25, 0), (20, 1)])
def test_warm_reservation_only_revisits_pg_when_renewal_is_due(tmp_path, store, scope, binding_seconds, renewals):
    pg = pytest.importorskip("pgserver").get_server(tmp_path / "pgdata")
    try:
        with closing(Database(pg.get_uri(), mongo=store)) as db:
            assert db.bind(scope.user_id, "socket", binding_seconds)
            for turn in ("first", "second"):
                event = dict(schemaVersion=1, scope=scope.wire(), eventId=turn, type="user.message",
                             payload={"text": turn})
                db.accept(scope, [(turn, event)])
                lease = db.reserve("worker", 30, sid=scope.key, binding="socket")
                with (patch.object(db, "tx", wraps=db.tx) as transactions,
                      patch.object(db, "renew", wraps=db.renew) as renew):
                    db.bind_log(lease, 30)
                    if turn == "second":
                        assert time.monotonic() < lease.log.deadline <= time.monotonic() + binding_seconds
                        assert transactions.call_count == renew.call_count == renewals
                batch = db.start(lease, 8)
                assert batch.events == [event]
                db.finish(batch, "completed", {})
                db.release(lease)
    finally:
        pg.cleanup()


@pytest.mark.parametrize("renew", [False, True], ids=["bind", "renew"])
def test_reserved_successor_stops_inflight_append_before_mongo_bind(tmp_path, store, scope, monkeypatch, renew):
    pg = pytest.importorskip("pgserver").get_server(tmp_path / "pgdata")
    try:
        with closing(Database(pg.get_uri(), mongo=store)) as db:
            message = dict(schemaVersion=1, scope=scope.wire(), eventId="first",
                           type="user.message", payload={"text": "hello"})
            db.accept(scope, [("1", message)])
            lease = db.reserve("old", 30 if renew else 1, sid=scope.key)
            if renew:
                db.bind_log(lease, 30)
            # A primary two seconds ahead stamps the expiry. The subsequent
            # CAS runs against the slower primary clock.
            clock = store._primary_time
            # Force the old implementation to start its Mongo TTL well after PG.
            method = "update_one" if renew else "find_one_and_update"
            send = getattr(store._heads, method)

            def delayed(*args, **kwargs):
                time.sleep(0.3)
                return send(*args, **kwargs)

            with monkeypatch.context() as patch:
                patch.setattr(store, "_primary_time", lambda: clock() + timedelta(seconds=2))
                patch.setattr(store._heads, method, delayed)
                if renew:
                    db.renew(lease, 1)
                else:
                    db.bind_log(lease, 1)
            writer = db._writers[lease]
            insert = store._parts.insert_many
            reservations = []

            def reserve_after_insert(*args, **kwargs):
                result = insert(*args, **kwargs)
                stop = time.monotonic() + 3
                while time.monotonic() < stop:
                    successor = db.reserve("new", 30, sid=scope.key)
                    if successor is not None:
                        reservations.append(successor)
                        return result
                    time.sleep(0.01)
                pytest.fail("PostgreSQL lease did not expire")

            event = dict(seq=0, time=123, type="turn/start", data={"turn": 1})
            with monkeypatch.context() as patch:
                patch.setattr(store._parts, "insert_many", reserve_after_insert)
                with pytest.raises(OSError):
                    writer.append(0, [event])
            successor, = reservations
            assert successor.epoch == lease.epoch + 1
            head = store._heads.find_one({"_id": lease.key})
            assert head["epoch"] == lease.epoch and head["size"] == 0
            assert head["expires"] > clock()  # The server guard alone still accepts this lease.
            with pytest.raises(OSError):
                store.append(lease, writer.generation, 0, [event])
            with pytest.raises(OSError):
                store.renew(lease, 30)
            assert not store._parts.count_documents({"sid": lease.key})
            db.bind_log(successor, 30)
            db._writers[successor].append(0, [event])
            assert store.read(successor, writer.generation, 0, 1) == [event]
            db.release(successor)
    finally:
        pg.cleanup()


@pytest.mark.parametrize("applied", [False, True], ids=["before_revoke", "lost_reply"])
def test_ambiguous_mongo_release_does_not_free_pg_during_append(tmp_path, store, scope, monkeypatch, applied):
    pg = pytest.importorskip("pgserver").get_server(tmp_path / "pgdata")
    try:
        with closing(Database(pg.get_uri(), mongo=store)) as db:
            message = dict(schemaVersion=1, scope=scope.wire(), eventId="first",
                           type="user.message", payload={"text": "hello"})
            db.accept(scope, [("1", message)])
            lease = db.claim("old", 1)
            writer = db._writers[lease]
            insert = store._parts.insert_many
            revoke = store._heads.update_one
            attempts = []

            def uncertain(*args, **kwargs):
                if applied:
                    revoke(*args, **kwargs)
                raise TimeoutError("ambiguous revoke")

            def release_after_insert(*args, **kwargs):
                result = insert(*args, **kwargs)
                with monkeypatch.context() as patch:
                    patch.setattr(store._heads, "update_one", uncertain)
                    with pytest.raises(TimeoutError, match="ambiguous revoke"):
                        db.release(lease)
                attempts.append(db.reserve("premature", 30, sid=scope.key))
                # A second release must not infer success from a missing local writer.
                db.release(lease)
                attempts.append(db.reserve("premature", 30, sid=scope.key))
                return result

            event = dict(seq=0, time=123, type="turn/start", data={"turn": 1})
            with monkeypatch.context() as patch:
                patch.setattr(store._parts, "insert_many", release_after_insert)
                with pytest.raises(OSError):
                    writer.append(0, [event])
            assert attempts == [None, None]
            head = store._heads.find_one({"_id": lease.key})
            assert (head["expires"] is None) is applied
            assert not store._parts.count_documents({"sid": lease.key})
            assert lease not in store._deadlines
            stop = time.monotonic() + 3
            while time.monotonic() < stop:
                next_lease = db.reserve("new", 30, sid=scope.key)
                if next_lease is not None:
                    break
                time.sleep(0.01)
            else:
                pytest.fail("PG did not allow takeover after natural expiry")
            assert next_lease.epoch == lease.epoch + 1
            db.bind_log(next_lease, 30)
            assert db._writers[next_lease].size == 0
            db.release(next_lease)
    finally:
        pg.cleanup()
