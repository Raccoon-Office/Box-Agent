import os
import shlex
import shutil
from pathlib import Path

import pytest

from box_agent.tools.permissions import CapabilityPolicy, GrantStore, PermissionEngine
from box_agent.tools.file.read_tool import ReadTool
from box_agent.tools.file_tools import WriteTool, AppendTool, EditTool
from box_agent.tools.staged_file_write_tool import StagedFileWriteTool
from box_agent.tools.bash_tool import BashTool


@pytest.fixture
def original(tmp_path):
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    target = tmp_path / 'original.txt'
    target.write_text('before')
    grants = GrantStore()
    grants.replace_attachment_files([str(target)])
    permission = PermissionEngine(CapabilityPolicy(filesystem_scope='session_workspace', session_workspace_root=str(workspace)), workspace, grant_store=grants)
    options = dict(workspace_dir=str(workspace), allow_full_access=False, permission_engine=permission)
    return target, grants, permission, options


@pytest.mark.asyncio
@pytest.mark.parametrize("full_access", [False, True])
@pytest.mark.parametrize("tool", [WriteTool, AppendTool, EditTool, StagedFileWriteTool])
async def test_selected_attachment_uses_normal_write_rules_with_multiple_names(original, full_access, tool):
    target, grants, permission, options = original
    alias = target.with_name("alias.txt")
    alias.hardlink_to(target)
    assert permission.check("filesystem.read", {"path": str(target)}).allowed
    for operation in ("read", "write"):
        assert not permission.check("filesystem." + operation, {"path": str(alias)}).allowed
    config = dict(workspace_dir=options["workspace_dir"], allow_full_access=True) if full_access else options
    reader, writer = ReadTool(**config), tool(**config)
    reader._attachment_versions = writer._attachment_versions = grants.attachment_versions
    assert grants.attachment_versions.check_write(target).startswith("ATTACHMENT_READ_REQUIRED:")
    assert (await reader.execute(str(target))).success
    assert grants.attachment_versions.check_write(target) is None
    assert permission.check("filesystem.write", {"path": str(target)}).allowed
    if tool is StagedFileWriteTool:
        begin = await writer.execute(action="begin", path=str(target), expected_chunks=1)
        assert begin.success, begin.error
        token = begin.raw_output["write_id"]
        assert (await writer.execute(action="append_text", write_id=token, chunk_index=0, content="after")).success
        result = await writer.execute(action="commit", write_id=token)
    elif tool is EditTool:
        result = await writer.execute(path=str(target), old_str="before", new_str="after")
    else:
        result = await writer.execute(path=str(target), content="after")
    assert result.success, result.error
    assert result.permission_request is None
    expected = "beforeafter" if tool is AppendTool else "after"
    assert target.read_text() == expected
    in_place = tool in (EditTool, AppendTool)
    assert alias.samefile(target) == in_place
    assert alias.read_text() == (expected if in_place else "before")


@pytest.mark.asyncio
@pytest.mark.parametrize("full_access", [False, True])
async def test_external_edit_through_another_name_requires_reread(original, full_access):
    target, grants, _, options = original
    alias = target.with_name("alias.txt")
    alias.hardlink_to(target)
    config = dict(workspace_dir=options["workspace_dir"], allow_full_access=True) if full_access else options
    reader, writer = ReadTool(**config), WriteTool(**config)
    reader._attachment_versions = writer._attachment_versions = grants.attachment_versions
    assert (await reader.execute(str(target))).success
    alias.write_text("external")
    result = await writer.execute(path=str(target), content="stale")
    assert not result.success and "ATTACHMENT_EXTERNAL_CHANGED" in result.error
    assert target.read_text() == "external"
    assert (await reader.execute(str(target))).success
    assert (await writer.execute(path=str(target), content="fresh")).success
    assert target.read_text() == "fresh"


@pytest.mark.asyncio
async def test_concurrent_edits_through_two_granted_names_require_reread(original, monkeypatch):
    import asyncio
    import threading

    target, grants, _, options = original
    target.write_text("one\ntwo\n")
    alias = target.with_name("alias.txt")
    alias.hardlink_to(target)
    second_grants = GrantStore()
    second_grants.replace_attachment_files([str(alias)])
    second_permission = PermissionEngine(CapabilityPolicy(), Path(options["workspace_dir"]), grant_store=second_grants)
    other_options = dict(options, permission_engine=second_permission)
    first, second = EditTool(**options), EditTool(**other_options)
    reader, other_reader = ReadTool(**options), ReadTool(**other_options)
    first._attachment_versions = reader._attachment_versions = grants.attachment_versions
    second._attachment_versions = other_reader._attachment_versions = second_grants.attachment_versions
    assert (await reader.execute(str(target))).success
    assert (await other_reader.execute(str(alias))).success

    reached_write, resume = threading.Event(), threading.Event()
    write_bytes = Path.write_bytes

    def pause_first_write(path, data):
        if path == target:
            reached_write.set()
            assert resume.wait(5)
        return write_bytes(path, data)

    monkeypatch.setattr(Path, "write_bytes", pause_first_write)
    edit = {"path": str(alias), "old_str": "two", "new_str": "second"}
    task = asyncio.create_task(first.invoke({"path": str(target), "old_str": "one", "new_str": "first"}))
    try:
        assert await asyncio.to_thread(reached_write.wait, 3)
        competing = asyncio.create_task(second.invoke(edit))
        await asyncio.wait({competing}, timeout=0.3)
    finally:
        resume.set()
    written, stale = await asyncio.wait_for(asyncio.gather(task, competing), timeout=3)
    assert written.success, written.error
    assert not stale.success and "ATTACHMENT_EXTERNAL_CHANGED" in stale.error
    assert target.samefile(alias) and target.read_text() == "first\ntwo\n"
    assert (await other_reader.execute(str(alias))).success
    assert (await second.invoke(edit)).success
    assert target.read_text() == "first\nsecond\n"


