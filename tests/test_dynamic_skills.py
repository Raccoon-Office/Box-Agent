import argparse
from html.parser import HTMLParser
import importlib.util
import json
from pathlib import Path
import re
import subprocess
import sys

import pytest

from box_agent.tools.skill_loader import SkillLoader
from box_agent.tools.skill_preload import (
    build_auto_loaded_skills_prompt,
    turn_preload_skill_names,
)


SKILLS_ROOT = Path(__file__).resolve().parents[1] / "box_agent" / "skills"
MOTION_ROOT = SKILLS_ROOT / "dynamic-motion-design"


@pytest.mark.parametrize(
    ("name", "query"),
    [
        ("dynamic-motion-design", "制作由页面进度驱动的 HTML 视觉故事"),
        ("raccoon-poster-media", "制作小浣熊动态海报"),
    ],
)
def test_dynamic_skills_are_available_only_after_market_install(name, query):
    builtin_loader = SkillLoader(sources=[(SKILLS_ROOT, "builtin")])
    builtin_loader.discover_skills()
    assert builtin_loader.get_skill(name) is None

    loader = SkillLoader(sources=[(SKILLS_ROOT / name, "user")])
    loader.discover_skills()

    skill = loader.get_skill(name)
    assert skill is not None
    assert skill.source == "user"
    assert skill.skill_path == SKILLS_ROOT / name / "SKILL.md"
    assert not skill.broken
    assert name in {item.name for item in loader.filter_by_query(query)}

    names = turn_preload_skill_names(
        (), None, query, selected_skill_names=(name,)
    )
    loaded = build_auto_loaded_skills_prompt(loader, "base system", names)
    assert name in loaded.loaded_names
    assert skill.content
    assert skill.content in loaded.system_prompt


def _initialize(output: Path, title: str = "Test story", *, force: bool = False) -> None:
    subprocess.run(
        [
            sys.executable,
            str(MOTION_ROOT / "scripts" / "init_project.py"),
            str(output),
            "--title", title,
            "--style", "anime",
            "--ui", "caption",
            *(["--force"] if force else []),
        ],
        check=True,
        capture_output=True,
        text=True,
    )


@pytest.fixture
def motion_pipeline(monkeypatch):
    spec = importlib.util.spec_from_file_location(
        "dynamic_seko_pipeline", MOTION_ROOT / "scripts" / "seko_pipeline.py"
    )
    pipeline = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(pipeline)
    monkeypatch.setattr(pipeline.shutil, "which", lambda name: f"/fake/{name}")
    return pipeline


def _single_clip_project(project: Path):
    _initialize(project)
    manifest_path = project / "prompts" / "video-manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["dives"] = manifest["dives"][:1]
    manifest["connectors"] = []
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    record = manifest["dives"][0]
    (project / "tmp" / "provider.mp4").write_bytes(b"local provider response")
    receipts = project / "tmp" / "seko" / "receipts.json"
    receipts.parent.mkdir()
    receipts.write_text(json.dumps({
        "clips": {record["id"]: {"local_file": "tmp/provider.mp4"}}
    }), encoding="utf-8")
    return record


class _PageText(HTMLParser):
    def __init__(self):
        super().__init__()
        self.in_title = False
        self.title_parts = []
        self.main_label = None

    def handle_starttag(self, tag, attrs):
        if tag == "title":
            self.in_title = True
        if tag == "main":
            self.main_label = dict(attrs).get("aria-label")

    def handle_endtag(self, tag):
        if tag == "title":
            self.in_title = False

    def handle_data(self, data):
        if self.in_title:
            self.title_parts.append(data)


@pytest.mark.parametrize(
    "title",
    [
        'The "Blue" Planet',
        "A \\ B",
        "First line\nSecond line",
        '</title><script>alert("x")</script> & 浣熊',
    ],
)
def test_motion_initializer_preserves_titles_in_json_and_html(tmp_path, title):
    project = tmp_path / "story"
    _initialize(project, title)

    story = json.loads((project / "content" / "story.json").read_text(encoding="utf-8"))
    assert story["meta"]["title"] == title
    assert story["meta"]["style"] == "anime"
    assert story["meta"]["ui"] == "caption"

    page = _PageText()
    page.feed((project / "index.html").read_text(encoding="utf-8"))
    assert "".join(page.title_parts) == title
    assert page.main_label == title


