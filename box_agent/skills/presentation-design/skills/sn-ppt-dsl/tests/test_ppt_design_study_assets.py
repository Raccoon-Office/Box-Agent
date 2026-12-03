"""Executable design assets retain editable content when filled with new inputs."""
from copy import deepcopy
import base64
import importlib.util
import json
from pathlib import Path
import re
import subprocess
import sys
from zipfile import ZipFile
import xml.etree.ElementTree as ET

import pytest

ROOT = Path(__file__).resolve().parents[6] / "box_agent/skills/presentation-design/skills/sn-ppt-dsl"
SCRIPTS = ROOT / "scripts"
LIBRARY = ROOT / "assets/native-templates"
NS = {"s": "https://www.larkoffice.com/sml/2.0"}
A = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
P = "{http://schemas.openxmlformats.org/presentationml/2006/main}"
IDS = {"ledger-study.cover", "ledger-study.monthly-compare", "ledger-study.baseline-exceptions",
       "thermal-study.thresholds", "thermal-study.fallback", "thermal-study.decisions"}


@pytest.fixture
def recipes(monkeypatch):
    monkeypatch.syspath_prepend(str(SCRIPTS))
    spec = importlib.util.spec_from_file_location("design_asset_recipe_test", SCRIPTS / "recipes.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def demo(tmp_path, families=("ledger-study", "thermal-study"), template_ids=None):
    assets = tmp_path / "assets"
    assets.mkdir()
    (assets / "hero-assembly.png").write_bytes(base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+X2ioAAAAASUVORK5CYII="))
    (assets / "sources.json").write_text(json.dumps([
        {"file": "hero-assembly.png", "origin": "user_provided", "role": "scene_illustration"}]), encoding="utf-8")
    pages = []
    for family in families:
        for entry in json.loads((LIBRARY / family / "sample-pages.json").read_text(encoding="utf-8"))["pages"]:
            if template_ids is not None and entry['template_id'] not in template_ids:
                continue
            page = deepcopy(entry)
            page["page"] = len(pages) + 1
            if "media" in page:
                page["media"]["caption"] = "验证素材"
            pages.append(page)
    value = {"version": 1, "pages": pages}
    path = tmp_path / "content.json"
    path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
    return path, value


def test_all_design_assets_are_registered_and_compile_to_native_content(tmp_path, recipes):
    catalog = recipes.native_template_adapter.catalog()
    assert IDS <= {item["template_id"] for item in catalog}
    assert len(catalog) == len({item["template_id"] for item in catalog})
    path, data = demo(tmp_path)
    result = recipes.produce(tmp_path, path)
    assert result["ok"]
    state = json.loads((tmp_path / "recipe-state.json").read_text(encoding="utf-8"))
    assert {item["template_id"] for item in state["pages"].values()} == IDS
    for page in data["pages"]:
        template = recipes.native_template_adapter.load(page["template_id"], {})
        tokens = set(re.findall(rb"\{\{([a-z][a-z0-9_]*)\}\}", template.raw))
        assert set(template.schema["slots"]) <= {token.decode() for token in tokens}
        source = (tmp_path / "slides" / f'slide_{page["page"]:02}.xml').read_bytes()
        assert b"{{" not in source
        root = ET.fromstring(source)
        assert [part.text for part in root.findall("s:note/s:content/s:p", NS)] == page["notes"]
        ids = [node.get("id") for node in root.iter() if node.get("id")]
        assert len(ids) == len(set(ids))
    with ZipFile(tmp_path / "presentation.pptx") as package:
        assert len([name for name in package.namelist() if re.fullmatch(r"ppt/slides/slide\d+\.xml", name)]) == 6
        assert len([name for name in package.namelist() if re.fullmatch(r"ppt/charts/chart\d+\.xml", name)]) == 1
        assert len([name for name in package.namelist() if name.startswith("ppt/embeddings/") and name.endswith(".xlsx")]) == 1
        for number in range(1, 7):
            native = ET.fromstring(package.read(f"ppt/slides/slide{number}.xml"))
            assert len(list(native.iter(f"{P}sp"))) >= 10
            assert len(list(native.iter(f"{P}pic"))) == (1 if number == 1 else 0)


def test_changed_matrix_recomputes_totals_deltas_and_sign_colors_without_old_values(tmp_path, recipes):
    path, data = demo(tmp_path)
    recipes.expand(tmp_path, path)
    old_pages = {p.name: p.read_bytes() for p in (tmp_path / "slides").glob("*.xml")}
    page = data["pages"][1]
    page["title"] = "新旧工位记录对照"
    page["data"] = {"categories": ["甲站", "乙站", "丙站"], "series": [
        {"name": "原记录", "values": [37, 46, 58]}, {"name": "新记录", "values": [24, 51, 62]}]}
    page["slots"].update(subtitle="三处工位变更示例", category_label="工位", units="件",
                         total_label="三处合计（件）", delta_label="各处差值（件）",
                         caution="用于数据替换验证。", source="合成验证数据")
    page["notes"] = ["甲站减少13，乙站增加5，丙站增加4，总量由141降至137。"]
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    changed = recipes.expand(tmp_path, path)
    assert changed["semantic_review_pages"] == [2]
    root = ET.parse(tmp_path / "slides/slide_02.xml")
    values = [node.text for node in root.findall(".//s:content/s:p", NS)]
    assert {"141 → 137", "−4", "−13", "+5", "+4"} <= set(values)
    assert "811 → 814" not in values and "−10" not in values
    for number in (1, 3, 4, 5, 6):
        name = f"slide_{number:02}.xml"
        assert (tmp_path / "slides" / name).read_bytes() == old_pages[name]
    schema = json.loads((LIBRARY / "ledger-study/monthly-compare.slots.json").read_text(encoding="utf-8"))
    colors = schema["chart"]["delta_colors"]
    for value, tone in [("−13", "negative"), ("+5", "positive"), ("+4", "positive")]:
        content = next(node for node in root.findall(".//s:content", NS) if node.findtext("s:p", namespaces=NS) == value)
        assert content.get("color") == colors[tone]


def test_missing_asset_slot_is_rejected_before_any_generated_page_write(tmp_path, recipes):
    path, data = demo(tmp_path)
    del data["pages"][0]["slots"]["net_context"]
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    with pytest.raises(recipes.ExpansionError, match="net_context"):
        recipes.expand(tmp_path, path)
    assert not (tmp_path / "slides").exists()


NEW_FAMILIES = ("cobalt-poster", "wine-editorial", "lilac-orbit", "coral-cutout", "forest-atlas", "lime-ledger")
NEW_IDS = {"cobalt-poster.cover", "wine-editorial.cover", "lilac-orbit.thresholds", "coral-cutout.fallback",
           "forest-atlas.decisions", "lime-ledger.monthly-compare"}


def test_six_additional_designs_compile_with_native_media_geometry_and_notes(tmp_path, recipes):
    path, data = demo(tmp_path, NEW_FAMILIES, NEW_IDS)
    assert recipes.produce(tmp_path, path)["ok"]
    for page in data["pages"]:
        root = ET.parse(tmp_path / "slides" / f'slide_{page["page"]:02}.xml')
        assert [p.text for p in root.findall("s:note/s:content/s:p", NS)] == page["notes"]
        assert b"{{" not in ET.tostring(root.getroot())
        template = recipes.native_template_adapter.load(page["template_id"], {})
        tokens = {t.decode() for t in re.findall(rb"\{\{([a-z][a-z0-9_]*)\}\}", template.raw)}
        assert set(template.schema["slots"]) <= tokens
    with ZipFile(tmp_path / "presentation.pptx") as package:
        slides = [ET.fromstring(package.read(f"ppt/slides/slide{i}.xml")) for i in range(1, 7)]
        assert [len(list(root.iter(f"{P}pic"))) for root in slides] == [1, 1, 0, 0, 0, 0]
        assert all(len(list(root.iter(f"{P}sp"))) >= 10 for root in slides)
        assert list(slides[2].iter(f"{A}gradFill"))
        assert any(node.get("prst") == "parallelogram" for node in slides[3].iter(f"{A}prstGeom"))
        assert any(node.get("rot") for node in slides[4].iter(f"{A}xfrm"))
        assert len([name for name in package.namelist() if re.fullmatch(r"ppt/charts/chart\d+\.xml", name)]) == 1
        assert len([name for name in package.namelist() if name.startswith("ppt/embeddings/") and name.endswith(".xlsx")]) == 1


def test_lime_data_refill_updates_totals_and_preserves_other_designs(tmp_path, recipes):
    path, data = demo(tmp_path, NEW_FAMILIES, NEW_IDS)
    recipes.expand(tmp_path, path)
    before = {p.name:p.read_bytes() for p in (tmp_path / "slides").glob("*.xml")}
    page = data["pages"][-1]
    page["title"] = "三组数据\n重新核对"
    page["data"] = {"categories":["甲","乙","丙"],"series":[
        {"name":"旧值","values":[10,20,30]}, {"name":"新值","values":[14,18,35]}]}
    page["slots"]["subtitle"] = "三组新输入的合计与净差"
    page["notes"] = ["合计由60变为67；分项变化为+4、−2、+5。"]
    path.write_text(json.dumps(data,ensure_ascii=False),encoding="utf-8")
    result = recipes.expand(tmp_path, path)
    assert result["semantic_review_pages"] == [6]
    root = ET.parse(tmp_path / "slides/slide_06.xml")
    values = {p.text for p in root.findall(".//s:content/s:p", NS)}
    assert {"60 → 67", "+7", "+4", "−2", "+5"} <= values
    assert "811 → 814" not in values
    for number in range(1,6):
        name = f"slide_{number:02}.xml"
        assert (tmp_path / "slides" / name).read_bytes() == before[name]
