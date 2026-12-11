"""Ticket 01: the Agent's observable catalog after a target withdraws a package."""
import json
from pathlib import Path

import pytest

from box_agent.tools.skill_loader import SkillLoader


def skill(path: Path, name: str, *, marker: bool = False) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    file = path / 'SKILL.md'
    inactive = 'x-raccoon-standard-plugin-inactive: true\n' if marker else ''
    file.write_text(f'---\nname: {name}\ndescription: Test resource\n{inactive}---\n', encoding='utf-8')
    return file


def test_withdrawn_cloud_skill_disappears_without_masking_another_source(tmp_path):
    user = tmp_path / 'user'
    active = user / 'cloud' / 'raccoon-plugin-0a53b4b0-0275-41d0-801d-30a04128068f'
    # The gateway copies the entire package; SKILL.md is not a direct child of the activation.
    entry = active / 'skills' / 'my-echo'
    file = skill(entry, 'my-echo')
    builtin = tmp_path / 'builtin'
    other = skill(builtin / 'other', 'other')
    ordinary = skill(user / 'ordinary', 'ordinary', marker=True)
    (active / 'saved.txt').write_text('keep', encoding='utf-8')
    loader = SkillLoader(sources=[(user, 'user'), (builtin, 'builtin')],
                         skill_settings_path=tmp_path / 'settings.json')
    loader.discover_skills()
    assert loader.get_skill('my-echo').skill_path == file
    skill(entry, 'my-echo', marker=True)
    retired = user / 'cloud' / 'raccoon-plugin-6c048eea-09b6-43bb-95f2-48ba5bddcef7'
    skill(retired / 'skills' / 'other', 'other', marker=True)
    loader.maybe_reload()
    assert loader.get_skill('my-echo', include_disabled=True) is None
    assert loader.get_skill('other').skill_path == other
    assert loader.get_skill('ordinary').skill_path == ordinary
    assert (active / 'saved.txt').read_text(encoding='utf-8') == 'keep'


@pytest.mark.asyncio
async def test_lifecycle_probe_reports_only_selected_claims_and_protects_hidden_metadata(tmp_path, monkeypatch):
    from box_agent.acp import BoxACPAgent
    from box_agent.config import AgentConfig, Config, LLMConfig, ToolsConfig
    from tests.test_acp import DummyConn, DoneLLM

    monkeypatch.setenv('BOX_AGENT_HOME', str(tmp_path / 'home'))
    user, connector = tmp_path / 'user', tmp_path / 'connector'
    activation = user / 'cloud' / 'raccoon-plugin-0a53b4b0-0275-41d0-801d-30a04128068f'
    echo = skill(activation / 'skills' / 'standard-echo', 'standard-echo')
    skill(user / 'disabled', 'disabled-skill')
    skill(user / 'other', 'not-requested')
    skill(connector / 'private', 'connector-method')
    settings = tmp_path / 'settings.json'
    settings.write_text(json.dumps({'disabledSkillNames': ['disabled-skill']}), encoding='utf-8')
    loader = SkillLoader(sources=[(user, 'user'), (connector, 'connector')], skill_settings_path=settings)
    loader.discover_skills()
    config = Config(llm=LLMConfig(api_key='test'), agent=AgentConfig(workspace_dir=str(tmp_path / 'home' / 'workspaces')),
                    tools=ToolsConfig(enable_skills=True, enable_mcp=True))
    agent = BoxACPAgent(DummyConn(), config, DoneLLM(), [], 'system', skill_loader=loader)
    probe = {'standardPluginLifecycle': 1, 'names': ['standard-echo', 'disabled-skill', 'Connector-Method', 'absent']}
    before = await agent.ext_method('list_skills', probe)
    assert before['standardPluginLifecycle'] == 1
    rows = {s['name']: s for s in before['skills']}
    assert set(rows) == {'standard-echo', 'disabled-skill', 'Connector-Method'}
    assert rows['standard-echo']['path'] == str(echo)
    for name in ['disabled-skill', 'Connector-Method']:
        assert rows[name] == {'name': name, 'source': 'reserved', 'disabled': True}
    skill(echo.parent, 'standard-echo', marker=True)
    assert 'standard-echo' not in {s['name'] for s in (await agent.ext_method('list_skills', probe))['skills']}
    legacy = await agent.ext_method('list_skills', {})
    assert 'standardPluginLifecycle' not in legacy
    assert [s['name'] for s in legacy['skills']] == ['not-requested']