@pytest.mark.asyncio
@pytest.mark.parametrize("resume", [False, True])
@pytest.mark.parametrize("change", ["edit", "move", "revoke"])
async def test_abandoning_a_conflicted_draft_allows_another_delivery(original, change, resume):
    from box_agent.tools.base import ToolInvocationContext
    from box_agent.tools.completion_checks import CompletionChecks, CompletionContext

    target, grants, _, options = original
    assert (await ReadTool(**options).execute(str(target))).success
    writer = WriteTool(**options)
    context = CompletionContext((), lambda: False, resume_scope=[])
    checks = await CompletionChecks.create({writer.name: writer}, context)

    async def write(**args):
        return await writer.invoke(args, context=ToolInvocationContext(completion_gate=checks.gates[writer.name]))

    assert (await write(path=str(target), content="draft", chunk_index=0, final=False)).success
    draft = writer._pending[target].temporary
    if resume:
        checks.suspend()
        writer.cleanup_pending_writes()
        checks = await CompletionChecks.create({writer.name: writer}, context)
    actual = target
    if change == "move":
        actual = target.rename(target.with_suffix(".moved"))
    elif change == "edit":
        target.write_text("user edit")
    else:
        grants.replace_attachment_files([])
    refused = await write(path=str(target), content="last", chunk_index=1)
    assert not refused.success
    assert (await checks.check())[0].code == "WRITE_FILE_UNCOMMITTED"
    cancelled = await write(path=str(target), content="", cancel=True)
    assert cancelled.success and cancelled.permission_request is None
    assert not draft.exists()
    assert (await write(path="other.txt", content="independent")).success
    assert await checks.check() == []
    assert actual.read_text() == ("user edit" if change == "edit" else "before")
    assert target.exists() == (change != "move")
    checks.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("full_access", [False, True])
@pytest.mark.parametrize("tool", [WriteTool, AppendTool, EditTool, StagedFileWriteTool, BashTool])
async def test_case_alias_cannot_overwrite_a_changed_original(original, full_access, tool):
    _, grants, _, options = original
    workspace = Path(options["workspace_dir"])
    path = workspace / "SalesReport.txt"
    alias = workspace / "salesreport.txt"
    path.write_text("before")
    if not alias.exists() or not alias.samefile(path):
        pytest.skip("requires a case-insensitive volume")
    if tool is BashTool and os.name == "nt":
        pytest.skip("POSIX shell integration")
    grants.replace_attachment_files([str(path)])
    config = dict(workspace_dir=str(workspace), allow_full_access=True) if full_access else options
    reader, writer = ReadTool(**config), tool(**config)
    reader._attachment_versions = writer._attachment_versions = grants.attachment_versions
    assert (await reader.execute(str(path))).success
    path.write_text("external")
    if tool is BashTool:
        result = await writer.execute(command=f"printf stale > {alias.name}")
    elif tool is StagedFileWriteTool:
        result = await writer.execute(action="begin", path=str(alias))
    elif tool is EditTool:
        result = await writer.execute(path=str(alias), old_str="external", new_str="stale")
    else:
        result = await writer.execute(path=str(alias), content="stale")
    assert not result.success and "ATTACHMENT_EXTERNAL_CHANGED" in result.error
    assert path.read_text() == "external"
    assert (await reader.execute(str(alias))).success
    assert grants.attachment_versions.check_write(path) is None
    if tool is WriteTool:
        assert (await writer.execute(path=str(alias), content="fresh")).success
        assert grants.attachment_versions.check_write(path) is None
        assert path.read_text() == "fresh"


def test_similar_spelling_alone_never_selects_a_different_file(original):
    target, grants, _, _ = original
    other = target.with_name("ORIGINAL.TXT")
    if other.exists():
        pytest.skip("requires a case-sensitive volume")
    other.write_text("before")
    grants.attachment_versions.observe(target)
    other.write_text("other")
    assert grants.attachment_versions.check_write(other) is None
    assert not grants.has_attachment_file_grant(other)
    assert grants.attachment_versions.check_write(target) is None


