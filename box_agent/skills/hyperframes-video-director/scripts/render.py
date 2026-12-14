"""Plugin usage: render.py PROJECT --scene scene.json --video final.mp4 --contact review.png
Render a trusted drawing or omit --scene for HTML. Add --mix FILE or --silent.
Optional: --expect-motion START END, --review-at SEC, --audio-cue SEC FULL_LENGTH_STEM.
For denser visual review add --contact-samples N (5-48) to the same command.
Inspect the contact sheet and stdout JSON. --report NEW.json saves the same checks.
Use --check-only for missing checks or --reuse-video MP4 for a new mix.
"""

import argparse
import json
import math
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile


def render(args, target):
    if args.scene:
        command = [sys.executable, str(Path(__file__).with_name('draw.py')), str(args.project),
                   '--scene', args.scene, '--out', str(target.relative_to(args.project))]
    else:
        runner = os.getenv("HYPERFRAMES_RUNNER_PATH") or os.getenv("HYPERFRAMES_CLI_PATH")
        if runner:
            command = [os.getenv("BOX_AGENT_NODE") or "node", runner]
        elif os.getenv("HYPERFRAMES_RUNTIME_DIR"):
            raise ValueError("The managed HyperFrames runner and CLI are unavailable")
        else:
            # Standalone project without a desktop host: keep the local CLI fallback.
            command = [shutil.which("npx") or "npx", "--no-install", "hyperframes"]
        command += ["render", ".", "--strict", "--fps", str(args.fps), "--quality", args.quality,
                    "--output", str(target)]
    before = target.stat().st_mtime_ns if target.is_file() else None
    if args.render_log:
        # Keep full diagnostics on disk and return only the error tail to the caller.
        with args.render_log.open("xb+") as log:
            print(f"Render log: {args.render_log}", file=sys.stderr, flush=True)
            result = subprocess.run(command, cwd=args.project, stdout=log, stderr=subprocess.STDOUT)
            if result.returncode:
                log.seek(max(0, log.tell() - 2048))
                print(log.read().decode("utf-8", errors="replace"), file=sys.stderr)
                result.check_returncode()
    else:
        # Leave stdout for the checker JSON even when the renderer prints progress.
        subprocess.run(command, cwd=args.project, stdout=sys.stderr, check=True)
    if not target.is_file() or target.stat().st_mtime_ns == before:
        raise ValueError(f"Render did not produce a new file at {target}")


def duration(file, stream):
    result = subprocess.check_output([
        os.getenv("HYPERFRAMES_FFPROBE_PATH") or "ffprobe", "-v", "error", "-select_streams", stream,
        "-show_entries", "stream=duration", "-of", "json", str(file.resolve())
    ], timeout=20)
    streams = json.loads(result)["streams"]
    if not streams or streams[0].get("duration") in (None, "N/A"):
        raise ValueError(f"Missing timed {stream} stream in {file.name}")
    value = float(streams[0]["duration"])
    if not math.isfinite(value) or value <= 0:
        raise ValueError(f"Invalid duration for {file.name}")
    return value


def mux(picture, mix, target, fps):
    # The supplied track is the complete mix. No implicit stretch, padding or truncation.
    if abs(duration(picture, "v:0") - duration(mix, "a:0")) > 1 / fps:
        raise ValueError("Final mix and video differ by more than one frame")
    subprocess.run([
        os.getenv("HYPERFRAMES_FFMPEG_PATH") or "ffmpeg", "-nostdin", "-v", "error", "-xerror", "-n",
        "-i", str(picture.resolve()), "-i", str(mix.resolve()), "-map", "0:v:0", "-map", "1:a:0",
        "-c:v", "copy", "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", str(target)
    ], check=True)


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, allow_abbrev=False,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""Movie checks (forwarded to check_motion.py):
  --contact-samples N         Show 5-48 evenly spaced frames in the contact sheet
  --expect-motion START END   Require visible motion in at least two frames (up to 32 intervals)
  --review-at SECONDS         Include an event and adjacent frames (up to 12 times)
  --audio-cue SECONDS STEM    Compare an isolated, timeline-length cue at its intended time
  --require-audio | --silent  Require decodable audio or no audio stream
  --reference-mix FILE        Check audio timing against a full mix on --check-only
  --codec NAME                Expected video codec

Example: render.py film --scene scene.json --mix film/mix.wav --video final.mp4
         --contact review.png --expect-motion 0 2 --review-at 1
