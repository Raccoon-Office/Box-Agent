"""Regression coverage for the research-synthesis skill."""

from __future__ import annotations

import json
import re
from pathlib import Path

import yaml

from box_agent.tools.skill_loader import SkillLoader

from tests.skill_bundles import requires_bundle

pytestmark = requires_bundle("research-synthesis")


SKILL_ROOT = (
    Path(__file__).resolve().parents[1]
    / "box_agent"
    / "skills"
    / "research-synthesis"
)


def test_research_instructions_use_shared_web_access_routing() -> None:
    skill = (SKILL_ROOT / "SKILL.md").read_text(encoding="utf-8")

    assert "shared **Web Access Routing**" in skill
    assert "does not define another channel priority" in " ".join(skill.split())
    assert "Navigation metadata alone is not a failed body read" in skill
    assert "`browser_repl_js` in managed mode" in skill
    assert "`await tab.goto(url)` followed by `await tab.getState()`" in skill
    assert "child-owned contexts" in skill


def test_research_instructions_use_conversation_selected_absolute_directory() -> None:
    skill = (SKILL_ROOT / "SKILL.md").read_text(encoding="utf-8")

    assert "Resolve one absolute `{output_dir}` from the current conversation" in skill
    assert "`{output_dir}/research/{topic}_final.md`" in skill
    assert "session cwd or workspace" in skill
    assert "Do not infer an output root from environment variables" in skill
    assert "model-created task directory" in skill
    assert '--research-dir "{workspace}/research"' not in skill


def test_loaded_research_outputs_use_the_selected_task_directory(
    tmp_path: Path,
) -> None:
    skill = SkillLoader(SKILL_ROOT).load_skill(SKILL_ROOT / "SKILL.md")
    assert skill is not None and not skill.broken
    prompt = skill.to_prompt()
    for target in re.findall(r"\]\(`([^`]+)`\)", prompt):
        assert Path(target).is_file()
    output_dir = tmp_path / "chosen-deck"

    def render_path(template: str) -> Path:
        for key, value in {
            "output_dir": str(output_dir), "topic": "topic", "NN": "01"
        }.items():
            template = template.replace("{" + key + "}", value)
            template = template.replace("[" + key + "]", value)
        path = Path(template)
        assert path.is_absolute(), template
        return path

    research = output_dir / "research"
    plan = re.search(r"`(\{output_dir\}/research/research_plan_\{topic\}\.md)`", prompt)
    report = re.search(r"`(\{output_dir\}/research/\{topic\}_final\.md)`", prompt)
    assert plan is not None and report is not None
    assert render_path(plan.group(1)) == research / "research_plan_topic.md"
    assert render_path(report.group(1)) == research / "topic_final.md"


def test_documented_child_task_uses_two_parameters() -> None:
    skill = (SKILL_ROOT / "SKILL.md").read_text(encoding="utf-8")
    example = re.search(r"```json\n(.*?)\n```", skill, re.DOTALL)
    assert example is not None
    arguments = json.loads(example.group(1))
    from box_agent.tools.sub_agent_tool import SubAgentTool
    tool = SubAgentTool(llm=None, parent_tools={})
    assert tool.prepare_arguments(arguments)[1] is None
    assert "research/child-01/findings.md" in arguments["task"]


def test_research_synthesis_metadata_and_conflict_boundary() -> None:
    skill_text = (SKILL_ROOT / "SKILL.md").read_text(encoding="utf-8")
    frontmatter = yaml.safe_load(skill_text.split("---", 2)[1])
    openai_meta = yaml.safe_load(
        (SKILL_ROOT / "agents" / "openai.yaml").read_text(encoding="utf-8")
    )

    assert "file-analysis" in frontmatter["keywords"]
    assert "preserve the user's claim, state the conflict explicitly" in skill_text
    assert (
        openai_meta["interface"]["short_description"]
        == frontmatter["metadata"]["short-description"]
    )
    assert not (SKILL_ROOT / "scripts").exists()
    assert not (SKILL_ROOT / "tests").exists()
