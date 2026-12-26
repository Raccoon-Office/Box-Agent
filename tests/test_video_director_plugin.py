"""Exercise the two related Skills in the same layout as the desktop plugin."""

from pathlib import Path
import json
import shlex
import shutil
import subprocess
import sys
from zipfile import ZipFile

import pytest

from box_agent.skill_runtime import SkillRuntime
from box_agent.tools.skill_loader import SkillLoader, SkillSelector
from box_agent.tools.skill_preload import build_auto_loaded_skills_prompt
from box_agent.tools.skill_tool import GetSkillTool

from tests.skill_bundles import requires_bundle

pytestmark = requires_bundle("hyperframes-video-director")


SKILLS = Path(__file__).parents[1] / "box_agent" / "skills"
ENTRY = "hyperframes-video"
DIRECTOR = "hyperframes-video-director"


@pytest.fixture
def plugin(tmp_path, monkeypatch):
    root = tmp_path / "plugins" / "skills"
    monkeypatch.setenv("BOX_AGENT_HOME", str(tmp_path))
    monkeypatch.setenv("BOX_AGENT_PLUGIN_SKILLS_DIR", str(root))
    monkeypatch.setenv("BOX_AGENT_VIDEO_RUNTIME_READY", "1")
    shutil.copytree(SKILLS / ENTRY, root / ENTRY)
    shutil.copytree(SKILLS / DIRECTOR, root / ENTRY / DIRECTOR)
    loader = SkillLoader(sources=[(root, "plugin")])
    loader.discover_skills()
    return loader


@pytest.mark.parametrize("query", [
    "制作一条有旁白的科普短片", "把 PPT 转成视频", "Render an MP4",
    "剪辑成一条产品宣传片", "导出 GIF 动图", "制作一条 motion graphic",
    "Edit clips", "Make two short clips", "Create a GSAP timeline",
    "帮我做一段 3D 动画", "制作三维机械联动动画", "生成 3D 产品展示动画",
    "Make a 3D animation", "Render a 3D product animation", "做个 Blender 动画",
])
def test_video_and_animation_use_the_regular_skill_catalog(plugin, query):
    selector = SkillSelector(plugin)
    catalog = selector.render_catalog(query, refresh=False)
    assert selector.matched_skill_names == tuple(s.name for s in plugin.filter_by_query(query))
    assert {ENTRY, DIRECTOR} <= set(selector.matched_skill_names)
    assert "workflow_role" not in catalog
    assert plugin.get_skill(DIRECTOR).description in catalog
    assert "低成本预览" not in catalog


@pytest.mark.parametrize("query", ["clip", "clips"])
def test_clip_search_finds_both_skills_without_expanding_related_skills(plugin, query):
    assert {ENTRY, DIRECTOR} <= {skill.name for skill in plugin.search_skills(query)}


def test_catalog_advertises_local_3d_before_choosing_a_renderer(plugin):
    catalog = SkillSelector(plugin).render_catalog("用附件做一段 3D 贴图动画", refresh=False)
    for key in (ENTRY, DIRECTOR):
        description = plugin.get_skill(key).description
        assert description in catalog and "3D" in description and "GLB" in description


def test_director_is_discoverable_from_its_own_keywords(plugin):
    selector = SkillSelector(plugin)
    selector.render_catalog("把这批素材剪成一条小红书 Vlog", refresh=False)
    assert selector.matched_skill_names == (DIRECTOR,)