def test_motion_initializer_requires_force_and_preserves_unrelated_files(tmp_path):
    notes = tmp_path / "content" / "notes.txt"
    notes.parent.mkdir()
    notes.write_text("keep my notes", encoding="utf-8")
    with pytest.raises(subprocess.CalledProcessError) as error:
        _initialize(tmp_path)
    assert "not empty" in error.value.stderr
    assert not (tmp_path / "index.html").exists()

    _initialize(tmp_path, force=True)
    assert notes.read_text(encoding="utf-8") == "keep my notes"
    assert (tmp_path / "content" / "story.json").is_file()
    assert (tmp_path / "scripts" / "seko_pipeline.py").is_file()


@pytest.mark.parametrize(
    "relative",
    [
        "content/story.json",
        "prompts/video-manifest.json",
        "prompts/style-motion.txt",
        "scripts/serve_project.py",
        "assets/video/dives/.gitkeep",
        "src",
    ],
)
def test_motion_initializer_rejects_conflicts_before_writing_any_files(tmp_path, relative):
    existing = tmp_path / relative
    existing.parent.mkdir(parents=True, exist_ok=True)
    existing.write_bytes(b"my existing work")
    before = set(tmp_path.rglob("*"))

    with pytest.raises(subprocess.CalledProcessError) as error:
        _initialize(tmp_path, force=True)

    assert error.value.returncode == 2
    assert str(Path(relative)) in error.value.stderr
    assert existing.read_bytes() == b"my existing work"
    assert set(tmp_path.rglob("*")) == before


