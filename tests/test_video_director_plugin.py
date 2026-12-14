"""Exercise the two related Skills in the same layout as the desktop plugin."""

from pathlib import Path
import shutil

import pytest

from box_agent.tools.skill_loader import SkillLoader
from box_agent.tools.skill_tool import GetSkillTool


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
    assert "禁止生视频模型" in director.content
    assert "references/hyperframes-render.md" in director.content.replace("\\", "/")
    root = plugin.get_skill(DIRECTOR).skill_path.parent
    assert str(root / "scripts/render.py") in director.content
    assert str(root / "scripts/draw.py") in director.content
    assert "--scene scene.json" in director.content
    assert "contact_id" in director.content and "audio_alignment" in director.content
    for file in ("scripts/produce.py", "scripts/render.py", "scripts/motion.py", "scripts/scene_spec.py",
                 "assets/examples/race/lib/kemmel.js", "assets/vendor/LICENSE-three.txt"):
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
    assert "--audio-cue" in body and "inconclusive" in body
    for name in ("assembly", "three", "recording", "motion", "finish", "package"):
        assert str(plugin.get_skill(DIRECTOR).skill_path.parent / f"references/{name}.md") in body


@pytest.mark.parametrize("query", ["导出一份 PDF", "帮我做个网页", "画一个数据图表", "做一套演示文稿"])
def test_unrelated_deliverables_do_not_recommend_the_video_plugin(plugin, query):
    assert not plugin.filter_by_query(query)


@pytest.mark.asyncio
async def test_installed_video_commands_show_usage_before_implementation(plugin):
    from box_agent.tools.file.read_tool import ReadTool

    root = plugin.get_skill(DIRECTOR).skill_path.parent
    scripts = root / "scripts"
    shutil.copyfile(SKILLS / "browser-use/scripts/check_motion.py", scripts / "check_motion.py")
    read = ReadTool(str(root))
    for name, option in (("draw", "--frames"), ("render", "--mix"), ("check_motion", "--audio-cue"),
                         ("produce", "--out"), ("motion", "--scene"), ("three", "--review")):
        path = scripts / f"{name}.py"
        page = await read.execute(str(path))
        assert page.success and option in page.content and page.raw_output["has_more"]
        assert page.raw_output["selected_line_count"] <= 12
        assert "import argparse" not in page.content
        complete = await read.execute(str(path), limit=2000)
        assert "import argparse" in complete.content and not complete.raw_output["has_more"]
