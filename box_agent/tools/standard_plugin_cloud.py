"""Linux user-resource layout and launch boundary for standard cloud plugins."""
from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import asynccontextmanager
from functools import partial
import hashlib
import os
from pathlib import Path
import re
import stat
import sys
import tempfile
from typing import TYPE_CHECKING

from box_agent.plugins.standard_package import inspect_standard_plugin, needs_cloud_version_retry

from .standard_plugin_projection import PluginFileReader

if TYPE_CHECKING:
    from .mcp_sources import ResolvedMcpServer


# A stalled volume must not consume prompt workers. A running copy retains its
# worker through the source recheck even if the caller has already timed out.
_launch_workers = PluginFileReader(limit=4, timeout=1.0)
# Only local temporary copies reach this executor, never the cloud volume.
_cleanup_worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="cloud-cleanup")


def cloud_layout(user: Path, system: Path) -> Path:
    """Require the gateway's pinned pair, not a host-provided plugin directory."""
    home = Path(os.environ.get("BOX_AGENT_HOME", ""))
    if (sys.platform != "linux" or not home.is_absolute() or home == home.parent
            or user != home / "config/user-mcp.json" or system != home / "config/mcp.json"
            or os.environ.get("BOX_AGENT_USER_MCP_CONFIG_PATH") != str(user)
            or os.environ.get("BOX_AGENT_SYSTEM_MCP_CONFIG_PATH") != str(system)):
        raise ValueError("Unavailable cloud MCP layout")
    return home


def _cloud_home(user: Path, system: Path) -> Path:
    home = cloud_layout(user, system)
    if user.parent.resolve(strict=True) != user.parent:
        raise ValueError("Invalid cloud config directory")
    for path in (user, system):
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue  # The first activation can create the user config.
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("Invalid cloud MCP source")
    return home


def _private_directory(path: Path) -> Path:
    # One component at a time; never repair permissions or follow an existing link.
    path.mkdir(mode=0o700, exist_ok=True)
    info = path.lstat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) != 0o700):
        raise ValueError("Invalid private plugin directory")
    return path


def _snapshot_root(directory: str) -> Path:
    root = Path(directory)
    if root.resolve(strict=True) != root:
        raise ValueError("Invalid cloud snapshot directory")
    return _private_directory(root)


def _can_execute(path: Path) -> bool:
    """Check the actual copy filesystem without running a probe or chmod'ing the source."""
    device = path.stat().st_dev
    dev = f"{os.major(device)}:{os.minor(device)}"
    # EFS/NFS and unknown filesystems cannot host the executable copy.
    with open("/proc/self/mountinfo", encoding="utf-8", errors="replace") as mounts:
        local = any(line.split()[2:3] == [dev] and line.partition(" - ")[2].partition(" ")[0] in {
            "tmpfs", "overlay", "ext4", "ext3", "xfs", "btrfs", "zfs", "ramfs",
        } for line in mounts)
    if not local or os.statvfs(path).f_flag & os.ST_NOEXEC:
        return False
    path.chmod(0o700)
    return stat.S_IMODE(path.stat().st_mode) == 0o700 and os.access(path, os.X_OK)


_probe_io = PluginFileReader(limit=1, timeout=2.0)


def bounded_cloud_capabilities(paths: dict[str, str]) -> dict | None:
    """Keep a wedged volume out of the executor joined during ACP shutdown."""
    try:
        return _probe_io.read(lambda: cloud_capabilities(paths))
    except OSError:
        return None


