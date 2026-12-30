"""Producer receipts coexist with parallel scripts and version-checked host history."""

from tests.acp_helpers import acp_params
from acp.schema import SessionNotification
import asyncio
import base64
import hashlib
import os
import shlex
import sys
import textwrap
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from box_agent.acp import BoxACPAgent, _tool_result_raw_output
from box_agent.config import Config, AgentConfig, ToolsConfig, LLMConfig
from box_agent.schema import StreamEvent, ToolCall, FunctionCall, LLMResponse
from box_agent.tools.base import ToolResult, bind_tool_cancellation
from box_agent.tools.bash_tool import BashTool
from box_agent.tools.file_tools import WriteTool, AppendTool, EditTool
from box_agent.tools.staged_file_write_tool import StagedFileWriteTool
from box_agent.tools.publish_artifact_tool import PublishArtifactTool
from box_agent.tools.file_change_receipts import destination_lock, persist_file_change
from box_agent.tools.browser_result_adapter import _persist_browser_snapshot_output, _persist_browser_screenshot_output


def digest(data):
    return hashlib.sha256(data).hexdigest()


def changes(result):
    assert result.success, result.error
    assert result.raw_output['file_changes_version'] == 2
    return result.raw_output['file_changes']


@pytest.mark.asyncio
async def test_direct_tools_record_their_committed_versions_and_not_replayed_writes(tmp_path):
    writer = WriteTool(workspace_dir=str(tmp_path))
    first = await writer.invoke({'path': 'a.txt', 'content': 'a'})
    assert changes(first) == [{'path': 'a.txt', 'before_sha256': None, 'after_sha256': digest(b'a')}]
    replay = await writer.invoke({'path': 'a.txt', 'content': 'a'})
    assert replay.success and 'file_changes' not in replay.raw_output
    second = await AppendTool(workspace_dir=str(tmp_path)).invoke({'path': 'a.txt', 'content': 'b'})
    assert changes(second)[0] == {'path': 'a.txt', 'before_sha256': digest(b'a'), 'after_sha256': digest(b'ab')}
    third = await EditTool(workspace_dir=str(tmp_path)).invoke({'path': 'a.txt', 'old_str': 'b', 'new_str': 'c'})
    assert changes(third)[0]['after_sha256'] == digest(b'ac')
    noop = await EditTool(workspace_dir=str(tmp_path)).invoke({'path': 'a.txt', 'old_str': 'c', 'new_str': 'c'})
    assert noop.success and not (noop.raw_output or {}).get('file_changes')


@pytest.mark.asyncio
async def test_staged_commit_records_only_its_final_destination(tmp_path):
    writer = StagedFileWriteTool(workspace_dir=str(tmp_path))
    begin = await writer.invoke({'action': 'begin', 'path': 'a.txt', 'expected_chunks': 1})
    write_id = begin.raw_output['write_id']
    appended = await writer.invoke({'action': 'append_text', 'write_id': write_id, 'chunk_index': 0, 'content': 'new'})
    assert 'file_changes' not in appended.raw_output
    result = await writer.invoke({'action': 'commit', 'write_id': write_id})
    assert changes(result) == [{'path': 'a.txt', 'before_sha256': None, 'after_sha256': digest(b'new')}]


@pytest.mark.asyncio
async def test_script_reads_never_adopt_peer_outputs_and_scripts_remain_parallel(tmp_path, monkeypatch, posix_shell):
    from box_agent.tools import file_change_receipts as receipts
    def forbidden(*args, **kwargs):
        raise AssertionError('A script must not hash or acquire destination locks')
    monkeypatch.setattr(receipts, 'file_hash', forbidden)
    monkeypatch.setattr(receipts, 'destination_lock', forbidden)
    a = BashTool(workspace_dir=str(tmp_path), allow_full_access=True)
    b = BashTool(workspace_dir=str(tmp_path), allow_full_access=True)
    read, write = await asyncio.wait_for(asyncio.gather(
        a.invoke({'command': 'touch ready; while [ ! -f peer.txt ]; do sleep 0.01; done; cat peer.txt'}),
        b.invoke({'command': 'while [ ! -f ready ]; do sleep 0.01; done; printf peer > peer.txt'}),
    ), 10)
    assert read.success and write.success
    assert not (read.raw_output or {}).get('file_changes')
    assert not (write.raw_output or {}).get('file_changes')


@pytest.mark.asyncio
@pytest.mark.parametrize('disjoint', [False, True])
async def test_bash_can_call_a_nested_sdk_writer(tmp_path, monkeypatch, disjoint, posix_shell):
    monkeypatch.setenv('BOX_AGENT_HOME', str(tmp_path / 'profile'))
    inner = tmp_path / 'inner' if disjoint else tmp_path
    inner.mkdir(exist_ok=True)
    repo = str(Path(__file__).resolve().parent.parent)
    source = textwrap.dedent(f'''
        import asyncio, sys
        sys.path.insert(0, {repo!r})
        from box_agent.tools.file_tools import WriteTool
        result = asyncio.run(WriteTool(workspace_dir={str(inner)!r}).invoke(
            {{'path': 'nested.txt', 'content': 'nested'}}))
        assert result.success, result.error
        print('nested committed', flush=True)
    ''')
    script = tmp_path / 'nested writer.py'
    script.write_text(source, encoding='utf-8')
    command = shlex.join([Path(sys.executable).as_posix(), script.as_posix()])
    result = await asyncio.wait_for(BashTool(workspace_dir=str(tmp_path), allow_full_access=True).invoke({
        'command': command,
    }), 20)
    assert result.success, result.error
    assert 'nested committed' in result.content
    assert (inner / 'nested.txt').read_text() == 'nested'
    assert not (result.raw_output or {}).get('file_changes')  # The outer shell cannot claim the nested writer's receipt.


@pytest.mark.asyncio
@pytest.mark.parametrize('kernel', [False, True])
async def test_python_can_call_a_nested_sdk_writer_without_popen_patches(tmp_path, monkeypatch, kernel):
    import subprocess
    from box_agent.tools.jupyter_tool import ExecutionStatus, JupyterSandboxTool, JupyterKernelSession, KernelResult
    monkeypatch.setenv('BOX_AGENT_HOME', str(tmp_path / 'profile'))
    original = subprocess.Popen.__init__
    tool = JupyterSandboxTool(workspace_dir=str(tmp_path))
    env = SimpleNamespace(ensure_ready=AsyncMock())
    monkeypatch.setattr(tool, '_get_sandbox_env', lambda: env)
    repo = str(Path(__file__).resolve().parent.parent)
    invocation = f"WriteTool(workspace_dir={str(tmp_path)!r}).invoke({{'path': 'nested.txt', 'content': 'nested'}})"
    code = f"import asyncio, sys\nsys.path.insert(0, {repo!r})\nfrom box_agent.tools.file_tools import WriteTool\nresult = "
    code += f'await {invocation}' if kernel else f'asyncio.run({invocation})'
    code += '\nassert result.success, result.error'
    if kernel:
        from jupyter_client import KernelManager
        manager = KernelManager()
        await manager._async_start_kernel(cwd=str(tmp_path))
        client = manager.client()
        client.start_channels()
        await asyncio.to_thread(client.wait_for_ready, timeout=15)
        session = JupyterKernelSession('s1', tmp_path, env)
        session._km, session._kc = manager, client
    else:
        def execute(code, timeout):
            exec(code, {})
            return KernelResult(ExecutionStatus.COMPLETED, '', [])
        session = SimpleNamespace(workspace=tmp_path, is_alive=lambda: True, execute=execute, stop=AsyncMock())
    monkeypatch.setattr(tool, '_sessions', {tool._session_key('s1'): session})
    try:
        for _ in range(2):
            result = await asyncio.wait_for(tool.invoke({'code': code, 'session_id': 's1', 'timeout': 10}), 20)
            assert result.success, result.error
            assert not (result.raw_output or {}).get('file_changes')
        assert (tmp_path / 'nested.txt').read_text() == 'nested'
        assert subprocess.Popen.__init__ is original
    finally:
        await tool._discard_session('s1')


