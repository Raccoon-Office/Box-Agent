"""Model-only citation and evidence previews for oversized web searches."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .web_search_runtime import (
    _SENTENCE_BOUNDARY,
    _normalize_web_search_refs,
    _search_excerpt_path,
    _web_search_match_terms,
    decode_web_search_result,
)


def _encode(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _sentences(text: str, terms: tuple[str, ...]) -> list[str]:
    sentences = dict.fromkeys(s.strip() for s in _SENTENCE_BOUNDARY.split(text) if s.strip())
    if not terms:
        return list(sentences)

    def score(sentence: str) -> int:
        folded = sentence.casefold()
        return sum(term in folded for term in terms)

    return sorted(sentences, key=score, reverse=True)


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
            payload, raw_path = decode_web_search_result(content)
            refs = _normalize_web_search_refs(payload, for_preview=True)
        except (ValueError, RecursionError, OverflowError):
            return None
        return cls(refs, query, _search_excerpt_path(payload), raw_path) if refs else None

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
        choices = [iter(_sentences(ref["passage"], terms)) for ref in self.refs]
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

        for row, ref, sentences in zip(preview["refs"], self.refs, selected, strict=True):
            if sentences:
                row["passage"] = "\n".join(sentences)
            for key in ("date", "domain"):
                if ref[key]:
                    cost = len(_encode({key: ref[key]})) - 1
                    if cost <= remaining:
                        row[key] = ref[key]
                        remaining -= cost
        return _encode(preview)
