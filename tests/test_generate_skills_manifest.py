import json

from box_agent.tools.skill_loader import SkillLoader
from scripts.generate_skills_manifest import (
    BUILTIN_SKILL_NAMES,
    SKILLS_DIR,
    _collect_skills,
)


EXPECTED_BUILTIN_SKILLS = {
    "canvas-design": "canvas-design/SKILL.md",
    "code-engineering": "code-engineering/SKILL.md",
    "data-analysis-workflow": "data-analysis-workflow/SKILL.md",
    "data-dashboard": "data-dashboard/SKILL.md",
    "docx": "document-skills/docx/SKILL.md",
    "html-templates": "html-templates/SKILL.md",
    "memory-guide": "memory-guide/SKILL.md",
    "pdf": "document-skills/pdf/SKILL.md",
    "ppt-fast": "document-skills/pptx/SKILL.md",
    "visual-design": "visual-design/SKILL.md",
}


def test_builtin_manifest_contains_exactly_the_core_skill_allowlist():
    entries = dict(_collect_skills())

    assert set(BUILTIN_SKILL_NAMES) == set(EXPECTED_BUILTIN_SKILLS)
    assert entries == EXPECTED_BUILTIN_SKILLS

    loader = SkillLoader(SKILLS_DIR)
    loader.discover_skills()
    assert set(loader.list_skills()) == set(EXPECTED_BUILTIN_SKILLS)
    assert loader.get_skill("xlsx").declared_skill.name == "data-analysis-workflow"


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


def test_sh_bundle_only_contains_approved_skill_sources():
    paths = {p.relative_to(SKILLS_DIR).as_posix() for p in SKILLS_DIR.rglob("SKILL.md")}
    assert paths == set(EXPECTED_BUILTIN_SKILLS.values())
    manifest = json.loads((SKILLS_DIR / "_manifest.json").read_text(encoding="utf-8"))
    assert {item["name"]: item["path"] for item in manifest["skills"]} == EXPECTED_BUILTIN_SKILLS
