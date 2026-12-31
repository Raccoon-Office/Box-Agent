"""Offline tests. MCP transport and model streams never leave this process."""
import asyncio
from contextlib import AsyncExitStack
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
import yaml

from box_agent.schema import StreamEvent, TokenUsage
from box_agent.tools import mcp_loader, setup
from box_agent.tools.browser_runtime_scope import current_browser_session_key
from box_agent.tools.playwright_session_pool import PlaywrightSessionPool
from scripts import bench_complex as bench
from scripts.probe_orchestrator import CURRENT
from tests.test_orchestrator_session import call, current
from tests.test_playwright_session_pool import FakeFactory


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


@pytest.mark.parametrize("task,paths", [
    ("FS_Q84_QRCode", ["_qa/probe.html", ".build/delivery.html", ".box-agent-staging/more/qr.html",
                       ".work/qr.html", "qa/index.html", "verification/qr.html", "node_modules/lib/qr.html",
                       "__pycache__/qr.html"]),
    ("E35_PPT_Luckin", ["luckin_2025_deck/tooling/charttest.pptx", "render/qa_embedded.pptx"]),
])
def test_only_intermediate_artifacts_cannot_pass(tmp_path, task, paths):
    for name in paths:
        path = tmp_path / name
        path.parent.mkdir(parents=True)
        if path.suffix == ".pptx":
            deck(path)
        else:
            path.write_text(QR)
    result = bench.grade(tmp_path, task, {}, " ".join(paths), [operation("publish_artifact", path=paths[0])])
    assert not result["ok"] and not result["checks"]["valid_artifact"]
    assert result["checks"]["ignored_intermediate_artifacts"] == sorted(paths)
    assert {file["path"] for file in result["produced_files"]} == set(paths)


@pytest.mark.parametrize("task,name", [
    ("FS_Q84_QRCode", "output/qr.html"), ("E35_PPT_Luckin", "ppt_decks/charttest.pptx"),
    ("E35_PPT_Luckin", "render/final.pptx"), ("FS_T2I_Poster", "imagegen/qa_poster.png"),
    ("E35_RCD09", "research/report.md"),
])
def test_delivery_directories_remain_eligible(tmp_path, task, name):
    path = tmp_path / name
    path.parent.mkdir()
    make_artifact(path)
    row = bench.grade(tmp_path, task, {}, "", [operation("web_search")])
    assert row["ok"] and row["checks"]["artifact"] == name


