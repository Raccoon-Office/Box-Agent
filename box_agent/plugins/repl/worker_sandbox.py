"""macOS process confinement for GUI JavaScript below full session access."""

import os
from pathlib import Path

_SANDBOX_EXEC = Path("/usr/bin/sandbox-exec")

# Node needs its executable, the trusted wrapper, system libraries and the
# inherited RPC socket. File operations, new connections and subprocesses
# stay denied. GUI operations are dispatched and checked in the Python host.
_PROFILE = """(version 1)
(deny default)
(import "dyld-support.sb")
(allow process-exec (literal (param "NODE")))
(allow file-read* file-map-executable (literal (param "NODE"))
       (subpath "/System/Library") (subpath "/usr/lib"))
(allow file-read* (literal (param "SCRIPT")) (literal "/dev/null")
       (literal "/dev/random") (literal "/dev/urandom"))
(allow file-read-metadata (path-ancestors (param "SCRIPT")) (path-ancestors (param "NODE")))
(allow sysctl-read (sysctl-name-prefix "hw.") (sysctl-name-prefix "kern.os")
       (sysctl-name "kern.argmax" "kern.hostname" "kern.version" "kern.usrstack64" "vm.pagesize"))
"""


def sandbox_available() -> bool:
    return _SANDBOX_EXEC.is_file() and os.access(_SANDBOX_EXEC, os.X_OK)


def sandbox_command(node: str, script: Path) -> list[str]:
    executable = str(Path(node).resolve(strict=True))
    entry = str(script.resolve(strict=True))
    return [str(_SANDBOX_EXEC), "-D", f"NODE={executable}", "-D", f"SCRIPT={entry}",
            "-p", _PROFILE, executable, entry]
