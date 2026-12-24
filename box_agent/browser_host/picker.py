"""One native folder dialog per interpreter, always on its main thread."""

import asyncio
import subprocess
import sys
from pathlib import Path


def choose(initial: str) -> str:
    import tkinter
    from tkinter.filedialog import askdirectory

    window = tkinter.Tk()
    try:
        window.withdraw()
        window.attributes("-topmost", True)
        return askdirectory(parent=window, initialdir=initial, mustexist=True) or ""
    finally:
        window.destroy()


async def pick_folder(root: Path) -> str:
    # Never leave Tcl objects for a later GC cycle in a different executor thread.
    child = await asyncio.create_subprocess_exec(
        sys.executable, "-I", "-S", str(Path(__file__).resolve()), str(root),
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    try:
        output, _ = await child.communicate()
    finally:
        if child.returncode is None:
            child.kill()
            await child.wait()
    if child.returncode:
        raise OSError("Native folder picker unavailable")
    return output.decode("utf-8")


if __name__ == "__main__":
    sys.stdout.buffer.write(choose(sys.argv[1]).encode("utf-8"))