@pytest.mark.asyncio
@pytest.mark.skipif(os.name == 'nt', reason='POSIX shell integration')
@pytest.mark.parametrize('full_access', [False, True])
@pytest.mark.parametrize('command', [
    'printf agent > original.txt',
    'printf agent > orig*.txt',
    'printf agent > "$name"',
    "perl -pi -e 's/external/agent/g' original.txt",
    "perl -pi -e 's/external/agent/g' orig*.txt",
    'cd sub && printf agent > original.txt',
    './cat original.txt',
    './printf original.txt',
    "python3 - <<PY\nfrom pathlib import Path\nPath('original.txt').write_text('agent')\nPY",
    """node -e "require('fs').writeFileSync('original.txt', 'agent')" """,
])
async def test_shell_guards_selected_workspace_file_after_external_edit(
    original, full_access, command,
):
    _, grants, _, options = original
    if command.startswith('perl') and not shutil.which('perl'):
        pytest.skip('Perl unavailable')
    workspace = Path(options['workspace_dir'])
    (workspace / 'sub').mkdir()
    target = (workspace / 'sub' if command.startswith('cd ') else workspace) / 'original.txt'
    target.write_text('before')
    grants.replace_attachment_files([str(target)])
    if command.startswith('./'):
        editor = workspace / command.split()[0]
        editor.write_text('#!/bin/sh\nprintf agent > "$1"\n')
        editor.chmod(0o700)
    if '$name' in command:
        command = 'name=original.txt; ' + command
    config = dict(workspace_dir=str(workspace), allow_full_access=True) if full_access else options
    shell = BashTool(**config)
    shell._attachment_versions = grants.attachment_versions
    assert (await ReadTool(**options).execute(str(target))).success
    target.write_text('external')
    result = await shell.execute(command=command)
    assert not result.success and 'ATTACHMENT_EXTERNAL_CHANGED' in result.error
    assert target.read_text() == 'external'
    assert (await shell.execute(command='printf agent > output.txt')).success


@pytest.mark.asyncio
@pytest.mark.skipif(os.name == 'nt', reason='POSIX shell integration')
@pytest.mark.parametrize('full_access', [False, True])
@pytest.mark.parametrize('writer', ['perl', 'script', 'python'])
@pytest.mark.parametrize('reference', ['absolute', 'relative'])
async def test_unclassified_shell_writes_preserve_external_changes_and_allow_recovery(
    original, monkeypatch, full_access, writer, reference,
):
    import sys
    target, grants, _, options = original
    if writer == 'perl' and not shutil.which('perl'):
        pytest.skip('Perl is required for the real in-place editing regression')
    monkeypatch.setenv('BOX_AGENT_PYTHON', sys.executable)
    config = dict(workspace_dir=options['workspace_dir'], allow_full_access=True) if full_access else options
    reader, shell = ReadTool(**config), BashTool(**config)
    reader._attachment_versions = shell._attachment_versions = grants.attachment_versions
    operand = str(target) if reference == 'absolute' else '../original.txt'
    path = shlex.quote(operand)
    if writer == 'perl':
        command = f"perl -pi -e 's/external/agent/g' {path}"
    elif writer == 'script':
        script = Path(options['workspace_dir']) / 'custom-editor'
        script.write_text('#!/bin/sh\nprintf agent > "$1"\n')
        script.chmod(0o700)
        command = f'{shlex.quote(str(script))} {path}'
    else:
        code = f"import os; fd = os.open({operand!r}, os.O_WRONLY | os.O_TRUNC); os.write(fd, b'agent'); os.close(fd)"
        command = f'"$BOX_AGENT_PYTHON" -c {shlex.quote(code)}'
    unread = await shell.execute(command=command)
    assert not unread.success and 'ATTACHMENT_READ_REQUIRED' in unread.error
    assert target.read_text() == 'before'
    assert (await reader.execute(str(target))).success
    target.write_text('external')
    result = await shell.execute(command=command)
    assert not result.success and 'ATTACHMENT_EXTERNAL_CHANGED' in result.error
    assert result.permission_request is None
    assert target.read_text() == 'external'
    assert (await shell.execute(command='printf still-usable')).success
    assert (await reader.execute(str(target))).success
    saved = await shell.execute(command=command)
    assert saved.success, saved.error
    assert target.read_text() == 'agent'
    assert str(target) not in grants.attachment_versions.observed


@pytest.mark.parametrize('command', [
    "perl -pi -e 's/a/b/g' /tmp/original.txt",
    "ruby -e 'File.write(ARGV[0], :changed)' /tmp/original.txt",
    "custom-editor /tmp/original.txt",
    "cat /tmp/original.txt | custom-editor /tmp/original.txt",
    "python -c 'print(1)'; python -m custom_editor /tmp/original.txt",
    "python -c 'import os; os.truncate(\"/tmp/original.txt\", 0)'",
])
def test_unknown_attachment_commands_require_write_checks(command, tmp_path):
    from box_agent.tools.permissions import attachment_command_may_write
    assert attachment_command_may_write(
        command, '/tmp/original.txt', str(tmp_path), environment={},
    )


