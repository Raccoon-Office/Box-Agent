"""Cover full-page review planning and all-or-nothing validation at the CLI."""

import json
from pathlib import Path
import shutil
import subprocess
import sys

from PIL import Image
import pytest

from fixtures import slide, text

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from review import file_hash, make_review_images


def cli(*args, error=None):
    result = subprocess.run([sys.executable, "-X", "utf8", str(ROOT / "scripts" / "dsl.py"), *map(str, args)],
                            capture_output=True, encoding="utf-8", timeout=60)
    if error:
        assert result.returncode != 0 and error in result.stderr, result.stderr
        return None
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


@pytest.fixture(scope="module")
def built_deck(tmp_path_factory):
    deck = tmp_path_factory.mktemp("review-source")
    slides = deck / "slides"
    slides.mkdir()
    (deck / "outline.md").write_text("# Review fixture\n" + "\n".join(
        f"## 第 {page} 页：Test {page}" for page in range(1, 11)), encoding="utf-8")
    for page in range(1, 11):
        body = text(48, 100, 800, 92, f"Review fixture page {page}", 38)
        (slides / f"slide_{page:02}.xml").write_text(slide(body, page), encoding="utf-8")
    cli("build", deck, "--output", deck / "final.pptx")
    return deck


@pytest.fixture
def previewed(tmp_path, built_deck, monkeypatch):
    monkeypatch.delenv("BOX_AGENT_VISUAL_REVIEW_MODE", raising=False)
    workspace = tmp_path / "workspace"
    deck = workspace / "deck"
    shutil.copytree(built_deck, deck)
    build_path = deck / "qa" / "build.json"
    builds = json.loads(build_path.read_text(encoding="utf-8"))
    pptx = deck / "final.pptx"
    builds["output"] = str(pptx)
    builds["verification"]["file"] = str(pptx)
    build_path.write_text(json.dumps(builds), encoding="utf-8")
    preview = deck / "preview"
    preview.mkdir()
    # A real PPTX and manifest, with deterministic synthetic images for receipt tests.
    for page in range(1, 11):
        Image.new("RGB", (320, 180), (page * 10, 50, 80)).save(preview / f"slide_{page:02}.png")
    Image.new("RGB", (320, 180), "#ffffff").save(preview / "contact-sheet.png")
    manifest = make_review_images(pptx, preview, {"ok": True, "pages": [
        {"risk_fragments": []} for _ in range(10)]}, [{"page": 1}])
    return workspace, deck, pptx, preview, manifest


def declaration(plan, observations=None):
    return {"pptx_sha256": plan["pptx_sha256"], "observations":
            observations if observations is not None else [{**row, "status": "pass",
                "finding": f"Page {row['page']} title is legible above its footer."}
                for row in plan["observations"]]}


def observations_file(deck, value):
    file = deck / "observations.json"
    file.write_text(json.dumps(value), encoding="utf-8-sig")
    return file


def test_plan_read_only_and_record_ten_distinct_observations(previewed):
    _, deck, pptx, preview, _ = previewed
    report = deck / "qa" / "visual_review.json"
    plan = cli("review-plan", deck)
    assert plan == cli("review-plan", pptx)
    assert not report.exists()
    assert [batch["pages"] for batch in plan["inspect_batches"]] == [
        [1, 2, 3, 4], [5, 6, 7, 8], [9, 10]]
    assert [Path(path) for batch in plan["inspect_batches"] for path in batch["inspect_paths"]] == [
        preview / f"slide_{page:02}.jpg" for page in range(1, 11)]
    assert all(not row["status"] and not row["finding"] for row in plan["observations"])
    assert cli("review-plan", deck, "--report", report, error="返回 JSON") is None
    data = declaration(plan)
    data["observations"][0].update(status="fix", finding="Date repeats in the cover title and subtitle.")
    result = cli("review-file", deck, "--input", observations_file(deck, data))
    assert result["status"] == "needs_fix"
    assert result["fix_pages"] == [1]
    assert result["reviewed_final_pages"] == list(range(2, 11))
    assert {row["inspection_provenance"] for row in result["page_results"]} == {"manual"}
    ledger = deck / "qa" / "repair_ledger.json"
    issue = json.loads(ledger.read_text(encoding="utf-8"))["issues"]["1"]
    assert list(issue["source_files"]) == [str(deck / "slides" / "slide_01.xml")]
    saved = (report.read_bytes(), ledger.read_bytes())
    data["observations"][0]["status"] = "pass"
    cli("review-file", deck, "--input", observations_file(deck, data), error="仍有待修问题")
    assert (report.read_bytes(), ledger.read_bytes()) == saved


@pytest.mark.parametrize("invalid,message", [
    ("pending", "须填写 pass 或 fix"),
    ("empty-finding", "须填写 pass 或 fix"),
    ("overview", "分批图仅用于总览"),
    ("other-page", "没有对应"),
    ("duplicate", "不能重复"),
    ("stale-sha", "对应旧 PPTX"),
    ("self-declared", "每条审阅须包含"),
])
def test_invalid_last_observation_writes_neither_review_nor_repair(previewed, invalid, message):
    _, deck, _, _, _ = previewed
    plan = cli("review-plan", deck)
    data = declaration(plan)
    data["observations"][0].update(status="fix", finding="A missing top margin needs adjustment.")
    last = data["observations"][-1]
    if invalid == "pending":
        last["status"] = "pending"
    elif invalid == "empty-finding":
        last["finding"] = "  "
    elif invalid == "overview":
        last["evidence_image"] = plan["overview_paths"][-1]
    elif invalid == "other-page":
        last["evidence_image"] = data["observations"][0]["evidence_image"]
    elif invalid == "duplicate":
        last["page"] = 1
    elif invalid == "stale-sha":
        data["pptx_sha256"] = "0" * 64
    else:
        last["seen"] = True
    cli("review-file", deck, "--input", observations_file(deck, data), error=message)
    assert not (deck / "qa" / "visual_review.json").exists()
    assert not (deck / "qa" / "repair_ledger.json").exists()


