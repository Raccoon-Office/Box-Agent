"""Publication parity across the shared engine, CLI, and ACP."""
from pathlib import Path

import pytest

from box_agent.artifact_publication import metadata_path, read_metadata, write_metadata
from box_agent.tools.chat_references import local_dependencies
from box_agent.tools.publish_artifact_tool import PublishArtifactTool
from box_agent.tools.engine.artifact_results import _detect_tool_artifacts
from box_agent.events import ArtifactEvent
from box_agent.cli_renderer import CliRenderer
from box_agent.acp import _artifact_envelope


def test_publication_schema_keeps_provider_supported_object_root(tmp_path):
    schema = PublishArtifactTool(tmp_path).to_openai_schema()["function"]["parameters"]
    assert schema["type"] == "object"
    assert not {"oneOf", "anyOf", "allOf", "enum", "const", "not"}.intersection(schema)


@pytest.mark.asyncio
@pytest.mark.parametrize("action,field", [
    ("publish", "path"), ("begin", "path"),
    ("commit", "write_id"), ("abort", "write_id"),
])
@pytest.mark.parametrize("value", [None, "", "   "])
async def test_publication_reports_missing_action_parameter_before_file_access(tmp_path, action, field, value):
    tool = PublishArtifactTool(tmp_path)
    arguments = {"action": action}
    if value is not None:
        arguments[field] = value
    for result in [await tool.invoke(arguments), await tool.execute(**arguments)]:
        assert not result.success
        assert "INVALID_TOOL_ARGUMENTS" in result.error
        assert f"/{field}" in result.error
        assert "File is missing" not in result.error
    assert not list(tmp_path.iterdir())


@pytest.mark.asyncio
async def test_default_publication_requires_path_but_valid_publication_and_transaction_still_work(tmp_path):
    tool = PublishArtifactTool(tmp_path)
    missing = await tool.invoke({"write_id": ""})
    assert not missing.success
    assert "/path" in missing.error
    (tmp_path / "result.md").write_text("result")
    assert (await tool.invoke({"path": "result.md"})).success
    started = await tool.invoke({"action": "begin", "path": "generated.md"})
    assert started.success
    assert (await tool.invoke({"action": "abort", "write_id": started.raw_output["write_id"]})).success


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["commit", "abort"])
async def test_transaction_inputs_never_become_artifacts_or_registry_entries(tmp_path, action):
    from box_agent.artifact_publication import apply_delivery_policy
    from box_agent.task_context import TaskContext
    from box_agent.task_registry import register_artifact_revision
    from box_agent.tools.file_tools import WriteTool
    from box_agent.tools.engine.artifact_results import _snapshot_workspace

    publisher = PublishArtifactTool(tmp_path)
    started = await publisher.execute(path="result.md", action="begin")
    assert started.success
    staging = started.raw_output["staging_path"]
    written = await WriteTool(str(tmp_path)).execute(staging, "# Final result\n")
    assert written.success
    raw = apply_delivery_policy(written.raw_output, str(tmp_path))
    assert raw["type"] == "intermediate_asset"
    # Neither exact structured paths, explicit text references, nor workspace
    # discovery can surface transaction inputs, even with a publication sidecar.
    from pathlib import Path
    staged_path = Path(staging)
    write_metadata(staged_path, {"type": "artifact"})
    relative = staged_path.relative_to(tmp_path).as_posix()
    assert staged_path not in _snapshot_workspace(str(tmp_path))
    assert _detect_tool_artifacts("write", "write_file", f"[{relative}]", raw,
                                  {}, {}, str(tmp_path)) == []
    assert _detect_tool_artifacts("shell", "bash", f"[{relative}]", None,
                                  {}, {}, str(tmp_path)) == []
    ended = await publisher.execute(action=action, write_id=started.raw_output["write_id"])
    assert ended.success
    assert not staged_path.exists()
    events = _detect_tool_artifacts("publish", "publish_artifact", ended.content,
                                   ended.raw_output, {}, {}, str(tmp_path))
    assert [e.rel_path for e in events] == (["result.md"] if action == "commit" else [])
    for event in events:
        assert event.placement == "primary"
        register_artifact_revision(tmp_path, TaskContext(
            session_id="s", task_id="task", turn_id="turn",
        ), event)
    registry = tmp_path / ".box-agent/task-registry/tasks/task.json"
    if action == "commit":
        import json
        artifacts = json.loads(registry.read_text())["artifacts"]
        assert [a["rel_path"] for a in artifacts] == ["result.md"]
        assert artifacts[0]["revisions"][0]["turn_id"] == "turn"
    else:
        assert not registry.exists()


