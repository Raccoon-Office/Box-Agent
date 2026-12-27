from pathlib import Path

import pytest

from box_agent.config import ToolLimitsConfig
from box_agent.core import _maybe_summarize
from box_agent.schema import FunctionCall, Message, StreamEvent, ToolCall
from box_agent.skill_runtime import SkillRuntime
from box_agent.tools.skill_loader import SkillLoader, SkillSelector
from box_agent.tools.skill_preload import (
    ACTIVE_SKILLS_HEADING,
    AUTO_LOADED_SKILLS_HEADING,
    build_active_skills_prompt,
    build_auto_loaded_skills_prompt,
    resolve_skill_preload_attributions,
    strip_active_skills,
    web_search_total_limit_for_active_skills,
)


@pytest.mark.parametrize(("query", "name"), [
    ("做一份 12 页新员工入职培训 PPT", "pptx"),
    ("帮我修改 Word 文档", "docx"),
    ("新建一个 Excel 表格", "data-analysis-workflow"),
    ("请分析这个 PDF", "pdf"),
    ("用浏览器打开网页", "browser-use"),
    ("生成未来三个月路线图，按团队分泳道", "roadmap"),
    ("Create a market research presentation", "research-synthesis"),
])
def test_matching_a_skill_recommends_metadata_without_selecting_it(query, name):
    root = Path(__file__).resolve().parents[1] / "box_agent" / "skills"
    loader = SkillLoader(sources=[(root, "builtin")])
    loader.discover_skills()
    runtime = SkillRuntime(loader)
    catalog = runtime.catalog_message(SkillSelector(loader), [], query, refresh=False)
    assert f'"name": "{name}"' in catalog.content
    assert loader.get_skill(name).content not in catalog.content
    assert not runtime.selected_names
    assert runtime.materialize_selected_messages([catalog]) == ()
    assert not runtime.turn_deliveries


def test_explicit_selection_is_independent_of_the_recommended_skills(tmp_path):
    for name in ("pptx", "custom-decks"):
        folder = tmp_path / name
        folder.mkdir()
        (folder / "SKILL.md").write_text(
            f"---\nname: {name}\ndescription: Create presentations\n---\n{name} instructions"
        )
    loader = SkillLoader(tmp_path)
    loader.discover_skills()
    runtime = SkillRuntime(loader)
    catalog = runtime.catalog_message(SkillSelector(loader), [], "Create a PPTX", refresh=False)
    assert '"name": "pptx"' in catalog.content
    runtime.select(("custom-decks",))
    ((name, message),) = runtime.materialize_selected_messages([catalog])
    assert name == "custom-decks" and "custom-decks instructions" in message
    assert "pptx instructions" not in message


def test_research_synthesis_expands_web_search_budget() -> None:
    assert web_search_total_limit_for_active_skills(
        ("research-synthesis",),
    ) == 150
    assert web_search_total_limit_for_active_skills(
        (),
        ("research-synthesis",),
    ) == 150
    assert web_search_total_limit_for_active_skills(
        ("research-synthesis",),
        tool_limits=ToolLimitsConfig(
            web_search={"deep_research_total_calls": 48}
        ),
    ) == 48
    assert web_search_total_limit_for_active_skills(("pptx",)) is None
    assert web_search_total_limit_for_active_skills(
        ("research-synthesis",),
        execution_profile="fast",
    ) is None
    assert web_search_total_limit_for_active_skills(
        (),
        ("research-synthesis",),
        execution_profile="fast",
    ) == 150


class SummaryLLM:
    async def generate_stream(self, **kwargs):
        assert kwargs["call_kind"] == "context_summary"
        yield StreamEvent(type="text", delta="<summary>Execution summary</summary>")
        yield StreamEvent(type="finish", finish_reason="stop")


def test_active_skills_render_once_at_system_prompt_tail() -> None:
    skill_prompt = "# Skill: pptx\n\nFollow the PPT workflow."

    rendered = build_active_skills_prompt("base system", {"pptx": skill_prompt})
    rendered_again = build_active_skills_prompt(rendered, {"pptx": skill_prompt})

    assert rendered_again == rendered
    assert rendered.count(ACTIVE_SKILLS_HEADING) == 1
    assert rendered.endswith(skill_prompt)
    assert strip_active_skills(rendered) == "base system"


def test_active_skills_replace_changed_content_by_name() -> None:
    first = build_active_skills_prompt(
        "base system",
        {"pptx": "# Skill: pptx\n\nOld instructions."},
    )
    updated = build_active_skills_prompt(
        first,
        {"pptx": "# Skill: pptx\n\nNew instructions."},
    )

    assert "Old instructions." not in updated
    assert updated.endswith("New instructions.")


