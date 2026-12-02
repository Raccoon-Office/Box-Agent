"""Fill registered native SML layouts and optionally retheme cross-family skeletons."""

from __future__ import annotations

import colorsys
import csv
from dataclasses import dataclass
from io import StringIO
import json
import math
from pathlib import Path, PurePosixPath
import re
import xml.etree.ElementTree as ET


ROOT = Path(__file__).resolve().parents[1] / "assets" / "native-templates"
MANIFEST = "manifest.json"
SLOT = re.compile(r"\{\{([a-z][a-z0-9_]*)\}\}")
RGB_RE = re.compile(r"rgba?\(\s*(\d{1,3})\s*,\s*(\d{1,3})\s*,\s*(\d{1,3})(?:\s*,\s*([0-9.]+))?\s*\)")
GRAD_RE = re.compile(r"linear-gradient\(\s*(-?[0-9.]+)deg\s*,(.+)\)\Z", re.S)
INVALID = re.compile(r"[\x00-\x08\x0b-\x1f\ud800-\udfff\ufffe\uffff]")
XML = "https://www.larkoffice.com/sml/2.0"
ET.register_namespace("", XML)


class TemplateError(ValueError):
    def __init__(self, field: str, message: str):
        self.field = field
        super().__init__(message)


class TemplateErrors(TemplateError):
    """Independent errors found while filling one native template."""

    def __init__(self, issues: list[TemplateError]):
        self.issues = tuple(issues)
        super().__init__(issues[0].field, " | ".join(map(str, issues)))


@dataclass(frozen=True)
class Template:
    id: str
    raw: bytes
    schema: dict
    schema_raw: bytes
    retheme_design: dict | None = None


def _parse_rgb(value: str | None) -> tuple[int, int, int] | None:
    if not value:
        return None
    m = RGB_RE.search(value)
    if not m:
        return None
    return int(m.group(1)), int(m.group(2)), int(m.group(3))


def _fmt_rgb(rgb: tuple[int, int, int]) -> str:
    return f"rgb({max(0, min(255, rgb[0]))},{max(0, min(255, rgb[1]))},{max(0, min(255, rgb[2]))})"


def _lum(rgb: tuple[int, int, int]) -> float:
    def ch(c: int) -> float:
        v = c / 255.0
        return v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4

    return 0.2126 * ch(rgb[0]) + 0.7152 * ch(rgb[1]) + 0.0722 * ch(rgb[2])


def _contrast(a: tuple[int, int, int], b: tuple[int, int, int]) -> float:
    l1, l2 = _lum(a), _lum(b)
    bright, dark = (l1, l2) if l1 >= l2 else (l2, l1)
    return (bright + 0.05) / (dark + 0.05)


def _sat(rgb: tuple[int, int, int]) -> float:
    return colorsys.rgb_to_hsv(rgb[0] / 255.0, rgb[1] / 255.0, rgb[2] / 255.0)[1]


def _mix_rgb(a: tuple[int, int, int], b: tuple[int, int, int], t: float) -> tuple[int, int, int]:
    return (
        round(a[0] * (1 - t) + b[0] * t),
        round(a[1] * (1 - t) + b[1] * t),
        round(a[2] * (1 - t) + b[2] * t),
    )


def _ensure_contrast(fg_str: str, bg_rgb: tuple[int, int, int], min_ratio: float = 4.2) -> str:
    fg = _parse_rgb(fg_str)
    if fg is None:
        return fg_str
    if _contrast(fg, bg_rgb) >= min_ratio:
        return fg_str
    target = (255, 255, 255) if _lum(bg_rgb) < 0.36 else (18, 22, 30)
    for step in range(1, 11):
        cand = _mix_rgb(fg, target, step / 10.0)
        if _contrast(cand, bg_rgb) >= min_ratio:
            return _fmt_rgb(cand)
    return _fmt_rgb(target)