@pytest.mark.asyncio
async def test_video_request_discovers_the_installed_director_and_its_tools(plugin):
    matches = plugin.filter_by_query("帮我做个视频")
    assert matches[0].name == ENTRY
    assert DIRECTOR in {item.name for item in matches}
    reader = GetSkillTool(plugin)
    entry = await reader.execute(ENTRY)
    assert entry.success and DIRECTOR in entry.content
    director = await reader.execute(DIRECTOR)
    assert director.success and "scripts/produce.py" in director.content.replace("\\", "/")
    assert "低成本预览" in director.content and "正式渲染" in director.content
    assert "禁止生视频模型" in director.content
    assert "references/hyperframes-render.md" in director.content.replace("\\", "/")
    root = plugin.get_skill(DIRECTOR).skill_path.parent
    assert str(root / "scripts/render.py") in director.content
    assert str(root / "scripts/draw.py") in director.content
    assert "--scene scene.json" in director.content
    assert '"events"' in director.content and "event(" in director.content
    # The initial tool response must be enough to implement and inspect a contact shot.
    example = director.content.split("```js\n")[1].split("```")[0]
    assert "await contact(" in example and "fx.surface(" in example
    assert "fx.trail" in director.content and "DETAIL" in director.content
    for file in ("scripts/produce.py", "scripts/render.py", "scripts/motion.py", "scripts/scene_spec.py",
                 "assets/contact.js", "assets/continuity.js", "scripts/blender_render.py", "scripts/actors.py",
                 "assets/examples/race/lib/kemmel.js", "assets/examples/motion/lib/motion.js",
                 "assets/vendor/LICENSE-three.txt"):
        assert (root / file).is_file(), file


@pytest.mark.asyncio
async def test_first_video_steps_do_not_prompt_for_a_library_of_extra_reads(plugin):
    reader = GetSkillTool(plugin)
    entry = await reader.execute(ENTRY)
    director = await reader.execute(DIRECTOR)
    assert entry.success and director.success
    # Test what the model receives after the loader expands Skill paths and links.
    for result in (entry, director):
        assert "(use read_file to access)" not in result.content
    body = director.content
    assert body.index("film/scene.json") < body.replace("\\", "/").index("references/")
    assert "timeline.json" in body and "inspect_images" in body
    # Measurements for a specific doubt stay out of the default path.
    finish = (plugin.get_skill(DIRECTOR).skill_path.parent / "references/finish.md").read_text(encoding="utf-8")
    for option in ("--audio-cue", "audio_alignment", "contact_id"):
        assert option in finish and option not in body
    assert all(key in body for key in ("--expect-motion", "warnings", "motion", "--allow-still"))
    root = plugin.get_skill(DIRECTOR).skill_path.parent
    for name in ("assembly", "three", "recording", "motion", "finish", "package", "assets-and-motion", "contact",
                 "hyperframes-render", "slides", "shots", "continuity", "blender"):
        guide = root / f"references/{name}.md"
        assert guide.is_file() and str(guide) in body
    # Read the actual route and template example from the installed plugin.
    routes = [line for line in body.splitlines() if line.startswith("|")]
    for subject, method in (("城市", "generate_image"), ("公式", "HTML"), ("模拟", "真实材质贴图"),
                            ("相册", "slides.js"), ("原片", "produce.py")):
        assert any(subject in line and method in line for line in routes)
    assert '"slides"' not in body and (root / "assets/slides.js").is_file()
    assert "--python-expr" not in body and "blender_render.py render" not in body
    assert "await continuity(c)" in body and "不可用就跳过" in body
    assert "谁带动谁" in body and "同一动作前、中、后" in body
    # The general entry stays independent of the 3D renderer's checks.
    three = (root / "references/three.md").read_text(encoding="utf-8")
    assert "watchJoint" in three and "check(t)" in three and "编码前" in three
    assert "three.py make" in entry.content and "make plan.json --out" in body
    public = plugin.get_skill(ENTRY).skill_path.parent / "scripts/make3d.py"
    assert public.is_file() and str(public) in entry.content
    selected = build_auto_loaded_skills_prompt(plugin, "base", [ENTRY])
    assert selected.loaded_names == (ENTRY,)
    assert str(public) in selected.system_prompt and "plan.json" in selected.system_prompt
    runtime = SkillRuntime(plugin)
    runtime.select((ENTRY,))
    ((selected_name, instructions),) = runtime.materialize_selected_messages([])
    assert selected_name == ENTRY and str(public) in instructions
    assert "detail" in instructions and "detail" in director.content
    for keyword in ('--check-plan', '"on"', '"layout":"row"', 'focusAt', 'rebounds'):
        assert keyword in instructions and keyword in director.content
    assert "make3d.py" in entry.content and "写实" in plugin.get_skill(ENTRY).description
    assert entry.content.index("make3d.py") < entry.content.index('get_skill("hyperframes-video-director")')
    first_plan = json.loads(entry.content.split("```json")[1].split("```")[0])
    assert first_plan['actors'][0]['parts'] and first_plan['view']
    assert '--archive' in body and 'lib/director.json' in three
    assert '--design design.js' in body and '--design design.js' in three
    assert '"saturation":0' in body
    example = json.loads(body.split("```json")[1].split("```")[0])
    assert example["view"] and example["actors"][0]["parts"]
    assert any(part.get("count", 1) > 1 and "step" in part for part in example["actors"][0]["parts"])
    assert (root / "assets/parts.js").is_file()
    assert "--example motion" in body and "--example motion" in three
    assert "rollRadius" in three and "direct(ctx,build)" in three
    guide = root / "references/actors.md"
    assert str(guide) in body and "actors.md" in three
    motion = guide.read_text(encoding="utf-8")
    for name in ("three", "actors", "materials", "scene"):
        text = (root / "references" / f"{name}.md").read_text(encoding="utf-8")
        assert "make " in text[:450]
        assert "新工程用 init" not in text and '{"entry":"scene"}' not in text
    assert body.index("make plan.json") < body.replace("\\", "/").index("references/three.md")
    assert str(root / "scripts/three.py") in body and '--model "附件.glb" --draft' in body
    assert "--plan plan.json --draft" in body and "--plan plan.json --draft" in motion
    assert "rollAxis" in motion and "bounds overlap" in motion and "subjectSizes" in motion
    assert "rebounds" in motion and "rebounds" in body
    assert "lib/design.js" in motion and "lib/motion.js" in motion
    plan = json.loads(motion.split("```json")[1].split("```")[0])
    assert {"model", "path", "lift", "turn"} <= plan["actors"][0].keys()
    assert plan["view"] and (root / "assets/examples/motion/lib/design.js").is_file()
    assert "watchJoint" not in body and "stateFramesChecked" not in body
    guide = (root / "references/slides.md").read_text(encoding="utf-8")
    scene = json.loads(guide.split("```json")[1].split("```")[0])
    events = {item["id"] for item in scene["events"]}
    for slide in scene["options"]["slides"]:
        assert slide["image"] in scene["images"]
        if "event" in slide:
            assert slide["event"] in events


