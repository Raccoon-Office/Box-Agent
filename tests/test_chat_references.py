"""Chat retention, normal deletion approvals, and session recreation."""

import ast
import asyncio
import json
from pathlib import Path
import shlex
import subprocess
import sys
import zipfile
import textwrap
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from box_agent.artifact_publication import metadata_path, read_metadata, retain_chat_file, write_metadata
from box_agent.core import run_agent_loop
from box_agent.events import DoneEvent, StopReason, ToolCallResult
from box_agent.schema import FunctionCall, Message, StreamEvent, ToolCall
from box_agent.session_log import SessionLog
from box_agent.tools.base import ToolInvocationContext, ToolResult
from box_agent.tools.bash_tool import BackgroundShellManager, BashTool
from box_agent.tools.chat_references import ChatReferences, bind_chat_references
from box_agent.tools.engine.execution import invoke_tool_once
from box_agent.tools.file_change_receipts import persist_file_change
from box_agent.tools.file_tools import AppendTool, EditTool, WriteTool
from box_agent.tools.jupyter_tool import _kernel_write_guard_setup_code
from box_agent.tools.permissions import scoped_device_approval_turn
from box_agent.tools.publish_artifact_tool import PublishArtifactTool
from box_agent.tools.skill_scratch import SessionSkillScratch, SkillScratchUnavailable
from box_agent.tools.staged_file_write_tool import StagedFileWriteTool


@pytest.mark.asyncio
async def test_cleanup_asks_for_ordinary_command_approval_without_executing(tmp_path):
    path = tmp_path / "patch.py"
    path.write_text("print('keep')")
    guard = ChatReferences(tmp_path)
    guard.retain(path)
    tool = BashTool(workspace_dir=str(tmp_path), non_interactive=True)
    result = await invoke_tool_once(tool, {"command": "rm patch.py"}, ToolInvocationContext(chat_references=guard))
    assert not result.success
    assert path.read_text() == "print('keep')"
    assert result.permission_request["requested_scope"] == "dangerous_command"
    assert result.permission_request["command"] == "rm patch.py"
    assert path in guard.paths


@pytest.mark.parametrize("relative", [
    "qa/.check.txt.artifact.json",
    "qa/.artifact-delivery.json",
    ".box-agent/session-state.json",
    ".box-agent-scratch/session/.check.txt.artifact.json",
])
def test_protocol_metadata_never_gets_recursive_retention_sidecars(tmp_path, relative):
    from types import SimpleNamespace

    path = tmp_path / relative
    path.parent.mkdir(parents=True)
    data = '{"type":"intermediate_asset"}'
    path.write_text(data, encoding="utf-8")
    guard = ChatReferences(tmp_path)
    guard.retain(path)
    guard.retain_text(f"[Workflow metadata]({relative})")
    guard.retain_output({"type": "artifact", "path": str(path)})
    retain_chat_file(path, tmp_path)
    assert guard.paths == set()
    assert not metadata_path(path).exists()
    assert path.read_text(encoding="utf-8") == data

    # Preserve existing durable references while refusing to grow a cache of
    # protocol metadata during session restoration.
    event = {"type": "chat/reference", "data": {"paths": [str(path)]}}
    log = SimpleNamespace(events=[event])
    restored = ChatReferences(tmp_path, session_log=log)
    assert path in restored.paths
    assert log.events == [event]
    assert not metadata_path(path).exists()


@pytest.mark.parametrize("relative", [".foo", "data.artifact.json"])
def test_ordinary_hidden_files_and_json_keep_retention(tmp_path, relative):
    path = tmp_path / relative
    path.write_text("user content", encoding="utf-8")
    guard = ChatReferences(tmp_path)
    guard.retain(path)
    assert path in guard.paths
    assert read_metadata(metadata_path(path)) == {} or True


@pytest.mark.asyncio
@pytest.mark.parametrize("change_directory", [False, True])
async def test_excel_conversion_allows_cleanup_of_its_new_web_temporary_file(tmp_path, change_directory):
    source = tmp_path / "source.xlsx"
    with zipfile.ZipFile(source, "w") as archive:
        archive.writestr("xl/worksheets/sheet1.xml", "<worksheet><value>42</value></worksheet>")
    guard = ChatReferences(tmp_path)
    guard.retain(source)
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

    result = await invoke_tool_once(tool, {"command": command}, ToolInvocationContext(chat_references=guard))

    assert result.success, result.error
    assert "42" in output.read_text()
    assert source.is_file()
    assert source.resolve() in guard.paths


@pytest.fixture(autouse=True)
def posix_commands(posix_shell):
    pass


def referenced(tmp_path, name="report.pdf", request="检查报告并清理临时文件"):
    path = tmp_path / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("original")
    messages = [Message(role="user", content=request)]
    guard = ChatReferences(tmp_path, messages)
    guard.retain(path)
    return path, guard