@pytest.mark.asyncio
@pytest.mark.parametrize('full_access', [False, True])
async def test_readonly_shell_command_preserves_attachment_baseline(original, full_access):
    target, grants, _, options = original
    assert (await ReadTool(**options).execute(str(target))).success
    baseline = grants.attachment_versions.observed.copy()
    target.write_text('external')
    config = dict(workspace_dir=options['workspace_dir'], allow_full_access=True) if full_access else options
    shell = BashTool(**config)
    shell._attachment_versions = grants.attachment_versions
    result = await shell.execute(command=f'cat {shlex.quote(str(target))}')
    assert result.success and 'external' in result.stdout
    assert grants.attachment_versions.observed == baseline


@pytest.mark.asyncio
@pytest.mark.parametrize('writer', ['write', 'append', 'edit', 'staged', 'bash', 'python_save'])
@pytest.mark.parametrize('change', ['modified', 'moved', 'replaced'])
async def test_external_change_preserves_original_and_does_not_request_directory_access(original, writer, change):
    target, grants, permission, options = original
    assert (await ReadTool(**options).execute(str(target))).success
    if change == 'modified':
        target.write_text('external')
    elif change == 'moved':
        target.rename(target.with_suffix('.moved'))
    else:
        replacement = target.with_suffix('.replacement')
        replacement.write_text('before')
        replacement.replace(target)
    if writer == 'write':
        result = await WriteTool(**options).execute(path=str(target), content='agent')
    elif writer == 'append':
        result = await AppendTool(**options).execute(path=str(target), content='agent')
    elif writer == 'edit':
        result = await EditTool(**options).execute(path=str(target), old_str='before', new_str='agent')
    elif writer == 'staged':
        result = await StagedFileWriteTool(**options).execute(action='begin', path=str(target), expected_chunks=1)
    elif writer == 'python_save':
        result = await BashTool(**options).execute(command=f"python -c \"from pathlib import Path; Path('{target}').write_text('agent')\"")
    else:
        result = await BashTool(**options).execute(command=f"printf agent > '{target}'")
    assert not result.success
    assert 'ATTACHMENT_EXTERNAL_CHANGED' in result.error
    assert result.permission_request is None
    assert target.read_text() == ('external' if change == 'modified' else 'before') if target.exists() else change == 'moved'


@pytest.mark.asyncio
async def test_reread_allows_new_edits_and_own_writes_do_not_conflict(original):
    target, grants, permission, options = original
    reader, writer = ReadTool(**options), WriteTool(**options)
    result = await writer.execute(path=str(target), content='agent')
    assert 'ATTACHMENT_READ_REQUIRED' in result.error
    assert (await reader.execute(str(target))).success
    target.write_text('external')
    grants.replace_attachment_files([str(target)])
    assert not (await writer.execute(path=str(target), content='agent')).success
    assert (await reader.execute(str(target))).success
    assert (await writer.execute(path=str(target), content='agent')).success
    assert (await EditTool(**options).execute(path=str(target), old_str='agent', new_str='second')).success
    assert target.read_text() == 'second'
    grants.replace_attachment_files([])
    assert not (await writer.execute(path=str(target), content='third')).success
    other = target.parent / 'other.txt'
    other.write_text('private')
    assert not permission.check('filesystem.write', {'path': str(other)}).allowed
    assert not permission.check('filesystem.write', {'path': str(target.parent)}).allowed


@pytest.mark.asyncio
async def test_staged_commit_rechecks_version_after_begin(original):
    target, _, _, options = original
    assert (await ReadTool(**options).execute(str(target))).success
    writer = StagedFileWriteTool(**options)
    begin = await writer.execute(action='begin', path=str(target), expected_chunks=1)
    token = begin.raw_output['write_id']
    assert (await writer.execute(action='append_text', write_id=token, chunk_index=0, content='agent')).success
    target.write_text('external')
    saved = await writer.execute(action='commit', write_id=token)
    assert 'ATTACHMENT_EXTERNAL_CHANGED' in saved.error
    assert target.read_text() == 'external'
    assert (await ReadTool(**options).execute(str(target))).success
    assert not (await writer.execute(action='commit', write_id=token)).success

@pytest.mark.asyncio
@pytest.mark.parametrize('writer_type', [WriteTool, AppendTool, EditTool, StagedFileWriteTool, BashTool])
async def test_unrestricted_access_keeps_conflict_protection(original, writer_type):
    target, grants, _, options = original
    config = dict(workspace_dir=options['workspace_dir'], allow_full_access=True)
    reader = ReadTool(**config)
    writer = writer_type(**config)
    reader._attachment_versions = writer._attachment_versions = grants.attachment_versions
    assert (await reader.execute(str(target))).success
    target.write_text('external')
    if writer_type in (WriteTool, AppendTool):
        result = await writer.execute(path=str(target), content='agent')
    elif writer_type is EditTool:
        result = await writer.execute(path=str(target), old_str='before', new_str='agent')
    elif writer_type is StagedFileWriteTool:
        result = await writer.execute(action='begin', path=str(target))
    else:
        result = await writer.execute(command=f"printf agent > '{target}'")
    assert not result.success
    assert 'ATTACHMENT_EXTERNAL_CHANGED' in result.error
    assert target.read_text() == 'external'


