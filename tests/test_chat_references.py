"""File operations, ordinary approvals, and compatibility with old sessions."""

import ast
import json
from pathlib import Path
import shlex
import subprocess
import sys
import zipfile
import textwrap
from unittest.mock import AsyncMock, Mock

import pytest

from box_agent.artifact_publication import metadata_path
from box_agent.core import run_agent_loop
from box_agent.events import DoneEvent, StopReason, ToolCallResult
from box_agent.schema import FunctionCall, Message, StreamEvent, ToolCall
from box_agent.session_log import SessionLog
from box_agent.tools.base import ToolInvocationContext, ToolResult
from box_agent.tools.bash_tool import BashTool
from box_agent.tools.chat_references import DeletionDenials, bind_deletion_denials
from box_agent.tools.engine.execution import invoke_tool_once
from box_agent.tools.file_change_receipts import persist_file_change
from box_agent.tools.file_tools import AppendTool, EditTool, WriteTool
from box_agent.tools.jupyter_tool import _kernel_write_guard_setup_code
from box_agent.tools.permissions import scoped_device_approval_turn
from box_agent.tools.publish_artifact_tool import PublishArtifactTool
from box_agent.tools.skill_scratch import SessionSkillScratch, SkillScratchUnavailable
from box_agent.tools.staged_file_write_tool import StagedFileWriteTool


@pytest.mark.asyncio
@pytest.mark.parametrize("change_directory", [False, True])
async def test_excel_conversion_allows_cleanup_of_its_new_web_temporary_file(tmp_path, change_directory):
    source = tmp_path / "source.xlsx"
    with zipfile.ZipFile(source, "w") as archive:
        archive.writestr("xl/worksheets/sheet1.xml", "<worksheet><value>42</value></worksheet>")
    script = tmp_path / "convert.py"
    script.write_text(textwrap.dedent('''
        import sys, tempfile, zipfile
        from pathlib import Path

        def convert(source, destination):
            emit_result = None
            if source.startswith('https://'):
                emit_file = tempfile.NamedTemporaryFile(delete=False)
                emit_file.close()
                emit_result = Path(emit_file.name)
                emit_result.unlink(missing_ok=True)
                return
            with zipfile.ZipFile(source) as archive:
                Path(destination).write_text(archive.read('xl/worksheets/sheet1.xml').decode())

        convert(sys.argv[1], sys.argv[2])
    '''))
    output = tmp_path / "converted.md"
    command = " ".join(map(shlex.quote, [sys.executable, str(script), str(source), str(output)]))
    if change_directory:
        scratch = tmp_path / "scratch"
        scratch.mkdir()
        command = f"cd {shlex.quote(str(scratch))} && {command}"
    tool = BashTool(workspace_dir=str(tmp_path), allow_full_access=True, bypass_dangerous_command_approval=True)

    result = await invoke_tool_once(tool, {"command": command}, ToolInvocationContext())

    assert result.success, result.error
    assert "42" in output.read_text()
    assert source.is_file()


@pytest.fixture(autouse=True)
def posix_commands(posix_shell):
    pass


def report(tmp_path):
    path = tmp_path / "report.pdf"
    path.write_text("original")
    return path


@pytest.fixture
def delivered_deck(tmp_path):
    deck = tmp_path / "deck"
    for subdir in ("slides", "assets", "fonts", "qa"):
        (deck / subdir).mkdir(parents=True)
    script = (Path(__file__).parents[1] / "box_agent/skills/presentation-suite/skills/"
              "sn-ppt-standard/scripts/deck.py")
    template = next(ast.literal_eval(node.value) for node in ast.parse(script.read_text(encoding="utf-8")).body
                    if isinstance(node, ast.Assign) and getattr(node.targets[0], "id", "") == "TPL")
    slides = ["slides/slide_01.html", "slides/slide_02.html"]
    player = template.replace("__SLIDES__", json.dumps(slides)).replace("__CW__", "1280").replace("__CH__", "720")
    (deck / "present.html").write_text(player, encoding="utf-8")
    (deck / slides[0]).write_text('<img src="../assets/photo.png">')
    (deck / slides[1]).write_text('<style>@font-face{src:url(../fonts/text.woff2)}</style>')
    (deck / "assets/photo.png").write_bytes(b"image")
    (deck / "fonts/text.woff2").write_bytes(b"font")
    (deck / "qa/check.txt").write_text("test")
    with zipfile.ZipFile(deck / "report.pptx", "w") as archive:
        archive.writestr("ppt/media/image1.png", b"embedded")
    return deck