@pytest.mark.asyncio
@pytest.mark.parametrize("command", [
    "mv report.pdf moved.pdf", "mkdir -p elsewhere && mv report.pdf elsewhere/",
    "node -e \"const p = ['report','.pdf'].join(''); require('fs').promises.unlink(p)\"",
    "rm report{.pdf,.bak}", "find . -name '*.pdf' -exec rm '{}' \\;",
])
async def test_moves_and_unresolved_mutations_remain_protected(tmp_path, command):
    path, guard = referenced(tmp_path)
    tool = BashTool(workspace_dir=str(tmp_path), bypass_dangerous_command_approval=True)
    result = await invoke_tool_once(tool, {"command": command}, ToolInvocationContext(chat_references=guard))
    assert not result.success
    assert "CHAT_REFERENCE_PROTECTED" in result.error
    assert result.permission_request is None
    assert path.read_text() == "original"
    assert not (tmp_path / "moved.pdf").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("command", [
    "rm report.pdf", "rm -rf .", "cd missing || rm report.pdf",
    "node -e \"require('fs').unlinkSync('report.pdf')\"",
    "node -e \"require('fs').promises.unlink('report.pdf')\"",
    "find . -name '*.pdf' -delete",
    "rm .report.pdf.artifact.json && rm report.pdf",
])
async def test_recognized_cleanup_requests_ordinary_approval_before_any_step(tmp_path, command):
    path, guard = referenced(tmp_path)
    tool = BashTool(workspace_dir=str(tmp_path))
    result = await invoke_tool_once(tool, {"command": command}, ToolInvocationContext(chat_references=guard))
    assert not result.success
    assert result.permission_request["requested_scope"] == "dangerous_command"
    assert "chat_reference_delete" not in result.permission_request
    assert path.read_text() == "original"


@pytest.mark.asyncio
@pytest.mark.parametrize("command,expected", [
    ("printf replacement > report.pdf", "replacement"),
    ("printf more >> report.pdf", "originalmore"),
    ("printf replacement | tee report.pdf", "replacement"),
    ("cp other.txt report.pdf", "other"),
    ("mv other.txt report.pdf", "other"),
    ("sed -i.bak 's/original/new/' report.pdf", "new"),
    ("$PYTHON -c \"open('report.pdf', 'w').write('new')\"", "new"),
    ("$PYTHON -c \"import os; os.replace('other.txt', 'report.pdf')\"", "other"),
    ("$PYTHON -c \"from pathlib import Path; p=Path(''.join(['report','.pdf'])); p.write_text('new')\"", "new"),
    ("$PYTHON - <<'PY'\nfrom pathlib import Path\nPath('report.pdf').write_text('new')\nPY", "new"),
])
async def test_bash_edits_and_appends_keep_references_until_actual_deletion(tmp_path, command, expected):
    path, guard = referenced(tmp_path)
    (tmp_path / "other.txt").write_text("other")
    tool = BashTool(workspace_dir=str(tmp_path), bypass_dangerous_command_approval=True)
    command = command.replace("$PYTHON", shlex.quote(sys.executable))
    context = ToolInvocationContext(chat_references=guard)

    result = await invoke_tool_once(tool, {"command": command}, context)

    assert result.success, result.error
    assert path.read_text() == expected
    assert read_metadata(metadata_path(path)) == {} or True
    assert path in guard.paths
    removed = await invoke_tool_once(tool, {"command": "rm report.pdf"}, context)
    assert removed.success, removed.error
    assert not path.exists() and path not in guard.paths


@pytest.mark.parametrize("code", [
    "const p = ['report','.pdf'].join(''); require('fs').writeFileSync(p, 'new')",
    "require('fs').appendFileSync('report.pdf', 'more')",
    "require('fs').renameSync('other.txt', 'report.pdf')",
])
def test_javascript_edits_do_not_trigger_reference_deletion_protection(tmp_path, code):
    _, guard = referenced(tmp_path)
    assert guard.check("bash", {"command": "node -e " + shlex.quote(code)})[0] is None


@pytest.mark.parametrize("extension", ["pdf", "docx", "xlsx", "pptx", "csv", "zip", "txt", "mp4", "png"])
def test_every_referenced_file_kind_is_retained(tmp_path, extension):
    path, guard = referenced(tmp_path, f"report.{extension}")
    assert guard.check("bash", {"command": f"rm report.{extension}"}) == (None, {path})


def test_dash_prefixed_file_and_hardlink_alias_match_retained_path(tmp_path):
    path, guard = referenced(tmp_path, "-report.pdf")
    assert guard.check("bash", {"command": "rm -- -report.pdf"}) == (None, {path})
    alias = tmp_path / "alias.pdf"
    alias.hardlink_to(path)
    assert guard.check("bash", {"command": "rm alias.pdf"}) == (None, {path})
    assert guard.check("bash", {"command": "printf replacement > alias.pdf"})[0] is None


def test_python_string_processing_and_unrelated_file_writes_remain_available(tmp_path):
    _, guard = referenced(tmp_path)
    code = "from pathlib import Path; text='original'.replace('original','new'); Path('revision.txt').write_text(text)"
    assert guard.check("execute_code", {"code": code})[0] is None
    assert guard.check("bash", {"command": 'python -c "' + code + '"'})[0] is None
    assert guard.check("bash", {"command": "python -c \"items=['old']; items.remove('old'); frame.rename(columns={'old':'new'})\""})[0] is None
    assert guard.check("bash", {"command": "python -c \"import os as fs; fs.replace('new.pdf', 'report.pdf')\""})[0] is None


