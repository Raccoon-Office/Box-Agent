"""Verified local release installation for the imported REPL.

The release manifest is a user-supplied local build receipt, not a signature or
download trust root. Official downloads use the archive hash pinned in the CLI.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import re
import subprocess
import tempfile
from uuid import uuid4

from box_agent.tools.cua_install import (
    HASHES, VERSION, executable, extract, shared_root, supports_pinned_release, verify,
)


def digest(path: Path) -> str:
    result = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(1024 * 1024):
            result.update(chunk)
    return result.hexdigest()


def validate_receipt(receipt: dict, *, official: bool = False) -> None:
    if not isinstance(receipt, dict) or receipt.get("schema_version") != 1:
        raise ValueError("Unsupported Driver release manifest")
    if not supports_pinned_release() or receipt.get("platform") != "darwin-arm64":
        raise ValueError("This Driver release requires macOS ARM64")
    if official:
        return
    for key in ("archive_sha256", "executable_sha256"):
        if not isinstance(receipt.get(key), str) or not re.fullmatch(r"[a-f0-9]{64}", receipt[key]):
            raise ValueError(f"Invalid {key}")


def installed_release() -> tuple[Path, bool] | None:
    try:
        root = shared_root()
        directory = json.loads((root / "current-repl.json").read_text())["directory"]
        if not isinstance(directory, str) or not re.fullmatch(r"repl-[a-f0-9]{40}-[a-f0-9]{32}", directory):
            return None
        payload = root / directory
        receipt = json.loads((payload / "driver-release.json").read_text())
        official = (
            isinstance(receipt, dict)
            and receipt.get("signing") == "official"
            and receipt.get("version") == VERSION
            and receipt.get("archive_sha256") == HASHES["darwin-universal"]
        )
        validate_receipt(receipt, official=official)
        driver = executable(payload)
        if not driver.is_file() or (not official and digest(driver) != receipt["executable_sha256"]):
            return None
        return driver, official
    except (OSError, ValueError, KeyError, TypeError):
        return None


def installed_pinned_driver() -> str | None:
    installed = installed_release()
    return str(installed[0]) if installed else None


def publish_verified_release(payload: Path, receipt: dict, staging: Path) -> Path:
    """Activate a verified payload in the resource root containing its staging directory."""
    root = staging.parent
    (payload / "driver-release.json").write_text(json.dumps(receipt, indent=2) + "\n")
    directory = f"repl-{receipt['archive_sha256'][:40]}-{uuid4().hex}"
    payload.rename(root / directory)
    pointer = staging / "current-repl.json"
    pointer.write_text(json.dumps({"directory": directory}) + "\n")
    pointer.replace(root / "current-repl.json")
    return executable(root / directory)


def install_release(archive: Path, manifest: Path, *, allow_development: bool = False) -> Path:
    receipt = json.loads(manifest.read_text())
    validate_receipt(receipt)
    development = receipt.get("signing") == "adhoc-development"
    if development and not allow_development:
        raise ValueError("Ad-hoc release requires explicit --allow-development-signature")
    if (archive.stat().st_size != receipt.get("size_bytes")
            or digest(archive) != receipt["archive_sha256"]):
        raise ValueError("Driver archive SHA-256 or size mismatch")
    root = shared_root()
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.TemporaryDirectory(prefix=".repl-install-", dir=root) as task:
        stage = Path(task) / "payload"
        stage.mkdir()
        extract(archive, stage)
        driver = executable(stage)
        if digest(driver) != receipt["executable_sha256"]:
            raise ValueError("Driver executable SHA-256 mismatch")
        if development:
            subprocess.run(["/usr/bin/codesign", "--verify", "--deep", "--strict",
                            str(driver.parents[2])], check=True, capture_output=True, timeout=20)
        else:
            verify(driver)  # Retain Gatekeeper verification for non-development packages.
        return publish_verified_release(stage, receipt, Path(task))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path, required=True)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--allow-development-signature", action="store_true")
    args = parser.parse_args()
    print(install_release(args.archive, args.manifest,
                          allow_development=args.allow_development_signature))


if __name__ == "__main__":
    main()
