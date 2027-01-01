"""Read closed Session Log turns; persist only cursors and extraction identities."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from itertools import groupby
from pathlib import Path
from typing import Any

from box_agent.session_log import KNOWN_EVENT_TYPES

from .attribution import SkillVersion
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
    step_skills: dict[int, SkillVersion | None] = field(default_factory=dict)


def join_prompt(parts: list[ClosedTurn], boundary: dict) -> ClosedTurn:
    """Keep source sequences intact. Tool steps restart at one on each continuation."""
    first, last = parts[0], parts[-1]
    job = {**first.job, **boundary, "end_seq": last.job["end_seq"], "closed_at": last.job["closed_at"],
           "end_reason": last.job["end_reason"], "closure_id": last.job["closure_id"]}
    if any(part.job.get("analytics_route") != job.get("analytics_route") for part in parts):
        job.pop("analytics_route", None)
    events, skills = [], {}
    for part in parts:
        offset = max(skills, default=0)
        skills.update({offset + step: owner for step, owner in part.step_skills.items()})
        for event in part.events:
            if offset and event["type"] == "tool/call" and original_event(event):
                data = event["data"]
                event = {**event, "data": {**data, "step": offset + data["step"]}}
            events.append(event)
    return ClosedTurn(job, first.header, tuple(events), skills)


class LogReader:
    def __init__(self, scope: Scope, *, allow_unowned: bool = False) -> None:
        self.scope = scope
        self.allow_unowned = allow_unowned

    def _scan(self, path: str | Path, cursor: dict | None = None, *,
              limit: int | None = None, attribution: bool = True,
              collect_after: int | None = None) -> tuple[list[ClosedTurn], dict]:
        path = Path(path).resolve()
        source_id, prefix = digest(str(path)), hashlib.sha256()
        turns, events = [], []
        prompt = []
        skills = SkillUsage() if attribution else None
        last_read = None
        step_skills = {}
        active, latest_user = None, None
        ownership = {}
        scope_valid = True
        prior_position = cursor["position"] if cursor else 0
        threshold = prior_position if collect_after is None else collect_after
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
                if kind == "experience/prompt_end":
                    if (prompt and data.get("scope") == self.scope.__dict__
                            and data.get("turn") == prompt[0].job["turn"] and active is None):
                        boundary = {"source_id": source_id, "generation": generation,
                                    "position": position, "prefix_hash": prefix.hexdigest()}
                        if position > threshold:
                            # Never pass recovery evidence to a different model service.
                            for _, group in groupby(prompt, key=lambda t: t.job["learning_route"]):
                                turns.append(join_prompt(list(group), boundary))
                    prompt = []
                    continue
                if kind == "user/message" and data.get("message", data).get("source", "user") == "user":
                    latest_user = event
                if kind == "experience/subjects":
                    ownership = data
                    if prompt and (data.get("prompt_turn") != prompt[0].job["turn"]
                                   or data.get("scope") != self.scope.__dict__):
                        prompt = []
                    if data.get("scope") != self.scope.__dict__:
                        if skills is not None and not self.allow_unowned:
                            skills = SkillUsage()
                            last_read = None
                            step_skills = {}
                        if active is not None:
                            scope_valid = False
                if skills is not None and (self.allow_unowned or ownership.get("scope") in (None, self.scope.__dict__)):
                    if kind == "tool/call" and active is not None and original_event(event):
                        step_skills.setdefault(data['step'], last_read)
                    use = skills.observe(event)
                    if use is not None:
                        last_read = use
                if kind == "turn/start":
                    if active is not None or type(data.get("turn")) is not int:
                        raise InvalidSource("invalid turn start")
                    active = data["turn"]
                    events = [latest_user] if latest_user else []
                    step_skills = {}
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
                         and ownership.get("backend") == "local-json"
                         and ownership.get("external_qa") is True and ownership.get("turn") == active
                         and scope_valid)
                deferred = owned and ownership.get("prompt_turn") is not None
                if public and (owned or self.allow_unowned) and (position > threshold or deferred):
                    job = {**boundary, "path": str(path), "session_id": header["id"], "turn": active,
                           "start_seq": events[0]["seq"], "end_seq": event["seq"],
                           "scope": self.scope.__dict__, "learning_route": ownership.get("learning_route"),
                           "job_id": digest(source_id, generation, active, event["seq"]),
                           "qa_id": "QA-" + digest(self.scope.key, header["id"], active),
                           "closed_at": event.get("time", 0),
                           "closure_id": digest(header["id"], active, event["seq"], data),
                           "end_reason": data.get("reason", {})}
                    if owned and "request_session_id" in ownership:
                        job["request_session_id"] = ownership["request_session_id"]
                    if ownership.get("analytics_route"):
                        job["analytics_route"] = ownership["analytics_route"]
                    target = prompt if deferred else turns
                    target.append(ClosedTurn(job, header, tuple(events), step_skills))
                active, events, latest_user = None, [], None
            if not cursor_seen:
                raise InvalidSource("source truncated or cursor prefix unavailable")
        return turns, boundary

    def scan(self, path: str | Path, cursor: dict | None = None) -> list[ClosedTurn]:
        return self._scan(path, cursor)[0]

    def collect(self, path: str, store) -> None:
        path = str(Path(path).resolve())
        while True:
            cursor = store.sources()[path]
            turns, boundary = self._scan(path, cursor)
            boundary["scope_key"] = self.scope.key
            if boundary == cursor or store.enqueue_closed(path, cursor, boundary, turns):
                return

    def read_job(self, job: dict[str, Any]) -> ClosedTurn:
        # A later run may already be appending to this log. Only the queued
        # durable prefix can supply evidence or attribution for this QA.
        turns, _ = self._scan(job["path"], {**job, "scope_key": self.scope.key}, limit=job["position"],
                              attribution=True, collect_after=job["position"] - 1)
        for turn in reversed(turns):
            if (turn.job["job_id"] == job["job_id"] and turn.job["prefix_hash"] == job["prefix_hash"]
                    and turn.job.get("learning_route") == job.get("learning_route")):
                return turn
        raise InvalidSource("queued closed turn unavailable")

    def validate_job(self, job: dict[str, Any]) -> None:
        self._scan(job["path"], {**job, "scope_key": self.scope.key}, limit=job["position"], attribution=False)
