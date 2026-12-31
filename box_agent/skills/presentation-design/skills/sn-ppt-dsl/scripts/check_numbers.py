"""Review an outline or saved PPTX against explicit numeric evidence."""

from __future__ import annotations

import argparse
from collections.abc import Iterator
from dataclasses import dataclass, field
from decimal import Decimal, localcontext
from itertools import groupby
import json
from pathlib import Path
import posixpath
import re
from xml.etree import ElementTree as ET
from zipfile import BadZipFile, ZipFile

_NUMBER = r"(?:\d{1,3}(?:,\d{3}){1,4}|\d{1,15})(?:\.\d{1,6})?"
_UNIT = r"(?:单|件|人|台|份|户|次|条|张|个|吨|万元|元)"
_WITH_UNITS = re.compile(
    rf"(?<![\d.,])({_NUMBER})\s*({_UNIT})\s*([+−-])\s*({_NUMBER})\s*({_UNIT})"
    rf"\s*[=＝]\s*({_NUMBER})\s*({_UNIT})(?!\w)"
)
_PAIR = rf"({_NUMBER})\s*([+−×-])\s*({_NUMBER})"
_EQUATION = re.compile(rf"(?<![\d.,+−×*/-]){_PAIR}\s*[=＝]\s*({_NUMBER})(?![\d.,%％])")
_DERIVED = re.compile(rf"(?<![\d.,])({_NUMBER})\s*{_UNIT}?\s*由\s*{_PAIR}\s*(?:推得|计算|得出)")
_SOURCE_DATE = re.compile(r"(?<!\d)(\d{1,2})\s*月\s*(\d{1,2})\s*日")
_SLASH_DATE = re.compile(r"(?<![\d./])(\d{1,2})/(\d{1,2})(?![\d./])")
_MAX_XML = 4 << 20
_PERIOD = re.compile(r"(?<![a-zA-Z0-9])([WMQ])(\d{1,2})\s*[:：]?\s*(\d{1,3}(?:\.\d+)?)\s*[%％]")
_STREAK = re.compile(r"连续\s*(\d{1,2}|[一二两三四五六七八九十])\s*个?(周|月|季度)"
                     r"\s*(未达到?|低于|超过|高于)\s*(\d{1,3}(?:\.\d+)?)\s*[%％]")
_TIME_UNIT = {"W": "周", "M": "月", "Q": "季度"}


_SHARE_QUALIFIERS = ("约", "近", "超", "逾", "超过", "不到", "不足", "至少", "低于", "高于")
_SHARE_CLAIM = re.compile(
    r"(?<![\d.一二两三四五六七八九十])(?:(\d{1,3}(?:\.\d{1,2})?)\s*[%％]|([一二两三四五六七八九十1-9])成(半)?)"
    r"\s*(?:集中[于在]|来自|用于|源于|归因于|属于)\s*"
    r"([\w-]{2,24})(?=[，。、；：,;.！!？?）)\s]|$)"
)


_PERCENT = r"(\d{1,4}(?:\.\d{1,6})?)[ \t]*[%％]"
# A part, a whole with exactly the same explicit unit, and the stated share
# must occur together. Do not join unrelated numbers across cells or sentences.
_PART_WHOLE = re.compile(
    rf"(?<![\d.,])({_NUMBER})[ \t]*([a-zA-Z]{{1,12}}|[\u4e00-\u9fff]{{1,5}})[ \t]*[,，]?[ \t]*"
    rf"占[ \t]*({_NUMBER})[ \t]*\2[ \t]*的[ \t]*{_PERCENT}"
)
# A trailing quantity can be just one component of a measurement or a group total.
_SHARE_COMPONENT_PREFIX = re.compile(
    r"(?:各(?:有|为)?|分别(?:有|为)?|每(?:组|批|人|项)|"
    r"\d[ \t]*(?:[a-zA-Z]{1,12}|小时|分钟|天|时|分|公顷|[平立]方米|公里|千米|米|升|千克|公斤|吨|斤|元|万|亿)"
    r"(?:[ \t]*[零又])?|"
    r"\d[ \t]*[\u4e00-\u9fffA-Za-z]{1,12}[ \t]*(?:和|与|及|加上|、))$"
)
_DIVISION = re.compile(
    rf"(?<![\d.,])({_NUMBER})[ \t]*([\u4e00-\u9fff]{{0,3}})[ \t]*÷[ \t]*"
    rf"({_NUMBER})[ \t]*([\u4e00-\u9fff]{{0,3}})(?![\d.\u4e00-\u9fff])"
)
_RATE_CARD = re.compile(
    rf"(?m)^(?![^\n]{{0,32}}(?:目标|门槛|上限|下限))[^\n]{{1,32}}率[ \t]*\r?\n"
    rf"[ \t]*{_PERCENT}[ \t]*\r?\n[ \t]*\Z"
)


