"""Model-only citation and evidence previews for oversized web searches."""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from .output_capture import RAW_OUTPUT_NOTICE
from .web_search_runtime import (
    _CLOSING_QUOTES,
    _DUPLICATE_SNIPPET,
    _OMITTED_TAIL,
    _SENTENCE_BOUNDARY,
    _WEB_SEARCH_PAGE_BODY_KEYS,
    _WEB_SEARCH_PASSAGE_KEYS,
    _candidate_search_items,
    _normalize_web_search_refs,
    _search_excerpt_path,
    _search_item_snippet,
    _web_search_match_terms,
)

_INVALID_URL_CHAR = re.compile(r"[\s\x00-\x1f\x7f-\x9f]")
# Numeric wraps may also separate independent values. Match them before a
# sentence boundary so both sides keep their original separator and budget.
_SNIPPET_BOUNDARY = re.compile(
    r"(?P<numeric_wrap>(?<=\d)[.,]?[^\S\r\n]*[\r\n]\s*(?=[.,]?\d))|" + _SENTENCE_BOUNDARY.pattern
)


def _encode(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _valid_preview_url(url: str, *, signed_only: bool = False) -> bool:
    """Check signed image parameters before reserving space or restoring a link."""
    if _INVALID_URL_CHAR.search(url):
        return False
    try:
        parts = urlsplit(url)
        if not (parts.hostname or "").endswith("volcsearch-sign.byteimg.com"):
            return not signed_only
        if parts.scheme != "https" or parts.username is not None or parts.password is not None:
            return False
        _ = parts.port  # Reject malformed or out-of-range ports.
    except ValueError:
        return False
    if not parts.query:
        return not signed_only
    params = parse_qs(parts.query)
    return "x-signature" in params and "x-expires" in params


def iter_signed_preview_images(value: Any) -> Iterator[str]:
    """Keep signed originals hidden by thumbnails, without treating prose as an image."""
    if isinstance(value, dict):
        for key, child in value.items():
            if key.casefold() not in {"logourl", "logo_url"}:
                yield from iter_signed_preview_images(child)
    elif isinstance(value, list):
        for child in value:
            yield from iter_signed_preview_images(child)
    elif isinstance(value, str) and value[:8].lower() == "https://" and "?" in value:
        if _valid_preview_url(value, signed_only=True):
            yield value


def _source(item: dict[str, Any]) -> dict[str, Any] | None:
    # Use the same source selection as citation binding. Never assign a
    # positional label to a result that arrived without a bound tag.
    normalized = _normalize_web_search_refs([item])
    if not normalized:
        return None
    ref = normalized[0]
    # Skip this source without rebinding its citation tag to a different image.
    if not _valid_preview_url(ref["url"]):
        return None
    tag = item.get("reference_tag") or item.get("referenceTag")
    if isinstance(tag, str) and tag.strip():
        ref["reference_tag"] = tag
    else:
        ref.pop("reference_tag")
    if ref["title"] == ref["url"]:
        ref.pop("title")
    images = dict.fromkeys([*ref["images"], *iter_signed_preview_images(item)])
    ref["images"] = [url for url in images if url != ref["url"] and _valid_preview_url(url)]
    # Exclude rejected standalone URLs from evidence too, but keep caption text.
    links = {url for url in images if not _INVALID_URL_CHAR.search(url)}
    links.add(ref["url"])
    ref.pop("passage", None)
    ref["sentences"] = _evidence_sentences(item, links)
    return ref


def _split_evidence(text: str, *, snippet: bool) -> Iterator[str]:
    boundary = _SNIPPET_BOUNDARY if snippet else _SENTENCE_BOUNDARY
    start = 0
    for match in boundary.finditer(text):
        if match.lastgroup in {"numeric_wrap", "abbreviation_wrap"}:
            continue
        yield text[start:match.end()].strip()
        start = match.end()
    if not _OMITTED_TAIL.search(text):
        yield text[start:].strip()


def _evidence_sentences(item: dict[str, Any], links: set[str]) -> list[str]:
    """Choose one field per source before ranking sentences within it."""
    for key in (*_WEB_SEARCH_PASSAGE_KEYS, *_WEB_SEARCH_PAGE_BODY_KEYS, "passage", "description", "Description"):
        value = item.get(key)
        if not isinstance(value, (str, list, dict)):
            continue
        if isinstance(value, list):
            # Mixed snippets can carry both text and standalone image URLs.
            value = [
                {"Text": part} if isinstance(part, str) else part
                for part in value if not isinstance(part, str) or part.strip() not in links
            ]
        text = _search_item_snippet({"snippet": value})
        if not text or text in links or text == _DUPLICATE_SNIPPET:
            continue
        parts = _split_evidence(text, snippet=key.casefold() == "snippet")
        sentences = list(dict.fromkeys(part for part in parts if part))
        if sentences:
            return sentences
    return []


def _sentence_choices(sentences: list[str], terms: tuple[str, ...]) -> Iterator[str]:
    """Prefer terminal punctuation on equal query scores, then keep source order."""
    def score(sentence: str) -> tuple[int, bool]:
        folded = sentence.casefold()
        complete = sentence.rstrip(_CLOSING_QUOTES).endswith(("。", "！", "？", ".", "!", "?"))
        return sum(term in folded for term in terms), complete

    yield from sorted(sentences, key=score, reverse=True) if terms else sentences


@dataclass
class SearchPreview:
    """Reserve exact source identities before dividing the remaining evidence space."""

    refs: list[dict[str, Any]]
    query: str
    full_path: Path | None
    raw_output_path: str | None

    @classmethod
    def parse(cls, content: str, query: str) -> SearchPreview | None:
        try:
            text = content.lstrip()
            payload, end = json.JSONDecoder().raw_decode(text)
            suffix = text[end:].strip()
            if suffix and not suffix.startswith(RAW_OUTPUT_NOTICE):
                return None
            raw_path = suffix.removeprefix(RAW_OUTPUT_NOTICE).partition("\n")[0] or None
            refs = [ref for item in _candidate_search_items(payload) if (ref := _source(item))]
        except (ValueError, RecursionError, OverflowError):
            return None
        if not refs:
            return None
        return cls(refs, query, _search_excerpt_path(payload), raw_path)

    def _base(self, path: Path) -> dict[str, Any]:
        notice = "Read the saved result for omitted evidence."
        if all("reference_tag" in ref for ref in self.refs):
            notice = "Cite exact [reference_tag] values. " + notice
        preview = {
            "type": "web_search", "full_result_path": str(path), "result_count": len(self.refs),
            "notice": notice,
            "refs": [
                {key: ref[key] for key in ("reference_tag", "url", "title", "images") if ref.get(key)}
                for ref in self.refs
            ],
        }
        if self.raw_output_path:
            preview["raw_output_path"] = self.raw_output_path
        return preview

    def minimum_chars(self, path: Path) -> int:
        return len(_encode(self._base(path)))

    def render(self, path: Path, limit: int) -> str:
        preview = self._base(path)
        remaining = limit - len(_encode(preview))
        if remaining <= 0:
            return _encode(preview)

        terms = _web_search_match_terms(self.query)
        choices = [_sentence_choices(ref["sentences"], terms) for ref in self.refs]
        selected: list[list[str]] = [[] for _ in self.refs]
        # Take at most one sentence per source per pass. Only complete, encoded
        # sentences count against the remaining space, including JSON escapes.
        active = list(range(len(choices)))
        while active and remaining > 0:
            next_round = []
            for i in active:
                overhead = 2 if selected[i] else len(',"passage":""')
                for sentence in choices[i]:
                    cost = overhead + len(_encode(sentence)) - 2
                    if cost <= remaining:
                        selected[i].append(sentence)
                        remaining -= cost
                        next_round.append(i)
                        break
            active = next_round

        for row, sentences in zip(preview["refs"], selected, strict=True):
            if sentences:
                row["passage"] = "\n".join(sentences)
        return _encode(preview)


@dataclass
class SearchDelivery:
    """Carry a single-result draft until the separate raw JSON write completes."""

    query: str
    preview: SearchPreview | None = None
    path: Path | None = None
    limit: int = 0

    def with_raw_path(self, raw_path: str) -> str:
        assert self.preview is not None and self.path is not None
        self.preview.raw_output_path = raw_path
        return self.preview.render(self.path, self.limit)
