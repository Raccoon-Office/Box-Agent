"""Line pagination remains exact; oversized pages can also resume mid-line."""

import hashlib
import io
import json
import re
import tracemalloc

import pytest

from box_agent.context_resources import ContextResourceLedger
from box_agent.events import ArtifactEvent, ToolCallResult
from box_agent.kernel.tool_result_pipeline import ToolResultPipelineInput, process_tool_result
from box_agent.runtime import run_agent_loop
from box_agent.schema import FunctionCall, Message, StreamEvent, ToolCall
from box_agent.tool_result_storage import ToolResultStorage
from box_agent.tools.base import ToolResult
from box_agent.tools.file import read_tool
from box_agent.tools.file.read_tool import ReadTool


def fragment_text(content):
    return content.split("\n", 1)[1].rsplit("\n[Hint: ", 1)[0]


@pytest.mark.parametrize("data,ending", [
    (b"alpha\n", "\n"), (b"alpha", ""), (b"alpha\r\n", "\r\n"),
    (b"alpha\r", "\r"), (b"", ""), (b"alpha\n\n", "\n"),
])
async def test_model_read_view_identifies_original_eof_newline(tmp_path, monkeypatch, data, ending):
    # Exercise CRLF across scan blocks as well as the ordinary line-view path.
    monkeypatch.setattr(read_tool, "READ_BLOCK_BYTES", 1)
    path = tmp_path / "source.txt"
    path.write_bytes(data)
    result = await ReadTool(str(tmp_path)).execute(str(path))
    assert result.success, result.error
    assert result.raw_output["eof_newline"] == ending
    outcome = process_tool_result(ToolResultPipelineInput(
        messages=[], tool_call_id="read", tool_name="read_file", arguments={"path": str(path)},
        result=result, visible_content=result.content, visible_error=None,
        result_storage=ToolResultStorage(tmp_path / "results"),
    ))
    assert outcome.visible_content == result.content
    assert outcome.model_content.startswith(f"File: {path}\n{result.content}")
    assert f"File EOF newline: {ending!r}; '' means none." in outcome.model_content
    assert "byte_offset=0" in outcome.model_content


async def test_model_read_views_expose_newline_difference_hidden_by_numbered_lines(tmp_path):
    views = []
    for name, data in [("source.json", b'{"amount":29}\n'), ("copy.json", b'{"amount":29}')]:
        path = tmp_path / name
        path.write_bytes(data)
        result = await ReadTool(str(tmp_path)).execute(str(path))
        assert result.success, result.error
        outcome = process_tool_result(ToolResultPipelineInput(
            messages=[], tool_call_id=name, tool_name="read_file", arguments={"path": str(path)},
            result=result, visible_content=result.content, visible_error=None,
            result_storage=ToolResultStorage(tmp_path / "results"),
        ))
        views.append(outcome)
    assert views[0].visible_content == views[1].visible_content
    assert views[0].model_content != views[1].model_content
    assert "File EOF newline: '\\n';" in views[0].model_content
    assert "File EOF newline: '';" in views[1].model_content


@pytest.mark.parametrize("legacy_first_read", [False, True])
async def test_model_eof_metadata_keeps_repeated_read_coverage_and_receipts(tmp_path, legacy_first_read):
    path = tmp_path / "source.txt"
    path.write_bytes(b"alpha\n")
    tool = ReadTool(str(tmp_path))
    ledger = ContextResourceLedger()
    messages = []
    outcomes = []
    for call_id in ("first", "repeat"):
        result = await tool.execute(str(path))
        if legacy_first_read and call_id == "first":
            result.raw_output.pop("eof_newline")
        outcome = process_tool_result(ToolResultPipelineInput(
            messages=messages, tool_call_id=call_id, tool_name="read_file",
            arguments={"path": str(path)}, result=result,
            visible_content=result.content, visible_error=None,
            result_storage=ToolResultStorage(tmp_path / "results"), resource_ledger=ledger,
        ))
        assert ledger.source("first") is not None
        assert messages[-1].content == outcome.model_content
        if legacy_first_read and call_id == "first":
            assert outcome.model_content == f"File: {path}\n{result.content}"
        else:
            assert "File EOF newline: '\\n';" in outcome.model_content
        outcomes.append(outcome)
    assert ledger.source_ids == ("first",)
    assert ledger.receipt_ids == ("repeat",)
    assert outcomes[0].model_content != outcomes[1].model_content
    assert len(outcomes[1].model_content) <= 300
    assert "Sources: first" in outcomes[1].model_content


