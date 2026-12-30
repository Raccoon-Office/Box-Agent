"""The public entry loads without choosing or enabling its internal backends."""

import json
from pathlib import Path
import re

import pytest

from box_agent.tools.local_tool_exposure import SKILL_TOOL_HINTS
from box_agent.tools.skill_catalog_tool import ListSkillsTool
from box_agent.tools.skill_loader import SkillLoader
from box_agent.tools.skill_tool import GetSkillTool
from box_agent.tools.request_user_decision_tool import RequestUserDecisionTool


@pytest.fixture
def loader(tmp_path):
    source = Path(__file__).parents[1] / "box_agent" / "skills"
    loader = SkillLoader(sources=[(source, "builtin")], skill_settings_path=tmp_path / "settings.json")
    loader.discover_skills()
    return loader


@pytest.mark.asyncio
async def test_reading_public_entry_does_not_require_or_deliver_a_backend(loader):
    result = await GetSkillTool(loader).invoke({"skill_name": "pptx"})
    assert result.success, result.error
    assert "request_user_decision" in result.content
    assert "实际业务日期" in result.content
    assert "演讲备注" in result.content
    assert "# PPT Fast Skill" not in result.content
    assert loader.get_skill("pptx").required_skills in (None, [])


@pytest.mark.asyncio
async def test_entry_exposes_current_modes_without_retired_aliases(loader):
    result = await GetSkillTool(loader).invoke({"skill_name": "pptx"})
    assert result.success
    for retired in ("兼容名称", "旧选择卡", "web_html", "web_postprocess", "sn-ppt-creative", "sn-ppt-web"):
        assert retired not in result.content
    assert 'trigger="timeout"' in result.content
    assert "任务已开始" in result.content


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["pptx", "sn-ppt-entry"])
async def test_mode_entry_progress_does_not_repeat_the_confirmed_choice(loader, name):
    result = await GetSkillTool(loader).invoke({"skill_name": name})
    assert result.success, result.error
    assert "选择卡已展示" in result.content
    assert "下一步具体动作" in result.content
    assert "不换一种说法重复上一条进度" in result.content
    assert "用户询问选择原因时正常解释" in result.content


@pytest.mark.asyncio
async def test_visual_style_reference_routes_unstarted_decks_through_ppt_entry(loader):
    result = await GetSkillTool(loader).invoke({"skill_name": "html-templates"})
    assert result.success
    assert 'get_skill(skill_name="pptx")' in result.content
    assert "only to visual-profile selection" in result.content


@pytest.mark.asyncio
async def test_entry_choice_payload_offers_both_modes_with_a_30_second_default(loader):
    example = re.search(r"```json\s*(.*?)\s*```", loader.get_skill("pptx").content, re.S)
    arguments = json.loads(example.group(1))
    result = await RequestUserDecisionTool().invoke(arguments)
    assert result.success, result.error
    assert result.raw_output["options"] == arguments["options"]
    assert {option["id"]: option["label"] for option in result.raw_output["options"]} == {
        "fast": "快速模式", "design": "设计模式",
    }
    assert all(option["description"].strip() for option in result.raw_output["options"])
    assert result.raw_output["defaultOptionId"] in {"fast", "design"}
    assert result.raw_output["options"][0]["id"] == result.raw_output["defaultOptionId"]
    assert result.raw_output["autoSubmit"] == {
        "allowed": True,
        "requestedSeconds": 30,
        "effectiveSeconds": 30,
        "behavior": "submit_default",
    }
    assert result.raw_output["resumeBehavior"] == "continue_existing_task"
    assert RequestUserDecisionTool().ends_turn_on_success is True


@pytest.mark.asyncio
@pytest.mark.parametrize("recommended_mode", ["fast", "design"])
async def test_entry_timeout_preserves_either_model_recommended_mode(loader, recommended_mode):
    example = re.search(r"```json\s*(.*?)\s*```", loader.get_skill("pptx").content, re.S)
    arguments = json.loads(example.group(1))
    arguments["default_option_id"] = recommended_mode
    result = await RequestUserDecisionTool().invoke(arguments)

    assert result.success, result.error
    assert result.raw_output["defaultOptionId"] == recommended_mode
    assert result.raw_output["autoSubmit"]["allowed"] is True
    assert result.raw_output["autoSubmit"]["effectiveSeconds"] == 30
    assert result.raw_output["resumeBehavior"] == "continue_existing_task"


@pytest.mark.asyncio
async def test_one_public_presentation_entry_and_exact_hidden_backend_reads(loader):
    catalog = await ListSkillsTool(loader).execute(query="ppt", limit=50)
    assert catalog.success, catalog.error
    data = catalog.raw_output or json.loads(catalog.content)
    names = {skill["name"] for skill in data["skills"]}
    assert "pptx" in names
    assert not names.intersection({"ppt-fast", "ppt-router", "sn-ppt-entry", "sn-ppt-standard", "sn-ppt-dazzle", "sn-ppt-design-entry", "sn-ppt-design-story", "sn-ppt-design-tools", "sn-ppt-design-doctor", "sn-ppt-dsl"})
    for name in ("pptx", "ppt-fast", "sn-ppt-entry", "sn-ppt-standard", "sn-ppt-dazzle", "sn-ppt-design-entry", "sn-ppt-design-story", "sn-ppt-design-tools", "sn-ppt-design-doctor", "sn-ppt-dsl"):
        skill = loader.get_skill(name)
        assert skill is not None
        assert skill.allow_override is False
        assert skill.user_visible is (name == "pptx")
        result = await GetSkillTool(loader).invoke({"skill_name": name})
        assert result.success, result.error


