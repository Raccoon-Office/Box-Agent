"""Exercise the local library CLI, provenance, and the path boundaries."""

from base64 import b64decode
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import subprocess
import sys

import pytest


CLI = Path(__file__).resolve().parents[1] / "scripts" / "design_library.py"
NATIVE_ROOT = CLI.parents[1] / "assets" / "native-templates"
NATIVE_ID = "blue-yellow.rules"
PNG = b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAusB9Y"
    "9Zl1EAAAAASUVORK5CYII="
)


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(data, bytes):
        path.write_bytes(data)
    else:
        path.write_text(data if isinstance(data, str) else json.dumps(data), encoding="utf-8")
    return path


def command(*args, fail=None):
    result = subprocess.run([sys.executable, "-X", "utf8", str(CLI), *map(str, args)],
                            capture_output=True, encoding="utf-8", timeout=15)
    if fail:
        assert result.returncode == 2, result.stdout
        assert fail in json.loads(result.stderr)["error"]
        return None
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def make_entry(entry_id, **changes):
    return {
        "id": entry_id, "kind": "reference", "status": "reference_only",
        "title": "工程蓝图", "description": "工程结构示意",
        "roles": ["process"], "scenarios": ["engineering"],
        "image_use": ["diagram"], "density": ["medium"], "tags": ["制图"],
        "preview_quality": "exact_preview", "preview_path": "preview.png",
        "source_path": "reference.md", **changes,
    }


def native_mirror_entry(external):
    manifest = json.loads((NATIVE_ROOT / "manifest.json").read_text(encoding="utf-8"))
    registered = next(row for row in manifest["entries"] if row["id"] == NATIVE_ID)
    write(external / "mirror-layout.xml", (NATIVE_ROOT / registered["source_path"]).read_bytes())
    write(external / "mirror-slots.json", (NATIVE_ROOT / registered["slot_schema_path"]).read_bytes())
    return make_entry(
        "external.native", kind="layout", status="native_template", title="经营汇报",
        roles=["process"], scenarios=["business"], tags=["采购"],
        image_use=["no_external_image"], source_path="mirror-layout.xml", slot_schema_path="mirror-slots.json",
        capability={"recipe":"template","template_id":NATIVE_ID},
    )


@pytest.fixture
def setup(tmp_path):
    shared = tmp_path / "sources"
    legacy = shared / "aipptx"
    pack = legacy / "templates" / "templates" / "blue-table"
    nodisplay = pack.parent / "no-gallery"
    for path in (pack / "htmls/1.html", pack / "htmls/2.html", pack / "user/1.html",
                 nodisplay / "htmls/1.html", nodisplay / "user/1.html"):
        write(path, "<!doctype html><script>throw new Error('never executed')</script>")
    write(pack / "htmls_png/1.png", PNG)
    write(pack / "user/1.png", PNG)
    write(nodisplay / "htmls_png/fallback.png", PNG)
    for home in (pack, nodisplay):
        write(home / "user/index.json", [{"name":"标题页","image":"./1.png","html_content":"./1.html"}])
    write(pack / "tag_gen_results.json", {
        "1": {"page_type":"title","image_num":1,"element_density":"low",
              "layout":{"custom_description":"固定背景图，不需要额外添加图片"}},
        "2": {"page_type":"content","chart_num":1,"available_text_subpoint_range":[2,4],
              "element_density":"medium","layout":{"custom_description":"两版数据对照"}},
    })
    write(pack / "themes/light.css", "/* CSS source, never opened by the tool */")
    write(pack / "themes/themes.json", [{"code":"light","name":"浅色","css":["light.css"]}])
    external = shared / "external"
    write(external / "preview.png", PNG)
    write(external / "reference.md", "registered source")
    write(tmp_path / "legacy.json", {"families": {"blue-table": {"title":"蓝格图纪", "scenarios":["engineering"]}}})
    manifest = write(tmp_path / "external.json", {"entries": [
        make_entry("external.engineering", description="工程</script><script>injected()</script>"),
        native_mirror_entry(external),
    ]})
    config = write(tmp_path / "sources.json", {"schema_version":1,"sources":[
        {"id":"aipptx","name":"用户模板","version":"old","license":"工作区内使用",
         "root":"sources/aipptx","adapter":"aipptx","manifest":"legacy.json"},
        {"id":"external","name":"开源预览","version":"v1","license":"MIT",
         "root":"sources/external","manifest":"external.json",
         "source_url":"https://someone:secret@example.org/sample?token=hidden#private"},
    ]})
    return {
        "config":config,"index":tmp_path / "catalog/index.json","gallery":tmp_path / "catalog/index.html",
        "external":external,"manifest":manifest,"pack":pack,"deck":tmp_path / "deck",
    }


def build(setup):
    return command("build","--sources",setup["config"],"--output",setup["index"],"--gallery",setup["gallery"])