@pytest.mark.asyncio
async def test_conflict_is_request_local_and_repreparing_input_does_not_reset_observed_version(original):
    from box_agent.input_resources import normalize_file_inputs
    target, _, _, options = original
    assert (await ReadTool(**options).execute(str(target))).success
    target.write_text('external')
    normalize_file_inputs([{'type': 'resource_link', 'uri': target.as_uri(), 'name': target.name}],
                          options['workspace_dir'], options['permission_engine'])
    writer = WriteTool(**options)
    assert not (await writer.execute(path=str(target), content='agent')).success
    other = Path(options['workspace_dir']) / 'result.txt'
    assert (await writer.execute(path=str(other), content='independent result')).success
    assert other.read_text() == 'independent result'
    assert target.read_text() == 'external'

@pytest.mark.asyncio
@pytest.mark.parametrize('writer_type', [WriteTool, StagedFileWriteTool])
async def test_external_edit_during_checkpoint_is_rechecked_before_replacement(original, monkeypatch, writer_type):
    import box_agent.tools.file_tools as direct
    import box_agent.tools.staged_file_write_tool as staged
    target, _, _, options = original
    assert (await ReadTool(**options).execute(str(target))).success
    module = direct if writer_type is WriteTool else staged
    original_before = module.abefore_write
    async def external_edit(path):
        before = await original_before(path)
        path.write_text('external during save')
        return before
    monkeypatch.setattr(module, 'abefore_write', external_edit)
    writer = writer_type(**options)
    if writer_type in (WriteTool, AppendTool):
        result = await writer.execute(path=str(target), content='agent')
    else:
        begin = await writer.execute(action='begin', path=str(target), expected_chunks=1)
        token = begin.raw_output['write_id']
        await writer.execute(action='append_text', write_id=token, chunk_index=0, content='agent')
        result = await writer.execute(action='commit', write_id=token)
    assert not result.success
    assert 'ATTACHMENT_EXTERNAL_CHANGED' in result.error
    assert target.read_text() == 'external during save'

@pytest.mark.asyncio
async def test_waiting_on_one_original_version_does_not_block_another_session(original, monkeypatch):
    import asyncio
    import threading
    from box_agent.tools import attachment_versions
    target, _, _, options = original
    assert (await ReadTool(**options).execute(str(target))).success
    entered, release = threading.Event(), threading.Event()
    real_version = attachment_versions.file_version
    def blocked_version(path):
        if path == target:
            entered.set()
            assert release.wait(5)
        return real_version(path)
    monkeypatch.setattr(attachment_versions, 'file_version', blocked_version)
    first = asyncio.create_task(WriteTool(**options).execute(path=str(target), content='first'))
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        other = Path(options['workspace_dir']) / 'other-session'
        other.mkdir()
        writer = WriteTool(workspace_dir=str(other), allow_full_access=False)
        result = await asyncio.wait_for(writer.execute(path='answer.txt', content='second'), 1)
        assert result.success
        assert not first.done()
    finally:
        release.set()
        await first


def test_kernel_timeout_does_not_query_busy_kernel_or_keep_observed_version(tmp_path):
    from types import SimpleNamespace
    from box_agent.tools.attachment_versions import AttachmentVersions
    from box_agent.tools.jupyter_tool import _execute_with_kernel_write_guard, KernelResult, ExecutionStatus
    original = tmp_path / "original.txt"
    original.write_text("before")
    versions = AttachmentVersions()
    versions.replace([str(original)])
    versions.observe(original)
    calls = []

    class Session:
        workspace = tmp_path
        sandbox_env = SimpleNamespace(runtime_env={})

        def execute(self, code, timeout):
            calls.append(code)
            return KernelResult(ExecutionStatus.TIMED_OUT if code == "slow user code" else ExecutionStatus.COMPLETED, "", [])

    result = _execute_with_kernel_write_guard(
        Session(), "slow user code", 1, attachment_versions=versions,
    )
    assert result.status is ExecutionStatus.TIMED_OUT
    assert len(calls) == 2  # Never submit cleanup to a busy kernel.
    assert not versions.observed


@pytest.mark.asyncio
@pytest.mark.parametrize('full_access', [False, True])
async def test_append_original_requires_read_then_accepts_consecutive_own_writes(original, full_access):
    target, grants, _, options = original
    config = dict(workspace_dir=options['workspace_dir'], allow_full_access=True) if full_access else options
    reader, writer = ReadTool(**config), AppendTool(**config)
    reader._attachment_versions = writer._attachment_versions = grants.attachment_versions
    assert 'ATTACHMENT_READ_REQUIRED' in (await writer.execute(str(target), 'one')).error
    assert (await reader.execute(str(target))).success
    assert (await writer.execute(str(target), 'one')).success
    assert (await writer.execute(str(target), 'two')).success
    assert target.read_text() == 'beforeonetwo'


@pytest.mark.asyncio
async def test_append_original_rechecks_after_checkpoint(original, monkeypatch):
    import box_agent.tools.file_tools as module
    target, _, _, options = original
    assert (await ReadTool(**options).execute(str(target))).success
    real_capture = module.acapture_before_bytes
    async def external_change(path, data):
        await real_capture(path, data)
        path.write_text('external during append')
    monkeypatch.setattr(module, 'acapture_before_bytes', external_change)
    result = await AppendTool(**options).execute(str(target), 'agent')
    assert not result.success
    assert 'ATTACHMENT_EXTERNAL_CHANGED' in result.error
    assert target.read_text() == 'external during append'


