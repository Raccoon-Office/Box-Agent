"""The shared palette guide is optional and travels through ordinary Skill reads."""

import re
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from box_agent.prompt_capabilities import resolve_capability_placeholders
from box_agent.schema import Message
from box_agent.skill_context import SkillReferenceContext
from box_agent.skill_runtime import SkillRuntime
from box_agent.tools.skill_loader import SkillLoader
from box_agent.tools.skill_tool import GetSkillTool
from box_agent.tools.sub_agent_tool import SubAgentTool
from scripts.generate_visual_design_skill import SOURCE, render_skill

SKILLS = Path(__file__).resolve().parents[1] / "box_agent" / "skills"
POINTER = 'get_skill("visual-design")'


@pytest.fixture
def loader(tmp_path):
    result = SkillLoader(SKILLS, skill_settings_path=tmp_path / "settings.json")
    result.discover_skills()
    return result


def test_visual_design_routes_only_when_skill_reads_are_available():
    template = (SKILLS.parent / "config/system_prompt.md").read_text(encoding="utf-8")
    prompt = resolve_capability_placeholders(template, {"get_skill"})
    assert prompt.count(POINTER) == 1
    assert prompt.index("**解析**") < prompt.index(POINTER) < prompt.index("直接作答") < prompt.index("**规划**")
    assert "文字方案" in prompt and "不在推荐列表" in prompt and "无需搜索" in prompt
    assert "仅改内容" in prompt and "读取失败" in prompt and "复用" in prompt
    assert "#63E8C0" not in prompt
    without_reader = resolve_capability_placeholders(template, {"read_file"})
    assert POINTER not in without_reader and "不在推荐列表" not in without_reader
    assert "{VISUAL_DESIGN_GUIDANCE}" not in without_reader


def test_bundled_guide_matches_the_shared_document():
    rendered = render_skill(SOURCE.read_text(encoding="utf-8"))
    for path, body in rendered.items():
        assert (SKILLS / "visual-design" / path).read_text(encoding="utf-8") == body
        assert "../../box_agent" not in body
        assert "按交付尺寸预览" not in body and "交付前检查" not in body
    assert "制作与验收沿用用户要求和专业 Skill 的流程" in rendered["SKILL.md"]
    rows = [line for line in rendered["SKILL.md"].splitlines() if line.startswith("| 0")]
    assert len(rows) == 8
    assert all(len(re.findall(r"#[0-9A-Fa-f]{6}\b", row)) == 7 for row in rows)
    assert "Skydive" in rendered["references/color-guidelines.md"]


async def test_guide_is_hidden_from_recommendations_but_readable_by_name(loader):
    skill = loader.get_skill("visual-design")
    assert skill is not None and skill.source == "builtin"
    assert not skill.user_visible and not skill.allow_override
    assert skill not in loader.filter_by_query("visual-design 配色 海报 PPT")
    result = await GetSkillTool(loader).execute(skill_name="visual-design")
    assert result.success and result.raw_output["skill_reference"]["complete"]
    assert "#63E8C0" in result.content and "子任务" in result.content
    assert "references/color-guidelines.md" in result.content
    assert "Skydive" not in result.content
    for principle in ("阅读顺序", "中文按语义断行", "装饰", "状态"):
        assert principle in result.content


def test_guide_can_be_reused_only_while_visible(loader):
    context = SkillReferenceContext(SkillRuntime(loader))
    messages = [Message(role="user", content="设计一张海报")]
    context.prepare_request(messages, budget_chars=50000)
    first = context.read("visual-design")
    assert "#63E8C0" in first.model_context
    messages.append(Message(role="tool", name="get_skill", tool_call_id="guide", content=first.model_context))
    context.prepare_request(messages, budget_chars=50000)
    reused = context.read("visual-design")
    assert reused.raw_output["skill_reference"]["reused"]
    assert "#63E8C0" not in reused.model_context
    context.prepare_request(messages[:1], budget_chars=50000)
    assert "#63E8C0" in context.read("visual-design").model_context


@pytest.mark.parametrize("restriction", ["blocked", "disabled"])
async def test_restricted_guide_does_not_block_other_skill_reads(loader, tmp_path, restriction):
    if restriction == "disabled":
        (tmp_path / "settings.json").write_text('{"disabledSkillNames":["visual-design"]}')
    await loader.prepare_turn(())
    blocked = {"visual-design"} if restriction == "blocked" else set()
    tool = GetSkillTool(loader, blocked_skill_names=blocked)
    denied = await tool.execute(skill_name="visual-design")
    assert not denied.success and "#63E8C0" not in (denied.content or "")
    assert (await tool.execute(skill_name="ppt-fast")).success


def test_child_preserves_the_assigned_palette_and_uses_its_own_tools(loader):
    child = SubAgentTool(llm=AsyncMock(), parent_tools={"get_skill": GetSkillTool(loader)})
    task = "沿用已定主色 #134CC9 和强调色 #963C08 绘制图表。"
    with_reader = child._child_messages(task, child._resolve_child_tools())
    without_reader = child._child_messages(task, {})
    assert with_reader[0].content.count(POINTER) == 1
    assert POINTER not in without_reader[0].content
    for messages in (with_reader, without_reader):
        assert task in messages[1].content
        assert "#63E8C0" not in messages[0].content

    child.set_parent_system_prompt(resolve_capability_placeholders("{VISUAL_DESIGN_GUIDANCE}", {"get_skill"}))
    inherited = child._child_messages(task, child._resolve_child_tools())
    assert inherited[0].content.count(POINTER) == 1