@pytest.mark.asyncio
async def test_only_same_destination_waits_and_queued_cancellation_never_writes(tmp_path):
    target = tmp_path / 'same.txt'
    target.write_text('before')
    cancelled = False
    async with destination_lock(target):
        with bind_tool_cancellation(lambda: cancelled):
            queued = asyncio.create_task(WriteTool(workspace_dir=str(tmp_path)).invoke({'path': 'same.txt', 'content': 'bad'}))
        # A disjoint native destination remains available while same.txt is locked.
        other = await asyncio.wait_for(WriteTool(workspace_dir=str(tmp_path)).invoke({'path': 'other.txt', 'content': 'other'}), 1)
        assert other.success and not queued.done()
        cancelled = True
        result = await asyncio.wait_for(queued, 1)
        assert not result.success and 'cancel' in result.error.lower()
    assert target.read_text() == 'before'


@pytest.mark.asyncio
async def test_native_same_name_writes_have_distinct_connected_versions(tmp_path):
    results = await asyncio.gather(*[
        WriteTool(workspace_dir=str(tmp_path)).invoke({'path': 'same.txt', 'content': content})
        for content in ['a', 'b', 'c']
    ])
    receipts = [changes(result)[0] for result in results]
    afters = [r['after_sha256'] for r in receipts]
    assert sorted(afters) == sorted(digest(s) for s in [b'a', b'b', b'c'])
    # The destination lock serializes the writes but does not promise FIFO, so
    # check the receipts form one chain in whatever order the writes committed:
    # starting from "no file", each before is the previous write's after.
    by_before = {r['before_sha256']: r['after_sha256'] for r in receipts}
    assert len(by_before) == 3, receipts
    chain, version = [], None
    while version in by_before:
        version = by_before[version]
        chain.append(version)
    assert sorted(chain) == sorted(afters), receipts
    assert digest((tmp_path / 'same.txt').read_bytes()) == chain[-1]


@pytest.mark.asyncio
@pytest.mark.parametrize('screenshot', [False, True])
async def test_browser_receipt_comes_from_persisted_payload(tmp_path, screenshot):
    data = b'image' if screenshot else b'page'
    if screenshot:
        import io
        from PIL import Image

        stream = io.BytesIO()
        Image.new('RGB', (2, 2)).save(stream, format='PNG')
        data = stream.getvalue()
    result = ToolResult(success=True, content='page', raw_output={'mcp_inline_images': [{'data': base64.b64encode(data).decode()}]})
    target = tmp_path / ('shot.png' if screenshot else 'page.md')
    adapter = _persist_browser_screenshot_output if screenshot else _persist_browser_snapshot_output
    saved = await persist_file_change(str(tmp_path), target, lambda path: adapter(result, path))
    assert changes(saved) == [{'path': target.name, 'before_sha256': None, 'after_sha256': digest(data)}]


@pytest.mark.asyncio
async def test_image_network_wait_does_not_lock_other_writers(tmp_path, monkeypatch):
    from box_agent.tools.image_generation_tool import GenerateImageTool
    entered, release = asyncio.Event(), asyncio.Event()
    tool = GenerateImageTool(workspace_dir=str(tmp_path), endpoint='https://example.test/generate')
    async def request(**kwargs):
        entered.set()
        await release.wait()
        return b'image', 'image/png'
    monkeypatch.setattr(tool, '_request_image', request)
    image = asyncio.create_task(tool.invoke({'prompt': 'image', 'output_path': 'same.png', 'watermark': False}))
    await asyncio.wait_for(entered.wait(), 1)
    write = await asyncio.wait_for(WriteTool(workspace_dir=str(tmp_path)).invoke({'path': 'same.png', 'content': 'peer'}), 1)
    assert write.success
    release.set()
    assert changes(await image)[0] == {'path': 'same.png', 'before_sha256': digest(b'peer'), 'after_sha256': digest(b'image')}


@pytest.mark.asyncio
async def test_publish_transaction_commits_binary_and_seals_open_script_input(tmp_path):
    tool = PublishArtifactTool(tmp_path)
    begin = await tool.invoke({'action': 'begin', 'path': 'deck.pptx'})
    staging = Path(begin.raw_output['staging_path'])
    data = b'PK\x00\xffbinary'
    with staging.open('wb') as writer:
        writer.write(data)
        writer.flush()
        result = await tool.invoke({'action': 'commit', 'write_id': begin.raw_output['write_id']})
        writer.write(b'late background bytes')
        writer.flush()
    assert changes(result)[0]['after_sha256'] == digest(data)
    assert (tmp_path / 'deck.pptx').read_bytes() == data
    replay = await tool.invoke({'action': 'commit', 'write_id': begin.raw_output['write_id']})
    assert not replay.success
    published = await tool.invoke({'path': 'deck.pptx'})
    assert published.success and 'file_changes' not in published.raw_output


@pytest.mark.asyncio
async def test_publish_transaction_checks_current_permission_and_delegated_scope(tmp_path):
    from box_agent.tools.background_delegation import _WriteScopedTool
    allow = True
    class Permissions:
        def check(self, **kwargs):
            return SimpleNamespace(allowed=allow, reason='denied', permission_request=None)
    tool = PublishArtifactTool(tmp_path, permission_engine=Permissions())
    begin = await tool.invoke({'action': 'begin', 'path': 'a.pdf'})
    Path(begin.raw_output['staging_path']).write_bytes(b'pdf')
    allow = False
    result = await tool.invoke({'action': 'commit', 'write_id': begin.raw_output['write_id']})
    assert not result.success and not (tmp_path / 'a.pdf').exists()
    allow = True
    scoped = _WriteScopedTool(tool, str(tmp_path), ('allowed',))
    refused = await scoped.invoke({'action': 'commit', 'write_id': begin.raw_output['write_id']})
    assert not refused.success and 'WRITE_SCOPE' in refused.error
    refused = await scoped.invoke({'action': 'begin', 'path': 'denied.pdf'})
    assert not refused.success and 'WRITE_SCOPE' in refused.error
    await tool.invoke({'action': 'abort', 'write_id': begin.raw_output['write_id']})


@pytest.mark.asyncio
async def test_publish_destination_symlink_change_is_rejected(tmp_path):
    tool = PublishArtifactTool(tmp_path)
    begin = await tool.invoke({'action': 'begin', 'path': 'a.pdf'})
    Path(begin.raw_output['staging_path']).write_bytes(b'pdf')
    (tmp_path / 'peer.pdf').write_bytes(b'peer')
    (tmp_path / 'a.pdf').symlink_to(tmp_path / 'peer.pdf')
    result = await tool.invoke({'action': 'commit', 'write_id': begin.raw_output['write_id']})
    assert not result.success
    assert (tmp_path / 'peer.pdf').read_bytes() == b'peer'


@pytest.mark.asyncio
async def test_publish_rechecks_destination_after_async_sealing(tmp_path, monkeypatch):
    workspace, outside = tmp_path / 'workspace', tmp_path / 'outside'
    (workspace / 'output').mkdir(parents=True)
    tool = PublishArtifactTool(workspace)
    begin = await tool.invoke({'action': 'begin', 'path': 'output/report.pdf'})
    Path(begin.raw_output['staging_path']).write_bytes(b'pdf')
    original, moved = asyncio.to_thread, False
    async def interleave(function, *args, **kwargs):
        nonlocal moved
        result = await original(function, *args, **kwargs)
        if not moved:
            moved = True
            if os.name == 'nt':
                # The seal handle prevents moving its directory on Windows.
                outside.mkdir()
                (workspace / 'output' / 'report.pdf').symlink_to(outside / 'report.pdf')
            else:
                (workspace / 'output').rename(outside)
                (workspace / 'output').symlink_to(outside, target_is_directory=True)
        return result
    monkeypatch.setattr(asyncio, 'to_thread', interleave)
    result = await tool.invoke({'action': 'commit', 'write_id': begin.raw_output['write_id']})
    assert not result.success and 'destination changed' in result.error
    assert list(outside.iterdir()) == []
    assert 'file_changes' not in (result.raw_output or {})
    tool.cleanup_pending_writes()


