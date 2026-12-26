"""SH exposes the fast workflow directly without a mode selector."""

import json
from pathlib import Path

import pytest

from box_agent.tools.local_tool_exposure import SKILL_TOOL_HINTS
from box_agent.tools.skill_catalog_tool import ListSkillsTool
from box_agent.tools.skill_loader import SkillLoader
from box_agent.tools.skill_tool import GetSkillTool


@pytest.fixture
def loader(tmp_path):
    source = Path(__file__).parents[1] / "box_agent" / "skills"
    loader = SkillLoader(sources=[(source, "builtin")], skill_settings_path=tmp_path / "settings.json")
    loader.discover_skills()
    return loader


@pytest.mark.asyncio
async def test_ppt_fast_is_the_only_public_presentation_entry(loader):
    catalog = await ListSkillsTool(loader).execute(query="ppt", limit=50)
    assert catalog.success, catalog.error
    data = catalog.raw_output or json.loads(catalog.content)
    names = {skill["name"] for skill in data["skills"]}
    assert "ppt-fast" in names
    assert not any(name == "pptx" or name.startswith("sn-ppt-") for name in names)
    assert not loader.get_skill("ppt-fast").allow_override
    result = await GetSkillTool(loader).invoke({"skill_name": "ppt-fast"})
    assert result.success, result.error
    assert "# PPT Fast Skill" in result.content
    assert 'get_skill(skill_name="ppt-fast")' in loader.get_skill("html-templates").content


@pytest.mark.asyncio
async def test_disabled_fast_skill_has_no_bundled_router_fallback(loader, tmp_path):
    (tmp_path / "settings.json").write_text('{"disabledSkillNames":["ppt-fast"]}')
    loader.discover_skills()
    assert loader.get_skill("pptx") is None
    assert loader.get_skill("sn-ppt-entry") is None
    denied = await GetSkillTool(loader).invoke({"skill_name": "ppt-fast"})
    assert not denied.success
    assert "disabled" in denied.error


def test_fast_name_keeps_the_original_tool_exposure_and_trusted_resource_path(loader):
    fast = loader.get_skill("ppt-fast")
    assert fast.skill_path.parent.name == "pptx"  # Preserve exporter safety/path bindings.
    assert (fast.skill_path.parent / "scripts" / "html_to_editable_pptx.js").is_file()
    assert SKILL_TOOL_HINTS["ppt-fast"] == {"append_file", "query_jsonl", "report_execution_result"}
