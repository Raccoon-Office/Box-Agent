"""Original-file version checks used by the existing isolated Python write guard."""
from __future__ import annotations

import json

_KERNEL_ATTACHMENT_HELPERS = r'''
import hashlib as _box_attachment_hashlib
import stat as _box_attachment_stat

def _box_attachment_version(path):
    info = _box_guard_os.lstat(path)
    if not _box_attachment_stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise OSError('original is not a regular file')
    flags = _box_guard_os.O_RDONLY | getattr(_box_guard_os, 'O_NONBLOCK', 0) | getattr(_box_guard_os, 'O_NOFOLLOW', 0)
    with _box_guard_os.fdopen(_box_guard_os.open(path, flags), 'rb') as stream:
        before = _box_guard_os.fstat(stream.fileno())
        remaining = 100 * 1024 * 1024 + 1
        if not _box_attachment_stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or before.st_size >= remaining:
            raise OSError('unsupported original')
        digest = _box_attachment_hashlib.sha256()
        while remaining:
            chunk = stream.read(min(1024 * 1024, remaining))
            if not chunk:
                break
            digest.update(chunk)
            remaining -= len(chunk)
        after = _box_guard_os.fstat(stream.fileno())
    if not remaining or (before.st_mtime_ns, before.st_size) != (after.st_mtime_ns, after.st_size):
        raise OSError('original changed while reading')
    return (after.st_dev, after.st_ino, digest.hexdigest())

def _box_attachment_check(path, write):
    if getattr(_box_guard_sys, '_box_attachment_checking', False):
        return
    if not getattr(_box_guard_sys, '_box_attachment_versions', None):
        return
    if not isinstance(path, (str, bytes, _box_guard_os.PathLike)):
        return
    resolved = _box_guard_os.path.realpath(_box_guard_os.path.abspath(_box_guard_os.fsdecode(path)))
    versions = _box_guard_sys._box_attachment_versions
    if resolved not in versions:
        return
    if write and resolved in _box_guard_sys._box_attachment_written:
        return
    _box_guard_sys._box_attachment_checking = True
    try:
        try:
            current = _box_attachment_version(resolved)
        except OSError:
            if write:
                raise PermissionError('ATTACHMENT_EXTERNAL_CHANGED: Original file is missing or unreadable. Preserve it and re-select it before saving.')
            return
        if not write:
            versions[resolved] = current
            return
        baseline = versions[resolved]
        if baseline is None:
            raise PermissionError('ATTACHMENT_READ_REQUIRED: Read the original file before writing. Do not request directory access.')
        if tuple(baseline) != current:
            raise PermissionError('ATTACHMENT_EXTERNAL_CHANGED: Original changed after reading. Preserve it, inform the user, and read the latest version before editing again.')
        _box_guard_sys._box_attachment_written.add(resolved)
    finally:
        _box_guard_sys._box_attachment_checking = False
'''


def kernel_attachment_setup(versions):
    snapshot = {key: versions.observed.get(key) for key in versions.selected} if versions else {}
    return (_KERNEL_ATTACHMENT_HELPERS
            + f'\n_box_guard_sys._box_attachment_versions = {snapshot!r}\n'
            + '_box_guard_sys._box_attachment_written = set()\n'
            + '_box_guard_sys._box_attachment_checking = False\n')


KERNEL_ATTACHMENT_STATE = """
import json as _box_attachment_json
print(_box_attachment_json.dumps({
    path: None if path in _box_guard_sys._box_attachment_written else version
    for path, version in _box_guard_sys._box_attachment_versions.items()
}))
"""


def accept_kernel_versions(versions, snapshot, result):
    """Do not resurrect a revoked file or replace another concurrent observation."""
    try:
        data = json.loads(result[0]) if result[2] is None else {}
    except (ValueError, TypeError):
        data = {}
    for path in snapshot:
        if path not in versions.selected or versions.observed.get(path) != snapshot[path]:
            continue
        value = data.get(path)
        versions.observed.pop(path, None)
        if (isinstance(value, list) and len(value) == 3 and all(isinstance(v, int) for v in value[:2])
                and isinstance(value[2], str) and len(value[2]) == 64):
            versions.observed[path] = tuple(value)