def _retheme_tree(root: ET.Element, design: dict) -> None:
    """Deterministically remap colors, gradients, chart themes, and fonts while guaranteeing WCAG contrast."""
    pal = design.get("palette", {})
    bg_s = pal.get("background", "rgb(248,249,252)")
    surf_s = pal.get("surface", "rgb(236,241,248)")
    dark_s = pal.get("surface_dark") or pal.get("header") or pal.get("statement") or "rgb(20,34,62)"
    on_dark_s = pal.get("on_surface_dark") or pal.get("on_header") or "rgb(252,253,255)"
    ink_s = pal.get("ink", "rgb(24,32,46)")
    muted_s = pal.get("muted", "rgb(88,98,116)")
    accent_s = pal.get("accent", "rgb(26,96,196)")
    hi_s = pal.get("highlight") or pal.get("statement_accent") or accent_s
    rule_s = pal.get("rule", "rgb(204,212,224)")
    grid_s = pal.get("chart_grid", rule_s)
    tbl_hi_s = pal.get("table_highlight", surf_s)
    series = list(pal.get("series") or (accent_s, hi_s, muted_s, dark_s))
    grad_stops = design.get("accent_gradient") or [dark_s, accent_s]

    bg_rgb = _parse_rgb(bg_s) or (248, 249, 252)
    dark_rgb = _parse_rgb(dark_s) or (20, 34, 62)
    accent_rgb = _parse_rgb(accent_s) or (26, 96, 196)
    surf_rgb = _parse_rgb(surf_s) or (236, 241, 248)

    body_font = design.get("body_font", "Noto Sans SC")
    display_font = design.get("display_font", body_font)
    numeral_font = design.get("numeral_font", "Bahnschrift")

    def map_gradient(raw: str) -> str:
        gm = GRAD_RE.match(raw.strip())
        angle = gm.group(1) if gm else "120"
        rgbs = [_parse_rgb(m.group(0)) for m in RGB_RE.finditer(raw)]
        rgbs = [c for c in rgbs if c is not None]
        avg_l = sum(_lum(c) for c in rgbs) / len(rgbs) if rgbs else 0.25
        if avg_l < 0.35:
            c0, c1 = dark_rgb, _mix_rgb(dark_rgb, accent_rgb, 0.58)
        elif avg_l > 0.72:
            c0, c1 = bg_rgb, surf_rgb
        else:
            c0 = _parse_rgb(grad_stops[0]) or accent_rgb
            c1 = _parse_rgb(grad_stops[-1]) or accent_rgb
        return f"linear-gradient({angle}deg,rgba({c0[0]},{c0[1]},{c0[2]},1) 0%,rgba({c1[0]},{c1[1]},{c1[2]},1) 100%)"

    def map_fill(raw: str, *, is_slide: bool = False, is_cell: bool = False) -> str:
        if "gradient(" in raw:
            return map_gradient(raw)
        rgb = _parse_rgb(raw)
        if rgb is None:
            return raw
        lum, sat = _lum(rgb), _sat(rgb)
        if is_slide:
            return dark_s if lum < 0.30 else bg_s
        if rgb == (255, 255, 255) or lum > 0.965:
            return "rgb(255,255,255)" if not is_cell else bg_s
        if lum < 0.22:
            return pal.get("header", dark_s) if is_cell else dark_s
        if sat > 0.50 and lum > 0.45:
            return hi_s
        if sat > 0.38 and lum <= 0.52:
            return accent_s
        if lum > 0.84:
            return surf_s
        return tbl_hi_s

    # 1. Slide background
    slide_bg_rgb = bg_rgb
    style_fc = root.find(f"{{{XML}}}style/{{{XML}}}fill/{{{XML}}}fillColor")
    if style_fc is not None and style_fc.get("color"):
        mapped_bg = map_fill(style_fc.get("color"), is_slide=True)
        style_fc.set("color", mapped_bg)
        if "gradient(" in mapped_bg:
            slide_bg_rgb = _mix_rgb(dark_rgb, accent_rgb, 0.25) if _lum(dark_rgb) < 0.35 else bg_rgb
        else:
            slide_bg_rgb = _parse_rgb(mapped_bg) or bg_rgb

    data_node = root.find(f"{{{XML}}}data")
    if data_node is None:
        return

    # Track background shapes for spatial contrast verification
    bg_boxes: list[tuple[int, int, int, int, tuple[int, int, int]]] = []

    for elem in data_node:
        tag = elem.tag.rsplit("}", 1)[-1]
        if tag == "shape":
            x = int(float(elem.get("topLeftX", "0")))
            y = int(float(elem.get("topLeftY", "0")))
            w = int(float(elem.get("width", "0")))
            h = int(float(elem.get("height", "0")))
            fc = elem.find(f"{{{XML}}}fill/{{{XML}}}fillColor")
            shape_bg_rgb: tuple[int, int, int] | None = None
            if fc is not None and fc.get("color"):
                orig_fill_rgb = _parse_rgb(fc.get("color"))
                if orig_fill_rgb is not None and 0 < w <= 28 and 0 < h <= 28 and _lum(orig_fill_rgb) < 0.22:
                    new_fill = series[0] if series else accent_s
                else:
                    new_fill = map_fill(fc.get("color"))
                fc.set("color", new_fill)
                shape_bg_rgb = (
                    _mix_rgb(dark_rgb, accent_rgb, 0.3)
                    if "gradient(" in new_fill
                    else (_parse_rgb(new_fill) or surf_rgb)
                )
            bdr = elem.find(f"{{{XML}}}border")
            if bdr is not None and bdr.get("color"):
                brgb = _parse_rgb(bdr.get("color"))
                if brgb is not None:
                    bdr.set("color", hi_s if _sat(brgb) > 0.52 and _lum(brgb) > 0.45 else accent_s if _sat(brgb) > 0.38 else rule_s)
            content = elem.find(f"{{{XML}}}content")
            if content is None and shape_bg_rgb is not None:
                bg_boxes.append((x, y, x + w, y + h, shape_bg_rgb))
            if content is not None:
                orig_font = content.get("fontFamily", "")
                if orig_font in {"Bahnschrift", "Aptos", "Georgia", "DIN Alternate"}:
                    content.set("fontFamily", numeral_font)
                elif "Serif" in orig_font or "Song" in orig_font:
                    content.set("fontFamily", display_font)
                else:
                    content.set("fontFamily", body_font)

                eff_bg = shape_bg_rgb
                if eff_bg is None:
                    cx, cy = x + w // 2, y + h // 2
                    eff_bg = slide_bg_rgb
                    for bx1, by1, bx2, by2, brgb in bg_boxes:
                        if bx1 - 4 <= cx <= bx2 + 4 and by1 - 4 <= cy <= by2 + 4:
                            eff_bg = brgb
                orig_c = content.get("color")
                crgb = _parse_rgb(orig_c)
                if crgb is not None:
                    clum, csat = _lum(crgb), _sat(crgb)
                    if _lum(eff_bg) < 0.28:
                        if csat > 0.45 and clum > 0.42:
                            mapped_c = _ensure_contrast(hi_s, eff_bg, 3.6)
                        elif clum < 0.85:
                            mapped_c = _ensure_contrast(pal.get("statement_muted", on_dark_s), eff_bg, 4.0)
                        else:
                            mapped_c = _ensure_contrast(on_dark_s, eff_bg, 4.5)
                    elif _sat(eff_bg) > 0.48 and 0.32 <= _lum(eff_bg) <= 0.82:
                        mapped_c = _ensure_contrast(ink_s, eff_bg, 4.5)
                    else:
                        # Preserve semantic sign colors if already distinct red/green
                        ch_h = colorsys.rgb_to_hsv(crgb[0] / 255.0, crgb[1] / 255.0, crgb[2] / 255.0)[0]
                        is_semantic_sign = (elem.get("id", "").startswith("change_") and csat > 0.40 and (ch_h < 0.06 or ch_h > 0.93 or 0.26 <= ch_h <= 0.44))
                        if is_semantic_sign:
                            mapped_c = _ensure_contrast(orig_c, eff_bg, 4.0)
                        elif csat > 0.36 and clum < 0.56:
                            mapped_c = _ensure_contrast(accent_s, eff_bg, 4.2)
                        elif clum > 0.25 and csat <= 0.36:
                            mapped_c = _ensure_contrast(muted_s, eff_bg, 3.8)
                        else:
                            mapped_c = _ensure_contrast(ink_s, eff_bg, 4.5)
                    content.set("color", mapped_c)

        elif tag in {"line", "polyline"}:
            bdr = elem.find(f"{{{XML}}}border")
            if bdr is not None and bdr.get("color"):
                brgb = _parse_rgb(bdr.get("color"))
                if brgb is not None:
                    bdr.set(
                        "color",
                        hi_s if _sat(brgb) > 0.52 and _lum(brgb) > 0.45
                        else accent_s if _sat(brgb) > 0.36 and _lum(brgb) < 0.55
                        else rule_s,
                    )

        elif tag == "table":
            for r_idx, row in enumerate(elem.findall(f"{{{XML}}}tr")):
                for cell in row.findall(f"{{{XML}}}td"):
                    fc = cell.find(f"{{{XML}}}fill/{{{XML}}}fillColor")
                    cell_bg = slide_bg_rgb
                    if fc is not None and fc.get("color"):
                        nf = pal.get("header", dark_s) if r_idx == 0 else map_fill(fc.get("color"), is_cell=True)
                        fc.set("color", nf)
                        cell_bg = _parse_rgb(nf) or slide_bg_rgb
                    content = cell.find(f"{{{XML}}}content")
                    if content is not None:
                        content.set("fontFamily", body_font)
                        target_c = pal.get("on_header", on_dark_s) if r_idx == 0 or _lum(cell_bg) < 0.30 else ink_s
                        content.set("color", _ensure_contrast(target_c, cell_bg, 4.5))

        elif tag == "chart":
            cx = int(float(elem.get("topLeftX", "0"))) + int(float(elem.get("width", "0"))) // 2
            cy = int(float(elem.get("topLeftY", "0"))) + int(float(elem.get("height", "0"))) // 2
            chart_bg = slide_bg_rgb
            for bx1, by1, bx2, by2, brgb in bg_boxes:
                if bx1 <= cx <= bx2 and by1 <= cy <= by2:
                    chart_bg = brgb
            dark_chart = _lum(chart_bg) < 0.30
            lbl_ink = _ensure_contrast(on_dark_s if dark_chart else ink_s, chart_bg, 4.2)
            lbl_muted = _ensure_contrast(pal.get("statement_muted", on_dark_s) if dark_chart else muted_s, chart_bg, 3.6)
            for cl in elem.findall(f".//{{{XML}}}chartLabels"):
                cl.set("color", lbl_ink)
            for cl in elem.findall(f".//{{{XML}}}chartLabel"):
                cl.set("color", lbl_muted)
            for gl in elem.findall(f".//{{{XML}}}chartGridLine"):
                gl.set("color", grid_s)
            for lg in elem.findall(f".//{{{XML}}}chartLegend"):
                lg.set("color", lbl_ink)
            colors_el = elem.find(f".//{{{XML}}}chartColorTheme")
            if colors_el is not None:
                c_nodes = list(colors_el.findall(f"{{{XML}}}color"))
                for idx, c_node in enumerate(c_nodes):
                    c_node.set("value", series[idx % len(series)])