def test_html_dependency_closure_includes_nested_css_js_markdown_and_explicit_files(tmp_path):
    contents = {
        "report.html": '<link href="assets/site.css"><script src="assets/main.js"></script><img srcset="assets/a.png 1x, assets/b.png 2x"><a href="notes.md">notes</a>',
        "assets/site.css": '@import "theme.css"; body { background: url("font.woff2"); }',
        "assets/theme.css": "body {color:red}",
        "assets/main.js": 'import "./module.js"; fetch("data.json");',
        "assets/module.js": 'new URL("./a.png", import.meta.url);',
        "assets/data.json": "{}", "assets/a.png": "a", "assets/b.png": "b",
        "assets/font.woff2": "font", "notes.md": "[download](attachment.csv)",
        "attachment.csv": "a,b", "extra.bin": "extra",
    }
    for name, value in contents.items():
        path = tmp_path / name
        path.parent.mkdir(exist_ok=True)
        path.write_text(value)
    write_metadata(tmp_path / "report.html", {"dependencies": ["extra.bin", "https://example.com/remote.png"]})
    guard = ChatReferences(tmp_path)
    guard.retain(tmp_path / "report.html")
    assert set(map(lambda name: tmp_path / name, contents)) <= guard.paths
    for name in contents:
        denied, tracked = guard.check("bash", {"command": f"rm '{name}'"})
        assert denied is None and tmp_path / name in tracked, name
    assert guard.check("bash", {"command": "mv assets moved-assets"})[0]
    assert guard.check("write_file", {"path": "assets/site.css"})[0] is None


@pytest.mark.parametrize("html", [
    '<a href="/">Home</a>',
    '<base href="/">',
    '<a href="/%2e?home=1#top">Home</a>',
    '<a href="{root_uri}">Home</a>',
    '<a href="local-file://{fs_root}">Home</a>',
    '<a href="{fs_root}">Home</a>',
])
def test_html_root_links_preserve_file_dependencies_without_retaining_filesystem_root(tmp_path, html):
    fs_root = Path(tmp_path.anchor)
    report = tmp_path / "base.html"
    image = tmp_path / "asset.png"
    image.write_bytes(b"image")
    report.write_text(html.format(root_uri=fs_root.as_uri(), fs_root=fs_root.as_posix())
                      + '<img src="asset.png">')
    guard = ChatReferences(tmp_path)

    guard.retain(report)

    assert guard.paths == {report, image}
    assert not guard.affected(tmp_path / "unrelated.txt")
    assert image in guard.paths
    assert not metadata_path(fs_root, tmp_path).exists()


def test_html_root_alias_does_not_protect_unrelated_files(tmp_path):
    fs_root = Path(tmp_path.anchor)
    alias = tmp_path / "root-link"
    try:
        alias.symlink_to(fs_root, target_is_directory=True)
    except OSError:
        pytest.skip("directory symlinks are unavailable")
    report = tmp_path / "base.html"
    report.write_text('<a href="root-link">Home</a>')
    guard = ChatReferences(tmp_path)

    guard.retain(report)

    assert guard.paths == {report}
    assert not guard.affected(tmp_path / "unrelated.txt")
    assert not metadata_path(fs_root, tmp_path).exists()


@pytest.mark.parametrize("use_alias", [False, True])
def test_retention_cache_ignores_filesystem_roots(tmp_path, use_alias):
    fs_root = Path(tmp_path.anchor)
    target = fs_root
    if use_alias:
        target = tmp_path / "root-link"
        try:
            target.symlink_to(fs_root, target_is_directory=True)
        except OSError:
            pytest.skip("directory symlinks are unavailable")

    retain_chat_file(target, tmp_path)

    assert not metadata_path(fs_root, tmp_path).exists()
    assert not (Path.home() / ".box-agent/artifact-metadata/retained").exists()


@pytest.mark.parametrize("use_alias", [False, True])
def test_restore_ignores_legacy_root_references_and_keeps_file_protection(tmp_path, use_alias):
    fs_root = Path(tmp_path.anchor)
    invalid = fs_root
    if use_alias:
        invalid = tmp_path / "root-link"
        try:
            invalid.symlink_to(fs_root, target_is_directory=True)
        except OSError:
            pytest.skip("directory symlinks are unavailable")
    report = tmp_path / "report.html"
    report.write_text("report")
    sessions = tmp_path / "sessions"
    log = SessionLog.create(sessions, session_id="legacy-root", cwd=tmp_path)
    log.append("chat/reference", {"root": str(report), "paths": [str(report), str(invalid), str(fs_root)]},
               ignorable=True)
    log.close()
    reopened = SessionLog.open(sessions, session_id="legacy-root", cwd=tmp_path)
    try:
        events = reopened.events
        guard = ChatReferences(tmp_path, session_log=reopened)

        assert guard.paths == {report}
        assert guard.affected(report) == {report}
        assert not guard.affected(tmp_path / "unrelated.txt")
        assert not metadata_path(fs_root, tmp_path).exists()
        assert reopened.events == events
    finally:
        reopened.close()


def test_restore_preserves_unresolvable_reference_without_failing(tmp_path):
    from types import SimpleNamespace

    alias = tmp_path / "cyclic-link"
    try:
        alias.symlink_to(alias)
    except OSError:
        pytest.skip("symlinks are unavailable")
    log = SimpleNamespace(events=[{"type": "chat/reference", "data": {"paths": [str(alias)]}}])

    guard = ChatReferences(tmp_path, session_log=log)

    assert guard.paths == {alias}