def test_motion_initializer_does_not_merge_through_a_directory_link(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    external = tmp_path / "external"
    external.mkdir()
    try:
        (project / "scripts").symlink_to(external, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"Cannot create a directory symlink: {exc}")

    with pytest.raises(subprocess.CalledProcessError) as error:
        _initialize(project, force=True)
    assert error.value.returncode == 2
    assert "scripts" in error.value.stderr
    assert not any(external.iterdir())
    assert not (project / "index.html").exists()


def test_initialized_motion_project_can_prepare_a_local_video_plan(tmp_path):
    project = tmp_path / "story"
    _initialize(project)

    subprocess.run(
        [sys.executable, "scripts/seko_pipeline.py", ".", "plan"],
        cwd=project,
        check=True,
        capture_output=True,
        text=True,
    )

    manifest = json.loads(
        (project / "prompts" / "video-manifest.json").read_text(encoding="utf-8")
    )
    plan = json.loads(
        (project / "tmp" / "seko" / "plan.json").read_text(encoding="utf-8")
    )
    records = manifest["dives"] + manifest["connectors"]
    assert {clip["clip_id"] for clip in plan["clips"]} == {
        record["id"] for record in records
    }
    assert [clip["phase"] for clip in plan["clips"]] == [
        "dives", "dives", "connectors"
    ]
    assert all(clip["duration"] == manifest["duration"] for clip in plan["clips"])
    for clip in plan["clips"]:
        assert (project / clip["prompt"]).read_text(encoding="utf-8").strip()
    assert not (project / "tmp" / "seko" / "receipts.json").exists()


@pytest.mark.parametrize(
    ("scenes", "gate", "limit", "dive_batches", "connector_batches"),
    [
        (1, True, 0, [1], []),
        (10, False, 0, [10], [9]),
        (11, False, 0, [10, 1], [10]),
        (12, False, 0, [10, 2], [10, 1]),
        (11, True, 0, [1, 10], [10]),
        (12, True, 0, [1, 10, 1], [10, 1]),
        (12, False, 9, [9], []),
    ],
)
def test_motion_plan_matches_confirmation_cards_to_ordered_generation_batches(
    tmp_path, motion_pipeline, scenes, gate, limit, dive_batches, connector_batches
):
    project = tmp_path / "story"
    _initialize(project)
    manifest_path = project / "prompts" / "video-manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["seko"]["representative_gate"] = gate
    manifest["dives"] = [
        {**manifest["dives"][0], "id": f"scene-{i}"} for i in range(scenes)
    ]
    manifest["connectors"] = [
        {
            **manifest["connectors"][0],
            "id": f"join-{i}",
            "from": f"scene-{i}",
            "to": f"scene-{i + 1}",
        }
        for i in range(scenes - 1)
    ]
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    assert motion_pipeline.cmd_plan(project, argparse.Namespace(limit=limit)) == 0
    plan = json.loads((project / "tmp" / "seko" / "plan.json").read_text(encoding="utf-8"))
    assert plan["confirmation_cards"] == len(dive_batches) + len(connector_batches)
    assert [(batch["phase"], len(batch["clip_ids"])) for batch in plan["batches"]] == [
        *(("dives", size) for size in dive_batches),
        *(("connectors", size) for size in connector_batches),
    ]
    expected = [item["id"] for item in manifest["dives"] + manifest["connectors"]][:limit or None]
    assert [clip_id for batch in plan["batches"] for clip_id in batch["clip_ids"]] == expected
    assert [clip["clip_id"] for clip in plan["clips"]] == expected
    assert plan["missing_frames"] == expected


def test_motion_fetch_handles_a_confirmed_sample_before_the_next_batch(
    tmp_path, monkeypatch, motion_pipeline
):
    project = tmp_path / "story"
    _initialize(project)
    manifest_path = project / "prompts" / "video-manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["seko"]["representative_gate"] = True
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    first, second = manifest["dives"]
    (project / "tmp" / "sample.mp4").write_bytes(b"local provider response")
    motion_pipeline.dump(project / "tmp" / "seko" / "receipts.json", {
        "clips": {first["id"]: {"task_id": "sample", "local_file": "tmp/sample.mp4"}}
    })

    def render(args):
        Path(args[-1]).write_bytes(b"processed sample")

    monkeypatch.setattr(motion_pipeline, "run_ffmpeg", render)
    args = argparse.Namespace(phase="dives", batch=1, force=False)
    assert motion_pipeline.cmd_fetch(project, args) == 0
    assert (project / first["output"]).exists()
    assert not (project / second["output"]).exists()
    args.batch = 2
    assert motion_pipeline.cmd_fetch(project, args) == 1  # Still awaiting its own receipt.
    for number in (0, 3, 4):
        args.batch = number
        with pytest.raises(SystemExit, match="batch"):
            motion_pipeline.cmd_fetch(project, args)
    args.phase = "all"
    args.batch = 3
    (project / "assets" / "video" / "frames" / f"{first['id']}-last.png").unlink()
    assert motion_pipeline.cmd_fetch(project, args) == 1


def test_motion_plan_rejects_negative_preview_limits(tmp_path, motion_pipeline):
    _initialize(tmp_path / "story")
    with pytest.raises(SystemExit, match="--limit"):
        motion_pipeline.cmd_plan(tmp_path / "story", argparse.Namespace(limit=-1))


def test_motion_fetch_normalizes_each_clip_using_its_planned_duration(
    tmp_path, monkeypatch, motion_pipeline
):
    project = tmp_path / "story"
    _initialize(project)
    manifest_path = project / "prompts" / "video-manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["duration"] = 6
    manifest["dives"][0]["duration"] = 9
    manifest["connectors"][0]["duration"] = 4
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    records = manifest["dives"] + manifest["connectors"]
    raw = project / "tmp" / "provider.mp4"
    raw.write_bytes(b"local provider response")
    receipts = project / "tmp" / "seko" / "receipts.json"
    receipts.parent.mkdir()
    receipts.write_text(json.dumps({
        "clips": {
            record["id"]: {"local_file": "tmp/provider.mp4"}
            for record in records
        }
    }), encoding="utf-8")

    pipeline = motion_pipeline
    normalization_commands = {}

    def record_ffmpeg(args):
        output = Path(args[-1])
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_bytes(b"processed local media")
        if output.suffix == ".mp4":
            normalization_commands[output.name] = args

    monkeypatch.setattr(pipeline, "run_ffmpeg", record_ffmpeg)
    result = pipeline.cmd_fetch(
        project, argparse.Namespace(phase="all", force=False)
    )

    assert result == 0
    assert set(normalization_commands) == {Path(record["output"]).name for record in records}
    for record in records:
        args = normalization_commands[Path(record["output"]).name]
        filters = args[args.index("-vf") + 1]
        duration = float(re.search(r"trim=duration=([0-9.]+)", filters).group(1))
        assert duration == record.get("duration", manifest["duration"])
        assert "-an" in args


def test_motion_fetch_retries_a_failed_transcode_without_publishing_partial_video(
    tmp_path, monkeypatch, motion_pipeline
):
    project = tmp_path / "story"
    record = _single_clip_project(project)
    output = project / record["output"]
    transcodes = []

    def transcode(args):
        target = Path(args[-1])
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"partial video")
        if target.suffix == ".mp4":
            transcodes.append(target)
            if len(transcodes) == 1:
                raise subprocess.CalledProcessError(1, "ffmpeg")
            target.write_bytes(b"complete video")

    monkeypatch.setattr(motion_pipeline, "run_ffmpeg", transcode)
    args = argparse.Namespace(phase="dives", force=False)
    assert motion_pipeline.cmd_fetch(project, args) == 1
    assert not output.exists()

    assert motion_pipeline.cmd_fetch(project, args) == 0
    assert len(transcodes) == 2
    assert output.read_bytes() == b"complete video"
    assert not list(output.parent.glob(".normalize-*"))