def entry(setup, entry_id):
    return command("detail","--index",setup["index"],"--id",entry_id)["entry"]


def test_legacy_preview_namespaces_and_advisory_hints(setup):
    result = build(setup)
    assert result["by_kind"] == {"family":2,"layout":6,"theme":1,"reference":1}
    first = entry(setup,"aipptx.blue-table.page.1")
    insert = entry(setup,"aipptx.blue-table.user.1")
    assert first["preview_quality"] == insert["preview_quality"] == "exact_preview"
    assert first["preview_path"].endswith("htmls_png/1.png")
    assert insert["preview_path"].endswith("user/1.png")
    assert first["image_use"] == ["no_external_image","fixed_art"]
    second = entry(setup,"aipptx.blue-table.page.2")
    assert second["preview_quality"] == "family_preview"
    assert second["roles"] == ["body","data","comparison"]
    assert second["hints"]["source"] == "legacy_advisory"
    assert second["hints"]["available_text_subpoint_range"] == [2,4]
    assert entry(setup,"aipptx.blue-table.theme.light")["preview_quality"] == "family_preview"
    for entry_id in ("aipptx.no-gallery","aipptx.no-gallery.page.1","aipptx.no-gallery.user.1"):
        missing = entry(setup, entry_id)
        assert missing["preview_quality"] == "none" and not missing["preview_file"]


def test_search_ranks_fit_then_preserves_family_diversity_and_native_capability(setup,monkeypatch):
    build(setup)
    monkeypatch.setenv("BOX_AGENT_PPT_DESIGN_LIBRARY",str(setup["index"]))
    matches = command("query","--brief","工程流程图","--role","关系")["matches"]
    assert matches[0]["id"] == "external.engineering"
    assert any("engineering" in reason for reason in matches[0]["match_reasons"])
    native = command("query","--brief","经营复盘","--status","native_template")["matches"]
    assert native[0]["id"] == "external.native"
    assert native[0]["capability"]["template_id"] == NATIVE_ID
    broad = command("query","--source","aipptx","--brief","蓝格图纪","--limit",10)["matches"]
    assert broad[0]["id"] == "aipptx.blue-table"
    assert len({row.get("family_id",row["id"]) for row in broad}) == len(broad) == 2
    family = command("query","--family","aipptx.blue-table","--kind","layout","--limit",10)["matches"]
    assert {row["id"].split("blue-table.")[1] for row in family} == {"page.1","page.2","user.1"}
    ungrouped = command("query","--source","aipptx","--brief","蓝格图纪","--all-layouts","--limit",10)["matches"]
    assert len({row["id"] for row in ungrouped}) == len(ungrouped) == 8


def test_materialize_only_selected_preview_and_gallery_neutralizes_metadata(setup):
    build(setup)
    index_text = setup["index"].read_text(encoding="utf-8")
    assert "https://example.org/sample" in index_text
    assert all(key not in index_text for key in ("someone","secret","token=hidden","private"))
    html = setup["gallery"].read_text(encoding="utf-8")
    assert "</script><script>injected()" not in html
    match = re.search(r'<script id="library-data" type="application/json">(.*?)</script>',html)
    payload = json.loads(match[1])
    assert any("injected()" in row["description"] for row in payload["entries"])
    setup["deck"].mkdir()
    result = command("materialize","--index",setup["index"],"--id","external.engineering",
                     "--deck",setup["deck"])
    output = Path(result["record_file"]).parent
    assert output.relative_to(setup["deck"]).as_posix().startswith("assets/design-ref/")
    assert len(output.name) == 12
    assert sorted(p.name for p in output.iterdir()) == ["preview.png","reference.json","reference.md"]
    assert Path(result["preview_file"]).read_bytes() == PNG
    assert Path(result["source_file"]).is_relative_to(setup["external"])
    assert json.loads(Path(result["record_file"]).read_text(encoding="utf-8"))["id"] == "external.engineering"
    assert result["preview_sha256"] == sha256(PNG).hexdigest()
    assert result["source_file_sha256"] == sha256(b"registered source").hexdigest()


@pytest.mark.parametrize("path",["../outside.png",r"C:\preview.png","preview.png:private","//host/share.png"])
def test_registration_paths_cannot_escape_source_root(setup,path):
    write(setup["manifest"],{"entries":[make_entry("external.escape",preview_path=path)]})
    command("build","--sources",setup["config"],"--output",setup["index"],fail="源根目录")
    assert not setup["index"].exists()