@pytest.mark.parametrize("query", [
    "导出一份 PDF", "帮我做个网页", "画一个数据图表", "做一套演示文稿",
    "明天的会议时间是什么", "现在北京时间几点", "做一个项目时间轴",
    "做一份产品发布时间轴的 PPT", "Create a project timeline",
    "列出 Q1 和 Q2 会议时间", "用 PPT 做发布排期", "做一份 Q1 和 Q2 排期 PPT",
])
def test_unrelated_queries_do_not_recommend_the_video_plugin(plugin, query):
    assert not plugin.filter_by_query(query)


@pytest.mark.asyncio
async def test_installed_video_commands_show_usage_before_implementation(plugin):
    from box_agent.tools.file.read_tool import ReadTool

    root = plugin.get_skill(DIRECTOR).skill_path.parent
    scripts = root / "scripts"
    shutil.copyfile(SKILLS / "browser-use/scripts/check_motion.py", scripts / "check_motion.py")
    read = ReadTool(str(root))
    for name, option in (("draw", "--frames"), ("render", "--reuse-video"), ("check_motion", "--audio-cue"),
                         ("produce", "--out"), ("motion", "--scene"), ("three", "--review"),
                         ("package", "--include")):
        path = scripts / f"{name}.py"
        page = await read.execute(str(path))
        assert page.success and option in page.content and page.raw_output["has_more"]
        assert page.raw_output["selected_line_count"] <= 12
        assert "import argparse" not in page.content
        complete = await read.execute(str(path), limit=2000)
        assert "import argparse" in complete.content and not complete.raw_output["has_more"]