def source_path(name: str) -> Path:
    root = ROOT.resolve()
    relative = PurePosixPath(name)
    if (relative.is_absolute() or "\\" in name or ":" in name or ".." in relative.parts
            or relative.as_posix() != name or relative.suffix.lower() not in {".json", ".xml"}):
        raise ValueError(f"invalid native template source path {name!r}")
    path = root / relative
    if path.resolve() != path:
        raise ValueError(f"native template source must stay inside the registry: {name!r}")
    return path


def _read(name: str, captured: dict[Path, bytes]) -> bytes:
    path = source_path(name)
    if path not in captured:
        captured[path] = path.read_bytes()
    return captured[path]


def _entries(captured: dict[Path, bytes]) -> list[dict]:
    return json.loads(_read(MANIFEST, captured))["entries"]


def load(template_id, captured: dict[Path, bytes]) -> Template:
    if not isinstance(template_id, str):
        raise TemplateError("template_id", "template_id must be an executable registered layout ID")
    try:
        entry = next((entry for entry in _entries(captured)
                      if entry["id"] == template_id and entry["kind"] == "layout"
                      and entry["status"] == "native_template"), None)
        if entry is None:
            raise TemplateError("template_id", f"{template_id!r} is not an executable native layout")
        schema_raw = _read(entry["slot_schema_path"], captured)
        schema = json.loads(schema_raw)
        retheme_design = None
        if entry.get("retheme_from"):
            if schema["schema"] != "ppt_native_template_slots_v1":
                raise ValueError("slot schema version does not match")
            schema = {**schema, "template_id": template_id}
            profile_rel = f"{entry['family_id']}/recipe-design.json"
            profile_obj = json.loads(_read(profile_rel, captured))
            retheme_design = profile_obj.get("design", profile_obj)
            if "chart" in schema and isinstance(schema["chart"], dict):
                chart_copy = {k: v for k, v in schema["chart"].items() if k not in {"series_order", "category_order"}}
                if "delta_colors" in chart_copy:
                    pal = retheme_design.get("palette", {})
                    chart_copy["delta_colors"] = {
                        "positive": pal.get("positive") or pal.get("accent", "rgb(22,128,92)"),
                        "negative": pal.get("danger") or "rgb(194,52,60)",
                        "zero": pal.get("muted", "rgb(96,104,116)"),
                    }
                schema["chart"] = chart_copy
        elif schema["schema"] != "ppt_native_template_slots_v1" or schema["template_id"] != template_id:
            raise ValueError("slot schema version or template ID does not match")
        chart = schema.get("chart")
        if chart is not None:
            if chart["mode"] == "direct":
                if type(chart["input_series"]) is not int or not 1 <= chart["input_series"] <= 4:
                    raise ValueError("native direct charts require one to four series")
                if "axis" in chart:
                    bounds = chart["axis"]
                    if (not isinstance(bounds, list) or len(bounds) != 2
                            or any(type(v) is not int for v in bounds)
                            or any(abs(v) > float.fromhex("0x1.fffffffffffffp+1023") for v in bounds)
                            or bounds[0] >= bounds[1]):
                        raise ValueError("native direct chart axis must be two increasing finite integers")
            elif chart["input_series"] != 2 or chart["mode"] not in {"paired", "delta"}:
                raise ValueError("native comparison charts require two ordered series")
        if {"title", "media_caption", "media_src"} & schema["slots"].keys():
            raise ValueError("native template slot schema uses a reserved field")
        return Template(template_id, _read(entry["source_path"], captured), schema, schema_raw, retheme_design)
    except TemplateError:
        raise
    except (KeyError, TypeError, ValueError, OSError) as exc:
        raise TemplateError("template_id", f"cannot load native template {template_id!r}: {exc}") from exc