@pytest.mark.asyncio
@pytest.mark.parametrize("unrestricted", [False, True])
@pytest.mark.parametrize("operation", ["metadata", "failed_read", "empty_page"])
async def test_non_content_reads_preserve_external_change(original, unrestricted, operation):
    target, grants, _, options = original
    if unrestricted:
        options = dict(workspace_dir=options["workspace_dir"], allow_full_access=True)
    reader, shell, writer = ReadTool(**options), BashTool(**options), WriteTool(**options)
    for tool in (reader, shell, writer):
        tool._attachment_versions = grants.attachment_versions
    assert (await reader.execute(str(target))).success
    target.write_text("user edit")
    if operation == "metadata":
        assert (await shell.execute(command=f'ls "{target}"')).success
    elif operation == "failed_read":
        assert not (await reader.execute(str(target), byte_offset=-1)).success
    else:
        assert (await reader.execute(str(target), offset=100)).success
    result = await writer.execute(path=str(target), content="stale edit")
    assert not result.success and "ATTACHMENT_EXTERNAL_CHANGED" in result.error
    assert target.read_text() == "user edit"
    assert (await reader.execute(str(target), byte_offset=0)).success
    assert (await writer.execute(path=str(target), content="fresh edit")).success


@pytest.mark.asyncio
async def test_byte_read_does_not_accept_edit_after_fragment_was_read(original, monkeypatch):
    target, _, _, options = original
    reader = ReadTool(**options)
    read_fragment = reader._read_fragment_result

    def change_after_read(*args):
        result = read_fragment(*args)
        target.write_text("external edit during read")
        return result

    monkeypatch.setattr(reader, "_read_fragment_result", change_after_read)
    result = await reader.execute(str(target), byte_offset=0)
    assert result.success and "before" in result.content
    write = await WriteTool(**options).execute(path=str(target), content="stale")
    assert not write.success and "ATTACHMENT_READ_REQUIRED" in write.error
    assert target.read_text() == "external edit during read"


@pytest.mark.asyncio
@pytest.mark.parametrize('full_access', [False, True])
@pytest.mark.parametrize('observed', [False, True])
async def test_read_attachment_and_save_new_word_does_not_require_original_write(
    original, monkeypatch, full_access, observed,
):
    import sys
    Document = pytest.importorskip("docx").Document

    target, grants, _, options = original
    if observed:
        assert (await ReadTool(**options).execute(str(target))).success
        target.write_text('latest input')
    baseline = grants.attachment_versions.observed.copy()
    monkeypatch.setenv('BOX_AGENT_PYTHON', sys.executable)
    config = dict(workspace_dir=options['workspace_dir'], allow_full_access=True) if full_access else options
    shell = BashTool(**config)
    shell._attachment_versions = grants.attachment_versions
    result = await shell.execute(command=f'''"$BOX_AGENT_PYTHON" - <<'PYCODE'
from docx import Document
text = open({str(target)!r}).read()
d = Document()
d.add_heading('Summary', level=1)
d.add_paragraph(text)
d.add_table(rows=1, cols=2)
d.save('summary.docx')
PYCODE''')
    assert result.success, result.error
    summary = Document(Path(options['workspace_dir']) / 'summary.docx')
    assert summary.paragraphs[1].text == target.read_text()
    assert len(summary.tables) == 1
    assert grants.attachment_versions.observed == baseline
    assert target.read_text() == ('latest input' if observed else 'before')

    denied = await shell.execute(command=f'''"$BOX_AGENT_PYTHON" - <<'PYCODE'
from docx import Document
d = Document()
d.save({str(target)!r})
PYCODE''')
    assert not denied.success
    assert ('ATTACHMENT_EXTERNAL_CHANGED' if observed else 'ATTACHMENT_READ_REQUIRED') in denied.error
    assert (await shell.execute(command='printf still-usable')).success


@pytest.mark.parametrize('code', [
    "destination = 'new.docx'; d.save(destination)",
    "def save(x): pass\nd.save('new.docx')",
    "d = unknown_document(); d.save('new.docx')",
    "unknown_callback(d); d.save('new.docx')",
    "def f(d): d.save('new.docx')",
    "from other import Document\nd = Document(); d.save('new.docx')",
    "Document = unknown_document\nd = Document(); d.save('new.docx')",
    "d.save('new.docx'); open('/tmp/input.csv', 'w').write('changed')",
    "d.save('new.docx'); exec('another operation')",
])
def test_unknown_script_writes_keep_attachment_conflict_checks(code, tmp_path):
    from box_agent.tools.permissions import attachment_command_may_write

    command = f"python - <<'PYCODE'\nfrom docx import Document\nd = Document()\n{code}\nPYCODE"
    assert attachment_command_may_write(command, '/tmp/input.csv', str(tmp_path))