def test_auto_loaded_skills_stay_before_existing_active_skills(tmp_path) -> None:
    skill_dir = tmp_path / "pptx"
    skill_dir.mkdir()
    skill_dir.joinpath("SKILL.md").write_text(
        "---\nname: pptx\ndescription: Build decks\n---\n\nAUTO_RULE",
        encoding="utf-8",
    )
    loader = SkillLoader(tmp_path)
    loader.discover_skills()
    active_prompts = {"manual": "# Skill: manual\n\nACTIVE_RULE"}
    active_system = build_active_skills_prompt("base system", active_prompts)

    auto_result = build_auto_loaded_skills_prompt(
        loader,
        active_system,
        ["pptx"],
    )
    final_prompt = build_active_skills_prompt(
        auto_result.system_prompt,
        active_prompts,
    )

    assert final_prompt.index(AUTO_LOADED_SKILLS_HEADING) < final_prompt.index(
        ACTIVE_SKILLS_HEADING
    )
    assert "AUTO_RULE" in final_prompt
    assert final_prompt.endswith("ACTIVE_RULE")


def test_empty_turn_preload_removes_previous_auto_loaded_block(tmp_path) -> None:
    skill_dir = tmp_path / "pptx"
    skill_dir.mkdir()
    skill_dir.joinpath("SKILL.md").write_text(
        "---\nname: pptx\ndescription: Build decks\n---\n\nPPT_RULE",
        encoding="utf-8",
    )
    loader = SkillLoader(tmp_path)
    loader.discover_skills()
    loaded = build_auto_loaded_skills_prompt(loader, "base system", ["pptx"])

    unloaded = build_auto_loaded_skills_prompt(loader, loaded.system_prompt, [])

    assert unloaded.loaded_names == ()
    assert unloaded.changed is True
    assert unloaded.system_prompt == "base system"
    assert AUTO_LOADED_SKILLS_HEADING not in unloaded.system_prompt
    assert "PPT_RULE" not in unloaded.system_prompt


def test_required_skill_is_attributed_as_non_billable_dependency(tmp_path) -> None:
    pptx_dir = tmp_path / "pptx"
    pptx_dir.mkdir()
    pptx_dir.joinpath("SKILL.md").write_text(
        "---\n"
        "name: pptx\n"
        "description: Build decks\n"
        "required_skills: [html-templates]\n"
        "---\n\nPPT_RULE",
        encoding="utf-8",
    )
    html_dir = tmp_path / "html-templates"
    html_dir.mkdir()
    html_dir.joinpath("SKILL.md").write_text(
        "---\nname: html-templates\ndescription: Choose a visual style\n---\n\nHTML_RULE",
        encoding="utf-8",
    )
    loader = SkillLoader(tmp_path)
    loader.discover_skills()

    attributions = resolve_skill_preload_attributions(loader, ["pptx"])

    assert [
        (item.skill_name, item.usage_role, item.dependency_of)
        for item in attributions
    ] == [
        ("pptx", "primary", None),
        ("html-templates", "dependency", "pptx"),
    ]


def test_explicit_skill_stays_primary_when_another_skill_requires_it(tmp_path) -> None:
    pptx_dir = tmp_path / "pptx"
    pptx_dir.mkdir()
    pptx_dir.joinpath("SKILL.md").write_text(
        "---\n"
        "name: pptx\n"
        "description: Build decks\n"
        "required_skills: [html-templates]\n"
        "---\n\nPPT_RULE",
        encoding="utf-8",
    )
    html_dir = tmp_path / "html-templates"
    html_dir.mkdir()
    html_dir.joinpath("SKILL.md").write_text(
        "---\nname: html-templates\ndescription: Choose a visual style\n---\n\nHTML_RULE",
        encoding="utf-8",
    )
    loader = SkillLoader(tmp_path)
    loader.discover_skills()

    attributions = resolve_skill_preload_attributions(
        loader,
        ["pptx", "html-templates"],
    )

    assert [(item.skill_name, item.usage_role) for item in attributions] == [
        ("pptx", "primary"),
        ("html-templates", "primary"),
    ]


@pytest.mark.asyncio
async def test_layer_two_summary_preserves_active_skills_in_system_prompt() -> None:
    active_system = build_active_skills_prompt(
        "base system",
        {"pptx": "# Skill: pptx\n\nMANDATORY_SKILL_RULE"},
    )
    messages = [
        Message(role="system", content=active_system),
        Message(role="user", content="build a deck"),
        Message(role="assistant", content="working", tool_calls=[
            ToolCall(id="tool-1", type="function", function=FunctionCall(name="bash", arguments={"command": "pwd"})),
        ]),
        Message(
            role="tool",
            name="bash",
            tool_call_id="tool-1",
            content="x" * 500,
        ),
    ]

    outcome = await _maybe_summarize(
        SummaryLLM(),
        messages,
        token_limit=2_000,
        force=True,
        api_total_tokens=0,
        skip_check=False,
    )

    assert outcome.mode == "summary"
    summarized = outcome.messages
    assert "MANDATORY_SKILL_RULE" in summarized[0].content
    assert summarized[0].content.endswith("MANDATORY_SKILL_RULE")