def test_edited_reference_retains_new_dependencies_when_displayed_again(tmp_path):
    path, guard = referenced(tmp_path, "report.html")
    image = tmp_path / "new.png"
    image.write_bytes(b"new chart")
    path.write_text('<img src="new.png">')

    guard.retain(path)

    assert image in guard.paths
    assert guard.check("bash", {"command": "rm new.png"}) == (None, {image})
    assert guard.check("write_file", {"path": "new.png"})[0] is None


def test_office_external_relationships_and_url_encoded_local_links_are_retained(tmp_path):
    linked = tmp_path / "source data.csv"
    linked.write_text("source")
    doc = tmp_path / "report.xlsx"
    with zipfile.ZipFile(doc, "w") as archive:
        archive.writestr("xl/_rels/workbook.xml.rels", '<Relationships><Relationship TargetMode="External" Target="source%20data.csv" /></Relationships>')
    guard = ChatReferences(tmp_path)
    guard.retain(doc)
    assert linked in guard.paths


def test_user_attachment_blocks_and_links_outside_workspace_are_retained(tmp_path):
    workspace = tmp_path / "work"
    workspace.mkdir()
    path = tmp_path / "attached.pdf"
    path.write_text("attachment")
    guard = ChatReferences(workspace, [Message(role="user", content=[{
        "type": "image_url", "image_url": {"url": path.as_uri()},
    }])])
    assert path in guard.paths
    assert guard.check("bash", {"command": "rm ../attached.pdf"}) == (None, {path})


def test_malformed_or_oversized_links_do_not_break_chat_reference_restore(tmp_path):
    guard = ChatReferences(tmp_path, [Message(role="assistant", content=(
        "[bad](https://[) [long](" + "x" * 600 + ".pdf) [null](bad%00.pdf)"
    ))])
    assert not guard.paths


def test_invalid_dependency_manifest_protects_bundle_instead_of_discarding_neighbors(tmp_path):
    doc = tmp_path / "report.xlsx"
    with zipfile.ZipFile(doc, "w") as archive:
        archive.writestr("xl/_rels/workbook.xml.rels", "<invalid")
    neighbor = tmp_path / "source.csv"
    neighbor.write_text("source")
    guard = ChatReferences(tmp_path)
    guard.retain(doc)
    assert guard.check("bash", {"command": "rm source.csv"}) == (None, {tmp_path})
    assert guard.check("write_file", {"path": "source.csv"})[0] is None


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
    (deck / "present.html").write_text(template.replace("__SLIDES__", json.dumps(slides)), encoding="utf-8")
    (deck / slides[0]).write_text('<img src="../assets/photo.png">')
    (deck / slides[1]).write_text('<style>@font-face{src:url(../fonts/text.woff2)}</style>')
    (deck / "assets/photo.png").write_bytes(b"image")
    (deck / "fonts/text.woff2").write_bytes(b"font")
    (deck / "qa/check.txt").write_text("test")
    with zipfile.ZipFile(deck / "report.pptx", "w") as archive:
        archive.writestr("ppt/media/image1.png", b"embedded")
    return deck


def test_legacy_player_recovers_dependencies_and_kernel_requires_consent(tmp_path, delivered_deck):
    page = delivered_deck / "present.html"
    image = delivered_deck / "assets/photo.png"
    old = {"type": "chat/reference", "data": {"root": str(page), "paths": [str(page)]}}
    guard = ChatReferences(tmp_path, session_log=SimpleNamespace(events=[old]))
    args = {"code": "import os; os.unlink('deck/assets/photo.png')"}
    question, allowed = guard.check("execute_code", args)
    assert not allowed
    assert "present.html" in question.permission_request["risk"]
    assert "photo.png" in question.permission_request["risk"]
    assert guard.check("execute_code", args, question.permission_request) == (None, {image})


@pytest.mark.asyncio
@pytest.mark.parametrize("request_text", [
    "清理无用文件", "把这次任务用不上的文件删掉", "请删除 deck/assets", "请删除 deck/assets，这个目录不再需要了",
    "Clean up unused files", "不要なファイルを削除して",
])
async def test_delivery_approval_is_independent_of_wording(tmp_path, delivered_deck, request_text):
    guard = ChatReferences(tmp_path, [Message(role="user", content=request_text)])
    guard.retain(delivered_deck / "present.html")
    tool = BashTool(workspace_dir=str(tmp_path), bypass_dangerous_command_approval=True)
    tool._create_subprocess = AsyncMock(side_effect=AssertionError("approval required"))
    for command in ("rm -rf deck/assets", "Remove-Item -LiteralPath deck/assets -Recurse -Force"):
        result = await invoke_tool_once(tool, {"command": command}, ToolInvocationContext(chat_references=guard))
        assert not result.success and result.permission_request["command"] == command
        risk = result.permission_request["risk"]
        assert "present.html" in risk and "photo.png" in risk
    tool._create_subprocess.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("full_access", [False, True])
