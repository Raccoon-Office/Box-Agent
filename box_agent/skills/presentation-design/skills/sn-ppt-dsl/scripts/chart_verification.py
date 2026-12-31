"""核对 XML 图表数据、导出缓存与内嵌工作簿的一致性。"""

import csv
from decimal import Decimal, InvalidOperation
from io import BytesIO
import math
import posixpath
import re
import xml.etree.ElementTree as ET
import zipfile


NS = {
    "a": "http://schemas.openxmlformats.org/drawingml/2006/main",
    "c": "http://schemas.openxmlformats.org/drawingml/2006/chart",
    "r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships",
    "x": "http://schemas.openxmlformats.org/spreadsheetml/2006/main",
}


def _child(node, tag):
    return next((item for item in node.get("children", []) if item["tag"] == tag), {})


def _plain(node):
    return node.get("text", "") + "".join(_plain(item) + item.get("tail", "") for item in node.get("children", []))


def source_charts(payload: dict) -> list[list[list[dict]]]:
    pages = []
    for page in (node for node in payload.get("children", []) if node["tag"] == "slide"):
        charts = []
        for chart in (node for node in _child(page, "data").get("children", []) if node["tag"] == "chart"):
            data = _child(chart, "chartData")
            category = _child(_child(data, "dim1"), "chartField")
            labels = [item.strip() for item in next(csv.reader([_plain(category)]))]
            charts.append([{
                "name": field.get("attrs", {}).get("name", ""), "labels": labels,
                "values": [float(item.strip()) for item in next(csv.reader([_plain(field)]))],
            } for field in _child(data, "dim2").get("children", []) if field["tag"] == "chartField"])
        pages.append(charts)
    return pages


def _relationships(archive, part):
    name = posixpath.join(posixpath.dirname(part), "_rels", posixpath.basename(part) + ".rels")
    if name not in archive.namelist():
        return {}
    root = ET.fromstring(archive.read(name))
    return {node.get("Id"): posixpath.normpath(posixpath.join(posixpath.dirname(part), node.get("Target", ""))).lstrip("/")
            for node in root if node.get("TargetMode") != "External"}


def _cached_values(node):
    points = sorted(node.findall(".//c:pt", NS), key=lambda item: int(item.get("idx")))
    return [point.findtext("c:v", default="", namespaces=NS) for point in points]


def _target_comparison(series):
    """Compare complete paired cache entries, without assuming which direction is good."""
    if len(series) != 2:
        return None
    roles = {}
    quantities = set()
    markers = {"实际": "actual", "实际值": "actual", "actual": "actual",
               "目标": "target", "目标值": "target", "target": "target"}
    for row in series:
        # Only compare an explicitly delimited role and a shared quantity with a unit.
        # Text that merely contains a role can describe an unrelated derived metric.
        name = row["name"].strip()
        fields = [field.strip() for field in re.split(r"[|｜:：]", name)]
        if len(fields) != 2:
            return None
        role, quantity = fields
        if quantity.casefold() in markers:
            role, quantity = quantity, role
        role = markers.get(role.casefold())
        metric = re.fullmatch(r"([^()（）]+?)\s*[(（]([^()（）]+)[)）]", quantity)
        if not role or not metric or not all(part.strip() for part in metric.groups()):
            return None
        quantities.add(tuple(part.strip() for part in metric.groups()))
        roles[role] = row
    if len(roles) != 2 or len(quantities) != 1:
        return None
    actual, target = roles["actual"], roles["target"]
    unit = next(iter(quantities))[1]
    if any((unit in {"%", "％"}) != ("%" in row.get("number_format", "")) for row in series):
        return None
    labels = actual["labels"]
    if (labels != target["labels"] or len(labels) != len(set(labels)) or len(labels) < 2
            or any(not label.strip() or len(label) > 24 for label in labels)
            or any(len(row["values"]) != len(labels) for row in series)):
        return None
    groups = {"高于": [], "等于": [], "低于": []}
    pairs = []
    for label, value, goal in zip(labels, actual["values"], target["values"]):
        try:
            a, b = Decimal(value), Decimal(goal)
        except InvalidOperation:
            return None
        if not a.is_finite() or not b.is_finite():
            return None
        op, sign = ("高于", ">") if a > b else ("低于", "<") if a < b else ("等于", "=")
        groups[op].append(label)
        pairs.append(f"{label} {value}{sign}{goal}")
    parts = [f"{op} {len(items)} 项" + ("（" + "、".join(items) + "）" if items else "")
             for op, items in groups.items()]
    return ("实际值与目标逐项比较，" + "、".join(pairs) + "。" + "，".join(parts)
            + "。这里只比较大小，是否符合要求取决于原指标的方向。")