@pytest.mark.asyncio
@pytest.mark.parametrize('delegated', [False, True])
async def test_publish_rechecks_permissions_and_scope_after_async_sealing(tmp_path, monkeypatch, delegated):
    from box_agent.tools.file_change_receipts import FileWriteInvocationContext
    allow = True
    class Permissions:
        def check(self, **kwargs):
            return SimpleNamespace(allowed=allow, reason='denied', permission_request=None)
    native = PublishArtifactTool(tmp_path, permission_engine=None if delegated else Permissions())
    def validate_scope(target):
        return None if allow else ToolResult(success=False, error='WRITE_SCOPE: scope changed')
    context = FileWriteInvocationContext(validate_write_target=validate_scope) if delegated else None
    begin = await native.invoke({'action': 'begin', 'path': 'allowed/report.pdf'}, context=context)
    Path(begin.raw_output['staging_path']).write_bytes(b'pdf')
    original = asyncio.to_thread
    async def interleave(function, *args, **kwargs):
        nonlocal allow
        result = await original(function, *args, **kwargs)
        allow = False
        return result
    monkeypatch.setattr(asyncio, 'to_thread', interleave)
    result = await native.invoke({'action': 'commit', 'write_id': begin.raw_output['write_id']}, context=context)
    assert not result.success
    assert not (tmp_path / 'allowed/report.pdf').exists()
    assert not list((tmp_path / 'allowed').iterdir())
    native.cleanup_pending_writes()


def test_acp_receipts_carry_session_task_and_turn():
    payload = _tool_result_raw_output({'file_changes_version': 2, 'file_changes': []}, '', None,
                                     session_id='session', task_id='task', turn_id='turn')
    assert payload == {'sessionId': 'session', 'taskId': 'task', 'turnId': 'turn', 'fileChangesVersion': 2, 'fileChanges': []}


@pytest.mark.skipif(not hasattr(os, 'mkfifo'), reason='POSIX FIFO')
def test_native_write_replaces_fifo_without_blocking_for_optional_evidence(tmp_path):
    import select
    import subprocess
    target = tmp_path / 'output.txt'
    os.mkfifo(target)
    source = textwrap.dedent(f"""
        import faulthandler, sys, time
        started = time.monotonic()
        def phase(name):
            print(f'fifo: {{name}} at {{time.monotonic() - started:.3f}}s', file=sys.stderr, flush=True)
        faulthandler.dump_traceback_later(18)
        phase('import-start')
        import asyncio
        from box_agent.tools.file_tools import WriteTool
        faulthandler.cancel_dump_traceback_later()
        phase('import-ready')
        print('READY', flush=True)
        assert sys.stdin.readline() == 'RUN\\n'
        faulthandler.dump_traceback_later(4)
        phase('write-start')
        result = asyncio.run(WriteTool(workspace_dir={str(tmp_path)!r}).invoke(
            {{'path': 'output.txt', 'content': 'own'}}))
        phase('write-finished')
        assert result.success, result.error
        assert 'file_changes' not in (result.raw_output or {{}})
        faulthandler.cancel_dump_traceback_later()
    """)
    child = subprocess.Popen([sys.executable, '-c', source], stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, text=True)
    try:
        # Cold imports have a separate startup bound. The FIFO write itself
        # keeps its original five-second limit and reports its stack if stuck.
        assert select.select([child.stdout], [], [], 20)[0], 'FIFO child import timed out'
        assert child.stdout.readline() == 'READY\n'
        child.communicate('RUN\n', timeout=5)
        assert child.returncode == 0
    finally:
        if child.poll() is None:
            child.kill()
        child.communicate(timeout=5)
    assert target.read_text() == 'own'


@pytest.mark.asyncio
@pytest.mark.parametrize('replace_at_registration', [False, True])
@pytest.mark.parametrize('publish', [False, True])
async def test_acp_wire_binds_actual_write_to_its_original_tool_and_turn(
    tmp_path, monkeypatch, replace_at_registration, publish,
):
    from box_agent import acp

    register = acp.register_artifact_revision
    registrations = []

    def register_once(workspace, context, artifact):
        registrations.append(artifact.rel_path)
        if replace_at_registration:
            (tmp_path / 'own.txt').write_bytes(b'new')
        return register(workspace, context, artifact)

    monkeypatch.setattr(acp, 'register_artifact_revision', register_once)
    if publish:
        (tmp_path / 'own.txt').write_bytes(b'own')
    tool_name = 'publish_artifact' if publish else 'write_file'
    arguments = {'path': 'own.txt'} if publish else {'path': 'own.txt', 'content': 'own'}

    class Connection:
        updates = []
        async def session_update(self, session_id, update, **meta):
            payload = SessionNotification(session_id=session_id, update=update, field_meta=meta or None)
            self.updates.append(payload.update)
    class Model:
        calls = 0
        async def generate_stream(self, messages, tools=None, **kwargs):
            self.calls += 1
            if self.calls == 1:
                yield StreamEvent(type='finish', finish_reason='tool', tool_calls=[
                    ToolCall(id='writer', type='function', function=FunctionCall(name=tool_name, arguments=arguments)),
                ])
            else:
                yield StreamEvent(type='text', delta='done')
                yield StreamEvent(type='finish', finish_reason='stop')
        async def generate(self, messages, tools=None, **kwargs):
            return LLMResponse(content='done', finish_reason='stop')
    config = Config(llm=LLMConfig(api_key='test'), agent=AgentConfig(max_steps=3, workspace_dir=str(tmp_path)),
                    tools=ToolsConfig(enable_sub_agent=False))
    conn = Connection()
    adapter = BoxACPAgent(conn, config, Model(), [], 'system')
    session = await adapter.new_session(**acp_params(SimpleNamespace(cwd=str(tmp_path), field_meta={
        'session_mode': 'code_agent',
    })))
    response = await adapter.prompt(**acp_params(SimpleNamespace(sessionId=session.sessionId, prompt=[{'text': 'write'}], field_meta={})))
    assert response.field_meta['ok'] is True
    start = next(u for u in conn.updates if u.sessionUpdate == 'tool_call' and u.toolCallId == 'writer')
    if publish:
        outputs = [u.rawOutput for u in conn.updates if u.sessionUpdate == 'tool_call_update'
                   and u.toolCallId == 'writer' and isinstance(u.rawOutput, dict)]
        assert registrations == ['own.txt']
        assert any(raw.get('type') == 'artifact' for raw in outputs) is not replace_at_registration
        return
    finish = next(u for u in conn.updates if u.sessionUpdate == 'tool_call_update' and
                  u.toolCallId == 'writer' and isinstance(u.rawOutput, dict) and u.rawOutput.get('fileChangesVersion') == 2)
    assert start.model_dump(by_alias=True)['_meta']['toolName'] == 'write_file'
    assert finish.rawOutput['taskId'] == start.field_meta['taskId']
    assert finish.rawOutput['turnId'] == start.field_meta['turnId']
    assert finish.rawOutput['sessionId'] == session.sessionId
    assert finish.rawOutput['fileChanges'] == [{'path': 'own.txt', 'beforeSha256': None, 'afterSha256': digest(b'own')}]
    assert registrations == ['own.txt']
    if replace_at_registration:
        assert not any(
            isinstance(raw := getattr(update, 'rawOutput', None), dict) and raw.get('type') == 'artifact'
            for update in conn.updates
        )
    else:
        assert finish.rawOutput['type'] == 'artifact'