def test_grade_prioritizes_existing_publications_and_references(tmp_path):
    (tmp_path / "other.html").write_text(QR * 4)
    (tmp_path / "qr.html").write_text(QR)
    (tmp_path / "output").mkdir()
    final = tmp_path / "output/final qr.html"
    final.write_text(QR * 2)
    (tmp_path / ".build").mkdir()
    (tmp_path / ".build/qr.html").write_text(QR * 10)

    def selected(reply="", *calls):
        return bench.grade(tmp_path, "FS_Q84_QRCode", {}, reply, calls)["checks"]["artifact"]

    assert selected() == "other.html"
    assert selected("See .build/qr.html and missing.html") == "other.html"
    assert selected("[file](output/final%20qr.html)") == "output/final qr.html"
    for link in (final.as_uri(), "file://output/final%20qr.html", "file://./output/final%20qr.html",
                 "请打开output/final qr.html查看", "请打开（output/final qr.html）。"):
        assert selected(link) == "output/final qr.html"
    for link in ("file:///outside/output/final%20qr.html", "xqr.html", "qr.html.bak"):
        assert selected(link) == "other.html"
    assert selected("已交付 `./qr.html`") == "qr.html"
    assert selected("", operation("publish_artifact", path="qr.html")) == "qr.html"
    assert selected("", operation("publish_artifact", False, path="qr.html")) == "other.html"
    assert selected("", operation("publish_artifact", action="begin", path="qr.html")) == "other.html"
    commit = operation("publish_artifact", action="commit", write_id="123")
    commit["raw_output"] = {"abs_path": str(final)}
    assert selected("", commit) == "output/final qr.html"
    final.write_text("incomplete")
    assert not bench.grade(tmp_path, "FS_Q84_QRCode", {}, str(final), [])["ok"]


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
    use_browser = False

    def __init__(self):
        self.requests = []
        self.closed = False
        self.browser_factory = FakeFactory()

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
            if self.use_browser:
                calls.append(call("managed_browser_navigate", tag="navigate", url="about:blank"))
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
        "api_base: https://example.invalid\nimage_generation:\n  endpoint: https://example.invalid/images\n"
        "  api_key: dummy-image-secret\n")
    servers = {name: {"url": "https://example.invalid", "type": "http", "alwaysLoad": True}
               for name in (*bench.SERVERS, "browser-gateway", "other")}
    (config / "mcp.system.json").write_text(json.dumps({"mcpServers": servers}))
    calls = []
    script = Script()
    pool = PlaywrightSessionPool(script.browser_factory, idle_timeout=0)
    monkeypatch.setattr(mcp_loader, "get_playwright_session_pool", lambda: pool)

    async def offline_mcp(path, **kwargs):
        calls.append(json.loads(Path(path).read_text()))
        if "playwright" not in calls[-1]["mcpServers"]:
            return []
        return [
            mcp_loader.MCPTool(name=f"managed_{name}", remote_name=name, server_name="playwright",
                               description=name, parameters={"type": "object"}, session=None, session_lease=pool.lease)
            for name in ("browser_navigate", "browser_take_screenshot")
        ]

    def model(**kwargs):
        assert kwargs["max_output_tokens"] == 37000 and kwargs["model"] == script.model
        assert kwargs["timeout"] == 1200 and kwargs["retry_config"].enabled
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
    (interrupted / "session_logs").mkdir()
    (interrupted / "session_logs/session.jsonl").write_text("stale log")
    (interrupted / "trace.json").write_text("stale trace")
    (interrupted / "result.json").touch()
    await bench.run(args)
    assert "playwright" in bench.SERVERS
    assert len(calls) == 1 and set(calls[0]["mcpServers"]) == set(bench.SERVERS)
    archive, = interrupted.glob("interrupted-*")
    assert script.closed and (archive / "workspace/stale.html").read_text() == QR
    assert (archive / "session_logs/session.jsonl").read_text() == "stale log"
    assert (archive / "trace.json").read_text() == "stale trace"
    summary = args.output / "summary.json"
    rows = json.loads(summary.read_text())
    assert [row["group"] for row in rows] == list(bench.GROUPS)
    for row in rows:
        assert row["ok"] and row["final_reply"] == "已交付 qr.html", row
        assert not row["checks"]["has_managed_browser"]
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
        assert row["trace_file"] == "trace.json" and row["session_logs_dir"] == "session_logs"
        logs = list((base / row["session_logs_dir"]).rglob("session.jsonl"))
        assert len(logs) == 1 + row["dispatches_count"]
        assert all("qr.html" in log.read_text() for log in logs)
        trace = json.loads((base / row["trace_file"]).read_text())
        assert len(trace["llm_calls"]) == row["total_calls"]
        for event in trace["llm_calls"]:
            assert (event["prompt_tokens"], event["completion_tokens"], event["total_tokens"]) == (10, 3, 13)
            assert event["elapsed_s"] >= 0 and event["role"] in {"root", "worker"}
        write, = [e for e in trace["tool_events"] if e["tool_name"] == "write_file"]
        assert write["args"] == {"path": "qr.html", "content": QR}
        assert write["executed"] and write["success"] and not write["is_background"]
        assert write["step"] == 1 and write["elapsed_s"] >= 0
        assert write["owner"] == ("W1" if row["dispatches_count"] else "root")
        assert len(trace["dispatches"]) == row["dispatches_count"]
        if row["dispatches_count"]:
            dispatch, = trace["dispatches"]
            assert dispatch["worker_id"] == "W1" and dispatch["dispatch_id"] == "D1"
            assert dispatch["execution"]["ok_calls"] == 1 and dispatch["text"] == "已交付 qr.html"
            launch, = [e for e in trace["tool_events"] if e["tool_name"] == "dispatch_worker"]
            assert launch["args"]["task"] == bench.TASKS[row["task_id"]].question
    assert rows[1]["tools_breakdown"]["dispatch_worker"]["success"] == 1
    for role, prompt, tools in script.requests:
        if role in ("classic", "worker"):
            assert {"managed_browser_navigate", "managed_browser_take_screenshot"} <= tools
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