def test_relative_document_save_checks_each_possible_shell_directory(tmp_path):
    from box_agent.tools.permissions import attachment_command_may_write

    child = tmp_path / 'subdir'
    child.mkdir()
    command = f"cd '{child}'; python - <<'PYCODE'\nfrom docx import Document\nd = Document()\nd.save('original.docx')\nPYCODE"
    for root in (tmp_path, child):
        assert attachment_command_may_write(command, str(root / 'original.docx'), str(tmp_path))


def test_invalid_document_destination_keeps_conservative_check(tmp_path):
    from box_agent.tools.permissions import attachment_command_may_write

    command = "python - <<'PYCODE'\nfrom docx import Document\nd = Document()\nd.save('bad\\x00path')\nPYCODE"
    assert attachment_command_may_write(command, '/tmp/input.csv', str(tmp_path))


def test_document_save_through_symlink_still_protects_original(tmp_path):
    from box_agent.tools.permissions import attachment_command_may_write

    original = tmp_path / 'original.docx'
    original.write_bytes(b'original')
    (tmp_path / 'new.docx').symlink_to(original)
    command = "python - <<'PYCODE'\nfrom docx import Document\nd = Document()\nd.save('new.docx')\nPYCODE"
    assert attachment_command_may_write(command, str(original), str(tmp_path))


@pytest.mark.asyncio
@pytest.mark.parametrize('full_access', [False, True])
@pytest.mark.parametrize('operation', ['chdir', 'aliased_chdir', 'context_chdir', 'callback'])
async def test_indirect_document_save_preserves_original(original, monkeypatch, full_access, operation):
    import sys
    target, grants, _, options = original
    monkeypatch.setenv('BOX_AGENT_PYTHON', sys.executable)
    config = dict(workspace_dir=options['workspace_dir'], allow_full_access=True) if full_access else options
    shell = BashTool(**config)
    shell._attachment_versions = grants.attachment_versions
    setup = f"from docx import Document\nsource = {str(target)!r}\nd = Document()\n"
    operations = {
        'chdir': f"import os\nos.chdir({str(target.parent)!r})\nd.save({target.name!r})",
        'aliased_chdir': f"from os import chdir as move\nmove({str(target.parent)!r})\nd.save({target.name!r})",
        'context_chdir': f"import contextlib\nwith contextlib.chdir({str(target.parent)!r}):\n    d.save({target.name!r})",
        'callback': f"def callback(fn):\n    fn(source)\ncallback(d.save)\nd.save('new.docx')",
    }
    result = await shell.execute(command=f'"$BOX_AGENT_PYTHON" - <<\'PYCODE\'\n{setup}{operations[operation]}\nPYCODE')
    assert not result.success
    assert 'ATTACHMENT_READ_REQUIRED' in result.error
    assert target.read_text() == 'before'
    assert (await shell.execute(command='printf still-usable')).success


@pytest.mark.asyncio
@pytest.mark.parametrize('full_access', [False, True])
@pytest.mark.parametrize('opening', [
    "open(source, mode='w')", "open(file=source, mode='w')",
    "open(source, mode=mode)", "open(source, 'r+')",
    "open(**{'file': source, 'mode': mode})",
    "Path(source).open(mode=mode)", "io.open(source, mode=mode)",
    "(lambda writer: writer(source, mode=mode))(open)",
])
async def test_keyword_and_dynamic_open_preserve_external_edits(original, monkeypatch, full_access, opening):
    import sys
    target, grants, _, options = original
    assert (await ReadTool(**options).execute(str(target))).success
    target.write_text('external edit')
    monkeypatch.setenv('BOX_AGENT_PYTHON', sys.executable)
    config = dict(workspace_dir=options['workspace_dir'], allow_full_access=True) if full_access else options
    shell = BashTool(**config)
    shell._attachment_versions = grants.attachment_versions
    code = f"import io\nfrom pathlib import Path\nsource = {str(target)!r}\nmode = 'w'\nwith {opening} as handle:\n    handle.write('stale')\n"
    result = await shell.execute(command=f'"$BOX_AGENT_PYTHON" - <<\'PYCODE\'\n{code}PYCODE')
    assert not result.success
    assert 'ATTACHMENT_EXTERNAL_CHANGED' in result.error
    assert target.read_text() == 'external edit'
    assert (await shell.execute(command='printf still-usable')).success


@pytest.mark.asyncio
@pytest.mark.parametrize('opening', [
    'open(file=source, mode="r")', 'io.open(source, "r")',
    'builtins.open(source)', 'Path(source).open("r")',
])
async def test_keyword_read_only_open_does_not_require_original_write(original, monkeypatch, opening):
    import sys
    target, _, _, options = original
    monkeypatch.setenv('BOX_AGENT_PYTHON', sys.executable)
    command = f'"$BOX_AGENT_PYTHON" - <<\'PYCODE\'\nimport io, builtins\nfrom pathlib import Path\nsource = {str(target)!r}\nprint({opening}.read())\nPYCODE'
    result = await BashTool(**options).execute(command=command)
    assert result.success, result.error
    assert 'before' in result.stdout


