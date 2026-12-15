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

def _box_attachment_has_writer(path):
    for fd, entry in tuple(_box_guard_sys._box_attachment_write_fds.items()):
        if entry[0] != path:
            continue
        try:
            info = _box_guard_os.fstat(fd)
        except OSError:
            continue
        if (info.st_dev, info.st_ino) == entry[1:]:
            return True
    return False

def _box_attachment_check_write(path):
    if not getattr(_box_guard_sys, '_box_attachment_versions', None):
        return
    if not isinstance(path, (str, bytes, _box_guard_os.PathLike)):
        return
    resolved = _box_guard_os.path.realpath(_box_guard_os.path.abspath(_box_guard_os.fsdecode(path)))
    versions = _box_guard_sys._box_attachment_versions
    if resolved not in versions:
        return
    if resolved in getattr(_box_guard_sys, '_box_attachment_failed_paths', ()):
        raise PermissionError('ATTACHMENT_HANDLE_CLEANUP_FAILED: Preserve the original; a previous writer could not be finalized. Use another output path or a fresh kernel.')
    if _box_attachment_has_writer(resolved):
        raise PermissionError('ATTACHMENT_WRITE_IN_PROGRESS: Close the existing original writer, then read the completed content before opening another writer.')
    # A previous write does not authorize another open. Only a completed
    # content read establishes a new baseline; sampling at close could accept
    # an external edit that happened while our handle was open.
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
        if self._path in versions and not _box_attachment_has_writer(self._path):
            try:
                version = _box_attachment_version(self._path)
                if stamp[:2] == version[:2] and stamp == _box_attachment_stamp(self._stream):
                    versions[self._path] = version
                    _box_guard_sys._box_attachment_written.discard(self._path)
            except (OSError, ValueError):
                pass
        return result

def _box_attachment_scoped_open(_impl, /, *args, **kwargs):
    scope = _box_guard_sys._box_attachment_open_scope
    previous = getattr(scope, 'remaining', 0)
    scope.remaining = 1
    try:
        return _impl(*args, **kwargs)
    finally:
        scope.remaining = previous

def _box_attachment_require_tracked_open(path):
    if not getattr(_box_guard_sys, '_box_attachment_versions', None):
        return
    if not isinstance(path, (str, bytes, _box_guard_os.PathLike)):
        return
    resolved = _box_guard_os.path.realpath(_box_guard_os.path.abspath(_box_guard_os.fsdecode(path)))
    if resolved in getattr(_box_guard_sys, '_box_attachment_versions', {}):
        scope = _box_guard_sys._box_attachment_open_scope
        if not getattr(scope, 'remaining', 0):
            raise PermissionError('ATTACHMENT_HANDLE_UNTRACKED: Open originals with open, io.open, Path.open or os.open, and finish writing in the same execute_code call.')
        scope.remaining -= 1

def _box_open_flags_write(flags):
    return isinstance(flags, int) and bool(flags & (
        _box_guard_os.O_WRONLY | _box_guard_os.O_RDWR | _box_guard_os.O_CREAT
        | _box_guard_os.O_TRUNC | _box_guard_os.O_APPEND
    ))

def _box_attachment_os_open(path, flags, *args, **kwargs):
    if not _box_open_flags_write(flags) or not _box_guard_sys._box_agent_write_guard_enabled:
        fd = _box_guard_sys._box_attachment_original_os_open(path, flags, *args, **kwargs)
        _box_guard_sys._box_attachment_write_fds.pop(fd, None)
        return fd
    resolved = _box_guard_os.path.realpath(_box_guard_os.path.abspath(_box_guard_os.fsdecode(path)))
    if kwargs.get('dir_fd') is not None and not _box_guard_os.path.isabs(path):
        # The open audit event omits dir_fd. Check the actual destination
        # even when a read-only descriptor is requested with O_TRUNC.
        resolved = _box_guard_os.path.realpath(_box_agent_audit_path(path, kwargs['dir_fd']))
        _box_agent_require_writable(resolved)
    fd = _box_attachment_scoped_open(_box_guard_sys._box_attachment_original_os_open, path, flags, *args, **kwargs)
    # A reused descriptor is a new resource, not the previously tracked file.
    _box_guard_sys._box_attachment_write_fds.pop(fd, None)
    if (flags & (_box_guard_os.O_WRONLY | _box_guard_os.O_RDWR)
            and resolved in _box_guard_sys._box_attachment_versions):
        info = _box_guard_os.fstat(fd)
        _box_guard_sys._box_attachment_write_fds[fd] = (resolved, info.st_dev, info.st_ino)
    return fd

def _box_attachment_os_close(fd):
    result = _box_guard_sys._box_attachment_original_os_close(fd)
    _box_guard_sys._box_attachment_write_fds.pop(fd, None)
    return result

def _box_attachment_os_dup(fd):
    result = _box_guard_sys._box_attachment_original_os_dup(fd)
    _box_guard_sys._box_attachment_write_fds.pop(result, None)
    if fd in _box_guard_sys._box_attachment_write_fds:
        _box_guard_sys._box_attachment_write_fds[result] = _box_guard_sys._box_attachment_write_fds[fd]
    return result

def _box_attachment_os_dup2(fd, fd2, *args, **kwargs):
    entry = _box_guard_sys._box_attachment_write_fds.get(fd)
    result = _box_guard_sys._box_attachment_original_os_dup2(fd, fd2, *args, **kwargs)
    _box_guard_sys._box_attachment_write_fds.pop(fd2, None)
    if entry:
        _box_guard_sys._box_attachment_write_fds[fd2] = entry
    return result

