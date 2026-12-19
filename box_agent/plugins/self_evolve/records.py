"""Authoritative per-Skill JSON files. Callers serialize mutations with the user lock."""

from __future__ import annotations

import json
import os
from contextlib import contextmanager
from pathlib import Path
import re
from struct import Struct
from tempfile import NamedTemporaryFile
from urllib.parse import quote

from .attribution import UNVERSIONED, SkillVersion, fact_owner
from .models import EXTRACTOR_VERSION, EvidenceRejected, digest, fact_evidence_steps, wall_clock_ns
from .store import lock_file, unlock_file

MAX_ITEMS = 10
MAX_ITEM_CHARS = 100
_COPY_EPOCH = Struct(">QQ")  # Generation and its reset time in nanoseconds.


def file_key(name: str) -> str:
    if re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,100}", name):
        return name
    return "~" + digest(name)


# Without the Windows long-path opt-in a full path (directories included) must
# stay below MAX_PATH (260, terminator included); directories below 248.
WINDOWS_MAX_PATH = 260
_WINDOWS_FILENAME_EXCED_RANGE = 206


def _windows_io_path(absolute: str) -> str:
    """Use extended paths for private I/O without changing the on-disk layout."""
    if absolute.startswith(("\\\\?\\", "\\\\.\\")):
        return absolute
    if absolute.startswith("\\\\"):
        return "\\\\?\\UNC\\" + absolute[2:]
    return "\\\\?\\" + absolute


def storage_path(directory: Path) -> Path:
    if os.name == "nt":
        return Path(_windows_io_path(os.path.abspath(directory)))
    return directory


class PathTooLong(OSError):
    """Reported as ``self_evolve.degraded`` with ``reason="path_too_long"``."""

    code = "path_too_long"


def path_error(path: Path, error: OSError, *, windows: bool = os.name == "nt") -> OSError:
    """Name the Windows path-length failure that otherwise reads as a missing file."""
    if isinstance(error, PathTooLong) or not windows:
        return error
    length = len(os.fspath(Path(path).absolute()))
    # Long paths surface as ERROR_FILENAME_EXCED_RANGE or as a missing directory.
    if (getattr(error, "winerror", None) == _WINDOWS_FILENAME_EXCED_RANGE
            or isinstance(error, FileNotFoundError) and length >= WINDOWS_MAX_PATH - 12):
        return PathTooLong(error.errno, f"Windows path too long ({length} characters)", os.fspath(path))
    return error


def atomic_write(path: Path, data: bytes) -> None:
    try:
        _atomic_write(path, data)
    except OSError as error:
        raise path_error(path, error) from error


def _atomic_write(path: Path, data: bytes) -> None:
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


def recorded_version(doc: dict) -> str | None:
    # Older files recorded the version only on individual facts.
    return doc.get("base_revision") or next((o.revision for f in doc["facts"].values() if (o := fact_owner(f))), None)


def current_fact(document: dict, fact: dict) -> bool:
    """An old queued result must not cross an upgrade, including an A -> B -> A rollback."""
    revision = document.get("base_revision")
    if not revision:
        return True
    owner = fact_owner(fact)
    if owner is None or owner.revision != revision:
        return False
    if "base_generation" in fact:
        return fact["base_generation"] == document.get("base_generation", 0)
    # Older records predate generation-aware receipts.
    return fact["occurred_at"] >= document.get("reset_at", 0)


def eligible_observations(document: dict, owner: SkillVersion | None, invalidated: set[str]) -> list[dict]:
    """Return active, supported current revisions in the consolidator's stable order."""
    if owner and not owner.revision:
        return []
    valid = {
        fid for fid, fact in document["facts"].items()
        if fact["status"] == "active" and fact["extractor_version"] == EXTRACTOR_VERSION
        and fact_owner(fact) == owner and fid not in invalidated
    }
    rows = []
    for _, revisions in sorted(document["observations"].items()):
        row = revisions[-1]
        if (row["status"] == "active" and row["memory_type"] == "operation_experience"
                and fact_owner(row) == owner
                and row["fact_ids"] and valid.issuperset(row["fact_ids"])):
            rows.append(row)
    return rows


def _best(document: dict, candidates: list[dict]) -> list[dict]:
    """The same ten suggestions, with their evidence, are stored, learned and published."""
    rows = {}
    evidence = {}
    for row in candidates:
        text = row["scenario"] + row["content"]
        if len(text) > MAX_ITEM_CHARS or len(text.splitlines()) != 1:
            continue
        text = text.strip()
        if text in rows:
            ids = dict.fromkeys([*rows[text]["fact_ids"], *row["fact_ids"]])
            rows[text] = {**rows[text], "fact_ids": list(ids)}
        else:
            rows[text] = row
        steps = evidence.setdefault(text, set())
        for fid in row["fact_ids"]:
            fact = document["facts"][fid]
            steps.update((fact["source_qa_id"], step) for step in fact_evidence_steps(fact))
    ranked = sorted(rows, key=lambda text: (-len(evidence[text]), rows[text]["observation_id"]))
    return [rows[text] for text in ranked[:MAX_ITEMS]]