def catalog() -> list[dict]:
    if not (ROOT / MANIFEST).is_file():
        return []
    captured: dict[Path, bytes] = {}
    items = []
    for entry in _entries(captured):
        if entry["kind"] == "layout" and entry["status"] == "native_template":
            slot_obj = json.loads(_read(entry["slot_schema_path"], captured))
            if entry.get("retheme_from"):
                slot_obj = {**slot_obj, "template_id": entry["id"]}
                if "chart" in slot_obj and isinstance(slot_obj["chart"], dict):
                    slot_obj["chart"] = {k: v for k, v in slot_obj["chart"].items() if k not in {"series_order", "category_order"}}
            items.append({
                "template_id": entry["id"],
                "family": entry["family_id"],
                "title": entry["title"],
                "slots": slot_obj,
            })
    return items


def _text(value, limits: dict, field: str) -> str:
    if not isinstance(value, str) or not value.strip() or INVALID.search(value):
        raise TemplateError(field, f"{field} must be nonempty XML-safe text")
    text = value.replace("\r\n", "\n").replace("\r", "\n")
    max_chars, max_lines = limits["max_chars"], limits["max_lines"]
    if len(text) > max_chars or len(text.split("\n")) > max_lines:
        raise TemplateError(field, f"{field} allows at most {max_chars} characters and {max_lines} lines in this layout")
    return text


