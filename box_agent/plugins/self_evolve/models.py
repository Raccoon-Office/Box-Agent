"""Contracts for evidence and per-user local learning."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict, dataclass
from typing import Any, TypedDict

EXTRACTOR_VERSION = "tool-error-window-v3"
PROMPT_VERSION = "self-evolve-tool-errors-v5"
VIEW_VERSION = "tool-error-window-evidence-v2"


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
        if any(not isinstance(s, str) or not s.strip() or len(s) > 256 for s in (self.tenant, self.user)):
            raise ValueError("invalid trusted memory identity")

    @property
    def key(self) -> str:
        return digest(asdict(self))