@pytest.mark.asyncio
@pytest.mark.parametrize('method', ['read_text', 'read_bytes', 'with_open'])
async def test_python_path_read_keeps_stale_write_blocked(original, monkeypatch, method):
    import sys
    target, grants, _, options = original
    monkeypatch.setenv('BOX_AGENT_PYTHON', sys.executable)
    assert (await ReadTool(**options).execute(str(target))).success
    baseline = grants.attachment_versions.observed.copy()
    target.write_text('external')
    read = ("with p.open('r') as stream:\n    print(stream.read())"
            if method == 'with_open' else f'print(p.{method}())')
    command = f'''"$BOX_AGENT_PYTHON" - <<'PY'
from pathlib import Path
p = Path({str(target)!r})
{read}
PY'''
    result = await BashTool(**options).execute(command=command)
    assert result.success and 'external' in result.stdout
    assert grants.attachment_versions.observed == baseline


@pytest.mark.asyncio
@pytest.mark.skipif(os.name == 'nt', reason='POSIX shell integration')
@pytest.mark.parametrize('full_access', [False, True])
async def test_shell_only_checks_operands_without_scanning_history(original, monkeypatch, full_access):
    import sys
    from box_agent.tools import attachment_versions

    target, grants, _, options = original
    workspace = Path(options['workspace_dir'])
    history = [target.with_name(f'history-{i}.txt') for i in range(10)]
    for path in history:
        path.write_text('history')
    grants.replace_attachment_files([str(path) for path in [target, *history]])
    versions = grants.attachment_versions
    versions.observe(history[0])
    history[0].write_text('edited outside')
    versions.observe(target)
    baseline = versions.observed.copy()

    class LookupOnly:
        def __init__(self, paths):
            self.paths = paths

        def __contains__(self, path):
            return path in self.paths

        def __iter__(self):
            pytest.fail('enumerating all historical attachments')

    versions.selected = LookupOnly(versions.selected)
    checks = []
    file_version = attachment_versions.file_version

    def record(path):
        checks.append(path)
        return file_version(path)

    monkeypatch.setattr(attachment_versions, 'file_version', record)
    monkeypatch.setenv('BOX_AGENT_PYTHON', sys.executable)
    (workspace / 'summary.py').write_text("print('done')")
    config = dict(workspace_dir=str(workspace), allow_full_access=True) if full_access else options
    shell = BashTool(**config)
    shell._attachment_versions = versions
    for command in ['git init -q', 'git status --short', '"$BOX_AGENT_PYTHON" summary.py',
                    'ls *.py', 'printf ok > other.txt', f'cat {shlex.quote(str(target))}']:
        output = await shell.execute(command=command)
        assert output.success, output.error
    assert checks == []
    assert versions.observed == baseline
    target.write_text('external')
    result = await shell.execute(command=f'printf stale > {shlex.quote(str(target))}')
    assert not result.success and 'ATTACHMENT_EXTERNAL_CHANGED' in result.error
    assert checks and set(checks) == {target}
    assert versions.observed == baseline
    assert target.read_text() == 'external'


@pytest.mark.asyncio
@pytest.mark.skipif(os.name == 'nt', reason='POSIX shell integration')
@pytest.mark.parametrize('full_access', [False, True])
@pytest.mark.parametrize('script_kind', ['direct', 'bash', 'python'])
async def test_workspace_script_literal_write_checks_only_its_original(
    original, monkeypatch, full_access, script_kind,
):
    import sys

    target, grants, _, options = original
    workspace = Path(options['workspace_dir'])
    monkeypatch.setenv('BOX_AGENT_PYTHON', sys.executable)
    unrelated = target.with_name('unread.txt')
    unrelated.write_text('unread')
    grants.replace_attachment_files([str(target), str(unrelated)])
    config = dict(workspace_dir=str(workspace), allow_full_access=True) if full_access else options
    reader, shell = ReadTool(**config), BashTool(**config)
    reader._attachment_versions = shell._attachment_versions = grants.attachment_versions
    if script_kind == 'python':
        (workspace / 'save.py').write_text(f"from pathlib import Path\nPath({str(target)!r}).write_text('saved')")
        command = '"$BOX_AGENT_PYTHON" save.py'
    else:
        script = workspace / 'save.sh'
        script.write_text(f'#!/bin/sh\nprintf saved > {shlex.quote(str(target))}\n')
        script.chmod(0o700)
        command = './save.sh' if script_kind == 'direct' else 'bash save.sh'
    assert (await reader.execute(str(target))).success
    target.write_text('external')
    stale = await shell.execute(command=command)
    assert not stale.success and 'ATTACHMENT_EXTERNAL_CHANGED' in stale.error
    assert target.read_text() == 'external'
    assert (await reader.execute(str(target))).success
    saved = await shell.execute(command=command)
    assert saved.success, saved.error
    assert target.read_text() == 'saved'
    assert unrelated.read_text() == 'unread'
    # A script that now only reads the original must not require a fresh write grant.
    if script_kind == 'python':
        (workspace / 'save.py').write_text(f"print(open({str(target)!r}).read())")
    else:
        script.write_text(f'#!/bin/sh\ncat {shlex.quote(str(target))}\n')
    result = await shell.execute(command=command)
    assert result.success and 'saved' in result.stdout, result.error