def test_symlink_escape_and_changed_registration_are_rejected(setup,tmp_path):
    build(setup)
    outside = write(tmp_path / "outside.png",PNG)
    link = setup["external"] / "preview.png"
    link.unlink()
    try:
        link.symlink_to(outside)
    except OSError:
        pytest.skip("symlinks unavailable on this host")
    setup["deck"].mkdir()
    command("materialize","--index",setup["index"],"--id","external.engineering",
            "--deck",setup["deck"],fail="越过源根目录")
    assert not (setup["deck"] / "assets").exists()
    with setup["config"].open("a",encoding="utf-8") as out:
        out.write("\n")
    command("detail","--index",setup["index"],"--id","external.engineering",fail="来源登记已变化")


def test_materialize_will_not_follow_a_deck_asset_link(setup,tmp_path):
    build(setup)
    outside = tmp_path / "other-deck"
    outside.mkdir()
    setup["deck"].mkdir()
    try:
        (setup["deck"] / "assets").symlink_to(outside,target_is_directory=True)
    except OSError:
        pytest.skip("symlinks unavailable on this host")
    command("materialize","--index",setup["index"],"--id","external.engineering",
            "--deck",setup["deck"],fail="任务内参考路径包含跳转")
    assert not list(outside.iterdir())


@pytest.mark.skipif(os.name != "nt",reason="Windows path boundary")
def test_materialize_writes_through_windows_legacy_path_limit(setup,tmp_path):
    build(setup)
    prefix_length = 236 - len(str(tmp_path)) - 1
    if prefix_length < 12:
        pytest.skip("test root is already long")
    deck = tmp_path / ("x" * prefix_length)
    deck.mkdir()
    result = command("materialize","--index",setup["index"],"--id","external.engineering","--deck",deck)
    record = result["record_file"]
    assert len(record) > 260
    assert Path("\\\\?\\" + record).is_file()

def test_creative_guidance_survives_materialization_as_inert_text(setup):
    script = "</script><script>window.creativeExecuted = true</script>"
    guidance = {
        "principles": ["留出主图的气口", "文字含有四个反引号：````"],
        "adaptation": "用任务数据重做对照。<img src=x onerror='window.creativeExecuted=true'>" + script,
        "fit": "适合有多个对照维度的复盘",
        "example_direction": "**条带关系**与 [原始示例](https://example.org)",
    }
    write(setup["manifest"], {"entries": [make_entry(
        "external.guided", hints={"creative_guidance":guidance,"source":"original"},
    )]})
    build(setup)
    setup["deck"].mkdir()
    result = command("materialize","--index",setup["index"],"--id","external.guided",
                     "--deck",setup["deck"])
    stored = json.loads(Path(result["record_file"]).read_text(encoding="utf-8"))
    assert stored["hints"] == {"creative_guidance":guidance,"source":"original"}
    assert stored["preview_sha256"] == sha256(PNG).hexdigest()
    assert stored["source_file_sha256"] == sha256(b"registered source").hexdigest()
    brief = Path(result["brief_file"]).read_text(encoding="utf-8")
    assert "## 原始参考" in brief and "[打开参考预览](preview.png)" in brief
    match = re.search(r"## 创意演绎提示\n\n(`{5,})text\n(.*?)\n\1\n",brief,re.DOTALL)
    assert match is not None
    for text in [*guidance["principles"], guidance["adaptation"], guidance["fit"], guidance["example_direction"]]:
        assert text in match[2]
    html = setup["gallery"].read_text(encoding="utf-8")
    assert script not in html
    assert '<img src=x onerror=' not in html
    payload = json.loads(re.search(r'<script id="library-data" type="application/json">(.*?)</script>',html)[1])
    assert next(row for row in payload["entries"] if row["id"]=="external.guided")["adaptation"] == guidance["adaptation"]
    assert 'text("p",row.adaptation,"adaptation")' in html

    family = command("materialize","--index",setup["index"],"--id","aipptx.blue-table",
                     "--deck",setup["deck"])
    assert family["source_file_sha256"] is None
    assert family["preview_sha256"] == sha256(PNG).hexdigest()


@pytest.mark.parametrize("guidance",[
    {"principles":"一期"},
    {"adaptation":"长" * 601},
    {"fit":True},
    {"command":"should never be registered"},
])
def test_creative_guidance_rejects_invalid_shape_or_length(setup,guidance):
    write(setup["manifest"], {"entries":[make_entry("external.invalid",hints={"creative_guidance":guidance})]})
    command("build","--sources",setup["config"],"--output",setup["index"],fail="creative_guidance")
    assert not setup["index"].exists()


def test_native_layout_mirror_works_and_family_is_not_callable(setup):
    mirror = native_mirror_entry(setup["external"])
    group = make_entry("external.family",kind="family",status="native_template",source_path=".")
    mirror["family_id"] = group["id"]
    write(setup["manifest"],{"entries":[group,mirror]})
    result = build(setup)
    assert result["by_status"]["native_template"] == 2
    assert result["callable_native_templates"] == 1
    family = entry(setup,group["id"])
    assert "capability" not in family
    setup["deck"].mkdir()
    layout = command("materialize","--index",setup["index"],"--id",mirror["id"],"--deck",setup["deck"])
    assert layout["capability"]["template_id"] == NATIVE_ID
    assert layout["source_file_sha256"] == sha256((setup["external"] / "mirror-layout.xml").read_bytes()).hexdigest()


