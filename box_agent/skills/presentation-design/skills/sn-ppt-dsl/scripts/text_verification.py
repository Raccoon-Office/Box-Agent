"""逐页核对实际渲染文字，保留数字、单位和拼音的验收范围。"""

from collections import Counter
import re
import unicodedata
import xml.etree.ElementTree as ET
import zipfile


NS = {"a": "http://schemas.openxmlformats.org/drawingml/2006/main"}
_DATE_START = r"(?<![0-9.+-])([0-9]{4})"
_DATE_END = r"([0-9]{2})(?![0-9]|[+.,-][0-9]|[%‰])"
_ISO_DATE = re.compile(_DATE_START + r"-([0-9]{2})-" + _DATE_END)
# Allow one line break after a hyphen or a line containing only that hyphen.
# A new line beginning with -03 is still a signed value, not a date separator.
_OFFICE_DATE_SEPARATOR = r"(?:[ \t]*-[ \t]*(?:\r?\n[ \t]*)?|[ \t]*\r?\n[ \t]*-[ \t]*\r?\n[ \t]*)"
_OFFICE_ISO_DATE = re.compile(
    _DATE_START + _OFFICE_DATE_SEPARATOR + r"([0-9]{2})" + _OFFICE_DATE_SEPARATOR + _DATE_END,
)


def normalized(value: str) -> str:
    """换行和等价 Unicode 编码不构成内容缺失。"""
    value = unicodedata.normalize("NFKC", value).replace("\u2212", "-")
    return "".join(char for char in value if not char.isspace() and unicodedata.category(char) != "Cf")


def numeric_tokens(value: str, *, allow_spaced_signs: bool = False,
                   allow_adjacent_signs: bool = True) -> Counter:
    value = unicodedata.normalize("NFKC", value).replace("\u2212", "-")
    # A sign starts a token even if PDF extraction joins adjacent numeric objects.
    # Office can insert one inline space after the sign, but columns and lines stay separate.
    sign = r"[-+] ?" if allow_spaced_signs else r"[-+]"
    number = r"\d+(?:[.,]\d+)*(?:\s*[%‰])?"
    prefix = rf"(?:{sign}|(?<![0-9.]))" if allow_adjacent_signs else rf"(?<![0-9.])(?:{sign})?"
    return Counter(normalized(item) for item in re.findall(prefix + number, value))


def _office_iso_dates(blocks: list[str], rendered: str) -> tuple[str, Counter]:
    # A complete date must appear in a single expected text box or table cell.
    expected = Counter("-".join(match.groups()) for block in blocks
                       for match in _ISO_DATE.finditer(unicodedata.normalize("NFKC", block)))
    if not expected:
        return rendered, expected
    matched = Counter()

    def collapse(match: re.Match) -> str:
        value = "-".join(match.groups())
        if matched[value] < expected[value]:
            matched[value] += 1
            return value
        return match[0]

    rendered = unicodedata.normalize("NFKC", rendered)
    return _OFFICE_ISO_DATE.sub(collapse, rendered), expected - matched


def pptx_text_pages(path) -> list[list[str]]:
    """以文本框或表格单元格为单元，避免把不同对象的数字拼接。"""
    with zipfile.ZipFile(path) as archive:
        names = sorted((name for name in archive.namelist() if re.fullmatch(r"ppt/slides/slide\d+\.xml", name)),
                       key=lambda name: int(re.search(r"slide(\d+)", name).group(1)))
        pages = []
        for name in names:
            root = ET.fromstring(archive.read(name))
            blocks = []
            for body in root.iter():
                if body.tag.rsplit("}", 1)[-1] != "txBody":
                    continue
                # 段落属性没有可见文本；只取 a:t，保留富文本连续性。
                paragraphs = ["".join(node.text or "" for node in p.findall(".//a:t", NS)) for p in body.findall("a:p", NS)]
                if any(paragraphs):
                    blocks.append("\n".join(paragraphs))
            pages.append(blocks)
        return pages


def compare_rendered_pages(
    expected: list[list[str]], actual: list[str], *, allow_spaced_signs: bool = False,
) -> dict:
    """字符缺失和数值变化为错误，抽取顺序差异交给真实页面复查。"""
    if len(expected) != len(actual):
        raise ValueError(f"渲染文字页数不符：实际 {len(actual)}，预期 {len(expected)}")
    pages = []
    for page, (blocks, rendered) in enumerate(zip(expected, actual), 1):
        source = "\n".join(blocks)
        source_text, rendered_text = normalized(source), normalized(rendered)
        missing = Counter(source_text) - Counter(rendered_text)
        numeric_rendered, missing_dates = _office_iso_dates(blocks, rendered) if allow_spaced_signs else (rendered, Counter())
        missing_numbers = (
            numeric_tokens(source, allow_spaced_signs=allow_spaced_signs)
            - numeric_tokens(numeric_rendered, allow_spaced_signs=allow_spaced_signs)
        )
        # Relax a previously rejected token boundary only when the visible sequence is identical.
        if not missing_numbers and source_text != rendered_text:
            missing_numbers = (
                numeric_tokens(source, allow_spaced_signs=allow_spaced_signs, allow_adjacent_signs=False)
                - numeric_tokens(numeric_rendered, allow_spaced_signs=allow_spaced_signs, allow_adjacent_signs=False)
            )
        missing_numbers.update(missing_dates)
        fragments = [block[:100] for block in blocks if normalized(block) and normalized(block) not in rendered_text]
        pages.append({
            "page": page, "ok": not missing and not missing_numbers,
            "missing_characters": dict(missing), "missing_numeric_tokens": dict(missing_numbers),
            "risk_fragments": fragments,
        })
    return {"ok": all(page["ok"] for page in pages), "pages": pages}


def extract_pdf_pages(executable: str | None, path, *, preserve_layout: bool = False) -> list[str]:
    if not executable:
        # Some desktop Poppler bundles provide the image converter alone.
        # Read the same rendered PDF and apply the same per-page comparison.
        from pypdf import PdfReader
        options = {"extraction_mode": "layout", "layout_mode_strip_rotated": False} if preserve_layout else {}
        return [page.extract_text(**options) or "" for page in PdfReader(path).pages]
    import subprocess
    # PowerPoint PDFs need physical cell boundaries for signed values and month labels.
    mode = "-layout" if preserve_layout else "-raw"
    text = subprocess.run(
        [executable, mode, "-enc", "UTF-8", str(path), "-"],
        check=True, capture_output=True, encoding="utf-8", timeout=120,
    ).stdout
    pages = text.split("\f")
    if pages and not pages[-1].strip():
        pages.pop()
    return pages
