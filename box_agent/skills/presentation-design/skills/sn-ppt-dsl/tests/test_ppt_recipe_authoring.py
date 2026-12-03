import base64
import csv
from hashlib import sha256
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import xml.etree.ElementTree as ET
import zipfile

import pytest


SCRIPTS = (
    Path(__file__).resolve().parents[6]
    / "box_agent/skills/presentation-design/skills/sn-ppt-dsl/scripts"
)
SML = {"s": "https://www.larkoffice.com/sml/2.0"}
DRAWING = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
CHART = "{http://schemas.openxmlformats.org/drawingml/2006/chart}"
POWERPOINT = "{http://schemas.openxmlformats.org/presentationml/2006/main}"


def run(script, *args):
    return subprocess.run(
        [sys.executable, str(SCRIPTS / f"{script}.py"), *map(str, args)], capture_output=True,
        encoding="utf-8", env={**os.environ, "PYTHONIOENCODING": "utf-8"}, timeout=60,
    )


@pytest.fixture
def recipes(monkeypatch):
    monkeypatch.syspath_prepend(str(SCRIPTS))
    spec = importlib.util.spec_from_file_location("recipe_authoring_test_module", SCRIPTS / "recipes.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def author(deck, pages, theme="paper-teal"):
    path = deck / "content.json"
    path.write_text(json.dumps({"version": 1, "theme": theme, "pages": pages}, ensure_ascii=False), encoding="utf-8")
    return path


def page(number, recipe, title, **fields):
    return {"page": number, "id": f"topic-{number}", "recipe": recipe, "title": title,
            "notes": "保留讲者备注与来源说明。", **fields}


def pair(heading, body):
    return {"heading": heading, "body": body}


def slide(deck, number):
    return deck / "slides" / f"slide_{number:02}.xml"


def chart(number=1, chart_type="column", **fields):
    return page(number, "chart", "签约净额出现正负分化", chart_type=chart_type, **fields)


def read_xml(archive, path):
    return ET.fromstring(archive.read(path))


def freeze_outline(deck, binding, *titles, revision_note=""):
    sections = "\n\n".join(f"## 第 {number} 页：{title}\n" for number, title in enumerate(titles, 1))
    (deck / "outline.md").write_text(f"# 项目报告\n\n{sections}\n{revision_note}", encoding="utf-8")
    inputs = binding.inspect_inputs(deck)
    return binding.freeze_outline(deck, inputs["outline_sha256"], inputs["contract_sha256"],
                                  inputs["binding_revision"])["revision"]


def semantic_task(deck, *, compact=False):
    contract = {"authoring_mode": "semantic-pages-v1"}
    if compact:
        contract["title_policy"] = "compact-v1"
    (deck / "task_pack.json").write_text(json.dumps({"task_contract": contract}), encoding="utf-8")


def free_source(title, *, title_id=None):
    marker = f' id="{title_id}"' if title_id else ""
    return (
        '<slide xmlns="https://www.larkoffice.com/sml/2.0"><data>'
        f'<shape{marker} type="text" topLeftX="50" topLeftY="50" width="860" height="86">'
        '<content fontFamily="Noto Sans CJK SC" fontSize="32"><p>' + title + '</p></content></shape>'
        '</data><note><content><p>自由稿示例。</p></content></note></slide>'
    ).encode()


def native_note_paragraphs(archive, page_number):
    root = read_xml(archive, f"ppt/notesSlides/notesSlide{page_number}.xml")
    for shape in root.iter(f"{POWERPOINT}sp"):
        if shape.find(f".//{POWERPOINT}ph[@type='body']") is not None:
            return ["".join(node.text or "" for node in p.iter(f"{DRAWING}t"))
                    for p in shape.findall(f"{POWERPOINT}txBody/{DRAWING}p")]
    raise AssertionError(f"no body placeholder in notes for slide {page_number}")


def test_task_design_reaches_native_fonts_panels_gradient_and_chart_without_flattening(tmp_path, recipes):
    pages = [
        page(1, "cover", "项目复盘", subtitle="总量与结构分别审阅"),
        page(2, "evidence", "核对范围", items=[pair("已知", "附件记录。"), pair("待复核", "现场确认。")]),
        page(3, "rules", "行动边界", rules=[{"when": "满足条件", "then": "进入复核"},
                                                {"when": "超出范围", "then": "单独审批"}]),
        chart(4, data={"categories": ["甲", "乙"], "series": [{"name": "旧", "values": [12, 19]},
                                                                  {"name": "新", "values": [14, 16]}]}),
    ]
    design = {"body_font": "Noto Sans SC", "display_font": "Noto Sans SC", "numeral_font": "Aptos",
              "title_bold": True, "composition": "panels",
              "palette": {"accent": "rgb(29,104,122)", "surface": "rgb(236,241,247)",
                          "series": ["rgb(103,119,135)", "rgb(29,104,122)", "rgb(169,107,53)", "rgb(101,87,142)"]},
              "accent_gradient": ["rgb(29,104,122)", "rgb(77,153,157)"]}
    inputs = tmp_path / "content.json"
    inputs.write_text(json.dumps({"version": 1, "theme": "editorial", "design": design, "pages": pages}), encoding="utf-8")
    result = run("recipes", "produce", tmp_path, "--input", inputs)
    assert result.returncode == 0, result.stderr
    for number in range(1, 5):
        root = ET.parse(slide(tmp_path, number)).getroot()
        assert root.find(".//s:fillColor[@color='rgb(236,241,247)']", SML) is not None or number == 4
        assert all(n.get("fontFamily") not in {"Noto Serif SC", "Georgia"} for n in root.findall(".//s:content", SML))
    with zipfile.ZipFile(tmp_path / "presentation.pptx") as archive:
        assert len([name for name in archive.namelist() if name.startswith("ppt/embeddings/") and name.endswith(".xlsx")]) == 1
        assert native_note_paragraphs(archive, 2) == ["保留讲者备注与来源说明。"]
        root = read_xml(archive, "ppt/slides/slide2.xml")
        assert root.find(f".//{DRAWING}gradFill") is not None
        assert root.find(f".//{POWERPOINT}pic") is None
        assert "核对范围" in "".join(n.text or "" for n in root.iter(f"{DRAWING}t"))
        chart_xml = archive.read("ppt/charts/chart1.xml").decode()
        assert "677787" in chart_xml and "1D687A" in chart_xml


@pytest.mark.parametrize("design", [
    {"composition": "cards-anywhere"}, {"composition": []}, {"composition": {}},
    {"palette": {"accent": "rgb(300,0,0)"}},
    {"palette": {"family": "editorial"}}, {"palette": {"series": ["rgb(1,2,3)"]}},
    {"accent_gradient": ["rgb(1,2,3)"]}, {"display_font": "../external"}, {"title_bold": "true"},
    {"display_font": 'Noto Sans SC" probe="x'}, {"display_font": "Sans & Co"},
])
def test_invalid_task_design_leaves_existing_sources_unchanged(tmp_path, recipes, design):
    inputs = author(tmp_path, [page(1, "cover", "原始稿")], "editorial")
    recipes.expand(tmp_path, inputs)
    original = slide(tmp_path, 1).read_bytes()
    content = json.loads(inputs.read_text(encoding="utf-8"))
    content["design"] = design
    inputs.write_text(json.dumps(content), encoding="utf-8")
    with pytest.raises(ValueError):
        recipes.expand(tmp_path, inputs)
    assert slide(tmp_path, 1).read_bytes() == original


def test_three_panels_and_logic_gate_export_as_native_objects(tmp_path, recipes):
    title = "园区调度评审"
    contract = {"authoring_mode": "semantic-pages-v1", "title_policy": "compact-v1",
                "locked_title_sha256": {"1": sha256(title.encode()).hexdigest()}}
    (tmp_path / "task_pack.json").write_text(json.dumps({"task_contract": contract}), encoding="utf-8")
    assets = tmp_path / "assets"
    assets.mkdir()
    (assets / "cover.png").write_bytes(base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+X2ioAAAAASUVORK5CYII="))
    (assets / "sources.json").write_text(json.dumps([
        {"file": "cover.png", "role": "scene_illustration", "origin": "user_provided"}]), encoding="utf-8")
    titles = (title, "三项验证", "任一越界即停", "限定工况试行")
    revision = freeze_outline(tmp_path, recipes.outline_binding, *titles)
    pages = [
        page(1, "cover", title, subtitle="合成演练 · 技术与运营评审", media={"path": "assets/cover.png", "role": "scene_illustration"}),
        page(2, "evidence", titles[1], items=[pair("多日变化", "检查不同日期的变化。"),
                                             pair("采集窗口", "核对采样时间和口径。"), pair("回退执行", "验证切换操作。")]),
        page(3, "gate", titles[2], conditions=["削峰量低于 0 kW", "温度偏离超过 2.0 °C"], mode="any",
             action="终止试行", detail="切到本工况已通过\n双门槛的保守方案。", takeaway="受限工况采用候选 C。"),
        page(4, "statement", titles[3], subtitle="限定工况小范围验证。"),
    ]
    inputs = author(tmp_path, pages, "editorial")
    content = json.loads(inputs.read_text(encoding="utf-8"))
    content["design"] = {"composition": "panels", "display_font": "Noto Sans SC", "body_font": "Noto Sans SC",
                         "title_bold": True, "palette": {"background": "rgb(246,249,253)", "ink": "rgb(16,35,64)",
                                                       "accent": "rgb(24,86,194)"}}
    inputs.write_text(json.dumps(content), encoding="utf-8")
    result = run("recipes", "produce", tmp_path, "--input", inputs, "--binding-revision", revision)
    assert result.returncode == 0, result.stderr
    cover = ET.parse(slide(tmp_path, 1))
    title_node = next(node for node in cover.findall(".//s:content", SML) if "".join(node.itertext()) == title)
    assert int(title_node.get("fontSize")) >= 32
    evidence = ET.parse(slide(tmp_path, 2))
    headings = [node for node in evidence.findall(".//s:shape", SML)
                if node.find("s:content", SML) is not None
                and "".join(node.find("s:content", SML).itertext()) in {"多日变化", "采集窗口", "回退执行"}]
    assert len(headings) == 3 and len({node.get("topLeftY") for node in headings}) == 1
    assert len({node.get("topLeftX") for node in headings}) == 3
    gate = ET.parse(slide(tmp_path, 3))
    assert len(gate.findall(".//s:endArrow", SML)) == 1
    assert "".join(gate.getroot().itertext()).count("终止试行") == 1
    assert "任一触发" in "".join(gate.getroot().itertext())
    divider = ET.parse(slide(tmp_path, 4))
    assert divider.find("s:style/s:fill/s:fillColor", SML).get("color") == "rgb(16,35,64)"
    with zipfile.ZipFile(tmp_path / "presentation.pptx") as archive:
        native = read_xml(archive, "ppt/slides/slide1.xml")
        assert title in ["".join(node.text or "" for node in shape.iter(f"{DRAWING}t"))
                         for shape in native.iter(f"{POWERPOINT}sp")]
        gate_native = read_xml(archive, "ppt/slides/slide3.xml")
        assert not list(gate_native.iter(f"{POWERPOINT}pic"))
        assert "任一触发" in [node.text for node in gate_native.iter(f"{DRAWING}t")]
        assert native_note_paragraphs(archive, 3) == [pages[2]["notes"]]


def test_design_dependency_defaults_preserve_explicit_dark_page_colors(recipes):
    custom = {"palette": {"ink": "rgb(1,2,3)", "statement": "rgb(4,5,6)"}}
    theme = recipes._design_theme("editorial", custom)
    assert theme["statement"] == "rgb(4,5,6)"
    assert recipes.THEMES["editorial"]["ink"] == "rgb(38,36,32)"


@pytest.mark.parametrize("mode,conditions", [("maybe", ["甲", "乙"]), ({}, ["甲", "乙"]), ("all", ["甲"])])
def test_invalid_gate_cannot_publish_partial_authoring(tmp_path, recipes, mode, conditions):
    inputs = author(tmp_path, [page(1, "gate", "准入条件", mode=mode, conditions=conditions,
                                  action="进入下一步", detail="保留验证记录。")], "editorial")
    with pytest.raises(recipes.ExpansionError):
        recipes.expand(tmp_path, inputs)
    assert not (tmp_path / "slides").exists()


@pytest.mark.parametrize("theme", ["paper-teal", "midnight-amber", "editorial"])
@pytest.mark.parametrize("mode", ["all", "any"])
def test_four_gate_conditions_and_takeaway_fit_each_supported_theme(tmp_path, recipes, theme, mode):
    values = ["甲项通过", "乙项通过", "丙项通过", "丁项通过"]
    inputs = author(tmp_path, [page(1, "gate", "四项检查", mode=mode, conditions=values,
                                  action="进入验证", detail="保留各项核验记录。", takeaway="依照条件决定下一步。")], theme)
    recipes.expand(tmp_path, inputs)
    checked = run("dsl", "check", tmp_path)
    assert checked.returncode == 0, checked.stderr
    root = ET.parse(slide(tmp_path, 1))
    paragraphs = [node.text for node in root.findall(".//s:p", SML)]
    assert all(value in paragraphs for value in values)
    assert ("全部满足" if mode == "all" else "任一触发") in paragraphs
    assert len(root.findall(".//s:endArrow", SML)) == 1


def test_semantic_task_rejects_full_xml_bypass_and_allows_early_single_free_page_check(tmp_path, recipes):
    binding = recipes.outline_binding
    semantic_task(tmp_path)
    titles = ("项目交付范围", "附件证据")
    revision = freeze_outline(tmp_path, binding, *titles)
    binding.bind_pages(tmp_path, revision, {2: free_source(titles[1])})
    partial = run("dsl", "check", tmp_path, "--pages", 2)
    assert partial.returncode == 0, partial.stderr

    source_pages = {number: free_source(title) for number, title in enumerate(titles, 1)}
    binding.bind_pages(tmp_path, revision, {1: source_pages[1]})
    for command in ("check", "build"):
        bypass = run("dsl", command, tmp_path)
        assert bypass.returncode != 0 and "content.json and recipe-state.json" in json.loads(bypass.stderr)["error"]
    direct_output = tmp_path / "direct.pptx"
    direct_build = run("dsl", "build", slide(tmp_path, 2), "--output", direct_output)
    assert direct_build.returncode != 0 and not direct_output.exists()
    for staged in (tmp_path / 'staged.xml', tmp_path / 'drafts' / 'staged.xml',
                   tmp_path / 'inputs' / 'nested' / 'staged.xml'):
        staged.parent.mkdir(parents=True, exist_ok=True)
        staged.write_bytes(source_pages[2])
        direct_build = run("dsl", "build", staged, "--output", direct_output)
        assert direct_build.returncode != 0 and not direct_output.exists()

    free_pages = [{"page": n, "id": f"visual-{n}", "recipe": "free", "reason": "按原始附件比例保留版式"}
                  for n in source_pages]
    inputs = author(tmp_path, free_pages[:1])
    with pytest.raises(ValueError, match=r"every approved outline page \(missing \[2\]"):
        recipes.expand(tmp_path, inputs, revision)
    assert not (tmp_path / "recipe-state.json").exists()
    author(tmp_path, free_pages)
    assert recipes.expand(tmp_path, inputs, revision)["managed_pages"] == []
    assert set(recipes.validate_expansion(tmp_path)) == {inputs, tmp_path / "recipe-state.json"}
    assert {n: slide(tmp_path, n).read_bytes() for n in source_pages} == source_pages
    built = run("dsl", "build", tmp_path)
    assert built.returncode == 0, built.stderr


def test_loose_or_copied_pptx_inside_semantic_task_is_not_misclassified_as_legacy(tmp_path, recipes):
    origin = tmp_path / 'legacy'; origin.mkdir()
    source = origin / 'source.xml'; source.write_bytes(free_source('独立的旧稿'))
    legacy_pptx = origin / 'standalone.pptx'
    built = run('dsl', 'build', source, '--output', legacy_pptx)
    assert built.returncode == 0, built.stderr
    legacy = run('dsl', 'verify', legacy_pptx)
    assert json.loads(legacy.stdout)['current_source']['status'] == 'legacy'

    deck = tmp_path / 'semantic'; deck.mkdir(); semantic_task(deck)
    for destination in (deck / 'presentation.pptx', deck / 'exports' / 'copy.pptx'):
        destination.parent.mkdir(exist_ok=True)
        destination.write_bytes(legacy_pptx.read_bytes())
        checked = run('dsl', 'verify', destination)
        assert checked.returncode == 0, checked.stderr
        assert json.loads(checked.stdout)['current_source']['status'] == 'unverified'


def test_semantic_task_requires_free_reason_current_receipt_and_full_plan_for_revision(tmp_path, recipes):
    binding = recipes.outline_binding
    semantic_task(tmp_path)
    titles = ("项目交付范围", "附件证据")
    revision = freeze_outline(tmp_path, binding, *titles)
    pages = [page(1, "cover", titles[0]), {"page": 2, "id": "appendix", "recipe": "free"}]
    inputs = author(tmp_path, pages)
    with pytest.raises(ValueError, match="free page 2.*reason"):
        recipes.expand(tmp_path, inputs, revision)
    pages[1]["reason"] = " \n "
    author(tmp_path, pages)
    with pytest.raises(ValueError, match="free page 2 reason must be nonempty text"):
        recipes.expand(tmp_path, inputs, revision)

    pages[1]["reason"] = "附件原图需独占画布"
    author(tmp_path, pages)
    free = slide(tmp_path, 2)
    free.parent.mkdir()
    raw_free = free_source(titles[1])
    free.write_bytes(raw_free)
    with pytest.raises(ValueError, match="free page 2 needs a current receipt"):
        recipes.expand(tmp_path, inputs, revision)
    assert not slide(tmp_path, 1).exists()

    binding.bind_pages(tmp_path, revision, {2: raw_free})
    assert recipes.expand(tmp_path, inputs, revision)["managed_pages"] == [1]
    assert recipes.validate_expansion(tmp_path)
    files = {number: slide(tmp_path, number).read_bytes() for number in (1, 2)}
    renewed = freeze_outline(tmp_path, binding, *titles, revision_note="更新讲述重点。")
    binding.bind_pages(tmp_path, renewed, files)
    check = run("dsl", "check", tmp_path)
    assert check.returncode != 0 and "current approved outline revision" in json.loads(check.stderr)["error"]
    assert recipes.expand(tmp_path, inputs, renewed)["managed_pages"] == [1]
    assert recipes.validate_expansion(tmp_path)


def test_bound_recipe_inherits_title_and_reports_all_independent_authoring_errors(tmp_path, recipes):
    binding = recipes.outline_binding
    semantic_task(tmp_path)
    titles = ("交付计划", "待办核验事项", "净额变化", "附件原图")
    revision = freeze_outline(tmp_path, binding, *titles)
    binding.bind_pages(tmp_path, revision, {4: free_source(titles[3])})
    delta = {"categories": ["甲", "乙"], "series": [{"name": "净额", "values": [120, -11]}]}
    entries = [
        page(1, "cover", titles[0]), page(2, "evidence", titles[1], items=[pair("附件", "核对最新附件版本。")]),
        page(3, "chart", titles[2], chart_type="column", data=delta),
        {"page": 4, "id": "appendix", "recipe": "free", "reason": "附件原图需要按比例排版"},
    ]
    for entry in entries[:3]:
        entry.pop("title")
    inputs = author(tmp_path, entries)
    recipes.expand(tmp_path, inputs, revision)
    for number, title in enumerate(titles[:3], 1):
        assert ET.parse(slide(tmp_path, number)).findtext(".//s:shape[@type='text']/s:content/s:p", namespaces=SML) == title
    tracked = [*(slide(tmp_path, number) for number in range(1, 5)), tmp_path / "recipe-state.json", tmp_path / binding.STATE]
    previous = {path: path.read_bytes() for path in tracked}

    entries[1].update(title="错误标题", notes=[42, "有效备注"], items=[{"heading": "过长标题" * 100}])
    entries[2].update(data={"categories": ["甲", "乙"], "series": [{"name": "净额", "values": [120]}]},
                      axis={"min": 8, "max": -8}, show_values="yes", stat={"value": "合法", "label": False})
    entries[3].update(reason=" ", title="多余", notes="多余")
    author(tmp_path, entries)
    reject = run("recipes", "produce", tmp_path, "--input", inputs, "--binding-revision", revision, "--preview")
    assert reject.returncode != 0 and not reject.stdout
    failure = json.loads(reject.stderr)
    assert failure["stage"] == "expand" and "title differs from the approved outline" in failure["error"]
    errors = {(item["page"], item["field"]): item for item in failure["errors"]}
    assert errors[2, "title"]["expected"] == titles[1]
    assert {(2, "title"), (2, "notes[0]"), (2, "items[0].heading"), (2, "items[0].body"),
            (3, "data"), (3, "axis"), (3, "show_values"), (3, "stat.label"),
            (4, "reason"), (4, "title"), (4, "notes")} <= errors.keys()
    assert all(path.read_bytes() == raw for path, raw in previous.items())
    assert not (tmp_path / "presentation.pptx").exists()

    expand_only = run("recipes", "expand", tmp_path, "--input", inputs, "--binding-revision", revision)
    assert expand_only.returncode != 0 and json.loads(expand_only.stderr)["errors"] == failure["errors"]


def test_legacy_recipe_still_requires_title_and_invalid_json_fails_before_page_checks(tmp_path, recipes):
    input_file = author(tmp_path, [{"page": 1, "id": "cover", "recipe": "cover", "notes": "备注"}])
    with pytest.raises(recipes.ExpansionError) as failure:
        recipes.expand(tmp_path, input_file)
    assert [entry["field"] for entry in failure.value.errors] == ["title"]
    input_file.write_text('{"pages":[', encoding="utf-8")
    with pytest.raises(json.JSONDecodeError):
        recipes.expand(tmp_path, input_file)
    assert not slide(tmp_path, 1).exists()


def test_cover_explicit_wrap_preserves_title_dates_and_number_units(tmp_path, recipes):
    title = "服务交付从需求确认进入分区复核和跨部门交接阶段"
    subtitle = "项目交付核验清单覆盖多个地区与责任角色，核对版本日期（2024-08-01 与 2024-08-29）及净额104万元。"
    inputs = author(tmp_path, [page(1, "cover", title, subtitle=subtitle)])
    recipes.expand(tmp_path, inputs)
    root = ET.parse(slide(tmp_path, 1))
    lines = [[item.text for item in text.findall("s:p", SML)] for text in root.findall(".//s:content[@wrap='false']", SML)]
    assert len(lines) == 2 and all(len(paragraphs) > 1 for paragraphs in lines)
    assert ["".join(paragraphs) for paragraphs in lines] == [title, subtitle]
    for token in ("2024-08-01", "2024-08-29", "104万元"):
        assert sum(line.count(token) for line in lines[1]) == 1


def test_narrow_title_wrap_keeps_the_kilopiece_amount_intact(recipes):
    title = "新旧总量仅增 3 千件"
    lines = recipes._body_lines(title, 294, 32, "title")
    assert len(lines) == 2 and "3 千件" in lines[1]
    assert "".join(lines) == title


def test_compact_recipe_uses_the_space_separated_outline_title(tmp_path, recipes):
    semantic_task(tmp_path, compact=True)
    (tmp_path / "outline.md").write_text("# 审议稿\n\n## 第 1 页 月度 需求预测\n", encoding="utf-8")
    binding = recipes.outline_binding
    inputs = binding.inspect_inputs(tmp_path)
    approved = binding.freeze_outline(tmp_path, inputs["outline_sha256"], inputs["contract_sha256"])
    author(tmp_path, [page(1, "cover", "月度\n需求预测")])
    recipes.expand(tmp_path, tmp_path / "content.json", approved["revision"])
    root = ET.parse(slide(tmp_path, 1))
    assert [node.text for node in root.findall(".//s:data/s:shape/s:content/s:p", SML)] == ["月度 需求预测"]


def test_compact_recipe_to_free_conversion_checks_the_native_title_marker(tmp_path, recipes):
    semantic_task(tmp_path, compact=True)
    binding = recipes.outline_binding
    title = "材料复核"
    revision = freeze_outline(tmp_path, binding, title)
    inputs = author(tmp_path, [page(1, "cover", title)])
    recipes.expand(tmp_path, inputs, revision)
    state = (tmp_path / "recipe-state.json").read_bytes()

    inputs = author(tmp_path, [{"page": 1, "id": "topic-1", "recipe": "free", "reason": "自定义构图"}])
    with pytest.raises(recipes.ExpansionError) as failure:
        recipes.expand(tmp_path, inputs, revision)
    assert any(item["field"] == "title" and "id='slide-01-page-title'" in item["error"]
               for item in failure.value.errors)
    assert (tmp_path / "recipe-state.json").read_bytes() == state


def test_two_compact_free_pages_bind_expand_and_build_with_unique_native_titles(tmp_path, recipes):
    semantic_task(tmp_path, compact=True)
    titles = ("采购复核", "保持已确认承诺")
    revision = freeze_outline(tmp_path, recipes.outline_binding, *titles)
    plan = []
    for number, title in enumerate(titles, 1):
        draft = tmp_path / f"draft-{number}.xml"
        draft.write_bytes(free_source(title, title_id=f"slide-{number:02d}-page-title"))
        submitted = run("dsl", "bind-page", tmp_path, "--pages", number, "--page-source", draft,
                        "--binding-revision", revision)
        assert submitted.returncode == 0, submitted.stderr
        plan.append({"page": number, "id": f"topic-{number}", "recipe": "free", "reason": "本题独立构图"})

    inputs = author(tmp_path, plan)
    expanded = run("recipes", "expand", tmp_path, "--input", inputs, "--binding-revision", revision)
    assert expanded.returncode == 0, expanded.stderr
    built = run("dsl", "build", tmp_path)
    assert built.returncode == 0, built.stderr
    with zipfile.ZipFile(json.loads(built.stdout)["output"]) as archive:
        for number, title in enumerate(titles, 1):
            root = read_xml(archive, f"ppt/slides/slide{number}.xml")
            assert [node.text for node in root.iter(f"{DRAWING}t")] == [title]
            names = {node.attrib.get("name") for node in root.iter(f"{POWERPOINT}cNvPr")}
            assert f"slide-{number:02d}-page-title" in names


def test_produce_expands_and_builds_a_native_pptx(tmp_path, recipes):
    semantic_task(tmp_path)
    title = "本期交付情况"
    revision = freeze_outline(tmp_path, recipes.outline_binding, title)
    author(tmp_path, [page(1, "cover", title)])
    run_result = run("recipes", "produce", tmp_path, "--input", "content.json", "--binding-revision", revision)
    assert run_result.returncode == 0, run_result.stderr
    result = json.loads(run_result.stdout)
    assert result["ok"] and result["expand"]["managed_pages"] == [1]
    assert result["build"]["verification"]["ok"] and result["preview"] is None
    with zipfile.ZipFile(result["build"]["output"]) as archive:
        root = read_xml(archive, "ppt/slides/slide1.xml")
        assert title in [node.text for node in root.iter(f"{DRAWING}t")]


@pytest.mark.parametrize("failure, dispatched", [
    ("expand", []), ("build", ["build"]), ("preview", ["build", "preview"]), (None, ["build", "preview"]),
])
def test_produce_stops_at_a_failed_stage_and_reports_any_built_path(tmp_path, recipes, monkeypatch, capsys,
                                                               failure, dispatched):
    monkeypatch.delenv("BOX_AGENT_PYTHON", raising=False)
    if failure != "expand":
        author(tmp_path, [page(1, "cover", "本期交付情况")])
    calls = []
    output = tmp_path / "presentation.pptx"
    preview_result = {"ok": True, "preview": {"directory": str(tmp_path / "preview")}}

    def dsl_stage(arguments, **_kwargs):
        executable, script, command, target = arguments
        calls.append(command)
        assert Path(executable) == Path(sys.executable) and Path(script).name == "dsl.py"
        assert Path(target) == (tmp_path if command == "build" else output)
        if command == failure:
            return subprocess.CompletedProcess(arguments, 3, '{"ok": true}', '{"error": "simulated DSL failure"}')
        result = {"ok": True, "output": str(output)} if command == "build" else preview_result
        return subprocess.CompletedProcess(arguments, 0, json.dumps(result), "")

    monkeypatch.setattr(sys, "argv", ["recipes.py", "produce", str(tmp_path), "--input", "content.json", "--preview"])
    monkeypatch.setattr(recipes.subprocess, "run", dsl_stage)
    exit_code = recipes.main()
    stdout, stderr = capsys.readouterr()
    assert calls == dispatched
    if failure:
        assert exit_code != 0 and not stdout
        diagnostic = json.loads(stderr)
        assert diagnostic["ok"] is False and diagnostic["stage"] == failure
        assert diagnostic.get("built_path") == (str(output) if failure == "preview" else None)
    else:
        assert exit_code == 0 and not stderr
        assert json.loads(stdout)["preview"] == preview_result


@pytest.mark.parametrize("existing", [True, False])
def test_produce_uses_valid_managed_python_for_every_child(tmp_path, recipes, monkeypatch, existing):
    inputs = author(tmp_path, [page(1, "cover", "交付安排")])
    configured = tmp_path / ("managed python.exe" if os.name == "nt" else "managed python")
    if existing:
        shutil.copy2(sys.executable, configured)
    monkeypatch.setenv("BOX_AGENT_PYTHON", str(configured))
    expected = str(configured) if existing else sys.executable
    children = []

    def dsl_stage(arguments, **kwargs):
        children.append(arguments[2])
        assert arguments[0] == expected and not kwargs.get("shell", False)
        return subprocess.CompletedProcess(arguments, 0, json.dumps({"ok": True, "output": str(tmp_path / "deck.pptx")}), "")

    monkeypatch.setattr(recipes.subprocess, "run", dsl_stage)
    assert recipes.produce(tmp_path, inputs, preview=True)["runtime_python"] == expected
    assert children == ["build", "preview"]


def test_catalog_and_legacy_recipes_build_with_editable_content(tmp_path):
    catalog = run("recipes", "catalog")
    assert catalog.returncode == 0, catalog.stderr
    catalog_contract = json.loads(catalog.stdout)
    assert set(catalog_contract["recipes"]) == {
        "cover", "feature", "statement", "evidence", "comparison", "chart", "table", "process", "rules", "gate", "template", "free",
    }
    assert catalog_contract["example"]["theme"] == "editorial"
    assert catalog_contract["recipes"]["feature"]["required"] == ["media", "body"]
    assert catalog_contract["media"]["crop"] == "cover"
    assert catalog_contract["example"]["pages"][1]["recipe"] == "chart"
    assert catalog_contract["free_example"]["reason"]
    reference = tmp_path / "account-data.json"
    reference.write_text(json.dumps({"categories": ["一期,直营", '二期 "协作" & 直营'], "series": [
        {"name": "实际 & 预测", "values": [105, -5]}, {"name": "对照", "values": [80, 8]},
    ]}, ensure_ascii=False), encoding="utf-8")
    cover_title = "跨区域项目进展与交付计划及下一季度重点工作安排"
    pages = [
        page(1, "cover", cover_title, eyebrow="季度业务复盘",
             subtitle="聚焦现场交付、合作渠道和后续风险分工", notes="交代季度情况。\n\n说明截至日期。"),
        page(2, "evidence", "复核降低了重复登记与退回率", items=[
            pair("登记合并", "统一合并了三个报名入口，避免同一个项目反复提交同一份材料。"),
            pair("现场核对", "检查条件在现场可执行，审核人员能够逐条说明退回原因。"),
            pair("留存证据", "保留提交时间与材料版本，便于后续查找影响交付的节点。"),
            pair("例外跟踪", "对材料补齐较慢的项目单独记录，再安排下一轮回访与辅导。"),
        ], takeaway="下一阶段以完成审核并进入交付的项目数量评估流程表现。"),
        page(3, "comparison", "两种审核方式需要不同支持", columns=[
            pair("线下集中审核", "审核人员可以现场带着申请方逐项定位材料，适用于需要解释复杂条件的项目。"),
            pair("远程分批处理", "不同地区按各自进度提交，审核记录可追溯，适用于交付计划互相独立的项目。"),
        ]),
        chart(4, data_ref={"path": reference.name},
              stat={"value": "{{value:实际 & 预测|一期,直营}}", "label": "一期直营净额（万元）"},
              notes=["净额按万元计。", '二期为 {{value:实际 & 预测|二期 "协作" & 直营}} 万元。'],
              source="数据来源为项目内部交付台账及修正记录。"),
        page(5, "table", "待交付事项与各地负责人", headers=["地区", "负责人", "待办"], rows=[
            ["华南地区", "林主管", "核对历史登记表，排查重复记录"],
            ["华北地区", "蒋主管", "回访未完成自查的项目负责人"],
            ["西南地区", "吴主管", "安排交付培训与后续问题收集"],
        ], source="负责人以周会议记录为准。"),
        page(6, "process", "交付前完成这四次确认", steps=[
            pair("确认最新清单", "对照项目登记表，检查申请材料是否齐备。"),
            pair("标记例外情况", "记录材料缺项、需要说明的条件与负责人。"),
            pair("安排项目复核", "核对本周新增问题并确认下一轮反馈时间。"),
            pair("通知交付团队", "发出交付日期，确认可以继续推进的事项。"),
        ], takeaway="会后把例外清单发送给对应的项目负责人。"),
        chart(7, "bar", show_values=True, data={"categories": ["华南地区渠道", "华东地区渠道"],
                                              "series": [{"name": "签约净额（万元）", "values": [-180, 105]}]}),
        chart(8, "line", show_values=True, data={"categories": ["初值", "修订", "定稿"],
                                                 "series": [{"name": "签约净额（万元）", "values": [25.5, -4.25, 11]}]}),
    ]
    author(tmp_path, pages, "midnight-amber")
    compiled = run("recipes", "expand", tmp_path, "--input", "content.json")
    assert compiled.returncode == 0, compiled.stdout or compiled.stderr
    state = json.loads((tmp_path / "recipe-state.json").read_bytes())
    assert state["sources"] == {reference.name: sha256(reference.read_bytes()).hexdigest()}
    assert state["pages"]["4"]["id"] == "topic-4"
    root = ET.parse(slide(tmp_path, 4)).getroot()
    assert root.get("id") == "topic-4"
    axis = root.find(".//s:chartAxis[@type='y']", SML)
    assert int(axis.get("min")) <= -5 < 0 < 105 <= int(axis.get("max"))
    result = run("dsl", "build", tmp_path)
    assert result.returncode == 0, result.stderr or result.stdout

    with zipfile.ZipFile(tmp_path / "presentation.pptx") as archive:
        first = read_xml(archive, "ppt/slides/slide1.xml")
        native_shapes = ["".join(node.text or "" for node in shape.iter(f"{DRAWING}t"))
                         for shape in first.iter(f"{POWERPOINT}sp")]
        assert cover_title in native_shapes
        fifth = read_xml(archive, "ppt/slides/slide5.xml")
        assert len(list(fifth.iter(f"{DRAWING}tbl"))) == 1
        assert "回访未完成自查的项目负责人" in [node.text for node in fifth.iter(f"{DRAWING}t")]
        assert any(name.endswith(".xlsx") for name in archive.namelist())
        chart_xml = read_xml(archive, "ppt/charts/chart1.xml")
        assert '二期 "协作" & 直营' in [node.text for node in chart_xml.iter(f"{CHART}v")]
        assert "-5" in [node.text for node in chart_xml.iter(f"{CHART}v")]
        bar_xml = read_xml(archive, "ppt/charts/chart2.xml")
        assert next(bar_xml.iter(f"{CHART}barDir")).get("val") == "bar"
        assert next(bar_xml.iter(f"{CHART}showVal")).get("val") == "1"
        assert bar_xml.find(f".//{CHART}dLbls/{CHART}numFmt").get("formatCode") == "0"
        line_xml = read_xml(archive, "ppt/charts/chart3.xml")
        assert list(line_xml.iter(f"{CHART}lineChart"))
        assert line_xml.find(f".//{CHART}dLbls/{CHART}numFmt").get("formatCode") == "General"
        assert "-4.25" in [node.text for node in line_xml.iter(f"{CHART}v")]
        assert native_note_paragraphs(archive, 1) == ["交代季度情况。", "说明截至日期。"]
        assert native_note_paragraphs(archive, 4) == ["净额按万元计。", "二期为 -5 万元。"]


def test_editorial_builds_media_native_data_and_notes(tmp_path, recipes):
    # A small valid raster fixture lets this test inspect picture elements without external assets.
    png = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+X2ioAAAAASUVORK5CYII=")
    assets = tmp_path / "assets"
    assets.mkdir()
    (assets / "cover.png").write_bytes(png)
    (assets / "detail.png").write_bytes(png)
    prompt = assets / "detail.prompt.txt"
    prompt.write_text("Illustrative detail for test.", encoding="utf-8")
    (assets / "sources.json").write_text(json.dumps([
        {"file": "cover.png", "role": "fact_photo", "origin": "user_provided"},
        {"file": "detail.png", "role": "scene_illustration", "origin": "image_generation",
         "model": "fixture", "prompt_file": "assets/detail.prompt.txt"},
    ]), encoding="utf-8")
    chart_source = tmp_path / "records.json"
    chart_source.write_text(json.dumps({"categories": ["甲", "乙", "丙"], "series": [
        {"name": "原始指标", "values": [90, -11, 28]},
    ]}, ensure_ascii=False), encoding="utf-8")
    title = "把物料确认提前到装配之前"
    feature_title = "班组按站点分拣"
    body = "记录每一站所需的零件与数量。首个班组在试运行前核对备料清单。"
    pages = [
        page(1, "cover", title, eyebrow="制造交付", subtitle="试点流程与下一轮安排",
             media={"path": "assets/cover.png", "role": "fact_photo", "focal_point": "center"}),
        chart(2, show_values=True, data_ref={"path": chart_source.name, "name": "核验数"},
              notes="甲批为 {{value:核验数|甲}} 件。", stat={"value": "{{value:核验数|甲}}", "label": "甲批净核验数"}),
        page(3, "table", "已核对的十项工序", headers=["工序", "数量", "说明"],
             rows=[[f"工序 {index}", str(10 * index), "保留现场核对记录"] for index in range(1, 11)],
             column_weights=[2, 2, 5], highlight_rows=[1], source="试运行核对台账"),
        page(4, "feature", feature_title, body=body, stat={"value": "3", "label": "分拣站点"},
             media={"path": "assets/detail.png", "role": "scene_illustration",
                    "focal_point": "bottom", "caption": "备料场景示意"},
             takeaway="下一轮在装配前完成核验。"),
        page(5, "statement", "批准下一轮试运行", subtitle="每站确认负责人和材料清单"),
        page(6, "evidence", "核对提前有三项证据", items=[
            pair("批次清晰", "合并登记与审批记录。"), pair("结果可查", "保留每站交接记录。"),
            pair("例外入表", "由班组主管确认高风险项目。"),
        ]),
        page(7, "comparison", "两种核对安排", columns=[
            pair("集中核对", "统一校验批次。"), pair("各站核对", "由各段负责人确定交接时间。"),
        ]),
        page(8, "process", "试运行依次确认四项", steps=[
            pair("到站", "登记设备批次。"), pair("材料", "更新清单。"),
            pair("责任人", "核对参与人员。"), pair("交接", "锁定下一轮时间。"),
        ]),
        page(9, "rules", "需要追加审批的两种情况", rules=[
            {"when": "超出现有承诺", "then": "向采购主管提交审批。"},
            {"when": "跨产品调料", "then": "和调入调出方核对后，另行审批。"},
        ], baseline="维持已有承诺。"),
    ]
    compiled = run("recipes", "produce", tmp_path, "--input", author(tmp_path, pages, "editorial"))
    assert compiled.returncode == 0, compiled.stderr
    metadata = json.loads((tmp_path / "recipe-state.json").read_bytes())
    assert set(metadata["media_sources"]) == {
        "assets/cover.png", "assets/detail.png", "assets/detail.prompt.txt", "assets/sources.json",
    }
    assert recipes.validate_expansion(tmp_path)[prompt] == prompt.read_bytes()
    chart_page = ET.parse(slide(tmp_path, 2))
    assert chart_page.find(".//s:chartAxis[@type='x']/s:chartAxisLine", SML) is not None
    assert chart_page.find(".//s:chartLegend", SML) is None
    assert "核验数" in [node.text for node in chart_page.findall(".//s:shape/s:content/s:p", SML)]
    table_rows = ET.parse(slide(tmp_path, 3)).findall(".//s:tr", SML)
    assert all(row.findall("s:td", SML)[1].find("s:content", SML).get("textAlign") == "right"
               for row in table_rows)
    assert all(cell.get("bold") == "true" for cell in table_rows[1].findall("s:td/s:content", SML))
    assert all(cell.get("bold") == "false" for cell in table_rows[2].findall("s:td/s:content", SML))
    rules_page = ET.parse(slide(tmp_path, 9))
    arrows = rules_page.findall(".//s:line", SML)
    assert len(arrows) == 2 and all(arrow.get("startY") == arrow.get("endY") for arrow in arrows)
    with zipfile.ZipFile(tmp_path / "presentation.pptx") as archive:
        for number, heading in ((1, title), (4, feature_title)):
            native = read_xml(archive, f"ppt/slides/slide{number}.xml")
            assert len(list(native.iter(f"{POWERPOINT}pic"))) == 1
            assert heading in ["".join(node.text or "" for node in shape.iter(f"{DRAWING}t"))
                               for shape in native.iter(f"{POWERPOINT}sp")]
        table = read_xml(archive, "ppt/slides/slide3.xml").find(f".//{DRAWING}tbl")
        assert len(table.findall(f"{DRAWING}tr")) == 11
        assert "工序 10" in [node.text for node in table.iter(f"{DRAWING}t")]
        chart_xml = read_xml(archive, "ppt/charts/chart1.xml")
        chart_values = [element.text for element in chart_xml.iter(f"{CHART}v")]
        assert "核验数" in chart_values and "-11" in chart_values
        assert "原始指标" not in chart_values
        assert native_note_paragraphs(archive, 2) == ["甲批为 90 件。"]
        assert native_note_paragraphs(archive, 4) == [pages[3]["notes"]]

    prompt.write_text("Updated fixture prompt.", encoding="utf-8")
    with pytest.raises(ValueError, match="detail.prompt.txt drifted"):
        recipes.validate_expansion(tmp_path)


def test_editorial_reports_media_alias_and_table_capacity_errors_without_writes(tmp_path, recipes):
    data = tmp_path / "series.json"
    data.write_text(json.dumps({"categories": ["甲"], "series": [
        {"name": "一", "values": [1]}, {"name": "二", "values": [2]},
    ]}), encoding="utf-8")
    pages = [
        page(1, "cover", "核验计划", media={"path": "assets/../invalid.png", "role": "fact_photo"}),
        chart(2, data_ref={"path": data.name, "name": "指标"}),
        page(3, "table", "待核对事项", headers=["工序", "状态"], rows=[["材料", "待核对"]] * 17),
    ]
    with pytest.raises(recipes.ExpansionError) as failure:
        recipes.expand(tmp_path, author(tmp_path, pages, "editorial"))
    assert [(item["page"], item["field"]) for item in failure.value.errors] == [(1, "media"), (2, "data_ref"), (3, "rows")]
    assert "JSON data_ref.name requires exactly one source series" in str(failure.value)
    assert "table exceeds row height capacity" in str(failure.value)
    assert not (tmp_path / "slides").exists() and not (tmp_path / "recipe-state.json").exists()


def test_free_note_assertion_preserves_bound_sml_and_rejects_different_notes(tmp_path, recipes):
    binding = recipes.outline_binding
    semantic_task(tmp_path)
    revision = freeze_outline(tmp_path, binding, "回访情况")
    raw = free_source("回访情况")
    binding.bind_pages(tmp_path, revision, {1: raw})
    free = {"page": 1, "id": "custom", "recipe": "free", "reason": "自定义排版", "notes": ["自由稿示例。"]}
    inputs = author(tmp_path, [free], "editorial")
    recipes.expand(tmp_path, inputs, revision)
    receipt = (tmp_path / "recipe-state.json").read_bytes()
    changed = raw.replace("自由稿示例。".encode(), "已重写发言备注。".encode())
    binding.bind_pages(tmp_path, revision, {1: changed})
    with pytest.raises(recipes.ExpansionError, match="notes differ from the existing free SML speaker notes"):
        recipes.validate_expansion(tmp_path)
    binding.bind_pages(tmp_path, revision, {1: raw})
    free["notes"] = ["另一条备注。"]
    author(tmp_path, [free], "editorial")
    with pytest.raises(recipes.ExpansionError, match="notes differ from the existing free SML speaker notes"):
        recipes.expand(tmp_path, inputs, revision)
    assert slide(tmp_path, 1).read_bytes() == raw
    assert (tmp_path / "recipe-state.json").read_bytes() == receipt


def test_native_comparisons_fill_both_styles_from_one_matrix(tmp_path, recipes, monkeypatch):
    adapter = recipes.native_template_adapter
    library = tmp_path / "library"
    shutil.copytree(adapter.ROOT, library)
    monkeypatch.setattr(adapter, "ROOT", library)
    catalog = {entry["template_id"] for entry in recipes.catalog()["native_templates"]}
    assert {f"{family}.{role}" for family in ("blue-purple", "blue-yellow")
            for role in ("cover", "chart", "rules")} <= catalog
    before, after = [37, 46, 58], [24, 51, 62]
    data = {"categories": ["甲站", "乙站", "丙站"], "series": [
        {"name": "调整前", "values": before}, {"name": "调整后", "values": after},
    ]}
    slots = {"subtitle": "甲站下降，其余两站增加", "units": "件", "category_label": "工位",
             "total_label": "合计变动", "source": "独立试点示例数据。"}
    layouts = [
        page(1, "template", "工位试点对照", template_id="blue-purple.chart", slots=slots, data=data,
             notes="甲站调整后为 {{value:调整后|甲站}} 件。"),
        page(2, "template", "工位差异复核", template_id="blue-yellow.chart", data=data,
             slots={**slots, "chart_caption": "变动（件）", "table_caption": "两版数值（件）", "change_label": "变化"}),
    ]
    path = tmp_path / "content.json"
    path.write_text(json.dumps({"version": 1, "pages": layouts}, ensure_ascii=False), encoding="utf-8")
    recipes.expand(tmp_path, path)
    state = json.loads((tmp_path / "recipe-state.json").read_bytes())
    assert set(state["template_sources"]) == {
        "manifest.json", "blue-purple/chart.xml", "blue-purple/chart.slots.json",
        "blue-yellow/chart.xml", "blue-yellow/chart.slots.json",
    }
    assert state["pages"]["1"]["template_id"] == "blue-purple.chart"
    assert state["pages"]["1"]["data_sha256"] == state["pages"]["2"]["data_sha256"]
    paired, delta = (ET.parse(slide(tmp_path, number)) for number in (1, 2))
    assert [node.text for node in paired.findall(".//s:dim2/s:chartField", SML)] == ["37,46,58", "24,51,62"]
    assert delta.findtext(".//s:dim2/s:chartField", namespaces=SML) == "-13,5,4"
    assert delta.findtext(".//s:tr[2]/s:td[2]/s:content/s:p", namespaces=SML) == "37"
    assert delta.findtext(".//s:tr[2]/s:td[4]/s:content/s:p", namespaces=SML) == "−13"
    assert paired.findtext(".//s:note/s:content/s:p", namespaces=SML) == "甲站调整后为 24 件。"
    assert "晴汐" not in slide(tmp_path, 1).read_text(encoding="utf-8")
    assert "五月" not in slide(tmp_path, 2).read_text(encoding="utf-8")

    recipes.validate_expansion(tmp_path)
    schema = library / "blue-yellow/chart.slots.json"
    schema.write_bytes(schema.read_bytes() + b"\n")
    with pytest.raises(ValueError, match="native template blue-yellow/chart.slots.json drifted"):
        recipes.validate_expansion(tmp_path)


def test_native_template_rejects_unregistered_ids_and_data_overflow_before_writing(tmp_path, recipes):
    slots = {"subtitle": "复核差异", "units": "件", "category_label": "工位",
             "total_label": "合计变动", "source": "独立示例。"}
    data = {"categories": ["甲", "乙", "丙", "丁"], "series": [
        {"name": "调整前", "values": [13, 16, 22, 24]}, {"name": "调整后", "values": [11, 15, 28, 27]},
    ]}
    entries = [
        page(1, "template", "差异核对", template_id="reference.preview", slots={}),
        page(2, "template", "四组选项", template_id="blue-purple.chart", slots=slots, data=data),
        page(3, "template", "样件复盘", template_id="blue-yellow.cover", slots={}),
    ]
    with pytest.raises(recipes.ExpansionError) as failure:
        recipes.expand(tmp_path, author(tmp_path, entries))
    assert {(issue["page"], issue["field"]) for issue in failure.value.errors} == {
        (1, "template_id"), (2, "data"), (3, "media"),
    }
    assert "exactly 3 categories" in str(failure.value)
    assert not (tmp_path / "slides").exists() and not (tmp_path / "recipe-state.json").exists()


@pytest.mark.parametrize("location", ["content", "root", "tail"])
def test_native_template_rejects_literal_notes_before_writing(tmp_path, recipes, monkeypatch, location):
    adapter = recipes.native_template_adapter
    library = tmp_path / "library"
    shutil.copytree(adapter.ROOT, library)
    monkeypatch.setattr(adapter, "ROOT", library)
    template = library / "blue-yellow" / "rules.xml"
    root = ET.parse(template)
    note = root.find("s:note", SML)
    content = note.find("s:content", SML)
    if location == "content":
        content.text = "旧样张讲稿"
    elif location == "root":
        note.text = "旧样张讲稿"
    else:
        content.tail = "旧样张讲稿"
    root.write(template, encoding="utf-8", xml_declaration=True)

    schema = json.loads((library / "blue-yellow" / "rules.slots.json").read_bytes())
    slots = {key: "示" for key in schema["slots"]}
    slots["window_value"] = "4"
    candidate = page(1, "template", "工位核对", template_id="blue-yellow.rules", slots=slots,
                     notes="当前任务的讲稿。")
    with pytest.raises(recipes.ExpansionError, match="must have an empty notes container") as failure:
        recipes.expand(tmp_path, author(tmp_path, [candidate]))
    assert failure.value.errors[0]["field"] == "template_id"
    assert not (tmp_path / "slides").exists() and not (tmp_path / "recipe-state.json").exists()


def test_body_wrap_preserves_chinese_punctuation_and_number_units(tmp_path, recipes):
    evidence_text = "材料审核以收到完整合同和附件为准，后续实地复核涉及新增104万元。"
    step_text = "按审批日期逐笔登记，后续差额142公斤。"
    pages = [
        page(1, "evidence", "材料须逐笔复核", items=[pair("金额汇总", evidence_text)]),
        page(2, "process", "后续审核顺序", steps=[
            pair("确认资料", "核验所有资料。"), pair("入库登记", step_text),
            pair("检查差异", "核对结果（保留正式记录）。"), pair("提交汇总", "及时通知申请方。"),
        ]),
    ]
    inputs = author(tmp_path, pages)
    recipes.expand(tmp_path, inputs)
    for page_number, source, amount in ((1, evidence_text, "104万元"), (2, step_text, "142公斤")):
        root = ET.parse(slide(tmp_path, page_number)).getroot()
        bodies = [([node.text or "" for node in content.findall("s:p", SML)])
                  for content in root.findall(".//s:content[@wrap='false']", SML)]
        lines = next(lines for lines in bodies if "".join(lines) == source)
        assert len(lines) > 1 and any(amount in line for line in lines)
        assert all(line.strip()[0] not in "，。）》】、；" and line.strip()[-1] not in "（《【" for line in lines)

    previous = slide(tmp_path, 2).read_bytes()
    pages[1]["steps"][1]["body"] = "报送跨部门变动材料后再以归档记录核对结果。" * 20
    author(tmp_path, pages)
    with pytest.raises(ValueError, match=r"steps\[1\].body exceeds text capacity"):
        recipes.expand(tmp_path, inputs)
    assert slide(tmp_path, 2).read_bytes() == previous


def test_chart_value_labels_require_axis_room_without_changing_explicit_bounds(tmp_path, recipes):
    amount = {"categories": ["甲", "乙"], "series": [{"name": "变化量", "values": [128, -37]}]}
    entry = chart(data=amount, show_values=True)
    inputs = author(tmp_path, [entry])
    recipes.expand(tmp_path, inputs)
    generated = slide(tmp_path, 1)
    previous = generated.read_bytes()

    def axis_bounds():
        axis = ET.parse(generated).find(".//s:chartAxis[@type='y']", SML)
        return int(axis.get("min")), int(axis.get("max"))

    lower, upper = axis_bounds()
    assert -37 - lower >= 0.08 * (upper - lower) and upper - 128 >= 0.08 * (upper - lower)
    entry["axis"] = {"min": -41, "max": 130}
    author(tmp_path, [entry])
    with pytest.raises(ValueError, match="axis leaves too little room for value labels"):
        recipes.expand(tmp_path, inputs)
    assert generated.read_bytes() == previous
    entry["axis"] = {"min": -60, "max": 155}
    author(tmp_path, [entry])
    recipes.expand(tmp_path, inputs)
    assert axis_bounds() == (-60, 155)


def test_csv_refresh_rebinds_chart_notes_and_signals_review(tmp_path, recipes):
    data = tmp_path / "records.csv"
    rows = [["区间", "记录值", "场景", "纳入"], ["甲期", 50, "合计", "是"], ["甲期", 55, "合计", "是"],
            ["乙期", -5, "合计", "是"], ["甲期", 999, "合计", "否"], ["甲期", 10, "对照", "是"],
            ["乙期", 8, "对照", "是"]]

    def write_csv():
        with data.open("w", newline="", encoding="utf-8-sig") as stream:
            csv.writer(stream).writerows(rows)

    write_csv()
    ref = {"path": data.name, "category": "区间", "value": "记录值", "series": "场景", "filter": {"纳入": ["是"]}}
    content_page = chart(data_ref=ref, notes="观察值为 {{value:合计|甲期}}。",
                         takeaway="甲期 Observed {{value:合计|甲期}}。",
                         stat={"value": "{{value:合计|甲期}}", "label": "甲期净额"})
    inputs = author(tmp_path, [content_page])
    with pytest.raises(ValueError, match="duplicate CSV chart cell"):
        recipes.expand(tmp_path, inputs)
    assert not slide(tmp_path, 1).exists()
    ref["aggregate"] = "sum"
    author(tmp_path, [content_page])
    assert recipes.expand(tmp_path, inputs)["semantic_review_pages"] == []
    assert "观察值为 105。" in slide(tmp_path, 1).read_text(encoding="utf-8")
    assert recipes.validate_expansion(tmp_path)[data] == data.read_bytes()

    rows[2][1] = 75
    write_csv()
    with pytest.raises(ValueError, match="records.csv drifted"):
        recipes.validate_expansion(tmp_path)
    summary = recipes.expand(tmp_path, inputs)
    assert summary["semantic_review_pages"] == [1]
    compiled = slide(tmp_path, 1).read_text(encoding="utf-8")
    assert "观察值为 125。" in compiled and "<p>125</p>" in compiled and "Observed 125。" in compiled
    assert "105" not in compiled
    state = tmp_path / "recipe-state.json"
    state_before = state.read_bytes()
    assert recipes.expand(tmp_path, inputs)["semantic_review_pages"] == [1]
    assert state.read_bytes() == state_before


def test_overflow_and_invalid_data_keep_previous_xml_and_state(tmp_path, recipes):
    data = {"categories": ["一期", "二期"], "series": [{"name": "净额", "values": [105, -5]}]}
    pages = [page(1, "cover", "交付报告"), chart(2, data=data)]
    input_file = author(tmp_path, pages)
    recipes.expand(tmp_path, input_file)
    tracked = [slide(tmp_path, 1), slide(tmp_path, 2), tmp_path / "recipe-state.json"]
    previous = {path: path.read_bytes() for path in tracked}

    pages[0]["title"] = "更新后的交付报告"
    pages[1]["source"] = "超长来源" * 800
    author(tmp_path, pages)
    with pytest.raises(ValueError, match="source exceeds text capacity"):
        recipes.expand(tmp_path, input_file)
    assert all(path.read_bytes() == content for path, content in previous.items())
    with pytest.raises(ValueError, match="content.json drifted"):
        recipes.validate_expansion(tmp_path)

    pages[1].pop("source")
    pages[1]["axis"] = {"min": 0, "max": 100}
    author(tmp_path, pages)
    with pytest.raises(ValueError, match="axis must.*enclosing zero and all chart values"):
        recipes.expand(tmp_path, input_file)
    assert all(path.read_bytes() == content for path, content in previous.items())
    pages[1].pop("axis")
    data["series"][0]["values"] = [105]
    author(tmp_path, pages)
    with pytest.raises(ValueError, match="values for '净额'.*2–2 items"):
        recipes.expand(tmp_path, input_file)
    pages[1] = chart(2, data_ref={"path": "../outside.csv"})
    author(tmp_path, pages)
    with pytest.raises(ValueError, match="deck-relative data path"):
        recipes.expand(tmp_path, input_file)


def test_free_sml_and_explicit_promotion_follow_source_ownership(tmp_path, recipes):
    free = slide(tmp_path, 2)
    free.parent.mkdir()
    original_free = '<slide xmlns="https://www.larkoffice.com/sml/2.0" id="physical-source"/>'
    free.write_text(original_free, encoding="utf-8")
    pages = [page(1, "cover", "研究项目"), {"page": 2, "id": "custom", "recipe": "free"}]
    inputs = author(tmp_path, pages)
    assert recipes.expand(tmp_path, inputs)["managed_pages"] == [1]
    assert free.read_text(encoding="utf-8") == original_free
    free.write_text(original_free.replace("physical-source", "free-edit"), encoding="utf-8")
    assert free not in recipes.validate_expansion(tmp_path)

    generated = slide(tmp_path, 1)
    pristine = generated.read_bytes()
    generated.write_bytes(pristine.replace(b'topic-1', b'changed'))
    with pytest.raises(ValueError, match="slide_01.xml drifted"):
        recipes.validate_expansion(tmp_path)
    with pytest.raises(ValueError, match="restore the generated XML"):
        recipes.expand(tmp_path, inputs)
    check = run("dsl", "check", generated)
    assert check.returncode != 0 and "slide_01.xml drifted" in check.stderr
    generated.write_bytes(pristine)

    pages[0] = {"page": 1, "id": "topic-1", "recipe": "free"}
    author(tmp_path, pages)
    assert recipes.expand(tmp_path, inputs)["managed_pages"] == []
    generated.write_bytes(pristine.replace(b'topic-1', b'free-edit-1'))
    assert recipes.validate_expansion(tmp_path) == {}

    pages[0] = page(1, "cover", "重新启用配方")
    author(tmp_path, pages)
    with pytest.raises(ValueError, match="explicit replace_sha256 is required"):
        recipes.expand(tmp_path, inputs)
    pages[0]["replace_sha256"] = sha256(generated.read_bytes()).hexdigest()
    author(tmp_path, pages)
    assert recipes.expand(tmp_path, inputs)["managed_pages"] == [1]


def test_bound_expansion_requires_dispatch_revision_and_approved_title(tmp_path, recipes):
    binding = recipes.outline_binding
    old_revision = freeze_outline(tmp_path, binding, "旧版项目报告")
    inputs = author(tmp_path, [page(1, "cover", "旧版项目报告")])
    with pytest.raises(ValueError, match="explicit, matching"):
        recipes.expand(tmp_path, inputs)
    recipes.expand(tmp_path, inputs, old_revision)
    generated = slide(tmp_path, 1)
    original = generated.read_bytes()
    new_revision = freeze_outline(tmp_path, binding, "新版项目报告")
    with pytest.raises(ValueError, match="explicit, matching"):
        recipes.expand(tmp_path, inputs, old_revision)
    with pytest.raises(ValueError, match="title differs from the approved outline"):
        recipes.expand(tmp_path, inputs, new_revision)
    assert generated.read_bytes() == original
    author(tmp_path, [page(1, "cover", "新版项目报告")])
    recipes.expand(tmp_path, inputs, new_revision)
    captured = {generated: generated.read_bytes()}
    assert binding.validate_bound_pages(tmp_path, captured, complete=True)["revision"] == new_revision
    assert recipes.validate_expansion(tmp_path, captured=captured)
    with pytest.raises(ValueError, match="slide_01.xml drifted"):
        recipes.validate_expansion(tmp_path, captured={generated: original})


def test_promotion_does_not_rebind_an_old_recipe_page_after_outline_changes(tmp_path, recipes):
    binding = recipes.outline_binding
    original_title, reviewed_title = "旧版项目报告", "新纲要项目报告"
    first_revision = freeze_outline(tmp_path, binding, original_title)
    inputs = author(tmp_path, [page(1, "cover", original_title)])
    recipes.expand(tmp_path, inputs, first_revision)
    generated = slide(tmp_path, 1)
    old_page = generated.read_bytes()
    state = tmp_path / "recipe-state.json"
    old_state = state.read_bytes()
    new_revision = freeze_outline(tmp_path, binding, reviewed_title)
    author(tmp_path, [{"page": 1, "id": "topic-1", "recipe": "free"}])

    promotion = run("recipes", "expand", tmp_path, "--input", inputs, "--binding-revision", new_revision)
    assert promotion.returncode != 0 and "submit the reviewed XML" in json.loads(promotion.stderr)["error"]
    assert generated.read_bytes() == old_page and state.read_bytes() == old_state
    assert binding.read_binding(tmp_path)["page_sha256"] == {}

    staged = tmp_path / "reviewed.xml"
    staged.write_bytes(old_page.replace(original_title.encode(), reviewed_title.encode()))
    submitted = run("dsl", "bind-page", tmp_path, "--pages", 1, "--page-source", staged,
                    "--binding-revision", new_revision)
    assert submitted.returncode == 0, submitted.stderr
    accepted = binding.read_binding(tmp_path)
    assert recipes.expand(tmp_path, inputs, new_revision)["managed_pages"] == []
    assert binding.read_binding(tmp_path) == accepted
    assert generated.read_bytes() == staged.read_bytes()
    assert recipes.validate_expansion(tmp_path) == {}

    result = run("dsl", "build", tmp_path)
    assert result.returncode == 0, result.stderr
    with zipfile.ZipFile(tmp_path / "presentation.pptx") as archive:
        first = read_xml(archive, "ppt/slides/slide1.xml")
        titles = [node.text for node in first.iter(f"{DRAWING}t")]
        assert reviewed_title in titles and original_title not in titles


def test_interrupted_bound_recipe_expansion_retries_only_when_page_matches_current_content(tmp_path, monkeypatch, recipes):
    binding = recipes.outline_binding
    title = "项目方案"
    revision = freeze_outline(tmp_path, binding, title)
    inputs = author(tmp_path, [page(1, "cover", title, notes="原备注")])
    recipes.expand(tmp_path, inputs, revision)
    generated = slide(tmp_path, 1)
    state = tmp_path / "recipe-state.json"
    old_state = state.read_bytes()
    old_binding = binding.read_binding(tmp_path)
    author(tmp_path, [page(1, "cover", title, notes="新版备注")])

    def fail_write(path, _data):
        assert path == state
        raise OSError("simulated recipe metadata interruption")

    with monkeypatch.context() as patch:
        patch.setattr(recipes, "_atomic_write", fail_write)
        with pytest.raises(OSError, match="simulated recipe metadata interruption"):
            recipes.expand(tmp_path, inputs, revision)

    interrupted_page = generated.read_bytes()
    assert "新版备注" in interrupted_page.decode("utf-8")
    assert state.read_bytes() == old_state and binding.read_binding(tmp_path) == old_binding
    assert run("dsl", "build", tmp_path).returncode != 0

    generated.write_bytes(interrupted_page.replace("新版备注".encode(), "手改内容".encode()))
    rejected = run("recipes", "expand", tmp_path, "--input", inputs, "--binding-revision", revision)
    assert rejected.returncode != 0 and "restore the generated XML" in json.loads(rejected.stderr)["error"]
    assert state.read_bytes() == old_state and binding.read_binding(tmp_path) == old_binding

    generated.write_bytes(interrupted_page)
    retried = run("recipes", "expand", tmp_path, "--input", inputs, "--binding-revision", revision)
    assert retried.returncode == 0, retried.stderr
    assert generated.read_bytes() == interrupted_page
    assert binding.read_binding(tmp_path)["page_sha256"] == {"1": sha256(interrupted_page).hexdigest()}
    assert recipes.validate_expansion(tmp_path)
    built = run("dsl", "build", tmp_path)
    assert built.returncode == 0, built.stderr