def ranked_observations(document: dict, owner: SkillVersion | None, invalidated: set[str]) -> list[dict]:
    return _best(document, eligible_observations(document, owner, invalidated))


def compact_observations(document: dict) -> bool:
    """Drop excess advice and evidence used only by discarded entries."""
    histories = document["observations"]
    if not histories:
        return False
    active = [h[-1] for _, h in sorted(histories.items()) if h[-1]["status"] == "active"]
    best = _best(document, active)
    if len(best) == len(active) and sum(map(len, histories.values())) <= MAX_ITEMS:
        return False
    retained = {row["observation_id"]: [row] for row in best}
    for oid, history in histories.items():
        if len(retained) == MAX_ITEMS:
            break
        if history[-1]["status"] != "active":
            retained[oid] = [history[-1]]
    used = {fid for history in retained.values() for fid in history[-1]["fact_ids"]}
    for history in histories.values():
        for row in history:
            for fid in row["fact_ids"]:
                if fid not in used:
                    document["facts"].pop(fid, None)
    document["observations"] = retained
    return True


def apply_operations(document: dict, operations: list[dict]) -> bool:
    """Apply prepared revisions, accepting a replay after an atomic rename."""
    changed = False
    for operation in operations:
        record = operation["record"]
        revisions = document["observations"].setdefault(record["observation_id"], [])
        index = operation["expected_revision"]
        new = {**record, "revision": index + 1, "change_reason": operation["reason"]}
        if new in revisions:
            continue
        if index != (revisions[-1]["revision"] if revisions else 0):
            raise EvidenceRejected("observation_revision_conflict")
        revisions.append(new)
        changed = True
    return changed


def version_folder(version: str) -> str:
    encoded = "v-" + quote(version, safe="")
    return encoded if len(encoded) <= 255 else "h-" + digest(version)


def _drop_other_versions(document: dict, revision: str, copies: set[Path]) -> bool:
    """Keep only the selected version's facts, advice and published copies."""
    folder = version_folder(revision)
    stale = {p for p in copies if p.parent.name != folder}
    for path in stale:
        path.unlink(missing_ok=True)
    copies.difference_update(stale)
    facts = document["facts"]
    keep_facts = {fid: f for fid, f in facts.items() if (o := fact_owner(f)) is not None and o.revision == revision}
    histories = document["observations"]
    keep_rows = {oid: h for oid, h in histories.items()
                 if (o := fact_owner(h[-1])) is not None and o.revision == revision}
    if len(keep_facts) == len(facts) and len(keep_rows) == len(histories):
        return bool(stale)
    document["facts"], document["observations"] = keep_facts, keep_rows
    return True


