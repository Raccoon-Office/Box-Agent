"""Original-file version checks used by the existing isolated Python write guard."""
from __future__ import annotations

_KERNEL_ATTACHMENT_HELPERS = r'''
import hashlib as _box_attachment_hashlib
import stat as _box_attachment_stat
import unicodedata as _box_attachment_unicode

def _box_attachment_key(path):
    # Mirror AttachmentVersions.key in the isolated interpreter. This lookup
    # is only for version tracking, never for granting access to a path.
    if path in _box_guard_sys._box_attachment_selected:
        return path
    spelling = _box_attachment_unicode.normalize('NFD', path).casefold()
    for candidate in _box_guard_sys._box_attachment_spellings.get(spelling, ()):
        try:
            if _box_guard_os.path.samestat(_box_guard_os.lstat(path), _box_guard_os.lstat(candidate)):
                return candidate
        except (OSError, ValueError):
            continue
    return None

def _box_attachment_version(path):
    info = _box_guard_os.lstat(path)
    if not _box_attachment_stat.S_ISREG(info.st_mode):
        raise OSError('original is not a regular file')
    flags = _box_guard_os.O_RDONLY | getattr(_box_guard_os, 'O_NONBLOCK', 0) | getattr(_box_guard_os, 'O_NOFOLLOW', 0)
    with _box_guard_os.fdopen(_box_guard_os.open(path, flags), 'rb') as stream:
        before = _box_guard_os.fstat(stream.fileno())
        remaining = 100 * 1024 * 1024 + 1
        if not _box_attachment_stat.S_ISREG(before.st_mode) or before.st_size >= remaining:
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
            try:
                target = _box_guard_os.lstat(path)
            except OSError:
                continue
            if (target.st_dev, target.st_ino) != entry[1:]:
                continue
        try:
            info = _box_guard_os.fstat(fd)
        except OSError:
            continue
        if (info.st_dev, info.st_ino) == entry[1:]:
            return True
    return False

def _box_attachment_lock_shared(path):
    try:
        info = _box_guard_os.lstat(path)
    except OSError:
        return  # The version check reports a missing original.
    identity = (info.st_dev, info.st_ino)
    held = _box_guard_sys._box_attachment_held_locks
    if info.st_nlink <= 1 or identity in held:
        return
    lock = _box_guard_sys._box_attachment_lock_files.get(identity)
    if lock is None:
        raise PermissionError('ATTACHMENT_EXTERNAL_CHANGED: Shared original changed. Read it again in a new execute_code call.')
    # The order of opens in arbitrary user code is unknown. Never wait while
    # holding another original. Keep each lock until buffered writers close.
    try:
        fd = _box_guard_sys._box_attachment_original_os_open(lock, _box_guard_os.O_RDONLY)
        try:
            if _box_guard_os.name == 'nt':
                import msvcrt
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            held[identity] = fd
        except BaseException:
            _box_guard_sys._box_attachment_original_os_close(fd)
            raise
    except OSError as exc:
        raise PermissionError('ATTACHMENT_WRITE_IN_PROGRESS: Cannot lock the original. Preserve it and read again before retrying.') from exc

def _box_attachment_check_write(path):
    if not _box_guard_sys._box_attachment_selected:
        return
    if not isinstance(path, (str, bytes, _box_guard_os.PathLike)):
        return
    resolved = _box_guard_os.path.realpath(_box_guard_os.path.abspath(_box_guard_os.fsdecode(path)))
    versions = _box_guard_sys._box_attachment_versions
    resolved = _box_attachment_key(resolved)
    if resolved is None:
        return
    if resolved in getattr(_box_guard_sys, '_box_attachment_failed_paths', ()):
        raise PermissionError('ATTACHMENT_HANDLE_CLEANUP_FAILED: Preserve the original; a previous writer could not be finalized. Use another output path or a fresh kernel.')
    if _box_attachment_has_writer(resolved):
        raise PermissionError('ATTACHMENT_WRITE_IN_PROGRESS: Close the existing original writer, then read the completed content before opening another writer.')
    _box_attachment_lock_shared(resolved)
    # A previous write does not authorize another open. Only a completed
    # content read establishes a new baseline; sampling at close could accept
    # an external edit that happened while our handle was open.
    try:
        current = _box_attachment_version(resolved)
    except OSError:
        raise PermissionError('ATTACHMENT_EXTERNAL_CHANGED: Original file is missing or unreadable. Preserve it and re-select it before saving.')
    baseline = versions.get(resolved)
    if baseline is None:
        raise PermissionError('ATTACHMENT_READ_REQUIRED: Read the original file before writing. Do not request directory access.')
    if tuple(baseline) != current:
        raise PermissionError('ATTACHMENT_EXTERNAL_CHANGED: Original changed after reading. Preserve it, inform the user, and read the latest version before editing again.')
    _box_guard_sys._box_attachment_updates[resolved] = None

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
        if self._path in _box_guard_sys._box_attachment_selected and not _box_attachment_has_writer(self._path):
            try:
                version = _box_attachment_version(self._path)
                if stamp[:2] == version[:2] and stamp == _box_attachment_stamp(self._stream):
                    versions[self._path] = version
                    _box_guard_sys._box_attachment_updates[self._path] = version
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
    if not _box_guard_sys._box_attachment_selected:
        return
    if not isinstance(path, (str, bytes, _box_guard_os.PathLike)):
        return
    resolved = _box_guard_os.path.realpath(_box_guard_os.path.abspath(_box_guard_os.fsdecode(path)))
    if _box_attachment_key(resolved) is not None:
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
    resolved = _box_attachment_key(resolved)
    if flags & (_box_guard_os.O_WRONLY | _box_guard_os.O_RDWR) and resolved is not None:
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
    if not _box_guard_sys._box_attachment_selected:
        return
    try:
        _box_attachment_close_writers()
    finally:
        held = _box_guard_sys._box_attachment_held_locks
        while held:
            _box_guard_sys._box_attachment_original_os_close(held.popitem()[1])

def _box_attachment_close_writers():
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
        path = _box_attachment_key(path)
        if path is None:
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
        _box_guard_sys._box_attachment_held_locks = {}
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


def kernel_attachment_setup(versions, *, reuse_selection=False):
    selected = versions.selected if versions else set()
    observed = versions.observed if versions else {}
    setup = _KERNEL_ATTACHMENT_HELPERS
    if not reuse_selection:
        # Index names only when this kernel receives a different grant set.
        setup += f'\n_box_guard_sys._box_attachment_selected = {selected!r}\n'
        setup += '''
