"""Check actual Word packages produced by both documented creation routes."""

import importlib.util
import json
from pathlib import Path
import re
import shutil
import subprocess

import pytest

pytest.importorskip("docx")
from docx import Document
from docx.enum.style import WD_STYLE_TYPE
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml.ns import qn


SKILL = Path(__file__).resolve().parents[1] / "box_agent/skills/document-skills/docx"
TITLE = "业务与地理多元化指标说明 / Diversification"
BODY = "中文宋体；English Times New Roman；business_count = 3。保留 < 与 &。"
FONT_NAMES = {
    "ascii": "Times New Roman",
    "hAnsi": "Times New Roman",
    "eastAsia": "宋体",
    "cs": "Times New Roman",
}


@pytest.fixture(params=["simple", "complex"], scope="module")
def styled_document(request, tmp_path_factory):
    folder = tmp_path_factory.mktemp(f"word-{request.param}")
    output = folder / "样式检查.docx"
    if request.param == "simple":
        spec = importlib.util.spec_from_file_location(
            "create_simple_docx", SKILL / "scripts/create_simple_docx.py"
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        module.create_document({"title": TITLE, "paragraphs": [BODY]}, output)
    else:
        node = shutil.which("node")
        if node is None:
            pytest.skip("Node runtime is not installed")
        resolved = subprocess.run(
            [node, "-p", "require.resolve('docx')"],
            capture_output=True, text=True, timeout=10,
        )
        if resolved.returncode:
            pytest.skip("The managed docx Node dependency is not available")
        guide = (SKILL / "docx-js.md").read_text(encoding="utf-8")
        script = re.search(r"```javascript\n(.*?)\n```", guide, re.S).group(1)
        children = [
            f"new Paragraph({{ heading: HeadingLevel.TITLE, children: [new TextRun({json.dumps(TITLE)})] }})",
            f"new Paragraph({json.dumps(BODY)})",
            *[
                "new Paragraph({ "
                + (f"heading: HeadingLevel.HEADING_{level}" if level <= 6 else f"style: 'Heading{level}'")
                + f", children: [new TextRun('第{level}级标题 / Heading {level}')] }})"
                for level in range(1, 10)
            ],
            "new TableOfContents('目录 / Contents', { headingStyleRange: '1-3' })",
            "new Table({ columnWidths: [4680], rows: [new TableRow({ children: [new TableCell({ width: { size: 4680, type: WidthType.DXA }, children: [new Paragraph('表格内容 / Table content')] })] })] })",
        ]
        script = script.replace("[/* content */]", "[" + ",\n".join(children) + "]")
        script = script.replace(
            'fs.writeFileSync("doc.docx", buffer)',
            f"fs.writeFileSync({json.dumps(str(output))}, buffer)",
        )
        # The bundled helper must also work when the user's workspace is ESM.
        (folder / "package.json").write_text('{"type":"module"}', encoding="utf-8")
        script_path = folder / "create-word.cjs"
        script_path.write_text(script, encoding="utf-8")
        result = subprocess.run(
            [node, str(script_path), str(SKILL / "scripts/default_styles.cjs")],
            cwd=folder, capture_output=True, text=True, timeout=20,
        )
        assert result.returncode == 0, result.stderr
    return request.param, Document(output)


def test_word_preserves_text_and_complex_document_structure(styled_document):
    route, document = styled_document
    assert [p.text for p in document.paragraphs[:2]] == [TITLE, BODY]
    assert document.paragraphs[0].style.style_id == "Title"
    if route == "simple":
        assert len(document.paragraphs) == 2
        assert not document.tables
    else:
        assert document.tables[0].cell(0, 0).text == "表格内容 / Table content"
        instructions = document.element.xpath(".//w:instrText")
        assert any('TOC' in item.text and '1-3' in item.text for item in instructions)
        for level, paragraph in enumerate(document.paragraphs[2:11], 1):
            assert paragraph.style.style_id == f"Heading{level}"


def test_word_document_defaults_use_explicit_chinese_and_latin_fonts(styled_document):
    _, document = styled_document
    fonts = document.styles.element.xpath("./w:docDefaults/w:rPrDefault/w:rPr/w:rFonts")[0]
    assert {key: fonts.get(qn(f"w:{key}")) for key in FONT_NAMES} == FONT_NAMES
    assert not any("theme" in key.lower() for key in fonts.attrib)


@pytest.mark.parametrize(
    ("name", "size", "before", "after"),
    [
        ("Normal", 12, 0, 6),
        ("Title", 22, 0, 18),
        ("Heading 1", 16, 18, 8),
        ("Heading 2", 14, 12, 6),
        *[(f"Heading {level}", 12, 8, 4) for level in range(3, 10)],
    ],
)
def test_word_styles_have_consistent_fonts_black_text_and_spacing(
    styled_document, name, size, before, after
):
    _, document = styled_document
    # Libraries use different display-name casing for built-in headings.
    # Read by the actual OOXML style ID, without a name/locale translation.
    style_id = name.replace(" ", "")
    style = document.styles.get_by_id(style_id, WD_STYLE_TYPE.PARAGRAPH)
    assert style is not None and style.style_id == style_id
    definitions = document.styles.element.xpath(f'./w:style[@w:styleId="{style.style_id}"]')
    assert len(definitions) == 1, f"duplicate style definition: {style.style_id}"
    fonts = style.element.xpath("./w:rPr/w:rFonts")[0]
    assert {key: fonts.get(qn(f"w:{key}")) for key in FONT_NAMES} == FONT_NAMES
    assert not any("theme" in key.lower() for key in fonts.attrib)
    color = style.element.xpath("./w:rPr/w:color")[0]
    assert dict(color.attrib) == {qn("w:val"): "000000"}
    assert style.font.size.pt == size
    assert style.font.bold == (name != "Normal")
    assert style.font.italic is False
    paragraph = style.paragraph_format
    assert paragraph.space_before.pt == before
    assert paragraph.space_after.pt == after
    assert paragraph.line_spacing == 1.5
    assert paragraph.keep_with_next == (name != "Normal")
    assert paragraph.alignment == (
        WD_ALIGN_PARAGRAPH.CENTER if name == "Title" else WD_ALIGN_PARAGRAPH.LEFT
    )
    assert not style.element.xpath("./w:pPr/w:pBdr")
    if name.startswith("Heading "):
        outline = style.element.xpath("./w:pPr/w:outlineLvl")[0]
        assert outline.get(qn("w:val")) == str(int(name.split()[1]) - 1)
