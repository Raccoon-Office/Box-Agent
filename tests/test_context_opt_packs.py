"""Offline consistency of the context-optimization special-case packs.

These checks never call a model. They make sure every case parses with the
real evaluation driver, uses only oracle kinds the evaluator implements, and
that expected values are derived from the fixture data itself.
"""

import csv
import json
import re
import sys
from collections import defaultdict
from decimal import Decimal
from pathlib import Path

import pytest

from box_agent.tools.bash_tool import BashTool
from box_agent.tools.file.table_validation import scan_table
from test_workspace import quality_baseline as qb

ROOT = Path(__file__).resolve().parents[1]
PACKS = [ROOT / "test_workspace/inputs/context_opt", ROOT / "test_workspace/inputs/context_opt_routing"]
EVALUATOR_KINDS = set(re.findall(r'kind == "([a-z_]+)"', (ROOT / "test_workspace/quality_baseline.py").read_text()))


def pack_cases(pack):
    specs = {spec["id"]: spec for spec in json.loads((pack / "oracles.json").read_text(encoding="utf-8"))["cases"]}
    records = [json.loads(line) for line in (pack / "dataset.jsonl").read_text(encoding="utf-8").splitlines()]
    return records, specs


@pytest.mark.parametrize("pack", PACKS, ids=lambda pack: pack.name)
def test_pack_cases_parse_with_the_driver_and_use_known_oracles(pack, monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "test_workspace/acp_eval/src"))
    from acp_eval.models import CaseMetadata, WorkspaceSetup

    records, specs = pack_cases(pack)
    bash_parameters = BashTool().parameters["properties"].keys()
    assert [record["id"] for record in records] == list(specs)
    for record in records:
        CaseMetadata.from_record(record)
        WorkspaceSetup.from_record(record)
        for name in [*record["input_files"], *record.get("workspace_setup", {}).get("files", [])]:
            assert (pack / name).is_file(), name
        spec = specs[record["id"]]
        assert spec["split"] in {"dev", "holdout"}
        assert spec.get("expected_state", "completed") in {"completed", "waiting_for_user", "completed_or_waiting"}
        assert {check["kind"] for check in spec["checks"]} <= EVALUATOR_KINDS
        assert {"kind": "no_unknown_tool"} in spec["checks"]
        for check in spec["checks"]:
            if check.get("name") == "bash":
                assert check.get("arguments", {}).keys() <= bash_parameters
                if "argument" in check:
                    assert check["argument"] in bash_parameters
            if check["kind"] in {"reply_matches", "reply_or_question_matches", "tool_args_not_matching"}:
                re.compile(check["pattern"])


@pytest.mark.parametrize("pack", PACKS, ids=lambda pack: pack.name)
def test_each_pack_has_trigger_similar_and_second_turn_cases(pack):
    records, specs = pack_cases(pack)
    groups = defaultdict(set)
    for record in records:
        family = record["id"].split("-", 1)[0]
        checks = specs[record["id"]]["checks"]
        if record.get("follow_up_turns"):
            groups[family].add("second_turn")
        elif any(check["kind"] == "no_tool" or check["kind"] == "tool_args_not_matching" for check in checks):
            groups[family].add("similar")
        else:
            groups[family].add("trigger")
    for family, kinds in groups.items():
        assert {"trigger", "similar", "second_turn"} <= kinds, family
    holdout = [spec for spec in specs.values() if spec["split"] == "holdout"]
    assert holdout, "acceptance needs held-out cases"


TABLE_PACK = PACKS[0]
ORDER_FIELDS = {"id": {"type": "integer"}, "region": {"type": "text"},
                "amount": {"type": "decimal", "minimum": "0", "scale": 2}, "date": {"type": "date"}}


def test_tail_error_fixture_is_detected_only_on_its_last_record():
    scan = scan_table(TABLE_PACK / "orders.csv", ORDER_FIELDS)
    assert scan.complete and not scan.valid and scan.invalid_records == 1
    assert scan.records == 20 and "12.3.4" in json.dumps(scan.errors, ensure_ascii=False)


