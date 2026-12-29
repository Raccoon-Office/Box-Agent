"""Isolated kernel checks for the lifetime of original-file writers."""
import subprocess
import sys

import pytest

from box_agent.tools.attachment_versions import AttachmentVersions
from box_agent.tools.jupyter_tool import _kernel_write_guard_setup_code


def test_kernel_selected_original_with_multiple_names_allows_normal_in_place_write(tmp_path):
    target, alias = tmp_path / "original.txt", tmp_path / "alias.txt"
    target.write_text("before")
    alias.hardlink_to(target)
    versions = AttachmentVersions()
    versions.replace([str(target)])
    code = _kernel_write_guard_setup_code(tmp_path, attachment_versions=versions) + f"""
from pathlib import Path
source = Path({str(target)!r})
assert source.read_text() == 'before'
source.write_text('after')
"""
    result = subprocess.run([sys.executable, '-c', code], text=True, capture_output=True, timeout=15)
    assert result.returncode == 0, result.stderr
    assert target.read_text() == alias.read_text() == "after"


def test_kernel_only_returns_changes_for_current_grants_and_unchanged_baselines(tmp_path):
    from box_agent.tools.kernel_attachment_guard import accept_kernel_versions

    paths = [str(tmp_path / name) for name in ("kept", "read", "written", "updated", "revoked")]
    kept, read, written, updated, revoked = paths
    versions = AttachmentVersions()
    versions.replace(paths)
    before = (1, 2, "a" * 64)
    latest = (1, 2, "b" * 64)
    versions.observed.update(dict.fromkeys(paths, before))
    snapshot = versions.snapshot()
    versions.observed[updated] = latest
    versions.replace(paths[:-1])
    accept_kernel_versions(versions, snapshot, {
        read: list(latest), written: None, updated: None, revoked: list(latest),
    })
    assert versions.observed == {kept: before, read: latest, updated: latest}


def test_kernel_matches_case_alias_for_conflicts_reads_and_writer_cleanup(tmp_path):
    from box_agent.tools.jupyter_tool import _KERNEL_WRITE_GUARD_DISABLE_CODE

    original = tmp_path / "Report.txt"
    alias = tmp_path / "report.txt"
    original.write_text("before")
    if not alias.exists() or not alias.samefile(original):
        pytest.skip("requires a case-insensitive volume")
    versions = AttachmentVersions()
    versions.replace([str(original)])
    versions.observe(original)
    original.write_text("external")
    code = _kernel_write_guard_setup_code(tmp_path, attachment_versions=versions) + f'''
import pathlib
p = pathlib.Path({str(alias)!r})
try:
    p.write_text('stale')
except PermissionError as error:
    assert 'ATTACHMENT_EXTERNAL_CHANGED' in str(error)
else:
    raise AssertionError('changed original was overwritten')
assert p.read_text() == 'external'
handle = p.open('w')
handle.write('saved')
''' + _KERNEL_WRITE_GUARD_DISABLE_CODE + '\nassert handle.closed'
    result = subprocess.run([sys.executable, '-c', code], text=True, capture_output=True, timeout=15)
    assert result.returncode == 0, result.stderr
    assert original.read_text() == 'saved'


@pytest.mark.skipif(sys.platform not in {'linux', 'darwin'}, reason='requires dir_fd support')
@pytest.mark.parametrize('flags', ['os.O_TRUNC', 'os.O_WRONLY | os.O_TRUNC'])
def test_directory_relative_truncate_preserves_changed_original(tmp_path, flags):
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    original = tmp_path / 'original.txt'
    original.write_text('before')
    versions = AttachmentVersions()
    versions.replace([str(original)])
    versions.observe(original)
    original.write_text('external')
    code = _kernel_write_guard_setup_code(workspace, attachment_versions=versions) + f'''
import os, pathlib
directory = os.open({str(tmp_path)!r}, os.O_RDONLY)
try:
    os.close(os.open('original.txt', {flags}, dir_fd=directory))
except PermissionError as exc:
    assert 'ATTACHMENT_EXTERNAL_CHANGED' in str(exc)
else:
    raise AssertionError('changed original was truncated')
finally:
    os.close(directory)
pathlib.Path('result.txt').write_text('continued')
'''
    result = subprocess.run([sys.executable, '-c', code], cwd=workspace,
                            text=True, capture_output=True, timeout=15)
    assert result.returncode == 0, result.stderr
    assert original.read_text() == 'external'
    assert (workspace / 'result.txt').read_text() == 'continued'