@pytest.mark.asyncio
async def test_disabled_fast_backend_does_not_disable_the_entry_or_other_mode(loader, tmp_path):
    (tmp_path / "settings.json").write_text('{"disabledSkillNames":["ppt-fast"]}')
    loader.discover_skills()
    assert (await GetSkillTool(loader).invoke({"skill_name": "pptx"})).success
    assert (await GetSkillTool(loader).invoke({"skill_name": "sn-ppt-entry"})).success
    denied = await GetSkillTool(loader).invoke({"skill_name": "ppt-fast"})
    assert not denied.success
    assert "disabled" in denied.error


def test_fast_name_keeps_the_original_tool_exposure_and_trusted_resource_path(loader):
    fast = loader.get_skill("ppt-fast")
    assert fast.skill_path.parent.name == "pptx"  # Preserve exporter safety/path bindings.
    assert (fast.skill_path.parent / "scripts" / "html_to_editable_pptx.js").is_file()
    assert SKILL_TOOL_HINTS["ppt-fast"] == {"append_file", "query_jsonl"}


def test_native_charts_keep_mode_selection_and_metric_scope(loader):
    entry = loader.get_skill("pptx").content
    assert "原生可编辑图表" in entry.split("## 确定模式", 1)[0]
    assert "逐期对照目标" in entry
    fast = loader.get_skill("ppt-fast").content
    assert "same population" in fast and "explicit allocation" in fast


def test_design_pptx_and_html_have_distinct_destinations(loader):
    entry = loader.get_skill("pptx").content
    destinations = {line.split("|")[1].strip(): line.split("|")[2].strip()
                    for line in entry.splitlines() if line.startswith(("| `fast`", "| `design`"))}
    assert len(destinations) == 3
    assert "ppt-fast" in next(value for key, value in destinations.items() if "`fast`" in key)
    assert "sn-ppt-design-entry" in next(value for key, value in destinations.items() if "新建 PPT/PPTX" in key)
    assert 'skill_name="sn-ppt-entry"' in next(value for key, value in destinations.items() if "HTML" in key)
    design = loader.get_skill("sn-ppt-design-entry").content
    assert all(f'get_skill(skill_name="{name}")' in design for name in ("sn-ppt-design-story", "sn-ppt-dsl"))
    assert "outline_confirmation" in design and "最终 PPTX" in design


def test_design_author_receives_native_review_and_figure_selection_instructions(loader):
    entry = loader.get_skill("sn-ppt-design-entry").content
    story = loader.get_skill("sn-ppt-design-story").content
    author = loader.get_skill("sn-ppt-dsl").content
    assert "pdf_figures.py" in entry and "figure_index_warning" in entry
    assert "短标题" in story or "标题只说本页最值得记住的一件事" in story
    assert "从哪里取" in story
    qa = (loader.get_skill("sn-ppt-dsl").skill_path.parent / "references" / "qa.md").read_text(encoding="utf-8")
    assert "当前写稿 Agent" in author
    for guidance in (entry, author, qa):
        assert "inspect_images(image_paths=[...], question=...)" in guidance
        assert 'strategy="native"' not in guidance


def test_design_delivery_follows_the_current_deck_publish_receipt(loader):
    skill = loader.get_skill("sn-ppt-dsl")
    qa = (skill.skill_path.parent / "references" / "qa.md").read_text(encoding="utf-8")
    delivery = skill.content.split("## 修改、恢复与交付", 1)[1].split("\n## ", 1)[0]
    for instructions in (delivery, qa.split("## 修改后复查", 1)[1]):
        assert "Harness" not in instructions
        for term in ("next_action=publish", "delivery_path", "publish_artifact", "工作稿"):
            assert term in instructions


@pytest.mark.asyncio
async def test_design_outline_card_uses_the_existing_client_contract(loader):
    design = loader.get_skill("sn-ppt-design-entry").content.split("## 客户端大纲确认", 1)[1]
    payload = json.loads(re.search(r"```json\s*(.*?)\s*```", design, re.S).group(1))
    result = await RequestUserDecisionTool().invoke(payload)
    assert result.success, result.error
    assert payload["decision_kind"] == "outline_confirmation"
    assert [choice["id"] for choice in payload["options"]] == ["approve", "revise"]
    assert result.raw_output["autoSubmit"]["effectiveSeconds"] == 60


def test_design_path_checks_derived_facts_before_publishing(loader):
    story = loader.get_skill("sn-ppt-design-story").content
    author = loader.get_skill("sn-ppt-dsl").content
    assert "跨期套用" in story and "分母" in story
    assert "重新求和" in author and "推算" in author