Read the JSON issues and inspect the exported contact sheet. Recheck only
missing evidence or changed content. Audio alignment does not verify visual cues.""",
    )
    parser.add_argument("project", type=Path)
    inputs = parser.add_mutually_exclusive_group()
    inputs.add_argument("--source", type=Path, help="Final editable HTML (defaults to the project index)")
    inputs.add_argument("--scene", help="Project-relative draw.py scene JSON for a trusted drawing")
    parser.add_argument("--mix", type=Path, help="Replace all audio with a finished full-length mix")
    parser.add_argument("--reuse-video", type=Path, help="Reuse unchanged picture for a new --mix")
    parser.add_argument("--video", type=Path, required=True)
    parser.add_argument("--contact", type=Path, required=True)
    parser.add_argument("--report", type=Path, help="Also save the checker JSON without another probe")
    parser.add_argument("--fps", type=int, help="Expected frame rate (required for HTML)")
    parser.add_argument("--size", type=int, nargs=2, metavar=("WIDTH", "HEIGHT"),
                        help="Expected dimensions (default from --scene)")
    parser.add_argument("--duration", type=float, help="Expected seconds (default from --scene)")
    parser.add_argument("--quality", default="high")
    parser.add_argument("--render-log", type=Path, help="Save verbose renderer output in a new .log file")
    parser.add_argument("--checker", type=Path, help="Override the packaged HTML and movie checker")
    parser.add_argument("--check-only", action="store_true", help="Check an existing export without rendering")
    args, checks = parser.parse_known_args()
    args.project = args.project.resolve()
    if args.report and (args.report.suffix.lower() != ".json" or args.report.exists()
                        or args.report.is_symlink() or not args.report.parent.is_dir()):
        parser.error("Choose a new JSON in an existing directory for --report")
    if args.contact.exists() or args.contact.is_symlink() or args.contact.suffix.lower() != ".png":
        parser.error("Choose a new PNG for the contact sheet")
    if args.render_log and (args.check_only or args.reuse_video or args.render_log.suffix.lower() != ".log"):
        parser.error("--render-log needs a new .log path and an actual render")
    if args.reuse_video and not args.mix:
        parser.error("Provide --mix with --reuse-video")
    if args.mix and any(c.split("=", 1)[0] == "--reference-mix" for c in checks):
        parser.error("--mix already supplies the reference mix")
    if args.mix and (not args.mix.is_file() or args.check_only or '--silent' in checks):
        parser.error("--mix requires a local mix file and cannot be used with --silent or --check-only")
    if args.reuse_video and not args.reuse_video.is_file():
        parser.error(f"Missing video to reuse: {args.reuse_video}")
    checker = args.checker
    if checker is None:
        checker = Path(__file__).with_name("check_motion.py")
        if not checker.is_file():
            # Source checkouts and older marketplace installations use the browser Skill.
            builtin = Path(os.getenv("BOX_AGENT_BUILTIN_SKILLS_DIR") or Path(__file__).resolve().parents[2])
            checker = builtin / "browser-use/scripts/check_motion.py"
    if not checker.is_file():
        parser.error(f"Missing video checker: {checker}. Supply --checker or reinstall the video plugin.")
    source = args.source or args.project / (args.scene or "index.html")
    if not source.is_file() or (args.scene and not source.resolve().is_relative_to(args.project)):
        parser.error(f"Missing project source: {source}")
    video = args.video.resolve()
    try:
        if args.scene:
            # Use declared expectations, never measurements from the output under test.
            from scene_spec import scene_settings

            _, scene = scene_settings(source)
            if args.fps is None:
                args.fps = scene["fps"]
            if args.size is None:
                args.size = [scene["width"], scene["height"]]
            if args.duration is None:
                args.duration = scene["duration"]
        if not args.fps or args.fps <= 0:
            parser.error("Provide positive --fps or declare fps in the scene")
        if args.size is not None:
            if min(args.size) <= 0:
                parser.error("Expected positive integer dimensions")
            checks.extend(["--size", *map(str, args.size)])
        if args.duration is not None:
            if not math.isfinite(args.duration) or args.duration <= 0:
                parser.error("Expected a positive duration in seconds")
            checks.extend(["--duration", str(args.duration)])
        if args.check_only:
            if not video.is_file():
                parser.error(f"Missing video: {video}")
        elif args.mix or args.scene:
            if video.exists() or args.video.is_symlink() or video.suffix.lower() != ".mp4":
                parser.error("Choose a new MP4 for the export")
            video.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(dir=args.project) as tmp:
                picture = args.reuse_video or Path(tmp) / "picture.mp4"
                if not args.reuse_video:
                    render(args, picture)
                with tempfile.TemporaryDirectory(dir=video.parent) as stage:
                    output = Path(stage) / "export.mp4"
                    if args.mix:
                        mux(picture, args.mix, output, args.fps)
                        checks.append("--require-audio")
                        # A custom checker may implement only the original audio contract.
                        if args.checker is None:
                            checks.extend(["--reference-mix", str(args.mix)])
                    else:
                        # draw.py writes inside the project. Stage on the destination volume.
                        shutil.move(str(picture), output)
                    os.link(output, video)
        else:
            render(args, video)
    except subprocess.CalledProcessError as exc:
        return exc.returncode
    except (ValueError, OSError, subprocess.TimeoutExpired) as exc:
        parser.error(str(exc))
    env = os.environ.copy()
    # A desktop HyperFrames host may be Electron, not a Chromium executable.
    browser = env.get("HYPERFRAMES_BROWSER_PATH")
    if browser and browser != env.get("RACCOON_ELECTRON_EXECUTABLE") and any(
        name in Path(browser).stem.lower() for name in ("chrom", "headless_shell", "msedge")
    ):
        env.setdefault("BOX_AGENT_PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH", browser)
    inputs = [str(video)] if args.scene else [str(source), "--video", str(video)]
    result = subprocess.run([
        sys.executable, str(checker), *inputs, "--contact", str(args.contact),
        "--fps", str(args.fps), *checks,
    ], env=env, stdout=subprocess.PIPE if args.report else None)
    if args.report:
        sys.stdout.buffer.write(result.stdout)
        if not result.stdout and result.returncode:
            return result.returncode
        try:
            json.loads(result.stdout)
            with args.report.open("xb") as report:
                report.write(result.stdout)
        except (ValueError, OSError) as exc:
            parser.error(f"Cannot save checker report: {exc}")
    return result.returncode


if __name__ == "__main__":
    raise SystemExit(main())