@pytest.mark.parametrize("broken_frame", ["missing-first", "empty-last"])
def test_motion_fetch_recovers_boundary_frames_without_regenerating_video(
    tmp_path, monkeypatch, motion_pipeline, broken_frame
):
    project = tmp_path / "story"
    record = _single_clip_project(project)
    output = project / record["output"]
    output.write_bytes(b"complete video")
    frames = project / "assets" / "video" / "frames"
    first = frames / f"{record['id']}-first.png"
    last = frames / f"{record['id']}-last.png"
    if broken_frame == "missing-first":
        last.write_bytes(b"existing last frame")
    else:
        first.write_bytes(b"existing first frame")
        last.touch()
    extracted = []

    def extract(args):
        target = Path(args[-1])
        assert target.suffix == ".png"
        assert args[args.index("-i") + 1] == str(output)
        target.write_bytes(b"recovered frame")
        extracted.append(target.name)

    def unexpected_media_work(*args):
        pytest.fail("An existing normalized video must not be downloaded or transcoded")

    monkeypatch.setattr(motion_pipeline, "run_ffmpeg", extract)
    monkeypatch.setattr(motion_pipeline, "download", unexpected_media_work)
    monkeypatch.setattr(motion_pipeline, "normalize_video", unexpected_media_work)
    assert motion_pipeline.cmd_fetch(
        project, argparse.Namespace(phase="dives", force=False)
    ) == 0
    assert set(extracted) == {first.name, last.name}
    assert first.read_bytes() == last.read_bytes() == b"recovered frame"
    assert output.read_bytes() == b"complete video"


def test_failed_boundary_extraction_does_not_publish_a_partial_frame_pair(
    tmp_path, monkeypatch, motion_pipeline
):
    video = tmp_path / "video.mp4"
    video.write_bytes(b"complete video")
    first = tmp_path / "first.png"
    last = tmp_path / "last.png"
    first.write_bytes(b"previous first frame")
    attempts = []

    def extract(args):
        target = Path(args[-1])
        target.write_bytes(b"partial frame")
        attempts.append(target)
        if len(attempts) == 2:
            raise subprocess.CalledProcessError(1, "ffmpeg")

    monkeypatch.setattr(motion_pipeline, "run_ffmpeg", extract)
    with pytest.raises(subprocess.CalledProcessError):
        motion_pipeline.extract_frames(video, first, last)

    assert first.read_bytes() == b"previous first frame"
    assert not last.exists()
    assert not list(tmp_path.glob(".frames-*"))


def test_forced_video_replacement_recovers_new_frames_after_extraction_failure(
    tmp_path, monkeypatch, motion_pipeline
):
    project = tmp_path / "story"
    record = _single_clip_project(project)
    output = project / record["output"]
    output.write_bytes(b"old video")
    frames = project / "assets" / "video" / "frames"
    first = frames / f"{record['id']}-first.png"
    last = frames / f"{record['id']}-last.png"
    first.write_bytes(b"old first frame")
    last.write_bytes(b"old last frame")
    transcodes = []
    extractions = []

    def render(args):
        target = Path(args[-1])
        if target.suffix == ".mp4":
            target.write_bytes(b"new video")
            transcodes.append(target)
        else:
            video = Path(args[args.index("-i") + 1])
            target.write_bytes(b"frame from " + video.read_bytes())
            extractions.append(target)
            if len(extractions) == 2:
                raise subprocess.CalledProcessError(1, "ffmpeg")

    monkeypatch.setattr(motion_pipeline, "run_ffmpeg", render)
    with pytest.raises(subprocess.CalledProcessError):
        motion_pipeline.cmd_fetch(
            project, argparse.Namespace(phase="dives", force=True)
        )
    assert output.read_bytes() == b"new video"
    assert not first.exists() and not last.exists()

    def unexpected_download(*args):
        pytest.fail("The normalized replacement video must not be downloaded again")

    monkeypatch.setattr(motion_pipeline, "download", unexpected_download)
    assert motion_pipeline.cmd_fetch(
        project, argparse.Namespace(phase="dives", force=False)
    ) == 0
    assert len(transcodes) == 1
    assert len(extractions) == 4
    assert first.read_bytes() == last.read_bytes() == b"frame from new video"
