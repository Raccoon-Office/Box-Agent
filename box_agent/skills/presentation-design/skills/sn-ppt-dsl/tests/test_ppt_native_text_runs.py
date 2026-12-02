"""Regression checks for native SML text, table alignment and notes paragraphs."""

import os
from pathlib import Path
import subprocess
import sys
import xml.etree.ElementTree as ET
from zipfile import ZipFile


DSL = (
    Path(__file__).resolve().parents[6]
    / "box_agent/skills/presentation-design/skills/sn-ppt-dsl/scripts/dsl.py"
)
NS = {
    "a": "http://schemas.openxmlformats.org/drawingml/2006/main",
    "p": "http://schemas.openxmlformats.org/presentationml/2006/main",
}


def build(tmp_path, xml):
    source = tmp_path / "sample.xml"
    output = tmp_path / "sample.pptx"
    source.write_text(xml, encoding="utf-8")
    result = subprocess.run(
        [sys.executable, str(DSL), "build", str(source), "--output", str(output)],
        capture_output=True, encoding="utf-8", timeout=120,
        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
    )
    assert result.returncode == 0, result.stderr or result.stdout
    return output


def test_table_alignment_uses_native_anchors_without_changing_text_shape_alignment(tmp_path):
    cells = "".join(
        f'<td><content fontSize="16"{attribute}><p>{label}</p></content></td>'
        for attribute, label in (
            (' verticalAlign="top"', "Top"),
            (' verticalAlign="middle"', "Middle"),
            (' verticalAlign="bottom"', "Bottom"),
            ("", "Default"),
        )
    )
    shapes = "".join(
        f'<shape id="{align}-shape" type="text" topLeftX="{48 + index * 200}" '
        'topLeftY="40" width="180" height="80">'
        f'<content fontSize="20" verticalAlign="{align}"><p>{align}</p></content></shape>'
        for index, align in enumerate(("top", "middle", "bottom"))
    )
    output = build(
        tmp_path,
        '<slide xmlns="https://www.larkoffice.com/sml/2.0"><data>'
        + shapes
        + '<table topLeftX="48" topLeftY="176" width="800" height="72"><colgroup>'
        + '<col width="200"/>' * 4
        + '</colgroup><tr height="72">' + cells + '</tr></table></data></slide>',
    )
    with ZipFile(output) as package:
        slide = ET.fromstring(package.read("ppt/slides/slide1.xml"))
    assert [cell.get("anchor") for cell in slide.findall(".//a:tcPr", NS)] == ["t", "ctr", "b", "ctr"]
    assert {
        shape.find("p:nvSpPr/p:cNvPr", NS).get("name"): shape.find("p:txBody/a:bodyPr", NS).get("anchor")
        for shape in slide.findall(".//p:sp", NS)
    } == {"top-shape": "t", "middle-shape": "ctr", "bottom-shape": "b"}


def paragraphs(body):
    return ["".join(t.text or "" for t in row.findall(".//a:t", NS)) for row in body.findall("a:p", NS)]


def test_rich_runs_lists_and_notes_keep_their_native_paragraph_boundaries(tmp_path):
    rich = '<p>正文<strong>粗体</strong>和<em>斜体</em></p>'
    bullet = '<ul><li><p>先<strong>核对</strong></p></li><li><p>再<em>交付</em></p></li></ul>'
    notes = (
        '<note><content><p>第一段 &amp; 引用 &lt;字段&gt;。</p>'
        '<p>第二段。<br/>同段换行。</p></content></note>'
    )
    legacy_notes = '<note><content><p>旧式第一段。\n\n旧式第二段。</p></content></note>'
    output = build(
        tmp_path,
        '<presentation xmlns="https://www.larkoffice.com/sml/2.0" width="960" height="540">'
        '<slide><data><shape id="rich" type="text" topLeftX="48" topLeftY="44" '
        'width="864" height="350"><content fontSize="24" verticalAlign="top">'
        + rich + bullet + '<p>另一个段落。</p></content></shape></data>'
        + notes + '</slide><slide><data><shape type="text" topLeftX="48" topLeftY="44" '
        'width="864" height="90"><content fontSize="24"><p>讲稿的旧格式</p></content></shape></data>'
        + legacy_notes + '</slide></presentation>',
    )
    with ZipFile(output) as package:
        slide = ET.fromstring(package.read("ppt/slides/slide1.xml"))
        body = slide.find(".//p:sp/p:txBody", NS)
        assert paragraphs(body) == ["正文粗体和斜体", "• 先核对", "• 再交付", "另一个段落。"]
        assert all(len(para.findall("a:pPr", NS)) == 1 for para in body.findall("a:p", NS))
        runs = {r.findtext("a:t", namespaces=NS): r.find("a:rPr", NS) for r in body.findall(".//a:r", NS)}
        assert runs["粗体"].get("b") == "1" and runs["斜体"].get("i") == "1"
        assert runs["核对"].get("b") == "1" and runs["交付"].get("i") == "1"
        for number, expected in (
            (1, ["第一段 & 引用 <字段>。", "第二段。同段换行。"]),
            (2, ["旧式第一段。", "旧式第二段。"]),
        ):
            notes_page = ET.fromstring(package.read(f"ppt/notesSlides/notesSlide{number}.xml"))
            shape_by_type = {
                placeholder.get("type"): shape
                for shape in notes_page.findall(".//p:sp", NS)
                if (placeholder := shape.find("p:nvSpPr/p:nvPr/p:ph", NS)) is not None
            }
            body = shape_by_type["body"].find("p:txBody", NS)
            assert paragraphs(body) == expected
            if number == 1:
                assert len(body.findall("a:p/a:br", NS)) == 1
            assert paragraphs(shape_by_type["sldNum"].find("p:txBody", NS)) == [str(number)]


def test_notes_keep_lists_between_plain_paragraphs_and_soft_breaks_inside_list_items(tmp_path):
    output = build(
        tmp_path,
        '<slide xmlns="https://www.larkoffice.com/sml/2.0">'
        '<data><shape type="text" topLeftX="48" topLeftY="44" width="864" height="90">'
        '<content fontSize="24"><p>讲稿回读</p></content></shape></data>'
        '<note><content><p>开场。</p>'
        '<ul><li><p>证据<strong>保留</strong>。<br/>同一条证据的补充。</p></li></ul>'
        '<ol><li><p>先核对材料。</p></li><li><p>再确认结论。</p></li></ol>'
        '<p>收束。</p></content></note></slide>',
    )
    with ZipFile(output) as package:
        notes_page = ET.fromstring(package.read("ppt/notesSlides/notesSlide1.xml"))
    body = next(
        shape.find("p:txBody", NS)
        for shape in notes_page.findall(".//p:sp", NS)
        if (placeholder := shape.find("p:nvSpPr/p:nvPr/p:ph", NS)) is not None
        and placeholder.get("type") == "body"
    )
    assert paragraphs(body) == ["开场。", "证据保留。同一条证据的补充。", "先核对材料。", "再确认结论。", "收束。"]
    rows = body.findall("a:p", NS)
    assert [len(row.findall("a:br", NS)) for row in rows] == [0, 1, 0, 0, 0]
