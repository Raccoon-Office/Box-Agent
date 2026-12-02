"""Extract brand palette, typography, and layout motifs from user-supplied PPTX templates."""

from __future__ import annotations

from collections import Counter
import colorsys
from pathlib import Path
import re
import xml.etree.ElementTree as ET
from zipfile import BadZipFile, ZipFile


A_NS = "http://schemas.openxmlformats.org/drawingml/2006/main"
HEX_RE = re.compile(r"^[0-9A-Fa-f]{6}$")


def _hex_to_rgb(hex_str: str) -> tuple[int, int, int]:
    value = hex_str.strip().lstrip("#")
    return int(value[0:2], 16), int(value[2:4], 16), int(value[4:6], 16)


def _rgb_str(rgb: tuple[int, int, int]) -> str:
    return f"rgb({rgb[0]},{rgb[1]},{rgb[2]})"


def _lum(rgb: tuple[int, int, int]) -> float:
    def ch(c: int) -> float:
        v = c / 255.0
        return v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4

    return 0.2126 * ch(rgb[0]) + 0.7152 * ch(rgb[1]) + 0.0722 * ch(rgb[2])


def _contrast_ratio(a: tuple[int, int, int], b: tuple[int, int, int]) -> float:
    la, lb = _lum(a), _lum(b)
    hi, lo = max(la, lb), min(la, lb)
    return (hi + 0.05) / (lo + 0.05)


def _ensure_dark_bg_contrast(fg: tuple[int, int, int], bg: tuple[int, int, int], min_ratio: float = 4.5) -> tuple[int, int, int]:
    """Lift a vivid accent color toward warm light tint until it meets WCAG AA contrast on a dark panel."""
    if _contrast_ratio(fg, bg) >= min_ratio:
        return fg
    h, s, v = _hsv(fg)
    for step in range(1, 12):
        ratio = step / 12.0
        cand = _mix(fg, (255, 248, 240), ratio)
        if _contrast_ratio(cand, bg) >= min_ratio:
            return cand
    return (255, 248, 240)


def _hsv(rgb: tuple[int, int, int]) -> tuple[float, float, float]:
    return colorsys.rgb_to_hsv(rgb[0] / 255.0, rgb[1] / 255.0, rgb[2] / 255.0)


def _mix(a: tuple[int, int, int], b: tuple[int, int, int], ratio: float) -> tuple[int, int, int]:
    return (
        round(a[0] * (1 - ratio) + b[0] * ratio),
        round(a[1] * (1 - ratio) + b[1] * ratio),
        round(a[2] * (1 - ratio) + b[2] * ratio),
    )


