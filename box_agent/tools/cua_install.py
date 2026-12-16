"""Explicit CUA installation; shared bytes, never shared daemon ownership."""
from __future__ import annotations

import hashlib
import json
import os
import platform
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, build_opener
from uuid import uuid4
import zipfile

VERSION = "0.38.0"
HASHES = {
    "darwin-universal": "121cf20cafd2cfa69dd720e8967350c6406b22e558be6889de7a1ae3343b6d4b",
    "linux-arm64": "80c9ae66bc7322052dd426c6133c96086b33894bf06c972bca8215384400b33d",
    "linux-x86_64": "31ab9709dd91ce73677e49b9f3e75c6f0d3e4d9625c286c9e58262bfbea698dd",
    "windows-arm64": "d25c8ebfffb34e4c095ea170baf47b87c35dc0d1116f42e46b39df2bcbff8700",
    "windows-x86_64": "5edaa74d0afa1b55a9668dbc4f32736507bd2bd4d75b18ca1dc8881bb12402b5",
}
DIRECTORY = re.compile(rf"^{re.escape(VERSION)}-(darwin|linux|win32)-(arm64|x64)-[a-f0-9-]+$")


def shared_root() -> Path:
    override = os.environ.get("RACCOON_CUA_RESOURCE_DIR")
    if override:
        root = Path(override)
        if not root.is_absolute():
            raise ValueError("RACCOON_CUA_RESOURCE_DIR must be absolute")
        return root
    # User-wide resources, deliberately independent of BOX_AGENT_HOME/profile.
    return Path.home() / ".box-agent" / "resources" / "cua-driver"


def executable(directory: Path) -> Path:
    if sys.platform == "darwin":
        return directory / "CuaDriver.app" / "Contents" / "MacOS" / "cua-driver"
    return directory / ("cua-driver.exe" if sys.platform == "win32" else "cua-driver")


def shared_installation() -> tuple[Path, bool] | None:
    try:
        pointer = json.loads((shared_root() / "current.json").read_text())
        directory = pointer["directory"]
        if not isinstance(directory, str) or not DIRECTORY.fullmatch(directory):
            return None
        arch = "arm64" if platform.machine().lower() in {"arm64", "aarch64"} else "x64"
        if not directory.startswith(f"{VERSION}-{sys.platform}-{arch}-"):
            return None
        driver = executable(shared_root() / directory)
        if not driver.is_file():
            return None
        # Older shared pointers do not identify the original macOS archive.
        official = sys.platform != "darwin" or pointer.get("archiveSha256") == HASHES["darwin-universal"]
        return driver, official
    except (OSError, ValueError, KeyError, TypeError):
        return None


def shared_driver() -> Path | None:
    installed = shared_installation()
    return installed[0] if installed else None


def release(base: str | None = None) -> tuple[str, str]:
    arch = {"aarch64": "arm64", "arm64": "arm64", "x86_64": "x86_64", "amd64": "x86_64"}.get(platform.machine().lower())
    system = {"darwin": "darwin", "win32": "windows", "linux": "linux"}.get(sys.platform)
    if not arch or not system:
        raise ValueError("Unsupported CUA platform")
    target = "darwin-universal" if system == "darwin" else f"{system}-{arch}"
    suffix = ".tar.gz" if system == "darwin" else "-binary." + ("zip" if system == "windows" else "tar.gz")
    root = (base or "").strip() or "https://github.com/trycua/cua/releases/download/"
    parsed = urlsplit(root)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("CUA download base must be an HTTPS directory without credentials, query or fragment")
    return f"{root.rstrip('/')}/cua-driver-rs-v{VERSION}/cua-driver-rs-{VERSION}-{target}{suffix}", HASHES[target]


def safe_path(name: str) -> Path:
    if not name or "\\" in name or "\0" in name or name.startswith("/") or re.match(r"^[a-z]:", name, re.I) or ".." in name.split("/"):
        raise ValueError("Unsafe CUA archive entry")
    return Path(name)


def extract(archive: Path, destination: Path) -> None:
    count = size = 0

    def check(name: str, length: int) -> Path:
        nonlocal count, size
        count += 1
        size += length
        if count > 5000 or size > 500 * 1024 * 1024:
            raise ValueError("CUA archive exceeds extraction limits")
        return destination / safe_path(name)

    if zipfile.is_zipfile(archive):
        with zipfile.ZipFile(archive) as source:
            for entry in source.infolist():
                target = check(entry.filename, entry.file_size)
                mode = entry.external_attr >> 16
                if entry.flag_bits & 1 or stat.S_ISLNK(mode) or (stat.S_IFMT(mode) not in {0, stat.S_IFREG, stat.S_IFDIR}):
                    raise ValueError("Unsupported CUA archive entry")
                if entry.is_dir():
                    target.mkdir(parents=True, exist_ok=True)
                else:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with source.open(entry) as incoming, target.open("xb") as outgoing:
                        shutil.copyfileobj(incoming, outgoing)
    else:
        with tarfile.open(archive) as source:
            for entry in source:
                target = check(entry.name, entry.size)
                if entry.isdir():
                    target.mkdir(parents=True, exist_ok=True)
                elif entry.isfile():
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with source.extractfile(entry) as incoming, target.open("xb") as outgoing:
                        shutil.copyfileobj(incoming, outgoing)
                    target.chmod(entry.mode & 0o777)
                else:
                    raise ValueError("Unsupported CUA archive entry")