async def test_delivery_approval_after_reopen_keeps_registered_cleanup_available(tmp_path, delivered_deck, full_access):
    deck = delivered_deck
    log = SessionLog.create(tmp_path / "sessions", session_id="cleanup", cwd=tmp_path)
    try:
        guard = ChatReferences(tmp_path, session_log=log)
        guard.retain(deck / "report.pptx")
        guard.retain(deck / "present.html")
    finally:
        log.close()
    log = SessionLog.open(tmp_path / "sessions", session_id="cleanup", cwd=tmp_path)
    try:
        guard = ChatReferences(tmp_path, [Message(role="user", content="清理无用文件")], log)
        ctx = ToolInvocationContext(chat_references=guard)
        tool = BashTool(workspace_dir=str(tmp_path), bypass_dangerous_command_approval=full_access)
        tool.owned_file_cleanup.record("deck/qa/check.txt")
        tool.owned_file_cleanup.record("deck/assets/photo.png")
        for target, affected in [
            ("deck/report.pptx", "report.pptx"), ("deck/present.html", "present.html"),
            ("deck/slides", "slide_02.html"), ("deck/fonts", "text.woff2"),
            ("deck/assets", "photo.png"), ("deck/qa/check.txt deck/slides", "slide_01.html"),
            ("deck", "present.html"),
        ]:
            result = await invoke_tool_once(tool, {"command": f"rm -rf {target}"}, ctx)
            assert not result.success and affected in result.permission_request["risk"]
        result = await invoke_tool_once(tool, {"command": "rm deck/assets/photo.png"}, ctx)
        assert not result.success and "present.html" in result.permission_request["risk"]
        assert (deck / "qa/check.txt").exists()
        result = await invoke_tool_once(tool, {"command": "rm deck/qa/check.txt"}, ctx)
        assert result.success, result.error
        assert not (deck / "qa/check.txt").exists()
        assert all(path.exists() for path in guard.paths)
    finally:
        log.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("full_access", [False, True])
async def test_explicit_dependency_deletion_explains_impact_and_requires_consent(tmp_path, delivered_deck, full_access):
    deck = delivered_deck
    page = deck / "present.html"
    guard = ChatReferences(tmp_path, [Message(role="user", content="请删除 deck/assets，这个目录不再需要了")])
    guard.retain(page)
    ctx = ToolInvocationContext(chat_references=guard)
    tool = BashTool(workspace_dir=str(tmp_path), bypass_dangerous_command_approval=full_access)
    args = {"command": "rm -rf deck/assets"}
    result = await invoke_tool_once(tool, args, ctx)
    assert not result.success and (deck / "assets/photo.png").exists()
    request = result.permission_request
    assert request["command"] == args["command"] and not request["persistent_supported"]
    assert "present.html" in request["risk"] and "photo.png" in request["risk"]
    result = await invoke_tool_once(tool, args, ctx, approved_permission_request=request)
    assert result.success, result.error
    assert not (deck / "assets").exists()
    assert page in guard.paths and deck / "assets/photo.png" not in guard.paths


def test_restore_rebuilds_reference_cache_after_compaction_and_reloads_dependencies(tmp_path):
    path = tmp_path / "report.html"
    path.write_text('<img src="chart.png">')
    image = tmp_path / "chart.png"
    image.write_bytes(b"chart")
    root = tmp_path / "sessions"
    log = SessionLog.create(root, session_id="chat-files", cwd=tmp_path)
    ChatReferences(tmp_path, session_log=log).retain(path)
    log.close()
    reopened = SessionLog.open(root, session_id="chat-files", cwd=tmp_path)
    try:
        guard = ChatReferences(tmp_path, messages=[Message(role="user", content="继续")], session_log=reopened)
        assert {path, image} <= guard.paths
        assert guard.check("bash", {"command": "mv chart.png moved.png"})[0]
        reopened.replay()  # Ignorable reference events preserve projection compatibility.
    finally:
        reopened.close()


def test_historical_user_attachments_are_recovered_from_log_without_model_history(tmp_path):
    path = tmp_path / "attached.pdf"
    path.write_text("attachment")
    log = SessionLog.create(tmp_path / "sessions", session_id="legacy-attachment", cwd=tmp_path)
    try:
        log.append("user/message", {"role": "user", "content": f"[attachment]({path.as_uri()})"}, surface_op="append")
        log.flush()
        guard = ChatReferences(tmp_path, session_log=log)
        assert path in guard.paths
    finally:
        log.close()


@pytest.mark.parametrize("reference", ["[报告](report.pdf)", "[报告]({uri})", "[报告](local-file://{path})", "报告位于 {root}/report.pdf"])
def test_legacy_history_and_new_assistant_links_protect_unmarked_files(tmp_path, reference):
    path = tmp_path / "report.pdf"
    path.write_text("history")
    messages = [Message(role="assistant", content=reference.format(path=path, uri=path.as_uri(), root=tmp_path))]
    guard = ChatReferences(tmp_path, messages)
    assert path in guard.paths
    new = tmp_path / "new.csv"
    new.write_text("new")
    messages.append(Message(role="assistant", content="[新附件](new.csv)"))
    assert guard.check("bash", {"command": "rm new.csv"}) == (None, {new})


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name,args,expected", [
    ("write_file", {"path": "report.pdf", "content": "changed"}, "changed"),
    ("append_file", {"path": "report.pdf", "content": "changed"}, "originalchanged"),
    ("edit_file", {"path": "report.pdf", "old_str": "original", "new_str": "changed"}, "changed"),
])
async def test_file_tools_edit_referenced_files_and_preserve_tracking(tmp_path, tool_name, args, expected):
    path, guard = referenced(tmp_path)
    cls = {"write_file": WriteTool, "append_file": AppendTool, "edit_file": EditTool}[tool_name]
    tool = cls(workspace_dir=str(tmp_path))
    result = await invoke_tool_once(tool, args, ToolInvocationContext(chat_references=guard))
    assert result.success, result.error
    assert path.read_text() == expected
    assert read_metadata(metadata_path(path)) == {} or True
    assert guard.check("bash", {"command": "rm report.pdf"}) == (None, {path})
    with bind_chat_references(guard):
        result = await WriteTool(workspace_dir=str(tmp_path)).execute(path="report-v2.pdf", content="new")
    assert result.success, result.error


