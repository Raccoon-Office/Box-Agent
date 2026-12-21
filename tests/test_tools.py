"""Test cases for tools."""

import asyncio
import hashlib
import json
import math
import tempfile
from pathlib import Path

import pytest

from box_agent.config import AgentConfig, Config, LLMConfig, ToolsConfig
from box_agent.tools import (
    AppendTool,
    BashTool,
    EditTool,
    JsonlQueryTool,
    ReadTool,
    SearchFilesTool,
    WriteTool,
    add_workspace_tools,
)
from box_agent.tools.file_tools import MAX_SEARCH_OFFSET, MAX_SEARCH_OUTPUT_CHARS
from box_agent.tools.bash_tool import (
    _detect_dingtalk_workspace_violation,
    _detect_lark_user_mode_violation,
)
from box_agent.tools.permissions import CapabilityPolicy, PermissionEngine


def test_file_tool_package_preserves_legacy_imports():
    from box_agent.tools.file import JsonlQueryTool as PackagedJsonlQueryTool
    from box_agent.tools.file import ReadTool as PackagedReadTool
    from box_agent.tools.file_tools import JsonlQueryTool as LegacyJsonlQueryTool
    from box_agent.tools.file_tools import ReadTool as LegacyReadTool

    assert PackagedReadTool is LegacyReadTool
    assert PackagedJsonlQueryTool is LegacyJsonlQueryTool


def test_bounded_read_tools_opt_out_of_shared_result_compression(tmp_path):
    tools = (
        ReadTool(workspace_dir=str(tmp_path)),
        JsonlQueryTool(workspace_dir=str(tmp_path)),
        SearchFilesTool(workspace_dir=str(tmp_path)),
    )

    assert all(math.isinf(tool.max_result_size_chars) for tool in tools)


@pytest.mark.asyncio
async def test_read_tool():
    """Test read file tool."""
    print("\n=== Testing ReadTool ===")

    # Create a temp file
    with tempfile.NamedTemporaryFile(mode="w", delete=False, suffix=".txt") as f:
        f.write("Hello, World!")
        temp_path = f.name

    try:
        tool = ReadTool()
        result = await tool.execute(path=temp_path)

        assert result.success, f"Read failed: {result.error}"
        assert result.model_context is None
        # ReadTool now returns content with line numbers in format: "LINE_NUMBER|LINE_CONTENT"
        assert "Hello, World!" in result.content, f"Content mismatch: {result.content}"
        assert "|Hello, World!" in result.content, f"Expected line number format: {result.content}"
        descriptor = result.raw_output["context_resource"]
        assert descriptor == {
            "resource_id": str(Path(temp_path).resolve()),
            "content_version": hashlib.sha256(b"Hello, World!").hexdigest(),
            "start_line": 1,
            "end_line": 1,
            "total_lines": 1,
            "resource_class": "reconstructable",
        }
        assert {k: v for k, v in result.raw_output.items() if k != "context_resource"} == {
            "source_char_count": len("Hello, World!"),
            "eof_newline": "",
            "selected_char_count": len("Hello, World!"),
            "selected_line_count": 1,
            "total_lines": 1,
            "truncated": False,
            "has_more": False,
            "next_offset": None,
        }
        print("✅ ReadTool test passed")
    finally:
        Path(temp_path).unlink()


@pytest.mark.asyncio
@pytest.mark.parametrize("candidate_root", ["active", "workspace"])
async def test_read_missing_file_suggests_existing_active_or_workspace_path(
    tmp_path, candidate_root
):
    active = tmp_path / "task"
    active.mkdir()
    skill = tmp_path / "skills" / "demo"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("method instructions", encoding="utf-8")
    candidate = (active if candidate_root == "active" else tmp_path) / "render.py"
    candidate.write_text("existing permitted renderer", encoding="utf-8")
    missing = skill / candidate.name
    tool = ReadTool(
        workspace_dir=str(tmp_path), relative_root_dir=str(active),
        allow_full_access=False,
    )

    result = await tool.execute(path=str(missing))

    assert result.success is False
    assert result.content == ""
    assert f"File not found: {missing}." in result.error
    assert f"Did you mean: {candidate}" in result.error
    assert "existing permitted renderer" not in result.error
    recovered = await tool.execute(path=str(candidate))
    assert recovered.success is True
    assert "existing permitted renderer" in recovered.content


@pytest.mark.asyncio
@pytest.mark.parametrize("with_engine", [False, True])
async def test_read_missing_file_does_not_suggest_a_denied_symlink(tmp_path, with_engine):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    skill = workspace / "skills"
    skill.mkdir()
    outside = tmp_path / "private.py"
    outside.write_text("private content", encoding="utf-8")
    candidate = workspace / "render.py"
    candidate.symlink_to(outside)
    engine = (
        PermissionEngine(CapabilityPolicy(filesystem_scope="session_workspace"), workspace)
        if with_engine else None
    )
    tool = ReadTool(
        workspace_dir=str(workspace), allow_full_access=False, permission_engine=engine,
    )

    result = await tool.execute(path=str(skill / candidate.name))

    assert result.success is False
    assert "Did you mean" not in result.error
    assert str(candidate) not in result.error
    assert str(outside) not in result.error
    assert result.permission_request is None
    assert result.content == ""


@pytest.mark.asyncio
async def test_read_missing_file_keeps_nearby_suggestions_without_root_match(tmp_path):
    skill = tmp_path / "skills"
    skill.mkdir()
    nearby = skill / "render-old.py"
    nearby.write_text("older renderer", encoding="utf-8")
    missing = skill / "render.py"

    result = await ReadTool(workspace_dir=str(tmp_path)).execute(path=str(missing))

    assert result.success is False
    assert result.error == f"File not found: {missing}. Did you mean: {nearby}"


@pytest.mark.asyncio
async def test_read_tool_keeps_large_generated_page_as_model_content(tmp_path):
    page = tmp_path / "generated.html"
    marker = "EXACT_GENERATED_PAGE_CONTENT"
    page.write_text("<html>\n" + ("<p>detail</p>\n" * 700) + marker, encoding="utf-8")

    result = await ReadTool(workspace_dir=str(tmp_path)).execute(
        path=page.name,
        limit=1_000,
    )

    assert result.success
    assert marker in result.content
    assert result.model_context is None


@pytest.mark.asyncio
async def test_read_tool_reports_selected_range_completeness(tmp_path):
    path = tmp_path / "range.txt"
    path.write_text("one\ntwo\nthree\n", encoding="utf-8")

    result = await ReadTool(workspace_dir=str(tmp_path)).execute(
        path="range.txt",
        offset=2,
        limit=1,
    )

    assert result.success is True
    descriptor = result.raw_output["context_resource"]
    assert descriptor == {
        "resource_id": str(path.resolve()),
        "content_version": hashlib.sha256(path.read_bytes()).hexdigest(),
        "start_line": 2,
        "end_line": 2,
        "total_lines": 3,
        "resource_class": "reconstructable",
    }
    assert {k: v for k, v in result.raw_output.items() if k != "context_resource"} == {
        "source_char_count": len("one\ntwo\nthree\n"),
        "eof_newline": "\n",
        "selected_char_count": len("two\n"),
        "selected_line_count": 1,
        "total_lines": 3,
        "truncated": False,
        "has_more": True,
        "next_offset": 3,
    }


@pytest.mark.asyncio
async def test_read_tool_defaults_to_bounded_page_with_continuation_hint(tmp_path):
    path = tmp_path / "large.txt"
    path.write_text("".join(f"line-{index}\n" for index in range(1, 601)), encoding="utf-8")

    result = await ReadTool(workspace_dir=str(tmp_path)).execute(path="large.txt")

    assert result.success is True
    assert "line-500" in result.content
    assert "line-501" not in result.content
    assert "Use offset=501, limit=500 to continue" in result.content
    assert result.raw_output["selected_line_count"] == 500
    assert result.raw_output["total_lines"] == 600
    assert result.raw_output["next_offset"] == 501


