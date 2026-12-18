"""Round trips through the read_file and edit_file tool contracts."""

import asyncio
import hashlib
import threading

import pytest

from box_agent.tools import file_tools, safety
from box_agent.tools.file import read_tool
from box_agent.tools.file.read_tool import ReadTool
from box_agent.tools.file_tools import EditTool


@pytest.fixture
def editor(tmp_path, monkeypatch):
    monkeypatch.setattr(safety, "TRASH_DIR", tmp_path / "backups")
    return EditTool(str(tmp_path), allow_full_access=False)


async def test_missing_edit_suggests_retry_with_a_unique_substring(tmp_path, editor):
    path = tmp_path / "page.html"
    path.write_text("<button>Send</button>")
    result = await editor.execute(path.name, "<p>Send</p>", "Submit")
    assert not result.success and "No changes made" in result.error
    assert "read_file" in result.error and "unique substring" in result.error
    assert path.read_text() == "<button>Send</button>"
    retry = await editor.execute(path.name, "Send", "Submit")
    assert retry.success and path.read_text() == "<button>Submit</button>"


async def test_edit_requires_unique_nonempty_text_unless_explicitly_replacing_all(tmp_path, editor):
    path = tmp_path / "a.txt"
    original = b"aaa\r\nfoo\nfoo"
    path.write_bytes(original)
    for old, flag in [("", True), ("aa", False), ("foo", False), ("foo", "false")]:
        result = await editor.invoke(dict(path=path.name, old_str=old, new_str="x", replace_all=flag))
        assert not result.success
        if flag is False:
            assert "2" in result.error and "replace_all" in result.error
        assert path.read_bytes() == original
        assert not safety.TRASH_DIR.exists()
        assert not (result.raw_output or {}).get("file_changes")

    result = await editor.invoke(dict(path=path.name, old_str="foo", new_str="bar", replace_all=True))
    assert result.success, result.error
    assert path.read_bytes() == b"aaa\r\nbar\nbar"
    assert [p.read_bytes() for p in safety.TRASH_DIR.rglob(path.name)] == [original]


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig", "gbk"])
@pytest.mark.parametrize("ending", ["\n", "\r\n", "\r"])
async def test_edit_preserves_bytes_and_receipts_across_line_endings(tmp_path, editor, encoding, ending):
    path = tmp_path / "note.txt"
    original = ending.join(["标题", "旧", "内容", "尾"]).encode(encoding)
    path.write_bytes(original)
    read = await ReadTool(str(tmp_path)).invoke({"path": path.name})
    assert read.success and "标题" in read.content and "内容" in read.content
    result = await editor.invoke(dict(path=path.name, old_str="旧\n内容", new_str="新\r\n内容\n行"))
    assert result.success, result.error
    expected = ending.join(["标题", "新", "内容", "行", "尾"]).encode(encoding)
    assert path.read_bytes() == expected
    change, = result.raw_output["file_changes"]
    assert change["before_sha256"] == hashlib.sha256(original).hexdigest()
    assert change["after_sha256"] == hashlib.sha256(expected).hexdigest()


async def test_mixed_endings_match_whole_newlines_and_leave_other_lines_intact(tmp_path, editor):
    path = tmp_path / "mixed.txt"
    path.write_bytes(b"first\r\nsecond\n\nthird\rlast\n")
    result = await editor.execute(path.name, "\n\n", "\ninserted\n")
    assert result.success
    assert path.read_bytes() == b"first\r\nsecond\ninserted\nthird\rlast\n"
    result = await editor.execute(path.name, "first\nsecond\ninserted", "one\ntwo\nthree")
    assert result.success
    assert path.read_bytes() == b"one\r\ntwo\nthree\nthird\rlast\n"


@pytest.mark.parametrize("old", ["B", "B\n"])
async def test_edit_rejects_coalescing_cr_and_lf_without_writing(tmp_path, editor, old):
    path = tmp_path / "mixed.txt"
    before = b"A\rB\n\nC\n"
    path.write_bytes(before)
    result = await editor.invoke(dict(path=path.name, old_str=old, new_str=""))
    assert not result.success and "line ending" in result.error
    assert path.read_bytes() == before


