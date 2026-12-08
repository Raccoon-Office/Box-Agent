"""Recover bounded text candidates, not document structure, using only Python."""

from __future__ import annotations

import argparse
import heapq
import json
import re
from pathlib import Path
from typing import Iterator


MAX_JSON_CHARS = 40_000  # Includes ASCII escaping, all metadata and the CLI newline.


def _json_chars(value: dict) -> int:
    return len(json.dumps(value, ensure_ascii=True))


def _fit_candidate(candidate: dict, budget: int) -> dict | None:
    """Keep a marked text prefix whose entire candidate object fits the budget."""
    candidate = {**candidate, "truncated": True}
    text = candidate["text"]
    low, high = 0, len(text)
    while low < high:
        middle = (low + high + 1) // 2
        candidate["text"] = text[:middle]
        if _json_chars(candidate) <= budget:
            low = middle
        else:
            high = middle - 1
    if low == 0:
        return None
    candidate["text"] = text[:low]
    return candidate


def _ascii_candidates(data: bytes, min_length: int) -> Iterator[dict]:
    for match in re.finditer(rb"[\x20-\x7e]+", data):
        if len(match.group()) >= min_length:
            yield {"offset": match.start(), "encoding": "ascii", "text": match.group().decode("ascii")}


def _utf16_candidates(data: bytes, alignment: int, min_length: int) -> Iterator[dict]:
    end = alignment + ((len(data) - alignment) // 2) * 2
    text = data[alignment:end].decode("utf-16-le", errors="replace")
    start = None
    byte_offset = alignment
    start_offset = alignment
    for index, char in enumerate(text + "\x00"):
        if char.isprintable() and char != "\ufffd":
            if start is None:
                start, start_offset = index, byte_offset
        else:
            if start is not None and index - start >= min_length:
                yield {"offset": start_offset, "encoding": "utf-16le", "text": text[start:index]}
            start = None
        # Supplementary characters consume two UTF-16 code units.
        byte_offset += 4 if ord(char) > 0xFFFF else 2


def extract_candidates(
    path: str | Path,
    *,
    min_length: int = 4,
    max_bytes: int = 4 * 1024 * 1024,
    max_candidates: int = 2000,
    max_chars: int = 32_768,
) -> dict:
    """Read a bounded prefix and return deduplicated ASCII/UTF-16LE clues.

    Offsets are zero-based byte positions, not slide numbers or reading order.
    UTF-16LE is checked at both byte alignments; arbitrary binary data can also
    look printable. Neither complete text coverage nor slide identity is proven.
    """
    for name, value, maximum in (
        ("min_length", min_length, 1024),
        ("max_bytes", max_bytes, 16 * 1024 * 1024),
        ("max_candidates", max_candidates, 10_000),
        ("max_chars", max_chars, 100_000),
    ):
        if type(value) is not int or not 1 <= value <= maximum:
            raise ValueError(f"{name} must be an integer between 1 and {maximum}")
    source = Path(path)
    if not source.is_file():
        raise ValueError(f"Source is not a regular file: {source}")
    with source.open("rb") as stream:
        prefix = stream.read(max_bytes + 1)
    input_truncated = len(prefix) > max_bytes
    data = prefix[:max_bytes]
    streams = [
        _ascii_candidates(data, min_length),
        _utf16_candidates(data, 0, min_length),
        _utf16_candidates(data, 1, min_length),
    ]
    candidates = []
    result = {
        "source": str(source),
        "kind": "binary_text_candidates",
        "bytes_scanned": len(data),
        "input_truncated": input_truncated,
        "output_truncated": False,
        "truncated": input_truncated,
        "candidates": candidates,
        "limitations": (
            "Heuristic candidates may include metadata, master text, stale content or binary noise. "
            "Byte offsets do not establish slide order, first-slide identity or complete coverage."
        ),
    }
    serialized_chars = _json_chars(result) + 1
    if serialized_chars > MAX_JSON_CHARS:
        raise ValueError("Source metadata exceeds the JSON output budget")
    seen = set()
    remaining = max_chars
    output_truncated = False
    for candidate in heapq.merge(*streams, key=lambda item: (item["offset"], item["encoding"])):
        text = candidate["text"]
        if not text.strip() or text in seen:
            continue
        if len(candidates) >= max_candidates or remaining == 0:
            output_truncated = True
            break
        seen.add(text)
        if len(text) > remaining:
            candidate["text"] = text[:remaining]
            candidate["truncated"] = True
            output_truncated = True
        separator_chars = 2 if candidates else 0  # json.dumps uses ', '.
        budget = MAX_JSON_CHARS - serialized_chars - separator_chars
        if _json_chars(candidate) > budget:
            output_truncated = True
            candidate = _fit_candidate(candidate, budget)
            if candidate is None:
                break
        candidates.append(candidate)
        serialized_chars += separator_chars + _json_chars(candidate)
        remaining -= len(candidate["text"])
        if output_truncated:
            break
    # Replacing false with true only shortens the already budgeted JSON.
    result["output_truncated"] = output_truncated
    result["truncated"] = input_truncated or output_truncated
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("path", type=Path)
    parser.add_argument("--min-length", type=int, default=4)
    parser.add_argument("--max-bytes", type=int, default=4 * 1024 * 1024)
    parser.add_argument("--max-candidates", type=int, default=2000)
    parser.add_argument("--max-chars", type=int, default=32_768)
    args = parser.parse_args()
    try:
        result = extract_candidates(
            args.path, min_length=args.min_length, max_bytes=args.max_bytes,
            max_candidates=args.max_candidates, max_chars=args.max_chars,
        )
    except (OSError, ValueError) as exc:
        parser.exit(2, f"Cannot extract text candidates: {exc}\n")
    # ASCII-safe JSON also works with non-UTF-8 console encodings.
    print(json.dumps(result, ensure_ascii=True))


if __name__ == "__main__":
    main()
