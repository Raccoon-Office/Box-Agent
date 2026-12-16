"""Ticket 01: the Agent's observable catalog after a target withdraws a package."""
import asyncio
import json
import threading
from pathlib import Path

import pytest

from box_agent.tools.skill_loader import SkillLoader


ACTIVATION = '0a53b4b0-0275-41d0-801d-30a04128068f'
OTHER_ACTIVATION = '6c048eea-09b6-43bb-95f2-48ba5bddcef7'


def skill(path: Path, name: str, *, inactive: bool = False, activation: str | None = None) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    file = path / 'SKILL.md'
    flag = 'x-raccoon-standard-plugin-inactive: true\n' if inactive else ''
    suffix = f'\n<!-- raccoon-standard-plugin:{activation} -->\n' if activation else ''
    file.write_bytes(f'---\nname: {name}\ndescription: Test resource\n{flag}---\n{suffix}'.encode())
    return file


def test_cloud_catalog_requires_current_activation_only_for_standard_user_entries(tmp_path, monkeypatch):
    user, plugin = tmp_path / 'user', tmp_path / 'plugin'
    active = user / 'cloud' / f'raccoon-plugin-{ACTIVATION}'
    skill(active / 'skills/echo', 'echo', activation=ACTIVATION)
    skill(active / 'examples/sample', 'sample')
    skill(active / 'skills/stale', 'stale', activation=OTHER_ACTIVATION)
    embedded = skill(active / 'skills/embedded', 'embedded', activation=ACTIVATION)
    embedded.write_bytes(embedded.read_bytes() + b'more')
    skill(active / 'skills/retired', 'retired', inactive=True, activation=ACTIVATION)
    (active / 'examples/unreadable/SKILL.md').mkdir(parents=True)
    # Older package formats can select a custom, nested skills directory.
    older = user / 'cloud' / f'raccoon-plugin-{OTHER_ACTIVATION}'
    skill(older / 'methods/group/custom', 'custom', activation=OTHER_ACTIVATION)
    skill(user / 'cloud/raccoon-plugin-legacy/examples/personal', 'personal')
    skill(plugin / 'cloud' / active.name / 'legacy', 'legacy')
    loader = SkillLoader(sources=[(user, 'user'), (plugin, 'plugin')], skill_settings_path=tmp_path / 'settings.json')

    monkeypatch.delenv('BOX_AGENT_STANDARD_PLUGINS_ENABLED', raising=False)
    loader.discover_skills()
    assert set(loader.list_skills(include_disabled=True)) == {'personal', 'legacy'}
    monkeypatch.setenv('BOX_AGENT_STANDARD_PLUGINS_ENABLED', '1')
    loader.discover_skills()
    assert set(loader.list_skills(include_disabled=True)) == {'personal', 'legacy', 'echo', 'custom'}


def test_withdrawn_cloud_skill_disappears_without_masking_another_source(tmp_path, monkeypatch):
    monkeypatch.setenv('BOX_AGENT_STANDARD_PLUGINS_ENABLED', '1')
    user = tmp_path / 'user'
    active = user / 'cloud' / f'raccoon-plugin-{ACTIVATION}'
    # The gateway copies the entire package; SKILL.md is not a direct child of the activation.
    entry = active / 'skills' / 'my-echo'
    file = skill(entry, 'my-echo', activation=ACTIVATION)
    builtin = tmp_path / 'builtin'
    other = skill(builtin / 'other', 'other')
    ordinary = skill(user / 'ordinary', 'ordinary', inactive=True)
    (active / 'saved.txt').write_text('keep', encoding='utf-8')
    loader = SkillLoader(sources=[(user, 'user'), (builtin, 'builtin')],
                         skill_settings_path=tmp_path / 'settings.json')
    loader.discover_skills()
    assert loader.get_skill('my-echo').skill_path == file
    skill(entry, 'my-echo', inactive=True)
    retired = user / 'cloud' / f'raccoon-plugin-{OTHER_ACTIVATION}'
    skill(retired / 'skills' / 'other', 'other', inactive=True)
    loader.maybe_reload()
    assert loader.get_skill('my-echo', include_disabled=True) is None
    assert loader.get_skill('other').skill_path == other
    assert loader.get_skill('ordinary').skill_path == ordinary
    assert (active / 'saved.txt').read_text(encoding='utf-8') == 'keep'


def lifecycle_agent(tmp_path, monkeypatch, loader, skill_task=None):
    from box_agent.acp import BoxACPAgent
    from box_agent.config import AgentConfig, Config, LLMConfig, ToolsConfig
    from tests.test_acp import DummyConn, DoneLLM

    monkeypatch.setenv('BOX_AGENT_HOME', str(tmp_path / 'home'))
    monkeypatch.setenv('BOX_AGENT_STANDARD_PLUGINS_ENABLED', '1')
    config = Config(llm=LLMConfig(api_key='test'), agent=AgentConfig(workspace_dir=str(tmp_path / 'home' / 'workspaces')),
                    tools=ToolsConfig(enable_skills=True, enable_mcp=True))
    return BoxACPAgent(DummyConn(), config, DoneLLM(), [], 'system', skill_loader=loader, skill_task=skill_task)