async def test_multi_source_read_receipt_keeps_guidance_and_eof_newline(tmp_path):
    path = tmp_path / "source.txt"
    path.write_bytes(b"alpha\r\nbeta\r\ngamma\r\n")
    tool = ReadTool(str(tmp_path))
    ledger = ContextResourceLedger()
    storage = ToolResultStorage(tmp_path / "results")
    messages = []

    async def read(call_id, offset, limit, *, refresh=False):
        arguments = dict(path=str(path), offset=offset, limit=limit, refresh=refresh)
        result = await tool.execute(**arguments)
        assert result.success, result.error
        return process_tool_result(ToolResultPipelineInput(
            messages=messages, tool_call_id=call_id, tool_name="read_file",
            arguments=arguments, result=result, visible_content=result.content,
            visible_error=None, result_storage=storage, resource_ledger=ledger,
        )).model_content

    page_ids = [f"call_{digit * 36}" for digit in "0123"]
    await read(page_ids[0], 1, 1)
    await read(page_ids[1], 1, 1, refresh=True)  # Use the one full reload for this version.
    await read(page_ids[2], 2, 1)
    await read(page_ids[3], 3, 1)
    for refresh, guidance in (
        (False, "Use refresh=true once if exact content must be reloaded."),
        (True, "File content version is unchanged. Reuse sources; reread after changes."),
    ):
        call_id = f"repeat-{refresh}"
        receipt = await read(call_id, 1, 3, refresh=refresh)
        assert call_id in ledger.receipt_ids
        assert len(receipt) <= 300
        assert guidance in receipt.splitlines()
        assert "File EOF newline: '\\r\\n';" in receipt
        sources = next(line.removeprefix("Sources: ") for line in receipt.splitlines()
                       if line.startswith("Sources: ")).split(",")
        assert 0 < len(sources) < 3
        assert set(sources) <= set(page_ids)


async def test_model_eof_metadata_does_not_register_hook_modified_read_coverage(tmp_path):
    path = tmp_path / "source.txt"
    path.write_bytes(b"alpha\n")
    result = await ReadTool(str(tmp_path)).execute(str(path))
    ledger = ContextResourceLedger()
    process_tool_result(ToolResultPipelineInput(
        messages=[], tool_call_id="modified", tool_name="read_file", arguments={"path": str(path)},
        result=result, visible_content="hook changed the output", visible_error=None,
        result_storage=ToolResultStorage(tmp_path / "results"), resource_ledger=ledger,
    ))
    assert ledger.source_ids == ()


@pytest.mark.parametrize("relative,pinned", [
    ("method/SKILL.md", True), ("method/references/contract.md", True),
    ("method/workflows/export.md", True), ("method/scripts/helper.py", False),
    ("../outside/SKILL.md", False),
])
async def test_managed_reads_pin_instructions_without_a_skills_directory_name(tmp_path, relative, pinned):
    root = tmp_path / "downloaded-methods"
    root.mkdir()
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("method body")
    result = await ReadTool(str(tmp_path), builtin_skills_dir=root).execute(str(path))
    assert result.success, result.error
    expected = "instruction_pinned" if pinned else "reconstructable"
    assert result.raw_output["context_resource"]["resource_class"] == expected


@pytest.mark.parametrize("block_size", [4, 7, 17, 65536])
@pytest.mark.parametrize("offset,limit", [(1, 20), (3, 2), (100, 1)])
def test_bounded_scanning_preserves_existing_line_and_hash_semantics(monkeypatch, block_size, offset, limit):
    monkeypatch.setattr(read_tool, "READ_BLOCK_BYTES", block_size)
    data = b"first\r\n\n" + "中文😀\rinside\n".encode() + b"bad\xe4\xb8!\nlast\r"
    expected = []
    for raw in io.BytesIO(data):
        text = raw.decode("utf-8", errors="replace")
        if text.endswith("\r\n"):
            text = text[:-2] + "\n"
        elif text.endswith("\r"):
            text = text[:-1] + "\n"
        expected.append(text)
    page = read_tool._scan_read_page(io.BytesIO(data), offset, limit)
    assert page.lines == expected[offset - 1:offset - 1 + limit]
    assert page.selected_chars == sum(map(len, page.lines))
    assert page.source_chars == sum(map(len, expected))
    assert page.total_lines == len(expected)
    assert page.content_version == hashlib.sha256(data).hexdigest()


