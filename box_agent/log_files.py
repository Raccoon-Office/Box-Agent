"""File sinks for diagnostics that can contain private conversation data."""

from __future__ import annotations

import errno
import os
import stat
from pathlib import Path
from typing import Literal, TextIO


def make_private_log_dir(path: Path) -> None:
    """Create an owned log directory and tighten existing POSIX permissions."""
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    if os.name != "posix":
        return
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(descriptor)
        if info.st_uid != os.geteuid():
            raise PermissionError("Diagnostic directory is owned by another user")
        if stat.S_IMODE(info.st_mode) & 0o077:
            os.fchmod(descriptor, stat.S_IMODE(info.st_mode) & 0o700)
    finally:
        os.close(descriptor)


def _private_log_descriptor(path: str, flags: int) -> int:
    if os.name == "nt":
        import msvcrt

        from .desktop_memory.windows_files import WindowsFileAPI, validate_private_acl

        api = WindowsFileAPI()
        user = api.user_sid()
        handle = api.open_log(path, exclusive=bool(flags & os.O_EXCL), user=user)
        try:
            info = api.info(handle)
            if info.attributes & (stat.FILE_ATTRIBUTE_REPARSE_POINT | stat.FILE_ATTRIBUTE_DIRECTORY) or info.links != 1:
                raise PermissionError("Diagnostic destination must be a regular file with one link")
            try:
                validate_private_acl(*api.security(handle), user)
            except (OSError, ValueError) as exc:
                raise PermissionError("Could not verify a private diagnostic file ACL") from exc
            # open_osfhandle transfers ownership to the returned CRT descriptor.
            return msvcrt.open_osfhandle(handle, flags & (os.O_APPEND | os.O_BINARY) | os.O_WRONLY)
        except BaseException:
            api.close(handle)
            raise
    try:
        descriptor = os.open(
            path, flags | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0), 0o600,
        )
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise PermissionError("Diagnostic file is a symbolic link") from exc
        raise
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise PermissionError("Diagnostic destination must be a regular file with one link")
        if os.name == "posix":
            if info.st_uid != os.geteuid():
                raise PermissionError("Diagnostic file is owned by another user")
            if stat.S_IMODE(info.st_mode) & 0o077:
                # Older readers can keep using an open descriptor after chmod.
                raise PermissionError("Diagnostic file has group or other permissions")
    except BaseException:
        os.close(descriptor)
        raise
    return descriptor


def open_private_log(
    path: str | Path, mode: Literal["a", "x"], *, buffering: int = -1, errors: str | None = None,
) -> TextIO:
    """Open a diagnostic file after verifying access on the open descriptor."""
    return open(path, mode, encoding="utf-8", buffering=buffering, errors=errors, opener=_private_log_descriptor)


def _windows_trace_descriptor(path: str, flags: int) -> int:
    import _winapi
    import msvcrt

    # Append or create with inherited permissions; open the entry itself to reject links.
    # FILE_APPEND_DATA | FILE_READ_ATTRIBUTES, SHARE_READ | SHARE_WRITE, OPEN_ALWAYS, OPEN_REPARSE_POINT.
    handle = _winapi.CreateFile(path, 0x84, 3, 0, 4, 0x00200000, 0)
    try:
        descriptor = msvcrt.open_osfhandle(handle, os.O_BINARY | os.O_WRONLY)
    except BaseException:
        _winapi.CloseHandle(handle)
        raise
    try:
        info = os.fstat(descriptor)
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            raise PermissionError("Session trace destination must be a regular file with one link")
    except BaseException:
        os.close(descriptor)
        raise
    return descriptor


def open_session_trace(path: Path) -> TextIO:
    opener = _windows_trace_descriptor if os.name == "nt" else _private_log_descriptor
    return open(path, "a", encoding="utf-8", errors="backslashreplace", opener=opener)
