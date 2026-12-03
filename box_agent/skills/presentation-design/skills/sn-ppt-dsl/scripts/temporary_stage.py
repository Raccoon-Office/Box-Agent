"""Stage capability-owned files without masking results on a retention denial."""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from functools import partial
from hashlib import sha256
from pathlib import Path
import shutil
from stat import FILE_ATTRIBUTE_REPARSE_POINT, S_ISDIR, S_ISREG
from tempfile import TemporaryDirectory, mkdtemp
from uuid import uuid4


_RETENTION_DENIAL = "CHAT_REFERENCE_PROTECTED"


def _retention_denied(error: PermissionError) -> bool:
    return str(error).startswith(_RETENTION_DENIAL + ":")


@contextmanager
def temporary_stage(*, prefix: str, cleanup_warnings: list[dict[str, str]], parent: Path | None = None,
                    ignore_cleanup_errors: bool = False, retained: set[Path] | None = None) -> Iterator[Path]:
    if retained is None:
        directory = TemporaryDirectory(prefix=prefix, dir=parent, ignore_cleanup_errors=ignore_cleanup_errors)
        path, cleanup = Path(directory.name), directory.cleanup
    else:
        # Publication may preserve a stage even when deleting it would otherwise be possible.
        path = Path(mkdtemp(prefix=prefix, dir=parent))
        cleanup = partial(shutil.rmtree, path, ignore_errors=ignore_cleanup_errors)
    try:
        yield path
    finally:
        if retained is None or path not in retained:
            try:
                cleanup()
            except PermissionError as exc:
                # An audit-hook denial occurs before the traversal error handler.
                if not _retention_denied(exc):
                    raise
                cleanup_warnings.append({"code": _RETENTION_DENIAL, "directory": str(path),
                                         "message": str(exc)})


def _plain_file_or_directory(path: Path) -> bool:
    """Return whether an owned entry is a directory, rejecting redirected entries."""
    status = path.lstat()
    if getattr(status, "st_file_attributes", 0) & FILE_ATTRIBUTE_REPARSE_POINT:
        raise ValueError(f"Staged publication cannot copy a redirected entry: {path}")
    if S_ISDIR(status.st_mode):
        return True
    if not S_ISREG(status.st_mode):
        raise ValueError(f"Staged publication requires ordinary files: {path}")
    return False


def _copy_verified(source: Path, target: Path) -> None:
    with source.open("rb") as original, target.open("xb") as copied:
        shutil.copyfileobj(original, copied)
    if sha256(source.read_bytes()).digest() != sha256(target.read_bytes()).digest():
        raise ValueError(f"Staged publication copy verification failed: {target}")


def publish_new_directory(source: Path, target: Path, *, commit_name: str, retained: set[Path],
                          warnings: list[dict[str, str]],
                          validate: Callable[[], None] | None = None) -> None:
    """Move an owned stage, or publish a verified copy while preserving a protected stage."""
    if (source.parent.parent != target.parent or not _plain_file_or_directory(source.parent)
            or not _plain_file_or_directory(source)):
        raise ValueError("Staged publication requires an owned directory beside the new destination")
    marker = source / commit_name
    if marker.parent != source or _plain_file_or_directory(marker):
        raise ValueError("Staged publication requires one commit marker file at its root")
    if target.exists() or target.is_symlink():
        raise FileExistsError(f"Staged publication destination already exists: {target}")
    try:
        source.rename(target)
    except PermissionError as exc:
        if not _retention_denied(exc):
            raise
        retained.add(source.parent)
        denial = str(exc)
    else:
        return

    target.mkdir()
    pending = [(source, target)]
    while pending:
        original, copied = pending.pop()
        for entry in original.iterdir():
            if entry == marker:
                continue
            child = copied / entry.name
            if _plain_file_or_directory(entry):
                child.mkdir()
                pending.append((entry, child))
            else:
                _copy_verified(entry, child)
    temporary_marker = target / f".{commit_name}.{uuid4().hex}.tmp"
    _copy_verified(marker, temporary_marker)
    if validate is not None:
        validate()
    temporary_marker.rename(target / commit_name)
    warnings.append({"code": _RETENTION_DENIAL, "action": "verified_copy",
                     "retained_source": str(source), "destination": str(target), "message": denial})
