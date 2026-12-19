"""Fenced, transactional Session Log storage for cloud workers."""
from __future__ import annotations

import json
import math
import time
from collections.abc import Iterable
from datetime import datetime, timedelta
from functools import wraps
from hashlib import sha256
from threading import Lock

from ..session_log import KNOWN_EVENT_TYPES, SESSION_LOG_VERSION
from .contracts import Json, Lease, Scope, checked, encode

_PART_BYTES = 1024 * 1024
_REPLACE_BYTES = 8 * _PART_BYTES
_REPLACE_EVENTS = 4096
_COLLECT_CHUNKS = 512
_COLLECT_BYTES = 8 * _PART_BYTES
_TIMEOUT_SECONDS = 10
_COMMIT_SECONDS = 5


class InvalidLogHead(OSError):
    """The primary confirmed a missing or incompatible persisted log header."""


class InvalidLogData(OSError):
    """Persisted chunks at a confirmed log position fail integrity checks."""


class _RetryAppend(Exception):
    """Abort the transaction before reconciling the append on the original path."""


def _storage_errors(fn):
    """SessionLog.flush poisons the writer on OSError, including encoding errors."""
    @wraps(fn)
    def call(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except OSError:
            raise
        except Exception as exc:
            raise OSError(f"Mongo session log {fn.__name__} failed") from exc

    return call


def _position(value: int) -> int:
    if type(value) is not int or not 0 <= value < 2**63:
        raise OSError("invalid session log position")
    return value


def _head_position(head: Json) -> tuple[int, int]:
    if head.get("version") != SESSION_LOG_VERSION:
        raise InvalidLogHead("unsupported session log version")
    for key in ("version", "epoch", "generation", "size"):
        value = head.get(key)
        minimum = 1 if key == "generation" else 0
        if not isinstance(value, int) or isinstance(value, bool) or value < minimum:
            raise InvalidLogHead("invalid log header position")
    return int(head["generation"]), int(head["size"])


def _sid(lease: Lease) -> str:
    if not isinstance(lease.worker, str) or not lease.worker.strip() or not _position(lease.epoch):
        raise OSError("invalid log writer")
    return Scope.parse(lease.scope.wire()).key


def _deadline(seconds: float, deadline: float | None) -> float:
    """Cap a relative budget by an optional same-process monotonic PG deadline."""
    now = time.monotonic()
    if isinstance(seconds, bool) or not math.isfinite(seconds) or seconds <= 0:
        raise OSError("invalid log lease duration")
    if deadline is not None:
        if not math.isfinite(deadline) or deadline <= now:
            raise OSError("expired log deadline")
        return min(deadline, now + seconds)
    return now + seconds


def _remaining(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise OSError("expired log deadline")
    return remaining


def _grant_end(started: float, head: Json) -> float:
    # $$NOW has millisecond resolution. Discount a tick and all request time.
    return started + (head["expires"] - head["now"]).total_seconds() - 0.001


def _writer(lease: Lease) -> Json:
    return {
        "_id": _sid(lease), "version": SESSION_LOG_VERSION, "owner": lease.worker,
        "epoch": lease.epoch, "expires": {"$type": "date"}, "$expr": {"$gt": ["$expires", "$$NOW"]},
    }


def _record(record: Json, seq: int) -> Json:
    # Fast path for ordinary records in session_event.schema.json. Validate
    # uncommon shapes (including new optional fields) with the full schema.
    if not (isinstance(record, dict) and type(record.get("time")) is int
            and isinstance(record.get("type"), str) and 0 < len(record["type"]) <= 256
            and isinstance(record.get("data"), dict) and "seq" in record
            and type(record.get("ignorable", False)) is bool
            and isinstance(record.get("surfaceOp", ""), (str, dict))
            and record.keys() <= {"seq", "time", "type", "data", "ignorable", "surfaceOp"}):
        checked("session_event", {"schemaVersion": 1, "sequence": seq + 1, "record": record})
    required = record.get("ignorable") is not True
    if (type(record["seq"]) is not int or record["seq"] != seq or seq < 0
            or (required and record["type"] not in KNOWN_EVENT_TYPES)):
        raise ValueError("invalid session log record")
    return record


def _encoded(start: int, events: list[Json], *, replacing: bool) -> Iterable[tuple[int, bytes]]:
    if replacing and not 0 < len(events) <= _REPLACE_EVENTS:
        raise OSError("invalid replacement size")
    total = 0
    for seq, event in enumerate(events, start):
        raw = encode(_record(event, seq)).encode()
        total += len(raw)
        if replacing and total > _REPLACE_BYTES:
            raise OSError("replacement exceeds transaction budget")
        yield seq, raw


def _pack(sid: str, generation: int, start: int, events: list[Json], *, replacing: bool) -> tuple[list[Json], str]:
    # Split bytes, including a single oversized record. Nested user keys never
    # become BSON fields, and no JSON value is truncated at a chunk boundary.
    parts = []
    fingerprint = sha256()
    for seq, raw in _encoded(start, events, replacing=replacing):
        checksum = sha256(raw).digest()
        fingerprint.update(checksum)
        count = (len(raw) + _PART_BYTES - 1) // _PART_BYTES
        for part in range(count):
            offset = part * _PART_BYTES
            parts.append(dict(sid=sid, generation=generation, seq=seq, part=part, count=count,
                              checksum=checksum, body=raw[offset:offset + _PART_BYTES]))
    return parts, fingerprint.hexdigest()


def _verified_chunks(parts: Iterable[Json], start: int, end: int) -> Iterable[tuple[bytearray, bytes]]:
    """Check stored bytes, not the cursor transport or an uncommitted input."""
    payload = bytearray()
    seq, part = start, 0
    for row in parts:
        if (row.get("seq") != seq or row.get("part") != part or seq >= end
                or any(not isinstance(row.get(k), int) or isinstance(row[k], bool)
                       for k in ("seq", "part", "count"))):
            raise InvalidLogData("non-contiguous log chunk")
        if not part:
            count, checksum = row["count"], row.get("checksum")
        body = row.get("body")
        if (not isinstance(checksum, bytes) or len(checksum) != 32 or row.get("checksum") != checksum
                or not isinstance(body, bytes) or not 0 < len(body) <= _PART_BYTES
                or row["count"] != count or part >= count):
            raise InvalidLogData("invalid log chunk")
        payload.extend(body)
        part += 1
        if part == count:
            if sha256(payload).digest() != checksum:
                raise InvalidLogData("damaged session log record")
            yield payload, checksum
            payload = bytearray()
            seq, part = seq + 1, 0
    if part or seq != end:
        raise InvalidLogData("incomplete session log")


def _unpack(parts: Iterable[Json], start: int, end: int) -> list[Json]:
    records = []
    for payload, _ in _verified_chunks(parts, start, end):
        try:
            records.append(_record(json.loads(payload), start + len(records)))
        except (ValueError, TypeError, KeyError, RecursionError) as exc:
            raise InvalidLogData("invalid persisted session log record") from exc
    return records


class MongoLog:
    """One primary, majority-committed head per scope. Only the current epoch may advance it."""

    @_storage_errors
    def __init__(self, uri: str, database: str, *, pool_size: int = 8) -> None:
        from pymongo import MongoClient, ReadPreference
        from pymongo.client_session import TransactionOptions
        from pymongo.read_concern import ReadConcern
        from pymongo.write_concern import WriteConcern

        if not uri or not database or type(pool_size) is not int or pool_size < 1:
            raise OSError("invalid Mongo log configuration")
        self._grant_lock = Lock()
        self._deadlines: dict[Lease, float] = {}
        self._unconfirmed: dict[Lease, float] = {}
        self._sweep_at = 0.0
        self._bulk_supported = False
        self._bulk_primary: tuple | None = None
        self._transaction = TransactionOptions(
            read_concern=ReadConcern("snapshot"), write_concern=WriteConcern("majority"),
            read_preference=ReadPreference.PRIMARY, max_commit_time_ms=_COMMIT_SECONDS * 1000,
        )
        self._client = MongoClient(
            uri, maxPoolSize=pool_size, serverSelectionTimeoutMS=3000, connectTimeoutMS=3000,
            waitQueueTimeoutMS=3000, socketTimeoutMS=8000, timeoutMS=_TIMEOUT_SECONDS * 1000,
            retryWrites=True, retryReads=True,
        )
        try:
            db = self._client.get_database(database, read_preference=ReadPreference.PRIMARY,
                                           read_concern=ReadConcern("majority"), write_concern=WriteConcern("majority"))
            self._heads = db["agent_log_heads"]
            self._parts = db["agent_log_chunks"]
            self.ping()
            self._parts.create_index([("sid", 1), ("generation", 1), ("seq", 1), ("part", 1)], unique=True)
        except Exception:
            self._client.close()
            raise

    @_storage_errors
    def close(self) -> None:
        with self._grant_lock:
            self._deadlines.clear()
            self._unconfirmed.clear()
        self._client.close()

    def _active_until(self, lease: Lease) -> float:
        # A different Mongo primary can have a slower clock. Never reconstruct
        # a missing local grant from the server's wall-clock expiry.
        with self._grant_lock:
            end = self._deadlines.get(lease)
        if end is None or time.monotonic() >= end:
            raise OSError("lost log lease before commit")
        return end

    def _remember(self, lease: Lease, end: float, *, renew: bool) -> None:
        with self._grant_lock:
            now = time.monotonic()
            previous = self._deadlines.get(lease)
            if renew and previous is None:
                raise OSError("revoked log lease")
            if previous is not None and previous <= now:
                raise OSError("expired log deadline")
            if not renew and previous is not None:
                end = min(end, previous)
            if end <= now:
                raise OSError("expired log deadline")
            self._unconfirmed.pop(lease, None)
            self._deadlines[lease] = end

    def _prior_deadline(self, lease: Lease) -> float | None:
        with self._grant_lock:
            now = time.monotonic()
            # Reap failed binds and abandoned grants without scanning on flush.
            if now >= self._sweep_at:
                self._deadlines = {k: v for k, v in self._deadlines.items() if v > now}
                self._unconfirmed = {k: v for k, v in self._unconfirmed.items() if v > now}
                self._sweep_at = now + _TIMEOUT_SECONDS
            return self._deadlines.get(lease, self._unconfirmed.get(lease))

    @_storage_errors
    def ping(self) -> None:
        self._primary_time()

    def _primary_time(self) -> datetime:
        hello = self._client.admin.command("hello")
        if not hello.get("setName") or not hello.get("isWritablePrimary"):
            raise OSError("Mongo session log requires a replica set primary")
        # A rolling deployment may advertise MongoDB 8 before bulkWrite
        # is available. Keep a negative result across routine pings and renewals.
        wire = hello.get("maxWireVersion", 0)
        primary = (hello.get("me"), hello.get("topologyVersion", {}).get("processId"), wire)
        with self._grant_lock:
            if primary != self._bulk_primary:
                self._bulk_primary = primary
                self._bulk_supported = wire >= 25
        return hello["localTime"]

    def _expiry(self, deadline: float) -> datetime:
        # The server sampled its clock BEFORE this reply. Subtract the entire
        # elapsed round trip, round down to BSON milliseconds, and never restart
        # this budget on network delay, server selection, or a driver retry.
        sampled = self._primary_time()
        millis = math.floor(_remaining(deadline) * 1000)
        if not millis:
            raise OSError("expired log deadline")
        return sampled + timedelta(milliseconds=millis)

    @_storage_errors
    def claim(self, lease: Lease, seconds: float, *, create: bool = False,
              deadline: float | None = None) -> tuple[int, int]:
        from pymongo import ReturnDocument, timeout
        from pymongo.errors import ConnectionFailure, DuplicateKeyError

        end = _deadline(seconds, deadline)
        sid = _sid(lease)
        prior = self._prior_deadline(lease)
        keep_expiry = prior is not None and prior <= end
        eligible = [{"epoch": {"$gte": 0, "$lt": lease.epoch}}]
        if prior is not None:
            end = min(end, prior)
        # Without fresh PG evidence or a live local grant, a possibly skewed
        # server expiry alone must never resurrect the same writer epoch.
        if prior is not None or deadline is not None:
            eligible.append(_writer(lease))
        with timeout(min(_TIMEOUT_SECONDS, _remaining(end))):
            expiry = self._expiry(end)
            # Repeatedly sampling a clock and rounding to BSON milliseconds would
            # shorten an unchanged grant. Only a tighter budget may reduce it.
            same = {"$eq": ["$epoch", lease.epoch]}
            retry_expiry = "$expires" if keep_expiry else {"$min": ["$expires", expiry]}
            expires = {"$cond": [same, retry_expiry, expiry]}
            grant = {"owner": {"$literal": lease.worker}, "epoch": lease.epoch, "expires": expires}
            # Equality and range predicates alone can also match arrays.
            # Never reinitialize a malformed epoch as an empty placeholder.
            integers = [{"$in": [{"$type": "$" + key}, ["int", "long"]]}
                        for key in ("version", "epoch", "generation", "size")]
            live = {"$and": [{"$lt": ["$$NOW", expiry]}, *integers]}
            fields = {"version": 1, "epoch": 1, "generation": 1, "size": 1}
            projection = {**fields, "expires": 1, "now": "$$NOW"}
            started = time.monotonic()
            try:
                head = None
                if create:
                    # Upsert seeds a new document from these equalities. Only the
                    # original unclaimed placeholder may match an existing head.
                    empty = {"_id": sid, "version": SESSION_LOG_VERSION, "generation": 1, "size": 0, "epoch": 0}
                    try:
                        head = self._heads.find_one_and_update(
                            empty, [{"$replaceWith": {"$cond": [
                                live, {"$mergeObjects": ["$$ROOT", grant]}, "$$ROOT",
                            ]}}], upsert=True, projection=projection,
                            return_document=ReturnDocument.AFTER,
                        )
                    except DuplicateKeyError as exc:
                        # A concurrent create or a replay must pass the normal CAS.
                        if (exc.details or {}).get("keyPattern") != {"_id": 1}:
                            raise
                if head is None:
                    head = self._heads.find_one_and_update(
                        {"_id": sid, "version": SESSION_LOG_VERSION, "generation": {"$gte": 1},
                         "size": {"$gte": 0}, "$expr": live, "$or": eligible},
                        [{"$set": grant}], projection=projection, return_document=ReturnDocument.AFTER,
                    )
            except (ConnectionFailure, TimeoutError):
                # A lost reply allows a retry only within the same original
                # budget. It is not an active grant and cannot authorize writes.
                with self._grant_lock:
                    self._unconfirmed.setdefault(lease, end)
                raise
            if head is None:
                # The CAS can also miss for an expired lease or takeover. Quarantine
                # only a confirmed storage mismatch, never a failed network read.
                current = self._heads.find_one({"_id": sid}, fields)
                if current is None:
                    raise InvalidLogHead("missing log header")
                _head_position(current)
                raise OSError("stale log writer")
            position = _head_position(head)
            if head["epoch"] != lease.epoch:
                raise OSError("expired log deadline")
            self._remember(lease, min(end, _grant_end(started, head)), renew=False)
            return position

    @_storage_errors
    def renew(self, lease: Lease, seconds: float, *, deadline: float | None = None) -> None:
        from pymongo import timeout

        end = _deadline(seconds, deadline)
        previous = self._active_until(lease)
        if end < previous:
            # A shortened SQL lease is already binding, even on RPC failure.
            self._remember(lease, end, renew=True)
        with timeout(min(_TIMEOUT_SECONDS, _remaining(min(previous, end)))):
            expiry = self._expiry(end)
            guard = _writer(lease)
            guard["$expr"] = {"$and": [guard["$expr"], {"$lt": ["$$NOW", expiry]}]}
            result = self._heads.update_one(guard, {"$set": {"expires": expiry}})
            if not result.matched_count:
                raise OSError("lost log lease")
            self._remember(lease, end, renew=True)

    @_storage_errors
    def release(self, lease: Lease) -> None:
        # Revoke locally first, even when the reply is lost.
        with self._grant_lock:
            self._deadlines.pop(lease, None)
            self._unconfirmed.pop(lease, None)
        # Retain the identity so release can be retried. A null expiry cannot be renewed.
        result = self._heads.update_one(
            {"_id": _sid(lease), "version": SESSION_LOG_VERSION, "owner": lease.worker, "epoch": lease.epoch},
            {"$set": {"expires": None}},
        )
        if not result.matched_count:
            raise OSError("lost log lease")

    @_storage_errors
    def read(self, lease: Lease, generation: int, start: int, end: int) -> list[Json]:
        from pymongo import timeout

        self._active_until(lease)
        if _position(start) > _position(end):
            raise OSError("invalid log interval")
        guard = {**_writer(lease), "generation": _position(generation), "size": {"$gte": end}}
        with timeout(_TIMEOUT_SECONDS):
            if not self._heads.find_one(guard, {"_id": 1}):
                raise OSError("lost log lease or invalid read boundary")
            if start == end:
                return []

            query = {"sid": guard["_id"], "generation": generation, "seq": {"$gte": start, "$lt": end}}

            def check_current() -> None:
                # A concurrent switch or collection can remove the old chunks.
                # Verify the writer and generation before attributing corruption.
                if not self._heads.find_one(guard, {"_id": 1}):
                    raise OSError("log changed while reading")
                self._active_until(lease)

            with self._parts.find(query).sort([("seq", 1), ("part", 1)]) as cursor:
                try:
                    records = _unpack(cursor, start, end)
                except InvalidLogData:
                    check_current()
                    raise
            check_current()
            return records

    @_storage_errors
    def append(self, lease: Lease, generation: int, start: int, events: list[Json]) -> None:
        self._write(lease, generation, start, events, replacing=False)

    @staticmethod
    def can_replace(events: list[Json]) -> bool:
        """Check the same event and byte limits as publication, before reserving maintenance."""
        try:
            for _ in _encoded(0, events, replacing=True):
                pass
            return True
        except (OSError, TypeError, ValueError, OverflowError, RecursionError):
            return False

    @_storage_errors
    def has_retired(self, lease: Lease) -> bool:
        self._active_until(lease)
        head = self._heads.find_one(_writer(lease), {"retired": 1})
        if head is None:
            raise OSError("lost log lease")
        return "retired" in head

    def _retired_due(self, guard: Json, grace_seconds: int, session=None) -> int | None:
        _position(grace_seconds)
        # Both timestamps come from MongoDB, independent of the worker clock.
        head = self._heads.find_one(guard, {"generation": 1, "retired": 1, "now": "$$NOW"}, session=session)
        if head is None:
            raise OSError("lost log lease")
        if "retired" not in head:
            return None
        retired = head["retired"]
        old = _position(retired["generation"])
        if not old or old + 1 != _position(head["generation"]):
            raise OSError("invalid retired log generation")
        if (head["now"] - retired["at"]).total_seconds() < grace_seconds:
            return None
        return old

    @_storage_errors
    def collect_due(self, lease: Lease, grace_seconds: int) -> bool:
        """Read-only scheduling hint. Collection rechecks the marker in its transaction."""
        self._active_until(lease)
        return self._retired_due(_writer(lease), grace_seconds) is not None

    @_storage_errors
    def collect(self, lease: Lease, grace_seconds: int) -> int:
        """Delete at most one batch of retired chunks. Return the number removed."""
        from pymongo import timeout

        self._active_until(lease)
        guard = _writer(lease)
        with timeout(_TIMEOUT_SECONDS), self._client.start_session(
            default_transaction_options=self._transaction,
        ) as session, session.start_transaction():
            old = self._retired_due(guard, grace_seconds, session)
            if old is None:
                return 0
            query = {"sid": guard["_id"], "generation": old}
            # Read only identifiers and lengths. One extra row distinguishes a full
            # final batch from a partial collection without scanning the generation.
            projection = {"_id": 1, "length": {"$binarySize": "$body"}}
            batch = []
            remaining = _COLLECT_BYTES
            more = False
            with self._parts.find(query, projection, session=session).limit(_COLLECT_CHUNKS + 1) as cursor:
                for row in cursor:
                    if not 0 < row["length"] <= _PART_BYTES:
                        raise OSError("invalid retired chunk")
                    if len(batch) == _COLLECT_CHUNKS or row["length"] > remaining:
                        more = True
                        break
                    batch.append(row["_id"])
                    remaining -= row["length"]
            if batch:
                deleted = self._parts.delete_many({**query, "_id": {"$in": batch}}, session=session)
                if deleted.deleted_count != len(batch):
                    raise OSError("incomplete log collection")

            # A real head write forces a conflict with takeover even on partial batches.
            if more:
                update = {"$inc": {"retired.collected": len(batch)}}
            else:
                update = {"$unset": {"retired": ""}}
            expected = {**guard, "generation": old + 1, "retired.generation": old}
            self._publish(lease, expected, update, session)
            return len(batch)

    @_storage_errors
    def replace(self, lease: Lease, generation: int, size: int, events: list[Json]) -> int:
        """Publish a shorter self-contained generation. Old generations remain available for deferred GC."""
        if len(events) >= _position(size):
            raise OSError("invalid replacement size")
        return self._write(lease, generation, size, events, replacing=True)

    def _write(self, lease: Lease, generation: int, start: int, events: list[Json], *, replacing: bool) -> int:
        guard = _writer(lease)
        target = _position(generation) + int(replacing)
        _position(target)
        offset = 0 if replacing else _position(start)
        end = _position(offset + len(events))
        parts, checksum = _pack(guard["_id"], target, offset, events, replacing=replacing)
        # Only the exact last commit is replayable after an ambiguous commit response.
        last = {"epoch": lease.epoch, "from": generation, "start": start, "hash": checksum}
        commit = {"generation": target, "size": end, "last": last}
        self._active_until(lease)
        self._commit(lease, guard, generation, start, commit, parts)
        return target

    def _publish(self, lease: Lease, expected: Json, update: Json | list[Json], session) -> None:
        """Fence at the final write and bound commit dispatch by the same lease."""
        from pymongo import timeout

        local_end = self._active_until(lease)
        started = time.monotonic()
        head = self._heads.find_one_and_update(
            expected, update, projection={"_id": 0, "expires": 1, "now": "$$NOW"}, session=session,
        )
        if head is None:
            raise OSError("lost log lease before commit")
        # The pre-image comes from the CAS itself. A paused writer must abort
        # rather than start commitTransaction after the grant ran out.
        end = min(local_end, self._active_until(lease), _grant_end(started, head))
        with timeout(min(_COMMIT_SECONDS, _remaining(end))):
            _remaining(min(end, self._active_until(lease)))
            session.commit_transaction()

    def _append_bulk(self, lease: Lease, expected: Json, update: Json, parts: list[Json], session) -> None:
        """Write chunks and fence one head in a single MongoDB 8 command, still inside the transaction."""
        from pymongo import timeout
        from pymongo.errors import OperationFailure

        # bulkWrite has no head pre-image. Prove the entire commit budget
        # remains on the server instead, allowing for BSON clock resolution.
        guard = {**expected, "$expr": {"$gt": ["$expires", {"$add": ["$$NOW", _COMMIT_SECONDS * 1000 + 1]}]}}
        ops = [{"insert": 0, "document": part} for part in parts]
        ops.append({"update": 1, "filter": guard, "updateMods": update, "multi": False})
        command = {"bulkWrite": 1, "ordered": True, "errorsOnly": True, "ops": ops,
                   "nsInfo": [{"ns": self._parts.full_name}, {"ns": self._heads.full_name}]}
        primary = self._bulk_primary
        end = min(self._active_until(lease), time.monotonic() + _COMMIT_SECONDS)
        try:
            result = self._client.admin.command(command, session=session)
        except OperationFailure as exc:
            if exc.code not in (59, 115):  # command unavailable during a rolling upgrade
                raise
            with self._grant_lock:
                if self._bulk_primary == primary:
                    self._bulk_supported = False
            raise _RetryAppend from exc
        # Never allow a normal context-manager exit to commit a partial write.
        if (result.get("nErrors") != 0 or result.get("nInserted") != len(parts)
                or result.get("nMatched") != 1 or result.get("nModified") != 1
                or result.get("writeConcernError") or result.get("cursor", {}).get("id") != 0):
            raise _RetryAppend
        with timeout(_remaining(min(end, self._active_until(lease)))):
            _remaining(min(end, self._active_until(lease)))
            session.commit_transaction()

    def _verify_replay(self, sid: str, start: int, commit: Json, session) -> None:
        """The matching head and the bytes it acknowledges must agree in one snapshot."""
        end = commit["size"]
        query = {"sid": sid, "generation": commit["generation"], "seq": {"$gte": start, "$lt": end}}
        fingerprint = sha256()
        with self._parts.find(query, session=session).sort([("seq", 1), ("part", 1)]) as cursor:
            for _, checksum in _verified_chunks(cursor, start, end):
                fingerprint.update(checksum)
        if fingerprint.hexdigest() != commit["last"]["hash"]:
            raise InvalidLogData("committed log batch digest mismatch")

    def _commit(self, lease: Lease, guard: Json, generation: int, start: int, commit: Json,
                parts: list[Json]) -> None:
        from pymongo import timeout
        from pymongo.errors import BulkWriteError, DuplicateKeyError, PyMongoError

        expected = {**guard, "generation": generation, "size": start}
        replacing = generation != commit["generation"]
        if replacing:
            # Keep a single retirement marker in the same atomic publication as the head.
            expected["retired"] = {"$exists": False}
            update = [{"$set": {**commit, "retired": {"generation": generation, "at": "$$NOW"}}}]
        else:
            update = {"$set": commit}
        with timeout(_TIMEOUT_SECONDS), self._client.start_session(
            default_transaction_options=self._transaction,
        ) as session:
            for attempt in range(3):
                try:
                    with session.start_transaction():
                        if (not attempt and self._bulk_supported and not replacing and 0 < len(parts) <= 32
                                and self._active_until(lease) - time.monotonic() > _COMMIT_SECONDS
                                and sum(len(p["body"]) for p in parts) <= _PART_BYTES):
                            self._append_bulk(lease, expected, update, parts, session)
                            return
                        # On the first append, the final guarded head update alone
                        # authorizes publication. Its failure rolls back every insert.
                        # Retries read first to reconcile an ambiguous commit or replay.
                        if attempt or replacing or not parts:
                            head = self._heads.find_one(guard, session=session)
                            if head is None:
                                raise OSError("lost log lease")
                            self._active_until(lease)
                            if all(head.get(key) == value for key, value in commit.items()):
                                self._verify_replay(guard["_id"], 0 if replacing else start, commit, session)
                                self._active_until(lease)
                                return
                            if head["generation"] != generation or head["size"] != start:
                                raise OSError("stale log generation or length")
                            if replacing and "retired" in head:
                                raise OSError("previous log generation still pending collection")
                            if not parts:
                                return
                        self._parts.insert_many(parts, session=session)
                        # Last write fences the transaction even if the lease expired during upload.
                        self._publish(lease, expected, update, session)
                    return
                except _RetryAppend:
                    # Retry under the original head guard, including its
                    # last-commit digest check. Never bypass a stale epoch.
                    continue
                except PyMongoError as exc:
                    # insert_many reports a duplicate as a bulk write error.
                    duplicate = isinstance(exc, DuplicateKeyError) or (
                        isinstance(exc, BulkWriteError)
                        and any(error.get("code") == 11000 for error in exc.details.get("writeErrors", ()))
                    )
                    retryable = (
                        duplicate
                        or exc.has_error_label("TransientTransactionError")
                        or exc.has_error_label("UnknownTransactionCommitResult")
                    )
                    if attempt == 2 or not retryable:
                        raise