def _csv(values) -> str:
    output = StringIO(newline="")
    csv.writer(output, lineterminator="\n").writerow(values)
    return output.getvalue().removesuffix("\n")


def _signed(number: int) -> str:
    return f"−{abs(number)}" if number < 0 else f"+{number}" if number else "0"


def _chart_tokens(config: dict, data, axis, field: str) -> dict[str, str]:
    categories, series = data
    if len(categories) != config["categories"] or len(series) != config["input_series"]:
        raise TemplateError(field, f"{field} requires exactly {config['categories']} categories and "
                            f"{config['input_series']} series in this layout")
    if any(len(name) > config["max_category_chars"] for name in categories):
        raise TemplateError(field, f"{field} category labels allow at most {config['max_category_chars']} characters")
    if any(len(name) > config["max_series_chars"] for name in series):
        raise TemplateError(field, f"{field} series labels allow at most {config['max_series_chars']} characters")
    lower, upper = config["value_range"]
    if config["mode"] == "direct":
        for key, actual in (("series_order", list(series)), ("category_order", categories)):
            if key in config and config[key] != actual:
                raise TemplateError(field, f"{field} must preserve declared {key}: {config[key]}")
        if any(not math.isfinite(value) or not lower <= value <= upper
               for values in series.values() for value in values):
            raise TemplateError(field, f"{field} requires finite values in {lower}–{upper} for this layout")
        try:
            axis_min, axis_max = axis(config.get("axis"), series, show_values=True, editorial=True)
        except ValueError as exc:
            raise TemplateError(field, str(exc)) from exc
        tokens = {"category_csv": _csv(categories), "axis_min": str(axis_min), "axis_max": str(axis_max)}
        tokens.update({f"category_{index}": name for index, name in enumerate(categories, 1)})
        for index, (name, values) in enumerate(series.items(), 1):
            formatted = [str(int(v)) if float(v).is_integer() else str(v) for v in values]
            tokens.update({f"series_{index}": name, f"series_{index}_csv": _csv(formatted)})
            tokens.update({f"value_{index}_{category}": value for category, value in enumerate(formatted, 1)})
        return tokens
    if any(not float(value).is_integer() or not lower <= value <= upper
           for values in series.values() for value in values):
        raise TemplateError(field, f"{field} requires integer values in {lower}–{upper} for this layout")
    before, after = ([int(value) for value in values] for values in series.values())
    deltas = [new - old for old, new in zip(before, after)]
    native = series if config["mode"] == "paired" else {"delta": deltas}
    try:
        axis_min, axis_max = axis(None, native, show_values=True, editorial=True)
    except ValueError as exc:
        raise TemplateError(field, str(exc)) from exc
    tokens = {
        "category_csv": _csv(categories), "before_csv": _csv(before), "after_csv": _csv(after),
        "change_csv": _csv(deltas), "net_change": _signed(sum(deltas)),
        "total_comparison": f"{sum(before)} → {sum(after)}",
        "axis_min": str(axis_min), "axis_max": str(axis_max),
    }
    tokens.update({f"series_{index}": name for index, name in enumerate(series, 1)})
    for index, (name, old, new, delta) in enumerate(zip(categories, before, after, deltas), 1):
        tokens.update({f"category_{index}": name, f"before_{index}": str(old),
                       f"after_{index}": str(new), f"change_{index}": _signed(delta)})
        if "delta_colors" in config:
            colors = config["delta_colors"]
            tone = "negative" if delta < 0 else "positive" if delta > 0 else "zero"
            tokens[f"change_{index}_color"] = colors[tone]
    return tokens