async def test_concurrent_trials_use_and_close_separate_browsers(offline, monkeypatch):
    args, script, _ = offline
    script.use_browser = True
    opened, closed = [], []
    barrier = asyncio.Barrier(2)
    execute = mcp_loader.MCPTool.execute
    pool = mcp_loader.get_playwright_session_pool()
    detach = pool.detach

    async def navigate(self, **kwargs):
        opened.append(current_browser_session_key())
        await asyncio.wait_for(barrier.wait(), 4)
        return await execute(self, **kwargs)

    def record_detach(key):
        closed.append((key, current_browser_session_key()))
        return detach(key)

    monkeypatch.setattr(mcp_loader.MCPTool, "execute", navigate)
    monkeypatch.setattr(pool, "detach", record_detach)
    await bench.run(args)
    classic, orch, worker = sorted(key for key, _ in closed)
    assert all(restored is None for key, restored in closed if key in (classic, orch))
    assert classic.startswith("bench:classic_full:FS_Q84_QRCode:")
    assert orch.startswith("bench:orch_same_ack:FS_Q84_QRCode:")
    assert worker.startswith(orch + ":D1:") and sorted(opened) == [classic, worker]
    assert len(script.browser_factory.created) == 2 and all(c.closed for c in script.browser_factory.created)
    for row in json.loads((args.output / "summary.json").read_text()):
        assert row["ok"] and row["checks"]["has_managed_browser"]
        assert row["tools_breakdown"]["managed_browser_navigate"] == {"success": 1, "failure": 0}


async def test_playwright_optional_but_requires_isolated_tools_when_configured(offline, monkeypatch):
    args, _, calls = offline
    config_file = args.config_dir / "mcp.system.json"
    with (args.config_dir / "config.yaml").open("a") as stream:
        stream.write("tools:\n  mcp:\n    playwright_per_session_context: false\n")
    monkeypatch.setattr(mcp_loader.MCPTool, "supports_isolated_browser_context", False)
    async with AsyncExitStack() as stack:
        with pytest.raises(RuntimeError, match="managed_browser_navigate.*managed_browser_take_screenshot"):
            await bench.setup_batch(args, stack)
    data = json.loads(config_file.read_text())
    del data["mcpServers"]["playwright"]
    config_file.write_text(json.dumps(data))
    async with AsyncExitStack() as stack:
        config, _, _, _ = await bench.setup_batch(args, stack)
        assert config.tools.mcp.playwright_per_session_context is True
        assert "playwright" not in calls[-1]["mcpServers"]


def test_managed_browser_check_counts_execution_even_on_failure(tmp_path):
    call = operation("managed_browser_snapshot", success=False)
    for executed in (False, True):
        call["executed"] = executed
        result = bench.grade(tmp_path, "E35_DS034", {}, YEARS, [call])
        assert result["ok"] and result["checks"]["has_managed_browser"] is executed


async def test_trace_settles_background_errors_and_keeps_pending_calls():
    from box_agent.events import StepStart, ToolCallResult, ToolCallStart
    from box_agent.tools.base import ToolResult

    trace = bench.ComplexTrace(bench.Case("", {}))
    trace.registry = bench.BackgroundJobRegistry()
    job = trace.registry.register_job(kind="execute_code", label="probe")
    trace.observe(StepStart(3, None))
    trace.observe(ToolCallStart("c", "execute_code", {"code": "probe()"}))
    trace.observe(ToolCallResult("c", "execute_code", True, "queued", raw_output={"job_id": job.job_id},
                                 executed=True))
    trace.observe(ToolCallStart("pending", "read_file", {"path": "missing"}))
    result = ToolResult(success=False, error="background failed", content="a" * 1995 + "dummy-secret-value")
    trace.registry.settle(job.job_id, status="failed", cause="producer", final_result=result)
    await trace.registry.aclose()
    trace.settle()
    failed, pending = trace.details(None, ["dummy-secret-value"])["tool_events"]
    assert failed["is_background"] and failed["executed"] and not failed["success"]
    assert failed["step"] == 3 and failed["error"] == "background failed"
    assert failed["content_preview"] == "a" * 1995 + "[REDA"
    assert pending["tool_name"] == "read_file" and pending["executed"] is None