async def test_gbk_fragments_resume_on_character_boundaries(tmp_path, monkeypatch):
    path = tmp_path / "gbk.txt"
    text = "中文内容\r\n" * 5
    path.write_bytes(text.encode("gbk"))
    monkeypatch.setattr(read_tool, "READ_FRAGMENT_BYTES", 5)
    monkeypatch.setattr(read_tool, "READ_BLOCK_BYTES", 3)
    reader = ReadTool(str(tmp_path))
    numbered = await reader.execute(path.name)
    assert "GBK" in numbered.content and "1|中文内容" in numbered.content
    offset = 0
    parts = []
    while offset is not None:
        result = await reader.execute(path.name, byte_offset=offset)
        assert result.success and "GBK" in result.content
        parts.append(result.content.split("\n", 1)[1].rsplit("\n[Hint:", 1)[0])
        assert result.raw_output["end_byte"] > offset
        offset = result.raw_output["next_byte_offset"]
    assert "".join(parts) == text


async def test_ascii_header_does_not_hide_gbk_text(tmp_path):
    path = tmp_path / "header.txt"
    header = b"x" * read_tool.READ_BLOCK_BYTES + b"\n"
    path.write_bytes(header + "中文".encode("gbk"))
    reader = ReadTool(str(tmp_path))
    numbered = await reader.execute(path.name, offset=2)
    fragment = await reader.execute(path.name, byte_offset=len(header))
    assert "2|中文" in numbered.content and "中文" in fragment.content


async def test_numbered_first_line_can_be_edited_without_losing_bom(tmp_path, editor):
    path = tmp_path / "bom.txt"
    path.write_bytes("first\r\nlast".encode("utf-8-sig"))
    read = await ReadTool(str(tmp_path)).execute(path.name, limit=1)
    assert read.content.splitlines()[0] == f"[File: {path.name}]"
    first = read.content.splitlines()[1].split("|")[1]
    assert first == "first"
    result = await editor.execute(path.name, first, "replaced")
    assert result.success
    assert path.read_bytes() == "replaced\r\nlast".encode("utf-8-sig")


async def test_unsafe_encoding_fails_before_backup_and_next_edit_can_succeed(tmp_path, editor):
    path = tmp_path / "note.txt"
    for original in [b"a\x00b", b"a\xff", b"a\xe4\xb8", "中文a".encode("gbk")]:
        path.write_bytes(original)
        result = await editor.invoke(dict(path=path.name, old_str="a", new_str="😀"))
        assert not result.success and not safety.TRASH_DIR.exists()
        assert path.read_bytes() == original
    result = await editor.invoke(dict(path=path.name, old_str="a", new_str="好"))
    assert result.success and path.read_bytes() == "中文好".encode("gbk")


async def test_bulk_edit_checks_output_size_before_backup(tmp_path, editor, monkeypatch):
    path = tmp_path / "a.txt"
    path.write_bytes(b"aa")
    monkeypatch.setattr(file_tools, "MAX_WRITE_FILE_BYTES", 4)
    for replacement in ["xxx", "中"]:
        result = await editor.execute(path.name, "a", replacement, replace_all=True)
        assert not result.success and "size limit" in result.error
        assert path.read_bytes() == b"aa" and not safety.TRASH_DIR.exists()


async def test_known_gbk_tail_requires_explicit_encoding_when_utf8_may_be_truncated(tmp_path, editor):
    path = tmp_path / "ambiguous.txt"
    original = b"abc\xe4\xb8"
    path.write_bytes(original)
    reader = ReadTool(str(tmp_path))
    assert "Non-UTF-8" in (await reader.execute(path.name, byte_offset=0)).content
    assert not (await editor.execute(path.name, "abc", "x")).success
    assert path.read_bytes() == original
    for params in [{}, {"byte_offset": 0}]:
        read = await reader.invoke(dict(path=path.name, encoding="gbk", **params))
        assert "abc涓" in read.content
    result = await editor.invoke(dict(path=path.name, old_str="涓", new_str="好", encoding="gbk"))
    assert result.success and path.read_bytes() == "abc好".encode("gbk")