_box_guard_sys._box_attachment_spellings = {}
for _box_path in _box_guard_sys._box_attachment_selected:
    _box_spelling = _box_attachment_unicode.normalize('NFD', _box_path).casefold()
    _box_guard_sys._box_attachment_spellings.setdefault(_box_spelling, []).append(_box_path)
'''
    setup += f'\n_box_guard_sys._box_attachment_versions = {observed!r}\n'
    setup += '_box_guard_sys._box_attachment_updates = {}\n'
    if selected:
        from .file_change_receipts import kernel_shared_locks
        setup += f'_box_guard_sys._box_attachment_lock_files = {kernel_shared_locks(selected)!r}\n'
        setup += '_box_attachment_track_handles()\n'
    return setup


# Keep internal state separate from user stdout and its bounded preview.
ATTACHMENT_UPDATES_MIME = "application/vnd.box-agent.attachment-updates+json"
KERNEL_ATTACHMENT_STATE = f"""
from IPython.display import display as _box_attachment_display
_box_attachment_display({{{ATTACHMENT_UPDATES_MIME!r}: {{
    **_box_guard_sys._box_attachment_updates,
    "workspace_writes": _box_guard_sys._box_workspace_writes,
}}}}, raw=True)
"""


def accept_kernel_versions(versions, snapshot, updates):
    """Do not resurrect a revoked file or replace another concurrent observation."""
    for path, value in updates.items():
        if path not in snapshot.selected:
            continue
        if path not in versions.selected or versions.observed.get(path) != snapshot.observed.get(path):
            continue
        versions.observed.pop(path, None)
        if (isinstance(value, list) and len(value) == 3 and all(isinstance(v, int) for v in value[:2])
                and isinstance(value[2], str) and len(value[2]) == 64):
            versions.observed[path] = tuple(value)