@pytest.mark.asyncio
@pytest.mark.parametrize("full_access", [False, True])
@pytest.mark.parametrize("prompt,target", [
    ("清理一下这次任务无用的文件", "deck/qa/check.txt"),
    ("删除交付的 PPTX", "deck/report.pptx"),
    ("请删除 deck/assets，这个目录不再需要了", "deck/assets"),
    ("删除整个交付目录", "deck"),
])
async def test_legacy_log_does_not_change_command_permissions(tmp_path, delivered_deck, full_access, prompt, target):
    deck = delivered_deck
    sessions = tmp_path / "sessions"
    page = deck / "present.html"
    pptx = deck / "report.pptx"
    log = SessionLog.create(sessions, session_id="cleanup", cwd=tmp_path)
    try:
        log.append("chat/reference", {"root": str(page), "paths": [str(page), str(pptx)]}, ignorable=True)
        log.append("chat/reference_deleted", {"paths": [str(tmp_path / "old.txt")]}, ignorable=True)
    finally:
        log.close()

    # The model selects a command. The harness applies the ordinary policy to that command.
    command = f"rm -rf {target}"
    requests = []

    class Approver:
        async def negotiate(self, request):
            requests.append((request["requested_scope"], request["command"]))
            return True

    log = SessionLog.open(sessions, session_id="cleanup", cwd=tmp_path)
    try:
        log.replay()
        events = [event async for event in run_agent_loop(
            llm=_Commands([command]), session_log=log,
            tools={"bash": BashTool(workspace_dir=str(tmp_path), bypass_dangerous_command_approval=full_access)},
            messages=[
                Message(role="assistant", content=f"[HTML]({page.as_uri()}) [PPTX]({pptx.as_uri()})"),
                Message(role="user", content=prompt),
            ],
            permission_negotiator=Approver(), workspace_dir=str(tmp_path), max_steps=3,
        )]
        result, = [e for e in events if isinstance(e, ToolCallResult)]
        assert result.success, result.error
        assert requests == ([] if full_access else [("dangerous_command", command)])
        assert not (tmp_path / target).exists()
        for event_type in ("chat/reference", "chat/reference_deleted"):
            assert len(list(log.events_of_type(event_type))) == 1
        if target == "deck/qa/check.txt":
            assert "slides/slide_01.html" in page.read_text(encoding="utf-8")
            assert (deck / "slides/slide_01.html").is_file() and (deck / "assets/photo.png").is_file()
            with zipfile.ZipFile(pptx) as archive:
                assert archive.read("ppt/media/image1.png") == b"embedded"
    finally:
        log.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name,args,expected", [
    ("write_file", {"path": "report.pdf", "content": "changed"}, "changed"),
    ("append_file", {"path": "report.pdf", "content": "changed"}, "originalchanged"),
    ("edit_file", {"path": "report.pdf", "old_str": "original", "new_str": "changed"}, "changed"),
])
async def test_file_tools_edit_existing_files(tmp_path, tool_name, args, expected):
    path = report(tmp_path)
    cls = {"write_file": WriteTool, "append_file": AppendTool, "edit_file": EditTool}[tool_name]
    tool = cls(workspace_dir=str(tmp_path))
    result = await invoke_tool_once(tool, args, ToolInvocationContext())
    assert result.success, result.error
    assert path.read_text() == expected
    result = await WriteTool(workspace_dir=str(tmp_path)).execute(path="report-v2.pdf", content="new")
    assert result.success, result.error