async def test_cancelled_lifecycle_probe_leaves_shared_discovery_pending(tmp_path, monkeypatch):
    loader = SkillLoader(sources=[])
    ready = asyncio.Event()
    discovery = asyncio.create_task(ready.wait())
    agent = lifecycle_agent(tmp_path, monkeypatch, loader, discovery)
    probe = {'standardPluginLifecycle': 1, 'names': ['missing']}
    first, peer = [asyncio.create_task(agent.ext_method('list_skills', probe)) for _ in range(2)]
    try:
        await asyncio.sleep(0)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        from acp import RequestError

        loader.validation_timeout_seconds = 0.05
        with pytest.raises(RequestError) as timeout:
            await agent.ext_method('list_skills', probe)
        assert timeout.value.data['code'] == 'SKILL_VALIDATION_TIMEOUT'
        loader.validation_timeout_seconds = 1
        assert not discovery.done() and not agent._skills_loaded
        assert not peer.done()
    finally:
        ready.set()
        await asyncio.gather(peer, discovery, return_exceptions=True)
    assert peer.result() == {'standardPluginLifecycle': 1, 'skills': []}
    assert agent._skills_loaded


async def test_overlapping_lifecycle_probes_share_refresh_but_not_old_claims(tmp_path, monkeypatch):
    user = tmp_path / 'user'
    loader = SkillLoader(sources=[(user, 'user')], skill_settings_path=tmp_path / 'settings.json')
    agent = lifecycle_agent(tmp_path, monkeypatch, loader)
    entered, release = asyncio.Event(), threading.Event()
    loop = asyncio.get_running_loop()
    reload = loader._maybe_reload
    calls = 0

    def stalled_reload():
        nonlocal calls
        calls += 1
        result = reload()
        if calls == 1:
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(5)
        return result

    monkeypatch.setattr(loader, '_maybe_reload', stalled_reload)

    def probe(name):
        return asyncio.create_task(agent.ext_method('list_skills', {'standardPluginLifecycle': 1, 'names': [name]}))

    first = probe('new-skill')
    try:
        await asyncio.wait_for(entered.wait(), 2)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        skill(user / 'new-skill', 'new-skill')
        peers = [probe(name) for name in ['new-skill', 'absent'] * 4]
        await asyncio.sleep(0)
    finally:
        release.set()
    results = await asyncio.wait_for(asyncio.gather(*peers), 3)
    assert [[row['name'] for row in r['skills']] for r in results] == [['new-skill'], []] * 4
    assert calls == 2  # one older snapshot, one shared refresh after the edit


@pytest.mark.asyncio
async def test_lifecycle_probe_reports_only_selected_claims_and_protects_hidden_metadata(tmp_path, monkeypatch):
    user, connector = tmp_path / 'user', tmp_path / 'connector'
    activation = user / 'cloud' / f'raccoon-plugin-{ACTIVATION}'
    echo = skill(activation / 'skills' / 'standard-echo', 'standard-echo', activation=ACTIVATION)
    skill(user / 'disabled', 'disabled-skill')
    skill(user / 'other', 'not-requested')
    skill(connector / 'private', 'connector-method')
    settings = tmp_path / 'settings.json'
    settings.write_text(json.dumps({'disabledSkillNames': ['disabled-skill']}), encoding='utf-8')
    loader = SkillLoader(sources=[(user, 'user'), (connector, 'connector')], skill_settings_path=settings)
    agent = lifecycle_agent(tmp_path, monkeypatch, loader)
    loader.discover_skills()
    probe = {'standardPluginLifecycle': 1, 'names': ['standard-echo', 'disabled-skill', 'Connector-Method', 'absent']}
    with monkeypatch.context() as disabled:
        disabled.delenv('BOX_AGENT_STANDARD_PLUGINS_ENABLED')
        assert await agent.ext_method('list_skills', probe) == {'skills': []}
    before = await agent.ext_method('list_skills', probe)
    assert before['standardPluginLifecycle'] == 1
    rows = {s['name']: s for s in before['skills']}
    assert set(rows) == {'standard-echo', 'disabled-skill', 'Connector-Method'}
    assert rows['standard-echo']['path'] == str(echo)
    for name in ['disabled-skill', 'Connector-Method']:
        assert rows[name] == {'name': name, 'source': 'reserved', 'disabled': True}
    skill(echo.parent, 'standard-echo', inactive=True)
    assert 'standard-echo' not in {s['name'] for s in (await agent.ext_method('list_skills', probe))['skills']}
    legacy = await agent.ext_method('list_skills', {})
    assert 'standardPluginLifecycle' not in legacy
    assert [s['name'] for s in legacy['skills']] == ['not-requested']
