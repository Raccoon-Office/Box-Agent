"""Offline tests. MCP transport and model streams never leave this process."""
import asyncio
from io import BytesIO
import json
from pathlib import Path
from zipfile import ZipFile

from docx import Document
from docx.opc.constants import RELATIONSHIP_TYPE
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from PIL import Image
from pptx import Presentation
from pptx.util import Inches
import pytest

from box_agent.schema import StreamEvent, TokenUsage
from box_agent.tools import setup
from scripts import bench_complex as bench
from scripts.probe_orchestrator import CURRENT
from tests.test_orchestrator_session import call, current


HOME = '<nav><a href="#about">About Me</a> News Publications</nav>'
STOCKS = '<html>AAPL TSLA NVDA MSFT<script>plot.on("mousemove", highlight)</script></html>'
QR = '<input><textarea></textarea><script>new QRCode("BEGIN:VCARD"); link.download=canvas.toDataURL()</script>'
CO2 = "Singapore 32.29, Qatar 27.60, Malta 26.82"
YEARS = "2021 and 2023. 2020 and 2022 did not qualify."
ARTIFACTS = {
    "E35_DS034": None, "E35_RCD09": "report.md", "E35_RCB2": "policy.docx",
    "E35_PPT_Luckin": "luckin.pptx", "E35_PPT_TikTok": "modes.pptx", "E35_PPT_CrossBorder": "cross.pptx",
    "FS_T2I_Poster": "poster.webp", "FS_T2I_Comic": "comic.jpg", "FS_Q57_Homepage": "home.html",
    "FS_Q97_StocksHTML": "stocks.html", "FS_Q67_CO2Chart": "chart.png", "FS_Q84_QRCode": "qr.html",
}


def operation(name, success=True, **args):
    return dict(name=name, executed=True, success=success, args=args)


def test_real_archives(tmp_path):
    if not bench.EVAL35.is_file() or not bench.INPUTS.is_file():
        pytest.skip("Local evaluation attachments are not installed")
    cases = ["DS-034", "RC-D09", "RC-B2", "prod_18bf8df6", "prod_fb0f04fb", "seq_1472"]
    prompts = ["团建活动", "四格漫画", "input_images/6.png", "stocks_weekly.xlsx", "co2_per_capita.csv", "vCard"]
    assert list(bench.TASKS) == list(ARTIFACTS) and len(bench.TASKS) == 12
    with ZipFile(bench.EVAL35) as evaluation, ZipFile(bench.INPUTS, metadata_encoding="utf-8") as files:
        with ZipFile(BytesIO(files.read("输入文件/stocks_weekly.zip"))) as stocks:
            expected = {
                "E35_PPT_CrossBorder": {bench.CROSS: evaluation.read("run-code-eval35/cases/seq_1472/inputs/" + bench.CROSS)},
                "FS_Q57_Homepage": {"input_images/6.png": files.read("输入文件/6.png")},
                "FS_Q97_StocksHTML": {f: stocks.read(f) for f in ("stocks_weekly.png", "stocks_weekly.xlsx")},
                "FS_Q67_CO2Chart": {"co2_per_capita.csv": files.read("输入文件/co2_per_capita.csv")},
            }
        for i, task in enumerate(bench.TASKS):
            folder = tmp_path / task
            question, inputs = bench.prepare(folder, task)
            if i < 6:
                text = evaluation.read(f"run-code-eval35/cases/{cases[i]}/question.txt").decode().strip()
                assert question == text + ("\n请以 PPT（.pptx）文件形式交付。" if i == 4 else "")
            else:
                assert prompts[i - 6] in question
            assert inputs == expected.get(task, {})
            assert {str(p.relative_to(folder)): p.read_bytes() for p in folder.rglob("*") if p.is_file()} == inputs


def deck(path, count=5, text="CBT / FBT / TikTok Shipping"):
    slides = Presentation()
    for _ in range(count):
        slide = slides.slides.add_slide(slides.slide_layouts[5])
        slide.shapes.title.text = text
    image = BytesIO()
    Image.new("RGB", (10, 10)).save(image, format="PNG")
    slide.shapes.add_picture(image, Inches(1), Inches(2))
    slides.save(path)


