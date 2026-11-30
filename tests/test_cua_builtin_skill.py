from pathlib import Path

import pytest

from box_agent.tools.skill_loader import SkillLoader
from box_agent.tools.skill_preload import build_auto_loaded_skills_prompt, turn_preload_skill_names


@pytest.mark.parametrize('skill_name,prompt', [
    ('mac-cua', '通过 Driver 打开 Word 文档'),
    ('office-gui-basics', '在 Word 中修改标题并另存为副本'),
    ('office-gui-basics', '在 Excel 中选择单元格范围并设置百分比格式'),
])
def test_explicit_cua_skill_is_discoverable_and_loads_from_builtin_manifest(skill_name, prompt):
    root = Path(__file__).resolve().parents[1] / 'box_agent' / 'skills'
    loader = SkillLoader(sources=[(root, 'builtin')])
    loader.discover_skills()
    names = turn_preload_skill_names((), None, prompt,
                                     selected_skill_names=(skill_name,))
    loaded = build_auto_loaded_skills_prompt(loader, 'base system', names)
    assert loaded.loaded_names == (skill_name,)
    skill = loader.get_skill(skill_name)
    assert skill is not None
    assert skill.content
    assert skill.content in loaded.system_prompt


def test_docx_readback_guidance_routes_tracked_changes_to_pandoc():
    """python-docx skips w:ins / w:delText, so every place that tells the model
    to read a .docx back with it must also route tracked changes to pandoc."""
    from box_agent.tools.setup import build_sandbox_info_prompt

    root = Path(__file__).resolve().parents[1] / 'box_agent' / 'skills'
    loader = SkillLoader(sources=[(root, 'builtin')])
    loader.discover_skills()
    gui = loader.get_skill('office-gui-basics')
    assert gui is not None
    for text in (gui.content, build_sandbox_info_prompt()):
        assert 'python-docx' in text
        assert 'pandoc --track-changes=all' in text
        assert 'w:ins' in text and '修订未核对' in text
