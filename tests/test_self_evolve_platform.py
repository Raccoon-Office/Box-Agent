"""Cross-platform storage semantics of the Skill self-evolve plugin."""

from __future__ import annotations

import errno
import os
import subprocess
import sys
import textwrap
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from box_agent.plugins.self_evolve import store
from box_agent.plugins.self_evolve.models import digest
from box_agent.plugins.self_evolve.records import (
    WINDOWS_MAX_PATH, LocalRecords, PathTooLong, atomic_write, path_error,
)
from box_agent.plugins.self_evolve.runtime import expert_directory
from box_agent.plugins.self_evolve.skill_documents import SkillDocuments, _origin


class FakeMsvcrt:
    LK_UNLCK, LK_LOCK, LK_NBLCK = 0, 1, 2

    def __init__(self, busy: int = 0, error: int = errno.EACCES):
        self.busy, self.error, self.calls = busy, error, []

    def locking(self, fd, mode, size):
        self.calls.append((os.lseek(fd, 0, os.SEEK_CUR), mode, size))
        if mode == self.LK_NBLCK and self.busy:
            self.busy -= 1
            raise OSError(self.error, "locked")


@pytest.fixture
def lock_fd(tmp_path):
    fd = os.open(tmp_path / "skill.lock", os.O_CREAT | os.O_RDWR, 0o600)
    os.write(fd, b"\0" * 25)
    yield fd
    os.close(fd)


def test_windows_blocking_lock_waits_past_the_msvcrt_retry_limit(lock_fd):
    msvcrt, sleeps = FakeMsvcrt(busy=12), []
    os.lseek(lock_fd, 9, os.SEEK_SET)
    store._windows_lock(lock_fd, True, msvcrt, sleep=sleeps.append)
    # LK_LOCK would raise after ten attempts. Every attempt locks byte zero.
    assert len(sleeps) == 12
    assert msvcrt.calls == [(0, msvcrt.LK_NBLCK, 1)] * 13


def test_windows_nonblocking_lock_reports_contention_immediately(lock_fd):
    msvcrt = FakeMsvcrt(busy=1)
    with pytest.raises(PermissionError):
        store._windows_lock(lock_fd, False, msvcrt, sleep=pytest.fail)


def test_windows_lock_does_not_retry_unrelated_errors(lock_fd):
    msvcrt = FakeMsvcrt(busy=1, error=errno.EBADF)
    with pytest.raises(OSError) as raised:
        store._windows_lock(lock_fd, True, msvcrt, sleep=pytest.fail)
    assert raised.value.errno == errno.EBADF


def test_windows_unlock_releases_byte_zero_after_reading_stamps(lock_fd):
    msvcrt = FakeMsvcrt()
    LocalRecords.copy_epoch(lock_fd)  # Leaves the file position after byte zero.
    store._windows_unlock(lock_fd, msvcrt)
    assert msvcrt.calls == [(0, msvcrt.LK_UNLCK, 1)]


def test_records_lock_is_released_before_close(tmp_path):
    records = LocalRecords(tmp_path / "records")
    path = records.path("demo")
    with records.locked(path) as fd:
        LocalRecords.copy_seen_at(fd, 5)
    # Released, so a non-blocking attempt from another descriptor succeeds.
    fd = os.open(path.with_suffix(".lock"), os.O_RDWR | getattr(os, "O_BINARY", 0))
    try:
        store.lock_file(fd, blocking=False)
        assert LocalRecords.copy_seen_at(fd) == 5
        store.unlock_file(fd)
    finally:
        os.close(fd)


_HOLDER = textwrap.dedent("""
    import sys, time
    from pathlib import Path
    from box_agent.plugins.self_evolve.records import LocalRecords
    records = LocalRecords(Path(sys.argv[1]))
    with records.locked(records.path("demo")):
        print("locked", flush=True)
        time.sleep(float(sys.argv[2]))
""")