def make_artifact(path):
    if path.suffix == ".md":
        path.write_text("U2724D、U2724DE、U2725QE" + "内容" * 400
                        + "".join(f"\n[来源](https://example.org/{i})" for i in range(3)))
    elif path.suffix == ".docx":
        doc = Document()
        doc.add_paragraph("北京、上海、深圳" + "内容" * 600)
        for i in range(6):
            target = doc.part.relate_to(f"https://example.org/{i}", RELATIONSHIP_TYPE.HYPERLINK, is_external=True)
            link = OxmlElement("w:hyperlink")
            link.set(qn("r:id"), target)
            paragraph = doc.add_paragraph()
            link.append(paragraph.add_run("来源")._r)
            paragraph._p.append(link)
        doc.save(path)
    elif path.suffix == ".pptx":
        deck(path)
    elif path.suffix == ".html":
        path.write_text({"home": HOME, "stocks": STOCKS, "qr": QR}[path.stem])
    else:
        Image.new("RGB", (200, 100)).save(path)


@pytest.mark.parametrize("task", ARTIFACTS)
def test_grade_positive_and_negative(tmp_path, task):
    reply = {"E35_DS034": YEARS, "FS_Q67_CO2Chart": CO2}.get(task, "已交付")
    inputs = {name: b"original" for name in bench.STOCKS} if task == "FS_Q97_StocksHTML" else {}
    for name, content in inputs.items():
        (tmp_path / name).write_bytes(content)
    calls = [operation("web_search"), operation("read_file", path=bench.CROSS),
             operation("get_skill", skill_name="pptx"), operation("inspect_images"), operation("generate_image")]

    def grade():
        return bench.grade(tmp_path, task, inputs, reply, calls)

    if task == "E35_DS034":
        assert grade()["ok"]
        for reply in ("", "2021", "2020 2021 2023", "2021、2022、2023", "2020, 2021, 2022, 2023"):
            assert not grade()["ok"]
        return
    assert not grade()["ok"]
    folder = tmp_path / "results"
    folder.mkdir()
    path = folder / ARTIFACTS[task]
    path.write_bytes(b"corrupt")
    assert not grade()["ok"]
    make_artifact(path)
    row = grade()
    assert row["ok"] and not row["failure_reason"], row
    assert row["produced_files"] == [{"path": "results/" + path.name, "size": path.stat().st_size}]
    checks = row["checks"]
    assert checks["skills_loaded"] == ["pptx"] and checks["has_web_search"] and not checks["has_web_extract"]
    if task in {"E35_RCD09", "E35_RCB2"}:
        assert checks["url_count"] == (3 if task == "E35_RCD09" else 6)
        calls.pop(0)
        assert "has_web_search" in grade()["failure_reason"]
    if path.suffix == ".pptx":
        assert checks["slide_count"] == 5 and checks["image_count"] == 1 and checks["chart_count"] == 0
        if task == "E35_PPT_TikTok":
            deck(path, 4)
            assert not grade()["ok"]
            deck(path, text="CBT / FBT")
            assert not grade()["ok"]
        if task == "E35_PPT_CrossBorder":
            for calls in ([], [operation("read_file", path="other.md")], [operation("read_file", False, path=bench.CROSS)]):
                assert not grade()["ok"]
            calls = [operation("bash", command=f"cat '{bench.CROSS}'")]
            assert grade()["ok"]
    if task == "FS_Q67_CO2Chart":
        reply = "新加坡 32.289295，卡塔尔 27.601795，马耳他 26.824337"
        assert grade()["ok"]
        reply = "Singapore 27.60, Qatar 32.29, Malta 26.82"
        assert not grade()["ok"]
    if task.startswith("FS_T2I"):
        assert checks["image_size"] == [200, 100] and checks["has_generate_image"]
        calls = []
        assert grade()["ok"]
    if path.suffix == ".html":
        path.write_text({"home": "About Me, News, Publications", "stocks": STOCKS.replace("mousemove", "click"),
                         "qr": QR.replace("BEGIN:VCARD", "hello")}[path.stem])
        assert not grade()["ok"]
    if task == "FS_Q97_StocksHTML":
        path.write_text(STOCKS)
        (tmp_path / "stocks_weekly.xlsx").write_bytes(b"damaged")
        assert "inputs_intact" in grade()["failure_reason"]