def _box_attachment_finalize_writers():
    """Finish buffered writes before returning control between cells."""
    if not getattr(_box_guard_sys, '_box_attachment_versions', None):
        return
    errors = []
    streams = _box_guard_sys._box_attachment_write_streams
    records = dict(streams)
    close_errors = []
    skip_flush = set()
    for key, (stream, path, child, identity) in records.items():
        try:
            if key in skip_flush:
                _box_guard_sys._box_attachment_failed_resources.append(stream)
                continue
            try:
                if stream.closed:
                    continue
            except ValueError:
                pass  # A detached outer layer still has a tracked raw layer.
            try:
                info = _box_guard_os.fstat(identity[0])
            except OSError:
                _box_guard_sys._box_attachment_failed_resources.append(stream)
                continue
            if (info.st_dev, info.st_ino) != identity[1:]:
                # dup2/close may have repurposed this descriptor. Do not flush
                # or close an unrelated resource, including from finalizers.
                _box_guard_sys._box_attachment_failed_resources.append(stream)
                continue
            stream.close()
        except Exception as error:
            close_errors.append((stream, path, child, error))
            if not isinstance(error, ValueError):
                # An outer close may have partially flushed. Do not retry the
                # buffered layers; only the unbuffered leaf may still close.
                descendant = child
                while id(descendant) in records and records[id(descendant)][2] is not None:
                    skip_flush.add(id(descendant))
                    descendant = records[id(descendant)][2]
        finally:
            # Never automatically repeat a failed buffered flush in a later cell.
            streams.pop(key, None)
    for stream, path, child, error in close_errors:
        if isinstance(error, ValueError) and child is not None:
            try:
                while id(child) in records and records[id(child)][2] is not None:
                    child = records[id(child)][2]
                if child.closed:
                    continue  # The detached buffer was closed separately.
            except ValueError:
                pass
        _box_guard_sys._box_attachment_failed_resources.append(stream)
        _box_guard_sys._box_attachment_failed_paths.add(path)
        errors.append(str(error))
    descriptors = _box_guard_sys._box_attachment_write_fds
    for fd, entry in list(descriptors.items()):
        try:
            info = _box_guard_os.fstat(fd)
        except OSError:
            descriptors.pop(fd, None)
            continue
        if (info.st_dev, info.st_ino) != entry[1:]:
            descriptors.pop(fd, None)
            continue
        try:
            _box_attachment_os_close(fd)
        except OSError as error:
            descriptors.pop(fd, None)
            _box_guard_sys._box_attachment_failed_resources.append((fd, entry))
            _box_guard_sys._box_attachment_failed_paths.add(entry[0])
            errors.append(str(error))
    if errors:
        raise OSError('ATTACHMENT_HANDLE_CLEANUP_FAILED: ' + '; '.join(errors))


def _box_attachment_wrap_open(owner, name):
    original = getattr(owner, name)
    def observed(file, mode='r', *args, **kwargs):
        writers = _box_guard_sys._box_attachment_write_fds
        previous = writers.get(file) if isinstance(file, int) else None
        stream = _box_attachment_scoped_open(original, file, mode, *args, **kwargs)
        if not _box_guard_sys._box_agent_write_guard_enabled:
            return stream
        fd = stream.fileno()
        writers.pop(fd, None)
        if previous:
            path = previous[0]
        elif isinstance(file, (str, bytes, _box_guard_os.PathLike)):
            path = _box_guard_os.path.realpath(_box_guard_os.path.abspath(_box_guard_os.fsdecode(file)))
        else:
            return stream
        if path not in _box_guard_sys._box_attachment_versions:
            return stream
        if not previous and not any(c in mode for c in 'wax+'):
            return _BoxAttachmentReader(stream, path)
        info = _box_guard_os.fstat(fd)
        writers[fd] = (path, info.st_dev, info.st_ino)
        # A detached raw/buffered layer can outlive its parent stream.
        current = stream
        while current is not None:
            child = getattr(current, 'buffer', None) or getattr(current, 'raw', None)
            _box_guard_sys._box_attachment_write_streams[id(current)] = (
                current, path, child, (fd, info.st_dev, info.st_ino))
            current = child
        return stream
    _box_guard_sys._box_attachment_openers.append((owner, name, original, observed))
    setattr(owner, name, observed)

def _box_attachment_restore_openers():
    for owner, name, original, wrapper in getattr(_box_guard_sys, '_box_attachment_openers', ()):
        if getattr(owner, name, None) is wrapper:
            setattr(owner, name, original)
    _box_guard_sys._box_attachment_openers = []

def _box_attachment_track_handles():
    import builtins, io, pathlib, threading
    if not hasattr(_box_guard_sys, '_box_attachment_write_fds'):
        _box_guard_sys._box_attachment_write_streams = {}
        _box_guard_sys._box_attachment_write_fds = {}
        _box_guard_sys._box_attachment_open_scope = threading.local()
        _box_guard_sys._box_attachment_failed_resources = []
        _box_guard_sys._box_attachment_failed_paths = set()
    for name, wrapper in (('open', _box_attachment_os_open), ('close', _box_attachment_os_close),
                          ('dup', _box_attachment_os_dup), ('dup2', _box_attachment_os_dup2)):
        original = getattr(_box_guard_os, name)
        setattr(_box_guard_sys, '_box_attachment_original_os_' + name, original)
        _box_guard_sys._box_attachment_openers.append((_box_guard_os, name, original, wrapper))
        setattr(_box_guard_os, name, wrapper)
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
            + ('_box_attachment_track_handles()\n' if snapshot else ''))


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
