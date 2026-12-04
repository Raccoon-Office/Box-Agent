"""Verified facts survive research-to-outline transfer without weakened checks."""

import base64
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest


SCRIPTS = (
    Path(__file__).resolve().parents[1]
    / "box_agent/skills/document-skills/pptx/scripts"
)
NODE = os.environ.get("BOX_AGENT_NODE") or shutil.which("node")


@pytest.mark.parametrize("title,warns", [
    ("匿名案例", False), ("未具名企业案例", False), ("Anonymous customer case study", False),
    ("Unnamed organization case", False),
    ("匿名案例：某企业", True), ("Anonymous case study: Example Corp", True),
    ("Invented Client Project", True), ("某知名公司的确定项目名", True),
])
def test_neutral_anonymous_case_heading_is_not_treated_as_a_customer_name(tmp_path, title, warns):
    if not NODE:
        pytest.skip("node is required")
    deck = {"truth_contract": {"mode": "source_bound", "source_facts": [], "research_facts": []},
            "slides": [{"id": "case", "layout_id": "project-case-study-v1",
                        "props": {"eyebrow": "客户案例", "title": title,
                                  "positioning": "已提升效率 30%"}}]}
    result = subprocess.run([
        NODE, "-e", "const truth=require(process.argv[1]); const deck=JSON.parse(process.argv[2]); console.log(JSON.stringify(truth.validateSourceBoundDeck(deck)));",
        str(SCRIPTS / "validate_deck_truth.js"), json.dumps(deck),
    ], capture_output=True, text=True, check=True, timeout=30)
    warnings = json.loads(result.stdout)["warnings"]
    assert any("project name is not source-backed" in warning for warning in warnings) is warns
    assert any("no source_facts or research_facts" in warning for warning in warnings)
    assert any("numeric claim" in warning and "30%" in warning for warning in warnings)
    assert any("performance/award/publication claim" in warning for warning in warnings)


@pytest.mark.parametrize("title", ["未具名机构案例", "Anonymous customer case study"])
def test_strict_source_cleanup_preserves_anonymous_heading_but_removes_unbacked_claims(
    monkeypatch, title,
):
    if not NODE:
        pytest.skip("node is required")
    monkeypatch.setenv("BOX_AGENT_SOURCE_TEXT_B64", base64.b64encode(
        "客户案例。只使用我提供的事实。".encode()).decode())
    deck = {"truth_contract": {"mode": "source_bound", "source_facts": ["客户案例"]},
            "slides": [{"id": "case", "layout_id": "project-case-study-v1",
                        "props": {"eyebrow": "客户案例", "title": title,
                                  "positioning": "已提升效率 30%"}}]}
    result = subprocess.run([
        NODE, "-e", "const truth=require(process.argv[1]); const deck=JSON.parse(process.argv[2]); console.log(JSON.stringify(truth.sanitizeStrictSourceDeck(deck)));",
        str(SCRIPTS / "validate_deck_truth.js"), json.dumps(deck),
    ], capture_output=True, text=True, check=True, timeout=30)
    cleaned = json.loads(result.stdout)["deck"]["slides"][0]["props"]
    assert cleaned["title"] == title
    assert cleaned["positioning"] == "待补充"


@pytest.fixture
def handoff_case(tmp_path):
    fact = {
        "id": "fact-launch", "entity": "Example Corp", "aliases": ["Example"],
        "claim": "Example Corp launched on 2026-08-25.", "source_type": "first_party",
        "source_url": "https://example.com/news/launch",
        "canonical": "Example Corp | Example Corp launched on 2026-08-25. | first_party | https://example.com/news/launch",
    }
    (tmp_path / "research.json").write_text(json.dumps({"presentation_handoff": {
        "schema_version": 1, "delivery_mode": "full", "verified_facts": [fact],
        "quality_summary": {"quality_ok": True},
    }}))
    outline = {
        "deck_goal": "Explain the product", "audience": "Customers",
        "source_mode": "public_authoritative_research", "storyline": "Problem to product to adoption",
        "slides": [{
            "page": 1, "title": "Example launch", "message": "Example became available in August.",
            "bullets": ["2026年8月25日：产品正式发布", "Start with a real task"],
            "layout": "timeline", "visual": "Timeline of product milestones",
            "evidence_ids": ["fact-launch"], "evidence": [], "notes": "",
        }],
    }
    (tmp_path / "outline.json").write_text(json.dumps(outline, ensure_ascii=False))
    return tmp_path, outline, fact