def chart_readback(chart):
    """Describe the saved chart cache and formatting, independently of workbook verification."""
    result = {"series": []}

    def sample(values, limit):
        if len(values) > limit or any(len(value) > 100 for value in values[:limit]):
            result["truncated"] = True
        return [value[:100] for value in values[:limit]]

    value_formats = set()
    for item in chart.findall(".//c:ser", NS):
        if len(result["series"]) == 4:
            result["truncated"] = True
            break
        row = {}
        fmt = item.findtext("c:val//c:formatCode", default="", namespaces=NS)
        value_formats.add(fmt)
        if fmt and fmt != "General":
            row["number_format"] = sample([fmt], 1)[0]
        for tag, key in (("tx", "name"), ("cat", "labels"), ("val", "values")):
            node = item.find(f"c:{tag}", NS)
            if node is None:
                result["truncated"] = True
                continue
            # A blank point may have no c:pt node. Compacting a sparse series would
            # attribute every later value to the wrong category.
            points = node.findall(".//c:pt", NS)
            count = node.find(".//c:ptCount", NS)
            if ((count is not None and count.get("val") != str(len(points)))
                    or any(p.get("idx") != str(i) for i, p in enumerate(points))):
                result["truncated"] = True
                row["unverified"] = "图表缓存存在空点或索引不连续，请按原索引对照内嵌数据。"
                continue
            values = [point.findtext("c:v", default="", namespaces=NS) for point in points]
            if tag == "tx":
                row[key] = sample(values or [node.findtext("c:v", default="", namespaces=NS)], 1)[0]
            else:
                row[key] = sample(values, 12)
                if not values:
                    result["truncated"] = True
        result["series"].append(row)
    for tag, key in (("dLbls", "label_formats"), ("valAx", "axis_formats")):
        formats = dict.fromkeys(n.get("formatCode", "") for n in chart.findall(f".//c:{tag}/c:numFmt", NS))
        if formats:
            result[key] = sample(list(formats), 4)
    # A literal "%" suffix and a scaling percent format have different meanings.
    # Genuine rates above 100% are allowed. Show the scale instead of changing data.
    for fmt in result.get("label_formats", []):
        if not re.fullmatch(r"0(?:\.0{1,6})?%", fmt):
            continue
        example = next((v for row in result["series"] for v in row.get("values", [])
                        if re.fullmatch(r"-?\d{1,12}(?:\.\d{1,12})?", v) and abs(float(v)) > 1), None)
        if example:
            digits = fmt.count("0") - 1
            result["percent_review"] = (
                f"数值 {example} 若采用标签格式 {fmt} 会显示为 {float(example):.{digits}%}。"
                "请核对原始单位。若与原意不符，修正源数据或格式后重新导出。"
            )
            break
    custom = []
    for label in chart.findall(".//c:dLbls/c:dLbl", NS):
        text = label.find("c:tx", NS)
        if text is not None:
            index = label.find("c:idx", NS)
            value = "".join(n.text or "" for n in text.findall(".//a:t", NS) + text.findall(".//c:v", NS))
            custom.append(f"{index.get('val') if index is not None else '?'}: {value or '[未读到文本]'}")
    if custom:
        result["custom_labels"] = sample(custom, 12)
        result["review"] = "存在自定义数据标签。请核对它们与对应数据点的含义，不能仅凭系列值判断。"
    if (not custom and not result.get("truncated") and not result.get("percent_review")
            and len(chart.findall(".//c:valAx", NS)) == 1 and len(value_formats) == 1
            and not chart.findall(".//c:ser/c:dLbls", NS)
            and not chart.findall(".//c:dLbl/c:numFmt", NS)
            and len(result.get("label_formats", [])) <= 1):
        if comparison := _target_comparison(result["series"]):
            result["target_comparison"] = comparison
    return result


def slide_chart_caches(archive, slide_name, root):
    """Read only embedded chart parts referenced by this slide, without opening linked files."""
    refs = root.findall(".//c:chart", NS)
    if not refs:
        return []
    targets = _relationships(archive, slide_name)
    records = []
    for ref in refs:
        part = targets.get(ref.get(f"{{{NS['r']}}}id"))
        if not part:
            records.append({"unverified": "未找到内置图表关系"})
        else:
            records.append(chart_readback(ET.fromstring(archive.read(part))))
    return records


def _column_number(value):
    result = 0
    for char in value:
        result = result * 26 + ord(char) - ord("A") + 1
    return result


def _workbook_cells(content):
    with zipfile.ZipFile(BytesIO(content)) as workbook:
        strings = []
        if "xl/sharedStrings.xml" in workbook.namelist():
            strings = ["".join(item.itertext()) for item in ET.fromstring(workbook.read("xl/sharedStrings.xml"))]
        book = ET.fromstring(workbook.read("xl/workbook.xml"))
        relations = _relationships(workbook, "xl/workbook.xml")
        sheets = {}
        for sheet in book.findall("x:sheets/x:sheet", NS):
            target = relations[sheet.get(f"{{{NS['r']}}}id")]
            cells = {}
            for cell in ET.fromstring(workbook.read(target)).findall(".//x:c", NS):
                value = cell.findtext("x:v", default="", namespaces=NS)
                if cell.get("t") == "s":
                    value = strings[int(value)]
                elif cell.get("t") == "inlineStr":
                    value = "".join(node.text or "" for node in cell.findall(".//x:t", NS))
                cells[cell.get("r")] = value
            sheets[sheet.get("name")] = cells
        return sheets