async def test_offline_specialist_error_trace_and_session_logs(offline, monkeypatch):
    from box_agent.tools.base import ToolResult
    from box_agent.tools.bash_tool import BashTool

    args, script, _ = offline
    args.groups = ["orch_same_ack"]
    command = "printf 'dummy-secret-value dummy-image-secret' >&2"
    error = "command failed: " + "detail " * 400 + "dummy-image-secret end"
    content = "output" * 500 + "\n[stderr]:\ntraceback: dummy-secret-value end"

    async def fail(self, **kwargs):
        return ToolResult(success=False, error=error, content=content)

    async def delegate(messages, tools, **kwargs):
        scope = CURRENT.get()
        calls = []
        if current(messages).source != "runtime" and not any(m.role == "tool" for m in messages):
            if scope.role.child:
                calls = [call("dispatch_worker", task="diagnose")]
            else:
                calls = [call("bash", command=command)]
        if not calls:
            yield StreamEvent(type="text", delta="diagnosis complete")
        yield StreamEvent(type="finish", finish_reason="tool_calls" if calls else "stop", tool_calls=calls)

    monkeypatch.setattr(BashTool, "execute", fail)
    monkeypatch.setattr(script, "generate_stream", delegate)
    await bench.run(args)
    base = args.output / "orch_same_ack-FS_Q84_QRCode"
    logs = list((base / "session_logs").rglob("session.jsonl"))
    assert len(logs) == 3
    saved = (base / "trace.json").read_text()
    log_text = "".join(path.read_text() for path in logs)
    for text in (saved, log_text):
        assert "dummy-secret-value" not in text and "dummy-image-secret" not in text
        assert "printf '[REDACTED] [REDACTED]' >&2" in text
    for path in logs:
        header = json.loads(path.read_text().splitlines()[0])
        log = bench.SessionLog.open(base / "session_logs", session_id=header["id"], cwd=base / "workspace")
        try:
            assert log.replay().messages
        finally:
            log.close()
    trace = json.loads(saved)
    assert {e["role"] for e in trace["llm_calls"]} == {"root", "worker", "specialist"}
    assert all(e["total_tokens"] is None for e in trace["llm_calls"])
    assert [(d["dispatch_id"], d["parent_id"]) for d in trace["dispatches"]] == [("D1", ""), ("D2", "D1")]
    failure, = [e for e in trace["tool_events"] if e["tool_name"] == "bash"]
    assert failure["owner"] == "W2" and failure["step"] == 1 and failure["dispatch_id"] == "D2"
    assert failure["executed"] and not failure["success"]
    assert failure["args"] == {"command": "printf '[REDACTED] [REDACTED]' >&2"}
    assert failure["error"] == error.replace("dummy-image-secret", "[REDACTED]")
    assert failure["content_preview"] == content[:2000]
    assert failure["content"] == content.replace("dummy-secret-value", "[REDACTED]")


@pytest.mark.parametrize("steps,explicit", [(0, False), (8, True)])
async def test_both_groups_use_product_limits(offline, monkeypatch, steps, explicit):
    from scripts import probe_orchestrator

    args, _, _ = offline
    args.max_steps = steps
    if explicit:
        with (args.config_dir / "config.yaml").open("a") as stream:
            stream.write("parallel_tool_timeout_seconds: 12\ntool_limits:\n  general:\n    max_delegated_tool_calls: 7\n")
    loop = bench.run_agent_loop
    classic_limits, orch_limits = [], []

    def capture(**options):
        limits = orch_limits if CURRENT.get() else classic_limits
        limits.append((options["max_steps"], options["max_delegated_tool_calls"],
                       options["parallel_tool_timeout_seconds"]))
        return loop(**options)

    monkeypatch.setattr(bench, "run_agent_loop", capture)
    monkeypatch.setattr(probe_orchestrator, "run_agent_loop", capture)
    await bench.run(args)
    # The two trials can enter their model loops in either order.
    assert classic_limits == [(8, 7, 12) if explicit else (None, 512, 1800)]
    assert orch_limits == [(8, 7, 12) if explicit else (None, None, None)] * 3


