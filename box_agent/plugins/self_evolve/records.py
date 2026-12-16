"""Authoritative per-Skill JSON files. Callers serialize mutations with the user lock."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
from tempfile import NamedTemporaryFile

from .attribution import SkillVersion, fact_owner
from .models import EXTRACTOR_VERSION, EvidenceRejected, digest, fact_evidence_steps


def file_key(name: str) -> str:
    if re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,100}", name):
        return name
    return "~" + digest(name)


def atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = None
    try:
        with NamedTemporaryFile(dir=path.parent, prefix=".pending-", delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        if os.name == "posix":
            fd = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def eligible_observations(document: dict, owner: SkillVersion | None, barriers: set) -> list[dict]:
    """Return active, supported current revisions in the consolidator's stable order."""
    if owner and not owner.revision:
        return []
    # A QA barrier prevents replaying the raw turn. Stored facts have their own barriers.
    valid = {
        fid for fid, fact in document["facts"].items()
        if fact["status"] == "active" and fact["extractor_version"] == EXTRACTOR_VERSION
        and fact_owner(fact) == owner
        and ("fact", fid) not in barriers and ("evidence", fid) not in barriers
    }
    rows = []
    for oid, revisions in sorted(document["observations"].items()):
        row = revisions[-1]
        if (row["status"] == "active" and row["memory_type"] == "operation_experience"
                and ("observation", oid) not in barriers and fact_owner(row) == owner
                and row["fact_ids"] and valid.issuperset(row["fact_ids"])):
            rows.append(row)
    return rows


def ranked_observations(document: dict, owner: SkillVersion, barriers: set) -> list[dict]:
    """Combine support for identical advice without changing the underlying histories."""
    rows = {}
    evidence = {}
    for row in eligible_observations(document, owner, barriers):
        text = (row["scenario"] + row["content"]).strip()
        rows.setdefault(text, row)  # Eligible rows are ordered by observation ID.
        steps = evidence.setdefault(text, set())
        for fid in row["fact_ids"]:
            fact = document["facts"][fid]
            steps.update((fact["source_qa_id"], step) for step in fact_evidence_steps(fact))
    ranked = sorted(rows, key=lambda text: (-len(evidence[text]), rows[text]["observation_id"]))
    return [rows[text] for text in ranked]


def apply_operations(document: dict, operations: list[dict]) -> bool:
    """Apply prepared revisions, accepting a replay after an atomic rename."""
    changed = False
    for operation in operations:
        record = operation["record"]
        revisions = document["observations"].setdefault(record["observation_id"], [])
        index = operation["expected_revision"]
        new = {**record, "revision": index + 1, "change_reason": operation["reason"]}
        if index < len(revisions) and revisions[index] == new:
            continue
        if index != len(revisions):
            raise EvidenceRejected("observation_revision_conflict")
        revisions.append(new)
        changed = True
    return changed


class LocalRecords:
    def __init__(self, directory: Path):
        self.directory = directory

    def path(self, skill: str | None) -> Path:
        if skill is None:
            return self.directory / "unassigned.json"
        return self.directory / "skills" / (file_key(skill) + ".json")

    def load(self, skill: str | None) -> dict:
        try:
            return json.loads(self.path(skill).read_bytes())
        except FileNotFoundError:
            return {"skill": skill, "facts": {}, "observations": {}}

    def paths(self) -> list[Path]:
        paths = sorted((self.directory / "skills").glob("*.json"))
        unassigned = self.path(None)
        if unassigned.exists():
            paths.append(unassigned)
        return paths

    def documents(self):
        for path in self.paths():
            yield json.loads(path.read_bytes())

    def save(self, document: dict) -> None:
        payload = json.dumps(document, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
        atomic_write(self.path(document["skill"]), payload.encode())

    def commit(self, skill: str | None, facts: list[dict], operations: list[dict], store) -> None:
        doc = self.load(skill)
        changed = False
        for fact in facts:
            fid = fact["fact_id"]
            existing = doc["facts"].get(fid)
            if existing is not None:
                if any(existing.get(key) != value for key, value in fact.items()
                       if key not in {"status", "status_reason", "replacement_fact_ids"}):
                    raise EvidenceRejected("fact_id_conflict")
            else:
                store.check_publish(facts=[fact])
                doc["facts"][fid] = {**fact, "status": "active"}
                store.index_fact(fact)
                changed = True
        for op in operations:
            record = op["record"]
            if apply_operations(doc, [op]):
                store.check_publish(observations=[record])
                store.index_observation(doc["observations"][record["observation_id"]][-1])
                changed = True
        if changed:
            self.save(doc)