def extract_pptx_brand(pptx_path: Path) -> dict | None:
    """Inspect a PPTX read-only and derive a matching family ID and complete recipe_design."""
    if not pptx_path.is_file() or pptx_path.suffix.lower() != ".pptx":
        return None
    try:
        with ZipFile(pptx_path, "r") as archive:
            names = set(archive.namelist())
            theme_colors: dict[str, tuple[int, int, int]] = {}
            major_font = "Noto Sans SC"
            minor_font = "Noto Sans SC"
            if "ppt/theme/theme1.xml" in names:
                troot = ET.fromstring(archive.read("ppt/theme/theme1.xml"))
                scheme = troot.find(f".//{{{A_NS}}}clrScheme")
                if scheme is not None:
                    for child in scheme:
                        slot = child.tag.rsplit("}", 1)[-1]
                        srgb = child.find(f".//{{{A_NS}}}srgbClr")
                        sys_clr = child.find(f".//{{{A_NS}}}sysClr")
                        val = (srgb.get("val") if srgb is not None else None) or (
                            sys_clr.get("lastClr") if sys_clr is not None else None
                        )
                        if val and HEX_RE.fullmatch(val):
                            theme_colors[slot] = _hex_to_rgb(val)
                ea_major = troot.find(f".//{{{A_NS}}}majorFont/{{{A_NS}}}ea")
                ea_minor = troot.find(f".//{{{A_NS}}}minorFont/{{{A_NS}}}ea")
                if ea_major is not None and ea_major.get("typeface"):
                    major_font = ea_major.get("typeface")
                if ea_minor is not None and ea_minor.get("typeface"):
                    minor_font = ea_minor.get("typeface")

            slide_colors: Counter[tuple[int, int, int]] = Counter()
            line_count = 0
            for name in sorted(names):
                if name.startswith(("ppt/slides/slide", "ppt/slideLayouts/slideLayout", "ppt/slideMasters/slideMaster")) and name.endswith(".xml"):
                    sroot = ET.fromstring(archive.read(name))
                    line_count += len(sroot.findall(f".//{{{A_NS}}}cxnSp")) + len(sroot.findall(f".//{{{A_NS}}}ln"))
                    for srgb in sroot.findall(f".//{{{A_NS}}}srgbClr"):
                        val = srgb.get("val") or ""
                        if HEX_RE.fullmatch(val):
                            slide_colors[_hex_to_rgb(val)] += 1
    except (OSError, BadZipFile, ET.ParseError, KeyError):
        return None

    vivid = [
        (rgb, count)
        for rgb, count in slide_colors.most_common(40)
        if _hsv(rgb)[1] >= 0.32 and 0.04 <= _lum(rgb) <= 0.88
    ]
    # Only fall back to theme1.xml accent slots when visible slide XML has no vivid colors;
    # otherwise unused Office default slots (e.g. #0070C0 blue in a red template) pollute the palette.
    if not vivid:
        for slot in ("accent1", "accent2", "accent3", "accent4"):
            if slot in theme_colors and _hsv(theme_colors[slot])[1] >= 0.25:
                vivid.append((theme_colors[slot], 5))

    primary = (24, 92, 208)
    highlight = (232, 168, 36)
    if vivid:
        primary = vivid[0][0]
        p_hue = _hsv(primary)[0]
        min_count = max(2, vivid[0][1] // 10)
        contrasting = [
            rgb for rgb, cnt in vivid[1:]
            if cnt >= min_count and min(abs(_hsv(rgb)[0] - p_hue), 1.0 - abs(_hsv(rgb)[0] - p_hue)) >= 0.08
        ]
        if contrasting:
            highlight = contrasting[0]
        else:
            h, s, v = _hsv(primary)
            shift = 0.09 if (h < 0.08 or h > 0.90) else 0.14
            r, g, b = colorsys.hsv_to_rgb((h + shift) % 1.0, min(0.85, max(0.55, s)), max(0.86, v))
            highlight = (round(r * 255), round(g * 255), round(b * 255))

    # Ensure primary has crisp contrast against light canvas
    if _lum(primary) > 0.45:
        h, s, v = _hsv(primary)
        r, g, b = colorsys.hsv_to_rgb(h, max(0.65, s), 0.62)
        primary = (round(r * 255), round(g * 255), round(b * 255))

    p_h, p_s, _ = _hsv(primary)
    hi_h, hi_s, _ = _hsv(highlight)
    has_blue = 0.54 <= p_h <= 0.68 and p_s >= 0.45
    has_yellow = 0.10 <= hi_h <= 0.18 and hi_s >= 0.50
    has_purple = 0.68 < p_h <= 0.84
    has_teal = 0.42 <= p_h < 0.54
    has_green = 0.24 <= p_h < 0.42
    has_warm_red = p_h < 0.08 or p_h > 0.90

    if has_blue and has_yellow:
        matched_family = "blue-yellow"
        motif = "blueprint"
    elif has_purple:
        matched_family = "blue-purple" if p_h < 0.74 else "lilac-orbit"
        motif = "modern_grid"
    elif has_teal:
        matched_family = "thermal-study"
        motif = "blueprint" if line_count > 35 else "modern_grid"
    elif has_green:
        matched_family = "emerald-bronze"
        motif = "editorial"
    elif has_warm_red:
        matched_family = "wine-editorial"
        motif = "editorial"
    elif has_blue:
        matched_family = "cobalt-poster" if hi_h < 0.22 else "ocean-gold"
        motif = "blueprint" if line_count > 40 else "modern_grid"
    else:
        matched_family = "ledger-study"
        motif = "editorial"

    bg = _mix((255, 255, 255), primary, 0.03)
    surface = _mix((255, 255, 255), primary, 0.09)
    surface_dark = _mix((12, 18, 32), primary, 0.34)
    ink = _mix((18, 24, 36), primary, 0.16)
    muted = _mix(ink, bg, 0.42)
    rule = _mix(bg, ink, 0.18)
    grid = _mix(bg, ink, 0.13)
    grad_end = _mix(primary, (255, 255, 255), 0.22)
    third_r, third_g, third_b = colorsys.hsv_to_rgb((p_h + 0.42) % 1.0, 0.68, 0.62)
    third = (round(third_r * 255), round(third_g * 255), round(third_b * 255))
    fourth_r, fourth_g, fourth_b = colorsys.hsv_to_rgb((p_h + 0.78) % 1.0, 0.62, 0.68)
    fourth = (round(fourth_r * 255), round(fourth_g * 255), round(fourth_b * 255))

    def _usable_font(f: str) -> str:
        if not f or f.startswith("+") or f in {"Calibri", "Calibri Light", "Arial"}:
            return "Noto Sans SC"
        return f

    font_clean = _usable_font(major_font)
    body_clean = _usable_font(minor_font)
    highlight_dark_safe = _ensure_dark_bg_contrast(highlight, surface_dark, min_ratio=4.5)
    stmt_accent = _ensure_dark_bg_contrast(highlight_dark_safe, surface_dark, min_ratio=5.0)
    highlight = highlight_dark_safe

    recipe_design = {
        "theme": "editorial",
        "design": {
            "body_font": body_clean,
            "display_font": font_clean,
            "numeral_font": "Bahnschrift",
            "title_bold": True,
            "composition": "panels",
            "motif": motif,
            "accent_gradient": [_rgb_str(primary), _rgb_str(grad_end)],
            "palette": {
                "background": _rgb_str(bg),
                "surface": _rgb_str(surface),
                "surface_dark": _rgb_str(surface_dark),
                "on_surface_dark": "rgb(250,252,255)",
                "ink": _rgb_str(ink),
                "muted": _rgb_str(muted),
                "accent": _rgb_str(primary),
                "highlight": _rgb_str(highlight),
                "rule": _rgb_str(rule),
                "chart_grid": _rgb_str(grid),
                "table_highlight": _rgb_str(_mix(bg, highlight, 0.24)),
                "header": _rgb_str(surface_dark),
                "on_header": "rgb(252,253,255)",
                "statement": _rgb_str(surface_dark),
                "statement_ink": "rgb(252,253,255)",
                "statement_muted": _rgb_str(_mix((255, 255, 255), primary, 0.18)),
                "statement_accent": _rgb_str(stmt_accent),
                "series": [
                    _rgb_str(primary),
                    _rgb_str(highlight),
                    _rgb_str(third),
                    _rgb_str(fourth),
                ],
            },
        },
    }
    return {
        "source_pptx": pptx_path.name,
        "matched_family_id": matched_family,
        "motif": motif,
        "primary_rgb": _rgb_str(primary),
        "highlight_rgb": _rgb_str(highlight),
        "extracted_recipe_design": recipe_design,
    }