@pytest.mark.asyncio
@pytest.mark.parametrize('tool_name', ['append_file', 'edit_file'])
@pytest.mark.parametrize('placement', ['primary', 'supporting', 'intermediate', 'scope'])
async def test_acp_native_revisions_keep_delivery_policy_without_workspace_snapshots(
    tmp_path, monkeypatch, tool_name, placement,
):
    from box_agent.artifact_publication import write_metadata
    from box_agent.tools.engine.artifact_results import _snapshot_workspace_signatures

    target = tmp_path / 'report.txt'
    target.write_text('initial', encoding='utf-8')
    (tmp_path / 'extra.txt').write_text('scan cap trigger', encoding='utf-8')
    if placement == 'scope':
        (tmp_path / '.artifact-delivery.json').write_text(
            '{"schema_version":1,"default":"intermediate"}', encoding='utf-8',
        )
    elif placement != 'supporting':
        write_metadata(target, {
            'type': 'artifact' if placement == 'primary' else 'intermediate_asset',
        })
    monkeypatch.setenv('BOX_AGENT_ARTIFACT_SCAN_MAX_FILES', '1')
    assert _snapshot_workspace_signatures(str(tmp_path)) is None

    class Connection:
        def __init__(self):
            self.updates = []

        async def session_update(self, session_id, update, **meta):
            payload = SessionNotification(session_id=session_id, update=update, field_meta=meta or None)
            self.updates.append(payload.update)

    class Model:
        calls = 0

        async def generate_stream(self, messages, tools=None, **kwargs):
            self.calls += 1
            if self.calls in {1, 3}:
                revision = (self.calls + 1) // 2
                arguments = (
                    {'path': 'report.txt', 'content': f' append-{revision}'}
                    if tool_name == 'append_file' else
                    {'path': 'report.txt', 'old_str': 'initial' if revision == 1 else 'revision-1',
                     'new_str': f'revision-{revision}'}
                )
                yield StreamEvent(type='finish', finish_reason='tool', tool_calls=[
                    ToolCall(id=f'writer-{revision}', type='function', function=FunctionCall(
                        name=tool_name, arguments=arguments,
                    )),
                ])
            else:
                yield StreamEvent(type='text', delta='done')
                yield StreamEvent(type='finish', finish_reason='stop')

        async def generate(self, messages, tools=None, **kwargs):
            return LLMResponse(content='done', finish_reason='stop')

    config = Config(
        llm=LLMConfig(api_key='test'),
        agent=AgentConfig(max_steps=3, workspace_dir=str(tmp_path), tool_interface_version=1),
        tools=ToolsConfig(enable_sub_agent=False, enable_todo=False),
    )
    conn = Connection()
    adapter = BoxACPAgent(conn, config, Model(), [], 'system')
    session = await adapter.new_session(**acp_params(SimpleNamespace(cwd=str(tmp_path), field_meta={
        'session_mode': 'code_agent',
    })))
    original_agent = adapter._sessions[session.sessionId].agent
    if tool_name == 'append_file':
        activated = await original_agent.tools['tool_search'].invoke({'tool_names': [tool_name]})
        assert activated.success
    for revision in (1, 2):
        offset = len(conn.updates)
        response = await adapter.prompt(**acp_params(SimpleNamespace(
            sessionId=session.sessionId,
            prompt=[{'text': 'revise the report'}],
            field_meta={'task_id': f'task-{revision}', 'turn_id': f'turn-{revision}'},
        )))
        assert response.field_meta['ok'] is True
        assert adapter._sessions[session.sessionId].agent is original_agent
        writes = [
            update.rawOutput for update in conn.updates[offset:]
            if update.sessionUpdate == 'tool_call_update'
            and update.toolCallId == f'writer-{revision}'
            and isinstance(update.rawOutput, dict)
        ]
        receipt = next(raw for raw in writes if raw.get('fileChangesVersion') == 2)
        assert receipt['sessionId'] == session.sessionId
        assert receipt['taskId'] == f'task-{revision}'
        assert receipt['turnId'] == f'turn-{revision}'
        assert receipt['fileChanges'][0]['afterSha256'] == digest(target.read_bytes())
        artifacts = [raw for raw in writes if raw.get('type') == 'artifact']
        if placement in {'intermediate', 'scope'}:
            assert receipt['type'] == 'intermediate_asset'
            assert artifacts == []
        else:
            # Raw tool results use the existing WriteTool shape; the shared
            # ArtifactEvent adds authoritative producer placement and lineage.
            assert receipt['type'] == 'artifact'
            assert 'placement' not in receipt
            published = [raw for raw in artifacts if 'placement' in raw]
            assert len(published) == 1
            artifact = published[0]
            assert artifact['placement'] == placement
            assert artifact['relPath'] == 'report.txt'
            assert artifact['sessionId'] == receipt['sessionId']
            assert artifact['taskId'] == receipt['taskId']
            assert artifact['turnId'] == receipt['turnId']
            assert artifact['sha256'] == receipt['fileChanges'][0]['afterSha256']


@pytest.mark.asyncio
@pytest.mark.parametrize('tool_name', ['append_file', 'edit_file'])
@pytest.mark.parametrize('outcome', ['noop', 'failure'])
async def test_native_revisions_do_not_deliver_noops_or_failures(tmp_path, tool_name, outcome):
    from box_agent.tools.engine.artifact_results import (
        _detect_tool_artifacts, _snapshot_workspace_signatures,
    )

    target = tmp_path / 'report.txt'
    target.write_bytes(b'initial\r\n')
    (tmp_path / 'directory').mkdir()
    tool = AppendTool(str(tmp_path)) if tool_name == 'append_file' else EditTool(str(tmp_path))
    if tool_name == 'append_file':
        arguments = {'path': 'report.txt' if outcome == 'noop' else 'directory', 'content': ''}
    else:
        arguments = {'path': 'report.txt', 'old_str': 'initial' if outcome == 'noop' else 'missing',
                     'new_str': 'initial'}
    before = _snapshot_workspace_signatures(str(tmp_path))
    result = await tool.invoke(arguments)
    after = _snapshot_workspace_signatures(str(tmp_path))
    assert result.success is (outcome == 'noop')
    assert not (result.raw_output or {}).get('file_changes')
    assert (result.raw_output or {}).get('type') != 'artifact'
    assert after == before
    assert target.read_bytes() == b'initial\r\n'
    assert _detect_tool_artifacts(
        'writer', tool_name, result.content, result.raw_output, before, after, str(tmp_path),
    ) == []


@pytest.mark.asyncio
async def test_empty_append_still_announces_a_new_empty_file(tmp_path):
    result = await AppendTool(str(tmp_path)).invoke({'path': 'empty.txt', 'content': ''})
    assert changes(result) == [{
        'path': 'empty.txt', 'before_sha256': None, 'after_sha256': digest(b''),
    }]
    assert result.raw_output['type'] == 'artifact'
    assert result.raw_output['path'] == str(tmp_path / 'empty.txt')


@pytest.mark.asyncio
async def test_retargeted_image_waits_for_the_new_destination_lock(tmp_path, monkeypatch):
    from box_agent.tools.image_generation_tool import GenerateImageTool
    tool = GenerateImageTool(workspace_dir=str(tmp_path), endpoint='https://example.test/generate')
    monkeypatch.setattr(tool, '_request_image', AsyncMock(return_value=(b'image', 'image/png')))
    original, peer = tmp_path / 'a.png', tmp_path / 'peer.png'
    first, second = destination_lock(original), destination_lock(peer)
    await first.__aenter__()
    await second.__aenter__()
    image = asyncio.create_task(tool.invoke({'prompt': 'image', 'output_path': 'a.png', 'watermark': False}))
    try:
        await asyncio.sleep(0.03)
        original.symlink_to(peer)
        await first.__aexit__(None, None, None)
        await asyncio.sleep(0.03)
        assert not image.done() and not peer.exists()
    finally:
        await second.__aexit__(None, None, None)
        result = await asyncio.wait_for(image, 2)
    assert changes(result)[0]['path'] == 'peer.png'


@pytest.mark.asyncio
async def test_committed_artifact_keeps_its_receipt_when_builder_leaves_side_files(tmp_path):
    tool = PublishArtifactTool(tmp_path)
    begin = await tool.invoke({'action': 'begin', 'path': 'report.pdf'})
    staging = Path(begin.raw_output['staging_path'])
    staging.write_bytes(b'pdf')
    (staging.parent / 'qa.txt').write_text('QA')
    result = await tool.invoke({'action': 'commit', 'write_id': begin.raw_output['write_id']})
    assert changes(result)[0]['after_sha256'] == digest(b'pdf')
    assert (tmp_path / 'report.pdf').read_bytes() == b'pdf'
    pending = await tool.invoke({'action': 'begin', 'path': 'next.pdf'})
    assert tool.cleanup_pending_writes()
    assert not Path(pending.raw_output['staging_path']).parent.exists()

@pytest.mark.asyncio
async def test_append_keeps_legacy_semantics_but_does_not_claim_a_scripts_intervening_bytes(tmp_path, monkeypatch):
    import subprocess
    target = tmp_path / 'a.txt'
    target.write_bytes(b'A')
    original = Path.read_bytes
    def interleaved(path):
        data = original(path)
        if path == target:
            subprocess.run([sys.executable, '-c', 'import sys; open(sys.argv[1], "ab").write(b"P")', str(target)], check=True)
        return data
    monkeypatch.setattr(Path, 'read_bytes', interleaved)
    result = await AppendTool(workspace_dir=str(tmp_path)).invoke({'path': 'a.txt', 'content': 'X'})
    assert result.success
    assert original(target) == b'APX'
    assert not (result.raw_output or {}).get('file_changes')


