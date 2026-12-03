"""逐页核对实际渲染文字，保留数字、单位和拼音的验收范围。"""

from collections import Counter
from hashlib import sha256
from pathlib import Path
import re
import unicodedata
import xml.etree.ElementTree as ET
import zipfile


NS = {"a": "http://schemas.openxmlformats.org/drawingml/2006/main"}


def checker_fingerprint() -> str:
    """Bind cached text decisions to the implementation that produced them."""
    return sha256(Path(__file__).read_bytes()).hexdigest()


def normalized(value: str) -> str:
    """换行和等价 Unicode 编码不构成内容缺失。"""
    value = unicodedata.normalize("NFKC", value).replace("\u2212", "-")
    return "".join(char for char in value if not char.isspace() and unicodedata.category(char) != "Cf")


_NUMERIC_RE = re.compile(r"(?<![0-9.])(?:[-+][^\S\r\n]*)?\d+(?:[.,]\d+)*(?:[^\S\r\n]*[%‰])?")
_SPACED_SIGN_NUMERIC_RE = re.compile(r"(?<![0-9.])([-+])[^\S\r\n]+(\d+(?:[.,]\d+)*(?:[^\S\r\n]*[%‰])?)")


def _normalize_numeric_source(value: str) -> str:
    # Chinese sentence punctuation remains a boundary through NFKC. ASCII
    # commas retain their numeric role in decimal-comma and thousands formats.
    value = value.replace("，", "、")
    return unicodedata.normalize("NFKC", value).replace("\u2212", "-")


def numeric_tokens(value: str) -> Counter:
    value = _normalize_numeric_source(value)
    return Counter(normalized(item) for item in _NUMERIC_RE.findall(value))


def _missing_numeric_tokens(blocks: list[str], rendered: str) -> Counter:
    expected_numbers = sum((numeric_tokens(block) for block in blocks), Counter())
    actual_numbers = numeric_tokens(rendered)
    missing = expected_numbers - actual_numbers
    if not missing:
        return missing
    # PDF extractors (e.g. pdftotext -raw or pypdf-layout) can place a standalone
    # '-' table cell and an adjacent unsigned number on the same line with spaces.
    rendered_norm = _normalize_numeric_source(rendered)
    surplus_actual = actual_numbers - expected_numbers
    source_chars = Counter(normalized("\n".join(blocks)))
    standalone_signs = {
        sign: source_chars[sign] - sum(count for tok, count in expected_numbers.items() if tok.startswith(sign))
        for sign in ("+", "-")
    }
    for sign, unsigned_raw in _SPACED_SIGN_NUMERIC_RE.findall(rendered_norm):
        unsigned = normalized(unsigned_raw)
        signed = sign + unsigned
        if missing[unsigned] > 0 and surplus_actual[signed] > 0 and standalone_signs[sign] > 0:
            missing[unsigned] -= 1
            if missing[unsigned] == 0:
                del missing[unsigned]
            surplus_actual[signed] -= 1
            standalone_signs[sign] -= 1
    return missing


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


def compare_rendered_pages(expected: list[list[str]], actual: list[str]) -> dict:
    """字符缺失和数值变化为错误，抽取顺序差异交给真实页面复查。"""
    if len(expected) != len(actual):
        raise ValueError(f"渲染文字页数不符：实际 {len(actual)}，预期 {len(expected)}")
    pages = []
    for page, (blocks, rendered) in enumerate(zip(expected, actual), 1):
        source = "\n".join(blocks)
        missing = Counter(normalized(source)) - Counter(normalized(rendered))
        missing_numbers = _missing_numeric_tokens(blocks, rendered)
        fragments = [block[:100] for block in blocks if normalized(block) and normalized(block) not in normalized(rendered)]
        pages.append({
            "page": page, "ok": not missing and not missing_numbers,
            "missing_characters": dict(missing), "missing_numeric_tokens": dict(missing_numbers),
            "risk_fragments": fragments,
        })
    return {"ok": all(page["ok"] for page in pages), "pages": pages}