def _check(root, *extra):
    if not NODE:
        pytest.skip("node is required")
    result = subprocess.run([
        NODE, str(SCRIPTS / "validate_outline.js"), "outline.json", "--min-slides", "1",
        "--research-handoff", "research.json", "--report", "qa/check.json", *extra,
    ], cwd=root, capture_output=True, text=True, timeout=30)
    return result, json.loads(result.stdout)


def test_verified_ids_and_declared_alias_preserve_dates_without_degradation(handoff_case):
    root, original, fact = handoff_case
    for _ in range(2):
        result, report = _check(root, "--repair-flow")
        assert result.returncode == 0, result.stdout + result.stderr
        assert not report.get("repair_required") and not report.get("auto_degraded")
        saved = json.loads((root / "outline.json").read_text())
        assert saved["slides"][0]["evidence"] == [fact["canonical"]]
        assert saved["slides"][0]["bullets"] == original["slides"][0]["bullets"]


def test_standalone_reference_check_does_not_rewrite_outline(handoff_case):
    root, _, _ = handoff_case
    before = (root / "outline.json").read_bytes()
    result, report = _check(root)
    assert result.returncode == 0 and report["ok"], result.stdout
    assert (root / "outline.json").read_bytes() == before


def test_prepare_passes_resolved_evidence_to_the_designer(handoff_case, monkeypatch):
    from tests.test_pptx_design_plan import run

    root, outline, fact = handoff_case
    monkeypatch.setenv("BOX_AGENT_HOME", str(root / ".profile"))
    outline["slides"] = [
        {**outline["slides"][0], "page": page,
         "title": f"Example {title}", "message": f"Example {message}"}
        for page, (title, message) in enumerate([
            ("launch", "made the desktop client available."),
            ("availability", "announced a dated product release."),
            ("adoption", "offers a starting point for evaluation."),
        ], 1)
    ]
    (root / "outline.json").write_text(json.dumps(outline))
    result = run("design_plan.js", "prepare", "outline.json",
                 "--research-handoff", "research.json", cwd=root)
    assert result.returncode == 0, result.stdout + result.stderr
    prepared = json.loads((root / "design_input.json").read_text())
    assert all(slide["evidence"] == [fact["canonical"]]
               for slide in prepared["outline"]["slides"])
    assert "暂无可验证公开数据" not in json.dumps(prepared, ensure_ascii=False)


def test_unknown_reference_is_reported_without_dropping_the_claim(handoff_case):
    root, outline, _ = handoff_case
    outline["slides"][0]["evidence_ids"] = ["missing-fact"]
    (root / "outline.json").write_text(json.dumps(outline))
    before = (root / "outline.json").read_bytes()
    for _ in range(2):
        result, report = _check(root, "--repair-flow")
        assert result.returncode == 1
        assert any("missing-fact" in issue for issue in report["issues"])
        assert not report.get("auto_degraded")
        assert (root / "outline.json").read_bytes() == before


def test_verified_reference_cannot_be_attached_to_a_different_entity(handoff_case):
    root, outline, _ = handoff_case
    outline["slides"][0].update(title="Other Corp launch", message="Other Corp became available.")
    (root / "outline.json").write_text(json.dumps(outline))
    result, report = _check(root)
    assert result.returncode == 1
    assert any("does not name that entity" in issue for issue in report["issues"])


def test_call_to_action_needs_no_fake_citation_but_numbers_still_need_evidence(handoff_case):
    root, outline, _ = handoff_case
    slide = outline["slides"][0]
    slide.update(title="Start with your next task", message="Try the workflow with your team.",
                 bullets=["Choose a real task", "Review the delivered result"],
                 layout="closing", visual="Call to action", evidence_ids=[])
    (root / "outline.json").write_text(json.dumps(outline))
    result, report = _check(root)
    assert result.returncode == 0 and report["ok"], result.stdout
    slide["bullets"] = ["Adopted by 9000 companies", "Review the delivered result"]
    (root / "outline.json").write_text(json.dumps(outline))
    _, report = _check(root, "--repair-flow")
    assert report["repair_required"]
    assert any(item.get("token") == "9000" for item in report["repairable"])