def _rate_issue(a: str, b: str, stated: str) -> str | None:
    left, right, value = (Decimal(n.replace(",", "")) for n in (a, b, stated))
    if not right:
        return f"{a}÷{b} 的分母为零，无法计算百分比"
    digits = -value.as_tuple().exponent
    actual = left * 100 / right
    if abs(actual - value) > Decimal("0.5").scaleb(-digits):
        return f"{a}÷{b} 约为 {actual:.{digits}f}%，与标注的 {value}% 不一致，请核对原始分子、分母和比例"
    return None


def _division_conflicts(text: str) -> Iterator[str]:
    """Check explicit ratios, including a rate card with its division directly below."""
    if "占" in text and ("%" in text or "％" in text):
        for claim in _PART_WHOLE.finditer(text):
            before = text[max(0, claim.start() - 32):claim.start()].rstrip(" \t")
            after = text[claim.end():claim.end() + 32].lstrip(" \t")
            if (_SHARE_COMPONENT_PREFIX.search(before)
                    or before.endswith(_SHARE_QUALIFIERS + tuple("+＋−-×*/÷=<>≤≥≈～~") + ("至多",))
                    or after.startswith(tuple("+＋−-×*/÷～~至到") + ("以上", "以下"))):
                continue
            if issue := _rate_issue(claim[1], claim[3], claim[4]):
                yield issue
    if "÷" not in text:
        return
    for claim in _DIVISION.finditer(text):
        a, unit, b, other_unit = claim.groups()
        if unit != other_unit:
            continue
        before = text[max(0, claim.start() - 96):claim.start()]
        after = text[claim.end():claim.end() + 80].lstrip(" \t")
        result = re.match(rf"[=＝][ \t]*{_PERCENT}", after)
        if result:
            if before.rstrip(" \t").endswith(tuple("+＋−-×*/÷=")):
                continue
            if after[result.end():].lstrip(" \t").startswith(tuple("+＋−-×*/÷")):
                continue
        elif not after or after.startswith(("\n", "\r")):
            result = _RATE_CARD.search(before)
        if not result:
            continue
        if issue := _rate_issue(a, b, result[1]):
            yield issue


def _share_conflicts(text: str) -> Iterator[str]:
    """Compare a share claim with an explicit rate next to the same label."""
    if "%" not in text and "％" not in text:
        return
    for index, claim in enumerate(_SHARE_CLAIM.finditer(text)):
        if index >= 16:
            break
        prefix = text[max(0, claim.start() - 8):claim.start()].rstrip()
        if prefix.endswith(_SHARE_QUALIFIERS):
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


def _slides(path: Path) -> Iterator[tuple[str, str]]:
    """Read only the ordered slides and their linked notes inside the package."""
    if path.stat().st_size > 64 << 20:
        raise ValueError("large presentation")
    with ZipFile(path) as deck:
        members = set(deck.namelist())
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
            if rels not in members:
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
            rid = next((v for attr, v in item.attrib.items() if attr.endswith("}id")), None)
            if rid not in slides:
                raise ValueError(f"Cannot resolve slide {number}")
            slide = slides[rid]
            yield f"第{number}页", text(slide)
            for notes in targets(slide, "notesSlide").values():
                yield f"第{number}页备注", text(notes)