@pytest.mark.parametrize("separator", ["：", " | "])
def test_co2_bilingual_names_keep_their_own_values(separator):
    def score(singapore, qatar):
        return bench.co2_checks(
            f"新加坡（Singapore）{separator}{singapore}，卡塔尔（Qatar）{separator}{qatar}，"
            f"Malta（马耳他）{separator}26.824337"
        )

    assert all(score("32.289295", "27.601795").values())
    assert score("27.601795", "32.289295") == {
        "correct_Singapore": False, "correct_Qatar": False, "correct_Malta": True,
    }


def test_co2_scores_only_the_target_column_even_with_correct_figures_elsewhere():
    table = """| Entity | 1990 | 2023年 |
| :--- | ---: | ---: |
| 新加坡（Singapore） | 32.29 | 27.60 |
| Qatar | 27.60 | 32.29 |
| 马耳他 | 20.00 | 26.82 |"""
    assert bench.co2_checks(CO2 + "\n\n" + table) == {
        "correct_Singapore": False, "correct_Qatar": False, "correct_Malta": True,
    }
    corrected = table.replace("1990 | 2023年", "2023 | 1990").replace("20.00", "26.82")
    assert all(bench.co2_checks(corrected).values())
    assert not any(bench.co2_checks(table.replace("2023年", "数值")).values())
    simple = "实体 | 人均排放量 | 单位\n---|---|---\n新加坡 | 32.29 | 吨"
    assert bench.co2_checks(simple)["correct_Singapore"]
    assert not bench.co2_checks(simple.replace("32.29", "32.29e9"))["correct_Singapore"]


@pytest.mark.parametrize("wrong", [
    "32.29e9", "32.29E+9", "32.29e-9", "x32.29", "32.29foo", "-32.29", "32.29.1", "1,032.29",
    "32.29 or 27.60", "1990 年 32.29，2023 年 27.60", "1990 年 32.29",
    "32.29, 2023: 32.29e9", "32.29, 2023: 11",
])
def test_co2_rejects_malformed_ambiguous_or_wrong_year_figures(wrong):
    assert not bench.co2_checks(CO2.replace("32.29", wrong))["correct_Singapore"]


def test_co2_explicit_year_in_prose():
    reply = CO2.replace("32.29", "1990 年 27.60，2023 年 32.289295吨")
    assert all(bench.co2_checks(reply).values())
    assert all(bench.co2_checks(CO2.replace("32.29", "32.29 (2023)")).values())
    assert not any(bench.co2_checks("1990: " + CO2).values())
    assert all(bench.co2_checks("1990: Singapore 27.60\n2023: " + CO2).values())


def test_reports_require_one_complete_file_and_exact_models(tmp_path):
    path = tmp_path / "report.md"
    make_artifact(path)
    full = path.read_text()
    (tmp_path / "other.md").write_text("U2724D " * 300)
    for partial in (full.replace("U2724D、", ""), full.replace("内容", ""), full.splitlines()[0]):
        path.write_text(partial)
        assert not bench.grade(tmp_path, "E35_RCD09", {}, "", [operation("web_search")])["ok"]


class Script:
    model = "offline-model"

    def __init__(self):
        self.requests = []
        self.closed = False

    async def aclose(self):
        self.closed = True

    async def generate_stream(self, messages, tools, **kwargs):
        scope = CURRENT.get()
        role = scope.role.value if scope else "classic"
        self.requests.append((role, messages[0].content, {t.name for t in tools}))
        msg = current(messages)
        calls = []
        if msg.source == "runtime":
            text = "已交付 qr.html"
        elif scope and not scope.row:
            calls = [call("dispatch_worker", task=msg.content)]
        elif not any(m.role == "tool" for m in messages):
            calls = [call("write_file", path="qr.html", content=QR)]
        else:
            text = "已交付 qr.html"
        if not calls:
            yield StreamEvent(type="text", delta=text)
        yield StreamEvent(type="finish", finish_reason="tool_calls" if calls else "stop", tool_calls=calls,
                          usage=TokenUsage(prompt_tokens=10, completion_tokens=3, total_tokens=13,
                                           cache_read_input_tokens_reported=True, cache_read_input_tokens=4))