@pytest.mark.parametrize("content", [
    "a" * 170_000,
    "中文😀e\u0301" * 30_000,
    "leading\r\n" + "中文" * 60_000 + "\r\nend\r",
    "short line\n" * 12_000,
], ids=["ascii-line", "unicode-line", "mixed-newlines", "ordinary-lines"])
async def test_fragments_recover_the_file_once_and_keep_unicode(tmp_path, content):
    path = tmp_path / "data.json"
    data = content.encode("utf-8")
    path.write_bytes(data)
    tool = ReadTool(str(tmp_path))
    arguments = {"path": str(path), "limit": 2000}
    parts = []
    byte_end = 0
    while True:
        result = await tool.invoke(arguments)
        assert result.success, result.error
        raw = result.raw_output
        if not raw.get("partial"):
            # The short-lines case preserves the existing 2000-line page.
            assert content.startswith("short line")
            assert raw["next_offset"] == 2001
            assert raw["selected_line_count"] == 2000
            assert raw["context_resource"]["content_version"] == hashlib.sha256(data).hexdigest()
            return
        assert raw["start_byte"] == byte_end
        assert raw["end_byte"] > byte_end
        assert "context_resource" not in raw
        assert "\ufffd" not in result.content
        parts.append(fragment_text(result.content))
        byte_end = raw["end_byte"]
        assert len(result.content) < 20_000
        if raw["next_byte_offset"] is None:
            break
        arguments = {"path": str(path), "byte_offset": raw["next_byte_offset"]}
    assert "".join(parts) == content
    assert byte_end == len(data)
    assert raw["has_more"] is False


async def test_oversized_line_page_starts_at_requested_line_and_continues_to_eof(tmp_path, monkeypatch):
    monkeypatch.setattr(read_tool, "MAX_READ_CHARS", 20)
    monkeypatch.setattr(read_tool, "READ_FRAGMENT_BYTES", 13)
    path = tmp_path / "data.txt"
    selected = "中文😀" * 20 + "\n" + "second selected line\n"
    path.write_text("skip\n" + selected + "after\n", encoding="utf-8", newline="")
    tool = ReadTool(str(tmp_path))
    result = await tool.execute(str(path), offset=2, limit=2)
    parts = []
    while True:
        assert result.success, result.error
        parts.append(fragment_text(result.content))
        position = result.raw_output["next_byte_offset"]
        if position is None:
            break
        # Byte mode wins over stale/default line parameters from the caller.
        result = await tool.execute(str(path), byte_offset=position, offset=1, limit=1)
    assert "".join(parts) == selected + "after\n"
    following = await tool.execute(str(path), offset=4, limit=1)
    assert following.content == "     4|after"


@pytest.mark.parametrize("ending", ["\n", "\r\n", ""])
async def test_split_utf8_and_crlf_are_never_lost_or_duplicated(tmp_path, monkeypatch, ending):
    monkeypatch.setattr(read_tool, "MAX_READ_CHARS", 20)
    monkeypatch.setattr(read_tool, "READ_BLOCK_BYTES", 7)
    monkeypatch.setattr(read_tool, "READ_FRAGMENT_BYTES", 7)
    path = tmp_path / "unicode.txt"
    original = (("abcd中文😀" + ending) * 10).encode()
    path.write_bytes(original)
    tool = ReadTool(str(tmp_path))
    result = await tool.execute(str(path))
    parts = []
    while True:
        assert result.success, result.error
        parts.append(fragment_text(result.content))
        position = result.raw_output["next_byte_offset"]
        if position is None:
            break
        result = await tool.execute(str(path), byte_offset=position)
    assert "".join(parts) == original.decode()


async def test_invalid_utf8_is_reported_and_byte_offsets_still_advance(tmp_path):
    path = tmp_path / "damaged.txt"
    original = (b"x" * (read_tool.READ_FRAGMENT_BYTES - 1) + b"\xe4\xb8!\xff") * 7
    path.write_bytes(original)
    tool = ReadTool(str(tmp_path))
    result = await tool.execute(str(path))
    parts = []
    while True:
        assert result.success, result.error
        parts.append(fragment_text(result.content))
        position = result.raw_output["next_byte_offset"]
        if position is None:
            break
        result = await tool.execute(str(path), byte_offset=position)
    assert "".join(parts) == original.decode("utf-8", errors="replace")
    assert result.raw_output["end_byte"] == len(original)


