import importlib.util
import json
from pathlib import Path
import xml.etree.ElementTree as ET

import pytest


SCRIPTS = Path(__file__).resolve().parents[1] / "box_agent/skills/presentation-design/skills/sn-ppt-dsl/scripts"
SML = "https://www.larkoffice.com/sml/2.0"
TEMPLATE_ID = "fixture.review"


@pytest.fixture
def task(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(SCRIPTS))
    spec = importlib.util.spec_from_file_location("fixture_slot_recipes", SCRIPTS / "recipes.py")
    recipes = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(recipes)
    library = tmp_path / "library"
    library.mkdir()
    monkeypatch.setattr(recipes.native_template_adapter, "ROOT", library)
    source = {
        "id": TEMPLATE_ID, "kind": "layout", "status": "native_template",
        "source_path": "layout.xml", "slot_schema_path": "slots.json",
    }
    (library / "manifest.json").write_text(json.dumps({"entries": [source]}), encoding="utf-8")
    deck = tmp_path / "deck"
    deck.mkdir()
    return recipes, library, deck


def text_limits(chars, lines=1):
    return {"type": "text", "max_chars": chars, "max_lines": lines}


def content(parent, name, size=20):
    box = ET.SubElement(parent, "content", fontFamily="Noto Sans SC", fontSize=str(size))
    ET.SubElement(box, "p").text = "{{" + name + "}}"


def shape(body, name, width, height, size=20):
    element = ET.SubElement(body, "shape", width=str(width), height=str(height), type="text")
    content(element, name, size)
    return element


def install_layout(library, *, with_chart=False, with_optional=False):
    schema = {
        "schema": "ppt_native_template_slots_v1",
        "template_id": TEMPLATE_ID,
        "title": text_limits(6),
        "notes": {"max_paragraphs": 3, "max_chars": 100},
        "slots": {
            "short": text_limits(3),
            "single_line": text_limits(12),
            "unsafe": text_limits(20),
            "narrow": text_limits(12),
            "table_entry": text_limits(12, lines=2),
        },
    }
    slide = ET.Element("slide", xmlns=SML)
    body = ET.SubElement(slide, "data")
    shape(body, "title", 190, 40).set("id", "title")
    for key in ("short", "single_line", "unsafe"):
        shape(body, key, 240, 40)
    shape(body, "narrow", 54, 40)
    shape(body, "narrow", 54, 40)
    table = ET.SubElement(body, "table")
    columns = ET.SubElement(table, "colgroup")
    ET.SubElement(columns, "col", width="180")
    row = ET.SubElement(table, "tr", height="42")
    content(ET.SubElement(row, "td"), "table_entry")
    if with_optional:
        schema["slots"]["context"] = {**text_limits(5), "required": False}
        schema["slots"]["table_entry"]["required"] = False
        shape(body, "context", 54, 40).set("id", "context")
    if with_chart:
        schema["chart"] = {
            "type": "native_chart", "mode": "paired", "categories": 3, "input_series": 2,
            "max_category_chars": 10, "max_series_chars": 10, "value_range": [0, 999],
        }
        shape(body, "category_1", 54, 40)
        shape(body, "category_2", 54, 40)
        chart = ET.SubElement(body, "chart")
        table_data = ET.SubElement(chart, "chartData")
        dim1 = ET.SubElement(table_data, "dim1")
        ET.SubElement(dim1, "chartField", name="{{category_2}}").text = "{{category_csv}}"
        dim2 = ET.SubElement(table_data, "dim2")
        for name, values in (("series_1", "before_csv"), ("series_2", "after_csv")):
            ET.SubElement(dim2, "chartField", name="{{" + name + "}}").text = "{{" + values + "}}"
    ET.SubElement(ET.SubElement(slide, "note"), "content")
    ET.ElementTree(slide).write(library / "layout.xml", encoding="utf-8")
    (library / "slots.json").write_text(json.dumps(schema), encoding="utf-8")


def template_page():
    return {
        "page": 1, "id": "review", "recipe": "template", "template_id": TEMPLATE_ID,
        "title": "核对结果", "notes": ["保留原备注。"],
        "slots": {"short": "合格", "single_line": "一行说明", "unsafe": "可编辑",
                  "narrow": "处理", "table_entry": "复核"},
    }


def write_page(deck, page):
    path = deck / "content.json"
    path.write_text(json.dumps({"version": 1, "pages": [page]}, ensure_ascii=True), encoding="utf-8")
    return path


@pytest.mark.parametrize("existing_expansion", [False, True])
def test_one_expansion_reports_independent_slot_limits_and_fit_errors(task, monkeypatch, existing_expansion):
    recipes, library, deck = task
    install_layout(library)
    page = template_page()
    outputs = [deck / "slides" / "slide_01.xml", deck / "recipe-state.json"]
    if existing_expansion:
        recipes.expand(deck, write_page(deck, page))
        originals = [path.read_bytes() for path in outputs]

    fitted_fields = []
    original_fit = recipes._template_fit

    def record_fit(text, width, height, attributes, line_limit, field):
        fitted_fields.append(field)
        return original_fit(text, width, height, attributes, line_limit, field)

    monkeypatch.setattr(recipes, "_template_fit", record_fit)
    page["title"] = "超出允许字符的标题"
    page["slots"].update(short="超过长度", single_line="第一行\n第二行", unsafe="控制\x00字符",
                         narrow="受限宽度", table_entry="第一行\n第二行")

    with pytest.raises(recipes.ExpansionError) as error:
        recipes.expand(deck, write_page(deck, page))

    issues = error.value.errors
    assert all(issue["page"] == 1 for issue in issues)
    assert len(issues) == 6
    fields = {issue["field"]: issue["error"] for issue in issues}
    assert "6 characters" in fields["title"]
    assert "3 characters" in fields["slots.short"]
    assert "1 lines" in fields["slots.single_line"]
    assert "XML-safe" in fields["slots.unsafe"]
    assert "exceeds this native template slot" in fields["slots.narrow"]
    assert "exceeds this native template slot" in fields["slots.table_entry"]
    assert set(fitted_fields) == {"slots.narrow", "slots.table_entry"}
    if existing_expansion:
        assert [path.read_bytes() for path in outputs] == originals
    else:
        assert not any(path.exists() for path in outputs)