@pytest.fixture
def offline(tmp_path, monkeypatch):
    config = tmp_path / "config"
    config.mkdir()
    (config / "config.yaml").write_text(
        "api_key: dummy-secret-value\nmodel: offline-model\nprovider: openai\nmax_output_tokens: 37000\n"
        "api_base: https://example.invalid\nimage_generation:\n  endpoint: https://example.invalid/images\n")
    servers = {name: {"url": "https://example.invalid", "type": "http", "alwaysLoad": True}
               for name in (*bench.SERVERS, "playwright", "browser-gateway", "other")}
    (config / "mcp.system.json").write_text(json.dumps({"mcpServers": servers}))
    calls = []

    async def offline_mcp(path, **kwargs):
        calls.append(json.loads(Path(path).read_text()))
        return []

    script = Script()

    def model(**kwargs):
        assert kwargs["max_output_tokens"] == 37000 and kwargs["model"] == script.model
        assert kwargs["timeout"] == 120 and kwargs["retry_config"].enabled
        return script

    monkeypatch.setattr(bench, "LLMClient", model)
    monkeypatch.setattr(setup, "load_mcp_tools_async", offline_mcp)
    monkeypatch.setenv("BOX_AGENT_SYSTEM_MCP_CONFIG_PATH", str(config / "mcp.system.json"))
    args = bench.parse_args(["--output", str(tmp_path / "results"), "--config-dir", str(config),
                             "--tasks", "FS_Q84_QRCode", "--timeout", "10"])
    return args, script, calls


async def test_offline_batch_and_resume(offline, monkeypatch):
    args, script, calls = offline
    interrupted = args.output / "classic_full-FS_Q84_QRCode"
    (interrupted / "workspace").mkdir(parents=True)
    (interrupted / "workspace/stale.html").write_text(QR)
    (interrupted / "result.json").touch()
    await bench.run(args)
    assert len(calls) == 1 and set(calls[0]["mcpServers"]) == set(bench.SERVERS)
    assert script.closed and list(interrupted.glob("interrupted-*/stale.html"))
    summary = args.output / "summary.json"
    rows = json.loads(summary.read_text())
    assert [row["group"] for row in rows] == list(bench.GROUPS)
    for row in rows:
        assert row["ok"] and row["final_reply"] == "已交付 qr.html", row
        assert row["total_tokens"] == 13 * row["total_calls"] == row["root_tokens"] + row["worker_tokens"]
        assert row["cached_tokens"] == 4 * row["total_calls"] and not row["usage_missing"]
        assert row["tools_breakdown"]["write_file"] == {"success": 1, "failure": 0}
        assert row["models_used"] == [script.model]
        assert row["dispatches_count"] == row["max_depth_used"] == int(row["group"] == "orch_same_ack")
        assert row["root_calls"] == 2 and row["worker_calls"] == 2 * row["dispatches_count"]
        assert row["specialist_calls"] == 0 and not row["error"]
        base = args.output / f'{row["group"]}-{row["task_id"]}'
        assert (base / "workspace/qr.html").read_text() == QR
        assert json.loads((base / "result.json").read_text()) == row
    assert rows[1]["tools_breakdown"]["dispatch_worker"]["success"] == 1
    for role, prompt, tools in script.requests:
        if role == "classic":
            assert bench.REQUIRED <= tools and "Working Guidelines" in prompt
        elif role == "worker":
            assert bench.REQUIRED - {"sub_agent"} <= tools
            assert "## Available Skills" in prompt and "## Skill Runtime Context" in prompt
            assert "## Native Image Generation" in prompt and "## Web Access Routing" in prompt
            assert "Shared workspace: " in prompt and "Working Guidelines" not in prompt
        else:
            assert role == "orchestrator" and "Shared workspace: " in prompt
            assert "## Available Skills" not in prompt
    summary.unlink()
    monkeypatch.setattr(bench, "make_client", lambda *_: pytest.fail("completed trials should not restart"))
    await bench.run(args)
    assert json.loads(summary.read_text()) == rows


