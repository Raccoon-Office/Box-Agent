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
    from box_agent.tools.jupyter_tool import _execute_with_kernel_write_guard, KERNEL_EXEC_TIMEOUT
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
            return ("", [], KERNEL_EXEC_TIMEOUT if code == "slow user code" else None)

    result = _execute_with_kernel_write_guard(
        Session(), "slow user code", 1, attachment_versions=versions,
    )
    assert result[2] == KERNEL_EXEC_TIMEOUT
    assert len(calls) == 3  # setup, user code, existing bounded guard cleanup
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
