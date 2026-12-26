"""Hard-delete selected sessions, never the workspace referenced by its log."""

import os
import re
import shutil
from collections import defaultdict
from collections.abc import Callable, Iterator
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path

from box_agent.session_log import (
    SessionHeaderIncomplete, SessionLogCorrupted, SessionLogInUseError, _normalize_cwd, lock_session_directory,
    read_session_header, run_on_session_loop, session_directory,
)
from box_agent.user_paths import box_agent_home


class ChildSessionError(ValueError):
    """Only the owning conversation can delete child logs."""


@dataclass(frozen=True)
class SessionRecord:
    directory: Path
    session_id: str
    parent: str | None
    cwd: str

    @classmethod
    def read(cls, directory: Path) -> "SessionRecord":
        header = read_session_header(directory)
        parent = header.get("parentSession")
        if parent is not None and (not isinstance(parent, str) or not parent):
            raise SessionLogCorrupted("Invalid parent session")
        return cls(directory, header["id"], parent, _normalize_cwd(header["cwd"]))


def _roots() -> tuple[Path, Path]:
    home = box_agent_home()
    roots = home / "sessions", home / "recovered-sessions"
    if any(root.is_symlink() for root in roots):
        raise SessionLogCorrupted("Invalid session storage root")
    return roots


def collect_session_tree(session_id: str, bound: set[str]) -> list[SessionRecord]:
    """Read headers only. The visible list omits empty sessions and descendants."""
    roots = _roots()
    tree = []
    for root in roots:
        directory = session_directory(root, session_id)
        try:
            directory.lstat()
        except FileNotFoundError:
            continue
        try:
            record = SessionRecord.read(directory)
        except FileNotFoundError as exc:
            raise SessionLogCorrupted("Missing or unsafe session log") from exc
        if record.session_id != session_id or tree:
            raise SessionLogCorrupted("Ambiguous session identity")
        if record.parent:
            raise ChildSessionError(session_id)
        tree.append(record)
    if not tree:
        return []

    children = defaultdict(list)
    for directory in _directories():
        if directory == tree[0].directory:
            continue
        try:
            record = SessionRecord.read(directory)
        except (FileNotFoundError, ValueError):
            continue  # Unrelated damaged logs must not block a single-session delete.
        if record.parent:
            children[record.parent].append(record)

    # Parents precede descendants, so interrupted cleanup can retry leaf first.
    seen = {session_id}
    for parent in tree:
        for child in children.get(parent.session_id, ()):
            if child.session_id in seen or child.cwd != parent.cwd:
                raise SessionLogCorrupted("Conflicting child session ownership")
            seen.add(child.session_id)
            tree.append(child)
    _check_writers(tree, bound)
    return tree


def _directories() -> Iterator[Path]:
    for root in _roots():
        try:
            directories = list(root.iterdir())
        except FileNotFoundError:
            continue
        for directory in directories:
            if re.fullmatch("[0-9a-f]{64}", directory.name):
                yield directory


def _workspace_record(directory: Path, creating_elsewhere: Callable[[Path], bool] | None) -> SessionRecord | None:
    try:
        return SessionRecord.read(directory)
    except (FileNotFoundError, SessionHeaderIncomplete):
        pass

    # mkdir precedes the writer lock, and the header is written afterwards.
    # Check live bindings on their owning loop, including creations that
    # started after the scan. Never trust an unverified restore or symlink.
    header = directory / "session.jsonl"
    marker = directory / ".writer.lock"
    if (directory.is_symlink() or not directory.is_dir()
            or header.is_symlink() or marker.is_symlink()):
        raise SessionLogCorrupted("Unsafe session directory")
    if creating_elsewhere is not None and run_on_session_loop(creating_elsewhere, directory):
        return None
    # A sub-agent can be between mkdir and lock acquisition. Its project
    # is still unknown, so don't skip it or create a lock on its behalf.
    if not marker.exists() and not header.exists():
        raise SessionLogInUseError("Session creation not yet confirmed")
    if marker.is_file():
        try:
            with lock_session_directory(directory):
                return SessionRecord.read(directory)
        except SessionLogInUseError as busy:
            # A completed binding keeps the lock. Its header may have
            # become readable while we checked the live bindings.
            try:
                return SessionRecord.read(directory)
            except (FileNotFoundError, SessionHeaderIncomplete):
                raise busy from None
    return SessionRecord.read(directory)


def collect_workspace_sessions(
    cwd: str, bound: set[str], creating_elsewhere: Callable[[Path], bool] | None = None,
) -> list[SessionRecord]:
    """Include empty, hidden and orphaned logs. Never follow a cross-project edge."""
    records = []
    for directory in _directories():
        try:
            record = _workspace_record(directory, creating_elsewhere)
        except (FileNotFoundError, ValueError) as exc:
            raise SessionLogCorrupted("Cannot establish session ownership") from exc
        if record is not None:
            records.append(record)
    selected = [record for record in records if record.cwd == cwd]
    ids = {record.session_id for record in selected}
    if len(ids) != len(selected):
        raise SessionLogCorrupted("Duplicate session identity")
    for record in records:
        if record.cwd != cwd and (record.session_id in ids or record.parent in ids):
            raise SessionLogCorrupted("Conflicting session ownership")
    foreign = {record.session_id for record in records if record.cwd != cwd}
    if any(record.parent in foreign for record in selected):
        raise SessionLogCorrupted("Conflicting parent session ownership")
    _check_writers(selected, bound)
    return selected