@pytest.mark.asyncio
async def test_direct_receipts_use_the_canonical_workspace_through_aliases(tmp_path):
    real, alias = tmp_path / 'real', tmp_path / 'alias'
    real.mkdir()
    alias.symlink_to(real, target_is_directory=True)
    (real / 'a.txt').write_text('a')
    append = await AppendTool(workspace_dir=str(alias)).invoke({'path': 'a.txt', 'content': 'b'})
    edit = await EditTool(workspace_dir=str(alias)).invoke({'path': 'a.txt', 'old_str': 'b', 'new_str': 'c'})
    assert changes(append)[0]['path'] == changes(edit)[0]['path'] == 'a.txt'

@pytest.mark.asyncio
@pytest.mark.parametrize('kind', ['write', 'append', 'edit'])
async def test_delegated_writes_through_workspace_aliases_keep_their_scope(tmp_path, kind):
    from box_agent.tools.background_delegation import _WriteScopedTool
    real, alias = tmp_path / 'real', tmp_path / 'alias'
    (real / 'allowed').mkdir(parents=True)
    alias.symlink_to(real, target_is_directory=True)
    (real / 'allowed/a.txt').write_text('a')
    cls = {'write': WriteTool, 'append': AppendTool, 'edit': EditTool}[kind]
    tool = _WriteScopedTool(cls(workspace_dir=str(alias)), str(alias), ('allowed',))
    arguments = {'path': 'allowed/a.txt', **({'old_str': 'a', 'new_str': 'b'} if kind == 'edit' else {'content': 'b'})}
    assert changes(await tool.invoke(arguments))[0]['path'] == 'allowed/a.txt'


def test_parse_change_checkpoint_target_validates_boundaries(tmp_path):
    from box_agent.tools.file_change_receipts import (
        MAX_CHECKPOINT_FILE_BYTES,
        parse_change_checkpoint_target,
    )

    workspace = tmp_path / 'workspace'
    checkpoint = tmp_path / 'checkpoint'
    workspace.mkdir()
    checkpoint.mkdir()

    target = parse_change_checkpoint_target(
        {'change_checkpoint': {'version': 1, 'checkpoint_dir': str(checkpoint)}},
        workspace,
    )
    assert target is not None
    assert target.checkpoint_dir == checkpoint.resolve()
    assert target.workspace_dir == workspace.resolve()
    assert target.max_file_bytes == MAX_CHECKPOINT_FILE_BYTES

    capped = parse_change_checkpoint_target(
        {'change_checkpoint': {'version': 1, 'checkpoint_dir': str(checkpoint), 'max_file_bytes': 128}},
        workspace,
    )
    assert capped is not None and capped.max_file_bytes == 128

    inside_ws = workspace / 'nested-cp'
    inside_ws.mkdir()
    symlink_cp = tmp_path / 'symlink-cp'
    symlink_cp.symlink_to(checkpoint, target_is_directory=True)

    for invalid_meta in [
        None,
        {},
        {'change_checkpoint': {'version': 2, 'checkpoint_dir': str(checkpoint)}},
        {'change_checkpoint': {'version': True, 'checkpoint_dir': str(checkpoint)}},
        {'change_checkpoint': {'version': 1, 'checkpoint_dir': 'relative/path'}},
        {'change_checkpoint': {'version': 1, 'checkpoint_dir': str(tmp_path / 'missing')}},
        {'change_checkpoint': {'version': 1, 'checkpoint_dir': str(workspace)}},
        {'change_checkpoint': {'version': 1, 'checkpoint_dir': str(inside_ws)}},
        {'change_checkpoint': {'version': 1, 'checkpoint_dir': str(tmp_path)}},
        {'change_checkpoint': {'version': 1, 'checkpoint_dir': str(symlink_cp)}},
    ]:
        assert parse_change_checkpoint_target(invalid_meta, workspace) is None


@pytest.mark.asyncio
async def test_on_demand_checkpoint_captures_first_write_wins_and_respects_limits(tmp_path):
    from box_agent.tools.file_change_receipts import (
        ChangeCheckpointTarget,
        reset_change_checkpoint,
        set_change_checkpoint,
    )

    workspace = tmp_path / 'workspace'
    checkpoint = tmp_path / 'checkpoint'
    workspace.mkdir()
    checkpoint.mkdir()
    (workspace / 'existing.txt').write_text('v0', encoding='utf-8')
    (workspace / 'oversized.txt').write_bytes(b'x' * 200)

    token = set_change_checkpoint(
        ChangeCheckpointTarget(
            checkpoint_dir=checkpoint.resolve(),
            workspace_dir=workspace.resolve(),
            max_file_bytes=64,
        )
    )
    try:
        writer = WriteTool(workspace_dir=str(workspace))
        appender = AppendTool(workspace_dir=str(workspace))
        editor = EditTool(workspace_dir=str(workspace))

        # Multiple writes to an existing file keep the pre-turn v0 snapshot.
        assert (await editor.invoke({'path': 'existing.txt', 'old_str': 'v0', 'new_str': 'v1'})).success
        assert (await appender.invoke({'path': 'existing.txt', 'content': '-v2'})).success
        assert (await writer.invoke({'path': 'existing.txt', 'content': 'v3'})).success
        assert (checkpoint / 'before' / 'existing.txt').read_text(encoding='utf-8') == 'v0'

        # Newly created file stays absent from before/ even after later edits in the same turn.
        assert (await writer.invoke({'path': 'new.txt', 'content': 'first'})).success
        assert (await appender.invoke({'path': 'new.txt', 'content': '-second'})).success
        assert (await editor.invoke({'path': 'new.txt', 'old_str': 'first', 'new_str': 'third'})).success
        assert not (checkpoint / 'before' / 'new.txt').exists()

        # Oversized pre-existing file skips before/ without failing writes, and subsequent
        # smaller rewrites do not backfill an intermediate before/ snapshot.
        assert (await writer.invoke({'path': 'oversized.txt', 'content': 'small'})).success
        assert (await editor.invoke({'path': 'oversized.txt', 'old_str': 'small', 'new_str': 'tiny'})).success
        assert not (checkpoint / 'before' / 'oversized.txt').exists()

        # Staged write and publish_artifact commit also capture before/.
        (workspace / 'staged.txt').write_text('staged-v0', encoding='utf-8')
        staged = StagedFileWriteTool(workspace_dir=str(workspace))
        begin = await staged.invoke({'action': 'begin', 'path': 'staged.txt', 'expected_chunks': 1})
        write_id = begin.raw_output['write_id']
        assert (await staged.invoke({'action': 'append_text', 'write_id': write_id, 'chunk_index': 0, 'content': 'staged-v1'})).success
        assert (await staged.invoke({'action': 'commit', 'write_id': write_id})).success
        assert (checkpoint / 'before' / 'staged.txt').read_text(encoding='utf-8') == 'staged-v0'

        (workspace / 'deliverable.txt').write_text('doc-v0', encoding='utf-8')
        pub = PublishArtifactTool(workspace)
        pub_begin = await pub.invoke({'action': 'begin', 'path': 'deliverable.txt'})
        Path(pub_begin.raw_output['staging_path']).write_text('doc-v1', encoding='utf-8')
        assert (await pub.invoke({'action': 'commit', 'write_id': pub_begin.raw_output['write_id']})).success
        assert (checkpoint / 'before' / 'deliverable.txt').read_text(encoding='utf-8') == 'doc-v0'
    finally:
        reset_change_checkpoint(token)