def test_untracked_original_writer_is_rejected_without_blocking_other_output(tmp_path):
    from box_agent.tools.jupyter_tool import _KERNEL_WRITE_GUARD_DISABLE_CODE
    original = (tmp_path / 'original.txt').resolve()
    original.write_text('before')
    versions = AttachmentVersions()
    versions.replace([str(original)])
    versions.observe(original)
    code = _kernel_write_guard_setup_code(tmp_path, attachment_versions=versions) + f'''
import io, pathlib
p = pathlib.Path({str(original)!r})
try:
    raw = io.FileIO(p, 'r+')
except PermissionError as error:
    assert 'ATTACHMENT_HANDLE_UNTRACKED' in str(error)
else:
    raise AssertionError('untracked original writer was accepted')
pathlib.Path({str(tmp_path / 'other.txt')!r}).write_text('continued')
'''
    result = subprocess.run([sys.executable, '-c', code + _KERNEL_WRITE_GUARD_DISABLE_CODE],
                            text=True, capture_output=True, timeout=15)
    assert result.returncode == 0, result.stderr
    assert original.read_text() == 'before'
    assert (tmp_path / 'other.txt').read_text() == 'continued'


@pytest.mark.parametrize('stream', [False, True])
def test_repurposed_descriptor_is_not_closed_as_an_original(tmp_path, stream):
    from box_agent.tools.jupyter_tool import _KERNEL_WRITE_GUARD_DISABLE_CODE
    original = (tmp_path / 'original.txt').resolve()
    original.write_text('before')
    other = (tmp_path / 'other.txt').resolve()
    other.write_text('')
    versions = AttachmentVersions()
    versions.replace([str(original)])
    versions.observe(original)
    opening = "handle = p.open('r+b'); fd = handle.fileno()" if stream else 'fd = os.open(p, os.O_RDWR)'
    writing = "handle.write(b'continued'); handle.flush(); handle.close()" if stream else "os.write(fd, b'continued'); os.close(fd)"
    setup = _kernel_write_guard_setup_code(tmp_path, attachment_versions=versions)
    code = setup + f'''
import os, pathlib
p = pathlib.Path({str(original)!r})
{opening}
other_fd = os.open({str(other)!r}, os.O_RDWR)
os.dup2(other_fd, fd)
os.close(other_fd)
''' + _KERNEL_WRITE_GUARD_DISABLE_CODE + setup + writing + '\n' + _KERNEL_WRITE_GUARD_DISABLE_CODE
    result = subprocess.run([sys.executable, '-c', code], text=True, capture_output=True, timeout=15)
    assert result.returncode == 0, result.stderr
    assert original.read_text() == 'before'
    assert other.read_text() == 'continued'


