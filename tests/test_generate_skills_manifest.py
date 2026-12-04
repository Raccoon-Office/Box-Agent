import pytest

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
    "research-synthesis": "research-synthesis/SKILL.md",
    "roadmap": "roadmap/SKILL.md",
    "scheduled-task": "scheduled-task/SKILL.md",
    "xlsx": "document-skills/xlsx/SKILL.md",
    "zhihu": "zhihu/SKILL.md",
}


def test_builtin_manifest_contains_exactly_the_core_skill_allowlist(tmp_path, monkeypatch):
    entries = dict(_collect_skills())

    assert set(BUILTIN_SKILL_NAMES) == set(EXPECTED_BUILTIN_SKILLS)
    assert entries == EXPECTED_BUILTIN_SKILLS

    cli_home = tmp_path / "zhihu-cli"
    cli_home.mkdir()
    monkeypatch.setattr("box_agent.tools.skill_loader.sys.platform", "darwin")
    monkeypatch.setenv("ZHIHU_CLI_HOME", str(cli_home))
    loader = SkillLoader(SKILLS_DIR)
    loader.discover_skills()
    assert set(loader.list_skills()) == set(EXPECTED_BUILTIN_SKILLS)


def test_builtin_document_catalog_uses_neutral_assistant_descriptions():
    loader = SkillLoader(SKILLS_DIR)
    loader.discover_skills()
    for name in ("docx", "pdf", "xlsx"):
        skill = loader.get_skill(name)
        assert skill is not None
        assert "Claude" not in skill.description
        assert "Use this skill to" in skill.description
    assert "When Claude needs to" not in loader.get_skills_metadata_prompt()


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
        ("midu-writing", "midu-writing/SKILL.md"),
        ("dev-code-init", "superpowers/dev-code-init/SKILL.md"),
        ("viral-topic", "viral-topic/SKILL.md"),
    ],
)
def test_market_skills_stay_packaged_but_out_of_builtin_manifest(
    skill_name, relative_path
):
    assert (SKILLS_DIR / relative_path).is_file()
    assert skill_name not in dict(_collect_skills())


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