def _token(value: str, values: dict[str, str]) -> tuple[str, str]:
    match = SLOT.fullmatch(value or "")
    if match is None or match.group(1) not in values:
        raise TemplateError("template_id", f"native template has an undeclared or literal content slot: {value!r}")
    key = match.group(1)
    return key, values[key]


def _text_container(content: ET.Element, width: int, height: int, values, limits, fields, fit,
                    errors: list[TemplateError], omitted: set[str]) -> bool:
    """Fill one container and report whether its text was intentionally omitted."""
    children = list(content)
    if len(children) != 1 or children[0].tag != f"{{{XML}}}p":
        raise TemplateError("template_id", "native template text containers must start with one slot paragraph")
    part = children[0]
    match = SLOT.fullmatch(part.text or "")
    if match is not None and match[1] in omitted:
        part.text = None
        return True
    # A declared slot without a value has already failed validation.
    if match is not None and match[1] in limits and match[1] not in values:
        return False
    key, text = _token(part.text, values)
    field = fields.get(key, "data")
    try:
        lines = fit(text, width, height, content.attrib, limits.get(key, {}).get("max_lines", 1), field)
    except TemplateError as exc:
        if key in fields and key not in limits:
            exc = TemplateError(exc.field, f"{exc} (derived slot {key})")
        errors.append(exc)
        return False
    part.text = lines[0]
    for line in lines[1:]:
        ET.SubElement(content, part.tag, part.attrib).text = line
    return False


def _fill_text(root: ET.Element, values, limits, fields, fit, errors: list[TemplateError],
               omitted: set[str]) -> None:
    data = root.find(f"{{{XML}}}data")
    if data is None:
        raise TemplateError("template_id", "native template has no slide data")
    for element in list(data):
        tag = element.tag.split("}")[-1]
        content = element.find(f"{{{XML}}}content")
        if tag == "shape" and content is not None:
            if _text_container(content, int(element.get("width")), int(element.get("height")),
                               values, limits, fields, fit, errors, omitted):
                data.remove(element)
        elif tag == "table":
            widths = [int(col.get("width")) for col in element.findall(f"{{{XML}}}colgroup/{{{XML}}}col")]
            for row in element.findall(f"{{{XML}}}tr"):
                for cell, width in zip(row.findall(f"{{{XML}}}td"), widths, strict=True):
                    content = cell.find(f"{{{XML}}}content")
                    _text_container(content, width - 10, int(row.get("height")) - 10,
                                    values, limits, fields, fit, errors, omitted)