@pytest.mark.asyncio
async def test_csv_preview_guidance_preserves_explicit_full_range_reads(tmp_path):
    path = tmp_path / "table.csv"
    content = "id,value\n" + "".join(f"{index},{index * 7}\n" for index in range(1, 600))
    content += "600,999999\n"
    path.write_text(content, encoding="utf-8")
    tool = ReadTool(workspace_dir=str(tmp_path))

    preview = await tool.execute(path="table.csv", limit=8)
    complete = await tool.execute(path="table.csv", limit=2_000)

    assert preview.success and complete.success
    assert preview.raw_output["has_more"] is True
    assert "600,999999" not in preview.content
    assert complete.raw_output["has_more"] is False
    assert complete.raw_output["selected_line_count"] == 601
    assert "600,999999" in complete.content
    assert path.read_text(encoding="utf-8") == content
    assert "small header/sample page" in tool.description
    assert "full-file processing and validation" in tool.description


@pytest.mark.asyncio
async def test_read_tool_returns_a_continuation_for_an_oversized_page(tmp_path):
    path = tmp_path / "long-line.txt"
    path.write_text("x" * 100_001, encoding="utf-8")

    result = await ReadTool(workspace_dir=str(tmp_path)).execute(path="long-line.txt")

    assert result.success is True
    assert result.error is None
    assert result.raw_output["partial"] is True
    assert f'byte_offset={result.raw_output["next_byte_offset"]}' in result.content


@pytest.mark.asyncio
async def test_read_tool_offers_raw_continuation_and_jsonl_query_guidance(tmp_path):
    path = tmp_path / "trace.jsonl"
    path.write_text(
        json.dumps({"event": "llm.request", "data": "x" * 100_001}) + "\n",
        encoding="utf-8",
    )

    result = await ReadTool(workspace_dir=str(tmp_path)).execute(path="trace.jsonl", limit=1)

    assert result.success is True
    assert result.raw_output["next_byte_offset"]
    assert "use query_jsonl with fields/where" in result.content


@pytest.mark.asyncio
async def test_query_jsonl_summarizes_large_records_without_exposing_raw_body(tmp_path):
    marker = "RAW_BODY_MUST_NOT_BE_RETURNED"
    path = tmp_path / "trace.jsonl"
    path.write_text(
        json.dumps(
            {
                "event": "llm.request",
                "timestamp": "2026-08-15T00:00:00Z",
                "data": {"messages": [{"content": marker + ("x" * 120_000)}]},
            }
        )
        + "\n",
        encoding="utf-8",
    )

    result = await JsonlQueryTool(workspace_dir=str(tmp_path)).execute(path="trace.jsonl")

    assert result.success is True
    payload = json.loads(result.content)
    assert payload["records"][0]["line"] == 1
    assert payload["records"][0]["data"]["event"] == "llm.request"
    assert payload["records"][0]["data"]["data"] == {
        "$summarized": True,
        "$type": "object",
        "size": 1,
        "keys": ["messages"],
    }
    assert payload["page"]["projection_truncated"] is True
    assert marker not in result.content
    assert result.raw_output["source_size_bytes"] > 120_000


@pytest.mark.asyncio
async def test_query_jsonl_filters_projects_and_resumes_with_cursor(tmp_path):
    path = tmp_path / "events.ndjson"
    rows = [
        {"event": "start", "data": {"value": 0}},
        {"event": "match", "data": {"value": 1}},
        {"event": "match", "data": {"value": 2}},
        {"event": "end", "data": {"value": 3}},
    ]
    path.write_text(
        "".join(json.dumps(row) + "\n" for row in rows),
        encoding="utf-8",
    )
    tool = JsonlQueryTool(workspace_dir=str(tmp_path))

    first = await tool.execute(
        path="events.ndjson",
        fields=["/event", "/data/value", "/missing"],
        where={"/event": "match"},
        limit=1,
    )
    first_payload = json.loads(first.content)
    second = await tool.execute(
        path="events.ndjson",
        fields=["/event", "/data/value"],
        where={"/event": "match"},
        cursor=first_payload["page"]["next_cursor"],
        limit=1,
    )
    second_payload = json.loads(second.content)

    assert first.success is True
    assert first_payload["records"] == [
        {
            "line": 2,
            "cursor": first_payload["records"][0]["cursor"],
            "data": {
                "/event": "match",
                "/data/value": 1,
                "/missing": {"$missing": True},
            },
        }
    ]
    assert first_payload["page"]["has_more"] is True
    assert second.success is True
    assert second_payload["records"][0]["line"] == 3
    assert second_payload["records"][0]["data"]["/data/value"] == 2


@pytest.mark.asyncio
async def test_query_jsonl_cursor_survives_append_and_rejects_other_file(tmp_path):
    path = tmp_path / "growing.jsonl"
    path.write_text(
        json.dumps({"event": "first"}) + "\n" + json.dumps({"event": "second"}) + "\n",
        encoding="utf-8",
    )
    tool = JsonlQueryTool(workspace_dir=str(tmp_path))
    first = await tool.execute(path="growing.jsonl", fields=["/event"], limit=1)
    cursor = json.loads(first.content)["page"]["next_cursor"]

    with path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps({"event": "third"}) + "\n")
    resumed = await tool.execute(
        path="growing.jsonl",
        fields=["/event"],
        cursor=cursor,
        limit=5,
    )

    other = tmp_path / "other.jsonl"
    other.write_text(path.read_text(encoding="utf-8"), encoding="utf-8")
    wrong_file = await tool.execute(path="other.jsonl", cursor=cursor)

    assert resumed.success is True
    assert [
        record["data"]["/event"] for record in json.loads(resumed.content)["records"]
    ] == ["second", "third"]
    assert wrong_file.success is False
    assert "different or replaced file" in wrong_file.error


@pytest.mark.asyncio
async def test_query_jsonl_keeps_valid_json_when_projected_field_is_large(tmp_path):
    marker = "PROJECTED_SECRET_BODY"
    path = tmp_path / "large-field.jsonl"
    path.write_text(
        json.dumps({"event": "large", "payload": marker + ("z" * 20_000)}) + "\n",
        encoding="utf-8",
    )

    result = await JsonlQueryTool(workspace_dir=str(tmp_path)).execute(
        path="large-field.jsonl",
        fields=["/event", "/payload"],
    )

    payload = json.loads(result.content)
    projected = payload["records"][0]["data"]["/payload"]
    assert result.success is True
    assert projected["$truncated"] is True
    assert projected["$type"] == "string"
    assert projected["characters"] > 20_000
    assert marker in projected["preview"]
    assert len(result.content) < 10_000
    assert payload["page"]["truncated_fields"] == ["/payload"]


@pytest.mark.asyncio
async def test_query_jsonl_bounds_oversized_physical_record_and_continues(
    tmp_path,
    monkeypatch,
):
    from box_agent.tools.file import jsonl_tool as jsonl_tool_module

    monkeypatch.setattr(jsonl_tool_module, "MAX_JSONL_RECORD_BYTES", 100)
    path = tmp_path / "mixed.jsonl"
    path.write_text(
        json.dumps({"payload": "x" * 200})
        + "\n"
        + json.dumps({"event": "valid"})
        + "\n",
        encoding="utf-8",
    )

    result = await JsonlQueryTool(workspace_dir=str(tmp_path)).execute(path="mixed.jsonl")

    payload = json.loads(result.content)
    assert result.success is True
    assert payload["records"][0]["line"] == 2
    assert payload["records"][0]["data"]["event"] == "valid"
    assert payload["parse_errors"][0]["code"] == "RECORD_TOO_LARGE"
    assert result.raw_output["oversized_record_count"] == 1


@pytest.mark.asyncio
async def test_query_jsonl_reports_invalid_record_and_keeps_scanning(tmp_path):
    path = tmp_path / "invalid.jsonl"
    path.write_text(
        '{"event":"before"}\n{"event": invalid}\n{"event":"after"}\n',
        encoding="utf-8",
    )

    result = await JsonlQueryTool(workspace_dir=str(tmp_path)).execute(
        path="invalid.jsonl",
        fields=["/event"],
    )

    payload = json.loads(result.content)
    assert result.success is True
    assert [record["line"] for record in payload["records"]] == [1, 3]
    assert payload["parse_errors"][0]["line"] == 2
    assert payload["parse_errors"][0]["code"] == "INVALID_JSONL_RECORD"
    assert payload["parse_error_count"] == 1


@pytest.mark.asyncio
async def test_read_tool_rejects_binary_and_directory_paths(tmp_path):
    binary = tmp_path / "payload.bin"
    binary.write_bytes(b"\x00\x01\x02")
    tool = ReadTool(workspace_dir=str(tmp_path))

    binary_result = await tool.execute(path="payload.bin")
    directory_result = await tool.execute(path=".")

    assert binary_result.success is False
    assert "binary file" in binary_result.error
    assert directory_result.success is False
    assert "Use search_files" in directory_result.error