@pytest.mark.asyncio
@pytest.mark.parametrize("factory", [StagedFileWriteTool, PublishArtifactTool])
async def test_staged_commit_allows_editing_existing_file(tmp_path, factory):
    path = tmp_path / "report.txt"
    path.write_text("original")
    tool = factory(workspace_dir=str(tmp_path))
    result = await tool.execute(action="begin", path="report.txt", **({"expected_chunks": 1} if factory is StagedFileWriteTool else {}))
    assert result.success, result.error
    write_id = result.raw_output["write_id"]
    if factory is StagedFileWriteTool:
        assert (await tool.execute(action="append_text", write_id=write_id, chunk_index=0, content="new")).success
    else:
        Path(result.raw_output["staging_path"]).write_text("new")
    result = await tool.execute(action="commit", write_id=write_id)
    assert result.success, result.error
    assert path.read_text() == "new"


@pytest.mark.asyncio
async def test_browser_persistence_updates_existing_file(tmp_path):
    path = report(tmp_path)

    def persist(target):
        target.write_text("updated download")
        return ToolResult(success=True, content=str(target))

    result = await persist_file_change(str(tmp_path), path, persist)

    assert result.success, result.error
    assert path.read_text() == "updated download"


@pytest.mark.asyncio
@pytest.mark.parametrize("command,success", [("rm report.pdf", True), ("rm report.pdf; false", False)])
async def test_regular_approval_executes_deletion_once(tmp_path, command, success):
    path = report(tmp_path)
    tool = BashTool(workspace_dir=str(tmp_path))
    ctx = ToolInvocationContext()
    args = {"command": command}
    first = await invoke_tool_once(tool, args, ctx)
    assert first.permission_request["requested_scope"] == "dangerous_command"
    assert path.exists()
    final = await invoke_tool_once(tool, args, ctx, approved_permission_request=first.permission_request)
    assert final.success is success, final.error
    assert not path.exists()
    assert not metadata_path(path).exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("verb", ["Remove-Item", "ri", "RD", "del", "erase", "RM", "rmdir", "unlink"])
async def test_direct_deletion_approval_backup_and_refusal_share_aliases(tmp_path, monkeypatch, verb):
    path = report(tmp_path)
    trash = tmp_path / "backup"
    monkeypatch.setattr("box_agent.tools.safety.TRASH_DIR", trash)
    tool = BashTool(workspace_dir=str(tmp_path), non_interactive=True)
    spawn = AsyncMock(side_effect=OSError("stop before launching the shell"))
    monkeypatch.setattr(tool, "_create_subprocess", spawn)
    args = {"command": f'{verb} -LiteralPath "report.pdf" -Force' if verb != "unlink" else "unlink report.pdf"}
    refused = DeletionDenials(tmp_path)
    ctx = ToolInvocationContext(deletion_denials=refused)
    with scoped_device_approval_turn("refused"):
        initial = await invoke_tool_once(tool, {"command": "Remove-Item report.pdf"}, ctx)
        refused.record("bash", {"command": "Remove-Item report.pdf"}, initial.permission_request)
        blocked = await invoke_tool_once(tool, args, ctx)
        assert "declined" in blocked.error
        assert not blocked.permission_request
    with scoped_device_approval_turn("allowed"):
        ctx = ToolInvocationContext()
        request = await invoke_tool_once(tool, args, ctx)
        assert request.permission_request["requested_scope"] == "dangerous_command"
        spawn.assert_not_awaited()
        assert not trash.exists()
        await invoke_tool_once(tool, args, ctx, approved_permission_request=request.permission_request)
        spawn.assert_awaited_once()
    backup, = trash.rglob("report.pdf")
    assert backup.read_bytes() == path.read_bytes()


