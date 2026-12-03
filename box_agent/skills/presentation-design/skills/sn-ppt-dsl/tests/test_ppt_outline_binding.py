import importlib.util
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest


SCRIPTS = (
    Path(__file__).resolve().parents[6]
    / "box_agent/skills/presentation-design/skills/sn-ppt-dsl/scripts"
)


def load_module(monkeypatch, name):
    monkeypatch.syspath_prepend(str(SCRIPTS))
    spec = importlib.util.spec_from_file_location(f"test_ppt_{name}", SCRIPTS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def write_outline(deck, conclusion):
    (deck / "outline.md").write_text(f"# 汇报\n\n## 第 1 页\n\n{conclusion}\n", encoding="utf-8")


def page(text, *, title_marker=False):
    marker = ' id="slide-01-page-title"' if title_marker else ""
    return (
        '<slide xmlns="https://www.larkoffice.com/sml/2.0"><data>'
        f'<shape{marker} type="text" topLeftX="48" topLeftY="44" width="864" height="60">'
        '<content fontFamily="Noto Sans CJK SC" fontSize="32" color="rgb(28,42,48)">'
        f'<p>{text}</p></content></shape></data></slide>'
    ).encode("utf-8")


def approve(binding, deck):
    inputs = binding.inspect_inputs(deck)
    return binding.freeze_outline(deck, inputs["outline_sha256"], inputs["contract_sha256"],
                                  inputs["binding_revision"])


def run_cli(script, *args):
    result = subprocess.run([sys.executable, str(SCRIPTS / f"{script}.py"), *map(str, args)],
                            capture_output=True, encoding="utf-8", timeout=60,
                            env={**os.environ, "PYTHONIOENCODING": "utf-8"})
    assert result.returncode == 0, result.stderr or result.stdout
    return json.loads(result.stdout)


def test_compact_title_preflight_and_freeze_report_all_overlong_pages(tmp_path, monkeypatch):
    mod = load_module(monkeypatch, "outline_binding")
    (tmp_path / "task_pack.json").write_text(
        '{"task_contract": {"title_policy": "compact-v1"}}', encoding="utf-8",
    )
    (tmp_path / "outline.md").write_text(
        "# 汇报\n\n"
        "## 第 1 页：" + "长" * 19 + "\n"
        "## 第 2 页 " + "界" * 18 + "\n"
        "## 第 3 页: " + "字" * 20 + "\n",
        encoding="utf-8",
    )
    commands = [
        [sys.executable, str(SCRIPTS / "dsl.py"), "outline-hash", str(tmp_path)],
        [sys.executable, str(SCRIPTS / "dsl.py"), "freeze-outline", str(tmp_path),
         "--outline-sha256", "a" * 64, "--contract-sha256", "b" * 64],
    ]
    for command in commands:
        result = subprocess.run(command, capture_output=True, encoding="utf-8",
                                env={**os.environ, "PYTHONIOENCODING": "utf-8"}, timeout=60)
        assert result.returncode == 1
        error = json.loads(result.stderr)["error"]
        assert "第 1 页标题 19" in error and "第 3 页标题 20" in error
        assert "第 2 页" not in error and "完整主张" in error
    assert mod.read_binding(tmp_path) is None


def test_locked_long_title_requires_full_original_and_allows_natural_paragraphs(tmp_path, monkeypatch):
    mod = load_module(monkeypatch, "outline_binding")
    title = "《青屿装配中心2026年度生产计划与承诺管理办法（审议稿）》"
    contract = {"title_policy": "compact-v1",
                "locked_title_sha256": {"1": sha256(title.encode("utf-8")).hexdigest()}}
    (tmp_path / "task_pack.json").write_text(json.dumps({"task_contract": contract}), encoding="utf-8")
    outline = tmp_path / "outline.md"
    outline.write_text(f"# 汇报\n\n## 第 1 页：{title}\n", encoding="utf-8")
    active = approve(mod, tmp_path)
    split = title.replace("年度生产", "年度</p><p>生产")
    assert mod.bind_pages(tmp_path, active["revision"], {1: page(split, title_marker=True)})["pages"] == [1]
    outline.write_text("# 汇报\n\n## 第 1 页：年度生产计划\n", encoding="utf-8")
    with pytest.raises(ValueError, match="锁定原题不符"):
        mod.inspect_inputs(tmp_path)
    assert mod.read_binding(tmp_path)["revision"] == active["revision"]


@pytest.mark.parametrize("source, expected", [
    (page("需求预测"), "id='slide-01-page-title'"),
    (page("需求预测", title_marker=True).replace(b"slide-01-page-title", b"page-title"),
     "id='slide-01-page-title'"),
    (page("需求预测", title_marker=True).replace(b"slide-01-page-title", b"slide-02-page-title"),
     "id='slide-01-page-title'"),
    (page("需求预测已核准执行", title_marker=True), "与批准大纲不符"),
])
def test_compact_free_page_requires_matching_native_heading(tmp_path, monkeypatch, source, expected):
    mod = load_module(monkeypatch, "outline_binding")
    (tmp_path / "task_pack.json").write_text(
        '{"task_contract": {"title_policy": "compact-v1"}}', encoding="utf-8",
    )
    (tmp_path / "outline.md").write_text("# 汇报\n\n## 第 1 页 需求预测\n", encoding="utf-8")
    active = approve(mod, tmp_path)
    with pytest.raises(ValueError, match=expected):
        mod.bind_pages(tmp_path, active["revision"], {1: source})
    assert not (tmp_path / "slides" / "slide_01.xml").exists()
    title_container = page("需求预测", title_marker=True).replace(b'type="text"', b'type="rect"')
    accepted = mod.bind_pages(tmp_path, active["revision"], {1: title_container})
    assert accepted["pages"] == [1]


def test_approved_outline_change_does_not_rebind_existing_pages(tmp_path, monkeypatch):
    mod = load_module(monkeypatch, "outline_binding")
    write_outline(tmp_path, "渠道增长")
    original = approve(mod, tmp_path)
    old_page = page("渠道增长")
    mod.bind_pages(tmp_path, original["revision"], {1: old_page})
    source = tmp_path / "slides/slide_01.xml"
    assert mod.validate_bound_pages(tmp_path, {source: old_page}, complete=True)["revision"] == original["revision"]

    write_outline(tmp_path, "渠道收缩")
    with pytest.raises(ValueError, match="过期"):
        mod.validate_bound_pages(tmp_path, {source: old_page}, complete=True)
    changed = approve(mod, tmp_path)
    assert changed["revision"] != original["revision"]
    with pytest.raises(ValueError, match="不符"):
        mod.validate_bound_pages(tmp_path, {source: old_page}, complete=True)
    with pytest.raises(ValueError, match="过期"):
        mod.bind_pages(tmp_path, original["revision"], {1: page("较晚返回的旧结论")})
    assert source.read_bytes() == old_page
    new_page = page("渠道收缩")
    mod.bind_pages(tmp_path, changed["revision"], {1: new_page})
    assert source.read_bytes() == new_page
    assert mod.validate_bound_pages(tmp_path, {source: new_page}, complete=True)["revision"] == changed["revision"]


def test_freeze_checks_seen_contract_and_ignores_runtime_stage_updates(tmp_path, monkeypatch):
    mod = load_module(monkeypatch, "outline_binding")
    write_outline(tmp_path, "渠道增长")
    pack_path = tmp_path / "task_pack.json"
    pack = {"params": {"audience": "经营团队"}, "choices": {"output": "legacy"}}
    pack_path.write_text(json.dumps(pack), encoding="utf-8")
    before = mod.inspect_inputs(tmp_path)
    pack["params"]["audience"] = "高管"
    pack_path.write_text(json.dumps(pack), encoding="utf-8")
    with pytest.raises(ValueError, match="已确认指纹不符"):
        mod.freeze_outline(tmp_path, before["outline_sha256"], before["contract_sha256"])
    assert mod.read_binding(tmp_path) is None

    active = approve(mod, tmp_path)
    pack["choices"]["output"] = "xml_pptx"
    pack["state"] = {"status": "rendered"}
    pack_path.write_text(json.dumps(pack), encoding="utf-8")
    assert approve(mod, tmp_path)["revision"] == active["revision"]
    pack["params"]["audience"] = "董事会"
    pack_path.write_text(json.dumps(pack), encoding="utf-8")
    with pytest.raises(ValueError, match="过期"):
        mod.bind_pages(tmp_path, active["revision"], {1: page("渠道增长")})


def test_unchanged_page_can_be_explicitly_submitted_under_a_new_revision(tmp_path, monkeypatch):
    mod = load_module(monkeypatch, "outline_binding")
    write_outline(tmp_path, "原结论")
    original = approve(mod, tmp_path)
    unchanged = page("相同的标题或背景页")
    mod.bind_pages(tmp_path, original["revision"], {1: unchanged})
    write_outline(tmp_path, "审查后仍可复用的标题或背景页")
    new = approve(mod, tmp_path)
    path = tmp_path / "slides/slide_01.xml"
    with pytest.raises(ValueError, match="提交记录不符"):
        mod.validate_bound_pages(tmp_path, {path: unchanged}, complete=True)
    mod.bind_pages(tmp_path, new["revision"], {1: unchanged})
    assert mod.validate_bound_pages(tmp_path, {path: unchanged}, complete=True)["revision"] == new["revision"]


def test_directory_check_keeps_legacy_projects_but_rejects_changed_approved_content(tmp_path, monkeypatch):
    mod = load_module(monkeypatch, "dsl")
    write_outline(tmp_path, "原结论")
    (tmp_path / "slides").mkdir()
    original = page("原结论")
    source = tmp_path / "slides/slide_01.xml"
    source.write_bytes(original)
    report_path = tmp_path / "qa/check.json"
    legacy, _ = mod.check_source(tmp_path, report_path)
    assert "outline_binding" not in legacy
    assert mod.outline_binding.read_binding(tmp_path) is None

    active = approve(mod.outline_binding, tmp_path)
    mod.outline_binding.bind_pages(tmp_path, active["revision"], {1: original})
    checked, _ = mod.check_source(tmp_path, report_path)
    assert checked["outline_binding"]["outline_sha256"] == active["outline_sha256"]
    assert checked["source_sha256"] != legacy["source_sha256"]
    write_outline(tmp_path, "同页数的相反结论")
    with pytest.raises(ValueError, match="过期"):
        mod.check_source(tmp_path, report_path)
    with pytest.raises(ValueError, match="过期"):
        mod.check_source(tmp_path, report_path, selected_page=source)
    with pytest.raises(ValueError, match="过期"):
        mod.check_source(source, report_path)


def test_publication_rejects_a_page_replaced_during_render(tmp_path, monkeypatch):
    mod = load_module(monkeypatch, "dsl")
    write_outline(tmp_path, "批准的结论")
    active = approve(mod.outline_binding, tmp_path)
    mod.outline_binding.bind_pages(tmp_path, active["revision"], {1: page("第一稿")})
    captured = {}
    checked, _ = mod.check_source(tmp_path, tmp_path / "qa/check.json", captured)
    mod.outline_binding.bind_pages(tmp_path, active["revision"], {1: page("重做后的稿件")})
    with pytest.raises(ValueError, match="提交记录不符"):
        mod.verify_publication_inputs(tmp_path, tmp_path, checked, captured)


def test_recipe_validation_precedes_mutation_and_failed_metadata_leaves_page_unapproved(tmp_path, monkeypatch):
    mod = load_module(monkeypatch, "outline_binding")
    write_outline(tmp_path, "批准的结论")
    active = approve(mod, tmp_path)
    revision = active["revision"]
    original = page("第一稿")
    changed = page("更新的配方页")
    mod.bind_pages(tmp_path, revision, {1: original})
    source = tmp_path / "slides/slide_01.xml"

    def fail():
        raise OSError("simulated metadata conflict")

    with pytest.raises(OSError, match="metadata conflict"):
        mod.bind_pages(tmp_path, revision, {1: changed}, validate_write=fail)
    assert source.read_bytes() == original

    with pytest.raises(OSError, match="metadata conflict"):
        mod.bind_pages(tmp_path, revision, {1: changed}, write_metadata=fail)
    with pytest.raises(ValueError, match="提交记录不符"):
        mod.validate_bound_pages(tmp_path, {source: source.read_bytes()}, complete=True)
    mod.bind_pages(tmp_path, revision, {1: changed})
    assert mod.validate_bound_pages(tmp_path, {source: changed}, complete=True)


def test_cli_rejects_late_page_for_a_previously_approved_revision(tmp_path):
    def call(command, *arguments):
        return subprocess.run([sys.executable, str(SCRIPTS / "dsl.py"), command, str(tmp_path), *arguments],
                              capture_output=True, encoding="utf-8", env={**os.environ, "PYTHONIOENCODING": "utf-8"})

    def freeze(seen):
        previous = ["--binding-revision", seen["binding_revision"]] if seen["binding_revision"] else []
        actual = call("freeze-outline", "--outline-sha256", seen["outline_sha256"],
                      "--contract-sha256", seen["contract_sha256"], *previous)
        assert actual.returncode == 0, actual.stderr
        return json.loads(actual.stdout)["revision"]

    def send(candidate, revision):
        return call("bind-page", "--pages", "1", "--page-source", str(candidate), "--binding-revision", revision)

    write_outline(tmp_path, "已确认的第一版")
    old_revision = freeze(json.loads(call("outline-hash").stdout))
    source = tmp_path / "staged.xml"
    source.write_bytes(page("已确认的第一版"))
    assert send(source, old_revision).returncode == 0
    published = tmp_path / "slides/slide_01.xml"
    write_outline(tmp_path, "同页数的新版")
    new_revision = freeze(json.loads(call("outline-hash").stdout))
    source.write_bytes(page("旧修订的迟到结果"))
    rejected = send(source, old_revision)
    assert rejected.returncode == 1
    assert "过期" in json.loads(rejected.stderr)["error"]
    assert published.read_bytes() == page("已确认的第一版")
    source.write_bytes(page("新版结果"))
    assert send(source, new_revision).returncode == 0
    assert published.read_bytes() == page("新版结果")


def test_renderer_reads_its_utf8_json_independently_of_the_windows_locale(monkeypatch):
    mod = load_module(monkeypatch, "dsl")
    monkeypatch.setattr(mod, "find_node", lambda: "node")

    def renderer(command, *, encoding, capture_output, timeout, env):
        assert encoding == "utf-8"
        return subprocess.CompletedProcess(command, 0, '{"texts":["中文正文"]}', "")

    monkeypatch.setattr(mod.subprocess, "run", renderer)
    assert mod.run_renderer({}, None) == {"texts": ["中文正文"]}


def test_archive_closes_temporary_page_file_before_atomic_replace(tmp_path, monkeypatch):
    mod = load_module(monkeypatch, "repair")
    opened = {}
    actual_temp = mod.NamedTemporaryFile
    actual_replace = Path.replace

    def track_temp(*args, **kwargs):
        stream = actual_temp(*args, **kwargs)
        opened[Path(stream.name)] = stream
        return stream

    def require_closed(source, destination):
        if source in opened:
            # Windows cannot rename the original open NamedTemporaryFile.
            assert opened[source].closed
        return actual_replace(source, destination)

    monkeypatch.setattr(mod, "NamedTemporaryFile", track_temp)
    monkeypatch.setattr(Path, "replace", require_closed)
    pptx = tmp_path / "presentation.pptx"
    pptx.write_bytes(b"exported fixture")
    digest = mod.file_hash(pptx)
    xml = page("可回读的原页")
    mod.archive_sources(pptx, tmp_path, digest, {tmp_path / "slides/slide_01.xml": xml})
    archived = mod.built_sources(pptx, [1])["pages"][1]
    assert Path(archived).read_bytes() == xml
    assert all(not path.exists() for path in opened)


@pytest.mark.skipif(os.name != "nt", reason="requires real Windows path-length behavior")
@pytest.mark.parametrize("archive_path_length", [265, 286])
def test_archive_sources_round_trips_long_windows_paths(tmp_path, monkeypatch, archive_path_length):
    mod = load_module(monkeypatch, "repair")
    xml = page("长路径归档")
    key = sha256(xml).hexdigest()
    relative = Path("qa/built-sources/objects") / (key + ".xml")
    padding = archive_path_length - len(str(tmp_path / relative)) - 1
    deck = tmp_path / ("d" * padding)
    deck.mkdir()
    pptx = deck / "presentation.pptx"
    pptx.write_bytes(b"exported fixture")
    digest = mod.file_hash(pptx)
    source = deck / "slides/slide_01.xml"
    logical = deck / relative
    assert len(str(logical)) == archive_path_length
    instance = Path("\\\\?\\" + str(logical))
    manifest = instance.parent.parent / (digest + ".json")

    def reject_rewrite(*args, **kwargs):
        pytest.fail("a verified existing archive object should be reused")

    try:
        expected = {"pptx_sha256": digest, "sources": {"slides/slide_01.xml": key}}
        assert mod.archive_sources(pptx, deck, digest, {source: xml}) == (expected["sources"], None)
        assert json.loads(manifest.read_text(encoding="utf-8")) == expected
        assert mod.built_sources(pptx, [1, 2]) == {
            "pptx_sha256": digest, "pages": {1: str(logical)}, "unavailable_pages": [2],
        }
        excerpt = run_cli("dsl", "page-source", pptx, "--pages", 1)
        assert excerpt["pages"] == {"1": str(logical)}
        assert excerpt["visible_text_excerpt"] == {"1": "长路径归档"}
        assert instance.read_bytes() == xml

        with monkeypatch.context() as unchanged:
            unchanged.setattr(mod, "NamedTemporaryFile", reject_rewrite)
            mod.archive_sources(pptx, deck, digest, {source: xml})

        instance.write_bytes(b"corrupt object")
        assert mod.built_sources(pptx, [1])["unavailable_pages"] == [1]
        mod.archive_sources(pptx, deck, digest, {source: xml})
        assert mod.built_sources(pptx, [1])["pages"] == {1: str(logical)}
        assert instance.read_bytes() == xml
    finally:
        instance.unlink(missing_ok=True)
        manifest.unlink(missing_ok=True)


def test_built_sources_reads_legacy_archive_format(tmp_path, monkeypatch):
    mod = load_module(monkeypatch, "repair")
    pptx = tmp_path / "presentation.pptx"
    pptx.write_bytes(b"legacy exported fixture")
    digest = sha256(pptx.read_bytes()).hexdigest()
    xml = page("原有短路径归档")
    key = sha256(xml).hexdigest()
    root = tmp_path / "qa/built-sources"
    old = root / "objects" / (key + ".xml")
    old.parent.mkdir(parents=True)
    old.write_bytes(xml)
    (root / (digest + ".json")).write_text(
        json.dumps({"pptx_sha256": digest, "sources": {"slides/slide_01.xml": key}}), encoding="utf-8",
    )

    assert mod.built_sources(pptx, [1]) == {
        "pptx_sha256": digest, "pages": {1: str(old)}, "unavailable_pages": [],
    }
    assert Path(mod.built_sources(pptx)["pages"][1]).read_bytes() == xml


def test_verify_preserves_the_old_visual_pass_but_detects_current_source_drift(tmp_path, monkeypatch):
    from PIL import Image

    binding = load_module(monkeypatch, "outline_binding")
    review = load_module(monkeypatch, "review")
    outline = tmp_path / "outline.md"
    pack = tmp_path / "task_pack.json"
    pack.write_text('{"params":{"audience":"team"}}', encoding="utf-8")
    write_outline(tmp_path, "批准的结论")
    active = approve(binding, tmp_path)
    binding.bind_pages(tmp_path, active["revision"], {1: page("批准的结论")})
    run_cli("dsl", "build", tmp_path)
    pptx = tmp_path / "presentation.pptx"
    preview = tmp_path / "preview"
    preview.mkdir()
    with Image.new("RGB", (32, 18), "white") as image:
        image.save(preview / "slide_01.png")
        image.save(preview / "contact-sheet.png")
    review.make_review_images(pptx, preview, {"ok": True, "pages": [{"risk_fragments": []}]}, [])
    run_cli("dsl", "review", pptx, "--output", preview, "--pages", 1, "--status", "pass",
            "--finding", "Synthetic evidence for review state only", "--evidence-image", "slide_01.png")

    baseline = run_cli("dsl", "verify", pptx)
    assert baseline["visual_review"] == "passed"
    assert baseline["current_source"] == {"status": "current", "changes": []}
    outline_bytes = outline.read_bytes()
    pack_bytes = pack.read_bytes()

    write_outline(tmp_path, "同页数的相反结论")
    stale = run_cli("dsl", "verify", pptx)
    assert stale["visual_review"] == "passed"
    assert stale["current_source"] == {"status": "stale", "changes": ["outline"]}
    assert not stale.get("unbuilt_pages")

    changed = approve(binding, tmp_path)
    assert changed["revision"] != active["revision"]
    stale = run_cli("dsl", "verify", pptx)
    assert stale["visual_review"] == "passed"
    assert {"outline", "binding_revision", "page_receipts"} <= set(stale["current_source"]["changes"])
    assert stale["current_source"]["status"] == "stale"

    outline.write_bytes(outline_bytes)
    pack_data = json.loads(pack_bytes)
    pack_data["params"]["audience"] = "executives"
    pack.write_text(json.dumps(pack_data), encoding="utf-8")
    stale = run_cli("dsl", "verify", pptx)
    assert stale["visual_review"] == "passed"
    assert "task_contract" in stale["current_source"]["changes"]

    (tmp_path / "qa/build.json").unlink()
    unknown = run_cli("dsl", "verify", pptx)
    assert unknown["visual_review"] == "passed"
    assert unknown["current_source"] == {"status": "unverified", "changes": ["build_proof"]}


def test_verify_detects_recipe_author_drift_before_it_changes_the_slide(tmp_path):
    content = tmp_path / "content.json"
    author = {"version": 1, "theme": "paper-teal", "pages": [{
        "page": 1, "id": "quarter-cover", "recipe": "cover", "title": "季度业务复盘", "notes": "第一稿讲稿。",
    }]}
    content.write_text(json.dumps(author, ensure_ascii=False), encoding="utf-8")
    run_cli("recipes", "expand", tmp_path, "--input", content)
    run_cli("dsl", "build", tmp_path)
    pptx = tmp_path / "presentation.pptx"
    live = run_cli("dsl", "verify", pptx)
    assert live["current_source"] == {"status": "current", "changes": []}
    author["pages"][0]["notes"] = "未展开的讲稿修订。"
    content.write_text(json.dumps(author, ensure_ascii=False), encoding="utf-8")
    stale = run_cli("dsl", "verify", pptx)
    assert stale["current_source"] == {"status": "stale", "changes": ["recipe"]}
    assert not stale.get("unbuilt_pages")


@pytest.mark.parametrize("managed_by", ["binding", "recipe"])
def test_managed_directory_build_keeps_receipts_beside_the_output(tmp_path, monkeypatch, managed_by):
    deck = tmp_path / "deck"
    deck.mkdir()
    if managed_by == "binding":
        binding = load_module(monkeypatch, "outline_binding")
        write_outline(deck, "批准的结论")
        active = approve(binding, deck)
        binding.bind_pages(deck, active["revision"], {1: page("批准的结论")})
    else:
        content = deck / "content.json"
        author = {"version": 1, "theme": "paper-teal", "pages": [{
            "page": 1, "id": "quarter-cover", "recipe": "cover", "title": "季度业务复盘",
            "notes": "概述季度业务复盘的目标。",
        }]}
        content.write_text(json.dumps(author, ensure_ascii=False), encoding="utf-8")
        run_cli("recipes", "expand", deck, "--input", content)

    inside = deck / "custom-report.pptx"
    run_cli("dsl", "build", deck, "--output", inside)
    assert run_cli("dsl", "verify", inside)["current_source"]["status"] == "current"
    inside_before = inside.read_bytes()
    outside = tmp_path / "export/report.pptx"
    outside.parent.mkdir()
    prior = b"previous deliverable"
    outside.write_bytes(prior)
    result = subprocess.run(
        [sys.executable, str(SCRIPTS / "dsl.py"), "build", str(deck), "--output", str(outside)],
        capture_output=True, encoding="utf-8", timeout=60,
        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
    )
    assert result.returncode == 1
    assert "任务目录" in json.loads(result.stderr)["error"]
    assert outside.read_bytes() == prior
    assert inside.read_bytes() == inside_before
    assert run_cli("dsl", "verify", inside)["current_source"]["status"] == "current"


def test_legacy_directory_and_standalone_sources_can_export_to_another_directory(tmp_path):
    deck = tmp_path / "legacy"
    (deck / "slides").mkdir(parents=True)
    source = deck / "slides/slide_01.xml"
    source.write_bytes(page("Legacy slide"))
    outside = tmp_path / "exports"
    directory_result = run_cli("dsl", "build", deck, "--output", outside / "directory.pptx")
    standalone_result = run_cli("dsl", "build", source, "--output", outside / "standalone.pptx")
    assert directory_result["verification"].get("ok") and standalone_result["verification"].get("ok")


def test_review_jpeg_closes_temporary_file_before_atomic_replace(tmp_path, monkeypatch):
    from PIL import Image

    mod = load_module(monkeypatch, "review_image")
    opened = {}
    actual_temp = mod.NamedTemporaryFile
    actual_replace = Path.replace

    def track(*args, **kwargs):
        stream = actual_temp(*args, **kwargs)
        opened[Path(stream.name)] = stream
        return stream

    def require_closed(source, destination):
        if source in opened:
            assert opened[source].closed
        return actual_replace(source, destination)

    monkeypatch.setattr(mod, "NamedTemporaryFile", track)
    monkeypatch.setattr(Path, "replace", require_closed)
    target = tmp_path / "preview/slide_01.jpg"
    with Image.new("RGB", (32, 18), "red") as image:
        digest = mod.write_copy(image, target)
    assert mod.sha256(target.read_bytes()).hexdigest() == digest
    assert all(not path.exists() for path in opened)
