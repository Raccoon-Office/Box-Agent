"""Bounded checks against the numbers actually supplied to the presentation author."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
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
_PART = re.compile(r"ppt/(slides/slide|notesSlides/notesSlide)(\d+)\.xml")
_MAX_XML = 4 << 20


def _calculate(a: str, op: str, b: str, claimed: str) -> str | None:
    left, right, value = (Decimal(n.replace(",", "")) for n in (a, b, claimed))
    actual = left + right if op == "+" else left * right if op == "×" else left - right
    if value != actual:
        return f"{left}{op}{right}={actual}，写成了{value}"
    return None


def _amounts(text: str) -> Iterator[tuple[str, Decimal]]:
    for match in _AMOUNT.finditer(text):
        yield match[2], Decimal(match[1].replace(",", ""))


def _slides(path: Path) -> Iterator[tuple[str, str]]:
    """Read text runs, including table cells and notes, without opening any relationships."""
    if path.stat().st_size > 64 << 20:
        raise ValueError("large presentation")
    with ZipFile(path) as deck:
        remaining = _MAX_XML
        for part in deck.infolist():
            match = _PART.fullmatch(part.filename)
            if not match:
                continue
            remaining -= part.file_size
            if remaining < 0 or part.compress_type not in (0, 8):
                raise ValueError("unsupported or oversized slide XML")
            xml = deck.read(part)
            if b"<!DOCTYPE" in xml or b"\0" in xml:
                raise ValueError("unsupported slide XML")
            root = ET.fromstring(xml)
            paragraphs = root.findall(".//{*}p") or [root]
            text = "\n".join("".join(t.text or "" for t in p.iterfind(".//{*}t")) for p in paragraphs)
            label = f"第{match[2]}页" + ("备注" if match[1].startswith("notes") else "")
            yield label, text


@dataclass
class PresentationReview:
    """Keep quantities and periods only. Never quote free-form input as Agent instructions."""

    amounts: dict[str, set[Decimal]] = field(default_factory=dict)
    durations: set[str] = field(default_factory=set)
    unlabelled: set[Decimal] = field(default_factory=set)

    def source(self, text: str) -> None:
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

    def _issues(self, text: str) -> Iterator[str]:
        for match in _EQUATION.finditer(text):
            # Never interpret the tail of a compound expression as a separate equation.
            prefix = text[max(0, match.start() - 32):match.start()].rstrip()
            suffix = text[match.end():match.end() + 32].lstrip()
            if prefix.endswith(tuple("+−×*/-=")) or suffix.startswith(tuple("+−×*/-%％")):
                continue
            if issue := _calculate(*match.groups()):
                yield issue
        for match in _DERIVED.finditer(text):
            value, a, op, b = match.groups()
            if issue := _calculate(a, op, b, value):
                yield issue
        if not self.amounts and not self.durations:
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

    def check(self, path: Path) -> str:
        if path.suffix.lower() == ".pptx":
            sections = _slides(path)
        else:
            with path.open("rb") as stream:
                sections = [("大纲", stream.read(128 << 10).decode("utf-8", errors="ignore"))]
        issues: dict[str, list[str]] = {}
        for label, text in sections:
            for issue in self._issues(text):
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