async def test_trial_browser_cleanup_error_is_reported(offline, monkeypatch):
    args, _, _ = offline
    args.groups = ["classic_full"]

    async def fail():
        raise RuntimeError("context still open")

    monkeypatch.setattr(mcp_loader.get_playwright_session_pool(), "detach", lambda key: fail)
    await bench.run(args)
    row, = json.loads((args.output / "summary.json").read_text())
    trace = json.loads((args.output / "classic_full-FS_Q84_QRCode/trace.json").read_text())
    assert not row["ok"] and "context still open" in row["error"]
    assert row["error"] in trace["errors"]
    assert trace["diagnostics"][-1]["error"] == row["error"]


def test_make_client_uses_configured_timeout(monkeypatch):
    from box_agent.config import LLMConfig

    monkeypatch.setattr(bench, "LLMClient", dict)
    assert bench.make_client(LLMConfig(timeout=345.5))["timeout"] == 345.5


@pytest.mark.parametrize("activity", ["add", "observe"])
async def test_progress_keeps_trial_alive(offline, monkeypatch, activity):
    args, _, _ = offline
    args.groups = ["classic_full"]
    args.timeout, args.idle_timeout = 0, 0.1

    async def progress(question, folder, trace, *rest):
        for step in range(8):
            await asyncio.sleep(0.025)
            if activity == "add":
                trace.add("model_input")
            else:
                trace.observe(bench.StepStart(step, None))
        (folder / "qr.html").write_text(QR)

    monkeypatch.setattr(bench, "classic", progress)
    await bench.run(args)
    row, = json.loads((args.output / "summary.json").read_text())
    assert row["ok"] and row["total_s"] > args.idle_timeout


async def test_idle_timeout_cancels_stalled_trial_and_saves_trace(offline, monkeypatch):
    args, _, _ = offline
    args.groups = ["classic_full"]
    args.timeout, args.idle_timeout = 0, 0.05
    cancelled = asyncio.Event()

    async def stall(question, folder, trace, *rest):
        trace.add("model_input")
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            cancelled.set()
            raise

    monkeypatch.setattr(bench, "classic", stall)
    await asyncio.wait_for(bench.run(args), 5)
    row, = json.loads((args.output / "summary.json").read_text())
    trace = json.loads((args.output / "classic_full-FS_Q84_QRCode/trace.json").read_text())
    assert cancelled.is_set() and not row["ok"] and row["total_s"] >= args.idle_timeout
    assert trace["errors"] == [row["error"]] == ["IdleTimeoutError"]


async def test_timeout_counts_pending_browser_call(offline, monkeypatch):
    args, _, _ = offline
    args.groups = ["classic_full"]
    args.timeout = 0.1

    async def stall(question, folder, trace, *args):
        trace.observe(bench.ToolCallStart("pending", "managed_browser_navigate", {}))
        await asyncio.Event().wait()

    monkeypatch.setattr(bench, "classic", stall)
    await bench.run(args)
    row, = json.loads((args.output / "summary.json").read_text())
    assert "TimeoutError" in row["error"] and row["checks"]["has_managed_browser"]
    assert "managed_browser_navigate" not in row["tools_breakdown"]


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
    trace = json.loads((args.output / "classic_full-FS_Q84_QRCode" / row["trace_file"]).read_text())
    assert "TimeoutError" in trace["errors"] and trace["tool_events"][0]["tool_name"] == "write_file"


def test_cli(tmp_path):
    argv = ["--output", str(tmp_path)]
    args = bench.parse_args(argv)
    assert args.groups == list(bench.GROUPS) and args.tasks == list(ARTIFACTS)
    assert (args.timeout, args.idle_timeout, args.concurrency, args.max_steps) == (0, 600, 3, 0)
    for flag in ("--timeout", "--idle-timeout"):
        assert getattr(bench.parse_args(argv + [flag, "0"]), flag[2:].replace("-", "_")) == 0
        for invalid in ("-1", "nan", "inf"):
            with pytest.raises(SystemExit):
                bench.parse_args(argv + [flag, invalid])
    assert bench.parse_args(argv + ["--max-steps", "0"]).max_steps == 0
    assert bench.parse_args(argv + ["--max-steps", "12"]).max_steps == 12
    for extra in (["--tasks", "unknown"], ["--groups", "orch_same_ack,orch_same_ack"],
                  ["--concurrency", "0"], ["--max-steps", "-1"]):
        with pytest.raises(SystemExit):
            bench.parse_args(argv + extra)