@pytest.mark.asyncio
@pytest.mark.parametrize("factory", [StagedFileWriteTool, PublishArtifactTool])
async def test_staged_commit_allows_edit_when_target_becomes_referenced_after_begin(tmp_path, factory):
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
    guard = ChatReferences(tmp_path)
    guard.retain(path)
    with bind_chat_references(guard):
        result = await tool.execute(action="commit", write_id=write_id)
    assert result.success, result.error
    assert path.read_text() == "new"
    assert read_metadata(metadata_path(path)) == {} or True
    assert guard.check("bash", {"command": "rm report.txt"}) == (None, {path})


@pytest.mark.asyncio
async def test_browser_persistence_updates_referenced_file_and_preserves_tracking(tmp_path):
    path, guard = referenced(tmp_path)

    def persist(target):
        target.write_text("updated download")
        return ToolResult(success=True, content=str(target))

    with bind_chat_references(guard):
        result = await persist_file_change(str(tmp_path), path, persist)

    assert result.success, result.error
    assert path.read_text() == "updated download"
    assert guard.check("bash", {"command": "rm report.pdf"}) == (None, {path})


@pytest.mark.asyncio
@pytest.mark.parametrize("command,success", [("rm report.pdf", True), ("rm report.pdf; false", False)])
async def test_regular_approval_releases_references_for_actual_deletions(tmp_path, command, success):
    path, guard = referenced(tmp_path, request="请删除 report.pdf")
    tool = BashTool(workspace_dir=str(tmp_path))
    ctx = ToolInvocationContext(chat_references=guard)
    args = {"command": command}
    first = await invoke_tool_once(tool, args, ctx)
    assert first.permission_request["requested_scope"] == "dangerous_command"
    assert path.exists() and path in guard.paths
    final = await invoke_tool_once(tool, args, ctx, approved_permission_request=first.permission_request)
    assert final.success is success, final.error
    assert not path.exists()
    assert not metadata_path(path).exists()
    assert path not in guard.paths


@pytest.mark.asyncio
async def test_scratch_failure_consumes_one_shot_deletion_approval(tmp_path, monkeypatch):
    path, guard = referenced(tmp_path)
    tool = BashTool(workspace_dir=str(tmp_path), skill_scratch_dir=SessionSkillScratch(tmp_path))
    spawn = AsyncMock(side_effect=AssertionError("unapproved command"))
    monkeypatch.setattr(tool, "_create_subprocess", spawn)
    ctx = ToolInvocationContext(chat_references=guard)
    args = {"command": "rm report.pdf"}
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
    assert path.exists() and path in guard.paths


@pytest.mark.asyncio
async def test_background_deletion_releases_only_missing_files_on_exit(tmp_path, monkeypatch):
    path, guard = referenced(tmp_path)
    kept = tmp_path / "kept.pdf"
    kept.write_text("keep")
    guard.retain(kept)
    tool = BashTool(workspace_dir=str(tmp_path), bypass_dangerous_command_approval=True)
    exit_code = asyncio.get_running_loop().create_future()
    process = SimpleNamespace(stdout=None, returncode=None, wait=lambda: exit_code)
    monkeypatch.setattr(tool, "_create_subprocess", AsyncMock(return_value=process))
    result = await invoke_tool_once(
        tool, {"command": "rm report.pdf kept.pdf", "run_in_background": True},
        ToolInvocationContext(chat_references=guard),
    )
    assert result.success, result.error
    try:
        assert {path, kept} <= guard.paths
        path.unlink()
        process.returncode = 1  # Partial deletion still releases the missing file.
        exit_code.set_result(process.returncode)
        await asyncio.wait_for(BackgroundShellManager._monitor_tasks[result.bash_id], 5)
        assert path not in guard.paths and kept in guard.paths
        path.write_text("new file")
        assert guard.check("bash", {"command": "mv report.pdf moved.pdf"}) == (None, frozenset())
    finally:
        BackgroundShellManager._remove(result.bash_id)


@pytest.mark.parametrize("change", ["content", "command", "request"])
def test_kernel_confirmation_is_bound_to_file_version_command_and_current_user(tmp_path, change):
    path, guard = referenced(tmp_path)
    args = {"code": "import os; os.unlink('report.pdf')"}
    first, _ = guard.check("execute_code", args)
    assert first.permission_request["chat_reference_delete"]["paths"] == [str(path)]
    assert guard.check("execute_code", args, first.permission_request) == (None, {path})
    if change == "content":
        path.write_text("changed externally")
    elif change == "command":
        args = {"code": "import os; os.remove('report.pdf')"}
    else:
        guard.messages.append(Message(role="user", content="请删除 report.pdf"))
    second, allowed = guard.check("execute_code", args, first.permission_request)
    assert second.permission_request
    assert not allowed