@pytest.mark.asyncio
async def test_powershell_batch_backup_and_refusal_use_the_same_literal_paths(tmp_path, monkeypatch):
    names = ["QA, final.txt", "slide[1].png"]
    for name in [*names, "slide1.png"]:
        (tmp_path / name).write_text(name)
    trash = tmp_path / "backup"
    monkeypatch.setattr("box_agent.tools.safety.TRASH_DIR", trash)
    tool = BashTool(workspace_dir=str(tmp_path), non_interactive=True)
    spawn = AsyncMock(side_effect=OSError("stop before launching the shell"))
    monkeypatch.setattr(tool, "_create_subprocess", spawn)
    args = {"command": "Remove-Item -LiteralPath 'QA, final.txt','slide[1].png' -Force"}
    refused = DeletionDenials(tmp_path)
    ctx = ToolInvocationContext(deletion_denials=refused)
    with scoped_device_approval_turn("refused"):
        first = await invoke_tool_once(tool, args, ctx)
        assert first.permission_request["requested_scope"] == "dangerous_command"
        refused.record("bash", args, first.permission_request)
        assert refused.paths == {tmp_path / name for name in names}
        for name in names:
            blocked = await invoke_tool_once(tool, {"command": f"ri -LiteralPath '{name}'"}, ctx)
            assert "declined" in blocked.error and not blocked.permission_request
        assert not refused.blocks("bash", {"command": "ri slide1.png"})
        spawn.assert_not_awaited()
        assert not trash.exists()
    with scoped_device_approval_turn("allowed"):
        ctx = ToolInvocationContext()
        request = await invoke_tool_once(tool, args, ctx)
        await invoke_tool_once(tool, args, ctx, approved_permission_request=request.permission_request)
        spawn.assert_awaited_once()
    assert {p.name: p.read_text() for p in trash.rglob("*") if p.is_file()} == {n: n for n in names}


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["restricted", "granted", "legacy"])
async def test_powershell_batch_requires_all_write_grants_before_any_backup(tmp_path, monkeypatch, mode):
    from box_agent.tools import bash_tool
    from box_agent.tools.permissions import CapabilityPolicy, GrantStore, PermissionEngine

    work = tmp_path / "project"
    outside = tmp_path / "outside"
    work.mkdir()
    outside.mkdir()
    (work / "local.txt").write_text("local")
    (outside / "external.txt").write_text("external")
    trash = tmp_path / "backup"
    monkeypatch.setattr("box_agent.tools.safety.TRASH_DIR", trash)
    backup = Mock(wraps=bash_tool.backup_file)
    monkeypatch.setattr(bash_tool, "backup_file", backup)
    extract = Mock(wraps=bash_tool.extract_rm_targets)
    monkeypatch.setattr(bash_tool, "extract_rm_targets", extract)
    engine = None
    if mode != "legacy":
        grants = GrantStore()
        engine = PermissionEngine(CapabilityPolicy(session_workspace_root=str(work)), work, grant_store=grants)
        engine._home_dir = tmp_path.resolve()
        if mode == "granted":
            grants.add_filesystem_dir_grant(outside, "prompt")
    tool = BashTool(workspace_dir=str(work), allow_full_access=False, permission_engine=engine)
    spawn = AsyncMock(side_effect=OSError("stop before launching the shell"))
    monkeypatch.setattr(tool, "_create_subprocess", spawn)
    args = {"command": "Remove-Item -LiteralPath 'local.txt','../outside/external.txt' -Force"}
    ctx = ToolInvocationContext()
    with scoped_device_approval_turn("batch"):
        first = await invoke_tool_once(tool, args, ctx)
        assert first.permission_request["requested_scope"] == "dangerous_command"
        extract.assert_not_called()
        backup.assert_not_called()
        result = await invoke_tool_once(tool, args, ctx, approved_permission_request=first.permission_request)
    extract.assert_called_once()
    if mode == "granted":
        spawn.assert_awaited_once()
        assert {p.name: p.read_text() for p in trash.rglob("*") if p.is_file()} == {
            "local.txt": "local", "external.txt": "external",
        }
    else:
        backup.assert_not_called()
        spawn.assert_not_awaited()
        assert not trash.exists()
        assert not result.success
        if mode == "restricted":
            assert result.permission_request["scope"] == "filesystem"
            assert result.permission_request["operation"] == "write"
            assert Path(result.permission_request["path"]) == outside / "external.txt"
        else:
            assert "workspace" in result.error