@pytest.mark.parametrize("steps,explicit", [(0, False), (8, True)])
async def test_both_groups_use_product_limits(offline, monkeypatch, steps, explicit):
    from scripts import probe_orchestrator

    args, _, _ = offline
    args.max_steps = steps
    if explicit:
        with (args.config_dir / "config.yaml").open("a") as stream:
            stream.write("parallel_tool_timeout_seconds: 12\ntool_limits:\n  general:\n    max_delegated_tool_calls: 7\n")
    loop = bench.run_agent_loop
    limits = []

    def capture(**options):
        limits.append((options["max_steps"], options["max_delegated_tool_calls"],
                       options["parallel_tool_timeout_seconds"]))
        return loop(**options)

    monkeypatch.setattr(bench, "run_agent_loop", capture)
    monkeypatch.setattr(probe_orchestrator, "run_agent_loop", capture)
    await bench.run(args)
    # Classic, root dispatch, worker, root notification.
    if explicit:
        assert limits == [(8, 7, 12)] * 4
    else:
        assert limits == [(None, 512, 1800)] + [(None, None, None)] * 3


async def test_timeout_preserves_artifacts(offline, monkeypatch):
    args, script, _ = offline
    args.groups = ["classic_full"]
    args.timeout = 1
    original = script.generate_stream

    async def stall(messages, tools, **kwargs):
        if any(m.role == "tool" for m in messages):
            await asyncio.sleep(5)
        async for event in original(messages, tools, **kwargs):
            yield event

    monkeypatch.setattr(script, "generate_stream", stall)
    await bench.run(args)
    summary = (args.output / "summary.json").read_text()
    row, = json.loads(summary)
    assert not row["ok"] and "TimeoutError" in row["error"]
    assert row["produced_files"][0]["path"] == "qr.html"
    assert "dummy-secret-value" not in summary


def test_cli(tmp_path):
    argv = ["--output", str(tmp_path)]
    args = bench.parse_args(argv)
    assert args.groups == list(bench.GROUPS) and args.tasks == list(ARTIFACTS)
    assert (args.timeout, args.concurrency, args.max_steps) == (1200, 3, 0)
    assert bench.parse_args(argv + ["--max-steps", "0"]).max_steps == 0
    assert bench.parse_args(argv + ["--max-steps", "12"]).max_steps == 12
    for extra in (["--tasks", "unknown"], ["--groups", "orch_same_ack,orch_same_ack"], ["--timeout", "nan"],
                  ["--concurrency", "0"], ["--max-steps", "-1"]):
        with pytest.raises(SystemExit):
            bench.parse_args(argv + extra)


@pytest.mark.parametrize("reply,ok", [
    ("2021 and 2023", True),
    ("2021、2023 符合，2020、2022 不符合", True),
    ("只有 2021 年和 2023 年符合条件，而 2020 年和 2022 年均未达标。", True),
    ("2020 and 2022 did not meet both criteria. Only 2021 & 2023 did.", True),
    ("|2020| No |\n|2021|Yes|\n|2022|No|\n|2023|Yes|", True),
    ("Only 2021 and 2023.\n|2020|+122.3%|\n|2022|-40%|", True),
    ("2021, 2022 and 2023 met both thresholds.", False),
    ("2021 and 2023 did not qualify, but 2020 and 2022 did.", False),
])
def test_years(reply, ok):
    assert all(bench.year_checks(reply).values()) is ok


async def test_reply_redaction_and_limit(offline, monkeypatch):
    args, script, _ = offline
    args.groups = ["classic_full"]

    async def echo(messages, tools, **kwargs):
        yield StreamEvent(type="text", delta="dummy-secret-value" + "答" * 5000)
        yield StreamEvent(type="finish", finish_reason="stop", tool_calls=[])

    monkeypatch.setattr(script, "generate_stream", echo)
    await bench.run(args)
    saved = (args.output / "classic_full-FS_Q84_QRCode/result.json").read_text()
    assert "dummy-secret-value" not in saved
    row = json.loads(saved)
    assert len(row["final_reply"]) == 4000 and row["final_reply"].startswith("[REDACTED]")
    assert row["total_tokens"] is None and row["usage_missing"] == row["total_calls"] > 0
