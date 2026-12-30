"""Bounded Python discovery and probes shared by environment and execution tools."""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Mapping

from .process_cleanup import await_cleanup, start_cleanup


_PROCESS_CLEANUP_TIMEOUT = 5.0


def python_candidates(runtime_env: Mapping[str, str], workspace: str | None = None) -> list[dict]:
    """Inspect known locations only; never recursively search disks or install."""
    env = {**os.environ, **runtime_env}
    candidates = []
    seen = set()

    def add(value, source):
        if not value:
            return
        path = Path(value).expanduser()
        if not path.is_absolute():
            return
        key = os.path.normcase(str(path))
        if key not in seen:
            seen.add(key)
            candidates.append({"path": str(path), "source": source})

    for name in ("BOX_AGENT_SANDBOX_PYTHON", "BOX_AGENT_BUNDLED_PYTHON",
                 "BOX_AGENT_PYTHON", "BOX_AGENT_PYTHON3"):
        add(env.get(name), "host")
    suffix = Path("Scripts/python.exe" if os.name == "nt" else "bin/python")
    if workspace:
        path = Path(workspace) / ".venv" / suffix
        if path.is_file():
            add(path, "project")
    if env.get("VIRTUAL_ENV"):
        add(Path(env["VIRTUAL_ENV"]) / suffix, "user_venv")
    for name in ("python", "python3"):
        add(shutil.which(name, path=env.get("PATH", "")), "path")
    return candidates


def standalone_python_candidates() -> list[Path]:
    """Only auto-launch known installations, never a workspace venv, shim or arbitrary PATH entry."""
    candidates = []
    if os.name == "nt":
        for variable, suffix in (("ProgramFiles", ""), ("LocalAppData", "Programs/Python")):
            root = Path(os.environ.get(variable, ""))
            if root.is_absolute():
                candidates.extend(root / suffix / f"Python3{minor}/python.exe" for minor in range(14, 9, -1))
    else:
        candidates.extend([Path("/opt/homebrew/bin/python3"), Path("/usr/local/bin/python3")])
        # The macOS /usr/bin stub can prompt to install developer tools.
        if sys.platform != "darwin":
            candidates.append(Path("/usr/bin/python3"))
    if not getattr(sys, "frozen", False) and sys.executable:
        # ipykernel is a required dependency of the Python distribution of Box-Agent.
        candidates.append(Path(sys.executable))
    return [p for p in dict.fromkeys(candidates) if p.is_absolute() and p.is_file() and os.access(p, os.X_OK)]


async def probe_python(path: str, modules: list[str] | None = None, *, isolated: bool = False) -> dict:
    """Run one short-lived process, without installing or importing host fallback packages."""
    modules = list(dict.fromkeys(["ipykernel_launcher", *(modules or [])]))
    if len(modules) > 21 or any(not re.fullmatch(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*", m)
                               for m in modules):
        return {"path": path, "status": "invalid", "error_code": "INVALID_MODULE_NAMES"}
    python = Path(path).expanduser()
    result = {"path": str(python), "status": "unavailable", "executable_ready": False,
              "checked_modules": modules}
    if not python.is_absolute() or not python.is_file():
        return {**result, "error_code": "PYTHON_NOT_FOUND"}
    code = """import importlib, json, sys, sysconfig
missing = []
for name in json.loads(sys.argv[1]):
    try:
        importlib.import_module(name)
    except Exception:
        missing.append(name)
print(json.dumps({'version': sys.version.split()[0], 'missing_modules': missing,
                  'prefix': sys.prefix, 'packages_path': sysconfig.get_path('purelib')}))
"""
    proc = None
    try:
        proc = await asyncio.create_subprocess_exec(
            str(python), "-I" if isolated else "-E", "-B", "-c", code, json.dumps(modules),
            cwd=str(python.parent),
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            **({"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}),
        )
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=15)
        if proc.returncode != 0:
            return {**result, "error_code": "PYTHON_UNRUNNABLE"}
        details = json.loads(stdout.decode("utf-8").splitlines()[-1])
        missing = details["missing_modules"]
        return {
            **result, **details,
            "executable_ready": True,
            "status": "missing_packages" if missing else "ready",
            "kernel_ready": "ipykernel_launcher" not in missing,
            "error_code": ("IPYKERNEL_UNAVAILABLE" if "ipykernel_launcher" in missing
                           else "PYTHON_PACKAGES_UNAVAILABLE" if missing else None),
        }
    except asyncio.TimeoutError:
        return {**result, "error_code": "PYTHON_PROBE_TIMEOUT"}
    except (OSError, ValueError, KeyError, IndexError):
        return {**result, "error_code": "PYTHON_UNRUNNABLE"}
    finally:
        if proc is not None and proc.returncode is None:
            async def cleanup() -> None:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                await proc.wait()

            await await_cleanup(start_cleanup(
                cleanup(), name="python-probe-cleanup", owner=("python-probe", id(proc)),
            ), timeout=_PROCESS_CLEANUP_TIMEOUT)