async def test_continuation_does_not_rescan_the_file_and_still_checks_permissions(tmp_path, monkeypatch):
    path = tmp_path / "data.txt"
    path.write_text("x" * 120_000, encoding="utf-8")
    tool = ReadTool(str(tmp_path))

    def no_scan(*args):
        raise AssertionError("continuation must seek to the saved position")

    monkeypatch.setattr(read_tool, "_scan_read_page", no_scan)
    first = await tool.execute(str(path), byte_offset=0)
    assert first.success, first.error
    result = await tool.execute(str(path), byte_offset=first.raw_output["next_byte_offset"])
    assert result.success, result.error
    monkeypatch.setattr(tool, "_validate_readable_file", lambda *args: ToolResult(success=False, error="permission denied"))
    denied = await tool.execute(str(path), byte_offset=result.raw_output["next_byte_offset"])
    assert denied.error == "permission denied"


@pytest.mark.parametrize("byte_offset", [-1, True, "0"])
async def test_invalid_byte_offset_returns_a_tool_error(tmp_path, byte_offset):
    path = tmp_path / "data.txt"
    path.write_text("text", encoding="utf-8")
    result = await ReadTool(str(tmp_path)).execute(str(path), byte_offset=byte_offset)
    assert not result.success
    assert "non-negative integer" in result.error


@pytest.mark.parametrize("data,byte_offset", [(b"", 0), (b"abc", 3), (b"abc", 10)])
async def test_byte_reads_at_or_beyond_eof_finish_without_continuation(tmp_path, data, byte_offset):
    path = tmp_path / "data.txt"
    path.write_bytes(data)
    result = await ReadTool(str(tmp_path)).execute(str(path), byte_offset=byte_offset)
    assert result.success
    assert fragment_text(result.content) == ""
    assert result.raw_output["next_byte_offset"] is None
    assert result.raw_output["has_more"] is False


async def test_incomplete_utf8_at_eof_finishes_with_a_replacement_notice(tmp_path):
    path = tmp_path / "data.txt"
    path.write_bytes(b"abc\xe4\xb8")
    result = await ReadTool(str(tmp_path)).execute(str(path), byte_offset=0)
    assert result.success
    assert fragment_text(result.content) == "abc\ufffd"
    assert result.raw_output["end_byte"] == 5
    assert result.raw_output["next_byte_offset"] is None
    assert "Non-UTF-8 bytes" in result.content


async def test_large_selected_and_skipped_lines_do_not_expand_read_buffers(tmp_path):
    path = tmp_path / "large.txt"
    with path.open("wb") as stream:
        for _ in range(2048):
            stream.write(b"x" * 8192)
        stream.write(b"\nsmall\n")
    tool = ReadTool(str(tmp_path))
    tracemalloc.start()
    try:
        first = await tool.execute(str(path), limit=1)
        second = await tool.execute(str(path), offset=2, limit=1)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert first.success and first.raw_output["next_byte_offset"]
    assert second.content == "     2|small"
    assert peak < 3 * 1024 * 1024


async def test_complete_externalized_json_can_be_recovered_through_read_file(tmp_path):
    from box_agent.tools.engine.results import ToolResultPipelineInput, process_tool_result

    raw = {"rows": [{"description": "中文" * 1000}] * 25, "status": "ok"}
    result = ToolResult(success=True, content="Query complete", raw_output=raw)
    outcome = process_tool_result(ToolResultPipelineInput(
        messages=[], tool_call_id="query-1", tool_name="mcp_query", arguments={},
        result=result, visible_content=result.content, visible_error=None,
        result_storage=ToolResultStorage(tmp_path), session_id="test",
    ))
    path = outcome.events[0].raw_output["_persisted_output"]["path"]
    tool = ReadTool(str(tmp_path))
    arguments = {"path": path, "limit": 1}
    parts = []
    while True:
        read = await tool.invoke(arguments)
        assert read.success, read.error
        parts.append(fragment_text(read.content))
        position = read.raw_output["next_byte_offset"]
        if position is None:
            break
        arguments = {"path": path, "byte_offset": position}
    assert json.loads("".join(parts)) == raw


