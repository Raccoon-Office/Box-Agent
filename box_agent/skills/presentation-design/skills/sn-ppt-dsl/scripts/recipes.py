#!/usr/bin/env python3
"""Expand semantic author content into editable SML pages."""

from __future__ import annotations

import argparse
from collections.abc import Mapping
from contextlib import contextmanager
import csv
from decimal import Decimal, InvalidOperation, localcontext
from hashlib import sha256
from io import StringIO
import json
import math
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import sys
import tempfile
from typing import NamedTuple
import unicodedata
import xml.etree.ElementTree as ET

import outline_binding
import native_template_adapter


VENDOR_SCRIPTS = Path(__file__).resolve().parents[1] / "vendor" / "doubao" / "scripts"
if str(VENDOR_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(VENDOR_SCRIPTS))
import xml_lint

INPUT = "content.json"
STATE = "recipe-state.json"
SCHEMA = "ppt_recipes_v1"
AUTHORING_MODE = "semantic-pages-v1"
SML = "https://www.larkoffice.com/sml/2.0"
ET.register_namespace("", SML)
ET.register_namespace("svg", "http://www.w3.org/2000/svg")
FONT = "Noto Sans CJK SC"
ID = re.compile(r"[A-Za-z][A-Za-z0-9_-]{0,63}")
DIGEST = re.compile(r"[a-f0-9]{64}")
SLIDE = re.compile(r"slide_(\d+)\.xml")
BINDING = re.compile(r"\{\{value:([^|{}\n]+)\|([^|{}\n]+)\}\}")
INVALID_XML = re.compile(r"[\x00-\x08\x0b-\x1f\ud800-\udfff\ufffe\uffff]")
CSV_NUMBER = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[Ee][+-]?[0-9]+)?")
OPEN_PUNCTUATION = frozenset("（【《〈〔［｛“‘([{")
CLOSE_PUNCTUATION = frozenset("，。、；：？！）》】〉〕］｝”’…⋯—,.!:;?%％)]}")
BODY_TOKENS = re.compile(
    r"\d{4}-\d{2}-\d{2}"
    r"|(?:vs\.?|VS\.?|较)[ \u00A0]*(?:[A-Za-z0-9]{1,4}[ \u00A0]+)?[+−-]?\d+(?:[,.，．]\d+)*"
    r"|(?:[¥￥$€£][ \u00A0\u3000]?)?[+−-]?[ \u00A0]?\d+(?:[,.，．]\d+)*"
    r"(?:[ \u00A0\u3000]?(?:°[ \u00A0]*[CF]|℃|℉|kWh|MWh|GWh|kW|MW|GW|KB|MB|GB|TB|bps|pp|ms|min|hrs?|"
    r"万亿元|亿元|万元|千元|美元|欧元|万吨|万件|千件|万人|万户|万辆|万次|人次|"
    r"公里|千米|厘米|毫米|公斤|千克|毫克|毫升|平方米|立方米|个百分点|百分点|小时|分钟|秒钟|"
    r"元|吨|克|米|升|个|件|位|人|家|户|辆|次|单|席|倍|条|页|项|类|轮|档|组|年|月|日|周|天|时|分|秒|%|％|‰))?"
    r"|[A-Za-z0-9_]+(?:[.@%+/-][A-Za-z0-9_]+)*|.",
    flags=re.ASCII,
)

THEMES = {
    "paper-teal": {
        "background": "rgb(249,249,244)", "ink": "rgb(25,42,45)", "muted": "rgb(68,87,90)",
        "accent": "rgb(15,103,104)", "surface": "rgb(233,240,234)", "rule": "rgb(205,218,213)",
        "header": "rgb(15,103,104)", "on_header": "rgb(255,255,255)",
        "series": ("rgb(15,103,104)", "rgb(171,77,33)", "rgb(92,91,155)", "rgb(83,116,49)"),
    },
    "midnight-amber": {
        "background": "rgb(19,29,45)", "ink": "rgb(249,248,241)", "muted": "rgb(192,205,219)",
        "accent": "rgb(246,184,93)", "surface": "rgb(35,50,69)", "rule": "rgb(82,100,121)",
        "header": "rgb(246,184,93)", "on_header": "rgb(28,35,50)",
        "series": ("rgb(246,184,93)", "rgb(93,195,211)", "rgb(201,152,229)", "rgb(140,193,133)"),
    },
    "editorial": {
        "family": "editorial",
        "background": "rgb(248,245,238)", "ink": "rgb(38,36,32)", "muted": "rgb(91,82,71)",
        "accent": "rgb(165,55,37)", "highlight": "rgb(198,136,58)",
        "surface": "rgb(240,234,222)", "surface_dark": "rgb(48,36,32)", "on_surface_dark": "rgb(255,250,242)",
        "border": "rgb(216,206,190)", "rule": "rgb(201,191,173)",
        "positive": "rgb(26,128,92)", "warning": "rgb(204,126,34)", "danger": "rgb(192,52,58)",
        "chart_grid": "rgb(222,214,201)",
        "table_highlight": "rgb(248,231,220)",
        "header": "rgb(52,47,41)", "on_header": "rgb(255,251,242)",
        "statement": "rgb(60,44,38)", "statement_ink": "rgb(255,249,235)",
        "statement_muted": "rgb(229,215,194)", "statement_accent": "rgb(250,166,130)",
        "series": ("rgb(165,55,37)", "rgb(50,96,94)", "rgb(188,128,52)", "rgb(97,81,112)"),
        "body_font": "Noto Sans SC", "display_font": "Noto Serif SC",
    },
}

VERIFIED_ICONS = (
    (("增长", "上升", "提升", "上调", "增加", "净额", "峰值", "目标", "收益", "trend", "up"), "iconpark/Arrows/trending-up.svg"),
    (("下降", "下调", "减少", "削峰", "压降", "缩减", "回落", "down"), "iconpark/Arrows/trending-down.svg"),
    (("交接", "流转", "渠道", "迁移", "切换", "同步", "分发", "路由", "transfer"), "iconpark/Arrows/transfer-data.svg"),
    (("通过", "达标", "完成", "核对", "确认", "闭环", "齐全", "准入", "验证", "check"), "iconpark/Character/check-one.svg"),
    (("预警", "风险", "异常", "紧急", "触发", "红线", "超标", "积压", "钓鱼", "回退", "alert"), "iconpark/Base/lightning.svg"),
    (("监测", "诊断", "排查", "范围", "追踪", "审计", "识别", "观察", "口径", "radar"), "iconpark/Base/radar.svg"),
    (("配置", "规则", "策略", "工况", "调度", "制度", "参数", "门槛", "边界", "setting"), "iconpark/Base/setting-two.svg"),
    (("设备", "工具", "维修", "产线", "工位", "装配", "现场", "借用", "物料", "tool"), "iconpark/Base/tool.svg"),
    (("趋势", "周度", "月度", "波动", "曲线", "时段", "窗口", "周期", "日期", "line"), "iconpark/Charts/chart-line.svg"),
    (("占比", "份额", "构成", "达成", "首响", "比例", "ring"), "iconpark/Charts/chart-ring.svg"),
    (("结构", "分布", "对比", "分项", "统计", "差异", "对照", "chart"), "iconpark/Charts/chart-histogram.svg"),
    (("汇总", "全量", "矩阵", "清单", "归档", "台账", "记录", "数据", "data"), "iconpark/Charts/data-all.svg"),
)
FALLBACK_ICONS = (
    "iconpark/Charts/data-all.svg",
    "iconpark/Base/radar.svg",
    "iconpark/Character/check-one.svg",
    "iconpark/Base/setting-two.svg",
)

MOTIFS = ("editorial", "blueprint", "poster", "modern_grid", "split_banner")
COVER_TONES = ("light", "dark", "split")
PAGE_TONES = ("light", "dark")

RECIPES = {
    "cover": ("Open the deck with a title, optional cover image, and optional executive KPI strip", (),
              ("eyebrow", "subtitle", "media", "kpis", "tone")),
    "feature": ("Use a large image to explain a specific example with structured takeaways", ("media", "body"),
                ("eyebrow", "subtitle", "bullets", "stat", "takeaway", "source", "tone")),
    "statement": ("Deliver an executive conclusion, chapter pivot, or synthesis with optional supporting pillars", (),
                  ("eyebrow", "subtitle", "pillars", "takeaway", "source", "tone")),
    "evidence": ("Support a claim with 1–4 multi-layered cards (heading, body, optional metric/bullets/tag) and optional synthesis sidebar",
                 ("items",), ("eyebrow", "subtitle", "summary_panel", "takeaway", "source", "tone", "variant")),
    "comparison": ("Compare 2–3 structured columns with heading, body, optional metric/bullets/tag", ("columns",),
                   ("eyebrow", "subtitle", "takeaway", "source", "tone")),
    "chart": ("Show a native column/bar/line chart or rich vector chart with optional KPI stat, metric breakdown, and analytical insights",
              ("chart_type",),
              ("eyebrow", "subtitle", "data", "data_ref", "svg_spec", "axis", "stat", "breakdown", "insights",
               "show_values", "source", "takeaway", "focus_category", "tone")),
    "table": ("Show a native consulting table (2–6 columns) with optional top KPI summary strip and right-hand analytical insights",
              ("headers", "rows"),
              ("eyebrow", "subtitle", "source", "takeaway", "column_weights", "highlight_rows", "summary_stats", "insights", "tone")),
    "process": ("Show 2–5 ordered execution steps with heading, body, and optional metric/bullets/tag", ("steps",),
                ("eyebrow", "subtitle", "takeaway", "source", "tone")),
    "rules": ("Map 2–4 independent conditions to corresponding actions with optional impact/owner metadata", ("rules",),
              ("eyebrow", "subtitle", "baseline", "takeaway", "source", "tone")),
    "gate": ("Merge 2–4 conditions with explicit all/any logic into a rich action panel", ("conditions", "mode", "action", "detail"),
             ("eyebrow", "subtitle", "bullets", "takeaway", "source", "tone")),
    "template": ("Fill a registered native SML layout", ("template_id", "slots"), ("media", "data", "data_ref", "adapt_theme")),
    "free": ("Keep the existing freely authored SML page", (), ()),
}
ENTRY_FIELDS = {"page", "id", "recipe"}
MISSING = object()
IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp"}
MEDIA_ROLES = ("fact_photo", "scene_illustration")
FOCAL_POINTS = ("center", "top", "bottom", "left", "right")


class _Media(NamedTuple):
    path: str
    focal_point: str
    caption: str | None


class ProductionError(ValueError):
    """A production stage failed after possibly producing a usable PPTX."""

    def __init__(self, stage: str, message: str, runtime_python: str,
                 built_path: str | None = None, errors: list[dict] | None = None):
        super().__init__(message)
        self.stage = stage
        self.runtime_python = runtime_python
        self.built_path = built_path
        self.errors = errors


class ExpansionError(ValueError):
    """Independent authoring errors found in the same expansion."""

    def __init__(self, errors: list[dict]):
        self.errors = errors
        messages = [f"page {issue['page']} ({issue['field']}): {issue['error']}"
                    if issue['page'] is not None else issue['error'] for issue in errors]
        super().__init__(" | ".join(messages))


class _PageChecks:
    def __init__(self, errors: list[dict], page: int | None):
        self.errors = errors
        self.page = page

    def add(self, field: str, message: str, **details) -> None:
        self.errors.append({"page": self.page, "field": field, "error": message, **details})

    @contextmanager
    def capture(self, field: str):
        try:
            yield
        except (ValueError, OSError, csv.Error) as exc:
            self.add(field, str(exc))

    def fields(self, value: dict, required, optional, label: str, *, prefix: str = "") -> None:
        for missing in sorted(set(required) - value.keys()):
            self.add(prefix + missing, f"{label} is missing required field {missing!r}")
        for unknown in sorted(value.keys() - set(required) - set(optional)):
            self.add(prefix + unknown, f"{label} has unsupported field {unknown!r}")


def _hash(data: bytes) -> str:
    return sha256(data).hexdigest()


