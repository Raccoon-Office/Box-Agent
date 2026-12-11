"""Per-session optimistic concurrency checks for user-selected originals."""
from __future__ import annotations

import hashlib
import os
import stat
from pathlib import Path


def file_version(path: Path) -> tuple[int, int, str]:
    # User files may be replaced while a task runs. Never wait on pipes/devices
    # or follow a replacement link just to perform a version comparison.
    flags = os.O_RDONLY | getattr(os, 'O_NONBLOCK', 0) | getattr(os, 'O_NOFOLLOW', 0)
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise OSError('original is no longer a regular file')
    with os.fdopen(os.open(path, flags), 'rb') as stream:
        before = os.fstat(stream.fileno())
        limit = 100 * 1024 * 1024
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or before.st_size > limit:
            raise OSError('original is not a supported file')
        digest = hashlib.sha256()
        remaining = limit + 1
        while remaining:
            chunk = stream.read(min(1024 * 1024, remaining))
            if not chunk:
                break
            digest.update(chunk)
            remaining -= len(chunk)
        after = os.fstat(stream.fileno())
    if not remaining or (before.st_mtime_ns, before.st_size) != (after.st_mtime_ns, after.st_size):
        raise OSError('file changed while reading')
    return after.st_dev, after.st_ino, digest.hexdigest()


class AttachmentVersions:
    def __init__(self):
        self.selected: set[str] = set()
        self.observed: dict[str, tuple[int, int, str]] = {}

    def replace(self, paths):
        self.selected = set(paths)
        self.observed = {p: v for p, v in self.observed.items() if p in self.selected}

    def observe(self, target: Path):
        key = str(target)
        if key in self.selected:
            try:
                self.observed[key] = file_version(target)
            except OSError:
                self.observed.pop(key, None)

    def accept_written(self, target: Path, digest: str):
        key = str(target)
        if key in self.selected:
            try:
                version = file_version(target)
                if version[2] == digest:
                    self.observed[key] = version
            except OSError:
                pass

    def check_write(self, target: Path) -> str | None:
        key = str(target)
        if key not in self.selected:
            return None
        try:
            current = file_version(target)
        except OSError:
            return 'ATTACHMENT_EXTERNAL_CHANGED: Original file is missing or unreadable. Re-select it before saving; do not recreate or overwrite it.'
        baseline = self.observed.get(key)
        if baseline is None:
            return 'ATTACHMENT_READ_REQUIRED: Read the original file before writing. Do not request broader directory permission.'
        if current != baseline:
            return 'ATTACHMENT_EXTERNAL_CHANGED: Original file changed since it was read. Preserve it, inform the user, and read the latest version before applying edits again.'
        return None


def guard_unrestricted_tool(tool, target: Path, *, write: bool) -> str | None:
    """Conflict protection remains active when filesystem approval is bypassed."""
    versions = getattr(tool, '_attachment_versions', None)
    if versions is None or getattr(tool, '_perm', None) is not None:
        return None
    target = target.resolve()
    if write:
        return versions.check_write(target)
    versions.observe(target)
    return None


def record_unrestricted_write(tool, target: Path, digest: str | None = None):
    versions = getattr(tool, '_attachment_versions', None)
    if versions is not None and getattr(tool, '_perm', None) is None:
        target = target.resolve()
        versions.observed.pop(str(target), None)
        if digest:
            versions.accept_written(target, digest)


def attachment_baseline(tool, target: Path):
    versions = getattr(tool, '_attachment_versions', None)
    if versions is None:
        store = getattr(getattr(tool, '_perm', None), '_grant_store', None)
        versions = getattr(store, 'attachment_versions', None)
    return versions.observed.get(str(target.resolve())) if versions else None


def check_pinned_version(target: Path, baseline) -> str | None:
    if baseline is not None:
        try:
            if file_version(target) == baseline:
                return None
        except OSError:
            pass
        return 'ATTACHMENT_EXTERNAL_CHANGED: Original changed after this write transaction began. Preserve it, read the latest original, and start a new write transaction.'
    return None
