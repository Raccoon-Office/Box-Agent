"""Build a self-contained Worker directory with the standard library only."""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import shutil
import tarfile
import urllib.request
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
SOURCE = HERE.parents[1] / "box_agent"
VERSION = "0.28.3"
NPM_SHA256 = "bc3accb122c2c5d840b26ce56b100a21ab94aea4fe387a5b5c072ec6a88b7a62"
RUNTIME = ("pyodide.js", "pyodide.asm.js", "pyodide.asm.wasm", "python_stdlib.zip", "pyodide-lock.json")
PACKAGES = "pydantic pyyaml httpx jsonschema click anyio certifi idna sniffio httpcore h11".split()
# Skip desktop registration side effects and the file_tools/read_tool import cycle.
EMPTY_INIT = (".", "tools", "llm", "kernel", "tools/file")


def download(url: str, digest: str) -> bytes:
    with urllib.request.urlopen(url, timeout=90) as response:
        data = response.read()
    if hashlib.sha256(data).hexdigest() != digest:
        raise ValueError(f"Unexpected download digest for {url}")
    return data


def assets(output: Path, cache: Path | None) -> None:
    if cache and all((cache / file).is_file() for file in RUNTIME):
        for file in RUNTIME:
            shutil.copyfile(cache / file, output / file)
    else:
        url = f"https://registry.npmjs.org/pyodide/-/pyodide-{VERSION}.tgz"
        with tarfile.open(fileobj=io.BytesIO(download(url, NPM_SHA256))) as tar:
            for file in RUNTIME:
                with tar.extractfile(f"package/{file}") as member:
                    (output / file).write_bytes(member.read())
    lock = json.loads((output / "pyodide-lock.json").read_bytes())
    pending, copied = set(PACKAGES), set()
    while pending:
        name = pending.pop().replace("_", "-")
        if name in copied:
            continue
        package = lock["packages"][name]
        file = package["file_name"]
        if cache and (cache / file).is_file():
            shutil.copyfile(cache / file, output / file)
        else:
            url = f"https://cdn.jsdelivr.net/pyodide/v{VERSION}/full/{file}"
            (output / file).write_bytes(download(url, package["sha256"]))
        copied.add(name)
        pending.update(package["depends"])


def bundle(path: Path) -> None:
    """Package only the kernel, default engine and their Python dependencies."""
    with zipfile.ZipFile(path, "w") as archive:
        for name in ("browser_permissions.py", "browser_child.py"):
            archive.writestr(zipfile.ZipInfo(name), (HERE / name).read_bytes(), zipfile.ZIP_DEFLATED)
        for name in (HERE / "modules.txt").read_text(encoding="utf-8").split():
            source = SOURCE / f"{name}.py"
            folder = source.parent.relative_to(SOURCE).as_posix()
            skip = folder in EMPTY_INIT and source.stem == "__init__"
            data = b"" if skip else source.read_bytes()
            archive.writestr(zipfile.ZipInfo(f"box_agent/{name}.py"), data, zipfile.ZIP_DEFLATED)


def build(output: Path, cache: Path | None = None) -> None:
    output.mkdir(parents=True, exist_ok=True)
    assets(output, cache)
    bundle(output / "kernel.zip")
    for file in ("adapter.py", "history.js"):
        shutil.copyfile(HERE / file, output / file)
    script = (HERE / "worker.js").read_text(encoding="utf-8")
    (output / "worker.js").write_text(script.replace("__PACKAGES__", json.dumps(PACKAGES)), encoding="utf-8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--cache", type=Path, help="Optional extracted Pyodide package and wheel directory")
    args = parser.parse_args()
    build(args.output, args.cache)
