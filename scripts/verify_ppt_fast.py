"""Smoke-test the shipped ppt-fast exporter in source or an installed runtime."""

import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from zipfile import ZipFile


SOURCE = Path(__file__).resolve().parents[1] / "box_agent/skills"


def fast_scripts(skills: Path) -> Path:
    manifest = json.loads((skills / "_manifest.json").read_text(encoding="utf-8"))
    for item in manifest["skills"]:
        if item["path"].startswith(("presentation-design/", "presentation-suite/")):
            if not (skills / item["path"]).is_file():
                raise ValueError(f"Declared PPT Skill missing: {item['path']}")
    entries = [item["path"] for item in manifest["skills"] if item["name"] == "ppt-fast"]
    if entries != ["document-skills/pptx/SKILL.md"] or not (skills / entries[0]).is_file():
        raise ValueError(f"Missing or invalid ppt-fast entry in {skills}")
    return (skills / entries[0]).parent / "scripts"


def verify(skills: Path, python: Path, evidence: Path | None = None) -> None:
    scripts = fast_scripts(skills.resolve())
    with tempfile.TemporaryDirectory(prefix="ppt-fast-") as folder:
        deck = Path(folder) / "演示 #1"
        deck.mkdir()
        html = deck / "source.html"
        output = deck / "result.pptx"
        html.write_text("""<!doctype html><meta charset="utf-8"><style>
body{margin:0}.slide{position:relative;width:1920px;height:1080px;background:white}
h1{position:absolute;left:80px;top:80px;font:48px Arial}</style>
<section class="slide"><h1>Completion 63% = 1260 / 2000</h1></section>""", encoding="utf-8")
        env = {**os.environ, "PYTHONNOUSERSITE": "1", "BOX_AGENT_WORKSPACE_DIR": str(deck)}
        if not env.get("BOX_AGENT_PLAYWRIGHT_MODULE_PATH"):
            # Reuse the Node driver shipped with the CI Playwright wheel and its Chromium.
            import playwright

            env["BOX_AGENT_PLAYWRIGHT_MODULE_PATH"] = str(Path(playwright.__file__).parent / "driver/package")
        for name in ("PYTHONPATH", "PYTHONHOME"):
            env.pop(name, None)
        subprocess.run(
            ["node", scripts / "html_to_editable_pptx.js", html, output, "--out", deck / "slides"],
            check=True, cwd=deck, env=env, timeout=120,
        )
        with ZipFile(output) as archive:
            if b"Completion" not in archive.read("ppt/slides/slide1.xml"):
                raise ValueError("Missing editable slide text")
        preview = deck / "slides/slide-01.png"
        if not preview.read_bytes().startswith(b"\x89PNG\r\n\x1a\n"):
            raise ValueError("Missing slide preview")
        subprocess.run(
            [python, scripts / "validate_pptx_package.py", output],
            check=True, cwd=deck, env=env, timeout=30,
        )
        if evidence:
            evidence.mkdir(parents=True, exist_ok=True)
            for path in (html, output, preview):
                shutil.copy2(path, evidence / path.name)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runtime", type=Path)
    parser.add_argument("--expected-version")
    parser.add_argument("--evidence-dir", type=Path)
    args = parser.parse_args()
    if bool(args.runtime) != bool(args.expected_version):
        parser.error("--runtime and --expected-version must be supplied together")
    if args.runtime:
        if (args.runtime / "VERSION").read_text(encoding="utf-8").strip() != args.expected_version:
            parser.error(f"Expected installed runtime {args.expected_version}")
        verify(args.runtime / "skills", Path(os.environ["BOX_AGENT_PYTHON"]), args.evidence_dir)
    else:
        verify(SOURCE, Path(sys.executable), args.evidence_dir)