async def test_agent_reads_every_fragment_without_suppressing_or_externalizing_it(tmp_path):
    text = "x" * 110_000 + "中文😀" * 2_000
    path = tmp_path / "result.json"
    path.write_text(text, encoding="utf-8")
    tool = ReadTool(str(tmp_path))
    ledger = ContextResourceLedger()

    class ReaderLLM:
        def __init__(self):
            self.parts = []
            self.calls = 0

        async def generate(self, **kwargs):
            raise AssertionError("No summarization is needed for this bounded fixture")

        async def generate_stream(self, messages, **kwargs):
            self.calls += 1
            arguments = {"path": str(path), "limit": 1}
            if self.calls > 1:
                message = next(m for m in reversed(messages) if m.role == "tool")
                header, fragment = message.content.split("\n", 1)
                assert header == f"File: {path}"
                assert fragment.startswith("[File fragment:")
                assert len(message.content) < 20_000
                self.parts.append(fragment_text(fragment))
                position = re.search(r'byte_offset=(\d+)', fragment)
                if position is None:
                    yield StreamEvent(type="text", delta="Finished reading")
                    yield StreamEvent(type="finish", finish_reason="stop")
                    return
                arguments = {"path": str(path), "byte_offset": int(position[1])}
            yield StreamEvent(type="finish", finish_reason="tool", tool_calls=[
                ToolCall(id=f"read-{self.calls}", type="function", function=FunctionCall(name="read_file", arguments=arguments)),
            ])

    llm = ReaderLLM()
    events = [event async for event in run_agent_loop(
        llm=llm, messages=[Message(role="user", content="Read this file completely")],
        tools={tool.name: tool}, max_steps=30, workspace_dir=str(tmp_path), token_limit=200_000,
        tool_result_storage=ToolResultStorage(tmp_path / "outputs"), context_resource_ledger=ledger,
    )]
    assert "".join(llm.parts) == text
    assert all(ledger.source(f"read-{n}") is None for n in range(1, llm.calls))
    assert not (tmp_path / "outputs").exists()


async def test_host_plugin_script_usage_page_is_exact_and_optional(tmp_path, monkeypatch):
    root = tmp_path / "plugins" / "skills"
    path = root / "example/scripts/create.py"
    path.parent.mkdir(parents=True)
    monkeypatch.setenv("BOX_AGENT_HOME", str(tmp_path))
    monkeypatch.setenv("BOX_AGENT_PLUGIN_SKILLS_DIR", str(root))
    source = b'"""Plugin usage: create PROJECT\r\nUse --help for options.\r\n"""\r\nprint(42)\r\n'
    path.write_bytes(source)
    read = ReadTool(str(tmp_path))
    summary = await read.execute(str(path))
    data = summary.raw_output
    assert summary.success and data["has_more"] and data["next_offset"] == 4
    assert data["selected_line_count"] == 3 and data["total_lines"] == 4
    assert data["selected_char_count"] == len(source.split(b"print")[0].replace(b"\r", b""))
    assert "create PROJECT" in summary.content and "print(42)" not in summary.content
    assert "offset=4" in summary.content
    descriptor = data[read_tool.CONTEXT_RESOURCE_RAW_KEY]
    assert descriptor["end_line"] == 3
    assert descriptor["content_version"] == hashlib.sha256(source).hexdigest()
    for options in ({"offset": 4}, {"limit": 4}, {"offset": 1}, {"refresh": True}, {"byte_offset": 0}):
        result = await read.execute(str(path), **options)
        assert "print(42)" in result.content and not result.raw_output["has_more"]


async def test_script_usage_paging_is_limited_to_opted_in_installed_scripts(tmp_path, monkeypatch):
    root = tmp_path / "plugins" / "skills"
    monkeypatch.setenv("BOX_AGENT_HOME", str(tmp_path))
    monkeypatch.setenv("BOX_AGENT_PLUGIN_SKILLS_DIR", str(root))
    read = ReadTool(str(tmp_path))
    header = '"""Plugin usage: tool\n"""\n'
    for path, prefix in [
        (tmp_path / "scripts/tool.py", header),
        (root / "example/scripts/tool.py", header.replace("Plugin usage:", "Usage:")),
        (root / "example/references/tool.py", header),
        (root / "example/scripts/tool.md", header),
        (root / "example/scripts/tool.py", '"""Ordinary documentation.\n"""\n'),
        (root / "example/scripts/tool.py", '"""Plugin usage: not closed\n'),
    ]:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(prefix + "print(42)\n")
        assert "print(42)" in (await read.execute(str(path))).content
    link = root / "example/scripts/link.py"
    link.symlink_to(tmp_path / "scripts/tool.py")
    assert "print(42)" in (await read.execute(str(link))).content
    monkeypatch.delenv("BOX_AGENT_PLUGIN_SKILLS_DIR")
    link.unlink()
    link.write_text(header + "print(42)\n")
    assert "print(42)" in (await read.execute(str(link))).content