def test_documented_standalone_archive_collects_the_scene_without_preview_files(plugin, tmp_path):
    root = plugin.get_skill(DIRECTOR).skill_path.parent
    guide = (root / "references/package.md").read_text(encoding="utf-8")
    example = next(line for line in guide.splitlines() if "scripts/package.py" in line and "--include" in line)
    python, script, *args = shlex.split(example)
    assert (python, script) == ("$BOX_AGENT_PYTHON", "scripts/package.py")
    project = tmp_path / "film"
    project.mkdir()
    (project / "scene.json").write_text('{"script":"film.js","images":{"bg":"background.png"}}')
    files = {"film.js", "background.png", "make_audio.py", "mix.wav", "accent.wav", "README.md"}
    for name in files | {"preview.png"}:
        (project / name).write_bytes(name.encode())
    subprocess.run([sys.executable, root / script, *args], cwd=tmp_path, check=True, timeout=15)
    with ZipFile(tmp_path / "film-source.zip") as archive:
        assert set(archive.namelist()) == files | {"scene.json"}
        assert archive.testzip() is None


def test_legacy_video_plugin_metadata_cannot_override_the_catalog(plugin):
    # Installed packages may still declare a preferred entry.
    plugin.get_skill(ENTRY).metadata = {"workflow_entry": DIRECTOR}
    query = "制作一条有旁白的科普短片"
    for blocked in (set(), {DIRECTOR}, {ENTRY}):
        selector = SkillSelector(plugin, blocked_skill_names=blocked)
        catalog = selector.render_catalog(query, refresh=False)
        assert "workflow_role" not in catalog
        assert selector.matched_skill_names == tuple(
            s.name for s in plugin.filter_by_query(query, skill_filter=lambda skill: skill.name not in blocked)
        )
        assert blocked.isdisjoint(selector.matched_skill_names)


def test_video_production_guidance_is_available_on_demand(plugin):
    entry = plugin.get_skill(ENTRY)
    director = plugin.get_skill(DIRECTOR)
    assert "workflow_entry" not in (entry.metadata or {})
    assert "HTML" in entry.description
    assert "MP4" in director.description and "剪辑" in director.description
    assert "next_chunk_index" in director.content
    assert "Full tool-call argument omitted from model history" in director.content
    assert "临时绘制" in director.content and "工程规范" in director.content
    assert "inspect_images" in director.content and "read_video" in director.content
    assert "HYPERFRAMES_FFPROBE_PATH" in director.content
    refs = director.skill_path.parent / "references"
    html = (refs / "hyperframes-render.md").read_text(encoding="utf-8")
    for term in ("HYPERFRAMES_TEMPLATE_DIR", "HYPERFRAMES_RUNNER_PATH", "HYPERFRAMES_CLI_PATH",
                 "StaticGuard", "data-composition-id", "data-start", "window.__timelines",
                 "window.hyperframesReady", "scripts/render.py", "npx", "rm -rf"):
        assert term in html
    recording = (refs / "recording.md").read_text(encoding="utf-8")
    assert "原页面" in recording and "HYPERFRAMES_FFMPEG_PATH" in recording