def test_failed_outer_flush_is_not_retried_through_buffer_or_later_cell(tmp_path):
    from box_agent.tools.jupyter_tool import _KERNEL_WRITE_GUARD_DISABLE_CODE
    original = (tmp_path / 'original.txt').resolve()
    original.write_text('before')
    versions = AttachmentVersions()
    versions.replace([str(original)])
    versions.observe(original)
    setup = _kernel_write_guard_setup_code(tmp_path, attachment_versions=versions)
    code = setup + f'''
import pathlib
p = pathlib.Path({str(original)!r})
handle = p.open('w')
handle.write('pending')
attempts = []
def failed_close():
    attempts.append('outer')
    raise OSError('simulated disk error')
handle.close = failed_close
handle.buffer.close = lambda: attempts.append('buffer retry')
try:
    _box_attachment_finalize_writers()
except OSError as error:
    assert 'ATTACHMENT_HANDLE_CLEANUP_FAILED' in str(error)
else:
    raise AssertionError('cleanup failure was hidden')
assert handle.buffer.raw.closed
assert attempts == ['outer']
_box_attachment_finalize_writers()
assert attempts == ['outer']
try:
    p.write_text('retry')
except PermissionError as error:
    assert 'ATTACHMENT_HANDLE_CLEANUP_FAILED' in str(error)
else:
    raise AssertionError('uncertain original writer was not fenced')
pathlib.Path({str(tmp_path / 'other.txt')!r}).write_text('continued')
''' + _KERNEL_WRITE_GUARD_DISABLE_CODE
    result = subprocess.run([sys.executable, '-c', code], text=True, capture_output=True, timeout=15)
    assert result.returncode == 0, result.stderr
    assert (tmp_path / 'other.txt').read_text() == 'continued'


@pytest.mark.parametrize('derived', ['mmap', 'fcntl'])
def test_untracked_derived_writer_is_rejected(tmp_path, derived):
    if derived == 'fcntl':
        pytest.importorskip('fcntl')
    from box_agent.tools.jupyter_tool import _KERNEL_WRITE_GUARD_DISABLE_CODE
    original = (tmp_path / 'original.txt').resolve()
    original.write_text('before')
    versions = AttachmentVersions()
    versions.replace([str(original)])
    versions.observe(original)
    operation = ('import mmap; escaped = mmap.mmap(handle.fileno(), 0, access=mmap.ACCESS_WRITE)'
                 if derived == 'mmap' else 'import fcntl; escaped = fcntl.fcntl(handle.fileno(), fcntl.F_DUPFD, 0)')
    code = _kernel_write_guard_setup_code(tmp_path, attachment_versions=versions) + f'''
import pathlib
p = pathlib.Path({str(original)!r})
handle = p.open('r+b')
try:
    {operation}
except PermissionError as error:
    assert 'ATTACHMENT_HANDLE_UNTRACKED' in str(error)
else:
    raise AssertionError('untracked derived writer was accepted')
if {derived == 'mmap'!r}:
    readonly = mmap.mmap(handle.fileno(), 0, access=mmap.ACCESS_READ)
    readonly.close()
    private = mmap.mmap(handle.fileno(), 0, access=mmap.ACCESS_COPY)
    private[0:1] = b'X'
    private.close()
''' + _KERNEL_WRITE_GUARD_DISABLE_CODE
    result = subprocess.run([sys.executable, '-c', code], text=True, capture_output=True, timeout=15)
    assert result.returncode == 0, result.stderr
    assert original.read_text() == 'before'


def test_pending_writer_cannot_establish_a_completed_read_baseline(tmp_path):
    from box_agent.tools.jupyter_tool import _KERNEL_WRITE_GUARD_DISABLE_CODE
    original = (tmp_path / 'original.txt').resolve()
    original.write_text('before')
    versions = AttachmentVersions()
    versions.replace([str(original)])
    versions.observe(original)
    code = _kernel_write_guard_setup_code(tmp_path, attachment_versions=versions) + f'''
import pathlib, sys
p = pathlib.Path({str(original)!r})
baseline = sys._box_attachment_versions[str(p)]
handle = p.open('w')
handle.write('pending')
assert p.read_text() == ''
assert sys._box_attachment_versions[str(p)] == baseline
try:
    p.write_text('overlap')
except PermissionError as error:
    assert 'ATTACHMENT_WRITE_IN_PROGRESS' in str(error)
else:
    raise AssertionError('overlapping writer accepted')
handle.close()
assert p.read_text() == 'pending'
p.write_text('completed')
pathlib.Path({str(tmp_path / 'other.txt')!r}).write_text('continued')
''' + _KERNEL_WRITE_GUARD_DISABLE_CODE
    result = subprocess.run([sys.executable, '-c', code], text=True, capture_output=True, timeout=15)
    assert result.returncode == 0, result.stderr
    assert original.read_text() == 'completed'