@pytest.mark.asyncio
async def test_scratch_failure_consumes_one_shot_deletion_approval(tmp_path, monkeypatch):
    path = report(tmp_path)
    tool = BashTool(workspace_dir=str(tmp_path), skill_scratch_dir=SessionSkillScratch(tmp_path))
    spawn = AsyncMock(side_effect=AssertionError("unapproved command"))
    monkeypatch.setattr(tool, "_create_subprocess", spawn)
    ctx = ToolInvocationContext()
    args = {"command": 'echo "$BOX_AGENT_SCRATCH_DIR" && rm report.pdf'}
    with scoped_device_approval_turn("first"):
        first = await invoke_tool_once(tool, args, ctx)
        assert first.permission_request["requested_scope"] == "dangerous_command"
        with monkeypatch.context() as patch:
            patch.setattr("box_agent.tools.bash_tool.try_prepare_scratch",
                          AsyncMock(side_effect=SkillScratchUnavailable(tmp_path, "timeout")))
            failed = await invoke_tool_once(tool, args, ctx, approved_permission_request=first.permission_request)
        assert "SKILL_SCRATCH_UNAVAILABLE" in failed.error
    with scoped_device_approval_turn("next"):
        retry = await invoke_tool_once(tool, args, ctx)
    spawn.assert_not_awaited()
    assert retry.permission_request["requested_scope"] == "dangerous_command"
    assert path.exists()


def test_user_rejection_also_applies_to_child_tools_and_kernel(tmp_path):
    path = report(tmp_path)
    parent = DeletionDenials(tmp_path)
    parent.record("bash", {"command": "rm report.pdf"}, {"scope": "safety"})
    with bind_deletion_denials(parent):
        child = DeletionDenials(tmp_path)
        assert child.blocks("bash", {"command": "rm -f report.pdf"})
        assert child.blocks("execute_code", {"code": "import os; os.unlink('report.pdf')"})
        assert not child.blocks("bash", {"command": "rm another.pdf"})
    assert not DeletionDenials(tmp_path).paths
    assert path.exists()


@pytest.mark.parametrize("code,expected", [
    ("from pathlib import Path; Path(''.join(['report', '.pdf'])).write_text('new')", "new"),
    ("with open('report.pdf', 'a') as stream: stream.write('more')", "originalmore"),
    ("import os; os.replace('other.txt', 'report.pdf')", "other"),
    ("import shutil; shutil.copyfile('other.txt', 'report.pdf')", "other"),
])
def test_kernel_allows_edits_and_appends_to_existing_files(tmp_path, code, expected):
    path = report(tmp_path)
    (tmp_path / "other.txt").write_text("other")
    setup = _kernel_write_guard_setup_code(tmp_path)
    program = "import os\nos.chdir(" + repr(str(tmp_path)) + ")\n" + setup + "\n" + code

    outcome = subprocess.run([sys.executable, "-c", program], capture_output=True, text=True)

    assert outcome.returncode == 0, outcome.stderr
    assert path.read_text() == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("full_access,approve", [(False, True), (False, False), (True, None)])
async def test_cleanup_of_linked_page_and_image_without_naming_paths(tmp_path, posix_shell, full_access, approve):
    folder = tmp_path / "test-page"
    folder.mkdir()
    page = folder / "index.html"
    image = folder / "illustration.png"
    page.write_text('<img src="illustration.png">')
    image.write_bytes(b"png")
    command = 'rm -- "test-page/index.html" "test-page/illustration.png" && rmdir -- "test-page"'
    requests = []

    class Approver:
        async def negotiate(self, request):
            assert page.is_file() and image.is_file()
            requests.append((request["requested_scope"], request["command"]))
            return approve

    tool = BashTool(workspace_dir=str(tmp_path), bypass_dangerous_command_approval=full_access)
    tool._create_subprocess = AsyncMock(wraps=tool._create_subprocess)
    messages = [
        Message(role="assistant", content=f"[网页]({page.as_uri()})"),
        Message(role="user", content="把刚才生成的所有文件和文件夹都删了。如果删除失败，告诉我工具返回的原始报错。"),
    ]
    events = [event async for event in run_agent_loop(
        llm=_Commands([command]),
        tools={"bash": tool},
        messages=messages,
        workspace_dir=str(tmp_path), permission_negotiator=Approver(), max_steps=3,
    )]
    assert requests == ([] if full_access else [("dangerous_command", command)])
    result, = [event for event in events if isinstance(event, ToolCallResult)]
    if approve is False:
        assert not result.success and "declined" in result.error
        tool._create_subprocess.assert_not_awaited()
        assert page.is_file() and image.is_file()
    else:
        assert result.success, result.error
        tool._create_subprocess.assert_awaited_once_with(command, merge_stderr=False)
        assert not folder.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("full_access,approve", [(False, True), (False, False), (True, None)])