def _json(data: bytes, label: str) -> dict:
    def unique_object(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(f"{label} contains a duplicate field {key!r}")
            result[key] = value
        return result

    def invalid_constant(token):
        raise ValueError(f"{label} contains invalid JSON number {token}")

    try:
        value = json.loads(data.decode("utf-8-sig"), object_pairs_hook=unique_object,
                           parse_float=Decimal, parse_constant=invalid_constant)
    except InvalidOperation as exc:
        raise ValueError(f"{label} contains a number outside the numeric range") from exc
    if not isinstance(value, dict):
        raise ValueError(f"{label} must be a JSON object")
    return value


def _fields(value, required, optional, label: str) -> dict:
    if not isinstance(value, dict):
        raise ValueError(f"{label} must be an object")
    missing = set(required) - value.keys()
    unknown = value.keys() - set(required) - set(optional)
    if missing or unknown:
        raise ValueError(f"{label} fields are invalid (missing {sorted(missing)}, unknown {sorted(unknown)})")
    return value


def _list(value, low: int, high: int, label: str) -> list:
    if not isinstance(value, list) or not low <= len(value) <= high:
        raise ValueError(f"{label} must contain {low}–{high} items")
    return value


def _text(value, label: str, *, blank: bool = False) -> str:
    if not isinstance(value, str) or not blank and not value.strip():
        raise ValueError(f"{label} must be nonempty text")
    value = value.replace("\r\n", "\n").replace("\r", "\n")
    if len(value) > 16000 or INVALID_XML.search(value):
        raise ValueError(f"{label} is too long or contains unsupported control characters")
    return value


def _label(value, label: str) -> str:
    value = _text(value, label)
    if value.strip() != value or "\n" in value or "\t" in value:
        raise ValueError(f"{label} must be a single line with no surrounding whitespace or tabs")
    return value


def _design_theme(name: str, design) -> dict:
    theme = dict(THEMES[name])
    if design is MISSING:
        return theme
    if name != "editorial":
        raise ValueError("design requires the editorial layout family")
    _fields(design, (), ("body_font", "display_font", "numeral_font", "title_bold", "palette",
                         "composition", "accent_gradient", "motif", "cover_tone", "show_icons"), "design")
    for key in ("body_font", "display_font", "numeral_font"):
        if key in design:
            value = _label(design[key], f"design.{key}")
            if len(value) > 80 or any(char in value for char in "/\\<>:\"&'"):
                raise ValueError(f"design.{key} must be a font family name")
            theme[key] = value
    if "title_bold" in design:
        if type(design["title_bold"]) is not bool:
            raise ValueError("design.title_bold must be boolean")
        theme["title_bold"] = design["title_bold"]
    if "show_icons" in design:
        if type(design["show_icons"]) is not bool:
            raise ValueError("design.show_icons must be boolean")
        theme["show_icons"] = design["show_icons"]
    if "composition" in design:
        if design["composition"] not in ("flat", "panels"):
            raise ValueError("design.composition must be flat or panels")
        theme["composition"] = design["composition"]
    if "motif" in design:
        if design["motif"] not in MOTIFS:
            raise ValueError(f"design.motif must be one of {', '.join(MOTIFS)}")
        theme["motif"] = design["motif"]
    if "cover_tone" in design:
        if design["cover_tone"] not in COVER_TONES:
            raise ValueError(f"design.cover_tone must be one of {', '.join(COVER_TONES)}")
        theme["cover_tone"] = design["cover_tone"]

    def color(value, label):
        match = re.fullmatch(r"rgb\(\s*(\d{1,3})\s*,\s*(\d{1,3})\s*,\s*(\d{1,3})\s*\)", value) if isinstance(value, str) else None
        if not match or any(int(channel) > 255 for channel in match.groups()):
            raise ValueError(f"{label} must be rgb(0..255,0..255,0..255)")
        return "rgb(" + ",".join(str(int(channel)) for channel in match.groups()) + ")"

    if "palette" in design:
        palette = _fields(design["palette"], (), tuple(key for key in THEMES[name]
                          if key not in {"family", "body_font", "display_font"}), "design.palette")
        for key, value in palette.items():
            theme[key] = tuple(color(item, f"design.palette.series[{i}]") for i, item in enumerate(
                _list(value, 4, 4, "design.palette.series"))) if key == "series" else color(value, f"design.palette.{key}")
        if set(palette) & {"background", "ink", "accent", "surface", "muted", "highlight", "surface_dark"}:
            def mix(first, second, ratio):
                left = [int(channel) for channel in re.findall(r"\d+", first)]
                right = [int(channel) for channel in re.findall(r"\d+", second)]
                return "rgb(" + ",".join(str(round(a * (1 - ratio) + b * ratio))
                                         for a, b in zip(left, right)) + ")"
            # Dependent surfaces follow this deck's foundations, including dark divider pages.
            derived = {"surface": mix(theme["background"], theme["accent"], .07),
                       "surface_dark": mix(theme["ink"], theme["accent"], .22),
                       "on_surface_dark": "rgb(252,253,255)",
                       "highlight": mix(theme["accent"], "rgb(245,188,42)", .55),
                       "border": mix(theme["background"], theme["ink"], .13),
                       "muted": mix(theme["ink"], theme["background"], .28),
                       "rule": mix(theme["background"], theme["ink"], .20),
                       "chart_grid": mix(theme["background"], theme["ink"], .15),
                       "table_highlight": mix(theme["background"], theme["accent"], .12),
                       "header": theme.get("surface_dark", theme["ink"]), "on_header": theme["background"],
                       "statement": theme["ink"], "statement_ink": theme["background"],
                       "statement_muted": mix(theme["background"], theme["ink"], .16),
                       "statement_accent": mix(theme["accent"], theme["background"], .50)}
            for key, value in derived.items():
                if key not in palette:
                    theme[key] = value
    if "accent_gradient" in design:
        stops = [color(item, "design.accent_gradient") for item in
                 _list(design["accent_gradient"], 2, 2, "design.accent_gradient")]
        rgba = [stop.replace("rgb(", "rgba(").replace(")", ",1)") for stop in stops]
        theme["accent_fill"] = f"linear-gradient(90deg,{rgba[0]} 0%,{rgba[1]} 100%)"
        theme["accent_stops"] = tuple(stops)
    return theme


def _author_pages(raw: bytes, *, semantic: bool, bound: bool, errors: list[dict]) -> tuple[dict, dict[int, dict]]:
    content = _fields(_json(raw, INPUT), ("version", "pages"), ("theme", "design"), INPUT)
    if type(content["version"]) is not int or content["version"] != 1:
        raise ValueError("content.json version must be 1")
    theme = content.get("theme", "paper-teal")
    if not isinstance(theme, str) or theme not in THEMES:
        raise ValueError(f"unknown theme {theme!r}; use one of {', '.join(THEMES)}")
    pages = {}
    ids = set()
    for position, entry in enumerate(_list(content["pages"], 1, 100, "pages"), 1):
        if not isinstance(entry, dict):
            _PageChecks(errors, None).add(f"pages[{position}]", "page entry must be an object")
            continue
        page, semantic_id, recipe = (entry.get(key) for key in ("page", "id", "recipe"))
        valid_page = type(page) is int and 1 <= page <= 100
        checks = _PageChecks(errors, page if valid_page else None)
        if not valid_page or page in pages:
            checks.add("page", f"entry {position} needs a unique integer page number in 1–100")
        valid_id = isinstance(semantic_id, str) and ID.fullmatch(semantic_id) is not None
        if not valid_id or semantic_id in ids:
            checks.add("id", f"entry {position} needs a unique stable id beginning with an ASCII letter")
        elif valid_id:
            ids.add(semantic_id)
        if not isinstance(recipe, str) or recipe not in RECIPES:
            checks.add("recipe", f"unsupported recipe {recipe!r}; use free SML for custom layouts")
            continue
        if recipe == "free":
            required = ENTRY_FIELDS | {"reason"} if semantic else ENTRY_FIELDS
            checks.fields(entry, required - ENTRY_FIELDS, (*ENTRY_FIELDS, "reason", "notes"), f"free page {page}")
            if "reason" in entry:
                with checks.capture("reason"):
                    _text(entry["reason"], f"free page {page} reason")
        else:
            _, required, optional = RECIPES[recipe]
            needed = {"notes", *required} if bound else {"title", "notes", *required}
            checks.fields(entry, needed, (*ENTRY_FIELDS, "title", *optional, "replace_sha256"), f"page {page}")
        if valid_page and page not in pages:
            pages[page] = entry
    if "theme" not in content and any(entry["recipe"] not in {"template", "free"} for entry in pages.values()):
        raise ValueError("content.json requires theme when using a built-in recipe")
    return _design_theme(theme, content.get("design", MISSING)), pages


def semantic_authoring_required(deck: Path) -> bool:
    """Check the new-task authoring contract while keeping unmarked decks compatible."""
    raw = _read_optional(deck / "task_pack.json")
    if raw is None:
        return False
    contract = _json(raw, "task_pack.json").get("task_contract", {})
    return isinstance(contract, dict) and contract.get("authoring_mode") == AUTHORING_MODE


def semantic_authoring_owner(path: Path) -> Path | None:
    """Find the marked task enclosing a source or copied output, including nested inputs."""
    directory = path if path.is_dir() else path.parent
    for candidate in (directory, *directory.parents):
        if semantic_authoring_required(candidate):
            return candidate
    return None


def _require_page_coverage(pages: Mapping[int, dict], binding: dict) -> None:
    expected = set(binding["page_numbers"])
    if pages.keys() != expected:
        raise ValueError(f"content.json must cover every approved outline page (missing {sorted(expected - pages.keys())}, "
                         f"extra {sorted(pages.keys() - expected)})")


def _em(char: str) -> float:
    if unicodedata.combining(char):
        return 0
    if char == "\t":
        return 2.2
    if unicodedata.east_asian_width(char) in {"W", "F", "A"}:
        return 1
    if char in " ilIjt.,:;!'|":
        return 0.31
    if char in "MW@%&":
        return 0.91
    return 0.69 if char.isupper() else 0.57


def _body_lines(text: str, width: int, size: int, label: str, *, bold: bool = False,
                font: str = FONT, balance: bool = False) -> list[str]:
    # Start with the same glyph metrics as check. Keep a reserve for Office font substitution.
    limit = (width - 8) * 0.95
    lines = []
    for paragraph in text.split("\n"):
        units: list[str] = []
        for token in BODY_TOKENS.findall(paragraph):
            if units and (token.isspace() or token[0] in CLOSE_PUNCTUATION
                          or units[-1].rstrip()[-1:] in OPEN_PUNCTUATION
                          or unicodedata.combining(token[0])):
                units[-1] += token
            else:
                units.append(token)

        widths = [0.0]
        cjk = any(xml_lint.is_cjk_char(char) for char in paragraph)
        for unit in units:
            calibrated = xml_lint.estimate_text_width(unit, size, bold=bold, font_family=font,
                                                     east_asian_context=cjk)
            fallback = sum(_em(char) for char in unit) * size
            widths.append(widths[-1] + max(calibrated, fallback))
        breaks = [0]
        for index in range(len(units)):
            if widths[index + 1] - widths[index] > limit:
                raise ValueError(f"{label} exceeds text capacity (an unbroken token is too wide)")
            if widths[index + 1] - widths[breaks[-1]] > limit:
                breaks.append(index)
        breaks.append(len(units))

        def _core_count(slice_units: list[str]) -> int:
            return sum(
                1 for ch in "".join(slice_units)
                if not ch.isspace()
                and ch not in OPEN_PUNCTUATION
                and ch not in CLOSE_PUNCTUATION
                and not unicodedata.combining(ch)
            )

        # Keep a short last line with its phrase and forbid 1-character CJK widows on the final line.
        for index in range(len(breaks) - 2, 0, -1):
            start, end, following = breaks[index - 1:index + 2]
            is_last_break = index == len(breaks) - 2
            widow_tail = is_last_break and _core_count(units[end:following]) <= 1 and _core_count(units[start:following]) >= 3
            short_tail = widow_tail or (widths[following] - widths[end] < limit / 3)
            minimum = limit * (0.18 if widow_tail else (0.40 if short_tail else 0.62))
            candidates = []
            widow_fix = None
            for cut in range(end, start, -1):
                if widths[cut] - widths[start] < minimum or widths[following] - widths[cut] > limit:
                    break
                valid_widow_split = (_core_count(units[cut:following]) >= 2 and _core_count(units[start:cut]) >= 1)
                if widow_tail and widow_fix is None and valid_widow_split:
                    widow_fix = cut
                if units[cut - 1].rstrip().endswith(tuple("。！？；，、.!?;,")):
                    if not widow_tail or valid_widow_split:
                        breaks[index] = cut
                        break
                    continue
                if balance and short_tail and (not widow_tail or valid_widow_split):
                    candidates.append(cut)
            if breaks[index] == end:
                if candidates:
                    midpoint = (widths[start] + widths[following]) / 2
                    breaks[index] = min(candidates, key=lambda cut: abs(widths[cut] - midpoint))
                elif widow_fix is not None:
                    breaks[index] = widow_fix
        lines.extend("".join(units[start:end]) for start, end in zip(breaks, breaks[1:]))
    return lines


def _line_height(count: int, size: int) -> int:
    return math.ceil(count * size * 1.35 + 2)


def _fit(text: str, width: int, height: int, size: int, label: str) -> None:
    if _line_height(len(_body_lines(text, width, size, label)), size) > height:
        raise ValueError(f"{label} exceeds text capacity at {size} pt; split the content or use free SML")


def _element(parent: ET.Element, tag: str, text: str | None = None, **attrs) -> ET.Element:
    node = ET.SubElement(parent, tag, {key: str(value) for key, value in attrs.items()})
    node.text = text
    return node


def _frame(parent: ET.Element, tag: str, x: int, y: int, w: int, h: int, **attrs) -> ET.Element:
    return _element(parent, tag, topLeftX=x, topLeftY=y, width=w, height=h, **attrs)


def _fill(parent: ET.Element, color: str) -> None:
    _element(_element(parent, "fill"), "fillColor", color=color)


def _content(parent: ET.Element, text: str, size: int, color: str, *, bold: bool = False,
             wrap: bool = True, font: str = FONT, vertical: str = "top", align: str = "left") -> None:
    box = _element(parent, "content", fontFamily=font, fontSize=size, color=color,
                   bold=str(bold).lower(), lineSpacing="multiple:1.2", verticalAlign=vertical,
                   **({} if wrap else {"wrap": "false"}), **({} if align == "left" else {"textAlign": align}))
    for line in text.split("\n"):
        _element(box, "p", line)


def _draw_text(parent: ET.Element, box: tuple[int, int, int, int], value, size: int, color: str,
               label: str, checks: _PageChecks, *, bold: bool = False, explicit_wrap: bool = False,
               font: str = FONT, tight: bool = False, balance: bool = False) -> int:
    if value is MISSING:
        return 0
    with checks.capture(label):
        text = _text(value, label)
        lines = _body_lines(text, box[2], size, label, bold=bold, font=font, balance=balance)
        height = _line_height(len(lines), size)
        if height > box[3]:
            raise ValueError(f"{label} exceeds text capacity at {size} pt; split the content or use free SML")
        if explicit_wrap:
            text = "\n".join(lines)
        shape = _frame(parent, "shape", *box[:3], height if tight else box[3], type="text")
        _content(shape, text, size, color, bold=bold, wrap=not explicit_wrap, font=font)
        return height
    return 0


def _rectangle(parent: ET.Element, x: int, y: int, w: int, h: int, color: str) -> None:
    _fill(_frame(parent, "shape", x, y, w, h, type="rect"), color)


def _card(parent: ET.Element, x: int, y: int, w: int, h: int, fill_color: str, *,
          radius: int = 10, border_color: str | None = None, border_width: int = 1) -> ET.Element:
    shape = _frame(parent, "shape", x, y, w, h, type="round-rect", presetHandlers=radius)
    _fill(shape, fill_color)
    if border_color:
        _element(shape, "border", color=border_color, width=border_width)
    return shape


def _card_left_band(parent: ET.Element, x: int, y: int, w: int, h: int, fill_color: str,
                    band_color: str, *, radius: int = 10, border_color: str | None = None,
                    border_width: int = 1, band_px: int = 6) -> ET.Element:
    card = _card(parent, x, y, w, h, fill_color, radius=radius, border_color=border_color, border_width=border_width)
    inset_y = max(radius, 7)
    bar_h = h - 2 * inset_y
    bar_w = max(3, min(4, band_px - 1))
    if w >= 20 and bar_h >= 6:
        _card(parent, x + 5, y + inset_y, bar_w, bar_h, band_color, radius=min(2, bar_w // 2, bar_h // 2))
    return card


def _card_top_band(parent: ET.Element, x: int, y: int, w: int, h: int, fill_color: str,
                   band_color: str, *, radius: int = 10, border_color: str | None = None,
                   border_width: int = 1, band_px: int = 5) -> ET.Element:
    card = _card(parent, x, y, w, h, fill_color, radius=radius, border_color=border_color, border_width=border_width)
    inset_x = max(radius + 2, 12)
    bar_w = w - 2 * inset_x
    bar_h = max(3, min(4, band_px - 1))
    if h >= 14 and bar_w >= 12:
        _card(parent, x + inset_x, y + 4, bar_w, bar_h, band_color, radius=min(2, bar_w // 2, bar_h // 2))
    return card


def _measure_text(value, width: int, size: int, *, bold: bool = False, font: str = FONT,
                  balance: bool = False) -> int:
    if value is MISSING or not isinstance(value, str) or not value.strip() or width <= 12:
        return 0
    txt = value.replace("\r\n", "\n").replace("\r", "\n")
    try:
        lines = _body_lines(txt, width, size, "measure", bold=bold, font=font, balance=balance)
        return _line_height(len(lines), size)
    except ValueError:
        return 9999


def _fit_size(value, width: int, max_h: int, sizes: tuple[int, ...], *, bold: bool = False,
              font: str = FONT, balance: bool = False) -> int:
    if value is MISSING or not isinstance(value, str) or not value.strip():
        return sizes[0]
    for sz in sizes:
        if _measure_text(value, width, sz, bold=bold, font=font, balance=balance) <= max_h:
            return sz
    return sizes[-1]


def _pill(parent: ET.Element, x: int, y: int, w: int, h: int, fill_color: str,
          text: str | None = None, *, text_color: str = "rgb(255,255,255)", font_size: int = 11,
          font: str = FONT, bold: bool = True, border_color: str | None = None) -> ET.Element:
    shape = _frame(parent, "shape", x, y, w, h, type="slides-full-round-rect")
    _fill(shape, fill_color)
    if border_color:
        _element(shape, "border", color=border_color, width=1)
    if text is not None:
        _content(shape, text, font_size, text_color, bold=bold, wrap=False, font=font,
                 vertical="middle", align="center")
    return shape


def _match_icon(text: str, index: int = 0) -> str:
    lowered = (text or "").lower()
    for keywords, path in VERIFIED_ICONS:
        if any(kw in lowered for kw in keywords):
            return path
    return FALLBACK_ICONS[index % len(FALLBACK_ICONS)]


def _icon_node(parent: ET.Element, x: int, y: int, size: int, icon_path: str, color: str) -> None:
    rgba = color.replace("rgb(", "rgba(").replace(")", ",1)") if color.startswith("rgb(") else color
    icon = _frame(parent, "icon", x, y, size, size, iconType=icon_path)
    _fill(icon, rgba)


def _mix_str(first: str, second: str, ratio: float) -> str:
    left = [int(c) for c in re.findall(r"\d+", first)[:3]]
    right = [int(c) for c in re.findall(r"\d+", second)[:3]]
    if len(left) != 3 or len(right) != 3:
        return first
    return "rgb(" + ",".join(str(round(a * (1 - ratio) + b * ratio)) for a, b in zip(left, right)) + ")"


def _effective_page_theme(theme: dict, page: dict, checks: _PageChecks) -> dict:
    if "tone" not in page:
        return theme
    tone = page["tone"]
    if tone not in PAGE_TONES and not (page.get("recipe") == "cover" and tone in COVER_TONES):
        checks.add("tone", f"tone must be one of {', '.join(COVER_TONES if page.get('recipe') == 'cover' else PAGE_TONES)}")
        return theme
    if tone != "dark" or page.get("recipe") in {"cover", "statement"}:
        return {**theme, "cover_tone": tone} if page.get("recipe") == "cover" else theme
    dark_bg = theme.get("surface_dark") or theme.get("statement") or "rgb(20,30,48)"
    card_bg = _mix_str(dark_bg, "rgb(255,255,255)", 0.09)
    card_hi = _mix_str(dark_bg, theme.get("highlight", theme["accent"]), 0.18)
    on_dark = theme.get("on_surface_dark", "rgb(248,250,255)")
    muted_dark = _mix_str(on_dark, dark_bg, 0.26)
    hi = theme.get("highlight", theme["accent"])
    return {
        **theme,
        "background": dark_bg,
        "surface": card_bg,
        "table_highlight": card_hi,
        "border": _mix_str(dark_bg, on_dark, 0.18),
        "rule": _mix_str(dark_bg, on_dark, 0.20),
        "chart_grid": _mix_str(dark_bg, on_dark, 0.14),
        "ink": on_dark,
        "muted": muted_dark,
        "accent": hi,
        "highlight": theme["accent"],
        "header": _mix_str(dark_bg, theme["accent"], 0.35),
        "on_header": on_dark,
    }


def _draw_motif_chrome(body: ET.Element, theme: dict, *, opening: bool = False) -> None:
    """Render non-overlapping architectural frame accents strictly outside the content bounding box."""
    if theme.get("composition") != "panels":
        return
    motif = theme.get("motif", "modern_grid")
    accent = theme.get("accent_fill", theme["accent"])
    hi = theme.get("highlight", theme["accent"])
    rule = theme.get("rule", "rgb(205,212,224)")
    if motif == "blueprint":
        _rectangle(body, 36, 7, 888, 1, rule)
        _rectangle(body, 36, 531, 888, 1, rule)
        _rectangle(body, 22, 4, 7, 7, hi if opening else theme["accent"])
        _rectangle(body, 930, 527, 7, 7, hi)
        for tx in (64, 96, 128):
            _rectangle(body, tx, 8, 1, 3, rule)
        for tx in (768, 800, 832, 864, 896):
            _rectangle(body, tx, 528, 1, 3, rule)
    elif motif == "poster" and not opening:
        _rectangle(body, 0, 0, 8, 540, accent)
        _rectangle(body, 882, 0, 26, 6, hi)
    elif motif == "split_banner" and not opening:
        _rectangle(body, 0, 0, 960, 5, theme.get("surface_dark", theme["ink"]))
        _rectangle(body, 52, 0, 108, 5, hi)
    elif not opening:
        _rectangle(body, 0, 0, 960, 4, accent)


def _display_font(theme: dict, value) -> str:
    if not isinstance(value, str) or any(xml_lint.is_cjk_char(char) for char in value):
        return theme.get("display_font", "Noto Serif SC")
    return theme.get("numeral_font", "Georgia")


def _editorial_text(body, box, value, size, color, label, checks, *, font=FONT, bold=False,
                    balance=False) -> int:
    return _draw_text(body, box, value, size, color, label, checks, font=font, bold=bold,
                      explicit_wrap=True, tight=True, balance=balance)


def _picture(body: ET.Element, frame: tuple[int, int, int, int], media: _Media, *,
             rounded: bool = False, border_color: str | None = None) -> None:
    image = _frame(body, "img", *frame, src="../" + media.path)
    anchor = {} if media.focal_point == "center" else {"anchor": media.focal_point}
    if rounded:
        _element(image, "crop", type="round-rect", presetHandlers=12, **anchor)
    else:
        _element(image, "crop", type="rect", **anchor)
    if border_color:
        _element(image, "border", color=border_color, width=1)


def _bullet_block(values, minimum: int, maximum: int, field: str, checks: _PageChecks,
                  *, prefix: str = "• ", data=MISSING) -> str | object:
    if values is MISSING:
        return MISSING
    with checks.capture(field):
        raw_items = _list(values, minimum, maximum, field)
        cleaned = []
        for idx, item in enumerate(raw_items):
            sub_field = f"{field}[{idx}]"
            with checks.capture(sub_field):
                txt = _text(item, sub_field)
                if data is not MISSING and data is not None:
                    txt = _bind_text(txt, *data)
                cleaned.append(f"{prefix}{txt}")
        return "\n".join(cleaned) if cleaned else MISSING
    return MISSING


def _editorial_cover(body: ET.Element, page: dict, theme: dict, media: _Media | None,
                     checks: _PageChecks) -> None:
    x, width = 52, 404 if media is not None else 840
    panels = theme.get("composition") == "panels"
    cover_tone = page.get("tone") or theme.get("cover_tone", "light")
    dark_cover = panels and cover_tone == "dark"
    font = theme.get("body_font", FONT)
    num_font = theme.get("numeral_font", font)
    hi = theme.get("highlight", theme["accent"])
    has_kpis = "kpis" in page
    if dark_cover:
        dark_bg = theme.get("surface_dark") or theme.get("statement") or "rgb(18,32,58)"
        c0 = dark_bg.replace("rgb(", "rgba(").replace(")", ",1)")
        c1 = _mix_str(dark_bg, theme["accent"], 0.42).replace("rgb(", "rgba(").replace(")", ",1)")
        _rectangle(body, 0, 0, 488 if media else 960, 540, f"linear-gradient(128deg,{c0} 0%,{c1} 100%)")
        _rectangle(body, 0, 0, 8, 540, hi)
        _rectangle(body, x, 502, 56, 4, theme["surface"])
        _rectangle(body, x + 64, 502, 18, 4, hi)
        ink_main = theme.get("on_surface_dark", "rgb(252,253,255)")
        ink_sub = theme.get("statement_muted", _mix_str(ink_main, dark_bg, 0.22))
        eyebrow_c = hi
    else:
        dark_bg = theme.get("surface_dark", theme["ink"])
        if panels:
            _rectangle(body, 0, 0, 488 if media else 960, 540, theme["surface"])
            _rectangle(body, 0, 0, 8, 540, theme.get("accent_fill", theme["accent"]))
        ink_main = theme["ink"]
        ink_sub = theme["muted"]
        eyebrow_c = theme["accent"]

    _draw_motif_chrome(body, theme, opening=True)
    _rectangle(body, x, 42, 84 if panels else width, 5 if panels else 2,
               theme.get("accent_fill", theme["accent"]))
    if panels:
        _rectangle(body, x + 92, 42, 24, 5, hi)
    eyebrow_val = page.get("eyebrow", MISSING)
    eyebrow_w = min(414, 472 - x) if media else width
    eyebrow_sz = 12 if (media and isinstance(eyebrow_val, str) and len(eyebrow_val) > 22) else 13
    _editorial_text(body, (x, 56, eyebrow_w, 42), eyebrow_val, eyebrow_sz, eyebrow_c,
                    "eyebrow", checks, font=font, bold=True)
    title = page.get("title", MISSING)
    title_top = 108 if has_kpis else 124
    max_title_h = (168 if media else 182) if has_kpis else (200 if media else 224)
    t_bold = theme.get("title_bold", False)
    t_font = _display_font(theme, title)
    title_size = _fit_size(title, width, max_title_h,
                           (42, 38, 34, 30) if media else (48, 42, 36, 32),
                           bold=t_bold, font=t_font, balance=True)
    height = _editorial_text(body, (x, title_top, width, max_title_h), title, title_size,
                             ink_main, "title", checks, font=t_font, balance=True, bold=t_bold)
    sub_top = title_top + height + 14
    max_sub_h = max(48, (376 if has_kpis else 476) - sub_top)
    sub_val = page.get("subtitle", MISSING)
    sub_sz = _fit_size(sub_val, width, max_sub_h, (16, 15, 13) if media else (18, 16, 14),
                       font=font, balance=True)
    _editorial_text(body, (x, sub_top, width, max_sub_h), sub_val, sub_sz,
                    ink_sub, "subtitle", checks, font=font, balance=True)
    if has_kpis:
        kpis = _pairs(page.get("kpis", MISSING), 1, 4, "kpis", checks, ("value", "label"), ("detail",))
        if kpis:
            kpi_gap = 10
            kpi_total_w = 408 if media is not None else width
            kpi_w = (kpi_total_w - kpi_gap * (len(kpis) - 1)) // len(kpis)
            kpi_needs = []
            for kpi in kpis:
                kv = kpi.get("value", MISSING)
                vsz = _fit_size(kv, kpi_w - 24, 36,
                                (20, 18, 15, 13) if media and len(kpis) >= 3 else (22, 19, 16, 14),
                                bold=True, font=num_font)
                vh_m = _measure_text(kv, kpi_w - 24, vsz, bold=True, font=num_font)
                lh_m = _measure_text(kpi.get("label", MISSING), kpi_w - 24, 12, bold=True, font=font)
                dh_m = _measure_text(kpi.get("detail", MISSING), kpi_w - 24, 10, font=font) if "detail" in kpi else 0
                kpi_needs.append(vh_m + lh_m + (dh_m + 3 if dh_m else 0) + 22)
            kpi_h = max(72, min(92, max(kpi_needs) if kpi_needs else 82))
            kpi_y = 388
            for idx, kpi in enumerate(kpis):
                kx = x + idx * (kpi_w + kpi_gap)
                k_fill = (_mix_str(dark_bg, "rgb(255,255,255)", 0.11)
                          if dark_cover else "rgb(255,255,255)")
                k_border = (_mix_str(dark_bg, "rgb(255,255,255)", 0.22)
                            if dark_cover else theme.get("border", theme["rule"]))
                _card_top_band(body, kx, kpi_y, kpi_w, kpi_h, k_fill,
                               hi if idx == 0 else theme["accent"],
                               radius=8, border_color=k_border, band_px=4)
                kv = kpi.get("value", MISSING)
                val_sz = _fit_size(kv, kpi_w - 24, 36,
                                   (20, 18, 15, 13) if media and len(kpis) >= 3 else (22, 19, 16, 14),
                                   bold=True, font=num_font)
                vh = _editorial_text(body, (kx + 12, kpi_y + 10, kpi_w - 24, 36), kv,
                                     val_sz, hi if dark_cover else theme["accent"], f"kpis[{idx}].value",
                                     checks, font=num_font, bold=True)
                lh = _editorial_text(body, (kx + 12, kpi_y + 12 + vh, kpi_w - 24, 26), kpi.get("label", MISSING),
                                     12, ink_main, f"kpis[{idx}].label", checks, font=font, bold=True)
                if "detail" in kpi:
                    _editorial_text(body, (kx + 12, kpi_y + 13 + vh + lh, kpi_w - 24, max(16, kpi_h - 14 - vh - lh)),
                                    kpi["detail"], 10, ink_sub, f"kpis[{idx}].detail", checks, font=font)
    if media is not None:
        _picture(body, (488, 0, 472, 488 if media.caption else 540), media)
        if media.caption:
            _rectangle(body, 488, 488, 472, 52, theme["surface"])
            _editorial_text(body, (506, 499, 425, 32), media.caption, 11, theme["muted"], "media.caption",
                            checks, font=font, balance=True)


def _feature(body: ET.Element, page: dict, theme: dict, media: _Media | None, checks: _PageChecks) -> None:
    x, width = 562, 346
    panels = theme.get("composition") == "panels"
    font = theme.get("body_font", FONT)
    _draw_motif_chrome(body, theme)
    _rectangle(body, x, 38, 78 if panels else width, 5 if panels else 2,
               theme.get("accent_fill", theme["accent"]) if panels else theme["rule"])
    if panels:
        _rectangle(body, x + 86, 38, 22, 5, theme.get("highlight", theme["accent"]))
    y = 52
    if "eyebrow" in page:
        y += _editorial_text(body, (x, y, width, 30), page["eyebrow"], 12, theme["accent"],
                             "eyebrow", checks, font=font, bold=True) + 8
    title = page.get("title", MISSING)
    t_font = _display_font(theme, title)
    t_bold = theme.get("title_bold", panels)
    t_sz = _fit_size(title, width, 114, (28, 25, 22), bold=t_bold, font=t_font, balance=True)
    y += _editorial_text(body, (x, y, width, 114), title, t_sz, theme["ink"], "title", checks,
                         font=t_font, balance=True, bold=t_bold) + 8
    if "subtitle" in page:
        sub_sz = _fit_size(page["subtitle"], width, 46, (14, 13, 12), font=font)
        y += _editorial_text(body, (x, y, width, 46), page["subtitle"], sub_sz, theme["muted"],
                             "subtitle", checks, font=font) + 8
    limit = _editorial_bottom(page)
    stat_reserve = 92 if "stat" in page else 0
    bullets_txt = _bullet_block(page.get("bullets", MISSING), 1, 5, "bullets", checks)
    body_h_cap = max(32, (limit - y - stat_reserve) // 2 if bullets_txt is not MISSING else (limit - y - stat_reserve))
    y += _editorial_text(body, (x, y, width, body_h_cap),
                         page.get("body", MISSING), 13, theme["ink"], "body", checks, font=font) + 8
    if bullets_txt is not MISSING:
        y += _editorial_text(body, (x, y, width, max(24, limit - y - stat_reserve - 6)),
                             bullets_txt, 12, theme["muted"], "bullets", checks, font=font) + 8
    if "stat" in page:
        if panels:
            st_obj = page["stat"] if isinstance(page["stat"], dict) else {}
            sv_h = _measure_text(st_obj.get("value", MISSING), width - 28, 26, bold=True,
                                 font=_display_font(theme, st_obj.get("value")))
            sl_h = _measure_text(st_obj.get("label", MISSING), width - 28, 12, font=font)
            card_h = max(72, min(96, limit - y, sv_h + sl_h + 22))
            _card_left_band(body, x, y, width, card_h, theme["surface"],
                            theme.get("accent_fill", theme["accent"]),
                            radius=10, border_color=theme.get("border", theme["rule"]), band_px=6)
            _editorial_stat(body, page["stat"], theme, MISSING, x + 16, y + 6, width - 28, y + card_h - 6, checks, compact=True)
        else:
            _editorial_stat(body, page["stat"], theme, MISSING, x, y, width, limit, checks)
    if media is not None:
        height = 368 if media.caption and "takeaway" in page else 396
        _picture(body, (52, 42, 488, height), media, rounded=panels,
                 border_color=theme.get("border", theme["rule"]) if panels else None)
        if media.caption:
            _editorial_text(body, (52, 48 + height, 488, 32), media.caption, 11, theme["muted"], "media.caption",
                            checks, font=font, balance=True)


def _statement(body: ET.Element, page: dict, theme: dict, media: _Media | None, checks: _PageChecks) -> None:
    main = theme.get("statement_ink", theme["ink"])
    muted = theme.get("statement_muted", theme["muted"])
    accent = theme.get("statement_accent", theme["accent"])
    hi = theme.get("highlight", accent)
    font = theme.get("body_font", FONT)
    num_font = theme.get("numeral_font", font)
    panels = theme.get("composition") == "panels"
    stmt_bg = theme.get("statement", theme["ink"])
    has_pillars = "pillars" in page
    if panels:
        _rectangle(body, 0, 0, 8, 540, hi)
        if "takeaway" not in page and "source" not in page:
            _rectangle(body, 53, 498, 120, 3, accent)
    _rectangle(body, 53, 42, 92 if panels else 854, 5 if panels else 2,
               theme.get("accent_fill", accent))
    if panels:
        _rectangle(body, 153, 42, 24, 5, hi)
    _editorial_text(body, (53, 56, 854, 34), page.get("eyebrow", MISSING), 13, hi if panels else accent,
                    "eyebrow", checks, font=font, bold=True)
    title = page.get("title", MISSING)
    t_font = _display_font(theme, title)
    if has_pillars:
        t_bold = theme.get("title_bold", True)
        t_sz = _fit_size(title, 840, 102, (32, 29, 26), bold=t_bold, font=t_font, balance=True)
        height = _editorial_text(body, (53, 92, 840, 102), title, t_sz, main, "title", checks,
                                 font=t_font, balance=True, bold=t_bold)
        sub_val = page.get("subtitle", MISSING)
        sub_sz = _fit_size(sub_val, 820, 62, (15, 14, 13), font=font, balance=True)
        sub_h = _editorial_text(body, (53, 100 + height, 820, 62), sub_val, sub_sz, muted,
                                "subtitle", checks, font=font, balance=True)
        pillars = _pairs(page.get("pillars", MISSING), 2, 4, "pillars", checks, ("heading", "body"), ("metric",))
        if pillars:
            min_top = max(226, 112 + height + (sub_h + 12 if sub_h else 0))
            p_bottom = _editorial_bottom(page) - 4
            avail_h = max(120, p_bottom - min_top)
            gap = 14
            p_w = (854 - gap * (len(pillars) - 1)) // len(pillars)
            p_needs = []
            for item in pillars:
                hd = item.get("heading", MISSING)
                h_font = _display_font(theme, hd)
                h_sz = _fit_size(hd, p_w - 32, 54, (19, 17, 15), bold=True, font=h_font)
                mh = (_measure_text(item["metric"], p_w - 32, 22, bold=True, font=num_font) + 4) if "metric" in item else 0
                hh_m = _measure_text(hd, p_w - 32, h_sz, bold=True, font=h_font)
                bh_m = _measure_text(item.get("body", MISSING), p_w - 32, 13, font=font)
                p_needs.append(16 + mh + hh_m + 14 + bh_m + 16)
            p_h = min(avail_h, max(124, max(p_needs) + 8))
            p_top = min_top + max(0, min(20, (avail_h - p_h) // 3))
            card_bg = _mix_str(stmt_bg, "rgb(255,255,255)", 0.09)
            card_bd = _mix_str(stmt_bg, "rgb(255,255,255)", 0.20)
            for idx, item in enumerate(pillars):
                px = 53 + idx * (p_w + gap)
                _card_top_band(body, px, p_top, p_w, p_h, card_bg, hi if idx == 0 else accent,
                               radius=10, border_color=hi if idx == 0 else card_bd, band_px=5)
                cy = p_top + 15
                if "metric" in item:
                    m_sz = _fit_size(item["metric"], p_w - 32, 36, (22, 19, 16), bold=True, font=num_font)
                    cy += _editorial_text(body, (px + 16, cy, p_w - 32, 36), item["metric"], m_sz, hi,
                                          f"pillars[{idx}].metric", checks, font=num_font, bold=True) + 4
                hd = item.get("heading", MISSING)
                h_font = _display_font(theme, hd)
                h_sz = _fit_size(hd, p_w - 32, 54, (19, 17, 15), bold=True, font=h_font)
                hh = _editorial_text(body, (px + 16, cy, p_w - 32, 54), hd, h_sz, main,
                                     f"pillars[{idx}].heading", checks, font=h_font, bold=True)
                cy += hh + 6
                _rectangle(body, px + 16, cy, min(40, p_w - 32), 2, accent)
                cy += 8
                b_sz = _fit_size(item.get("body", MISSING), p_w - 32, max(24, p_top + p_h - 12 - cy), (13, 12, 11), font=font)
                _editorial_text(body, (px + 16, cy, p_w - 32, max(24, p_top + p_h - 12 - cy)),
                                item.get("body", MISSING), b_sz, muted, f"pillars[{idx}].body", checks, font=font)
    else:
        t_bold = theme.get("title_bold", False)
        t_sz = _fit_size(title, 838, 192, (42, 38, 34), bold=t_bold, font=t_font, balance=True)
        height = _editorial_text(body, (53, 134, 838, 192), title, t_sz, main, "title", checks,
                                 font=t_font, balance=True, bold=t_bold)
        _editorial_text(body, (53, 152 + height, 760, 128), page.get("subtitle", MISSING), 18, muted,
                        "subtitle", checks, font=font, balance=True)


def _editorial_header(body: ET.Element, title, theme: dict, checks: _PageChecks,
                      *, page_num: int | None = None, eyebrow=MISSING, subtitle=MISSING) -> int:
    panels = theme.get("composition") == "panels"
    font = theme.get("body_font", FONT)
    _draw_motif_chrome(body, theme)
    _rectangle(body, 52, 20 if panels else 28, 72 if panels else 856, 4 if panels else 1,
               theme.get("accent_fill", theme["accent"]) if panels else theme["rule"])
    if panels:
        _rectangle(body, 130, 20, 20, 4, theme.get("highlight", theme["accent"]))
        if eyebrow is not MISSING:
            _editorial_text(body, (160, 12, 668, 22), eyebrow, 12, theme["accent"], "eyebrow",
                            checks, font=font, bold=True)
        if page_num is not None:
            _pill(body, 864, 14, 44, 20, theme["surface"], f"{page_num:02d}",
                  text_color=theme["accent"], font_size=10,
                  font=theme.get("numeral_font", font),
                  border_color=theme.get("border", theme["rule"]))
    title_w = 796 if panels and page_num is not None else 856
    t_font = _display_font(theme, title)
    t_bold = theme.get("title_bold", panels)
    title_sz = _fit_size(title, title_w, 82, (29, 26, 23, 21), bold=t_bold, font=t_font, balance=True)
    height = _editorial_text(body, (52, 35, title_w, 82), title, title_sz, theme["ink"], "title", checks,
                             font=t_font, balance=True, bold=t_bold)
    cursor = 39 + height
    if subtitle is not MISSING:
        sub_sz = _fit_size(subtitle, 856, 44, (14, 13, 12), font=font)
        sub_h = _editorial_text(body, (52, cursor, 856, 44), subtitle, sub_sz, theme["muted"], "subtitle",
                                checks, font=font)
        cursor += sub_h + 5
    else:
        cursor += 4
    if panels:
        _rectangle(body, 52, cursor, 856, 1, theme["rule"])
        cursor += 4
    return cursor


def _editorial_bottom(page: dict) -> int:
    if "takeaway" in page:
        return 450
    return 490 if "source" in page else 504


def _editorial_footer(body: ET.Element, page: dict, theme: dict, checks: _PageChecks,
                      evidence_bottom: int | None = None) -> None:
    font = theme.get("body_font", FONT)
    panels = theme.get("composition") == "panels"
    is_stmt = page.get("recipe") == "statement"
    bar_bottom = None
    if "takeaway" in page:
        tk = page["takeaway"]
        if panels and page.get("recipe") != "feature":
            fill_c = (_mix_str(theme.get("statement", theme["ink"]), "rgb(255,255,255)", 0.10)
                      if is_stmt else theme["surface"])
            txt_c = theme.get("statement_ink", theme["ink"]) if is_stmt else theme["ink"]
            tk_sz = _fit_size(tk, 822, 40, (14, 13, 12), bold=True, font=font)
            tk_h = _measure_text(tk, 822, tk_sz, bold=True, font=font)
            bar_h = max(34, min(46, (tk_h or 20) + 12))
            if evidence_bottom is not None and evidence_bottom < 424:
                bar_y = max(388, evidence_bottom + 18)
            else:
                bar_y = 456
            _card_left_band(body, 52, bar_y, 856, bar_h, fill_c,
                            theme.get("accent_fill", theme["accent"]), radius=8,
                            border_color=theme.get("highlight", theme["accent"]) if is_stmt else theme.get("border", theme["rule"]),
                            band_px=6)
            pad_y = max(4, (bar_h - (tk_h or 20)) // 2)
            _editorial_text(body, (70, bar_y + pad_y, 822, max(22, bar_h - pad_y - 2)), tk, tk_sz, txt_c,
                            "takeaway", checks, bold=True, font=font)
            bar_bottom = bar_y + bar_h
        else:
            _rectangle(body, 52, 464, 31, 2, theme["accent"])
            _editorial_text(body, (99, 456, 809, 44), tk, 14, theme["accent"], "takeaway",
                            checks, bold=True, font=font)
            bar_bottom = 500
    if "source" in page:
        src_c = theme.get("statement_muted", theme["muted"]) if is_stmt else theme["muted"]
        if bar_bottom is not None:
            y = min(504, bar_bottom + 6)
        elif evidence_bottom is not None:
            y = min(496, evidence_bottom + 12)
        else:
            y = 496
        _editorial_text(body, (52, y, 856, max(20, 540 - y)), page["source"], 10, src_c,
                        "source", checks, font=font)


def _pairs(values, minimum: int, maximum: int, field: str, checks: _PageChecks,
           keys: tuple[str, ...] = ("heading", "body"),
           optional: tuple[str, ...] = ()) -> list[dict]:
    if values is MISSING:
        return []
    with checks.capture(field):
        items = _list(values, minimum, maximum, field)
        pairs = []
        for index, item in enumerate(items):
            label = f"{field}[{index}]"
            if not isinstance(item, dict):
                checks.add(label, f"{label} must be an object")
                pairs.append({})
            else:
                checks.fields(item, keys, optional, label, prefix=label + ".")
                pairs.append(item)
        return pairs
    return []


def _cover(body: ET.Element, page: dict, theme: dict, checks: _PageChecks) -> None:
    _rectangle(body, 60, 84, 60, 6, theme["accent"])
    if "eyebrow" in page:
        _draw_text(body, (60, 110, 840, 27), page["eyebrow"], 15, theme["accent"], "eyebrow", checks, bold=True)
    height = _draw_text(body, (60, 171, 840, 147), page.get("title", MISSING), 50, theme["ink"], "title", checks,
                        bold=True, explicit_wrap=True, tight=True, balance=True)
    if "subtitle" in page:
        _draw_text(body, (60, 188 + height, 772, 108), page["subtitle"], 24, theme["muted"], "subtitle", checks,
                   explicit_wrap=True, tight=True, balance=True)


def _header(body: ET.Element, title, theme: dict, checks: _PageChecks) -> None:
    _draw_text(body, (50, 40, 860, 98), title, 34, theme["ink"], "title", checks, bold=True, explicit_wrap=True)
    _rectangle(body, 50, 143, 860, 2, theme["rule"])


def _footer(body: ET.Element, page: dict, theme: dict, checks: _PageChecks) -> None:
    if "takeaway" in page:
        _draw_text(body, (50, 455, 860, 49), page["takeaway"], 17, theme["accent"], "takeaway", checks, bold=True)
    if "source" in page:
        y = 507 if "takeaway" in page else 482
        _draw_text(body, (50, y, 860, 28 if y == 507 else 47), page["source"], 12, theme["muted"], "source", checks)


def _evidence(body: ET.Element, page: dict, theme: dict, checks: _PageChecks) -> None:
    items = _pairs(page.get("items", MISSING), 1, 4, "items", checks)
    if not items:
        return
    row = min(107, (275 if "takeaway" in page else 326) // len(items))
    for index, item in enumerate(items):
        y = 162 + index * row
        _draw_text(body, (54, y + 8, 231, row - 14), item.get("heading", MISSING), 20, theme["accent"],
                   f"items[{index}].heading", checks, bold=True)
        _draw_text(body, (304, y + 8, 604, row - 14), item.get("body", MISSING), 18, theme["ink"],
                   f"items[{index}].body", checks, explicit_wrap=True)
        if index + 1 < len(items):
            _rectangle(body, 50, y + row - 1, 860, 1, theme["rule"])


def _comparison(body: ET.Element, page: dict, theme: dict, checks: _PageChecks) -> None:
    height = 270 if "takeaway" in page else 320
    for index, item in enumerate(_pairs(page.get("columns", MISSING), 2, 2, "columns", checks)):
        x = 50 + index * 440
        _rectangle(body, x, 166, 420, height, theme["surface"])
        _rectangle(body, x + 20, 190, 37, 4, theme["accent"])
        _draw_text(body, (x + 20, 205, 380, 68), item.get("heading", MISSING), 24, theme["accent"],
                   f"columns[{index}].heading", checks, bold=True)
        _draw_text(body, (x + 20, 285, 380, height - 137), item.get("body", MISSING), 19, theme["ink"],
                   f"columns[{index}].body", checks, explicit_wrap=True)


def _process(body: ET.Element, page: dict, theme: dict, checks: _PageChecks) -> None:
    items = _pairs(page.get("steps", MISSING), 2, 4, "steps", checks)
    if not items:
        return
    gap = 28
    width = (860 - gap * (len(items) - 1)) // len(items)
    for index, item in enumerate(items):
        x = 50 + index * (width + gap)
        _rectangle(body, x, 213, width, 3, theme["rule"])
        _draw_text(body, (x, 166, 52, 43), str(index + 1), 25, theme["accent"], "step number", checks, bold=True)
        _draw_text(body, (x, 235, width, 68), item.get("heading", MISSING), 23, theme["ink"],
                   f"steps[{index}].heading", checks, bold=True)
        _draw_text(body, (x, 312, width, 125 if "takeaway" in page else 179), item.get("body", MISSING), 18, theme["muted"],
                   f"steps[{index}].body", checks, explicit_wrap=True)
        if index + 1 < len(items):
            arrow = _element(body, "line", startX=x + width + 4, startY=214, endX=x + width + gap - 4, endY=214)
            _element(arrow, "border", color=theme["accent"], width=1)
            _element(arrow, "endArrow", type="solid-triangle")


def _render_synthesis_panel(body: ET.Element, panel: dict, field: str, theme: dict,
                            x: int, y: int, w: int, h: int, checks: _PageChecks) -> int:
    dark_bg = theme.get("surface_dark", theme["ink"])
    on_dark = theme.get("on_surface_dark", "rgb(252,253,255)")
    muted_dark = _mix_str(on_dark, dark_bg, 0.20)
    hi = theme.get("highlight", theme["accent"])
    font = theme.get("body_font", FONT)
    num_font = theme.get("numeral_font", font)
    heading = panel.get("heading", MISSING)
    h_font = _display_font(theme, heading)
    h_sz = _fit_size(heading, w - 32, 52, (18, 16, 14), bold=True, font=h_font)
    m_sz = _fit_size(panel.get("metric", MISSING), w - 32, 38, (24, 20, 17), bold=True, font=num_font) if "metric" in panel else 20
    bullets_txt = _bullet_block(panel.get("bullets", MISSING), 1, 5, f"{field}.bullets", checks, prefix="▸ ")
    mh = (_measure_text(panel["metric"], w - 32, m_sz, bold=True, font=num_font) + 4) if "metric" in panel else 0
    hh = _measure_text(heading, w - 32, h_sz, bold=True, font=h_font)
    bh = (_measure_text(panel["body"], w - 32, 12, font=font) + 6) if "body" in panel else 0
    b_sz = 12 if h >= 260 else 11
    blh = _measure_text(bullets_txt, w - 32, b_sz, font=font) if bullets_txt is not MISSING else 0
    needed_h = 16 + mh + hh + 14 + bh + blh + 16
    actual_h = max(136, min(h, needed_h + 10))
    _card_top_band(body, x, y, w, actual_h, dark_bg, hi, radius=10, border_color=theme["accent"], band_px=5)
    cy = y + 16
    if "metric" in panel:
        cy += _editorial_text(body, (x + 16, cy, w - 32, 38), panel["metric"], m_sz, hi,
                              f"{field}.metric", checks, font=num_font, bold=True) + 4
    cy += _editorial_text(body, (x + 16, cy, w - 32, 52), heading, h_sz, on_dark,
                          f"{field}.heading", checks, font=h_font, bold=True) + 5
    _rectangle(body, x + 16, cy, min(42, w - 32), 2, hi)
    cy += 8
    if "body" in panel:
        b_cap = max(22, int((y + actual_h - 10 - cy) * 0.45) if bullets_txt is not MISSING else (y + actual_h - 10 - cy))
        b_body_sz = _fit_size(panel["body"], w - 32, b_cap, (12, 11), font=font)
        cy += _editorial_text(body, (x + 16, cy, w - 32, b_cap), panel["body"], b_body_sz, muted_dark,
                              f"{field}.body", checks, font=font) + 5
    if bullets_txt is not MISSING:
        rem = max(22, y + actual_h - 10 - cy)
        bl_sz = _fit_size(bullets_txt, w - 32, rem, (b_sz, 11, 10), font=font)
        _editorial_text(body, (x + 16, cy, w - 32, rem), bullets_txt, bl_sz, on_dark,
                        f"{field}.bullets", checks, font=font)
    return y + actual_h


def _editorial_evidence(body: ET.Element, page: dict, theme: dict, checks: _PageChecks, top: int) -> int | None:
    items = _pairs(page.get("items", MISSING), 1, 4, "items", checks,
                   ("heading", "body"), ("metric", "bullets", "tag"))
    has_panel = "summary_panel" in page
    panel = None
    if has_panel:
        raw_p = page["summary_panel"]
        if not isinstance(raw_p, dict):
            checks.add("summary_panel", "summary_panel must be an object")
        else:
            checks.fields(raw_p, ("heading",), ("body", "bullets", "metric"), "summary_panel", prefix="summary_panel.")
            panel = raw_p
    if not items:
        return None
    if theme.get("composition") == "panels":
        bottom = _editorial_bottom(page)
        min_start = top + 10
        avail_total_h = max(120, bottom - min_start)
        avail_w = 576 if has_panel else 856
        columns = (1 if len(items) <= 3 else 2) if has_panel else (3 if len(items) == 3 else min(len(items), 2))
        rows = math.ceil(len(items) / columns)
        gap_y = 10 if rows >= 2 else 14
        gap_x = 14
        max_row_h = (avail_total_h - (rows - 1) * gap_y) // rows
        width = (avail_w - (columns - 1) * gap_x) // columns
        font = theme["body_font"]
        num_font = theme.get("numeral_font", font)
        hi = theme.get("highlight", theme["accent"])
        t_bold = theme.get("title_bold", True)

        parsed_bullets = [
            _bullet_block(item.get("bullets", MISSING), 1, 5, f"items[{index}].bullets", checks)
            for index, item in enumerate(items)
        ]
        row_heights = []
        for r_idx in range(rows):
            r_items = list(enumerate(items))[r_idx * columns:(r_idx + 1) * columns]
            r_needs = []
            for index, item in r_items:
                hd = item.get("heading", MISSING)
                h_font = _display_font(theme, hd)
                b_txt = parsed_bullets[index]
                if rows == 1:
                    h_sz = _fit_size(hd, width - 32, 56, (19, 17, 15), bold=t_bold, font=h_font)
                    hh = _measure_text(hd, width - 32, h_sz, bold=t_bold, font=h_font)
                    mh = (_measure_text(item["metric"], width - 32, 20, bold=True, font=num_font) + 4) if "metric" in item else 0
                    bh = _measure_text(item.get("body", MISSING), width - 32, 13, font=font)
                    blh = (_measure_text(b_txt, width - 32, 12, font=font) + 4) if b_txt is not MISSING else 0
                    tg = 22 if "tag" in item else 0
                    r_needs.append(32 + hh + mh + 10 + bh + blh + tg + 14)
                else:
                    inline_m = ("metric" in item and width >= 360 and isinstance(item["metric"], str)
                                and len(item["metric"]) <= 18 and not theme.get("show_icons"))
                    r_res = 152 if inline_m else (34 if theme.get("show_icons") else 14)
                    h_sz = _fit_size(hd, max(120, width - 46 - r_res), 46, (17, 15, 14), bold=t_bold, font=h_font)
                    hh = max(20, _measure_text(hd, max(120, width - 46 - r_res), h_sz, bold=t_bold, font=h_font))
                    mh = 0 if (inline_m or "metric" not in item) else (_measure_text(item["metric"], width - 32, 15, bold=True, font=num_font) + 3)
                    b_sz = 12 if b_txt is MISSING else 11
                    bh = _measure_text(item.get("body", MISSING), width - 32, b_sz, font=font)
                    blh = (_measure_text(b_txt, width - 32, 11, font=font) + 3) if b_txt is not MISSING else 0
                    tg = 20 if "tag" in item else 0
                    r_needs.append(10 + hh + 4 + mh + bh + blh + tg + 12)
            min_card = 96 if rows >= 2 else 132
            row_heights.append(min(max_row_h, max(min_card, max(r_needs) + 10)))

        total_grid_h = sum(row_heights) + (rows - 1) * gap_y
        start = min_start + max(0, min(22, (avail_total_h - total_grid_h) // 3))
        row_tops = []
        acc_y = start
        for rh in row_heights:
            row_tops.append(acc_y)
            acc_y += rh + gap_y

        for index, item in enumerate(items):
            r_idx = index // columns
            height = row_heights[r_idx]
            x = 52 + index % columns * (width + gap_x)
            y = row_tops[r_idx]
            is_lead = index == 0 and len(items) >= 2
            card_fill = theme.get("table_highlight", theme["surface"]) if is_lead and len(items) > 1 else theme["surface"]
            if len(items) == 1:
                card_fill = theme["surface"]
            _card_left_band(body, x, y, width, height, card_fill,
                            hi if is_lead else theme.get("accent_fill", theme["accent"]),
                            radius=10,
                            border_color=theme["accent"] if is_lead else theme.get("border", theme["rule"]),
                            band_px=6)
            heading = item.get("heading", MISSING)
            h_font = _display_font(theme, heading)
            bullets_txt = parsed_bullets[index]
            if rows == 1:
                show_badge_row = height >= 96
                head_y = y + 10
                if show_badge_row:
                    _pill(body, x + 16, y + 10, 32, 18,
                          theme["accent"] if is_lead else theme.get("table_highlight", theme["background"]),
                          f"{index + 1:02d}",
                          text_color="rgb(255,255,255)" if is_lead else theme["accent"],
                          font_size=10, font=num_font)
                    if theme.get("show_icons"):
                        icon_slug = _match_icon(f"{heading} {item.get('body', '')}", index)
                        _icon_node(body, x + width - 34, y + 10, 18, icon_slug, theme["accent"])
                    head_y = y + 32
                h_max = max(26, min(62, height - (head_y - y) - 24))
                h_sz = _fit_size(heading, width - 32, h_max, (19, 17, 15), bold=t_bold, font=h_font)
                used = _editorial_text(body, (x + 16, head_y, width - 32, h_max), heading,
                                       h_sz, theme["ink"], f"items[{index}].heading", checks,
                                       font=h_font, bold=t_bold)
                cy = head_y + used + 4
                if "metric" in item:
                    m_sz = _fit_size(item["metric"], width - 32, 32, (21, 18, 15), bold=True, font=num_font)
                    cy += _editorial_text(body, (x + 16, cy, width - 32, 32), item["metric"], m_sz,
                                          theme["accent"], f"items[{index}].metric", checks,
                                          font=num_font, bold=True) + 4
                if y + height - cy > 44:
                    _rectangle(body, x + 16, cy, min(44, width - 32), 2, hi if is_lead else theme["rule"])
                    cy += 7
            else:
                _pill(body, x + 16, y + 10, 28, 17,
                      theme["accent"] if is_lead else theme.get("table_highlight", theme["background"]),
                      f"{index + 1:02d}",
                      text_color="rgb(255,255,255)" if is_lead else theme["accent"],
                      font_size=9, font=num_font)
                inline_metric = ("metric" in item and width >= 360 and isinstance(item["metric"], str)
                                 and len(item["metric"]) <= 18 and not theme.get("show_icons"))
                if theme.get("show_icons"):
                    icon_slug = _match_icon(f"{heading} {item.get('body', '')}", index)
                    _icon_node(body, x + width - 32, y + 10, 16, icon_slug, theme["accent"])
                right_res = 154 if inline_metric else (36 if theme.get("show_icons") else 16)
                head_y = y + 9
                head_w = max(120, width - 50 - right_res)
                h_sz = _fit_size(heading, head_w, 46, (17, 15, 14), bold=t_bold, font=h_font)
                used = _editorial_text(body, (x + 50, head_y, head_w, 46), heading,
                                       h_sz, theme["ink"], f"items[{index}].heading", checks,
                                       font=h_font, bold=t_bold)
                if inline_metric:
                    im_sz = _fit_size(item["metric"], 136, 26, (15, 13, 12), bold=True, font=num_font)
                    _editorial_text(body, (x + width - 150, y + 9, 136, 26), item["metric"], im_sz,
                                    theme["accent"], f"items[{index}].metric", checks,
                                    font=num_font, bold=True)
                cy = head_y + max(used, 20) + 4
                if "metric" in item and not inline_metric:
                    m_sz = _fit_size(item["metric"], width - 32, 26, (16, 14, 13), bold=True, font=num_font)
                    cy += _editorial_text(body, (x + 16, cy, width - 32, 26), item["metric"], m_sz,
                                          theme["accent"], f"items[{index}].metric", checks,
                                          font=num_font, bold=True) + 3
            tag_reserve = 20 if "tag" in item and height >= (116 if rows >= 2 else 112) else 0
            avail_body_h = max(18, y + height - 8 - tag_reserve - cy)
            pref_body_sz = (12, 11) if rows >= 2 and bullets_txt is not MISSING else ((13, 12, 11) if rows == 1 else (12, 11))
            if bullets_txt is not MISSING:
                b_raw_h = _measure_text(item.get("body", MISSING), width - 32, pref_body_sz[0], font=font)
                body_cap = max(18, min(max(20, avail_body_h - 22), max(b_raw_h + 2, int(avail_body_h * 0.44))))
            else:
                body_cap = avail_body_h
            body_sz = _fit_size(item.get("body", MISSING), width - 32, body_cap, pref_body_sz, font=font)
            b_used = _editorial_text(body, (x + 16, cy, width - 32, body_cap),
                                     item.get("body", MISSING), body_sz, theme["ink"], f"items[{index}].body",
                                     checks, font=font)
            cy += b_used + 4
            if bullets_txt is not MISSING:
                rem_bl = max(18, y + height - 8 - tag_reserve - cy)
                bl_sz = _fit_size(bullets_txt, width - 32, rem_bl, (11,) if rows >= 2 else (12, 11), font=font)
                _editorial_text(body, (x + 16, cy, width - 32, rem_bl),
                                bullets_txt, bl_sz, theme["muted"], f"items[{index}].bullets",
                                checks, font=font)
            if "tag" in item:
                if tag_reserve:
                    tag_y = y + height - 19
                    _rectangle(body, x + 16, tag_y - 2, width - 32, 1, theme["rule"])
                    _editorial_text(body, (x + 16, tag_y, width - 32, 16), item["tag"], 10,
                                    theme["accent"], f"items[{index}].tag", checks, font=font, bold=True)
                else:
                    with checks.capture(f"items[{index}].tag"):
                        _text(item["tag"], f"items[{index}].tag")
        grid_bottom = row_tops[-1] + row_heights[-1]
        if panel is not None:
            panel_bottom = _render_synthesis_panel(body, panel, "summary_panel", theme, 644, start, 264,
                                                   max(total_grid_h, bottom - start), checks)
            grid_bottom = max(grid_bottom, panel_bottom)
        return grid_bottom
    font = theme["body_font"]
    y = top + 8
    bottom = _editorial_bottom(page)
    for index, item in enumerate(items):
        _rectangle(body, 52, y, 856, 1, theme["rule"])
        y += 8
        heading = _editorial_text(body, (52, y, 224, max(0, bottom - y)), item.get("heading", MISSING),
                                  18, theme["accent"], f"items[{index}].heading", checks,
                                  font=_display_font(theme, item.get("heading")), balance=True, bold=True)
        if "metric" in item:
            heading += 3 + _editorial_text(body, (52, y + heading + 3, 224, max(0, bottom - y - heading)),
                                           item["metric"], 15, theme["ink"], f"items[{index}].metric", checks,
                                           font=font, bold=True)
        text = _editorial_text(body, (296, y, 612, max(0, bottom - y)), item.get("body", MISSING),
                               13, theme["ink"], f"items[{index}].body", checks, font=font)
        bullets_txt = _bullet_block(item.get("bullets", MISSING), 1, 5, f"items[{index}].bullets", checks)
        if bullets_txt is not MISSING:
            text += 4 + _editorial_text(body, (296, y + text + 4, 612, max(0, bottom - y - text - 4)),
                                        bullets_txt, 12, theme["muted"], f"items[{index}].bullets", checks, font=font)
        if "tag" in item:
            with checks.capture(f"items[{index}].tag"):
                _text(item["tag"], f"items[{index}].tag")
        y += max(heading, text, 26) + 10
    if panel is not None:
        with checks.capture("summary_panel.heading"):
            _text(panel.get("heading", MISSING), "summary_panel.heading")
    return y


def _editorial_comparison(body: ET.Element, page: dict, theme: dict, checks: _PageChecks, top: int) -> int | None:
    columns = _pairs(page.get("columns", MISSING), 2, 3, "columns", checks,
                     ("heading", "body"), ("metric", "bullets", "tag"))
    if not columns:
        return None
    min_y = top + 12
    bottom = _editorial_bottom(page)
    panels = theme.get("composition") == "panels"
    ncols = len(columns)
    gap = (38 if panels else 40) if ncols == 2 else 16
    col_w = (856 - gap * (ncols - 1)) // ncols
    font = theme["body_font"]
    num_font = theme.get("numeral_font", font)
    t_bold = theme.get("title_bold", True)
    inset = 18 if panels else 0
    width = col_w - 2 * inset

    parsed_bullets = [
        _bullet_block(item.get("bullets", MISSING), 1, 6, f"columns[{index}].bullets", checks)
        for index, item in enumerate(columns)
    ]
    col_needs = []
    for index, item in enumerate(columns):
        hd = item.get("heading", MISSING)
        h_font = _display_font(theme, hd)
        h_sz = _fit_size(hd, width, 68, (18, 16, 15) if ncols == 3 else (20, 18, 16), bold=t_bold, font=h_font, balance=True)
        hh = _measure_text(hd, width, h_sz, bold=t_bold, font=h_font, balance=True)
        mh = (_measure_text(item["metric"], width, 22 if ncols == 2 else 19, bold=True, font=num_font) + 5) if "metric" in item else 0
        bh = _measure_text(item.get("body", MISSING), width, 13, font=font)
        b_txt = parsed_bullets[index]
        blh = (_measure_text(b_txt, width, 12, font=font) + 6) if b_txt is not MISSING else 0
        tg = 24 if ("tag" in item and panels) else 0
        col_needs.append(16 + hh + 5 + mh + (9 if panels else 0) + bh + blh + tg + 16)

    avail_h = max(140, bottom - min_y)
    card_h = min(avail_h, max(156, max(col_needs) + 12)) if panels else avail_h
    y = min_y + (max(0, min(24, (avail_h - card_h) // 3)) if panels else 0)

    if not panels and ncols == 2:
        _rectangle(body, 479, y, 1, card_h - 10, theme["rule"])
    for index, item in enumerate(columns):
        x = 52 + index * (col_w + gap)
        is_target = index == ncols - 1
        if panels:
            card_fill = theme.get("table_highlight", theme["surface"]) if is_target else theme["surface"]
            _card_top_band(body, x, y, col_w, card_h, card_fill,
                           theme.get("accent_fill", theme["accent"]) if is_target else theme["muted"],
                           radius=10,
                           border_color=theme["accent"] if is_target else theme.get("border", theme["rule"]),
                           border_width=2 if is_target else 1, band_px=5)
        else:
            _rectangle(body, x, y, col_w, 2, theme["accent"] if is_target else theme["rule"])
        cy = y + 16
        heading = item.get("heading", MISSING)
        h_font = _display_font(theme, heading)
        head_sz = _fit_size(heading, width, 68, (18, 16, 15) if ncols == 3 else (20, 18, 16),
                            bold=t_bold, font=h_font, balance=True)
        title_height = _editorial_text(body, (x + inset, cy, width, 68), heading, head_sz, theme["ink"],
                                       f"columns[{index}].heading", checks, font=h_font,
                                       balance=True, bold=t_bold)
        cy += title_height + 5
        if "metric" in item:
            m_sz = _fit_size(item["metric"], width, 34, (22, 19, 16) if ncols == 2 else (19, 17, 15),
                             bold=True, font=num_font)
            cy += _editorial_text(body, (x + inset, cy, width, 34), item["metric"], m_sz,
                                  theme["accent"] if is_target else theme["ink"], f"columns[{index}].metric",
                                  checks, font=num_font, bold=True) + 5
        if panels:
            _rectangle(body, x + inset, cy, min(48, width), 2,
                       theme["accent"] if is_target else theme["rule"])
            cy += 7
        tag_reserve = 24 if "tag" in item and panels else 0
        bullets_txt = parsed_bullets[index]
        rem_h = max(24, y + card_h - cy - 10 - tag_reserve)
        if bullets_txt is not MISSING:
            b_raw = _measure_text(item.get("body", MISSING), width, 13, font=font)
            b_cap = max(24, min(max(24, rem_h - 24), max(b_raw + 2, int(rem_h * 0.44))))
        else:
            b_cap = rem_h
        b_sz = _fit_size(item.get("body", MISSING), width, b_cap, (13, 12), font=font)
        b_used = _editorial_text(body, (x + inset, cy, width, b_cap), item.get("body", MISSING), b_sz,
                                 theme["ink"] if is_target and panels else theme["muted"],
                                 f"columns[{index}].body", checks, font=font)
        cy += b_used + 5
        if bullets_txt is not MISSING:
            bl_rem = max(20, y + card_h - cy - 10 - tag_reserve)
            bl_sz = _fit_size(bullets_txt, width, bl_rem, (12, 11), font=font)
            _editorial_text(body, (x + inset, cy, width, bl_rem), bullets_txt,
                            bl_sz, theme["ink"] if is_target else theme["muted"], f"columns[{index}].bullets",
                            checks, font=font)
        if "tag" in item:
            if tag_reserve:
                tag_y = y + card_h - 22
                _rectangle(body, x + inset, tag_y - 3, width, 1, theme["rule"])
                _editorial_text(body, (x + inset, tag_y, width, 18), item["tag"], 10,
                                theme["accent"] if is_target else theme["muted"],
                                f"columns[{index}].tag", checks, font=font, bold=True)
            else:
                with checks.capture(f"columns[{index}].tag"):
                    _text(item["tag"], f"columns[{index}].tag")
    if panels and ncols == 2:
        mid_y = y + card_h // 2 - 11
        _pill(body, 465, mid_y, 30, 22, theme["accent"], "VS",
              text_color="rgb(255,255,255)", font_size=10,
              font=num_font)
    return y + card_h


def _editorial_process(body: ET.Element, page: dict, theme: dict, checks: _PageChecks, top: int) -> int | None:
    steps = _pairs(page.get("steps", MISSING), 2, 5, "steps", checks,
                   ("heading", "body"), ("metric", "bullets", "tag"))
    if not steps:
        return None
    panels = theme.get("composition") == "panels"
    gap = (16 if len(steps) >= 4 else 22) if panels else 28
    width = (856 - gap * (len(steps) - 1)) // len(steps)
    min_y = top + (12 if panels else 18)
    bottom = _editorial_bottom(page)
    font = theme["body_font"]
    num_font = theme.get("numeral_font", font)
    if panels:
        parsed_bullets = [
            _bullet_block(item.get("bullets", MISSING), 1, 4, f"steps[{index}].bullets", checks)
            for index, item in enumerate(steps)
        ]
        pref_h_sizes = (16, 15, 14) if len(steps) >= 4 else (18, 16, 15)
        step_needs = []
        for index, item in enumerate(steps):
            hd = item.get("heading", MISSING)
            h_font = _display_font(theme, hd)
            h_sz = _fit_size(hd, width - 28, 68, pref_h_sizes, bold=True, font=h_font, balance=True)
            hh = _measure_text(hd, width - 28, h_sz, bold=True, font=h_font, balance=True)
            mh = (_measure_text(item["metric"], width - 28, 17, bold=True, font=num_font) + 4) if "metric" in item else 0
            bh = _measure_text(item.get("body", MISSING), width - 28, 12, font=font)
            b_txt = parsed_bullets[index]
            blh = (_measure_text(b_txt, width - 28, 11, font=font) + 5) if b_txt is not MISSING else 0
            tg = 22 if "tag" in item else 0
            step_needs.append(40 + hh + 4 + mh + 8 + bh + blh + tg + 14)

        avail_h = max(140, bottom - min_y)
        card_h = min(avail_h, max(152, max(step_needs) + 12))
        y = min_y + max(0, min(24, (avail_h - card_h) // 3))
        hi = theme.get("highlight", theme["accent"])
        for index, item in enumerate(steps):
            x = 52 + index * (width + gap)
            is_last = index + 1 == len(steps)
            _card_top_band(body, x, y, width, card_h,
                           theme.get("table_highlight", theme["surface"]) if is_last else theme["surface"],
                           hi if is_last else theme.get("accent_fill", theme["accent"]),
                           radius=10,
                           border_color=theme["accent"] if is_last else theme.get("border", theme["rule"]),
                           band_px=5)
            _pill(body, x + 14, y + 13, 36, 20, theme["accent"], f"{index + 1:02d}",
                  text_color="rgb(255,255,255)", font_size=11, font=num_font)
            heading = item.get("heading", MISSING)
            h_font = _display_font(theme, heading)
            if theme.get("show_icons"):
                _icon_node(body, x + width - 32, y + 14, 17,
                           _match_icon(f"{heading} {item.get('body', '')}", index), theme["accent"])
            cy = y + 39
            head_sz = _fit_size(heading, width - 28, 68, pref_h_sizes, bold=True, font=h_font, balance=True)
            height = _editorial_text(body, (x + 14, cy, width - 28, 68), heading, head_sz, theme["ink"],
                                     f"steps[{index}].heading", checks, font=h_font,
                                     balance=True, bold=True)
            cy += height + 4
            if "metric" in item:
                m_sz = _fit_size(item["metric"], width - 28, 28, (17, 15, 13), bold=True, font=num_font)
                cy += _editorial_text(body, (x + 14, cy, width - 28, 28), item["metric"], m_sz, theme["accent"],
                                      f"steps[{index}].metric", checks, font=num_font, bold=True) + 4
            _rectangle(body, x + 14, cy, min(36, width - 28), 2, hi if is_last else theme["rule"])
            cy += 6
            tag_reserve = 22 if "tag" in item and card_h >= 148 else 0
            bullets_txt = parsed_bullets[index]
            rem_h = max(20, y + card_h - 8 - tag_reserve - cy)
            if bullets_txt is not MISSING:
                b_raw = _measure_text(item.get("body", MISSING), width - 28, 12, font=font)
                b_cap = max(20, min(max(20, rem_h - 20), max(b_raw + 2, int(rem_h * 0.48))))
            else:
                b_cap = rem_h
            b_sz = _fit_size(item.get("body", MISSING), width - 28, b_cap, (12, 11), font=font)
            b_used = _editorial_text(body, (x + 14, cy, width - 28, b_cap), item.get("body", MISSING), b_sz,
                                     theme["ink"], f"steps[{index}].body", checks, font=font)
            cy += b_used + 4
            if bullets_txt is not MISSING:
                bl_rem = max(18, y + card_h - 8 - tag_reserve - cy)
                bl_sz = _fit_size(bullets_txt, width - 28, bl_rem, (11, 10), font=font)
                _editorial_text(body, (x + 14, cy, width - 28, bl_rem),
                                bullets_txt, bl_sz, theme["muted"], f"steps[{index}].bullets", checks, font=font)
            if "tag" in item:
                if tag_reserve:
                    tag_y = y + card_h - 21
                    _rectangle(body, x + 14, tag_y - 3, width - 28, 1, theme["rule"])
                    _editorial_text(body, (x + 14, tag_y, width - 28, 18), item["tag"], 10,
                                    theme["accent"], f"steps[{index}].tag", checks, font=font, bold=True)
                else:
                    with checks.capture(f"steps[{index}].tag"):
                        _text(item["tag"], f"steps[{index}].tag")
            if not is_last:
                arrow_y = y + card_h // 2
                conn = _element(body, "line", startX=x + width + 2, startY=arrow_y, endX=x + width + gap - 2, endY=arrow_y)
                _element(conn, "border", color=theme["accent"], width=2)
                _element(conn, "endArrow", type="solid-triangle")
        return y + card_h
    y = min_y
    _rectangle(body, 52, y + 52, 856, 1, theme["rule"])
    max_b = y + 120
    for index, item in enumerate(steps):
        x = 52 + index * (width + gap)
        _editorial_text(body, (x, y, 80, 44), f"{index + 1:02}", 30, theme["accent"], "step number",
                        checks, font=theme.get("numeral_font", "Georgia"), bold=True)
        _rectangle(body, x, y + 51, 26, 3, theme["accent"])
        heading = item.get("heading", MISSING)
        height = _editorial_text(body, (x, y + 66, width, 68), heading, 18, theme["ink"],
                                 f"steps[{index}].heading", checks, font=_display_font(theme, heading),
                                 balance=True, bold=True)
        text_y = y + 74 + height
        used = _editorial_text(body, (x, text_y, width, max(0, bottom - text_y)), item.get("body", MISSING), 12,
                               theme["ink"], f"steps[{index}].body", checks, font=font)
        bullets_txt = _bullet_block(item.get("bullets", MISSING), 1, 4, f"steps[{index}].bullets", checks)
        bl_u = 0
        if bullets_txt is not MISSING:
            bl_u = _editorial_text(body, (x, text_y + used + 4, width, max(0, bottom - text_y - used - 4)), bullets_txt, 11,
                                   theme["muted"], f"steps[{index}].bullets", checks, font=font) + 4
        for extra_k in ("metric", "tag"):
            if extra_k in item:
                with checks.capture(f"steps[{index}].{extra_k}"):
                    _text(item[extra_k], f"steps[{index}].{extra_k}")
        max_b = max(max_b, text_y + used + bl_u)
    return max_b


def _rules(body: ET.Element, page: dict, theme: dict, checks: _PageChecks, top: int | None = None) -> int | None:
    rules = _pairs(page.get("rules", MISSING), 2, 4, "rules", checks, ("when", "then"), ("impact", "owner"))
    if not rules:
        return None
    font = theme.get("body_font", FONT)
    min_y = (top if top is not None else 146) + 10
    base_bottom = _editorial_bottom(page) if top is not None else 500
    has_baseline = "baseline" in page
    bottom = (base_bottom - 46) if has_baseline else base_bottom
    if theme.get("composition") == "panels":
        gap = 10 if len(rules) >= 4 else 12
        max_per_row = (bottom - min_y - (len(rules) - 1) * gap) // len(rules)
        hi = theme.get("highlight", theme["accent"])
        t_bold = theme.get("title_bold", True)

        rule_metas = []
        rule_needs = []
        for index, rule in enumerate(rules):
            meta_parts = []
            for mk in ("impact", "owner"):
                if mk in rule:
                    with checks.capture(f"rules[{index}].{mk}"):
                        meta_parts.append(_text(rule[mk], f"rules[{index}].{mk}"))
            meta_str = " · ".join(meta_parts) if meta_parts else MISSING
            rule_metas.append(meta_str)
            cond = rule.get("when", MISSING)
            c_font = _display_font(theme, cond)
            w_sz = _fit_size(cond, 300, max(24, max_per_row - 16), (18, 16, 14), bold=t_bold, font=c_font)
            wh = _measure_text(cond, 300, w_sz, bold=t_bold, font=c_font)
            th_sz = _fit_size(rule.get("then", MISSING), 408, max(22, max_per_row - 18), (14, 13, 12), font=font)
            th = _measure_text(rule.get("then", MISSING), 408, th_sz, font=font)
            mh = (_measure_text(meta_str, 408, 12, font=font) + 4) if meta_str is not MISSING else 0
            rule_needs.append(max(wh, th + mh) + 22)

        height = min(max_per_row, max(50, max(rule_needs) + 4))
        total_rows_h = len(rules) * height + (len(rules) - 1) * gap
        avail_zone = max(total_rows_h, bottom - min_y)
        y = min_y + max(0, min(22, (avail_zone - total_rows_h) // 3))

        for index, rule in enumerate(rules):
            row_y = y + index * (height + gap)
            _card_left_band(body, 52, row_y, 334, height, theme["surface"],
                            theme.get("accent_fill", theme["accent"]), radius=10,
                            border_color=theme.get("border", theme["rule"]), band_px=6)
            _card_left_band(body, 466, row_y, 442, height,
                            theme.get("table_highlight", theme["surface"]), hi, radius=10,
                            border_color=theme["accent"], band_px=6)
            condition = rule.get("when", MISSING)
            c_font = _display_font(theme, condition)
            w_sz = _fit_size(condition, 300, max(22, height - 14), (18, 16, 14), bold=t_bold, font=c_font)
            wh = _measure_text(condition, 300, w_sz, bold=t_bold, font=c_font)
            w_pad = max(6, (height - (wh or 22)) // 2)
            _editorial_text(body, (70, row_y + w_pad, 300, max(22, height - w_pad - 4)), condition, w_sz,
                            theme["accent"], f"rules[{index}].when", checks, font=c_font, bold=t_bold)
            connector = _element(body, "line", startX=398, startY=row_y + height // 2,
                                 endX=454, endY=row_y + height // 2)
            _element(connector, "border", color=theme["accent"], width=2)
            _element(connector, "endArrow", type="solid-triangle")
            meta_str = rule_metas[index]
            m_res = 20 if meta_str is not MISSING else 0
            then_cap = max(20, height - 12 - m_res)
            th_sz = _fit_size(rule.get("then", MISSING), 408, then_cap, (14, 13, 12), font=font)
            th_h = _measure_text(rule.get("then", MISSING), 408, th_sz, font=font)
            mh_h = (_measure_text(meta_str, 408, 12, font=font) + 3) if meta_str is not MISSING else 0
            r_pad = max(6, (height - ((th_h or 20) + mh_h)) // 2)
            t_used = _editorial_text(body, (484, row_y + r_pad, 408, max(20, height - r_pad - m_res - 2)),
                                     rule.get("then", MISSING), th_sz, theme["ink"], f"rules[{index}].then",
                                     checks, font=font)
            if meta_str is not MISSING:
                m_y = row_y + r_pad + t_used + 2
                m_sz = _fit_size(meta_str, 408, max(16, height - (m_y - row_y) - 2), (12, 11, 10), font=font)
                _editorial_text(body, (484, m_y, 408, max(16, height - (m_y - row_y) - 2)),
                                meta_str, m_sz, theme["muted"], f"rules[{index}].impact", checks, font=font)
        cur_end = y + total_rows_h
        if has_baseline:
            bs_val = page["baseline"]
            bs_sz = _fit_size(bs_val, 822, 36, (13, 12), bold=True, font=font)
            bs_h_txt = _measure_text(bs_val, 822, bs_sz, bold=True, font=font)
            bs_h = max(34, min(42, (bs_h_txt or 18) + 12))
            by = min(base_bottom - bs_h, cur_end + 12)
            _card_left_band(body, 52, by, 856, bs_h, theme["surface"], hi, radius=8,
                            border_color=theme.get("border", theme["rule"]), band_px=6)
            bs_pad = max(4, (bs_h - (bs_h_txt or 18)) // 2)
            _editorial_text(body, (70, by + bs_pad, 822, max(20, bs_h - bs_pad - 2)), bs_val, bs_sz,
                            theme["ink"], "baseline", checks, font=font, bold=True)
            cur_end = by + bs_h
        return cur_end
    y = min_y
    for index, rule in enumerate(rules):
        _rectangle(body, 52, y, 856, 1, theme["rule"])
        y += 8
        condition = rule.get("when", MISSING)
        when = _editorial_text(body, (52, y, 329, max(0, bottom - y)), condition, 17,
                               theme["accent"], f"rules[{index}].when", checks,
                               font=_display_font(theme, condition), balance=True, bold=True)
        connector = _element(body, "line", startX=408, startY=y + 11, endX=442, endY=y + 11)
        _element(connector, "border", color=theme["accent"], width=1)
        _element(connector, "endArrow", type="solid-triangle")
        then = _editorial_text(body, (471, y, 437, max(0, bottom - y)), rule.get("then", MISSING), 14,
                               theme["ink"], f"rules[{index}].then", checks, font=font)
        for mk in ("impact", "owner"):
            if mk in rule:
                with checks.capture(f"rules[{index}].{mk}"):
                    _text(rule[mk], f"rules[{index}].{mk}")
        y += max(when, then, 26) + 10
    if has_baseline:
        by = bottom + 10
        _rectangle(body, 52, by + 8, 32, 2, theme["accent"])
        _editorial_text(body, (99, by, 809, 40), page["baseline"], 13, theme["muted"],
                        "baseline", checks, font=font)
        return by + 34
    return y


def _gate(body: ET.Element, page: dict, theme: dict, checks: _PageChecks, top: int | None) -> int | None:
    conditions = []
    with checks.capture("conditions"):
        conditions = [_text(item, f"conditions[{index}]") for index, item in
                      enumerate(_list(page.get("conditions"), 2, 4, "conditions"))]
    mode = page.get("mode")
    if mode not in ("all", "any"):
        checks.add("mode", "gate mode must be all or any")
    bullets_txt = _bullet_block(page.get("bullets", MISSING), 1, 5, "bullets", checks)
    if not conditions or mode not in ("all", "any"):
        return None
    panels = theme.get("composition") == "panels"
    start, bottom = (top if top is not None else 146) + 12, _editorial_bottom(page)
    gap = 10 if len(conditions) >= 4 else 14
    max_cond_slot = (bottom - start - gap * (len(conditions) - 1)) // len(conditions)
    font = theme.get("body_font", FONT)

    cond_sizes = []
    cond_heights = []
    for cond in conditions:
        csz = _fit_size(cond, 314, max(24, max_cond_slot - 14),
                        (16, 15, 14) if len(conditions) == 4 else (17, 16, 14),
                        bold=True, font=font)
        cond_sizes.append(csz)
        cond_heights.append(_measure_text(cond, 314, csz, bold=True, font=font))
    height = min(max_cond_slot, max(46, max(cond_heights) + 18))

    act_raw = page.get("action", MISSING)
    act_sz = _fit_size(act_raw, 336, 72, (22, 19, 17), bold=True, font=font)
    act_h_m = _measure_text(act_raw, 336, act_sz, bold=True, font=font)
    det_raw = page.get("detail", MISSING)
    det_sz = _fit_size(det_raw, 336, 120, (14, 13, 12), font=font)
    det_h_m = _measure_text(det_raw, 336, det_sz, font=font)
    bl_h_m = (_measure_text(bullets_txt, 336, 13, font=font) + 8) if bullets_txt is not MISSING else 0
    needed_box_h = 18 + act_h_m + 18 + det_h_m + bl_h_m + 18
    box_h = max(128, min(bottom - start, needed_box_h + 6))

    left_total_h = height * len(conditions) + gap * (len(conditions) - 1)
    span_h = max(left_total_h, box_h)
    avail_h = max(span_h, bottom - start)
    centre = start + max(0, min(22, (avail_h - span_h) // 3)) + span_h // 2
    centre = max(start + span_h // 2, min(bottom - span_h // 2, centre))
    group_top = centre - left_total_h // 2

    centres = []
    for index, (condition, cond_size, ch_m) in enumerate(zip(conditions, cond_sizes, cond_heights)):
        y = group_top + index * (height + gap)
        padding = max(6, (height - (ch_m or 22)) // 2)
        if panels:
            _card_left_band(body, 52, y, 346, height, theme["surface"],
                            theme["accent"], radius=8,
                            border_color=theme.get("border", theme["rule"]), band_px=5)
        else:
            _rectangle(body, 52, y, 346, height, theme["surface"])
            _rectangle(body, 52, y, 5, height, theme["accent"])
        _editorial_text(body, (68, y + padding, 314, max(22, height - padding - 4)), condition, cond_size, theme["ink"],
                        f"conditions[{index}]", checks, font=font, bold=True)
        cy = y + height // 2
        centres.append(cy)
        connector = _element(body, "line", startX=398, startY=cy, endX=412, endY=cy)
        _element(connector, "border", color=theme["accent"], width=2)
    connector = _element(body, "line", startX=412, startY=centres[0], endX=412, endY=centres[-1])
    _element(connector, "border", color=theme["accent"], width=2)
    connector = _element(body, "line", startX=412, startY=centre, endX=522, endY=centre)
    _element(connector, "border", color=theme["accent"], width=2)
    _element(connector, "endArrow", type="solid-triangle")
    mode_label = "全部满足" if mode == "all" else "任一触发"
    if panels:
        _pill(body, 418, centre - 34, 96, 26, theme.get("table_highlight", theme["surface"]),
              mode_label, text_color=theme["accent"], font_size=13, font=font,
              border_color=theme["accent"])
    else:
        _editorial_text(body, (422, centre - 33, 76, 26), mode_label,
                        13, theme["accent"], "mode", checks, font=font, bold=True)
    box_y = max(start, min(bottom - box_h, centre - box_h // 2))
    if panels and "surface_dark" in theme:
        dark_bg = theme["surface_dark"]
        on_dark = theme.get("on_surface_dark", "rgb(252,253,255)")
        hi = theme.get("highlight", theme["accent"])
        _card_top_band(body, 532, box_y, 376, box_h, dark_bg, hi, radius=12,
                       border_color=theme["accent"], band_px=5)
        cy = box_y + 18
        used = _editorial_text(body, (552, cy, 336, 72), act_raw,
                               act_sz, on_dark, "action", checks, font=font, bold=True)
        cy += used + 8
        _rectangle(body, 552, cy, 44, 2, hi)
        cy += 8
        rem_box = max(24, box_y + box_h - 14 - cy)
        if bullets_txt is not MISSING:
            det_cap = max(24, min(max(24, rem_box - 24), max(det_h_m + 2, int(rem_box * 0.48))))
        else:
            det_cap = rem_box
        d_sz = _fit_size(det_raw, 336, det_cap, (14, 13, 12), font=font)
        d_used = _editorial_text(body, (552, cy, 336, det_cap), det_raw,
                                 d_sz, _mix_str(on_dark, dark_bg, 0.16), "detail", checks, font=font)
        cy += d_used + 6
        if bullets_txt is not MISSING:
            bl_rem = max(20, box_y + box_h - 12 - cy)
            bl_sz = _fit_size(bullets_txt, 336, bl_rem, (13, 12, 11), font=font)
            _editorial_text(body, (552, cy, 336, bl_rem), bullets_txt,
                            bl_sz, on_dark, "bullets", checks, font=font)
    else:
        _rectangle(body, 532, box_y, 376, box_h, theme["surface"])
        _rectangle(body, 532, box_y, 376, 5, theme.get("accent_fill", theme["accent"]))
        cy = box_y + 18
        used = _editorial_text(body, (552, cy, 336, 72), act_raw,
                               act_sz, theme["ink"], "action", checks, font=font, bold=True)
        cy += used + 10
        rem_box = max(24, box_y + box_h - 14 - cy)
        det_cap = max(24, rem_box // 2 if bullets_txt is not MISSING else rem_box)
        d_sz = _fit_size(det_raw, 336, det_cap, (14, 13, 12), font=font)
        d_used = _editorial_text(body, (552, cy, 336, det_cap), det_raw,
                                 d_sz, theme["muted"], "detail", checks, font=font)
        cy += d_used + 6
        if bullets_txt is not MISSING:
            bl_rem = max(20, box_y + box_h - 12 - cy)
            bl_sz = _fit_size(bullets_txt, 336, bl_rem, (13, 12, 11), font=font)
            _editorial_text(body, (552, cy, 336, bl_rem), bullets_txt,
                            bl_sz, theme["ink"], "bullets", checks, font=font)
    return max(group_top + left_total_h, box_y + box_h)


def _table_widths(value, count: int, width: int) -> list[int]:
    weights = [1] * count if value is MISSING else _list(value, count, count, "column_weights")
    if any(type(weight) is not int or not 1 <= weight <= 20 for weight in weights):
        raise ValueError("column_weights must contain integers from 1 to 20")
    total = sum(weights)
    widths = [width * weight // total for weight in weights]
    for index in range(width - sum(widths)):
        widths[index] += 1
    if min(widths) < 56:
        raise ValueError("column_weights make a table column narrower than 56 pt")
    return widths


def _table(body: ET.Element, page: dict, theme: dict, checks: _PageChecks, top: int | None = None) -> int | None:
    headers = data_rows = None
    if "headers" in page:
        with checks.capture("headers"):
            headers = _list(page["headers"], 2, 6, "headers")
    if "rows" in page:
        with checks.capture("rows"):
            data_rows = _list(page["rows"], 1, 100, "rows")
    summary_stats = _pairs(page.get("summary_stats", MISSING), 1, 4, "summary_stats", checks,
                           ("label", "value"), ("detail",))
    insights_txt = _bullet_block(page.get("insights", MISSING), 1, 5, "insights", checks, prefix="▸ ")
    if headers is None or data_rows is None:
        return None
    count = len(headers)
    rows = [headers, *data_rows]
    editorial = top is not None
    panels = editorial and theme.get("composition") == "panels"
    font = theme.get("body_font", FONT)
    num_font = theme.get("numeral_font", font)
    bottom = _editorial_bottom(page) if editorial else (440 if "takeaway" in page else 469 if "source" in page else 510)
    min_top = (top + 10) if editorial else 165
    stats_reserve = (54 + 12) if (editorial and summary_stats) else 0

    side_active = editorial and insights_txt is not MISSING and count <= 5
    x = 52 if editorial else 50
    width = (596 if side_active else 856) if editorial else 860
    widths = None
    with checks.capture("column_weights"):
        try:
            widths = _table_widths(page.get("column_weights", MISSING), count, width)
        except ValueError:
            if side_active:
                side_active = False
                width = 856
                widths = _table_widths(page.get("column_weights", MISSING), count, width)
            else:
                raise
    if widths is None:
        return None
    highlighted = set()
    if "highlight_rows" in page:
        with checks.capture("highlight_rows"):
            entries = _list(page["highlight_rows"], 1, len(data_rows), "highlight_rows")
            if any(type(row) is not int or not 1 <= row <= len(data_rows) for row in entries):
                raise ValueError("highlight_rows must contain 1-based data row numbers")
            highlighted = set(entries)
            if len(highlighted) != len(entries):
                raise ValueError("highlight_rows must be unique")
    compact = editorial and len(data_rows) > 6
    short_tbl = editorial and len(data_rows) <= 5
    if editorial:
        if compact:
            sizes = [12] + [11] * len(data_rows)
        elif short_tbl and count <= 5 and not side_active:
            sizes = [14] + [13] * len(data_rows)
        else:
            sizes = [13] + [12] * len(data_rows)
    else:
        sizes = [18] + [17] * len(data_rows)
    heights = []
    before = len(checks.errors)
    for index, (row, size) in enumerate(zip(rows, sizes)):
        field = "headers" if index == 0 else f"rows[{index - 1}]"
        if not isinstance(row, list) or len(row) != count:
            checks.add(field, f"table row {index + 1} must contain {count} cells")
            continue
        cells = []
        lines = 0
        for col, (value, cell_width) in enumerate(zip(row, widths)):
            with checks.capture(f"{field}[{col}]"):
                label = f"table cell {index + 1},{col + 1}"
                text = _text(value, label, blank=index > 0)
                lines_for_cell = _body_lines(text, max(18, cell_width - 14), size, label,
                                             bold=index == 0 or index in highlighted, font=font)
                lines = max(lines, len(lines_for_cell))
                cells.append("\n".join(lines_for_cell))
        rows[index] = cells
        if compact:
            minimum = 28 if index == 0 else 24
        elif short_tbl:
            minimum = 40 if index == 0 else 36
        elif editorial:
            minimum = 34 if index == 0 else 30
        else:
            minimum = 42 if index == 0 else 36
        heights.append(max(minimum, _line_height(lines, size) + (10 if short_tbl else 8)))
    if len(checks.errors) != before:
        return None
    available = bottom - (min_top + stats_reserve)
    if sum(heights) > available:
        checks.add("rows", f"table exceeds row height capacity ({sum(heights)} pt of rows, {available} pt available); "
                   "split the table or adjust column_weights")
        return None

    bottom_insights_items = (
        [str(it).strip() for it in page.get("insights", []) if isinstance(it, str) and str(it).strip()][:3]
        if (editorial and insights_txt is not MISSING and not side_active) else []
    )
    ins_strip_h = 0
    if bottom_insights_items and available - sum(heights) >= 62:
        ins_gap = 12
        ins_w = (856 - ins_gap * (len(bottom_insights_items) - 1)) // len(bottom_insights_items)
        ins_needs = [
            _measure_text(f"▸ {txt}", ins_w - 28, 12, font=font) + 18
            for txt in bottom_insights_items
        ]
        ins_strip_h = max(44, min(68, max(ins_needs)))
    else:
        bottom_insights_items = []

    rem_after_ins = available - sum(heights) - (ins_strip_h + 12 if ins_strip_h else 0)
    if editorial and not compact and rem_after_ins > 12:
        max_add = 12 if side_active else (8 if short_tbl else 5)
        extra = min(max_add, rem_after_ins // len(heights))
        if extra > 0:
            heights = [h + extra for h in heights]

    table_h = sum(heights)
    total_stack_h = stats_reserve + table_h + (ins_strip_h + 12 if ins_strip_h else 0)
    slack = max(0, (bottom - min_top) - total_stack_h)
    cur_top = min_top + (min(22, slack // 3) if editorial and slack > 18 else 0)

    if editorial and summary_stats:
        s_gap = 12
        s_w = (856 - s_gap * (len(summary_stats) - 1)) // len(summary_stats)
        s_h = 54
        for idx, st in enumerate(summary_stats):
            sx = 52 + idx * (s_w + s_gap)
            _card_left_band(body, sx, cur_top, s_w, s_h,
                            theme.get("table_highlight", theme["surface"]) if idx == 0 else theme["surface"],
                            theme.get("highlight", theme["accent"]) if idx == 0 else theme["accent"],
                            radius=8,
                            border_color=theme["accent"] if idx == 0 else theme.get("border", theme["rule"]),
                            band_px=5)
            lbl = st.get("label", MISSING)
            val = st.get("value", MISSING)
            _editorial_text(body, (sx + 14, cur_top + 7, s_w - 26, 18), lbl, 11, theme["muted"],
                            f"summary_stats[{idx}].label", checks, font=font, bold=True)
            val_line = f"{val}  {st['detail']}" if "detail" in st and isinstance(st["detail"], str) else val
            if "detail" in st:
                with checks.capture(f"summary_stats[{idx}].detail"):
                    _text(st["detail"], f"summary_stats[{idx}].detail")
            v_sz = _fit_size(val_line, s_w - 26, 26, (16, 14, 12), bold=True, font=num_font)
            _editorial_text(body, (sx + 14, cur_top + 25, s_w - 26, 26), val_line, v_sz,
                            theme["accent"] if idx == 0 else theme["ink"],
                            f"summary_stats[{idx}].value", checks, font=num_font, bold=True)
        cur_top += s_h + 12

    table = _frame(body, "table", x, cur_top, width, table_h)
    columns = _element(table, "colgroup")
    for col_w in widths:
        _element(columns, "col", width=col_w)
    numerical = set()
    if editorial:
        for index, column in enumerate(zip(*rows[1:])):
            populated = [value.strip().replace("−", "-") for value in column if value.strip()]
            if populated and all(CSV_NUMBER.fullmatch(value) for value in populated):
                numerical.add(index)
    for index, (row, height, size) in enumerate(zip(rows, heights, sizes)):
        tr = _element(table, "tr", height=height)
        for column, value in enumerate(row):
            cell = _element(tr, "td")
            fill = theme["header"] if index == 0 else theme["surface"] if index % 2 else theme["background"]
            if index in highlighted:
                fill = theme.get("table_highlight", theme["surface"])
            _fill(cell, fill)
            text_color = theme["on_header"] if index == 0 else theme["ink"]
            _content(cell, value, size, text_color, bold=index == 0 or index in highlighted,
                     font=font, vertical="middle" if editorial else "top",
                     align="right" if column in numerical else "left")
    end_y = cur_top + table_h
    if side_active:
        panel_h = max(table_h, min(bottom - cur_top, table_h + 36))
        if panels and "surface_dark" in theme:
            p_end = _render_synthesis_panel(body, {"heading": "关键拆解与判断", "bullets": page["insights"]},
                                            "insights_panel", theme, 664, cur_top, 244, panel_h, checks)
            end_y = max(end_y, p_end)
        else:
            _card(body, 664, cur_top, 244, panel_h, theme["surface"], radius=8, border_color=theme["rule"])
            _editorial_text(body, (680, cur_top + 12, 212, 26), "关键拆解与判断", 16, theme["accent"],
                            "insights", checks, font=font, bold=True)
            _editorial_text(body, (680, cur_top + 42, 212, max(24, panel_h - 54)), insights_txt, 11,
                            theme["ink"], "insights", checks, font=font)
            end_y = max(end_y, cur_top + panel_h)
    elif bottom_insights_items:
        ins_y = end_y + 12
        ins_gap = 12
        ins_w = (856 - ins_gap * (len(bottom_insights_items) - 1)) // len(bottom_insights_items)
        for idx, txt in enumerate(bottom_insights_items):
            ix = 52 + idx * (ins_w + ins_gap)
            _card_left_band(body, ix, ins_y, ins_w, ins_strip_h, theme["surface"],
                            theme.get("highlight", theme["accent"]) if idx == 0 else theme["accent"],
                            radius=8, border_color=theme.get("border", theme["rule"]), band_px=5)
            itxt = f"▸ {txt}"
            isz = _fit_size(itxt, ins_w - 28, ins_strip_h - 10, (12, 11), font=font)
            ih = _measure_text(itxt, ins_w - 28, isz, font=font)
            ipad = max(5, (ins_strip_h - (ih or 18)) // 2)
            _editorial_text(body, (ix + 14, ins_y + ipad, ins_w - 26, max(18, ins_strip_h - ipad - 3)),
                            itxt, isz, theme["ink"], f"insights[{idx}]", checks, font=font)
        end_y = ins_y + ins_strip_h
    return end_y


def _local_path(deck: Path, name, suffixes: set[str] | None, label: str = "data path") -> Path:
    name = _label(name, label)
    relative = PurePosixPath(name)
    if (relative.is_absolute() or "\\" in name or ":" in name or ".." in relative.parts
            or relative.as_posix() != name or suffixes is not None and relative.suffix.lower() not in suffixes):
        raise ValueError(f"expected a deck-relative {label}, got {name!r}")
    path = deck / name
    if not path.resolve().is_relative_to(deck):
        raise ValueError(f"{label} escapes the deck: {name}")
    return path


def _media_path(deck: Path, name, suffixes: set[str] | None = None) -> Path:
    path = _local_path(deck, name, suffixes, "media path")
    assets = deck / "assets"
    if not path.is_relative_to(assets) or path == assets or path.resolve() != path:
        raise ValueError(f"media path must be a regular path under assets/: {name!r}")
    return path


def _media_source(deck: Path, value, sources: dict[Path, bytes]) -> bytes:
    path = _media_path(deck, value)
    if path not in sources:
        sources[path] = path.read_bytes()
    return sources[path]


def _load_media(deck: Path, raw, sources: dict[Path, bytes]) -> _Media:
    media = _fields(raw, ("path", "role"), ("crop", "focal_point", "caption"), "media")
    path = _media_path(deck, media["path"], IMAGE_SUFFIXES)
    role = media["role"]
    if role not in MEDIA_ROLES:
        raise ValueError(f"media.role must be one of {', '.join(MEDIA_ROLES)}")
    if media.get("crop", "cover") != "cover":
        raise ValueError("media.crop must be cover")
    focal_point = media.get("focal_point", "center")
    if focal_point not in FOCAL_POINTS:
        raise ValueError(f"media.focal_point must be one of {', '.join(FOCAL_POINTS)}")
    raw_manifest = _media_source(deck, "assets/sources.json", sources)
    manifest = json.loads(raw_manifest.decode("utf-8-sig"))
    if not isinstance(manifest, list):
        raise ValueError("assets/sources.json must be a list of asset source records")
    asset_name = path.relative_to(deck / "assets").as_posix()
    matches = [item for item in manifest if isinstance(item, dict) and item.get("file") == asset_name]
    if len(matches) != 1 or matches[0].get("role") != role:
        raise ValueError(f"assets/sources.json must have one source record for {asset_name!r} with role {role!r}")
    record = matches[0]
    if record.get("origin") == "image_generation":
        _media_source(deck, record.get("prompt_file"), sources)
    if not _media_source(deck, media["path"], sources):
        raise ValueError(f"media file is empty: {media['path']}")
    caption = _text(media["caption"], "media.caption") if "caption" in media else None
    return _Media(media["path"], focal_point, caption)


def _number(value, label: str) -> float:
    if isinstance(value, str) and CSV_NUMBER.fullmatch(value):
        try:
            value = Decimal(value)
        except InvalidOperation as exc:
            raise ValueError(f"{label} is outside the numeric range") from exc
    if type(value) not in {int, float, Decimal}:
        raise ValueError(f"{label} must be a finite number")
    try:
        number = float(value)
    except OverflowError as exc:
        raise ValueError(f"{label} is outside the native chart numeric range") from exc
    if (not math.isfinite(number) or number == 0 and value != 0
            or number.is_integer() and value == int(value) and int(number) != value):
        raise ValueError(f"{label} is outside the native chart numeric range or precision")
    return number


def _matrix(data: dict) -> tuple[list[str], dict[str, list[float]]]:
    _fields(data, ("categories", "series"), (), "chart data")
    categories = [_label(value, "category") for value in _list(data["categories"], 1, 10, "categories")]
    if len(categories) != len(set(categories)):
        raise ValueError("chart category labels must be unique")
    series = {}
    for item in _list(data["series"], 1, 4, "series"):
        _fields(item, ("name", "values"), (), "series item")
        name = _label(item["name"], "series name")
        if name in series:
            raise ValueError(f"chart series name is duplicated: {name!r}")
        values = _list(item["values"], len(categories), len(categories), f"values for {name!r}")
        if any(isinstance(value, str) for value in values):
            raise ValueError(f"JSON chart values must be numbers for {name!r}")
        series[name] = [_number(value, f"value for {name!r}") for value in values]
    return categories, series


def _csv_matrix(raw: bytes, ref: dict) -> tuple[list[str], dict[str, list[float]]]:
    category = _label(ref.get("category", "category"), "category column")
    value = _label(ref.get("value", "value"), "value column")
    series = _label(ref["series"], "series column") if "series" in ref else None
    name = _label(ref.get("name", value), "series name")
    if series and "name" in ref:
        raise ValueError("data_ref.name is only valid for a single series without a series column")
    columns = [category, value] + ([series] if series else [])
    if len(columns) != len(set(columns)):
        raise ValueError("data_ref category, value and series columns must differ")
    aggregate = ref.get("aggregate")
    if "aggregate" in ref and aggregate != "sum":
        raise ValueError("data_ref.aggregate only supports 'sum'")
    filters = ref.get("filter", {})
    if not isinstance(filters, dict):
        raise ValueError("data_ref.filter must map column names to text or arrays of text")
    filters = {key: {_label(item, f"filter {key!r}") for item in
                     _list(items if isinstance(items, list) else [items], 1, 100, f"filter {key!r}")}
               for key, items in filters.items()}
    reader = csv.DictReader(StringIO(raw.decode("utf-8-sig"), newline=""), strict=True)
    headers = reader.fieldnames or []
    if len(headers) != len(set(headers)) or set(columns).union(filters).difference(headers):
        raise ValueError("CSV has duplicate headers or is missing a configured column")

    categories: dict[str, None] = {}
    series_names: dict[str, None] = {}
    cells: dict[tuple[str, str], Decimal] = {}
    for row in reader:
        if None in row or None in row.values():
            raise ValueError(f"CSV row {reader.line_num} has an incorrect number of fields")
        if any(row[key] not in accepted for key, accepted in filters.items()):
            continue
        current_category = _label(row[category], f"CSV row {reader.line_num} category")
        current_series = _label(row[series], f"CSV row {reader.line_num} series") if series else name
        key = (current_series, current_category)
        raw_value = row[value].strip()
        _number(raw_value, f"CSV row {reader.line_num} value")
        decimal = Decimal(raw_value)
        if key in cells and aggregate != "sum":
            raise ValueError(f"duplicate CSV chart cell {key!r}; configure an explicit sum to aggregate it")
        with localcontext() as context:
            context.prec = 750  # covers the exponent span of finite native chart numbers
            cells[key] = cells.get(key, Decimal(0)) + decimal
        categories[current_category] = None
        series_names[current_series] = None
        if len(categories) > 10 or len(series_names) > 4:
            raise ValueError("CSV chart exceeds capacity of 10 categories and 4 series")
    if not cells:
        raise ValueError("CSV filters produced no chart data")
    if len(cells) != len(categories) * len(series_names):
        raise ValueError("CSV chart has missing category/series cells after filtering or aggregation")
    return list(categories), {name: [_number(cells[name, category], f"chart cell {name!r}/{category!r}")
                                     for category in categories] for name in series_names}


def _chart_data(deck: Path, page: dict, sources: dict[Path, bytes]) -> tuple[list[str], dict[str, list[float]]]:
    if ("data" in page) == ("data_ref" in page):
        raise ValueError("chart requires exactly one of data or data_ref")
    if "data" in page:
        return _matrix(page["data"])
    ref = _fields(page["data_ref"], ("path",), ("category", "value", "series", "name", "filter", "aggregate"), "data_ref")
    path = _local_path(deck, ref["path"], {".csv", ".json"})
    if path.resolve() in {deck / INPUT, deck / STATE}:
        raise ValueError("chart data_ref must not refer to the recipe author file or expansion state")
    if path not in sources:
        sources[path] = path.read_bytes()
    if path.suffix.lower() == ".json":
        _fields(ref, ("path",), ("name",), "JSON data_ref")
        categories, values = _matrix(_json(sources[path], str(path)))
        if "name" in ref:
            if len(values) != 1:
                raise ValueError("JSON data_ref.name requires exactly one source series")
            values = {_label(ref["name"], "data_ref.name"): next(iter(values.values()))}
        return categories, values
    return _csv_matrix(sources[path], ref)


def _declared_axis(raw) -> tuple[int, int]:
    axis = _fields(raw, ("min", "max"), (), "axis")
    lower, upper = axis["min"], axis["max"]
    if type(lower) is not int or type(upper) is not int or lower >= upper:
        raise ValueError("axis must use increasing integer bounds enclosing zero and all chart values")
    _number(lower, "axis.min")
    _number(upper, "axis.max")
    return lower, upper


def _axis(explicit: tuple[int, int] | None, values: dict[str, list[float]], *, show_values: bool,
          editorial: bool = False) -> tuple[int, int]:
    actual_max = max(max(items) for items in values.values())
    low = min(0, *(min(items) for items in values.values()))
    high = max(0, actual_max)
    pad_low = show_values and low < 0
    pad_high = show_values and (high > 0 or low < 0 and actual_max == 0)
    low, high = Decimal(str(low)), Decimal(str(high))
    if explicit is not None:
        lower, upper = explicit
        if Decimal(str(float(lower))) > low or Decimal(str(float(upper))) < high:
            raise ValueError("axis must use increasing integer bounds enclosing zero and all chart values")
    else:
        if low == high:
            return 0, 1
        padding = (high - low) * Decimal("0.12")
        lower = math.floor(low - padding if pad_low else low)
        upper = math.ceil(high + padding if pad_high else high)
        step = 10 ** max(0, len(str(max(abs(lower), abs(upper)))) - 2)
        if editorial and low < 0 < high:
            target = (Decimal(upper) - lower) / 6
            magnitude = 10 ** max(0, len(str(int(target))) - 1)
            step = min((magnitude, 2 * magnitude, 5 * magnitude, 10 * magnitude),
                       key=lambda candidate: abs(target - candidate))
        largest = int(float.fromhex("0x1.fffffffffffffp+1023"))
        lower = max(lower // step * step, -largest)
        upper = min(-(-upper // step) * step, largest)

    margin = (Decimal(upper) - lower) * Decimal("0.08")
    if pad_low and low - lower < margin or pad_high and upper - high < margin:
        raise ValueError("axis leaves too little room for value labels; widen the limiting bound or hide value labels")
    return lower, upper


def _num_text(value: float) -> str:
    return str(0 if not value else value).removesuffix(".0")


def _csv_text(fields: list[str]) -> str:
    output = StringIO(newline="")
    csv.writer(output, lineterminator="\n").writerow(fields)
    return output.getvalue().removesuffix("\n")


def _bind_text(text: str, categories: list[str], values: dict[str, list[float]]) -> str:
    def replace(match: re.Match) -> str:
        name, category = match.groups()
        if name not in values or category not in categories:
            raise ValueError(f"unknown chart value binding {match[0]!r}")
        return _num_text(values[name][categories.index(category)])

    result = BINDING.sub(replace, text)
    if "{{value:" in result:
        raise ValueError("invalid chart binding; use {{value:Series|Category}}")
    return result


def _chart(body: ET.Element, theme: dict, categories: list[str], values: dict[str, list[float]],
           kind: str, show_values: bool, axis: tuple[int, int], frame: tuple[int, int, int, int],
           *, show_legend: bool = True, x_font_size: int = 13) -> None:
    lower, upper = axis
    chart = _frame(body, "chart", *frame)
    area = _element(chart, "chartPlotArea")
    plot = _element(area, "chartPlot", type=kind)
    if show_values:
        integer_values = all(value.is_integer() for series in values.values() for value in series)
        _element(plot, "chartLabels", value="true", fontSize=12, color=theme["ink"],
                 format="0" if integer_values else "General", position="auto" if kind == "line" else "top")
    axes = _element(area, "chartAxes")
    x_axis = _element(axes, "chartAxis", type="x")
    _element(x_axis, "chartLabel", color=theme["muted"], fontSize=x_font_size)
    if theme.get("family") == "editorial" and lower < 0 < upper:
        _element(x_axis, "chartAxisLine")
    y_axis = _element(axes, "chartAxis", type="y", min=lower, max=upper)
    _element(y_axis, "chartLabel", color=theme["muted"], fontSize=12)
    _element(y_axis, "chartGridLine", color=theme.get("chart_grid", theme["rule"]))
    data = _element(chart, "chartData")
    _element(_element(data, "dim1"), "chartField", _csv_text(categories), name="Category", valueType="string")
    dim = _element(data, "dim2")
    for name, series in values.items():
        _element(dim, "chartField", _csv_text([_num_text(value) for value in series]), name=name, valueType="number")
    colors = _element(_element(chart, "chartStyle"), "chartColorTheme")
    for color in theme["series"][:len(values)]:
        _element(colors, "color", value=color)
    if show_legend:
        _element(chart, "chartLegend", position="bottom", fontSize=13, color=theme["ink"])


def _chart_text(value, field: str, data, checks: _PageChecks):
    if value is not MISSING:
        with checks.capture(field):
            text = _text(value, field)
            if data is not None:
                return _bind_text(text, *data)
            if "{{value:" not in text:
                return text
    return MISSING


def _editorial_stat(body: ET.Element, stat, theme: dict, data, x: int, y: int, width: int, bottom: int,
                    checks: _PageChecks, *, compact: bool = False, on_dark: bool = False) -> int:
    if not isinstance(stat, dict):
        checks.add("stat", "stat must be an object")
        return 0
    checks.fields(stat, ("value", "label"), (), "stat", prefix="stat.")
    value, label = stat.get("value", MISSING), stat.get("label", MISSING)
    if data is not MISSING:
        value = _chart_text(value, "stat.value", data, checks)
        label = _chart_text(stat.get("label", MISSING), "stat.label", data, checks)
    val_color = theme.get("highlight", theme["accent"]) if on_dark else theme["accent"]
    lbl_color = (_mix_str(theme.get("on_surface_dark", "rgb(252,253,255)"),
                          theme.get("surface_dark", "rgb(20,30,48)"), 0.16)
                 if on_dark else theme["muted"])
    if not compact:
        _rectangle(body, x, y, 32, 3 if on_dark else 2, val_color)
    v_font = _display_font(theme, value)
    max_vh = min(54 if compact else 62, max(24, bottom - y - (2 if compact else 8)))
    val_size = _fit_size(value, width, max_vh, (26, 23, 20) if compact else (32, 28, 24),
                         bold=True, font=v_font)
    top_pad = 2 if compact else 8
    height = _editorial_text(body, (x, y + top_pad, width, max_vh),
                             value, val_size, val_color, "stat.value", checks,
                             font=v_font, bold=True)
    label_y = y + top_pad + height + 4
    lh = _editorial_text(body, (x, label_y, width, max(18, bottom - label_y)), label, 13 if not compact else 12,
                         lbl_color, "stat.label", checks, font=theme.get("body_font", FONT), balance=True)
    return (label_y - y) + lh


def _editorial_chart_sidebar(body: ET.Element, page: dict, theme: dict, data,
                             x: int, y: int, width: int, bottom: int,
                             checks: _PageChecks, *, panels: bool) -> None:
    has_stat = "stat" in page
    raw_bd = _pairs(page.get("breakdown", MISSING), 1, 5, "breakdown", checks,
                    ("label", "value"), ("delta",))
    bd_rows = []
    for idx, row in enumerate(raw_bd):
        lbl = _chart_text(row.get("label", MISSING), f"breakdown[{idx}].label", data if data is not MISSING else None, checks)
        val = _chart_text(row.get("value", MISSING), f"breakdown[{idx}].value", data if data is not MISSING else None, checks)
        dlt = (_chart_text(row["delta"], f"breakdown[{idx}].delta", data if data is not MISSING else None, checks)
               if "delta" in row else MISSING)
        bd_rows.append((lbl, val, dlt))
    insights_txt = _bullet_block(page.get("insights", MISSING), 1, 4, "insights", checks,
                                 prefix="▸ ", data=data)
    has_extra = bool(bd_rows) or insights_txt is not MISSING
    if not has_stat and not has_extra:
        return
    font = theme.get("body_font", FONT)
    num_font = theme.get("numeral_font", font)
    if panels and "surface_dark" in theme:
        dark_bg = theme["surface_dark"]
        on_dark = theme.get("on_surface_dark", "rgb(252,253,255)")
        muted_dark = _mix_str(on_dark, dark_bg, 0.22)
        rule_dark = _mix_str(dark_bg, on_dark, 0.16)
        hi = theme.get("highlight", theme["accent"])
        inner_x, inner_w = x + 16, width - 32

        est_h = 16
        if has_stat and isinstance(page["stat"], dict):
            sv = page["stat"].get("value", MISSING)
            sl = page["stat"].get("label", MISSING)
            if data is not MISSING and isinstance(sv, str):
                try:
                    sv = _bind_text(sv, *data) if data is not None else sv
                except ValueError:
                    pass
            if data is not MISSING and isinstance(sl, str):
                try:
                    sl = _bind_text(sl, *data) if data is not None else sl
                except ValueError:
                    pass
            est_h += _measure_text(sv, inner_w, 26 if has_extra else 32, bold=True, font=_display_font(theme, sv))
            est_h += _measure_text(sl, inner_w, 12 if has_extra else 13, font=font) + 14
            if has_extra:
                est_h += 14
        else:
            est_h += 44
        if bd_rows:
            lw_est = int(inner_w * 0.48)
            rw_est = inner_w - lw_est - 6
            for lbl, val, dlt in bd_rows:
                vs = f"{val} ({dlt})" if dlt is not MISSING and isinstance(dlt, str) else val
                est_h += max(_measure_text(lbl, lw_est, 11, font=font),
                             _measure_text(vs, rw_est, 11, bold=True, font=num_font), 20) + 10
        if insights_txt is not MISSING:
            est_h += _measure_text(insights_txt, inner_w, 12, font=font) + 10
        est_h += 14

        max_avail_h = bottom - y
        if not has_extra:
            card_h = min(max_avail_h, max(118, est_h + 8))
        elif max_avail_h - est_h <= 48:
            card_h = max_avail_h
        else:
            card_h = min(max_avail_h, max(168, est_h + 18))

        _card_top_band(body, x, y, width, card_h, dark_bg, hi, radius=10,
                       border_color=theme["accent"], band_px=5)
        cy = y + 16
        if has_stat:
            used = _editorial_stat(body, page["stat"], theme, data, inner_x, cy, inner_w, y + card_h - 10,
                                   checks, compact=has_extra, on_dark=True)
            cy += used + 8
            if has_extra and cy < y + card_h - 32:
                _rectangle(body, inner_x, cy, inner_w, 1, rule_dark)
                cy += 8
        else:
            cy += _editorial_text(body, (inner_x, cy, inner_w, 30), "关键指标与洞察", 17, on_dark,
                                  "breakdown", checks, font=font, bold=True) + 4
            _rectangle(body, inner_x, cy, min(42, inner_w), 2, hi)
            cy += 8
        if bd_rows:
            ins_reserve = 68 if insights_txt is not MISSING else 0
            avail_bd = max(24 * len(bd_rows), y + card_h - 10 - ins_reserve - cy)
            row_step = max(24, min(38, avail_bd // len(bd_rows)))
            for idx, (lbl, val, dlt) in enumerate(bd_rows):
                if cy + 20 > y + card_h - 6:
                    break
                val_str = f"{val} ({dlt})" if dlt is not MISSING and isinstance(dlt, str) else val
                lw = int(inner_w * 0.48)
                rw = inner_w - lw - 6
                lh = _editorial_text(body, (inner_x, cy, lw, row_step), lbl, 11, muted_dark,
                                     f"breakdown[{idx}].label", checks, font=font)
                rh = _editorial_text(body, (inner_x + lw + 6, cy, rw, row_step), val_str, 11,
                                     hi if idx == 0 else on_dark, f"breakdown[{idx}].value",
                                     checks, font=num_font, bold=True)
                cy += max(lh, rh, 18) + 4
                if idx + 1 < len(bd_rows) or insights_txt is not MISSING:
                    _rectangle(body, inner_x, cy, inner_w, 1, rule_dark)
                    cy += 5
        if insights_txt is not MISSING and cy < y + card_h - 18:
            ins_rem = max(20, y + card_h - 10 - cy)
            ins_sz = _fit_size(insights_txt, inner_w, ins_rem, (12, 11), font=font)
            _editorial_text(body, (inner_x, cy, inner_w, ins_rem),
                            insights_txt, ins_sz, on_dark, "insights", checks, font=font)
        return

    _rectangle(body, x - 12, y + 8, 1, max(40, bottom - y - 24), theme["rule"])
    cy = y + (8 if has_extra else 28)
    if has_stat:
        cy += _editorial_stat(body, page["stat"], theme, data, x + 4, cy, width - 8, bottom,
                              checks, compact=has_extra) + 10
    for idx, (lbl, val, dlt) in enumerate(bd_rows):
        val_str = f"{lbl}：{val}" + (f" ({dlt})" if dlt is not MISSING and isinstance(dlt, str) else "")
        cy += _editorial_text(body, (x + 4, cy, width - 8, max(20, bottom - cy)), val_str, 12,
                              theme["ink"], f"breakdown[{idx}].value", checks, font=font) + 4
    if insights_txt is not MISSING and cy < bottom - 18:
        _editorial_text(body, (x + 4, cy, width - 8, max(20, bottom - cy)), insights_txt, 12,
                        theme["muted"], "insights", checks, font=font)


def _chart_page(body: ET.Element, page: dict, theme: dict, data, data_field: str, checks: _PageChecks,
                top: int | None = None) -> None:
    kind = page.get("chart_type", MISSING)
    if kind is not MISSING and kind not in ("column", "bar", "line"):
        checks.add("chart_type", "chart_type must be column, bar or line")
    show_values = page.get("show_values", False)
    if type(show_values) is not bool:
        checks.add("show_values", "show_values must be true or false")
    declared = None
    with checks.capture("axis"):
        if "axis" in page:
            declared = _declared_axis(page["axis"])

    editorial = top is not None
    panels = editorial and theme.get("composition") == "panels"
    has_sidebar = any(k in page for k in ("stat", "breakdown", "insights"))
    if editorial:
        bottom = _editorial_bottom(page)
        frame = (52, top + 10, 578 if has_sidebar else 856, bottom - top - 10)
        if panels:
            card_bg = "rgb(255,255,255)" if page.get("tone") != "dark" else theme["surface"]
            _card(body, frame[0], frame[1], frame[2], frame[3], card_bg, radius=10,
                  border_color=theme.get("border", theme["rule"]))
            frame = (frame[0] + 10, frame[1] + 8, frame[2] - 20, frame[3] - 14)
    else:
        frame = (50, 160, 610 if "stat" in page else 860, 284 if "takeaway" in page else 308)
    if data is not None:
        categories, values = data
        inline_series = editorial and len(values) == 1
        plot_frame = frame
        if inline_series:
            x, y, width, height = frame
            _editorial_text(body, (x, y, width, 20), next(iter(values)), 12, theme["muted"], data_field,
                            checks, font=theme["body_font"], bold=panels)
            plot_frame = (x, y + 22, width, height - 22)
        if kind == "line" and len(categories) < 2:
            checks.add(data_field, "line charts require at least two categories")
        count_width = frame[2]
        dense_cats = editorial and kind != "bar" and len(categories) >= 7
        x_label_sz = 11 if dense_cats else 13
        category_width = 175 if kind == "bar" else ((count_width - 42) // len(categories) if dense_cats else (count_width - 65) // len(categories))
        cat_box_h = 36 if dense_cats else 22
        for name in categories:
            with checks.capture(data_field):
                _fit(name, category_width, cat_box_h, x_label_sz, f"chart category {name!r}")
        for name in values:
            with checks.capture(data_field):
                _fit(name, (count_width - 30) // len(values), 22, 13, f"chart series {name!r}")
        if declared is not None or "axis" not in page:
            with checks.capture("axis"):
                axis = _axis(declared, values, show_values=show_values is True, editorial=editorial)
                if kind in ("column", "bar", "line"):
                    _chart(body, theme, categories, values, kind, show_values is True, axis, plot_frame,
                           show_legend=not inline_series, x_font_size=x_label_sz)

    if editorial:
        if has_sidebar:
            _editorial_chart_sidebar(body, page, theme, data, 646, top + 10, 262, bottom,
                                     checks, panels=panels)
        return
    if "stat" not in page:
        return
    stat = page["stat"]
    if not isinstance(stat, dict):
        checks.add("stat", "stat must be an object")
        return
    checks.fields(stat, ("value", "label"), (), "stat", prefix="stat.")
    value = _chart_text(stat.get("value", MISSING), "stat.value", data, checks)
    label = _chart_text(stat.get("label", MISSING), "stat.label", data, checks)
    _rectangle(body, 684, 185, 226, 229, theme["surface"])
    _draw_text(body, (700, 214, 194, 77), value, 39, theme["accent"], "stat.value", checks, bold=True)
    _draw_text(body, (700, 303, 194, 94), label, 17, theme["ink"], "stat.label", checks)


def _to_rgba(rgb_str: str, alpha: float = 1.0) -> str:
    m = re.search(r"rgba?\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)", str(rgb_str))
    if not m:
        return f"rgba(30,40,60,{alpha})"
    return f"rgba({m.group(1)},{m.group(2)},{m.group(3)},{alpha})"


SVG_CHART_TYPES = ("waterfall", "funnel", "quadrant", "marimekko", "sankey", "percent_grid", "gantt")


def _svg_chart_page(body: ET.Element, page: dict, theme: dict, checks: _PageChecks, top: int | None) -> str | None:
    svg_type = page.get("chart_type", MISSING)
    spec = page.get("svg_spec", MISSING)
    if svg_type not in SVG_CHART_TYPES:
        checks.add("chart_type", f"chart_type must be column, bar, line, or one of {', '.join(SVG_CHART_TYPES)}")
        return None
    if not isinstance(spec, dict) or not spec:
        checks.add("svg_spec", "svg_spec must be a nonempty object matching the selected svg_type")
        return None
    vendor_scripts = str(Path(__file__).resolve().parents[1] / "vendor" / "doubao" / "scripts")
    if vendor_scripts not in sys.path:
        sys.path.insert(0, vendor_scripts)
    import gen_svg_charts as gsc

    pal = {
        "ink": _to_rgba(theme.get("surface_dark", theme["ink"]) if page.get("tone") != "dark" else theme["ink"], 1.0),
        "accent": _to_rgba(theme["accent"], 1.0),
        "secondary": _to_rgba(theme.get("highlight", theme["series"][1]), 1.0),
        "bg": _to_rgba("rgb(255,255,255)" if page.get("tone") != "dark" else theme["surface"], 1.0),
        "muted": _to_rgba(theme["accent"], 0.84),
    }
    font_fam = theme.get("body_font", FONT)
    svg_str = None
    with checks.capture("svg_spec"):
        if svg_type == "waterfall":
            steps = []
            for s in _list(spec.get("steps"), 2, 10, "svg_spec.steps"):
                val = float(s["value"])
                raw_kind = s.get("kind")
                if raw_kind is None or str(raw_kind).strip() == "":
                    kind = "neg" if val < 0 else "pos"
                else:
                    kind = str(raw_kind).strip()
                    if kind == "pos" and val < 0:
                        kind = "neg"
                steps.append((str(s["name"]), val, kind))
            svg_str = gsc.make_waterfall(steps, font_family=font_fam, palette=pal)
        elif svg_type == "funnel":
            stages = [float(v) for v in _list(spec.get("stages"), 2, 7, "svg_spec.stages")]
            labels = [str(v) for v in _list(spec.get("labels"), len(stages), len(stages), "svg_spec.labels")]
            descs = [str(v) for v in spec.get("descriptions", [""] * len(stages))]
            svg_str = gsc.make_funnel_classic(stages, labels, descs, font_family=font_fam, palette=pal)
        elif svg_type == "quadrant":
            items = [(str(it["name"]), float(it["x"]), float(it["y"])) for it in _list(spec.get("items"), 2, 12, "svg_spec.items")]
            svg_str = gsc.make_quadrant_2x2(
                items,
                x_title=str(spec.get("x_title", "维度 X")),
                y_title=str(spec.get("y_title", "维度 Y")),
                highlight_index=int(spec.get("highlight_index", 0)),
                font_family=font_fam,
                palette=pal,
            )
        elif svg_type == "percent_grid":
            opts = []
            for o in _list(spec.get("options"), 2, 6, "svg_spec.options"):
                raw_count = o.get("count")
                if (isinstance(raw_count, bool) or not isinstance(raw_count, (int, float))
                        or float(raw_count) != int(float(raw_count)) or int(float(raw_count)) < 0):
                    raise ValueError("svg_spec.options.count 必须是非负整数格数，不支持小数截断")
                opts.append((str(o["label"]), int(float(raw_count))))
            if sum(c for _, c in opts) != 100:
                raise ValueError("svg_spec.options 整数格数合计必须等于 100，避免生成未声明的余项分类")
            svg_str = gsc.make_percent_grid(opts, font_family=font_fam, palette=pal)
        elif svg_type == "marimekko":
            markets = [
                (str(m["name"]), float(m["share"]), [(str(sub["name"]), float(sub["share"])) for sub in m["segments"]])
                for m in _list(spec.get("markets"), 2, 6, "svg_spec.markets")
            ]
            svg_str = gsc.make_marimekko(markets, font_family=font_fam, palette=pal)
        elif svg_type == "sankey":
            svg_str = gsc.make_sankey(spec["left_nodes"], spec["right_nodes"], spec["flows"], font_family=font_fam, palette=pal)
        elif svg_type == "gantt":
            tasks = [(str(t["name"]), float(t["start"]), float(t["end"])) for t in _list(spec.get("tasks"), 2, 10, "svg_spec.tasks")]
            svg_str = gsc.make_gantt(
                tasks,
                font_family=font_fam,
                palette=pal,
                show_kpi=False,
                show_legend=False,
                variant=str(spec.get("variant") or "default_flat"),
            )
    if not svg_str:
        return None
    svg_el = ET.fromstring(svg_str)
    if not svg_el.tag.startswith("{"):
        svg_el.tag = "{http://www.w3.org/2000/svg}" + svg_el.tag
        for child in svg_el.iter():
            if not child.tag.startswith("{"):
                child.tag = "{http://www.w3.org/2000/svg}" + child.tag
    vb = [float(v) for v in (svg_el.get("viewBox") or "0 0 640 360").replace(",", " ").split()]
    vx, vy, vw, vh = vb if len(vb) == 4 else (0.0, 0.0, 640.0, 360.0)
    if vw / max(1.0, vh) > 2.0:
        new_vh = vw / 2.0
        vy -= (new_vh - vh) / 2.0
        vh = new_vh
        svg_el.set("viewBox", f"{vx:.1f} {vy:.1f} {vw:.1f} {vh:.1f}")
    bottom = min(_editorial_bottom(page), 472)
    has_sidebar = any(k in page for k in ("stat", "breakdown", "insights"))
    avail_x = 52
    avail_y = (top if top is not None else 136) + 10
    avail_w = 578 if has_sidebar else 856
    avail_h = max(160, bottom - avail_y)
    panels = top is not None and theme.get("composition") == "panels"
    inner_x, inner_y, inner_w, inner_h = avail_x, avail_y, avail_w, avail_h
    if panels:
        card_bg = "rgb(255,255,255)" if page.get("tone") != "dark" else theme["surface"]
        _card(body, avail_x, avail_y, avail_w, avail_h, card_bg, radius=10,
              border_color=theme.get("border", theme["rule"]))
        inner_x, inner_y, inner_w, inner_h = avail_x + 10, avail_y + 8, avail_w - 20, avail_h - 16
    ratio = vw / max(1.0, vh)
    if inner_w / inner_h > ratio:
        emb_h = inner_h
        emb_w = round(emb_h * ratio)
    else:
        emb_w = inner_w
        emb_h = round(emb_w / ratio)
    emb_x = inner_x + (inner_w - emb_w) // 2
    emb_y = inner_y + (inner_h - emb_h) // 2
    embed = _frame(body, "embed", emb_x, emb_y, emb_w, emb_h)
    embed.append(svg_el)
    if has_sidebar and top is not None:
        _editorial_chart_sidebar(body, page, theme, MISSING, 646, avail_y, 262, avail_y + avail_h,
                                 checks, panels=panels)
    return _hash(json.dumps([svg_type, spec], ensure_ascii=False, sort_keys=True, default=str).encode())


LAYOUTS = {"cover": _cover, "evidence": _evidence, "comparison": _comparison, "table": _table,
           "process": _process, "rules": _rules}
FAMILY_LAYOUTS = {"editorial": {
    "evidence": _editorial_evidence, "comparison": _editorial_comparison, "process": _editorial_process,
    "table": _table, "rules": _rules,
}}
OPENING_LAYOUTS = {"cover": _editorial_cover, "feature": _feature, "statement": _statement}


def _note_paragraphs(notes, checks: _PageChecks, data=None) -> list[str]:
    paragraphs = []
    with checks.capture("notes"):
        parts = _list(notes if isinstance(notes, list) else [notes], 1, 100, "notes")
        for index, item in enumerate(parts):
            field = f"notes[{index}]" if isinstance(notes, list) else "notes"
            with checks.capture(field):
                text = _text(item, field)
                if data is not None:
                    text = _bind_text(text, *data)
                paragraphs.extend(re.split(r"\n[ \t]*\n(?:[ \t]*\n)*", text))
        if paragraphs:
            _text("\n".join(paragraphs), "combined notes")
    return paragraphs


def _assert_free_notes(raw: bytes, notes: list[str]) -> None:
    if b"<!DOCTYPE" in raw or b"<!ENTITY" in raw:
        raise ValueError("free SML does not support DTD or external entities")
    try:
        source = ET.fromstring(raw)
    except ET.ParseError as exc:
        raise ValueError(f"cannot check notes in invalid free SML: {exc}") from exc

    def inline(element: ET.Element) -> str:
        if element.tag.rsplit("}", 1)[-1] == "br":
            return "\v"
        return (element.text or "") + "".join(inline(child) + (child.tail or "") for child in element)

    def blocks(element: ET.Element) -> list[str]:
        if element.tag.rsplit("}", 1)[-1] == "p":
            return [inline(element)]
        lines = []
        text = element.text or ""
        for child in element:
            if child.tag.rsplit("}", 1)[-1] in {"content", "p", "ul", "ol", "li"}:
                lines.extend((text, *blocks(child)))
                text = child.tail or ""
            else:
                text += inline(child) + (child.tail or "")
        return [*lines, text]

    def native_paragraphs(lines: list[str]) -> list[str]:
        return [line for text in lines for line in text.split("\n") if line.strip()]

    note = next((node for node in source if node.tag.rsplit("}", 1)[-1] == "note"), None)
    if native_paragraphs(notes) != native_paragraphs(blocks(note) if note is not None else []):
        raise ValueError("notes differ from the existing free SML speaker notes; edit and resubmit the XML notes")


def _check_free_notes(raw: bytes | None, notes, checks: _PageChecks) -> None:
    paragraphs = _note_paragraphs(notes, checks)
    if raw is not None and paragraphs:
        with checks.capture("notes"):
            _assert_free_notes(raw, paragraphs)


def _template_fit(text, width, height, attributes, line_limit, field):
    size = int(attributes["fontSize"])
    lines = text.split("\n")
    if attributes.get("wrap") == "true" and line_limit > 1:
        try:
            lines = _body_lines(text, width, size, field, bold=attributes.get("bold") == "true",
                                font=attributes.get("fontFamily", FONT), balance=True)
        except ValueError as exc:
            raise native_template_adapter.TemplateError(field, str(exc)) from exc
    max_width = max(xml_lint.estimate_text_width(
        line, size, bold=attributes.get("bold") == "true",
        font_family=attributes.get("fontFamily", FONT),
    ) for line in lines)
    if len(lines) > line_limit or max_width > width - 2 or len(lines) * size * 1.2 + 1 > height:
        raise native_template_adapter.TemplateError(
            field, f"{field} exceeds this native template slot at {size} pt; shorten it or choose another layout",
        )
    return lines


def _template_page_xml(deck, page, sources, media_sources, template_sources, checks,
                       theme: dict | None = None) -> tuple[bytes, str | None]:
    try:
        template = native_template_adapter.load(page.get("template_id"), template_sources)
    except native_template_adapter.TemplateError as exc:
        checks.add(exc.field, str(exc))
        return b"", None

    before = len(checks.errors)
    data, media = None, None
    data_field = "data_ref" if "data_ref" in page else "data"
    if "chart" in template.schema:
        with checks.capture(data_field):
            data = _chart_data(deck, page, sources)
    elif "data" in page or "data_ref" in page:
        checks.add(data_field, "selected native template has no chart data slot")
    if "media" in template.schema:
        with checks.capture("media"):
            if "media" not in page:
                raise ValueError("selected native template needs a media asset")
            media = _load_media(deck, page["media"], media_sources)
    elif "media" in page:
        checks.add("media", "selected native template has no media slot")
    notes = _note_paragraphs(page["notes"], checks, data) if "notes" in page else []
    slots = page.get("slots")
    if data is not None and isinstance(slots, dict):
        slots = dict(slots)
        for key, value in slots.items():
            if isinstance(value, str) and "{{value:" in value:
                slots[key] = _chart_text(value, f"slots.{key}", data, checks)
    if len(checks.errors) != before:
        return b"", None
    retheme_override = None
    if page.get("adapt_theme") is True and theme is not None:
        retheme_override = {
            "body_font": theme.get("body_font", "Noto Sans SC"),
            "display_font": theme.get("display_font", "Noto Sans SC"),
            "numeral_font": theme.get("numeral_font", "Bahnschrift"),
            "accent_gradient": list(theme["accent_stops"]) if "accent_stops" in theme else None,
            "palette": theme,
        }
    try:
        xml = native_template_adapter.render(template, page.get("id"), page.get("title"), slots, notes,
                                             media, data, data_field, fit=_template_fit, axis=_axis,
                                             retheme_override=retheme_override)
    except native_template_adapter.TemplateErrors as exc:
        for issue in exc.issues:
            checks.add(issue.field, str(issue))
        return b"", None
    except native_template_adapter.TemplateError as exc:
        checks.add(exc.field, str(exc))
        return b"", None
    if data is None:
        return xml, None
    categories, values = data
    return xml, _hash(json.dumps([categories, list(values.items())], ensure_ascii=False).encode())


def _page_xml(deck: Path, page: dict, theme: dict, sources: dict[Path, bytes],
              media_sources: dict[Path, bytes], checks: _PageChecks) -> tuple[bytes, str | None]:
    recipe = page["recipe"]
    theme = _effective_page_theme(theme, page, checks)
    page_id = page.get("id")
    slide = ET.Element("slide", {"xmlns": SML, "id": page_id if isinstance(page_id, str) else "invalid-id"})
    background = theme.get("statement", theme["background"]) if recipe == "statement" else theme["background"]
    _fill(_element(slide, "style"), background)
    body = _element(slide, "data")
    data_hash = None
    data = None
    family = theme.get("family")
    editorial = family == "editorial"
    media = None
    if "media" in page:
        with checks.capture("media"):
            media = _load_media(deck, page["media"], media_sources)
    opening = recipe in OPENING_LAYOUTS
    top = None
    evidence_bottom = None
    chart_field = "data_ref" if "data_ref" in page else "data"
    if recipe == "chart" and page.get("chart_type") not in SVG_CHART_TYPES:
        with checks.capture(chart_field):
            data = _chart_data(deck, page, sources)
    if not opening:
        sub_val = page.get("subtitle", MISSING)
        if sub_val is not MISSING and recipe == "chart" and data is not None:
            sub_val = _chart_text(sub_val, "subtitle", data, checks)
        if editorial:
            top = _editorial_header(
                body, page.get("title", MISSING), theme, checks,
                page_num=page.get("page") if isinstance(page.get("page"), int) else None,
                eyebrow=page.get("eyebrow", MISSING),
                subtitle=sub_val,
            )
        else:
            _header(body, page.get("title", MISSING), theme, checks)
            if sub_val is not MISSING:
                with checks.capture("subtitle"):
                    _text(sub_val, "subtitle")
    if recipe == "gate":
        evidence_bottom = _gate(body, page, theme, checks, top)
    elif recipe == "chart" and page.get("chart_type") in SVG_CHART_TYPES:
        data_hash = _svg_chart_page(body, page, theme, checks, top)
    elif recipe == "chart":
        _chart_page(body, page, theme, data, chart_field, checks, top)
        if "takeaway" in page:
            page = {**page, "takeaway": _chart_text(page["takeaway"], "takeaway", data, checks)}
        if "source" in page and data is not None:
            page = {**page, "source": _chart_text(page["source"], "source", data, checks)}
        if data is not None:
            categories, values = data
            data_hash = _hash(json.dumps([categories, list(values.items())], ensure_ascii=False).encode())
    elif opening and (recipe != "cover" or editorial or "media" in page):
        OPENING_LAYOUTS[recipe](body, page, theme, media, checks)
    elif family in FAMILY_LAYOUTS and recipe in FAMILY_LAYOUTS[family]:
        evidence_bottom = FAMILY_LAYOUTS[family][recipe](body, page, theme, checks, top)
    else:
        LAYOUTS[recipe](body, page, theme, checks)
    if editorial or recipe == "feature":
        _editorial_footer(body, page, theme, checks, evidence_bottom)
    else:
        _footer(body, page, theme, checks)
    note = _element(_element(slide, "note"), "content")
    if "notes" in page:
        for paragraph in _note_paragraphs(page["notes"], checks, data):
            _element(note, "p", paragraph)
    return ET.tostring(slide, encoding="utf-8", xml_declaration=True) + b"\n", data_hash


def _page_path(deck: Path, page: int) -> Path:
    path = deck / "slides" / f"slide_{page:02}.xml"
    if path.resolve() != path:
        raise ValueError(f"recipe page path must stay in this deck: {path}")
    return path


def _read_optional(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def _is_digest(value) -> bool:
    return isinstance(value, str) and DIGEST.fullmatch(value) is not None


def _state(deck: Path, raw: bytes | None) -> dict:
    if raw is None:
        return {"pages": {}, "sources": {}}
    state = _json(raw, STATE)
    pages = state.get("pages")
    sources = state.get("sources")
    media_sources = state.get("media_sources", {})
    template_sources = state.get("template_sources", {})
    if (state.get("schema") != SCHEMA or not _is_digest(state.get("compiler_sha256"))
            or not _is_digest(state.get("input_sha256")) or not isinstance(pages, dict) or not isinstance(sources, dict)
            or not isinstance(media_sources, dict) or not isinstance(template_sources, dict)):
        raise ValueError(f"{STATE} has an invalid expansion record")
    for number, page in pages.items():
        if (not re.fullmatch(r"[1-9][0-9]?|100", number) or not isinstance(page, dict)
                or not isinstance(page.get("id"), str) or not ID.fullmatch(page["id"])
                or not isinstance(page.get("recipe"), str) or page["recipe"] not in RECIPES.keys() - {"free"}
                or not _is_digest(page.get("xml_sha256"))
                or page["recipe"] == "template" and (
                    not isinstance(page.get("template_id"), str) or native_template_adapter.MANIFEST not in template_sources
                )
                or page["recipe"] == "chart" and not _is_digest(page.get("data_sha256"))):
            raise ValueError(f"{STATE} contains an invalid generated page record")
    reviews = state.get("semantic_review_pages", [])
    if not isinstance(reviews, list) or any(type(page) is not int or str(page) not in pages for page in reviews):
        raise ValueError(f"{STATE} contains an invalid semantic review page list")
    for path, digest in sources.items():
        _local_path(deck, path, {".json", ".csv"})
        if not _is_digest(digest) or path in {INPUT, STATE}:
            raise ValueError(f"{STATE} contains an invalid data source record")
    for path, digest in media_sources.items():
        _media_path(deck, path)
        if not _is_digest(digest):
            raise ValueError(f"{STATE} contains an invalid media source record")
    for path, digest in template_sources.items():
        native_template_adapter.source_path(path)
        if not _is_digest(digest):
            raise ValueError(f"{STATE} contains an invalid native template source record")
    return state


def _compiler_digest() -> str:
    return _hash(Path(__file__).read_bytes() + (VENDOR_SCRIPTS / "xml_lint.py").read_bytes()
                 + Path(native_template_adapter.__file__).read_bytes())


COMPILER_SHA256 = _compiler_digest()


def _assert_digest(data: bytes | None, expected: str, label: str, action: str) -> None:
    if data is None or _hash(data) != expected:
        raise ValueError(f"{label} drifted from the recorded recipe expansion; {action}")


def validate_expansion(deck_dir: Path, selected_page: Path | None = None, *,
                       captured: Mapping[Path, bytes] | None = None) -> dict[Path, bytes]:
    """Check generated sources and return captured recipe metadata, author and data bytes."""
    deck = deck_dir.resolve()
    complete_semantic = selected_page is None and semantic_authoring_required(deck)
    state_path = deck / STATE
    if state_path.resolve() != state_path:
        raise ValueError(f"{STATE} must be a regular file at the deck root")
    raw = _read_optional(state_path)
    if complete_semantic and raw is None:
        raise ValueError("semantic authoring requires content.json and recipe-state.json. Run recipes.py expand before full check or build")
    state = _state(deck, raw)
    pages = state["pages"]
    if selected_page is not None:
        match = SLIDE.fullmatch(selected_page.name)
        key = str(int(match[1])) if match else None
        pages = {key: pages[key]} if key in pages else {}
    if not pages and not complete_semantic:
        return {}
    if _compiler_digest() != state["compiler_sha256"]:
        raise ValueError("recipe compiler changed; expand content.json again")
    result = {state_path: raw}
    for path, digest in {INPUT: state["input_sha256"], **state["sources"]}.items():
        source = _local_path(deck, path, {".json", ".csv"})
        data = _read_optional(source)
        _assert_digest(data, digest, path, "expand content.json again")
        result[source] = data
    for path, digest in state.get("media_sources", {}).items():
        source = _media_path(deck, path)
        data = _read_optional(source)
        _assert_digest(data, digest, path, "expand content.json again")
        result[source] = data
    for path, digest in state.get("template_sources", {}).items():
        source = native_template_adapter.source_path(path)
        _assert_digest(_read_optional(source), digest, f"native template {path}", "expand content.json again")
    if complete_semantic:
        binding = outline_binding.read_binding(deck)
        if binding is None or binding["revision"] != state.get("binding_revision"):
            raise ValueError("semantic page plan needs expansion under the current approved outline revision")
        errors = []
        _, plan = _author_pages(result[deck / INPUT], semantic=True, bound=True, errors=errors)
        if errors:
            raise ExpansionError(errors)
        _require_page_coverage(plan, binding)
        declared = {str(number): (entry["id"], entry["recipe"], entry.get("template_id")) for number, entry in plan.items()
                    if entry["recipe"] != "free"}
        recorded = {number: (record["id"], record["recipe"], record.get("template_id")) for number, record in pages.items()}
        if declared != recorded:
            raise ValueError("recipe-state.json does not match the generated pages declared in content.json. Expand again")
        for number, entry in plan.items():
            if entry["recipe"] == "free" and "notes" in entry:
                path = _page_path(deck, number)
                current = _read_optional(path) if captured is None else captured.get(path)
                _check_free_notes(current, entry["notes"], _PageChecks(errors, number))
        if errors:
            raise ExpansionError(errors)
    for number, page in pages.items():
        path = _page_path(deck, int(number))
        data = _read_optional(path) if captured is None else captured.get(path)
        _assert_digest(data, page["xml_sha256"], path.name, "restore the generated XML and edit content.json")
    return result


def _atomic_write(path: Path, data: bytes) -> None:
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(data)
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _normalized_title(title: str) -> str:
    return " ".join(title.split())


def _resolve_title(entry: dict, expected: str | None, checks: _PageChecks, *, compact: bool = False):
    if expected is None:
        checks.add("title", "approved outline is missing a titled page heading of the form '## 第 N 页：标题'")
        return entry.get("title", MISSING)
    if "title" in entry:
        with checks.capture("title"):
            title = _text(entry["title"], "title")
            if _normalized_title(title) == _normalized_title(expected):
                return expected if compact else title
            checks.add("title", f"title differs from the approved outline. Expected {expected!r}", expected=expected)
    return expected


def expand(deck_dir: Path, input_file: Path, binding_revision: str | None = None) -> dict:
    """Compile all recipe-managed pages before changing any sources or receipts."""
    deck = deck_dir.resolve()
    if not deck.is_dir():
        raise ValueError("deck directory does not exist")
    input_path = _local_path(deck, INPUT, {".json"})
    supplied = input_file if input_file.is_absolute() else deck / input_file
    if supplied.resolve() != input_path or input_path.resolve() != input_path:
        raise ValueError("--input must refer to the deck's canonical content.json")
    state_path = deck / STATE
    if state_path.resolve() != state_path:
        raise ValueError(f"{STATE} must be a regular file at the deck root")
    semantic = semantic_authoring_required(deck)
    binding = outline_binding.read_binding(deck)
    if semantic and binding is None:
        raise ValueError("semantic authoring requires an approved outline before expansion")
    if binding is not None and binding["revision"] != binding_revision:
        raise ValueError("current outline binding requires an explicit, matching --binding-revision from dispatch")
    if binding is None and binding_revision is not None:
        raise ValueError("--binding-revision was supplied without an approved outline binding")
    compact = binding is not None and outline_binding.uses_compact_titles(deck)

    raw = input_path.read_bytes()
    previous_raw = _read_optional(state_path)
    previous = _state(deck, previous_raw)
    errors: list[dict] = []
    theme, plan = _author_pages(raw, semantic=semantic, bound=binding is not None, errors=errors)
    if semantic:
        with _PageChecks(errors, None).capture("pages"):
            _require_page_coverage(plan, binding)

    outline = {}
    outline_path = deck / "outline.md"
    outline_bytes = outline_path.read_bytes() if binding is not None else None
    if outline_bytes is not None:
        outline = outline_binding.page_titles(outline_bytes.decode("utf-8-sig"))
    sources = {}
    media_sources = {}
    template_sources = {}
    outputs = {}
    originals = {}
    submitted_free = {}
    records = {}
    reviews = []
    previous_by_id = {item["id"]: item for item in previous["pages"].values()}

    for page, entry in plan.items():
        checks = _PageChecks(errors, page)
        semantic_id, recipe = entry.get("id"), entry["recipe"]
        path, original = None, None
        with checks.capture("source_xml"):
            candidate = _page_path(deck, page)
            original = originals[candidate] = _read_optional(candidate)
            path = candidate
        old = previous["pages"].get(str(page))

        if recipe == "free":
            if path is not None:
                with checks.capture("source_xml"):
                    if original is None:
                        raise ValueError(f"free page {page} requires existing {path.name}")
                    if binding is not None and (semantic or old):
                        if binding["page_sha256"].get(str(page)) != _hash(original):
                            raise ValueError(f"free page {page} needs a current receipt; submit the reviewed XML with dsl.py bind-page")
                        submitted_free[path] = original
                    elif old:
                        _assert_digest(original, old["xml_sha256"], path.name, "restore the generated XML before expanding")
            if "notes" in entry:
                _check_free_notes(original, entry["notes"], checks)
            if compact and original is not None:
                with checks.capture("title"):
                    try:
                        element = ET.fromstring(original)
                    except ET.ParseError as exc:
                        raise ValueError(f"cannot read the title in invalid free SML: {exc}") from exc
                    outline_binding.validate_free_title(element, page, outline.get(page, ""))
            continue

        replace = entry.get("replace_sha256")
        if "replace_sha256" in entry and not _is_digest(replace):
            checks.add("replace_sha256", "replace_sha256 must be the expected existing XML hash")
        elif path is not None and original is not None and old is None and replace != _hash(original):
            checks.add("replace_sha256", f"{path.name} is free SML; explicit replace_sha256 is required to migrate it")
        if binding is not None:
            entry = {**entry, "title": _resolve_title(entry, outline.get(page), checks, compact=compact)}
        if recipe == "template":
            xml, data_hash = _template_page_xml(deck, entry, sources, media_sources, template_sources, checks, theme=theme)
        else:
            xml, data_hash = _page_xml(deck, entry, theme, sources, media_sources, checks)
        # An interrupted expansion may have replaced the XML before committing its state.
        if path is not None and old and original != xml:
            with checks.capture("source_xml"):
                _assert_digest(original, old["xml_sha256"], path.name, "restore the generated XML before expanding")
        outputs[page] = xml
        record = records[str(page)] = {"id": semantic_id, "recipe": recipe, "xml_sha256": _hash(xml)}
        if recipe == "template":
            record["template_id"] = entry.get("template_id")
        if data_hash is not None:
            record["data_sha256"] = data_hash
            prior = (previous_by_id.get(semantic_id) if isinstance(semantic_id, str) else None) or old
            if prior and prior.get("data_sha256") not in {None, data_hash}:
                reviews.append(page)

    if missing := previous["pages"].keys() - set(map(str, plan)):
        _PageChecks(errors, None).add("pages", f"previous recipe pages must stay declared or explicitly become free: {sorted(missing, key=int)}")
    if errors:
        raise ExpansionError(errors)
    state = {
        "schema": SCHEMA, "compiler_sha256": COMPILER_SHA256, "input_sha256": _hash(raw),
        "sources": {path.relative_to(deck).as_posix(): _hash(data) for path, data in sources.items()},
        "pages": records,
    }
    if media_sources:
        state["media_sources"] = {path.relative_to(deck).as_posix(): _hash(data) for path, data in media_sources.items()}
    if template_sources:
        registry_root = native_template_adapter.ROOT.resolve()
        state["template_sources"] = {path.relative_to(registry_root).as_posix(): _hash(data)
                                     for path, data in template_sources.items()}
    if semantic:
        state["binding_revision"] = binding_revision
    if all(previous.get(key) == value for key, value in state.items()):
        reviews = previous.get("semantic_review_pages", [])
    state["semantic_review_pages"] = sorted(reviews)

    def validate_write() -> None:
        inputs = {input_path: raw, state_path: previous_raw, **sources, **media_sources, **template_sources, **originals}
        if outline_bytes is not None:
            inputs[outline_path] = outline_bytes
        if (_compiler_digest() != COMPILER_SHA256 or semantic_authoring_required(deck) != semantic
                or any(_read_optional(path) != current for path, current in inputs.items())):
            raise ValueError("recipe inputs or existing page sources changed during expansion; retry from current inputs")
        if submitted_free:
            outline_binding.validate_bound_pages(deck, submitted_free, complete=False)

    def write_metadata() -> None:
        metadata = (json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode()
        if metadata != previous_raw:
            _atomic_write(state_path, metadata)

    if binding_revision is not None and outputs:
        outline_binding.bind_pages(deck, binding_revision, outputs, generated=True, validate_write=validate_write,
                                   write_metadata=write_metadata)
    else:
        with outline_binding.write_lock(deck):
            if outline_binding.read_binding(deck) != binding:
                raise ValueError("outline binding changed during recipe expansion; retry from current dispatch")
            validate_write()
            if outputs:
                (deck / "slides").mkdir(exist_ok=True)
                for page, xml in outputs.items():
                    path = _page_path(deck, page)
                    if originals[path] != xml:
                        _atomic_write(path, xml)
            write_metadata()
    return {
        "ok": True, "managed_pages": sorted(map(int, records)), "state": str(state_path),
        "semantic_review_pages": sorted(reviews),
        **({"review": "Chart values or categories changed. Recheck claims, titles, units and unbound text."} if reviews else {}),
    }


def _runtime_python() -> str:
    value = os.environ.get("BOX_AGENT_PYTHON")
    if value:
        try:
            candidate = Path(value).expanduser()
            if (candidate.is_absolute() and candidate.is_file() and os.access(candidate, os.X_OK)
                    and (os.name != "nt" or candidate.suffix.lower() == ".exe")):
                return str(candidate)
        except (OSError, ValueError, RuntimeError):
            pass
    return sys.executable


def _run_dsl(command: str, path: Path, runtime_python: str) -> dict:
    script = Path(__file__).resolve().with_name("dsl.py")
    completed = subprocess.run(
        [runtime_python, str(script), command, str(path)], capture_output=True, encoding="utf-8",
        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
    )
    if completed.returncode != 0:
        details = completed.stderr.strip() or completed.stdout.strip()
        try:
            diagnostic = json.loads(details)
        except ValueError:
            diagnostic = None
        if isinstance(diagnostic, dict) and isinstance(diagnostic.get("error"), str):
            details = diagnostic["error"]
        raise ValueError(details or f"dsl.py {command} exited with code {completed.returncode}")
    try:
        result = json.loads(completed.stdout)
    except ValueError as exc:
        raise ValueError(f"dsl.py {command} did not return valid JSON") from exc
    if not isinstance(result, dict) or result.get("ok") is not True:
        raise ValueError(f"dsl.py {command} did not report success")
    return result


def produce(deck_dir: Path, input_file: Path, binding_revision: str | None = None, *, preview: bool = False) -> dict:
    """Expand, build and optionally preview the current deck using the existing DSL commands."""
    stage = "expand"
    built_path = None
    runtime_python = _runtime_python()
    try:
        expanded = expand(deck_dir, input_file, binding_revision)
        stage = "build"
        built = _run_dsl("build", deck_dir.resolve(), runtime_python)
        output = built.get("output")
        if not isinstance(output, str) or not output:
            raise ValueError("dsl.py build did not report an output path")
        built_path = output
        rendered = None
        if preview:
            stage = "preview"
            rendered = _run_dsl("preview", Path(built_path), runtime_python)
    except (ValueError, OSError, csv.Error, subprocess.SubprocessError) as exc:
        errors = exc.errors if isinstance(exc, ExpansionError) else None
        raise ProductionError(stage, str(exc), runtime_python, built_path, errors) from exc
    return {"ok": True, "runtime_python": runtime_python, "expand": expanded, "build": built, "preview": rendered}


def catalog() -> dict:
    return {
        "version": 1, "input": INPUT, "themes": list(THEMES),
        "design": {"base_theme": "editorial", "optional": ["body_font", "display_font", "numeral_font",
                   "title_bold", "palette", "composition", "accent_gradient", "motif", "cover_tone", "show_icons"],
                   "composition": ["flat", "panels"], "motifs": list(MOTIFS), "cover_tones": list(COVER_TONES),
                   "colors": "rgb(r,g,b), channels 0..255",
                   "palette_keys": [key for key in THEMES["editorial"] if key not in
                                    {"family", "body_font", "display_font"}],
                   "palette_series": "exactly four colors", "accent_gradient": "two RGB colors",
                   "scope": "built-in recipes and adapt_theme template pages"},
        "page_fields": ["page", "id", "recipe", "title", "notes"],
        "native_templates": native_template_adapter.catalog(),
        "bound_title": "Omit title to inherit the exact approved outline heading",
        "free_page_fields": sorted(ENTRY_FIELDS), "free_page_optional": ["reason", "notes"],
        "semantic_free_required": ["reason"],
        "free_notes": "When supplied, notes must match the existing free SML speaker notes",
        "free_example": {"page": 3, "id": "source-image", "recipe": "free", "reason": "附件原图需要按比例排版"},
        "example": {"version": 1, "theme": "editorial", "pages": [
            {"page": 1, "id": "opening", "recipe": "cover", "title": "季度交付复盘", "notes": "说明复盘覆盖范围。"},
            {"page": 2, "id": "delivery-trend", "recipe": "chart", "title": "本期交付数增加",
             "chart_type": "column", "data": {"categories": ["上期", "本期"], "series": [{"name": "交付数", "values": [80, 105]}]},
             "notes": ["按验收日期归集。", "本期为 {{value:交付数|本期}} 项。"]},
        ]},
        "recipes": {name: {"use": use, "required": list(required), "optional": list(optional)}
                    for name, (use, required, optional) in RECIPES.items()},
        "media": {
            "path": "deck-relative assets/*.jpg, .jpeg, .png or .webp with a matching assets/sources.json entry",
            "roles": list(MEDIA_ROLES), "crop": "cover", "focal_points": list(FOCAL_POINTS),
            "optional": ["crop", "focal_point", "caption"],
            "example": {"path": "assets/assembly.png", "role": "scene_illustration",
                        "crop": "cover", "focal_point": "center", "caption": "装配场景示意"},
        },
        "pair": {"heading": "text", "body": "text"},
        "rule": {"when": "condition text", "then": "action text"},
        "chart": {"types": ["column", "bar", "line"], "categories": "1–10 unique labels", "series": "1–4",
                  "inline": {"categories": ["label"], "series": [{"name": "label", "values": [0]}]},
                  "data_ref": {"path": "deck-relative .json or .csv", "JSON optional": ["name (single series only)"],
                               "CSV optional":
                               ["category", "value", "series", "name", "filter", "aggregate"]},
                  "stat": {"value": "text", "label": "text"}, "binding": "{{value:Series|Category}}"},
        "reference": "references/recipes-v1.md",
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("catalog", help="list the available recipes, themes and fields")
    for name, help_text in (("expand", "expand content.json into SML slides"),
                            ("produce", "expand and build a native PPTX, with optional preview")):
        command = commands.add_parser(name, help=help_text)
        command.add_argument("deck_dir", type=Path)
        command.add_argument("--input", type=Path, required=True)
        command.add_argument("--binding-revision")
        if name == "produce":
            command.add_argument("--preview", action="store_true")
    options = parser.parse_args()
    try:
        if options.command == "catalog":
            result = catalog()
        elif options.command == "expand":
            result = expand(options.deck_dir, options.input, options.binding_revision)
        else:
            result = produce(options.deck_dir, options.input, options.binding_revision, preview=options.preview)
    except ProductionError as exc:
        failure = {"ok": False, "stage": exc.stage, "error": str(exc), "runtime_python": exc.runtime_python}
        if exc.built_path is not None:
            failure["built_path"] = exc.built_path
        if exc.errors is not None:
            failure["errors"] = exc.errors
        print(json.dumps(failure), file=sys.stderr)
        return 1
    except ExpansionError as exc:
        print(json.dumps({"ok": False, "error": str(exc), "errors": exc.errors}), file=sys.stderr)
        return 1
    except (ValueError, OSError, csv.Error) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}), file=sys.stderr)
        return 1
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