def test_directory_does_not_discover_other_pptx(previewed):
    _, deck, pptx, _, _ = previewed
    (deck / "qa" / "build.json").unlink()
    cli("review-plan", deck, error="指定任务目录或当前成稿")
    assert cli("review-plan", pptx)["ok"]


def setup_trace(previewed, monkeypatch, paths, *, include_last=True):
    workspace, deck, _, _, _ = previewed
    trace_dir = workspace.parent / "runner"
    trace_dir.mkdir(exist_ok=True)
    trace = trace_dir / "eval-acp-review.jsonl"
    monkeypatch.setenv("BOX_AGENT_VISUAL_REVIEW_MODE", "automatic")
    monkeypatch.setenv("BOX_AGENT_SESSION_TRACE_DIR", str(trace_dir))
    monkeypatch.setenv("BOX_AGENT_SESSION_TRACE_FILE", str(trace))
    (deck / "task_pack.json").write_text(json.dumps({
        "task_contract": {"authoring_mode": "semantic-pages-v1"}}), encoding="utf-8")

    def event(name, data, **ids):
        return {"schema_version": "box-agent-session-trace/v1", "event": name,
                "session_id": "eval-acp-review", "acp_session_id": "acp-1", "data": data, **ids}

    blocks = []
    events = [event("session.start", {"workspace": str(workspace)})]
    for path in paths:
        size = path.stat().st_size
        metadata = {"source_bytes": size, "width": 320, "height": 180, "sha256": file_hash(path)}
        receipt = {**metadata, "path": str(path.relative_to(workspace)), "encoded_bytes": size}
        events.append(event("tool.response", {"success": True, "tool_name": "inspect_images",
                      "raw_output": {"type": "image_inspection_native", "images": [receipt]}}))
        blocks.append({"type": "input_image", "redacted": True, **metadata})
    messages = [{"role": "user", "source": "runtime", "content": blocks if include_last else blocks[:-1]}]
    events.extend([event("llm.request", {"messages": messages}, llm_call_id="image-review"),
                   event("llm.response", {"finish_reason": "tool_calls"}, llm_call_id="image-review")])
    trace.write_text("".join(json.dumps(record) + "\n" for record in events), encoding="utf-8")
    return trace


def test_automatic_requires_consumption_and_legacy_cannot_bypass(previewed, monkeypatch):
    _, deck, pptx, _, _ = previewed
    plan = cli("review-plan", deck)
    data = declaration(plan)
    paths = [Path(row["evidence_image"]) for row in data["observations"]]
    trace = setup_trace(previewed, monkeypatch, paths, include_last=False)
    report = deck / "qa" / "visual_review.json"
    input_path = observations_file(deck, data)
    cli("review-file", deck, "--input", input_path, error="已送到模型：[10]")
    cli("review", pptx, "--pages", 10, "--status", "pass", "--finding", "Page title is legible.",
        "--evidence-image", paths[-1], error="已送到模型：[10]")
    assert not report.exists()
    setup_trace(previewed, monkeypatch, paths)
    rejected_dir = deck / "trace"
    rejected_dir.mkdir()
    monkeypatch.setenv("BOX_AGENT_SESSION_TRACE_DIR", str(rejected_dir))
    cli("review-file", deck, "--input", input_path, error="缺少 runner 配置")
    monkeypatch.setenv("BOX_AGENT_SESSION_TRACE_DIR", str(trace.parent))
    result = cli("review-file", deck, "--input", input_path)
    assert result["status"] == "passed"
    assert {row["inspection_provenance"] for row in result["page_results"]} == {"native_trace"}
    assert cli("verify", pptx)["visual_review"] == "passed"
    trace.unlink()
    verified = cli("verify", pptx)
    assert verified["visual_review"] == "partial"
    assert not verified["reviewed_final_pages"]
    assert verified["pending_pages"] == list(range(1, 11))


def test_legacy_history_retains_manual_receipts_in_runner_mode(previewed, monkeypatch):
    _, deck, pptx, _, _ = previewed
    monkeypatch.setenv("BOX_AGENT_VISUAL_REVIEW_MODE", "automatic")
    plan = cli("review-plan", deck)
    data = declaration(plan)
    result = cli("review-file", deck, "--input", observations_file(deck, data))
    assert result["status"] == "passed"
    assert {row["inspection_provenance"] for row in result["page_results"]} == {"manual"}
    assert cli("verify", pptx)["visual_review"] == "passed"


def test_automatic_verify_counts_only_delivery_covered_pages(previewed, monkeypatch):
    _, deck, pptx, _, _ = previewed
    plan = cli("review-plan", deck)
    data = declaration(plan)
    rows = data["observations"]
    cli("review-file", deck, "--input", observations_file(deck, data))
    setup_trace(previewed, monkeypatch, [Path(row["evidence_image"]) for row in rows[:2]])
    result = cli("verify", pptx)
    assert result["visual_review"] == "partial"
    assert result["reviewed_final_pages"] == []
    assert result["pending_pages"] == list(range(1, 11))
    result = cli("review-file", deck, "--input", observations_file(deck, declaration(plan, rows[:2])))
    assert result["status"] == "partial"
    assert result["reviewed_final_pages"] == [1, 2]
    assert result["pending_pages"] == list(range(3, 11))