def verify_version(driver: Path) -> None:
    output = subprocess.run([str(driver), "--version"], check=True, capture_output=True, text=True, timeout=20).stdout
    if not re.search(rf"(?<![\w.]){re.escape(VERSION)}(?![\w.])", output):
        raise ValueError(f"CUA driver must be version {VERSION}")


def verify(driver: Path) -> None:
    verify_version(driver)
    if sys.platform == "darwin":
        bundle = str(driver.parents[2])
        subprocess.run(["/usr/bin/codesign", "--verify", "--deep", "--strict", bundle],
                       check=True, capture_output=True, timeout=20)
        assess = ["/usr/sbin/spctl", "--assess", "--type", "execute", "-vv"]
        try:
            subprocess.run([*assess, bundle], check=True, capture_output=True, timeout=20)
        except subprocess.CalledProcessError as error:
            if error.returncode != 3 or b"source=Unnotarized Developer ID" not in (error.stderr or b"").splitlines():
                raise
            # Gatekeeper can fetch only the native ticket but assess both slices of a universal app.
            other_arch = "x86_64" if platform.machine().lower() in {"arm64", "aarch64"} else "arm64"
            subprocess.run(["/usr/bin/codesign", "--verify", "--strict", "--arch", other_arch,
                            "--check-notarization", "-R=notarized", bundle],
                           check=True, capture_output=True, timeout=20)
            subprocess.run([*assess, "--ignore-cache", bundle], check=True, capture_output=True, timeout=20)


def supports_pinned_release() -> bool:
    return sys.platform == "darwin" and platform.machine().lower() in {"arm64", "aarch64"}


def install_cua(*, archive: Path | None = None, manifest: Path | None = None,
                allow_development: bool = False) -> Path:
    """Install an explicit receipted package or reuse/download the official release."""
    from box_agent.plugins.cua import pinned_release

    if archive is not None or manifest is not None or allow_development:
        if archive is None or manifest is None:
            raise ValueError("Supply both --archive and --manifest for a local Driver release")
        return pinned_release.install_release(archive, manifest, allow_development=allow_development)

    url, expected = release(os.environ.get("RACCOON_CUA_DOWNLOAD_BASE_URL"))
    # The macOS ARM64 REPL shares verified installation receipts. Other platforms
    # retain their existing standalone Driver installation contract.
    mac_repl = supports_pinned_release()
    installed = pinned_release.installed_release() if mac_repl else shared_installation()
    if installed:
        existing, official = installed
        try:
            if official:
                verify_version(existing)
            else:
                verify(existing)
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
            pass  # Repair in a new directory; keep the old pointer until verified.
        else:
            return existing
    root = shared_root()
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    # Unique destinations + atomic pointer replacement allow concurrent hosts
    # without replacing binaries used by a running daemon.
    with tempfile.TemporaryDirectory(prefix=".install-", dir=root) as task:
        archive = Path(task) / "archive"
        digest = hashlib.sha256()
        downloaded = 0
        deadline = time.monotonic() + 300
        with build_opener(HttpsRedirect()).open(url, timeout=30) as response, archive.open("xb") as output:
            if urlsplit(response.url).scheme != "https":
                raise ValueError("CUA download redirected outside HTTPS")
            while chunk := response.read(1024 * 1024):
                downloaded += len(chunk)
                if downloaded > 200 * 1024 * 1024 or time.monotonic() > deadline:
                    raise ValueError("CUA download exceeds size/time limit")
                digest.update(chunk)
                output.write(chunk)
        if digest.hexdigest() != expected:
            raise ValueError("CUA archive SHA-256 mismatch")
        stage = Path(task) / "unpacked"
        stage.mkdir()
        extract(archive, stage)
        payload = stage
        if not executable(payload).is_file():
            candidates = [item for item in stage.iterdir() if item.is_dir() and executable(item).is_file()]
            if len(candidates) != 1:
                raise ValueError("CUA archive has no unique executable payload")
            payload = candidates[0]
        driver = executable(payload)
        if sys.platform != "win32":
            driver.chmod(0o755)
        verify_version(driver)
        if mac_repl:
            receipt = {
                "schema_version": 1, "platform": "darwin-arm64", "version": VERSION,
                "size_bytes": downloaded,
                "archive_sha256": expected,
                "signing": "official",
            }
            return pinned_release.publish_verified_release(payload, receipt, Path(task))
        arch = "arm64" if platform.machine().lower() in {"arm64", "aarch64"} else "x64"
        directory = f"{VERSION}-{sys.platform}-{arch}-{uuid4()}"
        destination = root / directory
        payload.rename(destination)
        pointer = root / f".current-{uuid4()}.json"
        try:
            pointer.write_text(json.dumps({"directory": directory, "archiveSha256": expected}), encoding="utf-8")
            pointer.replace(root / "current.json")
        finally:
            pointer.unlink(missing_ok=True)
        return executable(destination)


class HttpsRedirect(HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, message, headers, url):
        if urlsplit(url).scheme != "https":
            raise ValueError("CUA download redirected outside HTTPS")
        return super().redirect_request(request, fp, code, message, headers, url)
