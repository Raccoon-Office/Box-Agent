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
    parser.add_argument("--checker", type=Path, help="Override the packaged HTML and movie checker")
    parser.add_argument("--check-only", action="store_true", help="Check an existing export without rendering")
    args, checks = parser.parse_known_args()
    if args.contact.exists() or args.contact.suffix.lower() != ".png":
        parser.error("Choose a new PNG for the contact sheet")
    source = args.source or args.project / "index.html"
    checker = args.checker
    if checker is None:
        checker = Path(__file__).with_name("check_motion.py")
        if not checker.is_file():
            # Source checkouts and older marketplace installations use the browser Skill.
            builtin = Path(os.getenv("BOX_AGENT_BUILTIN_SKILLS_DIR") or Path(__file__).resolve().parents[2])
            checker = builtin / "browser-use/scripts/check_motion.py"
    if not checker.is_file():
        parser.error(f"Missing video checker: {checker}. Supply --checker or reinstall the video plugin.")
    if not source.is_file():
        parser.error(f"Missing HTML source: {source}")
    video = args.video.resolve()
    if args.check_only:
        if not video.is_file():
            parser.error(f"Missing video: {video}")
    else:
        runner = os.getenv("HYPERFRAMES_RUNNER_PATH")
        if runner:
            command = [os.getenv("BOX_AGENT_NODE") or "node", runner]
        else:
            command = [shutil.which("npx") or "npx", "--no-install", "hyperframes"]
        before = video.stat().st_mtime_ns if video.is_file() else None
        result = subprocess.run([
            *command, "render", ".", "--strict", "--fps", str(args.fps), "--quality", args.quality,
            "--output", str(video),
        ], cwd=args.project)
        if result.returncode:
            return result.returncode
        if not video.is_file() or video.stat().st_mtime_ns == before:
            parser.error(f"Render did not produce a new file at {video}")
    env = os.environ.copy()
    # A desktop HyperFrames host may be Electron, not a Chromium executable.
    browser = env.get("HYPERFRAMES_BROWSER_PATH")
    if browser and browser != env.get("RACCOON_ELECTRON_EXECUTABLE") and any(
        name in Path(browser).stem.lower() for name in ("chrom", "headless_shell", "msedge")
    ):
        env.setdefault("BOX_AGENT_PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH", browser)
    return subprocess.run([
        sys.executable, str(checker), str(source), "--video", str(video),
        "--contact", str(args.contact), "--fps", str(args.fps), *checks,
    ], env=env).returncode


if __name__ == "__main__":
    raise SystemExit(main())
