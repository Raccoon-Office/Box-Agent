"""Isolated scratch staging, async Office profile cleanup, and COM render mutex."""

from __future__ import annotations

from contextlib import contextmanager, suppress
import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
import tempfile
import time


_SOFFICE_VERSION_CACHE: dict[str, str] = {}


@contextmanager
def pending_file(directory: Path | None, suffix: str):
    """Yield a closed staging file on the destination volume for atomic rename."""
    with tempfile.NamedTemporaryFile(dir=directory, suffix=suffix, prefix=".ppt068-", delete=False) as stream:
        path = Path(stream.name)
    try:
        yield path
    finally:
        if path.exists():
            with suppress(OSError):
                path.unlink()


def reclaim(path: Path, token: str) -> None:
    if (path.is_symlink() or path.parent.resolve() != Path(tempfile.gettempdir()).resolve()
            or not path.name.startswith("ppt068-render-")):
        return
    marker = path / ".render-owner"
    if len(token) == 32 and not marker.is_symlink() and marker.read_text(encoding="utf-8") == token:
        shutil.rmtree(path, ignore_errors=True)


@contextmanager
def office_scratch():
    """Keep Office temporary profiles outside the deck and reclaim asynchronously."""
    folder = Path(tempfile.mkdtemp(prefix="ppt068-render-"))
    token = secrets.token_hex(16)
    (folder / ".render-owner").write_text(token, encoding="utf-8")
    try:
        yield folder
    finally:
        with suppress(OSError):
            subprocess.Popen(
                [sys.executable, __file__, str(folder), token],
                cwd=folder.parent,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                close_fds=True,
                start_new_session=os.name == "posix",
            )


@contextmanager
def powerpoint_com_lock(timeout_seconds: float = 180.0):
    """Serialize desktop PowerPoint COM PDF exports across concurrent workers."""
    if os.name != "nt":
        yield
        return
    import msvcrt

    lock_path = Path(tempfile.gettempdir()) / "sn_ppt_powerpoint_com.lock"
    deadline = time.monotonic() + timeout_seconds
    stream = lock_path.open("a+b")
    locked = False
    try:
        if os.fstat(stream.fileno()).st_size == 0:
            with suppress(OSError):
                stream.write(b"0")
                stream.flush()
        while True:
            stream.seek(0)
            try:
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                locked = True
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"Timed out waiting for PowerPoint COM lock after {timeout_seconds:.0f}s")
                time.sleep(0.15)
        yield
    finally:
        if locked:
            with suppress(OSError):
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
        stream.close()


def _windows_version_ini(office_path: Path) -> str | None:
    ini = office_path.with_name("version.ini")
    if not ini.is_file():
        return None
    with suppress(OSError, UnicodeDecodeError):
        raw = ini.read_text(encoding="utf-8", errors="replace")
        kv = {}
        for line in raw.splitlines():
            if "=" in line and not line.startswith("["):
                k, v = line.split("=", 1)
                kv[k.strip().lower()] = v.strip()
        buildid = kv.get("buildid", "")
        update_id = kv.get("updateid", "").split("_")[0:2]
        label = " ".join(p for p in update_id if p) or "LibreOffice"
        if buildid:
            return f"{label} ({buildid[:12]})"
    return None


def cached_soffice_version(office: str, command_prefix: list[str], env: dict[str, str]) -> str:
    """Cache LibreOffice --version per executable path to avoid extra process spawns."""
    office_path = Path(office)
    key = str(office_path.resolve()) if office_path.exists() else office
    if key in _SOFFICE_VERSION_CACHE:
        return _SOFFICE_VERSION_CACHE[key]
    cache_file = Path(tempfile.gettempdir()) / "sn_ppt_soffice_versions.json"
    with suppress(OSError, ValueError, TypeError):
        if cache_file.is_file():
            data = json.loads(cache_file.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get(key), str) and data[key].strip():
                _SOFFICE_VERSION_CACHE[key] = data[key].strip()
                return _SOFFICE_VERSION_CACHE[key]
    version = _windows_version_ini(office_path) if (os.name == "nt" and office_path.is_file()) else None
    if not version:
        version = subprocess.run(
            [*command_prefix, "--version"],
            encoding="utf-8",
            errors="replace",
            check=True,
            capture_output=True,
            timeout=15,
            env=env,
        ).stdout.strip()
    if version:
        _SOFFICE_VERSION_CACHE[key] = version
        with suppress(OSError):
            existing = {}
            if cache_file.is_file():
                with suppress(ValueError, OSError):
                    existing = json.loads(cache_file.read_text(encoding="utf-8"))
            if not isinstance(existing, dict):
                existing = {}
            existing[key] = version
            cache_file.write_text(json.dumps(existing, ensure_ascii=False), encoding="utf-8")
    return version


if __name__ == "__main__" and len(sys.argv) == 3:
    with suppress(OSError):
        reclaim(Path(sys.argv[1]), sys.argv[2])