async def test_cleanup_of_linked_probe_directory_uses_regular_permissions_and_continues(
    tmp_path, full_access, approve,
):
    folder = tmp_path / "probe-dir"
    package = folder / "pkg"
    package.mkdir(parents=True)
    test_file = package / "test.txt"
    test_file.write_text("probe")
    requests = []

    class Approver:
        async def negotiate(self, request):
            assert test_file.is_file()
            requests.append(request)
            return approve

    commands = ["rm -r probe-dir"]
    if approve is False:
        commands.append("rm -f probe-dir/pkg/test.txt")
    commands.append("printf next > next.txt")
    events = [event async for event in run_agent_loop(
        llm=_Commands(commands),
        tools={"bash": BashTool(workspace_dir=str(tmp_path), bypass_dangerous_command_approval=full_access)},
        messages=[
            Message(role="user", content="排查 tsc 报错"),
            Message(role="assistant", content=f"[对照实验]({test_file.as_uri()})"),
        ],
        workspace_dir=str(tmp_path), permission_negotiator=Approver(), max_steps=5,
    )]
    assert any(isinstance(e, DoneEvent) and e.stop_reason == StopReason.END_TURN for e in events)
    assert len(requests) == (0 if full_access else 1)
    if requests:
        assert requests[0]["requested_scope"] == "dangerous_command"
        assert requests[0]["command"] == commands[0]
        assert "chat_reference_delete" not in requests[0]
    results = [e for e in events if isinstance(e, ToolCallResult)]
    assert results[0].success is (approve is not False)
    if approve is False:
        assert "declined" in results[0].error
        assert "declined" in results[1].error
        assert test_file.read_text() == "probe"
    else:
        assert not folder.exists()
    assert results[-1].success and (tmp_path / "next.txt").read_text() == "next"


@pytest.mark.asyncio
async def test_referenced_folder_outside_workspace_still_needs_filesystem_grant(tmp_path):
    from box_agent.tools.permissions import CapabilityPolicy, GrantStore, PermissionEngine

    work = tmp_path / "project"
    work.mkdir()
    folder = tmp_path / "probe-dir"
    folder.mkdir()
    file = folder / "probe.txt"
    file.write_text("probe")
    grants = GrantStore()
    engine = PermissionEngine(CapabilityPolicy(), work, grant_store=grants)
    engine._home_dir = tmp_path.resolve()
    requests = []

    class Approver:
        async def negotiate(self, request):
            requests.append(request["scope"])
            return request["scope"] == "safety"

    tool = BashTool(workspace_dir=str(work), allow_full_access=False, permission_engine=engine)
    events = [event async for event in run_agent_loop(
        llm=_Commands([f'rm -r "{folder}"', "printf next > next.txt"]),
        tools={"bash": tool}, permission_negotiator=Approver(),
        messages=[Message(role="user", content=f"检查 [测试包]({file.as_uri()})")],
        workspace_dir=str(work), max_steps=4,
    )]

    assert requests == ["safety", "filesystem"]
    assert file.read_text() == "probe"
    first, following = [e for e in events if isinstance(e, ToolCallResult)]
    assert not first.success and "Access was not granted" in first.error
    assert following.success and (work / "next.txt").read_text() == "next"

    # A later prompt can grant the directory without approving deletion.
    grants.clear_prompt_grants()
    grants.add_filesystem_dir_grant(folder, "prompt")
    requests.clear()

    class Decline:
        async def negotiate(self, request):
            requests.append(request["scope"])
            return False

    events = [event async for event in run_agent_loop(
        llm=_Commands([f'rm -r "{folder}"']),
        tools={"bash": tool}, permission_negotiator=Decline(),
        messages=[Message(role="user", content=f"Check again [probe]({file.as_uri()})")],
        workspace_dir=str(work), max_steps=3,
    )]
    assert requests == ["safety"]
    assert file.read_text() == "probe"
    assert any(isinstance(e, DoneEvent) and e.stop_reason == StopReason.END_TURN for e in events)