@pytest.mark.asyncio
async def test_promoted_intermediate_reaches_cli_and_acp(tmp_path, capsys):
    file = tmp_path / "review.png"
    file.write_bytes(b"image")
    (tmp_path / ".artifact-delivery.json").write_text('{"schema_version":1,"default":"intermediate"}')
    write_metadata(file, {"type": "intermediate_asset", "description": "Requested image"})
    result = await PublishArtifactTool(tmp_path).execute("review.png")
    assert result.success
    events = _detect_tool_artifacts("publish-1", "publish_artifact", result.content,
                                   result.raw_output, {}, {}, str(tmp_path))
    assert len(events) == 1
    event = events[0]
    assert isinstance(event, ArtifactEvent)
    assert event.description == "Requested image"
    CliRenderer().render(event)
    assert "review.png" in capsys.readouterr().out
    assert _artifact_envelope(event)["rel_path"] == "review.png"
    assert file.read_bytes() == b"image"
    assert read_metadata(metadata_path(file))["type"] == "artifact"
    # File-owned publication survives a fresh tool instance and later discovery.
    later = _detect_tool_artifacts("later", "bash", "[review.png]", None,
                                  {}, {}, str(tmp_path))
    assert [e.rel_path for e in later] == ["review.png"]


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["missing.txt", "../outside.txt", "escape.txt"])
async def test_publication_rejects_missing_and_escaped_paths(tmp_path, path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("private")
    (workspace / "escape.txt").symlink_to(outside)
    result = await PublishArtifactTool(workspace).execute(path)
    assert not result.success
    assert not metadata_path(outside).exists()


@pytest.mark.asyncio
async def test_publication_reports_metadata_write_failure(tmp_path, monkeypatch):
    file = tmp_path / "report.txt"
    file.write_text("report")
    def fail(*args):
        raise OSError("read-only filesystem")
    monkeypatch.setattr("box_agent.tools.publish_artifact_tool.write_metadata", fail)
    result = await PublishArtifactTool(tmp_path).execute("report.txt")
    assert not result.success
    assert "read-only filesystem" in result.error
    assert result.raw_output is None


@pytest.mark.asyncio
async def test_three_published_deliverables_keep_roles_across_revisions(tmp_path):
    names = ['plan.xlsx', 'risks.md', 'report.html']
    tool = PublishArtifactTool(tmp_path)
    for name in [*names, 'qa.png', 'calc.json']:
        (tmp_path / name).write_text('initial')
    for name in names:
        result = await tool.execute(name)
        assert result.success
        assert result.raw_output['placement'] == 'primary'
        events = _detect_tool_artifacts('publish', 'publish_artifact', result.content,
                                       result.raw_output, {}, {}, str(tmp_path))
        assert len(events) == 1
        assert _artifact_envelope(events[0])['placement'] == 'primary'

    # Later writes retain producer intent without mutable ACP-only state.
    (tmp_path / 'report.html').write_text('revised')
    events = _detect_tool_artifacts('check', 'bash',
                                   ' '.join(f'[{name}]' for name in [*names, 'qa.png', 'calc.json']),
                                   None, {}, {}, str(tmp_path))
    assert {e.rel_path for e in events if e.placement == 'primary'} == set(names)
    assert {e.rel_path for e in events if e.placement == 'supporting'} == {'qa.png', 'calc.json'}


def test_builder_publication_and_unmarked_structured_output_have_distinct_roles(tmp_path):
    file = tmp_path / 'report.html'
    file.write_text('report')
    raw = {'type': 'artifact', 'path': str(file)}
    events = _detect_tool_artifacts('write', 'write_file', '', raw, {}, {}, str(tmp_path))
    assert events[0].placement == 'supporting'
    write_metadata(file, {'type': 'artifact'})
    events = _detect_tool_artifacts('builder', 'bash', '[report.html]', None, {}, {}, str(tmp_path))
    assert events[0].placement == 'primary'


@pytest.mark.asyncio
@pytest.mark.parametrize("staged", [False, True])
@pytest.mark.parametrize("base_tag", ["", '<base href="./">'])
async def test_publish_checks_runtime_script_from_final_directory_before_replacement(tmp_path, staged, base_tag):
    tool = PublishArtifactTool(tmp_path)
    page = tmp_path / "web" / "player.html"
    page.parent.mkdir()
    page.write_text("old", encoding="utf-8")
    asset = page.parent / "src" / "lib" / "motion library.js"
    asset.parent.mkdir(parents=True)
    asset.write_text("void 0", encoding="utf-8")
    html = base_tag + '<script src="./lib/motion%20library.js?v=3#test"></script>'
    if staged:
        start = (await tool.execute(path="web/player.html", action="begin")).raw_output
        Path(start["staging_path"]).write_text(html, encoding="utf-8")
        args = {"action": "commit", "write_id": start["write_id"]}
    else:
        page.write_text(html, encoding="utf-8")
        args = {"path": "web/player.html"}
    rejected = await tool.execute(**args)
    assert not rejected.success and "lib/motion library.js" in rejected.error
    assert not metadata_path(page).exists()
    assert page.read_text(encoding="utf-8") == ("old" if staged else html)
    destination = page.parent / "lib" / asset.name
    destination.parent.mkdir()
    asset.rename(destination)
    assert (await tool.execute(**args)).success
    assert read_metadata(metadata_path(page))["type"] == "artifact"


@pytest.mark.asyncio
async def test_first_staged_stylesheet_can_be_referenced_by_its_imports(tmp_path):
    tool = PublishArtifactTool(tmp_path)
    (tmp_path / "theme.css").write_text('@import "./base.css";')
    start = (await tool.execute(path="base.css", action="begin")).raw_output
    Path(start["staging_path"]).write_text('@import "theme.css";')
    result = await tool.execute(action="commit", write_id=start["write_id"])
    assert result.success, result.error


@pytest.mark.asyncio
async def test_direct_css_publication_checks_its_own_directory(tmp_path):
    styles = tmp_path / "styles"
    styles.mkdir()
    (styles / "base.css").write_text('body { background-image: url("./banner.svg") }')
    (tmp_path / "banner.svg").write_text("<svg/>")
    tool = PublishArtifactTool(tmp_path)
    result = await tool.execute("styles/base.css")
    assert not result.success and "styles/banner.svg" in result.error
    (styles / "banner.svg").write_text("<svg/>")
    assert (await tool.execute("styles/base.css")).success


@pytest.mark.asyncio
@pytest.mark.parametrize("staged", [False, True])
async def test_publish_resolves_nested_styles_and_fonts_from_final_html(tmp_path, staged):
    tool = PublishArtifactTool(tmp_path)
    folder = tmp_path / "delivery"
    css = folder / "assets" / "css"
    css.mkdir(parents=True)
    page = folder / "main.html"
    markup = '<base href="assets/"><link href="css/main.css?v=3" rel="stylesheet">'
    page.write_text("previous" if staged else markup, encoding="utf-8")
    args = {"path": "delivery/main.html"}
    if staged:
        start = (await tool.execute(**args, action="begin")).raw_output
        Path(start["staging_path"]).write_text(markup, encoding="utf-8")
        args = {"action": "commit", "write_id": start["write_id"]}
    for name, text in [
        ("main.css", '@import url("./theme.css");'),
        ("theme.css", '@import "main.css"; @font-face{src:url(../label%20bold.woff2?v=2#latin)}'),
        ("../label bold.woff2", "font"),
    ]:
        result = await tool.execute(**args)
        assert not result.success and Path(name).name in result.error
        assert not metadata_path(page).exists()
        assert page.read_text(encoding="utf-8") == ("previous" if staged else markup)
        (css / name).write_text(text, encoding="utf-8")
    assert (await tool.execute(**args)).success
    assert css / "theme.css" in local_dependencies(css / "main.css", tmp_path)


@pytest.mark.asyncio
@pytest.mark.parametrize("markup", [
    '<style>@font-face{src:local("Body"),url("missing.woff") format("woff")}</style>',
    '<div style="background:url(missing.png)"></div>',
    '<img src="missing.jpg">',
    '<video poster="missing.webp"></video>',
])
async def test_publish_rejects_missing_embedded_local_assets(tmp_path, markup):
    (tmp_path / "main.html").write_text(markup, encoding="utf-8")
    result = await PublishArtifactTool(tmp_path).execute("main.html")
    assert not result.success and "missing." in result.error


@pytest.mark.asyncio
@pytest.mark.parametrize("markup", [
    '<style>/* url(unused.woff) */ p::before{content:"url(unused.png)"}</style>',
    '<style>p{background:url(#gradient)} .x{src:url(data:image/png;base64,AAAA)}</style>',
    '<link rel="alternate" href="print.css"><a href="dest.html">read</a>',
    '<template><img src="unused.jpg"><style>@import "unused.css"</style></template>',
    '<script>const demo = "url(ignored.png)"</script><img src="https://host/photo.png">',
    '<script src="https://cdn.example/test.js"></script><script src="//cdn.example/lib.js"></script>',
    '<base href="https://cdn.example/"><script src="./lib.js"></script>',
    '<base href="//cdn.example/"><script src="./lib.js"></script>',
    '<base href="/app/"><script src="./lib.js"></script>',
    '<base href="https://cdn.example/"><base href="./"><script src="lib.js"></script>',
    '<script>let example = "<script src=not-a-file.js>";</script><!-- <script src="x.js"> -->',
    '<script type="application/json" src="unused.js"></script><a href="report.js">link</a>',
    '<script src="data:text/javascript,void(0)"></script><script src="/app.js"></script>',
    '<script src="{{ static }}/app.js"></script>',
    '<template><script src="not-used.js"></script></template>',
])
async def test_publish_does_not_require_remote_or_non_runtime_links(tmp_path, markup):
    (tmp_path / "main.html").write_text(markup, encoding="utf-8")
    assert (await PublishArtifactTool(tmp_path).execute("main.html")).success


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["发票/华北/发票/华北/清单.csv", "发票/华北/华北/清单.csv", "清单.csv"])
async def test_missing_publication_names_the_confirmed_copy_but_preserves_the_destination(tmp_path, source):
    original = tmp_path / source
    original.parent.mkdir(parents=True, exist_ok=True)
    original.write_bytes(b"unchanged")
    target = "发票/华北/清单.csv"
    result = await PublishArtifactTool(tmp_path).execute(target)
    assert not result.success
    assert "File is missing" in result.error and source in result.error
    assert f"工作区根目录下的 {target}" in result.error
    assert not (tmp_path / target).exists()
    assert original.read_bytes() == b"unchanged"
    assert not metadata_path(original).exists()