@pytest.mark.asyncio
async def test_search_files_lists_and_searches_without_bash(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.py").write_text("alpha\nneedle here\nomega\n", encoding="utf-8")
    (tmp_path / "README.md").write_text("needle docs\n", encoding="utf-8")
    tool = SearchFilesTool(workspace_dir=str(tmp_path))

    files_result = await tool.execute(pattern="*.py", target="files", path=".")
    content_result = await tool.execute(
        pattern="needle",
        target="content",
        path=".",
        file_glob="*.py",
    )

    assert files_result.success is True
    assert files_result.content == "src/app.py"
    assert content_result.success is True
    assert "src/app.py:2:>needle here" in content_result.content
    assert "README.md" not in content_result.content


@pytest.mark.asyncio
async def test_search_files_not_found_suggests_existing_home_child_path(
    tmp_path, monkeypatch
):
    home = tmp_path / "home"
    target = home / "Pictures" / "project-assets"
    target.mkdir(parents=True)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))

    result = await SearchFilesTool(workspace_dir=str(workspace)).execute(
        pattern="*",
        target="files",
        path="pictures/project-assets",
    )

    assert result.success is False
    assert result.permission_request is None
    assert result.raw_output == {
        "code": "PATH_NOT_FOUND",
        "path": "pictures/project-assets",
        "path_candidates": [
            {
                "path": str(target),
                "basis": "home_child_case_insensitive_match",
                "exists": True,
            }
        ],
    }
    assert str(target) in result.error
    assert "retry search_files with this absolute path" in result.error


@pytest.mark.asyncio
async def test_search_files_not_found_uses_active_root_tail_for_home_candidate(
    tmp_path, monkeypatch
):
    home = tmp_path / "home"
    target = home / "Pictures" / "project-assets"
    target.mkdir(parents=True)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    unresolved = workspace / "pictures" / "project-assets"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))

    result = await SearchFilesTool(workspace_dir=str(workspace)).execute(
        pattern="*",
        target="files",
        path=str(unresolved),
    )

    assert result.success is False
    assert result.raw_output["path_candidates"] == [
        {
            "path": str(target),
            "basis": "home_child_case_insensitive_match",
            "exists": True,
        }
    ]


@pytest.mark.asyncio
async def test_search_files_not_found_does_not_guess_unrelated_home_child(
    tmp_path, monkeypatch
):
    home = tmp_path / "home"
    (home / "Pictures" / "project-assets").mkdir(parents=True)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))

    result = await SearchFilesTool(workspace_dir=str(workspace)).execute(
        pattern="*",
        target="files",
        path="photos/project-assets",
    )

    assert result.success is False
    assert result.raw_output == {
        "code": "PATH_NOT_FOUND",
        "path": "photos/project-assets",
        "path_candidates": [],
    }
    assert "Pictures" not in result.error


@pytest.mark.asyncio
async def test_search_files_path_candidate_does_not_bypass_permission_engine(
    tmp_path, monkeypatch
):
    home = tmp_path / "home"
    target = home / "Pictures" / "project-assets"
    target.mkdir(parents=True)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    engine = PermissionEngine(
        CapabilityPolicy(
            filesystem_scope="session_workspace",
            session_workspace_root=str(workspace),
        ),
        workspace,
    )
    tool = SearchFilesTool(
        workspace_dir=str(workspace),
        permission_engine=engine,
    )

    unresolved = await tool.execute(
        pattern="*",
        target="files",
        path="pictures/project-assets",
    )
    retried = await tool.execute(
        pattern="*",
        target="files",
        path=str(target),
    )

    assert unresolved.success is False
    assert unresolved.permission_request is None
    assert unresolved.raw_output == {
        "code": "PATH_NOT_FOUND",
        "path": "pictures/project-assets",
        "path_candidates": [],
    }
    assert str(target) not in unresolved.error
    assert retried.success is False
    assert retried.permission_request is not None
    assert retried.permission_request["path"] == str(target)


@pytest.mark.asyncio
async def test_search_files_path_candidate_is_returned_when_home_is_authorized(
    tmp_path, monkeypatch
):
    home = tmp_path / "home"
    target = home / "Pictures" / "project-assets"
    target.mkdir(parents=True)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    engine = PermissionEngine(
        CapabilityPolicy(
            filesystem_scope="user_home",
            session_workspace_root=str(workspace),
        ),
        workspace,
    )

    result = await SearchFilesTool(
        workspace_dir=str(workspace),
        permission_engine=engine,
    ).execute(
        pattern="*",
        target="files",
        path="pictures/project-assets",
    )

    assert result.success is False
    assert result.permission_request is None
    assert result.raw_output["path_candidates"] == [
        {
            "path": str(target),
            "basis": "home_child_case_insensitive_match",
            "exists": True,
        }
    ]


@pytest.mark.asyncio
async def test_search_files_expands_tilde_path(tmp_path, monkeypatch):
    home = tmp_path / "home"
    target = home / "Downloads" / "design2000"
    target.mkdir(parents=True)
    (target / "brief.txt").write_text("content", encoding="utf-8")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))

    result = await SearchFilesTool(workspace_dir=str(workspace)).execute(
        pattern="*.txt",
        target="files",
        path="~/Downloads/design2000",
    )

    assert result.success is True
    assert result.content == "brief.txt"


@pytest.mark.asyncio
async def test_search_files_blocks_recursive_search_from_user_home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / "Music").mkdir(parents=True)
    (home / "Music" / "song.txt").write_text("content", encoding="utf-8")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))

    result = await SearchFilesTool(workspace_dir=str(workspace)).execute(
        pattern="*.txt",
        target="files",
        path="~",
    )

    assert result.success is False
    assert result.error.startswith("BROAD_HOME_SEARCH_BLOCKED:")
    assert "Use the project directory or the location named by the user" in result.error
    assert "Do not retry the same scope with another tool" in result.error
    assert result.permission_request is None


@pytest.mark.asyncio
async def test_search_files_paginates_results(tmp_path):
    for index in range(5):
        (tmp_path / f"file-{index}.txt").write_text("value", encoding="utf-8")

    result = await SearchFilesTool(workspace_dir=str(tmp_path)).execute(
        pattern="*.txt",
        target="files",
        limit=2,
    )

    assert result.success is True
    assert result.raw_output["total_matches"] is None
    assert result.raw_output["matched_through"] == 3
    assert result.raw_output["total_is_exact"] is False
    assert result.raw_output["returned_matches"] == 2
    assert result.raw_output["next_offset"] == 2
    assert "more available" in result.content
    assert "Use offset=2, limit=2 to continue" in result.content


@pytest.mark.asyncio
@pytest.mark.parametrize("offset", [2, 10])
async def test_search_files_distinguishes_empty_page_from_no_matches(tmp_path, offset):
    (tmp_path / "sample.py").write_text("class A:\nclass B:\n", encoding="utf-8")
    tool = SearchFilesTool(workspace_dir=str(tmp_path))

    page = await tool.execute(pattern="^class ", offset=offset)
    assert page.success and page.raw_output["total_matches"] == 2
    assert page.raw_output["returned_matches"] == 0
    assert page.raw_output["next_offset"] is None
    assert page.content == f"Found 2 matches in total. This page is empty (offset={offset})."

    missing = await tool.execute(pattern="^class C", offset=offset)
    assert missing.success and missing.raw_output["total_matches"] == 0
    assert missing.content == "No matches found."


@pytest.mark.asyncio
@pytest.mark.parametrize("options", [
    {"target": "files", "pattern": "*.txt"},
    {"output_mode": "files_only", "pattern": "needle"},
    {"output_mode": "count", "pattern": "needle"},
])
async def test_search_files_empty_file_page_counts_files_not_lines(tmp_path, options):
    (tmp_path / "sample.txt").write_text("needle\nneedle\n", encoding="utf-8")
    result = await SearchFilesTool(workspace_dir=str(tmp_path)).execute(**options, offset=1)
    assert result.success and result.raw_output["total_matches"] == 1
    assert result.content == "Found 1 matching file in total. This page is empty (offset=1)."