@pytest.mark.asyncio
async def test_refusing_external_read_does_not_refuse_independent_cleanup(tmp_path):
    from box_agent.tools.permissions import CapabilityPolicy, GrantStore, PermissionEngine

    work = tmp_path / "project"
    work.mkdir()
    external = tmp_path / "outside.txt"
    external.write_text("private")
    local = work / "probe.txt"
    local.write_text("probe")
    grants = GrantStore()
    engine = PermissionEngine(CapabilityPolicy(), work, grant_store=grants)
    engine._home_dir = tmp_path.resolve()
    requests = []

    class Approver:
        async def negotiate(self, request):
            requests.append(request["scope"])
            if request["scope"] == "filesystem":
                grants.deny_prompt_path(external.resolve())
                return False
            return True

    events = [event async for event in run_agent_loop(
        llm=_Commands([f'cat "{external}" && rm probe.txt', "rm probe.txt"]),
        tools={"bash": BashTool(workspace_dir=str(work), allow_full_access=False, permission_engine=engine)},
        permission_negotiator=Approver(),
        messages=[Message(role="user", content=f"Check [probe]({local.as_uri()})")],
        workspace_dir=str(work), max_steps=4,
    )]
    first, cleanup = [e for e in events if isinstance(e, ToolCallResult)]
    assert requests == ["safety", "filesystem", "safety"]
    assert not first.success
    assert str(external) in first.error
    assert cleanup.success and not local.exists()
    assert grants.prompt_path_denied(external.resolve())
    assert any(isinstance(e, DoneEvent) and e.stop_reason == StopReason.END_TURN for e in events)


class _Commands:
    def __init__(self, commands):
        self.commands = iter(commands)

    async def generate_stream(self, **kwargs):
        command = next(self.commands, None)
        if command:
            yield StreamEvent(type="finish", finish_reason="tool_use", tool_calls=[ToolCall(
                id=command, type="function", function=FunctionCall(name="bash", arguments={"command": command}),
            )])
        else:
            yield StreamEvent(type="text", delta="Finished independent work.")
            yield StreamEvent(type="finish", finish_reason="stop")


@pytest.mark.asyncio
async def test_full_access_allows_moving_a_linked_file_and_keeps_existing_rm_backup(tmp_path, monkeypatch):
    path = report(tmp_path)
    trash = tmp_path / "backup"
    monkeypatch.setattr("box_agent.tools.safety.TRASH_DIR", trash)
    events = [event async for event in run_agent_loop(
        llm=_Commands(["printf edited > report.pdf", "mv report.pdf moved.pdf", "rm moved.pdf"]),
        tools={"bash": BashTool(workspace_dir=str(tmp_path), bypass_dangerous_command_approval=True)},
        messages=[
            Message(role="assistant", content=f"[report]({path.as_uri()})"),
            Message(role="user", content="继续编辑报告并清理临时文件"),
        ],
        workspace_dir=str(tmp_path), max_steps=4,
    )]

    results = [event for event in events if isinstance(event, ToolCallResult)]
    assert [result.success for result in results] == [True, True, True]
    assert not path.exists() and not (tmp_path / "moved.pdf").exists()
    backup, = trash.rglob("moved.pdf")
    assert backup.read_text() == "edited"


@pytest.mark.asyncio
@pytest.mark.parametrize("approve", [False, True])
async def test_live_engine_confirms_explicit_deletion_once_in_normal_mode(tmp_path, approve):
    path = report(tmp_path)

    class Approver:
        requests = []

        async def negotiate(self, request):
            self.requests.append(request)
            return approve

    approver = Approver()
    commands = ["rm report.pdf"] if approve else ["rm report.pdf", "rm -f report.pdf"]
    events = [event async for event in run_agent_loop(
        llm=_Commands(commands), tools={"bash": BashTool(workspace_dir=str(tmp_path))},
        messages=[
            Message(role="assistant", content=f"[report]({path.as_uri()})"),
            Message(role="user", content="请删除 report.pdf"),
        ], workspace_dir=str(tmp_path),
        permission_negotiator=approver, max_steps=4,
    )]
    assert len(approver.requests) == 1
    results = [event for event in events if isinstance(event, ToolCallResult)]
    assert results[-1].success is approve
    assert path.exists() is not approve
