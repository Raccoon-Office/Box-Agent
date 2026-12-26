from pathlib import Path

import pytest

from box_agent.tools.skill_loader import SkillLoader, SkillSelector
from box_agent.tools.skill_tool import GetSkillTool

from tests.skill_bundles import requires_bundle


SKILLS_ROOT = Path(__file__).resolve().parents[1] / "box_agent" / "skills"


def _loader() -> SkillLoader:
    loader = SkillLoader(sources=[(SKILLS_ROOT, "builtin")])
    loader.discover_skills()
    return loader


@requires_bundle("roadmap")
@pytest.mark.parametrize(
    "query",
    [
        "帮我做未来三个月的产品路线图，按团队分泳道",
        "生成项目排期泳道图，按月份刻度展示",
        "create a roadmap schedule with swimlanes for each team",
        "I want a 6-month roadmap schedule with milestones and swimlanes",
        "做三个月排期泳道图并标出里程碑",
        "不要生成 PPT，改为生成三个月路线图并按团队分泳道",
    ],
)
@pytest.mark.asyncio
async def test_roadmap_is_discoverable_and_read_on_demand(query: str) -> None:
    loader = _loader()
    selector = SkillSelector(loader)
    catalog = selector.render_catalog(query, refresh=False)
    assert "roadmap" in selector.matched_skill_names
    assert "# Roadmap Skill" not in catalog
    result = await GetSkillTool(loader).execute("roadmap")
    assert result.success and "# Roadmap Skill" in result.content


@pytest.mark.parametrize(
    "query",
    [
        "制作三阶段工作流程",
        "帮我做一个单张甘特表",
        "帮我做一个三个月的单张排期甘特表，按月份刻度展示",
        "解释 roadmap 排期有什么区别",
        "帮我解释 roadmap 排期有什么区别",
        "我想了解未来三个月路线图按团队分泳道是什么意思",
        "不要生成三个月路线图泳道，只说明排期原则",
        "do not create a 6-month roadmap with swimlanes; explain the idea",
        "给我未来三个月项目计划的建议，按月分析",
        "帮我做 PPT",
    ],
)
def test_roadmap_mentions_do_not_inject_a_workflow(query: str) -> None:
    loader = _loader()
    selector = SkillSelector(loader)
    catalog = selector.render_catalog(query, refresh=False)
    assert selector.matched_skill_names == tuple(s.name for s in loader.filter_by_query(query))
    assert "# Roadmap Skill" not in catalog
    assert "workflow_role" not in catalog


def test_plain_ppt_query_does_not_match_roadmap_metadata() -> None:
    loader = _loader()

    matched_names = tuple(
        skill.name for skill in loader.filter_by_query("帮我做 PPT")
    )

    assert "roadmap" not in matched_names


@requires_bundle("roadmap")
def test_roadmap_is_a_top_level_builtin_skill() -> None:
    loader = _loader()
    skill = loader.get_skill("roadmap")

    assert skill is not None
    assert skill.skill_path == SKILLS_ROOT / "roadmap" / "SKILL.md"
    assert "document-skills" not in skill.skill_path.parts


@requires_bundle("roadmap")
def test_roadmap_skill_keeps_generated_deliverables_in_selected_directory() -> None:
    skill = _loader().get_skill("roadmap")

    assert skill is not None
    content = " ".join(skill.content.split())
    assert "absolute task directory selected in the conversation" in content
    assert "unchanged session cwd when no task directory was selected" in content
    assert "Do not create an automatic `output/` directory" in content
    assert "generator scripts, temporary JSON, logs, and other disposable support files" in content
    assert "unique task directory below `$BOX_AGENT_SCRATCH_DIR`" in content
    assert "after either success or failure" in content
    assert "session runtime clears any residue" in content
    assert "under `<ROADMAP_DIR>` is a versioned HTML deliverable; preserve pre-existing files" in content
    assert "`write_file` does not expand shell environment variables" in skill.content
    assert "copy that returned path exactly into `write_file`" in skill.content
    assert "Never guess a scratch path" in skill.content
    assert "printf '%s\\n' \"$ROADMAP_DRAFT\"" in skill.content
