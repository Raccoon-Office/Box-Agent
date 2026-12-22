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
    _WEB_SEARCH_FALLBACK_KEYS,
    _WEB_SEARCH_SNIPPET_KEYS,
    _WEB_SEARCH_SUMMARY_KEYS,
    _candidate_search_items,
    _evidence_score,
    _normalize_search_title,
    _normalize_web_search_refs,
    _repeats_summary,
    _search_excerpt_path,
    _search_item_snippet,
    _split_evidence,
    _web_search_match_terms,
)

_INVALID_URL_CHAR = re.compile(r"[\s\x00-\x1f\x7f-\x9f]")
_INCOMPLETE_ENDINGS = ("…", "...", ",", "，", "、", ":", "：", ";", "；", "—", "-")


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
    summary = _evidence_sentences(item, links, _WEB_SEARCH_SUMMARY_KEYS)
    snippet = _evidence_sentences(item, links, _WEB_SEARCH_SNIPPET_KEYS)
    ref["sentences"] = summary or snippet or _evidence_sentences(item, links, _WEB_SEARCH_FALLBACK_KEYS)
    ref["supplement"] = snippet if summary else []
    return ref


def _evidence_sentences(item: dict[str, Any], links: set[str], keys: tuple[str, ...]) -> list[str]:
    for key in keys:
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
        sentences = list(dict.fromkeys(part for part in _split_evidence(text) if part))
        if sentences:
            return sentences
    return []


def _sentence_choices(ref: dict[str, Any], terms: tuple[str, ...]) -> Iterator[str]:
    """Supplement the summary without reintroducing an abbreviated claim."""
    sentences = ref["sentences"]
    preferred: set[str] = set()
    if ref["supplement"]:
        # A generic summary must not hide a more relevant excerpt or a new
        # figure. Never fill spare space with a shorter version of its claim.
        best = max(_evidence_score(sentence, terms)[0] for sentence in sentences)
        summary = _normalize_search_title(" ".join(sentences))
        figures = set(re.findall(r"\d+", summary))
        extra = []
        for sentence in ref["supplement"]:
            # A provider can end a field without a period. Use punctuation
            # for ranking, but reject visible cuts and prefixes of longer facts.
            if sentence.rstrip(_CLOSING_QUOTES).endswith(_INCOMPLETE_ENDINGS):
                continue
            hits, _, _ = _evidence_score(sentence, terms)
            new_figures = set(re.findall(r"\d+", sentence)) - figures
            if (hits > best or new_figures) and not _repeats_summary(sentence, summary):
                extra.append(sentence)
                if new_figures and not figures:
                    preferred.add(sentence)
        if extra:
            sentences = sentences + extra if figures else extra + sentences

    def score(sentence: str) -> tuple[int, bool, bool, int]:
        hits, terminal, length = _evidence_score(sentence, terms)
        # At equal relevance a figure outranks generic prose, even if only
        # the prose has terminal punctuation and there is room for one.
        return hits, sentence in preferred, terminal, length

    yield from sorted(sentences, key=score, reverse=True) if terms else sentences


@dataclass
class SearchPreview:
    """Reserve exact source identities before dividing the remaining evidence space."""

    refs: list[dict[str, Any]]
    query: str
    full_path: Path | None
    raw_output_path: str | None
    is_draft: bool = False

    @classmethod
    def parse(cls, content: str, query: str, *, allow_draft: bool = False) -> SearchPreview | None:
        try:
            text = content.lstrip()
            payload, end = json.JSONDecoder().raw_decode(text)
            suffix = text[end:].strip()
            if suffix and not suffix.startswith(RAW_OUTPUT_NOTICE):
                return None
            if allow_draft and not suffix and isinstance(payload, dict) and payload.get("type") == "web_search":
                return cls._from_draft(payload, query)
            raw_path = suffix.removeprefix(RAW_OUTPUT_NOTICE).partition("\n")[0] or None
            refs = [ref for item in _candidate_search_items(payload) if (ref := _source(item))]
        except (ValueError, RecursionError, OverflowError):
            return None
        if not refs:
            return None
        return cls(refs, query, _search_excerpt_path(payload), raw_path)

    @classmethod
    def _from_draft(cls, payload: dict[str, Any], query: str) -> SearchPreview | None:
        """Reopen only our own projection, including after a pre-send restart."""
        full = payload.get("full_result_path")
        rows = payload.get("refs")
        if not isinstance(full, str) or not isinstance(rows, list) or not rows:
            return None
        refs = []
        for row in rows:
            if not isinstance(row, dict):
                return None
            passage = row.pop("passage", "")
            if not isinstance(passage, str):
                return None
            sentences = [part for part in _split_evidence(passage) if part]
            refs.append(dict(row, sentences=sentences, supplement=[]))
        path = Path(full)
        draft = cls(refs, query, path, payload.get("raw_output_path"), is_draft=True)
        return draft if draft._base(path) == payload else None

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
        choices = [_sentence_choices(ref, terms) for ref in self.refs]
        selected: list[list[str]] = [[] for _ in self.refs]
        # Take at most one sentence per source per pass. Only complete, encoded
        # sentences count against the remaining space, including JSON escapes.
        active = list(range(len(choices)))
        while active and remaining > 0:
            next_round = []
            for i in active:
                for sentence in choices[i]:
                    if len(sentence) > remaining:
                        continue
                    separator = ""
                    if selected[i]:
                        # Keep an explicit paragraph boundary when a single
                        # newline would merge two facts on a second budget pass.
                        previous = selected[i][-1].lstrip("\n")
                        joined = previous + "\n" + sentence
                        separator = "\n" if next(_split_evidence(joined), None) == previous else "\n\n"
                    overhead = len(separator) * 2 if separator else len(',"passage":""')
                    cost = overhead + len(_encode(sentence)) - 2
                    if cost <= remaining:
                        selected[i].append(separator + sentence)
                        remaining -= cost
                        next_round.append(i)
                        break
            active = next_round

        for row, sentences in zip(preview["refs"], selected, strict=True):
            if sentences:
                row["passage"] = "".join(sentences)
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
