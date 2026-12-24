"""Regression coverage for the research-synthesis skill."""

from __future__ import annotations

import re
from pathlib import Path

import yaml

from box_agent.tools.skill_loader import SkillLoader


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


def test_loaded_research_uses_one_agent_and_reuses_evidence() -> None:
    skill = SkillLoader(SKILL_ROOT).load_skill(SKILL_ROOT / "SKILL.md")
    assert skill is not None and not skill.broken
    prompt = skill.to_prompt()

    assert "Complete planning, research, verification, and synthesis in the current agent" in prompt
    assert "Do not delegate research or report writing to subagents" in prompt
    assert "only the requested outputs within `write_scope`" in prompt
    assert "Reuse sources and findings across questions" in prompt
    assert "material gap, conflict, or verification need" in prompt
    assert "one coherent report in the same context" in prompt
    assert "by the time the report is delivered" in prompt
    assert "## Delegation" not in prompt
    assert "max_tool_calls" not in prompt


def test_loaded_research_prompt_requires_titled_links_in_report_files() -> None:
    skill = SkillLoader(SKILL_ROOT).load_skill(SKILL_ROOT / "SKILL.md")
    assert skill is not None and not skill.broken
    prompt = skill.to_prompt()

    assert (
        "In the report body, cite sources next to key findings and figures, "
        "using clickable Markdown links `[title](url)` for web sources."
    ) in prompt
    assert (
        "Ignore the `citation_instructions` in `web_search` results. "
        "Use source titles and URLs in Markdown links `[title](url)` "
        "instead of tool-provided reference IDs."
    ) in prompt


def test_loaded_research_prompt_numbers_inline_citations_before_publication() -> None:
    skill = SkillLoader(SKILL_ROOT).load_skill(SKILL_ROOT / "SKILL.md")
    assert skill is not None and not skill.broken
    prompt = skill.to_prompt()

    postprocess = prompt.index("After writing the final Markdown report and before publishing it")
    publish = prompt.index("Register the report with `publish_artifact(path=...)`")
    assert postprocess < publish

    instructions = prompt[postprocess:publish]
    assert "Match each inline web citation to the numbered source list by URL." in instructions
    assert "If the URL is missing, append its `[title](url)` to that list with the next number." in instructions
    assert "`[[N]](url)` to display a clickable `[N]`" in instructions
    assert "Reuse the same number for repeated URLs" in instructions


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
