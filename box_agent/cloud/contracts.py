"""Versioned wire data. Never serialize a Python class name into a contract."""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from functools import lru_cache
from importlib.resources import files
from typing import Any

from jsonschema import Draft202012Validator

Json = dict[str, Any]


def encode(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def digest(*parts: Any) -> str:
    return hashlib.sha256(encode(parts).encode()).hexdigest()


@lru_cache(maxsize=8)
def _validator(name: str) -> Draft202012Validator:
    path = files("box_agent.cloud").joinpath("contracts").joinpath(name + ".schema.json")
    return Draft202012Validator(json.loads(path.read_text(encoding="utf-8")))


def checked(name: str, value: Json) -> Json:
    error = next(_validator(name).iter_errors(value), None)
    if error is not None:
        raise ValueError(f"invalid {name} at {error.json_path}")
    return value


@dataclass(frozen=True)
class Scope:
    tenant_id: str
    user_id: str
    workspace_id: str
    session_id: str

    @classmethod
    def parse(cls, data: Json) -> Scope:
        scope = cls(data["tenantId"], data["userId"], data["workspaceId"], data["sessionId"])
        if any(not isinstance(v, str) or not v.strip() or len(v) > 256 for v in scope.wire().values()):
            raise ValueError("invalid assistant scope")
        return scope

    def wire(self) -> Json:
        return dict(tenantId=self.tenant_id, userId=self.user_id,
                    workspaceId=self.workspace_id, sessionId=self.session_id)

    @property
    def key(self) -> str:
        return digest(self.wire())


@dataclass(frozen=True)
class Lease:
    scope: Scope
    worker: str
    epoch: int
    binding: str | None = None
    log: LogReservation | None = field(default=None, compare=False, repr=False)

    @property
    def key(self) -> str:
        return self.scope.key


@dataclass(frozen=True)
class LogReservation:
    """PG log boundary and monotonic deadline observed when this writer was granted."""

    lease: Lease
    deadline: float
    generation: int
    size: int
    last_non_device: int


@dataclass(frozen=True)
class Batch:
    lease: Lease
    run_id: str
    events: list[Json]
    attempt: int
    queue_ms: int = 0
    reconcile_operation: str | None = None
    # Private transport fence observed under the existing PG writer lock.
    output_floor: int = field(default=0, compare=False)
    expires: float = field(default=0, compare=False)
    base_seq: int = field(default=0, compare=False)

    def request(self) -> Json:
        return checked("run_request", dict(
            schemaVersion=1, scope=self.lease.scope.wire(), runId=self.run_id,
            ownerEpoch=self.lease.epoch, profile="assistant",
            inputIds=[e["eventId"] for e in self.events],
        ))


def parse_event(raw: str) -> Json:
    if len(raw) > 1_048_576:
        raise ValueError("oversized inbox event")
    event = checked("inbox_event", json.loads(raw))
    Scope.parse(event["scope"])
    kind, payload = event["type"], event["payload"]
    required = {
        "user.message": ["text"], "user.supplement": ["text", "runId"],
        "timer.triggered": ["scheduleId", "scheduledAt"],
        "run.cancel": ["runId"],
    }.get(kind, [])
    if kind == "run.cancel" and "operationId" in payload:
        required = ["operationId"]
    if kind.startswith("session."):
        required = ["operationId", "deviceId", "sessionId", "turnId"]
        if type(payload.get("seq")) is not int or payload["seq"] < 1:
            raise ValueError("missing turn sequence")
    if any(not isinstance(payload.get(k), str) or not payload[k].strip() for k in required):
        raise ValueError("missing inbox payload")
    encode(event).encode()
    return event
