"""Cross-platform storage semantics of the Skill self-evolve plugin."""

from __future__ import annotations

import errno
import os
import subprocess
import sys
import textwrap
import time
from pathlib import Path, PureWindowsPath
from types import SimpleNamespace

import pytest

from box_agent.plugins.self_evolve import store
from box_agent.plugins.self_evolve.models import digest
from box_agent.plugins.self_evolve.records import (
    WINDOWS_MAX_PATH, LocalRecords, PathTooLong, path_error, version_folder,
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


def test_version_folders_stay_short():
    assert version_folder("1.0") == "v-1.0"
    assert version_folder("2024.12.01-rc.1") == "v-2024.12.01-rc.1"
    for version in ("0f8fad5b-d9cb-469f-a165-70867728950e", "版本" * 30):
        folder = version_folder(version)
        assert folder.startswith("h-") and len(folder) == 18


def test_expert_copy_path_fits_windows_max_path():
    # A long Windows profile, a non-default identity, an expert and a hub versionId.
    memory = PureWindowsPath(r"C:\Users\firstname.lastname\.box-agent\memory")
    base = memory / "identities" / ("0" * 64) / "self_evolve" / "experts" / ("0" * 16)
    skill = SimpleNamespace(name="document-analysis-pro", skill_path=Path("/x/SKILL.md"))
    relative = SkillDocuments(Path("skill-documents")).path(skill, "0f8fad5b-d9cb-469f-a165-70867728950e")
    full = base.joinpath(*relative.parts)
    pending = full.parent / ".pending-a1b2c3d4"
    assert len(str(full)) < WINDOWS_MAX_PATH and len(str(pending)) < WINDOWS_MAX_PATH


def test_legacy_copies_move_into_the_short_layout(tmp_path):
    documents = SkillDocuments(tmp_path / "skill-documents")
    skill = SimpleNamespace(name="demo", skill_path=tmp_path / "src" / "demo" / "SKILL.md")
    origin = _origin(skill)
    folder = documents.root / "demo"
    long_version = "0f8fad5b-d9cb-469f-a165-70867728950e"
    legacy = {
        folder / origin / "v-1" / "SKILL.md": documents.path(skill, "1"),
        folder / origin / ("v-" + long_version) / "SKILL.md": documents.path(skill, long_version),
        folder / ("a" * 64) / ("h-" + "b" * 64) / "SKILL.md": folder / ("a" * 16) / ("h-" + "b" * 16) / "SKILL.md",
    }
    for path in legacy:
        path.parent.mkdir(parents=True)
        path.write_text(path.parent.name)
    with documents.records.locked(documents.records.path("demo")):
        copies = documents._copies("demo")
    assert copies == set(legacy.values())
    for old, new in legacy.items():
        assert not old.exists() and new.read_text() == old.parent.name
    assert not (folder / origin).exists() and not (folder / ("a" * 64)).exists()


def test_existing_short_copy_wins_over_its_legacy_duplicate(tmp_path):
    documents = SkillDocuments(tmp_path / "skill-documents")
    skill = SimpleNamespace(name="demo", skill_path=tmp_path / "SKILL.md")
    current = documents.path(skill, "1")
    old = documents.root / "demo" / _origin(skill) / "v-1" / "SKILL.md"
    for path, text in ((current, "new"), (old, "old")):
        path.parent.mkdir(parents=True)
        path.write_text(text)
    assert documents._copies("demo") == {current}
    assert current.read_text() == "new" and not old.exists()


def test_unrelated_folders_are_left_alone(tmp_path):
    documents = SkillDocuments(tmp_path / "skill-documents")
    stray = documents.root / "demo" / "notes" / "v-1" / "SKILL.md"
    stray.parent.mkdir(parents=True)
    stray.write_text("x")
    assert documents._copies("demo") == set() and stray.exists()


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


def test_existing_full_digest_expert_folder_is_kept(tmp_path):
    roots = [tmp_path / "expert"]
    short = expert_directory(tmp_path, roots)
    assert len(short.name) == 16 and short.parent == tmp_path / "experts"
    legacy = tmp_path / "experts" / digest([str(root) for root in roots])
    legacy.mkdir(parents=True)
    assert expert_directory(tmp_path, roots) == legacy


def test_wall_clock_orders_events_a_few_milliseconds_apart():
    # Windows time.time_ns() before Python 3.13 ticks every ~15.6 ms, which
    # made a version reset and the next catalog read share a stamp.
    from box_agent.plugins.self_evolve.models import wall_clock_ns

    first = wall_clock_ns()
    time.sleep(0.002)
    second = wall_clock_ns()
    assert second > first
    assert abs(first - time.time_ns()) < 1_000_000_000