@pytest.mark.asyncio
async def test_on_demand_checkpoint_capture_failure_never_blocks_writes_or_records_intermediate(
    tmp_path, monkeypatch,
):
    from box_agent.tools import file_change_receipts as receipts

    workspace = tmp_path / 'workspace'
    checkpoint = tmp_path / 'checkpoint'
    workspace.mkdir()
    checkpoint.mkdir()
    (workspace / 'doc.txt').write_text('v0', encoding='utf-8')

    fail_first = {'fail': True}
    real_prepare = receipts._prepare_before_destination

    def flaky_prepare(cp, rel):
        if fail_first['fail']:
            fail_first['fail'] = False
            raise OSError('simulated disk full')
        return real_prepare(cp, rel)

    monkeypatch.setattr(receipts, '_prepare_before_destination', flaky_prepare)
    token = receipts.set_change_checkpoint(
        receipts.ChangeCheckpointTarget(
            checkpoint_dir=checkpoint.resolve(),
            workspace_dir=workspace.resolve(),
        )
    )
    try:
        editor = EditTool(workspace_dir=str(workspace))
        assert (await editor.invoke({'path': 'doc.txt', 'old_str': 'v0', 'new_str': 'v1'})).success
        assert (await editor.invoke({'path': 'doc.txt', 'old_str': 'v1', 'new_str': 'v2'})).success
        assert (workspace / 'doc.txt').read_text(encoding='utf-8') == 'v2'
        # Second edit must not capture intermediate v1 as pre-turn state.
        assert not (checkpoint / 'before' / 'doc.txt').exists()
    finally:
        receipts.reset_change_checkpoint(token)


@pytest.mark.asyncio
async def test_acp_advertises_change_checkpoint_capability_and_scopes_turn_capture(tmp_path):
    from box_agent.tools.file_change_receipts import get_change_checkpoint

    workspace = tmp_path / 'workspace'
    checkpoint = tmp_path / 'checkpoint'
    workspace.mkdir()
    checkpoint.mkdir()
    (workspace / 'note.txt').write_text('before-turn', encoding='utf-8')

    class Connection:
        def __init__(self):
            self.updates = []

        async def session_update(self, session_id, update, **meta):
            self.updates.append(update)

    class Model:
        def __init__(self):
            self.calls = 0

        async def generate_stream(self, messages, tools=None, **kwargs):
            self.calls += 1
            if self.calls == 1:
                yield StreamEvent(type='finish', finish_reason='tool', tool_calls=[
                    ToolCall(id='edit-1', type='function', function=FunctionCall(name='edit_file', arguments={
                        'path': 'note.txt', 'old_str': 'before-turn', 'new_str': 'after-turn',
                    })),
                ])
            else:
                yield StreamEvent(type='text', delta='done')
                yield StreamEvent(type='finish', finish_reason='stop')

        async def generate(self, messages, tools=None, **kwargs):
            return LLMResponse(content='done', finish_reason='stop')

    config = Config(
        llm=LLMConfig(api_key='test'),
        agent=AgentConfig(max_steps=3, workspace_dir=str(workspace)),
        tools=ToolsConfig(enable_sub_agent=False),
    )
    conn = Connection()
    adapter = BoxACPAgent(conn, config, Model(), [], 'system')
    session = await adapter.new_session(**acp_params(SimpleNamespace(
        cwd=str(workspace),
        field_meta={'session_mode': 'code_agent', 'session_id': 'cp-session'},
    )))
    assert session.field_meta['capabilities']['changeCheckpointVersions'] == [1]

    response = await adapter.prompt(**acp_params(SimpleNamespace(
        sessionId=session.sessionId,
        prompt=[{'text': 'edit note'}],
        field_meta={
            'change_checkpoint': {'version': 1, 'checkpoint_dir': str(checkpoint)},
        },
    )))
    assert response.field_meta['ok'] is True
    assert get_change_checkpoint() is None
    assert (checkpoint / 'before' / 'note.txt').read_text(encoding='utf-8') == 'before-turn'
    assert (workspace / 'note.txt').read_text(encoding='utf-8') == 'after-turn'


@pytest.mark.asyncio
async def test_failed_email_extract_on_existing_file_does_not_suppress_later_before_snapshot(tmp_path):
    from email.message import EmailMessage
    from box_agent.tools.file.email_tool import ExtractEmailAttachmentTool
    from box_agent.tools.file_change_receipts import (
        ChangeCheckpointTarget,
        reset_change_checkpoint,
        set_change_checkpoint,
    )

    workspace = tmp_path / 'workspace'
    checkpoint = tmp_path / 'checkpoint'
    workspace.mkdir()
    checkpoint.mkdir()

    msg = EmailMessage()
    msg['Subject'] = 'Test'
    msg['From'] = 'a@example.com'
    msg['To'] = 'b@example.com'
    msg.set_content('body')
    msg.add_attachment(b'attachment-bytes', maintype='application', subtype='octet-stream', filename='report.bin')
    (workspace / 'mail.eml').write_bytes(msg.as_bytes())
    (workspace / 'existing.bin').write_bytes(b'original-existing')

    token = set_change_checkpoint(
        ChangeCheckpointTarget(
            checkpoint_dir=checkpoint.resolve(),
            workspace_dir=workspace.resolve(),
        )
    )
    try:
        extractor = ExtractEmailAttachmentTool(workspace_dir=str(workspace))
        # Fails because existing.bin already exists; must not mark existing.bin as newly created.
        failed = await extractor.invoke({
            'path': 'mail.eml',
            'attachment_index': 1,
            'output_path': 'existing.bin',
        })
        assert not failed.success
        assert (await WriteTool(workspace_dir=str(workspace)).invoke({
            'path': 'existing.bin',
            'content': 'overwritten',
        })).success
        assert (checkpoint / 'before' / 'existing.bin').read_bytes() == b'original-existing'

        # Succeeds for a brand-new output; later edit in same turn must keep before/ absent.
        created = await extractor.invoke({
            'path': 'mail.eml',
            'attachment_index': 1,
            'output_path': 'fresh.bin',
        })
        assert created.success
        assert (await WriteTool(workspace_dir=str(workspace)).invoke({
            'path': 'fresh.bin',
            'content': 'edited-fresh',
        })).success
        assert not (checkpoint / 'before' / 'fresh.bin').exists()
    finally:
        reset_change_checkpoint(token)


def test_parse_change_checkpoint_target_reason_codes_and_trailing_space(tmp_path):
    from box_agent.tools.file_change_receipts import parse_change_checkpoint_target_with_reason

    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    trailing_cp = tmp_path / 'checkpoint '
    trailing_cp.mkdir()

    target, reason = parse_change_checkpoint_target_with_reason(
        {'change_checkpoint': {'version': 1, 'checkpoint_dir': str(trailing_cp)}},
        workspace,
    )
    assert reason is None
    assert target is not None
    assert target.checkpoint_dir == trailing_cp.resolve()

    inside_ws = workspace / 'nested-cp'
    inside_ws.mkdir()
    symlink_cp = tmp_path / 'symlink-cp'
    symlink_cp.symlink_to(trailing_cp, target_is_directory=True)

    assert parse_change_checkpoint_target_with_reason({}, workspace) == (None, None)
    assert parse_change_checkpoint_target_with_reason({'change_checkpoint': 'bad'}, workspace) == (None, 'invalid_payload')
    assert parse_change_checkpoint_target_with_reason(
        {'change_checkpoint': {'version': 2, 'checkpoint_dir': str(trailing_cp)}}, workspace,
    ) == (None, 'unsupported_version')
    assert parse_change_checkpoint_target_with_reason(
        {'change_checkpoint': {'version': 1, 'checkpoint_dir': '   '}}, workspace,
    ) == (None, 'empty_dir')
    assert parse_change_checkpoint_target_with_reason(
        {'change_checkpoint': {'version': 1, 'checkpoint_dir': 'relative/cp'}}, workspace,
    ) == (None, 'relative_dir')
    assert parse_change_checkpoint_target_with_reason(
        {'change_checkpoint': {'version': 1, 'checkpoint_dir': str(symlink_cp)}}, workspace,
    ) == (None, 'symlink_dir')
    assert parse_change_checkpoint_target_with_reason(
        {'change_checkpoint': {'version': 1, 'checkpoint_dir': str(tmp_path / 'missing')}}, workspace,
    ) == (None, 'missing_or_not_dir')
    assert parse_change_checkpoint_target_with_reason(
        {'change_checkpoint': {'version': 1, 'checkpoint_dir': str(inside_ws)}}, workspace,
    ) == (None, 'overlaps_workspace')
    assert parse_change_checkpoint_target_with_reason(
        {'change_checkpoint': {'version': 1, 'checkpoint_dir': str(tmp_path)}}, workspace,
    ) == (None, 'overlaps_workspace')