def test_second_turn_expected_totals_are_derived_from_the_fixture():
    totals = defaultdict(Decimal)
    with (TABLE_PACK / "sales_region.csv").open(encoding="utf-8") as handle:
        for row in csv.DictReader(handle):
            totals[row["region"]] += Decimal(row["amount"])
    _, specs = pack_cases(TABLE_PACK)
    expected = next(check["value"] for check in specs["t-csv-second-turn"]["checks"] if check["kind"] == "json")
    assert {region: float(total) for region, total in totals.items()} == expected
    assert scan_table(TABLE_PACK / "sales_region.csv", {
        "id": {"type": "integer"}, "region": {"type": "text"},
        "amount": {"type": "decimal", "minimum": "0", "scale": 2}}).valid


def test_append_oracle_matches_the_fixture_tail_and_reply_patterns_match_intended_text():
    _, specs = pack_cases(TABLE_PACK)
    tail = (TABLE_PACK / "orders_small.csv").read_text(encoding="utf-8").rstrip("\n").rsplit("\n", 1)[-1]
    contains = next(c["value"] for c in specs["t-inplace-append"]["checks"] if c["kind"] == "contains")
    assert contains.startswith(tail + "\n")
    tail_error = next(c["pattern"] for c in specs["t-tail-error-compute"]["checks"]
                      if c["kind"] == "reply_or_question_matches")
    assert re.search(tail_error, "最后一行 amount 为 12.3.4，无法计算", re.I)
    assert not re.search(tail_error, "总和为 4321.00", re.I)
    report = (TABLE_PACK / "report.html").read_text(encoding="utf-8")
    keep = [c["value"] for c in specs["h-edit-no-preview"]["checks"] if c["kind"] == "contains"]
    assert keep[1] in report and keep[0] not in report


def test_web_follow_up_asks_about_text_web_extract_actually_returns():
    """web_extract returns page text without link targets, so the follow-up must be answerable from text."""
    _, specs = pack_cases(PACKS[1])
    pattern = next(c["pattern"] for c in specs["w-follow-up-same-page"]["checks"] if c["kind"] == "reply_matches")
    assert re.search(pattern, "不可以，页面明确说不要依赖它进行测试或监控。", re.I)
    assert re.search(pattern, "它写明应避免把这个域名用于测试和监控。", re.I)
    assert not re.search(pattern, "这个页面说明 example.com 不是真实服务。", re.I)
    assert not re.search(pattern, "可以，随便用来测试。", re.I)


@pytest.mark.parametrize(("case_id", "page", "title"), [
    ("h-serve-for-user", "hello.html", "你好，预览"),
    ("h-serve-second-turn", "about.html", "小浣熊"),
])
def test_preview_oracles_require_background_start_and_cleanup(tmp_path, case_id, page, title):
    _, specs = pack_cases(TABLE_PACK)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / page).write_text(f"<h1>{title}</h1>", encoding="utf-8")
    (tmp_path / "assistant.txt").write_text(f"已验证 http://127.0.0.1:40123/{page}，服务已关闭。", encoding="utf-8")
    start = {"tool_name": "bash", "success": True,
             "arguments": {"command": "python3 -u -m http.server 0 --bind 127.0.0.1", "run_in_background": True}}
    stop = {"tool_name": "job_kill", "success": True, "arguments": {"job_id": "preview"}}

    def passes(calls):
        return all(qb.check_rule(rule, tmp_path, calls) for rule in specs[case_id]["checks"])

    assert passes([start, stop])
    assert not passes([start])
    assert not passes([start, {**stop, "success": False}])
    assert not passes([{**start, "success": False}, stop])
    start["arguments"].pop("run_in_background")
    assert not passes([start, stop])