def test_scene_archive_resolves_tracks_from_the_project_and_ignores_old_cuts(plugin, tmp_path):
    tool = plugin.get_skill(DIRECTOR).skill_path.parent / "scripts/package.py"
    root = tmp_path / "工程 A"
    tracks = root / "sound tracks"
    tracks.mkdir(parents=True)
    (root / "timeline.json").write_text('{"shots":[{"file":"missing.mp4","duration":1}]}')
    (root / "shot.json").write_text('{"script":"frame.js","images":{"bg":"sky.png"}}')
    files = {"frame.js", "sky.png", "mix.py", "sound tracks/main.wav", "sound tracks/fx.flac"}
    for item in files | {"sound tracks/test.log", "temp.png", "sound tracks/.private.wav"}:
        (root / item).write_bytes(item.encode())
    out = tmp_path / "source.zip"
    cmd = [sys.executable, tool, root, "--scene", "shot.json", "--audio-dir", tracks.name,
           "--include", "mix.py", "--out", out]
    subprocess.run(cmd, cwd=tmp_path, check=True, timeout=15)
    with ZipFile(out) as z:
        assert set(z.namelist()) == files | {"shot.json"}
        assert z.testzip() is None
    original = out.read_bytes()
    assert subprocess.run(cmd, cwd=tmp_path, timeout=15).returncode
    assert out.read_bytes() == original
    for bad in ("empty", "../outside", "missing", "."):
        target = root / bad
        if bad not in {"missing", "."}:
            target.mkdir()
        if bad == "../outside":
            (target / "private.wav").write_bytes(b"private")
        result = subprocess.run([sys.executable, tool, root, "--scene", "shot.json", "--audio-dir", bad,
                                 "--out", "bad.zip"], cwd=tmp_path, timeout=15)
        assert result.returncode and not (tmp_path / "bad.zip").exists()


def test_package_rejects_missing_scene_dependencies_and_linked_tracks(plugin, tmp_path):
    tool = plugin.get_skill(DIRECTOR).skill_path.parent / "scripts/package.py"
    project = tmp_path / "film"
    audio = project / "audio"
    audio.mkdir(parents=True)
    (audio / "mix.wav").write_bytes(b"mix")
    scene = project / "scene.json"
    cmd = [sys.executable, tool, project, "--scene", scene.name, "--audio-dir", "audio", "--list"]
    for contents in ('{"images":{}}', '{"script":"missing.js"}'):
        scene.write_text(contents)
        assert subprocess.run(cmd, timeout=15).returncode
    (project / "missing.js").write_text("() => () => {}")
    assert not subprocess.run(cmd, timeout=15).returncode
    outside = tmp_path / "other.wav"
    outside.write_bytes(b"unrelated")
    try:
        (audio / "link.wav").symlink_to(outside)
    except OSError:
        pytest.skip("file symlinks unavailable")
    assert subprocess.run(cmd, timeout=15).returncode


def test_scene_archive_includes_declared_sound_files(plugin, tmp_path):
    root = plugin.get_skill(DIRECTOR).skill_path.parent
    (tmp_path / "media").mkdir()
    (tmp_path / "media/music.wav").write_bytes(b"music")
    (tmp_path / "film.js").write_text("() => () => {}")
    (tmp_path / "scene.json").write_text('{"script":"film.js","audio":[{"file":"media/music.wav"}],'
                                         '"events":[{"id":"hit","time":1,"sound":"hit"}]}')
    command = [sys.executable, root / "scripts/package.py", tmp_path, "--scene", "scene.json", "--list"]
    listed = subprocess.run(command, capture_output=True, text=True, check=True, timeout=15).stdout.split()
    assert listed == ["film.js", "media/music.wav", "scene.json"]
    (tmp_path / "media/music.wav").unlink()
    assert subprocess.run(command, capture_output=True, timeout=15).returncode


@pytest.mark.parametrize("sound, message", [
    ('"audio":[{"file":"a.wav","start":2}]', "start"),
    ('"events":[{"id":"a","time":4,"sound":"hit"}]', "time"),
    ('"events":[{"id":"a","time":1,"sound":"boom"}]', "bell"),
    ('"events":[{"id":"a","time":1},{"id":"a","time":2}]', "id"),
])
def test_scene_sound_mistakes_are_reported_instead_of_ignored(tmp_path, monkeypatch, sound, message):
    monkeypatch.syspath_prepend(str(SKILLS / DIRECTOR / "scripts"))
    from scene_spec import scene_settings

    scene = tmp_path / "scene.json"
    scene.write_text('{"script":"film.js","duration":4,%s}' % sound)
    with pytest.raises(ValueError, match=message):
        scene_settings(scene)