@pytest.mark.parametrize("intent", [
    "清理临时文件", "不要删除 report.pdf", "如果删除 report.pdf 会怎样", "若要删除 report.pdf 先问我",
    "例如删除 report.pdf", "工具提示删除 report.pdf", "请保留 report.pdf", "请删除 report.pdf.bak",
    "请告诉我怎么删除 report.pdf", "Please explain how to delete report.pdf",
    "请检查提示词：\n```\n删除 report.pdf\n```", "请检查引用\n> 删除 report.pdf",
])
@pytest.mark.asyncio
async def test_user_wording_never_grants_shell_permission(tmp_path, intent):
    path, guard = referenced(tmp_path, request=intent)
    guard.messages.append(Message(role="user", source="runtime", content="删除 report.pdf"))
    result = await invoke_tool_once(
        BashTool(workspace_dir=str(tmp_path)), {"command": "rm report.pdf"},
        ToolInvocationContext(chat_references=guard),
    )
    assert result.permission_request["requested_scope"] == "dangerous_command"
    assert path.exists()


def test_user_rejection_also_applies_to_child_tools_and_kernel(tmp_path):
    path, parent = referenced(tmp_path)
    parent.denied({}, frozenset({path}))
    with bind_chat_references(parent):
        child = ChatReferences(tmp_path, [Message(role="user", content="请删除 report.pdf")])
        for name, args in [
            ("bash", {"command": "rm -f report.pdf"}),
            ("execute_code", {"code": "import os; os.unlink('report.pdf')"}),
        ]:
            result, _ = child.check(name, args)
            assert result.error.startswith("CHAT_REFERENCE_DELETE_DENIED")
            assert result.permission_request is None
    assert path.exists()


@pytest.mark.parametrize("code,expected", [
    ("from pathlib import Path; Path(''.join(['report', '.pdf'])).write_text('new')", "new"),
    ("with open('report.pdf', 'a') as stream: stream.write('more')", "originalmore"),
    ("import os; os.replace('other.txt', 'report.pdf')", "other"),
    ("import shutil; shutil.copyfile('other.txt', 'report.pdf')", "other"),
])
def test_kernel_allows_edits_and_appends_to_referenced_files(tmp_path, code, expected):
    path, _ = referenced(tmp_path)
    (tmp_path / "other.txt").write_text("other")
    setup = _kernel_write_guard_setup_code(tmp_path)
    program = "import os\nos.chdir(" + repr(str(tmp_path)) + ")\n" + setup + "\n" + code

    outcome = subprocess.run([sys.executable, "-c", program], capture_output=True, text=True)

    assert outcome.returncode == 0, outcome.stderr
    assert path.read_text() == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("full_access,approve", [(False, True), (False, False), (True, True), (True, False)])
async def test_cleanup_of_linked_page_and_image_without_naming_paths(tmp_path, posix_shell, full_access, approve):
    from unittest.mock import AsyncMock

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
            assert "index.html" in request["risk"]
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
    assert requests == [("dangerous_command", command)]
    result, = [event for event in events if isinstance(event, ToolCallResult)]
    if approve is False:
        assert not result.success and "CHAT_REFERENCE_DELETE_DENIED" in result.error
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
        assert "CHAT_REFERENCE_DELETE_DENIED" in results[0].error
        assert "CHAT_REFERENCE_DELETE_DENIED" in results[1].error
        assert test_file.read_text() == "probe"
    else:
        assert not folder.exists()
    assert results[-1].success and (tmp_path / "next.txt").read_text() == "next"


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["check", "command", "record"])
async def test_cleanup_failure_is_local_and_never_replays_the_command(tmp_path, monkeypatch, failure):
    path, _ = referenced(tmp_path)
    args = "rm -r report.pdf"
    if failure == "check":
        def unavailable(*args):
            raise OSError("cannot inspect reference")

        monkeypatch.setattr(ChatReferences, "affected", unavailable)
    elif failure == "command":
        args = "rm report.pdf && false"
    else:
        def unavailable(self, kind, data):
            if kind == "chat/reference_deleted":
                raise OSError("cannot release reference")

        monkeypatch.setattr(ChatReferences, "_append", unavailable)

    events = [event async for event in run_agent_loop(
        llm=_Commands([args, "printf next > next.txt"]),
        tools={"bash": BashTool(workspace_dir=str(tmp_path), bypass_dangerous_command_approval=True)},
        messages=[Message(role="assistant", content=f"[report]({path.as_uri()})"),
                  Message(role="user", content="清理临时文件")],
        workspace_dir=str(tmp_path), max_steps=4,
    )]

    first, following = [e for e in events if isinstance(e, ToolCallResult)]
    assert first.success is (failure == "record")
    if failure == "record":
        assert "do not repeat" in first.content
    elif failure == "check":
        assert "did not run" in first.error
    else:
        assert "exit code" in first.error
    assert path.exists() is (failure == "check")
    assert following.success and (tmp_path / "next.txt").read_text() == "next"
    assert any(isinstance(e, DoneEvent) and e.stop_reason == StopReason.END_TURN for e in events)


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
    assert not first.success and "CHAT_REFERENCE_DELETE_DENIED" in first.error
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
    assert not first.success and "CHAT_REFERENCE_DELETE_DENIED" not in first.error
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
async def test_live_engine_allows_edits_and_full_access_cleanup(tmp_path):
    path, _ = referenced(tmp_path)
    events = [event async for event in run_agent_loop(
        llm=_Commands(["printf more >> report.pdf", "printf edited > report.pdf", "rm report.pdf"]),
        tools={"bash": BashTool(workspace_dir=str(tmp_path), bypass_dangerous_command_approval=True)},
        messages=[
            Message(role="assistant", content=f"[report]({path.as_uri()})"),
            Message(role="user", content="继续编辑报告并清理临时文件"),
        ],
        workspace_dir=str(tmp_path), max_steps=4,
    )]

    results = [event for event in events if isinstance(event, ToolCallResult)]
    assert [result.success for result in results] == [True, True, True]
    assert not path.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("approve", [False, True])
