"""Read-only macOS build prerequisites; never install dependencies or delete files."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

MINIMUM_FREE_BYTES = 4 * 1024**3


def check_disk_space(output: Path) -> None:
    directory = output.absolute()
    while not directory.exists():
        directory = directory.parent
    available = shutil.disk_usage(directory).free
    if available < MINIMUM_FREE_BYTES:
        raise RuntimeError(
            f"Insufficient disk space for Mac runtime build: {available / 1024**3:.1f} GiB "
            f"free at {directory}; keep at least 4 GiB free and clean verified inactive caches"
        )


def check_node_environment(project: Path) -> dict[str, str]:
    node, npm = shutil.which("node"), shutil.which("npm")
    if not node or not npm:
        raise RuntimeError("Mac PPT packaging requires Node and npm in PATH; select Node 22 LTS")
    package = project / "box_agent/skills/presentation-design/skills/sn-ppt-dsl/package.json"
    # npm already ships semver; use its parser instead of duplicating npm engine rules.
    script = """
const fs=require('node:fs'), {createRequire}=require('node:module');
const load=createRequire(fs.realpathSync(process.argv[1]));
const pkg=JSON.parse(fs.readFileSync(process.argv[2],'utf8'));
if(!pkg.engines?.node || !load('semver').satisfies(process.version,pkg.engines.node))
  throw Error('PPT requires Node '+pkg.engines?.node+'; select the supported Node toolchain');
console.log(JSON.stringify({node:process.version,npm:load('../package.json').version}));
"""
    env = {key: value for key, value in os.environ.items()
           if key not in {"NODE_PATH", "NODE_OPTIONS", "NODE_COMPILE_CACHE", "ELECTRON_RUN_AS_NODE"}}
    result = subprocess.run(
        [node, "-e", script, npm, str(package)], env=env,
        capture_output=True, text=True, timeout=30,
    )
    if result.returncode:
        raise RuntimeError("Mac PPT Node/npm preflight failed: " + result.stderr[-2000:])
    return json.loads(result.stdout)


def assert_ppt_native_packages(module: Path, arch: str) -> None:
    native = f"sharp-darwin-{arch}"
    binding = module / "node_modules/@img" / native / "lib" / f"{native}.node"
    libvips = module / "node_modules/@img" / f"sharp-libvips-darwin-{arch}" / "lib"
    if not binding.is_file() or binding.is_symlink():
        raise RuntimeError(f"Missing @img/{native}; npm may have skipped the optional native package")
    if not any(file.is_file() and not file.is_symlink() for file in libvips.glob("*.dylib")):
        raise RuntimeError(f"Missing @img/sharp-libvips-darwin-{arch}; reinstall locked optional dependencies")
