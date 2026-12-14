#!/usr/bin/env python3
"""Prepare, track and normalize SEKO-generated scene and connector clips.

The local script never calls SEKO itself: SEKO is reached through the host MCP
connector, where every generation must be confirmed by the user in its card.
This script owns the parts a local process can do deterministically:

1. ``plan``     write a dry-run plan with every SEKO request field;
2. ``uploads``  write ``prepare_media_upload``-ready file descriptors;
3. ``status``   check which declared clips still lack a SEKO receipt;
4. ``fetch``    download the confirmed results, normalize them and extract
                the boundary frames used by the next connector phase.

Receipts are written by the agent after the user confirms the card, at
``tmp/seko/receipts.json``:

    {
      "canvas_id": "abc123",
      "clips": {
        "01-opening": {"kind": "dive", "task_id": "...", "video_url": "https://..."},
        "01-opening-to-destination": {"kind": "connector", "task_file": "tmp/seko/tasks/x.json"}
      }
    }
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen

RATIO_IDS = {"16:9": 1, "9:16": 2, "4:3": 3, "3:4": 4, "21:9": 5, "1:1": 6}
RESOLUTION_IDS = {"720p": 1, "720P": 1}
VIDEO_URL_SUFFIXES = (".mp4", ".mov", ".m4v")
WORK = Path("tmp") / "seko"
MAX_GENERATION_ITEMS = 10


def load_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def dump(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def manifest_of(root: Path) -> dict[str, Any]:
    path = root / "prompts" / "video-manifest.json"
    if not path.exists():
        raise SystemExit(f"Missing manifest: {path}")
    manifest = load_json(path)
    if manifest.get("provider", "seko") != "seko":
        raise SystemExit("This pipeline only drives the SEKO provider; set provider to 'seko'.")
    return manifest


def seko_settings(manifest: dict[str, Any]) -> dict[str, Any]:
    settings = dict(manifest.get("seko") or {})
    settings.setdefault("video_model", "i2v-doubao-seedance-2-0-mini")
    settings.setdefault("aspect", manifest.get("ratio", "16:9"))
    settings.setdefault("resolution", manifest.get("resolution", "720p"))
    settings.setdefault("connector_mode", "first_last")
    settings.setdefault("representative_gate", False)
    settings.setdefault("canvas_id", "")
    settings.setdefault("idempotency_prefix", "")
    return settings


def ratio_id(settings: dict[str, Any]) -> int:
    aspect = str(settings["aspect"])
    if aspect not in RATIO_IDS:
        raise SystemExit(f"Unsupported aspect {aspect!r}; expected one of {sorted(RATIO_IDS)}")
    return RATIO_IDS[aspect]


def resolution_id(settings: dict[str, Any]) -> int:
    resolution = str(settings["resolution"])
    if resolution not in RESOLUTION_IDS:
        raise SystemExit(f"Unsupported resolution {resolution!r}; expected 720p")
    return RESOLUTION_IDS[resolution]


def clip_duration(manifest: dict[str, Any], item: dict[str, Any]) -> int:
    duration = int(item.get("duration") or manifest.get("duration", 4))
    if not 4 <= duration <= 15:
        raise SystemExit(f"SEKO image-to-video accepts whole seconds 4-15; got {duration}")
    return duration


def digest(path: Path) -> tuple[int, str, str]:
    raw = path.read_bytes()
    sha = hashlib.sha256(raw).hexdigest()
    md5 = base64.b64encode(hashlib.md5(raw).digest()).decode("ascii")
    return len(raw), sha, md5


def style_motion(root: Path) -> str:
    path = root / "prompts" / "style-motion.txt"
    if not path.exists():
        return ""
    return path.read_text(encoding="utf-8").strip()


def clip_prompt(root: Path, item: dict[str, Any], shared: str) -> str:
    body = (root / item["prompt"]).read_text(encoding="utf-8").strip()
    if not body:
        raise SystemExit(f"Empty prompt file: {item['prompt']}")
    return f"{shared}\n\n{body}" if shared else body


def node_label(settings: dict[str, Any], clip_id: str, slot: str) -> str:
    prefix = str(settings.get("idempotency_prefix") or "").strip()
    label = f"{clip_id}-{slot}"
    return f"{prefix}-{label}" if prefix else label


def idempotency_key(settings: dict[str, Any], clip_id: str, slot: str) -> str:
    prefix = str(settings.get("idempotency_prefix") or "").strip() or "sn-motion"
    return f"{prefix}-{clip_id}-{slot}-1"[:128]


def frame_paths(root: Path, item: dict[str, Any], kind: str) -> tuple[Path, Path | None]:
    frames = root / "assets" / "video" / "frames"
    if kind == "dive":
        still = root / item["still"]
        return still, None
    first = frames / f"{item['from']}-last.png"
    last = frames / f"{item['to']}-first.png"
    return first, last


def build_plan(
    root: Path,
    manifest: dict[str, Any],
    settings: dict[str, Any],
    write_prompts: bool = False,
    limit: int = 0,
) -> dict[str, Any]:
    if limit < 0:
        raise SystemExit("--limit must be non-negative")
    shared = style_motion(root)
    mode = settings["connector_mode"]
    entries: list[dict[str, Any]] = []
    batches = []
    for kind, key, phase in (("dive", "dives", "dives"), ("connector", "connectors", "connectors")):
        clip_ids = []
        for item in manifest.get(key, []):
            if limit and len(entries) >= limit:
                break
            first, last = frame_paths(root, item, kind)
            if kind == "connector" and mode != "first_last":
                last = None
            prompt = clip_prompt(root, item, shared)
            prompt_out = WORK / "prompts" / f"{item['id']}.txt"
            if write_prompts:
                target = root / prompt_out
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(prompt + "\n", encoding="utf-8")
            entry: dict[str, Any] = {
                "clip_id": item["id"],
                "kind": kind,
                "phase": phase,
                "prompt_file": item["prompt"],
                "prompt": str(prompt_out),
                "prompt_chars": len(prompt),
                "prompt_preview": prompt[:240],
                "video_model": settings["video_model"],
                "vision_ratio_id": ratio_id(settings),
                "resolution_type": resolution_id(settings),
                "duration": clip_duration(manifest, item),
                "node_label": node_label(settings, item["id"], "shot"),
                "idempotency_key": idempotency_key(settings, item["id"], "shot"),
                "first_frame": str(first.relative_to(root)),
                "first_frame_ready": first.exists(),
                "last_frame": str(last.relative_to(root)) if last else None,
                "last_frame_ready": bool(last and last.exists()),
                "first_node_label": node_label(settings, item["id"], "first"),
                "last_node_label": node_label(settings, item["id"], "last") if last else None,
                "output": item["output"],
            }
            if kind == "connector":
                entry["from"] = item["from"]
                entry["to"] = item["to"]
                entry["depends_on"] = f"frames extracted from {item['to']} and {item['from']}"
            entries.append(entry)
            clip_ids.append(item["id"])
        if kind == "dive" and settings["representative_gate"] and clip_ids:
            batches.append({"phase": phase, "clip_ids": clip_ids[:1]})
            clip_ids = clip_ids[1:]
        for start in range(0, len(clip_ids), MAX_GENERATION_ITEMS):
            batches.append({"phase": phase, "clip_ids": clip_ids[start:start + MAX_GENERATION_ITEMS]})
    return {
        "provider": "seko",
        "confirmation_cards": len(batches),
        "batches": batches,
        "representative_gate": settings["representative_gate"],
        "canvas_id": settings["canvas_id"],
        "canvas_name": settings.get("canvas_name") or "sn-motion",
        "connector_mode": mode,
        "clips": entries,
        "missing_frames": [e["clip_id"] for e in entries if not e["first_frame_ready"] or (e["last_frame"] and not e["last_frame_ready"])],
    }


def cmd_plan(root: Path, args: argparse.Namespace) -> int:
    manifest = manifest_of(root)
    settings = seko_settings(manifest)
    plan = build_plan(root, manifest, settings, write_prompts=True, limit=args.limit)
    dump(root / WORK / "plan.json", plan)
    template = {
        "canvas_id": settings["canvas_id"] or "<canvas_id returned by create_canvas>",
        "clips": {
            entry["clip_id"]: {
                "kind": entry["kind"],
                "task_id": "<task id from get_generation / get_task>",
                "video_url": "<temporary video url, download immediately>",
            }
            for entry in plan["clips"]
        },
    }
    dump(root / WORK / "receipts.template.json", template)
    summary = {
        "provider": plan["provider"],
        "canvas_id": plan["canvas_id"] or "<not set>",
        "canvas_name": plan["canvas_name"],
        "video_model": settings["video_model"],
        "aspect": settings["aspect"],
        "resolution": settings["resolution"],
        "duration": manifest.get("duration"),
        "dives": sum(1 for e in plan["clips"] if e["kind"] == "dive"),
        "connectors": sum(1 for e in plan["clips"] if e["kind"] == "connector"),
        "connector_mode": plan["connector_mode"],
        "confirmation_cards": plan["confirmation_cards"],
        "representative_gate": plan["representative_gate"],
        "missing_frames": plan["missing_frames"],
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    print(f"plan: {(root / WORK / 'plan.json').relative_to(root)}")
    if plan["missing_frames"]:
        print("WARNING: missing conditioning frames: " + ", ".join(plan["missing_frames"]), file=sys.stderr)
    return 0


def cmd_uploads(root: Path, args: argparse.Namespace) -> int:
    manifest = manifest_of(root)
    settings = seko_settings(manifest)
    plan = build_plan(root, manifest, settings)
    canvas_id = args.canvas_id or settings["canvas_id"]
    if not canvas_id:
        raise SystemExit("Provide --canvas-id or set seko.canvas_id in the manifest before preparing uploads")
    files: list[dict[str, Any]] = []
    seen: set[Path] = set()
    for entry in plan["clips"]:
        if args.phase != "all" and entry["phase"] != args.phase:
            continue
        wanted = [entry["first_frame"]]
        if entry["last_frame"]:
            wanted.append(entry["last_frame"])
        for relative in wanted:
            path = root / relative
            if not path.exists():
                raise SystemExit(f"Missing frame for {entry['clip_id']}: {relative}")
            if path in seen:
                continue
            seen.add(path)
            size, sha, md5 = digest(path)
            slot = "first" if relative == entry["first_frame"] else "last"
            files.append({
                "path": relative,
                "file_name": path.name,
                "size": size,
                "sha256": sha,
                "content_md5": md5,
                "node_label": node_label(settings, entry["clip_id"], slot),
            })
    payload = {
        "canvas_id": canvas_id,
        "idempotency_key": f"sn-motion-{args.phase}-upload-1",
        "files": [{k: f[k] for k in ("file_name", "size", "sha256", "content_md5", "node_label")} for f in files],
        "local_paths": [f["path"] for f in files],
    }
    out = root / WORK / f"uploads-{args.phase}.json"
    dump(out, payload)
    print(json.dumps({"canvas_id": canvas_id, "phase": args.phase, "files": len(files), "output": str(out.relative_to(root))}, ensure_ascii=False, indent=2))
    return 0


def receipts_of(root: Path) -> dict[str, Any]:
    path = root / WORK / "receipts.json"
    if not path.exists():
        return {}
    return load_json(path)


def find_video_url(node: Any) -> str | None:
    if isinstance(node, str):
        clean = node.split("?")[0].lower()
        if clean.startswith(("http://", "https://")) and clean.endswith(VIDEO_URL_SUFFIXES):
            return node
        return None
    if isinstance(node, dict):
        for value in node.values():
            found = find_video_url(value)
            if found:
                return found
        return None
    if isinstance(node, list):
        for value in node:
            found = find_video_url(value)
            if found:
                return found
    return None


def receipt_url(root: Path, receipt: dict[str, Any]) -> str | None:
    if receipt.get("video_url"):
        return str(receipt["video_url"])
    if receipt.get("local_file"):
        return "file://" + str((root / receipt["local_file"]).resolve())
    if receipt.get("task_file"):
        task = load_json(root / receipt["task_file"])
        return find_video_url(task)
    return None


def cmd_status(root: Path, args: argparse.Namespace) -> int:
    manifest = manifest_of(root)
    settings = seko_settings(manifest)
    plan = build_plan(root, manifest, settings)
    receipts = receipts_of(root)
    clips = receipts.get("clips") or {}
    rows: list[dict[str, Any]] = []
    missing = 0
    for entry in plan["clips"]:
        receipt = clips.get(entry["clip_id"]) or {}
        url = receipt_url(root, receipt)
        output = root / entry["output"]
        ready = output.exists() and output.stat().st_size > 0
        rows.append({
            "clip_id": entry["clip_id"],
            "phase": entry["phase"],
            "task_id": receipt.get("task_id"),
            "video_url": "present" if url else None,
            "rendered": ready,
        })
        if not url and not ready:
            missing += 1
    print(json.dumps({"canvas_id": receipts.get("canvas_id") or settings["canvas_id"] or None, "missing": missing, "clips": rows}, ensure_ascii=False, indent=2))
    return 0


def media_executable(name: str) -> str:
    """Use PATH first, then the managed Python's bundled FFmpeg distribution."""
    installed = shutil.which(name)
    if installed:
        return installed
    try:
        from imageio_ffmpeg import get_ffmpeg_exe
    except ImportError:
        pass
    else:
        executable = Path(get_ffmpeg_exe())
        if name == "ffmpeg" and executable.is_file():
            return str(executable)
        sibling = executable.parent / name
        if sibling.is_file():
            return str(sibling)
    raise SystemExit(f"{name} is required")