def test_kernel_writer_cleanup_failure_preserves_output_and_invalidates_version(tmp_path):
    from types import SimpleNamespace
    from box_agent.tools.attachment_versions import AttachmentVersions
    from box_agent.tools.jupyter_tool import _execute_with_kernel_write_guard, KernelResult, ExecutionStatus

    original = tmp_path / 'original.txt'
    original.write_text('before')
    versions = AttachmentVersions()
    versions.replace([str(original)])
    versions.observe(original)
    calls = []
    class Session:
        workspace = tmp_path
        sandbox_env = SimpleNamespace(runtime_env={})
        def execute(self, code, timeout, *, attachment_updates=None):
            calls.append(code)
            if code == 'user code':
                return KernelResult(ExecutionStatus.COMPLETED, 'completed output', ['completed.png'])
            if "if '_box_attachment_finalize_writers' in globals():" in code:
                return KernelResult(ExecutionStatus.FAILED, '', [], 'ATTACHMENT_HANDLE_CLEANUP_FAILED: disk error')
            return KernelResult(ExecutionStatus.COMPLETED, '', [])
    session = Session()
    result = _execute_with_kernel_write_guard(session, 'user code', 10, attachment_versions=versions)
    assert result.status is ExecutionStatus.COMPLETED
    assert (result.output, result.images) == ('completed output', ['completed.png'])
    assert 'ATTACHMENT_HANDLE_CLEANUP_FAILED' in session.cleanup_error
    assert len(calls) == 3  # failed cleanup is not automatically replayed
    assert not versions.observed


@pytest.mark.asyncio
async def test_kernel_shared_writer_respects_file_tool_lock_and_releases_after_cell(tmp_path):
    import asyncio
    from box_agent.tools.file_change_receipts import shared_file_locks
    from box_agent.tools.jupyter_tool import _KERNEL_WRITE_GUARD_DISABLE_CODE

    target, alias = tmp_path / "selected.txt", tmp_path / "other.txt"
    target.write_text("original")
    alias.hardlink_to(target)
    versions = AttachmentVersions()
    versions.replace([str(target)])
    versions.observe(target)
    setup = _kernel_write_guard_setup_code(tmp_path, attachment_versions=versions)
    code = setup + f"""
from pathlib import Path
p = Path({str(target)!r})
try:
    p.write_text("stale")
except PermissionError as exc:
    assert 'ATTACHMENT_WRITE_IN_PROGRESS' in str(exc)
else:
    raise AssertionError("kernel ignored another process's active writer")
""" + _KERNEL_WRITE_GUARD_DISABLE_CODE
    async with shared_file_locks((alias,)):
        result = await asyncio.to_thread(subprocess.run, [sys.executable, "-c", code],
                                         text=True, capture_output=True, timeout=15)
    assert result.returncode == 0, result.stderr
    assert target.read_text() == "original"

    code = setup + f"""
from pathlib import Path
p = Path({str(target)!r})
handle = p.open("w")
handle.write("saved")
""" + _KERNEL_WRITE_GUARD_DISABLE_CODE + """
assert handle.closed
print("ready", flush=True)
input()
"""
    proc = await asyncio.create_subprocess_exec(sys.executable, "-c", code,
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE)
    try:
        assert await asyncio.wait_for(proc.stdout.readline(), timeout=10) == b"ready\n"
        async def verify_unlocked():
            async with shared_file_locks((alias,)):
                assert alias.read_text() == "saved"

        await asyncio.wait_for(verify_unlocked(), timeout=3)
    finally:
        await proc.communicate(b"done\n")
    assert proc.returncode == 0
