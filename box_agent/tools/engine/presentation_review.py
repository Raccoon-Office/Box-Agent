"""Bounded checks against the numbers actually supplied to the presentation author."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field
from decimal import Decimal, localcontext
from itertools import groupby
from pathlib import Path
import posixpath
import re
from xml.etree import ElementTree as ET
from zipfile import ZipFile

_NUMBER = r"(?:\d{1,3}(?:,\d{3}){1,4}|\d{1,15})(?:\.\d{1,6})?"
_UNIT = r"(?:单|件|人|台|份|户|次|条|张|个|吨|万元|元)"
_AMOUNT = re.compile(rf"(?<![\da-zA-Z.,])({_NUMBER})\s*({_UNIT})(?!位|价|数|月|百分|量)")
_UNLABELLED = re.compile(rf"(?<![\da-zA-Z.,])({_NUMBER})(?=\s*([、，；。;]|$))", re.M)
_DURATION = re.compile(r"(\d{1,3}|[一二两三四五六七八九十]{1,4})\s*(?:周|天|个月)")
_ACTION = re.compile(r"试行|试用|试点|承诺|工期|期限|交付期|执行期|为期")
_PAIR = rf"({_NUMBER})\s*([+−×-])\s*({_NUMBER})"
_EQUATION = re.compile(rf"(?<![\d.,+−×*/-]){_PAIR}\s*[=＝]\s*({_NUMBER})(?![\d.,%％])")
_DERIVED = re.compile(rf"(?<![\d.,])({_NUMBER})\s*{_UNIT}?\s*由\s*{_PAIR}\s*(?:推得|计算|得出)")
_SOURCE_DATE = re.compile(r"(?<!\d)(\d{1,2})\s*月\s*(\d{1,2})\s*日")
_SLASH_DATE = re.compile(r"(?<![\d./])(\d{1,2})/(\d{1,2})(?![\d./])")
_NUMERIC_DATE_REQUEST = re.compile(r"MM?/DD?|斜[杠线]格式|(?:日期|格式).{0,12}\d{1,2}/\d{1,2}", re.I)
_MAX_XML = 4 << 20
_PERIOD = re.compile(r"(?<![a-zA-Z0-9])([WMQ])(\d{1,2})\s*[:：]?\s*(\d{1,3}(?:\.\d+)?)\s*[%％]")
_STREAK = re.compile(r"连续\s*(\d{1,2}|[一二两三四五六七八九十])\s*个?(周|月|季度)"
                     r"\s*(未达到?|低于|超过|高于)\s*(\d{1,3}(?:\.\d+)?)\s*[%％]")
_TIME_UNIT = {"W": "周", "M": "月", "Q": "季度"}


_SHARE_CLAIM = re.compile(
    r"(?<![\d.一二两三四五六七八九十])(?:(\d{1,3}(?:\.\d{1,2})?)\s*[%％]|([一二两三四五六七八九十1-9])成(半)?)"
    r"\s*(?:集中[于在]|来自|用于|源于|归因于|属于)\s*"
    r"([\w-]{2,24})(?=[，。、；：,;.！!？?）)\s]|$)"
)


def _share_conflicts(text: str) -> Iterator[str]:
    """Compare a share claim with an explicit rate next to the same label."""
    if "%" not in text and "％" not in text:
        return
    for index, claim in enumerate(_SHARE_CLAIM.finditer(text)):
        if index >= 16:
            break
        prefix = text[max(0, claim.start() - 8):claim.start()].rstrip()
        if prefix.endswith(("约", "近", "超", "逾", "超过", "不到", "不足", "至少", "低于", "高于")):
            continue
        percent, digit, half, label = claim.groups()
        if percent:
            value = Decimal(percent)
        else:
            n = (int(digit) if digit.isdecimal() else
                 "一二三四五六七八九十".index(digit.replace("两", "二")) + 1)
            value = Decimal(n * 10 + (5 if half else 0))
        # A slide, or the current page of a Markdown outline. Require a unique
        # labelled rate. Other categories and multiple reporting periods are ambiguous.
        detail = re.compile(
            rf"(?<![\w-]){re.escape(label)}[\s：:]{{0,12}}"
            rf"(?:{_NUMBER}\s{{0,4}}{_UNIT}\s{{0,4}}[·（(，,、]?\s{{0,4}})?"
            r"(?:占比?|为)?\s{0,6}(\d{1,3}(?:\.\d{1,4})?)\s*[%％]"
        )
        rates = {Decimal(rate) for rate in detail.findall(text)}
        if len(rates) == 1:
            actual = rates.pop()
            if abs(actual - value) > Decimal("0.5"):
                yield f"文字占比折合{value}%，同一项目旁标注{actual}%，请核对口径、分母和标题"


def _series(text: str) -> Iterator[tuple[str, tuple[tuple[int, Decimal], ...]]]:
    """Only compare runs with a single ordered, unbroken series in the input."""
    for line in text.splitlines():
        for kind, points in groupby(_PERIOD.finditer(line), lambda match: match[1]):
            items = [(int(p[2]), Decimal(p[3])) for p in points]
            if len(items) >= 2 and all(right[0] == left[0] + 1 for left, right in zip(items, items[1:])):
                yield _TIME_UNIT[kind], tuple(items)


def _calculate(a: str, op: str, b: str, claimed: str) -> str | None:
    left, right, value = (Decimal(n.replace(",", "")) for n in (a, b, claimed))
    with localcontext() as context:
        context.prec = 42  # Two operands of up to 15 integer and six fractional digits.
        actual = left + right if op == "+" else left * right if op == "×" else left - right
    if value != actual:
        return f"{left}{op}{right}={actual}，写成了{value}"
    return None


def _amounts(text: str) -> Iterator[tuple[str, Decimal]]:
    for match in _AMOUNT.finditer(text):
        yield match[2], Decimal(match[1].replace(",", ""))


def _slides(path: Path) -> Iterator[tuple[str, str]]:
    """Read only the ordered slides and their linked notes inside the package."""
    if path.stat().st_size > 64 << 20:
        raise ValueError("large presentation")
    with ZipFile(path) as deck:
        remaining = _MAX_XML

        def read_xml(name: str) -> ET.Element:
            nonlocal remaining
            part = deck.getinfo(name)
            remaining -= part.file_size
            if remaining < 0 or part.compress_type not in (0, 8):
                raise ValueError("unsupported or oversized slide XML")
            xml = deck.read(part)
            if b"<!DOCTYPE" in xml or b"\0" in xml:
                raise ValueError("unsupported slide XML")
            return ET.fromstring(xml)

        def targets(owner: str, kind: str) -> dict[str, str]:
            folder, name = posixpath.split(owner)
            rels = f"{folder}/_rels/{name}.rels"
            if rels not in deck.NameToInfo:
                return {}
            found = {}
            for rel in read_xml(rels).findall("{*}Relationship"):
                if (rel.get("TargetMode", "Internal") != "Internal"
                        or not rel.get("Type", "").endswith("/" + kind)):
                    continue
                target = posixpath.normpath(posixpath.join(folder, rel.attrib["Target"])).lstrip("/")
                if target.startswith(f"ppt/{kind}s/") and target.endswith(".xml"):
                    found[rel.attrib["Id"]] = target
            return found

        def text(name: str) -> str:
            root = read_xml(name)
            paragraphs = root.findall(".//{*}p") or [root]
            return "\n".join("".join(t.text or "" for t in p.iterfind(".//{*}t")) for p in paragraphs)

        presentation = "ppt/presentation.xml"
        slides = targets(presentation, "slide")
        order = read_xml(presentation).findall("{*}sldIdLst/{*}sldId")
        for number, item in enumerate(order, 1):
            # The numeric id and the namespaced relationship id are different.
            rid = next(key for attr, key in item.attrib.items() if attr.endswith("}id"))
            slide = slides[rid]
            yield f"第{number}页", text(slide)
            for notes in targets(slide, "notesSlide").values():
                yield f"第{number}页备注", text(notes)


@dataclass
class PresentationReview:
    """Keep quantities and periods only. Never quote free-form input as Agent instructions."""

    dates: set[tuple[int, int]] = field(default_factory=set)
    amounts: dict[str, set[Decimal]] = field(default_factory=dict)
    durations: set[str] = field(default_factory=set)
    unlabelled: set[Decimal] = field(default_factory=set)
    periods: dict[str, tuple[tuple[int, Decimal], ...] | None] = field(default_factory=dict)

    def source(self, text: str) -> None:
        for month, day in _SOURCE_DATE.findall(text):
            if 1 <= int(month) <= 12 and 1 <= int(day) <= 31:
                self.dates.add((int(month), int(day)))
        for unit, items in _series(text):
            if self.periods.setdefault(unit, items) != items:
                self.periods[unit] = None  # More than one metric or period range.
        for unit, amount in _amounts(text):
            known = self.amounts.setdefault(unit, set())
            if len(known) < 64:
                known.add(amount)
        # Enumerations often state the unit once: additional list items have none.
        for match in _UNLABELLED.finditer(text):
            if len(self.unlabelled) == 64:
                break
            self.unlabelled.add(Decimal(match[1].replace(",", "")))
        self.durations.update("".join(m[0].split()) for m in _DURATION.finditer(text))

    def _issues(self, text: str, preserve_dates: bool) -> Iterator[str]:
        for page in re.split(r"(?m)^##[ \t]+", text):
            yield from _share_conflicts(page)
        for match in _EQUATION.finditer(text):
            # Never interpret the tail of a compound expression as a separate equation.
            prefix = text[max(0, match.start() - 32):match.start()].rstrip()
            suffix = text[match.end():match.end() + 32].lstrip()
            if prefix.endswith(tuple("+−×*/-=")) and prefix.split("\n")[-1].strip() not in {"-", "*", "+"}:
                continue
            if suffix.startswith(tuple("+−×*/-%％")):
                continue
            if issue := _calculate(*match.groups()):
                yield issue
        for match in _DERIVED.finditer(text):
            value, a, op, b = match.groups()
            if issue := _calculate(a, op, b, value):
                yield issue
        for claim in _STREAK.finditer(text):
            count, unit, comparison, value = claim.groups()
            points = self.periods.get(unit)
            if not points:
                continue
            length = int(count) if count.isdecimal() else "一二三四五六七八九十".index(count.replace("两", "二")) + 1
            threshold = Decimal(value)
            longest = current = 0
            for _, rate in points:
                matches = rate > threshold if comparison in {"超过", "高于"} else rate < threshold
                current = current + 1 if matches else 0
                longest = max(longest, current)
            if not 0 < length <= len(points):
                continue
            # A shorter historical interval may be intentional. Only compare exact
            # counts when the wording specifies the current or longest streak.
            prefix = text[max(0, claim.start() - 8):claim.start()].rstrip()
            if prefix.endswith(("已", "已经", "目前", "当前", "至今")):
                label, actual = "末尾", current
            elif longest < length or prefix.endswith("最长"):
                label, actual = "最长", longest
            else:
                continue
            if actual != length:
                suffix = "个月" if unit == "月" else unit
                yield (f"按已读序列，{comparison}{value}%{label}连续{actual}{suffix}，请核对{count}{suffix}的结论，"
                       "同步核对标题、正文与备注的期数")
        if not self.amounts and not self.durations and not self.dates:
            return
        for match in _DURATION.finditer(text):
            duration = "".join(match[0].split())
            if duration not in self.durations and _ACTION.search(text[max(0, match.start() - 6):match.end() + 8]):
                yield f"{duration}未直接列在已读资料中，核对期限依据"
        for unit, number in _amounts(text):
            known = self.amounts.get(unit)
            if not known or number in known or number in self.unlabelled:
                continue
            # Suppress plausible sums and differences. Silence is not proof.
            candidates = known | self.unlabelled
            if any(number + n in candidates or number - n in candidates for n in candidates):
                continue
            yield f"{number}{unit}未直接列在已读资料中，请核对推算"

        # Check arithmetic in this section before giving formatting advice.
        if self.dates and preserve_dates:
            for match in _SLASH_DATE.finditer(text):
                month, day = map(int, match.groups())
                if (month, day) not in self.dates:
                    continue
                left = text[max(0, match.start() - 12):match.start()].rstrip(" \t")
                right = text[match.end():match.end() + 12].lstrip(" \t")
                if left.endswith(("第", "比例", "比值", "占比", "进度", "完成")) or right.startswith(("页", "份", "项")):
                    continue
                if not right or right[0] == "\n" or re.match(r"[\u4e00-\u9fff]", right):
                    yield f"原资料日期为{month}月{day}日，若{match[0]}指该日期，请保留原写法，避免歧义"

    def check(self, path: Path, *, request: str = "") -> str:
        if path.suffix.lower() == ".pptx":
            sections = _slides(path)
        else:
            with path.open("rb") as stream:
                sections = [("大纲", stream.read(128 << 10).decode("utf-8", errors="ignore"))]
        issues: dict[str, list[str]] = {}
        preserve_dates = not _NUMERIC_DATE_REQUEST.search(request)
        for label, text in sections:
            for issue in self._issues(text, preserve_dates):
                labels = issues.setdefault(issue, [])
                if label not in labels and len(labels) < 5:
                    labels.append(label)
                if len(issues) >= 6:
                    break
            if len(issues) >= 6:
                break
        if not issues:
            return ""
        return ("演示文稿数字复核：" + "；".join(f"{'、'.join(labels)} {s}" for s, labels in issues.items())
                + "。逐项对照原文，用代码复算，保留有依据的值。仅修正错项或删去无依据的断言，"
                "同步核对讲者备注和导出文件，勿仅凭渲染成功确认数字。")