@pytest.mark.asyncio
async def test_no_directory_guess_when_a_copy_is_unrelated_or_not_a_regular_workspace_file(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    other = workspace / "notes" / "readme.txt"
    other.parent.mkdir()
    other.write_text("different report")
    (workspace / "summary").mkdir()
    (workspace / "summary" / "summary").symlink_to(tmp_path, target_is_directory=True)
    (tmp_path / "readme.txt").write_text("outside")
    result = await PublishArtifactTool(workspace).execute("summary/readme.txt")
    assert not result.success
    assert result.error == "File is missing or outside the workspace"


@pytest.mark.asyncio
@pytest.mark.parametrize("base, expected", [
    ('<base href="./">', "web/main.js"),
    ('<base href="./libraries/?rev=2#cdn">', "web/libraries/main.js"),
    ('<base href="../assets%20dir/index.html">', "assets dir/main.js"),
    ('<base href="../">', "main.js"),
    ('<base href="..">', "main.js"),
    ('<base href="docs">', "web/main.js"),
    ('<base target="_blank"><base href="js/">', "web/js/main.js"),
    ('<base href=""><base href="https://cdn.example/">', "web/main.js"),
    ('<template><base href="https://cdn.example/"></template><base href="static/">', "web/static/main.js"),
])
async def test_relative_script_uses_first_active_base_at_delivery(tmp_path, base, expected):
    page = tmp_path / "web" / "page.html"
    page.parent.mkdir()
    page.write_text(base + '<script src="main.js?v=1#load"></script>', encoding="utf-8")
    tool = PublishArtifactTool(tmp_path)
    rejected = await tool.execute("web/page.html")
    assert not rejected.success and expected in rejected.error
    assert not metadata_path(page).exists()

    script = tmp_path / expected
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text("void 0", encoding="utf-8")
    assert (await tool.execute("web/page.html")).success
    assert script in local_dependencies(page, tmp_path)