def test_save_waits_for_a_lock_held_longer_than_ten_seconds_by_another_process(tmp_path):
    # msvcrt.LK_LOCK gives up after about ten seconds; flock never does.
    directory, hold = tmp_path / "records", 11.0
    holder = subprocess.Popen([sys.executable, "-c", _HOLDER, str(directory), str(hold)],
                              stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout.readline().strip() == "locked"
        started = time.monotonic()
        records = LocalRecords(directory)
        assert records.save({"skill": "demo", "facts": {}, "observations": {}}) is True
        waited = time.monotonic() - started
    finally:
        holder.wait(timeout=60)
        holder.stdout.close()
    assert holder.returncode == 0
    assert waited > 10
    assert records.load("demo")["skill"] == "demo"


@pytest.mark.parametrize("version", ["1.0", "0f8fad5b-d9cb-469f-a165-70867728950e", "版本" * 30])
def test_copy_keeps_the_original_location_across_downgrades(tmp_path, version):
    from urllib.parse import quote

    docs = SkillDocuments(tmp_path / "skill-documents")
    skill = SimpleNamespace(name="demo", skill_path=tmp_path / "demo" / "SKILL.md")
    encoded = "v-" + quote(version, safe="")
    folder = encoded if len(encoded) <= 255 else "h-" + digest(version)
    previous = docs.root / "demo" / _origin(skill) / folder / "SKILL.md"
    current = docs.path(skill, version)
    atomic_write(current, b"published")
    assert previous.read_bytes() == b"published"
    # The previous publisher withdraws the advice in place. Reopening must
    # not find another, stale copy even before a fresh sync.
    atomic_write(previous, b"without advice")
    reopened = SkillDocuments(docs.root)
    assert reopened.path(skill, version).read_bytes() == b"without advice"
    assert reopened._copies("demo") == {previous}


def test_long_expert_path_can_publish_replace_and_remove(tmp_path):
    base = tmp_path / ("profile-" + "x" * 55) / "identities" / ("0" * 64) / "self_evolve"
    directory = expert_directory(base, [tmp_path / "expert"])
    docs = SkillDocuments(directory / "skill-documents")
    skill = SimpleNamespace(name="document-analysis-pro", skill_path=tmp_path / "src" / "SKILL.md")
    path = docs.path(skill, "0f8fad5b-d9cb-469f-a165-70867728950e")
    assert len(str(path)) > WINDOWS_MAX_PATH
    if os.name == "nt":
        assert str(path).startswith("\\\\?\\")
    records = docs.records
    assert records.save({"skill": skill.name, "facts": {}, "observations": {}})
    assert records.load(skill.name)["skill"] == skill.name
    with records.locked(records.path(skill.name)):
        atomic_write(path, b"published")
        assert docs._copies(skill.name) == {path}
        atomic_write(path, b"withdrawn")
        assert path.read_bytes() == b"withdrawn"
        path.unlink()
        assert not docs._copies(skill.name)


def test_unrelated_folders_are_left_alone(tmp_path):
    documents = SkillDocuments(tmp_path / "skill-documents")
    stray = documents.root / "demo" / "notes" / "v-1" / "SKILL.md"
    stray.parent.mkdir(parents=True)
    stray.write_text("x")
    assert documents._copies("demo") == set() and stray.exists()


def test_windows_storage_preserves_drive_unc_and_device_prefixes():
    from box_agent.plugins.self_evolve.records import _windows_io_path

    assert _windows_io_path(r"C:\user\memory") == r"\\?\C:\user\memory"
    assert _windows_io_path(r"\\host\share\memory") == r"\\?\UNC\host\share\memory"
    for path in (r"\\?\C:\user\memory", r"\\?\UNC\host\share\memory", r"\\.\C:\memory"):
        assert _windows_io_path(path) == path


def test_windows_long_path_failure_is_named():
    long = Path("C:/" + "d" * 300 + "/SKILL.md")
    error = path_error(long, FileNotFoundError(errno.ENOENT, "missing"), windows=True)
    assert isinstance(error, PathTooLong) and error.code == "path_too_long"
    short = path_error(Path("C:/x/SKILL.md"), FileNotFoundError(errno.ENOENT, "missing"), windows=True)
    assert not isinstance(short, PathTooLong)
    assert not isinstance(path_error(long, FileNotFoundError(), windows=False), PathTooLong)
    ranged = OSError(errno.ENOENT, "too long")
    ranged.winerror = 206
    assert isinstance(path_error(Path("C:/x"), ranged, windows=True), PathTooLong)


def test_expert_uses_one_record_store_across_downgrades(tmp_path):
    roots = [tmp_path / "expert"]
    previous = tmp_path / "experts" / digest([str(root) for root in roots])
    current = LocalRecords(expert_directory(tmp_path, roots) / "records")
    assert current.save({"skill": "demo", "facts": {}, "observations": {}, "last_qa_id": "before"})
    older = LocalRecords(previous / "records")
    assert older.load("demo")["last_qa_id"] == "before"
    assert older.save({**older.load("demo"), "last_qa_id": "during"})
    reopened = LocalRecords(expert_directory(tmp_path, roots) / "records")
    assert reopened.load("demo")["last_qa_id"] == "during"
    assert list(previous.parent.iterdir()) == [previous]


def test_wall_clock_orders_events_a_few_milliseconds_apart():
    # Windows time.time_ns() before Python 3.13 ticks every ~15.6 ms, which
    # made a version reset and the next catalog read share a stamp.
    from box_agent.plugins.self_evolve.models import wall_clock_ns

    first = wall_clock_ns()
    time.sleep(0.002)
    second = wall_clock_ns()
    assert second > first
    assert abs(first - time.time_ns()) < 1_000_000_000