@pytest.mark.parametrize("offset", [55000, 55001, 65536])
async def test_fragment_crossing_ascii_prefix_resumes_between_gbk_characters(tmp_path, offset):
    path = tmp_path / "data.txt"
    raw = b"x" * 70000 + "中文".encode("gbk") * 1000
    path.write_bytes(raw)
    reader = ReadTool(str(tmp_path))
    text = ""
    position = offset
    while position is not None:
        result = await reader.execute(path.name, byte_offset=position)
        assert result.success
        text += result.content.split("\n", 1)[1].rsplit("\n[Hint:", 1)[0]
        position = result.raw_output["next_byte_offset"]
    assert text == raw[offset:].decode("gbk")


async def test_bulk_edit_large_input_may_shrink_in_bytes_while_growing_in_characters(tmp_path, editor, monkeypatch):
    path = tmp_path / "large.txt"
    path.write_bytes("12345中".encode())
    monkeypatch.setattr(file_tools, "MAX_WRITE_FILE_BYTES", 4)
    assert (await editor.execute(path.name, "中", "xx", replace_all=True)).success
    assert path.read_bytes() == b"12345xx"
    assert not (await editor.execute(path.name, "x", "xx", replace_all=True)).success


@pytest.mark.parametrize("kind", ["read", "edit"])
async def test_busy_file_tool_leaves_loop_free_for_another_file(tmp_path, editor, monkeypatch, kind):
    path = tmp_path / "busy.txt"
    path.write_bytes(b"old")
    (tmp_path / "other.txt").write_bytes(b"other")
    reader = ReadTool(str(tmp_path))
    entered, release = asyncio.Event(), threading.Event()
    loop = asyncio.get_running_loop()
    owner, method = (reader, "_read_page") if kind == "read" else (editor, "_prepare_edit")
    original = getattr(owner, method)

    def slow(*args):
        result = original(*args)
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(5)
        return result

    monkeypatch.setattr(owner, method, slow)
    args = {} if kind == "read" else dict(old_str="old", new_str="new")
    task = asyncio.create_task(owner.invoke(dict(path=path.name, **args)))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        other = await asyncio.wait_for(ReadTool(str(tmp_path)).execute("other.txt"), 2)
        assert "other" in other.content and not task.done()
        if kind == "edit":
            path.write_bytes(b"newer external edit")
    finally:
        release.set()
        result = await task
    if kind == "edit":
        assert not result.success and "changed" in result.error
        assert path.read_bytes() == b"newer external edit"
    else:
        assert result.success


@pytest.mark.parametrize("encoding", ["gbk", "utf-8-sig"])
async def test_encoded_edits_verify_against_current_bytes_and_preserve_user_notes(tmp_path, encoding):
    reader = ReadTool(str(tmp_path))
    editor = EditTool(str(tmp_path))
    path = tmp_path / "report.txt"
    path.write_bytes("旧标题\r\n旧标题\n".encode(encoding))
    assert (await reader.invoke(dict(path=path.name))).success
    user_edit = "旧标题\r\n旧标题\n用户备注".encode(encoding)
    path.write_bytes(user_edit)
    args = dict(path=path.name, old_str="旧标题", new_str="新标题", replace_all=True)
    result = await editor.invoke(args)
    assert result.success and result.raw_output["write_verified"] is True
    assert result.raw_output["replacements"] == 2
    assert result.raw_output["remaining_matches"] == 0
    assert result.raw_output["file_changes"][0]["before_sha256"] == hashlib.sha256(user_edit).hexdigest()
    second = await editor.invoke(dict(path=path.name, old_str="备注", new_str="注释"))
    assert second.success and second.raw_output["write_verified"] is True
    assert path.read_bytes() == "新标题\r\n新标题\n用户注释".encode(encoding)