@pytest.mark.parametrize("parallel_safe", [False, True], ids=["serial", "parallel"])
async def test_read_sources_identify_model_results_without_claiming_artifacts(tmp_path, parallel_safe):
    files = {"shared.txt": "alpha", "note[out.png].txt": "beta [real.png]"}
    for name, text in files.items():
        (tmp_path / name).write_text(text)
    for image in ("out.png", "real.png"):
        (tmp_path / image).write_bytes(b"\x89PNG")

    class Reader(ReadTool):
        async def execute(self, path, **kwargs):
            result = await super().execute(path, **kwargs)
            if path == "shared.txt":
                # A different task updates the file between workspace snapshots.
                (tmp_path / path).write_text("unrelated revision")
            return result

    class Model:
        replies = None

        async def generate_stream(self, messages, **kwargs):
            if self.replies is None:
                self.replies = {}
                yield StreamEvent(type="finish", finish_reason="tool_use", tool_calls=[
                    ToolCall(id=f"read-{i}", type="function", function=FunctionCall(
                        name="read_file", arguments={"path": name},
                    )) for i, name in enumerate(files)
                ])
            else:
                self.replies = {m.tool_call_id: m.content for m in messages if m.role == "tool"}
                yield StreamEvent(type="finish", finish_reason="stop")

    tool, model = Reader(str(tmp_path)), Model()
    tool.parallel_safe = parallel_safe
    events = [event async for event in run_agent_loop(
        llm=model, tools={tool.name: tool}, messages=[Message(role="user", content="Read both files")],
        workspace_dir=str(tmp_path), max_steps=2,
    )]
    assert [(e.tool_call_id, e.filename) for e in events if isinstance(e, ArtifactEvent)] == [
        ("read-1", "real.png"),
    ]
    visible = {e.tool_call_id: e.content for e in events if isinstance(e, ToolCallResult)}
    for i, (name, text) in enumerate(files.items()):
        assert visible[f"read-{i}"] == f"     1|{text}"
        assert model.replies[f"read-{i}"].startswith(f"File: {name}\n     1|{text}\n")


async def test_empty_file_stays_empty_during_sub_agent_prefetch(tmp_path):
    from box_agent.tools.sub_agent_tool import _read_all_pages

    (tmp_path / "empty.txt").touch()
    result = await _read_all_pages(ReadTool(str(tmp_path)).invoke, "empty.txt")
    assert result.success and result.content == ""


async def test_read_source_label_stays_on_one_line(tmp_path):
    result = ToolResult(success=True, content="     1|alpha", raw_output={"truncated": False})
    outcome = process_tool_result(ToolResultPipelineInput(
        messages=[], tool_call_id="read", tool_name="read_file", arguments={"path": "x\r\ny.txt"},
        result=result, visible_content=result.content, visible_error=None,
        result_storage=ToolResultStorage(tmp_path / "results"),
    ))
    assert outcome.model_content == "File: x\\r\\ny.txt\n     1|alpha"
    assert outcome.visible_content == result.content


async def test_read_source_header_is_not_an_artifact_reference(tmp_path, monkeypatch):
    # "[name.ext]" means an artifact. A bracketed header made every read scan the workspace.
    from box_agent.tools.engine import artifact_results

    (tmp_path / "logs").mkdir()
    (tmp_path / "logs" / "a[out.png].txt").write_text("alpha\n")
    content = (await ReadTool(str(tmp_path)).execute("logs/a[out.png].txt")).content
    scans = []
    real_scan_root = artifact_results._artifact_scan_root
    monkeypatch.setattr(artifact_results, "_artifact_scan_root",
                        lambda workspace: scans.append(workspace) or real_scan_root(workspace))
    assert artifact_results._detect_artifacts("call", "read_file", content, str(tmp_path)) == []
    assert scans == []
    # A real reference still reaches the scan.
    (tmp_path / "out.png").write_bytes(b"\x89PNG")
    artifact_results._detect_artifacts("call", "write_file", "Saved [out.png]", str(tmp_path))
    assert scans and set(scans) == {str(tmp_path)}
