"""Plugin usage: render.py PROJECT --scene scene.json --video final.mp4 --contact review.png
Render a trusted drawing with the sound declared in its events and audio.
Use a new .png for --contact. It samples up to 12 events, or --review-at SEC when given.
Omit --scene for HTML. --mix FILE replaces the sound and --silent removes it.
Use --expect-motion START END for frame changes. Inspect the subject separately. --allow-still permits a hold.
Use --reuse-video MP4 after a sound-only change, --check-only for missing checks.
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

sys.dont_write_bytecode = True
REVIEW_EVENTS = 12


def render(args, target):
    if args.scene:
        command = [sys.executable, str(Path(__file__).with_name('draw.py')), str(args.project),
                   '--scene', args.scene, '--out', str(target.relative_to(args.project))]
        if args.review_regions:
            command.append('--review-regions')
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


def scene_mix(args, scene, folder):
    """Mix the scene's sounds on the same clock the drawing reads through event(id)."""
    from soundtrack import assemble

    ffmpeg = os.getenv("HYPERFRAMES_FFMPEG_PATH") or "ffmpeg"
    film = dict(scene, duration=scene["frames"] / scene["fps"], seed=1301)
    return assemble(film, args.project, folder, ffmpeg, media=args.project)


def event_reviews(scene, cues):
    """Share the checker's time budget with explicit cues. Prioritise marked actions."""
    reserved = {float(time) for time, _ in cues}
    marked = {e["time"] for e in scene["events"] if e.get("review")} - reserved
    sounds = {e["time"] for e in scene["events"] if "sound" in e and e.get("review", True)}
    sounds.update(a["time"] for a in scene["audio"] if a.get("time"))
    others = sounds - marked - reserved
    selected = []
    for group in (marked, others):
        times = sorted(group)
        slots = REVIEW_EVENTS - len(reserved) - len(selected)
        if slots <= 0:
            break
        if len(times) <= slots:
            selected.extend(times)
        elif slots == 1:
            selected.append(times[len(times) // 2])
        else:
            step = (len(times) - 1) / (slots - 1)
            selected.extend(times[round(i * step)] for i in range(slots))
    if len(selected) < len(marked) + len(others):
        print(f"Sampled {len(selected)} of {len(marked) + len(others)} scene events. "
              "Use --review-at for missing actions.", file=sys.stderr)
    return sorted(selected)


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, allow_abbrev=False,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""Movie checks (forwarded to check_motion.py):
  --contact-samples N         Show 5-48 evenly spaced frames in the contact sheet
  --expect-motion START END   Check sampled frame differences, not subject motion (up to 32 intervals)
  --review-at SECONDS         Include an event and adjacent frames (up to 12 times)
  --require-audio | --silent  Require decodable audio or no audio stream
  --reference-mix FILE        Check audio timing against a full mix on --check-only
  --codec NAME                Expected video codec

Example: render.py film --scene scene.json --video final.mp4 --contact review.png
Read issues, warnings and motion and inspect the exported contact sheet. Recheck only
missing evidence or changed content. Audio alignment does not verify visual cues.""",
    )
    parser.add_argument("project", type=Path)
    inputs = parser.add_mutually_exclusive_group()
    inputs.add_argument("--source", type=Path, help="Final editable HTML (defaults to the project index)")
    inputs.add_argument("--scene", help="Project-relative draw.py scene JSON for a trusted drawing")
    parser.add_argument("--mix", type=Path, help="Replace all audio with a finished full-length mix")
    parser.add_argument("--reuse-video", type=Path, help="Reuse unchanged picture with the new scene sound or --mix")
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
    parser.add_argument("--allow-still", action="store_true", help="Allow deliberately static video, keeping motion warnings")
    parser.add_argument("--audio-cue", nargs=2, action="append", default=[], metavar=("SECONDS", "STEM"),
                        help="Compare an isolated, timeline-length cue at its intended time")
    args, checks = parser.parse_known_args()
    for time, stem in args.audio_cue:
        checks.extend(["--audio-cue", time, stem])
    args.project = args.project.resolve()
    if args.report and (args.report.suffix.lower() != ".json" or args.report.exists()
                        or args.report.is_symlink() or not args.report.parent.is_dir()):
        parser.error("Choose a new JSON in an existing directory for --report")
    if args.contact.exists() or args.contact.is_symlink() or args.contact.suffix.lower() != ".png":
        parser.error("Choose a new PNG for the contact sheet")
    if args.render_log and (args.check_only or args.reuse_video or args.render_log.suffix.lower() != ".log"):
        parser.error("--render-log needs a new .log path and an actual render")
    if args.reuse_video and (args.check_only or not (args.mix or args.scene)):
        parser.error("--reuse-video needs --mix or a scene with sound, and an actual export")
    if args.mix and any(c.split("=", 1)[0] == "--reference-mix" for c in checks):
        parser.error("--mix already supplies the reference mix")
    if args.mix and (not args.mix.is_file() or args.check_only or '--silent' in checks):
        parser.error("--mix requires a local mix file and cannot be used with --silent or --check-only")
    if args.reuse_video and not args.reuse_video.is_file():
        parser.error(f"Missing video to reuse: {args.reuse_video}")
    checker = args.checker
    # A separately installed browser Skill may predate --require-change.
    local_checker = checker is None
    if checker is None:
        checker = Path(__file__).with_name("check_motion.py")
        if not checker.is_file():
            # Source checkouts and older marketplace installations use the browser Skill.
            skills = Path(__file__).resolve().parents[2]
            builtin = Path(os.getenv("BOX_AGENT_BUILTIN_SKILLS_DIR") or skills)
            local_checker = builtin.resolve() == skills
            checker = builtin / "browser-use/scripts/check_motion.py"
    if not checker.is_file():
        parser.error(f"Missing video checker: {checker}. Supply --checker or reinstall the video plugin.")
    args.review_regions = local_checker and bool(args.scene) and '--detail-frame' not in checks
    source = args.source or args.project / (args.scene or "index.html")
    if not source.is_file() or (args.scene and not source.resolve().is_relative_to(args.project)):
        parser.error(f"Missing project source: {source}")
    video = args.video.resolve()
    sound = False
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
            sound = not args.mix and "--silent" not in checks and bool(
                scene["audio"] or any("sound" in event for event in scene["events"]))
            # A custom checker may implement only the original contract.
            if args.checker is None and not any(c.split("=", 1)[0] == "--review-at" for c in checks):
                for moment in event_reviews(scene, args.audio_cue):
                    checks.extend(["--review-at", str(moment)])
            if sound:
                checks.append("--require-audio")
            elif args.reuse_video and not args.mix:
                parser.error("--reuse-video needs --mix or sound in the scene")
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
                # Mix first: a bad sound should not cost a full render.
                mix = scene_mix(args, scene, Path(tmp)) if sound else args.mix
                picture = args.reuse_video or Path(tmp) / "picture.mp4"
                if not args.reuse_video:
                    render(args, picture)
                    regions = picture.with_suffix('.regions.json')
                    if args.review_regions and regions.is_file():
                        for detail in json.loads(regions.read_text(encoding='utf-8')):
                            checks.extend(['--detail-frame', *map(str, detail)])
                with tempfile.TemporaryDirectory(dir=video.parent) as stage:
                    output = Path(stage) / "export.mp4"
                    if mix:
                        mux(picture, mix, output, args.fps)
                        # Scene sound already shares the scene clock. Align only supplied mixes.
                        if args.mix:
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
    if local_checker and not args.allow_still:
        checks.append("--require-change")
    result = subprocess.run([
        # Absolute paths let the caller open the sheet without guessing the base directory.
        sys.executable, str(checker), *inputs, "--contact", str(args.contact.resolve()),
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
    if video.is_file():
        print(f"成片 {video}", file=sys.stderr, flush=True)
    if args.contact.is_file():
        print(f"拼图 {args.contact.resolve()}", file=sys.stderr, flush=True)
    return result.returncode


if __name__ == "__main__":
    raise SystemExit(main())
