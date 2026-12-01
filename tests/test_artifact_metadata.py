import hashlib
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from box_agent.artifact_publication import metadata_path, read_metadata, write_metadata


def test_new_metadata_is_internal_and_legacy_metadata_remains_readable(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    output = tmp_path / 'report.html'
    output.write_text('report')
    legacy = tmp_path / '.report.html.artifact.json'
    legacy.write_text(json.dumps({'type': 'artifact', 'description': 'old', 'retain_for_chat': True}))
    assert read_metadata(legacy)['description'] == 'old'
    write_metadata(output, {'type': 'artifact', 'description': 'new'})
    expected = tmp_path / '.box-agent/artifact-metadata/files' / (hashlib.sha256(str(output.resolve()).encode()).hexdigest() + '.json')
    assert metadata_path(output) == expected
    assert json.loads(expected.read_text()) == {'path': str(output), 'metadata': {'type': 'artifact', 'description': 'new', 'retain_for_chat': True}}
    assert json.loads(legacy.read_text())['description'] == 'old'


def test_parallel_writes_keep_same_named_files_independent(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / '.git').mkdir()
    paths = [tmp_path / str(index) / 'image.png' for index in range(20)]
    for path in paths:
        path.parent.mkdir()
        path.write_bytes(b'image')
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(lambda path: write_metadata(path, {'type': 'artifact', 'description': path.parent.name}), paths))
    assert [read_metadata(metadata_path(path))['description'] for path in paths] == [str(index) for index in range(20)]
    assert not list(tmp_path.rglob('.*.artifact.json'))


@pytest.mark.parametrize('redirect', ['.box-agent', '.box-agent/artifact-metadata', '.box-agent/artifact-metadata/files'])
def test_storage_symlink_is_rejected_without_writes_outside_workspace(tmp_path, monkeypatch, redirect):
    monkeypatch.chdir(tmp_path)
    outside = tmp_path / 'outside'
    outside.mkdir()
    redirected = tmp_path / redirect
    redirected.parent.mkdir(parents=True, exist_ok=True)
    redirected.symlink_to(outside, target_is_directory=True)
    with pytest.raises(OSError):
        write_metadata(tmp_path / 'image.png', {'type': 'artifact'})
    assert list(outside.iterdir()) == []


def test_metadata_is_ignored_in_nested_git_workspace_without_gitignore(tmp_path):
    import subprocess
    root = tmp_path / 'repo'
    root.mkdir()
    subprocess.run(['git', 'init', '-q', str(root)], check=True)
    workspace = root / 'nested'
    workspace.mkdir()
    output = workspace / 'report.txt'
    output.write_text('report')
    from box_agent.artifact_metadata import write_metadata as write
    exclude = root / '.git/info/exclude'
    exclude.write_text('# preserve user exclusions\ncustom')
    write(output, {'type': 'artifact'}, workspace)
    assert exclude.read_text().startswith('# preserve user exclusions\ncustom\n')
    assert not (root / '.gitignore').exists()
    result = subprocess.run(['git', '-C', str(root), 'status', '--short', '--untracked-files=all'], capture_output=True, text=True, check=True)
    assert '.box-agent' not in result.stdout
    assert 'nested/report.txt' in result.stdout


@pytest.mark.asyncio
async def test_bash_propagates_own_workspace_without_global_environment_change(tmp_path):
    import os
    import json
    import sys
    import shlex
    from box_agent.tools.bash_tool import BashTool
    original = os.environ.get('BOX_AGENT_WORKSPACE_DIR')
    tool = BashTool(workspace_dir=str(tmp_path), runtime_env={'BOX_AGENT_WORKSPACE_DIR': '/unrelated'})
    result = await tool.execute(command=shlex.join([sys.executable, '-c', 'import os; print(os.environ["BOX_AGENT_WORKSPACE_DIR"])']))
    assert result.success, result.error
    assert str(tmp_path.resolve()) in result.content
    assert os.environ.get('BOX_AGENT_WORKSPACE_DIR') == original


def test_nested_standalone_intermediate_is_hidden_after_copy_and_restart(tmp_path, monkeypatch):
    import shutil
    from box_agent.tools.engine.artifact_results import _detect_regex_artifacts
    monkeypatch.chdir(tmp_path)
    source = tmp_path / 'renderer/private.png'
    source.parent.mkdir()
    source.write_bytes(b'private')
    write_metadata(source, {'type': 'intermediate_asset'})
    assert _detect_regex_artifacts('first', 'bash', '[renderer/private.png]', None, str(tmp_path))[0] == []
    copied = tmp_path / 'public.png'
    shutil.copyfile(source, copied)
    source.unlink()
    assert _detect_regex_artifacts('restart', 'bash', '[public.png]', None, str(tmp_path))[0] == []
    assert not list(tmp_path.rglob('.*.artifact.json'))


