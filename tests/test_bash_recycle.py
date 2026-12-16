"""Only ordinary, authorized deletions go to the system trash."""

import json

import pytest

from box_agent.tools.bash_tool import BashTool
from box_agent.tools.recycle import recycle_plan


@pytest.fixture
def tool(tmp_path):
    return BashTool(workspace_dir=str(tmp_path), bypass_dangerous_command_approval=True)


@pytest.mark.parametrize("command", [
    "rm *.txt", "rm $target", "rm foo || rm bar", "rm x && echo done", "rm x > out",
    "rm x; rm y", "rm x\n&& rm y", "rm -i file", "rmdir -p folder", "rm x | cat",
])
def test_never_replace_part_of_a_shell_program(command):
    assert not recycle_plan(command)


@pytest.mark.asyncio
async def test_quoted_filename_is_not_a_glob(tool, tmp_path, system_trash):
    (tmp_path / "QA [1].png").write_text("literal")
    other = tmp_path / "QA 1.png"
    other.write_text("other")
    result = await tool.execute(command='rm -- "QA [1].png"')
    assert result.success and other.read_text() == "other"
    assert [item.name for item in system_trash] == ["QA [1].png"]


@pytest.mark.asyncio
async def test_no_success_for_silent_trash_failure(tool, tmp_path, monkeypatch):
    (tmp_path / "file").write_text("keep")
    monkeypatch.setattr("send2trash.send2trash", lambda path: None)
    result = await tool.execute(command="rm file")
    assert not result.success and "RECYCLE_FAILED" in result.error
    assert (tmp_path / "file").read_text() == "keep"


@pytest.mark.asyncio
async def test_recursive_cleanup_recycles_directory_intact(tool, tmp_path, system_trash):
    folder = tmp_path / "工作 目录"
    folder.mkdir()
    (folder / "keep.txt").write_text("restore me")
    result = await tool.execute(command='rm -rf -- "工作 目录"')
    assert result.success and not folder.exists()
    recycled, = system_trash
    assert (recycled / "keep.txt").read_text() == "restore me"


@pytest.mark.asyncio
async def test_trash_failure_stops_chain_without_permanent_fallback(tool, tmp_path, monkeypatch):
    (tmp_path / "first").write_text("a")
    (tmp_path / "next").write_text("b")
    calls = []

    def unavailable(path):
        calls.append(str(path))
        raise OSError("trash unavailable")

    monkeypatch.setattr("send2trash.send2trash", unavailable)
    result = await tool.execute(command="rm -f first && rm next")
    assert not result.success and "trash unavailable" in result.error
    assert calls == [str(tmp_path / "first")]
    assert (tmp_path / "first").read_text() == "a"
    assert (tmp_path / "next").read_text() == "b"


@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["rmdir folder", "rm folder", "rmdir folder/file"])
async def test_directory_constraints(tool, tmp_path, command, system_trash):
    (tmp_path / "folder").mkdir()
    file = tmp_path / "folder" / "file"
    file.write_text("keep")
    result = await tool.execute(command=command)
    assert not result.success and not system_trash
    assert file.read_text() == "keep"


@pytest.mark.asyncio
async def test_partial_cleanup_preserves_unlisted_files(tool, tmp_path, system_trash):
    folder = tmp_path / "output"
    folder.mkdir()
    (folder / "page").write_text("page")
    (folder / "other").write_text("keep")
    result = await tool.execute(command="rm -f missing output/page && rmdir output")
    assert not result.success and "output" in result.error
    assert [item.name for item in system_trash] == ["page"]
    assert (folder / "other").read_text() == "keep"
    assert json.loads(result.error.splitlines()[-1])["restore_order"] == [str(folder / "page")]