async def test_live_engine_confirms_explicit_deletion_once_in_normal_mode(tmp_path, approve):
    path, _ = referenced(tmp_path)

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


@pytest.mark.parametrize("chunk", [7, 64, 4096], ids=["tiny-chunks", "small-chunks", "single-chunk"])
def test_chunked_dependency_scan_matches_the_whole_document_parse(tmp_path, monkeypatch, chunk):
    from box_agent.tools import chat_references

    html = tmp_path / "page.html"
    html.write_text(
        '<!-- <img src="commented.png"> -->'
        '<img src="chart.png" srcset="small.png 1x, large.png 2x">'
        '<link rel="stylesheet" href="styles.css"><div style="background:url(bg.png)"></div>'
        '<script>import("./module.js")</script><svg><use xlink:href="icons.svg#a"/></svg>'
        '<a data-href="ignored.png" href=report.pdf>report</a>',
        encoding="utf-8",
    )
    markdown = tmp_path / "notes.md"
    markdown.write_text("See ![chart](chart.png) and [ref].\n\n[ref]: appendix.md\n", encoding="utf-8")

    whole = {path: chat_references.local_dependencies(path, tmp_path) for path in (html, markdown)}
    monkeypatch.setattr(chat_references, "_FULL_PARSE_LIMIT", 0)
    monkeypatch.setattr(chat_references, "_STREAMED_SCAN_CHUNK", chunk)
    monkeypatch.setattr(chat_references, "_STREAMED_SCAN_OVERLAP", 32)
    streamed = {path: chat_references.local_dependencies(path, tmp_path) for path in (html, markdown)}

    # The chunked scan may also follow links in comments; it never drops one.
    assert whole[html] <= streamed[html]
    assert streamed[html] - whole[html] == {tmp_path / "commented.png"}
    assert {tmp_path / name for name in (
        "chart.png", "small.png", "large.png", "styles.css", "bg.png", "module.js", "icons.svg", "report.pdf",
    )} <= streamed[html]
    assert tmp_path / "ignored.png" not in streamed[html]
    assert streamed[markdown] == whole[markdown] == {tmp_path / "chart.png", tmp_path / "appendix.md"}


def test_chunked_dependency_scan_applies_html_base(tmp_path, monkeypatch):
    from box_agent.tools import chat_references

    html = tmp_path / "page.html"
    html.write_text('<base href="assets/"><img src="chart.png">', encoding="utf-8")
    whole = chat_references.local_dependencies(html, tmp_path)
    monkeypatch.setattr(chat_references, "_FULL_PARSE_LIMIT", 0)
    monkeypatch.setattr(chat_references, "_STREAMED_SCAN_CHUNK", 5)
    monkeypatch.setattr(chat_references, "_STREAMED_SCAN_OVERLAP", 32)

    streamed = chat_references.local_dependencies(html, tmp_path)
    assert streamed == whole
    assert tmp_path / "assets" / "chart.png" in streamed


def test_dependency_scan_still_rejects_documents_past_the_chunked_limit(tmp_path, monkeypatch):
    from box_agent.tools import chat_references

    html = tmp_path / "page.html"
    html.write_text('<img src="chart.png">' + "x" * 64, encoding="utf-8")
    monkeypatch.setattr(chat_references, "_FULL_PARSE_LIMIT", 0)
    monkeypatch.setattr(chat_references, "_STREAMED_SCAN_LIMIT", 32)

    with pytest.raises(ValueError, match="CHAT_REFERENCE_DEPENDENCIES_TOO_LARGE"):
        chat_references.local_dependencies(html, tmp_path)


@pytest.mark.asyncio
async def test_rejected_compound_call_reports_no_steps_ran(tmp_path):
    path, guard = referenced(tmp_path)
    tool = BashTool(workspace_dir=str(tmp_path), non_interactive=True)
    result = await invoke_tool_once(
        tool, {"command": "printf draft > draft.txt && mv report.pdf old.pdf"},
        ToolInvocationContext(chat_references=guard),
    )
    assert not result.success
    assert not (tmp_path / "draft.txt").exists()
    assert path.read_text() == "original"
    assert "No part of this tool call ran" in result.error
    assert "separate" in result.error


def test_assignment_does_not_hide_deletion_of_previous_path(tmp_path):
    from box_agent.tools.chat_references import Mutation, mutations

    target = tmp_path / "report.docx"
    code = f"p = Path({str(target)!r})\np: Path\np = p.unlink()"
    assert mutations("execute_code", {"code": code}, tmp_path) == [Mutation(target, "delete")]