@pytest.mark.asyncio
async def test_unreadable_first_write_records_path_and_blocks_intermediate_snapshot(tmp_path, monkeypatch):
    from box_agent.tools import file_change_receipts as receipts

    workspace = tmp_path / 'workspace'
    checkpoint = tmp_path / 'checkpoint'
    workspace.mkdir()
    checkpoint.mkdir()
    target = workspace / 'secret.txt'
    target.write_text('v0', encoding='utf-8')

    real_os_open = os.open
    fail_once = {'active': True}

    def flaky_os_open(path, *args, **kwargs):
        if Path(path).resolve() == target.resolve() and fail_once['active']:
            fail_once['active'] = False
            raise PermissionError('simulated unreadable pre-existing file')
        return real_os_open(path, *args, **kwargs)

    monkeypatch.setattr(receipts.os, 'open', flaky_os_open)
    token = receipts.set_change_checkpoint(
        receipts.ChangeCheckpointTarget(
            checkpoint_dir=checkpoint.resolve(),
            workspace_dir=workspace.resolve(),
        )
    )
    try:
        writer = WriteTool(workspace_dir=str(workspace))
        # First write cannot read v0 (PermissionError), still succeeds atomically -> writes v1.
        assert (await writer.invoke({'path': 'secret.txt', 'content': 'v1'})).success
        # Second write in the same turn must NOT backfill intermediate v1 into before/.
        assert (await writer.invoke({'path': 'secret.txt', 'content': 'v2'})).success
        assert target.read_text(encoding='utf-8') == 'v2'
        assert not (checkpoint / 'before' / 'secret.txt').exists()
    finally:
        receipts.reset_change_checkpoint(token)


@pytest.mark.asyncio
async def test_case_insensitive_checkpoint_dedup_prevents_intermediate_backfill(tmp_path):
    from box_agent.tools.file_change_receipts import (
        ChangeCheckpointTarget,
        acapture_before_bytes,
        reset_change_checkpoint,
        set_change_checkpoint,
    )

    workspace = tmp_path / 'workspace'
    checkpoint = tmp_path / 'checkpoint'
    workspace.mkdir()
    checkpoint.mkdir()

    token = set_change_checkpoint(
        ChangeCheckpointTarget(
            checkpoint_dir=checkpoint.resolve(),
            workspace_dir=workspace.resolve(),
            case_insensitive=True,
        )
    )
    try:
        # First write creates report.txt (absent before turn).
        await acapture_before_bytes(workspace / 'report.txt', None)
        # Second write in same turn references Report.txt with different casing.
        await acapture_before_bytes(workspace / 'Report.txt', b'intermediate-v1')
        assert not (checkpoint / 'before' / 'report.txt').exists()
        assert not (checkpoint / 'before' / 'Report.txt').exists()
    finally:
        reset_change_checkpoint(token)


@pytest.mark.asyncio
async def test_checkpoint_ignores_root_staging_only_and_runs_io_off_event_loop(tmp_path, monkeypatch):
    import threading
    from box_agent.tools import file_change_receipts as receipts

    workspace = tmp_path / 'workspace'
    checkpoint = tmp_path / 'checkpoint'
    workspace.mkdir()
    checkpoint.mkdir()

    (workspace / '.box-agent-staging').mkdir()
    (workspace / '.box-agent-staging' / 'tmp.txt').write_text('root-staging', encoding='utf-8')
    (workspace / 'reports' / '.box-agent-staging').mkdir(parents=True)
    (workspace / 'reports' / '.box-agent-staging' / 'keep.txt').write_text('nested-user', encoding='utf-8')
    (workspace / 'doc.txt').write_text('v0', encoding='utf-8')

    loop_thread_id = threading.get_ident()
    observed_threads: list[int] = []
    real_before_write_sync = receipts._before_write_sync
    real_capture_sync = receipts._capture_before_bytes_sync

    def spy_before_write_sync(path, checkpoint_arg):
        observed_threads.append(threading.get_ident())
        return real_before_write_sync(path, checkpoint_arg)

    def spy_capture_sync(checkpoint_arg, path, original):
        observed_threads.append(threading.get_ident())
        return real_capture_sync(checkpoint_arg, path, original)

    monkeypatch.setattr(receipts, '_before_write_sync', spy_before_write_sync)
    monkeypatch.setattr(receipts, '_capture_before_bytes_sync', spy_capture_sync)

    token = receipts.set_change_checkpoint(
        receipts.ChangeCheckpointTarget(
            checkpoint_dir=checkpoint.resolve(),
            workspace_dir=workspace.resolve(),
        )
    )
    try:
        await receipts.abefore_write(workspace / 'doc.txt')
        await receipts.acapture_before_bytes(workspace / '.box-agent-staging' / 'tmp.txt', b'root-staging')
        await receipts.acapture_before_bytes(workspace / 'reports' / '.box-agent-staging' / 'keep.txt', b'nested-user')

        assert len(observed_threads) == 3
        assert all(tid != loop_thread_id for tid in observed_threads)
        assert (checkpoint / 'before' / 'doc.txt').read_text(encoding='utf-8') == 'v0'
        assert not (checkpoint / 'before' / '.box-agent-staging' / 'tmp.txt').exists()
        assert (checkpoint / 'before' / 'reports' / '.box-agent-staging' / 'keep.txt').read_text(encoding='utf-8') == 'nested-user'
    finally:
        receipts.reset_change_checkpoint(token)


@pytest.mark.asyncio
async def test_acp_resume_and_load_advertise_change_checkpoint_and_warn_on_invalid_meta(tmp_path, monkeypatch):
    from box_agent import acp as acp_module

    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    nested_cp = workspace / 'nested-cp'
    nested_cp.mkdir()

    class Connection:
        def __init__(self):
            self.updates = []

        async def session_update(self, session_id, update, **meta):
            self.updates.append(update)

    class Model:
        async def generate_stream(self, messages, tools=None, **kwargs):
            yield StreamEvent(type='text', delta='ok')
            yield StreamEvent(type='finish', finish_reason='stop')

        async def generate(self, messages, tools=None, **kwargs):
            return LLMResponse(content='ok', finish_reason='stop')

    warnings: list[str] = []
    real_warn = acp_module.log.warn

    def spy_warn(event, **kwargs):
        warnings.append(f'{event}:{kwargs.get("message", "")}')
        return real_warn(event, **kwargs)

    monkeypatch.setattr(acp_module.log, 'warn', spy_warn)

    config = Config(
        llm=LLMConfig(api_key='test'),
        agent=AgentConfig(max_steps=2, workspace_dir=str(workspace)),
        tools=ToolsConfig(enable_sub_agent=False),
    )
    adapter = BoxACPAgent(Connection(), config, Model(), [], 'system')
    created = await adapter.new_session(**acp_params(SimpleNamespace(
        cwd=str(workspace),
        field_meta={'session_mode': 'code_agent', 'session_id': 'cap-session'},
    )))
    assert created.field_meta['capabilities']['changeCheckpointVersions'] == [1]

    # Prompt with overlapping checkpoint_dir should warn with reason code and still succeed.
    prompt_res = await adapter.prompt(**acp_params(SimpleNamespace(
        sessionId=created.sessionId,
        prompt=[{'text': 'hi'}],
        field_meta={'change_checkpoint': {'version': 1, 'checkpoint_dir': str(nested_cp)}},
    )))
    assert prompt_res.field_meta['ok'] is True
    assert any('overlaps_workspace' in w for w in warnings)

    # Release writer lock before resuming/loading on fresh adapter instances.
    adapter._sessions[created.sessionId].agent.session_log.close()

    # Resume and load on a fresh adapter instance both advertise change_checkpoint_versions: [1].
    adapter2 = BoxACPAgent(Connection(), config, Model(), [], 'system')
    resumed = await adapter2.resume_session(**acp_params(SimpleNamespace(
        sessionId=created.sessionId,
        cwd=str(workspace),
        field_meta={'session_mode': 'code_agent'},
    )))
    assert resumed.field_meta['capabilities']['changeCheckpointVersions'] == [1]
    adapter2._sessions[created.sessionId].agent.session_log.close()

    adapter3 = BoxACPAgent(Connection(), config, Model(), [], 'system')
    loaded = await adapter3.load_session(**acp_params(SimpleNamespace(
        sessionId=created.sessionId,
        cwd=str(workspace),
        field_meta={'session_mode': 'code_agent'},
    )))
    assert loaded.field_meta['capabilities']['changeCheckpointVersions'] == [1]
    adapter3._sessions[created.sessionId].agent.session_log.close()