@pytest.mark.asyncio
async def test_search_files_stops_after_page_plus_one_match(tmp_path, monkeypatch):
    for index in range(100):
        (tmp_path / f"file-{index:03d}.txt").write_text("value", encoding="utf-8")
    tool = SearchFilesTool(workspace_dir=str(tmp_path))
    checked = 0

    def count_allowed(_path):
        nonlocal checked
        checked += 1
        return True

    monkeypatch.setattr(tool, "_file_allowed", count_allowed)
    result = await tool.execute(pattern="*.txt", target="files", limit=2)

    assert result.success is True
    assert checked == 3
    assert result.raw_output["scanned_files"] == 3
    assert result.raw_output["matched_through"] == 3
    assert result.raw_output["truncated"] is True


@pytest.mark.asyncio
async def test_search_files_bounds_total_output_and_paginates_from_returned_count(tmp_path):
    for index in range(60):
        (tmp_path / f"file-{index:03d}.txt").write_text(
            f"needle {'x' * 1_990}", encoding="utf-8"
        )

    result = await SearchFilesTool(workspace_dir=str(tmp_path)).execute(
        pattern="needle",
        target="content",
    )

    assert result.success is True
    assert len(result.content) <= MAX_SEARCH_OUTPUT_CHARS
    assert result.raw_output["output_limited"] is True
    assert result.raw_output["limit_reason"] == "output_budget"
    assert result.raw_output["returned_matches"] < 50
    assert result.raw_output["next_offset"] == result.raw_output["returned_matches"]
    assert "output budget reached" in result.content
    assert (
        f"Use offset={result.raw_output['next_offset']}, limit=50 to continue"
        in result.content
    )


@pytest.mark.asyncio
async def test_search_files_rejects_offset_above_bounded_maximum(tmp_path):
    result = await SearchFilesTool(workspace_dir=str(tmp_path)).execute(
        pattern="*.txt",
        target="files",
        offset=MAX_SEARCH_OFFSET + 1,
    )

    assert result.success is False
    assert f"at most {MAX_SEARCH_OFFSET:,}" in result.error


@pytest.mark.asyncio
async def test_search_files_discards_matches_before_offset(tmp_path, monkeypatch):
    for index in range(8):
        (tmp_path / f"file-{index}.txt").write_text("value", encoding="utf-8")
    tool = SearchFilesTool(workspace_dir=str(tmp_path))
    retained_page_sizes = []
    original_search = tool._search_sync

    def observe_page(**kwargs):
        scan = original_search(**kwargs)
        retained_page_sizes.append(len(scan["selected"]))
        return scan

    monkeypatch.setattr(tool, "_search_sync", observe_page)
    result = await tool.execute(
        pattern="*.txt",
        target="files",
        offset=5,
        limit=2,
    )

    assert result.success is True
    assert retained_page_sizes == [2]
    assert "file-5.txt" in result.content
    assert "file-0.txt" not in result.content


@pytest.mark.asyncio
async def test_search_files_files_only_paginates_unique_files(tmp_path):
    (tmp_path / "a.txt").write_text("needle\nneedle\n", encoding="utf-8")
    (tmp_path / "b.txt").write_text("needle\n", encoding="utf-8")
    (tmp_path / "c.txt").write_text("needle\n", encoding="utf-8")

    result = await SearchFilesTool(workspace_dir=str(tmp_path)).execute(
        pattern="needle",
        target="content",
        output_mode="files_only",
        limit=2,
    )

    assert result.success is True
    assert result.content.count("a.txt") == 1
    assert "b.txt" in result.content
    assert "c.txt" not in result.content
    assert result.raw_output["matched_through"] == 3
    assert result.raw_output["next_offset"] == 2


@pytest.mark.asyncio
async def test_search_files_count_mode_streams_and_paginates_file_counts(tmp_path):
    (tmp_path / "a.txt").write_text("needle\nneedle\n", encoding="utf-8")
    (tmp_path / "b.txt").write_text("needle\n", encoding="utf-8")
    (tmp_path / "c.txt").write_text("needle\nneedle\nneedle\n", encoding="utf-8")

    result = await SearchFilesTool(workspace_dir=str(tmp_path)).execute(
        pattern="needle",
        target="content",
        output_mode="count",
        offset=1,
        limit=1,
    )

    assert result.success is True
    assert result.content.startswith("b.txt:1")
    assert "a.txt" not in result.content
    assert "c.txt" not in result.content
    assert result.raw_output["matched_through"] == 3
    assert result.raw_output["returned_matches"] == 1
    assert result.raw_output["next_offset"] == 2