def run_ffmpeg(args: list[str]) -> None:
    subprocess.run([media_executable("ffmpeg"), "-v", "error", "-y", *args], check=True)


def normalize_video(source: Path, target: Path, manifest: dict[str, Any]) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    width = int(manifest.get("target_width", 1280))
    height = int(manifest.get("target_height", 720))
    fps = int(manifest.get("fps", 24))
    duration = float(manifest.get("duration", 4))
    filters = (
        f"scale={width}:{height}:force_original_aspect_ratio=increase,"
        f"crop={width}:{height},fps={fps},"
        f"tpad=stop_mode=clone:stop_duration={duration},trim=duration={duration},"
        "setpts=PTS-STARTPTS"
    )
    audio_args = ["-an"] if not manifest.get("generate_audio", False) else [
        "-af", f"apad,atrim=duration={duration}", "-c:a", "aac", "-b:a", "192k",
    ]
    with tempfile.TemporaryDirectory(prefix=".normalize-", dir=target.parent) as temporary:
        staged = Path(temporary) / target.name
        run_ffmpeg([
            "-i", str(source), *audio_args, "-vf", filters,
            "-c:v", "libx264", "-preset", "slow", "-crf", str(manifest.get("crf", 20)),
            "-pix_fmt", "yuv420p", "-g", str(manifest.get("gop", 8)),
            "-keyint_min", str(manifest.get("gop", 8)), "-sc_threshold", "0",
            "-movflags", "+faststart", str(staged),
        ])
        staged.replace(target)