def _check_writers(records: list[SessionRecord], bound: set[str]) -> None:
    # Sub-agents can own writers outside the ACP registry. Reject these before
    # closing idle runtimes. Reacquire all locks together for the actual detach.
    for record in records:
        if record.session_id not in bound:
            with lock_session_directory(record.directory):
                pass


_SINGLE_STAGE = re.compile(r"\.deleting-([0-9a-f]{64})(?:-([0-9a-f]{64}))?")


def _stage_belongs_to(stage: Path, cwd: str, *, tagged: bool) -> bool:
    """Legacy stages need intact headers. A tag survives partial physical removal."""
    owners = set()
    for directory in stage.iterdir():
        if (not re.fullmatch("[0-9a-f]{64}", directory.name)
                or directory.is_symlink() or not directory.is_dir()):
            raise SessionLogCorrupted("Unexpected detached session")
        try:
            owners.add(SessionRecord.read(directory).cwd)
        except FileNotFoundError as exc:
            header = directory / "session.jsonl"
            if not tagged or header.is_symlink() or header.exists():
                raise SessionLogCorrupted("Unknown detached session ownership") from exc
    if not tagged and cwd not in owners:
        return False
    if owners - {cwd}:
        raise SessionLogCorrupted("Conflicting detached session ownership")
    return True


def _pending_deletions(root: Path, digest: str, *, cwd: str | None) -> Iterator[tuple[Path, Path]]:
    """Return the current and retry-safe paths, matched by parent ID or cwd."""
    try:
        entries = os.scandir(root)
    except FileNotFoundError:
        return
    with entries:
        for entry in entries:
            match = _SINGLE_STAGE.fullmatch(entry.name)
            if not match:
                continue
            session, owner = match.groups()
            if cwd is None and session != digest:
                continue
            if cwd is not None and owner is not None and owner != digest:
                continue
            if not entry.is_dir(follow_symlinks=False):
                raise SessionLogCorrupted("Unsafe deletion directory")
            stage = Path(entry.path)
            if cwd is not None:
                if not _stage_belongs_to(stage, cwd, tagged=owner is not None):
                    continue
                if owner is None:
                    yield stage, stage.with_name(f"{stage.name}-{digest}")
                    continue
            yield stage, stage


def remove_session_tree(tree: list[SessionRecord], *, stored_id: str | None, cwd: str | None) -> None:
    if (stored_id is None) == (cwd is None):
        raise ValueError("Specify exactly one of stored_id or cwd")
    # Keep detached directories outside the normal lookup namespace. A retry
    # can finish physical cleanup even when the parent has already been moved.
    roots = _roots()
    # Encode ownership outside the tree: rmtree can remove session.jsonl before
    # failing. A later workspace purge still needs to identify these remnants.
    if stored_id is not None:
        digest = session_directory(roots[0], stored_id).name
        name = f".deleting-{digest}"
        if tree:
            name += "-" + session_directory(roots[0], tree[0].cwd).name
    else:
        assert cwd is not None
        digest = session_directory(roots[0], cwd).name
        name = f".deleting-cwd-{digest}"
    staging = {root: root / name for root in roots}
    pending = []
    if cwd is not None or not tree:
        for root in roots:
            pending.extend(_pending_deletions(root, digest, cwd=cwd))
    if any(path.is_symlink() for path in staging.values()):
        raise SessionLogCorrupted("Unsafe deletion directory")
    with ExitStack() as locks:
        for record in tree:
            locks.enter_context(lock_session_directory(record.directory))
            if SessionRecord.read(record.directory) != record:
                raise SessionLogCorrupted("Session changed during deletion")
        # Finish previous deletes before detaching any new logs. Tag older
        # stages first so another partial rmtree cannot erase their ownership.
        for path, tagged in pending:
            if path != tagged:
                path.rename(tagged)
            shutil.rmtree(tagged)
        if cwd is None and not tree:
            return
        # Detach everything before unlinking anything. On a failed rename restore
        # earlier moves under the same locks, never overwriting a replacement.
        with ExitStack() as rollback:
            for record in reversed(tree):
                directory = record.directory
                target = staging[directory.parent]
                target.mkdir(mode=0o700, exist_ok=True)
                detached = directory.rename(target / directory.name)
                rollback.callback(_restore_directory, detached, directory)
            rollback.pop_all()
    for path in staging.values():
        try:
            path.lstat()
        except FileNotFoundError:
            continue
        shutil.rmtree(path)


def _restore_directory(detached: Path, original: Path) -> None:
    if not original.exists() and not original.is_symlink():
        detached.rename(original)