def _fallback_pdf_extractor():
    try:
        import pdfplumber
        return pdfplumber, "pdfplumber-text-flow"
    except ImportError:
        import pypdf
        return pypdf, "pypdf-layout"


def pdf_text_extractor(executable: str | None) -> str:
    if executable:
        return executable
    module, name = _fallback_pdf_extractor()
    return f"{name}/{module.__version__}"


def _same_run(prev: dict, curr: dict, char_direction: str) -> bool:
    if char_direction in ("ltr", "rtl"):
        overlap = min(prev["bottom"], curr["bottom"]) - max(prev["top"], curr["top"])
        thickness = max(prev["bottom"] - prev["top"], curr["bottom"] - curr["top"], 1.0)
        gap = (curr["x0"] - prev["x1"]) if char_direction == "ltr" else (prev["x0"] - curr["x1"])
    else:
        overlap = min(prev["x1"], curr["x1"]) - max(prev["x0"], curr["x0"])
        thickness = max(prev["x1"] - prev["x0"], curr["x1"] - curr["x0"], 1.0)
        gap = (prev["top"] - curr["bottom"]) if char_direction == "btt" else (curr["top"] - prev["bottom"])
    return overlap > 0 and -thickness * 0.25 <= gap <= thickness


def _pdfplumber_text(page) -> str:
    # Geometry selects disjoint writing directions, never a result that best
    # matches the expected text. Words retain explicit spaces as boundaries;
    # tracked glyphs within one word stay together. extract_text() alone can
    # reorder rotated numbers or put each rotated digit on a separate line.
    def direction(obj):
        a, b, *_ = obj.get("matrix", (1, 0, 0, 1, 0, 0))
        if abs(a) >= abs(b):
            return "ltr" if a >= 0 else "rtl"
        return "btt" if b >= 0 else "ttb"

    parts = []
    for char_direction in dict.fromkeys(direction(char) for char in page.chars):
        selected = page.filter(lambda obj: obj.get("object_type") == "char"
                               and direction(obj) == char_direction)
        line_direction = "ttb" if char_direction in ("ltr", "rtl") else "ltr"
        words = selected.extract_words(use_text_flow=True, char_dir=char_direction,
                                       line_dir=line_direction, char_dir_rotated=char_direction,
                                       line_dir_rotated=line_direction)
        if not words:
            continue
        run = words[0]["text"]
        prev = words[0]
        for word in words[1:]:
            if _same_run(prev, word, char_direction):
                run += " " + word["text"]
            else:
                parts.append(run)
                run = word["text"]
            prev = word
        parts.append(run)
    return "\n".join(parts)


def extract_pdf_pages(executable: str | None, path) -> list[str]:
    if not executable:
        # Some desktop Poppler bundles provide the image converter alone.
        # Read the same rendered PDF and apply the same per-page comparison.
        module, name = _fallback_pdf_extractor()
        if name == "pdfplumber-text-flow":
            with module.open(path) as document:
                return [_pdfplumber_text(page) for page in document.pages]
        # The plain extractor inserts spaces between tracked glyphs ("02"
        # becomes "0 2"). Layout extraction uses glyph positions to reconstruct
        # those runs. This strict fallback may report extraction ambiguity;
        # it never removes digit separators or accepts missing text.
        pages = []
        for page in module.PdfReader(path).pages:
            if page.get("/Contents") is None:
                pages.append("")
            else:
                pages.append(page.extract_text(extraction_mode="layout", layout_mode_strip_rotated=False) or "")
        return pages
    import subprocess
    # raw 保留真实文本顺序，避免 layout 为分栏补空格而制造假缺字。
    text = subprocess.run([executable, "-raw", str(path), "-"], check=True, capture_output=True, text=True).stdout
    pages = text.split("\f")
    if pages and not pages[-1].strip():
        pages.pop()
    return pages