def test_legacy_scope_and_intermediate_fingerprint_are_read_without_rewriting(tmp_path):
    from box_agent.artifact_publication import delivery_scope, intermediate_fingerprints
    source = tmp_path / 'working.png'
    source.write_bytes(b'private')
    marker = tmp_path / '.working.png.artifact.json'
    marker.write_text('{"type":"intermediate_asset"}')
    scope = tmp_path / '.artifact-delivery.json'
    scope.write_text('{"schema_version":1,"default":"intermediate"}')
    assert delivery_scope(source, tmp_path) == tmp_path
    fingerprints = intermediate_fingerprints([marker], tmp_path)
    assert hashlib.sha256(b'private').hexdigest() in fingerprints[7]
    assert marker.read_text() == '{"type":"intermediate_asset"}'
    assert scope.read_text() == '{"schema_version":1,"default":"intermediate"}'


def test_scope_writes_are_central_and_preserve_explicit_placement_after_restart(tmp_path):
    from box_agent.artifact_metadata import write_scope
    from box_agent.artifact_publication import delivery_scope
    from box_agent.artifacts import make_artifact
    scope = tmp_path / 'delivery'
    scope.mkdir()
    output = scope / 'report.pdf'
    output.write_bytes(b'pdf')
    write_scope(scope, {'schema_version': 1, 'default': 'intermediate'}, tmp_path)
    write_metadata(output, {'type': 'artifact', 'description': 'published'}, tmp_path)
    assert delivery_scope(output, tmp_path) == scope
    artifact = make_artifact('restart', output, tmp_path)
    assert (artifact.placement, artifact.description) == ('primary', 'published')
    assert list(scope.iterdir()) == [output]


def test_git_worktree_records_use_local_shared_exclusion(tmp_path):
    import subprocess
    from box_agent.artifact_metadata import write_metadata as write
    root, worktree = tmp_path / 'repo', tmp_path / 'worktree'
    root.mkdir()
    def git(*args):
        return subprocess.run(['git', '-C', str(root), *args], check=True, capture_output=True, text=True)
    git('init', '-q')
    git('-c', 'user.name=Metadata Test', '-c', 'user.email=test@example.com', 'commit', '--allow-empty', '-qm', 'initial')
    git('worktree', 'add', '--detach', '-q', str(worktree))
    output = worktree / 'report.txt'
    output.write_text('report')
    write(output, {'type': 'artifact'}, worktree)
    result = subprocess.run(['git', '-C', str(worktree), 'status', '--short', '--untracked-files=all'], check=True, capture_output=True, text=True)
    assert '.box-agent' not in result.stdout
    assert 'report.txt' in result.stdout
    assert not (worktree / '.gitignore').exists()


def test_explicit_workspace_does_not_fall_back_to_another_workspace_environment(tmp_path, monkeypatch):
    from box_agent.artifact_metadata import read_metadata as read, write_metadata as write
    first, second = tmp_path / 'first', tmp_path / 'second'
    first.mkdir()
    second.mkdir()
    output = second / 'report.txt'
    output.write_text('report')
    write(output, {'type': 'intermediate_asset'}, first)
    monkeypatch.setenv('BOX_AGENT_WORKSPACE_DIR', str(first))
    assert read(output, second) == {}


def test_explicit_metadata_precedes_external_fallback_with_unrelated_environment(tmp_path, monkeypatch):
    from box_agent.artifact_metadata import read_metadata as read, write_metadata as write
    workspace, external, unrelated = (tmp_path / name for name in ('workspace', 'external', 'unrelated'))
    for directory in (workspace, external, unrelated):
        directory.mkdir()
    book = external / 'book.bin'
    book.write_bytes(b'book')
    write(book, {'type': 'intermediate_asset', 'description': 'old', 'retain_for_chat': True}, external)
    monkeypatch.setenv('BOX_AGENT_WORKSPACE_DIR', str(unrelated))
    write(book, {'type': 'artifact', 'description': 'current'}, workspace)
    assert read(book, workspace) == {'type': 'artifact', 'description': 'current', 'retain_for_chat': True}
    assert not (unrelated / '.box-agent').exists()