@pytest.mark.parametrize("reply,ok", [
    ("2021 and 2023", True),
    ("**2021 and 2023** are the only years in 2020–2023 that met both conditions at once.\n"
     "| 2020 | +122.30% | No | ✗ |\n| 2022 | -40% | No | ✗ |", True),
    ("2020-2023: 2021 and 2023.\n| 2020 | False |\n| 2022 | 否 |", True),
    ("2021 in 2020–2023", False),
    ("2020, 2021, and 2023", False),
    ("2020, 2021, and 2023.\n|2021|Yes|\n|2023|Yes|", False),
    ("2021 and 2023, exclude 2020 and 2022.", True),
    ("Only 2021 and 2023.\n| 2020 | +122.30% | Yes | ✓ |", False),
    ("2021 and 2023.\n| 2022 | Yes |", False),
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
    trace = json.loads((args.output / "classic_full-FS_Q84_QRCode" / row["trace_file"]).read_text())
    assert trace["answers"]["main"] == ["[REDACTED]" + "答" * 5000]
    assert row["total_tokens"] is None and row["usage_missing"] == row["total_calls"] > 0


def test_pending_tool_elapsed_and_dispatch(monkeypatch):
    from types import SimpleNamespace

    trace = bench.ComplexTrace(bench.Case("", {}))
    now = 10
    monkeypatch.setattr(bench, "monotonic", lambda: now)
    token = CURRENT.set(SimpleNamespace(owner="W1", request_id="main", row=SimpleNamespace(dispatch_id="D1")))
    try:
        trace.observe(bench.StepStart(2, None))
        trace.observe(bench.ToolCallStart("pending", "read_file", {"path": "x"}))
    finally:
        CURRENT.reset(token)
    now = 13.5
    pending, = trace.details(None, [])["tool_events"]
    assert (pending["owner"], pending["step"], pending["dispatch_id"], pending["elapsed_s"]) == ("W1", 2, "D1", 3.5)


async def test_classic_parallel_child_steps(offline, monkeypatch):
    args, script, _ = offline
    args.groups = ["classic_full"]

    async def delegate(messages, tools, **kwargs):
        calls = []
        if any(m.role == "tool" for m in messages):
            yield StreamEvent(type="text", delta="done")
        elif kwargs.get("call_kind") == "subagent_step":
            calls = [call("read_file", path="missing.txt")]
        else:
            calls = [call("sub_agent", tag=name, task=name) for name in ("first", "second")]
        yield StreamEvent(type="finish", finish_reason="tool_calls" if calls else "stop", tool_calls=calls)

    monkeypatch.setattr(script, "generate_stream", delegate)
    await bench.run(args)
    trace = json.loads((args.output / "classic_full-FS_Q84_QRCode/trace.json").read_text())
    workers = [e for e in trace["llm_calls"] if e["role"] == "worker"]
    owners = {e["owner"] for e in trace["tool_events"] if e["tool_name"] == "read_file"}
    assert len(owners) == 2
    for owner in owners:
        assert [e["step"] for e in workers if e["owner"] == owner] == [1, 2]


@pytest.mark.parametrize("stage", ["catalog", "cleanup", "cancel", "cancel_running"])
async def test_trace_survives_trial_interruption(offline, monkeypatch, stage):
    args, _, _ = offline
    args.groups = ["classic_full"]
    original = bench.catalog
    ready = asyncio.Event()

    def fail():
        raise RuntimeError("dummy-secret-value")

    async def catalog(folder, config, base_tools, child, log, stack, question):
        child.trace.diagnostics.append({"error": "dummy-image-secret"})
        if stage == "catalog":
            fail()
        if stage == "cancel":
            ready.set()
            await asyncio.Future()
        if stage == "cleanup":
            stack.callback(fail)
        return await original(folder, config, base_tools, child, log, stack, question)

    async def stall(*args):
        ready.set()
        await asyncio.Future()

    if stage == "cancel_running":
        monkeypatch.setattr(bench, "classic", stall)
    monkeypatch.setattr(bench, "catalog", catalog)
    task = asyncio.create_task(bench.run(args))
    if stage.startswith("cancel"):
        await asyncio.wait_for(ready.wait(), 5)
        task.cancel()
    with pytest.raises(asyncio.CancelledError if stage.startswith("cancel") else ExceptionGroup):
        await task
    saved = (args.output / "classic_full-FS_Q84_QRCode/trace.json").read_text()
    assert "dummy-secret-value" not in saved and "dummy-image-secret" not in saved
    trace = json.loads(saved)
    assert trace["diagnostics"] == [{"error": "[REDACTED]"}]
    assert trace["errors"] == (["CancelledError"] if stage.startswith("cancel") else ["RuntimeError: [REDACTED]"])
    if stage == "cleanup":
        assert trace["llm_calls"] and trace["tool_events"]


async def test_web_extract_uses_isolated_model_overrides(offline, monkeypatch):
    from box_agent import LLMClient

    defaults, _, calls = offline
    source = defaults.config_dir / "config.yaml"
    source.write_text(source.read_text() + "auth_file: /old/auth.json\n")
    original = source.read_bytes()
    monkeypatch.setenv("BENCH_API_KEY", "dummy-override")
    args = bench.parse_args(["--output", str(defaults.output), "--config-dir", str(defaults.config_dir),
                             "--api-base", "https://gateway.invalid/v1", "--model", "test/model",
                             "--api-key-env", "BENCH_API_KEY"])
    args.root_model = "planner"
    args.root_api_key_env = "ROOT_KEY"
    monkeypatch.setenv("ROOT_KEY", "dummy-planner")
    monkeypatch.setattr(bench, "LLMClient", LLMClient)
    async with AsyncExitStack() as stack:
        config, _, _, root = await bench.setup_batch(args, stack)
        assert root.model == "planner" and root.api_key == "dummy-planner"
        expected = dict(api_base=args.api_base, model=args.model, api_key="dummy-override", provider="openai")
        assert config.llm.model_dump(include=set(expected)) == expected
        assert config.llm.auth_file is None
        mcp = Path(config.tools.mcp_config_path)
        server = calls[-1]["mcpServers"]["box-agent-web-extract"]
        home = Path(server["env"]["BOX_AGENT_HOME"])
        assert home == mcp.parent / "web-extract-home"
        assert "dummy-override" not in mcp.read_text()
        path = home / "config" / "config.yaml"
        assert home.stat().st_mode & 0o777 == path.parent.stat().st_mode & 0o777 == 0o700
        assert path.stat().st_mode & 0o777 == 0o600
        data = yaml.safe_load(path.read_text())
        assert {key: data[key] for key in expected} == expected
        assert "auth_file" not in data and data["max_output_tokens"] == 37000
    assert not home.exists()
    assert source.read_bytes() == original


async def test_main_model_overrides_and_log_masking(offline, monkeypatch):
    from box_agent import LLMClient

    defaults, _, _ = offline
    monkeypatch.setenv("BENCH_API_KEY", "dummy-override")
    args = bench.parse_args(["--output", str(defaults.output), "--config-dir", str(defaults.config_dir),
                             "--groups", "classic_full", "--tasks", "FS_Q84_QRCode",
                             "--api-base", "https://gateway.invalid/v1", "--model", "test/model",
                             "--api-key-env", "BENCH_API_KEY", "--reasoning-effort", "high"])
    clients = []

    async def echo(self, *args, **kwargs):
        clients.append(self)
        yield StreamEvent(type="text", delta="echo dummy-override dummy-secret-value dummy-image-secret")
        yield StreamEvent(type="finish", finish_reason="stop", tool_calls=[])

    before_cleanup = []
    clean_logs = bench.clean_logs

    def inspect_logs(history, secrets):
        before_cleanup.extend(path.read_text() for path in history.rglob("session.jsonl"))
        clean_logs(history, secrets)

    monkeypatch.setattr(bench, "clean_logs", inspect_logs)
    monkeypatch.setattr(bench, "LLMClient", LLMClient)
    monkeypatch.setattr(LLMClient, "generate_stream", echo)
    await bench.run(args)
    main = clients[0]
    assert main.model == "test/model" and main.api_base == "https://gateway.invalid/v1"
    assert main.api_key == "dummy-override" and main.auth_file is None
    assert main.reasoning_effort == "high"
    assert "echo [REDACTED]" in "".join(before_cleanup)
    assert "dummy-override" not in "".join(before_cleanup)
    base = args.output / "classic_full-FS_Q84_QRCode"
    for path in [base / "trace.json", *(base / "session_logs").rglob("session.jsonl")]:
        text = path.read_text()
        assert "echo [REDACTED] [REDACTED] [REDACTED]" in text
        assert all(key not in text for key in ("dummy-override", "dummy-secret-value", "dummy-image-secret"))


@pytest.mark.parametrize("value", [None, ""])
async def test_missing_bench_key(tmp_path, monkeypatch, value):
    monkeypatch.delenv("BENCH_API_KEY", raising=False)
    if value is not None:
        monkeypatch.setenv("BENCH_API_KEY", value)
    args = bench.parse_args(["--output", str(tmp_path), "--config-dir", str(tmp_path),
                             "--api-key-env", "BENCH_API_KEY"])
    with pytest.raises(ValueError, match="BENCH_API_KEY.*missing or empty"):
        await bench.run(args)


async def test_root_override_nested_and_redaction(offline, monkeypatch):
    from box_agent import LLMClient

    defaults, _, _ = offline
    monkeypatch.setenv("ROOT_KEY", "dummy-secret-value-root")
    args = bench.parse_args(["--output", str(defaults.output), "--config-dir", str(defaults.config_dir),
                             "--groups", "orch_same_ack", "--tasks", "FS_Q84_QRCode", "--timeout", "10",
                             "--root-model", "planner", "--root-api-base", "https://root.invalid",
                             "--root-api-key-env", "ROOT_KEY", "--root-reasoning-effort", "high"])
    seen = set()

    async def delegate(self, messages, tools, **kwargs):
        scope = CURRENT.get()
        seen.add((scope.role.value, self.model, self.api_base))
        calls = []
        if scope.role.child and current(messages).source != "runtime" and not any(m.role == "tool" for m in messages):
            calls = [call("dispatch_worker", task="diagnose", model_alias="primary")]
        if not calls:
            yield StreamEvent(type="text", delta="echo dummy-secret-value-root")
        yield StreamEvent(type="finish", finish_reason="tool_calls" if calls else "stop", tool_calls=calls)

    before = []
    clean_logs = bench.clean_logs

    def inspect(history, secrets):
        before.extend(p.read_text() for p in history.rglob("session.jsonl"))
        clean_logs(history, secrets)

    monkeypatch.setattr(bench, "clean_logs", inspect)
    monkeypatch.setattr(bench, "LLMClient", LLMClient)
    monkeypatch.setattr(LLMClient, "generate_stream", delegate)
    await bench.run(args)
    assert seen == {("orchestrator", "planner", args.root_api_base),
                    ("worker", "offline-model", "https://example.invalid"),
                    ("specialist", "offline-model", "https://example.invalid")}
    directory = args.output / "orch_same_ack-FS_Q84_QRCode"
    assert json.loads((directory / "result.json").read_text())["models_used"] == ["offline-model", "planner"]
    assert len(before) == 3
    for text in [*before, (directory / "trace.json").read_text(), (directory / "result.json").read_text()]:
        assert "echo [REDACTED]" in text and "dummy-secret-value" not in text and "[REDACTED]-root" not in text


async def test_missing_root_key(offline, monkeypatch):
    args, _, _ = offline
    args.root_api_key_env = "ROOT_KEY"
    monkeypatch.delenv("ROOT_KEY", raising=False)
    with pytest.raises(ValueError, match="ROOT_KEY.*missing or empty"):
        await bench.run(args)
