import json
import shutil
from pathlib import Path
from subprocess import CompletedProcess
import tarfile

import pytest

from scripts import build_runtime, dependency_image


def source_fixture(root):
    skills = root / 'box_agent/skills'
    for relative in dependency_image.NODE_SKILLS.values():
        directory = skills / relative
        directory.mkdir(parents=True, exist_ok=True)
        (directory / 'package-lock.json').write_text('{"lockfileVersion":3}')
        (directory / 'package.json').write_text('{}')
        (directory / 'SKILL.md').write_text('original skill')
        (directory / 'renderer.mjs').write_text('original renderer')
    design_config = skills / 'presentation-design/skills/sn-ppt-dsl/assets/fonts/fonts.conf'
    design_config.parent.mkdir(parents=True)
    design_config.write_text('fixture-config')
    (skills / '_manifest.json').write_text('{}')
    config = root / 'box_agent/config'
    config.mkdir()
    for name in build_runtime._RUNTIME_CONFIG_FILES:
        (config / name).write_text('bundled config')
    # Shared fonts are optional in a desktop build but part of the image contract.
    for name in (*build_runtime._RUNTIME_ASSET_FILES, 'fonts/catalog.json', 'fonts/NotoSansSC.ttf'):
        path = root / 'box_agent/assets' / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b'fixture-asset')
    manifest = root / 'image.json'
    manifest.write_text(json.dumps(dict(schemaVersion=1, kind='box-agent-dependency-image', version='test-1',
        systemRequirements={'architecture':'x86_64', 'pythonAbi':'cpython-310'},
        **dependency_image.source_requirements(root))))
    return manifest


def test_fast_only_build_requires_shared_fonts_but_no_other_renderers(tmp_path):
    project = tmp_path / 'source'
    manifest = source_fixture(project)
    for name in ('presentation-design', 'presentation-suite'):
        shutil.rmtree(project / 'box_agent/skills' / name)
    requirements = dependency_image.source_requirements(project)
    assert requirements['nodePackageLockSha256'] == {}
    assert set(requirements['fontTreeSha256']) == {'standard'}
    dependency_image.check_manifest(manifest, project)
    (project / 'box_agent/assets/fonts/NotoSansSC.ttf').write_bytes(b'changed')
    with pytest.raises(ValueError, match='fontTreeSha256'):
        dependency_image.check_manifest(manifest, project)


def test_image_runtime_omits_dependencies_but_preserves_skill_source(tmp_path, monkeypatch):
    project = tmp_path / 'source'
    manifest = source_fixture(project)
    contract = dependency_image.check_manifest(manifest, project)
    assert contract['manifestSha256'] == dependency_image.file_sha256(manifest)
    monkeypatch.setattr(build_runtime, 'install_ppt_design_dependencies', lambda *a: pytest.fail('must not run npm'))
    runtime = tmp_path / 'runtime'
    runtime.mkdir()
    build_runtime.assemble_runtime_resources(project, runtime, 'linux', 'x64', dependency_image=True)
    assert not (runtime / 'skills/presentation-design/skills/sn-ppt-dsl/assets/fonts').exists()
    assert (project / 'box_agent/assets/fonts/NotoSansSC.ttf').is_file()
    for relative in dependency_image.NODE_SKILLS.values():
        assert (runtime / 'skills' / relative / 'renderer.mjs').read_text() == 'original renderer'
        assert (runtime / 'skills' / relative / 'package-lock.json').is_file()
    assert (runtime / 'skills/_manifest.json').exists()
    assert not (runtime / 'assets/fonts').exists()
    for name in build_runtime._RUNTIME_ASSET_FILES:
        if not name.startswith('fonts/'):
            assert (runtime / 'assets' / name).read_bytes() == b'fixture-asset'


@pytest.mark.parametrize('change', ['lock', 'font', 'design_config', 'abi', 'kind'])
def test_image_runtime_rejects_a_mismatched_image_before_build(tmp_path, monkeypatch, change):
    project = tmp_path / 'source'
    manifest = source_fixture(project)
    if change == 'lock':
        (project / 'box_agent/skills' / dependency_image.NODE_SKILLS['design'] / 'package-lock.json').write_text('changed')
    elif change == 'font':
        (project / 'box_agent/assets/fonts/NotoSansSC.ttf').write_bytes(b'changed')
    elif change == 'design_config':
        (project / 'box_agent/skills/presentation-design/skills/sn-ppt-dsl/assets/fonts/fonts.conf').write_text('changed')
    else:
        data = json.loads(manifest.read_text())
        if change == 'abi': data['systemRequirements']['pythonAbi'] = 'cpython-312'
        else: data['kind'] = 'unknown'
        manifest.write_text(json.dumps(data))
    monkeypatch.setattr(build_runtime, 'PROJECT_ROOT', project)
    monkeypatch.setattr(build_runtime, 'require_supported_build_process', lambda *a: pytest.fail('build must not start'))
    with pytest.raises(ValueError):
        build_runtime.build_runtime('test', tmp_path / 'output', target='linux-x64', dependency_image_manifest=manifest)


def test_image_runtime_cannot_be_built_for_desktop_platform(tmp_path):
    with pytest.raises(ValueError, match='linux-x64'):
        build_runtime.build_runtime('test', tmp_path, target='darwin-arm64', dependency_image_manifest=tmp_path / 'missing')


def test_default_resource_copy_still_includes_fonts(tmp_path):
    project = tmp_path / 'source'
    source_fixture(project)
    runtime = tmp_path / 'runtime'
    runtime.mkdir()
    build_runtime.copy_runtime_resources(project, runtime)
    assert (runtime / 'assets/fonts/NotoSansSC.ttf').read_bytes() == b'fixture-asset'
    assert (runtime / 'skills/presentation-design/skills/sn-ppt-dsl/assets/fonts/fonts.conf').is_file()


def test_image_archive_records_contract_and_keeps_frozen_dependencies(tmp_path, monkeypatch):
    project = tmp_path / 'source'
    manifest = source_fixture(project)

    def frozen_output(command, **kwargs):
        assert command[1:3] == ['-m', 'PyInstaller']
        output = Path(command[command.index('--distpath') + 1]) / 'box-agent-acp'
        (output / '_internal').mkdir(parents=True)
        (output / 'box-agent-acp').write_bytes(b'frozen entry fixture')
        (output / '_internal/libpython.so').write_bytes(b'frozen dependency fixture')
        return CompletedProcess(command, 0)

    monkeypatch.setattr(build_runtime, 'PROJECT_ROOT', project)
    monkeypatch.setattr(build_runtime, 'require_supported_build_process', lambda *args: None)
    monkeypatch.setattr(build_runtime, 'verify_entry_binary_arch', lambda *args, **kwargs: None)
    monkeypatch.setattr(build_runtime.subprocess, 'run', frozen_output)
    archive = build_runtime.build_runtime('fixture', tmp_path / 'output', target='linux-x64',
                                          dependency_image_manifest=manifest)
    with tarfile.open(archive) as stream:
        data = json.load(stream.extractfile('box-agent-runtime/manifest.json'))
        assert data['dependency_image'] == dependency_image.check_manifest(manifest, project)
        assert 'box-agent-runtime/bin/_internal/libpython.so' in stream.getnames()
        assert not any('/node_modules' in n or '/fonts/' in n for n in stream.getnames())
        assert all(not m.issym() for m in stream.getmembers())
