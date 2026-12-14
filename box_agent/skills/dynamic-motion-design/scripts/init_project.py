#!/usr/bin/env python3
"""Initialize an SN Motion HTML project from the bundled template."""

from __future__ import annotations

import argparse
from html import escape
import json
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory


SKILL_ROOT = Path(__file__).resolve().parents[1]
TEMPLATE = SKILL_ROOT / "assets" / "template"


def build_project(output: Path, args: argparse.Namespace) -> None:
    shutil.copytree(TEMPLATE, output, dirs_exist_ok=True)

    project_scripts = output / "scripts"
    project_scripts.mkdir(parents=True, exist_ok=True)
    for name in ("seko_pipeline.py", "make_posters.py", "verify_media.py", "contact_sheet.py", "serve_project.py"):
        source = SKILL_ROOT / "scripts" / name
        target = project_scripts / name
        shutil.copy2(source, target)
        target.chmod(0o755)

    index = output / "index.html"
    index.write_text(index.read_text(encoding="utf-8").replace("{{TITLE}}", escape(args.title)), encoding="utf-8")

    story_path = output / "content" / "story.json"
    story = json.loads(story_path.read_text(encoding="utf-8"))
    story["meta"]["title"] = args.title
    story["meta"]["style"] = args.style
    story["meta"]["ui"] = args.ui
    story["meta"].pop("accent", None)
    story_path.write_text(json.dumps(story, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    preset_path = SKILL_ROOT / "assets" / "style-presets" / f"{args.style}.json"
    preset = json.loads(preset_path.read_text(encoding="utf-8"))
    (output / "prompts" / "style-preamble.txt").write_text(preset["image_prompt"].strip() + "\n", encoding="utf-8")
    (output / "prompts" / "style-motion.txt").write_text(preset["video_prompt"].strip() + "\n", encoding="utf-8")

    for relative in (
        "assets/images/characters",
        "assets/images/scenes",
        "assets/video/dives",
        "assets/video/connectors",
        "assets/video/frames",
        "docs",
        "tmp",
    ):
        directory = output / relative
        directory.mkdir(parents=True, exist_ok=True)
        if relative != "tmp":
            (directory / ".gitkeep").touch()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--title", default="Untitled Story")
    parser.add_argument("--style", choices=["anime", "cinematic", "cgi"], default="cinematic")
    parser.add_argument("--ui", choices=["folio", "caption", "graphic"], default="folio")
    parser.add_argument(
        "--force", action="store_true",
        help="allow unrelated files in the output directory without overwriting existing files",
    )
    args = parser.parse_args()

    output = args.output.expanduser().resolve()
    if output.exists() and not output.is_dir():
        parser.error(f"output is not a directory: {output}")
    if output.exists() and not args.force and any(output.iterdir()):
        parser.error(f"output directory is not empty: {output}. Use --force only for unrelated files.")

    # Check the complete project, including generated files, before writing to the destination.
    with TemporaryDirectory() as temp:
        staged = Path(temp) / "project"
        build_project(staged, args)
        entries = sorted(staged.rglob("*"))
        for source in entries:
            target = output / source.relative_to(staged)
            if target.is_symlink() or (target.exists() and not (source.is_dir() and target.is_dir())):
                parser.error(f"refusing to overwrite {target}. Choose a new output directory.")

        output.mkdir(parents=True, exist_ok=True)
        for source in entries:
            target = output / source.relative_to(staged)
            if source.is_dir():
                target.mkdir(exist_ok=True)
            else:
                with source.open("rb") as src, target.open("xb") as dst:
                    shutil.copyfileobj(src, dst)
                shutil.copymode(source, target)

    print(f"Initialized SN Motion HTML project: {output}")
    print(f"Style preset: {args.style}")
    print(f"Interface preset: {args.ui}")
    print("Next: choose a Seko video model and replace content/story.json and prompts/video-manifest.json.")
    print("Preview safely with: python scripts/serve_project.py . --port 8080")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