@pytest.mark.parametrize("invalid,error",[
    ("id","执行 ID 未登记"),
    ("xml","登记XML与执行器"),
    ("slots","登记槽位与执行器"),
    ("family","没有已验证的可执行布局"),
])
def test_invalid_native_template_declarations_fail_build(setup,invalid,error):
    mirror = native_mirror_entry(setup["external"])
    if invalid == "id":
        mirror["capability"]["template_id"] = "external.nonexistent"
    elif invalid == "xml":
        write(setup["external"] / "mirror-layout.xml",b"<slide/>")
    elif invalid == "slots":
        schema = setup["external"] / "mirror-slots.json"
        write(schema,schema.read_bytes() + b"\n")
    else:
        mirror = make_entry("external.family",kind="family",status="native_template",source_path=".")
    write(setup["manifest"],{"entries":[mirror]})
    command("build","--sources",setup["config"],"--output",setup["index"],fail=error)
    assert not setup["index"].exists()


def test_existing_index_cannot_report_a_changed_native_source_as_callable(setup):
    build(setup)
    write(setup["external"] / "mirror-layout.xml",b"<slide/>")
    command("query","--index",setup["index"],"--status","native_template",fail="登记XML与执行器")
    references = command("query","--index",setup["index"],"--status","reference_only")["matches"]
    assert any(row["id"] == "external.engineering" for row in references)
    setup["deck"].mkdir()
    command("materialize","--index",setup["index"],"--id","external.native",
            "--deck",setup["deck"],fail="登记XML与执行器")
    assert not (setup["deck"] / "assets").exists()


def test_index_locations_follow_explicit_environment_and_profile_priority(setup,tmp_path,monkeypatch):
    build(setup)
    profile = tmp_path / "profile"
    monkeypatch.setenv("BOX_AGENT_HOME", str(profile))
    monkeypatch.setenv("BOX_AGENT_PPT_DESIGN_LIBRARY", str(tmp_path / "missing-environment.json"))
    pointer = profile / "config" / "ppt-design-library.json"
    write(pointer, "invalid JSON")
    entry_id = "external.engineering"

    assert command("detail","--index",setup["index"],"--id",entry_id)["entry"]["id"] == entry_id
    command("detail","--id",entry_id,fail="由 BOX_AGENT_PPT_DESIGN_LIBRARY 指定")
    monkeypatch.setenv("BOX_AGENT_PPT_DESIGN_LIBRARY",str(setup["index"]))
    assert command("detail","--id",entry_id)["entry"]["id"] == entry_id

    monkeypatch.delenv("BOX_AGENT_PPT_DESIGN_LIBRARY")
    write(profile / "config" / "config.yaml", "invalid main config, unrelated to this CLI")
    write(profile / "config" / "auth.json", "invalid auth config, unrelated to this CLI")
    for path in (os.path.relpath(setup["index"],pointer.parent), str(setup["index"])):
        write(pointer, {"schema_version":1,"index":path})
        assert command("detail","--id",entry_id)["entry"]["id"] == entry_id


@pytest.mark.parametrize("payload,error",[
    ("invalid JSON","无法读取 JSON ppt-design-library.json"),
    ({"schema_version":2,"index":"index.json"},"schema_version 必须为 1"),
    ({"schema_version":True,"index":"index.json"},"schema_version 必须为 1"),
    ({"schema_version":1,"index":"   "},"必须指定非空的 index 路径"),
    ({"schema_version":1,"index":"not-there.json"},"设计库索引文件不存在或不可用"),
    ({"schema_version":1,"index":"."},"设计库索引文件不存在或不可用"),
])
def test_bad_profile_index_config_is_rejected(tmp_path,monkeypatch,payload,error):
    profile = tmp_path / "profile"
    monkeypatch.setenv("BOX_AGENT_HOME",str(profile))
    monkeypatch.delenv("BOX_AGENT_PPT_DESIGN_LIBRARY",raising=False)
    write(profile / "config" / "ppt-design-library.json",payload)
    command("query","--brief","掩盖失败的无关标题",fail=error)


def test_unconfigured_profile_requires_a_library_pointer(tmp_path,monkeypatch):
    profile = tmp_path / "profile"
    monkeypatch.setenv("BOX_AGENT_HOME",str(profile))
    monkeypatch.delenv("BOX_AGENT_PPT_DESIGN_LIBRARY",raising=False)
    command("query","--brief","工程图表",fail="设计库未配置")
    assert not profile.exists()
