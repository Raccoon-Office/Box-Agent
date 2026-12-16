"""Record a built-in PPT Skill revision against its verified upstream release."""

import argparse
from hashlib import sha256
import json
from pathlib import Path
import re


ROOT = Path(__file__).resolve().parents[1]
DESIGN = ROOT / "box_agent/skills/presentation-design"


def update(version: str) -> None:
    if not re.fullmatch(r"\d+\.\d+\.\d+", version):
        raise ValueError("A semantic Skill version is required")
    target = DESIGN / "source.json"
    source = json.loads(target.read_text())
    upstream = source.get("upstream_version", source["version"])
    fixture = ROOT / "tests/fixtures" / ("ppt_design_" + upstream.replace(".", "_") + "_release.json")
    data = fixture.read_bytes()
    if sha256(data).hexdigest() != source["release_manifest_sha256"]:
        raise ValueError("The upstream release manifest hash does not match its provenance")
    release = json.loads(data)
    # The runtime owns the unmodified upstream faces and their notices.
    shared = ROOT / "box_agent/assets/fonts"
    shared_names = {
        "LICENSE": "NotoSansCJKsc-LICENSE.txt",
        "SOURCE.json": "NotoSansCJKsc-SOURCE.json",
    }
    omitted = set(source["omitted_upstream_files"])
    for name in ("NotoSansCJKsc-Regular.otf", "NotoSansCJKsc-Bold.otf", "LICENSE", "SOURCE.json"):
        original = f"modules/ppt068-dsl/assets/fonts/{name}"
        data = (shared / shared_names.get(name, name)).read_bytes()
        if b"\0" not in data:
            data = data.replace(b"\r\n", b"\n")
        if sha256(data).hexdigest() != release["files"][original]:
            raise ValueError(f"Runtime font resource differs from the pinned release: {name}")
        omitted.add(original)
    source["omitted_upstream_files"] = sorted(omitted)
    changed = []
    for name, expected in release["files"].items():
        path = Path(name)
        if (path.parts[0] != "modules" or {"node_modules", "licenses"}.intersection(path.parts)
                or name in source["omitted_upstream_files"]):
            continue
        relative = Path("skills", source["skill_names"][path.parts[1]], *path.parts[2:])
        content = (DESIGN / relative).read_bytes()
        if sha256(content).hexdigest() != expected and b"\0" not in content:
            content = content.replace(b"\r\n", b"\n")
            for original, builtin in source["skill_names"].items():
                content = content.replace(builtin.encode(), original.encode())
        if sha256(content).hexdigest() != expected:
            changed.append(relative.as_posix())
    if version != source["version"]:
        source["base_version"] = source["version"]
        source["base_release_manifest_sha256"] = source["release_manifest_sha256"]
    source.update(version=version, upstream_version=upstream, integration_overrides=sorted(changed))
    source["integration_additions"] = ["skills/sn-ppt-dsl/scripts/check_numbers.py"]
    target.write_text(json.dumps(source, ensure_ascii=False, indent=2) + "\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", required=True)
    update(parser.parse_args().version)