def _dated_passages(text: str) -> Iterator[tuple[tuple[int, int], str]]:
    """A shared date locates evidence. It does not establish the meaning of either passage."""
    for match in _SOURCE_DATE.finditer(text):
        month, day = map(int, match.groups())
        if 1 <= month <= 12 and 1 <= day <= 31:
            excerpt = text[max(0, match.start() - 28):match.end() + 48]
            yield (month, day), " ".join(excerpt.split())


@dataclass
class PresentationReview:
    """Compare explicit dates and ordered series. Do not infer a metric from unrelated numbers."""

    dates: dict[tuple[int, int], list[str]] = field(default_factory=dict)
    comparisons: dict[tuple[int, int], list[str]] = field(default_factory=dict)
    periods: dict[str, tuple[tuple[int, Decimal], ...] | None] = field(default_factory=dict)

    def source(self, text: str) -> None:
        for date, excerpt in _dated_passages(text):
            passages = self.dates.setdefault(date, [])
            if len(passages) < 2 and excerpt not in passages:
                passages.append(excerpt)
        for unit, items in _series(text):
            if self.periods.setdefault(unit, items) != items:
                self.periods[unit] = None  # More than one metric or period range.

    def _issues(self, text: str, preserve_dates: bool) -> Iterator[str]:
        for page in re.split(r"(?m)^##[ \t]+", text):
            yield from _share_conflicts(page)
            yield from _division_conflicts(page)
        for match in _WITH_UNITS.finditer(text):
            left, u1, operation, right, u2, result, u3 = match.groups()
            if u1 != u2 or u2 != u3:
                yield f"算式使用了不同单位（{u1}、{u2}、{u3}），请核对换算关系"
            elif issue := _calculate(left, operation, right, result):
                yield issue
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

    def check(self, path: Path, *, numeric_dates: bool = False) -> str:
        if path.suffix.lower() == ".pptx":
            sections = _slides(path)
        else:
            with path.open("rb") as stream:
                content = stream.read((128 << 10) + 1)
                if len(content) > 128 << 10:
                    raise ValueError("outline exceeds 128 KiB")
                sections = [("大纲", content.decode("utf-8"))]
        issues: dict[str, list[str]] = {}
        preserve_dates = not numeric_dates
        self.comparisons.clear()
        for label, text in sections:
            if self.dates:
                for date, excerpt in _dated_passages(text):
                    if sum(map(len, self.comparisons.values())) >= 24:
                        break
                    if date not in self.dates or (len(self.comparisons) >= 8 and date not in self.comparisons):
                        continue
                    entries = self.comparisons.setdefault(date, [])
                    note = f"{label}「{excerpt}」"
                    if len(entries) < 10 and note not in entries:
                        entries.append(note)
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


def check_numbers(path: Path, sources=(), *, numeric_dates: bool = False) -> dict:
    """Advisory content checks are separate from structural validity."""
    review = PresentationReview()
    try:
        for source in sources:
            with source.open("rb") as stream:
                raw = stream.read((128 << 10) + 1)
            if len(raw) > 128 << 10:
                raise ValueError("source exceeds 128 KiB")
            review.source(raw.decode("utf-8-sig"))
        message = review.check(path, numeric_dates=numeric_dates)
    except (OSError, ValueError, KeyError, ET.ParseError, BadZipFile) as exc:
        return {"status": "unverified", "reason": str(exc)}
    report = {"status": "review", "message": message} if message else {"status": "no_conflicts"}
    if review.comparisons:
        report["fact_review"] = (
            "同日表述需核对原文。区分决策、执行与截止日期，核实事项状态和决策人，数字一致不能证明事实成立。\n"
            + "\n".join(
                "原文「" + " / ".join(review.dates[date]) + "」\n" + "\n".join(entries)
                for date, entries in review.comparisons.items()
            )
        )
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("file", type=Path)
    parser.add_argument("--source", action="append", type=Path, default=[], help="Original UTF-8 text or Markdown")
    parser.add_argument("--numeric-dates", action="store_true", help="Slash-format dates are requested")
    args = parser.parse_args()
    report = check_numbers(args.file, args.source, numeric_dates=args.numeric_dates)
    print(json.dumps(report, ensure_ascii=False))
    raise SystemExit(0 if report["status"] == "no_conflicts" else 1)