def download(url: str, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if url.startswith("file://"):
        source = Path(url[len("file://"):])
        shutil.copy2(source, path)
        return
    request = Request(url, headers={"User-Agent": "sn-motion-html/1.0"})
    try:
        with urlopen(request, timeout=180) as response, path.open("wb") as target:
            shutil.copyfileobj(response, target)
    except HTTPError as exc:
        raise RuntimeError(f"download failed for {urlparse(url).netloc}: HTTP {exc.code}; the SEKO result URL may have expired, re-query the task") from exc
    except URLError as exc:
        raise RuntimeError(f"download failed: {exc.reason}") from exc


def stash_raw(root: Path, raw: Path, clip_id: str, manifest: dict[str, Any]) -> None:
    """Keep the untouched provider file when the delivery also needs the SEKO original."""
    if not manifest.get("keep_raw", False):
        return
    target = root / "assets" / "video" / "raw" / f"{clip_id}.mp4"
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(raw, target)
    print(f"kept SEKO original {target.relative_to(root)}", flush=True)


def extract_frames(video: Path, first: Path, last: Path) -> None:
    first.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".frames-", dir=first.parent) as temporary:
        staged_first = Path(temporary) / first.name
        staged_last = Path(temporary) / last.name
        run_ffmpeg(["-i", str(video), "-vf", "select=eq(n\\,0)", "-frames:v", "1", str(staged_first)])
        run_ffmpeg(["-sseof", "-0.05", "-i", str(video), "-frames:v", "1", str(staged_last)])
        staged_first.replace(first)
        staged_last.replace(last)


