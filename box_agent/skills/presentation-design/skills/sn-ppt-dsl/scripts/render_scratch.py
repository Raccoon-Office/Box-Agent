"""A render's private Office profile lives in host scratch, outside the deck."""

from contextlib import contextmanager, suppress
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
import tempfile


@contextmanager
def pending_file(directory, suffix):
    """Yield a closed staging file on the destination volume for a later rename."""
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
    if len(token) == 32 and not marker.is_symlink() and marker.read_text() == token:
        shutil.rmtree(path)


@contextmanager
def office_scratch():
    folder = Path(tempfile.mkdtemp(prefix="ppt068-render-"))
    token = secrets.token_hex(16)
    (folder / ".render-owner").write_text(token)
    try:
        yield folder
    finally:
        # The helper inherits host file protections. A denied delete leaves OS
        # scratch for the host to reclaim and cannot mark the render as failed.
        with suppress(OSError):
            # Windows locks a process's working directory until it exits.
            subprocess.Popen([sys.executable, __file__, str(folder), token],
                             cwd=folder.parent, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, close_fds=True,
                             start_new_session=os.name == "posix")


@contextmanager
def staging_directory(parent: Path):
    # Keep publication atomic even when the OS temp directory is on another volume.
    folder = Path(tempfile.mkdtemp(prefix=".sn-ppt-preview-", dir=parent))
    try:
        yield folder
    finally:
        with suppress(OSError):
            if not any(folder.iterdir()):
                folder.rmdir()
            # Keep interrupted exports here for preview recovery.


if __name__ == "__main__" and len(sys.argv) == 3:
    with suppress(OSError):
        reclaim(Path(sys.argv[1]), sys.argv[2])
