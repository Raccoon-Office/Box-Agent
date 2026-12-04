"""Disk admission and bounded metadata space for evaluation capture."""

from __future__ import annotations

import errno
import os
import tempfile
from pathlib import Path
from shutil import disk_usage
from typing import Any, Mapping


DEFAULT_MIN_FREE_DISK_BYTES = 2 * 1024**3
METADATA_RESERVE_BYTES = 1024**2


class InsufficientDiskSpace(OSError):
    def __init__(self, path: Path, free: int, required: int) -> None:
        super().__init__(errno.ENOSPC, f"Insufficient disk space: {free} bytes free; {required} required at {path}")
        self.details = {"kind": "insufficient_disk_space", "free_bytes": free,
                        "required_bytes": required, "path": str(path)}


def require_disk_space(path: Path, required_bytes: int, *, reserve_bytes: int = 0) -> None:
    if type(required_bytes) is not int or required_bytes < 0:
        raise ValueError("minimum free disk bytes must be a non-negative integer")
    if type(reserve_bytes) is not int or reserve_bytes < 0:
        raise ValueError("reserved disk bytes must be a non-negative integer")
    required_bytes += reserve_bytes
    existing = Path(path).resolve()
    while not existing.exists() and existing != existing.parent:
        existing = existing.parent
    free = disk_usage(existing).free
    if free < required_bytes:
        raise InsufficientDiskSpace(existing, free, required_bytes)


def io_error_details(error: OSError, operation: str) -> dict[str, Any]:
    return {"kind": "capture_io_error", "operation": operation,
            "errno": error.errno, "message": str(error)[:1000]}


def is_storage_exhaustion(error: Mapping[str, Any] | None) -> bool:
    return error is not None and (
        error.get("kind") == "insufficient_disk_space"
        or error.get("errno") in {errno.ENOSPC, errno.EDQUOT}
    )


class MetadataReserve:
    """Hold real blocks until bulk capture ends, then free them for final JSON."""

    def __init__(self, directory: Path, size: int = METADATA_RESERVE_BYTES) -> None:
        if type(size) is not int or size < 0:
            raise ValueError("metadata reserve size must be a non-negative integer")
        self._file = tempfile.TemporaryFile(dir=directory)
        try:
            remaining = size
            while remaining:
                chunk = min(64 * 1024, remaining)
                self._file.write(b"\0" * chunk)
                remaining -= chunk
            self._file.flush()
            os.fsync(self._file.fileno())
        except BaseException:
            self.release()
            raise

    def release(self) -> None:
        self._file.close()

    def __enter__(self) -> MetadataReserve:
        return self

    def __exit__(self, *exc: Any) -> None:
        self.release()