def cmd_fetch(root: Path, args: argparse.Namespace) -> int:
    if shutil.which("ffmpeg") is None:
        raise SystemExit("ffmpeg is required")
    manifest = manifest_of(root)
    settings = seko_settings(manifest)
    plan = build_plan(root, manifest, settings)
    entries = plan["clips"]
    batch_number = getattr(args, "batch", None)
    if batch_number is not None:
        if not 1 <= batch_number <= len(plan["batches"]):
            raise SystemExit("Unknown batch number in the generation plan")
        batch = plan["batches"][batch_number - 1]
        if args.phase not in ("all", batch["phase"]):
            raise SystemExit("Selected batch does not belong to the requested phase")
        entries = [
            entry for entry in entries
            if entry["phase"] == batch["phase"] and entry["clip_id"] in batch["clip_ids"]
        ]
    receipts = receipts_of(root)
    clips = receipts.get("clips") or {}
    raw_dir = root / WORK / "raw"
    failures: list[str] = []
    pending_connectors: list[str] = []
    for entry in entries:
        if args.phase != "all" and entry["phase"] != args.phase:
            continue
        if entry["kind"] == "connector" and not (root / entry["first_frame"]).exists():
            pending_connectors.append(entry["clip_id"])
            continue
        receipt = clips.get(entry["clip_id"]) or {}
        output = root / entry["output"]
        if output.exists() and output.stat().st_size > 0 and not args.force:
            if entry["kind"] == "dive":
                frames = root / "assets" / "video" / "frames"
                first = frames / f"{entry['clip_id']}-first.png"
                last = frames / f"{entry['clip_id']}-last.png"
                if not all(path.exists() and path.stat().st_size > 0 for path in (first, last)):
                    extract_frames(output, first, last)
            print(f"skip {entry['clip_id']} (already rendered)")
            continue
        url = receipt_url(root, receipt)
        if not url:
            failures.append(f"{entry['clip_id']}: no SEKO receipt yet")
            continue
        raw = raw_dir / entry["phase"] / f"{entry['clip_id']}.mp4"
        try:
            download(url, raw)
            stash_raw(root, raw, entry["clip_id"], manifest)
            normalize_video(raw, output, {**manifest, "duration": entry["duration"]})
        except Exception as exc:  # keep the run going; report every failure
            failures.append(f"{entry['clip_id']}: {exc}")
            print(f"  failed: {exc}", file=sys.stderr, flush=True)
            continue
        if entry["kind"] == "dive":
            frames = root / "assets" / "video" / "frames"
            first = frames / f"{entry['clip_id']}-first.png"
            last = frames / f"{entry['clip_id']}-last.png"
            # A replacement video invalidates endpoints from the previous version.
            first.unlink(missing_ok=True)
            last.unlink(missing_ok=True)
            extract_frames(output, first, last)
        print(f"saved {entry['output']}", flush=True)
    if pending_connectors:
        print("connectors waiting for boundary frames: " + ", ".join(pending_connectors), file=sys.stderr)
    if failures:
        print("unresolved clips:", file=sys.stderr)
        for line in failures:
            print(f"- {line}", file=sys.stderr)
        return 1
    return 1 if pending_connectors and batch_number is not None else 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("project_root", type=Path)
    parser.add_argument("command", choices=["plan", "uploads", "status", "fetch"])
    parser.add_argument("--phase", choices=["dives", "connectors", "all"], default="all")
    parser.add_argument("--canvas-id", default="")
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--batch", type=int, help="Fetch one batch by its 1-based position in the full plan")
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args()
    if args.batch is not None and args.command != "fetch":
        parser.error("--batch is only valid with fetch")
    root = args.project_root.expanduser().resolve()
    if not (root / "prompts" / "video-manifest.json").exists():
        raise SystemExit(f"Not a motion project: {root}")
    handlers = {"plan": cmd_plan, "uploads": cmd_uploads, "status": cmd_status, "fetch": cmd_fetch}
    return handlers[args.command](root, args)


if __name__ == "__main__":
    raise SystemExit(main())