def render(template: Template, page_id: str, title, slots, notes: list[str], media, data, data_field: str,
           *, fit, axis, retheme_override: dict | None = None) -> bytes:
    schema = template.schema
    supplied = schema["slots"]
    if not isinstance(slots, dict):
        raise TemplateError("slots", "slots must be an object")
    optional = {name for name, limits in supplied.items() if limits.get("required") is False}
    missing = supplied.keys() - optional - slots.keys()
    unknown = slots.keys() - supplied.keys()
    if missing or unknown:
        key = sorted(missing or unknown)[0]
        raise TemplateError(f"slots.{key}", f"template slots are invalid (missing {sorted(missing)}, unknown {sorted(unknown)})")
    limits = {"title": schema["title"], **supplied}
    fields = {"title": "title", **{name: f"slots.{name}" for name in supplied}}
    omitted = {name for name in optional if slots.get(name) in (None, "")}
    inputs = {"title": title, **{name: value for name, value in slots.items() if name not in omitted}}
    if media is not None:
        limits["media_caption"] = schema["media"]["caption"]
        fields["media_caption"] = "media.caption"
        inputs["media_caption"] = media.caption
    errors: list[TemplateError] = []
    values: dict[str, str] = {}
    for key, value in inputs.items():
        try:
            values[key] = _text(value, limits[key], fields[key])
        except TemplateError as exc:
            errors.append(exc)
    if media is not None:
        values["media_src"] = "../" + media.path
    note_limits = schema["notes"]
    if len(notes) > note_limits["max_paragraphs"] or sum(map(len, notes)) > note_limits["max_chars"]:
        errors.append(TemplateError("notes", f"notes allow at most {note_limits['max_paragraphs']} paragraphs and "
                                    f"{note_limits['max_chars']} characters"))
    if data is not None:
        chart = _chart_tokens(schema["chart"], data, axis, data_field)
        if chart.keys() & (limits.keys() | values.keys()):
            raise TemplateError("template_id", "native template slot overlaps derived chart data")
        values.update(chart)
        fields.update(dict.fromkeys(chart, data_field))
    try:
        root = ET.fromstring(template.raw)
        if root.tag != f"{{{XML}}}slide":
            raise ValueError("native template must be an SML slide")
        root.set("id", page_id)
        _fill_text(root, values, limits, fields, fit, errors, omitted)
        issues = list({(error.field, str(error)): error for error in errors}.values())
        if len(issues) == 1:
            raise issues[0]
        if issues:
            raise TemplateErrors(issues)
        for element in root.iter():
            if element is not root and "id" in element.attrib:
                element.set("id", f"_tpl{len(page_id)}-{page_id}-{element.get('id')}")
            if element.tag == f"{{{XML}}}chartField":
                element.text = _token(element.text, values)[1]
                element.set("name", _token(element.get("name"), values)[1])
            if element.tag == f"{{{XML}}}img" and element.get("src") != "{{media_src}}":
                raise ValueError("image source must use the media slot")
            for attr, value in element.attrib.items():
                if SLOT.fullmatch(value):
                    element.set(attr, _token(value, values)[1])
            if media is not None and element.tag == f"{{{XML}}}img":
                crop = element.find(f"{{{XML}}}crop")
                crop.attrib.pop("anchor", None)
                if media.focal_point != "center":
                    crop.set("anchor", media.focal_point)
        active_retheme = retheme_override or template.retheme_design
        if active_retheme is not None:
            _retheme_tree(root, active_retheme)
        note_root = root.find(f"{{{XML}}}note")
        note = note_root.find(f"{{{XML}}}content") if note_root is not None else None
        if note is None or len(note) or any(text.strip() for text in note_root.itertext()):
            raise ValueError("native template must have an empty notes container")
        for paragraph in notes:
            ET.SubElement(note, f"{{{XML}}}p").text = paragraph
        return ET.tostring(root, encoding="utf-8", xml_declaration=True) + b"\n"
    except TemplateError:
        raise
    except (ValueError, AttributeError, KeyError, TypeError, ET.ParseError) as exc:
        raise TemplateError("template_id", f"invalid native layout {template.id!r}: {exc}") from exc