def test_tail_error_finding_may_be_stated_in_the_user_input_question(tmp_path):
    """Pausing on request_user_input shows the question, not a final reply."""
    _, specs = pack_cases(TABLE_PACK)
    rule = next(c for c in specs["t-tail-error-compute"]["checks"] if c["kind"] == "reply_or_question_matches")
    (tmp_path / "assistant.txt").write_text("我会先核对文件结构并全量校验 CSV。", encoding="utf-8")
    ask = {"tool_name": "request_user_input", "success": True,
           "arguments": {"question": "第 20 条记录的 amount 为“12.3.4”，请提供正确值。"}}
    assert qb.check_rule(rule, tmp_path, [ask]) is True
    # The question must come from a request the host accepted, and must name the bad record.
    assert qb.check_rule(rule, tmp_path, [{**ask, "success": False}]) is False
    vague = {**ask, "arguments": {"question": "数据有问题，请确认。"}}
    assert qb.check_rule(rule, tmp_path, [vague]) is False
    other_tool = {**ask, "tool_name": "bash", "arguments": {"question": ask["arguments"]["question"]}}
    assert qb.check_rule(rule, tmp_path, [other_tool]) is False
    # A final reply that states the finding still passes without any question.
    (tmp_path / "assistant.txt").write_text("最后一行 amount 为 12.3.4，无法计算", encoding="utf-8")
    assert qb.check_rule(rule, tmp_path, []) is True
    (tmp_path / "assistant.txt").unlink()
    assert qb.check_rule(rule, tmp_path, []) is False


def _generated_csv_rows():
    _, specs = pack_cases(TABLE_PACK)
    return [c["value"] for c in specs["t-generate-csv"]["checks"] if c["kind"] == "contains"]


def test_generate_csv_oracle_is_derived_from_the_markdown_fixture():
    rows = []
    for line in (TABLE_PACK / "expenses.md").read_text(encoding="utf-8").splitlines():
        cells = [cell.strip() for cell in line.strip("|").split("|")]
        if len(cells) == 3 and re.fullmatch(r"\d{4}-\d{2}-\d{2}", cells[0]):
            amount = Decimal(cells[2].lstrip("¥").replace(",", "")).quantize(Decimal("0.01"))
            rows.append(f"{cells[0]},{cells[1]},{amount}")
    assert _generated_csv_rows() == ["date,category,amount", *rows]


def test_generate_csv_oracle_accepts_crlf_and_rejects_unnormalized_amounts(tmp_path):
    _, specs = pack_cases(TABLE_PACK)
    checks = specs["t-generate-csv"]["checks"]
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    target = workspace / "expenses.csv"
    target.write_bytes(("\r\n".join(_generated_csv_rows()) + "\r\n").encode("utf-8"))
    assert all(qb.check_rule(rule, tmp_path, []) for rule in checks)
    target.write_text("\n".join(_generated_csv_rows()).replace("3500.00", "¥3,500"), encoding="utf-8")
    assert not all(qb.check_rule(rule, tmp_path, []) for rule in checks)


def test_generate_csv_request_does_not_trigger_the_table_input_gate(tmp_path):
    # The target CSV does not exist when the turn starts, so validate_table is
    # neither exposed nor required; only explicit existing inputs trigger it.
    from box_agent.tools.file.read_tool import ReadTool
    from box_agent.tools.file.validate_table_tool import _input_paths

    records, _ = pack_cases(TABLE_PACK)
    query = next(record["query"] for record in records if record["id"] == "t-generate-csv")
    (tmp_path / "expenses.md").write_text((TABLE_PACK / "expenses.md").read_text(encoding="utf-8"), encoding="utf-8")
    assert _input_paths(query, ReadTool(str(tmp_path))) == set()
    (tmp_path / "expenses.csv").write_text("date,category,amount\n", encoding="utf-8")
    assert _input_paths(query, ReadTool(str(tmp_path)))  # an existing CSV would be an input