@pytest.mark.asyncio
async def test_search_files_timeout_before_page_reports_known_matches(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from box_agent.tools import file_tools

    # Expire the scan after one directory, before it can reach the requested page.
    clock = SimpleNamespace(monotonic=lambda: 0)

    def walk(root, **kwargs):
        yield root, [], ["a.txt", "b.txt"]
        clock.monotonic = lambda: 2
        yield root, [], ["c.txt"]

    monkeypatch.setattr(file_tools, "time", clock)
    monkeypatch.setattr(file_tools.os, "walk", walk)
    tool = SearchFilesTool(workspace_dir=str(tmp_path), search_timeout_seconds=1)
    result = await tool.execute(pattern="*.txt", target="files", offset=10)
    assert result.success and result.raw_output["timed_out"]
    assert result.raw_output["total_matches"] is None
    assert result.raw_output["returned_matches"] == 0
    assert "timed out" in result.content
    assert "at least 2 matching files" in result.content
    assert "offset=10" in result.content


@pytest.mark.asyncio
async def test_search_files_timeout_returns_bounded_partial_result(tmp_path, monkeypatch):
    for index in range(10):
        (tmp_path / f"file-{index}.txt").write_text("value", encoding="utf-8")
    tool = SearchFilesTool(
        workspace_dir=str(tmp_path),
        search_timeout_seconds=0.02,
        heartbeat_seconds=0.01,
    )

    def slow_allowed(_path):
        import time

        time.sleep(0.03)
        return True

    monkeypatch.setattr(tool, "_file_allowed", slow_allowed)
    result = await tool.execute(pattern="*.txt", target="files", limit=5)

    assert result.success is True
    assert result.raw_output["timed_out"] is True
    assert result.raw_output["limit_reason"] == "search_timeout"
    assert result.raw_output["truncated"] is True
    assert "timed out" in result.content


@pytest.mark.asyncio
async def test_search_files_hard_timeout_returns_even_if_worker_is_stuck(tmp_path, monkeypatch):
    import time

    tool = SearchFilesTool(
        workspace_dir=str(tmp_path),
        search_timeout_seconds=0.02,
        heartbeat_seconds=0.01,
    )

    def stuck_worker(**_kwargs):
        time.sleep(0.2)
        return {
            "selected": [],
            "matched_results": 0,
            "scanned_files": 0,
            "has_more": False,
            "timed_out": False,
            "cancelled": False,
            "exact_total": True,
        }

    monkeypatch.setattr(tool, "_search_sync", stuck_worker)
    started = time.monotonic()
    result = await tool.execute(pattern="*.txt", target="files")

    assert time.monotonic() - started < 0.15
    assert result.success is True
    assert result.raw_output["timed_out"] is True


@pytest.mark.asyncio
async def test_search_files_emits_heartbeat_and_stops_worker_on_cancel(tmp_path, monkeypatch):
    import threading
    import time

    tool = SearchFilesTool(
        workspace_dir=str(tmp_path),
        search_timeout_seconds=5,
        heartbeat_seconds=0.01,
    )
    worker_stopped = threading.Event()

    def wait_for_cancel(**kwargs):
        stop_event = kwargs["stop_event"]
        while not stop_event.wait(0.005):
            pass
        worker_stopped.set()
        return {
            "selected": [],
            "matched_results": 0,
            "scanned_files": 0,
            "has_more": False,
            "timed_out": False,
            "cancelled": True,
            "exact_total": False,
        }

    monkeypatch.setattr(tool, "_search_sync", wait_for_cancel)
    queue = asyncio.Queue()
    task = asyncio.create_task(
        tool.execute_with_event_context(
            event_queue=queue,
            parent_tool_call_id="search-1",
            pattern="*.txt",
            target="files",
        )
    )

    await asyncio.sleep(0.03)
    heartbeat = await asyncio.wait_for(queue.get(), timeout=1)
    assert heartbeat.activity == {"code": "searchScanning", "name": str(tmp_path)}
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert await asyncio.to_thread(worker_stopped.wait, 1.0)


@pytest.mark.asyncio
async def test_search_files_returns_permission_request_for_host(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    engine = PermissionEngine(CapabilityPolicy(), workspace)
    outside = Path.home() / "box-agent-search-permission-probe"
    tool = SearchFilesTool(workspace_dir=str(workspace), permission_engine=engine)

    result = await tool.execute(pattern="*", target="files", path=str(outside))

    assert result.success is False
    assert result.permission_request is not None
    assert result.permission_request["scope"] == "filesystem"
    assert result.permission_request["path"] == str(outside)


def test_workspace_tools_register_search_files(tmp_path):
    config = Config(
        llm=LLMConfig(api_key="test"),
        agent=AgentConfig(workspace_dir=str(tmp_path)),
        tools=ToolsConfig(
            enable_bash=False,
            enable_todo=False,
            enable_plan=False,
            enable_sub_agent=False,
            enable_skills=False,
            enable_mcp=False,
        ),
    )
    tools = []

    add_workspace_tools(
        tools,
        config,
        tmp_path,
        allow_full_access=False,
        output=lambda *_: None,
    )

    tool_names = {tool.name for tool in tools}
    assert "search_files" in tool_names
    assert "query_jsonl" in tool_names
    assert "read_email" in tool_names
    assert "extract_email_attachment" in tool_names
    assert "report_execution_result" in tool_names


async def test_workspace_reader_uses_the_env_managed_source_for_instruction_retention(tmp_path, monkeypatch):
    root = tmp_path / "downloaded-methods"
    root.mkdir()
    (root / "_manifest.json").write_text(json.dumps({"desktopManaged": True, "skills": []}))
    target = root / "method" / "SKILL.md"
    target.parent.mkdir()
    target.write_text("method instructions")
    monkeypatch.setenv("BOX_AGENT_HOME", str(tmp_path))
    monkeypatch.setenv("BOX_AGENT_BUILTIN_SKILLS_DIR", str(root))
    config = Config(
        llm=LLMConfig(api_key="test"), agent=AgentConfig(),
        tools=ToolsConfig(enable_skills=True, skills_dir="legacy-skills", enable_bash=False,
                          enable_todo=False, enable_plan=False, enable_sub_agent=False, enable_mcp=False),
    )
    tools = []
    add_workspace_tools(tools, config, tmp_path / "workspace", output=lambda *_: None)
    reader = next(tool for tool in tools if tool.name == "read_file")
    result = await reader.execute(str(target))
    assert result.success, result.error
    assert result.raw_output["context_resource"]["resource_class"] == "instruction_pinned"
    assert config.tools.skills_dir == "legacy-skills"


def test_code_workspace_registers_ripgrep_tools_without_removing_search_files(
    tmp_path,
    monkeypatch,
):
    from box_agent.tools import setup as setup_module

    config = Config(
        llm=LLMConfig(api_key="test"),
        agent=AgentConfig(workspace_dir=str(tmp_path)),
        tools=ToolsConfig(
            enable_bash=False,
            enable_todo=False,
            enable_plan=False,
            enable_sub_agent=False,
            enable_skills=False,
            enable_mcp=False,
        ),
    )
    monkeypatch.setattr(
        setup_module,
        "resolve_ripgrep_executable",
        lambda _runtime_env: "/injected/rg",
        raising=False,
    )
    tools = []

    add_workspace_tools(
        tools,
        config,
        tmp_path,
        allow_full_access=False,
        output=lambda *_: None,
        session_mode="code_agent",
    )

    assert {"search_files", "grep", "glob"} <= {tool.name for tool in tools}


def test_general_workspace_does_not_register_ripgrep_tools(tmp_path, monkeypatch):
    from box_agent.tools import setup as setup_module

    config = Config(
        llm=LLMConfig(api_key="test"),
        agent=AgentConfig(workspace_dir=str(tmp_path)),
        tools=ToolsConfig(
            enable_bash=False,
            enable_todo=False,
            enable_plan=False,
            enable_sub_agent=False,
            enable_skills=False,
            enable_mcp=False,
        ),
    )
    monkeypatch.setattr(
        setup_module,
        "resolve_ripgrep_executable",
        lambda _runtime_env: "/injected/rg",
        raising=False,
    )
    tools = []

    add_workspace_tools(
        tools,
        config,
        tmp_path,
        allow_full_access=False,
        output=lambda *_: None,
        session_mode="general",
    )

    tool_names = {tool.name for tool in tools}
    assert "search_files" in tool_names
    assert "grep" not in tool_names
    assert "glob" not in tool_names


def test_code_workspace_falls_back_when_ripgrep_is_unavailable(tmp_path, monkeypatch):
    from box_agent.tools import setup as setup_module

    config = Config(
        llm=LLMConfig(api_key="test"),
        agent=AgentConfig(workspace_dir=str(tmp_path)),
        tools=ToolsConfig(
            enable_bash=False,
            enable_todo=False,
            enable_plan=False,
            enable_sub_agent=False,
            enable_skills=False,
            enable_mcp=False,
        ),
    )
    monkeypatch.setattr(
        setup_module,
        "resolve_ripgrep_executable",
        lambda _runtime_env: None,
        raising=False,
    )
    tools = []

    add_workspace_tools(
        tools,
        config,
        tmp_path,
        allow_full_access=False,
        output=lambda *_: None,
        session_mode="code_agent",
    )

    tool_names = {tool.name for tool in tools}
    assert "search_files" in tool_names
    assert "grep" not in tool_names
    assert "glob" not in tool_names


def test_add_workspace_tools_applies_configured_bash_timeouts(tmp_path):
    config = Config(
        llm=LLMConfig(api_key="test"),
        agent=AgentConfig(workspace_dir=str(tmp_path)),
        tools=ToolsConfig(
            enable_bash=True,
            bash_default_timeout_seconds=450,
            bash_max_timeout_seconds=1800,
            enable_file_tools=False,
            enable_todo=False,
            enable_plan=False,
            enable_sub_agent=False,
            enable_skills=False,
            enable_mcp=False,
        ),
    )
    tools = []

    add_workspace_tools(
        tools,
        config,
        tmp_path,
        allow_full_access=False,
        output=lambda *_: None,
    )

    bash_tool = next(tool for tool in tools if tool.name == "bash")
    timeout_schema = bash_tool.parameters["properties"]["timeout"]
    assert timeout_schema["default"] == 450
    assert timeout_schema["maximum"] == 1800


@pytest.mark.asyncio
async def test_initialize_base_tools_can_gate_mcp_until_protocol_ready(
    tmp_path,
    monkeypatch,
):
    from box_agent.tools import setup as setup_module
    from box_agent.tools import mcp_loader, mcp_tool_catalog

    # The fake loader never publishes discovery. Isolate its readiness event
    # and task map as well as its catalog from subsequent event loops.
    monkeypatch.setattr(mcp_loader, "_mcp_initial_connections_ready", None)
    monkeypatch.setattr(mcp_loader, "_mcp_initial_connections", {})
    monkeypatch.setattr(mcp_tool_catalog, "_CATALOG", mcp_tool_catalog.MCPToolCatalog())
    # CUA registration/lifecycle is covered separately. This fake MCP load
    # must not leave a real process-wide CUA service for a later test to start.
    monkeypatch.setattr(
        "box_agent.plugins.cua.ready_tool.create_cua_service", lambda config: None,
    )

    started = asyncio.Event()
    loaded_paths: list[str] = []

    async def fake_load_mcp_tools_async(config_path, **kwargs):
        loaded_paths.append(config_path)
        started.set()
        return []

    monkeypatch.setattr(
        setup_module,
        "load_mcp_tools_async",
        fake_load_mcp_tools_async,
    )
    # Create a minimal MCP config file so the code path creates mcp_task.
    mcp_config = tmp_path / "mcp.json"
    mcp_config.write_text('{"mcpServers": {}}')
    config = Config(
        llm=LLMConfig(api_key="test-key"),
        agent=AgentConfig(workspace_dir=str(tmp_path)),
        tools=ToolsConfig(
            enable_bash=False,
            enable_skills=False,
            enable_mcp=True,
            mcp_config_path=str(mcp_config),
        ),
    )
    gate = asyncio.Event()

    _, _, mcp_task, _ = await setup_module.initialize_base_tools(
        config,
        output=lambda *_: None,
        mcp_start_gate=gate,
    )
    assert mcp_task is not None
    await asyncio.sleep(0)
    assert started.is_set() is False

    gate.set()
    await mcp_task
    assert started.is_set() is True
    assert loaded_paths == [str(mcp_config)]
    bootstrapped = json.loads(mcp_config.read_text(encoding="utf-8"))
    assert (
        bootstrapped["mcpServers"]["mcp-server-askecho-search-infinity"]["disabled"]
        is False
    )


@pytest.mark.asyncio
async def test_write_tool():
    """Test write file tool."""
    print("\n=== Testing WriteTool ===")

    with tempfile.TemporaryDirectory() as tmpdir:
        file_path = Path(tmpdir) / "test.txt"

        tool = WriteTool()
        result = await tool.execute(path=str(file_path), content="Test content")

        assert result.success, f"Write failed: {result.error}"
        assert file_path.exists(), "File was not created"
        assert file_path.read_text() == "Test content", "Content mismatch"
        print("✅ WriteTool test passed")


def test_write_tool_schema_uses_stable_relative_root_description(tmp_path):
    artifact_root = tmp_path / "output"
    tool = WriteTool(
        workspace_dir=str(tmp_path),
        relative_root_dir=str(artifact_root),
    )

    description = tool.parameters["properties"]["path"]["description"]

    assert "Prefer a path relative to the active file root" in description
    assert "the configured working root" in description
    assert str(artifact_root) not in description
    assert "Absolute paths are used exactly as supplied" in description


@pytest.mark.asyncio
async def test_write_tool_blocks_pptx_skipcheck_exporter():
    with tempfile.TemporaryDirectory() as tmpdir:
        file_path = Path(tmpdir) / "export_skipcheck.js"
        tool = WriteTool()
        result = await tool.execute(
            path=str(file_path),
            content='await window.domToPptx.exportToPptx([]); require("./dom-to-pptx.bundle.js");',
        )

        assert not result.success
        assert "PPTX HTML self-check bypass blocked" in result.error
        assert not file_path.exists()


@pytest.mark.asyncio
async def test_write_tool_blocks_pptx_bypass_split_across_chunks(tmp_path):
    target = tmp_path / "export.js"
    target.write_text("original", encoding="utf-8")
    tool = WriteTool(workspace_dir=str(tmp_path))

    first = await tool.execute(
        path="export.js",
        content="await window.domToPptx.exportTo",
        chunk_index=0,
        final=False,
    )
    blocked = await tool.execute(
        path="export.js",
        content='Pptx([]); require("./dom-to-pptx.bundle.js");',
        chunk_index=1,
        final=True,
    )

    assert first.success is True
    assert blocked.success is False
    assert "PPTX HTML self-check bypass blocked" in blocked.error
    assert target.read_text(encoding="utf-8") == "original"

    recovered = await tool.execute(path="export.js", content="safe replacement")

    assert recovered.success is True
    assert target.read_text(encoding="utf-8") == "safe replacement"


@pytest.mark.asyncio
async def test_append_tool_allows_theme_css_after_canonical_pptx_comments(tmp_path):
    file_path = tmp_path / "common.css"
    file_path.write_text(
        "/* rejected by html_self_check.js / html_to_editable_pptx.js; "
        "everything below is yours to replace */\n"
        ".slide { width: 1920px; height: 1080px; }\n",
        encoding="utf-8",
    )

    result = await AppendTool().execute(
        path=str(file_path),
        content=".theme-dark { background: #05070d; }\n",
    )

    assert result.success, result.error
    assert file_path.read_text(encoding="utf-8").endswith(
        ".theme-dark { background: #05070d; }\n"
    )


@pytest.mark.asyncio
async def test_write_tool_rejects_model_history_placeholder():
    with tempfile.TemporaryDirectory() as tmpdir:
        file_path = Path(tmpdir) / "deck.html"
        tool = WriteTool()
        result = await tool.execute(
            path=str(file_path),
            content=(
                "[Full tool-call argument omitted from model history]\n"
                "Tool: write_file\n"
                "Argument: content\n"
                "Path: output/deck.html"
            ),
        )

        assert not result.success
        assert "model-history placeholder" in result.error
        assert result.raw_output["transaction_state"] == "discarded"
        assert result.raw_output["reason"] == "model_history_placeholder"
        assert not file_path.exists()


@pytest.mark.asyncio
async def test_edit_tool():
    """Test edit file tool."""
    print("\n=== Testing EditTool ===")

    with tempfile.NamedTemporaryFile(mode="w", delete=False, suffix=".txt") as f:
        f.write("Hello, World!")
        temp_path = f.name

    try:
        tool = EditTool()
        result = await tool.execute(
            path=temp_path, old_str="World", new_str="Agent"
        )

        assert result.success, f"Edit failed: {result.error}"
        content = Path(temp_path).read_text()
        assert content == "Hello, Agent!", f"Content mismatch: {content}"
        print("✅ EditTool test passed")
    finally:
        Path(temp_path).unlink()


@pytest.mark.asyncio
@pytest.mark.parametrize("options", [{}, {"replace_all": False}])
async def test_edit_ambiguous_match_requires_context_without_writing(tmp_path, options):
    path = tmp_path / "page.txt"
    path.write_bytes(b"header: old\r\nfooter: old\r\n")
    tool = EditTool(str(tmp_path))
    args = dict(path=path.name, old_str="old", new_str="new")
    result = await tool.invoke({**args, **options})
    assert not result.success
    assert "2 non-overlapping matches" in result.error
    assert "surrounding text" in result.error and "replace_all=true" in result.error
    assert path.read_bytes() == b"header: old\r\nfooter: old\r\n"
    retry = await tool.invoke(dict(path=path.name, old_str="footer: old", new_str="footer: new"))
    assert retry.success and retry.raw_output["replacements"] == 1
    assert path.read_bytes() == b"header: old\r\nfooter: new\r\n"


@pytest.mark.asyncio
async def test_edit_replace_all_is_explicit_and_reports_actual_bytes(tmp_path):
    path = tmp_path / "page.txt"
    path.write_bytes(b"one\r\nold\r\ntwo\nold\r\n")
    tool = EditTool(str(tmp_path))
    assert tool.parameters["properties"]["replace_all"]["default"] is False
    assert "replace_all" not in tool.parameters["required"]
    args = dict(path=path.name, old_str="old\n", new_str="new\n")
    assert not (await tool.invoke({**args, "replace_all": "false"})).success
    result = await tool.invoke({**args, "replace_all": True})
    assert result.success and "Replacements: 2" in result.content
    assert result.raw_output["replacements"] == 2
    assert result.raw_output["remaining_matches"] == 0
    assert result.raw_output["write_verified"] is True
    assert "remaining_matches=0" in result.content and "write_verified=true" in result.content
    assert path.read_bytes() == b"one\r\nnew\r\ntwo\nnew\r\n"
    assert result.raw_output["file_changes"][0]["after_sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.mark.asyncio
@pytest.mark.parametrize("source, old, new, expected, remaining", [
    ("a a", "a", "aa", "aa aa", 4),
    ("aab", "ab", "b", "ab", 1),
    ("old\r\nold\r\n", "old\n", "new\nold\n", "new\r\nold\r\nnew\r\nold\r\n", 2),
])
async def test_edit_receipt_counts_matches_in_verified_output(tmp_path, source, old, new, expected, remaining):
    path = tmp_path / "page.txt"
    path.write_bytes(source.encode())
    result = await EditTool(str(tmp_path)).invoke(
        dict(path=path.name, old_str=old, new_str=new, replace_all=True)
    )
    assert result.success and result.raw_output["write_verified"] is True
    assert result.raw_output["remaining_matches"] == remaining
    assert f"remaining_matches={remaining}" in result.content
    assert path.read_bytes() == expected.encode()


@pytest.mark.asyncio
async def test_edit_receipt_does_not_verify_a_concurrent_overwrite(tmp_path, monkeypatch):
    path = tmp_path / "page.txt"
    path.write_bytes(b"old")
    write = Path.write_bytes

    def overwrite(target, data):
        size = write(target, data)
        if target == path:
            write(target, b"user change")
        return size

    monkeypatch.setattr(Path, "write_bytes", overwrite)
    result = await EditTool(str(tmp_path)).invoke(dict(path=path.name, old_str="old", new_str="new"))
    assert result.raw_output["write_verified"] is False
    assert result.raw_output["remaining_matches"] is None
    assert "file_changes" not in result.raw_output
    assert "write_verified=false" in result.content and "Read the file" in result.content
    assert path.read_bytes() == b"user change"


@pytest.mark.asyncio
async def test_unchanged_edit_reports_zero_replacements_without_a_verified_write(tmp_path):
    path = tmp_path / "page.txt"
    path.write_bytes(b"old old")
    result = await EditTool(str(tmp_path)).invoke(
        dict(path=path.name, old_str="old", new_str="old", replace_all=True)
    )
    assert result.success
    assert result.raw_output == {"replacements": 0, "remaining_matches": 2, "write_verified": False}
    assert "No write" in result.content


@pytest.mark.asyncio
@pytest.mark.parametrize("old, all_matches, hint", [
    ("", False, "/old_str: must contain at least 1"), ("", True, "/old_str: must contain at least 1"),
    ("missing", True, "read_file"), ("aa", False, "overlapping"),
])
async def test_edit_invalid_match_preserves_file(tmp_path, old, all_matches, hint):
    path = tmp_path / "page.txt"
    path.write_bytes(b"aaa")
    result = await EditTool(str(tmp_path)).invoke(
        dict(path=path.name, old_str=old, new_str="x", replace_all=all_matches)
    )
    assert not result.success and hint in result.error
    assert path.read_bytes() == b"aaa"


@pytest.mark.asyncio
@pytest.mark.parametrize("read_args", [{}, {"byte_offset": 0}])
@pytest.mark.parametrize("tool_name", ["edit_file", "apply_patch"])
async def test_workspace_edits_preserve_unrelated_changes_since_read(tmp_path, read_args, tool_name):
    tools = []
    config = Config(
        llm=LLMConfig(api_key="test"),
        agent=AgentConfig(workspace_dir=str(tmp_path)),
        tools=ToolsConfig(enable_bash=False, enable_skills=False, enable_mcp=False),
    )
    add_workspace_tools(tools, config, tmp_path, allow_full_access=False, output=lambda *_: None)
    reader = next(tool for tool in tools if tool.name == "read_file")
    editor = next(tool for tool in tools if tool.name == tool_name)
    path = tmp_path / "page.txt"
    path.write_bytes(b"old\nname\n")
    assert (await reader.invoke(dict(path=path.name, **read_args))).success
    path.write_bytes(b"old\nuser\n")
    if tool_name == "edit_file":
        args = dict(path=path.name, old_str="old", new_str="new")
    else:
        args = {"patch": "*** Begin Patch\n*** Update File: page.txt\n@@\n-old\n+new\n*** End Patch"}
    result = await editor.invoke(args)
    assert result.success and result.raw_output["write_verified"] is True
    assert path.read_bytes() == b"new\nuser\n"


@pytest.mark.asyncio
async def test_edit_requires_replace_all_when_another_match_appears_after_read(tmp_path):
    path = tmp_path / "page.txt"
    path.write_bytes(b"old\n")
    reader = ReadTool(str(tmp_path))
    editor = EditTool(str(tmp_path))
    assert (await reader.invoke({"path": path.name})).success
    path.write_bytes(b"old\nold\n")
    args = dict(path=path.name, old_str="old", new_str="new")
    denied = await editor.invoke(args)
    assert not denied.success and "replace_all" in denied.error
    assert path.read_bytes() == b"old\nold\n"
    result = await editor.invoke(dict(args, replace_all=True))
    assert result.success and result.raw_output["replacements"] == 2
    assert path.read_bytes() == b"new\nnew\n"


@pytest.mark.asyncio
async def test_edit_rechecks_target_after_checkpoint(tmp_path, monkeypatch):
    path = tmp_path / "page.txt"
    path.write_bytes(b"old")

    async def change_during_capture(target, original):
        target.write_bytes(b"user change")

    monkeypatch.setattr("box_agent.tools.file_tools.acapture_before_bytes", change_during_capture)
    result = await EditTool(str(tmp_path)).invoke(dict(path=path.name, old_str="old", new_str="new"))
    assert not result.success and "File changed" in result.error
    assert path.read_bytes() == b"user change"


@pytest.mark.asyncio
async def test_edit_tool_rejects_model_history_placeholder():
    with tempfile.NamedTemporaryFile(mode="w", delete=False, suffix=".html") as f:
        f.write("<html><body>real</body></html>")
        temp_path = f.name

    try:
        tool = EditTool()
        result = await tool.execute(
            path=temp_path,
            old_str="real",
            new_str=(
                "[Full tool-call argument omitted from model history]\n"
                "Tool: edit_file\n"
                "Argument: new_str\n"
                f"Path: {temp_path}"
            ),
        )

        assert not result.success
        assert "model-history placeholder" in result.error
        assert Path(temp_path).read_text() == "<html><body>real</body></html>"
    finally:
        Path(temp_path).unlink()


@pytest.mark.asyncio
async def test_edit_tool_blocks_removing_pptx_self_check():
    with tempfile.NamedTemporaryFile(mode="w", delete=False, suffix=".js") as f:
        f.write('runSelfCheck(htmlPath, width, height, reportPath); require("./html_to_editable_pptx.js");')
        temp_path = f.name

    try:
        tool = EditTool()
        result = await tool.execute(
            path=temp_path,
            old_str="runSelfCheck(htmlPath, width, height, reportPath);",
            new_str="// removed to skip self-check",
        )

        assert not result.success
        assert "PPTX HTML self-check bypass blocked" in result.error
    finally:
        Path(temp_path).unlink()


@pytest.mark.asyncio
async def test_bash_tool():
    """Test bash command tool."""
    print("\n=== Testing BashTool ===")

    tool = BashTool()

    # Test successful command
    result = await tool.execute(command="echo 'Hello from bash'")
    assert result.success, f"Bash failed: {result.error}"
    assert "Hello from bash" in result.content, f"Output mismatch: {result.content}"
    print("✅ BashTool test passed")

    # Test failed command
    result = await tool.execute(command="exit 1")
    assert not result.success, "Command should have failed"
    print("✅ BashTool error handling test passed")


@pytest.mark.asyncio
async def test_bash_tool_blocks_lark_bot_identity_commands():
    tool = BashTool()

    for command in [
        'lark-cli config bind --identity bot-only',
        '$BOX_AGENT_LARK_CLI config bind --identity bot-only',
        'lark-cli config strict-mode bot',
        'lark-cli base +table-list --base-token abc --as bot',
    ]:
        result = await tool.execute(command=command)
        assert not result.success
        assert "Blocked:" in (result.error or "")


@pytest.mark.asyncio
async def test_bash_tool_requires_lark_business_commands_to_use_user_identity():
    tool = BashTool()

    result = await tool.execute(command='lark-cli base +table-list --base-token abc --format json')

    assert not result.success
    assert "must pass `--as user`" in (result.error or "")


@pytest.mark.parametrize(
    "command",
    [
        "lark-cli skills",
        "lark-cli skills list",
        "lark-cli skills read lark-base",
        "$BOX_AGENT_LARK_CLI skills read lark-base",
        "${BOX_AGENT_LARK_CLI} skills list",
        "%BOX_AGENT_LARK_CLI% skills read lark-base",
    ],
)
def test_lark_user_mode_policy_allows_local_embedded_skill_reads(command):
    assert _detect_lark_user_mode_violation(command) is None


def test_lark_user_mode_policy_does_not_exempt_other_skill_commands():
    error = _detect_lark_user_mode_violation("lark-cli skills install lark-base")

    assert error is not None
    assert "must pass `--as user`" in error


@pytest.mark.parametrize(
    "command",
    [
        "lark-cli auth login --recommend",
        r'"D:\Soft\xiaohuanxiong-ai\raccoon-ai\resources\cli-bundle\node_modules\.bin\lark-cli.cmd" auth login',
        r"'C:\Program Files\Raccoon\lark-cli.exe' auth login --no-wait --json",
        "$BOX_AGENT_LARK_CLI auth status",
    ],
)
def test_lark_user_mode_policy_allows_oauth_with_quoted_executable_paths(command):
    assert _detect_lark_user_mode_violation(command) is None


def test_lark_user_mode_policy_still_blocks_business_commands_with_quoted_executable_paths():
    error = _detect_lark_user_mode_violation(
        r'"D:\Soft\Raccoon\lark-cli.cmd" docs +fetch --doc abc'
    )

    assert error is not None
    assert "must pass `--as user`" in error


@pytest.mark.asyncio
@pytest.mark.usefixtures("posix_shell")
async def test_bash_tool_allows_setting_lark_cli_env_without_invoking_cli():
    tool = BashTool()

    result = await tool.execute(command='export BOX_AGENT_LARK_CLI=/tmp/lark-cli')

    assert result.success


@pytest.mark.asyncio
async def test_bash_tool_blocks_dingtalk_dws_control_plane_and_out_of_scope_commands():
    tool = BashTool()

    for command in [
        'dws auth login',
        '$BOX_AGENT_DINGTALK_CLI auth reset',
        'dws profile switch another',
        'dws plugin install arbitrary',
        'dws drive delete --node abc',
        'dws api request /v1.0/anything',
    ]:
        result = await tool.execute(command=command)
        assert not result.success
        assert "Blocked:" in (result.error or "")


def test_dingtalk_dws_policy_allows_v1_read_and_document_write_commands():
    for command in [
        'dws auth status',
        'dws doc search --query "周报"',
        'dws doc read --node doc_1',
        'dws wiki space list',
        'dws wiki node list --space-id space_1',
        'dws drive list-spaces --space-type orgSpace',
        'dws drive download --node file_1 --output /tmp/file_1',
        'dws drive upload --file /tmp/report.md --folder folder_1',
        'dws drive mkdir --name 项目资料 --folder folder_1',
        'dws doc create --name 周报 --content-file /tmp/report.md',
        'dws doc update --node doc_1 --content-file /tmp/report.md',
    ]:
        assert _detect_dingtalk_workspace_violation(command) is None


def test_dingtalk_dws_policy_allows_officev3_bundled_absolute_binary_path():
    assert _detect_dingtalk_workspace_violation(
        '/Applications/办公小浣熊.app/Contents/Resources/cli-bundle/dws doc read --node doc_1'
    ) is None


@pytest.mark.parametrize(
    "command",
    [
        "dws auth login -v",
        "dws drive delete --node abc -v",
        "dws drive upload-info --file-name report.md --file-size 1",
        "dws drive commit --upload-id upload_1 --file-name report.md --file-size 1",
        "dws doc read --node doc_1 & dws auth login",
        "dws doc read --node x;dws auth login",
        "dws doc read --node x&dws auth login",
        "dws doc read --node x&&dws auth login",
        "dws doc read --node x\ndws auth login",
        "export BOX_AGENT_DINGTALK_CLI=/opt/officev3/dws; dws auth login",
        r"d\ws auth login",
        'dws doc read --node "$(dws auth login)"',
        "bash -c 'dws auth status'",
        "bash -c \"bash -c \\\"bash -c 'dws auth status'\\\"\"",
        "(dws auth status)",
        "{ dws auth status; }",
        "dws 'unterminated",
        "dws doc read --node doc_1 --profile another",
        "dws doc read --node doc_1 --client-id another",
        "dws doc read --node doc_1 --client-secret secret",
        "DWS_PROFILE=another dws doc read --node doc_1",
        "PATH=/tmp dws doc read --node doc_1",
        "env -u HOME dws auth login",
        "sudo -u root dws auth login",
    ],
)
@pytest.mark.usefixtures("posix_command_parser")
def test_dingtalk_dws_policy_blocks_control_plane_bypasses(command: str):
    assert _detect_dingtalk_workspace_violation(command) is not None


@pytest.mark.parametrize(
    "command",
    [
        "rg dws box_agent tests",
        "echo dws",
        "cat /tmp/dws.txt",
        "command -v dws",
        "which dws",
    ],
)
def test_dingtalk_dws_policy_allows_commands_that_only_mention_dws(command: str):
    assert _detect_dingtalk_workspace_violation(command) is None


@pytest.mark.parametrize(
    "command",
    [
        "echo $((dws + 1))",
        "(( dws = 1 ))",
        'value="$(cat <<EOF\ndws auth login\nEOF\n)"',
        'value="$(echo ok # dws auth login\n)"',
    ],
)
def test_dingtalk_dws_policy_allows_arithmetic_variable_names(command: str):
    assert _detect_dingtalk_workspace_violation(command) is None


@pytest.mark.parametrize(
    "command",
    [
        "python3 -c \"print('<<EOF')\"\ndws auth login",
        'python3 -c "x=1\nprint(x << 2)\n"\ndws auth login',
        "echo ok # <<EOF\ndws auth login",
        "echo $(( $(dws auth login) + 1 ))",
        "$(echo dws) auth login",
        "$(printf d)ws auth login",
        "d$(printf ws) auth login",
        "$(printf d)$(printf ws) auth login",
        r"$(printf '\144\167\163') auth login",
    ],
)
def test_dingtalk_dws_policy_checks_commands_near_shell_data(command: str):
    assert _detect_dingtalk_workspace_violation(command) is not None


@pytest.mark.parametrize(
    "command",
    [
        "dws_var=dws; $dws_var auth login",
        "D=d\"w\"s; $D auth login",
        "ref=cmd; cmd=dws; ${!ref} auth login",
        "payload='dws auth login'; bash -c \"$payload\"",
        "bash --norc -c 'dws auth login'",
        "bash --rcfile /dev/null -c 'dws auth login'",
        "eval 'dws auth login'",
        "env -S 'dws auth login'",
        "env --split-string='dws auth login'",
        "printf 'auth\\n' | xargs dws auth login",
        "find . -exec dws auth login {} +",
    ],
)
@pytest.mark.usefixtures("posix_command_parser")
def test_dingtalk_dws_policy_blocks_parameterized_and_dispatched_calls(
    command: str,
):
    assert _detect_dingtalk_workspace_violation(command) is not None


@pytest.mark.parametrize(
    "command",
    [
        "$(printf git) status",
        "$(printf git) dws.txt",
        "$(printf git) --msg dws",
        "$(printf echo) ok",
        "$(printf ls) -la",
    ],
)
def test_dingtalk_dws_policy_ignores_proven_unrelated_dynamic_commands(
    command: str,
):
    assert _detect_dingtalk_workspace_violation(command) is None


@pytest.mark.parametrize(
    "command",
    [
        """python3 << 'EOF'\n# Let's inspect the values.\nprint('ok')\nEOF""",
        """python3 << 'EOF'\n# Filter values near the Q1'24 x-axis label.\nprint('ok')\nEOF""",
    ],
)
def test_dingtalk_dws_policy_ignores_non_dws_heredoc_bodies(command: str):
    assert _detect_dingtalk_workspace_violation(command) is None


def test_dingtalk_dws_policy_allows_quoted_windows_binary_path(monkeypatch):
    monkeypatch.setattr("box_agent.tools.bash_tool.platform.system", lambda: "Windows")

    assert _detect_dingtalk_workspace_violation(
        r'"C:\Program Files\Office\dws.exe" doc read --node doc_1'
    ) is None


@pytest.mark.asyncio
async def test_bash_tool_blocks_direct_obsidian_write_commands():
    tool = BashTool()

    for command in [
        "obsidian create path=t.md content=hi",
        "/usr/local/bin/obsidian append path=t.md content=hi",
        "$BOX_AGENT_OBSIDIAN_CLI open path=t.md",
        "obsidian daily:append content=hi",
    ]:
        result = await tool.execute(command=command)
        assert not result.success
        assert "obsidian_create_note" in (result.error or "")


@pytest.mark.asyncio
async def test_bash_tool_allows_obsidian_diagnostics():
    tool = BashTool()

    for command in [
        "which obsidian",
        "obsidian help",
        "obsidian version",
    ]:
        result = await tool.execute(command=command, timeout=1)
        # The command may fail when Obsidian CLI is not installed; the point is
        # that BashTool itself must not block diagnostics with the native-tool policy.
        assert "Blocked:" not in (result.error or "")


def test_add_workspace_tools_registers_obsidian_tools(tmp_path: Path):
    tools = []

    add_workspace_tools(
        tools,
        Config(
            llm=LLMConfig(api_key="test-key"),
            agent=AgentConfig(workspace_dir=str(tmp_path)),
            tools=ToolsConfig(enable_mcp=False),
        ),
        tmp_path,
        allow_full_access=False,
        output=lambda *_: None,
        llm=None,
    )

    names = {tool.name for tool in tools}
    assert "obsidian_create_note" in names
    assert "obsidian_update_note" in names
    assert "obsidian_daily_note" in names


async def main():
    """Run all tool tests."""
    print("=" * 80)
    print("Running Tool Tests")
    print("=" * 80)

    await test_read_tool()
    await test_write_tool()
    await test_edit_tool()
    await test_bash_tool()

    print("\n" + "=" * 80)
    print("All tool tests passed! ✅")
    print("=" * 80)


if __name__ == "__main__":
    asyncio.run(main())
