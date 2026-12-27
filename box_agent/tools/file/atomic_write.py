"""Keep unfinished writes private and preserve access rights across replacement."""

from __future__ import annotations

from contextlib import contextmanager
import errno
import os
from pathlib import Path
import stat
import sys
from typing import BinaryIO, Iterator
from uuid import uuid4


def _darwin_acl(destination: int, source: int | None) -> None:
    """Copy the extended ACL or clear entries inherited from the staging directory."""
    import ctypes

    libc = ctypes.CDLL(None, use_errno=True)
    libc.acl_get_fd.restype = libc.acl_init.restype = ctypes.c_void_p
    acl = libc.acl_get_fd(source) if source is not None else None
    if not acl:
        if source is not None and ctypes.get_errno() != errno.ENOENT:
            raise OSError(ctypes.get_errno(), "Cannot read the original ACL")
        acl = libc.acl_init(0)
        if not acl:
            raise OSError(ctypes.get_errno(), "Cannot allocate an empty ACL")
    try:
        if libc.acl_set_fd(destination, ctypes.c_void_p(acl)) != 0:
            raise OSError(ctypes.get_errno(), "Cannot preserve file access restrictions")
    finally:
        libc.acl_free(ctypes.c_void_p(acl))


def _access_acl(destination: int, source: int | None = None) -> None:
    if sys.platform == "darwin":
        _darwin_acl(destination, source)
    elif sys.platform.startswith("linux"):
        key = "system.posix_acl_access"
        if source is not None:
            try:
                acl = os.getxattr(source, key)
            except OSError as exc:
                if exc.errno not in (errno.ENODATA, errno.ENOTSUP):
                    raise
            else:
                os.setxattr(destination, key, acl)
                return
        try:
            os.removexattr(destination, key)
        except OSError as exc:
            if exc.errno not in (errno.ENODATA, errno.ENOTSUP):
                raise


def open_draft(path: Path, *, append: bool = False) -> BinaryIO:
    """Create privately or append to an existing draft without recreating it."""
    if append:
        flags = os.O_WRONLY | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
        return os.fdopen(os.open(path, flags), "ab")

    stream = open(path, "xb", opener=lambda name, flags: os.open(name, flags, 0o600))
    try:
        _access_acl(stream.fileno())
    except OSError:
        stream.close()
        path.unlink(missing_ok=True)
        raise
    return stream


@contextmanager
def draft_bytes(target: Path, data: bytes) -> Iterator[Path]:
    path = target.with_name(f".box-patch-{uuid4().hex}.tmp")
    stream = open_draft(path)
    try:
        with stream:
            if stream.write(data) != len(data):
                raise OSError("Incomplete file write.")
            stream.flush()
            os.fsync(stream.fileno())
        yield path
    finally:
        path.unlink(missing_ok=True)


def replace_preserving_access(draft: Path, target: Path) -> None:
    """Apply the current original's access policy before publishing the new inode."""
    if os.name != "posix":
        os.replace(draft, target)
        return
    try:
        existing = target.lstat()
    except FileNotFoundError:
        existing = None
    # A workspace output may be a FIFO. Never open it to read metadata.
    if existing is None or not stat.S_ISREG(existing.st_mode):
        os.replace(draft, target)
        return
    flags = os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW
    with os.fdopen(os.open(target, flags), "rb") as current, os.fdopen(os.open(draft, flags), "rb") as pending:
        fd = pending.fileno()
        original = os.fstat(current.fileno())
        staged = os.fstat(fd)
        if not os.path.samestat(existing, original):
            raise OSError("The original changed before replacement. Read it again before saving.")
        if not stat.S_ISREG(staged.st_mode) or staged.st_nlink != 1:
            raise OSError("Expected a private draft")
        if staged.st_dev != original.st_dev:
            raise OSError(errno.EXDEV, "Stage the replacement on the target volume")
        if staged.st_uid != original.st_uid:
            raise PermissionError("Cannot replace a file owned by another user. Save a separate copy.")
        if staged.st_gid != original.st_gid:
            os.fchown(fd, -1, original.st_gid)
        try:
            _access_acl(fd, current.fileno())
            # Never transfer setuid/setgid privileges to newly generated content.
            os.fchmod(fd, stat.S_IMODE(original.st_mode) & 0o777)
            os.replace(draft, target)
        except OSError:
            # Keep a failed or cross-volume transaction private until retry or abort.
            try:
                _access_acl(fd)
                os.fchmod(fd, 0o600)
            except OSError:
                draft.unlink(missing_ok=True)
                raise
            raise
