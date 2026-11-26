"""Read closed Session Log turns; persist only cursors and extraction identities."""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from box_agent.session_log import KNOWN_EVENT_TYPES

from .attribution import CallSkill, SkillAttribution
from .models import Scope, digest
from .skill_usage import SkillUsage
from .tool_evidence import original_event


class InvalidSource(ValueError):
    """The committed source prefix changed or has no trustworthy boundary."""


@dataclass(frozen=True)
class ClosedTurn:
    job: dict[str, Any]
    header: dict[str, Any]
    events: tuple[dict[str, Any], ...]
    known_skills: frozenset[str] = frozenset()
    call_skills: dict[int, CallSkill] = field(default_factory=dict)


class LogReader:
    def __init__(self, scope: Scope, *, allow_unowned: bool = False) -> None:
        self.scope = scope
        self.allow_unowned = allow_unowned

    def _scan(self, path: str | Path, cursor: dict | None = None, *,
              limit: int | None = None) -> tuple[list[ClosedTurn], dict]:
        path = Path(path).resolve()
        source_id, prefix = digest(str(path)), hashlib.sha256()
        turns, events = [], []
        skills = SkillUsage(path) if limit is None else None
        attribution = SkillAttribution() if skills is not None else None
        call_skills = {}
        active, latest_user = None, None
        ownership = {}
        scope_valid = True
        prior_position = cursor["position"] if cursor else 0
        cursor_seen = prior_position == 0
        with path.open("rb") as handle:
            line = handle.readline(8_000_001)
            try:
                header = json.loads(line)
            except (ValueError, UnicodeDecodeError) as error:
                raise InvalidSource("invalid session header") from error
            if (not isinstance(header, dict) or not line.endswith(b"\n") or header.get("type") != "session"
                    or type(header.get("version")) is not int or header["version"] != 1 or not header.get("id")):
                raise InvalidSource("unsupported session header")
            stat = path.stat()
            generation = digest(header, stat.st_dev, stat.st_ino)
            if cursor and (cursor["generation"] != generation or cursor["scope_key"] != self.scope.key):
                raise InvalidSource("log generation or scope changed")
            prefix.update(line)
            if handle.tell() == prior_position:
                cursor_seen = prefix.hexdigest() == cursor["prefix_hash"]
                if not cursor_seen:
                    raise InvalidSource("committed source prefix changed")
            boundary = {"source_id": source_id, "generation": generation,
                        "position": handle.tell(), "prefix_hash": prefix.hexdigest()}
            expected_seq = 0
            while True:
                remaining = limit - handle.tell() if limit is not None else 8_000_001
                if remaining <= 0:
                    break
                line = handle.readline(min(remaining, 8_000_001))
                if not line or not line.endswith(b"\n") and len(line) <= 8_000_000:
                    break
                if len(line) > 8_000_000:
                    raise InvalidSource("session event exceeds reader limit")
                try:
                    event = json.loads(line)
                except (ValueError, UnicodeDecodeError) as error:
                    raise InvalidSource("invalid complete JSON line") from error
                if not isinstance(event, dict) or type(event.get("seq")) is not int or event["seq"] != expected_seq:
                    raise InvalidSource("session sequence is not contiguous")
                expected_seq += 1
                prefix.update(line)
                position = handle.tell()
                if position == prior_position:
                    if prefix.hexdigest() != cursor["prefix_hash"]:
                        raise InvalidSource("committed source prefix changed")
                    cursor_seen = True
                kind, data = event.get("type"), event.get("data", {})
                if kind not in KNOWN_EVENT_TYPES and event.get("ignorable") is not True:
                    raise InvalidSource("unknown non-ignorable event")
                if not isinstance(data, dict):
                    raise InvalidSource("invalid event payload")
                if kind == "user/message" and data.get("message", data).get("source", "user") == "user":
                    latest_user = event
                if kind == "experience/subjects":
                    ownership = data
                    if data.get("scope") != self.scope.__dict__:
                        if skills is not None and not self.allow_unowned:
                            skills = SkillUsage(path)
                            attribution = SkillAttribution()
                            call_skills = {}
                        if active is not None:
                            scope_valid = False
                if skills is not None and (self.allow_unowned or ownership.get("scope") in (None, self.scope.__dict__)):
                    if kind == "tool/call" and active is not None and original_event(event):
                        call_skills[event['seq']] = attribution.at_call(data, header.get('cwd'))
                    attribution.observe(event, skills.observe(event, selected=None))
                if kind == "turn/start":
                    if active is not None or type(data.get("turn")) is not int:
                        raise InvalidSource("invalid turn start")
                    active = data["turn"]
                    events = [latest_user] if latest_user else []
                    call_skills = {}
                    scope_valid = True
                if active is not None:
                    events.append(event)
                if kind != "turn/end":
                    continue
                if active is None or data.get("turn") != active:
                    raise InvalidSource("turn closure does not match start")
                boundary = {"source_id": source_id, "generation": generation,
                            "position": position, "prefix_hash": prefix.hexdigest()}
                public = not header.get("parentSession") and any(
                    e["type"] == "user/message" and e["data"].get("message", e["data"]).get("source", "user") == "user"
                    for e in events)
                owned = (ownership.get("scope") == self.scope.__dict__
                         and ownership.get("external_qa") is True and ownership.get("turn") == active
                         and scope_valid)
                if public and (owned or self.allow_unowned) and position > prior_position:
                    job = {**boundary, "path": str(path), "session_id": header["id"], "turn": active,
                           "start_seq": events[0]["seq"], "end_seq": event["seq"],
                           "scope": self.scope.__dict__,
                           "job_id": digest(source_id, generation, active, event["seq"]),
                           "qa_id": "QA-" + digest(self.scope.key, header["id"], active),
                           "closed_at": event.get("time", 0),
                           "closure_id": digest(header["id"], active, event["seq"], data),
                           "end_reason": data.get("reason", {})}
                    turns.append(ClosedTurn(job, header, tuple(events),
                                            frozenset(attribution.names) if attribution is not None else frozenset(),
                                            call_skills))
                active, events, latest_user = None, [], None
            if not cursor_seen:
                raise InvalidSource("source truncated or cursor prefix unavailable")
        return turns, boundary

    def scan(self, path: str | Path, cursor: dict | None = None) -> list[ClosedTurn]:
        return self._scan(path, cursor)[0]

    def register_activation(self, path: str | Path, store, *, gate=lambda: True) -> None:
        path = Path(path).resolve()
        source_id = digest(str(path))
        if store.activation(source_id) is not None or store.cursor(source_id) is not None:
            return
        with path.open("rb") as handle:
            line = handle.readline(8_000_001)
            try:
                header = json.loads(line)
            except (ValueError, UnicodeDecodeError) as error:
                raise InvalidSource("invalid session header") from error
            if (not isinstance(header, dict) or not line.endswith(b"\n") or header.get("type") != "session"
                    or header.get("version") != 1 or not header.get("id")):
                raise InvalidSource("unsupported session header")
            stat = os.fstat(handle.fileno())
            store.register_activation(source_id, digest(header, stat.st_dev, stat.st_ino), stat.st_size, gate=gate)

    def read_job(self, job: dict[str, Any]) -> ClosedTurn:
        # Check the saved prefix even if later turns have been appended.
        self.validate_job(job)
        for turn in self.scan(job["path"]):
            if turn.job["job_id"] == job["job_id"] and turn.job["prefix_hash"] == job["prefix_hash"]:
                return turn
        raise InvalidSource("queued closed turn unavailable")

    def validate_job(self, job: dict[str, Any]) -> None:
        self._scan(job["path"], {**job, "scope_key": self.scope.key}, limit=job["position"])

    def activate(self, path: str | Path, store, *, gate=lambda: True) -> None:
        source_id = digest(str(Path(path).resolve()))
        cursor = store.cursor(source_id)
        if cursor is not None:
            self._scan(path, cursor)
            return
        self.register_activation(path, store, gate=gate)
        activation = store.activation(source_id)
        _, end = self._scan(path, limit=activation["position"])
        if end["generation"] != activation["generation"] or Path(path).stat().st_size < activation["position"]:
            raise InvalidSource("activation source replaced or truncated")
        # Existing closed QAs are context only, including unowned pre-plugin logs.
        store.enqueue(**end, jobs=[], previous_position=None, gate=gate)

    def collect(self, path: str | Path, store, *, gate=lambda: True) -> int:
        source_id = digest(str(Path(path).resolve()))
        cursor = store.cursor(source_id)
        if cursor is None:
            self.activate(path, store, gate=gate)
            return 0
        turns, end = self._scan(path, cursor)
        if end["position"] > cursor["position"]:
            store.enqueue(**end, jobs=[t.job for t in turns], previous_position=cursor["position"], gate=gate)
        return len(turns)
