"""Canonical task and artifact lineage registry owned by Box-Agent."""

from __future__ import annotations

import hashlib
import json
import os
import stat
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any
from uuid import uuid4

from .events import ArtifactEvent
from .task_context import TaskContext, normalize_task_id


REGISTRY_SCHEMA_VERSION = 3


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _registry_path(workspace_dir: str | Path, task_id: str) -> Path:
    return (
        Path(workspace_dir).expanduser().resolve()
        / ".box-agent"
        / "task-registry"
        / "tasks"
        / f"{task_id}.json"
    )


def _read_record(path: Path) -> dict[str, Any] | None:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return payload if isinstance(payload, dict) else None


def _write_record(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    serialized = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    try:
        with temp_path.open("w", encoding="utf-8", newline="\n") as handle:
            handle.write(serialized)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, path)
    finally:
        try:
            temp_path.unlink(missing_ok=True)
        except OSError:
            pass


def _initial_record(
    context: TaskContext,
) -> dict[str, Any]:
    now = _now()
    return {
        "schema_version": REGISTRY_SCHEMA_VERSION,
        "session_id": context.session_id,
        "task_id": context.task_id,
        "current_turn_id": context.turn_id,
        "execution_status": "running",
        "created_at": now,
        "updated_at": now,
        "artifacts": [],
    }


def begin_task(
    workspace_dir: str | Path,
    context: TaskContext,
) -> Path:
    """Create or resume the canonical record for one logical task."""
    path = _registry_path(workspace_dir, context.task_id)
    payload = _read_record(path) or _initial_record(context)
    payload.update(
        {
            "schema_version": REGISTRY_SCHEMA_VERSION,
            "session_id": context.session_id,
            "task_id": context.task_id,
            "current_turn_id": context.turn_id,
            "execution_status": "running",
            "updated_at": _now(),
        }
    )
    payload.pop("delivery_status", None)
    payload.pop("artifact_root_dir", None)
    payload.setdefault("artifacts", [])
    _write_record(path, payload)
    return path


def finish_task(
    workspace_dir: str | Path,
    context: TaskContext,
    *,
    execution_status: str,
) -> Path:
    """Persist the terminal execution state without inferring delivery policy."""
    path = _registry_path(workspace_dir, context.task_id)
    payload = _read_record(path) or _initial_record(context)
    payload.update(
        {
            "schema_version": REGISTRY_SCHEMA_VERSION,
            "session_id": context.session_id,
            "task_id": context.task_id,
            "current_turn_id": context.turn_id,
            "execution_status": execution_status,
            "updated_at": _now(),
        }
    )
    payload.pop("delivery_status", None)
    payload.pop("artifact_root_dir", None)
    _write_record(path, payload)
    return path


def _content_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _file_stamp(info: os.stat_result) -> tuple[int, ...]:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


@lru_cache(maxsize=256)
def _presentation_sha256(path: Path, stamp: tuple[int, ...]) -> str:
    """Cache only stable reads. Always compare the digest with the current delivery."""
    digest = _content_sha256(path)
    if _file_stamp(path.stat()) != stamp:
        raise OSError("Presentation changed while hashing")
    return digest


def changed_presentation_files(workspace_dir: str | Path, context: TaskContext) -> list[str]:
    """Compare delivered decks with their active revisions once before a new turn."""
    if normalize_task_id(context.task_id) != context.task_id:
        return []
    root = Path(workspace_dir).expanduser().resolve()
    record = _read_record(_registry_path(root, context.task_id))
    if not record or record.get("session_id") != context.session_id or record.get("task_id") != context.task_id:
        return []

    artifacts = record.get("artifacts")
    if not isinstance(artifacts, list):
        return []
    decks = {}
    for item in artifacts:
        if not isinstance(item, dict) or not isinstance(item.get("rel_path"), str):
            continue
        path = Path(item["rel_path"])
        if path.anchor or ".." in path.parts or path.suffix.lower() not in {".pptx", ".html", ".htm"}:
            continue
        revisions = item.get("revisions")
        revision_id = item.get("current_revision_id")
        if not revision_id or not isinstance(revisions, list):
            continue
        for revision in reversed(revisions):
            if isinstance(revision, dict) and revision.get("artifact_revision_id") == revision_id:
                digest = revision.get("sha256")
                if isinstance(digest, str) and len(digest) == 64:
                    decks[path] = digest
                break

    # A standalone web page in a different directory is not a companion deck.
    folders = {path.parent for path in decks if path.suffix.lower() == ".pptx"}
    changed = []
    for path, expected in decks.items():
        if path.parent not in folders:
            continue
        target = root / path
        try:
            if target.resolve(strict=True) != target:
                continue
            info = target.stat()
            if not stat.S_ISREG(info.st_mode):
                continue
            if info.st_ino:
                actual = _presentation_sha256(target, _file_stamp(info))
            else:
                actual = _content_sha256(target)
        except (OSError, RuntimeError, ValueError):
            continue
        if actual != expected:
            changed.append(path.as_posix())
    return changed


@dataclass(frozen=True, slots=True)
class ArtifactLineage:
    artifact_id: str
    artifact_revision_id: str
    sha256: str
    manifest_path: str


def register_artifact_revision(
    workspace_dir: str | Path,
    context: TaskContext,
    artifact: ArtifactEvent,
) -> ArtifactLineage:
    """Register one emitted file and return stable artifact/revision ids."""
    registry_path = begin_task(
        workspace_dir,
        context,
    )
    payload = _read_record(registry_path) or _initial_record(context)
    rel_path = artifact.rel_path or artifact.filename
    artifact_key = f"{context.task_id}\0{rel_path}"
    artifact_id = f"artifact_{hashlib.sha256(artifact_key.encode()).hexdigest()[:24]}"
    try:
        content_sha256 = _content_sha256(Path(artifact.abs_path))
    except OSError:
        content_sha256 = artifact.sha256
    revision_key = f"{artifact_id}\0{content_sha256}\0{artifact.size}"
    revision_id = f"revision_{hashlib.sha256(revision_key.encode()).hexdigest()[:24]}"
    revision = {
        "artifact_revision_id": revision_id,
        "turn_id": context.turn_id,
        "sha256": content_sha256,
        "size": artifact.size,
        "produced_at": artifact.produced_at,
    }
    artifacts = payload.setdefault("artifacts", [])
    record = next(
        (
            item
            for item in artifacts
            if isinstance(item, dict) and item.get("artifact_id") == artifact_id
        ),
        None,
    )
    if record is None:
        record = {
            "artifact_id": artifact_id,
            "kind": artifact.kind,
            "filename": artifact.filename,
            "rel_path": rel_path,
            "mime": artifact.mime,
            "revisions": [],
        }
        artifacts.append(record)
    revisions = record.setdefault("revisions", [])
    if not any(
        isinstance(item, dict) and item.get("artifact_revision_id") == revision_id
        for item in revisions
    ):
        revisions.append(revision)
    record["current_revision_id"] = revision_id
    payload["updated_at"] = _now()
    _write_record(registry_path, payload)
    return ArtifactLineage(
        artifact_id=artifact_id,
        artifact_revision_id=revision_id,
        sha256=content_sha256,
        manifest_path=str(registry_path),
    )


__all__ = [
    "ArtifactLineage",
    "begin_task",
    "finish_task",
    "changed_presentation_files",
    "register_artifact_revision",
]