def test_research_report_workflow_prepares_pptx_without_legacy_handoff(
    tmp_path, monkeypatch,
):
    from tests.test_pptx_design_plan import run

    if not NODE:
        pytest.skip("node is required")
    monkeypatch.setenv("BOX_AGENT_HOME", str(tmp_path / ".profile"))
    research_dir = tmp_path / "research"
    research_dir.mkdir()
    (research_dir / "research_plan_topic.md").write_text(
        "# Research Plan\n\n- Compare Example Corp launch milestones and pricing.\n",
        encoding="utf-8",
    )
    (research_dir / "topic_final.md").write_text(
        "# Example Corp Overview\n\n"
        "> Example Corp launched on 2026-08-25 at CNY 1599 per user per year.\n\n"
        "## Sources\n"
        "1. [Example Corp Launch](https://example.com/news/launch)\n"
        "2. [Example Corp Team Pricing](https://example.com/pricing)\n",
        encoding="utf-8",
    )

    outline = {
        "deck_goal": "Present Example Corp launch and team pricing",
        "audience": "Enterprise buyers",
        "source_mode": "public_authoritative_research",
        "storyline": "Launch milestone to pricing to evaluation next steps",
        "slides": [
            {
                "page": 1,
                "title": "Example Corp Launch",
                "message": "Example Corp launched on 2026-08-25.",
                "bullets": ["General availability began 2026-08-25", "Public docs opened"],
                "layout": "timeline",
                "visual": "Launch milestone timeline",
                "evidence": [
                    "Example Corp launched on 2026-08-25. | Example Corp | https://example.com/news/launch"
                ],
                "notes": "",
            },
            {
                "page": 2,
                "title": "Team Plan Pricing",
                "message": "Team plan is billed annually at CNY 1599 per user.",
                "bullets": ["CNY 1599 per user per year", "Annual billing cycle"],
                "layout": "comparison",
                "visual": "Pricing comparison card",
                "evidence": [
                    "Example Corp Team costs CNY 1599 per user per year. | Example Corp | https://example.com/pricing"
                ],
                "notes": "",
            },
            {
                "page": 3,
                "title": "Evaluation Next Steps",
                "message": "Start with a scoped pilot team.",
                "bullets": ["Select one workflow", "Review pilot results"],
                "layout": "closing",
                "visual": "Next-step checklist",
                "evidence": [],
                "notes": "",
            },
        ],
    }
    (tmp_path / "outline.json").write_text(
        json.dumps(outline, ensure_ascii=False), encoding="utf-8"
    )

    validate = subprocess.run(
        [
            NODE, str(SCRIPTS / "validate_outline.js"), "outline.json",
            "--report", "qa/outline_check.json",
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert validate.returncode == 0, validate.stdout + validate.stderr
    assert json.loads(validate.stdout)["ok"] is True

    prepare = run("design_plan.js", "prepare", "outline.json", cwd=tmp_path)
    assert prepare.returncode == 0, prepare.stdout + prepare.stderr
    payload = json.loads(prepare.stdout)
    assert payload["research_status"] == "url_cited_unverified"
    handoff_check = json.loads(
        (tmp_path / "qa" / "research_handoff_check.json").read_text(encoding="utf-8")
    )
    assert handoff_check["status"] == "url_cited_unverified"
    assert handoff_check["advisory"] is True
    assert handoff_check["warnings"]
    prepared = json.loads((tmp_path / "design_input.json").read_text(encoding="utf-8"))
    assert "https://example.com/news/launch" in prepared["outline"]["slides"][0]["evidence"][0]

    accept = run("design_plan.js", "accept", "design_input.json", cwd=tmp_path)
    assert accept.returncode == 0, accept.stdout + accept.stderr
    delivery = json.loads(
        (tmp_path / "qa" / "design_delivery.json").read_text(encoding="utf-8")
    )
    recovery_deck = json.loads(Path(delivery["deck"]).read_text(encoding="utf-8"))
    assert recovery_deck["truth_contract"]["research_facts"] == [
        "Example Corp launched on 2026-08-25. | Example Corp | https://example.com/news/launch",
        "Example Corp Team costs CNY 1599 per user per year. | Example Corp | https://example.com/pricing",
    ]
    assert any("without automated verification" in warning for warning in delivery["warnings"])


def test_cited_urls_without_a_research_report_are_not_marked_verified(tmp_path, monkeypatch):
    from tests.test_pptx_design_plan import run

    if not NODE:
        pytest.skip("node is required")
    monkeypatch.setenv("BOX_AGENT_HOME", str(tmp_path / ".profile"))
    claims = ["The moon is made of cheese.", "Example Corp bought Contoso.",
              "Example Corp leads the market."]
    outline = {
        "deck_goal": "Present unsupported claims",
        "audience": "Buyers",
        "source_mode": "public_authoritative_research",
        "storyline": "Claim to claim",
        "slides": [
            {
                "page": page,
                "title": title,
                "message": claim,
                "bullets": ["Announced on 2031-02-30", "Revenue reached CNY 999 billion"],
                "layout": "cards",
                "visual": "KPI cards",
                "evidence": [
                    f"{claim} Announced on 2031-02-30. Revenue reached CNY 999 billion. "
                    f"| Nobody | https://invalid.example/{page}"
                ],
                "notes": "",
            }
            for page, (title, claim) in enumerate(
                zip(["Cheese", "Merger", "Lead"], claims), start=1
            )
        ],
    }
    (tmp_path / "outline.json").write_text(json.dumps(outline), encoding="utf-8")
    prepare = run("design_plan.js", "prepare", "outline.json", cwd=tmp_path)
    assert prepare.returncode == 0, prepare.stdout + prepare.stderr
    assert json.loads(prepare.stdout)["research_status"] == "url_cited_unverified"
    check = json.loads(
        (tmp_path / "qa" / "research_handoff_check.json").read_text(encoding="utf-8")
    )
    assert check["status"] == "url_cited_unverified"
    assert check["advisory"] is True
    assert check["warnings"]


def test_research_outline_without_handoff_keeps_numeric_checks_and_flags_missing_urls(
    tmp_path, monkeypatch,
):
    from tests.test_pptx_design_plan import run

    if not NODE:
        pytest.skip("node is required")
    monkeypatch.setenv("BOX_AGENT_HOME", str(tmp_path / ".profile"))

    bad_dir = tmp_path / "bad"
    bad_dir.mkdir()
    bad_outline = {
        "deck_goal": "Present Example Corp metrics",
        "audience": "Buyers",
        "source_mode": "public_authoritative_research",
        "storyline": "Metrics to next steps",
        "slides": [
            {
                "page": 1,
                "title": "Growth",
                "message": "Example Corp grew 9000%.",
                "bullets": ["9000% growth reported"],
                "layout": "cards",
                "visual": "Metric card",
                "evidence": [],
                "notes": "",
            },
            {
                "page": 2,
                "title": "Scope",
                "message": "Review public docs.",
                "bullets": ["Check official page"],
                "layout": "cards",
                "visual": "Checklist",
                "evidence": [],
                "notes": "",
            },
            {
                "page": 3,
                "title": "Next",
                "message": "Confirm pilot scope.",
                "bullets": ["Align stakeholders"],
                "layout": "closing",
                "visual": "Action list",
                "evidence": [],
                "notes": "",
            },
        ],
    }
    (bad_dir / "outline.json").write_text(
        json.dumps(bad_outline, ensure_ascii=False), encoding="utf-8"
    )
    validate = subprocess.run(
        [NODE, str(SCRIPTS / "validate_outline.js"), "outline.json", "--repair-flow"],
        cwd=bad_dir,
        capture_output=True,
        text=True,
        timeout=30,
    )
    payload = json.loads(validate.stdout)
    assert payload["repair_required"] is True
    assert any(item.get("token") == "9000%" for item in payload["repairable"])

    framework_dir = tmp_path / "framework"
    framework_dir.mkdir()
    framework_outline = {
        **bad_outline,
        "slides": [
            {
                "page": 1,
                "title": "Market Framework",
                "message": "本轮核验：暂无可验证公开数据，保留结构框架。",
                "bullets": ["核心指标待补充", "对比口径待确认"],
                "layout": "cards",
                "visual": "Framework card",
                "evidence": [],
                "notes": "",
            },
            {
                "page": 2,
                "title": "Agenda",
                "message": "本轮核验：暂无可验证公开数据，先对齐分析维度。",
                "bullets": ["市场规模维度", "竞争格局维度"],
                "layout": "agenda",
                "visual": "Agenda list",
                "evidence": [],
                "notes": "",
            },
            bad_outline["slides"][2],
        ],
    }
    (framework_dir / "outline.json").write_text(
        json.dumps(framework_outline, ensure_ascii=False), encoding="utf-8"
    )
    prepare = run("design_plan.js", "prepare", "outline.json", cwd=framework_dir)
    assert prepare.returncode == 0, prepare.stdout + prepare.stderr
    assert json.loads(prepare.stdout)["research_status"] == "handoff_unverified"
    handoff_check = json.loads(
        (framework_dir / "qa" / "research_handoff_check.json").read_text(encoding="utf-8")
    )
    assert handoff_check["advisory"] is True
    assert handoff_check["warnings"]
