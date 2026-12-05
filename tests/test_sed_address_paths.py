"""Sed addresses are programs; actual source, script and output paths stay checked."""
import shlex
import sys

import pytest

from box_agent.tools.bash_tool import BashTool
from box_agent.tools.permissions import CapabilityPolicy, GrantStore, PermissionEngine, extract_absolute_paths
from box_agent.tools.safety import detect_scope_escape

pytestmark = pytest.mark.skipif(sys.platform == 'win32', reason='POSIX sed address handling')


@pytest.mark.parametrize('program', [
    '/# Slide 5/,$p', '/^# Slide 5/,$p', '/start/,/end/p', '1,/end/p', '/two words/p',
])
@pytest.mark.parametrize('option', ['-n', '-n -e', '--quiet --expression'])
def test_readonly_sed_address_is_not_a_filesystem_path(program, option):
    command = f'sed {option} {shlex.quote(program)} /outside/input.txt > /outside/result.txt'
    assert set(extract_absolute_paths(command)) == {'/outside/input.txt', '/outside/result.txt'}


@pytest.mark.parametrize('command,expected', [
    ("sed -n '/foo/,$p' local.txt; cat '/foo/,$p'", '/foo/,$p'),
    ("sed -n -f '/foo/,$p' local.txt", '/foo/,$p'),
    ("sed -n -e '1p' '/foo/,$p'", '/foo/,$p'),
    ("cat '/foo/,$p'", '/foo/,$p'),
    ('sed -n "/foo/,$p" local.txt', '/foo/,$p'),
    ("sed -n '/start/w /outside/write.txt' local.txt", '/start/w /outside/write.txt'),
    ("sed -n '/start/e cat /outside/secret.txt' local.txt", '/start/e cat /outside/secret.txt'),
])
def test_real_file_operands_and_external_sed_commands_are_not_hidden(command, expected):
    assert expected in extract_absolute_paths(command)


def test_literal_double_quoted_readonly_program_keeps_actual_file_path():
    assert extract_absolute_paths('sed -n "/foo/p" /outside/input.txt') == ['/outside/input.txt']


def test_address_does_not_turn_a_workspace_cd_into_an_escape(tmp_path):
    command = f"cd {shlex.quote(str(tmp_path))} && sed -n '/# Slide 5/,$p' pages.txt"
    assert detect_scope_escape(command, workspace_dir=str(tmp_path)) is None
    assert detect_scope_escape(command + ' /outside/private.txt', workspace_dir=str(tmp_path)) is not None


@pytest.mark.asyncio
async def test_real_bash_recovers_after_denial_and_keeps_outside_file_blocked(tmp_path):
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    source = workspace / 'pages.txt'
    source.write_text('before\n# Slide 5\nretained\n')
    secret = tmp_path / 'outside.txt'
    secret.write_text('private-outside-data\n')
    engine = PermissionEngine(CapabilityPolicy(filesystem_scope='session_workspace',
                                              session_workspace_root=str(workspace)),
                              workspace, grant_store=GrantStore())
    tool = BashTool(workspace_dir=str(workspace), permission_engine=engine, non_interactive=True)
    denied = await tool.execute(command=f"sed -n '/# Slide 5/,$p' {shlex.quote(str(secret))}")
    assert not denied.success and 'outside all allowed scopes' in denied.error
    assert 'private-outside-data' not in denied.stdout
    recovered = await tool.execute(command="sed -n '/# Slide 5/,$p' pages.txt")
    assert recovered.success, recovered.error
    assert recovered.stdout == '# Slide 5\nretained\n'
    assert secret.read_text() == 'private-outside-data\n'