def cloud_capabilities(paths: dict[str, str]) -> dict | None:
    """Probe only the paired target. Failure must not hide ordinary MCP status."""
    try:
        home = _cloud_home(Path(paths.get("user", "")), Path(paths.get("system", "")))
        data = _private_directory(home / "standard-plugin-data")
        with tempfile.TemporaryFile(dir=data) as probe:
            probe.write(b"1")
            probe.flush()
        with tempfile.TemporaryDirectory() as directory:
            probe_path = _snapshot_root(directory) / "probe"
            probe_path.write_bytes(b"1")
            try:
                executable = _can_execute(probe_path)
            except OSError:
                executable = False
    except (OSError, RuntimeError, ValueError):
        return None
    return {"version": 1, "data": True, "packagedCommand": executable}


def _snapshot(source: Path, root: Path, activation: str, digest: str) -> set[str]:
    """Hash exactly the regular bytes copied, never reopen an executable from the projection."""
    if source.resolve(strict=True) != source or root.is_relative_to(source):
        raise ValueError("Invalid cloud activation directory")
    records: list[bytes] = []
    skills: set[str] = set()
    marker = f"\n<!-- raccoon-standard-plugin:{activation} -->\n".encode()
    count = total = 0

    def visit(directory: Path, depth: int) -> None:
        nonlocal count, total
        if depth > 31:
            raise ValueError("Cloud package exceeds directory depth limit")
        with os.scandir(directory) as entries:
            for entry in entries:
                count += 1
                if count > 4094 or entry.name in {".gateway", "box-agent-home"}:
                    raise ValueError("Invalid cloud package entry")
                path = Path(entry.path)
                relative = path.relative_to(source).as_posix()
                if len(f"skills/{source.name}/{relative}".encode()) > 4096:
                    raise ValueError("Cloud package path exceeds upload limit")
                info = entry.stat(follow_symlinks=False)
                if stat.S_ISDIR(info.st_mode):
                    visit(path, depth + 1)
                    continue
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > 16 << 20:
                    raise ValueError("Invalid cloud package file")
                total += info.st_size
                if total > 128 << 20:
                    raise ValueError("Cloud package exceeds upload limit")
                fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                with os.fdopen(fd, "rb") as stream:
                    if not os.path.samestat(info, os.fstat(fd)):
                        raise ValueError("Cloud package changed during copy")
                    content = stream.read(info.st_size + 1)
                if len(content) != info.st_size:
                    raise ValueError("Cloud package changed during copy")
                if entry.name.casefold() == "skill.md":
                    if info.st_size > 1 << 20 or not content.endswith(marker):
                        raise ValueError("Invalid cloud Skill activation")
                    skills.add(relative)
                dest = root / relative
                dest.parent.mkdir(parents=True, exist_ok=True)
                with os.fdopen(os.open(dest, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as output:
                    output.write(content)
                records.append(relative.encode() + b"\0" + hashlib.sha256(content).hexdigest().encode() + b"\n")
                del content  # Do not retain up to 16 MiB per recursion level.

    visit(source, 0)
    if hashlib.sha256(b"".join(sorted(records))).hexdigest() != digest:
        raise ValueError("Cloud package digest mismatch")
    return skills


def _launch_spec(definition: ResolvedMcpServer, root: Path) -> dict:
    cloud, package = definition.standard_cloud, definition.standard_package
    if cloud is None or package is None or definition.owner != "user":
        raise ValueError("Missing cloud plugin declaration")
    user = Path(definition.source_path)
    home = _cloud_home(user, user.with_name("mcp.json"))
    activation = cloud["activation"]
    source = home / "skills/cloud" / f"raccoon-plugin-{activation}"
    skills = _snapshot(source, root, activation, cloud["digest"])
    plan = inspect_standard_plugin(root, for_cloud=True)
    if needs_cloud_version_retry(plan["version"], package["version"]):
        plan = inspect_standard_plugin(root, cloud_activation=activation, for_cloud=True)
    server = plan["mcpServers"].get(definition.name)
    if (not server or plan.get("requiredCapabilities")
            or any(plan.get(k, []) != value for k, value in package.items())
            or skills != {s["path"] + "/SKILL.md" for s in plan["skills"]}
            or any(k.upper() == "PATH" for k in server.get("env", {}))):
        raise ValueError("Cloud package does not match its declaration")

    data = home
    for component in ("standard-plugin-data", package["id"], cloud["installationId"]):
        data = _private_directory(data / component)
    # A relative PATH entry would search the plugin's cwd (possibly persisted DATA).
    search_path = os.pathsep.join(p for p in os.get_exec_path() if os.path.isabs(p))
    if not search_path:
        raise ValueError("No absolute cloud executable search path")
    variables = {"PLUGIN_ROOT": str(root), "PLUGIN_DATA": str(data)}

    def bind(value: str) -> str:
        # ROOT contains only copied regular files; DATA can contain links from a prior run.
        prefix, token, tail = value.partition("${PLUGIN_DATA}/")
        if token:
            # Commas and semicolons are legal in a standalone filename. Never guess
            # where an embedded path ends when it could instead be a list/template.
            if "$" in tail or (prefix and re.search(r"[|:;,]", tail)):
                raise ValueError("Ambiguous cloud data path")
            child = data / tail
            if not child.is_relative_to(data) or ".." in child.parts:
                raise ValueError("Invalid cloud data path")
            current = data
            for part in child.relative_to(data).parts:
                current = current / part
                try:
                    if stat.S_ISLNK(current.lstat().st_mode):
                        raise ValueError("Invalid cloud data path")
                except FileNotFoundError:
                    break
        return re.sub(r"\$\{(PLUGIN_ROOT|PLUGIN_DATA)\}", lambda m: variables[m[1]], value)

    cwd = Path(bind(server.get("cwd", "${PLUGIN_ROOT}")))
    if cwd.is_relative_to(data):
        directory = data
        for part in cwd.relative_to(data).parts:
            directory = _private_directory(directory / part)
    if (not (cwd.is_relative_to(data) or cwd.is_relative_to(root))
            or cwd.resolve(strict=True) != cwd or not cwd.is_dir()):
        raise ValueError("Invalid cloud plugin working directory")
    command = server["command"]
    if command.startswith("${PLUGIN_ROOT}/"):
        executable = Path(bind(command))
        if not executable.stat().st_size or not _can_execute(executable):
            raise ValueError("Packaged cloud executable unavailable")
        command = str(executable)
    return {
        "command": command, "cwd": str(cwd), "args": [bind(arg) for arg in server.get("args", [])],
        "env": {**{k: bind(v) for k, v in server.get("env", {}).items()}, **variables, "PATH": search_path},
    }


def _prepare(definition: ResolvedMcpServer, still_published: Callable[[], bool]) -> tuple[tempfile.TemporaryDirectory, dict]:
    directory = tempfile.TemporaryDirectory(prefix="box-cloud-plugin-")
    try:
        spec = _launch_spec(definition, _snapshot_root(directory.name))
        if not still_published():
            raise ValueError("Cloud plugin activation changed before launch")
        return directory, spec
    except BaseException:
        directory.cleanup()
        raise


@asynccontextmanager
async def cloud_stdio(definition: ResolvedMcpServer, still_published: Callable[[], bool]) -> AsyncIterator[dict]:
    """Own the copy until stdio closes, including cancellation during an off-loop copy."""
    pending = await _launch_workers.submit(partial(_prepare, definition, still_published))
    try:
        directory, spec = await asyncio.wrap_future(pending)
    except asyncio.CancelledError:
        # Cancel unstarted copies. A running writer owns cleanup until it finishes,
        # even if the caller's event loop has already closed.
        def discard(done: Future) -> None:
            if not done.cancelled() and done.exception() is None:
                _cleanup_worker.submit(done.result()[0].cleanup)

        if not pending.cancel():
            pending.add_done_callback(discard)
        raise
    try:
        yield spec
    finally:
        await asyncio.shield(asyncio.get_running_loop().run_in_executor(_cleanup_worker, directory.cleanup))
