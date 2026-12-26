"""Build-time contract for Linux runtimes using an AIO dependency image."""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

NODE_SKILLS = {
    "standard": "presentation-suite/skills/sn-ppt-standard/scripts/export_pptx",
    "design": "presentation-design/skills/sn-ppt-dsl",
}
# Keep the image manifest keys while following the runtime's shared font layout.
FONT_RESOURCES = {
    "standard": "assets/fonts",
    "design": "skills/presentation-design/skills/sn-ppt-dsl/assets/fonts",
}


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def tree_sha256(root: Path) -> str:
    """Hash resource names and bytes; never follow a source symlink."""
    if root.is_symlink() or not root.is_dir():
        raise ValueError(f"Missing or redirected dependency resource: {root}")
    entries = []
    for path in sorted(root.rglob("*")):
        if path.is_symlink():
            raise ValueError(f"Redirected dependency resource: {path}")
        if path.is_file():
            entries.append([path.relative_to(root).as_posix(), file_sha256(path)])
    if not entries:
        raise ValueError(f"Empty dependency resource: {root}")
    return hashlib.sha256(json.dumps(entries, separators=(",", ":"), ensure_ascii=True).encode()).hexdigest()


def source_requirements(project: Path) -> dict:
    skills = project / "box_agent/skills"
    locks = {}
    for name, relative in NODE_SKILLS.items():
        if not (skills / Path(relative).parts[0]).exists():
            continue  # SH packages only ppt-fast, without the optional renderers.
        path = skills / relative / "package-lock.json"
        if path.resolve() != path or not path.is_file():
            raise ValueError(f"Missing or redirected dependency lock: {path}")
        locks[name] = file_sha256(path)
    return {"nodePackageLockSha256": locks,
            "fontTreeSha256": {name: tree_sha256(project / "box_agent" / relative)
                               for name, relative in FONT_RESOURCES.items()
                               if name != "design" or name in locks}}


def check_manifest(path: Path, project: Path) -> dict:
    raw = path.read_bytes()
    if len(raw) > 256 * 1024:
        raise ValueError("Dependency image manifest is too large")
    manifest = json.loads(raw)
    if (manifest.get("schemaVersion") != 1 or manifest.get("kind") != "box-agent-dependency-image"
            or not isinstance(manifest.get("version"), str)
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,95}", manifest["version"])):
        raise ValueError("Invalid dependency image manifest")
    system = manifest.get("systemRequirements", {})
    if system.get("architecture") != "x86_64" or system.get("pythonAbi") != "cpython-310":
        raise ValueError("Dependency image requires the Linux x64 / Python 3.10 AIO baseline")
    for name, expected in source_requirements(project).items():
        actual = manifest.get(name)
        if not isinstance(actual, dict) or any(actual.get(k) != v for k, v in expected.items()):
            raise ValueError(f"Dependency image does not match Skill resources: {name}")
    return {"schemaVersion": 1, "manifestSha256": hashlib.sha256(raw).hexdigest(),
            "version": manifest["version"]}
