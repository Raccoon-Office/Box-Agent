"""Render an authored HyperFrames project and inspect the delivered source and MP4 together."""

import argparse
import os
from pathlib import Path
import shutil
import subprocess
import sys


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("project", type=Path)
    parser.add_argument("--source", type=Path, help="Final editable HTML (defaults to the project index)")
    parser.add_argument("--video", type=Path, required=True)
    parser.add_argument("--contact", type=Path, required=True)
    parser.add_argument("--fps", type=int, required=True)
    parser.add_argument("--quality", default="high")
    # The director can be installed separately from the host's built-in browser Skill.
    builtin = Path(os.getenv("BOX_AGENT_BUILTIN_SKILLS_DIR") or Path(__file__).resolve().parents[2])
    parser.add_argument("--checker", type=Path, default=builtin / "browser-use/scripts/check_motion.py",
                        help="Installed browser-use/scripts/check_motion.py for a separate GUI skill root")
    args, checks = parser.parse_known_args()
    if args.contact.exists() or args.contact.suffix.lower() != ".png":
        parser.error("Choose a new PNG for the contact sheet")
    source = args.source or args.project / "index.html"
    runner = os.getenv("HYPERFRAMES_RUNNER_PATH")
    if runner:
        command = [os.getenv("BOX_AGENT_NODE") or "node", runner]
    else:
        command = [shutil.which("npx") or "npx", "--no-install", "hyperframes"]
    video = args.video.resolve()
    before = video.stat().st_mtime_ns if video.is_file() else None
    result = subprocess.run([
        *command, "render", ".", "--strict", "--fps", str(args.fps), "--quality", args.quality,
        "--output", str(video),
    ], cwd=args.project)
    if result.returncode:
        return result.returncode
    if not video.is_file() or video.stat().st_mtime_ns == before:
        parser.error(f"Render did not produce a new file at {video}")
    return subprocess.run([
        sys.executable, str(args.checker), str(source), "--video", str(video),
        "--contact", str(args.contact), "--fps", str(args.fps), *checks,
    ]).returncode


if __name__ == "__main__":
    raise SystemExit(main())