class LocalRecords:
    def __init__(self, directory: Path):
        self.directory = storage_path(directory)

    def path(self, skill: str | None) -> Path:
        if skill is None:
            return self.directory / "unassigned.json"
        return self.directory / "skills" / (file_key(skill) + ".json")

    def load(self, skill: str | None) -> dict:
        try:
            return json.loads(self.path(skill).read_bytes())
        except FileNotFoundError:
            return {"skill": skill, "facts": {}, "observations": {}}

    @contextmanager
    def locked(self, record_path: Path):
        # A version switch can happen while a model request is running. Only
        # serialize the local file changes, never wait on that model request.
        path = record_path.with_suffix(".lock")
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            fd = os.open(path, os.O_CREAT | os.O_RDWR | getattr(os, "O_BINARY", 0), 0o600)
        except OSError as error:
            raise path_error(path, error) from error
        try:
            # Wait as long as another process holds the Skill, on every OS:
            # giving up would silently skip a save, sync or withdrawal.
            lock_file(fd, blocking=True)
            try:
                yield fd
            finally:
                unlock_file(fd)
        finally:
            os.close(fd)

    @staticmethod
    def copy_seen_at(fd: int, seen: int = 0) -> int:
        """Record published-copy reads without loading the JSON or touching the copy.

        The existing per-Skill lock serializes this timestamp across processes.
        Leave byte zero for the Windows range lock. Older empty locks are valid.
        """
        os.lseek(fd, 1, os.SEEK_SET)
        stamp = os.read(fd, 8)
        previous = int.from_bytes(stamp, "big")
        if seen > previous:
            os.lseek(fd, 1, os.SEEK_SET)
            if os.write(fd, seen.to_bytes(8, "big")) != 8:
                raise OSError("Incomplete Skill confirmation timestamp")
        return previous

    @staticmethod
    def copy_epoch(fd: int, epoch: tuple[int, int] | None = None) -> tuple[int, int]:
        """Cache the published generation and reset boundary after the confirmation timestamp."""
        os.lseek(fd, 9, os.SEEK_SET)
        if epoch is None:
            data = os.read(fd, _COPY_EPOCH.size)
            return _COPY_EPOCH.unpack(data.ljust(_COPY_EPOCH.size, b"\0"))
        if os.write(fd, _COPY_EPOCH.pack(*epoch)) != _COPY_EPOCH.size:
            raise OSError("Incomplete Skill generation")
        return epoch

    def select_version(self, doc: dict, revision: str, copies: set[Path],
                       sampled: tuple[int, int] | None = None, *, lock_fd: int | None = None,
                       origin: str | None = None, market: bool = False) -> str | None:
        """Called under the Skill lock. A change resets the entire method, including rollback.

        ``sampled`` is the (start, end) wall-clock window in which the caller read
        the Skill catalog. Overlapping reads can return in either order. Only
        a read started after the last confirmation may clear another version.
        Never give a pre-reset sample the new generation, even after rollback
        to a version with the same name.
        """
        if sampled is not None and sampled[0] <= doc.get("generation_started_ns", 0):
            return None
        current = recorded_version(doc)
        # An installer may remove its marker for a while. A lower-priority
        # frontmatter version from that same installation cannot replace it.
        if not market and origin and origin in doc.get("market_origins", ()):
            return None
        if current and revision == UNVERSIONED:
            revision = current
        confirmed = doc.get("version_seen_at", 0)
        if lock_fd is not None:
            confirmed = max(confirmed, self.copy_seen_at(lock_fd))
        if current and current != revision and sampled is not None and confirmed >= sampled[0]:
            return None
        changed = False
        if doc.get("base_revision") != revision:
            if current and current != revision:
                for path in copies:
                    path.unlink(missing_ok=True)
                copies.clear()
                doc.pop("last_qa_id", None)
                doc.pop("market_origins", None)
                reset = wall_clock_ns()
                doc.update(facts={}, observations={}, reset_at=reset // 1_000_000, generation_started_ns=reset,
                           base_generation=doc.get("base_generation", 0) + 1)
            doc["base_revision"] = revision
            changed = True
        if market and origin and origin not in doc.setdefault("market_origins", []):
            doc["market_origins"].append(origin)
            changed = True
        changed |= _drop_other_versions(doc, revision, copies)
        if sampled is not None and sampled[1] > confirmed:
            doc["version_seen_at"] = sampled[1]
            changed = True
        if changed:
            self._write(doc)
        return revision

    def paths(self) -> list[Path]:
        paths = sorted((self.directory / "skills").glob("*.json"))
        unassigned = self.path(None)
        if unassigned.exists():
            paths.append(unassigned)
        return paths

    def documents(self):
        for path in self.paths():
            yield json.loads(path.read_bytes())

    def save(self, document: dict) -> bool:
        with self.locked(self.path(document["skill"])):
            current = self.load(document["skill"])
            if (current.get("reset_at") != document.get("reset_at")
                    or current.get("base_generation", 0) != document.get("base_generation", 0)):
                return False
            # A pending write must not undo a later confirmation of the same version.
            if current.get("version_seen_at", 0) > document.get("version_seen_at", 0):
                if current.get("base_revision") != document.get("base_revision"):
                    return False
                document["version_seen_at"] = current["version_seen_at"]
            if "market_origins" in current:
                document["market_origins"] = current["market_origins"]
            self._write(document)
            return True

    def _write(self, document: dict) -> None:
        compact_observations(document)
        self._persist(document)

    def _persist(self, document: dict) -> None:
        payload = json.dumps(document, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
        atomic_write(self.path(document["skill"]), payload.encode())

    def load_for_sync(self, path: Path) -> dict:
        """Migrate legacy files under the same Skill lock used for publication."""
        doc = json.loads(path.read_bytes())
        if compact_observations(doc):
            self._persist(doc)
        return doc

    def commit(self, skill: str | None, facts: list[dict], operations: list[dict], store) -> list[dict]:
        doc = self.load(skill)
        invalidated = store.invalidated_fact_ids()
        changed = compact_observations(doc)
        for fact in facts:
            if not current_fact(doc, fact):
                continue
            fid = fact["fact_id"]
            existing = doc["facts"].get(fid)
            if existing is not None:
                if any(existing.get(key) != value for key, value in fact.items()
                       if key not in {"status", "status_reason", "replacement_fact_ids"}):
                    raise EvidenceRejected("fact_id_conflict")
            else:
                if fid in invalidated:
                    raise EvidenceRejected("invalidated_fact")
                doc["facts"][fid] = {**fact, "status": "active"}
                changed = True
        accepted = []
        for op in operations:
            record = op["record"]
            if doc.get("base_revision") and not set(record["fact_ids"]).issubset(doc["facts"]):
                continue
            accepted.append(op)
            if apply_operations(doc, [op]):
                if invalidated.intersection(record["fact_ids"]):
                    raise EvidenceRejected("invalidated_evidence")
                changed = True
        if changed and not self.save(doc):
            return []
        return [op for op in accepted if op["record"]["observation_id"] in doc["observations"]]