@pytest.mark.parametrize("field", ["data", "data_ref"])
def test_chart_derived_fit_issue_and_slot_issue_keep_their_input_fields(task, field):
    recipes, library, deck = task
    install_layout(library, with_chart=True)
    page = template_page()
    page["slots"]["short"] = "超过长度"
    data = {
        "categories": ["超出横向空间", "另一超长标签", "丙"],
        "series": [{"name": "旧", "values": [30, 40, 50]}, {"name": "新", "values": [31, 40, 49]}],
    }
    if field == "data":
        page["data"] = data
    else:
        (deck / "data.json").write_text(json.dumps(data), encoding="utf-8")
        page["data_ref"] = {"path": "data.json"}

    with pytest.raises(recipes.ExpansionError) as error:
        recipes.expand(deck, write_page(deck, page))

    issues = error.value.errors
    assert [issue["field"] for issue in issues] == ["slots.short", field, field]
    assert "exceeds this native template slot" in issues[1]["error"]
    assert "derived slot category_1" in issues[1]["error"]
    assert "derived slot category_2" in issues[2]["error"]
    assert not (deck / "slides").exists()


def test_missing_and_unknown_slots_still_reject_the_contract_before_fitting(task, monkeypatch):
    recipes, library, deck = task
    install_layout(library)
    page = template_page()
    del page["slots"]["short"]
    page["slots"]["unknown"] = "额外字段"
    monkeypatch.setattr(recipes, "_template_fit", lambda *args: pytest.fail("invalid slot contract was fitted"))

    with pytest.raises(recipes.ExpansionError) as error:
        recipes.expand(deck, write_page(deck, page))

    assert [issue["field"] for issue in error.value.errors] == ["slots.short"]
    assert "missing ['short'], unknown ['unknown']" in str(error.value)
    assert not (deck / "recipe-state.json").exists()


@pytest.mark.parametrize("omission", ["missing", "null", "empty"])
def test_optional_text_removes_only_its_shape_or_clears_the_existing_cell(task, omission):
    recipes, library, deck = task
    install_layout(library, with_optional=True)
    page = template_page()
    page["slots"]["context"] = "补充"
    output = deck / "slides" / "slide_01.xml"
    recipes.expand(deck, write_page(deck, page))
    original = ET.parse(output).getroot()
    assert original.find(".//{*}shape[@id='_tpl6-review-context']/{*}content/{*}p").text == "补充"
    assert original.find(".//{*}td/{*}content/{*}p").text == "复核"

    for name in ("context", "table_entry"):
        if omission == "missing":
            del page["slots"][name]
        else:
            page["slots"][name] = None if omission == "null" else ""
    recipes.expand(deck, write_page(deck, page))
    edited = ET.parse(output).getroot()

    original.find("./{*}data").remove(original.find(".//{*}shape[@id='_tpl6-review-context']"))
    original.find(".//{*}td/{*}content/{*}p").text = None
    assert ET.tostring(edited) == ET.tostring(original)
    assert edited.find(".//{*}td/{*}content/{*}p") is not None
    recipes.validate_expansion(deck)


@pytest.mark.parametrize(("value", "message"), [
    ("补充说明太长", "allows at most 5"),
    ("宽度不足", "exceeds this native template slot"),
    ("\x00", "XML-safe"),
    (" ", "XML-safe"),
    (False, "XML-safe"),
])
def test_nonempty_optional_text_gets_the_same_slot_validation(task, value, message):
    recipes, library, deck = task
    install_layout(library, with_optional=True)
    page = template_page()
    page["slots"]["context"] = value
    page["slots"]["short"] = "超出长度"

    with pytest.raises(recipes.ExpansionError) as error:
        recipes.expand(deck, write_page(deck, page))

    errors = {issue["field"]: issue["error"] for issue in error.value.errors}
    assert set(errors) == {"slots.short", "slots.context"}
    assert message in errors["slots.context"]
    assert not (deck / "slides").exists()
    assert not (deck / "recipe-state.json").exists()


def test_omitting_an_optional_slot_does_not_make_other_slots_optional(task):
    recipes, library, deck = task
    install_layout(library, with_optional=True)
    page = template_page()
    del page["slots"]["short"]

    with pytest.raises(recipes.ExpansionError) as error:
        recipes.expand(deck, write_page(deck, page))

    assert [issue["field"] for issue in error.value.errors] == ["slots.short"]
    assert "slots.context" not in str(error.value)
    assert not (deck / "slides").exists()