def _formula_values(sheets, formula):
    match = re.fullmatch(r"(?:'((?:[^']|'')+)'|([^!]+))!\$?([A-Z]+)\$?(\d+)(?::\$?([A-Z]+)\$?(\d+))?", formula)
    if not match:
        raise ValueError(f"图表工作簿范围不能核验：{formula}")
    quoted, plain, col1, row1, col2, row2 = match.groups()
    sheet = sheets[(quoted or plain).replace("''", "'")]
    first_col, last_col = _column_number(col1), _column_number(col2 or col1)
    first_row, last_row = int(row1), int(row2 or row1)
    values = []
    for row in range(first_row, last_row + 1):
        for col in range(first_col, last_col + 1):
            label, remainder = "", col
            while remainder:
                remainder, digit = divmod(remainder - 1, 26)
                label = chr(65 + digit) + label
            values.append(sheet.get(f"{label}{row}", ""))
    return values


def _equal_values(expected, actual, numeric=False):
    if len(expected) != len(actual):
        return False
    if not numeric:
        return list(map(str, expected)) == list(map(str, actual))
    try:
        return all(math.isclose(float(a), float(b), rel_tol=1e-12, abs_tol=1e-12) for a, b in zip(expected, actual))
    except (ValueError, TypeError):
        return False


def _line_axis_review(chart):
    """Warn only if a simple line chart lies entirely on one side of a fixed axis."""
    area = chart.find("c:chart/c:plotArea", NS)
    if area is None:
        return None
    axes = area.findall("c:valAx", NS)
    lines = area.findall("c:lineChart", NS)
    if len(axes) != 1 or len(lines) != 1 or sum(node.tag.endswith("Chart") for node in area) != 1:
        return None
    grouping = lines[0].find("c:grouping", NS)
    if grouping is not None and grouping.get("val") != "standard":
        return None
    lower = axes[0].find("c:scaling/c:min", NS)
    upper = axes[0].find("c:scaling/c:max", NS)
    if lower is None or upper is None:
        return None
    try:
        low, high = float(lower.get("val")), float(upper.get("val"))
        points = [float(v.text) for v in lines[0].findall("c:ser/c:val//c:pt/c:v", NS)]
    except (TypeError, ValueError):
        return None
    if not points or not low < high or not all(map(math.isfinite, (low, high))) or not all(map(math.isfinite, points)):
        return None
    start, end = min(points), max(points)
    if end < low or start > high:
        return (f"折线数据 {start:g} 到 {end:g} 全部落在纵轴范围 {low:g} 到 {high:g} 之外。"
                "请核对数据和纵轴的单位，尤其是百分比与小数。")
    return None


def verify_charts(archive, slide_names, expected_pages=None):
    checked = []
    for page, slide_name in enumerate(slide_names, 1):
        root = ET.fromstring(archive.read(slide_name))
        references = root.findall(".//c:chart", NS)
        expected = expected_pages[page - 1] if expected_pages is not None else None
        if expected is not None and len(expected) != len(references):
            raise ValueError(f"第 {page} 页图表数量与源 XML 不符")
        relations = _relationships(archive, slide_name)
        for number, reference in enumerate(references):
            part = relations[reference.get(f"{{{NS['r']}}}id")]
            chart = ET.fromstring(archive.read(part))
            series = sorted(chart.findall(".//c:ser", NS), key=lambda item: int(item.find("c:order", NS).get("val")))
            wanted = expected[number] if expected is not None else None
            if wanted is not None and len(series) != len(wanted):
                raise ValueError(f"第 {page} 页第 {number + 1} 张图表系列数量不符")
            external = chart.find("c:externalData", NS)
            if external is None:
                raise ValueError(f"第 {page} 页图表缺少可编辑数据工作簿")
            workbook = _relationships(archive, part)[external.get(f"{{{NS['r']}}}id")]
            sheets = _workbook_cells(archive.read(workbook))
            for index, item in enumerate(series):
                for tag, key, numeric in (("tx", "name", False), ("cat", "labels", False), ("val", "values", True)):
                    node = item.find(f"c:{tag}", NS)
                    if node is None:
                        raise ValueError(f"第 {page} 页图表缺少 {key}")
                    cached = _cached_values(node)
                    if tag == "tx" and not cached:
                        cached = [node.findtext("c:v", default="", namespaces=NS)]
                    formula = node.findtext(".//c:f", namespaces=NS)
                    if not formula:
                        raise ValueError(f"第 {page} 页图表缺少 {key} 的工作簿引用")
                    cells = _formula_values(sheets, formula)
                    baseline = ([wanted[index][key]] if key == "name" else wanted[index][key]) if wanted is not None else cached
                    if not _equal_values(baseline, cached, numeric) or not _equal_values(baseline, cells, numeric):
                        raise ValueError(f"第 {page} 页第 {number + 1} 张图表系列 {index + 1} 的 {key} 与源数据或工作簿不符")
            checked.append({"page": page, "chart": number + 1, "series": len(series), "workbook": workbook,
                            "source_checked": wanted is not None, "data": chart_readback(chart)})
            if review := _line_axis_review(chart):
                checked[-1]["review"] = review
    return checked
