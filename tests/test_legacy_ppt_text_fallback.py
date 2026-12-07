"""Direct behavior checks for dependency-free binary text recovery."""

from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import subprocess
import sys
from pathlib import Path

import pytest


SCRIPT = Path(__file__).resolve().parents[1] / "box_agent/skills/data-analysis-workflow/scripts/extract_binary_strings.py"
spec = importlib.util.spec_from_file_location("extract_binary_strings", SCRIPT)
module = importlib.util.module_from_spec(spec)
assert spec.loader is not None
spec.loader.exec_module(module)
extract_candidates = module.extract_candidates


@pytest.mark.parametrize("alignment", [0, 1])
def test_recovers_unicode_candidates_at_both_byte_alignments(tmp_path, alignment):
    marker = "旧版演示_日本語_😀_Q7K3"
    data = b"\x00" * alignment + marker.encode("utf-16-le") + b"\x00\x00"
    path = tmp_path / "legacy.ppt"
    path.write_bytes(data)

    result = extract_candidates(path)

    assert {"offset": alignment, "encoding": "utf-16le", "text": marker} in result["candidates"]
    assert result["truncated"] is False
    assert "first-slide" in result["limitations"]


def test_offsets_remain_byte_positions_after_supplementary_characters(tmp_path):
    prefix = "前缀😀文字\x00".encode("utf-16-le")
    marker = "后续正文_Q7K3"
    path = tmp_path / "legacy.ppt"
    path.write_bytes(prefix + marker.encode("utf-16-le") + b"\x00\x00")

    assert {"offset": len(prefix), "encoding": "utf-16le", "text": marker} in extract_candidates(path)["candidates"]


def test_deduplicates_ascii_and_utf16_without_changing_source(tmp_path):
    marker = "QA_TEST_MARKER"
    data = marker.encode("ascii") + b"\x00\x00" + marker.encode("utf-16-le") + b"\x00\x00"
    path = tmp_path / "legacy.ppt"
    path.write_bytes(data)
    path.chmod(0o444)
    before = hashlib.sha256(data).hexdigest()

    result = extract_candidates(path)

    assert [item for item in result["candidates"] if item["text"] == marker] == [
        {"offset": 0, "encoding": "ascii", "text": marker}
    ]
    assert hashlib.sha256(path.read_bytes()).hexdigest() == before
    assert list(tmp_path.iterdir()) == [path]


def test_reports_input_prefix_limit_and_does_not_scan_past_it(tmp_path):
    path = tmp_path / "legacy.ppt"
    path.write_bytes(b"\x00" * 32 + b"HIDDEN_MARKER")

    result = extract_candidates(path, max_bytes=32)

    assert result["bytes_scanned"] == 32
    assert result["input_truncated"] is True
    assert result["output_truncated"] is False
    assert result["truncated"] is True
    assert result["candidates"] == []


def test_reports_candidate_and_character_output_limits(tmp_path):
    path = tmp_path / "legacy.ppt"
    path.write_bytes(b"FIRST_MARKER\x00\x00\x00\x00SECOND_MARKER\x00")

    limited_count = extract_candidates(path, max_candidates=1)
    assert len(limited_count["candidates"]) == 1
    assert limited_count["output_truncated"] is True
    limited_chars = extract_candidates(path, max_chars=5)
    assert sum(len(item["text"]) for item in limited_chars["candidates"]) == 5
    assert limited_chars["candidates"][0]["text"] == "FIRST"
    assert limited_chars["candidates"][0]["truncated"] is True
    assert limited_chars["output_truncated"] is True


def test_invalid_utf16_surrogate_separates_candidates_instead_of_joining_text(tmp_path):
    path = tmp_path / "legacy.ppt"
    path.write_bytes("FIRST".encode("utf-16-le") + b"\x00\xd8" + "SECOND".encode("utf-16-le"))

    texts = [item["text"] for item in extract_candidates(path)["candidates"]]

    assert "FIRST" in texts
    assert "SECOND" in texts
    assert "FIRSTSECOND" not in texts


@pytest.mark.parametrize("data", [b"", b"\x00", b"\x00\x00\x00", b"   "])
def test_empty_or_short_input_has_no_candidates(tmp_path, data):
    path = tmp_path / "legacy.ppt"
    path.write_bytes(data)

    result = extract_candidates(path)

    assert result["candidates"] == []
    assert result["truncated"] is False


