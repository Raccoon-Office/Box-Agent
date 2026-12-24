"""Build a self-contained Pyodide Worker from the synced project environment."""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import shutil
import tarfile
import urllib.request
import zipfile
from importlib.metadata import distribution
from pathlib import Path

HERE = Path(__file__).resolve().parent
SOURCE = HERE.parents[1] / "box_agent"
VERSION = "0.28.3"
NPM_SHA256 = "bc3accb122c2c5d840b26ce56b100a21ab94aea4fe387a5b5c072ec6a88b7a62"
RUNTIME = ("pyodide.js", "pyodide.asm.js", "pyodide.asm.wasm", "python_stdlib.zip", "pyodide-lock.json")
PACKAGES = "pydantic pyyaml httpx jsonschema click anyio certifi idna sniffio httpcore h11 sqlite3".split()

# The native tool registry imports the MCP SDK even when the executor owns
# all live connections. Use its installed pure-Python modules and metadata.
SDK_PACKAGES = (
    "mcp", "httpx-sse", "starlette", "sse-starlette", "pydantic-settings",
    "python-dotenv", "python-multipart", "uvicorn", "typing-inspection",
)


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
    """Preserve package initializers, native session assembly and bundled prompts."""
    with zipfile.ZipFile(path, "w") as archive:
        for name in sorted(file.name for file in HERE.glob("browser_*.py")):
            archive.writestr(zipfile.ZipInfo(name), (HERE / name).read_bytes(), zipfile.ZIP_DEFLATED)
        for dependency in SDK_PACKAGES:
            for file in distribution(dependency).files:
                if file.is_absolute() or ".." in file.parts:
                    continue
                if file.suffix == ".py" or file.name == "METADATA" or file.name.startswith("LICENSE"):
                    archive.writestr(zipfile.ZipInfo(file.as_posix()), file.read_binary(), zipfile.ZIP_DEFLATED)
        for pattern in (HERE / "modules.txt").read_text(encoding="utf-8").split():
            for source in sorted(SOURCE.glob(pattern)):
                name = source.relative_to(SOURCE.parent).as_posix()
                archive.writestr(zipfile.ZipInfo(name), source.read_bytes(), zipfile.ZIP_DEFLATED)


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
