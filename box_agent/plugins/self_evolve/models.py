"""Contracts for evidence and per-user local learning."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import time
from dataclasses import asdict, dataclass
from typing import Any, TypedDict
from uuid import NAMESPACE_URL, uuid5

EXTRACTOR_VERSION = "tool-error-window-v3"
PROMPT_VERSION = "self-evolve-tool-errors-v8"
VIEW_VERSION = "tool-error-window-evidence-v2"


def _windows_precise_clock():
    import ctypes

    query = ctypes.windll.kernel32.GetSystemTimePreciseAsFileTime
    epoch = 116444736000000000  # 1601-01-01 to 1970-01-01, in 100 ns units.

    def wall_clock_ns() -> int:
        ticks = ctypes.c_uint64()
        query(ctypes.byref(ticks))
        return (ticks.value - epoch) * 100

    return wall_clock_ns


# Version reads are ordered against resets and confirmations by wall-clock
# stamps shared across processes. Before 3.13, time.time_ns() on Windows only
# advances every ~15.6 ms, so a reset and the next read tie and the read is
# discarded as stale.
wall_clock_ns = (_windows_precise_clock() if os.name == "nt" and sys.version_info < (3, 13)
                 else time.time_ns)


class ConsolidationInput(TypedDict):
    new_facts: list[dict]
    related_observations: list[dict]


class EvidenceRejected(ValueError):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def digest(*values: Any) -> str:
    return hashlib.sha256(canonical(values).encode()).hexdigest()


@dataclass(frozen=True, slots=True)
class LearningSource:
    """The validated closed QA owns the request, even when another session recovers it."""

    session_id: str
    qa_id: str

    @classmethod
    def from_job(cls, job: dict) -> LearningSource:
        # Older logs have only the storage ID. New turns can explicitly lack an upstream ID.
        session_id = job.get("request_session_id", job.get("session_id"))
        return cls(session_id.strip() if isinstance(session_id, str) else "", job["qa_id"])

    def turn_id(self, call_kind: str, operation_id: str) -> str:
        identity = canonical(["box-agent/self-evolve", self.session_id, self.qa_id, call_kind, operation_id])
        return str(uuid5(NAMESPACE_URL, identity))


def log_source_id(scope: dict, session_id: str) -> str:
    return "LOG-" + digest(scope, session_id)


def fact_evidence_steps(fact: dict) -> list[int]:
    """Decode the failed step from each durable v3 tool-result reference."""
    if fact['extractor_version'] != EXTRACTOR_VERSION:
        return []
    steps = set()
    for ref in fact['source_refs']:
        match = re.fullmatch(r'EV-(\d+)-[0-9a-f]{64}', ref['evidence_id'])
        if match is None:
            raise EvidenceRejected('invalid_step_evidence')
        steps.add(int(match[1]))
    if len(steps) != 1:
        raise EvidenceRejected('invalid_step_evidence')
    return list(steps)


def valid_text(value: Any, maximum: int | None) -> bool:
    return (isinstance(value, str) and bool(value.strip())
            and (maximum is None or len(value) <= maximum)
            and '\x00' not in value and not any(0xD800 <= ord(c) <= 0xDFFF for c in value))


def check_refs(values: Any, *, required: bool = False) -> None:
    if (not isinstance(values, list) or len(values) > 200
            or any(not valid_text(v, 512) for v in values)
            or len(values) != len(set(values)) or (required and not values)):
        raise EvidenceRejected('invalid_references')


@dataclass(frozen=True)
class Scope:
    tenant: str
    user: str

    def __post_init__(self) -> None:
        if any(not isinstance(s, str) or not s.strip() for s in (self.tenant, self.user)):
            raise ValueError("invalid trusted memory identity")

    @property
    def key(self) -> str:
        return digest(asdict(self))
