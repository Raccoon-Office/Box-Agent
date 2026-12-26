"""Check the built-in files against the release and the client ZIP against its npm lock."""

from hashlib import sha256
import json
import os
from pathlib import Path

from scripts import package_ppt_design_preview as preview

from tests.skill_bundles import requires_bundle

pytestmark = requires_bundle("presentation-design")


REPO = Path(__file__).resolve().parents[1]
DESIGN = REPO / "box_agent/skills/presentation-design"
DSL = DESIGN / "skills/sn-ppt-dsl"


def test_bundled_files_match_the_release_except_for_declared_changes():
    source = json.loads((DESIGN / "source.json").read_bytes())
    manifest = (REPO / "tests/fixtures/ppt_design_0_6_8_release.json").read_bytes()
    assert sha256(manifest).hexdigest() == source["release_manifest_sha256"]
    release = json.loads(manifest)
    assert release["version"] == source.get("upstream_version", source["version"])
    aliases = source["skill_names"]
    assert preview.NAMES == {builtin: upstream for upstream, builtin in aliases.items()}
    omitted = set(source["omitted_upstream_files"])
    assert omitted <= release["files"].keys()

    expected = set()
    changed = set()
    for name, digest in release["files"].items():
        path = Path(name)
        if path.parts[0] != "modules" or {"node_modules", "licenses"}.intersection(path.parts) or name in omitted:
            continue
        relative = Path("skills", aliases[path.parts[1]], *path.parts[2:])
        expected.add(relative)
        data = (DESIGN / relative).read_bytes()
        if sha256(data).hexdigest() != digest and b"\0" not in data:
            # Private module names are mapped on integration. Git can check text out as CRLF.
            data = data.replace(b"\r\n", b"\n")
            for upstream, builtin in aliases.items():
                data = data.replace(builtin.encode(), upstream.encode())
        if sha256(data).hexdigest() != digest:
            changed.add(relative.as_posix())
    assert changed == set(source["integration_overrides"])

    bundled = set()
    for root, directories, files in os.walk(DESIGN / "skills"):
        directories[:] = [d for d in directories if d not in {"node_modules", "__pycache__", "tests", ".pytest_cache"}]
        bundled.update((Path(root) / f).relative_to(DESIGN) for f in files if f != ".DS_Store")
    additions = {Path(name) for name in source["integration_additions"]}
    assert additions == {Path("skills/sn-ppt-dsl/scripts/check_numbers.py")}
    assert not additions.intersection(expected)
    assert bundled == expected | additions


def test_mac_preview_ships_all_locked_renderer_dependencies():
    manifest = json.loads((DSL / "package.json").read_bytes())
    packages = json.loads((DSL / "package-lock.json").read_bytes())["packages"]
    native = set(preview.NATIVE)
    assert manifest["dependencies"] == packages[""]["dependencies"]
    assert manifest["dependencies"].keys() <= set(preview.JS) | native
    for name in native:
        package = packages[f"node_modules/{name}"]
        needed = set(package.get("dependencies", {}))
        for optional in package.get("optionalDependencies", {}):
            target = packages[f"node_modules/{optional}"]
            if "darwin" in target.get("os", ["darwin"]) and "arm64" in target.get("cpu", ["arm64"]):
                needed.add(optional)
        assert needed <= native, (name, needed - native)
