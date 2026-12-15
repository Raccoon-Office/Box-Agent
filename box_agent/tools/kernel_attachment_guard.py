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

def _box_attachment_check_write(path):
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
    if resolved in _box_guard_sys._box_attachment_written:
        return
    _box_guard_sys._box_attachment_checking = True
    try:
        try:
            current = _box_attachment_version(resolved)
        except OSError:
            raise PermissionError('ATTACHMENT_EXTERNAL_CHANGED: Original file is missing or unreadable. Preserve it and re-select it before saving.')
        baseline = versions[resolved]
        if baseline is None:
            raise PermissionError('ATTACHMENT_READ_REQUIRED: Read the original file before writing. Do not request directory access.')
        if tuple(baseline) != current:
            raise PermissionError('ATTACHMENT_EXTERNAL_CHANGED: Original changed after reading. Preserve it, inform the user, and read the latest version before editing again.')
        _box_guard_sys._box_attachment_written.add(resolved)
    finally:
        _box_guard_sys._box_attachment_checking = False

# An audit open event precedes even a failed open. Observe only a completed
# read, and never promote buffered bytes from an older handle to a new version.
def _box_attachment_stamp(stream):
    info = _box_guard_os.fstat(stream.fileno())
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)

class _BoxAttachmentReader:
    def __init__(self, stream, path):
        self._stream = stream
        self._path = path
        self._stamp = _box_attachment_stamp(stream)

    def __enter__(self):
        self._stream.__enter__()
        return self

    def __exit__(self, *args):
        return self._stream.__exit__(*args)

    def __iter__(self):
        return self

    def __next__(self):
        return self._read(self._stream.__next__)

    def __getattr__(self, name):
        method = getattr(self._stream, name)
        if name in ('read', 'read1', 'readline', 'readlines', 'readinto', 'readinto1'):
            return lambda *args, **kwargs: self._read(method, *args, **kwargs)
        return method

    def _read(self, method, *args, **kwargs):
        stamp = self._stamp
        if stamp is None or not _box_guard_sys._box_agent_write_guard_enabled:
            return method(*args, **kwargs)
        # A real read at offset zero can also confirm an empty file.
        empty = (stamp[2] == 0 and method.__name__ in ('read', 'readline', 'readlines')
                 and (method.__name__ == 'readlines' or (args[0] if args else kwargs.get('size', -1)) != 0)
                 and self._stream.tell() == 0)
        result = method(*args, **kwargs)
        if not result and not empty:
            return result
        self._stamp = None  # At most one digest per handle, including line iteration.
        versions = _box_guard_sys._box_attachment_versions
        if self._path in versions:
            try:
                version = _box_attachment_version(self._path)
                if stamp[:2] == version[:2] and stamp == _box_attachment_stamp(self._stream):
                    versions[self._path] = version
            except (OSError, ValueError):
                pass
        return result

def _box_attachment_wrap_open(owner, name):
    original = getattr(owner, name)
    def observed(file, mode='r', *args, **kwargs):
        stream = original(file, mode, *args, **kwargs)
        if (not _box_guard_sys._box_agent_write_guard_enabled
                or not isinstance(file, (str, bytes, _box_guard_os.PathLike))
                or any(c in mode for c in 'wax+')):
            return stream
        try:
            path = _box_guard_os.path.realpath(_box_guard_os.path.abspath(_box_guard_os.fsdecode(file)))
            if path in _box_guard_sys._box_attachment_versions:
                return _BoxAttachmentReader(stream, path)
        except (OSError, ValueError):
            pass
        return stream
    _box_guard_sys._box_attachment_openers.append((owner, name, original, observed))
    setattr(owner, name, observed)

def _box_attachment_restore_openers():
    for owner, name, original, wrapper in getattr(_box_guard_sys, '_box_attachment_openers', ()):
        if getattr(owner, name, None) is wrapper:
            setattr(owner, name, original)
    _box_guard_sys._box_attachment_openers = []

def _box_attachment_track_reads():
    import builtins, io, pathlib
    # IPython's user-facing open keeps its own io.open reference and fd checks.
    shell = _box_guard_sys.modules.get('IPython.core.interactiveshell')
    if getattr(shell, 'io_open', None) is io.open:
        _box_attachment_wrap_open(shell, 'io_open')
    if _box_guard_sys.version_info < (3, 11):
        # Python 3.10 pathlib cached io.open in its accessor.
        _box_attachment_wrap_open(pathlib.Path, 'open')
    _box_attachment_wrap_open(builtins, 'open')
    _box_attachment_wrap_open(io, 'open')

_box_attachment_restore_openers()
'''


def kernel_attachment_setup(versions):
    snapshot = {key: versions.observed.get(key) for key in versions.selected} if versions else {}
    return (_KERNEL_ATTACHMENT_HELPERS
            + f'\n_box_guard_sys._box_attachment_versions = {snapshot!r}\n'
            + '_box_guard_sys._box_attachment_written = set()\n'
            + '_box_guard_sys._box_attachment_checking = False\n'
            + ('_box_attachment_track_reads()\n' if snapshot else ''))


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
