import shutil

import pytest

from box_agent.plugins.standard_package import inspect_standard_plugin
from box_agent.skill_runtime import SkillRuntime
from box_agent.tools.skill_loader import SkillLoader
from scripts.generate_skills_manifest import (
    BUILTIN_SKILL_NAMES,
    SKILLS_DIR,
    _collect_skills,
)


EXPECTED_BUILTIN_SKILLS = {
    "browser-use": "browser-use/SKILL.md",
    "computer-use": "computer-use/SKILL.md",
    "office-gui-basics": "office-gui-basics/SKILL.md",
    "data-analysis-workflow": "data-analysis-workflow/SKILL.md",
    "data-dashboard": "data-dashboard/SKILL.md",
    "docx": "document-skills/docx/SKILL.md",
    "html-templates": "html-templates/SKILL.md",
    "mcp-config": "mcp-config/SKILL.md",
    "memory-guide": "memory-guide/SKILL.md",
    "pdf": "document-skills/pdf/SKILL.md",
    "pptx": "pptx/SKILL.md",
    "ppt-fast": "document-skills/pptx/SKILL.md",
    **{f"sn-ppt-{module}": f"presentation-suite/skills/sn-ppt-{module}/SKILL.md"
       for module in ("entry", "tools", "story", "standard", "dazzle", "doctor")},
    **{name: f"presentation-design/skills/{name}/SKILL.md" for name in
       ("sn-ppt-design-entry", "sn-ppt-design-story", "sn-ppt-design-tools", "sn-ppt-design-doctor", "sn-ppt-dsl")},
    "code-engineering": "code-engineering/SKILL.md",
    "visual-design": "visual-design/SKILL.md",
    "research-synthesis": "research-synthesis/SKILL.md",
    "recommend-connectors": "recommend-connectors/SKILL.md",
    "roadmap": "roadmap/SKILL.md",
    "scheduled-task": "scheduled-task/SKILL.md",
}


def test_builtin_manifest_contains_exactly_the_core_skill_allowlist():
    entries = dict(_collect_skills())

    assert set(BUILTIN_SKILL_NAMES) == set(EXPECTED_BUILTIN_SKILLS)
    assert entries == EXPECTED_BUILTIN_SKILLS

    loader = SkillLoader(SKILLS_DIR)
    loader.discover_skills()
    assert set(loader.list_skills()) == set(EXPECTED_BUILTIN_SKILLS)


def test_builtin_memory_guide_shows_core_memory_append_and_forget_workflows():
    loader = SkillLoader(SKILLS_DIR)
    loader.discover_skills()
    skill = loader.get_skill("memory-guide")
    assert skill is not None
    assert skill.source == "builtin"
    assert skill.description.startswith("指导助手")
    assert skill.content.startswith("# 记忆指南")
    for query in ("请记住我的偏好", "remember my preference"):
        assert "memory-guide" in {item.name for item in loader.filter_by_query(query)}
    assert 'memory_write(content=' not in skill.content
    example = skill.content.split('```python\n', 1)[1].split('```', 1)[0].splitlines()
    assert len(example) == 3
    assert example[0] == example[2] == 'memory_read(path="memory.md")'
    assert example[1].startswith('memory_edit(path="memory.md", old_text="", new_text="<mem>')
    assert example[1].endswith('</mem>")')

    _, heading, forget = skill.content.partition("## 用户要求忘记某条记忆")
    assert heading
    example = forget.split('```python\n', 1)[1].split('```', 1)[0].splitlines()
    assert len(example) == 3
    assert example[0] == example[2] == 'memory_read(path="user.md")'
    assert example[1].startswith('memory_edit(path="user.md", old_text="<mem>')
    assert example[1].endswith('</mem>", new_text="")')


@pytest.mark.parametrize(
    ("skill_name", "relative_path"),
    [
        ("artifacts-builder", "artifacts-builder/SKILL.md"),
        ("dynamic-motion-design", "dynamic-motion-design/SKILL.md"),
        ("midu-writing", "midu-writing/SKILL.md"),
        ("raccoon-poster-media", "raccoon-poster-media/SKILL.md"),
        ("raccoon-plugin-dev", "raccoon-plugin-dev/SKILL.md"),
        ("dev-code-init", "superpowers/dev-code-init/SKILL.md"),
        ("zhihu", "zhihu/SKILL.md"),
        ("viral-topic", "viral-topic/SKILL.md"),
    ],
)
def test_market_skills_stay_packaged_but_out_of_builtin_manifest(
    skill_name, relative_path
):
    assert (SKILLS_DIR / relative_path).is_file()
    assert skill_name not in dict(_collect_skills())


def test_plugin_tutorial_installs_as_one_skill_and_produces_a_valid_example(tmp_path):
    name = "raccoon-plugin-dev"
    root = tmp_path / "skills"
    installed = root / name
    shutil.copytree(SKILLS_DIR / name, installed)
    loader = SkillLoader(sources=[(root, "user")])
    loader.discover_skills()
    # A nested SKILL.md in the template would register an extra user skill.
    assert loader.list_skills(include_disabled=True) == [name]
    runtime = SkillRuntime(loader)
    runtime.select((name,))
    ((selected, body),) = runtime.materialize_selected_messages([])
    assert selected == name
    assert "教学模式" in body

    example = "sample-session-stats"
    project = tmp_path / example
    shutil.copytree(installed / "assets" / example, project)
    template = project / "skills" / example / "SKILL.template.md"
    template.rename(template.with_name("SKILL.md"))
    plan = inspect_standard_plugin(project)
    assert plan["id"] == example
    assert [skill["name"] for skill in plan["skills"]] == [example]
    assert plan["slots"][0]["skill"] == example


def test_dev_code_init_remains_loadable_as_a_user_skill_source():
    entries = dict(_collect_skills())
    assert "dev-code-init" not in entries

    builtin_loader = SkillLoader(SKILLS_DIR)
    builtin_loader.discover_skills()
    assert builtin_loader.get_skill("dev-code-init") is None

    loader = SkillLoader(
        sources=[(SKILLS_DIR / "superpowers" / "dev-code-init", "user")]
    )
    loader.discover_skills()

    matches = loader.filter_by_query("/init")
    assert matches[0].name == "dev-code-init"
    skill = loader.get_skill("dev-code-init")
    assert skill is not None
    assert skill.source == "user"
    assert "Create or update" in skill.description
    assert "root `AGENTS.md`" in skill.content


def test_roadmap_is_a_top_level_builtin_skill():
    entries = dict(_collect_skills())

    assert entries["roadmap"] == "roadmap/SKILL.md"