@pytest.mark.parametrize("option,value", [("max_bytes", 0), ("max_bytes", 16 * 1024 * 1024 + 1), ("max_candidates", -1), ("max_chars", True), ("min_length", 0)])
def test_rejects_invalid_limits_before_opening_source(option, value):
    with pytest.raises(ValueError, match=option):
        extract_candidates("does-not-exist.ppt", **{option: value})


def test_cli_runs_without_site_packages_and_reports_missing_input(tmp_path):
    path = tmp_path / "legacy.ppt"
    path.write_bytes("独立运行_Q7K3".encode("utf-16-le"))
    result = subprocess.run([sys.executable, "-I", "-S", str(SCRIPT), str(path)], capture_output=True, text=True, check=True)
    assert any(item["text"] == "独立运行_Q7K3" for item in json.loads(result.stdout)["candidates"])
    missing = subprocess.run([sys.executable, "-I", "-S", str(SCRIPT), str(tmp_path / "missing.ppt")], capture_output=True, text=True)
    assert missing.returncode == 2
    assert missing.stdout == ""
    assert "Cannot extract text candidates" in missing.stderr


def test_rejects_a_directory_without_opening_it(tmp_path):
    with pytest.raises(ValueError, match="not a regular file"):
        extract_candidates(tmp_path)


@pytest.mark.parametrize("text", ["ASCII_", "中文正文", "日本語本文", "😀🚀"])
def test_cli_keeps_escaped_unicode_output_complete_and_within_json_budget(tmp_path, text):
    path = tmp_path / "候选_😀.ppt"
    path.write_bytes((text * 20_000).encode("utf-16-le"))
    before = path.read_bytes()

    process = subprocess.run([sys.executable, "-I", "-S", str(SCRIPT), str(path)], capture_output=True, text=True, check=True)
    result = json.loads(process.stdout)

    assert len(process.stdout) <= module.MAX_JSON_CHARS
    assert process.stdout.isascii()
    assert result["source"] == str(path)
    assert result["kind"] == "binary_text_candidates"
    assert result["limitations"]
    assert result["input_truncated"] is False
    assert result["output_truncated"] is True
    assert result["truncated"] is True
    assert result["candidates"][-1]["truncated"] is True
    assert result["candidates"][0]["text"] in text * 20_000
    assert path.read_bytes() == before


def test_cli_budgets_many_candidates_metadata_and_keeps_offset_order(tmp_path):
    path = tmp_path / "metadata.ppt"
    path.write_bytes(b"\x00\x00\x00\x00".join(f"MARKER_{index:05}".encode("ascii") for index in range(2000)))

    process = subprocess.run([sys.executable, "-I", "-S", str(SCRIPT), str(path)], capture_output=True, text=True, check=True)
    result = json.loads(process.stdout)

    assert len(process.stdout) <= module.MAX_JSON_CHARS
    assert result["output_truncated"] is True
    assert result["truncated"] is True
    assert result["limitations"]
    offsets = [item["offset"] for item in result["candidates"]]
    assert offsets == sorted(offsets)
    assert len(result["candidates"]) < 2000
    assert len({item["text"] for item in result["candidates"]}) == len(result["candidates"])


def test_escaped_long_source_metadata_is_counted_and_not_silently_truncated(monkeypatch):
    class Source:
        def __str__(self):
            return "😀" * 4000

        def is_file(self):
            return True

        def open(self, mode):
            assert mode == "rb"
            return io.BytesIO(b"MARKER")

    monkeypatch.setattr(module, "Path", lambda _: Source())
    with pytest.raises(ValueError, match="Source metadata exceeds the JSON output budget"):
        extract_candidates("source.ppt")


def test_keeps_complete_top_level_json_when_candidate_metadata_cannot_fit(monkeypatch, tmp_path):
    path = tmp_path / "short.ppt"
    path.write_bytes(b"MARKER")
    full = extract_candidates(path)
    empty = {**full, "candidates": []}
    monkeypatch.setattr(module, "MAX_JSON_CHARS", len(json.dumps(empty, ensure_ascii=True)) + 1)

    result = extract_candidates(path)

    assert result["candidates"] == []
    assert result["output_truncated"] is True
    assert result["truncated"] is True
    assert len(json.dumps(result, ensure_ascii=True)) + 1 <= module.MAX_JSON_CHARS