@pytest.mark.asyncio
async def test_cancellation_during_async_checkpoint_aborts_before_backup_or_commit(tmp_path, monkeypatch):
    import threading
    from box_agent.tools import file_change_receipts as receipts
    from box_agent.tools import image_generation_tool as img_mod
    from box_agent.tools.base import bind_tool_cancellation

    workspace = tmp_path / 'workspace'
    checkpoint = tmp_path / 'checkpoint'
    workspace.mkdir()
    checkpoint.mkdir()

    def make_blocker(real_fn):
        entered = threading.Event()
        release = threading.Event()

        def wrapped(*args, **kwargs):
            entered.set()
            assert release.wait(timeout=5)
            return real_fn(*args, **kwargs)

        return entered, release, wrapped

    async def run_cancelled_during_checkpoint(coro_factory, entered: threading.Event, release: threading.Event):
        cancelled = {'flag': False}
        with bind_tool_cancellation(lambda: cancelled['flag']):
            task = asyncio.create_task(coro_factory())
            await asyncio.to_thread(entered.wait, 5)
            assert entered.is_set()
            cancelled['flag'] = True
            release.set()
            return await task

    real_before_write_sync = receipts._before_write_sync
    real_capture_sync = receipts._capture_before_bytes_sync

    token = receipts.set_change_checkpoint(
        receipts.ChangeCheckpointTarget(
            checkpoint_dir=checkpoint.resolve(),
            workspace_dir=workspace.resolve(),
        )
    )
    try:
        # 1) WriteTool._commit
        write_target = workspace / 'write.txt'
        write_target.write_text('v0', encoding='utf-8')
        entered, release, blocked_before = make_blocker(real_before_write_sync)
        monkeypatch.setattr(receipts, '_before_write_sync', blocked_before)
        writer = WriteTool(workspace_dir=str(workspace))
        res = await run_cancelled_during_checkpoint(
            lambda: writer.invoke({'path': 'write.txt', 'content': 'v1'}),
            entered,
            release,
        )
        assert not res.success
        assert (res.raw_output or {}).get('code') == 'TOOL_EXECUTION_CANCELLED'
        assert write_target.read_text(encoding='utf-8') == 'v0'
        assert not list(workspace.glob('*write.txt*bak*'))
        assert not list(workspace.glob('*.tmp*'))

        # 2) StagedFileWriteTool._commit
        staged_target = workspace / 'staged.txt'
        staged_target.write_text('staged-v0', encoding='utf-8')
        staged = StagedFileWriteTool(workspace_dir=str(workspace))
        begin = await staged.invoke({'action': 'begin', 'path': 'staged.txt', 'expected_chunks': 1})
        write_id = begin.raw_output['write_id']
        assert (await staged.invoke({'action': 'append_text', 'write_id': write_id, 'chunk_index': 0, 'content': 'staged-v1'})).success
        entered, release, blocked_before = make_blocker(real_before_write_sync)
        monkeypatch.setattr(receipts, '_before_write_sync', blocked_before)
        res = await run_cancelled_during_checkpoint(
            lambda: staged.invoke({'action': 'commit', 'write_id': write_id}),
            entered,
            release,
        )
        assert not res.success
        assert (res.raw_output or {}).get('code') == 'TOOL_EXECUTION_CANCELLED'
        assert staged_target.read_text(encoding='utf-8') == 'staged-v0'
        assert not list(workspace.glob('*staged.txt*bak*'))

        # 3) PublishArtifactTool._execute
        pub_target = workspace / 'deliverable.txt'
        pub_target.write_text('doc-v0', encoding='utf-8')
        pub = PublishArtifactTool(workspace)
        pub_begin = await pub.invoke({'action': 'begin', 'path': 'deliverable.txt'})
        Path(pub_begin.raw_output['staging_path']).write_text('doc-v1', encoding='utf-8')
        entered, release, blocked_before = make_blocker(real_before_write_sync)
        monkeypatch.setattr(receipts, '_before_write_sync', blocked_before)
        res = await run_cancelled_during_checkpoint(
            lambda: pub.invoke({'action': 'commit', 'write_id': pub_begin.raw_output['write_id']}),
            entered,
            release,
        )
        assert not res.success
        assert (res.raw_output or {}).get('code') == 'TOOL_EXECUTION_CANCELLED'
        assert pub_target.read_text(encoding='utf-8') == 'doc-v0'
        assert not list(workspace.glob('.*.commit-*'))

        # 4) GenerateImageTool.execute
        img_target = workspace / 'pic.png'
        img_target.write_bytes(b'orig-img')
        img_tool = img_mod.GenerateImageTool(
            workspace_dir=str(workspace),
            endpoint='https://example.invalid/images',
        )
        monkeypatch.setattr(img_tool, '_requires_billing', lambda endpoint: False)
        monkeypatch.setattr(img_tool, '_request_image', AsyncMock(return_value=(b'new-img', 'image/png')))
        monkeypatch.setattr(img_mod, 'apply_text_watermark', lambda data, mime, text, visible=False: (data, {'applied': False, 'metadata_applied': False}))
        entered, release, blocked_before = make_blocker(real_before_write_sync)
        monkeypatch.setattr(receipts, '_before_write_sync', blocked_before)
        res = await run_cancelled_during_checkpoint(
            lambda: img_tool.invoke({'prompt': 'draw', 'output_path': 'pic.png', 'publish_artifact': False}),
            entered,
            release,
        )
        assert not res.success
        assert (res.raw_output or {}).get('code') == 'TOOL_EXECUTION_CANCELLED'
        assert img_target.read_bytes() == b'orig-img'

        # 5) AppendTool.execute
        append_target = workspace / 'append.txt'
        append_target.write_text('a0', encoding='utf-8')
        entered, release, blocked_capture = make_blocker(real_capture_sync)
        monkeypatch.setattr(receipts, '_capture_before_bytes_sync', blocked_capture)
        appender = AppendTool(workspace_dir=str(workspace))
        res = await run_cancelled_during_checkpoint(
            lambda: appender.invoke({'path': 'append.txt', 'content': '-a1'}),
            entered,
            release,
        )
        assert not res.success
        assert (res.raw_output or {}).get('code') == 'TOOL_EXECUTION_CANCELLED'
        assert append_target.read_text(encoding='utf-8') == 'a0'
        assert not list(workspace.glob('*append.txt*bak*'))

        # 6) EditTool.execute
        edit_target = workspace / 'edit.txt'
        edit_target.write_text('e0', encoding='utf-8')
        entered, release, blocked_capture = make_blocker(real_capture_sync)
        monkeypatch.setattr(receipts, '_capture_before_bytes_sync', blocked_capture)
        editor = EditTool(workspace_dir=str(workspace))
        res = await run_cancelled_during_checkpoint(
            lambda: editor.invoke({'path': 'edit.txt', 'old_str': 'e0', 'new_str': 'e1'}),
            entered,
            release,
        )
        assert not res.success
        assert (res.raw_output or {}).get('code') == 'TOOL_EXECUTION_CANCELLED'
        assert edit_target.read_text(encoding='utf-8') == 'e0'
        assert not list(workspace.glob('*edit.txt*bak*'))
    finally:
        receipts.reset_change_checkpoint(token)


def test_is_case_insensitive_dir_probes_same_volume_ancestors_for_numeric_leaf(tmp_path, monkeypatch):
    from box_agent.tools import file_change_receipts as receipts

    numeric_leaf = tmp_path / 'workspace' / '12345'
    numeric_leaf.mkdir(parents=True)

    monkeypatch.setattr(receipts.os.path, 'normcase', lambda value: value)
    monkeypatch.setattr(receipts.sys, 'platform', 'darwin')
    monkeypatch.setattr(receipts.os.path, 'samefile', lambda a, b: False)

    assert receipts._is_case_insensitive_dir(numeric_leaf) is False

    monkeypatch.setattr(receipts.os.path, 'samefile', lambda a, b: True)
    assert receipts._is_case_insensitive_dir(numeric_leaf) is True


